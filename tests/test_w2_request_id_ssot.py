from __future__ import annotations

import ast
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

from core import request_id as rid
from core import wave2_flags
from core.stdio_resident.bridge_proxy_payload import build_bridge_proxy_headers


ROOT = Path(__file__).resolve().parents[1]
CANONICAL_NAME = "REQUEST_ID_RE"
FORBIDDEN_PATTERN = "[A-Za-z0-9._:-]"


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_call_name(node.value)}.{node.attr}"
    return ""


def _extract_compile_entry(node: ast.AST) -> tuple[int, list[str], str] | None:
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        return None
    value = node.value
    if not isinstance(value, ast.Call) or _call_name(value.func) != "re.compile":
        return None
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    names = [target.id for target in targets if isinstance(target, ast.Name)]
    pattern = ""
    if value.args and isinstance(value.args[0], ast.Constant) and isinstance(value.args[0].value, str):
        pattern = value.args[0].value
    return node.lineno, names, pattern


def _regex_assignments(source: str, filename: str) -> list[tuple[str, int, str, str]]:
    tree = ast.parse(source, filename=filename)
    found: list[tuple[str, int, str, str]] = []
    for node in ast.walk(tree):
        entry = _extract_compile_entry(node)
        if entry is None:
            continue
        lineno, names, pattern = entry
        for name in names:
            found.append((filename, lineno, name, pattern))
    return found


@contextmanager
def _request_context(value: str | None, mode: str) -> Iterator[None]:
    token = rid.current_request_id.set(value)
    try:
        env = {wave2_flags.FLAG_REQUEST_ID_V2: mode}
        with patch.dict(os.environ, env, clear=True):
            yield
    finally:
        rid.current_request_id.reset(token)


def _has_request_id_header(headers: dict[str, str]) -> bool:
    return any(key.lower() == "x-request-id" for key in headers)


class RequestIdSingleSourceTests(unittest.TestCase):
    def test_ver009_single_regex_and_negative_detector_fixture(self) -> None:
        paths = (
            sorted((ROOT / "core").rglob("*.py"))
            + sorted((ROOT / "bridges").rglob("*.py"))
            + [ROOT / "server.py"]
        )
        rows: list[tuple[str, int, str, str]] = []
        for path in paths:
            rows.extend(_regex_assignments(path.read_text(encoding="utf-8"), str(path)))

        canonical = [
            row for row in rows
            if Path(row[0]) == ROOT / "core" / "request_id.py"
            and row[2] == CANONICAL_NAME
        ]
        allowed_non_request_id = {
            "CHAT_ID_RE",
            "_SAFE_SLOT",
            "_SUBAGENT_RE",
            "_REQUEST_ID_PATTERN",
        }
        violations = [
            row for row in rows
            if row not in canonical
            and row[2] not in allowed_non_request_id
            and (
                "REQUEST_ID" in row[2].upper()
                or "TRACE_ID" in row[2].upper()
                or FORBIDDEN_PATTERN in row[3]
            )
        ]
        self.assertEqual(len(canonical), 1, canonical)
        self.assertEqual(violations, [])

        fixture = (
            "import re\n"
            "_SECOND_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9._:-]{1,128}$')\n"
        )
        detected = _regex_assignments(fixture, "negative_fixture.py")
        self.assertEqual(len(detected), 1)
        self.assertIn("REQUEST_ID", detected[0][2])
        self.assertIn(FORBIDDEN_PATTERN, detected[0][3])

    def test_generate_uses_mode_specific_golden_lengths(self) -> None:
        self.assertRegex(rid.generate("off"), r"^req_[0-9a-f]{12}$")
        for mode in ("shadow", "enforce"):
            with self.subTest(mode=mode):
                generated = rid.generate(mode)
                self.assertRegex(generated, r"^req_[0-9a-f]{16}$")
                self.assertTrue(rid.is_valid(generated))

    def test_extract_off_rejects_colon_and_accepts_valid_id(self) -> None:
        valid = "req_abcd1234"
        self.assertEqual(rid.extract({rid.HEADER: valid}, "off"), valid)
        self.assertIsNone(rid.extract({rid.HEADER: "req_:abcd1234"}, "off"))
        self.assertEqual(rid.extract({rid.HEADER: "a" * 8}, "off"), "a" * 8)
        self.assertEqual(rid.extract({rid.HEADER: "a" * 64}, "off"), "a" * 64)

    def test_extract_enforce_rejects_malformed_values(self) -> None:
        colon_value = "req_:abcd1234"
        self.assertEqual(rid.extract({rid.HEADER: colon_value}, "enforce"), colon_value)
        rejected = (
            "req_abcd\r\n1234",
            "req_abcd\x001234",
            "req abcd1234",
            "short",
            "a" * 65,
            "req_ábcd1234",
        )
        for value in rejected:
            with self.subTest(value=repr(value)):
                self.assertIsNone(rid.extract({rid.HEADER: value}, "enforce"))

    def test_proxy_off_does_not_add_request_id(self) -> None:
        with _request_context("req_abcdef0123456789", "off"):
            result = build_bridge_proxy_headers({})
        self.assertFalse(_has_request_id_header(result))

    def test_proxy_shadow_is_observation_only_without_wire_header(self) -> None:
        scoped = "req_abcdef0123456789"
        with _request_context(scoped, "shadow"):
            result = build_bridge_proxy_headers({})
        self.assertFalse(_has_request_id_header(result))

        with _request_context(None, "shadow"):
            absent = build_bridge_proxy_headers({})
        self.assertFalse(_has_request_id_header(absent))

    def test_proxy_enforce_generates_and_never_passes_raw_inbound(self) -> None:
        raw = "bad\r\nid"
        with _request_context(None, "enforce"):
            result = build_bridge_proxy_headers({rid.HEADER: raw})
        generated = result.get(rid.HEADER)
        self.assertIsNotNone(generated)
        self.assertNotEqual(generated, raw)
        self.assertRegex(generated or "", r"^req_[0-9a-f]{16}$")
        self.assertTrue(rid.is_valid(generated))

    def test_sanitize_trace_and_upstream_helpers(self) -> None:
        self.assertEqual(rid.sanitize_trace_id("req_ok1234"), "req_ok1234")
        self.assertIsNone(rid.sanitize_trace_id("bad id"))
        self.assertEqual(rid.sanitize_upstream_request_id("up:123"), "up:123")
        self.assertEqual(rid.sanitize_upstream_request_id("bad\nid"), "")
        rejected: list[tuple[str, str, int]] = []
        r1, s1, src1 = rid.resolve_trace_fields(
            {"X-Request-Id": "bad id"}, {"request_id": "req_body_ok1"}, on_reject=lambda f, s, n: rejected.append((f, s, n))
        )
        self.assertEqual((r1, s1, src1), ("req_body_ok1", None, "body"))
        self.assertEqual(rejected, [("request_id", "header", 6)])
        self.assertIsNone(rid.extract(None, "enforce"))
        self.assertEqual(rid.ensure({rid.HEADER: "req_valid12345"}, "enforce"), "req_valid12345")
        self.assertRegex(rid.ensure({}, "enforce"), r"^req_[0-9a-f]{16}$")
        r2, s2, src2 = rid.resolve_trace_fields({}, {})
        self.assertEqual((s2, src2), (None, "generated"))
        self.assertRegex(r2, r"^req_[0-9a-f]{12}$")

    def test_f001_enforce_trace_and_context_ssot_match(self) -> None:
        from core import wave2_seam as seam

        with patch.dict(os.environ, {wave2_flags.FLAG_REQUEST_ID_V2: "enforce"}, clear=True):
            tok1 = seam.begin_request({"X-Request-Id": "a"})
            try:
                ctx1 = rid.current_request_id.get()
                rejected: list[tuple[str, str, int]] = []
                tr1, _, src1 = seam.resolve_trace_fields(
                    {"X-Request-Id": "a"}, {}, on_reject=lambda f, s, n: rejected.append((f, s, n))
                )
                self.assertEqual(tr1, ctx1)
                self.assertEqual(src1, "generated")
                self.assertEqual(rejected, [("request_id", "header", 1)])
            finally:
                seam.end_request(tok1)

            tok2 = seam.begin_request({"X-Request-Id": "abc:12345"})
            try:
                ctx2 = rid.current_request_id.get()
                tr2, _, src2 = seam.resolve_trace_fields({"X-Request-Id": "abc:12345"}, {})
                self.assertEqual(ctx2, "abc:12345")
                self.assertEqual(tr2, "abc:12345")
                self.assertEqual(src2, "header")
            finally:
                seam.end_request(tok2)

            tok3 = seam.begin_request({})
            try:
                tr3, _, src3 = seam.resolve_trace_fields({}, {"request_id": "req_body1234"})
                self.assertEqual(tr3, "req_body1234")
                self.assertEqual(rid.current_request_id.get(), "req_body1234")
                self.assertEqual(src3, "body")
            finally:
                seam.end_request(tok3)


if __name__ == "__main__":
    unittest.main()
