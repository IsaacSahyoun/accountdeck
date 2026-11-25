"""Google Antigravity CLI (`agy`) support: usage parser, keyring codec, real temporary Keychain
store, synthetic `agy` adapter, isolated enrollment, waiting switch, crash/recovery, workfolder
sweep, concurrency, and menu bar integration. Everything runs in safe mode on synthetic folders
and isolated temp keychains; the real `agy` binary, ~/.gemini, and default login Keychain are
never touched."""
import os

os.environ["ACCOUNTDECK_SAFE_MODE"] = "1"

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

from accountdeck import contract, workfolders
from accountdeck.config import Paths, Timings
from accountdeck.core import (
    DeckError, FileTransaction, Vault, atomic_write, json_bytes, read_json, recover_transactions,
)
from accountdeck.engine import Engine
from accountdeck.platform import menubar
from accountdeck.procs import FakeProcessController, ProcessInfo, with_kinds
from accountdeck.providers.antigravity import (
    KEYCHAIN_ACCOUNT, KEYCHAIN_SERVICE, KEYRING_PREFIX, REJECTED_MESSAGE, TOKEN_FILE,
    Antigravity, AntigravityCredStore, classify_failure, cleared_env, decode_keyring,
    encode_keyring, identity_key, without_refresh,
)
from accountdeck.providers.errors import ProviderError
from accountdeck.providers.fake import (
    FakeCodex, antigravity_auth, build_fake_home, test_cipher,
)
from accountdeck.usage import antigravity_plan, antigravity_usage

NOW = 1_793_000_000.0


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

    def test_usage_parser_handles_sentinel_reset_disabled_and_malformed(self):
        doc = {
            "command": {"name": "usage", "data": {"groups": [
                {
                    "name": "Gemini",
                    "buckets": [
                        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1.0, "reset_time": -1},
                        {"id": "off", "window": "weekly", "remaining_fraction": None, "disabled": True},
                    ],
                },
            ]}},
        }
        parsed = antigravity_usage(doc, now=NOW)
        self.assertEqual([w["id"] for w in parsed["windows"]], ["antigravity:gemini-5h"])
        self.assertIsNone(parsed["windows"][0]["reset"])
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
        self.assertEqual(classify_failure(1, "429 RESOURCE_EXHAUSTED").kind, "rate_limited")
        self.assertEqual(classify_failure(1, "connection refused").kind, "network")
        self.assertEqual(classify_failure(1, "unknown error").kind, "codex")

    def test_process_classification(self):
        paths = Paths.synthetic(Path(tempfile.gettempdir()) / "ad-agy-classify")
        rows = [
            ProcessInfo(pid=1, parent=1, name="agy", path="/Users/me/.local/bin/agy", ctime=1, cmdline="agy"),
            ProcessInfo(pid=2, parent=1, name="agy", path="/Users/me/.local/bin/agy", ctime=1, cmdline="agy acp"),
            ProcessInfo(pid=3, parent=1, name="agy", path="/Users/me/.local/bin/agy", ctime=1, cmdline="agy remote-control"),
            ProcessInfo(pid=4, parent=1, name="agy", path="/Users/me/.local/bin/agy", ctime=1, cmdline="agy mic-serve"),
            ProcessInfo(pid=5, parent=1, name="python3", path="/usr/bin/python3", ctime=1, cmdline="python3 agy"),
        ]
        kinds = [r.kind for r in with_kinds(rows, paths)]
        self.assertEqual(kinds, ["agy_session", "agy_host", "agy_host", "agy_host", "other"])


class KeychainStoreTest(unittest.TestCase):
    """Tests AntigravityCredStore and Keychain recovery against a dedicated temporary macOS keychain
    created inside a scratch directory (never touching the default login Keychain)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ad-agy-kc-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.paths = Paths.synthetic(self.root)
        build_fake_home(self.paths, codex_identity=str(uuid.uuid4()), antigravity_email="main@example.test")
        self.kc = str(self.root / "test-agy.keychain-db")
        self.pw = "synthetic-test-kc-pw"
        res = subprocess.run(
            ["/usr/bin/security", "create-keychain", "-p", self.pw, self.kc],
            capture_output=True, text=True, check=False,
        )
        if res.returncode != 0:
            self.skipTest(f"security create-keychain unavailable: {res.stderr.strip()}")
        subprocess.run(
            ["/usr/bin/security", "unlock-keychain", "-p", self.pw, self.kc],
            capture_output=True, text=True, check=True,
        )
        self.addCleanup(subprocess.run, ["/usr/bin/security", "delete-keychain", self.kc],
                        capture_output=True, check=False)

    def _lock_kc(self):
        subprocess.run(["/usr/bin/security", "lock-keychain", self.kc], capture_output=True, check=True)

    def _unlock_kc(self):
        subprocess.run(["/usr/bin/security", "unlock-keychain", "-p", self.pw, self.kc],
                       capture_output=True, check=True)

    def test_keychain_write_read_removes_stale_file_and_fails_closed_when_locked(self):
        store = AntigravityCredStore(self.paths, keychain_path=self.kc)
        vault = Vault(self.paths.data_dir / "vault", protect=test_cipher)
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        # Seed Keychain with main AND leave a stale fallback file on disk.
        store.write_keychain_raw(encode_keyring(main))
        atomic_write(store.token_path, json_bytes(main))
        self.assertEqual(identity_key(store.read()), "main@example.test")
        # Write side through a FileTransaction: Keychain updates and stale file is removed.
        tx = FileTransaction(vault, [self.paths.antigravity_config])
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        store.write(tx, side)
        self.assertEqual(identity_key(store.read()), "side@example.test")
        self.assertFalse(store.token_path.exists())
        tx.commit()
        # Now lock the test keychain and put a stale file on disk: MUST fail closed (never read file).
        atomic_write(store.token_path, json_bytes(main))
        self._lock_kc()
        with self.assertRaises(DeckError) as exc:
            store.read_raw()
        self.assertIn(exc.exception.code, ("busy", "vault"))
        adapter = Antigravity(self.paths, keychain_path=self.kc)
        active = adapter.active_identity()
        self.assertEqual((active.status, active.reason), ("unknown", exc.exception.code))
        self._unlock_kc()

    def test_keychain_interrupted_switch_recovery_and_locked_retry(self):
        procs = FakeProcessController(self.paths)
        agy = Antigravity(self.paths, procs, keychain_path=self.kc)
        main = antigravity_auth("main@example.test", now=NOW)
        side = antigravity_auth("side@example.test", now=NOW)
        agy.store.write_keychain_raw(encode_keyring(main))
        agy.token_path.unlink(missing_ok=True)
        engine = Engine(
            self.paths,
            providers={"codex": FakeCodex(self.paths), "antigravity": agy},
            procs=procs, vault=Vault(self.paths.data_dir / "vault", protect=test_cipher),
            status_sources={}, start=False, inline=True,
            timings=Timings(lock_wait=1.0),
        )
        self.addCleanup(engine.stop)
        main_id = engine.accounts.save("antigravity", main, agy.identity(main), source="login")
        side_id = engine.accounts.save("antigravity", side, agy.identity(side), source="login")
        # Simulate an interrupted switch that wrote `side` into Keychain and died before commit.
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing="main@example.test")
        agy.store.write(tx, side)
        # Meanwhile `side` renewed in Keychain AND `main` was renewed in the vault.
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
        # Locking the test keychain keeps the record open (StillNeeded) and NEVER tries to overwrite Keychain!
        self._lock_kc()
        with mock.patch.object(agy.store, "write_keychain_raw", wraps=agy.store.write_keychain_raw) as write_spy:
            plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
            engine.action("recover", {"provider": "antigravity", "plan_id": plan["plan_id"], "consent": "now"})
            self.assertTrue(engine.runner.wait(30))
            self.assertEqual(write_spy.call_count, 0)
        self.assertEqual(engine.snapshot()["report"]["outcome"], "failed")
        self.assertEqual(len(recover_transactions(engine.vault)), 1)
        # Unlock the test keychain and press Recover again: both renewals are preserved and main is restored.
        self._unlock_kc()
        plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": plan["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(agy.store.read()["token"]["refresh_token"], "kc-main-renewed")
        self.assertEqual(engine.vault.get(side_id)["token"]["refresh_token"], "kc-side-renewed")
        self.assertEqual(engine.recovery, [])

    def test_keychain_recovery_from_signed_out_clears_keychain(self):
        procs = FakeProcessController(self.paths)
        agy = Antigravity(self.paths, procs, keychain_path=self.kc)
        agy.token_path.unlink(missing_ok=True)
        side = antigravity_auth("side@example.test", now=NOW)
        engine = Engine(
            self.paths,
            providers={"codex": FakeCodex(self.paths), "antigravity": agy},
            procs=procs, vault=Vault(self.paths.data_dir / "vault", protect=test_cipher),
            status_sources={}, start=False, inline=True,
            timings=Timings(lock_wait=1.0),
        )
        self.addCleanup(engine.stop)
        tx = FileTransaction(engine.vault, engine.roots())
        tx.doc.update(provider="antigravity", purpose="switch", outgoing=None)
        agy.store.write(tx, side)
        self.assertEqual(identity_key(agy.store.read()), "side@example.test")
        engine.recovery = recover_transactions(engine.vault)
        plan = engine.action("switch-plan", {"provider": "antigravity", "purpose": "recover"})["plan"]
        engine.action("recover", {"provider": "antigravity", "plan_id": plan["plan_id"], "consent": "now"})
        self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertIsNone(agy.store.read())
        self.assertEqual(engine.recovery, [])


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
        started, release, waiting_seen = threading.Event(), threading.Event(), threading.Event()
        orig = Antigravity._run_usage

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

        with mock.patch.object(Antigravity, "_run_usage", slow_live_read):
            reader = threading.Thread(
                name="agy-reader",
                target=lambda: engine.accounts.read("unsaved-antigravity", active_identity=dict(engine.active_identity)),
            )
            reader.start()
            self.assertTrue(started.wait(10))
            # Start switch on a thread while the live read holds the unsaved account lock.
            self.act("switch", side_id, wait=False)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if (engine.snapshot().get("pending") or {}).get("phase") == "saving":
                    waiting_seen.set()
                    break
                time.sleep(0.01)
            self.assertTrue(waiting_seen.is_set())
            self.assertEqual(identity_key(read_json(self.token)), "main@example.test")
            release.set()
            reader.join(20)
            self.assertTrue(engine.runner.wait(30))
        self.assertEqual(engine.snapshot()["report"]["outcome"], "success")
        self.assertEqual(identity_key(read_json(self.token)), "side@example.test")
        main = self.saved("main@example.test")
        self.assertEqual(engine.vault.get(main["id"])["token"]["refresh_token"], "renewed-during-live-read")

    def test_read_only_copy_blocks_writes_and_never_renews_expired_token(self):
        engine = self.make(owner_lock=Unheld())
        self.assertTrue(engine.read_only)
        expired_id, expired_doc = self.save_side("expired@example.test", lifetime=-60)
        self.assertEqual(
            engine.accounts.read(expired_id, active_identity={"antigravity": "main@example.test"}, read_only=True),
            "skipped",
        )
        self.assertEqual(engine.vault.get(expired_id), expired_doc)
        self.assertTrue(any(b["code"] == "read_only" for b in self.plan("capture")["blockers"]))

    def test_workfolder_sweep_rescues_renewed_and_quarantines_corrupt_agy_folders(self):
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
        # 2. Orphan agy-login folder for an unsaved account is quarantined for review.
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
        quarantined = list((Path(self.paths.data_dir) / "vault").glob("quarantine-antigravity-leftover-*"))
        self.assertEqual(len(quarantined), 2)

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
