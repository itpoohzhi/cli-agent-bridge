"""Тонкий мост `server.py` -> `core.lossless_failure_policy` (W3: wiring, observability).

BND-004: импорт только вниз (`core.*` + stdlib); без SQLite, `usage.jsonl`, новых файлов
телеметрии и без импорта `server.py`. Все решения принимает чистая политика ядра.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from core.error_taxonomy import (
    ClassifiedError,
    extract_upstream_error_meta,
    upstream_error_body,
)
from core.lossless_ack_policy import failure_detail_enabled, resolve_timeouts_snapshot
from core.lossless_delivery_policy import format_lossless_event
from core.lossless_failure_policy import (
    FailureClassifyContext,
    LosslessFailureFacts,
    classify_lossless_failure,
    extract_lossless_failure_facts,
    telemetry_fields,
)
from core.pre_turn_failure_policy import (
    PRE_TURN_STARTUP_REASON,
    detect_pre_turn_failure,
)
from core.replay_policy import (
    apply_budget_to_proof,
    build_replay_proof,
    calculate_retry_budget,
)
from core.runtime_env import flag_enabled
from core.transport_failure_classifier import classify_transport_failure
from core.transport_failure_contracts import FLAG_ENV_BY_FIELD, FailureKind

_TRANSPORT_CLASSIFIER_ENV = dict(FLAG_ENV_BY_FIELD)["transport_failure_classifier"]


def _is_transport_transient_error(err: object) -> bool:
    return classify_transport_failure(err).kind is FailureKind.NETWORK_TRANSIENT


_LOG_LOCK = threading.Lock()
_LOGGED_ATTR = "_lossless_failure_logged"


def _read_dynamic_cfg(config_path: Path | None) -> dict[str, object]:
    """Прочитать dynamic_config.json; любой сбой/не-dict -> `{}` (fail-closed)."""
    if config_path is None:
        return {}
    try:
        data = cast("object", json.loads(config_path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    return cast("dict[str, object]", data) if isinstance(data, dict) else {}


def _detail_on(config_path: Path | None) -> bool:
    return failure_detail_enabled(os.environ, _read_dynamic_cfg(config_path))


def _tool_calls_count(out: Mapping[str, object]) -> object:
    tc = out.get("tool_calls")
    return len(cast("list[object]", tc)) if isinstance(tc, (list, tuple)) else tc


@dataclass(frozen=True, slots=True)
class RetryGateInput:
    """Request-scoped retry gate inputs shared by retry check and error body."""

    ctx: Mapping[str, object] | None = None
    delivered: bool = False
    total_s: float | None = None


def classify_once(
    out: Mapping[str, object],
    config_path: Path | None = None,
    retry_input: RetryGateInput | None = None,
) -> tuple[ClassifiedError, dict[str, object] | None]:
    """Единый источник истины: bounded ReplayProof (proof × budget) -> классификация."""
    status, headers = extract_upstream_error_meta(out)
    ri = retry_input
    delivered = ri.delivered if ri is not None else bool(out.get("delivered", False))
    raw_budget = (
        ri.ctx.get("client_retry_budget")
        if (ri is not None and ri.ctx is not None)
        else out.get("client_retry_budget")
    )
    total_s = (
        ri.total_s
        if (ri is not None and ri.total_s is not None)
        else out.get("req_budget_s")
    )
    # Legacy fail-closed: build_replay_proof сам отвергает не-bool/не-int факты (`type(x) is ...`).
    proof = build_replay_proof(
        1 if delivered else 0,
        cast("bool", out.get("response_started")),
        cast("int", _tool_calls_count(out)),
        cast("str", out.get("fail_stage")),
        cast("bool", out.get("upstream_not_started")),
    )
    bounded = apply_budget_to_proof(proof, calculate_retry_budget(total_s, raw_budget))
    ctx_cls = FailureClassifyContext(
        raw_error=out.get("err"),
        status_code=status,
        headers=headers,
        request_id=out.get("request_id", ""),
        replay_proof=bounded,
        detail_enabled=_detail_on(config_path),
    )
    return classify_lossless_failure(extract_lossless_failure_facts(out), ctx_cls)


def incident_retry_allowed(
    ctx: Mapping[str, object],
    out: Mapping[str, object],
    delivered: bool,
    total_s: float,
    config_path: Path | None = None,
) -> bool:
    """Можно ли повторить инцидент: только pre-commit proof + бюджет клиента (AD-005, AD-009)."""
    classified, _ = classify_once(
        out, config_path, RetryGateInput(ctx, delivered, total_s)
    )
    return classified.retryable


def agy_error_body(
    out: Mapping[str, object],
    config_path: Path | None = None,
    retry_input: RetryGateInput | None = None,
) -> dict[str, object]:
    """Тело ошибки `agy_error`: структурное при наличии фактов, иначе legacy."""
    classified, x_meta = classify_once(out, config_path, retry_input)
    if x_meta is None:
        status, headers = extract_upstream_error_meta(out)
        return upstream_error_body(
            out.get("err"), out.get("request_id"), status, headers
        )
    body = classified.error_body()
    body["retryable"] = classified.retryable
    body["x_lossless_failure"] = x_meta
    body["_status"] = classified.http_status
    body["_headers"] = classified.response_headers()
    return body


def _resolve_req_id(run: object, req_id: str) -> str:
    opts = getattr(run, "_lossless_options", None)
    for cand in (
        req_id,
        getattr(run, "request_id", ""),
        getattr(run, "_request_id", ""),
        getattr(opts, "request_id", ""),
    ):
        if isinstance(cand, str) and cand:
            return cand
    return "unknown"


def emit_failure_telemetry(
    run: object,
    facts: LosslessFailureFacts,
    *,
    log_fn: Callable[[str], None] | None = None,
    req_id: str = "",
) -> bool:
    """Единственный идемпотентный писатель `delivery_result record=lossless_failure`."""
    with _LOG_LOCK:
        if getattr(run, _LOGGED_ATTR, False) is True:
            return False
        try:
            setattr(run, _LOGGED_ATTR, True)
        except (AttributeError, TypeError):
            return False
    sink = log_fn or getattr(getattr(run, "_lossless_options", None), "log_fn", None)
    if callable(sink):
        fields = telemetry_fields(facts, req_id=_resolve_req_id(run, req_id))
        _ = sink(format_lossless_event("delivery_result", fields))
    return True


def _failure_dict(facts: LosslessFailureFacts) -> dict[str, object]:
    return {
        "reason": facts.reason,
        "seq": facts.seq,
        "chunks_delivered": facts.chunks_delivered,
        "had_progress": facts.had_progress,
        "phase": facts.phase,
        "idle_window_s": facts.idle_window_s,
        "sliding_resets": facts.sliding_resets,
    }


def _proven_out_bytes(out: Mapping[str, object], run: object) -> int | None:
    """`out_bytes` только из `out` либо из подтверждённого жизненного цикла `run`.

    Текст `out` здесь не кодируется. Без источника -> `None` (fail-closed).
    """
    if "out_bytes" in out:
        return cast("int | None", out["out_bytes"])
    acc = cast("object", getattr(run, "_stdout_accum_bytes", None))
    reasoning = cast("object", getattr(run, "_reasoning_bytes", None))
    if (
        type(acc) is int
        and getattr(run, "got_event", None) is False
        and type(reasoning) is int
        and reasoning == 0
    ):
        return acc
    return None


def _existing_pre_turn_fact(out: Mapping[str, object]) -> bool | None:
    """`True` — идемпотентный валидный факт; `None` — факта нет; `False` — конфликт."""
    if "lossless_failure" not in out:
        return None
    existing = out["lossless_failure"]
    return (
        isinstance(existing, Mapping)
        and cast("Mapping[object, object]", existing).get("reason")
        == PRE_TURN_STARTUP_REASON
        and cast("Mapping[object, object]", existing).get("had_progress") is False
    )


def _prove_pre_turn(out: dict[str, object], run: object) -> bool:
    """Положительное pre-turn доказательство без мутации `out` до успеха."""
    if not flag_enabled(_TRANSPORT_CLASSIFIER_ENV):
        return False
    existing = _existing_pre_turn_fact(out)
    if existing is not None:
        return existing
    pre_turn = detect_pre_turn_failure(
        out,
        out_bytes=_proven_out_bytes(out, run),
        is_transport_error=_is_transport_transient_error,
        enabled=True,
    )
    if pre_turn is None:
        return False
    out["out_bytes"] = 0
    out["lossless_failure"] = {
        "reason": pre_turn.reason,
        "had_progress": pre_turn.had_progress,
    }
    return True


def attach_lossless_failure(
    out: dict[str, object],
    run: object,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, object]:
    """Прикрепить структурные факты провала доставки к терминальному `out` (+ телеметрия).

    Без зафиксированного `_lossless_result` (ACK/stdin фазы не достигались) это может быть
    стартовый сбой до первого хода модели: `detect_pre_turn_failure` даёт положительное
    доказательство только по фактам терминального `out`, никогда по имени агента.
    """
    if not out.get("state"):
        return out
    res = cast("object | None", getattr(run, "_lossless_result", None))
    if res is not None:
        if getattr(res, "ok", True) is not False:
            return out
        if "out_bytes" not in out:
            out["out_bytes"] = len(str(out.get("text") or "").encode("utf-8"))
    elif not _prove_pre_turn(out, run):
        return out
    facts = extract_lossless_failure_facts(out, result=res)
    if facts is None:
        return out
    out["lossless_failure"] = _failure_dict(facts)
    if facts.pre_commit:
        _ = out.setdefault("upstream_not_started", True)
        _ = out.setdefault("fail_stage", "pre_stream")
    _ = emit_failure_telemetry(
        run, facts, log_fn=log_fn, req_id=str(out.get("request_id") or "")
    )
    return out


def runtime_health_fields(config_path: Path | None) -> dict[str, object]:
    """Поле `/health.lossless_timeouts` (env > dynamic > default)."""
    snapshot = resolve_timeouts_snapshot(os.environ, _read_dynamic_cfg(config_path))
    return {"lossless_timeouts": snapshot}


def log_startup_timeouts(
    config_path: Path | None, log_fn: Callable[[str], None]
) -> dict[str, object]:
    """Одна строка старта с эффективными таймаутами (без секретов и текста промпта)."""
    snapshot = resolve_timeouts_snapshot(os.environ, _read_dynamic_cfg(config_path))
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    log_fn(f"agy_lossless_timeouts {payload}")
    return snapshot
