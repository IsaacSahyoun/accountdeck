"""Google Antigravity CLI (`agy`) adapter: Keychain + file credential store and official CLI usage checks.

Antigravity CLI stores its OAuth token in macOS Keychain (`service="gemini"`, `account="antigravity"`,
value `"go-keyring-base64:" + base64(JSON)`) by default, and falls back to
`~/.gemini/antigravity-cli/antigravity-oauth-token` (raw JSON, mode 0600) when Keychain has no item or
when running over SSH (`SSH_TTY` set).

Usage checks run the official unmodified `agy --print /usage --output-format json --print-timeout 20s
--log-file /dev/null` binary (0 LLM tokens, native OAuth refresh). Saved accounts are checked inside a
private 0700 work folder with `HOME=<work>` and `SSH_TTY=/dev/pts/0`, so `agy` reads and renews only the
private token file and never touches the live Keychain or active account. Every helper sets
`AGY_CLI_DISABLE_AUTO_UPDATE=true` and clears auth-override environment variables.
"""
from __future__ import annotations

import base64
import copy
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

from .. import diagnostics, usage
from ..config import Timings
from ..core import DeckError, atomic_write, digest, json_bytes
from ..platform import facts_mac, keychain
from ..procs import DEVNULL
from .base import Reading
from .codex import ActiveIdentity
from .errors import ProviderError
from .muse import stash

KEYCHAIN_SERVICE = "gemini"
KEYCHAIN_ACCOUNT = "antigravity"
KEYRING_PREFIX = "go-keyring-base64:"
TOKEN_FILE = "antigravity-oauth-token"
USAGE_TIMEOUT = 25.0
KILL_WAIT = 3
MAX_OUTPUT = 256 * 1024
# Keep values comfortably inside keychain.MAX_LINE (4032) so credentials always go via `security -i` stdin, never argv.
MAX_KEYCHAIN_VALUE = 3800
PRINT_TIMEOUT = "20s"
AUTO_UPDATE_OFF = {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
ISOLATED_SSH = {"SSH_TTY": "/dev/pts/0"}
_AUTH_OVERRIDES = (
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS",
    "AGY_DIR", "GEMINI_HOME", "AGY_CLOUDCODE_URL", "CODE_ASSIST_ENDPOINT",
)
_SSH_VARS = ("SSH_TTY", "SSH_CLIENT", "SSH_CONNECTION")
_API_AUTH_METHODS = frozenset({"api_key", "adc"})
_KC_BACKOFF = 30.0

KEYCHAIN_UNAVAILABLE = (
    "Antigravity's login in the keychain could not be read. Unlock the keychain, or allow AccountDeck "
    "when macOS asks, and try again. Nothing was changed."
)
TOO_LARGE = "Antigravity's login is too large for AccountDeck to write to the keychain. Nothing was changed."
REJECTED_MESSAGE = "Antigravity's sign-in is no longer accepted. Sign in again with Add Account."
UNAVAILABLE_MESSAGE = "Antigravity could not report usage right now. Try again shortly."
TIMEOUT_MESSAGE = "Antigravity took too long to report usage. Try again shortly."
API_KEY_MESSAGE = "Antigravity is using an API key or ADC credentials, not a Google account sign-in."
INCOMPLETE_MESSAGE = "The Antigravity sign-in has no usable tokens."
CONFLICT_MESSAGE = "The Antigravity sign-in has conflicting account emails."

_UNSET = object()
_REAUTH_HINTS = (
    "not signed in", "not logged in", "invalid_grant", "token has been expired or revoked",
    "token revoked", "re-authenticate", "reauthenticate", "unauthorized",
    "sign in again", "login required",
)
_RATE_HINTS = ("rate limit", "rate_limit", "too many requests", "resource_exhausted")
_NETWORK_HINTS = (
    "connection refused", "connection reset", "no such host", "network is unreachable",
    "dns", "timed out", "timeout", "deadline exceeded", "unexpected eof", "network offline",
    "no internet", "dial tcp", "could not resolve", "temporary failure",
)
_HTTP_401 = re.compile(r'(?:(?:\b(?:http|status|code|error)\b["\']?\s*[:=]\s*)|(?<![\w./:-]))401(?![\w/-]|\.\w)')
_HTTP_429 = re.compile(r'(?:(?:\b(?:http|status|code|error)\b["\']?\s*[:=]\s*)|(?<![\w./:-]))429(?![\w/-]|\.\w)')
_OAUTH_OFFLINE = re.compile(r"""["']?access_type["']?\s*[:=]\s*["']?offline["']?""")
_NETWORK_WORDS = re.compile(r"""(?:^|[\s:(\["'])(?:eof|offline)(?:$|[\s.,;!?)\]"'])""")


def cleared_env(*, isolated=False) -> tuple[str, ...]:
    """Environment variables stripped before every `agy` helper runs."""
    ssh = ("SSH_CLIENT", "SSH_CONNECTION") if isolated else _SSH_VARS
    prefixes = ("AGY_", "ANTIGRAVITY_", "GEMINI_", "GOOGLE_", "CLOUDCODE_")
    extra = [name for name in os.environ
             if name.upper().startswith(prefixes) and name != "AGY_CLI_DISABLE_AUTO_UPDATE"]
    return (*_AUTH_OVERRIDES, *ssh, *extra)


def encode_keyring(doc: dict) -> str:
    """Encodes a StoredToken JSON object in `zalando/go-keyring`'s base64 text format."""
    return KEYRING_PREFIX + base64.b64encode(json_bytes(doc)).decode("ascii")


def decode_keyring(text: str) -> dict:
    """Decodes a `go-keyring-base64:` (or plain JSON) keychain value to a dict."""
    if not isinstance(text, str):
        raise DeckError("Antigravity's keychain sign-in could not be read.", "identity")
    raw = text
    if raw.startswith(KEYRING_PREFIX):
        try:
            raw = base64.b64decode(raw[len(KEYRING_PREFIX):].encode("ascii"), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise DeckError("Antigravity's keychain sign-in could not be read.", "identity") from None
    try:
        doc = json.loads(raw)
    except ValueError:
        raise DeckError("Antigravity's keychain sign-in could not be read.", "identity") from None
    if not isinstance(doc, dict):
        raise DeckError("Antigravity's keychain sign-in is not a JSON object.", "identity")
    return doc


def token_section(doc) -> dict:
    token = doc.get("token") if isinstance(doc, dict) else None
    return token if isinstance(token, dict) else {}


def _jwt_email(token_text) -> str | None:
    if not isinstance(token_text, str) or token_text.count(".") < 2:
        return None
    part = token_text.split(".")[1]
    try:
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    email = payload.get("email") if isinstance(payload, dict) else None
    return email.strip() if isinstance(email, str) and email.strip() else None


def _doc_emails(doc) -> list[str]:
    if not isinstance(doc, dict):
        return []
    raw_email = doc.get("id_token_email")
    top = raw_email.strip() if isinstance(raw_email, str) and raw_email.strip() else None
    token = token_section(doc)
    return [e for e in (top, _jwt_email(token.get("id_token")), _jwt_email(doc.get("id_token"))) if e]


def has_identity_conflict(doc) -> bool:
    emails = _doc_emails(doc)
    return len({e.casefold() for e in emails}) > 1


def email_of(doc) -> str | None:
    emails = _doc_emails(doc)
    if not emails or len({e.casefold() for e in emails}) > 1:
        return None
    return emails[0]


def identity_key(doc) -> str | None:
    email = email_of(doc)
    return email.casefold() if email else None


def auth_method(doc) -> str:
    value = doc.get("auth_method") if isinstance(doc, dict) else None
    return value.strip().lower().replace("-", "_") if isinstance(value, str) else ""


def is_complete_login(doc) -> bool:
    """True when `doc` is a switchable Google OAuth StoredToken with identity and tokens."""
    if not isinstance(doc, dict) or auth_method(doc) in _API_AUTH_METHODS:
        return False
    token = token_section(doc)
    return bool(identity_key(doc) and isinstance(token.get("access_token"), str) and token["access_token"]
                and isinstance(token.get("refresh_token"), str) and token["refresh_token"])


def expiry(doc) -> float | None:
    """Epoch seconds when the access token expires, or None when absent/unparseable."""
    token = token_section(doc)
    return usage.timestamp(token.get("expiry"))


def expires_in(doc, now=None) -> float | None:
    exp = expiry(doc)
    if exp is None:
        return None
    return exp - (time.time() if now is None else now)


def freshness(doc) -> float:
    """Monotonic freshness score for Vault.put_guarded."""
    exp = expiry(doc)
    return 0.0 if exp is None else exp


def spent_mark(doc) -> str | None:
    """Digest of a token pair so an older replaced refresh token can never overwrite a newer one."""
    token = token_section(doc)
    access, refresh = token.get("access_token"), token.get("refresh_token")
    if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh):
        return None
    return hashlib.sha256(f"{access}\0{refresh}".encode("utf-8")).hexdigest()[:32]


def without_refresh(doc) -> dict:
    """Copy of `doc` with its refresh token cleared, for read-only usage checks."""
    cleaned = copy.deepcopy(doc)
    if isinstance(cleaned.get("token"), dict):
        cleaned["token"]["refresh_token"] = ""
    return cleaned


def _keychain_error(exc) -> DeckError:
    reason = getattr(exc, "reason", "failed")
    if reason == "duplicate":
        return DeckError("The outgoing sign-in changed.", "identity")
    if reason == "too_large":
        return DeckError(TOO_LARGE, "unsupported")
    if reason == "unsupported":
        return DeckError(str(exc), "unsupported")
    return DeckError(KEYCHAIN_UNAVAILABLE, "busy" if reason in ("locked", "timeout") else "vault")


MAX_TOKEN_BYTES = 1_048_576


def read_regular_bytes(path: Path, root: Path, *, check_parents: bool = False) -> bytes | None:
    """Descriptor-based regular-file read inside `root`: rejects symlinks (O_NOFOLLOW), non-regular files
    such as FIFOs/sockets/dirs (O_NONBLOCK + fstat S_ISREG), and paths escaping `root`."""
    try:
        resolved_root = root.resolve()
    except OSError:
        raise DeckError("Antigravity's token file could not be read.", "identity") from None
    if check_parents:
        cur = root
        try:
            rel = path.parent.relative_to(root)
        except ValueError:
            raise DeckError("Antigravity's token file is outside the permitted folder.", "safety") from None
        for part in rel.parts:
            cur = cur / part
            try:
                if stat.S_ISLNK(os.lstat(cur).st_mode):
                    raise DeckError("Antigravity's token file is outside the permitted folder.", "safety")
            except FileNotFoundError:
                return None
            except OSError:
                raise DeckError("Antigravity's token file could not be read.", "identity") from None
    try:
        parent_resolved = path.parent.resolve()
    except OSError:
        raise DeckError("Antigravity's token file could not be read.", "identity") from None
    if not parent_resolved.is_relative_to(resolved_root):
        raise DeckError("Antigravity's token file is outside the permitted folder.", "safety")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            raise DeckError("Antigravity's token file is outside the permitted folder.", "safety") from None
        raise DeckError("Antigravity's token file could not be read.", "identity") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise DeckError("Antigravity's token file is not a regular file.", "safety")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_TOKEN_BYTES:
                raise DeckError("Antigravity's token file is too large.", "unsupported")
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        raise DeckError("Antigravity's token file could not be read.", "identity") from None
    finally:
        os.close(fd)


class AntigravityCredStore:
    """Reads and writes Antigravity's live credential: macOS Keychain (`gemini`/`antigravity`) with
    `~/.gemini/antigravity-cli/antigravity-oauth-token` fallback; file-only in synthetic homes unless
    a test keychain is provided."""

    def __init__(self, paths, *, keychain_path=None):
        self.paths = paths
        self.keychain = keychain_path
        self.use_keychain = paths.mode == "live" or keychain_path is not None

    @property
    def token_path(self) -> Path:
        return Path(self.paths.antigravity_config) / TOKEN_FILE

    def check_token_path(self) -> Path:
        """Validates `token_path` is inside `antigravity_config` and a regular file (or absent), without
        masking EACCES."""
        root = Path(self.paths.antigravity_config).resolve()
        path = self.token_path
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            if not path.parent.resolve().is_relative_to(root):
                raise DeckError("Antigravity's token file is outside the permitted folder.", "safety") from None
            return path
        except OSError:
            raise DeckError("Antigravity's token file could not be read.", "identity") from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or not path.resolve().is_relative_to(root):
            raise DeckError("Antigravity's token file is outside the permitted folder.", "safety")
        return path

    def fits_keychain(self, text: str) -> bool:
        """True when `text` fits the stdin-only `security -i` transport (both raw cap and escaped line length)."""
        return (isinstance(text, str) and len(text) <= MAX_KEYCHAIN_VALUE
                and keychain.fits_stdin(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, text,
                                        keychain=self.keychain, replace=True))

    def _get_keychain(self) -> str | None:
        if not self.use_keychain:
            return None
        try:
            return keychain.get(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, keychain=self.keychain)
        except keychain.KeychainError as exc:
            raise _keychain_error(exc) from None

    def read_keychain_raw(self) -> str | None:
        return self._get_keychain()

    def read_file_raw(self) -> bytes | None:
        return read_regular_bytes(self.token_path, Path(self.paths.antigravity_config))

    def uses_keychain_for_write(self) -> bool:
        if not self.use_keychain:
            return False
        before = self._get_keychain()
        if before is not None:
            return True
        return self.read_file_raw() is None

    def read_raw(self) -> tuple[str, str | bytes] | None:
        """Returns ('keychain', text) or ('file', bytes), or None when signed out. Fails closed when
        Keychain is locked or unreadable (never falls back to a potentially stale file)."""
        text = self._get_keychain()
        if text is not None:
            return ("keychain", text)
        raw = self.read_file_raw()
        if raw is not None:
            return ("file", raw)
        return None

    def read(self) -> dict | None:
        found = self.read_raw()
        if found is None:
            return None
        kind, raw = found
        if kind == "keychain":
            return decode_keyring(raw)
        try:
            doc = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            raise DeckError("Antigravity's token file could not be read.", "identity") from None
        if not isinstance(doc, dict):
            raise DeckError("Antigravity's token file is not a JSON object.", "identity")
        return doc

    def _check_expected(self, kind: str, raw: str | bytes | None, expected_outgoing) -> None:
        if expected_outgoing is _UNSET:
            return
        if expected_outgoing is None:
            if raw is not None:
                raise DeckError("The outgoing sign-in changed.", "identity")
            return
        if raw is None:
            raise DeckError("The outgoing sign-in changed.", "identity")
        try:
            doc = decode_keyring(raw) if kind == "keychain" else json.loads(bytes(raw).decode("utf-8-sig"))
        except (DeckError, ValueError, UnicodeDecodeError):
            raise DeckError("The outgoing sign-in changed.", "identity") from None
        if not isinstance(doc, dict):
            raise DeckError("The outgoing sign-in changed.", "identity")
        if auth_method(doc) in _API_AUTH_METHODS:
            raise DeckError(API_KEY_MESSAGE, "unsupported")
        if identity_key(doc) != expected_outgoing:
            raise DeckError("The outgoing sign-in changed.", "identity")

    def _check_keychain_pair(self, before: str | None, target_text: str) -> None:
        if not self.fits_keychain(target_text):
            raise DeckError(TOO_LARGE, "unsupported")
        if before is not None:
            if not self.fits_keychain(before):
                raise DeckError(TOO_LARGE, "unsupported")
            try:
                before_doc = decode_keyring(before)
            except DeckError:
                before_doc = None
            if is_complete_login(before_doc) and not self.fits_keychain(encode_keyring(before_doc)):
                raise DeckError(TOO_LARGE, "unsupported")

    def _is_create_conflict(self, exc, text: str) -> bool:
        reason = getattr(exc, "reason", None)
        if reason == "duplicate":
            return True
        if reason != "failed":
            return False
        try:
            return self._get_keychain() not in (None, text)
        except DeckError:
            return False

    def _abort_late_fallback(self, text: str, late_file: bytes, preserve_fallback, rollback_guard,
                             unmark_write) -> None:
        preserved = False
        try:
            if preserve_fallback is not None:
                preserve_fallback(late_file, primary_raw=None)
            preserved = True
        except DeckError as exc:
            if exc.code == "identity":
                preserved = True
            raise
        finally:
            can_delete = True
            for _ in range(2):
                if can_delete and rollback_guard is not None:
                    try:
                        rollback_guard()
                    except DeckError:
                        can_delete = False
                if can_delete:
                    can_delete = self._get_keychain() == text
            if can_delete:
                try:
                    keychain.delete(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, keychain=self.keychain)
                    if rollback_guard is not None:
                        rollback_guard()
                    if preserved and unmark_write is not None:
                        unmark_write()
                except (DeckError, keychain.KeychainError):
                    pass
        raise DeckError("The outgoing sign-in changed.", "identity")

    def _write_keychain(self, tx, text: str, before: str | None, file_before: bytes | None,
                        before_mutate, check_consent, mark_write, unmark_write,
                        preserve_primary, preserve_fallback,
                        *, after_refresh: str | None = None, before_rollback=None) -> None:
        session_guard = before_rollback if before_rollback is not None else before_mutate
        if before_mutate is not None:
            before_mutate()
        if before is not None and preserve_primary is not None:
            preserve_primary("keychain", before)
        if file_before is not None and preserve_fallback is not None:
            preserve_fallback(file_before, primary_raw=before)
        kc_entry = {
            "service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
            "before": before, "after": digest(text.encode("ascii")),
        }
        if after_refresh:
            kc_entry["after_refresh"] = after_refresh
        tx.doc.setdefault("keychain_changes", []).append(kc_entry)
        if file_before is not None:
            path = tx.check(self.check_token_path())
            tx.doc.setdefault("changes", []).append({
                "path": str(path), "before": base64.b64encode(file_before).decode("ascii"), "after": None,
            })
        tx.save()
        for _ in range(2):
            if before_mutate is not None:
                before_mutate()
            if self._get_keychain() != before or (before is None and self.read_file_raw() is not None):
                raise DeckError("The outgoing sign-in changed.", "identity")
        if session_guard is not None:
            session_guard()
        if before is None and self.read_file_raw() is not None:
            raise DeckError("The outgoing sign-in changed.", "identity")
        if check_consent is not None:
            check_consent()
        if mark_write is not None:
            mark_write()
        try:
            keychain.set(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, text, keychain=self.keychain,
                         replace=(before is not None), stdin_only=True)
        except keychain.KeychainError as exc:
            if before is None and self._is_create_conflict(exc, text):
                if unmark_write is not None:
                    unmark_write()
                raise DeckError("The outgoing sign-in changed.", "identity") from None
            raise _keychain_error(exc) from None
        if before is None:
            late_file = self.read_file_raw()
            if late_file is not None:
                self._abort_late_fallback(text, late_file, preserve_fallback, session_guard, unmark_write)
        if file_before is not None:
            try:
                if session_guard is not None:
                    session_guard()
                current_file = self.read_file_raw()
                if current_file == file_before:
                    self.token_path.unlink(missing_ok=True)
                elif current_file is not None:
                    diagnostics.log("antigravity.stale_file_changed", "warning")
            except (DeckError, OSError) as exc:
                diagnostics.log("antigravity.stale_file_unlink_failed", "warning", detail=str(exc))

    def _write_file(self, tx, data: bytes, file_before: bytes | None,
                    before_mutate, check_consent, mark_write, preserve_primary,
                    *, before_rollback=None) -> None:
        session_guard = before_rollback if before_rollback is not None else before_mutate
        if before_mutate is not None:
            before_mutate()
        if file_before is not None and preserve_primary is not None:
            preserve_primary("file", file_before)
        path = tx.check(self.check_token_path())
        tx.doc.setdefault("changes", []).append({
            "path": str(path),
            "before": None if file_before is None else base64.b64encode(file_before).decode("ascii"),
            "after": digest(data),
        })
        tx.save()
        def _verify_file_live() -> None:
            if before_mutate is not None:
                before_mutate()
            if (self.use_keychain and self._get_keychain() is not None) or self.read_file_raw() != file_before:
                raise DeckError("The outgoing sign-in changed.", "identity")

        _verify_file_live()
        _verify_file_live()
        if check_consent is not None:
            check_consent()

        def _before_replace() -> None:
            _verify_file_live()
            if session_guard is not None:
                session_guard()
            if self.read_file_raw() != file_before:
                raise DeckError("The outgoing sign-in changed.", "identity")
            if check_consent is not None:
                check_consent()
            if mark_write is not None:
                mark_write()

        atomic_write(path, data, before_replace=_before_replace)

    def write(self, tx, doc: dict, *, expected_outgoing=_UNSET, before_mutate=None,
              before_rollback=None, check_consent=None, mark_write=None, unmark_write=None,
              preserve_primary=None, preserve_fallback=None) -> None:
        """Writes `doc` as the live sign-in through `tx` (supports DryRun). Preserves exact outgoing primary and
        fallback snapshots before `tx.save()`, then runs `before_mutate -> live compare -> before_mutate ->
        live compare -> session_guard -> check_consent` (with `before_replace` running `before_mutate ->
        Keychain -> file -> session_guard -> file -> consent` after staging + F_FULLFSYNC right before
        `os.replace`, and `replace=False` create-only on signed-out Keychain switches plus post-add fallback
        recheck). Because macOS has no cross-resource transaction spanning libproc, Keychain and rename, a
        session starting or a Keychain write arriving between the final check and the OS mutation call remains
        an accepted OS boundary."""
        data = json_bytes(doc)
        if len(data) > MAX_TOKEN_BYTES:
            raise DeckError("Antigravity's token file is too large to write safely.", "unsupported")
        if not hasattr(tx, "doc"):
            tx.write(self.token_path, data)
            if self.uses_keychain_for_write():
                self._check_keychain_pair(self._get_keychain(), encode_keyring(doc))
            return
        if self.use_keychain:
            before = self._get_keychain()
            file_before = self.read_file_raw()
            if before is None and file_before is not None:
                self._check_expected("file", file_before, expected_outgoing)
                self._write_file(tx, data, file_before, before_mutate, check_consent, mark_write,
                                 preserve_primary, before_rollback=before_rollback)
                return
            self._check_expected("keychain", before, expected_outgoing)
            text = encode_keyring(doc)
            self._check_keychain_pair(before, text)
            refresh = (doc.get("token") or {}).get("refresh_token") if isinstance(doc, dict) else None
            after_refresh = digest(refresh.encode("utf-8")) if isinstance(refresh, str) and refresh else None
            self._write_keychain(tx, text, before, file_before, before_mutate, check_consent, mark_write,
                                 unmark_write, preserve_primary, preserve_fallback,
                                 after_refresh=after_refresh, before_rollback=before_rollback)
            return
        file_before = self.read_file_raw()
        self._check_expected("file", file_before, expected_outgoing)
        self._write_file(tx, data, file_before, before_mutate, check_consent, mark_write,
                         preserve_primary, before_rollback=before_rollback)

    def clear_keychain(self) -> None:
        if not self.use_keychain:
            return
        try:
            keychain.delete(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, keychain=self.keychain)
        except keychain.KeychainError as exc:
            raise _keychain_error(exc) from None

    def write_keychain_raw(self, text: str, *, replace: bool = True) -> None:
        """Writes `text` to Keychain strictly via `security -i` stdin (never `-X` argv)."""
        if not self.use_keychain:
            return
        if not self.fits_keychain(text):
            raise DeckError(TOO_LARGE, "unsupported")
        try:
            keychain.set(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, text, keychain=self.keychain, replace=replace,
                         stdin_only=True)
        except keychain.KeychainError as exc:
            if not replace and self._is_create_conflict(exc, text):
                raise DeckError("The outgoing sign-in changed.", "identity") from None
            raise _keychain_error(exc) from None


def classify_failure(rc: int | None, text: str) -> ProviderError:
    """Classifies a non-zero or failed `agy --print /usage` run into a ProviderError.
    Explicit authentication rejections and rate limits take precedence over prose network words."""
    low = (text or "").lower()
    if any(hint in low for hint in _REAUTH_HINTS) or _HTTP_401.search(low):
        return ProviderError("refresh_rejected", message=REJECTED_MESSAGE, detail="auth", meta={"class": "4xx"})
    if any(hint in low for hint in _RATE_HINTS) or _HTTP_429.search(low):
        return ProviderError("rate_limited", retry_after=900, detail="rate_limited", meta={"class": "429"})
    cleaned = _OAUTH_OFFLINE.sub("", low)
    if any(hint in cleaned for hint in _NETWORK_HINTS) or _NETWORK_WORDS.search(cleaned):
        return ProviderError("network", detail="network", meta={"class": "network"})
    return ProviderError("codex", message=UNAVAILABLE_MESSAGE, detail=f"exit_{rc}", meta={"class": "other"})


def _extract_json(raw: str) -> dict | None:
    """Extracts the JSON object from `agy --print /usage --output-format json` stdout."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return None


class Antigravity:
    """Provider adapter for Google Antigravity CLI (`agy`)."""

    provider = "antigravity"

    def __init__(self, paths, procs=None, *, timings=None, clock=time.time, sleep=time.sleep, keychain_path=None):
        self.paths = paths
        self.procs = procs
        self.timings = timings or Timings()
        self.clock, self.sleep = clock, sleep
        self.store = AntigravityCredStore(paths, keychain_path=keychain_path)
        self._kc_backoff = (0.0, "")

    @property
    def token_path(self) -> Path:
        return self.store.token_path

    @property
    def workspace(self) -> Path:
        return Path(self.paths.data_dir) / "work"

    def executable(self) -> Path | None:
        try:
            return facts_mac.antigravity_exe(self.paths)
        except DeckError:
            return None

    def command(self) -> list[str]:
        return [str(facts_mac.antigravity_exe(self.paths))]

    def live_document(self) -> dict | None:
        doc = self.store.read()
        self._kc_backoff = (0.0, "")
        return doc

    @staticmethod
    def identity(doc) -> dict:
        ident = identity_key(doc)
        if not ident:
            raise DeckError("This Antigravity sign-in has no account email.", "identity")
        return {"identity": ident, "email": email_of(doc) or "", "plan": usage.antigravity_plan(doc), "org": ""}

    def _token_missing(self) -> bool:
        try:
            os.lstat(self.token_path)
            return False
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def active_identity(self, *, fresh: bool = False) -> ActiveIdentity:
        if (self.store.use_keychain and self.store.keychain is None
                and self._token_missing() and self.executable() is None):
            return ActiveIdentity("absent")
        until, reason = self._kc_backoff
        if not fresh and until and self.clock() < until:
            return ActiveIdentity("unknown", reason=reason)
        try:
            doc = self.store.read()
        except DeckError as exc:
            code = exc.code or "unreadable"
            if code in ("busy", "vault"):
                self._kc_backoff = (self.clock() + _KC_BACKOFF, code)
            return ActiveIdentity("unknown", reason=code)
        self._kc_backoff = (0.0, "")
        if doc is None:
            return ActiveIdentity("absent")
        if auth_method(doc) in _API_AUTH_METHODS:
            return ActiveIdentity("unknown", reason="api_key")
        if has_identity_conflict(doc):
            return ActiveIdentity("unknown", reason="identity_conflict")
        ident = identity_key(doc)
        if not ident:
            return ActiveIdentity("unknown", reason="missing_identity")
        return ActiveIdentity("ok", ident)

    def validate_switchable(self) -> None:
        doc = self.live_document()
        if doc is not None and auth_method(doc) in _API_AUTH_METHODS:
            raise DeckError(API_KEY_MESSAGE, "unsupported")

    def current(self) -> dict:
        doc = self.live_document()
        if doc is None:
            raise DeckError("Sign in to Antigravity first.", "login_needed")
        if auth_method(doc) in _API_AUTH_METHODS:
            raise DeckError(API_KEY_MESSAGE, "unsupported")
        if has_identity_conflict(doc):
            raise DeckError(CONFLICT_MESSAGE, "identity")
        if not is_complete_login(doc):
            raise DeckError(INCOMPLETE_MESSAGE, "login_needed")
        return doc

    def restore(self, profile, tx, *, expected_outgoing=_UNSET, before_mutate=None, before_rollback=None,
                check_consent=None, mark_write=None, unmark_write=None, preserve_primary=None,
                preserve_fallback=None) -> None:
        if not is_complete_login(profile):
            raise DeckError("The saved Antigravity sign-in is incomplete.", "identity")
        self.store.write(tx, profile, expected_outgoing=expected_outgoing,
                         before_mutate=before_mutate, before_rollback=before_rollback,
                         check_consent=check_consent, mark_write=mark_write, unmark_write=unmark_write,
                         preserve_primary=preserve_primary, preserve_fallback=preserve_fallback)

    def _run_usage(self, home: Path, *, isolated: bool) -> dict:
        if self.procs is None:
            raise RuntimeError("Antigravity reads need a process controller.")
        args = self.command() + ["--print", "/usage", "--output-format", "json",
                                 "--print-timeout", PRINT_TIMEOUT, "--log-file", "/dev/null"]
        env = {"HOME": str(home), **AUTO_UPDATE_OFF, **(ISOLATED_SSH if isolated else {})}
        self.workspace.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=self.workspace) as stdout, tempfile.TemporaryFile(dir=self.workspace) as stderr:
            process = self.procs.spawn_helper(
                args, home=home if isolated else None, cwd=str(home if isolated else self.workspace),
                env=env, remove_env=cleared_env(isolated=isolated),
                stdin=DEVNULL, stdout=stdout, stderr=stderr,
            )
            try:
                process.wait(timeout=USAGE_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=KILL_WAIT)
                raise ProviderError("network", detail="timeout", meta={"class": "timeout"},
                                    message=TIMEOUT_MESSAGE) from None
            stdout.seek(0)
            out = stdout.read(MAX_OUTPUT).decode("utf-8", "replace")
            stderr.seek(0)
            err = stderr.read(MAX_OUTPUT).decode("utf-8", "replace")
        payload = _extract_json(out)
        if process.returncode != 0:
            detail = (err or out or "").strip()
            raise classify_failure(process.returncode, detail)
        if payload is None:
            raise ProviderError("codex", message=UNAVAILABLE_MESSAGE, detail="invalid_json", meta={"class": "other"})
        if payload.get("status") not in (None, "SUCCESS"):
            msg = str(payload.get("error") or payload.get("message") or payload.get("status"))
            raise classify_failure(1, msg)
        return payload

    def _settle(self, path: Path, before: dict, persist, quarantine) -> dict:
        meta = {}
        if not path.exists():
            return meta
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise DeckError("Antigravity's renewed sign-in could not be read.", "vault") from exc
        try:
            after = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            if quarantine is None:
                raise DeckError("Antigravity's renewed sign-in could not be saved.", "vault") from None
            quarantine(raw)
            meta["needs_review"] = True
            return meta
        if not isinstance(after, dict):
            if quarantine is None:
                raise DeckError("Antigravity's renewed sign-in could not be saved.", "vault") from None
            quarantine(raw)
            meta["needs_review"] = True
            return meta
        if after == before:
            return meta
        if not is_complete_login(after) or identity_key(after) != identity_key(before):
            if quarantine is None:
                raise DeckError("Antigravity changed account while checking usage.", "identity")
            quarantine(raw)
            meta["needs_review"] = True
            return meta
        plan = usage.antigravity_plan(after)
        if plan:
            meta["plan"] = plan
        if persist is not None:
            result = persist(after)
            if result == "accepted":
                meta["rotated"] = True
            elif quarantine is not None:
                quarantine(raw)
                meta["needs_review"] = True
        return meta

    def usage(self, profile=None, *, live=False, read_only=False, persist=None, quarantine=None, account=None):
        """Runs `agy --print /usage --output-format json` live or in a private isolated work folder."""
        now = self.clock()
        started = time.perf_counter()
        if live:
            return self._usage_live(now, started, account)
        if not is_complete_login(profile):
            return Reading(usage=None, source="helper",
                           error=ProviderError("refresh_rejected", message=REJECTED_MESSAGE, meta={"class": "4xx"}),
                           credential="reauth_required", checked=now)
        ref = diagnostics.account_ref(account or identity_key(profile))
        self.workspace.mkdir(parents=True, exist_ok=True)
        home = Path(tempfile.mkdtemp(prefix="agy-probe-", dir=self.workspace))
        os.chmod(home, 0o700)
        token_file = home / ".gemini" / "antigravity-cli" / TOKEN_FILE
        sent = without_refresh(profile) if read_only else profile
        atomic_write(token_file, json_bytes(sent))
        keep, settled = False, {}
        try:
            try:
                payload = self._run_usage(home, isolated=True)
                reading = self._parsed(payload, now, started, account, isolated=True,
                                       plan=usage.antigravity_plan(profile))
            except ProviderError as exc:
                reading = self._failed(exc, now, started, account, isolated=True)
            finally:
                if not read_only:
                    try:
                        settled = self._settle(token_file, profile, persist, quarantine)
                    except BaseException:
                        keep = not stash(token_file, profile, quarantine, "antigravity", ref)
                        raise
            if settled:
                reading = Reading(usage=reading.usage, source=reading.source, error=reading.error,
                                  outcomes=reading.outcomes, credential=reading.credential, checked=reading.checked,
                                  meta={**reading.meta, **settled})
        finally:
            if keep:
                diagnostics.log("antigravity.helper_home_kept", "warning", account=ref)
            else:
                facts_mac.remove_work_directory(home, self.workspace)
        return reading

    def _usage_live(self, now, started, account) -> Reading:
        try:
            payload = self._run_usage(Path(self.paths.home), isolated=False)
        except ProviderError as exc:
            return self._failed(exc, now, started, account, isolated=False)
        plan = ""
        try:
            doc = self.live_document()
            plan = usage.antigravity_plan(doc) if doc else ""
        except DeckError:
            pass
        return self._parsed(payload, now, started, account, isolated=False, plan=plan)

    def _parsed(self, payload, now, started, account, *, isolated, plan="") -> Reading:
        parsed = usage.antigravity_usage(payload, now=now)
        if not parsed["windows"] and not parsed["raw_windows"]:
            err = ProviderError("codex", message=UNAVAILABLE_MESSAGE, detail="empty_usage", meta={"class": "other"})
            return self._failed(err, now, started, account, isolated=isolated)
        diagnostics.log("antigravity.usage", acct=diagnostics.account_ref(account), isolated=isolated,
                        outcome="ok", windows=len(parsed["windows"]), ms=round((time.perf_counter() - started) * 1000))
        meta = {"plan": plan} if plan else {}
        return Reading(usage=parsed, source="helper", checked=now, outcomes=(("helper", "usage", "2xx"),), meta=meta)

    def _failed(self, exc: ProviderError, now, started, account, *, isolated) -> Reading:
        credential = "reauth_required" if exc.kind == "refresh_rejected" else None
        diagnostics.log("antigravity.usage", lvl="warning", acct=diagnostics.account_ref(account),
                        isolated=isolated, outcome=exc.kind, detail=exc.detail,
                        ms=round((time.perf_counter() - started) * 1000))
        return Reading(usage=None, source="helper", error=exc, credential=credential, checked=now,
                       outcomes=(("helper", "usage", exc.http_class),))
