"""Google Antigravity CLI (`agy`) support: usage parser, keyring codec, in-memory Keychain store,
synthetic `agy` adapter, isolated enrollment, waiting switch, crash/recovery, workfolder sweep,
concurrency, and menu bar integration. Everything runs in safe mode on synthetic folders and
an in-memory Keychain double; the real `agy` binary, ~/.gemini, and macOS Keychain are never touched."""
import os

os.environ["ACCOUNTDECK_SAFE_MODE"] = "1"

import base64
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid

from accountdeck import alerts, contract, switch_antigravity, workfolders
from accountdeck.config import Paths, Timings
from accountdeck.core import (
    DeckError, FileTransaction, Vault, atomic_write, digest, json_bytes, read_json, recover_transactions,
)
from accountdeck.engine import Engine
from accountdeck.platform import keychain, menubar
from accountdeck.procs import FakeProcessController, ProcessInfo, with_kinds
from accountdeck.providers import ActiveIdentity, Reading
from accountdeck.providers.antigravity import (
    KEYCHAIN_ACCOUNT, KEYCHAIN_SERVICE, KEYRING_PREFIX, MAX_KEYCHAIN_VALUE, MAX_TOKEN_BYTES,
    REJECTED_MESSAGE, TOKEN_FILE, Antigravity, AntigravityCredStore, classify_failure, cleared_env,
    decode_keyring, email_of, encode_keyring, identity_key, without_refresh,
)
from accountdeck.providers.errors import ProviderError
from accountdeck.providers.fake import (
    FakeCodex, antigravity_auth, build_fake_home, test_cipher,
)
from accountdeck.usage import antigravity_plan, antigravity_usage

NOW = 1_793_000_000.0


def _jwt_for_email(email: str) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"email": email}).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{hdr}.{body}.sig"


def usage_payload(*, gemini_5h=0.65, gemini_week=0.80, third_5h=0.90, third_week=0.95, extra=None):
    groups = [
        {
            "name": "Gemini",
            "buckets": [
                {"id": "gemini-5h", "window": "5h", "remaining_fraction": gemini_5h,
                 "reset_time": int(NOW + 3 * 3600), "disabled": False},
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": gemini_week,
                 "reset_time": int(NOW + 4 * 86400), "disabled": False},
            ],
        },
        {
            "name": "3P",
            "buckets": [
                {"id": "3p-5h", "window": "5h", "remaining_fraction": third_5h,
                 "reset_time": int(NOW + 2 * 3600), "disabled": False},
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": third_week,
                 "reset_time": int(NOW + 5 * 86400), "disabled": False},
            ],
        },
    ]
    if extra:
        groups.extend(extra)
    return {"command": {"name": "usage", "data": {"groups": groups}}}


class Unheld:
    """Owner lock stand-in for a read-only second copy."""
    held = False


class FakeKeychain:
    """Pure in-memory stand-in for `accountdeck.platform.keychain` (zero /usr/bin/security calls)."""

    def __init__(self, *, allow_argv: bool = False):
        self.items: dict[tuple[str, str], str] = {}
        self.locked = False
        self.allow_argv = allow_argv
        self.calls: list[tuple[str, str, str]] = []
        self.argv_attempts: list[tuple[str, str]] = []
        self.on_set = None

    def _check_locked(self):
        if self.locked:
            raise keychain.KeychainError(keychain.MESSAGES["locked"], "locked", keychain.RC_LOCKED)

    def get(self, service, account, *, keychain=None):
        self.calls.append(("get", service, account))
        self._check_locked()
        return self.items.get((service, account))

    def set(self, service, account, value, *, keychain=None, replace=True, stdin_only=False):
        self.calls.append(("set", service, account))
        self._check_locked()
        from accountdeck.platform import keychain as kc_mod
        if not kc_mod.fits_stdin(service, account, value, keychain=keychain, replace=replace):
            if stdin_only:
                raise kc_mod.KeychainError("too large for stdin", "too_large")
            self.argv_attempts.append((service, account))
            if not self.allow_argv:
                raise AssertionError("Keychain write would fall back to argv (-X) and expose credential")
        if self.on_set is not None:
            self.on_set(service, account, value, stdin_only)
        if not replace and (service, account) in self.items:
            raise kc_mod.KeychainError("duplicate keychain item", "duplicate", 45)
        self.items[(service, account)] = value

    def delete(self, service, account, *, keychain=None):
        self.calls.append(("delete", service, account))
        self._check_locked()
        return self.items.pop((service, account), None) is not None

    def patch(self):
        return mock.patch.multiple(keychain, get=self.get, set=self.set, delete=self.delete)


class ParserAndCodecTest(unittest.TestCase):
    def test_usage_parser_extracts_gemini_and_3p_windows(self):
        parsed = antigravity_usage(usage_payload(), now=NOW)
        by_id = {w["id"]: w for w in parsed["windows"]}
        self.assertEqual(set(by_id), {
            "antigravity:gemini-5h", "antigravity:gemini-weekly",
            "antigravity:3p-5h", "antigravity:3p-weekly",
        })
        self.assertEqual((by_id["antigravity:gemini-5h"]["kind"], by_id["antigravity:gemini-5h"]["label"],
                          by_id["antigravity:gemini-5h"]["minutes"]), ("session", "5-hour", 300))
        self.assertAlmostEqual(by_id["antigravity:gemini-5h"]["used"], 35.0, places=2)
        self.assertEqual(by_id["antigravity:gemini-5h"]["reset"], int(NOW + 3 * 3600))
        self.assertEqual((by_id["antigravity:gemini-weekly"]["kind"], by_id["antigravity:gemini-weekly"]["label"],
                          by_id["antigravity:gemini-weekly"]["minutes"]), ("weekly", "Weekly", 10080))
        self.assertAlmostEqual(by_id["antigravity:gemini-weekly"]["used"], 20.0, places=2)
        self.assertEqual(by_id["antigravity:3p-5h"]["kind"], "model")
        self.assertEqual(by_id["antigravity:3p-weekly"]["kind"], "model")

    def test_usage_parser_handles_sentinel_reset_disabled_unknown_span_and_malformed(self):
        doc = {
            "command": {"name": "usage", "data": {"groups": [
                {
                    "name": "Gemini",
                    "buckets": [
                        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1.0, "reset_time": -1},
                        {"id": "off", "window": "weekly", "remaining_fraction": 0.0, "disabled": True},
                        {"id": "monthly-cap", "window": "monthly", "remaining_fraction": 0.75, "reset_time": int(NOW + 86400)},
                        {"id": "gemini-burst", "window": "burst", "remaining_fraction": 0.5, "reset_time": int(NOW + 3600)},
                    ],
                },
                {"name": "Malformed", "buckets": "not-a-list"},
            ]}},
        }
        parsed = antigravity_usage(doc, now=NOW)
        by_id = {w["id"]: w for w in parsed["windows"]}
        # Disabled bucket is omitted from active windows (even with remaining_fraction=0.0) and noted in raw_windows.
        self.assertEqual(set(by_id), {"antigravity:gemini-5h", "antigravity:monthly-cap", "antigravity:gemini-burst"})
        self.assertIsNone(by_id["antigravity:gemini-5h"]["reset"])
        self.assertNotIn("5-hour", by_id["antigravity:monthly-cap"]["label"])
        # Two unknown-span buckets in the same group get distinct labels.
        self.assertNotEqual(by_id["antigravity:monthly-cap"]["label"], by_id["antigravity:gemini-burst"]["label"])
        raw_by_key = {r["key"]: r for r in parsed["raw_windows"]}
        self.assertTrue(raw_by_key["antigravity:off"].get("disabled"))
        self.assertIsNone(raw_by_key["antigravity:off"]["used"])
        # Public state projection preserves disabled flag and omits used percentage.
        from accountdeck import intel
        proj = {r["key"]: r for r in intel._raw_windows(parsed)}
        self.assertTrue(proj["antigravity:off"].get("disabled"))
        self.assertIsNone(proj["antigravity:off"]["used"])
        self.assertEqual(antigravity_usage({}, now=NOW)["windows"], [])
        self.assertEqual(antigravity_usage({"groups": "bad"}, now=NOW)["windows"], [])

    def test_plan_name_extraction(self):
        self.assertEqual(antigravity_plan({"user_tier": "Pro"}), "Pro")
        self.assertEqual(antigravity_plan({"user_tier": "Ultra"}), "Ultra")
        self.assertEqual(antigravity_plan({"user_tier": "  "}), "")
        self.assertEqual(antigravity_plan({}), "")

    def test_keyring_codec_round_trip_and_errors(self):
        doc = antigravity_auth("dev@example.test", now=NOW)
        encoded = encode_keyring(doc)
        self.assertTrue(encoded.startswith(KEYRING_PREFIX))
        self.assertEqual(decode_keyring(encoded), doc)
        # Raw JSON fallback also decodes cleanly.
        self.assertEqual(decode_keyring(json.dumps(doc)), doc)
        for bad in ("", KEYRING_PREFIX + "not-valid-base64!!!", "{not json", "[]"):
            with self.assertRaises(DeckError):
                decode_keyring(bad)

    def test_classify_failure(self):
        self.assertEqual(classify_failure(1, "not signed in: run 'agy'").kind, "refresh_rejected")
        self.assertEqual(classify_failure(1, "invalid_grant from oauth").kind, "refresh_rejected")
        self.assertEqual(classify_failure(1, "HTTP 401 Unauthorized").kind, "refresh_rejected")
        self.assertEqual(classify_failure(1, "HTTP 401.").kind, "refresh_rejected")
        self.assertEqual(classify_failure(1, '{"code":401,"status":"UNAUTHENTICATED"}').kind, "refresh_rejected")
        self.assertEqual(classify_failure(1, "HTTP 401 Unauthorized (session timeout)").kind, "refresh_rejected")
        self.assertEqual(
            classify_failure(1, "not signed in: visit https://accounts.google.com/o/oauth2/auth?access_type=offline EOF").kind,
            "refresh_rejected",
        )
        self.assertEqual(classify_failure(1, "429 RESOURCE_EXHAUSTED").kind, "rate_limited")
        self.assertEqual(classify_failure(1, "server returned 429.").kind, "rate_limited")
        self.assertEqual(classify_failure(1, '{"code":429}').kind, "rate_limited")
        self.assertEqual(classify_failure(1, "HTTP 429 Too Many Requests (connection timeout)").kind, "rate_limited")
        self.assertEqual(classify_failure(1, "connection refused").kind, "network")
        self.assertEqual(classify_failure(1, 'Post "https://example.test": EOF').kind, "network")
        self.assertEqual(classify_failure(1, '{"error":"EOF"}').kind, "network")
        self.assertEqual(classify_failure(1, 'err="read tcp: EOF"').kind, "network")
        self.assertEqual(classify_failure(1, "device is offline").kind, "network")
        self.assertEqual(classify_failure(1, '{"error":"offline"}').kind, "network")
        self.assertEqual(classify_failure(1, "[offline]").kind, "network")
        self.assertEqual(classify_failure(1, 'access_type=offline; error: "offline"').kind, "network")
        # Ports, decimal/fraction digits, filenames, DNS labels, and OAuth offline params must NEVER false-trigger.
        self.assertEqual(classify_failure(1, "failed talking to 127.0.0.1:401").kind, "codex")
        self.assertEqual(classify_failure(1, "bucket 429/1000 left").kind, "codex")
        self.assertEqual(classify_failure(1, "ratio 0.401 unexpected").kind, "codex")
        self.assertEqual(classify_failure(1, "v1.401.2 build error").kind, "codex")
        self.assertEqual(classify_failure(1, "could not open 401.json").kind, "codex")
        self.assertEqual(classify_failure(1, "host 429.example.test failed").kind, "codex")
        self.assertEqual(classify_failure(1, "https://accounts.google.com/o/oauth2/auth?access_type=offline").kind, "codex")
        self.assertEqual(classify_failure(1, '{"access_type":"offline"}').kind, "codex")
        self.assertEqual(classify_failure(1, '{"access_type": "offline"}').kind, "codex")
        self.assertEqual(classify_failure(1, 'access_type="offline"').kind, "codex")
        self.assertEqual(classify_failure(1, "access_type='offline'").kind, "codex")
        self.assertEqual(classify_failure(1, "scope offline_access rejected").kind, "codex")
        port_err = classify_failure(1, "dial tcp 127.0.0.1:54013: connection refused")
        self.assertEqual((port_err.kind, port_err.http_class), ("network", "network"))
        self.assertEqual(classify_failure(1, "unknown error").kind, "codex")
        # Conflicting id_token_email vs embedded id_token JWT email must be rejected (returns None).
        from accountdeck.providers.antigravity import has_identity_conflict
        clean = antigravity_auth("beta@example.test", now=NOW)
        self.assertFalse(has_identity_conflict(clean))
        mixed = antigravity_auth("beta@example.test", now=NOW)
        mixed["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed["id_token_email"] = "alpha@example.test"
        self.assertTrue(has_identity_conflict(mixed))
        self.assertIsNone(email_of(mixed))
        self.assertIsNone(identity_key(mixed))

    def test_real_keychain_set_stdin_only_never_falls_back_to_argv(self):
        root = Path(tempfile.mkdtemp(prefix="ad-agy-kc-real-"))
        self.addCleanup(shutil.rmtree, root, True)
        Paths.synthetic(root)
        kc_path = root / "test.keychain-db"
        seen = []

        def fake_run(args, path=None, *, stdin=None):
            seen.append((list(args), path, stdin))
            return 0, b"", b""

        with mock.patch.object(keychain, "_run", side_effect=fake_run):
            keychain.set(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, "normal-token",
                         keychain=kc_path, replace=True, stdin_only=True)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0][0], ["-i"])
            self.assertIn(b"normal-token", seen[0][2])
            self.assertNotIn("-X", seen[0][0])
            # Oversized value with stdin_only=True MUST raise too_large without invoking _run / _set_long.
            oversized = "x" * 5000
            with self.assertRaises(keychain.KeychainError) as exc:
                keychain.set(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, oversized,
                             keychain=kc_path, replace=True, stdin_only=True)
            self.assertEqual(exc.exception.reason, "too_large")
            self.assertEqual(len(seen), 1)

    def test_process_classification_including_resolved_binary_name(self):
        root = Path(tempfile.mkdtemp(prefix="ad-agy-classify-"))
        self.addCleanup(shutil.rmtree, root, True)
        native_bin = root / "antigravity-native"
        native_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        paths = replace(Paths.synthetic(root), antigravity_exe=native_bin)
        rows = [
            ProcessInfo(pid=1, parent=1, name="agy", path="/Users/me/.local/bin/agy", ctime=1, cmdline="agy"),
            ProcessInfo(pid=2, parent=1, name="agy", path="/Users/me/.local/bin/agy", ctime=1, cmdline="agy acp"),
            ProcessInfo(pid=3, parent=1, name="agy", path="/Users/me/.local/bin/agy", ctime=1, cmdline="agy remote-control"),
            ProcessInfo(pid=4, parent=1, name="agy", path="/Users/me/.local/bin/agy", ctime=1, cmdline="agy mic-serve"),
            ProcessInfo(pid=5, parent=1, name="antigravity-native", path=str(native_bin), ctime=1, cmdline="antigravity-native"),
            ProcessInfo(pid=6, parent=1, name="antigravity-native", path=str(native_bin), ctime=1, cmdline="antigravity-native acp"),
            ProcessInfo(pid=7, parent=1, name="python3", path="/usr/bin/python3", ctime=1, cmdline="python3 agy"),
        ]
        kinds = [r.kind for r in with_kinds(rows, paths)]
        self.assertEqual(kinds, ["agy_session", "agy_host", "agy_host", "agy_host", "agy_session", "agy_host", "other"])
        # After a launcher update to a newer binary path, processes still running the earlier native binary still count.
        native_v2 = root / "antigravity-native-v2"
        native_v2.write_text("#!/bin/sh\n", encoding="utf-8")
        paths_v2 = replace(paths, antigravity_exe=native_v2)
        rows_v2 = [
            ProcessInfo(pid=5, parent=1, name="antigravity-native", path=str(native_bin), ctime=1, cmdline="antigravity-native"),
            ProcessInfo(pid=8, parent=1, name="antigravity-native-v2", path=str(native_v2), ctime=1, cmdline="antigravity-native-v2"),
        ]
        self.assertEqual([r.kind for r in with_kinds(rows_v2, paths_v2)], ["agy_session", "agy_session"])


class KeychainStoreTest(unittest.TestCase):
    """Tests AntigravityCredStore, Keychain size guard, dual-store switching, and Keychain recovery
    against a pure in-memory FakeKeychain (never calling /usr/bin/security or touching macOS Keychain)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ad-agy-kc-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.paths = Paths.synthetic(self.root)
        build_fake_home(self.paths, codex_identity=str(uuid.uuid4()), antigravity_email="main@example.test")
        self.kc_path = str(self.root / "fake.keychain-db")
        self.fk = FakeKeychain()
        patcher = self.fk.patch()
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_engine(self):
        procs = FakeProcessController(self.paths)
        agy = Antigravity(self.paths, procs, keychain_path=self.kc_path)
        engine = Engine(
            self.paths,
            providers={"codex": FakeCodex(self.paths), "antigravity": agy},
            procs=procs, vault=Vault(self.paths.data_dir / "vault", protect=test_cipher),
            status_sources={}, start=False, inline=True,
            timings=Timings(lock_wait=1.0),
        )
        self.addCleanup(engine.stop)
        return engine, agy

    def test_keychain_write_read_removes_stale_file_and_fails_closed_when_locked(self):
        store = AntigravityCredStore(self.paths, keychain_path=self.kc_path)
        vault = Vault(self.paths.data_dir / "vault", protect=test_cipher)
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        store.write_keychain_raw(encode_keyring(main))
        atomic_write(store.token_path, json_bytes(main))
        self.assertEqual(identity_key(store.read()), "main@example.test")
        tx = FileTransaction(vault, [self.paths.antigravity_config])
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        seen_at_set = []

        def check_persisted(_s, _a, _v, _stdin):
            on_disk = vault.get(tx.key)
            seen_at_set.append((len(on_disk.get("changes") or []), len(on_disk.get("keychain_changes") or [])))

        self.fk.on_set = check_persisted
        store.write(tx, side)
        self.fk.on_set = None
        self.assertEqual(seen_at_set, [(1, 1)])
        self.assertEqual(identity_key(store.read()), "side@example.test")
        self.assertFalse(store.token_path.exists())
        tx.commit()
        # Locked keychain with stale file on disk MUST fail closed (never read file).
        atomic_write(store.token_path, json_bytes(main))
        self.fk.locked = True
        with self.assertRaises(DeckError) as exc:
            store.read_raw()
        self.assertEqual(exc.exception.code, "busy")
        now = [NOW]
        adapter = Antigravity(self.paths, clock=lambda: now[0], keychain_path=self.kc_path)
        calls_before = len(self.fk.calls)
        active = adapter.active_identity()
        self.assertEqual((active.status, active.reason), ("unknown", "busy"))
        self.assertEqual(len(self.fk.calls), calls_before + 1)
        # Immediate non-fresh retry hits backoff and skips Keychain; fresh=True tries again.
        active2 = adapter.active_identity(fresh=False)
        self.assertEqual((active2.status, active2.reason), ("unknown", "busy"))
        self.assertEqual(len(self.fk.calls), calls_before + 1)
        adapter.active_identity(fresh=True)
        self.assertEqual(len(self.fk.calls), calls_before + 2)
        self.fk.locked = False

    def test_oversized_token_rejected_in_keychain_mode_but_allowed_in_file_fallback(self):
        engine, agy = self._make_engine()
        store = agy.store
        vault = engine.vault
        big = antigravity_auth("big@example.test", now=NOW)
        big["extra_blob"] = "x" * 3200
        self.assertGreater(len(encode_keyring(big)), MAX_KEYCHAIN_VALUE)
        # Oversized incoming target refused BEFORE calling keychain.set.
        main = antigravity_auth("main@example.test", now=NOW)
        store.write_keychain_raw(encode_keyring(main))
        store.token_path.unlink(missing_ok=True)
        tx = FileTransaction(vault, [self.paths.antigravity_config])
        set_calls_before = sum(1 for c in self.fk.calls if c[0] == "set")
        with self.assertRaises(DeckError) as exc:
            store.write(tx, big)
        self.assertEqual(exc.exception.code, "unsupported")
        self.assertEqual(sum(1 for c in self.fk.calls if c[0] == "set"), set_calls_before)
        # Oversized outgoing live login refused in BOTH plan AND store.write so Recover can never deadlock.
        side = antigravity_auth("side@example.test", now=NOW)
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(big)
        plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        self.assertIn("unsupported", [b["code"] for b in plan["blockers"]])
        with self.assertRaises(DeckError) as exc2:
            store.write(FileTransaction(vault, [self.paths.antigravity_config]), side)
        self.assertEqual(exc2.exception.code, "unsupported")
        # Quote-heavy raw value <= MAX_KEYCHAIN_VALUE whose escaped `security -i` line > MAX_LINE is rejected.
        quoted = '"' * 2600
        self.assertLessEqual(len(quoted), MAX_KEYCHAIN_VALUE)
        self.assertFalse(store.fits_keychain(quoted))
        with self.assertRaises(DeckError) as exc3:
            store.write_keychain_raw(quoted)
        self.assertEqual(exc3.exception.code, "unsupported")
        # File-fallback mode (Keychain empty, token file exists): writes the oversized token to disk cleanly.
        self.fk.items.clear()
        atomic_write(store.token_path, json_bytes(main))
        tx2 = FileTransaction(vault, [self.paths.antigravity_config])
        store.write(tx2, big)
        self.assertEqual(identity_key(store.read()), "big@example.test")
        tx2.commit()

    def test_active_identity_skips_keychain_when_not_installed_and_no_file(self):
        # Simulate live paths with no installed `agy` binary and no token file.
        live_like = replace(self.paths, mode="live", antigravity_exe=None)
        self.paths.antigravity_config.joinpath(TOKEN_FILE).unlink(missing_ok=True)
        adapter = Antigravity(live_like)
        with mock.patch("accountdeck.platform.facts_mac.antigravity_exe", side_effect=DeckError("missing", "not_installed")):
            active = adapter.active_identity(fresh=False)
        self.assertEqual(active.status, "absent")
        self.assertEqual(self.fk.calls, [])

    def test_keychain_switch_preserves_distinct_fallback_file_and_unlink_eacces_does_not_loop(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        distinct_file = antigravity_auth("distinct@example.test", now=NOW)
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(distinct_file))
        engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        # Switch to side: distinct fallback file MUST be preserved into the vault before deletion.
        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()):
            plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": plan["plan_id"], "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(identity_key(agy.store.read()), "side@example.test")
        self.assertFalse(agy.token_path.exists())
        self.assertIsNotNone(engine.store.find("antigravity", "distinct@example.test"))

        # Interrupted switch with NO prior fallback, where a stray fallback appeared afterwards:
        # 1) Normal Recover unlinks the stray fallback so Keychain and disk never stay split.
        tx0 = FileTransaction(engine.vault, engine.roots())
        tx0.doc.update(provider="antigravity", purpose="switch", outgoing="side@example.test")
        agy.store.write(tx0, main)
        atomic_write(agy.token_path, json_bytes(main))
        engine.recovery = recover_transactions(engine.vault)
        rplan0 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan0["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(identity_key(agy.store.read()), "side@example.test")
        self.assertFalse(agy.token_path.exists())

        # 2) Same stray fallback when unlink raises EACCES: unlink IS attempted, Keychain restored, no StillNeeded loop.
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="side@example.test")
        agy.store.write(tx, main)
        atomic_write(agy.token_path, json_bytes(main))
        engine.recovery = recover_transactions(engine.vault)
        orig_unlink = Path.unlink
        denied = [0]

        def deny_token_unlink(path_obj, *args, **kwargs):
            if path_obj == agy.token_path:
                denied[0] += 1
                raise PermissionError("EACCES")
            return orig_unlink(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "unlink", deny_token_unlink):
            rplan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rplan["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertGreaterEqual(denied[0], 1)
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(identity_key(agy.store.read()), "side@example.test")
        self.assertEqual(engine.recovery, [])

    def test_recover_restores_recorded_fallback_and_signed_out_unlink_is_required(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        fb = antigravity_auth("fb@example.test", now=NOW)
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(fb))
        # Interrupted switch recorded both Keychain=main and fallback=fb, wrote Keychain=side, unlinked fb.
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        agy.store.write(tx, side)
        self.assertFalse(agy.token_path.exists())
        engine.recovery = recover_transactions(engine.vault)
        rplan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        # Both Keychain AND recorded pre-switch fallback file are restored.
        self.assertEqual(identity_key(agy.store.read()), "main@example.test")
        self.assertEqual(identity_key(read_json(agy.token_path)), "fb@example.test")

        # Signed-out restore with an unrecorded fallback file keeps that file live (never claims signed out).
        agy.store.clear_keychain()
        agy.token_path.unlink(missing_ok=True)
        tx_unrec = FileTransaction(engine.vault, engine.roots())
        tx_unrec.doc.update(provider="antigravity", purpose="switch", outgoing=None)
        agy.store.write(tx_unrec, side)
        atomic_write(agy.token_path, json_bytes(side))
        engine.recovery = recover_transactions(engine.vault)
        rplan_u = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan_u["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertIn("uses the sign-in on disk", engine.snapshot()["report"]["summary"].lower())
        self.assertEqual(identity_key(agy.store.read()), "side@example.test")

        # Signed-out restore with a conflicting recorded fallback whose unlink raises EACCES MUST keep record open.
        mixed = antigravity_auth("beta@example.test", now=NOW)
        mixed["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed["id_token_email"] = "alpha@example.test"
        side_kc = encode_keyring(side)
        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = side_kc
        atomic_write(agy.token_path, json_bytes(side))
        tx2 = FileTransaction(engine.vault, engine.roots())
        tx2.doc.update(
            provider="antigravity", purpose="switch", outgoing=None,
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": None, "after": digest(side_kc.encode("utf-8"))}],
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(json_bytes(mixed)).decode("ascii"), "after": None}],
        )
        tx2.save()
        engine.recovery = recover_transactions(engine.vault)
        orig_unlink = Path.unlink

        def deny_token_unlink(path_obj, *args, **kwargs):
            if path_obj == agy.token_path:
                raise PermissionError("EACCES")
            return orig_unlink(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "unlink", deny_token_unlink):
            rplan2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rplan2["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)

    def test_symlink_unreadable_fallback_and_unsearchable_parent_guards(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        # 1. Symlink escaping antigravity_config is rejected without reading or chmoding target (including in Recover).
        outside = self.root / "outside-secret.json"
        outside.write_bytes(json_bytes(side))
        os.chmod(outside, 0o640)
        agy.store.write_keychain_raw(encode_keyring(main))
        tx_sym = FileTransaction(engine.vault, engine.roots())
        tx_sym.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        agy.store.write(tx_sym, side)
        agy.token_path.unlink(missing_ok=True)
        agy.token_path.symlink_to(outside)
        with self.assertRaises(DeckError) as exc:
            agy.store.read_file_raw()
        self.assertEqual(exc.exception.code, "safety")
        engine.recovery = recover_transactions(engine.vault)
        rplan_sym = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan_sym["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(identity_key(agy.store.read()), "main@example.test")
        self.assertEqual(outside.stat().st_mode & 0o777, 0o640)
        self.assertTrue(agy.token_path.is_symlink())
        # File-mode Recover with symlink keeps record open and never chmods outside target.
        tx_file_sym = FileTransaction(engine.vault, engine.roots())
        tx_file_sym.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                               changes=[{"path": str(agy.token_path),
                                         "before": base64.b64encode(json_bytes(main)).decode("ascii"), "after": "x"}])
        tx_file_sym.save()
        engine.recovery = recover_transactions(engine.vault)
        rplan_fs = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan_fs["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(outside.stat().st_mode & 0o777, 0o640)
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        tx_file_sym.close()
        engine.recovery = []
        agy.token_path.unlink()

        # 1b. Named pipe (FIFO) at token_path is rejected immediately without hanging.
        os.mkfifo(agy.token_path)
        self.addCleanup(lambda: agy.token_path.exists() and agy.token_path.unlink())
        with self.assertRaises(DeckError) as fifo_exc:
            agy.store.read_file_raw()
        self.assertEqual(fifo_exc.exception.code, "safety")
        agy.token_path.unlink()

        # 2. Unreadable fallback in Keychain mode does NOT wedge Recover forever across all clients.
        agy.store.write_keychain_raw(encode_keyring(main))
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        agy.store.write(tx, side)
        atomic_write(agy.token_path, json_bytes(side))
        os.chmod(agy.token_path, 0o000)
        self.addCleanup(lambda: agy.token_path.exists() and os.chmod(agy.token_path, 0o600))
        engine.recovery = recover_transactions(engine.vault)
        with mock.patch("os.chmod", side_effect=PermissionError("EPERM")):
            rplan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rplan["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(identity_key(agy.store.read()), "main@example.test")
        self.assertEqual(engine.recovery, [])
        os.chmod(agy.token_path, 0o600)
        agy.token_path.unlink(missing_ok=True)

        # 3. Unsearchable parent dir raises DeckError instead of pretending fallback file is absent.
        os.chmod(self.paths.antigravity_config, 0o000)
        self.addCleanup(lambda: os.chmod(self.paths.antigravity_config, 0o700))
        with self.assertRaises(DeckError) as exc2:
            agy.store.read_file_raw()
        self.assertEqual(exc2.exception.code, "identity")
        os.chmod(self.paths.antigravity_config, 0o700)

    def test_inactive_fallback_does_not_displace_keychain_and_recover_guards_spent_and_mismatch(self):
        engine, agy = self._make_engine()
        main_kc = antigravity_auth("main@example.test", now=NOW)
        main_kc["token"]["refresh_token"] = "kc-current-rt"
        main_kc["token"].pop("expiry", None)
        main_fb = antigravity_auth("main@example.test", now=NOW)
        main_fb["token"]["refresh_token"] = "fb-older-rt"
        main_fb["token"].pop("expiry", None)
        side = antigravity_auth("side@example.test", now=NOW)
        agy.store.write_keychain_raw(encode_keyring(main_kc))
        atomic_write(agy.token_path, json_bytes(main_fb))
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        # Switch saves Keychain main_kc and quarantines main_fb instead of displacing main_kc on equal/missing expiry!
        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()):
            plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": plan["plan_id"], "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        main_row = engine.store.find("antigravity", "main@example.test")
        self.assertEqual(engine.vault.get(main_row["id"])["token"]["refresh_token"], "kc-current-rt")
        self.assertTrue(list((Path(self.paths.data_dir) / "vault").glob("quarantine-antigravity-fallback-*")))

        # Recover rejects spent before_doc even if its expiry is later, and rejects mismatched-identity before_doc.
        main_newer = antigravity_auth("main@example.test", now=NOW)
        main_newer["token"]["refresh_token"] = "kc-newer-rt"
        main_newer["token"]["expiry"] = "2027-01-01T00:00:00Z"
        self.assertEqual(engine.accounts._put_rotating("antigravity", main_row["id"], main_newer, "probe", expected=main_kc),
                         "accepted")
        spent_before = json.loads(json.dumps(main_kc))
        spent_before["token"]["expiry"] = "2099-01-01T00:00:00Z"
        tx_spent = FileTransaction(engine.vault, engine.roots())
        tx_spent.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                               "before": encode_keyring(spent_before), "after": "x"}])
        tx_spent.save()
        engine.recovery = recover_transactions(engine.vault)
        rplan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "kc-newer-rt")

        # Mismatched-identity before_doc is never installed while announcing outgoing.
        third = antigravity_auth("third@example.test", now=NOW)
        third["token"]["expiry"] = "2099-01-01T00:00:00Z"
        tx_mis = FileTransaction(engine.vault, engine.roots())
        tx_mis.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                          keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                             "before": encode_keyring(third), "after": "x"}])
        tx_mis.save()
        engine.recovery = recover_transactions(engine.vault)
        rplan2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan2["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(identity_key(agy.store.read()), "main@example.test")

    def test_recover_revalidates_fallback_at_unlink_boundary_and_unlock_plan_clears_backoff(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        late = antigravity_auth("late@example.test", now=NOW)
        agy.store.write_keychain_raw(encode_keyring(main))
        agy.token_path.unlink(missing_ok=True)
        engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        # Unlock right after a locked Keychain backoff: immediate switch-plan reads fresh with NO false identity blocker.
        self.fk.locked = True
        engine.sense_active()
        self.assertFalse(engine.identity_known["antigravity"])
        self.fk.locked = False
        plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        self.assertEqual(plan["blockers"], [])
        self.assertTrue(engine.identity_known["antigravity"])

        # Replacement fallback created during blocking Keychain write in Recover MUST NOT be unlinked!
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        agy.store.write(tx, side)
        engine.recovery = recover_transactions(engine.vault)
        self.fk.on_set = lambda _s, _a, _v, _st: atomic_write(agy.token_path, json_bytes(late))
        try:
            rplan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rplan["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        finally:
            self.fk.on_set = None
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertTrue(agy.token_path.exists())
        self.assertEqual(identity_key(read_json(agy.token_path)), "late@example.test")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)

    def test_recover_rejects_spent_or_mismatched_before_without_vault_and_blocks_argv_overflow(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        # 1. Wrong-identity before_doc with NO vault or fallback copy for outgoing: set aside, NEVER install third.
        agy.token_path.unlink(missing_ok=True)
        agy.store.write_keychain_raw(encode_keyring(side))
        tx_mis = FileTransaction(engine.vault, engine.roots())
        tx_mis.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                          keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                             "before": encode_keyring(third), "after": "x"}])
        tx_mis.save()
        engine.recovery = recover_transactions(engine.vault)
        rplan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(identity_key(agy.store.read()), "side@example.test")
        self.assertEqual(engine.recovery, [])

        # 2. Spent before_doc with frozen outgoing row (no usable vault copy): set aside, NEVER install spent copy.
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        main_newer = json.loads(json.dumps(main))
        main_newer["token"]["refresh_token"] = "main-rt-2"
        main_newer["token"]["expiry"] = "2099-01-01T00:00:00Z"
        self.assertEqual(engine.accounts._put_rotating("antigravity", main_id, main_newer, "probe", expected=main),
                         "accepted")
        engine.store.update(main_id, owner="moved")
        tx_spent = FileTransaction(engine.vault, engine.roots())
        tx_spent.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                               "before": encode_keyring(main), "after": "x"}])
        tx_spent.save()
        engine.recovery = recover_transactions(engine.vault)
        rplan2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan2["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(identity_key(agy.store.read()), "side@example.test")

        # 3. Oversized restore target in Recover: no-op skip if already in Keychain, strict stdin-only refusal otherwise.
        big = antigravity_auth("big@example.test", now=NOW)
        big["extra_blob"] = "x" * 3400
        big_raw = encode_keyring(big)
        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = big_raw
        tx_noop = FileTransaction(engine.vault, engine.roots())
        tx_noop.doc.update(provider="antigravity", purpose="switch", outgoing="big@example.test",
                           keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                              "before": big_raw, "after": "x"}])
        tx_noop.save()
        engine.recovery = recover_transactions(engine.vault)
        sets_before = sum(1 for c in self.fk.calls if c[0] == "set")
        rplan3 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan3["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(sum(1 for c in self.fk.calls if c[0] == "set"), sets_before)
        # When live Keychain differs, Recover sets the oversized record aside without calling set or argv fallback.
        agy.store.write_keychain_raw(encode_keyring(side))
        tx_big = FileTransaction(engine.vault, engine.roots())
        tx_big.doc.update(provider="antigravity", purpose="switch", outgoing="big@example.test",
                          keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                             "before": big_raw, "after": "x"}])
        tx_big.save()
        engine.recovery = recover_transactions(engine.vault)
        sets_before_big = sum(1 for c in self.fk.calls if c[0] == "set")
        rplan4 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan4["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(self.fk.argv_attempts, [])
        self.assertEqual(sum(1 for c in self.fk.calls if c[0] == "set"), sets_before_big)
        self.assertEqual(recover_transactions(engine.vault), [])
        self.assertEqual(engine.recovery, [])
        self.assertTrue(any("too large" in n["message"].lower() for n in engine.snapshot()["notices"]))
        self.assertEqual(identity_key(agy.store.read()), "side@example.test")

    def test_recover_prefers_fitting_copy_and_handles_backup_verify_io_error(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        big_main = json.loads(json.dumps(main))
        big_main["extra_blob"] = "x" * 3400
        big_main["token"]["expiry"] = "2099-01-01T00:00:00Z"
        main_id = engine.accounts.save("antigravity", big_main, agy.identity(big_main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        agy.token_path.unlink(missing_ok=True)
        agy.store.write_keychain_raw(encode_keyring(side))
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                      keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                         "before": encode_keyring(main), "after": "x"}])
        tx.save()
        engine.recovery = recover_transactions(engine.vault)
        # 1. Transient OSError ONLY on the 2nd vault.get(side_id) (inside _vault_holds_tokens after _put_rotating
        #    declines the equal token) MUST raise StillNeeded and keep the record open.
        orig_get = engine.vault.get
        side_calls = [0]

        def fail_side_verify(key, *args, **kwargs):
            if key == side_id:
                side_calls[0] += 1
                if side_calls[0] == 2:
                    raise OSError("temporary vault read error")
            return orig_get(key, *args, **kwargs)

        with mock.patch.object(engine.vault, "get", side_effect=fail_side_verify):
            rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(side_calls[0], 2)
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)

        # 2. Transient OSError on vault.get(main_id) inside _best_outgoing_doc ALSO raises StillNeeded (not set aside).
        def fail_main_read(key, *args, **kwargs):
            if key == main_id:
                raise OSError("temporary outgoing vault read error")
            return orig_get(key, *args, **kwargs)

        with mock.patch.object(engine.vault, "get", side_effect=fail_main_read):
            rp_m = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp_m["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)

        # 3. Once vault reads normally, Recover picks the fitting `before` copy over the oversized vault copy.
        rp2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rp2["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(self.fk.argv_attempts, [])
        self.assertEqual(agy.store.read()["token"]["refresh_token"], main["token"]["refresh_token"])
        self.assertEqual(engine.recovery, [])

    def test_recover_outgoing_fallback_stale_vs_fresh_and_switch_incomplete_keychain(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side_old = antigravity_auth("side@example.test", now=NOW)
        side_old["token"]["refresh_token"] = "side-old-rt"
        side_new = json.loads(json.dumps(side_old))
        side_new["token"]["refresh_token"] = "side-new-rt"
        side_new["token"]["expiry"] = "2099-01-01T00:00:00Z"
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side_old, agy.identity(side_old), source="login")
        self.assertEqual(engine.accounts._put_rotating("antigravity", side_id, side_new, "probe", expected=side_old),
                         "accepted")
        # 1. Stale recorded fallback (even when Keychain is empty!) must NOT displace outgoing main in vault.
        main_stale_fb = json.loads(json.dumps(main))
        main_stale_fb["token"]["refresh_token"] = "fb-stale-outgoing-rt"
        main_stale_fb["token"]["expiry"] = "2099-06-01T00:00:00Z"
        fb_bytes = json_bytes(main_stale_fb)
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, fb_bytes)
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                      changes=[{"path": str(agy.token_path),
                                "before": base64.b64encode(fb_bytes).decode("ascii"), "after": None}],
                      keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                         "before": encode_keyring(main), "after": "x"}])
        tx.save()
        engine.recovery = recover_transactions(engine.vault)
        rplan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], main["token"]["refresh_token"])
        self.assertEqual(agy.store.read()["token"]["refresh_token"], main["token"]["refresh_token"])
        q_step1 = [test_cipher(p.read_bytes(), decrypt=True)
                   for p in (Path(self.paths.data_dir) / "vault").glob("quarantine-antigravity-recover-*")]
        self.assertIn(fb_bytes, q_step1)

        # 2. Fresh SSH fallback for outgoing main IS accepted into vault, restored to Keychain, kept on disk instead
        #    of overwritten with stale recorded_file_before, AND declined live Keychain (side_old) is quarantined!
        main_fresh_ssh = json.loads(json.dumps(main))
        main_fresh_ssh["token"]["refresh_token"] = "ssh-fresh-main-rt"
        main_fresh_ssh["token"]["expiry"] = "2099-09-01T00:00:00Z"
        agy.store.write_keychain_raw(encode_keyring(side_old))
        atomic_write(agy.token_path, json_bytes(main_fresh_ssh))
        tx2 = FileTransaction(engine.vault, engine.roots())
        tx2.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                       changes=[{"path": str(agy.token_path),
                                 "before": base64.b64encode(fb_bytes).decode("ascii"), "after": None}],
                       keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": encode_keyring(main), "after": "x"}])
        tx2.save()
        engine.recovery = recover_transactions(engine.vault)
        rplan2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan2["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(engine.vault.get(side_id)["token"]["refresh_token"], "side-new-rt")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "ssh-fresh-main-rt")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "ssh-fresh-main-rt")
        self.assertEqual(read_json(agy.token_path)["token"]["refresh_token"], "ssh-fresh-main-rt")
        q_payloads = [test_cipher(p.read_bytes(), decrypt=True)
                      for p in (Path(self.paths.data_dir) / "vault").glob("quarantine-antigravity-recover-*")]
        self.assertIn(encode_keyring(side_old).encode("utf-8"), q_payloads)

        # 3. Partial-Recover retry with NO recorded fallback: fresh SSH fallback A3 arrives -> accepted AND kept on disk!
        main_ssh_3 = json.loads(json.dumps(main_fresh_ssh))
        main_ssh_3["token"]["refresh_token"] = "ssh-fresh-retry-rt"
        main_ssh_3["token"]["expiry"] = "2099-12-01T00:00:00Z"
        atomic_write(agy.token_path, json_bytes(main_ssh_3))
        tx3 = FileTransaction(engine.vault, engine.roots())
        tx3.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                       keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": encode_keyring(main), "after": "x"}])
        tx3.save()
        engine.recovery = recover_transactions(engine.vault)
        rplan3 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rplan3["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "ssh-fresh-retry-rt")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "ssh-fresh-retry-rt")
        self.assertEqual(read_json(agy.token_path)["token"]["refresh_token"], "ssh-fresh-retry-rt")

    def test_switch_preserves_late_fallback_deduplicates_quarantine_and_handles_incomplete_keychain(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        # 1. Incomplete Keychain + complete fallback of unsaved account: fallback is saved before switching.
        unsaved = antigravity_auth("fallback-only@example.test", now=NOW)
        incomplete = json.loads(json.dumps(unsaved))
        incomplete["token"]["refresh_token"] = ""
        agy.store.write_keychain_raw(encode_keyring(incomplete))
        atomic_write(agy.token_path, json_bytes(unsaved))
        engine.sense_active(fresh="antigravity")
        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()):
            sw = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": sw["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        saved_fb = engine.store.find("antigravity", "fallback-only@example.test")
        self.assertIsNotNone(saved_fb)
        self.assertEqual(engine.vault.get(saved_fb["id"])["token"]["refresh_token"], unsaved["token"]["refresh_token"])

        # 2. Fallback appearing inside write_profile() (AFTER _restore()) is preserved before _write_keychain unlinks it.
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        agy.store.write_keychain_raw(encode_keyring(main))
        agy.token_path.unlink(missing_ok=True)
        late_fb = antigravity_auth("late-fb@example.test", now=NOW)
        orig_wp = switch_antigravity.AntigravitySwitch.write_profile

        def drop_fallback_at_write(self_sw, profile, tx):
            atomic_write(agy.token_path, json_bytes(late_fb))
            return orig_wp(self_sw, profile, tx)

        engine.sense_active(fresh="antigravity")
        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()), \
             mock.patch.object(switch_antigravity.AntigravitySwitch, "write_profile", drop_fallback_at_write):
            sw2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": sw2["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertFalse(agy.token_path.exists())
        self.assertIsNotNone(engine.store.find("antigravity", "late-fb@example.test"))

        # 3. Unchanged declined fallback produces only ONE quarantine record across save() + _write_keychain().
        main_declined = json.loads(json.dumps(main))
        main_declined["token"]["refresh_token"] = "declined-fb-once"
        main_declined["token"].pop("expiry", None)
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(main_declined))
        vault_dir = Path(self.paths.data_dir) / "vault"
        before_q = set(vault_dir.glob("quarantine-antigravity-fallback-*"))
        engine.sense_active(fresh="antigravity")
        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()):
            sw3 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": sw3["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        new_q = set(vault_dir.glob("quarantine-antigravity-fallback-*")) - before_q
        self.assertEqual(len(new_q), 1)
        self.assertIsNotNone(engine.vault.get(main_id))

    def test_switch_late_target_fallback_and_primary_renewal_with_dedup_key(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        orig_wp = switch_antigravity.AntigravitySwitch.write_profile
        vault_dir = Path(self.paths.data_dir) / "vault"

        # 1. Late target-account renewal in fallback during write_profile() updates vault and ABORTS before writing
        #    the older/spent profile or unlinking the newer file.
        side_newer = json.loads(json.dumps(side))
        side_newer["token"]["refresh_token"] = "side-late-target-rt"
        side_newer["token"]["expiry"] = "2099-09-01T00:00:00Z"
        agy.store.write_keychain_raw(encode_keyring(main))
        agy.token_path.unlink(missing_ok=True)
        engine.sense_active(fresh="antigravity")
        sets_before = sum(1 for c in self.fk.calls if c[0] == "set")

        def drop_target_at_write(self_sw, profile, tx):
            atomic_write(agy.token_path, json_bytes(side_newer))
            return orig_wp(self_sw, profile, tx)

        with mock.patch.object(switch_antigravity.AntigravitySwitch, "write_profile", drop_target_at_write):
            p1 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": p1["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        rep1 = engine.snapshot()["report"]
        self.assertEqual((rep1["outcome"], rep1["error"]["code"]), ("failed", "identity"))
        self.assertEqual(sum(1 for c in self.fk.calls if c[0] == "set") - sets_before, 0)
        self.assertEqual(engine.vault.get(side_id)["token"]["refresh_token"], "side-late-target-rt")
        self.assertEqual(read_json(agy.token_path)["token"]["refresh_token"], "side-late-target-rt")

        # 2. Primary Keychain renews A0->A1 inside write_profile() while fallback still holds A0 (matched at save()):
        #    A1 is saved to vault AND A0 fallback is quarantined instead of skipped by dedup!
        main_v2 = json.loads(json.dumps(main))
        main_v2["token"]["refresh_token"] = "main-renewed-at-write-rt"
        main_v2["token"]["expiry"] = "2099-10-01T00:00:00Z"
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(main))
        q_before = set(vault_dir.glob("quarantine-antigravity-fallback-*"))
        engine.sense_active(fresh="antigravity")

        def renew_primary_at_write(self_sw, profile, tx):
            self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(main_v2)
            return orig_wp(self_sw, profile, tx)

        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()), \
             mock.patch.object(switch_antigravity.AntigravitySwitch, "write_profile", renew_primary_at_write):
            p2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": p2["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "main-renewed-at-write-rt")
        new_q = [test_cipher(p.read_bytes(), decrypt=True)
                 for p in set(vault_dir.glob("quarantine-antigravity-fallback-*")) - q_before]
        self.assertIn(json_bytes(main), new_q)

    def test_post_read_process_consent_and_file_mode_scan_order(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        orig_get_kc = agy.store._get_keychain
        orig_tx_save = FileTransaction.save
        real_time = time.time

        # 1. Process starts OR consent expires DURING the first post-save Keychain read: caught by post-read before_mutate!
        for mode, expected_code in (("busy", "busy"), ("expire", "stale_plan")):
            agy.store.write_keychain_raw(encode_keyring(main))
            engine.sense_active(fresh="antigravity")
            plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            sets_pre = sum(1 for c in self.fk.calls if c[0] == "set")
            post_save, fired, started, expired = [False], [False], [], [False]

            def wrapped_save(tx_self, _ps=post_save):
                orig_tx_save(tx_self)
                if tx_self.doc.get("keychain_changes"):
                    _ps[0] = True

            def hooked_get(_m=mode, _ps=post_save, _f=fired, _st=started, _ex=expired):
                val = orig_get_kc()
                if _ps[0] and not _f[0]:
                    _f[0] = True
                    if _m == "busy":
                        _st.append(engine.procs.add_antigravity("agy_session"))
                    else:
                        _ex[0] = True
                return val

            with mock.patch.object(FileTransaction, "save", wrapped_save), \
                 mock.patch.object(agy.store, "_get_keychain", side_effect=hooked_get), \
                 mock.patch.object(time, "time",
                                   lambda _e=expired: real_time() + engine.timings.consent_ttl + 60.0 if _e[0] else real_time()):
                engine.action("switch", {"provider": "antigravity", "plan_id": plan["plan_id"],
                                         "id": side_id, "consent": "now"})
                self.assertTrue(engine.runner.wait(30))
            if started:
                engine.procs.exit_process(started[0].pid)
            rep = engine.snapshot()["report"]
            self.assertTrue(fired[0], mode)
            self.assertEqual((rep["outcome"], rep["error"]["code"],
                              sum(1 for c in self.fk.calls if c[0] == "set") - sets_pre),
                             ("failed", expected_code, 0), mode)
            self.assertEqual(engine.recovery, [], mode)

        # 2. File-mode `_write_file`: live file changes DURING post-save process scan (`before_mutate` #2) -> caught!
        from accountdeck.providers import antigravity as agy_mod
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(main))
        engine.sense_active(fresh="antigravity")
        orig_check = switch_antigravity.AntigravitySwitch._check_before_mutate
        scan_calls = [0]

        def swap_during_file_scan(self_sw):
            orig_check(self_sw)
            scan_calls[0] += 1
            if scan_calls[0] == 2:
                atomic_write(agy.token_path, json_bytes(third))

        pf = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        with mock.patch.object(switch_antigravity.AntigravitySwitch, "_check_before_mutate", swap_during_file_scan), \
             mock.patch.object(agy_mod, "atomic_write", wraps=agy_mod.atomic_write) as write_spy:
            engine.action("switch", {"provider": "antigravity", "plan_id": pf["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        repf = engine.snapshot()["report"]
        self.assertEqual((repf["outcome"], repf["error"]["code"], write_spy.call_count), ("failed", "identity", 0))
        self.assertEqual(identity_key(read_json(agy.token_path)), "third@example.test")
        self.assertEqual(engine.recovery, [])

    def test_post_save_keychain_guards_and_real_codex_switch_respects_backoff(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        agy.store.write_keychain_raw(encode_keyring(main))
        engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        orig_tx_save = FileTransaction.save

        def run_with_post_save(hook):
            fired = [False]
            plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            sets_before = sum(1 for c in self.fk.calls if c[0] == "set")

            def wrapped_save(tx_self):
                orig_tx_save(tx_self)
                if not fired[0] and tx_self.doc.get("keychain_changes"):
                    fired[0] = True
                    hook()

            with mock.patch.object(FileTransaction, "save", wrapped_save):
                engine.action("switch", {"provider": "antigravity", "plan_id": plan["plan_id"],
                                         "id": side_id, "consent": "now"})
                self.assertTrue(engine.runner.wait(30))
            self.assertTrue(fired[0])
            return engine.snapshot()["report"], sum(1 for c in self.fk.calls if c[0] == "set") - sets_before

        # 1. Consent expires AFTER tx.save(): aborted before keychain.set, _wrote=False closes tx cleanly.
        real_time = time.time
        expired = [False]
        with mock.patch.object(time, "time",
                               lambda: real_time() + engine.timings.consent_ttl + 60.0 if expired[0] else real_time()):
            rep1, writes1 = run_with_post_save(lambda: expired.__setitem__(0, True))
        self.assertEqual((rep1["outcome"], rep1["error"]["code"], writes1), ("failed", "stale_plan", 0))
        self.assertEqual(engine.recovery, [])

        # 2. An `agy` session starts AFTER tx.save(): aborted before keychain.set with code="busy".
        started_proc = []
        rep2, writes2 = run_with_post_save(lambda: started_proc.append(engine.procs.add_antigravity("agy_session")))
        engine.procs.exit_process(started_proc[0].pid)
        self.assertEqual((rep2["outcome"], rep2["error"]["code"], writes2), ("failed", "busy", 0))
        self.assertEqual(engine.recovery, [])

        # 3. Live Keychain swaps AFTER post-save process scan (`before_mutate`): STILL caught before keychain.set!
        orig_check = switch_antigravity.AntigravitySwitch._check_before_mutate
        scan_calls = [0]

        def swap_after_post_save_scan(self_sw):
            orig_check(self_sw)
            scan_calls[0] += 1
            if scan_calls[0] == 2:
                self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(third)

        plan3 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        sets3 = sum(1 for c in self.fk.calls if c[0] == "set")
        with mock.patch.object(switch_antigravity.AntigravitySwitch, "_check_before_mutate", swap_after_post_save_scan):
            engine.action("switch", {"provider": "antigravity", "plan_id": plan3["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        rep3 = engine.snapshot()["report"]
        self.assertEqual((rep3["outcome"], rep3["error"]["code"],
                          sum(1 for c in self.fk.calls if c[0] == "set") - sets3), ("failed", "identity", 0))
        self.assertEqual(identity_key(agy.store.read()), "third@example.test")
        self.assertEqual(engine.recovery, [])

        # 4. Live Keychain swaps BEFORE store.write() (between _restore() and write()): caught by _check_expected.
        agy.store.write_keychain_raw(encode_keyring(main))
        engine.sense_active(fresh="antigravity")
        orig_write_profile = switch_antigravity.AntigravitySwitch.write_profile

        def swap_before_write(self_sw, profile, tx):
            self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(third)
            return orig_write_profile(self_sw, profile, tx)

        plan4 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        sets4 = sum(1 for c in self.fk.calls if c[0] == "set")
        with mock.patch.object(switch_antigravity.AntigravitySwitch, "write_profile", swap_before_write):
            engine.action("switch", {"provider": "antigravity", "plan_id": plan4["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        rep4 = engine.snapshot()["report"]
        self.assertEqual((rep4["outcome"], rep4["error"]["code"],
                          sum(1 for c in self.fk.calls if c[0] == "set") - sets4), ("failed", "identity", 0))
        self.assertEqual(engine.recovery, [])

        # 5. Real Codex switch while Antigravity's Keychain is locked and in backoff does NOT re-probe Keychain.
        cx = engine.providers["codex"]
        cx_side = json.loads(json.dumps(cx.current()))
        cx_side["tokens"]["account_id"] = str(uuid.uuid4())
        cx_id = engine.accounts.save("codex", cx_side, cx.identity(cx_side), source="login")
        self.fk.locked = True
        engine.sense_active()
        gets_locked = sum(1 for c in self.fk.calls if c[0] == "get")
        cplan = engine.action("switch-plan", {"provider": "codex", "purpose": "switch", "id": cx_id})["plan"]
        engine.action("switch", {"provider": "codex", "plan_id": cplan["plan_id"], "id": cx_id, "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(sum(1 for c in self.fk.calls if c[0] == "get"), gets_locked)
        self.fk.locked = False

    def test_file_mode_post_save_checks_oversized_target_and_fifo_recover(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(main))
        engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        # 1. File-mode oversized (>1 MiB) target is blocked upfront during switch-plan (DryRun).
        huge = antigravity_auth("huge@example.test", now=NOW)
        huge["extra_blob"] = "y" * (MAX_TOKEN_BYTES + 1024)
        huge_id = engine.accounts.save("antigravity", huge, agy.identity(huge), source="login")
        engine.sense_active(fresh="antigravity")
        huge_plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": huge_id})["plan"]
        self.assertTrue(any(b["code"] == "unsupported" for b in huge_plan["blockers"]))

        # 2. File-mode post-tx.save() detects newly appeared Keychain login AND file swap without mutating token file.
        from accountdeck.providers import antigravity as agy_mod
        orig_tx_save = FileTransaction.save
        for kind, inject in (
            ("keychain", lambda: self.fk.items.__setitem__((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), encode_keyring(third))),
            ("file", lambda: atomic_write(agy.token_path, json_bytes(third))),
        ):
            self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
            atomic_write(agy.token_path, json_bytes(main))
            engine.sense_active(fresh="antigravity")
            plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            fired = [False]

            def wrapped_save(tx_self, _inject=inject, _fired=fired):
                orig_tx_save(tx_self)
                if not _fired[0] and tx_self.doc.get("changes"):
                    _fired[0] = True
                    _inject()

            with mock.patch.object(FileTransaction, "save", wrapped_save), \
                 mock.patch.object(agy_mod, "atomic_write", wraps=agy_mod.atomic_write) as write_spy:
                engine.action("switch", {"provider": "antigravity", "plan_id": plan["plan_id"],
                                         "id": side_id, "consent": "now"})
                self.assertTrue(engine.runner.wait(30))
            rep = engine.snapshot()["report"]
            self.assertTrue(fired[0], kind)
            self.assertEqual((rep["outcome"], rep["error"]["code"]), ("failed", "identity"), kind)
            self.assertEqual(identity_key(agy.store.read()), "third@example.test", kind)
            self.assertEqual(write_spy.call_count, 0, kind)
            self.assertEqual(engine.recovery, [])

        # 3. File-mode Recover with oversized (>1 MiB) target does NOT clear live Keychain before failing/setting aside.
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(side))
        agy.store.write_keychain_raw(encode_keyring(third))
        tx_huge = FileTransaction(engine.vault, engine.roots())
        tx_huge.doc.update(provider="antigravity", purpose="switch", outgoing="huge@example.test",
                           changes=[{"path": str(agy.token_path),
                                     "before": base64.b64encode(json_bytes(huge)).decode("ascii"), "after": "x"}])
        tx_huge.save()
        engine.recovery = recover_transactions(engine.vault)
        rp_huge = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rp_huge["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(identity_key(agy.store.read()), "third@example.test")
        self.assertEqual(engine.recovery, [])

        # 4. FIFO at token_path during file-mode Recover returns StillNeeded without blocking or repeating advice.
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(main))
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        agy.store.write(tx, side)
        agy.token_path.unlink()
        os.mkfifo(agy.token_path)
        engine.recovery = recover_transactions(engine.vault)
        rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(10))
        rep = engine.snapshot()["report"]
        self.assertEqual(rep["outcome"], "failed")
        self.assertEqual(rep["error"]["message"].lower().count("press recover again"), 1)
        self.assertEqual(len(recover_transactions(engine.vault)), 1)

    def test_recover_file_mode_size_choice_and_incomplete_refusal(self):
        engine, agy = self._make_engine()
        fit = antigravity_auth("fit@example.test", now=NOW)
        fit["token"]["refresh_token"] = "fit-before-rt"
        huge = json.loads(json.dumps(fit))
        huge["token"]["refresh_token"] = "huge-vault-rt"
        huge["token"]["expiry"] = "2099-05-01T00:00:00Z"
        huge["extra_blob"] = "x" * (MAX_TOKEN_BYTES + 1024)
        side = antigravity_auth("side@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        engine.accounts.save("antigravity", huge, agy.identity(huge), source="login")
        # 1. File-mode Recover prefers fitting complete `before` when vault copy exceeds MAX_TOKEN_BYTES.
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(side))
        tx1 = FileTransaction(engine.vault, engine.roots())
        tx1.doc.update(provider="antigravity", purpose="switch", outgoing="fit@example.test",
                       changes=[{"path": str(agy.token_path),
                                 "before": base64.b64encode(json_bytes(fit)).decode("ascii"), "after": "x"}])
        tx1.save()
        engine.recovery = recover_transactions(engine.vault)
        rp1 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rp1["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(read_json(agy.token_path)["token"]["refresh_token"], "fit-before-rt")

        # 2. Vault >1 MiB and `before` is incomplete: refuses WITHOUT clearing Keychain or writing incomplete bytes!
        incomplete = json.loads(json.dumps(fit))
        incomplete["token"]["refresh_token"] = ""
        agy.store.write_keychain_raw(encode_keyring(third))
        atomic_write(agy.token_path, json_bytes(side))
        tx2 = FileTransaction(engine.vault, engine.roots())
        tx2.doc.update(provider="antigravity", purpose="switch", outgoing="fit@example.test",
                       changes=[{"path": str(agy.token_path),
                                 "before": base64.b64encode(json_bytes(incomplete)).decode("ascii"), "after": "x"}])
        tx2.save()
        engine.recovery = recover_transactions(engine.vault)
        rp2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rp2["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(identity_key(agy.store.read()), "third@example.test")
        self.assertEqual(identity_key(read_json(agy.token_path)), "side@example.test")
        self.assertTrue(any("agy in Terminal" in n["message"] and "`agy`" not in n["message"]
                            for n in engine.snapshot()["notices"]))

    def test_recover_mixed_identity_oversized_ssh_and_losing_ssh_fallback(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        main["token"]["refresh_token"] = "main-fitting-rt"
        main["token"]["expiry"] = "2099-06-01T00:00:00Z"
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        vault_dir = Path(self.paths.data_dir) / "vault"

        def run_recover_with(tx_fields):
            tx = FileTransaction(engine.vault, engine.roots())
            tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test", **tx_fields)
            tx.save()
            engine.recovery = recover_transactions(engine.vault)
            rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            return engine.snapshot()["report"]

        # 1. Mixed-identity fallback (`id_token_email` main + JWT/tokens beta) on partial-Recover retry is quarantined!
        mixed = antigravity_auth("beta@example.test", now=NOW)
        mixed["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed["id_token_email"] = "main@example.test"
        mixed["token"]["refresh_token"] = "beta-spoof-rt"
        mixed["token"]["expiry"] = "2099-12-01T00:00:00Z"
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(mixed))
        rep1 = run_recover_with({"keychain_changes": [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                                       "before": encode_keyring(main), "after": "x"}]})
        self.assertEqual(rep1["outcome"], "success")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "main-fitting-rt")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "main-fitting-rt")
        q1 = [test_cipher(p.read_bytes(), decrypt=True) for p in vault_dir.glob("quarantine-antigravity-recover-*")]
        self.assertIn(json_bytes(mixed), q1)

        # 2. Oversized SSH fallback (>3,800 chars Keychain-encoded) on partial-Recover retry is quarantined instead
        #    of retiring the fitting Keychain copy as spent, so Recover still succeeds with main-fitting-rt!
        oversized_ssh = json.loads(json.dumps(main))
        oversized_ssh["token"]["refresh_token"] = "oversized-ssh-rt"
        oversized_ssh["token"]["expiry"] = "2099-12-15T00:00:00Z"
        oversized_ssh["extra_blob"] = "z" * 4000
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(oversized_ssh))
        rep2 = run_recover_with({"keychain_changes": [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                                       "before": encode_keyring(main), "after": "x"}]})
        self.assertEqual(rep2["outcome"], "success")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "main-fitting-rt")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "main-fitting-rt")
        q2 = [test_cipher(p.read_bytes(), decrypt=True) for p in vault_dir.glob("quarantine-antigravity-recover-*")]
        self.assertIn(json_bytes(oversized_ssh), q2)

        # 3. Fresh SSH fallback for outgoing with EARLIER expiry than Keychain (loses freshness pick) is STILL kept
        #    on disk instead of reverted to stale recorded_file_before!
        stale_fb = json.loads(json.dumps(main))
        stale_fb["token"]["refresh_token"] = "very-stale-fb-rt"
        ssh_earlier = json.loads(json.dumps(main))
        ssh_earlier["token"]["refresh_token"] = "ssh-earlier-but-fresh-rt"
        ssh_earlier["token"]["expiry"] = "2099-02-01T00:00:00Z"
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(ssh_earlier))
        rep3 = run_recover_with({
            "changes": [{"path": str(agy.token_path),
                         "before": base64.b64encode(json_bytes(stale_fb)).decode("ascii"), "after": None}],
            "keychain_changes": [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                  "before": encode_keyring(main), "after": "x"}],
        })
        self.assertEqual(rep3["outcome"], "success")
        self.assertEqual(read_json(agy.token_path)["token"]["refresh_token"], "ssh-earlier-but-fresh-rt")

    def test_recover_keychain_rechecks_across_all_three_paths(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        intruder = antigravity_auth("intruder@example.test", now=NOW)
        engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        orig_ensure = switch_antigravity._ensure_live_unchanged

        def run_case(label, tx_fields, setup_fn):
            setup_fn()
            tx = FileTransaction(engine.vault, engine.roots())
            tx.doc.update(provider="antigravity", purpose="switch", **tx_fields)
            tx.save()
            engine.recovery = recover_transactions(engine.vault)
            fired = [False]

            def inject_after_ensure(*args, **kwargs):
                orig_ensure(*args, **kwargs)
                if not fired[0]:
                    fired[0] = True
                    self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(intruder)

            rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            with mock.patch.object(switch_antigravity, "_ensure_live_unchanged", side_effect=inject_after_ensure):
                engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
                self.assertTrue(engine.runner.wait(30))
            self.assertTrue(fired[0], label)
            self.assertEqual(engine.snapshot()["report"]["outcome"], "failed", label)
            self.assertEqual(identity_key(agy.store.read()), "intruder@example.test", label)
            self.assertEqual(len(recover_transactions(engine.vault)), 1, label)
            tx.close()

        # 1. Keychain replacement path: intruder appears between _ensure_live_unchanged and write_keychain_raw.
        run_case("kc-write",
                 {"outgoing": "main@example.test",
                  "keychain_changes": [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                        "before": encode_keyring(main), "after": "x"}]},
                 lambda: (agy.store.write_keychain_raw(encode_keyring(side)), agy.token_path.unlink(missing_ok=True)))
        # 2. Signed-out Keychain branch: intruder appears between _ensure_live_unchanged and clear_keychain.
        side_kc = encode_keyring(side)
        run_case("kc-signed-out",
                 {"outgoing": None,
                  "keychain_changes": [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                        "before": None, "after": digest(side_kc.encode("utf-8"))}]},
                 lambda: (agy.store.write_keychain_raw(side_kc), agy.token_path.unlink(missing_ok=True)))
        # 3. File-mode branch with snap_kc=None: intruder appears in Keychain before file write!
        run_case("file-snap-none",
                 {"outgoing": "main@example.test",
                  "changes": [{"path": str(agy.token_path),
                               "before": base64.b64encode(json_bytes(main)).decode("ascii"), "after": "x"}]},
                 lambda: (self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None),
                          atomic_write(agy.token_path, json_bytes(side))))
        self.assertEqual(identity_key(read_json(agy.token_path)), "side@example.test")

    def test_r7_post_scan_recheck_consent_and_file_mode_write_windows(self):
        from accountdeck.providers import antigravity as agy_mod
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        orig_check = switch_antigravity.AntigravitySwitch._check_before_mutate
        orig_get_kc = agy.store._get_keychain
        orig_read_file = agy.store.read_file_raw
        orig_tx_save = FileTransaction.save
        orig_wp = switch_antigravity.AntigravitySwitch.write_profile
        real_time = time.time

        # 1. Keychain mode: Keychain mutates DURING 3rd before_mutate (post-comparison scan) -> caught as identity!
        agy.store.write_keychain_raw(encode_keyring(main))
        agy.token_path.unlink(missing_ok=True)
        engine.sense_active(fresh="antigravity")
        sets_pre = sum(1 for c in self.fk.calls if c[0] == "set")
        calls = [0]

        def swap_kc_on_scan3(self_sw):
            orig_check(self_sw)
            calls[0] += 1
            if calls[0] == 3:
                self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(third)

        p1 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        with mock.patch.object(switch_antigravity.AntigravitySwitch, "_check_before_mutate", swap_kc_on_scan3):
            engine.action("switch", {"provider": "antigravity", "plan_id": p1["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        r1 = engine.snapshot()["report"]
        self.assertEqual((r1["outcome"], r1["error"]["code"],
                          sum(1 for c in self.fk.calls if c[0] == "set") - sets_pre), ("failed", "identity", 0))

        # 2. Keychain mode: consent expires INSIDE the final post-scan _get_keychain read -> caught by check_consent!
        agy.store.write_keychain_raw(encode_keyring(main))
        engine.sense_active(fresh="antigravity")
        sets_pre = sum(1 for c in self.fk.calls if c[0] == "set")
        post_save, post_reads, expired = [False], [0], [False]

        def mark_post_save(tx_self):
            orig_tx_save(tx_self)
            if tx_self.doc.get("keychain_changes"):
                post_save[0] = True

        def expire_on_final_kc():
            val = orig_get_kc()
            if post_save[0]:
                post_reads[0] += 1
                if post_reads[0] == 2:
                    expired[0] = True
            return val

        p2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        with mock.patch.object(FileTransaction, "save", mark_post_save), \
             mock.patch.object(agy.store, "_get_keychain", side_effect=expire_on_final_kc), \
             mock.patch.object(time, "time",
                               lambda: real_time() + engine.timings.consent_ttl + 60.0 if expired[0] else real_time()):
            engine.action("switch", {"provider": "antigravity", "plan_id": p2["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        r2 = engine.snapshot()["report"]
        self.assertTrue(expired[0])
        self.assertEqual((r2["outcome"], r2["error"]["code"],
                          sum(1 for c in self.fk.calls if c[0] == "set") - sets_pre), ("failed", "stale_plan", 0))

        # 3. File mode: (a) agy starts inside 1st post-save read_file_raw -> busy; (b) file mutates during 3rd scan
        #    -> identity; (c) consent expires inside 2nd post-save read_file_raw -> stale_plan; (d) file renews at
        #    write_profile -> preserve_primary("file", ...) saves renewed outgoing token!
        for case, expected_code in (("busy", "busy"), ("scan3-file", "identity"), ("scan3-kc", "identity"),
                                    ("expire-final", "stale_plan")):
            self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
            atomic_write(agy.token_path, json_bytes(main))
            engine.sense_active(fresh="antigravity")
            pf = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            ps, freads, fscans, fexp, started = [False], [0], [0], [False], []

            def mark_f_save(tx_self, _ps=ps):
                orig_tx_save(tx_self)
                if tx_self.doc.get("changes"):
                    _ps[0] = True

            def hooked_f_read(_c=case, _ps=ps, _fr=freads, _st=started, _ex=fexp):
                val = orig_read_file()
                if _ps[0]:
                    _fr[0] += 1
                    if _c == "busy" and _fr[0] == 1:
                        _st.append(engine.procs.add_antigravity("agy_session"))
                    elif _c == "expire-final" and _fr[0] == 2:
                        _ex[0] = True
                return val

            def hooked_f_scan(self_sw, _c=case, _sc=fscans):
                orig_check(self_sw)
                _sc[0] += 1
                if _sc[0] == 3:
                    if _c == "scan3-file":
                        atomic_write(agy.token_path, json_bytes(third))
                    elif _c == "scan3-kc":
                        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(third)

            with mock.patch.object(FileTransaction, "save", mark_f_save), \
                 mock.patch.object(agy.store, "read_file_raw", side_effect=hooked_f_read), \
                 mock.patch.object(switch_antigravity.AntigravitySwitch, "_check_before_mutate", hooked_f_scan), \
                 mock.patch.object(agy_mod, "atomic_write", wraps=agy_mod.atomic_write) as w_spy, \
                 mock.patch.object(time, "time",
                                   lambda _e=fexp: real_time() + engine.timings.consent_ttl + 60.0 if _e[0] else real_time()):
                engine.action("switch", {"provider": "antigravity", "plan_id": pf["plan_id"],
                                         "id": side_id, "consent": "now"})
                self.assertTrue(engine.runner.wait(30))
            if started:
                engine.procs.exit_process(started[0].pid)
            rf = engine.snapshot()["report"]
            self.assertEqual((rf["outcome"], rf["error"]["code"], w_spy.call_count), ("failed", expected_code, 0), case)
            self.assertEqual(engine.recovery, [], case)

        # (d) File-mode primary renewal at write_profile is captured by preserve_primary("file", ...).
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(main))
        engine.sense_active(fresh="antigravity")
        main_file_v2 = json.loads(json.dumps(main))
        main_file_v2["token"]["refresh_token"] = "file-renewed-at-write-rt"
        main_file_v2["token"]["expiry"] = "2099-11-01T00:00:00Z"

        def renew_file_at_write(self_sw, profile, tx):
            atomic_write(agy.token_path, json_bytes(main_file_v2))
            return orig_wp(self_sw, profile, tx)

        p4 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()), \
             mock.patch.object(switch_antigravity.AntigravitySwitch, "write_profile", renew_file_at_write):
            engine.action("switch", {"provider": "antigravity", "plan_id": p4["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "file-renewed-at-write-rt")

    def test_r7_restore_fallback_split_sample_declined_primary_and_signed_out_conflict(self):
        engine, agy = self._make_engine()
        vault_dir = Path(self.paths.data_dir) / "vault"
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        orig_save = switch_antigravity.AntigravitySwitch.save
        orig_wp = switch_antigravity.AntigravitySwitch.write_profile

        # 1. Newer target fallback dropped after save() (before _restore()): _restore() preserves it and switch
        #    SUCCEEDS writing the newer target token!
        side_newer = json.loads(json.dumps(side))
        side_newer["token"]["refresh_token"] = "side-dropped-after-save-rt"
        side_newer["token"]["expiry"] = "2099-08-01T00:00:00Z"
        agy.store.write_keychain_raw(encode_keyring(main))
        agy.token_path.unlink(missing_ok=True)
        engine.sense_active(fresh="antigravity")

        def drop_after_save(self_sw):
            orig_save(self_sw)
            atomic_write(agy.token_path, json_bytes(side_newer))

        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()), \
             mock.patch.object(switch_antigravity.AntigravitySwitch, "save", drop_after_save):
            p1 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": p1["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "side-dropped-after-save-rt")
        self.assertEqual(engine.vault.get(side_id)["token"]["refresh_token"], "side-dropped-after-save-rt")

        # 2. Split-sample fallback dedup: Keychain renews A0->A1 between save()'s live_document() and
        #    _preserve_fallback()'s read_keychain_raw() while fallback holds A0 -> A0 is quarantined, not skipped!
        main_a1 = json.loads(json.dumps(main))
        main_a1["token"]["refresh_token"] = "main-split-sample-a1-rt"
        main_a1["token"]["expiry"] = "2099-09-15T00:00:00Z"
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(main))
        engine.sense_active(fresh="antigravity")
        q_before = set(vault_dir.glob("quarantine-antigravity-fallback-*"))
        orig_read_kc = agy.store.read_keychain_raw
        split_fired = [False]

        def renew_before_fallback_read():
            if not split_fired[0]:
                split_fired[0] = True
                self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(main_a1)
            return orig_read_kc()

        orig_pf = switch_antigravity.AntigravitySwitch._preserve_fallback

        def hooked_pf(self_sw):
            with mock.patch.object(agy.store, "read_keychain_raw", side_effect=renew_before_fallback_read):
                return orig_pf(self_sw)

        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()), \
             mock.patch.object(switch_antigravity.AntigravitySwitch, "_preserve_fallback", hooked_pf):
            p2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": p2["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        new_fb_q = [test_cipher(p.read_bytes(), decrypt=True)
                    for p in set(vault_dir.glob("quarantine-antigravity-fallback-*")) - q_before]
        self.assertIn(json_bytes(main), new_fb_q)

        # 3. Declined primary save in _preserve_primary_bytes: vault has higher expiry for main; live holds a
        #    distinct lower-expiry token for main at write time -> declined bytes are quarantined!
        main_older_distinct = json.loads(json.dumps(main))
        main_older_distinct["token"]["refresh_token"] = "main-older-distinct-rt"
        main_older_distinct["token"]["expiry"] = "2098-01-01T00:00:00Z"
        agy.store.write_keychain_raw(encode_keyring(main_a1))
        agy.token_path.unlink(missing_ok=True)
        engine.sense_active(fresh="antigravity")
        qp_before = set(vault_dir.glob("quarantine-antigravity-primary-*"))

        def downgrade_primary_at_write(self_sw, profile, tx):
            self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(main_older_distinct)
            return orig_wp(self_sw, profile, tx)

        with mock.patch.object(agy, "_run_usage", return_value=usage_payload()), \
             mock.patch.object(switch_antigravity.AntigravitySwitch, "write_profile", downgrade_primary_at_write):
            p3 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": p3["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        new_p_q = [test_cipher(p.read_bytes(), decrypt=True)
                   for p in set(vault_dir.glob("quarantine-antigravity-primary-*")) - qp_before]
        self.assertIn(encode_keyring(main_older_distinct).encode("utf-8"), new_p_q)
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "main-split-sample-a1-rt")

        # 4. Signed-out switch (expected_outgoing=None) must refuse a newly arrived conflicting-email credential!
        mixed = antigravity_auth("beta@example.test", now=NOW)
        mixed["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed["id_token_email"] = "alpha@example.test"
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        agy.token_path.unlink(missing_ok=True)
        engine.sense_active(fresh="antigravity")
        sets_pre = sum(1 for c in self.fk.calls if c[0] == "set")

        def inject_conflict_at_write(self_sw, profile, tx):
            self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(mixed)
            return orig_wp(self_sw, profile, tx)

        with mock.patch.object(switch_antigravity.AntigravitySwitch, "write_profile", inject_conflict_at_write):
            p4 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
            engine.action("switch", {"provider": "antigravity", "plan_id": p4["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        r4 = engine.snapshot()["report"]
        self.assertEqual((r4["outcome"], r4["error"]["code"],
                          sum(1 for c in self.fk.calls if c[0] == "set") - sets_pre), ("failed", "identity", 0))
        self.assertEqual(self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)], encode_keyring(mixed))

    def test_r7_recover_conflict_cross_store_absent_kc_oversized_and_conflict_message(self):
        from accountdeck.providers.antigravity import CONFLICT_MESSAGE
        engine, agy = self._make_engine()
        vault_dir = Path(self.paths.data_dir) / "vault"
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        intruder = antigravity_auth("intruder@example.test", now=NOW)
        mixed = antigravity_auth("beta@example.test", now=NOW)
        mixed["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed["id_token_email"] = "alpha@example.test"

        # 1. Conflicting-email live credential reports CONFLICT_MESSAGE (not INCOMPLETE_NOTE) on current() & plan.
        agy.store.write_keychain_raw(encode_keyring(mixed))
        engine.sense_active(fresh="antigravity")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        with self.assertRaises(DeckError) as cm:
            agy.current()
        self.assertEqual((cm.exception.code, str(cm.exception)), ("identity", CONFLICT_MESSAGE))
        plan_c = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        self.assertIn(CONFLICT_MESSAGE, [b["message"] for b in plan_c["blockers"]])
        self.assertFalse(any("no usable tokens" in w["message"] for w in plan_c["warnings"]))

        # 2. Recover refuses raw replay of a conflicting-email before snapshot when no clean vault copy exists
        #    (quarantining the exact conflicting bytes), and restores the clean vault copy when one exists!
        agy.store.write_keychain_raw(encode_keyring(side))
        agy.token_path.unlink(missing_ok=True)
        q_before_mix = set(vault_dir.glob("quarantine-antigravity-recover-*"))
        tx1 = FileTransaction(engine.vault, engine.roots())
        tx1.doc.update(provider="antigravity", purpose="switch", outgoing="alpha@example.test",
                       keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": encode_keyring(mixed), "after": "x"}])
        tx1.save()
        engine.recovery = recover_transactions(engine.vault)
        sets_pre = sum(1 for c in self.fk.calls if c[0] == "set")
        rp1 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rp1["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(sum(1 for c in self.fk.calls if c[0] == "set") - sets_pre, 0)
        self.assertEqual(identity_key(agy.store.read()), "side@example.test")
        self.assertEqual(recover_transactions(engine.vault), [])  # set aside cleanly, never replayed
        q_new_mix = [test_cipher(p.read_bytes(), decrypt=True)
                     for p in set(vault_dir.glob("quarantine-antigravity-recover-*")) - q_before_mix]
        self.assertIn(json_bytes(mixed), q_new_mix)

        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        mixed_main = json.loads(json.dumps(mixed))
        mixed_main["id_token_email"] = "main@example.test"
        tx2 = FileTransaction(engine.vault, engine.roots())
        tx2.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                       keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": encode_keyring(mixed_main), "after": "x"}])
        tx2.save()
        engine.recovery = recover_transactions(engine.vault)
        rp2 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rp2["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(identity_key(agy.store.read()), "main@example.test")

        # 3. File-mode Recover: intruder signs into Keychain DURING final atomic_write -> post-write Keychain recheck
        #    keeps the record open (StillNeeded) instead of closing while Keychain shows intruder!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(side))
        tx3 = FileTransaction(engine.vault, engine.roots())
        tx3.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                       changes=[{"path": str(agy.token_path),
                                 "before": base64.b64encode(json_bytes(main)).decode("ascii"), "after": "x"}])
        tx3.save()
        engine.recovery = recover_transactions(engine.vault)
        orig_sw_write = switch_antigravity.atomic_write

        def write_and_kc_race(path, data, *args, **kwargs):
            orig_sw_write(path, data, *args, **kwargs)
            if Path(path) == agy.token_path:
                self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(intruder)

        rp3 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        with mock.patch.object(switch_antigravity, "atomic_write", side_effect=write_and_kc_race):
            engine.action("recover", {"provider": "antigravity", "plan_id": rp3["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        tx3.close()

        # 3b. Real signed-out Keychain-mode Recover with conflicting recorded fallback: switch wrote side to Keychain,
        #     fallback sits on disk, and intruder signs into Keychain DURING fallback unlink -> post-file Keychain
        #     recheck keeps the record open instead of closing!
        mixed3b = antigravity_auth("beta@example.test", now=NOW)
        mixed3b["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed3b["id_token_email"] = "alpha@example.test"
        side_kc = encode_keyring(side)
        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = side_kc
        atomic_write(agy.token_path, json_bytes(side))
        tx3b = FileTransaction(engine.vault, engine.roots())
        tx3b.doc.update(provider="antigravity", purpose="switch", outgoing=None, target="side@example.test",
                        keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                           "before": None, "after": digest(side_kc.encode("utf-8"))}],
                        changes=[{"path": str(agy.token_path),
                                  "before": base64.b64encode(json_bytes(mixed3b)).decode("ascii"), "after": None}])
        tx3b.save()
        engine.recovery = recover_transactions(engine.vault)
        orig_unlink = Path.unlink

        def unlink_and_kc_race(path_self, *args, **kwargs):
            res = orig_unlink(path_self, *args, **kwargs)
            if path_self == agy.token_path:
                self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(intruder)
            return res

        rp3b = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        with mock.patch.object(Path, "unlink", unlink_and_kc_race):
            engine.action("recover", {"provider": "antigravity", "plan_id": rp3b["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        tx3b.close()

        # 4. Keychain-mode Recover when kc_val == snap_kc: intruder changes Keychain (a) right before fallback
        #    reconciliation AND (b) DURING fallback reconciliation -> both keep the record open!
        for stage in ("before-fb", "during-fb"):
            agy.store.write_keychain_raw(encode_keyring(main))
            atomic_write(agy.token_path, json_bytes(side))
            tx4 = FileTransaction(engine.vault, engine.roots())
            tx4.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                           keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                              "before": encode_keyring(main), "after": "x"}])
            tx4.save()
            engine.recovery = recover_transactions(engine.vault)
            orig_ensure = switch_antigravity._ensure_live_unchanged
            orig_recon = switch_antigravity._reconcile_keychain_fallback

            def inject_before_fb(*args, **kwargs):
                orig_ensure(*args, **kwargs)
                self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(intruder)

            def inject_during_fb(*args, **kwargs):
                orig_recon(*args, **kwargs)
                self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(intruder)

            rp4 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            target_attr = "_ensure_live_unchanged" if stage == "before-fb" else "_reconcile_keychain_fallback"
            hook = inject_before_fb if stage == "before-fb" else inject_during_fb
            with mock.patch.object(switch_antigravity, target_attr, side_effect=hook):
                engine.action("recover", {"provider": "antigravity", "plan_id": rp4["plan_id"], "consent": "now"})
                self.assertTrue(engine.runner.wait(30))
            self.assertEqual(engine.snapshot()["report"]["outcome"], "failed", stage)
            self.assertEqual(len(recover_transactions(engine.vault)), 1, stage)
            if stage == "before-fb":
                self.assertTrue(agy.token_path.exists())
            tx4.close()

        # 5. Keychain-mode Recover with Keychain ABSENT and sole live oversized newer login for outgoing in fallback:
        #    must save the newer live login to vault, NEVER shadow it with older copy in Keychain, and set aside!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        oversized_main = json.loads(json.dumps(main))
        oversized_main["token"]["refresh_token"] = "oversized-ssh-rt"
        oversized_main["token"]["expiry"] = "2099-12-01T00:00:00Z"
        oversized_main["extra_pad"] = "z" * 4500
        atomic_write(agy.token_path, json_bytes(oversized_main))
        sets_before = sum(1 for c in self.fk.calls if c[0] == "set")
        notices_before = len(engine.snapshot()["notices"])
        tx5 = FileTransaction(engine.vault, engine.roots())
        tx5.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                       keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": encode_keyring(main), "after": "x"}])
        tx5.save()
        engine.recovery = recover_transactions(engine.vault)
        rp5 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rp5["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(sum(1 for c in self.fk.calls if c[0] == "set") - sets_before, 0)
        self.assertIsNone(agy.store.read_keychain_raw())
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "oversized-ssh-rt")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "oversized-ssh-rt")
        self.assertEqual(recover_transactions(engine.vault), [])
        self.assertTrue(any("too large" in n["message"] for n in engine.snapshot()["notices"][notices_before:]))

    def test_r8_signed_out_duplicate_oversized_primary_and_file_fsync_window(self):
        engine, agy = self._make_engine()
        vault_dir = Path(self.paths.data_dir) / "vault"
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        intruder = antigravity_auth("intruder@example.test", now=NOW)
        mixed = antigravity_auth("beta@example.test", now=NOW)
        mixed["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed["id_token_email"] = "alpha@example.test"
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")

        # 1. Live Keychain holds a newer complete login of outgoing account that is OVER the Keychain cap:
        #    Recover MUST save it to the vault and leave it live (0 Keychain overwrites with older saved copy)!
        oversized_kc = json.loads(json.dumps(main))
        oversized_kc["token"]["refresh_token"] = "oversized-kc-live-rt"
        oversized_kc["token"]["expiry"] = "2099-12-15T00:00:00Z"
        oversized_kc["extra_pad"] = "k" * 4500
        # Add harmless spacing so canonical encode_keyring(doc) differs from raw Keychain text too.
        raw_oversized_kc = KEYRING_PREFIX + base64.b64encode(
            json.dumps(oversized_kc, indent=2).encode("utf-8")
        ).decode("ascii")
        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = raw_oversized_kc
        agy.token_path.unlink(missing_ok=True)
        sets_before = sum(1 for c in self.fk.calls if c[0] == "set")
        n_before_1 = len(engine.snapshot()["notices"])
        tx1 = FileTransaction(engine.vault, engine.roots())
        tx1.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                       keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": encode_keyring(main), "after": "x"}])
        tx1.save()
        engine.recovery = recover_transactions(engine.vault)
        rp1 = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": rp1["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertIn("back on", engine.snapshot()["report"]["summary"])
        self.assertEqual(engine.snapshot()["notices"][n_before_1:], [])
        self.assertEqual(sum(1 for c in self.fk.calls if c[0] == "set") - sets_before, 0)
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "oversized-kc-live-rt")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "oversized-kc-live-rt")
        self.assertEqual(recover_transactions(engine.vault), [])

        # 2a. Signed-out Keychain switch: late fallback file appears after tx.save() -> refused BEFORE writing
        #     Keychain, leaving zero Recover record!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        agy.token_path.unlink(missing_ok=True)
        engine.sense_active(fresh="antigravity")
        plan_fb = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        orig_tx_save = FileTransaction.save
        sets_pre = sum(1 for c in self.fk.calls if c[0] == "set")
        injected_fb = [False]

        def inject_late_fallback(tx_self):
            orig_tx_save(tx_self)
            if not injected_fb[0] and tx_self.doc.get("keychain_changes"):
                injected_fb[0] = True
                atomic_write(agy.token_path, json_bytes(intruder))

        with mock.patch.object(FileTransaction, "save", inject_late_fallback):
            engine.action("switch", {"provider": "antigravity", "id": side_id,
                                     "plan_id": plan_fb["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(sum(1 for c in self.fk.calls if c[0] == "set") - sets_pre, 0)
        self.assertIsNone(agy.store.read_keychain_raw())
        self.assertEqual(identity_key(agy.store.read()), "intruder@example.test")
        self.assertEqual(recover_transactions(engine.vault), [])

        # 2b. Signed-out Keychain switch: concurrent Keychain item appears right before keychain.set(replace=False)
        #     -> atomic create-only rejects with duplicate, intruder stays intact, zero Recover record left!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        agy.token_path.unlink(missing_ok=True)
        engine.sense_active(fresh="antigravity")
        plan_dup = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        raced_dup = [False]

        def race_before_add(service, account, value, stdin_only):
            if not raced_dup[0]:
                raced_dup[0] = True
                self.fk.items[(service, account)] = encode_keyring(intruder)

        self.fk.on_set = race_before_add
        try:
            engine.action("switch", {"provider": "antigravity", "id": side_id,
                                     "plan_id": plan_dup["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        finally:
            self.fk.on_set = None
        self.assertTrue(raced_dup[0])
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(identity_key(agy.store.read()), "intruder@example.test")
        self.assertEqual(recover_transactions(engine.vault), [])

        # 3. File-mode switch: live token file renewed DURING F_FULLFSYNC -> atomic_write's before_replace
        #    catches it before os.replace and leaves the renewed live file intact!
        import fcntl
        from accountdeck import core as core_mod
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(main))
        main_renewed = json.loads(json.dumps(main))
        main_renewed["token"]["refresh_token"] = "renewed-during-fsync"
        main_renewed["token"]["expiry"] = "2099-12-20T00:00:00Z"
        orig_fcntl = core_mod.fcntl.fcntl
        post_tx_save, renewed_at_fsync = [False], [False]

        def mark_after_tx_save(tx_self):
            orig_tx_save(tx_self)
            if tx_self.doc.get("changes"):
                post_tx_save[0] = True

        def hook_fsync(fd, op, *args):
            res = orig_fcntl(fd, op, *args)
            if post_tx_save[0] and not renewed_at_fsync[0] and op == fcntl.F_FULLFSYNC:
                renewed_at_fsync[0] = True
                agy.token_path.write_bytes(json_bytes(main_renewed))
            return res

        with mock.patch.object(agy.store, "use_keychain", new=False):
            engine.sense_active(fresh="antigravity")
            plan_fsync = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch",
                                                       "id": side_id})["plan"]
            with mock.patch.object(FileTransaction, "save", mark_after_tx_save), \
                 mock.patch.object(core_mod.fcntl, "fcntl", side_effect=hook_fsync):
                engine.action("switch", {"provider": "antigravity", "id": side_id,
                                         "plan_id": plan_fsync["plan_id"], "consent": "now"})
                self.assertTrue(engine.runner.wait(30))
        self.assertTrue(renewed_at_fsync[0])
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "renewed-during-fsync")
        self.assertEqual(recover_transactions(engine.vault), [])

        # 4. Recover refuses to replay conflicting-email recorded_file_before in BOTH signed-in Keychain Recover
        #    (_reconcile_keychain_fallback) AND signed-out Keychain Recover, quarantining it with a warning notice!
        clean_main = antigravity_auth("clean@example.test", now=NOW)
        engine.accounts.save("antigravity", clean_main, agy.identity(clean_main), source="login")
        mixed_bytes = json_bytes(mixed)
        for signed_out in (False, True):
            if signed_out:
                self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
            else:
                agy.store.write_keychain_raw(encode_keyring(clean_main))
            atomic_write(agy.token_path, json_bytes(side))
            q_pre = set(vault_dir.glob("quarantine-antigravity-recover-*"))
            n_pre = len(engine.snapshot()["notices"])
            tx_fb = FileTransaction(engine.vault, engine.roots())
            tx_fb.doc.update(
                provider="antigravity", purpose="switch", outgoing=None if signed_out else "clean@example.test",
                keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                   "before": None if signed_out else encode_keyring(clean_main), "after": "x"}],
                changes=[{"path": str(agy.token_path),
                          "before": base64.b64encode(mixed_bytes).decode("ascii"), "after": None}],
            )
            tx_fb.save()
            engine.recovery = recover_transactions(engine.vault)
            rp_fb = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp_fb["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            self.assertEqual(engine.snapshot()["report"]["outcome"], "success", str(signed_out))
            self.assertFalse(agy.token_path.exists(), str(signed_out))
            q_added = [test_cipher(p.read_bytes(), decrypt=True)
                       for p in set(vault_dir.glob("quarantine-antigravity-recover-*")) - q_pre]
            self.assertIn(mixed_bytes, q_added, str(signed_out))
            self.assertTrue(
                any("conflicting account emails" in n["message"] for n in engine.snapshot()["notices"][n_pre:]),
                str(signed_out),
            )

    def test_keychain_interrupted_switch_recovery_and_locked_retry(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        agy.store.write_keychain_raw(encode_keyring(main))
        agy.token_path.unlink(missing_ok=True)
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        agy.store.write(tx, side)
        side_renewed = json.loads(json.dumps(side))
        side_renewed["token"]["refresh_token"] = "kc-side-renewed"
        agy.store.write_keychain_raw(encode_keyring(side_renewed))
        main_renewed = json.loads(json.dumps(main))
        main_renewed["token"]["refresh_token"] = "kc-main-renewed"
        main_renewed["token"]["expiry"] = "2099-01-01T00:00:00Z"
        self.assertEqual(engine.accounts._put_rotating("antigravity", main_id, main_renewed, "probe", expected=main),
                         "accepted")
        engine.recovery = recover_transactions(engine.vault)
        self.assertEqual(len(engine.recovery), 1)
        # Locked keychain keeps record open and NEVER writes to Keychain.
        self.fk.locked = True
        with mock.patch.object(agy.store, "write_keychain_raw", wraps=agy.store.write_keychain_raw) as write_spy:
            plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": plan["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            self.assertEqual(write_spy.call_count, 0)
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        # Unlock and press Recover: both renewals are preserved and main is restored.
        self.fk.locked = False
        plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": plan["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "kc-main-renewed")
        self.assertEqual(engine.vault.get(side_id)["token"]["refresh_token"], "kc-side-renewed")
        self.assertEqual(engine.recovery, [])

    def test_file_mode_recover_saves_and_clears_newly_appeared_keychain_item(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        # Start in file-fallback mode (Keychain empty, token file present).
        atomic_write(agy.token_path, json_bytes(main))
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        agy.store.write(tx, side)
        self.assertEqual(tx.doc.get("keychain_changes"), None)
        # Before Recover runs, a third account appears in Keychain.
        agy.store.write_keychain_raw(encode_keyring(third))
        engine.recovery = recover_transactions(engine.vault)
        plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": plan["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        # Third was saved, Keychain was cleared, and main is restored to the file!
        self.assertIsNotNone(engine.store.find("antigravity", "third@example.test"))
        self.assertIsNone(agy.store.read_keychain_raw())
        self.assertEqual(identity_key(agy.store.read()), "main@example.test")

    def test_keychain_recover_from_signed_out_clears_keychain_and_unreadable_fallback_file(self):
        engine, agy = self._make_engine()
        agy.token_path.unlink(missing_ok=True)
        side = antigravity_auth("side@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing=None)
        agy.store.write(tx, side)
        # Put an unreadable (0o000) fallback file on disk too: Recover must chmod(0o600), save it, clear Keychain,
        # and keep the unrecorded fallback sign-in live on disk.
        atomic_write(agy.token_path, json_bytes(third))
        os.chmod(agy.token_path, 0o000)
        self.addCleanup(lambda: agy.token_path.exists() and os.chmod(agy.token_path, 0o600))
        engine.recovery = recover_transactions(engine.vault)
        plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": plan["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertIsNotNone(engine.store.find("antigravity", "third@example.test"))
        self.assertIsNone(agy.store.read_keychain_raw())
        self.assertEqual(identity_key(agy.store.read()), "third@example.test")
        self.assertIn("uses the sign-in on disk", engine.snapshot()["report"]["summary"].lower())
        self.assertEqual(engine.recovery, [])

    def test_r9_switch_and_recover_guards(self):
        import fcntl
        from accountdeck import core as core_mod, switch_antigravity
        from accountdeck.platform.keychain import KeychainError

        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        intruder = antigravity_auth("intruder@example.test", now=NOW)
        mixed = antigravity_auth("beta@example.test", now=NOW)
        mixed["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed["id_token_email"] = "alpha@example.test"
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")

        def run_recover():
            engine.recovery = recover_transactions(engine.vault)
            rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            return engine.snapshot()["report"]

        # 1. Quarantine-before-recheck: fallback changes DURING vault.quarantine of conflicting recorded_file_before
        #    -> _verify_file_boundary catches it and does NOT unlink the new fallback file!
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(side))
        tx1 = FileTransaction(engine.vault, engine.roots())
        tx1.doc.update(
            provider="antigravity", purpose="switch", outgoing="main@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": encode_keyring(main), "after": "x"}],
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(json_bytes(mixed)).decode("ascii"), "after": None}],
        )
        tx1.save()
        orig_quarantine = engine.vault.quarantine
        swapped_q = [False]

        def swap_during_quarantine(tag, data):
            res = orig_quarantine(tag, data)
            if tag == "antigravity-recover" and data == json_bytes(mixed) and not swapped_q[0]:
                swapped_q[0] = True
                atomic_write(agy.token_path, json_bytes(intruder))
            return res

        with mock.patch.object(engine.vault, "quarantine", side_effect=swap_during_quarantine):
            rep1 = run_recover()
        self.assertTrue(swapped_q[0])
        self.assertEqual(rep1["outcome"], "failed")
        self.assertTrue(agy.token_path.exists())
        self.assertEqual(identity_key(json.loads(agy.token_path.read_bytes())), "intruder@example.test")
        tx1.close()

        # 2. Oversized live primary (Keychain AND sole live fallback) when before_doc is NOT on spent list (e.g.
        #    outgoing account row removed while switch record open): NEVER overwritten or shadowed by older before_doc!
        big_out = antigravity_auth("removed-big@example.test", now=NOW)
        big_out["token"]["expiry"] = "2099-12-30T00:00:00Z"
        big_out["token"]["refresh_token"] = "oversized-live-rt"
        big_out["blob"] = "B" * 2048
        small_old = antigravity_auth("removed-big@example.test", now=NOW)
        small_old["token"]["expiry"] = "2099-01-01T00:00:00Z"
        small_old["token"]["refresh_token"] = "small-old-rt"
        # 2a: live oversized Keychain primary kept intact
        agy.token_path.unlink(missing_ok=True)
        agy.store.write_keychain_raw(encode_keyring(big_out))
        tx2a = FileTransaction(engine.vault, engine.roots())
        tx2a.doc.update(
            provider="antigravity", purpose="switch", outgoing="removed-big@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": encode_keyring(small_old), "after": "x"}],
        )
        tx2a.save()
        with mock.patch.object(agy.store, "fits_keychain", side_effect=lambda s: len(s) < 1000):
            rep2a = run_recover()
        self.assertEqual(rep2a["outcome"], "success")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "oversized-live-rt")
        # 2b: Keychain absent, sole live fallback is oversized newer outgoing (distinct unvaulted email) ->
        #     Recover sets the record aside with warning, writes NOTHING to Keychain, and leaves big_fb intact!
        big_fb = antigravity_auth("removed-big-fb@example.test", now=NOW)
        big_fb["token"]["expiry"] = "2099-12-30T00:00:00Z"
        big_fb["token"]["refresh_token"] = "oversized-fb-live-rt"
        big_fb["blob"] = "F" * 2048
        small_fb_old = antigravity_auth("removed-big-fb@example.test", now=NOW)
        small_fb_old["token"]["expiry"] = "2099-01-01T00:00:00Z"
        small_fb_old["token"]["refresh_token"] = "small-fb-old-rt"
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(big_fb))
        n_pre_2b = len(engine.snapshot()["notices"])
        tx2b = FileTransaction(engine.vault, engine.roots())
        tx2b.doc.update(
            provider="antigravity", purpose="switch", outgoing="removed-big-fb@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": encode_keyring(small_fb_old), "after": "x"}],
        )
        tx2b.save()
        with mock.patch.object(agy.store, "fits_keychain", side_effect=lambda s: len(s) < 1000):
            run_recover()
        self.assertIsNone(agy.store.read_keychain_raw())
        self.assertEqual(json.loads(agy.token_path.read_bytes())["token"]["refresh_token"], "oversized-fb-live-rt")
        self.assertTrue(any("kept it in place without writing to keychain" in n["message"].lower()
                            for n in engine.snapshot()["notices"][n_pre_2b:]))
        self.assertEqual(recover_transactions(engine.vault), [])

        # 3. File-mode Recover with absent Keychain preserves sole live fallback matching recorded_file_before as primary!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        main_newer = json.loads(json.dumps(main))
        main_newer["token"]["refresh_token"] = "file-primary-newer-rt"
        main_newer["token"]["expiry"] = "2099-08-01T00:00:00Z"
        fb_primary = json_bytes(main_newer)
        atomic_write(agy.token_path, fb_primary)
        tx3 = FileTransaction(engine.vault, engine.roots())
        tx3.doc.update(
            provider="antigravity", purpose="switch", outgoing="main@example.test",
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(fb_primary).decode("ascii"), "after": "x"}],
        )
        tx3.save()
        rep3 = run_recover()
        self.assertEqual(rep3["outcome"], "success")
        self.assertEqual(engine.vault.get(main_id)["token"]["refresh_token"], "file-primary-newer-rt")

        # 4a. Signed-out Recover crash-before-write ownership check: concurrent intruder in Keychain OR fallback
        #     file is KEPT live instead of cleared/unlinked!
        side_kc = encode_keyring(side)
        for mode in ("kc", "file"):
            self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
            agy.token_path.unlink(missing_ok=True)
            if mode == "kc":
                agy.store.write_keychain_raw(encode_keyring(intruder))
            else:
                atomic_write(agy.token_path, json_bytes(intruder))
            tx4 = FileTransaction(engine.vault, engine.roots())
            tx4.doc.update(
                provider="antigravity", purpose="switch", outgoing=None, target="side@example.test",
                keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                   "before": None, "after": digest(side_kc.encode("ascii"))}],
            )
            tx4.save()
            rep4 = run_recover()
            self.assertEqual(rep4["outcome"], "success", mode)
            self.assertIn("kept your current sign-in", rep4["summary"].lower(), mode)
            self.assertEqual(identity_key(agy.store.read()), "intruder@example.test", mode)
        # 4b. Signed-out Recover discarding conflicting-email recorded_file_before reports "signed out again"
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(side))
        tx4b = FileTransaction(engine.vault, engine.roots())
        tx4b.doc.update(
            provider="antigravity", purpose="switch", outgoing=None, target="side@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": None, "after": digest(side_kc.encode("ascii"))}],
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(json_bytes(mixed)).decode("ascii"), "after": None}],
        )
        tx4b.save()
        rep4b = run_recover()
        self.assertEqual(rep4b["outcome"], "success")
        self.assertIn("signed out again", rep4b["summary"].lower())

        # 5a. Signed-out switch: fallback file appears DURING keychain.set -> preserved, Keychain rolled back,
        #     unmark_write called (no stuck recovery record), switch refused!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        agy.token_path.unlink(missing_ok=True)
        late_ssh = antigravity_auth("late-ssh@example.test", now=NOW)
        engine.sense_active(fresh="antigravity")
        p5a = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        orig_fk_set = self.fk.set
        planted_late = [False]

        def set_and_plant_fallback(service, account, value, **kwargs):
            res = orig_fk_set(service, account, value, **kwargs)
            if not planted_late[0]:
                planted_late[0] = True
                atomic_write(agy.token_path, json_bytes(late_ssh))
            return res

        with mock.patch.object(keychain, "set", side_effect=set_and_plant_fallback), \
             mock.patch.object(switch_antigravity, "settle_antigravity",
                               wraps=switch_antigravity.settle_antigravity) as spy_settle_5a:
            engine.action("switch", {"provider": "antigravity", "id": side_id,
                                     "plan_id": p5a["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertTrue(planted_late[0])
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(spy_settle_5a.call_count, 0)
        self.assertIsNone(agy.store.read_keychain_raw())
        self.assertEqual(identity_key(agy.store.read()), "late-ssh@example.test")
        self.assertIsNotNone(engine.store.find("antigravity", "late-ssh@example.test"))
        self.assertEqual(recover_transactions(engine.vault), [])

        # 5b. Signed-out switch: KeychainError("failed") while concurrent intruder is already in Keychain ->
        #     mapped to identity error, unmark_write called (no recovery record), intruder untouched!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        agy.token_path.unlink(missing_ok=True)
        engine.sense_active(fresh="antigravity")
        p5b = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]

        def fail_with_existing(service, account, value, **kwargs):
            self.fk.items[(service, account)] = encode_keyring(intruder)
            raise KeychainError("add-generic-password failed", "failed")

        with mock.patch.object(keychain, "set", side_effect=fail_with_existing), \
             mock.patch.object(switch_antigravity, "settle_antigravity",
                               wraps=switch_antigravity.settle_antigravity) as spy_settle:
            engine.action("switch", {"provider": "antigravity", "id": side_id,
                                     "plan_id": p5b["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        rep5b = engine.snapshot()["report"]
        self.assertEqual(rep5b["outcome"], "failed")
        self.assertIn("outgoing sign-in changed", (rep5b.get("summary") or "").lower())
        self.assertEqual(spy_settle.call_count, 0)
        self.assertEqual(identity_key(agy.store.read()), "intruder@example.test")
        self.assertEqual(recover_transactions(engine.vault), [])

        # 6. Recover create-only Keychain restore (snap_kc is None -> replace=False): concurrent Keychain item
        #    landing right before keychain.set triggers StillNeeded and leaves intruder untouched!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        agy.token_path.unlink(missing_ok=True)
        tx6 = FileTransaction(engine.vault, engine.roots())
        tx6.doc.update(
            provider="antigravity", purpose="switch", outgoing="main@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": encode_keyring(main), "after": "x"}],
        )
        tx6.save()
        saw_replace = []

        def race_before_create_only(service, account, value, **kwargs):
            saw_replace.append(kwargs.get("replace", True))
            self.fk.items[(service, account)] = encode_keyring(intruder)
            return orig_fk_set(service, account, value, **kwargs)

        with mock.patch.object(keychain, "set", side_effect=race_before_create_only):
            rep6 = run_recover()
        self.assertEqual(saw_replace, [False])
        self.assertEqual(rep6["outcome"], "failed")
        self.assertEqual(identity_key(agy.store.read()), "intruder@example.test")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        tx6.close()
        engine.recovery = []

        # 7a. File-mode switch: agy process appears DURING F_FULLFSYNC -> _before_replace runs before_mutate()
        #     and aborts BEFORE os.replace!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(main))
        orig_fcntl = core_mod.fcntl.fcntl
        orig_tx_save = FileTransaction.save
        tx_saved, started_agy = [False], []

        def track_tx_save(tx_self):
            orig_tx_save(tx_self)
            if tx_self.doc.get("changes"):
                tx_saved[0] = True

        def start_agy_at_fsync(fd, op, *args):
            res = orig_fcntl(fd, op, *args)
            if tx_saved[0] and not started_agy and op == fcntl.F_FULLFSYNC:
                started_agy.append(engine.procs.add_antigravity("agy_session"))
            return res

        with mock.patch.object(agy.store, "use_keychain", new=False):
            engine.sense_active(fresh="antigravity")
            p7a = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch",
                                                "id": side_id})["plan"]
            with mock.patch.object(FileTransaction, "save", track_tx_save), \
                 mock.patch.object(core_mod.fcntl, "fcntl", side_effect=start_agy_at_fsync):
                engine.action("switch", {"provider": "antigravity", "id": side_id,
                                         "plan_id": p7a["plan_id"], "consent": "now"})
                self.assertTrue(engine.runner.wait(30))
        if started_agy:
            engine.procs.exit_process(started_agy[0].pid)
        self.assertTrue(bool(started_agy))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(identity_key(agy.store.read()), "main@example.test")
        self.assertEqual(recover_transactions(engine.vault), [])

        # 7b. Recover atomic_write: fallback file changes DURING _check_kc_unchanged inside _before_recover_replace
        #     -> _verify_file_boundary runs AFTER _check_kc_unchanged and aborts BEFORE os.replace!
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(side))
        fb_orig = json_bytes(main)
        tx7b = FileTransaction(engine.vault, engine.roots())
        tx7b.doc.update(
            provider="antigravity", purpose="switch", outgoing="main@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": encode_keyring(main), "after": "x"}],
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(fb_orig).decode("ascii"), "after": None}],
        )
        tx7b.save()
        orig_check_kc = switch_antigravity._check_kc_unchanged
        orig_atomic = switch_antigravity.atomic_write
        in_atomic, mutated_in_kc = [False], [False]

        def track_atomic(*args, **kwargs):
            in_atomic[0] = True
            try:
                return orig_atomic(*args, **kwargs)
            finally:
                in_atomic[0] = False

        def mutate_file_during_kc_check(*args, **kwargs):
            res = orig_check_kc(*args, **kwargs)
            if in_atomic[0] and not mutated_in_kc[0]:
                mutated_in_kc[0] = True
                agy.token_path.write_bytes(json_bytes(intruder))
            return res

        with mock.patch.object(switch_antigravity, "atomic_write", side_effect=track_atomic), \
             mock.patch.object(switch_antigravity, "_check_kc_unchanged", side_effect=mutate_file_during_kc_check):
            rep7b = run_recover()
        self.assertTrue(mutated_in_kc[0])
        self.assertEqual(rep7b["outcome"], "failed")
        self.assertEqual(identity_key(json.loads(agy.token_path.read_bytes())), "intruder@example.test")
        tx7b.close()

    def test_r10_signed_out_and_late_fallback_guards(self):
        from accountdeck import switch_antigravity

        engine, agy = self._make_engine()
        side = antigravity_auth("side@example.test", now=NOW)
        side_ext = antigravity_auth("side@example.test", now=NOW + 60)
        late_ssh = antigravity_auth("late-ssh@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        orig_fk_set = self.fk.set

        def run_recover():
            engine.recovery = recover_transactions(engine.vault)
            rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            return engine.snapshot()["report"]

        # 1a. Late fallback during signed-out keychain.set when preserve_fallback raises -> finally still deletes our
        #     Keychain item before settle, and settle/Recover saves late_ssh while keeping it live on disk!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        agy.token_path.unlink(missing_ok=True)
        engine.sense_active(fresh="antigravity")
        p1a = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        orig_save = engine.accounts.save
        orig_settle = switch_antigravity.settle_antigravity
        failed_once, kc_at_settle = [False], []

        def plant_1a(service, account, value, **kwargs):
            res = orig_fk_set(service, account, value, **kwargs)
            atomic_write(agy.token_path, json_bytes(late_ssh))
            return res

        def fail_first_save(*args, **kwargs):
            if not failed_once[0]:
                failed_once[0] = True
                raise RuntimeError("transient vault write error")
            return orig_save(*args, **kwargs)

        def spy_settle(ctx, tx, *args, **kwargs):
            kc_at_settle.append(agy.store.read_keychain_raw())
            return orig_settle(ctx, tx, *args, **kwargs)

        with mock.patch.object(keychain, "set", side_effect=plant_1a), \
             mock.patch.object(engine.accounts, "save", side_effect=fail_first_save), \
             mock.patch.object(switch_antigravity, "settle_antigravity", side_effect=spy_settle):
            engine.action("switch", {"provider": "antigravity", "id": side_id,
                                     "plan_id": p1a["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertTrue(failed_once[0])
        self.assertEqual(kc_at_settle, [None])
        self.assertIsNone(agy.store.read_keychain_raw())
        self.assertEqual(identity_key(agy.store.read()), "late-ssh@example.test")
        self.assertIsNotNone(engine.store.find("antigravity", "late-ssh@example.test"))

        # 1b. Late fallback during signed-out keychain.set when agy starts during preserve_fallback ->
        #     before_mutate() in finally refuses to delete Keychain while agy runs, leaving record open!
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        agy.token_path.unlink(missing_ok=True)
        late_ssh_1b = antigravity_auth("late-ssh-1b@example.test", now=NOW)
        engine.sense_active(fresh="antigravity")
        p1b = engine.action("switch-plan", {"provider": "antigravity", "purpose": "switch", "id": side_id})["plan"]
        spawned_1b = []

        def plant_1b(service, account, value, **kwargs):
            res = orig_fk_set(service, account, value, **kwargs)
            atomic_write(agy.token_path, json_bytes(late_ssh_1b))
            return res

        def start_agy_during_save(*args, **kwargs):
            res = orig_save(*args, **kwargs)
            if not spawned_1b:
                spawned_1b.append(engine.procs.add_antigravity("agy_session"))
            return res

        with mock.patch.object(keychain, "set", side_effect=plant_1b), \
             mock.patch.object(engine.accounts, "save", side_effect=start_agy_during_save), \
             mock.patch.object(keychain, "delete", wraps=self.fk.delete) as spy_del:
            engine.action("switch", {"provider": "antigravity", "id": side_id,
                                     "plan_id": p1b["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        if spawned_1b:
            engine.procs.exit_process(spawned_1b[0].pid)
        self.assertTrue(bool(spawned_1b))
        self.assertEqual(spy_del.call_count, 0)
        self.assertIsNotNone(agy.store.read_keychain_raw())
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        rep1b_rec = run_recover()
        self.assertEqual(rep1b_rec["outcome"], "success")
        self.assertIsNone(agy.store.read_keychain_raw())
        self.assertEqual(identity_key(agy.store.read()), "late-ssh-1b@example.test")
        self.assertEqual(engine.recovery, [])

        # 2. Signed-out Recover with independent external Keychain sign-in to the SAME target email ->
        #    digest differs from recorded after, so Recover keeps the external Keychain sign-in intact!
        side_kc = encode_keyring(side)
        side_ext_kc = encode_keyring(side_ext)
        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = side_ext_kc
        agy.token_path.unlink(missing_ok=True)
        tx2 = FileTransaction(engine.vault, engine.roots())
        tx2.doc.update(
            provider="antigravity", purpose="switch", outgoing=None, target="side@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": None, "after": digest(side_kc.encode("utf-8"))}],
        )
        tx2.save()
        rep2 = run_recover()
        self.assertEqual(rep2["outcome"], "success")
        self.assertEqual(agy.store.read_keychain_raw(), side_ext_kc)
        self.assertEqual(engine.recovery, [])

        # 3. Signed-out Recover with a non-ASCII Keychain value -> UTF-8 digest succeeds (no UnicodeEncodeError),
        #    keeps the non-ASCII Keychain item, and closes the record cleanly!
        non_ascii_kc = '{"email":"caf\u00e9@example.test"}'
        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = non_ascii_kc
        agy.token_path.unlink(missing_ok=True)
        tx3 = FileTransaction(engine.vault, engine.roots())
        tx3.doc.update(
            provider="antigravity", purpose="switch", outgoing=None, target="side@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": None, "after": digest(side_kc.encode("utf-8"))}],
        )
        tx3.save()
        rep3 = run_recover()
        self.assertEqual(rep3["outcome"], "success")
        self.assertEqual(agy.store.read_keychain_raw(), non_ascii_kc)
        self.assertEqual(engine.recovery, [])

        # 4. Repeat signed-out Recover press with empty Keychain and unrecorded fallback file ->
        #    keeps file live with clean summary (no duplicate notice, never falsely says "did not replace").
        self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
        atomic_write(agy.token_path, json_bytes(third))
        tx4 = FileTransaction(engine.vault, engine.roots())
        tx4.doc.update(
            provider="antigravity", purpose="switch", outgoing=None,
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": None, "after": digest(side_kc.encode("utf-8"))}],
        )
        tx4.save()
        n_pre4 = len(engine.snapshot()["notices"])
        rep4 = run_recover()
        self.assertEqual(rep4["outcome"], "success")
        self.assertEqual(identity_key(agy.store.read()), "third@example.test")
        self.assertIn("kept your current sign-in", rep4["summary"].lower())
        msgs4 = [n["message"] for n in engine.snapshot()["notices"][n_pre4:]]
        self.assertEqual(msgs4, [])

    def test_r10_recover_fallback_and_process_guards(self):
        import fcntl
        from accountdeck import core as core_mod

        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        main_fresh = antigravity_auth("main@example.test", now=NOW + 120)
        side = antigravity_auth("side@example.test", now=NOW)
        mixed = antigravity_auth("beta@example.test", now=NOW)
        mixed["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed["id_token_email"] = "alpha@example.test"
        vault_dir = Path(self.paths.data_dir) / "vault"

        def run_recover():
            engine.recovery = recover_transactions(engine.vault)
            rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            return engine.snapshot()["report"]

        # 1. _reconcile_keychain_fallback conflicting-record path: Keychain cleared DURING quarantine ->
        #    _before_recover_replace aborts BEFORE unlink, keeping fallback file and NOT posting sticky notice!
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(side))
        tx1 = FileTransaction(engine.vault, engine.roots())
        tx1.doc.update(
            provider="antigravity", purpose="switch", outgoing="main@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": encode_keyring(main), "after": "x"}],
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(json_bytes(mixed)).decode("ascii"), "after": None}],
        )
        tx1.save()
        orig_q = engine.vault.quarantine
        cleared_in_q = [False]

        def clear_kc_on_recover_quarantine(tag, data):
            res = orig_q(tag, data)
            if tag == "antigravity-recover" and not cleared_in_q[0]:
                cleared_in_q[0] = True
                self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None)
            return res

        n_pre1 = len(engine.snapshot()["notices"])
        with mock.patch.object(engine.vault, "quarantine", side_effect=clear_kc_on_recover_quarantine):
            rep1 = run_recover()
        self.assertTrue(cleared_in_q[0])
        self.assertEqual(rep1["outcome"], "failed")
        self.assertTrue(agy.token_path.exists())
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        msgs1 = [n["message"] for n in engine.snapshot()["notices"][n_pre1:]]
        self.assertFalse(any("conflicting account emails" in m.lower() for m in msgs1))
        tx1.close()

        # 2. _reconcile_keychain_fallback with complete unspent live outgoing fallback AND conflicting recorded
        #    fallback -> keeps live outgoing fallback WITHOUT quarantining conflicting record or posting notice!
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(main_fresh))
        tx2 = FileTransaction(engine.vault, engine.roots())
        tx2.doc.update(
            provider="antigravity", purpose="switch", outgoing="main@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": encode_keyring(main), "after": "x"}],
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(json_bytes(mixed)).decode("ascii"), "after": None}],
        )
        tx2.save()
        q_pre2 = set(vault_dir.glob("quarantine-*"))
        n_pre2 = len(engine.snapshot()["notices"])
        rep2 = run_recover()
        self.assertEqual(rep2["outcome"], "success")
        self.assertEqual(json.loads(agy.token_path.read_bytes()), main_fresh)
        self.assertEqual(set(vault_dir.glob("quarantine-*")) - q_pre2, set())
        msgs2 = [n["message"] for n in engine.snapshot()["notices"][n_pre2:]]
        self.assertFalse(any("conflicting account emails" in m.lower() for m in msgs2))

        # 3. agy process starting during Recover atomic_write F_FULLFSYNC -> _before_recover_replace catches
        #    the running agy session and aborts BEFORE os.replace in BOTH file-mode and signed-out paths!
        orig_fcntl = core_mod.fcntl.fcntl
        orig_aw_p = switch_antigravity.atomic_write
        for label, use_kc, tx_doc, setup in (
            ("file-mode", False,
             {"outgoing": "main@example.test",
              "changes": [{"path": str(agy.token_path),
                           "before": base64.b64encode(json_bytes(main)).decode("ascii"), "after": "x"}]},
             lambda: (self.fk.items.pop((KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT), None),
                      atomic_write(agy.token_path, json_bytes(side)))),
            ("signed-out-file", True,
             {"outgoing": None,
              "keychain_changes": [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                    "before": None, "after": digest(encode_keyring(side).encode("utf-8"))}],
              "changes": [{"path": str(agy.token_path),
                           "before": base64.b64encode(json_bytes(main)).decode("ascii"), "after": None}]},
             lambda: (agy.store.write_keychain_raw(encode_keyring(side)),
                      atomic_write(agy.token_path, json_bytes(side)))),
        ):
            setup()
            tx_p = FileTransaction(engine.vault, engine.roots())
            tx_p.doc.update(provider="antigravity", purpose="switch", **tx_doc)
            tx_p.save()
            spawned = []
            aw_state = {"inside": False, "calls": 0}

            def wrapped_aw(*args, **kwargs):
                aw_state["inside"] = True
                aw_state["calls"] += 1
                try:
                    return orig_aw_p(*args, **kwargs)
                finally:
                    aw_state["inside"] = False

            def start_agy_at_fsync(fd, op, *args):
                res = orig_fcntl(fd, op, *args)
                if aw_state["inside"] and op == fcntl.F_FULLFSYNC and not spawned:
                    spawned.append(engine.procs.add_antigravity("agy_session"))
                return res

            with mock.patch.object(agy.store, "use_keychain", new=use_kc), \
                 mock.patch.object(switch_antigravity, "atomic_write", side_effect=wrapped_aw), \
                 mock.patch.object(core_mod.fcntl, "fcntl", side_effect=start_agy_at_fsync):
                rep_p = run_recover()
            if spawned:
                engine.procs.exit_process(spawned[0].pid)
            self.assertEqual(aw_state["calls"], 1, label)
            self.assertTrue(bool(spawned), label)
            self.assertEqual(rep_p["outcome"], "failed", label)
            self.assertEqual(identity_key(read_json(agy.token_path)), "side@example.test", label)
            self.assertEqual(len(recover_transactions(engine.vault)), 1, label)
            tx_p.close()

    def test_r11_signed_out_renewal_and_rollback_guards(self):
        engine, agy = self._make_engine()
        side = antigravity_auth("side@example.test", now=NOW)
        third = antigravity_auth("third@example.test", now=NOW)
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")

        def run_recover():
            engine.recovery = recover_transactions(engine.vault)
            rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            return engine.snapshot()["report"]

        # 1. Signed-out switch renewed by agy (new access_token/expiry, SAME refresh_token) ->
        #    after_refresh proves ownership, Recover clears Keychain, restores signed-out, and saves renewed copy!
        agy.store.clear_keychain()
        agy.token_path.unlink(missing_ok=True)
        tx1 = FileTransaction(engine.vault, engine.roots())
        tx1.doc.update(provider="antigravity", purpose="switch", outgoing=None, target="side@example.test")
        agy.store.write(tx1, side)
        self.assertEqual(tx1.doc["keychain_changes"][0]["after_refresh"],
                         digest(side["token"]["refresh_token"].encode("utf-8")))
        renewed = json.loads(json.dumps(side))
        renewed["token"]["access_token"] = "renewed-access-token"
        renewed["token"]["expiry"] = "2099-09-09T00:00:00Z"
        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(renewed)
        rep1 = run_recover()
        self.assertEqual(rep1["outcome"], "success")
        self.assertIsNone(agy.store.read_keychain_raw())
        self.assertIn("signed out again", rep1["summary"].lower())
        self.assertEqual(engine.vault.get(side_id)["token"]["access_token"], "renewed-access-token")

        # 2. Signed-out Recover where Keychain holds target account with DIFFERENT refresh_token ->
        #    keeps Keychain, posts honest warning (never falsely claims "did not replace"), closes record.
        diff_side = antigravity_auth("side@example.test", now=NOW + 60)
        diff_side["token"]["refresh_token"] = "different-refresh-token"
        agy.store.clear_keychain()
        tx2 = FileTransaction(engine.vault, engine.roots())
        tx2.doc.update(provider="antigravity", purpose="switch", outgoing=None, target="side@example.test")
        agy.store.write(tx2, side)
        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(diff_side)
        n_pre2 = len(engine.snapshot()["notices"])
        rep2 = run_recover()
        self.assertEqual(rep2["outcome"], "success")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "different-refresh-token")
        notices2 = engine.snapshot()["notices"][n_pre2:]
        self.assertTrue(any(n["level"] == "warning" and "different credentials" in n["message"].lower()
                            for n in notices2))
        self.assertFalse(any("did not replace" in n["message"].lower() for n in notices2))

        # 3. Signed-out Recover with malformed unrecorded fallback (both owned-Keychain-deleted AND empty-Keychain)
        #    -> posts explicit warning about incomplete token file on disk!
        for label, put_kc in (("kc-deleted", True), ("kc-empty", False)):
            agy.store.clear_keychain()
            agy.token_path.unlink(missing_ok=True)
            tx3 = FileTransaction(engine.vault, engine.roots())
            tx3.doc.update(provider="antigravity", purpose="switch", outgoing=None, target="side@example.test")
            agy.store.write(tx3, side)
            if not put_kc:
                agy.store.clear_keychain()
            atomic_write(agy.token_path, b"{not-json")
            n_pre3 = len(engine.snapshot()["notices"])
            rep3 = run_recover()
            self.assertEqual(rep3["outcome"], "success", label)
            self.assertIsNone(agy.store.read_keychain_raw(), label)
            self.assertEqual(agy.token_path.read_bytes(), b"{not-json", label)
            notices3 = engine.snapshot()["notices"][n_pre3:]
            self.assertTrue(any(n["level"] == "warning" and (
                                    "not a complete oauth" in n["message"].lower()
                                    or "incomplete" in n["message"].lower())
                                for n in notices3), label)

        # 4. Empty-Keychain unrecorded fallback disappearing DURING _check_kc_unchanged -> _verify_file_boundary
        #    catches it and keeps the record open!
        agy.store.clear_keychain()
        atomic_write(agy.token_path, json_bytes(third))
        tx4 = FileTransaction(engine.vault, engine.roots())
        tx4.doc.update(provider="antigravity", purpose="switch", outgoing=None,
                       keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": None, "after": digest(encode_keyring(side).encode("utf-8"))}])
        tx4.save()
        orig_read_kc = agy.store.read_keychain_raw
        kc_calls = [0]

        def remove_file_on_boundary():
            kc_calls[0] += 1
            res = orig_read_kc()
            if kc_calls[0] == 3:
                agy.token_path.unlink(missing_ok=True)
            return res

        with mock.patch.object(agy.store, "read_keychain_raw", side_effect=remove_file_on_boundary):
            rep4 = run_recover()
        self.assertEqual(rep4["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        tx4.close()
        engine.recovery = []

        # 5. Late-fallback rollback in _write_keychain:
        #    (a) agy starts DURING _get_keychain() -> before_rollback aborts keychain.delete!
        #    (b) confirmation consent expires DURING preserve_fallback -> before_rollback STILL deletes Keychain!
        from accountdeck import switch_antigravity
        from accountdeck.platform import keychain
        for label, mode in (("agy-during-read", "agy"), ("consent-expired", "consent")):
            agy.store.clear_keychain()
            agy.token_path.unlink(missing_ok=True)
            engine.sense_active(fresh="antigravity")
            plan = engine.action("switch-plan", {"provider": "antigravity", "id": side_id})["plan"]
            orig_set = self.fk.set
            orig_get = self.fk.get
            spawned = []
            sw = {"phase": 0}

            late_doc = antigravity_auth(f"late-r11-{mode}@example.test", now=NOW)

            def set_with_late_fb(service, account, value, **kwargs):
                res = orig_set(service, account, value, **kwargs)
                if sw["phase"] == 0:
                    sw["phase"] = 1
                    atomic_write(agy.token_path, json_bytes(late_doc))
                return res

            def get_spawning_agy(service, account, **kwargs):
                res = orig_get(service, account, **kwargs)
                if mode == "agy" and sw["phase"] == 1:
                    sw["phase"] = 2
                    spawned.append(engine.procs.add_antigravity("agy_session"))
                return res

            orig_pf = engine.accounts.save
            orig_time = switch_antigravity.time.time
            clock_shift = [0.0]

            def expire_consent_on_preserve(*args, **kwargs):
                if mode == "consent" and sw["phase"] == 1:
                    sw["phase"] = 2
                    clock_shift[0] = 3600.0
                return orig_pf(*args, **kwargs)

            with mock.patch.object(keychain, "set", side_effect=set_with_late_fb), \
                 mock.patch.object(keychain, "get", side_effect=get_spawning_agy), \
                 mock.patch.object(engine.accounts, "save", side_effect=expire_consent_on_preserve), \
                 mock.patch.object(switch_antigravity.time, "time",
                                   side_effect=lambda: orig_time() + clock_shift[0]), \
                 mock.patch.object(switch_antigravity, "settle_antigravity",
                                   wraps=switch_antigravity.settle_antigravity) as spy_settle:
                engine.action("switch", {"provider": "antigravity", "id": side_id,
                                         "plan_id": plan["plan_id"], "consent": "now"})
                self.assertTrue(engine.runner.wait(30), label)
            if spawned:
                engine.procs.exit_process(spawned[0].pid)
            self.assertEqual(sw["phase"], 2, label)
            self.assertEqual(engine.snapshot()["report"]["outcome"], "failed", label)
            if mode == "agy":
                self.assertIsNotNone(agy.store.read_keychain_raw(), label)
                self.assertEqual(len(recover_transactions(engine.vault)), 1, label)
                self.assertEqual(run_recover()["outcome"], "success", label)
                self.assertIsNone(agy.store.read_keychain_raw(), label)
                self.assertEqual(engine.recovery, [], label)
            else:
                self.assertEqual(spy_settle.call_count, 0, label)
                self.assertIsNone(agy.store.read_keychain_raw(), label)
                self.assertEqual(recover_transactions(engine.vault), [], label)

    def test_r11_recover_boundary_and_reconcile_guards(self):
        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        mixed = antigravity_auth("beta@example.test", now=NOW)
        mixed["token"]["id_token"] = _jwt_for_email("beta@example.test")
        mixed["id_token_email"] = "alpha@example.test"
        vault_dir = Path(self.paths.data_dir) / "vault"

        def run_recover():
            engine.recovery = recover_transactions(engine.vault)
            rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            return engine.snapshot()["report"]

        # 1a. Post-write_keychain_raw process check: agy starts DURING write_keychain_raw when kc_val != snap_kc ->
        #     Recover fails (keeps record open) even when snap_file is None!
        agy.token_path.unlink(missing_ok=True)
        agy.store.write_keychain_raw(encode_keyring(side))
        tx1 = FileTransaction(engine.vault, engine.roots())
        tx1.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                       keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": encode_keyring(main), "after": "x"}])
        tx1.save()
        orig_wkr = agy.store.write_keychain_raw
        spawned1 = []

        def spawn_after_wkr(raw, *, replace=False):
            orig_wkr(raw, replace=replace)
            spawned1.append(engine.procs.add_antigravity("agy_session"))

        with mock.patch.object(agy.store, "write_keychain_raw", side_effect=spawn_after_wkr):
            rep1 = run_recover()
        engine.procs.exit_process(spawned1[0].pid)
        self.assertEqual(rep1["outcome"], "failed")
        self.assertEqual(identity_key(agy.store.read()), "main@example.test")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)

        # 1b. Now Keychain ALREADY matches kc_val and snap_file is None: if an agy session starts during the
        #     closing _check_kc_unchanged (call #4), the final process check keeps Recover open until agy exits,
        #     and the next press closes cleanly!
        orig_rkc_1b = agy.store.read_keychain_raw
        calls_1b = [0]
        spawned_1b = []

        def spawn_on_final_check():
            calls_1b[0] += 1
            res = orig_rkc_1b()
            if calls_1b[0] == 4:
                spawned_1b.append(engine.procs.add_antigravity("agy_session"))
            return res

        with mock.patch.object(agy.store, "read_keychain_raw", side_effect=spawn_on_final_check):
            rep1b = run_recover()
        self.assertTrue(spawned_1b)
        engine.procs.exit_process(spawned_1b[0].pid)
        self.assertEqual(rep1b["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        self.assertEqual(run_recover()["outcome"], "success")
        self.assertEqual(recover_transactions(engine.vault), [])

        # 2. _reconcile_keychain_fallback conflicting_recorded with snap_file present: agy starts right after
        #    write_keychain_raw BEFORE vault.quarantine -> aborts WITHOUT writing a new quarantine file!
        agy.store.write_keychain_raw(encode_keyring(side))
        atomic_write(agy.token_path, json_bytes(side))
        tx2 = FileTransaction(engine.vault, engine.roots())
        tx2.doc.update(
            provider="antigravity", purpose="switch", outgoing="main@example.test",
            keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                               "before": encode_keyring(main), "after": "x"}],
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(json_bytes(mixed)).decode("ascii"), "after": None}],
        )
        tx2.save()
        q_pre2 = set(vault_dir.glob("quarantine-*"))
        spawned2 = []

        def spawn_after_wkr2(raw, *, replace=False):
            orig_wkr(raw, replace=replace)
            spawned2.append(engine.procs.add_antigravity("agy_session"))

        with mock.patch.object(agy.store, "write_keychain_raw", side_effect=spawn_after_wkr2):
            rep2 = run_recover()
        engine.procs.exit_process(spawned2[0].pid)
        self.assertEqual(rep2["outcome"], "failed")
        self.assertEqual(set(vault_dir.glob("quarantine-*")) - q_pre2, set())
        self.assertTrue(agy.token_path.exists())
        tx2.close()

        # 3. _before_recover_replace post-read process check: agy starts DURING _check_kc_unchanged right before
        #    unlinking unrecorded fallback -> caught BEFORE unlink!
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(side))
        tx3 = FileTransaction(engine.vault, engine.roots())
        tx3.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                       keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": encode_keyring(main), "after": "x"}])
        tx3.save()
        orig_rkc = agy.store.read_keychain_raw
        kc_calls3 = [0]
        spawned3 = []

        def spawn_on_reconcile_kc_read():
            kc_calls3[0] += 1
            res = orig_rkc()
            if kc_calls3[0] == 4:
                spawned3.append(engine.procs.add_antigravity("agy_session"))
            return res

        with mock.patch.object(agy.store, "read_keychain_raw", side_effect=spawn_on_reconcile_kc_read):
            rep3 = run_recover()
        engine.procs.exit_process(spawned3[0].pid)
        self.assertEqual(rep3["outcome"], "failed")
        self.assertTrue(agy.token_path.exists())
        tx3.close()

        # 4. Post-KC-read process check right before clear_keychain() in _signed_out_restore AND write_keychain_raw()
        #    in _restore_target -> agy starting during _check_kc_unchanged aborts BEFORE mutating Keychain!
        for label, outgoing, before_kc in (("signed-out-clear", None, None),
                                           ("keychain-write", "main@example.test", encode_keyring(main))):
            agy.token_path.unlink(missing_ok=True)
            agy.store.write_keychain_raw(encode_keyring(side))
            tx4 = FileTransaction(engine.vault, engine.roots())
            tx4.doc.update(
                provider="antigravity", purpose="switch", outgoing=outgoing,
                keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                   "before": before_kc, "after": digest(encode_keyring(side).encode("utf-8"))}],
            )
            tx4.save()
            calls4 = [0]
            spawned4 = []

            def spawn_before_kc_mutate():
                calls4[0] += 1
                res = orig_rkc()
                if calls4[0] == 3:
                    spawned4.append(engine.procs.add_antigravity("agy_session"))
                return res

            with mock.patch.object(agy.store, "read_keychain_raw", side_effect=spawn_before_kc_mutate):
                rep4 = run_recover()
            engine.procs.exit_process(spawned4[0].pid)
            self.assertEqual(rep4["outcome"], "failed", label)
            self.assertEqual(identity_key(agy.store.read()), "side@example.test", label)
            tx4.close()

    def test_r11_cancel_save_and_sweep_guards(self):
        from accountdeck import switch_antigravity, workfolders

        engine, agy = self._make_engine()
        new_doc = antigravity_auth("cancel-save@example.test", now=NOW)

        # 1. sweep_antigravity_logins with queued _SQLITE_PENDING entry while ENROLL_LOCK is held ->
        #    returns 0 WITHOUT calling retry_pending_sqlite or touching SQLite!
        work = Path(self.paths.data_dir) / "work"
        work.mkdir(parents=True, exist_ok=True)
        fake_folder = work / "agy-login-locked"
        fake_folder.mkdir(mode=0o700)
        workfolders._SQLITE_PENDING.add(str(fake_folder))
        self.addCleanup(lambda: workfolders._SQLITE_PENDING.discard(str(fake_folder)))
        with workfolders.ENROLL_LOCK, \
             mock.patch.object(workfolders, "retry_pending_sqlite") as retry_mock:
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            retry_mock.assert_not_called()
        workfolders._SQLITE_PENDING.discard(str(fake_folder))
        shutil.rmtree(fake_folder, ignore_errors=True)

        # 2. Enrollment.close(cancelled=True) when a finished sign-in fails accounts.save ->
        #    keeps folder (returns False), records outcome='cancelled' + retry_identity_hash,
        #    does NOT set quarantined_hash, posts warning, and the next sweep_antigravity_logins saves cleanly!
        with mock.patch.object(engine.procs, "launch_antigravity_login",
                               return_value={"term": "terminal", "started": time.time(), "pids": []}):
            enr = switch_antigravity.Enrollment(switch_antigravity.context(engine))
        atomic_write(enr.adapter.token_path, json_bytes(new_doc))
        n_pre = len(engine.snapshot()["notices"])
        with mock.patch.object(enr, "exited", return_value=True), \
             mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("db busy")):
            cleaned = enr.close(cancelled=True)
        self.assertFalse(cleaned)
        self.assertTrue(enr.home.exists())
        self.assertEqual(enr.outcome, "cancelled")
        self.assertEqual(enr._retry_identity_hash, workfolders._id_hash("cancel-save@example.test"))
        self.assertIsNone(enr._quarantined_hash)
        notices = engine.snapshot()["notices"][n_pre:]
        self.assertTrue(any(n["level"] == "warning" and "could not be saved yet" in n["message"].lower()
                            for n in notices))
        self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(enr.home.exists())
        self.assertIsNotNone(engine.store.find("antigravity", "cancel-save@example.test"))

    def test_r12_recovery_and_switch_boundary_guards(self):
        from accountdeck import switch_antigravity
        from accountdeck.platform import keychain

        engine, agy = self._make_engine()
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        other = antigravity_auth("other@example.test", now=NOW)
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")

        def run_recover():
            engine.recovery = recover_transactions(engine.vault)
            rp = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": rp["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            return engine.snapshot()["report"]

        # 1. Non-dict "token" in Keychain (str or list) during signed-out Recover -> NO AttributeError crash,
        #    keeps Keychain untouched and closes the record cleanly!
        for label, bad_token in (("str-token", "not-a-dict"), ("list-token", [1, 2])):
            agy.store.clear_keychain()
            agy.token_path.unlink(missing_ok=True)
            tx1 = FileTransaction(engine.vault, engine.roots())
            tx1.doc.update(provider="antigravity", purpose="switch", outgoing=None, target="side@example.test")
            agy.store.write(tx1, side)
            bad_val = encode_keyring({"token": bad_token, "id_token_email": "side@example.test"})
            self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = bad_val
            rep1 = run_recover()
            self.assertEqual(rep1["outcome"], "success", label)
            self.assertEqual(agy.store.read_keychain_raw(), bad_val, label)
            self.assertEqual(recover_transactions(engine.vault), [], label)

        # 2. Conflicting-email / non-OAuth Keychain doc carrying the same refresh_token as after_refresh ->
        #    _switch_wrote_keychain rejects it, keeps Keychain intact, warns on unusable docs, and closes cleanly!
        mixed_ref = json.loads(json.dumps(side))
        mixed_ref["token"]["id_token"] = _jwt_for_email("other@example.test")
        mixed_ref["id_token_email"] = "side@example.test"
        non_oauth_ref = json.loads(json.dumps(side))
        non_oauth_ref["auth_method"] = "api_key"
        wrong_target_ref = json.loads(json.dumps(other))
        wrong_target_ref["token"]["refresh_token"] = side["token"]["refresh_token"]
        for label, weird_doc, expect_warn in (("conflict-email", mixed_ref, True),
                                              ("non-oauth", non_oauth_ref, True),
                                              ("wrong-target", wrong_target_ref, False)):
            agy.store.clear_keychain()
            agy.token_path.unlink(missing_ok=True)
            tx2 = FileTransaction(engine.vault, engine.roots())
            tx2.doc.update(provider="antigravity", purpose="switch", outgoing=None, target="side@example.test")
            agy.store.write(tx2, side)
            weird_raw = encode_keyring(weird_doc)
            self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = weird_raw
            n_pre2 = len(engine.snapshot()["notices"])
            rep2 = run_recover()
            self.assertEqual(rep2["outcome"], "success", label)
            self.assertEqual(agy.store.read_keychain_raw(), weird_raw, label)
            self.assertEqual(recover_transactions(engine.vault), [], label)
            notices2 = engine.snapshot()["notices"][n_pre2:]
            if expect_warn:
                self.assertTrue(any(n["level"] == "warning" and "not a complete oauth sign-in" in n["message"].lower()
                                    for n in notices2), label)
            else:
                self.assertTrue(any(n["level"] == "info" and "differs from the interrupted switch" in n["message"].lower()
                                    for n in notices2), label)

        # 3. _before_recover_replace: file OR Keychain changes DURING Pass-2 _check_no_agy_running ->
        #    Pass-2 live compare catches it BEFORE os.replace/unlink!
        orig_check_no_agy = switch_antigravity._check_no_agy_running
        orig_brr = switch_antigravity._before_recover_replace
        for label3, mutate_kind in (("file-in-pass2-ps", "file"), ("kc-in-pass2-ps", "kc")):
            agy.store.write_keychain_raw(encode_keyring(main))
            atomic_write(agy.token_path, json_bytes(side))
            tx3 = FileTransaction(engine.vault, engine.roots())
            tx3.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test",
                           keychain_changes=[{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                              "before": encode_keyring(main), "after": "x"}])
            tx3.save()
            state3 = {"in_brr": False, "brr_checks": 0, "mutated": False}

            def wrapped_brr(*args, **kwargs):
                state3["in_brr"] = True
                state3["brr_checks"] = 0
                try:
                    return orig_brr(*args, **kwargs)
                finally:
                    state3["in_brr"] = False

            def mutate_during_brr_ps(ctx):
                orig_check_no_agy(ctx)
                if state3["in_brr"]:
                    state3["brr_checks"] += 1
                    if state3["brr_checks"] == 2 and not state3["mutated"]:
                        state3["mutated"] = True
                        if mutate_kind == "file":
                            atomic_write(agy.token_path, json_bytes(other))
                        else:
                            self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(other)

            with mock.patch.object(switch_antigravity, "_before_recover_replace", side_effect=wrapped_brr), \
                 mock.patch.object(switch_antigravity, "_check_no_agy_running", side_effect=mutate_during_brr_ps):
                rep3 = run_recover()
            self.assertTrue(state3["mutated"], label3)
            self.assertEqual(rep3["outcome"], "failed", label3)
            if mutate_kind == "file":
                self.assertEqual(agy.token_path.read_bytes(), json_bytes(other), label3)
            else:
                self.assertEqual(agy.token_path.read_bytes(), json_bytes(side), label3)
                self.assertEqual(identity_key(agy.store.read()), "other@example.test", label3)
            tx3.close()
            engine.recovery = []

        # 4a. _abort_late_fallback: Keychain changes DURING rollback_guard in Pass 1 (call #1) OR Pass 2 (call #2) ->
        #     each pass's _get_keychain() == text catches it and does NOT delete the newer Keychain login!
        # 4b. _abort_late_fallback: agy starts DURING keychain.delete -> post-delete rollback_guard skips
        #     unmark_write so the record stays open for Recover!
        for label, mode in (("kc-changed-in-guard-p1", "kc_p1"), ("kc-changed-in-guard-p2", "kc_p2"),
                            ("agy-during-delete", "agy_delete")):
            agy.store.clear_keychain()
            agy.token_path.unlink(missing_ok=True)
            engine.sense_active(fresh="antigravity")
            plan4 = engine.action("switch-plan", {"provider": "antigravity", "id": side_id})["plan"]
            orig_set4 = self.fk.set
            orig_del4 = self.fk.delete
            orig_procs4 = switch_antigravity.processes
            late_doc4 = antigravity_auth(f"late-r12-{mode}@example.test", now=NOW)
            state4 = {"late_written": False, "guard_calls": 0, "triggered": False}
            spawned4 = []

            def set_late4(service, account, value, **kwargs):
                res = orig_set4(service, account, value, **kwargs)
                if not state4["late_written"]:
                    state4["late_written"] = True
                    atomic_write(agy.token_path, json_bytes(late_doc4))
                return res

            def procs_hook4(ctx):
                res = orig_procs4(ctx)
                if mode in ("kc_p1", "kc_p2") and state4["late_written"]:
                    state4["guard_calls"] += 1
                    target_call = 1 if mode == "kc_p1" else 2
                    if state4["guard_calls"] == target_call:
                        state4["triggered"] = True
                        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(other)
                return res

            def del_hook4(service, account, **kwargs):
                res = orig_del4(service, account, **kwargs)
                if mode == "agy_delete" and state4["late_written"] and not state4["triggered"]:
                    state4["triggered"] = True
                    spawned4.append(engine.procs.add_antigravity("agy_session"))
                return res

            orig_settle4 = switch_antigravity.settle_antigravity
            guards_before_settle4 = []

            def settle_hook4(*args, **kwargs):
                guards_before_settle4.append(state4["guard_calls"])
                return orig_settle4(*args, **kwargs)

            with mock.patch.object(keychain, "set", side_effect=set_late4), \
                 mock.patch.object(keychain, "delete", side_effect=del_hook4) as del_spy4, \
                 mock.patch.object(switch_antigravity, "processes", side_effect=procs_hook4), \
                 mock.patch.object(switch_antigravity, "settle_antigravity",
                                   side_effect=settle_hook4) as settle_spy4:
                engine.action("switch", {"provider": "antigravity", "id": side_id,
                                         "plan_id": plan4["plan_id"], "consent": "now"})
                self.assertTrue(engine.runner.wait(30), label)
            if spawned4:
                engine.procs.exit_process(spawned4[0].pid)
            self.assertTrue(state4["triggered"], label)
            self.assertEqual(engine.snapshot()["report"]["outcome"], "failed", label)
            self.assertEqual(settle_spy4.call_count, 1, label)
            if mode in ("kc_p1", "kc_p2"):
                self.assertEqual(guards_before_settle4, [1 if mode == "kc_p1" else 2], label)
                self.assertEqual(del_spy4.call_count, 0, label)
                self.assertEqual(identity_key(agy.store.read()), "other@example.test", label)
                self.assertEqual(recover_transactions(engine.vault), [], label)
            else:
                self.assertEqual(del_spy4.call_count, 1, label)
                self.assertIsNone(agy.store.read_keychain_raw(), label)
                self.assertEqual(len(recover_transactions(engine.vault)), 1, label)
                self.assertEqual(run_recover()["outcome"], "success", label)
                self.assertEqual(recover_transactions(engine.vault), [], label)
            engine.recovery = []

        # 5a. Ordinary Keychain switch (symmetric P -> K -> P -> K -> M -> P):
        #     (i) agy starts DURING Pass-1 _get_keychain() -> caught by Pass-2 before_mutate() BEFORE keychain.set!
        #     (ii) Keychain changes to `other` DURING Pass-2 before_mutate() -> caught by Pass-2 _get_keychain()
        #          BEFORE keychain.set!
        #     (iii) Keychain changes to `other` on the first `ps` AFTER Pass-2 _get_keychain() -> proves there is NO
        #           pre-write `ps` after Pass-2 _get_keychain() (keychain.set already ran, so `other` stays live
        #           instead of being overwritten by keychain.set, and verify fails instead of committing)!
        #     (iv) agy starts DURING Pass-2 _get_keychain() -> caught by verify's post-write check, telling user
        #          to close Antigravity and press Recover if shown (otherwise try the switch again)!
        from accountdeck.providers import antigravity as agy_mod
        orig_tx_save = FileTransaction.save
        for label, mode in (("agy-in-pass1-kc", "pass1_agy"), ("kc-changed-in-pass2-ps", "pass2_kc"),
                            ("kc-changed-after-pass2-kc", "post_pass2_kc"), ("agy-in-pass2-kc", "pass2_agy")):
            agy.store.write_keychain_raw(encode_keyring(main))
            agy.token_path.unlink(missing_ok=True)
            engine.sense_active(fresh="antigravity")
            plan5a = engine.action("switch-plan", {"provider": "antigravity", "id": side_id})["plan"]
            orig_get5a = agy.store._get_keychain
            orig_procs5a = switch_antigravity.processes
            state5a = {"saved": False, "reads": 0, "ps": 0, "fired": False}
            spawned5a = []

            def track_tx_save(tx_self, *args, **kwargs):
                res = orig_tx_save(tx_self, *args, **kwargs)
                state5a["saved"] = True
                return res

            def get_hook5a():
                res = orig_get5a()
                if state5a["saved"]:
                    state5a["reads"] += 1
                    if mode == "pass1_agy" and state5a["reads"] == 1:
                        state5a["fired"] = True
                        spawned5a.append(engine.procs.add_antigravity("agy_session"))
                    elif mode == "pass2_agy" and state5a["reads"] == 2:
                        state5a["fired"] = True
                        spawned5a.append(engine.procs.add_antigravity("agy_session"))
                return res

            post_p2_doc = antigravity_auth("post-pass2-kc@example.test", now=NOW + 900)

            def procs_hook5a(ctx):
                res = orig_procs5a(ctx)
                if state5a["saved"]:
                    state5a["ps"] += 1
                    if mode == "pass2_kc" and state5a["ps"] == 2 and not state5a["fired"]:
                        state5a["fired"] = True
                        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(other)
                    elif mode == "post_pass2_kc" and state5a["reads"] >= 2 and not state5a["fired"]:
                        state5a["fired"] = True
                        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(post_p2_doc)
                return res

            with mock.patch.object(FileTransaction, "save", track_tx_save), \
                 mock.patch.object(agy.store, "_get_keychain", side_effect=get_hook5a), \
                 mock.patch.object(switch_antigravity, "processes", side_effect=procs_hook5a), \
                 mock.patch.object(keychain, "set", wraps=self.fk.set) as set_spy5a:
                engine.action("switch", {"provider": "antigravity", "id": side_id,
                                         "plan_id": plan5a["plan_id"], "consent": "now"})
                self.assertTrue(engine.runner.wait(30), label)
            if spawned5a:
                engine.procs.exit_process(spawned5a[0].pid)
            self.assertTrue(state5a["fired"], label)
            rep5a = engine.snapshot()["report"]
            self.assertEqual(rep5a["outcome"], "failed", label)
            if mode == "pass1_agy":
                self.assertEqual(set_spy5a.call_count, 0, label)
                self.assertEqual(identity_key(agy.store.read()), "main@example.test", label)
                self.assertEqual(recover_transactions(engine.vault), [], label)
            elif mode == "pass2_kc":
                self.assertEqual(set_spy5a.call_count, 0, label)
                self.assertEqual(identity_key(agy.store.read()), "other@example.test", label)
                self.assertEqual(recover_transactions(engine.vault), [], label)
            elif mode == "post_pass2_kc":
                # Verify caught `post_p2_doc`, after_failure saved it to the vault and restored `main`!
                row_p2 = engine.store.find("antigravity", "post-pass2-kc@example.test")
                self.assertIsNotNone(row_p2, label)
                self.assertEqual(engine.vault.get(row_p2["id"]), post_p2_doc, label)
                self.assertEqual(set_spy5a.call_count, 2, label)
                self.assertEqual(identity_key(agy.store.read()), "main@example.test", label)
                self.assertEqual(recover_transactions(engine.vault), [], label)
            else:
                self.assertEqual(set_spy5a.call_count, 1, label)
                self.assertIn("press recover if shown", (rep5a.get("summary") or "").lower(), label)
                self.assertIn("otherwise try the switch again", (rep5a.get("summary") or "").lower(), label)
                self.assertEqual(len(recover_transactions(engine.vault)), 1, label)
                self.assertEqual(run_recover()["outcome"], "success", label)
                self.assertEqual(recover_transactions(engine.vault), [], label)
            engine.recovery = []

        # 5b. Ordinary Keychain switch post-write stale-fallback unlink: agy starts DURING keychain.set ->
        #     session_guard skips unlinking the stale fallback file AND verify refuses commit!
        agy.store.write_keychain_raw(encode_keyring(main))
        atomic_write(agy.token_path, json_bytes(main))
        engine.sense_active(fresh="antigravity")
        plan5b = engine.action("switch-plan", {"provider": "antigravity", "id": side_id})["plan"]
        orig_set5b = self.fk.set
        spawned5b = []

        def spawn_during_kc_set(service, account, value, **kwargs):
            res = orig_set5b(service, account, value, **kwargs)
            if not spawned5b:
                spawned5b.append(engine.procs.add_antigravity("agy_session"))
            return res

        with mock.patch.object(keychain, "set", side_effect=spawn_during_kc_set):
            engine.action("switch", {"provider": "antigravity", "id": side_id,
                                     "plan_id": plan5b["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        engine.procs.exit_process(spawned5b[0].pid)
        self.assertTrue(agy.token_path.exists())
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(run_recover()["outcome"], "success")
        engine.recovery = []

        # 5c. Ordinary file-mode switch (_write_file):
        #     (i) agy starts DURING _before_replace's _get_keychain() -> caught BEFORE os.replace!
        #     (ii) file changes DURING _before_replace's session_guard -> caught BEFORE os.replace!
        #     (iii) Keychain item appears DURING _before_replace's session_guard -> caught BEFORE os.replace!
        for label, mode in (("agy-in-file-kc-read", "agy"), ("file-changed-in-guard", "file_change"),
                            ("kc-appeared-in-guard", "kc_appear")):
            agy.store.clear_keychain()
            atomic_write(agy.token_path, json_bytes(main))
            engine.sense_active(fresh="antigravity")
            plan5c = engine.action("switch-plan", {"provider": "antigravity", "id": side_id})["plan"]
            orig_aw5c = agy_mod.atomic_write
            orig_get5c = agy.store._get_keychain
            orig_procs5c = switch_antigravity.processes
            state5c = {"in_replace": False, "procs": 0, "fired": False}
            spawned5c = []

            def wrapped_aw5c(path, data, *, before_replace=None, **kwargs):
                def _br():
                    state5c["in_replace"] = True
                    state5c["procs"] = 0
                    try:
                        if before_replace is not None:
                            before_replace()
                    finally:
                        state5c["in_replace"] = False
                return orig_aw5c(path, data, before_replace=_br, **kwargs)

            def get_hook5c():
                res = orig_get5c()
                if mode == "agy" and state5c["in_replace"] and not state5c["fired"]:
                    state5c["fired"] = True
                    spawned5c.append(engine.procs.add_antigravity("agy_session"))
                return res

            def procs_hook5c(ctx):
                res = orig_procs5c(ctx)
                if mode in ("file_change", "kc_appear") and state5c["in_replace"]:
                    state5c["procs"] += 1
                    if state5c["procs"] == 2 and not state5c["fired"]:
                        state5c["fired"] = True
                        if mode == "file_change":
                            atomic_write(agy.token_path, json_bytes(other))
                        else:
                            self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(other)
                return res

            with mock.patch.object(agy_mod, "atomic_write", side_effect=wrapped_aw5c), \
                 mock.patch.object(agy.store, "_get_keychain", side_effect=get_hook5c), \
                 mock.patch.object(switch_antigravity, "processes", side_effect=procs_hook5c):
                engine.action("switch", {"provider": "antigravity", "id": side_id,
                                         "plan_id": plan5c["plan_id"], "consent": "now"})
                self.assertTrue(engine.runner.wait(30), label)
            if spawned5c:
                engine.procs.exit_process(spawned5c[0].pid)
            self.assertTrue(state5c["fired"], label)
            self.assertEqual(engine.snapshot()["report"]["outcome"], "failed", label)
            expected_id = "main@example.test" if mode == "agy" else "other@example.test"
            self.assertEqual(identity_key(agy.store.read()), expected_id, label)
            if mode == "kc_appear":
                self.assertEqual(agy.token_path.read_bytes(), json_bytes(main), label)
            self.assertEqual(recover_transactions(engine.vault), [], label)

        # 6a. File-mode Recover with Keychain item present: agy starts DURING _before_kc_mutate's Pass-1
        #     Keychain check -> caught by Pass-2 BEFORE clear_keychain()!
        agy.store.write_keychain_raw(encode_keyring(side))
        atomic_write(agy.token_path, json_bytes(side))
        tx6a = FileTransaction(engine.vault, engine.roots())
        tx6a.doc.update(
            provider="antigravity", purpose="switch", outgoing="main@example.test",
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(json_bytes(main)).decode("ascii"), "after": "x"}],
        )
        tx6a.save()
        orig_rkc6 = agy.store.read_keychain_raw
        calls6a = [0]
        spawned6a = []

        def spawn_before_file_mode_kc_clear():
            calls6a[0] += 1
            res = orig_rkc6()
            if calls6a[0] == 3:
                spawned6a.append(engine.procs.add_antigravity("agy_session"))
            return res

        with mock.patch.object(agy.store, "read_keychain_raw", side_effect=spawn_before_file_mode_kc_clear):
            rep6a = run_recover()
        engine.procs.exit_process(spawned6a[0].pid)
        self.assertEqual(rep6a["outcome"], "failed")
        self.assertIsNotNone(agy.store.read_keychain_raw())
        tx6a.close()

        # 6b. File-mode signed-out Recover (before=None, live file present): agy starts DURING
        #     _before_recover_replace's Pass-1 Keychain check -> aborts BEFORE unlinking file!
        agy.store.clear_keychain()
        atomic_write(agy.token_path, json_bytes(side))
        tx6b = FileTransaction(engine.vault, engine.roots())
        tx6b.doc.update(
            provider="antigravity", purpose="switch", outgoing=None,
            changes=[{"path": str(agy.token_path), "before": None, "after": "x"}],
        )
        tx6b.save()
        calls6b = [0]
        spawned6b = []

        def spawn_before_file_mode_unlink():
            calls6b[0] += 1
            res = orig_rkc6()
            if calls6b[0] == 4:
                spawned6b.append(engine.procs.add_antigravity("agy_session"))
            return res

        with mock.patch.object(agy.store, "read_keychain_raw", side_effect=spawn_before_file_mode_unlink):
            rep6b = run_recover()
        engine.procs.exit_process(spawned6b[0].pid)
        self.assertEqual(rep6b["outcome"], "failed")
        self.assertTrue(agy.token_path.exists())
        tx6b.close()

        # 6c. Signed-out Keychain Recover WITH unrecorded fallback file: agy starts DURING clear_keychain() ->
        #     post-delete guard keeps record open, persists cleared_kc=True, and press 2 tells user the
        #     interrupted switch's sign-in was removed and Antigravity now uses the sign-in on disk!
        agy.store.clear_keychain()
        agy.token_path.unlink(missing_ok=True)
        tx6c = FileTransaction(engine.vault, engine.roots())
        tx6c.doc.update(provider="antigravity", purpose="switch", outgoing=None, target="side@example.test")
        agy.store.write(tx6c, side)
        atomic_write(agy.token_path, json_bytes(other))
        orig_clear6c = agy.store.clear_keychain
        spawned6c = []

        def spawn_during_clear():
            orig_clear6c()
            spawned6c.append(engine.procs.add_antigravity("agy_session"))

        with mock.patch.object(agy.store, "clear_keychain", side_effect=spawn_during_clear):
            rep6c = run_recover()
        engine.procs.exit_process(spawned6c[0].pid)
        self.assertEqual(rep6c["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        n_pre6c = len(engine.snapshot()["notices"])
        rep6c_2 = run_recover()
        self.assertEqual(rep6c_2["outcome"], "success")
        self.assertIn("sign-in on disk", rep6c_2["summary"].lower())
        notices6c = engine.snapshot()["notices"][n_pre6c:]
        self.assertTrue(any("removed the sign-in from the interrupted switch" in n["message"].lower()
                            for n in notices6c))
        self.assertEqual(recover_transactions(engine.vault), [])
        agy.token_path.unlink(missing_ok=True)

        # 6d. File-mode Recover with Keychain item present: agy starts INSIDE clear_keychain() ->
        #     post-clear _check_no_agy_running keeps record open and does NOT replace the file!
        agy.store.write_keychain_raw(encode_keyring(side))
        atomic_write(agy.token_path, json_bytes(side))
        tx6d = FileTransaction(engine.vault, engine.roots())
        tx6d.doc.update(
            provider="antigravity", purpose="switch", outgoing="main@example.test",
            changes=[{"path": str(agy.token_path),
                      "before": base64.b64encode(json_bytes(main)).decode("ascii"), "after": "x"}],
        )
        tx6d.save()
        spawned6d = []

        def spawn_during_file_mode_clear():
            orig_clear6c()
            spawned6d.append(engine.procs.add_antigravity("agy_session"))

        with mock.patch.object(agy.store, "clear_keychain", side_effect=spawn_during_file_mode_clear), \
             mock.patch.object(switch_antigravity, "atomic_write", wraps=switch_antigravity.atomic_write) as aw_spy6d:
            rep6d = run_recover()
        self.assertTrue(spawned6d)
        engine.procs.exit_process(spawned6d[0].pid)
        self.assertEqual(rep6d["outcome"], "failed")
        self.assertEqual(aw_spy6d.call_count, 0)
        self.assertEqual(agy.token_path.read_bytes(), json_bytes(side))
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        self.assertEqual(run_recover()["outcome"], "success")
        self.assertEqual(agy.token_path.read_bytes(), json_bytes(main))
        self.assertEqual(recover_transactions(engine.vault), [])

        # 6e. Recover _before_kc_mutate: Keychain changes to `other` DURING Pass-2 _check_no_agy_running ->
        #     Pass-2 _check_kc_unchanged catches it BEFORE clear_keychain() / write_keychain_raw(),
        #     preserving `other` across signed-out Keychain, Keychain restore, and file-mode Recover!
        for label, kc_changes, file_changes, outgoing in (
            ("signed-out-clear",
             [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
               "before": None, "after": digest(encode_keyring(side).encode("utf-8"))}],
             [], None),
            ("keychain-write",
             [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
               "before": encode_keyring(main), "after": "x"}],
             [], "main@example.test"),
            ("file-mode-clear",
             [],
             [{"path": str(agy.token_path),
               "before": base64.b64encode(json_bytes(main)).decode("ascii"), "after": "x"}],
             "main@example.test"),
        ):
            agy.store.write_keychain_raw(encode_keyring(side))
            if file_changes:
                atomic_write(agy.token_path, json_bytes(side))
            else:
                agy.token_path.unlink(missing_ok=True)
            tx6e = FileTransaction(engine.vault, engine.roots())
            tx6e.doc.update(provider="antigravity", purpose="switch", outgoing=outgoing,
                            keychain_changes=kc_changes, changes=file_changes)
            tx6e.save()
            orig_bkm = switch_antigravity._before_kc_mutate
            state6e = {"in_bkm": False, "ps": 0, "mutated": False}

            def wrapped_bkm(*args, **kwargs):
                state6e["in_bkm"] = True
                state6e["ps"] = 0
                try:
                    return orig_bkm(*args, **kwargs)
                finally:
                    state6e["in_bkm"] = False

            def mutate_kc_during_bkm_ps(ctx):
                orig_check_no_agy(ctx)
                if state6e["in_bkm"]:
                    state6e["ps"] += 1
                    if state6e["ps"] == 2 and not state6e["mutated"]:
                        state6e["mutated"] = True
                        self.fk.items[(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)] = encode_keyring(other)

            with mock.patch.object(switch_antigravity, "_before_kc_mutate", side_effect=wrapped_bkm), \
                 mock.patch.object(switch_antigravity, "_check_no_agy_running", side_effect=mutate_kc_during_bkm_ps), \
                 mock.patch.object(agy.store, "clear_keychain", wraps=orig_clear6c) as clr_spy6e, \
                 mock.patch.object(agy.store, "write_keychain_raw", wraps=agy.store.write_keychain_raw) as wkr_spy6e:
                rep6e = run_recover()
            self.assertTrue(state6e["mutated"], label)
            self.assertEqual(rep6e["outcome"], "failed", label)
            self.assertEqual(clr_spy6e.call_count, 0, label)
            self.assertEqual(wkr_spy6e.call_count, 0, label)
            self.assertEqual(identity_key(agy.store.read()), "other@example.test", label)
            tx6e.close()
            engine.recovery = []

        # 6f. Closing _check_no_agy_running checks in Recover (unrecorded-fallback signed-out branch,
        #     signed-out closing branch, and file-mode closing branch): if agy starts during the final
        #     live check right before returning, Recover MUST fail and keep the record open!
        orig_kc_unchanged = switch_antigravity._check_kc_unchanged
        orig_vfb = switch_antigravity._verify_file_boundary
        orig_aw6f = switch_antigravity.atomic_write
        for label6f, mode6f in (("signed-out-unrecorded-fallback", "so_unrec"),
                                ("signed-out-closing", "so_close"),
                                ("file-mode-closing", "file_close")):
            spawned6f = []
            state6f = {"armed": False, "vfb_calls": 0}
            if mode6f == "so_unrec":
                use_kc6f = True
                agy.store.clear_keychain()
                atomic_write(agy.token_path, json_bytes(side))
                tx_doc6f = {
                    "outgoing": None,
                    "keychain_changes": [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": None, "after": digest(encode_keyring(side).encode("utf-8"))}],
                    "changes": [],
                }
            elif mode6f == "so_close":
                use_kc6f = True
                agy.store.write_keychain_raw(encode_keyring(side))
                agy.token_path.unlink(missing_ok=True)
                tx_doc6f = {
                    "outgoing": None,
                    "keychain_changes": [{"service": KEYCHAIN_SERVICE, "account": KEYCHAIN_ACCOUNT,
                                          "before": None, "after": digest(encode_keyring(side).encode("utf-8"))}],
                    "changes": [],
                }
            else:
                use_kc6f = False
                agy.store.clear_keychain()
                atomic_write(agy.token_path, json_bytes(side))
                tx_doc6f = {
                    "outgoing": "main@example.test",
                    "changes": [{"path": str(agy.token_path),
                                 "before": base64.b64encode(json_bytes(main)).decode("ascii"), "after": "x"}],
                }
            tx6f = FileTransaction(engine.vault, engine.roots())
            tx6f.doc.update(provider="antigravity", purpose="switch", **tx_doc6f)
            tx6f.save()

            def clear_hook6f():
                res = orig_clear6c()
                if mode6f == "so_close":
                    state6f["armed"] = True
                return res

            def aw_hook6f(*args, **kwargs):
                res = orig_aw6f(*args, **kwargs)
                if mode6f == "file_close":
                    state6f["armed"] = True
                return res

            def vfb_hook6f(*args, **kwargs):
                res = orig_vfb(*args, **kwargs)
                if mode6f == "so_unrec":
                    state6f["vfb_calls"] += 1
                    if state6f["vfb_calls"] == 1 and not spawned6f:
                        spawned6f.append(engine.procs.add_antigravity("agy_session"))
                return res

            def kc_hook6f(*args, **kwargs):
                res = orig_kc_unchanged(*args, **kwargs)
                if mode6f in ("so_close", "file_close") and state6f["armed"] and not spawned6f:
                    spawned6f.append(engine.procs.add_antigravity("agy_session"))
                return res

            with mock.patch.object(agy.store, "use_keychain", new=use_kc6f), \
                 mock.patch.object(agy.store, "clear_keychain", side_effect=clear_hook6f), \
                 mock.patch.object(switch_antigravity, "atomic_write", side_effect=aw_hook6f), \
                 mock.patch.object(switch_antigravity, "_verify_file_boundary", side_effect=vfb_hook6f), \
                 mock.patch.object(switch_antigravity, "_check_kc_unchanged", side_effect=kc_hook6f):
                rep6f = run_recover()
            if spawned6f:
                engine.procs.exit_process(spawned6f[0].pid)
            self.assertTrue(bool(spawned6f), label6f)
            self.assertEqual(rep6f["outcome"], "failed", label6f)
            self.assertEqual(len(recover_transactions(engine.vault)), 1, label6f)
            tx6f.close()
            engine.recovery = []


class AdapterTest(unittest.TestCase):
    """Tests the real Antigravity adapter against the synthetic `agy` binary subprocess."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ad-agy-adapter-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.paths = Paths.synthetic(self.root)
        build_fake_home(self.paths, codex_identity=str(uuid.uuid4()), antigravity_email="main@example.test")
        self.procs = FakeProcessController(self.paths)
        self.agy = Antigravity(self.paths, self.procs)
        self.token = self.agy.token_path

    def leftovers(self):
        return list((Path(self.paths.data_dir) / "work").glob("agy-*"))

    def test_live_and_saved_usage_checks_and_env_hygiene(self):
        leaked = {
            "GEMINI_API_KEY": "synthetic-key",
            "GOOGLE_API_KEY": "synthetic-key",
            "AGY_CLOUDCODE_URL": "https://redirect.example.test",
            "AGY_DIR": "/nonexistent",
            "GOOGLE_APPLICATION_CREDENTIALS": "/nonexistent.json",
        }
        self.assertTrue(set(leaked) <= set(cleared_env(isolated=True)))
        with mock.patch.dict(os.environ, leaked):
            live = self.agy.usage(live=True)
            self.assertIsNone(live.error)
            self.assertIsNotNone(live.usage)
            self.assertEqual(len(live.usage["windows"]), 4)
            saved = antigravity_auth("side@example.test", now=time.time())
            iso = self.agy.usage(saved, persist=lambda doc: "accepted")
            self.assertIsNone(iso.error)
            self.assertIsNotNone(iso.usage)
        self.assertEqual(self.leftovers(), [])

    def test_expired_saved_login_rotation_persists_and_cleans_up(self):
        before = antigravity_auth("side@example.test", lifetime=-60)
        stored = []
        reading = self.agy.usage(before, persist=lambda doc: stored.append(doc) or "accepted")
        self.assertIsNone(reading.error)
        self.assertTrue(reading.meta.get("rotated"))
        self.assertEqual(len(stored), 1)
        self.assertNotEqual(stored[0]["token"]["refresh_token"], before["token"]["refresh_token"])
        self.assertEqual(self.leftovers(), [])

    def test_corrupt_or_conflicting_rotation_is_quarantined(self):
        before = antigravity_auth("side@example.test", lifetime=-60)
        quarantined = []
        reading = self.agy.usage(
            before,
            persist=lambda doc: "conflict",
            quarantine=lambda raw: quarantined.append(raw),
        )
        self.assertIsNone(reading.error)
        self.assertTrue(reading.meta.get("needs_review"))
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(self.leftovers(), [])

        # Corrupt rotated file bytes are also quarantined without losing them.
        orig = self.agy._run_usage
        quarantined.clear()

        def corrupt_token(home, *, isolated):
            res = orig(home, isolated=isolated)
            (home / ".gemini" / "antigravity-cli" / TOKEN_FILE).write_bytes(b"{half-written")
            return res

        with mock.patch.object(self.agy, "_run_usage", corrupt_token):
            reading2 = self.agy.usage(before, persist=lambda doc: "accepted",
                                      quarantine=lambda raw: quarantined.append(raw))
        self.assertTrue(reading2.meta.get("needs_review"))
        self.assertEqual(quarantined, [b"{half-written"])
        self.assertEqual(self.leftovers(), [])

        # A valid JSON rotation whose identity changed must be quarantined and NEVER persisted.
        quarantined.clear()
        persisted = []
        wrong_account = json_bytes(antigravity_auth("someone-else@example.test", now=time.time()))

        def swap_identity(home, *, isolated):
            res = orig(home, isolated=isolated)
            (home / ".gemini" / "antigravity-cli" / TOKEN_FILE).write_bytes(wrong_account)
            return res

        with mock.patch.object(self.agy, "_run_usage", swap_identity):
            reading3 = self.agy.usage(before, persist=lambda doc: persisted.append(doc) or "accepted",
                                      quarantine=lambda raw: quarantined.append(raw))
        self.assertTrue(reading3.meta.get("needs_review"))
        self.assertEqual(persisted, [])
        self.assertEqual(quarantined, [wrong_account])
        self.assertEqual(self.leftovers(), [])

    def test_read_only_check_strips_refresh_token_and_never_persists(self):
        doc = antigravity_auth("ro@example.test", refresh_token="synthetic-revoked")
        self.assertEqual(without_refresh(doc)["token"]["refresh_token"], "")
        persisted = []
        reading = self.agy.usage(doc, read_only=True, persist=lambda d: persisted.append(d) or "accepted")
        self.assertIsNone(reading.error)
        self.assertEqual(persisted, [])
        self.assertEqual(self.leftovers(), [])

    def test_timeout_reports_network_timeout_and_never_raises_value_error(self):
        fake_proc = mock.Mock()
        fake_proc.wait.side_effect = [subprocess.TimeoutExpired(["agy"], 25), 0]
        with mock.patch.object(self.procs, "spawn_helper", return_value=fake_proc):
            reading = self.agy.usage(live=True)
        self.assertIsNotNone(reading.error)
        self.assertEqual((reading.error.kind, reading.error.code, reading.error.http_class),
                         ("network", "timeout", "timeout"))
        fake_proc.kill.assert_called_once()

    def test_settle_keeps_workfolder_on_quarantine_failure_and_quarantines_non_dict(self):
        before = antigravity_auth("side@example.test", lifetime=-60)
        orig = self.agy._run_usage
        quarantined = []

        def write_non_dict(home, *, isolated):
            res = orig(home, isolated=isolated)
            (home / ".gemini" / "antigravity-cli" / TOKEN_FILE).write_bytes(b"[1, 2, 3]")
            return res

        with mock.patch.object(self.agy, "_run_usage", write_non_dict):
            reading = self.agy.usage(before, persist=lambda d: "accepted",
                                     quarantine=lambda raw: quarantined.append(raw))
        self.assertTrue(reading.meta.get("needs_review"))
        self.assertEqual(quarantined, [b"[1, 2, 3]"])
        self.assertEqual(self.leftovers(), [])

        # If quarantine itself raises OSError (e.g. disk full), workfolder MUST be kept (not deleted).
        with mock.patch.object(self.agy, "_run_usage", write_non_dict):
            with self.assertRaises(OSError):
                self.agy.usage(before, persist=lambda d: "accepted",
                               quarantine=mock.Mock(side_effect=OSError("disk full")))
        self.assertEqual(len(self.leftovers()), 1)

    def test_api_key_auth_is_rejected_as_unsupported(self):
        atomic_write(self.token, json_bytes({"auth_method": "api-key", "id_token_email": "api@example.test"}))
        active = self.agy.active_identity()
        self.assertEqual((active.status, active.reason), ("unknown", "api_key"))
        with self.assertRaises(DeckError) as exc:
            self.agy.validate_switchable()
        self.assertEqual(exc.exception.code, "unsupported")


class EngineSwitchAndRecoveryTest(unittest.TestCase):
    """Whole-engine tests for Antigravity: capture, enrollment, waiting switch, crash recovery,
    workfolder sweep, read-only mode, concurrency, and menubar."""

    def make(self, *, owner_lock=None):
        root = Path(tempfile.mkdtemp(prefix="ad-agy-engine-"))
        self.addCleanup(shutil.rmtree, root, True)
        self.paths = Paths.synthetic(root)
        build_fake_home(self.paths, codex_identity=str(uuid.uuid4()), antigravity_email="main@example.test")
        self.procs = FakeProcessController(self.paths)
        self.agy = Antigravity(self.paths, self.procs)
        self.token = self.agy.token_path
        self.engine = Engine(
            self.paths, owner_lock=owner_lock,
            providers={"codex": FakeCodex(self.paths), "antigravity": self.agy},
            procs=self.procs, vault=Vault(self.paths.data_dir / "vault", protect=test_cipher),
            status_sources={}, start=False, inline=True,
            timings=Timings(lock_wait=1.0),
        )
        self.addCleanup(self.engine.stop)
        return self.engine

    def plan(self, purpose, account=None, provider="antigravity"):
        body = {"provider": provider, "purpose": purpose}
        if account is not None:
            body["id"] = account
        return self.engine.action("switch-plan", body)["plan"]

    def act(self, name, account=None, *, wait=True, provider="antigravity", consent="now"):
        plan = self.plan(name, account, provider=provider)
        self.assertEqual(plan["blockers"], [], plan)
        body = {"provider": provider, "plan_id": plan["plan_id"], "consent": consent}
        if account is not None:
            body["id"] = account
        self.engine.action(name, body)
        if wait:
            self.assertTrue(self.engine.runner.wait(30))
        return self.engine.snapshot()

    def save_side(self, email="side@example.test", **spec):
        doc = antigravity_auth(email, **spec)
        key = self.engine.accounts.save("antigravity", doc, self.agy.identity(doc), source="login")
        return key, doc

    def saved(self, email):
        return self.engine.store.find("antigravity", email)

    def test_capture_add_finish_cancel_and_switch_waits_for_sessions(self):
        engine = self.make()
        engine.tick()
        self.assertEqual(contract.validate_state(engine.snapshot()), [])
        self.act("capture")
        main = self.saved("main@example.test")
        self.assertIsNotNone(main)

        # Add a second account through Enrollment (private 0700 workdir); live login stays untouched.
        live_before = self.token.read_bytes()
        self.act("add")
        self.assertIsNotNone(engine.snapshot()["login"])
        self.assertEqual(self.token.read_bytes(), live_before)
        # Approve the synthetic stub login process inside the private 0700 workdir.
        flow = engine.login["_flow"]
        approve = flow.adapter.token_path.with_name("stub-approve")
        approve.parent.mkdir(parents=True, exist_ok=True)
        approve.write_text("added@example.test", encoding="utf-8")
        deadline = time.monotonic() + 5.0
        while not flow.adapter.token_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(os.stat(flow.home).st_mode & 0o777, 0o700)
        self.act("finish-login")
        self.assertIsNone(engine.snapshot()["login"])
        self.assertEqual(self.token.read_bytes(), live_before)
        added = [r for r in engine.store.accounts() if r["provider"] == "antigravity" and r["id"] != main["id"]]
        self.assertEqual(len(added), 1)
        side_id = added[0]["id"]

        # Switch while an Antigravity TUI session is open: consent="now" refuses, consent="wait" waits and NEVER signals it.
        session = self.procs.add_antigravity("agy_session")
        refused = self.act("switch", side_id, consent="now")["report"]
        self.assertEqual(refused["outcome"], "failed")
        self.assertEqual(refused["error"]["code"], "busy")
        self.assertEqual([c for c in self.procs.calls if c[0] == "stop_consumer"], [])

        self.act("switch", side_id, wait=False, consent="idle")
        deadline = time.monotonic() + 5.0
        while (engine.snapshot().get("pending") or {}).get("phase") != "waiting_idle" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(engine.snapshot()["pending"]["phase"], "waiting_idle")
        self.assertEqual([c for c in self.procs.calls if c[0] == "stop_consumer"], [])
        self.procs.exit_process(session.pid)
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(identity_key(read_json(self.token)), added[0]["identity"])
        self.assertEqual([c for c in self.procs.calls if c[0] == "stop_consumer"], [])
        self.assertEqual(contract.validate_state(engine.snapshot()), [])

    def test_cancel_login_saves_completed_login_and_cleans_workdir(self):
        engine = self.make()
        engine.tick()
        self.act("add")
        flow = engine.login["_flow"]
        home = flow.home
        approve = flow.adapter.token_path.with_name("stub-approve")
        approve.parent.mkdir(parents=True, exist_ok=True)
        approve.write_text("cancelled-after-done@example.test", encoding="utf-8")
        deadline = time.monotonic() + 5.0
        while not flow.adapter.token_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.act("cancel-login")
        self.assertIsNone(engine.snapshot()["login"])
        self.assertFalse(home.exists())
        self.assertTrue(any(r["provider"] == "antigravity" for r in engine.store.accounts()))

    def test_failed_verification_after_live_rewrite_rolls_back_cleanly(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        side_id, _ = self.save_side()
        orig = Antigravity._run_usage

        def refused(adapter, home, *, isolated):
            if not isolated and identity_key(read_json(self.token)) == "side@example.test":
                # Simulate `agy` rewriting the token file before rejecting the account.
                self.token.write_text(json.dumps(read_json(self.token), indent=2), encoding="utf-8")
                raise ProviderError("refresh_rejected", message=REJECTED_MESSAGE)
            return orig(adapter, home, isolated=isolated)

        with mock.patch.object(Antigravity, "_run_usage", refused):
            report = self.act("switch", side_id)["report"]
        self.assertEqual(report["outcome"], "failed")
        self.assertEqual(identity_key(read_json(self.token)), "main@example.test")
        self.assertEqual(engine.recovery, [])

    def test_interrupted_switch_recovery_preserves_renewals_quarantines_corrupt_and_is_idempotent(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        main = self.saved("main@example.test")
        side_id, side = self.save_side()

        # Simulate crash after writing target login.
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        tx.write(self.token, json_bytes(side))
        # Both live `side` and vaulted `main` renewed before recovery.
        live = read_json(self.token)
        live["token"]["refresh_token"] = "side-renewed-live"
        atomic_write(self.token, json_bytes(live))
        saved_main = engine.vault.get(main["id"])
        newest_main = json.loads(json.dumps(saved_main))
        newest_main["token"]["refresh_token"] = "main-renewed-vault"
        newest_main["token"]["expiry"] = "2099-01-01T00:00:00Z"
        self.assertEqual(engine.accounts._put_rotating("antigravity", main["id"], newest_main, "probe",
                                                       expected=saved_main), "accepted")
        engine.recovery = recover_transactions(engine.vault)

        # Running agy blocks recovery; once closed, recovery succeeds.
        host = self.procs.add_antigravity("agy_host")
        self.assertEqual([b["code"] for b in self.plan("recover")["blockers"]], ["busy"])
        self.procs.exit_process(host.pid)
        report = self.act("recover")["report"]
        self.assertEqual(report["outcome"], "success")
        self.assertEqual(read_json(self.token)["token"]["refresh_token"], "main-renewed-vault")
        self.assertEqual(engine.vault.get(side_id)["token"]["refresh_token"], "side-renewed-live")
        self.assertEqual(engine.recovery, [])

        # Pressing Recover a second time is harmless and idempotent.
        report2 = self.act("recover")["report"]
        self.assertEqual(report2["outcome"], "success")
        self.assertEqual(read_json(self.token)["token"]["refresh_token"], "main-renewed-vault")

    def test_recover_quarantines_corrupt_live_file_and_stops_if_quarantine_fails(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        _, side = self.save_side()
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        tx.write(self.token, json_bytes(side))
        self.token.write_bytes(b"{corrupt-live-token")
        engine.recovery = recover_transactions(engine.vault)

        # If quarantine fails, the corrupt live file is left untouched and record stays open.
        with mock.patch.object(engine.vault, "quarantine", side_effect=OSError("disk full")):
            report = self.act("recover")["report"]
        self.assertEqual(report["outcome"], "failed")
        self.assertEqual(self.token.read_bytes(), b"{corrupt-live-token")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)

        # Once vault works again, corrupt bytes are quarantined and outgoing account is restored.
        report2 = self.act("recover")["report"]
        self.assertEqual(report2["outcome"], "success")
        self.assertEqual(identity_key(read_json(self.token)), "main@example.test")
        quarantined = list((Path(self.paths.data_dir) / "vault").glob("quarantine-antigravity-recover-*"))
        self.assertTrue(quarantined)

    def test_corrupt_record_without_saved_outgoing_is_set_aside(self):
        engine = self.make()
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch")
        tx.write(self.token, json_bytes(antigravity_auth("side@example.test")))
        tx.doc["changes"][0]["before"] = "not valid base64!!!"
        tx.save()
        engine.recovery = recover_transactions(engine.vault)
        self.act("recover")
        self.assertEqual(recover_transactions(engine.vault), [])
        self.assertTrue(engine.vault.path("set-aside-" + tx.key).exists())

    def test_switch_waits_for_in_flight_live_read_using_events(self):
        engine = self.make()
        engine.tick()
        side_id, _ = self.save_side()
        started, release, lock_contested = threading.Event(), threading.Event(), threading.Event()
        orig = Antigravity._run_usage
        orig_lock_for = engine.scheduler.account_lock

        class TrackedLock:
            def __init__(self, inner):
                self._inner = inner

            def acquire(self, *args, **kwargs):
                if self._inner.acquire(blocking=False):
                    return True
                lock_contested.set()
                return self._inner.acquire(*args, **kwargs)

            def release(self):
                return self._inner.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *exc):
                self.release()

        tracked = TrackedLock(orig_lock_for("unsaved-antigravity"))

        def slow_live_read(adapter, home, *, isolated):
            if not isolated and threading.current_thread().name == "agy-reader":
                doc = read_json(self.token)
                started.set()
                release.wait(20)
                doc["token"]["refresh_token"] = "renewed-during-live-read"
                doc["token"]["expiry"] = "2099-01-01T00:00:00Z"
                atomic_write(self.token, json_bytes(doc))
                return usage_payload()
            return orig(adapter, home, isolated=isolated)

        def account_lock(key):
            return tracked if key == "unsaved-antigravity" else orig_lock_for(key)

        with mock.patch.object(Antigravity, "_run_usage", slow_live_read), \
             mock.patch.object(engine.scheduler, "account_lock", side_effect=account_lock):
            reader = threading.Thread(
                name="agy-reader",
                target=lambda: engine.accounts.read("unsaved-antigravity", active_identity=dict(engine.active_identity)),
            )
            reader.start()
            self.assertTrue(started.wait(10))
            self.act("switch", side_id, wait=False)
            self.assertTrue(lock_contested.wait(10))
            # Switch is blocked waiting on the real read lock: live token MUST remain untouched.
            self.assertEqual(identity_key(read_json(self.token)), "main@example.test")
            release.set()
            reader.join(20)
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(identity_key(read_json(self.token)), "side@example.test")
        main = self.saved("main@example.test")
        self.assertEqual(engine.vault.get(main["id"])["token"]["refresh_token"], "renewed-during-live-read")

    def test_verify_timeout_ends_unconfirmed_keeps_new_login_and_uses_agy_alert(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        side_id, _ = self.save_side()
        orig = Antigravity._run_usage

        def timeout_live(adapter, home, *, isolated):
            if not isolated and identity_key(read_json(self.token)) == "side@example.test":
                raise ProviderError("network", detail="timeout", meta={"class": "timeout"}, message="Timed out")
            return orig(adapter, home, isolated=isolated)

        with mock.patch.object(Antigravity, "_run_usage", timeout_live):
            snap = self.act("switch", side_id)
        self.assertEqual(snap["report"]["outcome"], "success")
        self.assertEqual(snap["report"]["verified"], "unconfirmed")
        self.assertEqual(identity_key(read_json(self.token)), "side@example.test")
        alert = alerts.switch_result("Side", "antigravity", "unconfirmed", NOW)
        self.assertIn("Antigravity could not report usage", alert["message"])
        self.assertNotIn("opened", alert["message"])

    def test_verify_detects_mid_verify_live_identity_swap_and_preserves_third_account(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        side_id, _ = self.save_side()
        third = antigravity_auth("third@example.test", now=time.time())
        orig = Antigravity._run_usage

        def swap_during_verify(adapter, home, *, isolated):
            if not isolated and identity_key(read_json(self.token)) == "side@example.test":
                res = orig(adapter, home, isolated=isolated)
                atomic_write(self.token, json_bytes(third))
                return res
            return orig(adapter, home, isolated=isolated)

        with mock.patch.object(Antigravity, "_run_usage", swap_during_verify):
            snap = self.act("switch", side_id)
        self.assertEqual(snap["report"]["outcome"], "failed")
        # Third account was saved instead of lost, switch did NOT falsely commit as side, and rollback restored main.
        self.assertIsNotNone(self.saved("third@example.test"))
        self.assertEqual(identity_key(read_json(self.token)), "main@example.test")
        self.assertEqual(engine.recovery, [])

    def test_expired_consent_after_hold_raises_stale_plan_without_switching(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        side_id, _ = self.save_side()
        plan = self.plan("switch", side_id)
        orig_hold = switch_antigravity.hold_provider_reads
        real_time = time.time
        expired = [False]

        def expire_during_hold(ctx, provider, busy_msg, stack):
            held = orig_hold(ctx, provider, busy_msg, stack)
            expired[0] = True
            return held

        def maybe_past():
            return real_time() + engine.timings.consent_ttl + 60.0 if expired[0] else real_time()

        with mock.patch.object(switch_antigravity, "hold_provider_reads", expire_during_hold), \
             mock.patch.object(time, "time", maybe_past):
            engine.action("switch", {"provider": "antigravity", "plan_id": plan["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertTrue(expired[0])
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(engine.snapshot()["report"]["error"]["code"], "stale_plan")
        self.assertEqual(identity_key(read_json(self.token)), "main@example.test")

    def test_api_key_planner_reports_unsupported_before_unknown_identity(self):
        engine = self.make()
        atomic_write(self.token, json_bytes({"auth_method": "api-key"}))
        engine.sense_active()
        side_id, _ = self.save_side()
        cap_codes = [b["code"] for b in self.plan("capture")["blockers"]]
        sw_codes = [b["code"] for b in self.plan("switch", side_id)["blockers"]]
        self.assertEqual(cap_codes[0], "unsupported")
        self.assertNotIn("identity", cap_codes)
        self.assertEqual(sw_codes[0], "unsupported")
        self.assertNotIn("identity", sw_codes)

    def test_recover_quarantines_incomplete_valid_json_and_aborts_on_concurrent_change(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        _, side = self.save_side()
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        tx.write(self.token, json_bytes(side))
        # Valid JSON, but API-key / incomplete (not switchable): Recover must quarantine it before restoring main.
        atomic_write(self.token, json_bytes({"auth_method": "api-key", "id_token_email": "api@example.test"}))
        engine.recovery = recover_transactions(engine.vault)
        report = self.act("recover")["report"]
        self.assertEqual(report["outcome"], "success")
        self.assertEqual(identity_key(read_json(self.token)), "main@example.test")
        quarantined = list((Path(self.paths.data_dir) / "vault").glob("quarantine-antigravity-recover-*"))
        self.assertTrue(quarantined)

        # Concurrent live change between backup and write during Recover raises StillNeeded and preserves it.
        tx2 = FileTransaction(engine.vault, engine.roots())
        tx2.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        tx2.write(self.token, json_bytes(side))
        engine.recovery = recover_transactions(engine.vault)
        third = antigravity_auth("concurrent@example.test", now=time.time())
        orig_save_live = switch_antigravity._save_or_quarantine_live

        def mutate_after_backup(*args, **kwargs):
            snap = orig_save_live(*args, **kwargs)
            atomic_write(self.token, json_bytes(third))
            return snap

        with mock.patch.object(switch_antigravity, "_save_or_quarantine_live", mutate_after_backup):
            report2 = self.act("recover")["report"]
        self.assertEqual(report2["outcome"], "failed")
        self.assertEqual(identity_key(read_json(self.token)), "concurrent@example.test")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)

    def test_repeated_settle_antigravity_on_unclosed_record_stays_safe(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        _, side = self.save_side()
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        tx.write(self.token, json_bytes(side))
        self.token.write_bytes(b"{corrupt")
        engine.recovery = recover_transactions(engine.vault)
        with mock.patch.object(engine.vault, "quarantine", side_effect=OSError("disk full")):
            self.assertEqual(self.act("recover")["report"]["outcome"], "failed")
            self.assertEqual(self.act("recover")["report"]["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        self.assertEqual(self.token.read_bytes(), b"{corrupt")
        self.assertEqual(self.act("recover")["report"]["outcome"], "success")
        self.assertEqual(identity_key(read_json(self.token)), "main@example.test")

    def test_usage_refresh_updates_account_plan_tier(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        main = self.saved("main@example.test")
        # Change user_tier in live token to Ultra and refresh: saved row plan should update to Ultra.
        doc = read_json(self.token)
        doc["user_tier"] = "Ultra"
        atomic_write(self.token, json_bytes(doc))
        engine.accounts.read(main["id"], active_identity=dict(engine.active_identity))
        self.assertEqual(engine.store.account(main["id"])["plan"], "Ultra")

    def test_read_only_copy_blocks_writes_and_never_calls_live_usage(self):
        engine = self.make(owner_lock=Unheld())
        self.assertTrue(engine.read_only)
        expired_id, expired_doc = self.save_side("expired@example.test", lifetime=-60)
        self.assertEqual(
            engine.accounts.read(expired_id, active_identity={"antigravity": "main@example.test"}, read_only=True),
            "skipped",
        )
        self.assertEqual(engine.vault.get(expired_id), expired_doc)
        self.assertTrue(any(b["code"] == "read_only" for b in self.plan("capture")["blockers"]))
        # Reading unsaved OR active saved Antigravity in read-only mode MUST NEVER pass live=True!
        seen_calls = []
        orig_usage = self.agy.usage

        def spy_usage(doc=None, *, live=False, read_only=False, persist=None, quarantine=None, account=None):
            seen_calls.append((live, read_only))
            return orig_usage(doc, live=live, read_only=read_only, persist=persist, quarantine=quarantine, account=account)

        with mock.patch.object(self.agy, "usage", spy_usage):
            # 1. Unsaved active live account:
            engine.accounts.read("unsaved-antigravity", active_identity={"antigravity": "main@example.test"}, read_only=True)
            # 2. Saved active account:
            main_id = engine.accounts.save("antigravity", read_json(self.token),
                                           self.agy.identity(read_json(self.token)), source="login")
            engine.accounts.read(main_id, active_identity={"antigravity": "main@example.test"}, read_only=True)
        self.assertEqual(seen_calls, [(False, True), (False, True)])

    def test_terminal_enrollment_lifecycle_live_sweep_cancel_remove_frozen_and_launching(self):
        engine = self.make()
        engine.tick()
        term_dir = self.paths.data_dir / "terminal"
        term_dir.mkdir(parents=True, exist_ok=True)
        exited_flag = [False]
        seen_prelaunch = []

        def fake_launch(exe, home, real_home, *, env=None, remove_env=None, run_id=None):
            marker_path = Path(home) / switch_antigravity.TERMINAL_MARKER
            self.assertTrue(marker_path.exists())
            marker_doc = read_json(marker_path)
            self.assertEqual(marker_doc.get("state"), "launching")
            self.assertIsNotNone(run_id)
            self.assertTrue(str(marker_doc.get("pidfile", "")).endswith(f"{run_id}.pid"))
            seen_prelaunch.append(marker_doc)
            return {"pid": None, "ctime": None, "pidfile": marker_doc["pidfile"], "opened": time.time()}

        def fake_exited(rec):
            self.assertIn("pidfile", rec)
            self.assertIn("opened", rec)
            return exited_flag[0]

        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", side_effect=fake_exited):
            # 1. Cancel while Terminal is open -> late sign-in -> live tick sweep quarantines, NEVER silently adopts.
            self.act("add")
            flow = engine.login["_flow"]
            home = flow.home
            self.assertEqual(len(seen_prelaunch), 1)
            self.act("cancel-login")
            self.assertTrue(home.exists())
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            late_doc = antigravity_auth("late-after-cancel@example.test", now=time.time())
            atomic_write(flow.adapter.token_path, json_bytes(late_doc))
            exited_flag[0] = True
            engine.tick()
            self.assertFalse(home.exists())
            self.assertIsNone(self.saved("late-after-cancel@example.test"))
            self.assertTrue(list((Path(self.paths.data_dir) / "vault").glob("quarantine-antigravity-leftover-*")))

            # 2. Save while Terminal stays open -> user removes account -> Terminal exits -> tick cleans without resurrecting.
            exited_flag[0] = False
            self.act("add")
            flow2 = engine.login["_flow"]
            home2 = flow2.home
            saved_doc = antigravity_auth("saved-then-removed@example.test", now=time.time())
            atomic_write(flow2.adapter.token_path, json_bytes(saved_doc))
            self.act("finish-login")
            self.assertTrue(home2.exists())
            row = self.saved("saved-then-removed@example.test")
            self.assertIsNotNone(row)
            engine.accounts.remove(row["id"])
            self.assertIsNone(self.saved("saved-then-removed@example.test"))
            exited_flag[0] = True
            engine.tick()
            self.assertFalse(home2.exists())
            self.assertIsNone(self.saved("saved-then-removed@example.test"))

            # 3. Pre-launch crash marker WITH pidfile survives past LAUNCH_GRACE while Terminal runs, swept on exit.
            exited_flag[0] = False
            work = Path(self.paths.data_dir) / "work"
            launch_pid_dir = work / "agy-login-launching-pid"
            launch_pid_dir.mkdir(parents=True, exist_ok=True)
            atomic_write(launch_pid_dir / switch_antigravity.TERMINAL_MARKER,
                         json_bytes({"state": "launching", "opened": time.time() - 120.0,
                                     "pidfile": str(term_dir / "deadbeef.pid")}))
            self.assertEqual(workfolders.sweep(engine), 0)
            self.assertTrue(launch_pid_dir.exists())
            exited_flag[0] = True
            self.assertEqual(workfolders.sweep(engine), 1)
            self.assertFalse(launch_pid_dir.exists())

        # 4. Frozen row matching agy-login-* falls through to quarantine (never loops FrozenAccountError).
        frozen_id, frozen_doc = self.save_side("frozen-agy@example.test")
        engine.store.update(frozen_id, owner="moved")
        work = Path(self.paths.data_dir) / "work"
        frozen_dir = work / "agy-login-frozen"
        atomic_write(frozen_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(frozen_doc))
        self.assertEqual(workfolders.sweep(engine), 1)
        self.assertFalse(frozen_dir.exists())

    def test_tick_sweep_does_not_block_on_held_account_lock(self):
        engine = self.make()
        side_id, side_doc = self.save_side("locked-agy@example.test")
        renewed = json.loads(json.dumps(side_doc))
        renewed["token"]["refresh_token"] = "renewed-in-login-dir"
        renewed["token"]["expiry"] = "2099-01-01T00:00:00Z"
        work = Path(self.paths.data_dir) / "work"
        login_dir = work / "agy-login-locked"
        atomic_write(login_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(renewed))
        old_time = time.time() - workfolders.LAUNCH_GRACE - 10.0
        os.utime(login_dir, (old_time, old_time))
        lock = engine.accounts.lock_for(side_id)
        held, release = threading.Event(), threading.Event()

        def hold_lock():
            with lock:
                held.set()
                release.wait(10.0)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(held.wait(5.0))
        try:
            t0 = time.monotonic()
            removed = workfolders.sweep_antigravity_logins(engine)
            elapsed = time.monotonic() - t0
            self.assertEqual(removed, 0)
            self.assertLess(elapsed, 0.5)
            self.assertTrue(login_dir.exists())
        finally:
            release.set()
            holder.join(5.0)
        self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(login_dir.exists())
        self.assertEqual(engine.vault.get(side_id)["token"]["refresh_token"], "renewed-in-login-dir")

    def test_isolated_read_only_probe_skips_when_live_identity_changes_mid_read(self):
        engine = self.make(owner_lock=Unheld())
        main_doc = read_json(self.token)
        main_id = engine.accounts.save("antigravity", main_doc, self.agy.identity(main_doc), source="login")
        other_doc = antigravity_auth("other-live@example.test", now=time.time())
        atomic_write(self.token, json_bytes(other_doc))
        # Simulate live switching right between active_identity() (main) and live_document() (other-live).
        stale_active = ActiveIdentity("ok", "main@example.test")
        with mock.patch.object(self.agy, "active_identity", return_value=stale_active), \
             mock.patch.object(self.agy, "usage") as spy_usage:
            res_saved = engine.accounts.read(main_id, active_identity={"antigravity": "main@example.test"},
                                             read_only=True)
            row = engine.accounts.sense_unsaved("antigravity", "main@example.test")
            if row is None:
                engine.accounts.unsaved["antigravity"] = {
                    "identity": "main@example.test", "label": "Main", "email": "main@example.test",
                    "plan": "Pro", "usage": None, "last_good_at": None, "checked": None, "error": None,
                    "expires_in": None, "last_outcome": None,
                }
            res_unsaved = engine.accounts.read("unsaved-antigravity",
                                               active_identity={"antigravity": "main@example.test"}, read_only=True)
        self.assertEqual(res_saved, "skipped")
        self.assertEqual(res_unsaved, "identity")
        spy_usage.assert_not_called()

    def test_muse_unsaved_known_label_does_not_re_read_live_document(self):
        engine = self.make()
        muse_stub = mock.Mock()
        muse_stub.active_identity.return_value = ActiveIdentity("ok", "muse-user@example.test")
        muse_stub.usage.return_value = Reading(usage=None, checked=NOW)
        engine.accounts.providers["muse"] = muse_stub
        engine.accounts.unsaved["muse"] = {
            "identity": "muse-user@example.test", "label": "Muse Main", "email": "muse-user@example.test",
            "plan": "Pro", "usage": None, "last_good_at": None, "checked": None, "error": None,
            "expires_in": None, "last_outcome": None,
        }
        engine.accounts.read("unsaved-muse", active_identity={"muse": "muse-user@example.test"})
        muse_stub.live_document.assert_not_called()
        muse_stub.usage.assert_called_once()

    def test_verify_rolls_back_when_keep_live_antigravity_returns_none(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        side_id, _ = self.save_side()
        third = antigravity_auth("late-third@example.test", now=time.time())

        def fake_keep(account_id, expected_identity):
            # Simulate live login swapping right between live_after and keep_live_antigravity.
            atomic_write(self.token, json_bytes(third))
            return None

        with mock.patch.object(engine.accounts, "keep_live_antigravity", side_effect=fake_keep):
            snap = self.act("switch", side_id)
        self.assertEqual(snap["report"]["outcome"], "failed")
        self.assertIsNotNone(self.saved("late-third@example.test"))
        self.assertEqual(identity_key(read_json(self.token)), "main@example.test")
        self.assertEqual(engine.recovery, [])

    def test_enrollment_prelaunch_terminal_dir_and_cancel_final_snapshot(self):
        engine = self.make()
        engine.tick()
        term_dir = self.paths.data_dir / "terminal"
        self.assertFalse(term_dir.exists())
        # 1. Pre-launch creates <data>/terminal (0700) before launch; real cli_enrollment_exited sweeps after grace.
        from accountdeck.platform import procs_mac

        def abort_launch(exe, home, real_home, *, env=None, remove_env=None, run_id=None):
            self.assertTrue(term_dir.is_dir())
            self.assertEqual(os.stat(term_dir).st_mode & 0o777, 0o700)
            return {"pid": None, "ctime": None, "pidfile": str(term_dir / f"{run_id}.pid"),
                    "opened": time.time() - procs_mac.TERMINAL_PID_WAIT - 10.0}

        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=abort_launch):
            self.act("add")
        flow = engine.login["_flow"]
        home = flow.home
        engine.login = None
        real_procs = object.__new__(procs_mac.MacProcessController)
        real_procs.paths = self.paths
        with mock.patch.object(self.procs, "cli_enrollment_exited", real_procs.cli_enrollment_exited):
            self.assertEqual(workfolders.sweep(engine), 1)
        self.assertFalse(home.exists())

        # 2. Cancel saves an existing token, then Terminal renews it right before exited() returns True:
        #    _cleanup_home(keep=True) MUST capture the renewed token (proving final _keep ran!).
        init_doc = antigravity_auth("last-moment-cancel@example.test", now=time.time())
        init_doc["token"]["refresh_token"] = "cancel-initial-rt"
        renewed_doc = json.loads(json.dumps(init_doc))
        renewed_doc["token"]["refresh_token"] = "cancel-renewed-before-exit-rt"
        renewed_doc["token"]["expiry"] = "2099-01-01T00:00:00Z"
        late_written = [False]

        def fake_launch2(exe, h, rh, *, env=None, remove_env=None, run_id=None):
            return {"pid": None, "ctime": None, "pidfile": str(term_dir / f"{run_id}.pid"), "opened": time.time()}

        def exited_after_renew(rec):
            if not late_written[0]:
                late_written[0] = True
                atomic_write(flow2.adapter.token_path, json_bytes(renewed_doc))
            return True

        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch2), \
             mock.patch.object(self.procs, "cli_enrollment_exited", side_effect=exited_after_renew):
            self.act("add")
            flow2 = engine.login["_flow"]
            home2 = flow2.home
            atomic_write(flow2.adapter.token_path, json_bytes(init_doc))
            self.act("cancel-login")
        self.assertFalse(home2.exists())
        saved_row = self.saved("last-moment-cancel@example.test")
        self.assertIsNotNone(saved_row)
        self.assertEqual(engine.vault.get(saved_row["id"])["token"]["refresh_token"], "cancel-renewed-before-exit-rt")

        # 3. Cancel when Terminal ALREADY exited while an unsafe symlink keeps home: marker latches exited=True
        #    AND report does NOT falsely tell the user to close the Antigravity terminal window.
        outside = self.paths.data_dir / "outside-cancel.json"
        atomic_write(outside, json_bytes(antigravity_auth("outside-cancel@example.test", now=time.time())))
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch2), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.act("add")
            flow3 = engine.login["_flow"]
            home3 = flow3.home
            flow3.adapter.token_path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(outside, flow3.adapter.token_path)
            snap3 = self.act("cancel-login")
        self.assertTrue(home3.exists())
        self.assertTrue(read_json(home3 / switch_antigravity.TERMINAL_MARKER).get("exited"))
        self.assertNotIn("Close the Antigravity terminal window", snap3["report"]["summary"])

    def test_workfolder_unsafe_read_deferred_exited_and_concurrent_remove_race(self):
        engine = self.make()
        work = Path(self.paths.data_dir) / "work"
        term_dir = self.paths.data_dir / "terminal"
        term_dir.mkdir(parents=True, exist_ok=True)
        # 1. Symlink token inside agy-login-* refuses read, leaves folder intact, and logs/notifies ONCE across ticks.
        outside = self.paths.data_dir / "outside-secret.json"
        atomic_write(outside, json_bytes(antigravity_auth("outside@example.test", now=time.time())))
        bad_dir = work / "agy-login-unsafe-symlink"
        tok = bad_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE
        tok.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(outside, tok)
        old_t = time.time() - workfolders.LAUNCH_GRACE - 10.0
        os.utime(bad_dir, (old_t, old_t))
        with mock.patch.object(workfolders.diagnostics, "log", wraps=workfolders.diagnostics.log) as log_spy:
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
        unsafe_logs = [c for c in log_spy.call_args_list if c.args and c.args[0] == "work.unsafe_token_skipped"]
        self.assertEqual(len(unsafe_logs), 1)
        self.assertTrue(bad_dir.exists())
        self.assertTrue(any(str(bad_dir) in n["message"] for n in engine.snapshot()["notices"]))

        # 2. Deferred exited persistence: Terminal exits while account lock is held -> marker records exited=True ->
        # even if cli_enrollment_exited later returns False (pidfile unlinked), next tick sweeps once lock releases.
        side_id, side_doc = self.save_side("deferred-exit@example.test")
        renewed = json.loads(json.dumps(side_doc))
        renewed["token"]["refresh_token"] = "deferred-exit-rt"
        renewed["token"]["expiry"] = "2099-01-01T00:00:00Z"
        def_dir = work / "agy-login-deferred-exit"
        atomic_write(def_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(renewed))
        atomic_write(def_dir / switch_antigravity.TERMINAL_MARKER,
                     json_bytes({"state": "open", "opened": time.time() - 120.0,
                                 "pidfile": str(term_dir / ("a" * 32 + ".pid"))}))
        exited_calls = [0]

        def one_shot_exited(rec):
            exited_calls[0] += 1
            return exited_calls[0] == 1  # Simulates pidfile being unlinked on first check!

        lock = engine.accounts.lock_for(side_id)
        held, release = threading.Event(), threading.Event()
        holder = threading.Thread(target=lambda: (lock.acquire(), held.set(), release.wait(10.0), lock.release()),
                                  daemon=True)
        holder.start()
        self.assertTrue(held.wait(5.0))
        try:
            with mock.patch.object(self.procs, "cli_enrollment_exited", side_effect=one_shot_exited):
                self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
                self.assertTrue(read_json(def_dir / switch_antigravity.TERMINAL_MARKER).get("exited"))
        finally:
            release.set()
            holder.join(5.0)
        with mock.patch.object(self.procs, "cli_enrollment_exited", side_effect=one_shot_exited):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(def_dir.exists())
        self.assertEqual(engine.vault.get(side_id)["token"]["refresh_token"], "deferred-exit-rt")

        # 3. Account removed between store.find() and lock acquisition (BOTH with and without outcome="saved"):
        #    _keep MUST NEVER recreate the removed account or an orphan vault blob!
        orig_lock_for = engine.accounts.lock_for
        for suffix, marker_doc in (
            ("saved", {"state": "open", "exited": True, "outcome": "saved",
                       "saved_identity": "removed-mid-saved@example.test"}),
            ("unmarked", {"state": "open", "exited": True}),
        ):
            email = f"removed-mid-{suffix}@example.test"
            rm_id, rm_doc = self.save_side(email)
            rm_dir = work / f"agy-login-removed-{suffix}"
            atomic_write(rm_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(rm_doc))
            atomic_write(rm_dir / switch_antigravity.TERMINAL_MARKER, json_bytes(marker_doc))
            removed_once = [False]

            def remove_before_lock(account_id, _rm_id=rm_id, _once=removed_once):
                if account_id == _rm_id and not _once[0]:
                    _once[0] = True
                    engine.accounts.remove(_rm_id)
                return orig_lock_for(account_id)

            with mock.patch.object(engine.accounts, "lock_for", side_effect=remove_before_lock):
                self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1, suffix)
            self.assertFalse(rm_dir.exists(), suffix)
            self.assertIsNone(engine.store.account(rm_id), suffix)
            self.assertIsNone(self.saved(email), suffix)
            self.assertFalse(engine.vault.path(rm_id).exists(), suffix)
        self.assertTrue(list((Path(self.paths.data_dir) / "vault").glob("quarantine-antigravity-leftover-*")))

    def test_enrollment_latch_marker_error_and_deferred_remove(self):
        engine = self.make()
        work = Path(self.paths.data_dir) / "work"
        term_dir = self.paths.data_dir / "terminal"
        term_dir.mkdir(parents=True, exist_ok=True)

        def fake_launch(exe, h, rh, *, env=None, remove_env=None, run_id=None):
            return {"pid": None, "ctime": None, "pidfile": str(term_dir / f"{run_id}.pid"), "opened": time.time()}

        # 1. One-shot exit check: close() sees False, _login_op's flow.exited() sees True (then False forever):
        #    exited() latches True AND persists exited=True to marker, and summary omits terminal-close prompt.
        calls = [0]

        def second_call_only(rec):
            calls[0] += 1
            return calls[0] == 2

        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", side_effect=second_call_only):
            self.act("add")
            flow = engine.login["_flow"]
            home = flow.home
            snap = self.act("cancel-login")
        self.assertTrue(flow.exited())
        self.assertTrue(read_json(home / switch_antigravity.TERMINAL_MARKER).get("exited"))
        self.assertNotIn("Close the Antigravity terminal window", snap["report"]["summary"])

        # 2. Failed outcome marker write on cancel-login MUST NOT deadlock Cancel or other providers: clears
        #    engine.login, posts a warning notice naming the folder, defers outcome="cancelled" durably in SQLite
        #    so sweep NEVER adopts a token written later while disk stays full (even across crash/restart!),
        #    tick sweeps perform zero F_FULLFSYNC marker retries, and startup sweep flushes once disk recovers!
        orig_atomic = switch_antigravity.atomic_write
        fail_marker = [True]
        wf_marker_writes = [0]

        def flaky_marker(path, data, *args, **kwargs):
            if Path(path).name == switch_antigravity.TERMINAL_MARKER:
                if fail_marker[0]:
                    raise OSError("disk full")
            return orig_atomic(path, data, *args, **kwargs)

        def spy_wf_atomic(path, data, *args, **kwargs):
            if Path(path).name == switch_antigravity.TERMINAL_MARKER:
                wf_marker_writes[0] += 1
                if fail_marker[0]:
                    raise OSError("disk full")
            return orig_atomic(path, data, *args, **kwargs)

        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False), \
             mock.patch.object(switch_antigravity, "atomic_write", side_effect=flaky_marker), \
             mock.patch.object(workfolders, "atomic_write", side_effect=spy_wf_atomic):
            fail_marker[0] = False
            self.act("add")
            flow2 = engine.login["_flow"]
            home2 = flow2.home
            fail_marker[0] = True
            cancel_snap = self.act("cancel-login")
            self.assertEqual(cancel_snap["report"]["outcome"], "success")
            self.assertIsNone(engine.login)
            self.assertIsNone(read_json(home2 / switch_antigravity.TERMINAL_MARKER).get("outcome"))
            self.assertTrue(any(str(home2) in n["message"] for n in engine.snapshot()["notices"]))
            # Tick sweep while disk stays full must NOT call workfolders.atomic_write (no F_FULLFSYNC stall!).
            wf_marker_writes[0] = 0
            workfolders.sweep_antigravity_logins(engine)
            self.assertEqual(wf_marker_writes[0], 0)
            # Clear RAM pending cache to simulate a crash/restart while disk is STILL full!
            with workfolders._PENDING_LOCK:
                workfolders._PENDING_MARKERS.clear()
            late_doc = antigravity_auth("late-cancelled@example.test", now=NOW)
            orig_atomic(home2 / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(late_doc))
            with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
                self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
            self.assertIsNone(self.saved("late-cancelled@example.test"))
            self.assertFalse(home2.exists())

            # Startup sweep (nonblocking=False) DOES flush a durable pending marker once disk is writable again.
            fail_marker[0] = False
            self.act("add")
            flow2b = engine.login["_flow"]
            home2b = flow2b.home
            fail_marker[0] = True
            self.act("cancel-login")
            with workfolders._PENDING_LOCK:
                workfolders._PENDING_MARKERS.clear()
            fail_marker[0] = False
            workfolders.sweep(engine)
            self.assertEqual(read_json(home2b / switch_antigravity.TERMINAL_MARKER).get("outcome"), "cancelled")
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)

        # 3. Deferred Remove resurrection (both busy-lock retry AND open-Terminal Remove) never recreates account.
        busy_id, busy_doc = self.save_side("busy-remove@example.test")
        busy_dir = work / "agy-login-busy-remove"
        atomic_write(busy_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(busy_doc))
        atomic_write(busy_dir / switch_antigravity.TERMINAL_MARKER, json_bytes({"state": "open", "exited": True}))
        lock = engine.accounts.lock_for(busy_id)
        held, release = threading.Event(), threading.Event()
        t = threading.Thread(target=lambda: (lock.acquire(), held.set(), release.wait(10.0), lock.release()), daemon=True)
        t.start()
        self.assertTrue(held.wait(5.0))
        try:
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            self.assertEqual(read_json(busy_dir / switch_antigravity.TERMINAL_MARKER).get("seen_account"), busy_id)
        finally:
            release.set()
            t.join(5.0)
        engine.accounts.remove(busy_id)
        self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNone(self.saved("busy-remove@example.test"))

        open_id, open_doc = self.save_side("open-term-remove@example.test")
        open_dir = work / "agy-login-open-term-remove"
        atomic_write(open_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(open_doc))
        atomic_write(open_dir / switch_antigravity.TERMINAL_MARKER,
                     json_bytes({"state": "open", "opened": time.time(), "pidfile": str(term_dir / ("b" * 32 + ".pid"))}))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            engine.accounts.remove(open_id)
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNone(self.saved("open-term-remove@example.test"))

        # 4. Oversized (>1 MiB) leftover login token is skipped & logged only ONCE across repeated ticks.
        big_dir = work / "agy-login-oversized"
        atomic_write(big_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, b"x" * (MAX_TOKEN_BYTES + 128))
        atomic_write(big_dir / switch_antigravity.TERMINAL_MARKER, json_bytes({"state": "open", "exited": True}))
        with mock.patch.object(workfolders.diagnostics, "log", wraps=workfolders.diagnostics.log) as big_spy:
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
        self.assertEqual(sum(1 for c in big_spy.call_args_list if c.args and c.args[0] == "work.unsafe_token_skipped"), 1)

    def test_r7_remove_durability_enrollment_and_probe_notice(self):
        engine = self.make()
        work = Path(self.paths.data_dir) / "work"
        vault_dir = Path(self.paths.data_dir) / "vault"
        term_dir = self.paths.data_dir / "terminal"
        term_dir.mkdir(parents=True, exist_ok=True)

        def fake_launch(exe, h, rh, *, env=None, remove_env=None, run_id=None):
            return {"pid": None, "ctime": None, "pidfile": str(term_dir / f"{run_id}.pid"), "opened": time.time()}

        # 1. Remove durability: failure recording removal in SQLite MUST NOT delete vault credentials or DB row!
        keep_id, _ = self.save_side("keep-on-err@example.test")
        with mock.patch.object(workfolders, "record_removed", side_effect=OSError("sqlite failed")):
            with self.assertRaises(OSError):
                engine.accounts.remove(keep_id)
        self.assertIsNotNone(engine.store.account(keep_id))
        self.assertTrue(engine.vault.path(keep_id).exists())

        # 2. Token written AFTER Remove (no token present during Remove, and marker still open without
        #    cancel-login): sweep MUST NOT resurrect account thanks to durable SQLite record_removed!
        after_id, after_doc = self.save_side("written-after-rm@example.test")
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_late = engine.login["_flow"]
            home_late = flow_late.home
            engine.accounts.remove(after_id)
            engine.login = None  # leave marker open (no outcome="cancelled") as on crash/restart
            atomic_write(home_late / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(after_doc))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNone(self.saved("written-after-rm@example.test"))

        # 3. Open Enrollment.close() (Cancel OR quit) after Remove MUST NOT resurrect the removed account!
        for via_quit in (False, True):
            email = f"open-close-{'quit' if via_quit else 'cancel'}@example.test"
            rm_id, rm_doc = self.save_side(email)
            with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
                 mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
                self.act("add")
                flow = engine.login["_flow"]
                atomic_write(flow.adapter.token_path, json_bytes(rm_doc))
                engine.accounts.remove(rm_id)
                if via_quit:
                    flow.close(cancelled=False)
                    engine.login = None
                else:
                    self.act("cancel-login")
            self.assertIsNone(self.saved(email), str(via_quit))

        # 4. Save Sign-In -> Terminal still open -> Remove X -> Terminal exits: folder is deleted with NO
        #    unpruned quarantine copy kept in the vault (Opus #2)!
        q_before = set(vault_dir.glob("quarantine-*"))
        fresh_doc = antigravity_auth("saved-then-removed@example.test", now=NOW)
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_s = engine.login["_flow"]
            atomic_write(flow_s.adapter.token_path, json_bytes(fresh_doc))
            self.act("finish-login")
            saved_row = self.saved("saved-then-removed@example.test")
            self.assertIsNotNone(saved_row)
            engine.accounts.remove(saved_row["id"])
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNone(self.saved("saved-then-removed@example.test"))
        self.assertEqual(set(vault_dir.glob("quarantine-*")) - q_before, set())

        # 5. Brand-new Add Account started AFTER removing an account CAN re-add that account via sweep!
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_new = engine.login["_flow"]
            home_new = flow_new.home
            atomic_write(home_new / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(fresh_doc))
            engine.login = None  # simulate crash/restart leaving unclosed enrollment folder
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNotNone(self.saved("saved-then-removed@example.test"))

        # 6. Post-launch marker write failure in Enrollment.__init__ keeps flow tracked (never orphans Terminal)
        #    and uses in-progress wording (NOT "close the Antigravity terminal window")!
        orig_atomic = switch_antigravity.atomic_write
        writes = [0]

        def fail_second_marker(path, data, *args, **kwargs):
            if Path(path).name == switch_antigravity.TERMINAL_MARKER:
                writes[0] += 1
                if writes[0] == 2:
                    raise OSError("post-launch disk full")
            return orig_atomic(path, data, *args, **kwargs)

        n_pre_add = len(engine.snapshot()["notices"])
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True), \
             mock.patch.object(switch_antigravity, "atomic_write", side_effect=fail_second_marker):
            add_snap = self.act("add")
        self.assertEqual(add_snap["report"]["outcome"], "success")
        self.assertIsNotNone(engine.login)
        self.assertEqual(engine.login["provider"], "antigravity")
        add_notices = engine.snapshot()["notices"][n_pre_add:]
        self.assertTrue(any("Free disk space before finishing sign-in." in n["message"] for n in add_notices))
        self.assertFalse(any("close the Antigravity terminal window" in n["message"] for n in add_notices))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.act("cancel-login")

        # 7. seen_account folder swept after direct store removal (without record_removed) NEVER resurrects,
        #    and tick sweep is non-blocking when ENROLL_LOCK is held!
        seen_id, seen_doc = self.save_side("seen-direct-del@example.test")
        seen_dir = work / "agy-login-seen-direct"
        atomic_write(seen_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(seen_doc))
        atomic_write(seen_dir / switch_antigravity.TERMINAL_MARKER,
                     json_bytes({"state": "open", "exited": True, "seen_account": seen_id}))
        engine.store.remove(seen_id)
        self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNone(self.saved("seen-direct-del@example.test"))

        held, release, done = threading.Event(), threading.Event(), threading.Event()
        holder = threading.Thread(
            target=lambda: (workfolders.ENROLL_LOCK.acquire(), held.set(), release.wait(30.0), workfolders.ENROLL_LOCK.release()),
            daemon=True,
        )
        holder.start()
        self.assertTrue(held.wait(5.0))
        got = []

        def run_sweep():
            got.append(workfolders.sweep_antigravity_logins(engine))
            done.set()

        sweeper = threading.Thread(target=run_sweep, daemon=True)
        try:
            sweeper.start()
            completed = done.wait(5.0)
        finally:
            release.set()
            holder.join(5.0)
            sweeper.join(5.0)
        self.assertTrue(completed, "sweep_antigravity_logins must not block on ENROLL_LOCK")
        self.assertEqual(got, [0])

        # 8. Oversized file in agy-probe-* folder uses usage-check notice (NOT terminal-close wording)!
        probe_dir = work / "agy-probe-oversized"
        atomic_write(probe_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, b"x" * (MAX_TOKEN_BYTES + 128))
        notices_before = len(engine.snapshot()["notices"])
        workfolders.sweep(engine)
        new_notices = engine.snapshot()["notices"][notices_before:]
        self.assertTrue(any("usage-check folder" in n["message"] for n in new_notices))
        self.assertFalse(any("Close the Antigravity terminal window" in n["message"] for n in new_notices))

    def test_r8_enrollment_durability_eviction_locks_and_notices(self):
        engine = self.make()
        work = Path(self.paths.data_dir) / "work"
        vault_dir = Path(self.paths.data_dir) / "vault"
        term_dir = self.paths.data_dir / "terminal"
        term_dir.mkdir(parents=True, exist_ok=True)

        def fake_launch(exe, h, rh, *, env=None, remove_env=None, run_id=None):
            return {"pid": None, "ctime": None, "pidfile": str(term_dir / f"{run_id}.pid"), "opened": time.time()}

        # 1. >200 distinct removals bump antigravity_removed_floor AND store ONLY hashed identities in SQLite:
        #    an older enrollment never resurrects an evicted identity, while a newer Add CAN re-add it!
        evict_id, evict_doc = self.save_side("evict-target@example.test")
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            old_home = engine.login["_flow"].home
            engine.login = None  # leave old enrollment folder open as on crash
        engine.accounts.remove(evict_id)
        for idx in range(205):
            workfolders.record_removed(engine.store, f"churn-{idx}@example.test")
        raw_removed = engine.store.setting("antigravity_removed", {})
        self.assertLessEqual(len(raw_removed), 200)
        self.assertFalse(any("@example.test" in k for k in raw_removed))
        self.assertGreater(int(engine.store.setting("antigravity_removed_floor", 0) or 0), 0)
        atomic_write(old_home / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(evict_doc))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNone(self.saved("evict-target@example.test"))

        # Brand-new enrollment started AFTER eviction CAN adopt evict-target@example.test cleanly.
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            new_home = engine.login["_flow"].home
            engine.login = None
        atomic_write(new_home / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(evict_doc))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNotNone(self.saved("evict-target@example.test"))

        # 2. finish-login (Enrollment.save) with failing TERMINAL_MARKER write succeeds, stores hashed
        #    saved_identity_hash durably in SQLite (no plaintext email), and Save -> Remove -> simulated restart
        #    drops the folder with NO resurrection and NO quarantine!
        orig_atomic = switch_antigravity.atomic_write
        fail_save_marker = [False]

        def fail_on_save_marker(path, data, *args, **kwargs):
            if fail_save_marker[0] and Path(path).name == switch_antigravity.TERMINAL_MARKER:
                raise OSError("save marker disk full")
            return orig_atomic(path, data, *args, **kwargs)

        save_doc = antigravity_auth("save-marker-fail@example.test", now=NOW)
        q_pre_save = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False), \
             mock.patch.object(switch_antigravity, "atomic_write", side_effect=fail_on_save_marker):
            self.act("add")
            flow_sv = engine.login["_flow"]
            home_sv = flow_sv.home
            orig_atomic(flow_sv.adapter.token_path, json_bytes(save_doc))
            fail_save_marker[0] = True
            fin_snap = self.act("finish-login")
        self.assertEqual(fin_snap["report"]["outcome"], "success")
        self.assertIsNone(engine.login)
        pending_db = engine.store.setting("antigravity_pending_markers", {})
        self.assertIn(home_sv.name, pending_db)
        self.assertNotIn("save-marker-fail@example.test", json.dumps(pending_db))
        saved_row = self.saved("save-marker-fail@example.test")
        self.assertIsNotNone(saved_row)
        engine.accounts.remove(saved_row["id"])
        with workfolders._PENDING_LOCK:
            workfolders._PENDING_MARKERS.clear()  # simulate restart
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNone(self.saved("save-marker-fail@example.test"))
        self.assertEqual(set(vault_dir.glob("quarantine-*")) - q_pre_save, set())
        self.assertNotIn(home_sv.name, engine.store.setting("antigravity_pending_markers", {}))

        # 3. Enrollment._write_marker merges on-disk fields (e.g., seen_account written by sweep) instead of dropping!
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_m = engine.login["_flow"]
            marker_path = flow_m.home / switch_antigravity.TERMINAL_MARKER
            cur_m = read_json(marker_path)
            cur_m["seen_account"] = "agy-seen-merge"
            atomic_write(marker_path, json_bytes(cur_m))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertTrue(flow_m.exited())
            self.assertEqual(read_json(marker_path).get("seen_account"), "agy-seen-merge")
            self.assertTrue(read_json(marker_path).get("exited"))
            self.act("cancel-login")

        # 4. Inner non-blocking ENROLL_LOCK in BOTH _update_marker (busy account lock) AND _mark_exited
        #    (unsafe token returns handled=False) returns immediately without blocking!
        busy_id, busy_doc = self.save_side("inner-lock-busy@example.test")
        busy_dir = work / "agy-login-inner-busy"
        atomic_write(busy_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(busy_doc))
        atomic_write(busy_dir / switch_antigravity.TERMINAL_MARKER,
                     json_bytes({"state": "open", "exited": True,
                                 "remove_seq": workfolders.current_remove_seq(engine.store)}))
        acct_lock = engine.accounts.lock_for(busy_id)
        acct_held, acct_release = threading.Event(), threading.Event()
        acct_t = threading.Thread(
            target=lambda: (acct_lock.acquire(), acct_held.set(), acct_release.wait(5.0), acct_lock.release()),
            daemon=True,
        )
        acct_t.start()
        self.assertTrue(acct_held.wait(5.0))
        orig_keep = workfolders._keep
        inner_held, inner_release, sweep_done = threading.Event(), threading.Event(), threading.Event()
        holder_t = [None]

        def hold_lock_in_keep(*args, **kwargs):
            if holder_t[0] is None:
                def _hold():
                    workfolders.ENROLL_LOCK.acquire()
                    inner_held.set()
                    inner_release.wait(15.0)
                    workfolders.ENROLL_LOCK.release()
                holder_t[0] = threading.Thread(target=_hold, daemon=True)
                holder_t[0].start()
                self.assertTrue(inner_held.wait(5.0))
            return orig_keep(*args, **kwargs)

        try:
            with mock.patch.object(workfolders, "_keep", side_effect=hold_lock_in_keep):
                sw_t = threading.Thread(
                    target=lambda: (workfolders.sweep_antigravity_logins(engine), sweep_done.set()),
                    daemon=True,
                )
                sw_t.start()
                self.assertTrue(sweep_done.wait(5.0), "_update_marker must not block on ENROLL_LOCK")
        finally:
            inner_release.set()
            acct_release.set()
            if holder_t[0] is not None:
                holder_t[0].join(5.0)
            acct_t.join(5.0)
            sw_t.join(5.0)
        self.assertIsNone(read_json(busy_dir / switch_antigravity.TERMINAL_MARKER).get("seen_account"))
        shutil.rmtree(busy_dir, ignore_errors=True)

        unsafe_dir = work / "agy-login-inner-unsafe"
        atomic_write(unsafe_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, b"x" * (MAX_TOKEN_BYTES + 64))
        atomic_write(unsafe_dir / switch_antigravity.TERMINAL_MARKER, json_bytes({"state": "open"}))
        orig_read_bytes = workfolders._read_login_bytes
        u_held, u_release, u_done = threading.Event(), threading.Event(), threading.Event()
        u_holder = [None]

        def hold_lock_in_read(*args, **kwargs):
            if u_holder[0] is None:
                def _hold():
                    workfolders.ENROLL_LOCK.acquire()
                    u_held.set()
                    u_release.wait(15.0)
                    workfolders.ENROLL_LOCK.release()
                u_holder[0] = threading.Thread(target=_hold, daemon=True)
                u_holder[0].start()
                self.assertTrue(u_held.wait(5.0))
            return orig_read_bytes(*args, **kwargs)

        try:
            with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True), \
                 mock.patch.object(workfolders, "_read_login_bytes", side_effect=hold_lock_in_read):
                u_sw = threading.Thread(
                    target=lambda: (workfolders.sweep_antigravity_logins(engine), u_done.set()),
                    daemon=True,
                )
                u_sw.start()
                self.assertTrue(u_done.wait(5.0), "_mark_exited must not block on ENROLL_LOCK")
        finally:
            u_release.set()
            if u_holder[0] is not None:
                u_holder[0].join(5.0)
            u_sw.join(5.0)
        self.assertIsNone(read_json(unsafe_dir / switch_antigravity.TERMINAL_MARKER).get("exited"))
        shutil.rmtree(unsafe_dir, ignore_errors=True)

        # 5. Cancel after Remove posts a warning notice when quarantining a finished sign-in, updates cancel plan
        #    wording, and later tick sweep after Terminal exit creates NO duplicate quarantine (quarantined_hash)!
        self.assertIn("unless that account was removed", " ".join(switch_antigravity.WILL["cancel-login"]))
        rem_id, rem_doc = self.save_side("cancel-removed-quar@example.test")
        q_pre_rem = set(vault_dir.glob("quarantine-*"))
        n_pre_rem = len(engine.snapshot()["notices"])
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_r = engine.login["_flow"]
            home_r = flow_r.home
            atomic_write(flow_r.adapter.token_path, json_bytes(rem_doc))
            engine.accounts.remove(rem_id)
            self.act("cancel-login")
        q_after_cancel = set(vault_dir.glob("quarantine-*")) - q_pre_rem
        self.assertEqual(len(q_after_cancel), 1)
        self.assertTrue(any("removed account" in n["message"] for n in engine.snapshot()["notices"][n_pre_rem:]))
        # Terminal exits later (even after clearing RAM pending cache): sweep drops folder with NO 2nd quarantine!
        with workfolders._PENDING_LOCK:
            workfolders._PENDING_MARKERS.clear()
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home_r.exists())
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre_rem), 1)

    def test_r9_enrollment_and_workfolder_guards(self):
        from accountdeck import switch_antigravity, workfolders
        from accountdeck.core import digest

        engine = self.make()
        engine.tick()
        work = Path(self.paths.data_dir) / "work"
        vault_dir = Path(self.paths.data_dir) / "vault"

        def fake_launch(exe, home, real_home, *, env=None, remove_env=None, run_id=None):
            return {"pid": 99001, "started": 1700000000.0, "pidfile": str(home / "term.pid")}

        # 1. Failed accounts.save at Quit (close(cancelled=False) while Terminal still open) must NOT set
        #    quarantined_hash, so the next sweep retries accounts.save and keeps the completed sign-in!
        quit_doc = antigravity_auth("quit-retry@example.test", now=NOW)
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_q = engine.login["_flow"]
            home_q = flow_q.home
            atomic_write(flow_q.adapter.token_path, json_bytes(quit_doc))
            with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("transient sqlite busy")):
                self.assertFalse(flow_q.close(cancelled=False))
            engine.login = None
        self.assertIsNone(self.saved("quit-retry@example.test"))
        self.assertIsNone(read_json(home_q / switch_antigravity.TERMINAL_MARKER).get("quarantined_hash"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home_q.exists())
        self.assertIsNotNone(self.saved("quit-retry@example.test"))

        # 2. Cancelled incomplete sign-in (and re-added removed account) must NOT be quarantined twice on sweep!
        partial_bytes = json_bytes({"email": "partial@example.test", "token": {"access_token": "tok-only"}})
        q_pre_inc = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_i = engine.login["_flow"]
            home_i = flow_i.home
            atomic_write(flow_i.adapter.token_path, partial_bytes)
            self.act("cancel-login")
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre_inc), 1)
        with workfolders._PENDING_LOCK:
            workfolders._PENDING_MARKERS.clear()
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home_i.exists())
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre_inc), 1)

        # 3. Both marker file AND SQLite set_settings failing on Cancel: next tick retries SQLite durability
        #    (with zero marker-file atomic_write calls), and a simulated restart still honors outcome="cancelled"!
        full_doc = antigravity_auth("double-diskfull@example.test", now=NOW)
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_d = engine.login["_flow"]
            home_d = flow_d.home
            with mock.patch.object(switch_antigravity, "atomic_write", side_effect=OSError(28, "No space left")), \
                 mock.patch.object(engine.store, "set_settings", side_effect=OSError(28, "No space left")):
                self.act("cancel-login")
        self.assertEqual(engine.store.setting("antigravity_pending_markers", {}), {})
        # Disk space returns -> tick retries SQLite commit with zero marker-file writes
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False), \
             mock.patch.object(workfolders, "atomic_write", side_effect=AssertionError("no F_FULLFSYNC on tick")):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
        self.assertEqual(
            (engine.store.setting("antigravity_pending_markers", {}) or {}).get(home_d.name, {}).get("outcome"),
            "cancelled",
        )
        # Simulated restart (clear RAM caches) + late sign-in + Terminal exit -> quarantined, NOT added!
        with workfolders._PENDING_LOCK:
            workfolders._PENDING_MARKERS.clear()
            workfolders._SQLITE_PENDING.clear()
        atomic_write(flow_d.adapter.token_path, json_bytes(full_doc))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep(engine), 1)
        self.assertIsNone(self.saved("double-diskfull@example.test"))

        # 4. sweep_antigravity_logins snapshots pending_db BEFORE acquiring ENROLL_LOCK (never calls store.setting
        #    while ENROLL_LOCK is held)!
        snap_dir = work / "agy-login-snap-lock"
        atomic_write(snap_dir / switch_antigravity.TERMINAL_MARKER, json_bytes({"state": "open", "exited": False}))
        orig_setting = engine.store.setting
        setting_under_lock = []

        def check_setting_lock(key, default=None):
            if key == "antigravity_pending_markers" and workfolders.ENROLL_LOCK.locked():
                setting_under_lock.append(key)
            return orig_setting(key, default)

        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False), \
             mock.patch.object(engine.store, "setting", side_effect=check_setting_lock):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
        self.assertEqual(setting_under_lock, [])
        shutil.rmtree(snap_dir, ignore_errors=True)

        # 5. Startup sweep() refuses to flush a pending marker through a symlinked agy-login-* work folder!
        outside = Path(self.paths.data_dir) / "outside-target"
        outside.mkdir(parents=True, exist_ok=True)
        sym_dir = work / "agy-login-symlink-trap"
        sym_dir.symlink_to(outside)
        workfolders.defer_marker(sym_dir, {"outcome": "cancelled"}, store=engine.store)
        try:
            with mock.patch.object(workfolders, "_flush_pending_marker",
                                   wraps=workfolders._flush_pending_marker) as spy_flush:
                self.assertEqual(workfolders.sweep(engine), 0)
                self.assertEqual(spy_flush.call_count, 0)
            workfolders._flush_pending_marker(sym_dir, store=engine.store, nonblocking=False)
            self.assertFalse((outside / switch_antigravity.TERMINAL_MARKER).exists())
        finally:
            sym_dir.unlink(missing_ok=True)
            workfolders.clear_pending_marker(sym_dir, store=engine.store)
            shutil.rmtree(outside, ignore_errors=True)

        # 6. record_removed normalizes legacy plaintext email keys in antigravity_removed to SHA-256 hashes!
        legacy_email = "legacy-plain@example.test"
        engine.store.set_settings({"antigravity_removed": {legacy_email: 7}, "antigravity_remove_seq": 7})
        workfolders.record_removed(engine.store, "new-removed@example.test")
        stored_rm = engine.store.setting("antigravity_removed", {})
        self.assertNotIn(legacy_email, stored_rm)
        self.assertEqual(stored_rm.get(digest(legacy_email.encode("utf-8"))), 7)
        self.assertTrue(workfolders.was_removed(engine.store, legacy_email, since_seq=0))

        # 7. Post-launch marker failure (in_progress=True) does NOT suppress the Cancel/Quit folder cleanup warning!
        orig_sw_atomic = switch_antigravity.atomic_write
        fail_writes = [0]

        def fail_after_prelaunch(path, data, *args, **kwargs):
            if Path(path).name == switch_antigravity.TERMINAL_MARKER:
                fail_writes[0] += 1
                if fail_writes[0] >= 2:
                    raise OSError(28, "No space left")
            return orig_sw_atomic(path, data, *args, **kwargs)

        n_pre_w = len(engine.snapshot()["notices"])
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False), \
             mock.patch.object(switch_antigravity, "atomic_write", side_effect=fail_after_prelaunch):
            self.act("add")
            home_w = engine.login["_flow"].home
            self.act("cancel-login")
        w_notices = [n["message"] for n in engine.snapshot()["notices"][n_pre_w:]]
        self.assertTrue(any("Free disk space before finishing sign-in." in m for m in w_notices))
        self.assertTrue(any("close the Antigravity terminal window and delete that folder" in m for m in w_notices))
        workfolders.clear_pending_marker(home_w, store=engine.store)
        shutil.rmtree(home_w, ignore_errors=True)

    def test_r10_enrollment_and_workfolder_guards(self):
        from accountdeck import switch_antigravity, workfolders

        engine = self.make()
        engine.tick()
        work = Path(self.paths.data_dir) / "work"
        vault_dir = Path(self.paths.data_dir) / "vault"

        def fake_launch(exe, home, real_home, *, env=None, remove_env=None, run_id=None):
            return {"pid": 99002, "started": 1700000000.0, "pidfile": str(home / "term.pid")}

        # 1. Failed accounts.save at Quit when Terminal ALREADY exited -> close(cancelled=False) keeps the folder
        #    on disk (returns False) so the next sweep retries accounts.save and recovers the account!
        quit_exited = antigravity_auth("quit-exited@example.test", now=NOW)
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.act("add")
            flow_e = engine.login["_flow"]
            home_e = flow_e.home
            atomic_write(flow_e.adapter.token_path, json_bytes(quit_exited))
            with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("transient sqlite busy")):
                self.assertFalse(flow_e.close(cancelled=False))
            engine.login = None
        self.assertTrue(home_e.exists())
        self.assertIsNone(self.saved("quit-exited@example.test"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep(engine), 1)
        self.assertFalse(home_e.exists())
        self.assertIsNotNone(self.saved("quit-exited@example.test"))

        # 2. Enrollment._write_marker refuses to write through a symlinked work folder!
        outside = Path(self.paths.data_dir) / "outside-marker-target"
        outside.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_s = engine.login["_flow"]
            home_s = flow_s.home
            shutil.rmtree(home_s)
            home_s.symlink_to(outside)
            try:
                self.assertTrue(flow_s._write_marker(exited=True, best_effort=True))
                self.assertFalse((outside / switch_antigravity.TERMINAL_MARKER).exists())
            finally:
                home_s.unlink(missing_ok=True)
                engine.login = None
                shutil.rmtree(outside, ignore_errors=True)

        # 3. Re-added removed account with matching quarantined_hash does NOT overwrite the re-added row or
        #    quarantine a second time on sweep!
        readd_v1 = antigravity_auth("readd@example.test", now=NOW)
        readd_v2 = antigravity_auth("readd@example.test", now=NOW + 300)
        rid1 = engine.accounts.save("antigravity", readd_v1, self.agy.identity(readd_v1), source="login")
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_r = engine.login["_flow"]
            home_r = flow_r.home
            engine.action("remove", {"id": rid1})
            atomic_write(flow_r.adapter.token_path, json_bytes(readd_v1))
            self.assertFalse(flow_r.close(cancelled=False))
            engine.login = None
        rid2 = engine.accounts.save("antigravity", readd_v2, self.agy.identity(readd_v2), source="login")
        q_pre_r = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home_r.exists())
        self.assertEqual(set(vault_dir.glob("quarantine-*")) - q_pre_r, set())
        self.assertEqual(engine.vault.get(rid2), readd_v2)

        # 4. retry_pending_sqlite racing clear_pending_marker does NOT revive a cleared SQLite entry!
        race_dir = work / "agy-login-race-clear"
        race_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(engine.store, "set_settings", side_effect=OSError(28, "No space left")):
            workfolders.defer_marker(race_dir, {"outcome": "cancelled"}, store=engine.store)
        real_lock = engine.store.lock
        cleared_once = [False]

        class RaceLock:
            def __enter__(self_l):
                if not cleared_once[0]:
                    cleared_once[0] = True
                    engine.store.lock = real_lock
                    workfolders.clear_pending_marker(race_dir, store=engine.store)
                return real_lock.__enter__()

            def __exit__(self_l, *exc):
                return real_lock.__exit__(*exc)

        engine.store.lock = RaceLock()
        try:
            workfolders.retry_pending_sqlite(engine.store)
        finally:
            engine.store.lock = real_lock
            shutil.rmtree(race_dir, ignore_errors=True)
        self.assertTrue(cleared_once[0])
        self.assertNotIn(race_dir.name, engine.store.setting("antigravity_pending_markers", {}) or {})

        # 5. sweep_antigravity_logins makes zero store.setting("antigravity_pending_markers") calls when no
        #    agy-login-* folders exist OR when ENROLL_LOCK is already held!
        setting_calls = []
        orig_setting = engine.store.setting

        def track_setting(key, default=None):
            if key == "antigravity_pending_markers":
                setting_calls.append(key)
            return orig_setting(key, default)

        with mock.patch.object(engine.store, "setting", side_effect=track_setting):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            held_dir = work / "agy-login-lock-held"
            held_dir.mkdir(parents=True, exist_ok=True)
            try:
                with workfolders.ENROLL_LOCK:
                    self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            finally:
                shutil.rmtree(held_dir, ignore_errors=True)
        self.assertEqual(setting_calls, [])

        # 6. Engine.tick retries pending SQLite markers even while runner.busy is True, AND Engine.stop retries
        #    pending SQLite markers before closing the store!
        busy_dir = work / "agy-login-busy-retry"
        busy_dir.mkdir(parents=True, exist_ok=True)
        stop_dir = work / "agy-login-stop-retry"
        stop_dir.mkdir(parents=True, exist_ok=True)
        try:
            with mock.patch.object(engine.store, "set_settings", side_effect=OSError(28, "No space left")):
                workfolders.defer_marker(busy_dir, {"outcome": "cancelled"}, store=engine.store)
            with mock.patch.object(type(engine.runner), "busy", new_callable=mock.PropertyMock, return_value=True):
                engine.tick()
            self.assertEqual(
                (engine.store.setting("antigravity_pending_markers", {}) or {}).get(busy_dir.name, {}).get("outcome"),
                "cancelled",
            )
            with mock.patch.object(engine.store, "set_settings", side_effect=OSError(28, "No space left")):
                workfolders.defer_marker(stop_dir, {"outcome": "cancelled"}, store=engine.store)
            engine.stop()
            reopened = type(engine.store)(self.paths.data_dir)
            try:
                self.assertEqual(
                    (reopened.setting("antigravity_pending_markers", {}) or {}).get(stop_dir.name, {}).get("outcome"),
                    "cancelled",
                )
            finally:
                reopened.close()
        finally:
            workfolders.clear_pending_marker(busy_dir, store=None)
            workfolders.clear_pending_marker(stop_dir, store=None)
            shutil.rmtree(busy_dir, ignore_errors=True)
            shutil.rmtree(stop_dir, ignore_errors=True)

    def test_r12_tick_and_cancel_save_guards(self):
        from accountdeck import switch_antigravity, workfolders
        from accountdeck.core import FrozenAccountError

        engine = self.make()
        work = Path(self.paths.data_dir) / "work"
        work.mkdir(parents=True, exist_ok=True)
        vault_dir = Path(self.paths.data_dir) / "vault"

        def fake_launch(home, *args, **kwargs):
            return {"term": "terminal", "started": time.time(), "pids": []}

        # 1a. Engine.tick() with queued _SQLITE_PENDING while ENROLL_LOCK is held ->
        #     agy_markers skips non-blockingly without touching SQLite or blocking!
        held_dir = work / "agy-login-tick-enroll-lock"
        held_dir.mkdir(parents=True, exist_ok=True)
        try:
            with mock.patch.object(engine.store, "set_settings", side_effect=OSError(28, "No space left")):
                workfolders.defer_marker(held_dir, {"outcome": "cancelled"}, store=engine.store)
            setting_writes = []
            orig_set_settings = engine.store.set_settings

            def track_writes(vals):
                if "antigravity_pending_markers" in vals:
                    setting_writes.append(vals)
                return orig_set_settings(vals)

            with workfolders.ENROLL_LOCK, \
                 mock.patch.object(engine.store, "set_settings", side_effect=track_writes):
                engine.tick()
            self.assertEqual(setting_writes, [])

            # 1b. Both retry_pending_sqlite(nonblocking=True) AND sweep_antigravity_logins(engine) skip
            #     immediately without blocking while store.lock is contended!
            lock_held = threading.Event()
            lock_release = threading.Event()
            phase_done = threading.Event()
            sweep_ret = []

            def hold_store_lock():
                with engine.store.lock:
                    lock_held.set()
                    lock_release.wait(5.0)

            holder = threading.Thread(target=hold_store_lock, daemon=True)
            holder.start()
            self.assertTrue(lock_held.wait(5.0))
            try:
                def run_nonblocking_phases():
                    workfolders.retry_pending_sqlite(engine.store, nonblocking=True)
                    sweep_ret.append(workfolders.sweep_antigravity_logins(engine))
                    phase_done.set()

                t = threading.Thread(target=run_nonblocking_phases, daemon=True)
                t.start()
                self.assertTrue(phase_done.wait(2.0), "tick phases must not stall on store.lock")
                t.join(2.0)
                self.assertEqual(sweep_ret, [0])

                # 1c. Missing folder in _SQLITE_PENDING -> discarded while store.lock is STILL held
                #     (proving it never acquires store.lock)!
                shutil.rmtree(held_dir, ignore_errors=True)
                discard_done = threading.Event()
                t2 = threading.Thread(
                    target=lambda: (workfolders.retry_pending_sqlite(engine.store, nonblocking=True),
                                    discard_done.set()),
                    daemon=True,
                )
                t2.start()
                self.assertTrue(discard_done.wait(2.0), "missing-folder discard must not acquire store.lock")
                t2.join(2.0)
                self.assertNotIn(str(held_dir), workfolders._SQLITE_PENDING)
            finally:
                lock_release.set()
                holder.join(5.0)
            self.assertEqual(setting_writes, [])
        finally:
            workfolders.clear_pending_marker(held_dir, store=None)
            shutil.rmtree(held_dir, ignore_errors=True)

        # 2. Enrollment.close(cancelled=True) save failure -> user removes and re-adds same account before sweep ->
        #    sweep sees was_removed BEFORE existing-account _offer, quarantines old copy, preserves newer re-added row!
        rr_v1 = antigravity_auth("cancel-readd@example.test", now=NOW + 600)
        rr_v2 = antigravity_auth("cancel-readd@example.test", now=NOW)
        rid_old = engine.accounts.save("antigravity", rr_v1, self.agy.identity(rr_v1), source="login")
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_rr = engine.login["_flow"]
            home_rr = flow_rr.home
            atomic_write(flow_rr.adapter.token_path, json_bytes(rr_v1))
            with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("db busy")):
                self.act("cancel-login")
        self.assertIsNone(engine.login)
        self.assertTrue(home_rr.exists())
        engine.action("remove", {"id": rid_old})
        self.assertTrue(engine.runner.wait(30))
        rid_new = engine.accounts.save("antigravity", rr_v2, self.agy.identity(rr_v2), source="login")
        self.assertNotEqual(rid_new, rid_old)
        q_pre_rr = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home_rr.exists())
        self.assertEqual(engine.vault.get(rid_new), rr_v2)
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre_rr), 1)

        # 3. Enrollment.close(cancelled=True) save failure -> user signs into a DIFFERENT new account in the
        #    still-open Terminal window -> sweep sees retry_identity_hash mismatch + outcome='cancelled',
        #    quarantines instead of adopting, AND posts a warning notice!
        orig_doc = antigravity_auth("cancel-orig@example.test", now=NOW)
        later_doc = antigravity_auth("cancel-later@example.test", now=NOW + 60)
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_diff = engine.login["_flow"]
            home_diff = flow_diff.home
            atomic_write(flow_diff.adapter.token_path, json_bytes(orig_doc))
            with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("db busy")):
                self.act("cancel-login")
        atomic_write(home_diff / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(later_doc))
        q_pre_diff = set(vault_dir.glob("quarantine-*"))
        n_pre_diff = len(engine.snapshot()["notices"])
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home_diff.exists())
        self.assertIsNone(engine.store.find("antigravity", "cancel-later@example.test"))
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre_diff), 1)
        notices_diff = engine.snapshot()["notices"][n_pre_diff:]
        self.assertTrue(any(n["level"] == "warning" and "kept in quarantine" in n["message"].lower()
                            for n in notices_diff))

        # 4. Full disk during cancel-login: accounts.save, vault.quarantine, AND marker write ALL fail ->
        #    cancel-login STILL clears engine.login, posts retry warning + leave-folder-in-place warning
        #    (NEVER telling the user to delete the folder!), leaves folder, and sweep saves once disk recovers!
        full_doc = antigravity_auth("cancel-disk-full@example.test", now=NOW)
        n_pre_full = len(engine.snapshot()["notices"])
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow_full = engine.login["_flow"]
            home_full = flow_full.home
            atomic_write(flow_full.adapter.token_path, json_bytes(full_doc))
            with mock.patch.object(engine.accounts, "save", side_effect=OSError(28, "No space left")), \
                 mock.patch.object(engine.vault, "quarantine", side_effect=OSError(28, "No space left")), \
                 mock.patch.object(switch_antigravity, "atomic_write", side_effect=OSError(28, "No space left")):
                self.act("cancel-login")
        self.assertIsNone(engine.login)
        self.assertTrue(home_full.exists())
        notices_full = engine.snapshot()["notices"][n_pre_full:]
        self.assertTrue(any(n["level"] == "warning" and "could not be saved yet" in n["message"].lower()
                            for n in notices_full))
        self.assertTrue(any(n["level"] == "warning" and "leave that folder in place" in n["message"].lower()
                            for n in notices_full))
        self.assertFalse(any("delete that folder" in n["message"].lower() for n in notices_full))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home_full.exists())
        self.assertIsNotNone(engine.store.find("antigravity", "cancel-disk-full@example.test"))

        # 5. FrozenAccountError on Enrollment.close(cancelled=True) -> quarantined WITHOUT false retry notice!
        frozen_doc = antigravity_auth("cancel-frozen@example.test", now=NOW)
        n_pre_frz = len(engine.snapshot()["notices"])
        q_pre_frz = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.act("add")
            flow_frz = engine.login["_flow"]
            home_frz = flow_frz.home
            atomic_write(flow_frz.adapter.token_path, json_bytes(frozen_doc))
            with mock.patch.object(engine.accounts, "save", side_effect=FrozenAccountError({"owner": "on_pc"})):
                self.act("cancel-login")
        self.assertIsNone(engine.login)
        self.assertFalse(home_frz.exists())
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre_frz), 1)
        notices_frz = engine.snapshot()["notices"][n_pre_frz:]
        self.assertFalse(any("retry automatically" in n["message"].lower() for n in notices_frz))

    def test_r13_cancel_sweep_and_full_disk_guards(self):
        from accountdeck import switch_antigravity, workfolders
        from accountdeck.core import FrozenAccountError

        engine = self.make()
        engine.tick()
        vault_dir = Path(self.paths.data_dir) / "vault"

        def fake_launch(home, *args, **kwargs):
            return {"term": "terminal", "started": time.time(), "pids": []}

        # 1. Pending retry after failed cancel-save: agy renews the SAME account's token bytes in the
        #    still-open Terminal -> sweep matches retry_identity_hash and SAVES the renewed copy!
        renew_v1 = antigravity_auth("cancel-renew@example.test", now=NOW)
        renew_v2 = antigravity_auth("cancel-renew@example.test", now=NOW + 180)
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow1 = engine.login["_flow"]
            home1 = flow1.home
            atomic_write(flow1.adapter.token_path, json_bytes(renew_v1))
            with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("db busy")):
                self.act("cancel-login")
        atomic_write(home1 / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(renew_v2))
        q_pre1 = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home1.exists())
        row1 = engine.store.find("antigravity", "cancel-renew@example.test")
        self.assertIsNotNone(row1)
        self.assertEqual(engine.vault.get(row1["id"]), renew_v2)
        self.assertEqual(set(vault_dir.glob("quarantine-*")) - q_pre1, set())

        # 2. Single-read cancel-save snapshot: file replaced from A -> B after first read ->
        #    accounts.save receives full profile A, vault.quarantine receives bytes of A (not B),
        #    and _retry_identity_hash matches A!
        snap_a = antigravity_auth("snap-a@example.test", now=NOW)
        snap_b = antigravity_auth("snap-b@example.test", now=NOW + 60)
        seen_profiles = []
        quarantined_payloads = []
        orig_read_reg = switch_antigravity.read_regular_bytes
        orig_quar2 = engine.vault.quarantine

        def swap_after_read(path, root, **kwargs):
            data = orig_read_reg(path, root, **kwargs)
            if data == json_bytes(snap_a):
                atomic_write(path, json_bytes(snap_b))
            return data

        def fail_save_recording(provider, profile, info, **kwargs):
            seen_profiles.append(dict(profile))
            raise RuntimeError("transient save error")

        def track_quar2(key, data):
            quarantined_payloads.append(bytes(data))
            return orig_quar2(key, data)

        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow2 = engine.login["_flow"]
            home2 = flow2.home
            atomic_write(flow2.adapter.token_path, json_bytes(snap_a))
            with mock.patch.object(switch_antigravity, "read_regular_bytes", side_effect=swap_after_read), \
                 mock.patch.object(engine.accounts, "save", side_effect=fail_save_recording), \
                 mock.patch.object(engine.vault, "quarantine", side_effect=track_quar2):
                self.act("cancel-login")
        self.assertEqual(seen_profiles, [snap_a])
        self.assertEqual(quarantined_payloads, [json_bytes(snap_a)])
        self.assertEqual(flow2._retry_identity_hash, workfolders._id_hash("snap-a@example.test"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertIsNone(engine.store.find("antigravity", "snap-b@example.test"))

        # 3. Sweep missing-row removal race (real two-thread removal during blocking startup sweep):
        #    account is removed on another thread BETWEEN first was_removed and store.find ->
        #    missing-row re-check catches it and quarantines instead of resurrecting!
        race_doc = antigravity_auth("race-missing@example.test", now=NOW)
        race_id = engine.accounts.save("antigravity", race_doc, self.agy.identity(race_doc), source="login")
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow3 = engine.login["_flow"]
            home3 = flow3.home
            atomic_write(flow3.adapter.token_path, json_bytes(race_doc))
            with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("db busy")):
                self.act("cancel-login")
        orig_find3 = engine.store.find
        removed_mid_find = [False]

        def remove_before_find(provider, ident):
            if provider == "antigravity" and ident == "race-missing@example.test" and not removed_mid_find[0]:
                removed_mid_find[0] = True
                t_rm = threading.Thread(target=lambda: engine.accounts.remove(race_id), daemon=True)
                t_rm.start()
                t_rm.join(5.0)
                self.assertFalse(t_rm.is_alive())
            return orig_find3(provider, ident)

        n_pre3 = len(engine.snapshot()["notices"])
        q_pre3 = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True), \
             mock.patch.object(engine.store, "find", side_effect=remove_before_find):
            self.assertEqual(workfolders.sweep(engine), 1)
        self.assertTrue(removed_mid_find[0])
        self.assertFalse(home3.exists())
        self.assertIsNone(engine.store.find("antigravity", "race-missing@example.test"))
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre3), 1)
        notices3 = engine.snapshot()["notices"][n_pre3:]
        self.assertTrue(any("finished for a removed account" in n["message"].lower() for n in notices3))
        self.assertFalse(any("could not be saved automatically" in n["message"].lower() for n in notices3))

        # 4. Sweep existing-row inner was_removed re-check under account lock (real two-thread remove+readd
        #    during blocking startup sweep): another thread removes AND re-adds right AFTER outer was_removed
        #    (inside store.find) -> inner check blocks overwrite of re-added row!
        inner_v1 = antigravity_auth("race-inner@example.test", now=NOW + 600)
        inner_v2 = antigravity_auth("race-inner@example.test", now=NOW)
        inner_old = engine.accounts.save("antigravity", inner_v1, self.agy.identity(inner_v1), source="login")
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow4 = engine.login["_flow"]
            home4 = flow4.home
            atomic_write(flow4.adapter.token_path, json_bytes(inner_v1))
            with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("db busy")):
                self.act("cancel-login")
        inner_new = [None]
        inner_fired = [False]

        def remove_and_readd_at_find(provider, ident):
            if provider == "antigravity" and ident == "race-inner@example.test" and not inner_fired[0]:
                inner_fired[0] = True

                def worker_readd():
                    engine.accounts.remove(inner_old)
                    inner_new[0] = engine.accounts.save("antigravity", inner_v2,
                                                        self.agy.identity(inner_v2), source="login")

                t_re = threading.Thread(target=worker_readd, daemon=True)
                t_re.start()
                t_re.join(5.0)
                self.assertFalse(t_re.is_alive())
            return orig_find3(provider, ident)

        n_pre4 = len(engine.snapshot()["notices"])
        q_pre4 = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True), \
             mock.patch.object(engine.store, "find", side_effect=remove_and_readd_at_find):
            self.assertEqual(workfolders.sweep(engine), 1)
        self.assertIsNotNone(inner_new[0])
        self.assertNotEqual(inner_new[0], inner_old)
        self.assertFalse(home4.exists())
        self.assertEqual(engine.vault.get(inner_new[0]), inner_v2)
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre4), 1)
        notices4 = engine.snapshot()["notices"][n_pre4:]
        self.assertTrue(any("finished for a removed account" in n["message"].lower() for n in notices4))
        self.assertFalse(any("could not be saved automatically" in n["message"].lower() for n in notices4))

        # 5. FrozenAccountError when vault.quarantine ALSO fails -> _quarantined_hash stays None,
        #    folder is NOT deleted (only copy preserved!), engine.login clears, and sweep quarantines later!
        frz_fail_doc = antigravity_auth("cancel-frozen-full@example.test", now=NOW)
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.act("add")
            flow5 = engine.login["_flow"]
            home5 = flow5.home
            atomic_write(flow5.adapter.token_path, json_bytes(frz_fail_doc))
            with mock.patch.object(engine.accounts, "save", side_effect=FrozenAccountError({"owner": "on_pc"})), \
                 mock.patch.object(engine.vault, "quarantine", side_effect=OSError(28, "No space left")):
                self.act("cancel-login")
        self.assertIsNone(engine.login)
        self.assertIsNone(flow5._quarantined_hash)
        self.assertIsNone(flow5._retry_identity_hash)
        self.assertTrue(home5.exists())
        q_pre5 = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home5.exists())
        self.assertIsNone(engine.store.find("antigravity", "cancel-frozen-full@example.test"))
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre5), 1)

        # 6. Incomplete token AND removed-account token on cancel when vault.quarantine fails ->
        #    cancel-login still clears engine.login, keeps folder, and does NOT falsely claim quarantined!
        rm_full_doc = antigravity_auth("cancel-rm-full@example.test", now=NOW)
        rm_full_id = engine.accounts.save("antigravity", rm_full_doc, self.agy.identity(rm_full_doc), source="login")
        for label, payload, do_remove in (("incomplete", b'{"partial": true}', False),
                                          ("removed", json_bytes(rm_full_doc), True)):
            n_pre6 = len(engine.snapshot()["notices"])
            with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
                 mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
                self.act("add")
                flow6 = engine.login["_flow"]
                home6 = flow6.home
                if do_remove:
                    engine.accounts.remove(rm_full_id)
                atomic_write(flow6.adapter.token_path, payload)
                with mock.patch.object(engine.vault, "quarantine", side_effect=OSError(28, "No space left")):
                    self.act("cancel-login")
            self.assertIsNone(engine.login, label)
            self.assertTrue(home6.exists(), label)
            self.assertIsNone(flow6._quarantined_hash, label)
            if do_remove:
                notices6 = engine.snapshot()["notices"][n_pre6:]
                self.assertTrue(any("could not be quarantined yet" in n["message"].lower() for n in notices6))
                self.assertFalse(any("was quarantined instead" in n["message"].lower() for n in notices6))
            with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
                self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1, label)
            self.assertFalse(home6.exists(), label)

    def test_r14_marker_read_error_nonblocking_lock_and_quarantine_notices(self):
        from accountdeck import diagnostics, workfolders
        from accountdeck.platform import facts_mac

        engine = self.make()
        engine.tick()
        work = Path(self.paths.data_dir) / "work"
        work.mkdir(parents=True, exist_ok=True)
        vault_dir = Path(self.paths.data_dir) / "vault"

        def fake_launch(home, *args, **kwargs):
            return {"term": "terminal", "started": time.time(), "pids": []}

        # 1. Transient SQLite read error on `antigravity_pending_markers` MUST defer BOTH tick sweep and startup
        #    sweep (leaving `agy-login-*` folders intact while still sweeping other kinds, and logging
        #    `work.pending_markers_unreadable`) instead of fabricating `{}` and adopting a SQLite-only cancelled
        #    folder! Direct `_read_marker` / `_keep` calls also fail closed on unreadable marker state.
        sql_dir = work / "agy-login-r14-sqlite-err"
        sql_tok = sql_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE
        sql_tok.parent.mkdir(parents=True, exist_ok=True)
        diff_doc = antigravity_auth("r14-diff@example.test", now=NOW)
        atomic_write(sql_tok, json_bytes(diff_doc))
        atomic_write(sql_dir / workfolders.TERMINAL_MARKER, json_bytes({"term": "terminal", "exited": True}))
        sibling_cookies = work / "cookies-r15-sibling"
        sibling_cookies.mkdir(parents=True, exist_ok=True)
        engine.store.set_settings({
            "antigravity_pending_markers": {sql_dir.name: {"outcome": "cancelled", "exited": True}},
        })
        orig_setting = engine.store.setting

        def fail_pending_read(key, default=None):
            if key == "antigravity_pending_markers":
                raise RuntimeError("sqlite busy")
            return orig_setting(key, default)

        with mock.patch.object(engine.store, "setting", side_effect=fail_pending_read), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True), \
             mock.patch.object(diagnostics, "log_exception", wraps=diagnostics.log_exception) as log_spy1:
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
            self.assertTrue(sql_dir.exists())
            self.assertIsNone(engine.store.find("antigravity", "r14-diff@example.test"))
            self.assertEqual(workfolders.sweep(engine), 1)
            self.assertFalse(sibling_cookies.exists())
            self.assertTrue(sql_dir.exists())
            self.assertIsNone(engine.store.find("antigravity", "r14-diff@example.test"))
            self.assertEqual(workfolders._read_marker(sql_dir, store=engine.store), {"_invalid": True})
            self.assertFalse(workfolders._keep(engine, "antigravity", sql_tok, root=sql_dir, is_login=True))
            self.assertIsNone(engine.store.find("antigravity", "r14-diff@example.test"))
        logged_events = [c.args[0] for c in log_spy1.call_args_list]
        self.assertEqual(logged_events.count("work.pending_markers_unreadable"), 2)
        q_pre1 = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(sql_dir.exists())
        self.assertIsNone(engine.store.find("antigravity", "r14-diff@example.test"))
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre1), 1)

        # 2. `was_removed` OR `antigravity_pending_markers` raising during cancel-login MUST NOT wedge Cancel or
        #    silently drop pending marker state: clears engine.login, keeps folder, posts retry warning, and next
        #    sweep saves cleanly!
        for label2, err_mode in (("was_removed", "was_removed"), ("pending_markers", "pending_markers")):
            wrm_doc = antigravity_auth(f"r14-{err_mode}-err@example.test", now=NOW)
            n_pre2 = len(engine.snapshot()["notices"])
            with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
                 mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
                self.act("add")
                flow2 = engine.login["_flow"]
                home2 = flow2.home
                atomic_write(flow2.adapter.token_path, json_bytes(wrm_doc))
                if err_mode == "was_removed":
                    with mock.patch.object(workfolders, "was_removed", side_effect=RuntimeError("sqlite locked")):
                        self.act("cancel-login")
                else:
                    with mock.patch.object(engine.store, "setting", side_effect=fail_pending_read):
                        self.act("cancel-login")
            self.assertIsNone(engine.login, label2)
            self.assertTrue(home2.exists(), label2)
            notices2 = engine.snapshot()["notices"][n_pre2:]
            self.assertTrue(any("could not be saved yet" in n["message"].lower() for n in notices2), label2)
            with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
                self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1, label2)
            self.assertFalse(home2.exists(), label2)
            self.assertIsNotNone(engine.store.find("antigravity", f"r14-{err_mode}-err@example.test"), label2)

        # 3. Legacy `retry_hash` marker (pre-R13 upgrade, no `retry_identity_hash`) -> sweep still saves cleanly!
        leg_dir = work / "agy-login-r14-legacy-retry"
        leg_tok = leg_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE
        leg_tok.parent.mkdir(parents=True, exist_ok=True)
        leg_doc = antigravity_auth("r14-legacy@example.test", now=NOW)
        leg_raw = json_bytes(leg_doc)
        atomic_write(leg_tok, leg_raw)
        atomic_write(leg_dir / workfolders.TERMINAL_MARKER, json_bytes({
            "term": "terminal", "exited": True, "outcome": "cancelled", "retry_hash": digest(leg_raw),
        }))
        q_pre3 = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(leg_dir.exists())
        self.assertIsNotNone(engine.store.find("antigravity", "r14-legacy@example.test"))
        self.assertEqual(set(vault_dir.glob("quarantine-*")) - q_pre3, set())

        # 4a. Nonblocking `_lookup_leftover` under held `store.lock` (taken AFTER snapshot, inside `_read_login_bytes`):
        #     `sweep_antigravity_logins` returns 0 promptly without blocking and leaves the folder!
        nb_dir = work / "agy-login-r14-nb-lookup"
        nb_tok = nb_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE
        nb_tok.parent.mkdir(parents=True, exist_ok=True)
        nb_doc = antigravity_auth("r14-nb-lookup@example.test", now=NOW)
        atomic_write(nb_tok, json_bytes(nb_doc))
        atomic_write(nb_dir / workfolders.TERMINAL_MARKER, json_bytes({"term": "terminal", "exited": True}))
        orig_read_login = workfolders._read_login_bytes
        lock_held4a = threading.Event()
        lock_rel4a = threading.Event()
        holder4a = []

        def hold_lock_on_read(*args, **kwargs):
            data = orig_read_login(*args, **kwargs)
            if not holder4a:
                def hold():
                    with engine.store.lock:
                        lock_held4a.set()
                        lock_rel4a.wait(5.0)
                t = threading.Thread(target=hold, daemon=True)
                t.start()
                holder4a.append(t)
                self.assertTrue(lock_held4a.wait(5.0))
            return data

        done4a = threading.Event()
        res4a = []
        with mock.patch.object(workfolders, "_read_login_bytes", side_effect=hold_lock_on_read), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            t_sw = threading.Thread(
                target=lambda: (res4a.append(workfolders.sweep_antigravity_logins(engine)), done4a.set()),
                daemon=True,
            )
            t_sw.start()
            self.assertTrue(done4a.wait(2.0), "_lookup_leftover must not block on store.lock")
            t_sw.join(2.0)
        lock_rel4a.set()
        if holder4a:
            holder4a[0].join(5.0)
        self.assertEqual(res4a, [0])
        self.assertTrue(nb_dir.exists())

        # 4b. Nonblocking `clear_pending_marker` under held `store.lock` (taken inside `remove_work_directory`):
        #     `sweep_antigravity_logins` returns 1 promptly, queues `_SQLITE_DELETE_PENDING`, and the NEXT
        #     uncontended `sweep_antigravity_logins` flushes the SQLite entry even with zero folders remaining!
        engine.store.set_settings({
            "antigravity_pending_markers": {nb_dir.name: {"exited": True}},
        })
        orig_rm_work = facts_mac.remove_work_directory
        lock_held4b = threading.Event()
        lock_rel4b = threading.Event()
        holder4b = []

        def hold_lock_on_rm(folder, root):
            orig_rm_work(folder, root)
            if folder == nb_dir and not holder4b:
                def hold():
                    with engine.store.lock:
                        lock_held4b.set()
                        lock_rel4b.wait(5.0)
                t = threading.Thread(target=hold, daemon=True)
                t.start()
                holder4b.append(t)
                self.assertTrue(lock_held4b.wait(5.0))

        done4b = threading.Event()
        res4b = []
        with mock.patch.object(facts_mac, "remove_work_directory", side_effect=hold_lock_on_rm), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            t_sw2 = threading.Thread(
                target=lambda: (res4b.append(workfolders.sweep_antigravity_logins(engine)), done4b.set()),
                daemon=True,
            )
            t_sw2.start()
            self.assertTrue(done4b.wait(2.0), "clear_pending_marker(nonblocking=True) must not block on store.lock")
            t_sw2.join(2.0)
        self.assertIn(nb_dir.name, workfolders._SQLITE_DELETE_PENDING)
        lock_rel4b.set()
        if holder4b:
            holder4b[0].join(5.0)
        self.assertEqual(res4b, [1])
        self.assertFalse(nb_dir.exists())
        self.assertIn(nb_dir.name, engine.store.setting("antigravity_pending_markers", {}) or {})
        self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
        self.assertNotIn(nb_dir.name, workfolders._SQLITE_DELETE_PENDING)
        self.assertNotIn(nb_dir.name, engine.store.setting("antigravity_pending_markers", {}) or {})

        # 4c. Delete-queue error retry AND newer-marker protection:
        #     (i) `clear_pending_marker` failing on `set_settings` queues `_SQLITE_DELETE_PENDING`, and the next
        #         `sweep_antigravity_logins` deletes the stale SQLite entry;
        #     (ii) `defer_marker` clears a queued delete for the same folder, AND `_delete_pending_sqlite_locked`
        #          never removes a newer entry currently held in `_PENDING_MARKERS`!
        err_del_dir = work / "agy-login-r15-del-err"
        engine.store.set_settings({"antigravity_pending_markers": {err_del_dir.name: {"exited": True}}})
        with mock.patch.object(engine.store, "set_settings", side_effect=RuntimeError("disk busy")):
            workfolders.clear_pending_marker(err_del_dir, store=engine.store)
        self.assertIn(err_del_dir.name, workfolders._SQLITE_DELETE_PENDING)
        self.assertIn(err_del_dir.name, engine.store.setting("antigravity_pending_markers", {}) or {})
        self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
        self.assertNotIn(err_del_dir.name, workfolders._SQLITE_DELETE_PENDING)
        self.assertNotIn(err_del_dir.name, engine.store.setting("antigravity_pending_markers", {}) or {})

        guard_dir = work / "agy-login-r15-del-guard"
        guard_dir.mkdir(parents=True, exist_ok=True)
        try:
            with workfolders._PENDING_LOCK:
                workfolders._SQLITE_DELETE_PENDING.add(guard_dir.name)
            self.assertTrue(workfolders.defer_marker(guard_dir, {"outcome": "cancelled"}, store=engine.store))
            self.assertNotIn(guard_dir.name, workfolders._SQLITE_DELETE_PENDING)
            with engine.store.lock:
                workfolders._delete_pending_sqlite_locked(engine.store, [guard_dir.name])
            stored_guard = (engine.store.setting("antigravity_pending_markers", {}) or {}).get(guard_dir.name)
            self.assertEqual(stored_guard, {"outcome": "cancelled"})
        finally:
            workfolders.clear_pending_marker(guard_dir, store=engine.store)
            shutil.rmtree(guard_dir, ignore_errors=True)

        # 5. Markerless `agy-login-*` folder past LAUNCH_GRACE: `_terminal_running` MUST NOT re-read SQLite!
        ml_dir = work / "agy-login-r14-markerless"
        ml_dir.mkdir(parents=True, exist_ok=True)
        old_ts = time.time() - workfolders.LAUNCH_GRACE - 10
        os.utime(ml_dir, (old_ts, old_ts))
        in_term_running = [False]
        store_reads_in_term = []
        orig_term_run = workfolders._terminal_running

        def wrap_term_run(*args, **kwargs):
            in_term_running[0] = True
            try:
                return orig_term_run(*args, **kwargs)
            finally:
                in_term_running[0] = False

        def watch_setting(key, default=None):
            if in_term_running[0]:
                store_reads_in_term.append(key)
            return orig_setting(key, default)

        with mock.patch.object(workfolders, "_terminal_running", side_effect=wrap_term_run), \
             mock.patch.object(engine.store, "setting", side_effect=watch_setting):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertEqual(store_reads_in_term, [])
        self.assertFalse(ml_dir.exists())

        # 6a. Retry folder for existing account where vault already holds a FRESHER token (`_offer` -> "kept"):
        #     (i) DIFFERENT refresh token -> posts accurate info notice ("kept a newer saved copy") instead of
        #         false "could not be saved automatically" warning;
        #     (ii) SAME refresh token -> stays quiet (zero notices)!
        for label6a, same_rt in (("diff-refresh", False), ("same-refresh", True)):
            email6a = f"r14-kept-{label6a}@example.test"
            shared_rt = "synthetic-agy-shared-rt" if same_rt else None
            fresh_v1 = antigravity_auth(email6a, now=NOW, refresh_token=shared_rt)
            fresh_v2 = antigravity_auth(email6a, now=NOW + 600, refresh_token=shared_rt)
            kept_id = engine.accounts.save("antigravity", fresh_v2, self.agy.identity(fresh_v2), source="login")
            with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
                 mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
                self.act("add")
                flow6a = engine.login["_flow"]
                home6a = flow6a.home
                atomic_write(flow6a.adapter.token_path, json_bytes(fresh_v1))
                with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("db busy")):
                    self.act("cancel-login")
            n_pre6a = len(engine.snapshot()["notices"])
            q_pre6a = set(vault_dir.glob("quarantine-*"))
            with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
                self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1, label6a)
            self.assertFalse(home6a.exists(), label6a)
            self.assertEqual(engine.vault.get(kept_id), fresh_v2, label6a)
            self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre6a), 1, label6a)
            notices6a = engine.snapshot()["notices"][n_pre6a:]
            self.assertFalse(any("could not be saved automatically" in n["message"].lower() for n in notices6a), label6a)
            if same_rt:
                self.assertEqual(notices6a, [], label6a)
            else:
                self.assertTrue(
                    any("kept a newer saved copy" in n["message"].lower() and n["level"] == "info"
                        for n in notices6a),
                    label6a,
                )

        # 6b. Retry folder for an account the user explicitly REMOVED -> quarantined with accurate removed-account
        #     warning notice instead of false "could not be saved automatically"!
        rm_doc = antigravity_auth("r14-rm-quiet@example.test", now=NOW)
        rm_id = engine.accounts.save("antigravity", rm_doc, self.agy.identity(rm_doc), source="login")
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow6b = engine.login["_flow"]
            home6b = flow6b.home
            atomic_write(flow6b.adapter.token_path, json_bytes(rm_doc))
            with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("db busy")):
                self.act("cancel-login")
        engine.accounts.remove(rm_id)
        n_pre6b = len(engine.snapshot()["notices"])
        q_pre6b = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home6b.exists())
        self.assertIsNone(engine.store.find("antigravity", "r14-rm-quiet@example.test"))
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre6b), 1)
        notices6b = engine.snapshot()["notices"][n_pre6b:]
        self.assertTrue(any("finished for a removed account" in n["message"].lower() for n in notices6b))
        self.assertFalse(any("could not be saved automatically" in n["message"].lower() for n in notices6b))

        # 7a. Same-account retry folder for an existing saved account whose file became INCOMPLETE (e.g. missing
        #     refresh_token) -> MUST be quarantined with notice instead of silently deleted without backup!
        # 7b. If `remove_work_directory` fails right after quarantine on Tick 1, Tick 2 MUST NOT create a second
        #     quarantine file or duplicate notice, and cleans up once deletion succeeds (including for a markerless
        #     folder whose `_terminal_running` must not be fooled by quarantine-hash tracking)!
        inc_full = antigravity_auth("r14-inc-retry@example.test", now=NOW)
        inc_id = engine.accounts.save("antigravity", inc_full, self.agy.identity(inc_full), source="login")
        with mock.patch.object(self.procs, "launch_antigravity_login", side_effect=fake_launch), \
             mock.patch.object(self.procs, "cli_enrollment_exited", return_value=False):
            self.act("add")
            flow7 = engine.login["_flow"]
            home7 = flow7.home
            atomic_write(flow7.adapter.token_path, json_bytes(inc_full))
            with mock.patch.object(engine.accounts, "save", side_effect=RuntimeError("db busy")):
                self.act("cancel-login")
        inc_partial = dict(inc_full)
        inc_partial["token"] = {"access_token": "partial-only", "token_type": "Bearer"}
        atomic_write(home7 / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(inc_partial))
        n_pre7 = len(engine.snapshot()["notices"])
        q_pre7 = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True), \
             mock.patch.object(facts_mac, "remove_work_directory", side_effect=OSError("ebusy")):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
        self.assertTrue(home7.exists())
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre7), 1)
        notices7_t1 = engine.snapshot()["notices"][n_pre7:]
        self.assertEqual(sum("kept in quarantine" in n["message"].lower() for n in notices7_t1), 1)
        with mock.patch.object(self.procs, "cli_enrollment_exited", return_value=True):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(home7.exists())
        self.assertEqual(engine.vault.get(inc_id), inc_full)
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre7), 1)
        notices7_t2 = engine.snapshot()["notices"][n_pre7:]
        self.assertEqual(sum("kept in quarantine" in n["message"].lower() for n in notices7_t2), 1)
        self.assertNotIn(str(home7), workfolders._QUARANTINED_HASHES)

        # Markerless folder past LAUNCH_GRACE whose removal fails on Tick 1 after quarantining corrupt JSON ->
        # Tick 2 still deletes it cleanly without looping in `_terminal_running` or creating a second quarantine!
        ml_q_dir = work / "agy-login-r15-markerless-q"
        ml_q_tok = ml_q_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE
        ml_q_tok.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(ml_q_tok, b"{not-json")
        os.utime(ml_q_dir, (old_ts, old_ts))
        q_pre7b = set(vault_dir.glob("quarantine-*"))
        with mock.patch.object(facts_mac, "remove_work_directory", side_effect=OSError("ebusy")):
            self.assertEqual(workfolders.sweep_antigravity_logins(engine), 0)
        self.assertTrue(ml_q_dir.exists())
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre7b), 1)
        self.assertEqual(workfolders.sweep_antigravity_logins(engine), 1)
        self.assertFalse(ml_q_dir.exists())
        self.assertEqual(len(set(vault_dir.glob("quarantine-*")) - q_pre7b), 1)
        self.assertNotIn(str(ml_q_dir), workfolders._QUARANTINED_HASHES)


    def test_consent_expiring_right_before_store_write_aborts_without_mutating(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        side_id, _ = self.save_side()
        plan = self.plan("switch", side_id)
        real_time = time.time
        orig_write = self.agy.store.write
        expired = [False]

        def expire_at_write(tx, doc, **kwargs):
            if hasattr(tx, "doc"):
                expired[0] = True
            return orig_write(tx, doc, **kwargs)

        def maybe_past():
            return real_time() + engine.timings.consent_ttl + 60.0 if expired[0] else real_time()

        with mock.patch.object(self.agy.store, "write", side_effect=expire_at_write), \
             mock.patch.object(time, "time", maybe_past):
            engine.action("switch", {"provider": "antigravity", "plan_id": plan["plan_id"],
                                     "id": side_id, "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
        self.assertTrue(expired[0])
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(engine.snapshot()["report"]["error"]["code"], "stale_plan")
        self.assertEqual(identity_key(read_json(self.token)), "main@example.test")

    def test_outgoing_renewal_between_save_and_write_captured_and_fresher_before_doc_preferred(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        main = self.saved("main@example.test")
        side_id, side = self.save_side()
        orig_save = switch_antigravity.AntigravitySwitch.save

        def renew_after_save(self_sw):
            orig_save(self_sw)
            live = read_json(self.token)
            live["token"]["refresh_token"] = "renewed-between-save-and-write"
            live["token"]["expiry"] = "2099-05-01T00:00:00Z"
            atomic_write(self.token, json_bytes(live))

        with mock.patch.object(switch_antigravity.AntigravitySwitch, "save", renew_after_save):
            snap = self.act("switch", side_id)
        self.assertEqual(snap["report"]["outcome"], "success")
        self.assertEqual(engine.vault.get(main["id"])["token"]["refresh_token"], "renewed-between-save-and-write")

        # Also verify Recover prefers a fresher valid unspent before_doc over an older vault copy.
        fresher_main = json.loads(json.dumps(engine.vault.get(main["id"])))
        fresher_main["token"]["refresh_token"] = "fresher-in-tx-before"
        fresher_main["token"]["expiry"] = "2099-09-01T00:00:00Z"
        atomic_write(self.token, json_bytes(fresher_main))
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        tx.write(self.token, json_bytes(side))
        engine.recovery = recover_transactions(engine.vault)
        report = self.act("recover")["report"]
        self.assertEqual(report["outcome"], "success")
        self.assertEqual(read_json(self.token)["token"]["refresh_token"], "fresher-in-tx-before")

    def test_workfolder_sweep_rescues_renewed_adopts_login_and_quarantines_corrupt(self):
        engine = self.make()
        side_id, side_doc = self.save_side("side@example.test")
        work = Path(self.paths.data_dir) / "work"
        work.mkdir(parents=True, exist_ok=True)
        # 1. Orphan agy-probe folder with a renewed token for a saved account updates the vault.
        probe_ok = work / "agy-probe-renewed"
        renewed = json.loads(json.dumps(side_doc))
        renewed["token"]["refresh_token"] = "rescued-from-workfolder"
        renewed["token"]["expiry"] = "2099-01-01T00:00:00Z"
        atomic_write(probe_ok / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(renewed))
        # 2. Orphan agy-login folder with a completed new account is adopted into the store.
        login_dir = work / "agy-login-orphan"
        orphan_doc = antigravity_auth("orphan@example.test", now=time.time())
        atomic_write(login_dir / ".gemini" / "antigravity-cli" / TOKEN_FILE, json_bytes(orphan_doc))
        # 3. Orphan agy-probe folder with corrupt token bytes is quarantined and deleted.
        probe_bad = work / "agy-probe-corrupt"
        atomic_write(probe_bad / ".gemini" / "antigravity-cli" / TOKEN_FILE, b"{broken")
        removed = workfolders.sweep(engine)
        self.assertEqual(removed, 3)
        self.assertFalse(probe_ok.exists())
        self.assertFalse(login_dir.exists())
        self.assertFalse(probe_bad.exists())
        self.assertEqual(engine.vault.get(side_id)["token"]["refresh_token"], "rescued-from-workfolder")
        self.assertIsNotNone(self.saved("orphan@example.test"))
        quarantined = list((Path(self.paths.data_dir) / "vault").glob("quarantine-antigravity-leftover-*"))
        self.assertEqual(len(quarantined), 1)

    def test_menubar_lists_antigravity_and_switch_prompt(self):
        engine = self.make()
        engine.tick()
        self.act("capture")
        self.save_side()
        state = engine.snapshot()
        items, _ = menubar.menu_model(state, engine.clock(), start_on_login=None)
        submenus = [item.text for item in items if item.submenu]
        self.assertIn("Switch Antigravity To", submenus)
        agy_menu = next(item for item in items if item.text == "Switch Antigravity To")
        self.assertGreaterEqual(len(agy_menu.submenu), 2)
        plan = self.plan("switch", self.saved("side@example.test")["id"])
        prompt = menubar.switch_prompt(plan)
        self.assertIn("Switch Antigravity", prompt.title)
        self.assertTrue(prompt.text)
        self.assertTrue(prompt.buttons)


if __name__ == "__main__":
    unittest.main()
