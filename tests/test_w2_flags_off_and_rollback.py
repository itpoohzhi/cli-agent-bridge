from __future__ import annotations

import ast
import os
import unittest
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import patch

from core import config_lock, error_code_v2, request_id, spi_v2_views
from core import wave2_flags as flags
from core import wave2_seam as seam
from core.config_lock import LockReport


ROOT = Path(__file__).resolve().parents[1]
KINDS = {"single_flag", "multi_flag", "excluded"}


def _facade_rows() -> list[tuple[str, str]]:
    raw = flags.SEAM_FACADES
    rows: list[tuple[str, str]] = []
    if isinstance(raw, Mapping):
        for name, spec in raw.items():
            if name in KINDS and isinstance(spec, (list, tuple, set)):
                rows.extend((str(item), str(name)) for item in spec)
            elif isinstance(spec, str):
                rows.append((str(name), spec))
            elif isinstance(spec, Mapping):
                facade_name = spec.get("name", name)
                kind = spec.get("kind", spec.get("type", ""))
                rows.append((str(facade_name), str(kind)))
    else:
        for spec in raw:
            if isinstance(spec, Mapping):
                rows.append((str(spec["name"]), str(spec.get("kind", spec.get("type")))))
            else:
                rows.append((str(spec[0]), str(spec[1])))
    return rows


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_call_name(node.value)}.{node.attr}"
    return ""


def _is_resolved_mode_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _call_name(node.func).endswith("resolved_mode")


def _is_off_comparison(node: ast.AST, require_call: bool = False) -> bool:
    if not isinstance(node, ast.Compare) or len(node.ops) != 1:
        return False
    if not isinstance(node.ops[0], ast.Eq) or len(node.comparators) != 1:
        return False
    comparator = node.comparators[0]
    if not isinstance(comparator, ast.Constant) or comparator.value != "off":
        return False
    return not require_call or _is_resolved_mode_call(node.left)


def _resolve_facade_fn(spec: str) -> ast.FunctionDef:
    mod_name, _, fn_name = spec.partition(":")
    path = ROOT / Path(*mod_name.split(".")).with_suffix(".py")
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == fn_name:
            return node
    raise AssertionError(f"Facade {spec!r} not found in {path}")


def _seam_module_tree() -> ast.Module:
    path = ROOT / "core" / "wave2_seam.py"
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _module_level_env_reads(tree: ast.Module) -> list[ast.AST]:
    violations: list[ast.AST] = []
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for node in ast.walk(statement):
            if isinstance(node, ast.Attribute) and node.attr == "environ":
                if isinstance(node.value, ast.Name) and node.value.id == "os":
                    violations.append(node)
            if isinstance(node, ast.Call) and _call_name(node.func) in {"os.getenv", "getenv"}:
                violations.append(node)
    return violations


def _fd_count() -> int:
    return len(os.listdir("/dev/fd"))


class FlagsOffAndRollbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {}, clear=True)
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()

    def test_ver003_all_seam_facades_have_off_fast_path(self) -> None:
        tree = _seam_module_tree()
        rows = _facade_rows()
        self.assertTrue(rows)
        for name, kind in rows:
            with self.subTest(facade=name, kind=kind):
                self.assertIn(kind, KINDS)
                body = _resolve_facade_fn(name).body
                if kind == "single_flag":
                    self._assert_single_flag(body)
                elif kind == "multi_flag":
                    self._assert_multi_flag(body)
        self.assertEqual(_module_level_env_reads(tree), [])

    def _assert_single_flag(self, body: list[ast.stmt]) -> None:
        self.assertGreaterEqual(len(body), 2)
        first, second = body[0], body[1]
        self.assertIsInstance(first, (ast.Assign, ast.AnnAssign))
        self.assertTrue(
            _is_resolved_mode_call(first.value)
            or (
                isinstance(first.value, ast.IfExp)
                and _is_resolved_mode_call(first.value.body)
            )
        )
        self.assertIsInstance(second, ast.If)
        self.assertTrue(_is_off_comparison(second.test))
        self.assertIsInstance(second.body[0], ast.Return)

    def _assert_multi_flag(self, body: list[ast.stmt]) -> None:
        first = next(
            (
                stmt
                for stmt in body
                if isinstance(stmt, ast.If)
                and isinstance(stmt.test, ast.Call)
                and _call_name(stmt.test.func) == "all"
            ),
            None,
        )
        self.assertIsInstance(first, ast.If)
        assert isinstance(first, ast.If)
        self.assertIsInstance(first.test, ast.Call)
        self.assertEqual(_call_name(first.test.func), "all")
        self.assertTrue(first.test.args)
        generator = first.test.args[0]
        self.assertIsInstance(generator, ast.GeneratorExp)
        self.assertTrue(_is_off_comparison(generator.elt, require_call=True))
        self.assertIsInstance(first.body[0], ast.Return)

    def _assert_off_golden_identities(self) -> None:
        payload = {"error": {"code": 7}}
        headers = {"X-Legacy": "1"}
        egress_payload, egress_headers = seam.egress(400, payload, headers)
        self.assertIs(egress_payload, payload)
        self.assertIs(egress_headers, headers)
        self.assertEqual(seam.sse_headers(), [])
        token = seam.begin_request({})
        self.assertIsNone(token)
        seam.end_request(token)
        self.assertIs(error_code_v2.rewrite_error_payload(400, payload), payload)
        self.assertEqual(error_code_v2.reject_code(404, "missing", "legacy"), "legacy")
        self.assertEqual(error_code_v2.event_code(500, "legacy_event"), "legacy_event")

        args = (Path("unused-fleet.json"), Path("unused-lock.json"), Path("unused.d"))
        self.assertEqual(seam.startup(*args), {"skipped": True})
        self.assertEqual(config_lock.startup(*args, mode="off"), LockReport.skipped())
        self.assertEqual(spi_v2_views.validate_backends("passthrough", "off"), ())

    def test_off_golden_identity_and_sentinel_values(self) -> None:
        self._assert_off_golden_identities()

    def test_egress_only_rewrites_errors_when_error_flag_active(self) -> None:
        payload = {"error": {"code": "QUOTA"}}
        with patch.dict(os.environ, {flags.FLAG_REQUEST_ID_V2: "enforce", flags.FLAG_ERROR_CODE_V2: "off"}, clear=True):
            out, hdrs = seam.egress(500, payload, None)
            self.assertIs(out, payload)
            self.assertIn("X-Request-Id", hdrs or {})
        with patch.dict(os.environ, {flags.FLAG_REQUEST_ID_V2: "enforce", flags.FLAG_ERROR_CODE_V2: "enforce"}, clear=True):
            out2, _ = seam.egress(200, payload, None)
            self.assertIs(out2, payload)
        with patch.dict(os.environ, {flags.FLAG_REQUEST_ID_V2: "off", flags.FLAG_ERROR_CODE_V2: "enforce"}, clear=True):
            out3, hdrs3 = seam.egress(500, payload, {"X-Keep": "1"})
            self.assertEqual(out3["error"]["code"], "quota_exhausted")
            self.assertEqual(hdrs3, {"X-Keep": "1"})

    def test_seam_egress_and_sse_headers_modes(self) -> None:
        tok = request_id.current_request_id.set(None)
        try:
            with patch.dict(os.environ, {flags.FLAG_REQUEST_ID_V2: "shadow"}, clear=True):
                t_sh = seam.begin_request({})
                self.assertIsNone(request_id.current_request_id.get())
                seam.end_request(t_sh)
                t_in = seam.begin_request({request_id.HEADER: "req_inbound_1234"})
                self.assertEqual(request_id.current_request_id.get(), "req_inbound_1234")
                _, hdrs = seam.egress(200, {}, {"X-A": "1"})
                self.assertEqual(hdrs, {"X-A": "1"})
                self.assertEqual(seam.sse_headers(), [])
                seam.end_request(t_in)
            with patch.dict(os.environ, {flags.FLAG_REQUEST_ID_V2: "enforce", flags.FLAG_ERROR_CODE_V2: "enforce"}, clear=True):
                out, hdrs = seam.egress(500, {"error": {"code": "QUOTA"}}, {"X-Request-Id": "req_existing1"})
                self.assertEqual(out["error"]["code"], "quota_exhausted")
                self.assertEqual(hdrs, {"X-Request-Id": "req_existing1"})
                sse = seam.sse_headers()
                self.assertEqual(len(sse), 1)
                self.assertEqual(sse[0][0], request_id.HEADER)
                self.assertTrue(request_id.is_valid(sse[0][1]))
                tok_e = request_id.current_request_id.set("req_scoped_123456")
                try:
                    self.assertEqual(seam.sse_headers(), [(request_id.HEADER, "req_scoped_123456")])
                finally:
                    request_id.current_request_id.reset(tok_e)
        finally:
            request_id.current_request_id.reset(tok)

    def test_f021_off_facades_add_no_fds_and_do_not_mutate_env(self) -> None:
        if not Path("/dev/fd").exists():
            self.skipTest("/dev/fd is required for the FD rollback assertion")
        before_env = dict(os.environ)
        before_fds = _fd_count()
        self._assert_off_golden_identities()
        self.assertEqual(_fd_count(), before_fds)
        self.assertEqual(dict(os.environ), before_env)

    def test_request_scope_restores_context_after_handler_exception(self) -> None:
        class Handler:
            headers: dict[str, str] = {}

            @seam.request_scope
            def run(self) -> None:
                raise RuntimeError("handler failed")

        sentinel = "req_0123456789abcdef"
        token = request_id.current_request_id.set(sentinel)
        try:
            env = {flags.FLAG_REQUEST_ID_V2: "enforce"}
            with patch.dict(os.environ, env, clear=False):
                with self.assertRaisesRegex(RuntimeError, "handler failed"):
                    Handler().run()
            self.assertIs(request_id.current_request_id.get(), sentinel)
        finally:
            request_id.current_request_id.reset(token)


if __name__ == "__main__":
    unittest.main()
