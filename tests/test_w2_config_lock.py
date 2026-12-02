from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from core import fleet_live_reload as flr
from core.config_lock import LockReport, check_lock, startup


class ConfigLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.providers = self.root / "providers.d"
        self.schemas = self.providers / "_schema"
        self.schemas.mkdir(parents=True)
        self.fleet = self.root / "fleet.json"
        self.lock = self.root / "catalog.lock.json"
        (self.schemas / "fleet.schema.json").write_text(
            '{"type":"object"}', encoding="utf-8"
        )
        (self.schemas / "catalog-lock.schema.json").write_text(
            '{"type":"object"}', encoding="utf-8"
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _write_pair(self, fleet_doc: object = None, lock_sha: str | None = None) -> bytes:
        document = {} if fleet_doc is None else fleet_doc
        raw = (json.dumps(document, sort_keys=True) + "\n").encode()
        self.fleet.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        lock_doc = {"fleet_sha256": digest if lock_sha is None else lock_sha}
        self.lock.write_text(json.dumps(lock_doc), encoding="utf-8")
        return raw

    def test_off_skips_before_any_io(self) -> None:
        missing = self.root / "does-not-exist"
        report = startup(missing, missing, missing, mode="off")
        self.assertEqual(report, LockReport.skipped())
        self.assertEqual(report.status, "skipped")
        self.assertFalse(report.drifted)

    def test_matching_pair_is_ok(self) -> None:
        raw = self._write_pair({"schema_version": 3})
        expected = hashlib.sha256(raw).hexdigest()
        report = startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(report.status, "ok")
        self.assertEqual(report.fleet_sha256, expected)
        self.assertEqual(report.lock_fleet_sha256, expected)
        self.assertFalse(report.drifted)
        self.assertEqual(report.violations, ())

    def test_shadow_and_warn_log_drift_without_exit(self) -> None:
        self._write_pair(lock_sha="0" * 64)
        for mode in ("shadow", "warn"):
            with self.subTest(mode=mode):
                with self.assertLogs("core.config_lock", level="WARNING") as logs:
                    report = startup(self.fleet, self.lock, self.providers, mode=mode)
                self.assertEqual(report.status, "drift")
                self.assertEqual(report.reason, "fleet_lock_sha256_mismatch")
                self.assertTrue(report.drifted)
                self.assertIn("config_lock_drift", "\n".join(logs.output))
                self.assertIn("fleet_lock_sha256_mismatch", "\n".join(logs.output))

    def test_enforce_exits_78_on_drift(self) -> None:
        self._write_pair(lock_sha="f" * 64)
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(raised.exception.code, 78)
        self.assertEqual(stderr.getvalue(), "config_lock_error: fleet_lock_sha256_mismatch\n")

    def test_enforce_exits_78_on_missing_lock(self) -> None:
        self.fleet.write_text("{}\n", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(raised.exception.code, 78)
        self.assertEqual(stderr.getvalue(), "config_lock_error: lock_missing\n")

    def test_enforce_exits_78_on_schema_violation(self) -> None:
        self._write_pair(fleet_doc=[])
        checked = check_lock(self.fleet, self.lock, self.providers)
        self.assertEqual(checked.status, "invalid")
        self.assertEqual(checked.reason, "config_schema_violation")
        self.assertTrue(checked.drifted)
        self.assertTrue(checked.violations)
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(raised.exception.code, 78)
        self.assertEqual(stderr.getvalue(), "config_lock_error: config_schema_violation\n")

    def test_missing_schema_files_are_optional(self) -> None:
        self._write_pair()
        for path in self.schemas.iterdir():
            path.unlink()
        report = check_lock(self.fleet, self.lock, self.providers)
        self.assertEqual(report.status, "ok")

    def test_malformed_json_is_invalid(self) -> None:
        self.fleet.write_bytes(b"{not-json\n")
        self.lock.write_text("{}", encoding="utf-8")
        report = check_lock(self.fleet, self.lock, self.providers)
        self.assertEqual(report.status, "invalid")
        self.assertTrue(report.reason.startswith("fleet_json_error:"))

    def test_non_object_schema_file_reports_violation(self) -> None:
        self._write_pair({"schema_version": 3})
        (self.schemas / "fleet.schema.json").write_text("[]", encoding="utf-8")
        report = check_lock(self.fleet, self.lock, self.providers)
        self.assertEqual(report.status, "invalid")
        self.assertIn("fleet:schema_must_be_object", report.violations)

    def test_missing_fleet_and_non_object_lock_fail_closed(self) -> None:
        rep_missing = check_lock(self.root / "nope.json", self.lock, self.providers)
        self.assertEqual((rep_missing.status, rep_missing.reason), ("missing", "fleet_missing"))
        self.fleet.write_text("{}\n", encoding="utf-8")
        self.lock.write_text("[]\n", encoding="utf-8")
        rep_arr = check_lock(self.fleet, self.lock, self.providers)
        self.assertEqual((rep_arr.status, rep_arr.reason), ("invalid", "lock_json_must_be_object"))


if __name__ == "__main__":
    unittest.main()


class ConfigLockAutoRecompileTests(unittest.TestCase):
    """AD-002: дрейф/отсутствие lock при реальном `providers.d/` лечится одной перекомпиляцией."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.providers = self.root / "providers.d"
        shutil.copytree(Path(__file__).resolve().parents[1] / "providers.d", self.providers)
        self.fleet = self.root / "fleet.json"
        self.lock = self.root / "catalog.lock.json"
        patcher = mock.patch.dict(os.environ, {"BRIDGE_STATE_DIR": str(self.root / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.temp.cleanup)

    def _seed_fresh(self) -> None:
        self.assertTrue(flr.recompile(self.providers, self.fleet, self.lock))
        self.assertEqual(check_lock(self.fleet, self.lock, self.providers).status, "ok")

    def test_stale_lock_is_recompiled_in_enforce(self) -> None:
        self._seed_fresh()
        lock_doc = json.loads(self.lock.read_text(encoding="utf-8"))
        lock_doc["fleet_sha256"] = "0" * 64
        self.lock.write_text(json.dumps(lock_doc), encoding="utf-8")
        with self.assertLogs("core.config_lock", level="INFO") as logs:
            report = startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(report.status, "ok")
        self.assertFalse(report.drifted)
        self.assertEqual(report.violations, ())
        self.assertIn("config_lock_auto_recompiled reason=fleet_lock_sha256_mismatch", "\n".join(logs.output))
        self.assertEqual(check_lock(self.fleet, self.lock, self.providers).status, "ok")

    def test_missing_lock_is_recompiled_in_enforce(self) -> None:
        self._seed_fresh()
        self.lock.unlink()
        report = startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual((report.status, report.drifted, report.violations), ("ok", False, ()))
        self.assertTrue(self.lock.is_file())

    def test_missing_fleet_and_lock_are_recompiled(self) -> None:
        report = startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(report.status, "ok")
        self.assertTrue(self.fleet.is_file() and self.lock.is_file())

    def test_corrupt_fleet_yaml_still_fails_closed(self) -> None:
        self._seed_fresh()
        self.lock.unlink()
        before = self.fleet.read_bytes()
        (self.providers / "_fleet.yaml").write_text("schema_version: [unclosed\n  : :\n", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(raised.exception.code, 78)
        self.assertEqual(stderr.getvalue(), "config_lock_error: lock_missing\n")
        self.assertEqual(self.fleet.read_bytes(), before)

    def test_schema_violation_is_not_auto_recompiled(self) -> None:
        self._seed_fresh()
        self.fleet.write_text("[]\n", encoding="utf-8")
        raw = self.fleet.read_bytes()
        self.lock.write_text(
            json.dumps({"schema": "catalog-lock/1", "compiler_version": 1,
                        "fleet_sha256": hashlib.sha256(raw).hexdigest()}),
            encoding="utf-8",
        )
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(raised.exception.code, 78)
        self.assertEqual(self.fleet.read_bytes(), raw)


class ConfigLockModeAndManagedGuardTests(unittest.TestCase):
    """RW-002/RW-004: recompile только в enforce и только для управляемого каталога; shadow/warn — read-only."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.providers = self.root / "providers.d"
        shutil.copytree(Path(__file__).resolve().parents[1] / "providers.d", self.providers)
        self.fleet = self.root / "fleet.json"
        self.lock = self.root / "catalog.lock.json"
        env = {"BRIDGE_STATE_DIR": str(self.root / "state")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        os.environ.pop(flr.EXPLICIT_FLEET_ENV, None)
        self.addCleanup(patcher.stop)
        self.addCleanup(self.temp.cleanup)
        self.assertTrue(flr.recompile(self.providers, self.fleet, self.lock))

    def _snap(self) -> tuple[bytes | None, bytes | None, int | None, int | None]:
        def stat(p: Path) -> int | None:
            return p.stat().st_mtime_ns if p.exists() else None

        return (
            self.fleet.read_bytes() if self.fleet.exists() else None,
            self.lock.read_bytes() if self.lock.exists() else None,
            stat(self.fleet),
            stat(self.lock),
        )

    def test_shadow_and_warn_are_read_only_and_log_drift(self) -> None:
        for mode in ("shadow", "warn"):
            for breakage in ("stale_lock", "missing_lock"):
                with self.subTest(mode=mode, breakage=breakage):
                    self.assertTrue(flr.recompile(self.providers, self.fleet, self.lock))
                    if breakage == "stale_lock":
                        doc = json.loads(self.lock.read_text(encoding="utf-8"))
                        doc["fleet_sha256"] = "0" * 64
                        self.lock.write_text(json.dumps(doc), encoding="utf-8")
                        reason = "fleet_lock_sha256_mismatch"
                    else:
                        self.lock.unlink()
                        reason = "lock_missing"
                    before = self._snap()
                    with mock.patch.object(flr, "recompile") as recompile, \
                            self.assertLogs("core.config_lock", level="WARNING") as logs:
                        report = startup(self.fleet, self.lock, self.providers, mode=mode)
                    recompile.assert_not_called()
                    self.assertTrue(report.drifted)
                    self.assertEqual(report.reason, reason)
                    self.assertIn(f"config_lock_drift reason={reason}", "\n".join(logs.output))
                    self.assertEqual(self._snap(), before)

    def test_enforce_logs_drift_then_recovers_once(self) -> None:
        self.lock.unlink()
        with self.assertLogs("core.config_lock", level="INFO") as logs, \
                mock.patch.object(flr, "recompile", wraps=flr.recompile) as recompile:
            report = startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(report.status, "ok")
        self.assertEqual(recompile.call_count, 1)
        text = "\n".join(logs.output)
        self.assertIn("config_lock_drift reason=lock_missing", text)
        self.assertIn("config_lock_auto_recompiled reason=lock_missing", text)

    def test_unmanaged_fleet_is_never_overwritten_or_locked(self) -> None:
        custom = self.root / "custom"
        custom.mkdir()
        fleet, lock = custom / "fleet.json", custom / "catalog.lock.json"
        for variant in ("lock_missing", "lock_mismatch"):
            for mode in ("shadow", "warn", "enforce"):
                with self.subTest(variant=variant, mode=mode):
                    fleet.write_bytes(b'{"operator": "custom"}\n')
                    lock.unlink(missing_ok=True)
                    if variant == "lock_mismatch":
                        lock.write_text(json.dumps({"fleet_sha256": "0" * 64}), encoding="utf-8")
                    fleet_before = fleet.read_bytes()
                    lock_before = lock.read_bytes() if lock.exists() else None
                    with mock.patch.dict(os.environ, {flr.EXPLICIT_FLEET_ENV: str(fleet)}), \
                            mock.patch("core.catalog_promote.write_compiled_state") as writer, \
                            redirect_stderr(io.StringIO()), self.assertLogs("core.config_lock", level="WARNING") as logs:
                        if mode == "enforce":
                            with self.assertRaises(SystemExit) as raised:
                                startup(fleet, lock, self.providers, mode=mode)
                            self.assertEqual(raised.exception.code, 78)
                        else:
                            report = startup(fleet, lock, self.providers, mode=mode)
                            self.assertTrue(report.drifted)  # исходный дрейф не маскируется под ok
                    writer.assert_not_called()
                    self.assertIn("config_lock_drift", "\n".join(logs.output))
                    self.assertEqual(fleet.read_bytes(), fleet_before)
                    self.assertEqual(lock.read_bytes() if lock.exists() else None, lock_before)

    def test_post_recompile_check_failure_restores_disk_snapshot(self) -> None:
        self.fleet.write_bytes(self.fleet.read_bytes() + b"\n")
        old_fleet = self.fleet.read_bytes()
        old_lock = self.lock.read_bytes()
        bad = LockReport(status="invalid", reason="config_schema_violation", drifted=True)
        real_check = check_lock
        calls: list[int] = []

        def fake_check(*args, **kwargs):  # первый вызов (startup) — настоящий, повторный — «не ok»
            calls.append(1)
            return real_check(*args, **kwargs) if len(calls) == 1 else bad

        with mock.patch("core.config_lock.check_lock", side_effect=fake_check), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            startup(self.fleet, self.lock, self.providers, mode="enforce")
        self.assertEqual(raised.exception.code, 78)
        self.assertEqual(self.fleet.read_bytes(), old_fleet)
        self.assertEqual(self.lock.read_bytes(), old_lock)
