"""W0 red-repro: pre-commit `chunk_ack_timeout` must keep its reason/seq and stay retryable (AD-009 guard).

Инцидент: `error: interrupted` без структуры маскировал `chunk_ack_timeout` под терминальный PI_AI_ERROR.
Импортируются только существующие модули; на base_revision тесты 1 и 2 падают assertion-ом.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_AGY_DIR = _REPO_ROOT / "bridges" / "agy-bridge"
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_AGY_DIR) not in sys.path:
    sys.path.append(str(_AGY_DIR))

from agy_runtime.chunk_delivery_adapter import ChunkDeliveryResult  # noqa: E402
from core.lossless_contracts import build_loss_receipt  # noqa: E402
from core.lossless_fsm import SessionState  # noqa: E402

REQUEST_ID = "req_b09a98234551dc1f"
LEGACY_REQUEST_ID = "req_056b6b78df62b8eb"
EXPECTED_FAILURE = {
    "reason": "chunk_ack_timeout",
    "seq": 1,
    "chunks_delivered": 1,
    "had_progress": False,
    "out_bytes": 0,
    "pre_commit": True,
    "phase": "A",
}


def _load_agy_server() -> ModuleType:
    name = "agy_server_lossless_failure_contract_mod"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _AGY_DIR / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _timeout_result() -> ChunkDeliveryResult:
    receipt = build_loss_receipt(
        reason="chunk_ack_timeout",
        http_status=400,
        prompt_raw=b"prompt",
        delivered_bytes=0,
        chunk_count=1,
        chunk_index=1,
        digest_mode="sha256",
        salt=None,
    )
    return ChunkDeliveryResult(
        ok=False,
        state=SessionState.FAILED,
        chunks_delivered=1,
        anchor_committed=False,
        stdout_lines=(),
        http_status=400,
        receipt=receipt,
        reason="chunk_ack_timeout",
    )


def _lossless_failure() -> dict[str, object]:
    res = _timeout_result()
    return {
        "reason": res.reason,
        "seq": 1,
        "chunks_delivered": res.chunks_delivered,
        "phase": "A",
    }


def _interrupted_out(request_id: str, *, with_failure: bool) -> dict[str, object]:
    out: dict[str, object] = {
        "state": "agy_error",
        "err": "error: interrupted",
        "request_id": request_id,
        "out_bytes": 0,
        "response_started": False,
        "tool_calls": [],
        "upstream_not_started": True,
        "fail_stage": "pre_stream",
    }
    if with_failure:
        out["lossless_failure"] = _lossless_failure()
    return out


def test_agy_error_body_preserves_chunk_ack_timeout_reason_and_seq() -> None:
    srv = _load_agy_server()
    out = _interrupted_out(REQUEST_ID, with_failure=True)
    body = srv.Handler._error_body(out)
    assert isinstance(body, dict)
    assert body["code"] == "upstream_ack_timeout", body
    assert body["cancellation_subtype"] == "timeout", body
    assert "chunk_ack_timeout" in str(body["message"]), body
    assert body["x_lossless_failure"] == EXPECTED_FAILURE, body


def test_incident_retry_allowed_for_pre_commit_chunk_ack_timeout() -> None:
    srv = _load_agy_server()
    out = _interrupted_out(REQUEST_ID, with_failure=True)
    # AD-005: без бюджета клиента повтор запрещён (fail-closed); с бюджетом + pre-commit proof — разрешён.
    assert srv._incident_retry_allowed({}, out, delivered=False, total_s=70.0) is False
    assert (
        srv._incident_retry_allowed(
            {"client_retry_budget": 1}, out, delivered=False, total_s=70.0
        )
        is True
    )


def test_interrupted_without_lossless_failure_stays_terminal_pi_ai_error() -> None:
    srv = _load_agy_server()
    out = _interrupted_out(LEGACY_REQUEST_ID, with_failure=False)
    body = srv.Handler._error_body(out)
    assert isinstance(body, dict)
    assert body["code"] == 502, body  # legacy-инвариант AD-009
    assert "x_lossless_failure" not in body
    assert srv._incident_retry_allowed({}, out, delivered=False, total_s=70.0) is False
    assert (
        srv._incident_retry_allowed(
            {"client_retry_budget": 1}, out, delivered=False, total_s=70.0
        )
        is False
    )


def _post_progress_out() -> dict[str, object]:
    out = _interrupted_out(REQUEST_ID, with_failure=True)
    out.update(
        response_started=True,
        out_bytes=120,
        upstream_not_started=False,
        fail_stage="stream",
    )
    out["lossless_failure"] = {**_lossless_failure(), "had_progress": True}
    return out


def test_post_progress_lossless_failure_stays_terminal_pi_ai_error() -> None:
    srv = _load_agy_server()
    out = _post_progress_out()
    body = srv.Handler._error_body(out)
    assert isinstance(body, dict)
    assert body["code"] == 502, (
        body
    )  # AD-009: после прогресса остаётся терминальный PI_AI_ERROR
    meta = body["x_lossless_failure"]
    assert meta["pre_commit"] is False and meta["had_progress"] is True, body
    assert (
        srv._incident_retry_allowed(
            {"client_retry_budget": 1}, out, delivered=False, total_s=70.0
        )
        is False
    )


def test_failure_detail_kill_switch_off_restores_legacy_error_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    srv = _load_agy_server()
    monkeypatch.setenv("AGY_BRIDGE_LOSSLESS_FAILURE_DETAIL_ENABLED", "0")
    out = _interrupted_out(REQUEST_ID, with_failure=True)
    body = srv.Handler._error_body(out)
    assert isinstance(body, dict)
    assert body["code"] == 502, body
    assert "x_lossless_failure" not in body
    assert (
        srv._incident_retry_allowed(
            {"client_retry_budget": 1}, out, delivered=False, total_s=70.0
        )
        is False
    )


def _matrix_out(**kw: object) -> dict[str, object]:
    out = _interrupted_out(REQUEST_ID, with_failure=True)
    out.update(kw)
    return out


_VALID_BUDGET = {"client_retry_budget": 1}
_PRE = {}
_MATRIX = [
    ("valid", _PRE, _VALID_BUDGET, 70.0, False, True),
    ("no-budget", _PRE, {}, 70.0, False, False),
    ("zero-budget", _PRE, {"client_retry_budget": 0}, 70.0, False, False),
    ("exhausted", _PRE, _VALID_BUDGET, 0.0, False, False),
    ("delivered", _PRE, _VALID_BUDGET, 70.0, True, False),
    (
        "not-started-false",
        {"upstream_not_started": False},
        _VALID_BUDGET,
        70.0,
        False,
        False,
    ),
    ("tool-calls", {"tool_calls": [{"id": "c1"}]}, _VALID_BUDGET, 70.0, False, False),
    ("response-started", {"response_started": True}, _VALID_BUDGET, 70.0, False, False),
    ("out-bytes", {"out_bytes": 120}, _VALID_BUDGET, 70.0, False, False),
]


@pytest.mark.parametrize("case", _MATRIX, ids=[m[0] for m in _MATRIX])
def test_error_body_retryable_matches_incident_retry_allowed(
    case: tuple[str, dict[str, object], dict[str, object], float, bool, bool],
) -> None:
    _id, extra, ctx, total_s, delivered, expected = case
    srv = _load_agy_server()
    out = _matrix_out(**extra)
    allowed = srv._incident_retry_allowed(
        ctx, out, delivered=delivered, total_s=total_s
    )
    merged = out | ctx | {"req_budget_s": total_s, "delivered": delivered}
    body = srv.Handler._error_body(merged)
    assert isinstance(body, dict)
    assert body["retryable"] is allowed is expected, body
