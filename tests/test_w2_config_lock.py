from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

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
