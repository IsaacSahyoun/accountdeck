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
_UNSAFE_TOKEN = object()
_WARNED_UNSAFE: set[str] = set()


def _read_marker(folder: Path) -> dict | None:
    marker = folder / TERMINAL_MARKER
    try:
        raw = antigravity.read_regular_bytes(marker, folder, check_parents=True)
    except DeckError:
        return {"_invalid": True}
    if raw is None:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {"_invalid": True}
    except (ValueError, UnicodeDecodeError):
        return {"_invalid": True}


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


def _mark_exited(folder: Path, marker: dict | None) -> None:
    if not isinstance(marker, dict) or marker.get("_invalid") or marker.get("exited") is True:
        return
    try:
        atomic_write(folder / TERMINAL_MARKER, json_bytes({**marker, "exited": True}))
    except OSError:
        pass


def _sweep_folder(engine, work: Path, folder: Path, kind, *, nonblocking: bool = False) -> bool:
    is_agy_login = folder.name.startswith("agy-login-")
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
                    _mark_exited(folder, marker)
                return False
        facts_mac.remove_work_directory(folder, work)
        _WARNED_UNSAFE.discard(str(folder))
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
    with ENROLL_LOCK:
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
    kind = KINDS["agy-login-"]
    removed = 0
    for folder in candidates:
        if _sweep_folder(engine, work, folder, kind, nonblocking=True):
            removed += 1
    if removed:
        diagnostics.log("work.swept", "info", count=removed)
    return removed


def _read_login_bytes(client, path: Path, root: Path | None, *, engine=None) -> bytes | None | object:
    if client == "antigravity" and root is not None:
        try:
            return antigravity.read_regular_bytes(path, root, check_parents=True)
        except DeckError as exc:
            if exc.code == "safety":
                key = str(root)
                if key not in _WARNED_UNSAFE:
                    _WARNED_UNSAFE.add(key)
                    diagnostics.log("work.unsafe_token_skipped", "warning", provider=client)
                    if engine is not None:
                        engine.notice("A temporary Antigravity sign-in folder contains an unexpected file "
                                      "and was left alone.", level="warning")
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
    raw = _read_login_bytes(client, path, root, engine=engine)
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
    outcome = (marker or {}).get("outcome")
    saved_identity = (marker or {}).get("saved_identity")
    removed_concurrently = False
    if row is not None and not is_frozen(row):
        if not WHOLE[client](doc):
            return True
        key = row["id"]
        lock = engine.accounts.lock_for(key)
        acquired = lock.acquire(blocking=False) if nonblocking else lock.acquire(timeout=engine.accounts.lock_wait)
        if not acquired:
            if nonblocking:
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
        if outcome == "saved" and saved_identity == identity:
            return True
        if not removed_concurrently and outcome != "cancelled":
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
