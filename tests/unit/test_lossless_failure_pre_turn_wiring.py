"""`attach_lossless_failure` without `_lossless_result`: pre-turn startup proof wiring.

`bridges/agy-bridge/server.py` is never imported here; only the thin `agy_runtime`
facade (BND-004) + pure `core.*` policy. No CLI subprocess is spawned: the terminal
`out` facts of a pre-turn startup failure are constructed directly, exactly as
`bridges/agy-bridge/server.py`'s `state()`/`finish()` would build them.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AGY_DIR = REPO_ROOT / "bridges" / "agy-bridge"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(AGY_DIR) not in sys.path:
    sys.path.append(str(AGY_DIR))

from agy_runtime import lossless_failure_bridge  # noqa: E402

ENV_CLASSIFIER = "BRIDGE_TRANSPORT_FAILURE_CLASSIFIER_ENABLED"
ENV_DETAIL = "AGY_BRIDGE_LOSSLESS_FAILURE_DETAIL_ENABLED"
USERINFO_EOF = (
    'Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": EOF'
)


def _pre_turn_out() -> dict[str, object]:
    return {
        "state": "agy_error",
        "rc": 1,
        "text": "",
        "reasoning": "",
        "result": {},
        "num_turns": None,
        "tool_events": 0,
        "tool_calls": [],
        "response_started": False,
        "err": USERINFO_EOF,
        "request_id": "req_pre_turn",
    }


def _run_without_lossless_result() -> SimpleNamespace:
    """Как реальный `Run` (`server.py`): до первого события stdout пуст."""
    return SimpleNamespace(
        request_id="req_pre_turn",
        got_event=False,
        _stdout_accum_bytes=0,
        _reasoning_bytes=0,
    )


def _sub_dict(out: dict[str, object], key: str) -> dict[str, object]:
    node = out.get(key)
    assert isinstance(node, dict), out
    return node


@pytest.fixture(autouse=True)
def _reset_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_DETAIL, raising=False)


def test_pre_turn_eof_sets_precommit_facts_and_telemetry_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")
    logs: list[str] = []
    out = _pre_turn_out()
    run = _run_without_lossless_result()
    first = lossless_failure_bridge.attach_lossless_failure(out, run, logs.append)
    assert first["upstream_not_started"] is True
    assert first["fail_stage"] == "pre_stream"
    assert first["out_bytes"] == 0
    assert _sub_dict(first, "lossless_failure")["reason"] == "pre_turn_startup_failed"
    lines = [ln for ln in logs if "record=lossless_failure" in ln]
    assert len(lines) == 1 and "reason=pre_turn_startup_failed" in lines[0]
    # Idempotent: attach again does not re-emit telemetry or change the facts.
    _ = lossless_failure_bridge.attach_lossless_failure(first, run, logs.append)
    assert len([ln for ln in logs if "record=lossless_failure" in ln]) == 1


def test_pre_turn_eof_kill_switch_off_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "false")
    out = _pre_turn_out()
    run = _run_without_lossless_result()
    result = lossless_failure_bridge.attach_lossless_failure(out, run, lambda _s: None)
    assert "upstream_not_started" not in result
    assert "lossless_failure" not in result


@pytest.mark.parametrize(
    "err",
    ["401 Unauthorized", "403 Forbidden", "PERMISSION_DENIED: not eligible"],
)
def test_pre_turn_fatal_auth_errors_never_get_precommit_proof(
    monkeypatch: pytest.MonkeyPatch, err: str
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")
    out = _pre_turn_out()
    out["err"] = err
    run = _run_without_lossless_result()
    result = lossless_failure_bridge.attach_lossless_failure(out, run, lambda _s: None)
    assert "upstream_not_started" not in result
    assert "lossless_failure" not in result


def test_pre_turn_classify_once_body_is_502_with_budget_gated_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")
    out = _pre_turn_out()
    run = _run_without_lossless_result()
    out = lossless_failure_bridge.attach_lossless_failure(out, run, lambda _s: None)
    no_budget = lossless_failure_bridge.agy_error_body(
        dict(out, client_retry_budget=0, req_budget_s=600.0)
    )
    assert no_budget["_status"] == 502
    assert no_budget["retryable"] is False
    assert _sub_dict(no_budget, "x_lossless_failure")["pre_commit"] is True
    assert _sub_dict(no_budget, "x_lossless_failure")["out_bytes"] == 0
    with_budget = lossless_failure_bridge.agy_error_body(
        dict(out, client_retry_budget=1, req_budget_s=600.0)
    )
    assert with_budget["_status"] == 502
    assert with_budget["retryable"] is True


def test_pre_turn_response_already_started_is_not_a_pre_turn_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")
    out = _pre_turn_out()
    out["response_started"] = True
    out["text"] = "partial"
    run = _run_without_lossless_result()
    result = lossless_failure_bridge.attach_lossless_failure(out, run, lambda _s: None)
    assert "lossless_failure" not in result


def test_successful_run_without_lossless_result_is_unaffected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")
    out = {
        "state": "done",
        "rc": 0,
        "text": "Готово",
        "reasoning": "",
        "result": {"status": "SUCCESS"},
        "num_turns": 1,
        "tool_events": 0,
        "tool_calls": [],
        "response_started": True,
        "err": "",
        "request_id": "req_ok",
    }
    run = _run_without_lossless_result()
    result = lossless_failure_bridge.attach_lossless_failure(out, run, lambda _s: None)
    assert "lossless_failure" not in result
    assert "upstream_not_started" not in result


def test_res_none_without_proven_source_leaves_out_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")
    out = _pre_turn_out()
    before = dict(out)
    result = lossless_failure_bridge.attach_lossless_failure(
        out, SimpleNamespace(), lambda _s: None
    )
    assert result == before
    assert "out_bytes" not in result and "pre_commit" not in str(result)


def test_res_none_kill_switch_off_does_not_mutate_out_even_with_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "0")
    for text in ("", "partial"):
        out = _pre_turn_out()
        out["text"] = text
        before = dict(out)
        result = lossless_failure_bridge.attach_lossless_failure(
            out, _run_without_lossless_result(), lambda _s: None
        )
        assert result == before


@pytest.mark.parametrize("field", ["text", "reasoning"])
def test_res_none_nonempty_output_is_rejected_without_encoding_text(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")

    class _Exploding(str):
        def encode(self, *args: object, **kwargs: object) -> bytes:
            raise AssertionError("text must not be encoded on the res-is-None path")

    out = _pre_turn_out()
    out[field] = _Exploding("partial")
    result = lossless_failure_bridge.attach_lossless_failure(
        out, _run_without_lossless_result(), lambda _s: None
    )
    assert "lossless_failure" not in result and "out_bytes" not in result


@pytest.mark.parametrize(
    "run",
    [
        SimpleNamespace(got_event=True, _stdout_accum_bytes=0, _reasoning_bytes=0),
        SimpleNamespace(got_event=False, _stdout_accum_bytes=5, _reasoning_bytes=0),
        SimpleNamespace(got_event=False, _stdout_accum_bytes=0, _reasoning_bytes=3),
        SimpleNamespace(got_event=False, _stdout_accum_bytes=False, _reasoning_bytes=0),
    ],
)
def test_res_none_unproven_run_lifecycle_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch, run: SimpleNamespace
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")
    result = lossless_failure_bridge.attach_lossless_failure(
        _pre_turn_out(), run, lambda _s: None
    )
    assert "lossless_failure" not in result and "out_bytes" not in result


@pytest.mark.parametrize(
    "existing",
    [
        {"reason": "pre_turn_startup_failed", "had_progress": True},
        {"reason": "something_else", "had_progress": False},
        {"had_progress": False},
        "pre_turn_startup_failed",
        ["pre_turn_startup_failed"],
        None,
    ],
)
def test_existing_conflicting_lossless_failure_is_never_overwritten(
    monkeypatch: pytest.MonkeyPatch, existing: object
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")
    out = _pre_turn_out()
    out["lossless_failure"] = existing
    result = lossless_failure_bridge.attach_lossless_failure(
        out, _run_without_lossless_result(), lambda _s: None
    )
    assert result["lossless_failure"] == existing
    assert "x_lossless_failure" not in result
    assert "upstream_not_started" not in result


def test_existing_valid_pre_turn_fact_is_idempotent_and_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_CLASSIFIER, "true")
    out = _pre_turn_out()
    out["lossless_failure"] = {
        "reason": "pre_turn_startup_failed",
        "had_progress": False,
        "phase": "A",
    }
    result = lossless_failure_bridge.attach_lossless_failure(
        out, _run_without_lossless_result(), lambda _s: None
    )
    assert result["upstream_not_started"] is True
    assert _sub_dict(result, "lossless_failure")["reason"] == "pre_turn_startup_failed"
    assert _sub_dict(result, "lossless_failure")["had_progress"] is False
