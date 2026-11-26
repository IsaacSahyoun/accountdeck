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
import uuid

from . import diagnostics, readings, recovery, workfolders
from .accounts import ROTATING
from .core import DeckError, FrozenAccountError, atomic_write, digest, is_frozen, json_bytes
from .engine import antigravity_consumers
from .file_switch import FileSwitch, hold_provider_reads, provider_reads_held
from .platform import facts_mac
from .procs import ProcessSet
from .providers.antigravity import (
    AUTO_UPDATE_OFF, CONFLICT_MESSAGE, ISOLATED_SSH, MAX_TOKEN_BYTES, TOKEN_FILE, Antigravity, cleared_env,
    decode_keyring, encode_keyring, freshness, has_identity_conflict, identity_key, is_complete_login,
    read_regular_bytes, spent_mark, token_section,
)
from .rules import plan_current, plan_target
from .switching import DryRun, QuickOp, assemble, claim, context, note, register, submit

TERMINAL_MARKER = ".terminal-login.json"
LOGIN_EXIT_WAIT = 5.0
KILL_WAIT = 3.0
_UNREADABLE_FILE = object()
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
    "cancel-login": ["Stop the sign-in. A sign-in that already finished is still saved unless that account was removed."],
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
    skip_generic_id = False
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
        if purpose in ("switch", "capture"):
            live = ctx.antigravity.live_document()
            if has_identity_conflict(live):
                skip_generic_id = True
                raise DeckError(CONFLICT_MESSAGE, "identity")
            if purpose == "switch":
                if live is None:
                    warnings.append(note("signed_out", SIGNED_OUT_NOTE))
                elif not is_complete_login(live):
                    warnings.append(note("incomplete", INCOMPLETE_NOTE))
    except DeckError as exc:
        if exc.code == "unsupported":
            skip_generic_id = True
        blockers.append(note(exc.code, str(exc)))
    if not engine.identity_known["antigravity"] and purpose in ("switch", "capture") and not skip_generic_id:
        blockers.append(note("identity", "The current Antigravity sign-in cannot be identified. Nothing will change."))
    return blockers, warnings


def build_plan(ctx, account, purpose="switch", *, ignore_op=None):
    if purpose not in WILL:
        raise DeckError("That Antigravity action is unavailable.", "invalid")
    engine = ctx.engine
    if purpose == "switch" and is_frozen(engine.store.account(account)):
        raise DeckError("This account's sign-in belongs to another computer.", "read_only")
    engine.sense_active(fresh=True)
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
    """Returns (had_keychain, before_raw_or_bytes, before_doc, recorded_file_before) from `tx.doc`."""
    changes = tx.doc.get("changes") or []
    file_before = (base64.b64decode(changes[0]["before"], validate=True)
                   if changes and changes[0].get("before") is not None else None)
    kc = tx.doc.get("keychain_changes")
    if kc:
        raw = kc[0].get("before")
        doc = None
        if isinstance(raw, str):
            try:
                doc = decode_keyring(raw)
            except DeckError:
                doc = None
        return True, raw, doc, file_before
    doc = None
    if file_before is not None:
        try:
            parsed = json.loads(file_before.decode("utf-8-sig"))
            doc = parsed if isinstance(parsed, dict) else None
        except (ValueError, UnicodeDecodeError):
            doc = None
    return False, file_before, doc, file_before


def _read_file_for_recovery(agy, *, required: bool) -> bytes | None | object:
    """Reads fallback token file bytes safely (never following symlinks outside config), retrying mode 0600 on
    permission error. When `required` is False (Keychain holds the authoritative login), returns `_UNREADABLE_FILE`
    instead of permanently wedging Recover across all providers."""
    try:
        return agy.store.read_file_raw()
    except DeckError as exc:
        if exc.code != "safety":
            try:
                path = agy.store.check_token_path()
                os.chmod(path, 0o600)
                return agy.store.read_file_raw()
            except (DeckError, OSError):
                pass
        if required:
            state = f"Check Antigravity's token file ({agy.token_path}) and its permissions."
            raise recovery.StillNeeded(exc, state) from None
        return _UNREADABLE_FILE


def _parse_store_doc(kind: str, raw: str | bytes) -> dict | None:
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    try:
        doc = decode_keyring(raw) if kind == "keychain" else json.loads(raw_bytes.decode("utf-8-sig"))
        return doc if isinstance(doc, dict) else None
    except (DeckError, ValueError, UnicodeDecodeError):
        return None


def _vault_has_complete(ctx, account_id: str) -> bool:
    try:
        return is_complete_login(ctx.vault.get(account_id))
    except DeckError:
        return False


def _vault_holds_tokens(ctx, account_id: str, doc: dict) -> bool:
    try:
        stored = ctx.vault.get(account_id)
        return is_complete_login(stored) and token_section(stored) == token_section(doc)
    except DeckError:
        return False


def _preserve_store(ctx, agy, kind: str, raw: str | bytes, *, primary_doc: dict | None = None,
                    outgoing: str | None = None, secondary: bool = False, stale_fallback: bool = False,
                    in_recovery: bool = False, use_kc: bool = False, tag: str = "antigravity-recover") -> None:
    """Preserves one store without letting an inactive/stale fallback displace an authoritative Keychain or
    outgoing login, while still accepting a newer or only complete copy and quarantining anything declined."""
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    doc = _parse_store_doc(kind, raw)

    def fail(exc, msg):
        if in_recovery:
            raise recovery.StillNeeded(exc, msg) from None
        raise DeckError(msg, "vault") from None

    def quarantine():
        try:
            ctx.vault.quarantine(tag, raw_bytes)
        except Exception as exc:
            fail(exc, "The live Antigravity sign-in could not be backed up.")

    if not is_complete_login(doc):
        quarantine()
        return
    ident = identity_key(doc)
    existing = ctx.store.find("antigravity", ident)
    if secondary:
        if (kind == "file" and in_recovery and use_kc and outgoing and ident == outgoing
                and not agy.store.fits_keychain(encode_keyring(doc))):
            quarantine()
            return
        primary_ident = identity_key(primary_doc) if is_complete_login(primary_doc) else None
        if primary_ident and ident == primary_ident:
            if token_section(doc) == token_section(primary_doc):
                return
            if not in_recovery or stale_fallback or not (outgoing and ident == outgoing):
                quarantine()
                return
        if stale_fallback and outgoing and ident == outgoing and existing is not None:
            try:
                has_complete = _vault_has_complete(ctx, existing["id"])
                holds_same = has_complete and _vault_holds_tokens(ctx, existing["id"], doc)
            except Exception as exc:
                fail(exc, "The live Antigravity sign-in backup could not be verified.")
            if has_complete:
                if not holds_same:
                    quarantine()
                return
        if existing is None:
            try:
                ctx.accounts.save("antigravity", doc, agy.identity(doc),
                                  source="recover" if in_recovery else "capture", owner="v2")
            except Exception as exc:
                fail(exc, "The fallback Antigravity sign-in could not be saved.")
            return
        if is_frozen(existing):
            quarantine()
            return
        try:
            with ctx.accounts._locked(existing["id"]):
                stored = ctx.accounts._put_rotating("antigravity", existing["id"], doc, "probe")
        except Exception as exc:
            fail(exc, "The fallback Antigravity sign-in could not be saved.")
            return
        if stored != "accepted":
            quarantine()
        return
    if is_frozen(existing):
        quarantine()
        return
    try:
        ctx.accounts.save("antigravity", doc, agy.identity(doc),
                          source="recover" if in_recovery else "capture", owner="v2")
    except Exception as exc:
        fail(exc, "The live Antigravity sign-in could not be saved.")
    if in_recovery and existing is not None:
        try:
            holds = _vault_holds_tokens(ctx, existing["id"], doc)
        except Exception as exc:
            fail(exc, "The live Antigravity sign-in backup could not be verified.")
        if not holds:
            quarantine()


def _save_or_quarantine_live(ctx, agy, *, file_required: bool, outgoing: str | None = None,
                             recorded_file_before: bytes | None = None,
                             use_kc: bool = False) -> tuple[str | None, bytes | None | object]:
    """Independently reads and preserves BOTH Keychain and fallback file credentials before any write."""
    kc_raw, kc_doc = None, None
    if agy.store.use_keychain:
        try:
            kc_raw = agy.store.read_keychain_raw()
        except DeckError as exc:
            raise recovery.StillNeeded(exc, "Unlock the macOS login Keychain.") from None
        if kc_raw is not None:
            kc_doc = _parse_store_doc("keychain", kc_raw)
            _preserve_store(ctx, agy, "keychain", kc_raw, outgoing=outgoing, secondary=False,
                            in_recovery=True, use_kc=use_kc)
    file_raw = _read_file_for_recovery(agy, required=file_required)
    if file_raw not in (None, _UNREADABLE_FILE):
        stale_fb = bool(use_kc and recorded_file_before is not None and file_raw == recorded_file_before)
        _preserve_store(ctx, agy, "file", file_raw, primary_doc=kc_doc, outgoing=outgoing,
                        secondary=(kc_raw is not None or stale_fb), stale_fallback=stale_fb,
                        in_recovery=True, use_kc=use_kc)
    return kc_raw, file_raw


def _best_outgoing_doc(ctx, tx, agy, before_doc, *, use_kc: bool = False):
    """Returns (row, freshest_complete_doc, rejected) for the outgoing account, rejecting mismatched, conflicting
    or spent copies and preferring a copy that fits the target store's safe size limit."""
    recorded_out = tx.doc.get("outgoing")
    outgoing = recorded_out or (identity_key(before_doc) if is_complete_login(before_doc) else None)
    rejected = False
    if has_identity_conflict(before_doc) or (
            recorded_out and is_complete_login(before_doc) and identity_key(before_doc) != recorded_out):
        _preserve_store(ctx, agy, "file", json_bytes(before_doc), outgoing=outgoing, secondary=True,
                        in_recovery=True, use_kc=use_kc)
        before_doc = None
        rejected = True
    row = ctx.store.find("antigravity", outgoing) if outgoing else None
    vault_doc = None
    if row is not None and not is_frozen(row):
        try:
            candidate = ctx.vault.get(row["id"])
            if is_complete_login(candidate) and identity_key(candidate) == outgoing:
                vault_doc = candidate
        except DeckError:
            vault_doc = None
        except OSError as exc:
            raise recovery.StillNeeded(exc, "The saved Antigravity sign-in could not be read.") from None
    spent = set((row["flags"] if row else {}).get(ROTATING["antigravity"][1], []))
    before_ok = None
    if is_complete_login(before_doc) and identity_key(before_doc) == outgoing:
        if spent_mark(before_doc) in spent:
            rejected = True
        else:
            before_ok = before_doc
    if vault_doc is not None and before_ok is not None:
        if use_kc:
            v_fits = agy.store.fits_keychain(encode_keyring(vault_doc))
            b_fits = agy.store.fits_keychain(encode_keyring(before_ok))
        else:
            v_fits = len(json_bytes(vault_doc)) <= MAX_TOKEN_BYTES
            b_fits = len(json_bytes(before_ok)) <= MAX_TOKEN_BYTES
        if v_fits != b_fits:
            return row, (vault_doc if v_fits else before_ok), rejected
        chosen = before_ok if freshness(before_ok) > freshness(vault_doc) else vault_doc
        return row, chosen, rejected
    return row, (vault_doc or before_ok), rejected


def _ensure_live_unchanged(ctx, agy, snap_kc: str | None, snap_file, *, file_required: bool) -> None:
    """Re-checks processes and both live stores right before overwriting so concurrent changes are never lost."""
    if processes(ctx)[1].pairs:
        raise recovery.StillNeeded(DeckError("Antigravity started while recovering.", "busy"), "Close it first.")
    try:
        now_kc = agy.store.read_keychain_raw() if agy.store.use_keychain else None
    except DeckError as exc:
        raise recovery.StillNeeded(exc, "Unlock the macOS login Keychain.") from None
    now_file = _read_file_for_recovery(agy, required=file_required)
    if now_kc != snap_kc or now_file != snap_file:
        raise recovery.StillNeeded(DeckError("Antigravity's live sign-in changed during recovery.", "identity"),
                                   "Review the active account.")


def _check_kc_unchanged(agy, snap_kc: str | None) -> None:
    """Re-reads Keychain at the mutation boundary so a concurrent sign-in is never deleted or missed."""
    if agy.store.use_keychain and agy.store.read_keychain_raw() != snap_kc:
        raise recovery.StillNeeded(DeckError("Antigravity's live sign-in changed during recovery.", "identity"),
                                   "Review the active account.")


def _verify_file_boundary(agy, snap_file) -> None:
    """Re-checks the fallback file right at the write/unlink boundary so replacement bytes are never lost."""
    try:
        now_file = agy.store.read_file_raw()
    except DeckError as exc:
        state = f"Check Antigravity's token file ({agy.token_path}) and its permissions."
        raise recovery.StillNeeded(exc, state) from None
    if now_file != snap_file:
        raise recovery.StillNeeded(DeckError("Antigravity's token file changed during recovery.", "identity"),
                                   "Review the active account.")


def _check_no_agy_running(ctx) -> None:
    if processes(ctx)[1].pairs:
        raise recovery.StillNeeded(DeckError("Antigravity started while recovering.", "busy"), "Close it first.")


def _before_kc_mutate(ctx, agy, snap_kc: str | None) -> None:
    """Runs two passes of process-scan -> Keychain-compare right before a Keychain write or delete so neither
    an agy started during a blocking first Keychain read nor a fresh Keychain login arriving during the final
    process scan is silently overwritten or deleted."""
    for _ in range(2):
        _check_no_agy_running(ctx)
        _check_kc_unchanged(agy, snap_kc)


def _before_recover_replace(ctx, agy, snap_file, expected_kc: str | None) -> None:
    """Runs two passes of process-scan -> Keychain-compare -> file-boundary check right before
    os.replace/unlink so neither an agy started during Keychain lookup nor a quick write during ps is lost."""
    for _ in range(2):
        _check_no_agy_running(ctx)
        _check_kc_unchanged(agy, expected_kc)
        _verify_file_boundary(agy, snap_file)


def _unlink_best_effort(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        diagnostics.log("antigravity.recover_unlink_failed", "warning", detail=str(exc))
        return False


def _reconcile_keychain_fallback(ctx, agy, recorded_file_before: bytes | None, snap_file,
                                 *, outgoing: str | None = None, spent: set[str] | None = None,
                                 expected_kc: str | None = None) -> None:
    if snap_file is _UNREADABLE_FILE:
        ctx.engine.notice(f"Antigravity's fallback file ({agy.token_path}) could not be read and was left untouched.",
                          "warning")
        return
    if snap_file is not None and snap_file != recorded_file_before and outgoing:
        snap_doc = _parse_store_doc("file", snap_file)
        if (is_complete_login(snap_doc) and identity_key(snap_doc) == outgoing
                and spent_mark(snap_doc) not in (spent or ())):
            _verify_file_boundary(agy, snap_file)
            return
    conflicting_recorded = (
        recorded_file_before is not None
        and has_identity_conflict(_parse_store_doc("file", recorded_file_before))
    )
    if conflicting_recorded:
        if snap_file is not None:
            _before_recover_replace(ctx, agy, snap_file, expected_kc)
        else:
            _verify_file_boundary(agy, None)
        ctx.vault.quarantine("antigravity-recover", recorded_file_before)
        if snap_file is not None:
            _before_recover_replace(ctx, agy, snap_file, expected_kc)
            if not _unlink_best_effort(agy.token_path):
                ctx.engine.notice(f"Antigravity's extra fallback file ({agy.token_path}) could not be removed.",
                                  "warning")
        else:
            _verify_file_boundary(agy, None)
        ctx.engine.notice(
            "Antigravity's interrupted switch record held a fallback file with conflicting account emails; "
            "it was quarantined instead of restored.", "warning")
        return
    if recorded_file_before is not None:
        if snap_file != recorded_file_before:
            atomic_write(agy.token_path, recorded_file_before,
                         before_replace=lambda: _before_recover_replace(ctx, agy, snap_file, expected_kc))
        else:
            _verify_file_boundary(agy, snap_file)
        return
    if snap_file is not None:
        _before_recover_replace(ctx, agy, snap_file, expected_kc)
        if not _unlink_best_effort(agy.token_path):
            ctx.engine.notice(f"Antigravity's extra fallback file ({agy.token_path}) could not be removed.", "warning")
    else:
        _verify_file_boundary(agy, None)


def _live_oversized_outgoing(agy, outgoing: str | None, spent: set[str], snap_kc: str | None,
                             snap_file, restored_doc) -> str | None:
    """Checks whether the live primary store already holds an authoritative complete unspent login for `outgoing`
    that should be kept (identical Keychain tokens, or oversized live primary at least as fresh as `restored_doc`)."""
    if not outgoing:
        return None
    if isinstance(snap_kc, str):
        snap_doc = _parse_store_doc("keychain", snap_kc)
        if is_complete_login(snap_doc) and identity_key(snap_doc) == outgoing and spent_mark(snap_doc) not in spent:
            if restored_doc is not None and token_section(snap_doc) == token_section(restored_doc):
                return "keep_kc"
            if not agy.store.fits_keychain(snap_kc) and (
                    restored_doc is None or freshness(snap_doc) >= freshness(restored_doc)):
                return "keep_kc"
    elif isinstance(snap_file, bytes):
        file_doc = _parse_store_doc("file", snap_file)
        if (is_complete_login(file_doc) and identity_key(file_doc) == outgoing
                and spent_mark(file_doc) not in spent and not agy.store.fits_keychain(encode_keyring(file_doc))
                and (restored_doc is None or freshness(file_doc) >= freshness(restored_doc))):
            return "keep_file_oversized"
    return None


def _switch_wrote_keychain(tx, snap_kc: str | None, snap_doc) -> bool:
    if snap_kc is None:
        return False
    kc_change = (tx.doc.get("keychain_changes") or [{}])[0]
    recorded_after = kc_change.get("after")
    if isinstance(recorded_after, str) and len(recorded_after) == 64 and digest(snap_kc.encode("utf-8")) == recorded_after:
        return True
    recorded_after_refresh = kc_change.get("after_refresh")
    recorded_target = tx.doc.get("target")
    if not (isinstance(recorded_after_refresh, str) and len(recorded_after_refresh) == 64
            and is_complete_login(snap_doc)
            and (not recorded_target or identity_key(snap_doc) == recorded_target)):
        return False
    live_refresh = token_section(snap_doc).get("refresh_token")
    return isinstance(live_refresh, str) and bool(live_refresh) and digest(live_refresh.encode("utf-8")) == recorded_after_refresh


def _unrecorded_fallback_outcome(ctx, snap_file: bytes, *, cleared_kc: bool) -> str:
    complete = is_complete_login(_parse_store_doc("file", snap_file))
    if not cleared_kc:
        if complete:
            return "Antigravity kept your current sign-in."
        ctx.engine.notice(
            "Antigravity's token file on disk is not a complete OAuth sign-in and was left untouched; "
            "check the active account.", "warning")
        return "Antigravity left the token file on disk untouched."
    if complete:
        ctx.engine.notice(
            "AccountDeck removed the sign-in from the interrupted switch; Antigravity now uses the existing "
            "sign-in on disk. Check the active account.", "info")
        return "Antigravity now uses the sign-in on disk."
    ctx.engine.notice(
        "AccountDeck removed the sign-in from the interrupted switch and left the non-OAuth or incomplete "
        "token file on disk untouched; check the active account.", "warning")
    return "AccountDeck removed the interrupted switch sign-in and left the file on disk untouched."


def _signed_out_restore(ctx, tx, agy, recorded_file_before, snap_kc, snap_file) -> str:
    """Restores a signed-out Keychain switch record, clearing only a Keychain value whose digest or refresh-token
    digest proves the interrupted switch wrote it and leaving any unrecorded fallback file intact."""
    snap_doc = _parse_store_doc("keychain", snap_kc) if isinstance(snap_kc, str) else None
    wrote_kc = _switch_wrote_keychain(tx, snap_kc, snap_doc)
    if snap_kc is not None and not wrote_kc:
        _check_kc_unchanged(agy, snap_kc)
        recorded_target = tx.doc.get("target")
        if recorded_target and is_complete_login(snap_doc) and identity_key(snap_doc) == recorded_target:
            ctx.engine.notice(
                "Antigravity is signed in as the target account with different credentials than the interrupted "
                "switch recorded; AccountDeck preserved and kept it. Sign out or switch in Antigravity if you wanted "
                "it signed out.", "warning")
            return "Antigravity kept the target sign-in."
        if not is_complete_login(snap_doc):
            ctx.engine.notice(
                "Antigravity's Keychain sign-in is not a complete OAuth sign-in and was kept untouched; "
                "check the active account.", "warning")
            return "Antigravity kept the Keychain entry untouched."
        ctx.engine.notice(
            "Antigravity's current sign-in differs from the interrupted switch and was kept.", "info")
        return "Antigravity kept your current sign-in."
    if snap_kc is None and recorded_file_before is None and snap_file is not None:
        _check_kc_unchanged(agy, None)
        _verify_file_boundary(agy, snap_file)
        _check_no_agy_running(ctx)
        return _unrecorded_fallback_outcome(ctx, snap_file, cleared_kc=bool(tx.doc.get("cleared_kc")))
    if snap_kc is not None:
        _before_kc_mutate(ctx, agy, snap_kc)
        agy.store.clear_keychain()
        try:
            tx.doc["cleared_kc"] = True
            tx.save()
        except Exception:
            pass
        _check_no_agy_running(ctx)
    else:
        _check_kc_unchanged(agy, None)
    restored_file = False
    if recorded_file_before is not None:
        if has_identity_conflict(_parse_store_doc("file", recorded_file_before)):
            if snap_file is not None:
                _before_recover_replace(ctx, agy, snap_file, None)
            else:
                _verify_file_boundary(agy, None)
            ctx.vault.quarantine("antigravity-recover", recorded_file_before)
            if snap_file is not None:
                _before_recover_replace(ctx, agy, snap_file, None)
                agy.token_path.unlink(missing_ok=True)
            else:
                _verify_file_boundary(agy, None)
            ctx.engine.notice(
                "Antigravity's interrupted switch record held a fallback file with conflicting account "
                "emails; it was quarantined instead of restored.", "warning")
        else:
            if snap_file != recorded_file_before:
                atomic_write(agy.token_path, recorded_file_before,
                             before_replace=lambda: _before_recover_replace(ctx, agy, snap_file, None))
            else:
                _verify_file_boundary(agy, snap_file)
            restored_file = True
    else:
        _verify_file_boundary(agy, snap_file)
    _check_kc_unchanged(agy, None)
    _check_no_agy_running(ctx)
    if restored_file:
        return "Antigravity is back to its previous sign-in."
    if recorded_file_before is None and snap_file is not None:
        return _unrecorded_fallback_outcome(ctx, snap_file, cleared_kc=True)
    return "Antigravity is signed out again."


def _restore_target(ctx, tx, agy, use_kc, before_raw, before_doc, recorded_file_before, snap_kc, snap_file):
    """Restores the outgoing account cleanly across Keychain and file stores after verifying live stability."""
    row, restored_doc, rejected = _best_outgoing_doc(ctx, tx, agy, before_doc, use_kc=use_kc)
    if restored_doc is None and rejected:
        raise DeckError("Antigravity's interrupted switch record holds a spent or mismatched sign-in and cannot be "
                        "restored.", "identity")
    outgoing = tx.doc.get("outgoing") or (identity_key(restored_doc) if is_complete_login(restored_doc) else None)
    restoring_kc_login = bool(use_kc and (restored_doc is not None or isinstance(before_raw, str)))
    _ensure_live_unchanged(ctx, agy, snap_kc, snap_file, file_required=not restoring_kc_login)
    spent = set((row["flags"] if row else {}).get(ROTATING["antigravity"][1], []))
    kc_val, file_payload = None, None
    if restoring_kc_login:
        live_keep = _live_oversized_outgoing(agy, outgoing, spent, snap_kc, snap_file, restored_doc)
        if live_keep == "keep_file_oversized":
            msg = ("Antigravity's current file sign-in is too large for a safe keychain write, so AccountDeck "
                   "kept it in place without writing to Keychain. Check the active account.")
            ctx.engine.notice(msg, "warning")
            raise DeckError(msg, "unsupported")
        kc_val = snap_kc if live_keep == "keep_kc" else (
            encode_keyring(restored_doc) if restored_doc is not None else before_raw
        )
        if kc_val != snap_kc and not agy.store.fits_keychain(kc_val):
            msg = ("Antigravity's saved sign-in is too large for a safe keychain write and cannot be restored "
                   "automatically. Sign in directly with agy in Terminal.")
            ctx.engine.notice(msg, "warning")
            raise DeckError(msg, "unsupported")
    elif not use_kc:
        file_payload = json_bytes(restored_doc) if restored_doc is not None else before_raw
        if file_payload is not None and len(file_payload) > MAX_TOKEN_BYTES:
            msg = ("Antigravity's saved sign-in is too large to write safely and cannot be restored "
                   "automatically. Sign in directly with agy in Terminal.")
            ctx.engine.notice(msg, "warning")
            raise DeckError(msg, "unsupported")
    try:
        if use_kc:
            if restoring_kc_login:
                if kc_val != snap_kc:
                    _before_kc_mutate(ctx, agy, snap_kc)
                    agy.store.write_keychain_raw(kc_val, replace=(snap_kc is not None))
                    _check_no_agy_running(ctx)
                else:
                    _check_kc_unchanged(agy, snap_kc)
                _reconcile_keychain_fallback(ctx, agy, recorded_file_before, snap_file,
                                             outgoing=outgoing, spent=spent, expected_kc=kc_val)
                _check_kc_unchanged(agy, kc_val)
                _check_no_agy_running(ctx)
            else:
                return _signed_out_restore(ctx, tx, agy, recorded_file_before, snap_kc, snap_file)
        else:
            if agy.store.use_keychain and snap_kc is not None:
                _before_kc_mutate(ctx, agy, snap_kc)
                agy.store.clear_keychain()
                _check_no_agy_running(ctx)
            else:
                _check_kc_unchanged(agy, snap_kc)
            _verify_file_boundary(agy, snap_file)
            if file_payload is not None:
                atomic_write(agy.token_path, file_payload,
                             before_replace=lambda: _before_recover_replace(ctx, agy, snap_file, None))
            elif snap_file is not None:
                _before_recover_replace(ctx, agy, snap_file, None)
                agy.token_path.unlink(missing_ok=True)
            _check_kc_unchanged(agy, None)
            _check_no_agy_running(ctx)
    except recovery.StillNeeded:
        raise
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
    use_kc, before_raw, before_doc, recorded_file_before = _decode_before(tx)
    file_required = not (use_kc and (before_doc is not None or isinstance(before_raw, str)))
    snap_kc, snap_file = _save_or_quarantine_live(
        ctx, agy, file_required=file_required, outgoing=tx.doc.get("outgoing"),
        recorded_file_before=recorded_file_before, use_kc=use_kc,
    )
    sentence = _restore_target(ctx, tx, agy, use_kc, before_raw, before_doc, recorded_file_before, snap_kc, snap_file)
    tx.close()
    return sentence


class AntigravitySwitch(FileSwitch):
    client = "Antigravity"

    def __init__(self, ctx, claimed, target):
        super().__init__(ctx, claimed, target)
        self._wrote = False
        self._preserved_fallback = None
        self._captured_primary = None
        self._writing_profile = None

    @property
    def adapter(self):
        return self.ctx.antigravity

    def login_file(self):
        return login_file(self.ctx)

    def settle_tx(self, tx):
        if not self._wrote:
            tx.close()
            return recovery.NOTHING_TO_UNDO
        return settle_antigravity(self.ctx, tx)

    def live_identity(self):
        return self.ctx.antigravity.active_identity(fresh=True)

    def _check_consent(self):
        if time.time() >= self.token.expires:
            raise DeckError("The switch confirmation expired. Review it again.", "stale_plan")

    def _check_no_sessions(self):
        if processes(self.ctx)[1].pairs:
            raise DeckError("Close your Antigravity sessions, then try again.", "busy")

    def _check_before_mutate(self):
        self._check_consent()
        self._check_no_sessions()

    def _mark_wrote(self):
        self._wrote = True

    def _unmark_wrote(self):
        self._wrote = False

    def _preserve_primary_bytes(self, kind: str, raw: str | bytes) -> None:
        if raw == self._captured_primary:
            return
        doc = _parse_store_doc(kind, raw)
        outgoing = self.claimed.entry["identity"]
        if outgoing is not None and is_complete_login(doc) and identity_key(doc) == outgoing:
            existing = self.ctx.store.find("antigravity", outgoing)
            self.ctx.accounts.save("antigravity", doc, self.ctx.antigravity.identity(doc),
                                   source="live", owner="v2")
            if existing is not None and not _vault_holds_tokens(self.ctx, existing["id"], doc):
                raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
                self.ctx.vault.quarantine("antigravity-primary", raw_bytes)
            self._captured_primary = raw

    def _preserve_fallback_bytes(self, file_raw: bytes, *, primary_raw=None,
                                 during_write: bool = False) -> None:
        key = (file_raw, primary_raw)
        if key == self._preserved_fallback:
            return
        ctx = self.ctx
        primary_doc = _parse_store_doc("keychain", primary_raw) if isinstance(primary_raw, str) else None
        _preserve_store(ctx, ctx.antigravity, "file", file_raw, primary_doc=primary_doc,
                        outgoing=self.claimed.entry["identity"], secondary=True,
                        stale_fallback=False, in_recovery=False, tag="antigravity-fallback")
        self._preserved_fallback = key
        if during_write and self._writing_profile is not None:
            fb_doc = _parse_store_doc("file", file_raw)
            if (is_complete_login(fb_doc) and identity_key(fb_doc) == self.target["identity"]
                    and not _vault_holds_tokens(ctx, self.account, self._writing_profile)):
                raise DeckError("The selected Antigravity sign-in changed. Review it again.", "identity")

    def write_profile(self, profile, tx):
        self._wrote = False
        self._writing_profile = profile
        self.ctx.antigravity.restore(
            profile, tx, expected_outgoing=self.claimed.entry["identity"],
            before_mutate=self._check_before_mutate,
            before_rollback=self._check_no_sessions,
            check_consent=self._check_consent,
            preserve_primary=self._preserve_primary_bytes,
            preserve_fallback=lambda fb, primary_raw=None: self._preserve_fallback_bytes(
                fb, primary_raw=primary_raw, during_write=True),
            mark_write=self._mark_wrote,
            unmark_write=self._unmark_wrote,
        )

    def wait(self, stack):
        ctx = self.ctx
        self.sessions_closed(lambda: processes(ctx),
                             lambda: plan_antigravity_switch(ctx, self.account, ignore_op=self.id))
        self.set_phase("saving", "Waiting for an Antigravity usage check to finish…", cancellable=False)
        hold_provider_reads(ctx, "antigravity", BUSY_READ, stack)
        self._check_consent()
        self.checkpoint()

    def _preserve_fallback(self):
        ctx = self.ctx
        if ctx.antigravity.store.use_keychain:
            kc_raw = ctx.antigravity.store.read_keychain_raw()
            if kc_raw is not None:
                file_raw = ctx.antigravity.store.read_file_raw()
                if file_raw is not None:
                    self._preserve_fallback_bytes(file_raw, primary_raw=kc_raw)

    def save(self):
        ctx = self.ctx
        ctx.antigravity.validate_switchable()
        live = ctx.antigravity.live_document()
        if ctx.engine.active_identity["antigravity"] is not None and is_complete_login(live):
            ctx.accounts.capture("antigravity", owner="v2")
        elif live is not None:
            self.note(INCOMPLETE_NOTE, status="skipped")
        self._preserve_fallback()

    def _restore(self):
        ctx = self.ctx
        self._check_consent()
        # Re-capture the outgoing live credential and preserve any fallback before reading target from vault.
        live = ctx.antigravity.live_document()
        outgoing = self.claimed.entry["identity"]
        if outgoing is not None and is_complete_login(live) and identity_key(live) == outgoing:
            ctx.accounts.capture("antigravity", owner="v2")
        self._preserve_fallback()
        return super()._restore()

    def verify(self, profile):
        ctx = self.ctx
        if processes(ctx)[1].pairs:
            raise DeckError(
                "Antigravity started while its sign-in was being changed. "
                "Close it; press Recover if shown, otherwise try the switch again.", "busy")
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
        kept = ctx.accounts.keep_live_antigravity(self.account, target_id)
        if kept is None:
            try:
                now_live = ctx.antigravity.live_document()
                if is_complete_login(now_live) and identity_key(now_live) != target_id:
                    ctx.accounts.save("antigravity", now_live, ctx.antigravity.identity(now_live), source="live")
            except DeckError:
                pass
            raise DeckError("Antigravity's active sign-in changed during verification.", "identity")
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
    flow.close(cancelled=(name == "cancel-login"))
    still_open = not flow.exited()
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
        self.ctx, self.process, self.closed, self._exited = ctx, None, False, False
        self.outcome, self.saved_identity, self._quarantined_raw = None, None, None
        self._quarantined_hash, self._retry_identity_hash = None, None
        self._warned_in_progress, self._warned_final = False, False
        self._remove_seq = workfolders.current_remove_seq(ctx.store)
        self.work = Path(ctx.paths.data_dir) / "work"
        self.work.mkdir(parents=True, exist_ok=True)
        term_dir = Path(ctx.paths.data_dir) / "terminal"
        term_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(term_dir, 0o700)
        run_id = uuid.uuid4().hex
        pidfile = str(term_dir / f"{run_id}.pid")
        with workfolders.ENROLL_LOCK:
            self.home = Path(tempfile.mkdtemp(prefix="agy-login-", dir=self.work))
            os.chmod(self.home, 0o700)
            if ctx.engine.mode != "demo":
                # Persist pre-launch marker with pre-allocated pidfile BEFORE releasing ENROLL_LOCK / launching
                # Terminal so neither the tick sweeper nor a mid-launch crash can drop the live home.
                atomic_write(self.home / TERMINAL_MARKER,
                             json_bytes({"state": "launching", "opened": time.time(),
                                         "pidfile": pidfile, "remove_seq": self._remove_seq}))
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
                exe, self.home, ctx.paths.home, env=env, remove_env=cleared_env(isolated=True), run_id=run_id,
            )
            if isinstance(self.process, dict):
                self._persist_marker(in_progress=True)
            else:
                (self.home / TERMINAL_MARKER).unlink(missing_ok=True)
        except BaseException:
            self.close(cancelled=True)
            raise

    def _marker_updates(self, *, exited: bool = False) -> dict:
        payload = {**self.process, "state": "open", "remove_seq": self._remove_seq}
        if self.outcome:
            payload["outcome"] = self.outcome
        if self.saved_identity:
            payload["saved_identity"] = self.saved_identity
        if self._quarantined_hash:
            payload["quarantined_hash"] = self._quarantined_hash
        if self._retry_identity_hash:
            payload["retry_identity_hash"] = self._retry_identity_hash
        if exited or self._exited:
            payload["exited"] = True
        return payload

    def _write_marker(self, *, exited: bool = False, best_effort: bool = False) -> bool:
        if not isinstance(self.process, dict) or self.home.is_symlink() or not self.home.is_dir():
            return True
        updates = self._marker_updates(exited=exited)
        try:
            with workfolders.ENROLL_LOCK:
                if self.home.is_symlink() or not self.home.is_dir():
                    return True
                disk = workfolders._read_marker(self.home, include_pending=False)
                base = dict(disk) if isinstance(disk, dict) and not disk.get("_invalid") else {}
                atomic_write(self.home / TERMINAL_MARKER, json_bytes({**base, **updates}))
            workfolders.clear_pending_marker(self.home, store=self.ctx.store)
            return True
        except OSError:
            workfolders.defer_marker(self.home, updates, store=self.ctx.store)
            if not best_effort:
                raise
            return False

    def _persist_marker(self, *, in_progress: bool = False, keep_folder: bool = False) -> None:
        if self._write_marker(best_effort=True):
            return
        if in_progress:
            if self._warned_in_progress:
                return
            self._warned_in_progress = True
            msg = (f"Could not update temporary Antigravity sign-in folder ({self.home}). "
                   "Free disk space before finishing sign-in.")
        else:
            if self._warned_final:
                return
            self._warned_final = True
            if keep_folder:
                msg = (f"Could not update temporary Antigravity sign-in folder ({self.home}). "
                       "Free disk space and leave that folder in place until AccountDeck finishes saving "
                       "or backing up your sign-in.")
            else:
                msg = (f"Could not update temporary Antigravity sign-in folder ({self.home}). "
                       "Free disk space or close the Antigravity terminal window and delete that folder when done.")
        self.ctx.engine.notice(msg, "warning")

    def exited(self) -> bool:
        if self._exited:
            return True
        proc = self.process
        if proc is None:
            self._exited = True
            return True
        done = bool(self.ctx.procs.cli_enrollment_exited(proc)) if isinstance(proc, dict) else (proc.poll() is not None)
        if done:
            self._exited = True
            self._write_marker(exited=True, best_effort=True)
        return done

    def save(self):
        proc = self.process
        if proc is not None and not isinstance(proc, dict) and proc.poll() is None:
            end = time.monotonic() + LOGIN_EXIT_WAIT
            while proc.poll() is None and time.monotonic() < end:
                if self.adapter.token_path.exists():
                    break
                time.sleep(0.1)
        if read_regular_bytes(self.adapter.token_path, self.home, check_parents=True) is None:
            raise DeckError(NOT_SIGNED_IN, "login_needed")
        profile = self.adapter.current()
        info = self.adapter.identity(profile)
        self.ctx.accounts.save("antigravity", profile, info, source="login", owner="v2")
        self.outcome, self.saved_identity = "saved", info["identity"]
        self._persist_marker()

    def _cleanup_home(self, *, keep: bool = True) -> bool:
        if keep:
            marker = {"outcome": self.outcome, "saved_identity": self.saved_identity,
                      "remove_seq": self._remove_seq, "quarantined_hash": self._quarantined_hash,
                      "retry_identity_hash": self._retry_identity_hash}
            handled = workfolders._keep(self.ctx.engine, "antigravity", self.adapter.token_path,
                                        root=self.home, is_login=True, marker=marker)
            if not handled:
                return False
        facts_mac.remove_work_directory(self.home, self.work)
        workfolders.clear_pending_marker(self.home, store=self.ctx.store)
        return True

    def _try_quarantine(self, raw: bytes, *, mark: bool = True) -> bool:
        try:
            self.ctx.vault.quarantine("antigravity-login", raw)
        except Exception:
            return False
        self._quarantined_raw = raw
        if mark:
            self._quarantined_hash = digest(raw)
        return True

    def _save_on_close(self) -> bool:
        try:
            raw = read_regular_bytes(self.adapter.token_path, self.home, check_parents=True)
        except DeckError:
            return False
        if raw is None or raw == self._quarantined_raw:
            return False
        profile = _parse_store_doc("file", raw)
        if not is_complete_login(profile):
            return not self._try_quarantine(raw, mark=True)
        info = self.adapter.identity(profile)
        try:
            disk = workfolders._read_marker(self.home, store=self.ctx.store, strict_store=True)
            was_rm = workfolders.was_removed(self.ctx.store, info["identity"], self._remove_seq)
            skip_save = was_rm or (isinstance(disk, dict) and disk.get("outcome") == "cancelled")
            if skip_save:
                kept = self._try_quarantine(raw, mark=True)
                if was_rm:
                    msg = (
                        "The Antigravity sign-in finished for a removed account and was quarantined "
                        "instead of re-added."
                        if kept else
                        "The Antigravity sign-in finished for a removed account and was not re-added, "
                        "but could not be quarantined yet; leaving its temporary folder in place."
                    )
                    self.ctx.engine.notice(msg, "warning")
                return not kept
            self.ctx.accounts.save("antigravity", profile, info, source="login", owner="v2")
            self.outcome, self.saved_identity = "saved", info["identity"]
            return False
        except FrozenAccountError:
            return not self._try_quarantine(raw, mark=True)
        except Exception:
            self._try_quarantine(raw, mark=False)
            self._retry_identity_hash = workfolders._id_hash(info["identity"])
            self.ctx.engine.notice(
                "Your finished Antigravity sign-in could not be saved yet; "
                "AccountDeck will retry automatically.", "warning")
            return True

    def close(self, *, cancelled: bool = False) -> bool:
        """Stops a child helper if possible, saves/quarantines any token, and deletes `self.home` ONLY once
        the enrollment process has exited (returns True if cleaned up, False if left for live tick sweep)."""
        if self.closed:
            if self.home.exists() and self.exited():
                self._write_marker(exited=True, best_effort=True)
                return self._cleanup_home(keep=True)
            return not self.home.exists()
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
        keep_folder = self._save_on_close() if self.outcome != "saved" else False
        if cancelled and self.outcome != "saved":
            self.outcome = "cancelled"
        self._persist_marker(keep_folder=keep_folder)
        self.closed = True
        if not self.exited():
            return False
        self._write_marker(exited=True, best_effort=True)
        if keep_folder:
            return False
        keep_final = True
        if self._quarantined_raw is not None:
            try:
                now_raw = read_regular_bytes(self.adapter.token_path, self.home, check_parents=True)
                keep_final = now_raw != self._quarantined_raw
            except DeckError:
                keep_final = True
        return self._cleanup_home(keep=keep_final)
