"""Synthetic providers and machine for tests and demo mode.

Nothing here reads or writes a real profile or Keychain item: build_fake_home refuses any Paths that is
not synthetic and every target outside its test root, and the fake adapters never make a request.
"""
from __future__ import annotations

import base64
import copy
import json
import os
from pathlib import Path
import secrets
import time
import uuid

from ..config import SafetyViolation
from ..core import atomic_write, json_bytes
from .antigravity import Antigravity, identity_key as antigravity_identity
from .codex import AUTH_CLAIMS, Codex, jwt_claims
from .errors import ProviderError
from .muse import Muse, identity_key as muse_identity
from .status import StatusSource

ROTATED_LIFETIME = 10 * 86400


def test_cipher(data, decrypt=False):
    """A reversible stand-in for the vault cipher in tests and demos; it protects nothing."""
    if decrypt:
        if not data.startswith(b"TEST-ENCRYPTED:"):
            raise ValueError("not a test-cipher blob")
        return base64.b64decode(data[15:])
    return b"TEST-ENCRYPTED:" + base64.b64encode(data)


def unsigned_jwt(claims):
    """A JWT with alg "none", as Codex's auth.json holds them for synthetic accounts."""
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
    return part({"alg": "none", "typ": "JWT"}) + "." + part(claims) + "."


class Timeline:
    """A script [(t_offset, payload_or_exception)] against an injectable clock. current() returns
    (a copy of) the payload of the last entry whose offset has passed since construction, None
    before the first one, and raises an entry that is an exception."""

    def __init__(self, script, now=time.time):
        self.script = sorted(script or (), key=lambda entry: entry[0])
        self.now = now
        self.start = now()

    def current(self):
        elapsed = self.now() - self.start
        payload = None
        for offset, value in self.script:
            if offset > elapsed:
                break
            payload = value
        if isinstance(payload, BaseException) or (isinstance(payload, type) and issubclass(payload, BaseException)):
            raise payload
        return copy.deepcopy(payload)


class FakeCodex(Codex):
    """Codex with scripted probes instead of the app-server. Payloads are what
    account/rateLimits/read returns; a refresh-mode probe rotates the probe's auth.json like the
    real helper, so persistence and fingerprints run the real code."""

    def __init__(self, paths, script=(), *, scripts=None, now=time.time, timings=None, sleep=time.sleep):
        super().__init__(paths, None, timings=timings, clock=now, sleep=sleep)
        self.default = Timeline(script, now)
        self.timelines = {key: Timeline(value, now) for key, value in (scripts or {}).items()}

    def _probe(self, work, identity, refresh):
        payload = self.timelines.get(identity, self.default).current()
        if refresh:
            _rotate_codex_auth(Path(work) / "auth.json", self.clock())
        if payload is None:
            raise ProviderError("codex", detail="no_script")
        return payload, None


class FakeMuse(Muse):
    """Muse with scripted `muse usage --json` answers instead of the binary. `scripts` maps an account's
    email (case-folded) to its script; payloads are what `muse usage --json` prints. A read of a saved
    sign-in whose access token has expired renews it in the private folder like the real binary, so
    persistence runs the real code."""

    def __init__(self, paths, script=(), *, scripts=None, now=time.time, timings=None, sleep=time.sleep):
        super().__init__(paths, None, timings=timings, clock=now, sleep=sleep)
        self.default = Timeline(script, now)
        self.timelines = {key: Timeline(value, now) for key, value in (scripts or {}).items()}

    def _run_usage(self, config_home, *, file_mode, isolated):
        path = Path(config_home) / "muse" / "auth.json"
        doc = json.loads(path.read_bytes())
        if isolated:
            meta = doc["providers"]["meta"]
            if "expires_at" in meta and float(meta["expires_at"] or 0) <= self.clock():
                _renew_muse_auth(path, doc, self.clock())
        payload = self.timelines.get(muse_identity(doc), self.default).current()
        if payload is None:
            raise ProviderError("codex", detail="no_script", message="Muse could not report usage right now.")
        return payload


class FakeAntigravity(Antigravity):
    """Antigravity with scripted `agy --output-format json --prompt /usage` answers instead of the binary."""

    def __init__(self, paths, script=(), *, scripts=None, now=time.time, timings=None, sleep=time.sleep):
        super().__init__(paths, None, timings=timings, clock=now, sleep=sleep)
        self.default = Timeline(script, now)
        self.timelines = {key: Timeline(value, now) for key, value in (scripts or {}).items()}

    def _run_usage(self, home, *, isolated):
        if isolated:
            path = Path(home) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
            doc = json.loads(path.read_bytes())
            exp = self._doc_expiry(doc)
            if exp is not None and exp <= self.clock():
                _renew_antigravity_auth(path, doc, self.clock())
        else:
            doc = self.live_document() or {}
        payload = self.timelines.get(antigravity_identity(doc), self.default).current()
        if payload is None:
            raise ProviderError("codex", detail="no_script", message="Antigravity could not report usage right now.")
        return payload

    @staticmethod
    def _doc_expiry(doc):
        from .antigravity import expiry
        return expiry(doc)


def antigravity_auth(email, *, now=None, lifetime=3600, refresh_token=None, user_tier="Pro"):
    """An Antigravity StoredToken document for `email`."""
    now = time.time() if now is None else now
    doc = {
        "token": {
            "access_token": "synthetic-agy-access-" + secrets.token_hex(12),
            "token_type": "Bearer",
            "refresh_token": refresh_token or ("synthetic-agy-refresh-" + secrets.token_hex(12)),
            "expiry": _iso(now + lifetime),
        },
        "id_token_email": email,
        "writer_id": "synthetic-writer",
    }
    if user_tier:
        doc["user_tier"] = user_tier
    return doc


def _renew_antigravity_auth(path, doc, now):
    tok = doc["token"]
    tok.update(access_token="synthetic-agy-access-" + secrets.token_hex(12),
               refresh_token="synthetic-agy-refresh-" + secrets.token_hex(12),
               expiry=_iso(now + 3600))
    atomic_write(path, json_bytes(doc))


def muse_auth(email, *, storage="file", now=None, lifetime=3600, refresh_token=None):
    """A Muse auth.json document for `email`. storage=None is what Muse 1.4.13 writes in file mode (seen
    2026-10-26): an access token and an API key, with no storage field, refresh token or expiry. "file" holds
    a renewable token set (access, refresh, expires_at), and "keychain" only names the account (its tokens
    would be in the Keychain item)."""
    now = time.time() if now is None else now
    meta = {"mechanism": "oauth", "obtained_via": "device_code",
            "api_base_url": "https://api.meta.ai/v1", "subs_active": True,
            "user_full_name": "Synthetic " + email.partition("@")[0], "user_email": email}
    if storage is None:
        meta.update(access_token="synthetic-muse-access-" + secrets.token_hex(12),
                    api_key="synthetic-muse-key-" + secrets.token_hex(12))
    else:
        meta["storage"] = storage
    if storage == "file":
        meta.update(access_token="synthetic-muse-access-" + secrets.token_hex(12),
                    refresh_token=refresh_token or "synthetic-muse-refresh-" + secrets.token_hex(12),
                    expires_at=int(now + lifetime))
    return {"schema_version": 2, "providers": {"meta": meta}}


def _renew_muse_auth(path, doc, now):
    meta = doc["providers"]["meta"]
    meta.update(access_token="synthetic-muse-access-" + secrets.token_hex(12),
                refresh_token="synthetic-muse-refresh-" + secrets.token_hex(12), expires_at=int(now + 3600))
    atomic_write(path, json_bytes(doc))


class FakeStatusSource(StatusSource):
    """A status page following a script. A payload is a level ("ok", "degraded", "outage"), a
    partial status dict, or an exception (a failed fetch); None before the first entry means ok."""
    SUMMARIES = {"ok": "All Systems Operational", "degraded": "Partially Degraded Service",
                 "outage": "Major Service Outage", "unknown": "Status unknown"}

    def __init__(self, script=(), *, now=time.time, url="https://status.example.test/api/v2/summary.json"):
        super().__init__(url, clock=now)
        self.timeline = Timeline(script, now)

    def _load(self):
        payload = self.timeline.current()
        payload = {"level": payload or "ok"} if payload is None or isinstance(payload, str) else payload
        level = payload.get("level", "ok")
        return {**self._status(level, self.SUMMARIES.get(level, level)), **payload}


def build_fake_home(paths, *, codex_identity, codex_exp_offset=9 * 86400, now=None, muse_email=None,
                    muse_storage="file", antigravity_email=None, antigravity_tier="Pro"):
    """Writes a synthetic Codex/Muse/Antigravity installation into a Paths.synthetic tree."""
    if getattr(paths, "mode", None) != "synthetic" or getattr(paths, "temp_root", None) is None:
        raise SafetyViolation("build_fake_home writes only into Paths.synthetic trees.")
    root = Path(paths.temp_root).resolve()
    targets = ([paths.codex_home, paths.home, paths.muse_config, paths.antigravity_config]
               + ([paths.codex_exe] if paths.codex_exe else [])
               + ([paths.muse_exe] if paths.muse_exe else [])
               + ([paths.antigravity_exe] if paths.antigravity_exe else []))
    if not all(Path(target).resolve().is_relative_to(root) for target in targets):
        raise SafetyViolation("A synthetic path points outside its test root.")
    now = time.time() if now is None else now
    codex = _fake_codex(paths, codex_identity, now, exp_offset=codex_exp_offset)
    codex_exe = _write_codex_stub(Path(paths.codex_exe), paths.python_exe) if paths.codex_exe else None
    muse_exe = _write_stub(Path(paths.muse_exe), paths.python_exe, STUB_MUSE) if paths.muse_exe else None
    antigravity_exe = (_write_stub(Path(paths.antigravity_exe), paths.python_exe, STUB_ANTIGRAVITY)
                       if paths.antigravity_exe else None)
    if muse_email:
        atomic_write(Path(paths.muse_config) / "auth.json",
                     json_bytes(muse_auth(muse_email, storage=muse_storage, now=now)))
    if antigravity_email:
        atomic_write(Path(paths.antigravity_config) / "antigravity-oauth-token",
                     json_bytes(antigravity_auth(antigravity_email, now=now, user_tier=antigravity_tier)))
    return {"paths": paths, "codex_exe": codex_exe, "muse_exe": muse_exe, "antigravity_exe": antigravity_exe,
            "codex": codex}


def _fake_codex(paths, identity, now, *, exp_offset):
    """Codex: auth.json with unsigned JWTs, config.toml, session_index.jsonl and the daemon settings.
    Returns the "codex" facts."""
    codex_home = Path(paths.codex_home)
    email = f"codex-{identity[:8]}@example.test"
    exp = int(now + exp_offset)
    claims = {AUTH_CLAIMS: {"chatgpt_account_id": identity, "chatgpt_plan_type": "plus"}}
    atomic_write(codex_home / "auth.json", json_bytes({
        "OPENAI_API_KEY": None,
        "tokens": {"id_token": unsigned_jwt({**claims, "email": email, "exp": exp}),
                   "access_token": unsigned_jwt({**claims, "exp": exp}),
                   "refresh_token": "synthetic-refresh-" + secrets.token_hex(12), "account_id": identity},
        "last_refresh": _iso(now)}))
    atomic_write(codex_home / "config.toml", b'cli_auth_credentials_store = "file"\n')
    atomic_write(codex_home / "session_index.jsonl", json_bytes(
        {"id": str(uuid.uuid4()), "thread_name": "Synthetic thread", "updated_at": _iso(now)}) + b"\n")
    atomic_write(codex_home / "app-server-daemon" / "settings.json", json_bytes({"shutdownGraceSeconds": 60}))
    return {"identity": identity, "email": email, "plan": "plus", "home": codex_home, "exp": exp}


STUB_APP_SERVER = r'''"""Synthetic Codex app-server for AccountDeck tests and demos: JSON-RPC over stdio, no network."""
import base64
import json
import os
import secrets
import sys
import time
from pathlib import Path

AUTH = "https://api.openai.com/auth"


def encode(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


def claims(token):
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def account_read(params):
    auth = json.loads(Path("auth.json").read_text(encoding="utf-8"))
    tokens = auth["tokens"]
    if params.get("refreshToken") and tokens.get("refresh_token"):
        access = claims(tokens["access_token"])
        access["exp"] = int(time.time()) + 10 * 86400
        tokens["access_token"] = encode({"alg": "none", "typ": "JWT"}) + "." + encode(access) + "."
        tokens["refresh_token"] = "synthetic-refresh-" + secrets.token_hex(8)
        auth["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        Path("auth.json.tmp").write_text(json.dumps(auth), encoding="utf-8")
        os.replace("auth.json.tmp", "auth.json")
    info = claims(tokens.get("id_token") or tokens["access_token"])
    plan = (info.get(AUTH) or {}).get("chatgpt_plan_type", "plus")
    return {"account": {"type": "chatgpt", "email": info.get("email", ""), "planType": plan},
            "requiresOpenaiAuth": True}


def rate_limits(params):
    now = int(time.time())
    return {"rateLimits": {"limitId": "codex",
                           "primary": {"usedPercent": 12.0, "windowDurationMins": 300, "resetsAt": now + 3600},
                           "secondary": {"usedPercent": 40.0, "windowDurationMins": 10080, "resetsAt": now + 259200}}}


METHODS = {"initialize": lambda params: {"userAgent": "codex-stub/0.0.0"}, "account/read": account_read,
           "account/rateLimits/read": rate_limits,
           "account/usage/read": lambda params: {"summary": {"totalTokens": 1234}}}


def serve():
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue
        handler = METHODS.get(message.get("method"))
        if handler is None:
            reply = {"id": message["id"], "error": {"code": -32601, "message": "Method not found"}}
        else:
            try:
                reply = {"id": message["id"], "result": handler(message.get("params") or {})}
            except Exception as exc:
                reply = {"id": message["id"], "error": {"code": -32603, "message": type(exc).__name__}}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()
    return 0


def main(argv):
    if argv[:2] == ["app-server", "daemon"]:
        return 0
    if argv[:1] == ["app-server"]:
        return serve()
    sys.stderr.write("codex stub: synthetic test binary\n")
    return 2


sys.exit(main(sys.argv[1:]))
'''


STUB_MUSE = r'''"""Synthetic Muse Code for AccountDeck tests and demos: `usage --json` and `login`, no network.

Like the real binary it keeps a file-mode login's tokens in $XDG_CONFIG_HOME/muse/auth.json and needs
TBH_CREDENTIAL_BACKEND=file to use them; a "keychain" login stands for one whose tokens are in the Keychain.
`login` in file mode writes what Muse 1.4.13 does: an access token and an API key, no storage field."""
import hashlib
import json
import os
import secrets
import sys
import time
from pathlib import Path


# What Muse 1.4.20 printed, with exit code 0, for an account with no message sent since its 5-hour block ended
# (2026-11-16, byte for byte).
NO_USAGE = ('{"schemaVersion":1,"allowance":null,"reason":"server_sent_no_usage","hint":"the server sent no usage '
            'data for this subscription; this can happen before your first use in a new window"}')


def auth_path():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "muse" / "auth.json"


def save(doc):
    path = auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("auth.json.tmp")
    temporary.write_text(json.dumps(doc), encoding="utf-8")
    os.replace(temporary, path)


def fail(text):
    sys.stderr.write(text + "\n")
    return 1


def redirected():
    """Names of the settings that reached this process and could send a sign-in or its tokens elsewhere. The
    real binary would follow them; AccountDeck sets only TBH_CREDENTIAL_BACKEND."""
    return sorted(name for name in os.environ if name.upper().startswith(("TBH_", "MUSE_", "META_"))
                  and name != "TBH_CREDENTIAL_BACKEND")


def usage():
    if os.environ.get("META_API_KEY"):        # the real binary would report the API key's allowance instead
        return fail("Error: META_API_KEY is set; this stub only reads account logins.")
    if redirected():
        return fail("Error: redirect settings reached this stub: " + ", ".join(redirected()))
    try:
        doc = json.loads(auth_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fail("Not logged in. Run `muse login`.")
    meta = (doc.get("providers") or {}).get("meta") or {}
    file_backend = os.environ.get("TBH_CREDENTIAL_BACKEND") == "file"
    in_file = meta.get("storage") != "keychain" and any(meta.get(key) for key in ("access_token", "refresh_token", "api_key"))
    if in_file and not file_backend:
        return fail("Error: credential store read failed: keychain item not found")
    if not in_file and file_backend:
        return fail("No Meta credentials were found. Run `muse login`.")
    if meta.get("refresh_token") == "synthetic-revoked":
        return fail("Error: still unauthorized after a token refresh; run `muse login` again")
    if meta.get("refresh_token") == "synthetic-flaky":
        return fail("Error: the request failed (code A). Retry the command. If the problem continues, run `muse login`.")
    now = time.time()
    if file_backend and "expires_at" in meta and float(meta["expires_at"] or 0) <= now:
        meta.update(access_token="synthetic-muse-access-" + secrets.token_hex(12),
                    refresh_token="synthetic-muse-refresh-" + secrets.token_hex(12), expires_at=int(now + 3600))
        save(doc)
    idle = Path(__file__).with_name("stub-no-usage")       # a test lists the accounts with nothing used, one a line
    if idle.exists() and str(meta.get("user_email")) in idle.read_text(encoding="utf-8").split():
        print(NO_USAGE)
        return 0
    seed = int(hashlib.sha256(str(meta.get("user_email")).encode()).hexdigest(), 16)
    now_ms = int(now * 1000)
    print(json.dumps({"allowance": {
        "tier": "Muse Code Max Usage",
        "window": {"usedPercent": float(seed % 60), "resetsAtMs": now_ms + 7200000},
        "weekly": {"usedPercent": float(seed // 60 % 90), "resetsAtMs": now_ms + 259200000}},
        "asOfMs": now_ms, "source": "mint"}))
    return 0


def login():
    if redirected():
        return fail("Error: redirect settings reached this stub: " + ", ".join(redirected()))
    print("Open this page to sign in:\n  https://auth.meta.com/oauth/device/?code=SYNT-HETC\n"
          "confirm this code matches:\n  SYNT-HETC\n\nWaiting for approval…", flush=True)
    approve = auth_path().with_name("stub-approve")
    deny = auth_path().with_name("stub-deny")
    for _ in range(6000):
        if deny.exists():
            return fail("Error: the sign-in request expired.")
        if approve.exists():
            email = approve.read_text(encoding="utf-8").strip()
            meta = {"mechanism": "oauth", "obtained_via": "device_code", "api_base_url": "https://api.meta.ai/v1",
                    "subs_active": True, "user_full_name": "Synthetic", "user_email": email}
            if os.environ.get("TBH_CREDENTIAL_BACKEND") == "file":
                meta.update(access_token="synthetic-muse-access-" + secrets.token_hex(12),
                            api_key="synthetic-muse-key-" + secrets.token_hex(12))
            else:
                meta["storage"] = "keychain"
            save({"schema_version": 2, "providers": {"meta": meta}})
            approve.unlink()
            print("Signed in as " + email, flush=True)
            return 0
        time.sleep(0.1)
    return fail("Error: the sign-in request expired.")


def main(argv):
    if argv[:1] == ["usage"]:
        return usage()
    if argv[:1] == ["login"]:
        return login()
    if argv[:1] == ["--version"]:
        print("muse 1.4.13-R6996.1 (synthetic)")
        return 0
    return fail("muse stub: synthetic test binary")


sys.exit(main(sys.argv[1:]))
'''


STUB_ANTIGRAVITY = r'''"""Synthetic Antigravity CLI for AccountDeck tests and demos: `--output-format json --prompt /usage`
and `login`, no network. Reads and writes `$HOME/.gemini/antigravity-cli/antigravity-oauth-token`."""
import datetime as dt
import hashlib
import json
import os
import secrets
import sys
import time
from pathlib import Path


def auth_path():
    return Path(os.environ.get("HOME") or Path.home()) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def save(doc):
    path = auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("antigravity-oauth-token.tmp")
    temporary.write_text(json.dumps(doc), encoding="utf-8")
    os.replace(temporary, path)


def fail(text):
    sys.stderr.write(text + "\n")
    return 1


def redirected():
    allowed = {"AGY_CLI_DISABLE_AUTO_UPDATE"}
    return sorted(name for name in os.environ
                  if (name.upper().startswith(("AGY_", "ANTIGRAVITY_", "GEMINI_", "GOOGLE_", "CLOUDCODE_"))
                      and name not in allowed))


def iso(when):
    return dt.datetime.fromtimestamp(when, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_expiry(raw):
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def usage():
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return fail("Error: API key is set; this stub only reads account logins.")
    if redirected():
        return fail("Error: redirect settings reached this stub: " + ", ".join(redirected()))
    try:
        doc = json.loads(auth_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fail("not signed in: run 'agy', sign in, then try again")
    tok = doc.get("token") if isinstance(doc, dict) else None
    if not isinstance(tok, dict) or not (tok.get("access_token") or tok.get("refresh_token")):
        return fail("not signed in: run 'agy', sign in, then try again")
    if tok.get("refresh_token") == "synthetic-revoked":
        return fail("Error: token refresh failed (invalid_grant); please sign in again")
    if tok.get("refresh_token") == "synthetic-flaky":
        return fail("Error: temporary network timeout contacting quota endpoint")
    now = time.time()
    exp = parse_expiry(tok.get("expiry"))
    if exp is not None and exp <= now:
        if not tok.get("refresh_token"):
            return fail("Error: unauthorized; access token expired and no refresh token is present")
        tok.update(access_token="synthetic-agy-access-" + secrets.token_hex(12),
                   refresh_token="synthetic-agy-refresh-" + secrets.token_hex(12),
                   expiry=iso(now + 3600))
        save(doc)
    email = str(doc.get("id_token_email") or "")
    seed = int(hashlib.sha256(email.encode()).hexdigest(), 16)
    g5 = round(1.0 - float(seed % 60) / 100.0, 4)
    gw = round(1.0 - float(seed // 60 % 85) / 100.0, 4)
    p5 = round(1.0 - float(seed // 5100 % 40) / 100.0, 4)
    pw = round(1.0 - float(seed // 204000 % 50) / 100.0, 4)
    print(json.dumps({"command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini", "buckets": [
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": g5, "reset_time": iso(now + 7200), "disabled": False},
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": gw, "reset_time": iso(now + 259200), "disabled": False},
        ]},
        {"name": "3P", "buckets": [
            {"id": "3p-5h", "window": "5h", "remaining_fraction": p5, "reset_time": iso(now + 7200), "disabled": False},
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": pw, "reset_time": iso(now + 259200), "disabled": False},
        ]},
    ]}}}))
    return 0


def login():
    if redirected():
        return fail("Error: redirect settings reached this stub: " + ", ".join(redirected()))
    approve = auth_path().with_name("stub-approve")
    deny = auth_path().with_name("stub-deny")
    for _ in range(6000):
        if deny.exists():
            return fail("Error: sign-in cancelled.")
        if approve.exists():
            email = approve.read_text(encoding="utf-8").strip()
            now = time.time()
            save({
                "token": {
                    "access_token": "synthetic-agy-access-" + secrets.token_hex(12),
                    "token_type": "Bearer",
                    "refresh_token": "synthetic-agy-refresh-" + secrets.token_hex(12),
                    "expiry": iso(now + 3600),
                },
                "id_token_email": email,
                "user_tier": "Pro",
                "writer_id": "synthetic-writer",
            })
            approve.unlink()
            print("Signed in as " + email, flush=True)
            return 0
        time.sleep(0.1)
    return fail("Error: sign-in timed out.")


def main(argv):
    if ("--print" in argv or "--prompt" in argv) and "/usage" in argv:
        return usage()
    if argv[:1] == ["login"] or not argv:
        return login()
    if argv[:1] == ["--version"]:
        print("agy 0.0.1 (synthetic)")
        return 0
    return fail("agy stub: synthetic test binary")


sys.exit(main(sys.argv[1:]))
'''


def _write_codex_stub(target, python):
    """`paths.codex_exe`: an executable running the synthetic app-server with `python` (isolated)."""
    return _write_stub(target, python, STUB_APP_SERVER)


def _write_stub(target, python, script):
    """An executable running `script` with `python` (isolated). The second line is both a shell command and a
    harmless Python string expression, so the interpreter's path may contain spaces (a #! line cannot)."""
    launcher = f'#!/bin/sh\n"exec" "{Path(python)}" "-I" "$0" "$@"\n'
    atomic_write(target, launcher.encode() + script.encode())
    os.chmod(target, 0o755)
    return target


def _rotate_codex_auth(path, now):
    auth = json.loads(Path(path).read_bytes())
    tokens = auth["tokens"]
    tokens["access_token"] = unsigned_jwt({**jwt_claims(tokens["access_token"]), "exp": int(now) + ROTATED_LIFETIME})
    tokens["refresh_token"] = "synthetic-refresh-" + secrets.token_hex(8)
    auth["last_refresh"] = _iso(now)
    atomic_write(path, json_bytes(auth))


def _iso(when):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
