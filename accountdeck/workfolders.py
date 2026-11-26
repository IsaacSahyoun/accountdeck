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
from .core import DeckError, atomic_write, is_frozen, json_bytes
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
_UNSAFE_TOKEN = object()
_WARNED_UNSAFE: set[str] = set()


def current_remove_seq(store) -> int:
    return int(store.setting("antigravity_remove_seq", 0) or 0)


def record_removed(store, identity: str) -> int:
    """Durably records removal of an Antigravity identity in SQLite before vault/row deletion so neither
    an open Enrollment nor a deferred/post-restart sweep can resurrect it (even if Terminal writes later)."""
    with store.lock:
        seq = current_remove_seq(store) + 1
        removed = dict(store.setting("antigravity_removed", {}) or {})
        removed[identity] = seq
        if len(removed) > 200:
            for old in sorted(removed, key=removed.get)[:-200]:
                removed.pop(old, None)
        store.set_settings({"antigravity_remove_seq": seq, "antigravity_removed": removed})
        return seq


def was_removed(store, identity: str | None, since_seq: int = 0) -> bool:
    if not identity:
        return False
    removed = store.setting("antigravity_removed", {}) or {}
    return int(removed.get(identity) or 0) > int(since_seq or 0)


def defer_marker(folder: Path, updates: dict) -> None:
    key = str(folder)
    with _PENDING_LOCK:
        cur = dict(_PENDING_MARKERS.get(key) or {})
        cur.update({k: v for k, v in updates.items() if v is not None})
        _PENDING_MARKERS[key] = cur


def clear_pending_marker(folder: Path) -> None:
    with _PENDING_LOCK:
        _PENDING_MARKERS.pop(str(folder), None)


def _read_marker(folder: Path, *, include_pending: bool = True) -> dict | None:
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
    with _PENDING_LOCK:
        pending = dict(_PENDING_MARKERS.get(str(folder)) or {})
    if not pending:
        return disk
    return {**(disk or {}), **pending}


def _terminal_running(engine, folder: Path, marker: dict | None = None) -> bool:
    if marker is None:
        marker = _read_marker(folder)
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


def _flush_pending_marker(folder: Path, *, nonblocking: bool = False) -> None:
    key = str(folder)
    with _PENDING_LOCK:
        pending = dict(_PENDING_MARKERS.get(key) or {})
    if not pending:
        return
    if nonblocking:
        if not ENROLL_LOCK.acquire(blocking=False):
            return
    else:
        ENROLL_LOCK.acquire()
    try:
        if not folder.exists():
            clear_pending_marker(folder)
        elif _update_marker_locked(folder, pending, if_exists=False):
            with _PENDING_LOCK:
                if _PENDING_MARKERS.get(key) == pending:
                    _PENDING_MARKERS.pop(key, None)
    finally:
        ENROLL_LOCK.release()


def _mark_exited(folder: Path, *, nonblocking: bool = False) -> None:
    _update_marker(folder, {"exited": True}, if_exists=True, nonblocking=nonblocking)


def _sweep_folder(engine, work: Path, folder: Path, kind, *, nonblocking: bool = False) -> bool:
    is_agy_login = folder.name.startswith("agy-login-")
    if is_agy_login:
        _flush_pending_marker(folder, nonblocking=nonblocking)
    marker = _read_marker(folder) if is_agy_login else None
    if folder.is_symlink() or not folder.is_dir() or helper_running(folder) or _terminal_running(engine, folder, marker):
        if not nonblocking:
            diagnostics.log("work.left", "warning")
        return False
    try:
        if kind is not None:
            handled = _keep(engine, kind[0], folder / kind[1], root=folder, is_login=is_agy_login,
                            marker=marker, nonblocking=nonblocking)
            if not handled:
                if is_agy_login:
                    _mark_exited(folder, nonblocking=nonblocking)
                return False
        facts_mac.remove_work_directory(folder, work)
        _WARNED_UNSAFE.discard(str(folder))
        clear_pending_marker(folder)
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
    work = Path(engine.paths.data_dir) / "work"
    try:
        folders = sorted(entry for entry in work.iterdir() if entry.name.startswith(tuple(KINDS)))
    except FileNotFoundError:
        return 0
    removed = 0
    for folder in folders:
        kind = next(kind for prefix, kind in KINDS.items() if folder.name.startswith(prefix))
        if _sweep_folder(engine, work, folder, kind):
            removed += 1
    if removed:
        diagnostics.log("work.swept", "warning", count=removed)
    return removed


def sweep_antigravity_logins(engine) -> int:
    """Non-blocking tick-time cleanup for deferred `agy-login-*` folders once their Terminal window exits, so
    plaintext enrollment folders never sit on disk waiting for restart and the tick thread never stalls on a read."""
    work = Path(engine.paths.data_dir) / "work"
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
            marker = _read_marker(folder)
            if marker is None:
                try:
                    if 0 <= now - folder.stat().st_mtime < LAUNCH_GRACE:
                        continue
                except OSError:
                    continue
            candidates.append(folder)
    finally:
        ENROLL_LOCK.release()
    for folder in folders:
        _flush_pending_marker(folder, nonblocking=True)
    kind = KINDS["agy-login-"]
    removed = 0
    for folder in candidates:
        if _sweep_folder(engine, work, folder, kind, nonblocking=True):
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


def _keep(engine, client, path, *, root=None, is_login=False, marker=None, nonblocking=False) -> bool:
    """Stores the login at `path` when it is worth keeping. Returns False if `nonblocking` and the account's
    lock is currently held by a usage read, or if a safety check refused to read the file (caller leaves the
    folder intact). Raises on I/O or vault error."""
    raw = _read_login_bytes(client, path, root, engine=engine, is_login=is_login)
    if raw is _UNSAFE_TOKEN:
        return False
    if raw is None:
        return True
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    key = client + "-leftover"
    identity = GUARDS[client][0](doc) if isinstance(doc, dict) else None
    row = engine.store.find(client, identity) if identity else None
    removed_concurrently = False
    if row is not None and not is_frozen(row):
        if not WHOLE[client](doc):
            return True
        key = row["id"]
        lock = engine.accounts.lock_for(key)
        acquired = lock.acquire(blocking=False) if nonblocking else lock.acquire(timeout=engine.accounts.lock_wait)
        if not acquired:
            if nonblocking:
                if is_login and client == "antigravity" and root is not None:
                    _update_marker(root, {"seen_account": key}, nonblocking=True)
                return False
            raise DeckError(BUSY_ACCOUNT, "busy")
        try:
            row = engine.store.account(key)
            if row is not None and not is_frozen(row):
                if _offer(engine, client, key, doc) == "accepted":
                    diagnostics.log("work.login_saved", "warning", provider=client,
                                    account=diagnostics.account_ref(key))
                    return True
                engine.vault.quarantine(key, raw)
                diagnostics.log("work.kept_for_review", "warning", provider=client)
                return True
            if row is None:
                removed_concurrently = True
                key = client + "-leftover"
        finally:
            lock.release()
    if is_login and client == "antigravity" and row is None and isinstance(doc, dict) and WHOLE[client](doc):
        fresh = _read_marker(root) if root is not None else None
        invalid_marker = isinstance(fresh, dict) and bool(fresh.get("_invalid"))
        eff = {**(marker or {}), **(fresh if isinstance(fresh, dict) and not invalid_marker else {})}
        if eff.get("outcome") == "saved" and eff.get("saved_identity") == identity:
            return True
        removed = was_removed(engine.store, identity, int(eff.get("remove_seq") or 0))
        if (not removed_concurrently and not removed and not eff.get("seen_account")
                and not invalid_marker and eff.get("outcome") != "cancelled"):
            saved = engine.accounts.save("antigravity", doc, antigravity.Antigravity.identity(doc),
                                         source="login", owner="v2")
            diagnostics.log("work.login_saved", "warning", provider=client, account=diagnostics.account_ref(saved))
            return True
    engine.vault.quarantine(key, raw)
    diagnostics.log("work.kept_for_review", "warning", provider=client)
    return True


def _offer(engine, client, key, doc):
    """The vault's answer to a found copy for saved account `key`, by the rule a usage check's copy is stored under."""
    if client in ("muse", "antigravity"):
        return engine.accounts._put_rotating(client, key, doc, "probe")
    return engine.vault.put_guarded(key, doc, "probe", *GUARDS[client])
