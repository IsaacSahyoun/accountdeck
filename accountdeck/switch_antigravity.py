"""Consent-bound Google Antigravity CLI (`agy`) switching.

Exchanges only Antigravity's OAuth token (macOS Keychain `gemini`/`antigravity`, or
`~/.gemini/antigravity-cli/antigravity-oauth-token` in file fallback / synthetic mode). Active `agy`
sessions are never signalled: a switch waits until they close, holds Antigravity usage checks, saves the
outgoing login, swaps the credential behind a write-ahead FileTransaction, and verifies with a live
`agy --print /usage --output-format json` check.

Add Account launches `agy` in a private 0700 work folder with `HOME=<work>` and `SSH_TTY=/dev/pts/0`,
so the new login writes only to that folder's token file and never touches the live Keychain or active account.
"""
from __future__ import annotations

import base64
from dataclasses import replace
import json
import os
from pathlib import Path
import secrets
import tempfile
import time

from . import diagnostics, readings, recovery
from .core import DeckError, atomic_write, is_frozen, json_bytes
from .engine import antigravity_consumers
from .file_switch import FileSwitch, hold_provider_reads, provider_reads_held
from .platform import facts_mac
from .procs import ProcessSet
from .providers.antigravity import (
    AUTO_UPDATE_OFF, ISOLATED_SSH, TOKEN_FILE, Antigravity, cleared_env, decode_keyring,
    encode_keyring, freshness, identity_key, is_complete_login,
)
from .rules import plan_current, plan_target
from .switching import DryRun, QuickOp, assemble, claim, context, note, register, submit

TERMINAL_MARKER = ".terminal-login.json"
LOGIN_EXIT_WAIT = 5.0
KILL_WAIT = 3.0
BUSY_READ = "An Antigravity usage check is still running. Try again in a moment."
NOT_SIGNED_IN = "Complete the Google sign-in in the new Antigravity window first, then choose Save Sign-In."
INCOMPLETE_NOTE = "The current Antigravity sign-in has no usable tokens left, so there is nothing of it to save."
SIGNED_OUT_NOTE = "Antigravity is signed out right now. Switching will sign it in as the selected account."
WILL = {
    "switch": ["Wait for Antigravity sessions to close.", "Save the outgoing sign-in.",
               "Replace only Antigravity's sign-in token and check the selected account."],
    "capture": ["Save the account Antigravity is signed in to. Nothing in Antigravity changes."],
    "add": ["Sign in through a private folder. The current Antigravity sign-in stays in place."],
    "finish-login": ["Save the new account. The current Antigravity sign-in stays in place."],
    "cancel-login": ["Stop the sign-in. A sign-in that already finished is still saved."],
    "recover": ["Save the account Antigravity is signed in to now.",
                "Put back the account Antigravity used before the interrupted switch."],
}
PRESERVED = ["Antigravity settings, MCP servers, skills and conversation history"]


def processes(ctx):
    consumers = ctx.procs.antigravity_consumers()
    return consumers, ProcessSet.of(consumers)


def _check_blockers(ctx, engine, account, purpose, target, consumers, found):
    blockers, warnings = [], []
    if engine.read_only:
        blockers.append(note("read_only", "Another AccountDeck 2 is managing your sign-ins. Quit it to make changes here."))
    if engine.recovery and purpose != "recover":
        blockers.append(note("recovery", "Finish the pending recovery first."))
    if purpose == "recover" and found.pairs:
        blockers.append(note("busy", "Close Antigravity before recovering the previous sign-in."))
    if (engine.login and purpose not in ("finish-login", "cancel-login")) or engine.pending:
        blockers.append(note("busy", "Finish or cancel the current action first."))
    if any(not r.ctime for r in consumers):
        blockers.append(note("safety", "The Antigravity process set cannot be verified."))
    unsupported = False
    try:
        if purpose in ("add", "switch"):
            ctx.antigravity.command()
        if purpose in ("switch", "capture"):
            ctx.antigravity.validate_switchable()
        if target:
            profile = ctx.vault.get(account)
            if identity_key(profile) != engine.store.account(account)["identity"]:
                raise DeckError("The saved sign-in has a different identity.", "identity")
            ctx.antigravity.restore(profile, DryRun())
        if purpose == "switch":
            live = ctx.antigravity.live_document()
            if live is None:
                warnings.append(note("signed_out", SIGNED_OUT_NOTE))
            elif not is_complete_login(live):
                warnings.append(note("incomplete", INCOMPLETE_NOTE))
    except DeckError as exc:
        unsupported = exc.code == "unsupported"
        blockers.append(note(exc.code, str(exc)))
    if not engine.identity_known["antigravity"] and purpose in ("switch", "capture") and not unsupported:
        blockers.append(note("identity", "The current Antigravity sign-in cannot be identified. Nothing will change."))
    return blockers, warnings


def build_plan(ctx, account, purpose="switch", *, ignore_op=None):
    if purpose not in WILL:
        raise DeckError("That Antigravity action is unavailable.", "invalid")
    engine = ctx.engine
    if purpose == "switch" and is_frozen(engine.store.account(account)):
        raise DeckError("This account's sign-in belongs to another computer.", "read_only")
    engine.sense_active()
    views = [a for a in engine.snapshot()["accounts"] if a["provider"] == "antigravity"]
    current = next((a for a in views if a["active"]), None)
    target = next((a for a in views if a["id"] == account), None) if purpose == "switch" else None
    if purpose == "switch" and (target is None or not target["switchable"]):
        raise DeckError("Choose a saved Antigravity account.", "not_found")
    if target and target["active"]:
        raise DeckError("This account is already active.", "invalid")
    consumers, found = processes(ctx)
    blockers, warnings = _check_blockers(ctx, engine, account, purpose, target, consumers, found)
    if ignore_op and engine.pending and engine.pending["id"] == ignore_op:
        blockers = [b for b in blockers if b["code"] != "busy" or purpose == "recover"]
    saved = current is not None and not current["saved"] and purpose == "switch"
    result = assemble(ctx, provider="antigravity", purpose=purpose, account=account,
                      target=plan_target(target) if target else None,
                      current=plan_current(current) if current else None,
                      consumers=antigravity_consumers(consumers, {}), pairs=found.pairs,
                      blockers=blockers, warnings=warnings, will=list(WILL[purpose]),
                      preserved=list(PRESERVED), saves_outgoing=saved)
    result.entry["identity"] = engine.active_identity["antigravity"]
    return result


def plan_antigravity_switch(ctx, account=None, purpose="switch", *, ignore_op=None):
    return register(ctx, build_plan(ctx, account, purpose, ignore_op=ignore_op))


def login_file(ctx) -> recovery.FileLogin:
    agy = ctx.antigravity

    def keep(doc):
        if is_complete_login(doc) and identity_key(doc):
            ctx.accounts.save("antigravity", doc, agy.identity(doc), source="recover")

    return recovery.FileLogin(
        "antigravity", agy.token_path, running=lambda: bool(processes(ctx)[1].pairs),
        busy="Close your Antigravity sessions, then try again.", live=agy.live_document,
        keep=keep, identity_of=identity_key,
    )


def _decode_before(tx):
    """Returns (had_keychain, before_raw_or_bytes, before_doc) from `tx.doc`."""
    kc = tx.doc.get("keychain_changes")
    if kc:
        raw = kc[0].get("before")
        doc = None
        if isinstance(raw, str):
            try:
                doc = decode_keyring(raw)
            except DeckError:
                doc = None
        return True, raw, doc
    changes = tx.doc.get("changes") or []
    raw = base64.b64decode(changes[0]["before"], validate=True) if changes and changes[0].get("before") is not None else None
    doc = None
    if raw is not None:
        try:
            parsed = json.loads(raw.decode("utf-8-sig"))
            doc = parsed if isinstance(parsed, dict) else None
        except (ValueError, UnicodeDecodeError):
            doc = None
    return False, raw, doc


def _read_file_for_recovery(agy) -> bytes | None:
    """Reads fallback token file bytes, retrying mode 0600 on permission error regardless of keychain mode."""
    if not agy.token_path.exists():
        return None
    try:
        return agy.store.read_file_raw()
    except DeckError as exc:
        try:
            agy.token_path.chmod(0o600)
            return agy.token_path.read_bytes()
        except OSError:
            raise recovery.StillNeeded(exc, str(exc)) from None


def _keep_one_store(ctx, agy, kind: str, raw: str | bytes, *, tag: str = "antigravity-recover") -> None:
    """Saves a complete login under its own account, or quarantines unreadable/incomplete raw bytes."""
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    try:
        doc = decode_keyring(raw) if kind == "keychain" else json.loads(raw_bytes.decode("utf-8-sig"))
        if not isinstance(doc, dict):
            raise ValueError("not a dict")
    except (DeckError, ValueError, UnicodeDecodeError):
        doc = None
    if doc is not None and is_complete_login(doc):
        try:
            ctx.accounts.save("antigravity", doc, agy.identity(doc), source="recover")
        except Exception as exc:
            raise recovery.StillNeeded(exc, "The live Antigravity sign-in could not be saved.") from None
        return
    try:
        ctx.vault.quarantine(tag, raw_bytes)
    except Exception as exc:
        raise recovery.StillNeeded(exc, "The live Antigravity sign-in could not be backed up.") from None


def _save_or_quarantine_live(ctx, agy) -> tuple[str | None, bytes | None]:
    """Independently reads and preserves BOTH Keychain and fallback file credentials before any write."""
    kc_raw = None
    if agy.store.use_keychain:
        try:
            kc_raw = agy.store.read_keychain_raw()
        except DeckError as exc:
            raise recovery.StillNeeded(exc, str(exc)) from None
        if kc_raw is not None:
            _keep_one_store(ctx, agy, "keychain", kc_raw)
    file_raw = _read_file_for_recovery(agy)
    if file_raw is not None:
        _keep_one_store(ctx, agy, "file", file_raw)
    return kc_raw, file_raw


def _best_outgoing_doc(ctx, tx, before_doc):
    """Returns (row, freshest_complete_doc) for the outgoing account, preferring whichever copy is fresher."""
    outgoing = tx.doc.get("outgoing") or (identity_key(before_doc) if before_doc else None)
    row = ctx.store.find("antigravity", outgoing) if outgoing else None
    vault_doc = None
    if row is not None and not is_frozen(row):
        try:
            candidate = ctx.vault.get(row["id"])
            if is_complete_login(candidate) and identity_key(candidate) == outgoing:
                vault_doc = candidate
        except DeckError:
            vault_doc = None
    before_ok = before_doc if (before_doc is not None and is_complete_login(before_doc)) else None
    if vault_doc is not None and before_ok is not None:
        chosen = before_ok if freshness(before_ok) > freshness(vault_doc) else vault_doc
        return row, chosen
    return row, vault_doc or before_ok


def _ensure_live_unchanged(ctx, agy, snap_kc: str | None, snap_file: bytes | None) -> None:
    """Re-checks processes and both live stores right before overwriting so concurrent changes are never lost."""
    if processes(ctx)[1].pairs:
        raise recovery.StillNeeded(DeckError("Close your Antigravity sessions, then try again.", "busy"),
                                   "Antigravity started while recovering. Close it and press Recover again.")
    try:
        now_kc = agy.store.read_keychain_raw() if agy.store.use_keychain else None
    except DeckError as exc:
        raise recovery.StillNeeded(exc, str(exc)) from None
    now_file = _read_file_for_recovery(agy)
    if now_kc != snap_kc or now_file != snap_file:
        raise recovery.StillNeeded(DeckError("Antigravity's live sign-in changed during recovery.", "identity"),
                                   "Antigravity's sign-in changed while recovering. Press Recover again.")


def _unlink_best_effort(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        diagnostics.log("antigravity.recover_unlink_failed", "warning", detail=str(exc))


def _restore_target(ctx, tx, agy, use_kc, before_raw, before_doc, snap_kc, snap_file):
    """Restores the outgoing account cleanly across Keychain and file stores after verifying live stability."""
    row, restored_doc = _best_outgoing_doc(ctx, tx, before_doc)
    _ensure_live_unchanged(ctx, agy, snap_kc, snap_file)
    changes = tx.doc.get("changes") or []
    try:
        if use_kc:
            if restored_doc is not None:
                agy.store.write_keychain_raw(encode_keyring(restored_doc))
            elif isinstance(before_raw, str):
                agy.store.write_keychain_raw(before_raw)
            else:
                agy.store.clear_keychain()
                if changes and changes[0].get("before") is not None:
                    atomic_write(agy.token_path, base64.b64decode(changes[0]["before"], validate=True))
                elif snap_file is not None:
                    _unlink_best_effort(agy.token_path)
            if (restored_doc is not None or isinstance(before_raw, str)) and changes and changes[0].get("after") is None:
                _unlink_best_effort(agy.token_path)
        else:
            if agy.store.use_keychain and snap_kc is not None:
                agy.store.clear_keychain()
            if restored_doc is not None:
                atomic_write(agy.token_path, json_bytes(restored_doc))
            elif before_raw is not None:
                atomic_write(agy.token_path, before_raw)
            else:
                _unlink_best_effort(agy.token_path)
    except Exception as exc:
        raise recovery.StillNeeded(exc, "Antigravity's previous sign-in could not be written back.") from None
    if row is not None and restored_doc is not None:
        return f"Antigravity is back on {row['label']}."
    if restored_doc is not None or before_raw is not None:
        return "Antigravity is back to its previous sign-in."
    return "Antigravity is signed out again."


def settle_antigravity(ctx, tx) -> str:
    """Settles one interrupted Antigravity switch (Keychain or file), preserving all live credentials."""
    if processes(ctx)[1].pairs:
        raise DeckError("Close your Antigravity sessions, then try again.", "busy")
    if (not tx.doc.get("changes") and not tx.doc.get("keychain_changes")) or tx.doc.get("purpose") == "recover":
        tx.close()
        return recovery.NOTHING_TO_UNDO
    agy = ctx.antigravity
    snap_kc, snap_file = _save_or_quarantine_live(ctx, agy)
    use_kc, before_raw, before_doc = _decode_before(tx)
    sentence = _restore_target(ctx, tx, agy, use_kc, before_raw, before_doc, snap_kc, snap_file)
    tx.close()
    return sentence


class AntigravitySwitch(FileSwitch):
    client = "Antigravity"

    @property
    def adapter(self):
        return self.ctx.antigravity

    def login_file(self):
        return login_file(self.ctx)

    def settle_tx(self, tx):
        return settle_antigravity(self.ctx, tx)

    def wait(self, stack):
        ctx = self.ctx
        self.sessions_closed(lambda: processes(ctx),
                             lambda: plan_antigravity_switch(ctx, self.account, ignore_op=self.id))
        self.set_phase("saving", "Waiting for an Antigravity usage check to finish…", cancellable=False)
        hold_provider_reads(ctx, "antigravity", BUSY_READ, stack)
        if time.time() >= self.token.expires:
            raise DeckError("The switch confirmation expired. Review it again.", "stale_plan")
        self.checkpoint()

    def save(self):
        ctx = self.ctx
        ctx.antigravity.validate_switchable()
        live = ctx.antigravity.live_document()
        if ctx.engine.active_identity["antigravity"] is not None and is_complete_login(live):
            ctx.accounts.capture("antigravity", owner="v2")
        elif live is not None:
            self.note(INCOMPLETE_NOTE, status="skipped")
        # If Keychain holds the active login and a fallback token file also exists, preserve the file first.
        if ctx.antigravity.store.use_keychain and ctx.antigravity.store.read_keychain_raw() is not None:
            file_raw = ctx.antigravity.store.read_file_raw()
            if file_raw is not None:
                _keep_one_store(ctx, ctx.antigravity, "file", file_raw, tag="antigravity-fallback")

    def _restore(self):
        ctx = self.ctx
        if time.time() >= self.token.expires:
            raise DeckError("The switch confirmation expired. Review it again.", "stale_plan")
        # Re-capture the outgoing live credential if it renewed between save() and write().
        outgoing = self.claimed.entry["identity"]
        if outgoing is not None:
            live = ctx.antigravity.live_document()
            if is_complete_login(live) and identity_key(live) == outgoing:
                ctx.accounts.capture("antigravity", owner="v2")
        return super()._restore()

    def verify(self, profile):
        ctx = self.ctx
        target_id = self.target["identity"]
        if ctx.antigravity.active_identity(fresh=True).identity != target_id:
            raise DeckError("Antigravity did not keep the selected sign-in.", "identity")
        reading = ctx.antigravity.usage(live=True, account=self.account)
        if getattr(reading.error, "kind", None) in ("identity", "refresh_rejected"):
            self.report.update(verified="failed", verify_reason="Google rejected the selected sign-in.")
            raise DeckError("The selected Antigravity sign-in could not be verified. Sign in again with Add Account.",
                            "reauth_required")
        # Re-verify live identity AFTER the helper ran so a mid-verify sign-in change never commits as target.
        live_after = ctx.antigravity.live_document()
        if not is_complete_login(live_after) or identity_key(live_after) != target_id:
            if is_complete_login(live_after):
                ctx.accounts.save("antigravity", live_after, ctx.antigravity.identity(live_after), source="live")
            raise DeckError("Antigravity's active sign-in changed during verification.", "identity")
        ctx.accounts.keep_live_antigravity(self.account, target_id)
        verified = self.confirmed(reading, "Antigravity could not report usage right now; the local sign-in matches.")
        if reading.usage is not None:
            readings.record(ctx.store, self.account, reading.usage)
        return verified


def recover_pending(ctx):
    engine = ctx.engine
    if engine.read_only:
        raise DeckError("Antigravity sign-ins are read-only.", "read_only")
    with provider_reads_held(ctx, "antigravity", BUSY_READ):
        return recovery.summary(recovery.press(engine, "antigravity", lambda tx: settle_antigravity(ctx, tx)))


def _login_op(ctx, name):
    engine = ctx.engine
    if name == "add":
        flow = Enrollment(ctx)
        engine.login = {"provider": "antigravity", "started": ctx.clock(), "url": flow.url,
                        "user_code": None, "_flow": flow}
        engine.closers.append(flow.close)
        return "Sign in to Antigravity in the new window, then choose Save Sign-In. Your current account stays in place."
    flow = (engine.login or {}).get("_flow")
    if flow is None or (engine.login or {}).get("provider") != "antigravity":
        raise DeckError("No Antigravity sign-in is waiting.", "invalid")
    if name == "finish-login":
        flow.save()
    still_open = not flow.close()
    engine.login = None
    if name == "finish-login":
        return ("Antigravity account saved. Close the Antigravity terminal window to finish."
                if still_open else "Antigravity account saved.")
    return ("Sign-in cancelled. Close the Antigravity terminal window to finish."
            if still_open else "Sign-in cancelled.")


def dispatch(engine, name, body):
    ctx = context(engine)
    account = body.get("id")
    if name == "switch-plan":
        return {"plan": plan_antigravity_switch(ctx, account, body.get("purpose", "switch"))}
    if name == "recover":
        claimed = claim(ctx, "recover", body, provider="antigravity", build=build_plan)
        return submit(ctx, claimed, QuickOp("recover", lambda: recover_pending(ctx), provider="antigravity",
                                            message="Recovering Antigravity…",
                                            step=("recover", "Restoring the previous sign-in")))
    if name in ("add", "finish-login", "cancel-login"):
        claimed = claim(ctx, name, body, provider="antigravity", build=build_plan)
        return submit(ctx, claimed, QuickOp(name, lambda: _login_op(ctx, name), provider="antigravity",
                                            message="Updating the Antigravity sign-in…",
                                            step=("login", "Antigravity sign-in")))
    if name in ("switch", "capture"):
        claimed = claim(ctx, name, body, account=account if name == "switch" else None,
                        provider="antigravity", build=build_plan)
        if name == "switch":
            return submit(ctx, claimed, AntigravitySwitch(ctx, claimed, engine.store.account(account)))
        def capture():
            with provider_reads_held(ctx, "antigravity", BUSY_READ):
                ctx.accounts.capture("antigravity", label=body.get("label"), owner="v2")
            return "The current Antigravity account was saved."
        return submit(ctx, claimed, QuickOp("capture", capture, provider="antigravity",
                                            message="Saving Antigravity…", step=("capture", "Saving the sign-in")))
    raise DeckError("Sign in using Antigravity, then save the signed-in account here.", "unsupported")


class Enrollment:
    """Runs `agy` inside a private 0700 work folder with SSH_TTY set so the new Google OAuth login lands
    in `<work>/.gemini/antigravity-cli/antigravity-oauth-token` and leaves the live Keychain untouched."""

    def __init__(self, ctx):
        self.ctx, self.process, self.closed = ctx, None, False
        self.work = Path(ctx.paths.data_dir) / "work"
        self.work.mkdir(parents=True, exist_ok=True)
        self.home = Path(tempfile.mkdtemp(prefix="agy-login-", dir=self.work))
        os.chmod(self.home, 0o700)
        cfg = self.home / ".gemini" / "antigravity-cli"
        self.adapter = Antigravity(replace(ctx.paths, mode="synthetic", home=self.home, antigravity_config=cfg),
                                   ctx.procs)
        self.url = None
        if ctx.engine.mode == "demo":
            from .providers.fake import antigravity_auth
            email = f"agy-{secrets.token_hex(3)}@example.test"
            atomic_write(cfg / TOKEN_FILE, json_bytes(antigravity_auth(email, now=ctx.clock())))
            return
        try:
            exe = ctx.antigravity.command()[0]
            env = {"HOME": str(self.home), **AUTO_UPDATE_OFF, **ISOLATED_SSH}
            self.process = ctx.procs.launch_antigravity_login(
                exe, self.home, ctx.paths.home, env=env, remove_env=cleared_env(isolated=True),
            )
            if isinstance(self.process, dict):
                atomic_write(self.home / TERMINAL_MARKER, json_bytes(self.process))
        except BaseException:
            self.close()
            raise

    def exited(self) -> bool:
        proc = self.process
        if proc is None:
            return True
        if isinstance(proc, dict):
            return bool(self.ctx.procs.cli_enrollment_exited(proc))
        return proc.poll() is not None

    def save(self):
        proc = self.process
        if proc is not None and not isinstance(proc, dict) and proc.poll() is None:
            end = time.monotonic() + LOGIN_EXIT_WAIT
            while proc.poll() is None and time.monotonic() < end:
                if self.adapter.token_path.exists():
                    break
                time.sleep(0.1)
        if not self.adapter.token_path.exists():
            raise DeckError(NOT_SIGNED_IN, "login_needed")
        profile = self.adapter.current()
        info = self.adapter.identity(profile)
        self.ctx.accounts.save("antigravity", profile, info, source="login", owner="v2")

    def close(self) -> bool:
        """Stops a child helper if possible, saves/quarantines any token, and deletes `self.home` ONLY once
        the enrollment process has exited (returns True if cleaned up, False if left for later sweep)."""
        if self.closed:
            return not self.home.exists()
        self.closed = True
        proc = self.process
        if proc is not None and not isinstance(proc, dict):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(KILL_WAIT)
                except Exception:
                    proc.kill()
                    proc.wait(KILL_WAIT)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except (OSError, ValueError):
                    pass
        token = self.adapter.token_path
        if token.exists():
            try:
                profile = self.adapter.current()
                self.ctx.accounts.save("antigravity", profile, self.adapter.identity(profile),
                                       source="login", owner="v2")
            except Exception:
                self.ctx.vault.quarantine("antigravity-login", token.read_bytes())
        if not self.exited():
            return False
        facts_mac.remove_work_directory(self.home, self.work)
        return True
