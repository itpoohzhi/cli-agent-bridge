"""F-001 barrier tests: Zero-Canon attestation validated before send_response(200)."""

from __future__ import annotations

import io
import json

import pytest

import core.zc_http_barrier as barrier
from core.zc_admission import is_valid_server_thread_id
from core.zero_canon_attestation_http import ZeroCanonAdmissionProof, ZeroCanonCompletionProof


class FakeHandler:
    """In-memory HTTP handler recording statuses, headers, ended, and wfile bytes."""

    def __init__(self, profile=None, proof=None):
        self.statuses: list[int] = []
        self.headers: list[tuple[str, str]] = []
        self.ended = 0
        self.wfile = io.BytesIO()
        self.telemetry: list[tuple[int, bool]] = []
        self._response_status = None
        self._review_profile = profile
        self._zero_canon_completion = proof
        self._zero_canon_admission = object()
        self._active_managed_turn = None

    def send_response(self, status):
        self.statuses.append(status)

    def send_header(self, key, value):
        self.headers.append((key, value))

    def end_headers(self):
        self.ended += 1

    def _telemetry_note(self, total, first_byte=False):
        self.telemetry.append((total, first_byte))

    def header(self, name):
        return next((v for k, v in self.headers if k == name), None)


def make_proof(thread_id="srv-thread-1", model="gpt-6.1-sol"):
    adm = ZeroCanonAdmissionProof(
        model=model, effort="high", thread_id=thread_id, turn_id="turn-1",
        clean_home_verified=True, handshake_acked=True,
    )
    return ZeroCanonCompletionProof(adm, terminal_status="completed")


def emit(handler, total=11, out=None):
    return barrier.emit_nonstream_headers(
        handler, total, [("X-Trace-Id", "t1")], ("X-Context-Pruned", "2"), out or {}
    )


def assert_framed(handler, status, body):
    assert handler.statuses == [status]
    assert handler._response_status == status
    assert handler.ended == 1
    assert handler.header("Content-Length") == str(len(body))
    assert handler.header("Content-Type") == "application/json; charset=utf-8"
    assert handler.telemetry == [(len(body), True)]
    assert handler.header("X-Zero-Canon-Attestation") is None


@pytest.mark.parametrize("profile", ["standard", None])
def test_non_zc_missing_proof_legacy_200(profile):
    h = FakeHandler(profile=profile)
    assert emit(h, total=42) is True
    assert h.statuses == [200] and h.ended == 1
    assert h.header("Content-Length") == "42"
    assert h.header("X-Zero-Canon-Attestation") is None
    assert h.header("X-Trace-Id") == "t1" and h.header("X-Context-Pruned") == "2"
    assert h._response_status == 200 and h.telemetry == [(42, True)]
    assert h.wfile.getvalue() == b""


def test_zc_valid_proof_single_200_with_attestation():
    proof = make_proof()
    h = FakeHandler(profile="Zero-Canon", proof=proof)
    assert emit(h, total=7) is True
    assert h.statuses == [200] and h.ended == 1
    assert "phase=completed" in h.header("X-Zero-Canon-Attestation")
    assert h.header("Content-Length") == "7"
    assert h._zero_canon_completion is None and h._zero_canon_admission is None
    assert h.wfile.getvalue() == b""


def test_zc_missing_proof_fails_closed_502():
    h = FakeHandler(profile="zero-canon")
    assert emit(h) is False
    body = h.wfile.getvalue()
    assert_framed(h, 502, body)
    assert json.loads(body)["error"]["code"] == "zero_canon_attestation_failed"
    assert 200 not in h.statuses


def test_zc_tool_calls_forbidden_502():
    h = FakeHandler(profile="zero-canon", proof=make_proof())
    assert emit(h, out={"tool_calls": [{"id": "c1"}]}) is False
    body = h.wfile.getvalue()
    assert_framed(h, 502, body)
    err = json.loads(body)["error"]
    assert err["code"] == "zero_canon_attestation_failed"
    assert "zero_canon_tool_calls_forbidden" in err["message"]


@pytest.mark.parametrize(
    ("proof", "fragment"),
    [
        (make_proof(model="gpt-9-unsupported"), "unsupported"),
        (make_proof(thread_id="probe"), "thread"),
        (make_proof(thread_id="th-1"), "thread"),
    ],
)
def test_zc_policy_or_thread_rejection_single_502(proof, fragment):
    h = FakeHandler(profile="zero-canon", proof=proof)
    assert emit(h) is False  # ValueError never propagates upward
    body = h.wfile.getvalue()
    assert_framed(h, 502, body)
    err = json.loads(body)["error"]
    assert err["code"] == "zero_canon_attestation_failed"
    assert fragment in err["message"].lower()
    assert h._zero_canon_completion is None and h._zero_canon_admission is None


def test_thread_id_validator_matches_probe_and_th_prefix():
    assert not is_valid_server_thread_id("probe")
    assert not is_valid_server_thread_id("th-1")
    assert is_valid_server_thread_id("srv-thread-1")


def test_zc_foreign_valueerror_non_ascii_message_502(monkeypatch):
    def boom(proof, *, phase=None):
        raise ValueError("политика нарушена: аттестация ✗")

    monkeypatch.setattr(barrier, "build_attestation_header", boom)
    h = FakeHandler(profile="zero-canon", proof=make_proof())
    assert emit(h) is False
    body = h.wfile.getvalue()
    assert_framed(h, 502, body)
    err = json.loads(body.decode("utf-8"))["error"]
    assert err["code"] == "zero_canon_attestation_failed"
    assert "политика нарушена" in err["message"]


@pytest.mark.parametrize("exc", [RuntimeError("boom"), TypeError("bad type")])
def test_zc_unexpected_internal_error_500_not_502(monkeypatch, exc):
    def boom(proof, *, phase=None):
        raise exc

    monkeypatch.setattr(barrier, "build_attestation_header", boom)
    h = FakeHandler(profile="zero-canon", proof=make_proof())
    assert emit(h) is False
    body = h.wfile.getvalue()
    assert_framed(h, 500, body)
    err = json.loads(body)["error"]
    assert err == {
        "message": "internal_attestation_error", "type": "server_error", "code": "internal_error"
    }
    assert 502 not in h.statuses


def test_zc_broken_pipe_during_200_commit_propagates():
    class BrokenHandler(FakeHandler):
        def send_response(self, status):
            super().send_response(status)
            if status == 200:
                raise BrokenPipeError("client gone")

    h = BrokenHandler(profile="zero-canon", proof=make_proof())
    with pytest.raises(BrokenPipeError):
        emit(h)
    assert h.statuses == [200]
    assert h.wfile.getvalue() == b""


@pytest.mark.parametrize(
    ("backend", "clean_home", "expected_ok"),
    [
        ("muse", None, True),
        ("muse", False, True),
        ("muse", True, True),
        ("claude-p", None, True),
        ("claude-p", False, True),
        ("claude-p", True, True),
        ("qoder-acp", None, True),
        ("qoder-acp", False, False),
        ("qoder-acp", True, True),
    ],
)
def test_zc_clean_home_flag_matrix(backend: str, clean_home: object, expected_ok: bool) -> None:
    from core.zc_http_barrier import _allows_clean_home_without_codex_proof

    out = {"backend_kind": "stdio_resident", "zero_canon_clean_home": clean_home}
    assert _allows_clean_home_without_codex_proof(backend, out) is expected_ok


@pytest.mark.parametrize("backend", ["muse", "claude-p", "qoder-acp"])
def test_zc_non_codex_backend_allows_200_without_codex_proof(backend):
    h = FakeHandler(profile="Zero-Canon", proof=None)
    res = barrier.emit_nonstream_headers(
        h,
        19,
        [("X-Request-Id", "req-muse-1")],
        ("X-Context-Pruned", None),
        {"backend_kind": "stdio_resident"},
        backend=backend,
    )
    assert res is True
    assert h.statuses == [200] and h.ended == 1
    assert h.header("Content-Length") == "19"
    assert h.header("X-Request-Id") == "req-muse-1"
    assert h.header("X-Zero-Canon-Attestation") is None
    assert h._zero_canon_admission is None and h._zero_canon_completion is None
    assert h.wfile.getvalue() == b""


@pytest.mark.parametrize("backend", ["muse", "qoder-acp"])
def test_zc_non_codex_backend_still_forbids_tool_calls_502(backend):
    h = FakeHandler(profile="Zero-Canon", proof=None)
    res = barrier.emit_nonstream_headers(
        h,
        19,
        [("X-Request-Id", "req-muse-2")],
        ("X-Context-Pruned", None),
        {"backend_kind": "stdio_resident", "tool_calls": [{"id": "t1"}]},
        backend=backend,
    )
    assert res is False
    body = h.wfile.getvalue()
    assert_framed(h, 502, body)
    err = json.loads(body)["error"]
    assert err["code"] == "zero_canon_attestation_failed"
    assert "zero_canon_tool_calls_forbidden" in err["message"]


@pytest.mark.parametrize("backend", ["muse", "qoder-acp"])
def test_zc_non_codex_backend_still_rejects_invalid_proof_502(backend):
    h = FakeHandler(profile="Zero-Canon", proof=make_proof(thread_id="probe"))
    res = barrier.emit_nonstream_headers(
        h,
        19,
        [("X-Request-Id", "req-muse-3")],
        ("X-Context-Pruned", None),
        {"backend_kind": "stdio_resident"},
        backend=backend,
    )
    assert res is False
    body = h.wfile.getvalue()
    assert_framed(h, 502, body)
    assert json.loads(body)["error"]["code"] == "zero_canon_attestation_failed"


@pytest.mark.parametrize("falsy_proof", [{}, "", False, 0, []])
def test_zc_non_codex_falsy_attached_proof_fails_closed_502(falsy_proof):
    h_out = FakeHandler(profile="Zero-Canon", proof=None)
    res_out = barrier.emit_nonstream_headers(
        h_out,
        19,
        [("X-Request-Id", "req-falsy-out")],
        ("X-Context-Pruned", None),
        {"backend_kind": "stdio_resident", "zero_canon_completion": falsy_proof},
        backend="muse",
    )
    assert res_out is False
    assert_framed(h_out, 502, h_out.wfile.getvalue())
    assert json.loads(h_out.wfile.getvalue())["error"]["code"] == "zero_canon_attestation_failed"

    h_attr = FakeHandler(profile="Zero-Canon", proof=falsy_proof)
    res_attr = barrier.emit_nonstream_headers(
        h_attr,
        19,
        [("X-Request-Id", "req-falsy-attr")],
        ("X-Context-Pruned", None),
        {"backend_kind": "stdio_resident"},
        backend="muse",
    )
    assert res_attr is False
    assert_framed(h_attr, 502, h_attr.wfile.getvalue())
    assert json.loads(h_attr.wfile.getvalue())["error"]["code"] == "zero_canon_attestation_failed"


@pytest.mark.parametrize("backend", ["muse", "qoder-acp"])
@pytest.mark.parametrize("backend_kind", [None, "", "passthrough", "droid"])
def test_zc_muse_non_stdio_backend_kind_fails_closed_502(backend_kind, backend):
    h = FakeHandler(profile="Zero-Canon", proof=None)
    out = {} if backend_kind is None else {"backend_kind": backend_kind}
    res = barrier.emit_nonstream_headers(
        h, 19, [("X-Request-Id", "req-kind")], ("X-Context-Pruned", None), out, backend=backend
    )
    assert res is False
    assert_framed(h, 502, h.wfile.getvalue())
    assert json.loads(h.wfile.getvalue())["error"]["code"] == "zero_canon_attestation_failed"


@pytest.mark.parametrize("backend", ["codex", "CODEX", "unknown-future-backend", "", None])
def test_zc_codex_and_unknown_backend_still_fail_closed_502_without_proof(backend):
    h = FakeHandler(profile="Zero-Canon", proof=None)
    res = barrier.emit_nonstream_headers(
        h,
        19,
        [("X-Request-Id", "req-codex-1")],
        ("X-Context-Pruned", None),
        {"backend_kind": "stdio_resident"},
        backend=backend,
    )
    assert res is False
    body = h.wfile.getvalue()
    assert_framed(h, 502, body)
    assert json.loads(body)["error"]["code"] == "zero_canon_attestation_failed"
    assert "missing_completion_proof" in json.loads(body)["error"]["message"]


def _emit_agy_zero_canon(
    *,
    clean_home: object = True,
    kind: object = "agy",
    tool_calls: list[dict[str, object]] | None = None,
) -> tuple[bool, FakeHandler]:
    h = FakeHandler(profile="Zero-Canon", proof=None)
    metadata = {"backend_kind": kind, "zero_canon_clean_home": clean_home}
    if tool_calls is not None:
        metadata["tool_calls"] = tool_calls
    res = barrier.emit_nonstream_headers(
        h,
        19,
        [("X-Request-Id", "req-agy-1")],
        ("X-Context-Pruned", None),
        metadata,
        backend="agy",
    )
    return res, h


def test_zc_agy_clean_home_true_without_tool_calls_200():
    res, h = _emit_agy_zero_canon(clean_home=True)

    assert res is True
    assert h.statuses == [200] and h.ended == 1
    assert h.header("Content-Length") == "19"
    assert h.wfile.getvalue() == b""


@pytest.mark.parametrize(
    "clean_home",
    [False, None, "true", 1],
    ids=["false", "none", "string-true", "integer-one"],
)
def test_zc_agy_requires_literal_clean_home_true_502(clean_home):
    res, h = _emit_agy_zero_canon(clean_home=clean_home)

    assert res is False
    assert_framed(h, 502, h.wfile.getvalue())


def test_zc_agy_clean_home_tool_calls_forbidden_502():
    res, h = _emit_agy_zero_canon(
        clean_home=True,
        tool_calls=[
            {
                "id": "call-agy-1",
                "type": "function",
                "function": {"name": "example", "arguments": "{}"},
            }
        ],
    )

    assert res is False
    body = h.wfile.getvalue()
    assert_framed(h, 502, body)
    err = json.loads(body)["error"]
    assert err["code"] == "zero_canon_attestation_failed"
    assert "zero_canon_tool_calls_forbidden" in err["message"]


@pytest.mark.parametrize("kind", ["passthrough", "", None, "droid"])
def test_zc_agy_unsupported_backend_kind_502(kind):
    res, h = _emit_agy_zero_canon(clean_home=True, kind=kind)

    assert res is False
    assert_framed(h, 502, h.wfile.getvalue())
