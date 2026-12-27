"""Cycle 2 contracts for WAF 403 classifier: F-003, F-004, F-007, F-012, F-027."""

from __future__ import annotations

import ast
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core import passthrough_pool_lease as pool
from core import waf_403_classifier as clf
from core.passthrough_adapter_runtime import (
    PassthroughRequest,
    PassthroughRouteRefusal,
    RuntimeOptions,
    _RequestRuntime,
)
from tests.test_waf_403_and_opencode_headers import _StubSink, _stub_adapter

REPO_ROOT = Path(__file__).resolve().parents[1]
ACCOUNT_403 = (False, clf.OUTCOME_SCOPE_ACCOUNT, clf.REASON_HTTP_403)
WAF_403 = (False, clf.OUTCOME_SCOPE_TRANSIENT, clf.REASON_HTTP_403_WAF)


class _CustomResp:
    def __init__(self, content_type: str | None) -> None:
        self.status = 403
        self._ct = content_type

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self._ct if name.lower() == "content-type" else default

    def close(self) -> None:
        return None


def _run_runtime_outcome(content_type: str | None, body: bytes) -> tuple[bool, str, str]:
    emitted: list[bytes] = []
    req = PassthroughRequest(
        path="/chat/completions",
        raw_body=b'{"model":"deepseek-v4.1-flash"}',
        request={"model": "deepseek-v4.1-flash"},
        headers={},
        sink=_StubSink(),
    )
    opts = RuntimeOptions(
        deadlines_fn=lambda _lim, _internal: (time.monotonic() + 10.0, time.monotonic() + 10.0)
    )
    runtime = _RequestRuntime(_stub_adapter(body, emitted), req, opts)
    runtime.response = cast(Any, _CustomResp(content_type))
    lease = pool.AttemptPoolLease(SimpleNamespace(config={}), None)
    tracked = pool._TrackedRuntime(runtime, lease)
    runtime.respond()
    tracked.close()
    return lease._outcome()


def _run_exception_outcome(content_type: str | None, body: bytes) -> tuple[bool, str, str]:
    hdrs = (("Content-Type", content_type),) if content_type is not None else ()
    lease = pool.AttemptPoolLease(SimpleNamespace(config={}), None)
    pool._record_exception(lease, PassthroughRouteRefusal(403, hdrs, body))
    return lease._outcome()


@pytest.mark.parametrize(
    "body",
    [b"[]", b'"forbidden"', b"123", b"-45.6e-2", b"0", b"true", b"false", b"null"],
)
def test_f003_any_valid_json_value_with_text_plain_fails_closed_as_account(body: bytes) -> None:
    assert clf.classify_http_403("text/plain", body) == ACCOUNT_403
    assert _run_runtime_outcome("text/plain", body) == ACCOUNT_403
    assert _run_exception_outcome("text/plain", body) == ACCOUNT_403


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("text/plain", b"[" * 2000 + b"]" * 2000),
        ("text/plain", b"[" * 2500 + b"]" * 2500),
        ("text/html", b'{"a":' * 700 + b"1" + b"}" * 700),
        (None, b"[" * 2000 + b"]" * 2000),
    ],
)
def test_f004_deeply_nested_403_body_fails_closed_without_recursion_error(
    content_type: str | None, body: bytes
) -> None:
    assert clf.classify_http_403(content_type, body) == ACCOUNT_403
    lease = pool.AttemptPoolLease(SimpleNamespace(config={}), None)
    lease.record_status(403, content_type=content_type, body=body)
    assert lease._outcome() == ACCOUNT_403


def test_f007_data_plane_classifier_and_lease_do_not_import_stdlib_json() -> None:
    for rel in ("core/waf_403_classifier.py", "core/passthrough_pool_lease.py"):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".", 1)[0])
        assert "json" not in imported, rel


@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        ("application/json", b'["<html>diagnostic</html>"]', ACCOUNT_403),
        ("application/problem+json; charset=utf-8", b'{"detail":"cf-ray"}', ACCOUNT_403),
        ("text/plain", b'["<html>diagnostic</html>"]', ACCOUNT_403),
        ("text/html", b'"<html>diagnostic</html>"', ACCOUNT_403),
        ("text/plain", b'{"msg":"<html>denied</html>","pad":"' + b"x" * 5000, ACCOUNT_403),
        ("text/html", b'["error code: 1010","' + b"x" * 5000, ACCOUNT_403),
        ("text/plain", b'"cf-ray ' + b"x" * 5000, ACCOUNT_403),
        ("text/plain", b'{"incomplete":"<html>', ACCOUNT_403),
        ("text/plain", b"", ACCOUNT_403),
        ("text/plain", b"error code: 1010", WAF_403),
        ("text/html", b"<html><body>Just a moment...</body></html>", WAF_403),
    ],
)
def test_f027_json_media_type_and_truncated_json_vs_waf_both_paths(
    content_type: str | None, body: bytes, expected: tuple[bool, str, str]
) -> None:
    assert clf.classify_http_403(content_type, body) == expected
    assert _run_runtime_outcome(content_type, body) == expected
    assert _run_exception_outcome(content_type, body) == expected


def test_f012_shared_max_error_body_limit_exact_boundary_both_capture_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(clf.MAX_ERROR_BODY_ENV, "not-an-int")
    assert clf.max_error_body_bytes() == clf.MAX_ERROR_BODY_BYTES
    monkeypatch.setenv(clf.MAX_ERROR_BODY_ENV, "0")
    assert clf.max_error_body_bytes() == clf.MAX_ERROR_BODY_BYTES
    monkeypatch.setenv(clf.MAX_ERROR_BODY_ENV, "32")
    assert clf.max_error_body_bytes() == 32
    marker = b"error code: 1010"
    at_limit = b"a" * (32 - len(marker)) + marker
    past_limit = b"a" * (33 - len(marker)) + marker
    assert len(at_limit) == 32 and len(past_limit) == 33
    assert _run_runtime_outcome("application/octet-stream", at_limit) == WAF_403
    assert _run_exception_outcome("application/octet-stream", at_limit) == WAF_403
    assert _run_runtime_outcome("application/octet-stream", past_limit) == ACCOUNT_403
    assert _run_exception_outcome("application/octet-stream", past_limit) == ACCOUNT_403
    # Exact-limit truncated JSON string fails closed as ACCOUNT; shorter unclosed quote with HTML is WAF.
    exact_trunc_str = b'"<html>' + b"x" * (32 - len(b'"<html>'))
    assert len(exact_trunc_str) == 32
    assert clf.classify_http_403("text/plain", exact_trunc_str) == ACCOUNT_403
    assert clf.classify_http_403("text/plain", exact_trunc_str[:-1]) == WAF_403


_VALID_JSON_SAMPLES: tuple[str, ...] = (
    "{}",
    "[]",
    ' { "a" : [ 1 , -2.5e+3 , true , false , null , "hi\\n\\u0041\\\"" ] } ',
)
_INCOMPLETE_JSON_SAMPLES: tuple[str, ...] = (
    "{", "[", '{"a":', '{"a":"abc', '{"a":"abc\\', '{"a":"\\u12', "[1,", "-", "1.", "1e+", "tru",
)
_INVALID_JSON_SAMPLES: tuple[str, ...] = (
    "{} extra", "{1:2}", '{"a" 1}', '{"a":1 2}', "[1 2]", '"\\x"', '"\\x0041"',
    '"\\u12zz"', '"bad\x01ctrl"', "1.a", "1e+x", "01", "-a", "trux", "falx", "nulx",
)


def test_json_scanner_handles_valid_incomplete_and_invalid_tokens() -> None:
    for item in _VALID_JSON_SAMPLES:
        assert clf._json_status(item) == "valid", item
    for item in _INCOMPLETE_JSON_SAMPLES:
        assert clf._json_status(item) == "incomplete", item
    for item in _INVALID_JSON_SAMPLES:
        assert clf._json_status(item) == "invalid", item


def test_f007_real_attempt_lease_close_reports_classified_outcomes() -> None:
    reported: list[tuple[bool, str, str]] = []
    client = SimpleNamespace(
        report_outcome=lambda _lease, *, healthy, scope, reason, retry_after=None: reported.append(
            (healthy, scope, reason)
        )
    )
    dummy_lease = SimpleNamespace(secret_value="oc_sk_dummy")
    for ct, body, exp in (
        ("text/plain", b"error code: 1010", WAF_403),
        ("text/plain", b'["<html>err</html>"]', ACCOUNT_403),
        ("text/plain", b"[" * 2000 + b"]" * 2000, ACCOUNT_403),
    ):
        attempt = pool.AttemptPoolLease(
            SimpleNamespace(config={}), cast(Any, dummy_lease), client=cast(Any, client)
        )
        attempt.record_status(403, content_type=ct, body=body)
        attempt.close()
        assert reported[-1] == exp


def test_rw003_override_capped_at_max_error_body_bytes_and_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(clf.MAX_ERROR_BODY_ENV, raising=False)
    assert clf.max_error_body_bytes() == clf.MAX_ERROR_BODY_BYTES
    for raw, expected in (
        ("not-an-int", clf.MAX_ERROR_BODY_BYTES),
        ("-10", clf.MAX_ERROR_BODY_BYTES),
        ("0", clf.MAX_ERROR_BODY_BYTES),
        ("1", 1),
        ("32", 32),
        (str(clf.MAX_ERROR_BODY_BYTES), clf.MAX_ERROR_BODY_BYTES),
        (str(clf.MAX_ERROR_BODY_BYTES + 1), clf.MAX_ERROR_BODY_BYTES),
        ("1048576", clf.MAX_ERROR_BODY_BYTES),
    ):
        monkeypatch.setenv(clf.MAX_ERROR_BODY_ENV, raw)
        assert clf.max_error_body_bytes() == expected, raw


def test_rw003_excessive_override_bounded_on_both_capture_paths_and_scan_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(clf.MAX_ERROR_BODY_ENV, "1048576")
    cap, marker = clf.MAX_ERROR_BODY_BYTES, b"error code: 1010"
    at_cap = b"a" * (cap - len(marker)) + marker
    past_cap = b"a" * (cap + 1 - len(marker)) + marker
    assert len(at_cap) == cap and len(past_cap) == cap + 1
    assert _run_runtime_outcome("application/octet-stream", at_cap) == WAF_403
    assert _run_exception_outcome("application/octet-stream", at_cap) == WAF_403
    assert _run_runtime_outcome("application/octet-stream", past_cap) == ACCOUNT_403
    assert _run_exception_outcome("application/octet-stream", past_cap) == ACCOUNT_403
    exc_meta = clf.extract_exception_http_meta(PassthroughRouteRefusal(403, (), b"x" * (cap * 8)))
    assert exc_meta[3] is not None and len(exc_meta[3]) == cap
    rt_stub = SimpleNamespace(
        response=_CustomResp("text/plain"), error_content_type="text/plain", error_body=b"x" * (cap * 8)
    )
    rt_meta = clf.extract_runtime_http_meta(rt_stub)
    assert rt_meta[3] is not None and len(rt_meta[3]) == cap
    assert clf.capture_error_body(b"x" * (cap * 8)) == b"x" * cap
    seen_lens: list[int] = []
    orig_scan = clf._json_status

    def _spy_scan(text: str) -> str:
        seen_lens.append(len(text))
        return orig_scan(text)

    monkeypatch.setattr(clf, "_json_status", _spy_scan)
    huge_payload = b"[" * (cap * 16) + b"error code: 1010"
    assert clf.classify_http_403("text/plain", huge_payload) == ACCOUNT_403
    assert seen_lens == [cap]
