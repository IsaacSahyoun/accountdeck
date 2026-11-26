"""The cleanup at start of the private folders helpers ran in (`<data>/work`).

A helper (a Codex app-server, `muse usage`, `muse login`) is handed a login in plain text in a folder of its
own, and the folder is deleted when the helper is done. When AccountDeck dies first the folder stays, and a
login the helper renewed, or a sign-in the user finished, may exist nowhere else. Claude Code has no folder
here: CLIAccounts picks up its unfinished sign-in and renewals at start (restore_enrollment, adopt_stashes).
"""
import json
from pathlib import Path
import threading
import time

from . import diagnostics
from .accounts import BUSY_ACCOUNT, GUARDS
from .core import DeckError, atomic_write, digest, is_frozen, json_bytes
from .platform import facts_mac
from .procs import helper_running
from .providers import antigravity, codex, muse

# folder name prefix -> (client, where its login is inside the folder); None for a folder that holds no login
# ("cookies-" is the folder an older build read Claude Desktop's usage in; one left behind is still removed)
KINDS = {"probe-": ("codex", "auth.json"), "login-": ("codex", "auth.json"),
         "muse-probe-": ("muse", "muse/auth.json"), "muse-login-": ("muse", "muse/auth.json"),
         "agy-probe-": ("antigravity", ".gemini/antigravity-cli/antigravity-oauth-token"),
         "agy-login-": ("antigravity", ".gemini/antigravity-cli/antigravity-oauth-token"),
         "cookies-": None}
# Whether a copy is a whole login. A usage check that must not renew is handed one with a blank refresh token,
# and the saved copy already holds everything such a copy has.
WHOLE = {"codex": lambda doc: codex.fingerprint(doc) is not None,
         "muse": lambda doc: muse.is_file_login(doc) and muse.meta_block(doc).get("refresh_token") != "",
         "antigravity": lambda doc: antigravity.is_complete_login(doc)}


TERMINAL_MARKER = ".terminal-login.json"
LAUNCH_GRACE = 30.0
ENROLL_LOCK = threading.Lock()
_PENDING_LOCK = threading.Lock()
_PENDING_MARKERS: dict[str, dict] = {}
_SQLITE_PENDING: set[str] = set()
_SQLITE_DELETE_PENDING: set[str] = set()
_QUARANTINED_HASHES: dict[str, str] = {}
_UNSAFE_TOKEN = object()
_WARNED_UNSAFE: set[str] = set()


def _id_hash(identity: str) -> str:
    return digest(identity.encode("utf-8"))


def _is_id_hash(key: str) -> bool:
    return isinstance(key, str) and len(key) == 64 and all(c in "0123456789abcdef" for c in key)


def _has_retry_marker(eff) -> bool:
    return isinstance(eff, dict) and bool(eff.get("retry_identity_hash") or eff.get("retry_hash"))


def current_remove_seq(store) -> int:
    return int(store.setting("antigravity_remove_seq", 0) or 0)


def record_removed(store, identity: str) -> int:
    """Durably records removal of an Antigravity identity (hashed, never plaintext email) in SQLite before
    vault/row deletion. Evictions bump `antigravity_removed_floor` so an older enrollment can never resurrect
    an evicted identity while brand-new enrollments stay unaffected."""
    with store.lock:
        seq = current_remove_seq(store) + 1
        raw_removed = dict(store.setting("antigravity_removed", {}) or {})
        removed: dict[str, int] = {}
        for k, v in raw_removed.items():
            hk = k if _is_id_hash(k) else _id_hash(str(k))
            removed[hk] = max(removed.get(hk, 0), int(v or 0))
        floor = int(store.setting("antigravity_removed_floor", 0) or 0)
        removed[_id_hash(identity)] = seq
        if len(removed) > 200:
            evicted = sorted(removed, key=removed.get)[:-200]
            for old in evicted:
                floor = max(floor, int(removed.pop(old, 0) or 0))
        store.set_settings({
            "antigravity_remove_seq": seq,
            "antigravity_removed": removed,
            "antigravity_removed_floor": floor,
        })
        return seq


def was_removed(store, identity: str | None, since_seq: int = 0) -> bool:
    if not identity:
        return False
    removed = store.setting("antigravity_removed", {}) or {}
    floor = int(store.setting("antigravity_removed_floor", 0) or 0)
    seq = max(int(removed.get(_id_hash(identity)) or 0), int(removed.get(identity) or 0), floor)
    return seq > int(since_seq or 0)


def _durable_pending_fields(updates: dict) -> dict:
    out = {}
    for key in ("outcome", "exited", "remove_seq", "quarantined_hash", "retry_identity_hash"):
        if updates.get(key) is not None:
            out[key] = updates[key]
    if updates.get("saved_identity"):
        out["saved_identity_hash"] = _id_hash(str(updates["saved_identity"]))
    elif updates.get("saved_identity_hash"):
        out["saved_identity_hash"] = updates["saved_identity_hash"]
    return out


def _write_pending_sqlite(store, folder_name: str, durable: dict) -> bool:
    try:
        with store.lock:
            all_pending = dict(store.setting("antigravity_pending_markers", {}) or {})
            entry = dict(all_pending.get(folder_name) or {})
            entry.update(durable)
            all_pending[folder_name] = entry
            store.set_settings({"antigravity_pending_markers": all_pending})
        return True
    except Exception:
        return False


def defer_marker(folder: Path, updates: dict, *, store=None) -> bool:
    """Stores pending marker updates in memory and durably in SQLite (hashed identity only) so a failed
    work-folder marker write still survives a crash/restart."""
    key = str(folder)
    with _PENDING_LOCK:
        _SQLITE_DELETE_PENDING.discard(folder.name)
        cur = dict(_PENDING_MARKERS.get(key) or {})
        cur.update({k: v for k, v in updates.items() if v is not None})
        _PENDING_MARKERS[key] = cur
        durable = _durable_pending_fields(cur)
        if durable:
            _SQLITE_PENDING.add(key)
    if not durable:
        return True
    if store is None:
        return False
    if _write_pending_sqlite(store, folder.name, durable):
        with _PENDING_LOCK:
            if _durable_pending_fields(_PENDING_MARKERS.get(key) or {}) == durable:
                _SQLITE_PENDING.discard(key)
        return True
    return False


def _persist_pending_key(store, key: str) -> None:
    with _PENDING_LOCK:
        if key not in _SQLITE_PENDING:
            return
        durable = _durable_pending_fields(_PENDING_MARKERS.get(key) or {})
        if not durable or Path(key).is_symlink() or not Path(key).is_dir():
            _SQLITE_PENDING.discard(key)
            return
    all_pending = dict(store.setting("antigravity_pending_markers", {}) or {})
    entry = dict(all_pending.get(Path(key).name) or {})
    entry.update(durable)
    all_pending[Path(key).name] = entry
    store.set_settings({"antigravity_pending_markers": all_pending})
    with _PENDING_LOCK:
        if _durable_pending_fields(_PENDING_MARKERS.get(key) or {}) == durable:
            _SQLITE_PENDING.discard(key)


def _delete_pending_sqlite_locked(store, folder_names: list[str]) -> None:
    all_pending = dict(store.setting("antigravity_pending_markers", {}) or {})
    changed = False
    for name in folder_names:
        with _PENDING_LOCK:
            if any(Path(k).name == name for k in _PENDING_MARKERS):
                _SQLITE_DELETE_PENDING.discard(name)
                continue
        if name in all_pending:
            all_pending.pop(name, None)
            changed = True
    if changed:
        store.set_settings({"antigravity_pending_markers": all_pending})
    with _PENDING_LOCK:
        for name in folder_names:
            if not any(Path(k).name == name for k in _PENDING_MARKERS):
                _SQLITE_DELETE_PENDING.discard(name)


def _flush_pending_deletes(store, folder_names: list[str], *, nonblocking: bool = False) -> None:
    try:
        if nonblocking:
            if not store.lock.acquire(blocking=False):
                return
            try:
                _delete_pending_sqlite_locked(store, folder_names)
            finally:
                store.lock.release()
        else:
            with store.lock:
                _delete_pending_sqlite_locked(store, folder_names)
    except Exception:
        pass


def retry_pending_sqlite(store, *, nonblocking: bool = False) -> None:
    """Retries deferred SQLite pending-marker writes and deletes without touching marker files or acquiring
    ENROLL_LOCK. Validates pending state inside `store.lock` so a concurrent `clear_pending_marker` or
    `defer_marker` can never be undone. In `nonblocking` tick mode, skips cleanly when ENROLL_LOCK or
    `store.lock` is contended so the tick thread does not stall on those locks."""
    if store is None or (nonblocking and ENROLL_LOCK.locked()):
        return
    with _PENDING_LOCK:
        keys = list(_SQLITE_PENDING)
        deletes = list(_SQLITE_DELETE_PENDING)
    if deletes:
        _flush_pending_deletes(store, deletes, nonblocking=nonblocking)
    for key in keys:
        if nonblocking and ENROLL_LOCK.locked():
            return
        if Path(key).is_symlink() or not Path(key).is_dir():
            with _PENDING_LOCK:
                _SQLITE_PENDING.discard(key)
            continue
        try:
            if nonblocking:
                if not store.lock.acquire(blocking=False):
                    return
                try:
                    _persist_pending_key(store, key)
                finally:
                    store.lock.release()
            else:
                with store.lock:
                    _persist_pending_key(store, key)
        except Exception:
            continue


def clear_pending_marker(folder: Path, *, store=None, nonblocking: bool = False) -> None:
    key = str(folder)
    with _PENDING_LOCK:
        _PENDING_MARKERS.pop(key, None)
        _SQLITE_PENDING.discard(key)
        _QUARANTINED_HASHES.pop(key, None)
    if store is None:
        return
    try:
        if nonblocking:
            if not store.lock.acquire(blocking=False):
                with _PENDING_LOCK:
                    _SQLITE_DELETE_PENDING.add(folder.name)
                return
            try:
                _delete_pending_sqlite_locked(store, [folder.name])
            finally:
                store.lock.release()
        else:
            with store.lock:
                _delete_pending_sqlite_locked(store, [folder.name])
    except Exception:
        with _PENDING_LOCK:
            _SQLITE_DELETE_PENDING.add(folder.name)


def _read_marker(folder: Path, *, store=None, include_pending: bool = True,
                 pending_db: dict | None = None, strict_store: bool = False) -> dict | None:
    marker = folder / TERMINAL_MARKER
    disk = None
    try:
        raw = antigravity.read_regular_bytes(marker, folder, check_parents=True)
    except DeckError:
        return {"_invalid": True}
    if raw is not None:
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                return {"_invalid": True}
            disk = parsed
        except (ValueError, UnicodeDecodeError):
            return {"_invalid": True}
    if not include_pending:
        return disk
    durable = None
    if pending_db is not None:
        stored = pending_db.get(folder.name)
        if isinstance(stored, dict) and stored:
            durable = stored
    elif store is not None:
        try:
            stored = (store.setting("antigravity_pending_markers", {}) or {}).get(folder.name)
            if isinstance(stored, dict) and stored:
                durable = stored
        except Exception:
            if strict_store:
                raise
            return {"_invalid": True}
    with _PENDING_LOCK:
        pending = dict(_PENDING_MARKERS.get(str(folder)) or {})
    if not durable and not pending:
        return disk
    return {**(disk or {}), **(durable or {}), **pending}


def _terminal_running(engine, folder: Path, marker: dict | None = None, *, marker_loaded: bool = False) -> bool:
    if marker is None and not marker_loaded:
        marker = _read_marker(folder, store=getattr(engine, "store", None))
    if marker is None:
        return False
    if marker.get("_invalid"):
        return True
    if marker.get("exited") is True:
        return False
    if marker.get("pidfile"):
        try:
            return not engine.procs.cli_enrollment_exited(marker)
        except Exception:
            return True
    if marker.get("state") == "launching":
        opened = marker.get("opened")
        return isinstance(opened, (int, float)) and 0 <= time.time() - opened < LAUNCH_GRACE
    try:
        return not engine.procs.cli_enrollment_exited(marker)
    except Exception:
        return True


def _update_marker_locked(folder: Path, updates: dict, *, if_exists: bool = False) -> bool:
    if folder.is_symlink() or not folder.is_dir():
        return False
    marker = _read_marker(folder, include_pending=False)
    if marker is None:
        if if_exists:
            return True
        base = {"exited": True}
    elif not isinstance(marker, dict) or marker.get("_invalid"):
        return False
    else:
        base = dict(marker)
    merged = {**base, **updates}
    if merged == base and marker is not None:
        return True
    try:
        atomic_write(folder / TERMINAL_MARKER, json_bytes(merged))
        return True
    except OSError:
        return False


def _update_marker(folder: Path, updates: dict, *, if_exists: bool = False, nonblocking: bool = False) -> None:
    if nonblocking:
        if not ENROLL_LOCK.acquire(blocking=False):
            return
    else:
        ENROLL_LOCK.acquire()
    try:
        _update_marker_locked(folder, updates, if_exists=if_exists)
    finally:
        ENROLL_LOCK.release()


def _flush_pending_marker(folder: Path, *, store=None, nonblocking: bool = False,
                          pending_db: dict | None = None) -> None:
    """Flushes deferred marker updates to disk on non-tick paths (startup sweep); tick sweeps never stall
    on synchronous F_FULLFSYNC retries and rely on `_read_marker(..., pending_db=...)` instead."""
    if nonblocking:
        return
    key = str(folder)
    with ENROLL_LOCK:
        with _PENDING_LOCK:
            pending = dict(_PENDING_MARKERS.get(key) or {})
        if pending_db is not None:
            durable = pending_db.get(folder.name)
            if isinstance(durable, dict) and durable:
                pending = {**durable, **pending}
        elif store is not None:
            try:
                durable = (store.setting("antigravity_pending_markers", {}) or {}).get(folder.name)
                if isinstance(durable, dict) and durable:
                    pending = {**durable, **pending}
            except Exception:
                return
        if not pending:
            return
        if not folder.exists() and not folder.is_symlink():
            clear_pending_marker(folder, store=store)
            if pending_db is not None:
                pending_db.pop(folder.name, None)
        elif folder.is_symlink() or not folder.is_dir():
            return
        elif _update_marker_locked(folder, pending, if_exists=False):
            clear_pending_marker(folder, store=store)
            if pending_db is not None:
                pending_db.pop(folder.name, None)


def _prune_pending_markers(work: Path, store) -> None:
    if store is None:
        return
    try:
        with store.lock:
            all_pending = dict(store.setting("antigravity_pending_markers", {}) or {})
            stale = [name for name in all_pending if not (work / name).exists()]
            if stale:
                for name in stale:
                    all_pending.pop(name, None)
                store.set_settings({"antigravity_pending_markers": all_pending})
    except Exception:
        pass


def _mark_exited(folder: Path, *, nonblocking: bool = False) -> None:
    _update_marker(folder, {"exited": True}, if_exists=True, nonblocking=nonblocking)


def _sweep_folder(engine, work: Path, folder: Path, kind, *, nonblocking: bool = False,
                  pending_db: dict | None = None) -> bool:
    if folder.is_symlink() or not folder.is_dir():
        if not nonblocking:
            diagnostics.log("work.left", "warning")
        return False
    is_agy_login = folder.name.startswith("agy-login-")
    if is_agy_login and not nonblocking:
        _flush_pending_marker(folder, store=engine.store, nonblocking=False, pending_db=pending_db)
    marker_store = None if (nonblocking or pending_db is not None) else engine.store
    marker = _read_marker(folder, store=marker_store, pending_db=pending_db) if is_agy_login else None
    if helper_running(folder) or (is_agy_login and _terminal_running(engine, folder, marker, marker_loaded=True)):
        if not nonblocking:
            diagnostics.log("work.left", "warning")
        return False
    try:
        if kind is not None:
            handled = _keep(engine, kind[0], folder / kind[1], root=folder, is_login=is_agy_login,
                            marker=marker, nonblocking=nonblocking, pending_db=pending_db)
            if not handled:
                if is_agy_login:
                    _mark_exited(folder, nonblocking=nonblocking)
                return False
        facts_mac.remove_work_directory(folder, work)
        _WARNED_UNSAFE.discard(str(folder))
        clear_pending_marker(folder, store=engine.store, nonblocking=nonblocking)
        return True
    except Exception as exc:
        diagnostics.log_exception("work.sweep_failed", exc)
        return False


def sweep(engine) -> int:
    """Once at start, before any read: deletes the helper folders an earlier run left behind and returns how
    many. A login found in one is offered to the vault under the account it belongs to, and the vault's own
    rule decides whether it is the newer copy. One the vault does not take, or that belongs to no saved
    account, is kept encrypted for review (Vault.quarantine). A folder whose helper or enrollment terminal still
    runs is left for the next start (and watched on ticks for Antigravity), and so is one whose login could not
    be stored."""
    store = getattr(engine, "store", None)
    retry_pending_sqlite(store)
    work = Path(engine.paths.data_dir) / "work"
    try:
        folders = sorted(entry for entry in work.iterdir() if entry.name.startswith(tuple(KINDS)))
    except FileNotFoundError:
        _prune_pending_markers(work, store)
        return 0
    pending_db = None
    agy_markers_ok = True
    if store is not None and any(f.name.startswith("agy-login-") for f in folders):
        try:
            with store.lock:
                pending_db = dict(store.setting("antigravity_pending_markers", {}) or {})
        except Exception as exc:
            diagnostics.log_exception("work.pending_markers_unreadable", exc)
            agy_markers_ok = False
    removed = 0
    for folder in folders:
        is_agy = folder.name.startswith("agy-login-")
        if is_agy and not agy_markers_ok:
            diagnostics.log("work.left", "warning")
            continue
        kind = next(kind for prefix, kind in KINDS.items() if folder.name.startswith(prefix))
        if _sweep_folder(engine, work, folder, kind, pending_db=pending_db if is_agy else None):
            removed += 1
    _prune_pending_markers(work, store)
    if removed:
        diagnostics.log("work.swept", "warning", count=removed)
    return removed


def sweep_antigravity_logins(engine) -> int:
    """Tick-time cleanup for deferred `agy-login-*` folders once their Terminal window exits. Entry,
    pending-marker reads/deletes, and leftover lookup skip cleanly when `ENROLL_LOCK` or `store.lock` is
    contended; saving or quarantining a ready login still runs the normal synchronous store/vault write."""
    if ENROLL_LOCK.locked():
        return 0
    store = getattr(engine, "store", None)
    retry_pending_sqlite(store, nonblocking=True)
    work = Path(engine.paths.data_dir) / "work"
    try:
        has_folders = any(entry.name.startswith("agy-login-") for entry in work.iterdir())
    except FileNotFoundError:
        return 0
    if not has_folders:
        return 0
    pending_db = None
    if store is not None:
        if not store.lock.acquire(blocking=False):
            return 0
        try:
            try:
                pending_db = dict(store.setting("antigravity_pending_markers", {}) or {})
            except Exception as exc:
                diagnostics.log_exception("work.pending_markers_unreadable", exc)
                return 0
        finally:
            store.lock.release()
    if not ENROLL_LOCK.acquire(blocking=False):
        return 0
    try:
        try:
            folders = sorted(entry for entry in work.iterdir() if entry.name.startswith("agy-login-"))
        except FileNotFoundError:
            return 0
        active_flow = (engine.login or {}).get("_flow") if (engine.login or {}).get("provider") == "antigravity" else None
        active_home = getattr(active_flow, "home", None)
        candidates = []
        now = time.time()
        for folder in folders:
            if active_home is not None and folder == active_home:
                continue
            marker = _read_marker(folder, pending_db=pending_db)
            if marker is None:
                try:
                    if 0 <= now - folder.stat().st_mtime < LAUNCH_GRACE:
                        continue
                except OSError:
                    continue
            candidates.append(folder)
    finally:
        ENROLL_LOCK.release()
    kind = KINDS["agy-login-"]
    removed = 0
    for folder in candidates:
        if _sweep_folder(engine, work, folder, kind, nonblocking=True, pending_db=pending_db):
            removed += 1
    if removed:
        diagnostics.log("work.swept", "info", count=removed)
    return removed


def _read_login_bytes(client, path: Path, root: Path | None, *, engine=None, is_login: bool = False) -> bytes | None | object:
    if client == "antigravity" and root is not None:
        try:
            return antigravity.read_regular_bytes(path, root, check_parents=True)
        except DeckError as exc:
            if exc.code in ("safety", "unsupported"):
                key = str(root)
                if key not in _WARNED_UNSAFE:
                    _WARNED_UNSAFE.add(key)
                    diagnostics.log("work.unsafe_token_skipped", "warning", provider=client, code=exc.code)
                    if engine is not None:
                        msg = (
                            f"Temporary Antigravity sign-in folder ({root}) contains an unexpected file "
                            "and was left alone. Close the Antigravity terminal window and delete that folder "
                            "when done."
                            if is_login else
                            f"Temporary Antigravity usage-check folder ({root}) contains an unexpected or oversized "
                            "file and was left alone. Review it before removing it."
                        )
                        engine.notice(msg, level="warning")
                return _UNSAFE_TOKEN
            raise
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _remember_quarantined_hash(root: Path | None, raw_hash: str) -> None:
    if root is None:
        return
    with _PENDING_LOCK:
        _QUARANTINED_HASHES[str(root)] = raw_hash


def _quarantine_leftover(engine, client, key, raw, *, eff=None, reason: str = "failed",
                         root: Path | None = None, is_login: bool = False) -> bool:
    engine.vault.quarantine(key, raw)
    diagnostics.log("work.kept_for_review", "warning", provider=client)
    if is_login and client == "antigravity" and root is not None:
        _remember_quarantined_hash(root, digest(raw))
    if client == "antigravity" and _has_retry_marker(eff):
        if reason == "removed":
            engine.notice(
                "The Antigravity sign-in finished for a removed account and was quarantined instead of re-added.",
                "warning",
            )
        elif reason == "kept":
            engine.notice(
                "AccountDeck kept a newer saved copy of this Antigravity account and placed the finished sign-in "
                "in quarantine instead.",
                "info",
            )
        elif reason == "failed":
            engine.notice(
                "Your pending Antigravity sign-in could not be saved automatically and was kept in quarantine instead.",
                "warning",
            )
    return True


def _lookup_leftover(engine, client, identity, raw_hash, *, is_login: bool, eff, nonblocking: bool):
    store = engine.store
    if nonblocking and store is not None:
        if not store.lock.acquire(blocking=False):
            return True, False, False, None
    try:
        removed_blocked = False
        cancelled_blocked = False
        if is_login and client == "antigravity":
            removed_blocked = was_removed(store, identity, int(eff.get("remove_seq") or 0))
            retry_match = (
                (identity and eff.get("retry_identity_hash") == _id_hash(identity))
                or (not eff.get("retry_identity_hash") and eff.get("retry_hash") == raw_hash)
            )
            cancelled_blocked = eff.get("outcome") == "cancelled" and not retry_match
        row = store.find(client, identity) if identity else None
        return False, removed_blocked or cancelled_blocked, removed_blocked, row
    finally:
        if nonblocking and store is not None:
            store.lock.release()


def _keep_existing(engine, client, key, doc, raw, *, is_login: bool, root, eff, identity, nonblocking: bool):
    """Handles a leftover login whose identity matches an existing unfrozen row. Returns
    `(done, result, login_blocked, removed_blocked, removed_concurrently)`."""
    if not WHOLE[client](doc):
        if is_login and client == "antigravity" and _has_retry_marker(eff):
            return (True, _quarantine_leftover(engine, client, key, raw, eff=eff, reason="failed",
                                               root=root, is_login=is_login),
                    False, False, False)
        return True, True, False, False, False
    lock = engine.accounts.lock_for(key)
    acquired = lock.acquire(blocking=False) if nonblocking else lock.acquire(timeout=engine.accounts.lock_wait)
    if not acquired:
        if nonblocking:
            if is_login and client == "antigravity" and root is not None:
                _update_marker(root, {"seen_account": key}, nonblocking=True)
            return True, False, False, False, False
        raise DeckError(BUSY_ACCOUNT, "busy")
    try:
        row = engine.store.account(key)
        if (is_login and client == "antigravity"
                and was_removed(engine.store, identity, int(eff.get("remove_seq") or 0))):
            return False, False, True, True, row is None
        if row is not None and not is_frozen(row):
            ans = _offer(engine, client, key, doc)
            if ans == "accepted":
                diagnostics.log("work.login_saved", "warning", provider=client,
                                account=diagnostics.account_ref(key))
                return True, True, False, False, False
            reason = "failed"
            if ans == "kept":
                reason = "kept"
                if client == "antigravity":
                    try:
                        held_rt = antigravity.token_section(engine.vault.get(key)).get("refresh_token")
                        doc_rt = antigravity.token_section(doc).get("refresh_token")
                        if isinstance(held_rt, str) and held_rt and held_rt == doc_rt:
                            reason = "quiet"
                    except DeckError:
                        pass
            return (True, _quarantine_leftover(engine, client, key, raw, eff=eff, reason=reason,
                                               root=root, is_login=is_login),
                    False, False, False)
        return False, False, False, False, row is None
    finally:
        lock.release()


def _keep(engine, client, path, *, root=None, is_login=False, marker=None, nonblocking=False,
          pending_db: dict | None = None) -> bool:
    """Stores the login at `path` when it is worth keeping. In `nonblocking` mode, returns False if the
    initial `store.lock` lookup or the account lock is held (a ready save or quarantine still uses the normal
    synchronous store/vault write), or if a safety check refused to read the file (caller leaves the folder
    intact). Raises on I/O or vault error."""
    raw = _read_login_bytes(client, path, root, engine=engine, is_login=is_login)
    if raw is _UNSAFE_TOKEN:
        return False
    if raw is None:
        return True
    eff = None
    raw_hash = digest(raw)
    if is_login and client == "antigravity":
        marker_store = None if (nonblocking or pending_db is not None) else engine.store
        fresh = _read_marker(root, store=marker_store, pending_db=pending_db) if root is not None else None
        if isinstance(fresh, dict) and fresh.get("_invalid"):
            return False
        eff = {**(marker or {}), **(fresh if isinstance(fresh, dict) else {})}
        with _PENDING_LOCK:
            mem_q_hash = _QUARANTINED_HASHES.get(str(root)) if root is not None else None
        if eff.get("quarantined_hash") == raw_hash or mem_q_hash == raw_hash:
            return True
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    key = client + "-leftover"
    identity = GUARDS[client][0](doc) if isinstance(doc, dict) else None
    busy, login_blocked, removed_blocked, row = _lookup_leftover(
        engine, client, identity, raw_hash, is_login=is_login, eff=eff, nonblocking=nonblocking)
    if busy:
        return False
    removed_concurrently = False
    if row is not None and not is_frozen(row) and not login_blocked:
        key = row["id"]
        done, result, lb, rb, rc = _keep_existing(
            engine, client, key, doc, raw, is_login=is_login, root=root, eff=eff,
            identity=identity, nonblocking=nonblocking)
        if done:
            return result
        login_blocked = login_blocked or lb
        removed_blocked = removed_blocked or rb
        removed_concurrently = rc
        if removed_concurrently:
            row = None
            key = client + "-leftover"
    if is_login and client == "antigravity" and row is None and isinstance(doc, dict) and WHOLE[client](doc):
        saved_match = eff.get("outcome") == "saved" and (
            eff.get("saved_identity") == identity
            or (identity and eff.get("saved_identity_hash") == _id_hash(identity))
        )
        if saved_match:
            return True
        if not removed_concurrently and not login_blocked and not eff.get("seen_account"):
            if was_removed(engine.store, identity, int(eff.get("remove_seq") or 0)):
                removed_blocked = True
            else:
                saved = engine.accounts.save("antigravity", doc, antigravity.Antigravity.identity(doc),
                                             source="login", owner="v2")
                diagnostics.log("work.login_saved", "warning", provider=client,
                                account=diagnostics.account_ref(saved))
                return True
    reason = "removed" if (removed_blocked or removed_concurrently) else "failed"
    return _quarantine_leftover(engine, client, key, raw, eff=eff, reason=reason,
                                root=root, is_login=is_login)


def _offer(engine, client, key, doc):
    """The vault's answer to a found copy for saved account `key`, by the rule a usage check's copy is stored under."""
    if client in ("muse", "antigravity"):
        return engine.accounts._put_rotating(client, key, doc, "probe")
    return engine.vault.put_guarded(key, doc, "probe", *GUARDS[client])
