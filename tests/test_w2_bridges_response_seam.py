from __future__ import annotations

import ast
import unittest
from pathlib import Path
from unittest import mock

import core.bridge_response_seam as seam
from core.wave2_flags import FLAG_ERROR_CODE_V2, FLAG_REQUEST_ID_V2
from core.request_id import HEADER


class BridgeResponseSeamTests(unittest.TestCase):
    def _modes(self, error: str, request_id: str):
        modes = {FLAG_ERROR_CODE_V2: error, FLAG_REQUEST_ID_V2: request_id}
        return mock.patch.object(
            seam, "resolved_mode", side_effect=lambda flag, *args: modes[flag]
        )

    def test_multi_flag_off_is_identity_and_copies_headers(self) -> None:
        payload = {"error": {"message": "legacy"}}
        headers = {"X-Test": "yes"}
        with self._modes("off", "off"):
            out_payload, out_headers = seam.finalize(500, payload, headers)
        self.assertIs(out_payload, payload)
        self.assertEqual(out_headers, headers)
        self.assertIsNot(out_headers, headers)

    def test_shadow_rewrites_errors_without_request_id_when_disabled(self) -> None:
        rewritten = {"error": {"message": "new", "code": "internal_error"}}
        with self._modes("shadow", "off"), mock.patch.object(
            seam, "rewrite_error_payload", return_value=rewritten
        ) as rewrite:
            payload, headers = seam.finalize(500, {"error": "old"})
        self.assertIs(payload, rewritten)
        self.assertEqual(headers, {})
        rewrite.assert_called_once_with(500, {"error": "old"})

    def test_enforce_success_does_not_rewrite_payload(self) -> None:
        original = {"ok": True}
        with self._modes("enforce", "off"), mock.patch.object(
            seam, "rewrite_error_payload"
        ) as rewrite:
            payload, headers = seam.finalize(200, original)
        self.assertIs(payload, original)
        self.assertEqual(headers, {})
        rewrite.assert_not_called()

    def test_request_id_outside_handler_scope_uses_ensure(self) -> None:
        req_headers = {"User-Agent": "l1-test"}
        tok = seam.current_request_id.set(None)
        try:
            with self._modes("off", "enforce"), mock.patch.object(
                seam, "ensure", return_value="req_outside"
            ) as ensure:
                _, headers = seam.finalize(200, {}, req_headers=req_headers)
        finally:
            seam.current_request_id.reset(tok)
        self.assertEqual(headers[HEADER], "req_outside")
        ensure.assert_called_once_with(req_headers, "enforce")

    def test_existing_request_id_is_case_insensitive(self) -> None:
        original = {"x-request-id": "req_given", "X-Other": "1"}
        tok = seam.current_request_id.set("req_context_ignored")
        try:
            with self._modes("off", "shadow"), mock.patch.object(seam, "ensure") as ensure:
                _, headers = seam.finalize(200, {}, original)
        finally:
            seam.current_request_id.reset(tok)
        self.assertEqual(headers, original)
        ensure.assert_not_called()

    def test_context_request_id_takes_precedence_over_ensure(self) -> None:
        tok = seam.current_request_id.set("req_context")
        try:
            with self._modes("off", "enforce"), mock.patch.object(seam, "ensure") as ensure:
                _, headers = seam.finalize(200, {})
        finally:
            seam.current_request_id.reset(tok)
        self.assertEqual(headers, {HEADER: "req_context"})
        ensure.assert_not_called()

    def test_both_flags_active_rewrites_and_adds_request_id(self) -> None:
        rewritten = {"error": {"code": "internal_error"}}
        tok = seam.current_request_id.set("req_both_active_1")
        try:
            with self._modes("enforce", "enforce"), mock.patch.object(
                seam, "rewrite_error_payload", return_value=rewritten
            ) as rewrite:
                payload, headers = seam.finalize(500, {"error": {"code": 500}})
        finally:
            seam.current_request_id.reset(tok)
        self.assertIs(payload, rewritten)
        self.assertEqual(headers[HEADER], "req_both_active_1")
        rewrite.assert_called_once()

    def test_other_headers_preserved_while_injecting_request_id(self) -> None:
        tok = seam.current_request_id.set("req_injected_1234")
        try:
            with self._modes("off", "enforce"):
                _, headers = seam.finalize(200, {}, {"X-Other": "1"})
            with self._modes("off", "shadow"):
                _, shadow_hdrs = seam.finalize(200, {}, {"X-Other": "1"})
        finally:
            seam.current_request_id.reset(tok)
        self.assertEqual(headers, {"X-Other": "1", HEADER: "req_injected_1234"})
        self.assertEqual(shadow_hdrs, {"X-Other": "1"})


class BridgeWiringAstTests(unittest.TestCase):
    def test_all_bridges_use_seam_without_vendoring_or_request_id_duplicate(self) -> None:
        root = Path(__file__).resolve().parents[1]
        names = ("agy-bridge", "claude-p-bridge", "muse-bridge", "opencode-zen-bridge")
        for bridge in names:
            with self.subTest(bridge=bridge):
                path = root / "bridges" / bridge / "server.py"
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                aliases = self._seam_aliases(tree)
                self.assertTrue(aliases, "bridge_response_seam.finalize is not imported")
                calls = [
                    node for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in aliases
                ]
                self.assertTrue(calls, "bridge_response_seam.finalize is not called")
                self.assertFalse(self._defines_vendored_copy(tree))
                self.assertFalse(self._assigns_request_id_re(tree))
                self.assertFalse((path.parent / "core" / "bridge_response_seam.py").exists())

    @staticmethod
    def _seam_aliases(tree: ast.AST) -> set[str]:
        return {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and node.module == "core.bridge_response_seam"
            for alias in node.names
            if alias.name == "finalize"
        }

    @staticmethod
    def _defines_vendored_copy(tree: ast.AST) -> bool:
        forbidden = {"finalize", "rewrite_error_payload"}
        return any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in forbidden
            for node in ast.walk(tree)
        )

    @staticmethod
    def _assigns_request_id_re(tree: ast.AST) -> bool:
        for node in ast.walk(tree):
            targets = node.targets if isinstance(node, ast.Assign) else []
            if isinstance(node, ast.AnnAssign):
                targets = [node.target]
            if any(isinstance(target, ast.Name) and target.id == "_REQUEST_ID_RE" for target in targets):
                return True
        return False


if __name__ == "__main__":
    unittest.main()
