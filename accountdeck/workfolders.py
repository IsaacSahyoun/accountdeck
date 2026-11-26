"""The cleanup at start of the private folders helpers ran in (`<data>/work`).

A helper (a Codex app-server, `muse usage`, `muse login`) is handed a login in plain text in a folder of its
own, and the folder is deleted when the helper is done. When AccountDeck dies first the folder stays, and a
login the helper renewed, or a sign-in the user finished, may exist nowhere else. Claude Code has no folder
here: CLIAccounts picks up its unfinished sign-in and renewals at start (restore_enrollment, adopt_stashes).
"""
import json
from pathlib import Path
import time

from . import diagnostics
from .accounts import GUARDS
from .core import is_frozen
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


def _read_marker(folder: Path) -> dict | None:
    marker = folder / TERMINAL_MARKER
    try:
        raw = marker.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return {"_invalid": True}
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
    if marker.get("state") == "launching":
        opened = marker.get("opened")
        return isinstance(opened, (int, float)) and 0 <= time.time() - opened < LAUNCH_GRACE
    try:
        return not engine.procs.cli_enrollment_exited(marker)
    except Exception:
        return True


def _sweep_folder(engine, work: Path, folder: Path, kind) -> bool:
    marker = _read_marker(folder) if folder.name.startswith("agy-login-") else None
    if folder.is_symlink() or not folder.is_dir() or helper_running(folder) or _terminal_running(engine, folder, marker):
        diagnostics.log("work.left", "warning")
        return False
    try:
        if kind is not None:
            _keep(engine, kind[0], folder / kind[1], is_login=folder.name.startswith("agy-login-"), marker=marker)
        facts_mac.remove_work_directory(folder, work)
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
    """Tick-time cleanup for deferred `agy-login-*` folders once their Terminal window exits, so plaintext
    enrollment folders never sit on disk waiting for the next app restart."""
    work = Path(engine.paths.data_dir) / "work"
    try:
        folders = sorted(entry for entry in work.iterdir() if entry.name.startswith("agy-login-"))
    except FileNotFoundError:
        return 0
    active_flow = (engine.login or {}).get("_flow") if (engine.login or {}).get("provider") == "antigravity" else None
    active_home = getattr(active_flow, "home", None)
    kind = KINDS["agy-login-"]
    removed = 0
    for folder in folders:
        if active_home is not None and folder == active_home:
            continue
        marker = _read_marker(folder)
        if folder.is_symlink() or not folder.is_dir() or helper_running(folder) or _terminal_running(engine, folder, marker):
            continue
        try:
            _keep(engine, kind[0], folder / kind[1], is_login=True, marker=marker)
            facts_mac.remove_work_directory(folder, work)
            removed += 1
        except Exception as exc:
            diagnostics.log_exception("work.sweep_failed", exc)
    if removed:
        diagnostics.log("work.swept", "info", count=removed)
    return removed


def _keep(engine, client, path, *, is_login=False, marker=None):
    """Stores the login at `path` when it is worth keeping. Raises when it could not be stored."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    key = client + "-leftover"
    identity = GUARDS[client][0](doc) if isinstance(doc, dict) else None
    row = engine.store.find(client, identity) if identity else None
    outcome = (marker or {}).get("outcome")
    saved_identity = (marker or {}).get("saved_identity")
    if row is not None and not is_frozen(row):
        if not WHOLE[client](doc):
            return
        key = row["id"]
        with engine.accounts._locked(key):
            if _offer(engine, client, key, doc) == "accepted":
                diagnostics.log("work.login_saved", "warning", provider=client, account=diagnostics.account_ref(key))
                return
    elif is_login and client == "antigravity" and row is None and isinstance(doc, dict) and WHOLE[client](doc):
        if outcome == "saved" and saved_identity == identity:
            return
        if outcome != "cancelled":
            saved = engine.accounts.save("antigravity", doc, antigravity.Antigravity.identity(doc),
                                         source="login", owner="v2")
            diagnostics.log("work.login_saved", "warning", provider=client, account=diagnostics.account_ref(saved))
            return
    engine.vault.quarantine(key, raw)
    diagnostics.log("work.kept_for_review", "warning", provider=client)


def _offer(engine, client, key, doc):
    """The vault's answer to a found copy for saved account `key`, by the rule a usage check's copy is stored under."""
    if client in ("muse", "antigravity"):
        return engine.accounts._put_rotating(client, key, doc, "probe")
    return engine.vault.put_guarded(key, doc, "probe", *GUARDS[client])
