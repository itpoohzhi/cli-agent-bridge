"""Санитизированные фикстуры инцидентов DeepSeek V4.1 Flash (0 I/O, 0 секретов)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TypedDict, Unpack

INCIDENT1_REQUEST_ID = "req_80bf1bdec8646f4b"
DEEPSEEK_FLASH_MODEL = "deepseek-v4.1-flash"
COMPACTION_ALIAS, VISION_MODEL = "compaction-resilient", "vision-standard"
IMAGE_OMISSION_PLACEHOLDER = "[image omitted during compaction]"
SANITIZED_IMAGE_URL = "https://example.invalid/assets/synthetic-chart.png"
DEEPSEEK_CONTEXT_WINDOW, DEEPSEEK_OUTPUT_CAP = 1_000_000, 384_000  # reserve opencode-go
OPENKODO_PRIMARY_OUTPUT_CAP = 65_536  # primary openkodo (upstream 1214)
COMPACTION_OUTPUT_DEFAULT, DEFAULT_SAFETY_MARGIN = 65_536, 65_536
SYNTHETIC_709S_TOTAL_S = 709.0
_UNSET: object = object()
_LEGACY_SCHEMA_SPEC = "request_id VARCHAR, ts_epoch DOUBLE, ts_iso VARCHAR, client_ip VARCHAR, client_port INTEGER, user_agent VARCHAR, subagent_id VARCHAR, subagent_role VARCHAR, client_kind VARCHAR, auth_mode VARCHAR, http_method VARCHAR, endpoint VARCHAR, model VARCHAR, backend_id VARCHAR, route_mode VARCHAR, outbound_target VARCHAR, egress_proxy VARCHAR, stream BOOLEAN, status_code INTEGER, error_type VARCHAR, queue_ms DOUBLE, ttfb_ms DOUBLE, total_ms DOUBLE, stream_chunks INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER, cached_tokens INTEGER, total_tokens INTEGER, response_bytes BIGINT, reasoning_tokens INTEGER, usage_present BOOLEAN, usage_source VARCHAR, usage_missing_reason VARCHAR, cache_creation_tokens INTEGER, turn_id VARCHAR, canon_version VARCHAR, history_digest_prefix VARCHAR, fallback_count INTEGER, retry_count INTEGER, hash_mismatch_count INTEGER, bridge_source VARCHAR, effort VARCHAR, account_id VARCHAR, plan VARCHAR, total_credits DOUBLE"
LEGACY_TELEMETRY_COLUMNS: tuple[tuple[str, str], ...] = tuple(
    (n, t) for n, t in (p.split() for p in _LEGACY_SCHEMA_SPEC.split(", "))
)


@dataclass(frozen=True, slots=True)
class BudgetScenario:
    """Сценарий расчёта output budget и локального admission (AD-001)."""

    name: str
    payload: dict[str, object]
    input_upper_bound: int | None
    expected_output_limit: int | None
    expected_error_code: str | None = None
    context_window: int = DEEPSEEK_CONTEXT_WINDOW
    route_output_cap: int = DEEPSEEK_OUTPUT_CAP
    bound_provenance: str = "exact"
    safety_margin: int = DEFAULT_SAFETY_MARGIN
    is_compaction: bool = False


@dataclass(frozen=True, slots=True)
class FallbackRouteSpec:
    """Описание primary/fallback маршрута для проверки паритета бюджета."""

    route_id: str
    context_window: int
    route_output_cap: int
    output_field: str


@dataclass(frozen=True, slots=True)
class MultimodalScenario:
    """Сценарий мультимодального входа для compaction-resilient и vision (AD-005)."""

    name: str
    alias: str
    payload: dict[str, object]
    image_count: int
    expected_naive_tokens_min: int
    strip_images: bool
    expected_text_overflow: bool
    candidate_context_window: int = DEEPSEEK_CONTEXT_WINDOW


@dataclass(frozen=True, slots=True)
class TerminalStreamScenario:
    """Сценарий классификации SSE-потока и безопасности replay (AD-002/AD-003)."""

    name: str
    chunks: tuple[dict[str, object], ...]
    expected_outcome: str
    expected_useful_output: bool
    expected_replay_safe: bool
    expected_finish_reason: str | None
    expected_slot_penalty: bool = False
    expected_completion_tokens: int | None = None
    expected_reasoning_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class LivenessTimelineEvent:
    """Синтетическое событие шкалы liveness без реального sleep (L-LIVE/v1)."""

    at_s: float
    kind: str
    payload_bytes: int
    is_upstream_progress: bool


def make_synthetic_data_uri(payload_bytes: int = 317_250) -> str:
    """Синтетический data URI без бинарных секретов с точным размером base64."""
    if payload_bytes <= 0:
        raise ValueError("payload_bytes must be positive")
    groups, rem = divmod(payload_bytes, 3)
    suffix = "" if rem == 0 else ("AA==" if rem == 1 else "AAA=")
    return f"data:image/png;base64,{'A' * (groups * 4)}{suffix}"


def make_budget_incident_payload(
    *,
    max_tokens: object = _UNSET,
    max_completion_tokens: object = _UNSET,
    model: str = DEEPSEEK_FLASH_MODEL,
    reasoning_effort: str = "high",
) -> dict[str, object]:
    """req_80bf1bdec8646f4b-образный запрос с настраиваемыми алиасами лимита."""
    msgs: list[dict[str, object]] = [
        {"role": "system", "content": "Synthetic coder system prompt."},
        {"role": "user", "content": "Reproduce DeepSeek Flash budget contract."},
    ]
    pl: dict[str, object] = {"model": model, "stream": True, "messages": msgs}
    pl["reasoning_effort"] = reasoning_effort
    pl["metadata"] = {"request_id": INCIDENT1_REQUEST_ID}
    if max_tokens is not _UNSET:
        pl["max_tokens"] = max_tokens
    if max_completion_tokens is not _UNSET:
        pl["max_completion_tokens"] = max_completion_tokens
    return pl


def budget_scenarios() -> tuple[BudgetScenario, ...]:
    """Матрица бюджетных сценариев: omitted, null, lower, pressure, reject, compact."""
    p, b, cap = make_budget_incident_payload, BudgetScenario, DEEPSEEK_OUTPUT_CAP
    null_pl = p(max_tokens=None, max_completion_tokens=None)
    comp_payload = p(model=COMPACTION_ALIAS)
    comp = b("compaction_alias_output_default", comp_payload, 120_000, 65_536)
    err = "context_budget_exhausted"
    return (
        b("incident1_omitted_limits", p(), 9_914, cap),
        b("explicit_null_limits", null_pl, 9_914, cap),
        b("explicit_lower_limit_preserved", p(max_tokens=1024), 9_914, 1024),
        b("pressure_near_context_clamps_default", p(), 700_000, 234_464),
        b("context_exhausted_local_reject", p(), 950_000, None, err),
        replace(comp, is_compaction=True),
    )


def make_fallback_parity_routes() -> tuple[FallbackRouteSpec, ...]:
    """Primary, reserve и узкий fallback для проверки паритета адаптации бюджета."""
    cw, cap, r = DEEPSEEK_CONTEXT_WINDOW, DEEPSEEK_OUTPUT_CAP, FallbackRouteSpec
    return (
        r("primary-openkodo", cw, OPENKODO_PRIMARY_OUTPUT_CAP, "max_tokens"),
        r("reserve-opencode-go", cw, cap, "max_tokens"),
        r("fallback-secondary", 262_144, 65_536, "max_completion_tokens"),
    )


def make_multimodal_compaction_payload(
    image_count: int,
    *,
    payload_bytes: int = 317_250,
    alias: str = COMPACTION_ALIAS,
    extra_text_chars: int = 24_000,
) -> dict[str, object]:
    """Синтетический payload с user + tool-result изображениями и историей."""
    uri = make_synthetic_data_uri(payload_bytes) if image_count > 0 else ""
    b64 = uri.split(",", 1)[1] if uri else ""
    user_b: list[dict[str, object]] = [{"type": "text", "text": "h" * extra_text_chars}]
    tool_b: list[dict[str, object]] = [{"type": "text", "text": "tool caption"}]
    for idx in range(image_count):
        src = dict(type="base64", media_type="image/png", data=b64)
        variants: tuple[dict[str, object], ...] = (
            {"type": "image_url", "image_url": {"url": uri}},
            {"type": "input_image", "image_url": uri},
            {"type": "image", "source": src},
        )
        (tool_b if idx % 4 == 3 else user_b).append(variants[idx % 3])
    if image_count > 0:
        user_b.append({"type": "image_url", "image_url": {"url": SANITIZED_IMAGE_URL}})
    msgs: list[dict[str, object]] = [
        {"role": "system", "content": "Summarize conversation history faithfully."},
        {"role": "user", "content": user_b},
        {"role": "tool", "tool_call_id": "call_synth_01", "content": tool_b},
    ]
    return {"model": alias, "stream": False, "messages": msgs}


def multimodal_scenarios() -> tuple[MultimodalScenario, ...]:
    """12/31 изображений (раздутие chars/3 до 1.69M-3.17M), vision и text overflow."""
    m, ms = make_multimodal_compaction_payload, MultimodalScenario
    ca, vm = COMPACTION_ALIAS, VISION_MODEL
    p12, p31 = m(12, payload_bytes=317_250), m(31, payload_bytes=230_250)
    pvis = m(2, payload_bytes=1_200, alias=vm, extra_text_chars=512)
    povf = m(0, extra_text_chars=3_600_000)
    return (
        ms("compaction_12_images_synthetic", ca, p12, 13, 1_690_000, True, False),
        ms("compaction_31_images_synthetic", ca, p31, 32, 3_170_000, True, False),
        ms("vision_route_preserves_images", vm, pvis, 3, 500, False, False),
        ms("text_only_real_overflow", ca, povf, 0, 1_200_000, True, True),
    )


class SseChunkFields(TypedDict, total=False):
    content: str | None
    reasoning: str | None
    tool_calls: list[dict[str, object]] | None
    finish_reason: str | None
    usage: dict[str, object] | None


def make_sse_chunk(**fields: Unpack[SseChunkFields]) -> dict[str, object]:
    """OpenAI-совместимый SSE-чанк для воспроизведения терминальных исходов."""
    raw = {
        "content": fields.get("content"),
        "reasoning_content": fields.get("reasoning"),
        "tool_calls": fields.get("tool_calls"),
    }
    delta: dict[str, object] = {k: v for k, v in raw.items() if v is not None}
    ch: dict[str, object] = {"index": 0, "delta": delta, "finish_reason": fields.get("finish_reason")}
    chunk: dict[str, object] = {"id": "chatcmpl-synth", "choices": [ch]}
    if (usage := fields.get("usage")) is not None:
        chunk["usage"] = usage
    return chunk


def terminal_stream_scenarios() -> tuple[TerminalStreamScenario, ...]:
    """SSE-сценарии: reasoning 65536 length, filter, tool_calls, partial, unknown."""
    c, ts = make_sse_chunk, TerminalStreamScenario
    u65: dict[str, object] = {"prompt_tokens": 9_914, "completion_tokens": 65_536}
    u65["total_tokens"] = 75_450
    u65["completion_tokens_details"] = {"reasoning_tokens": 65_536}
    f1: dict[str, object] = {"name": "read_file", "arguments": '{"path":"a.py"}'}
    f2: dict[str, object] = {"name": "write_file", "arguments": '{"path":"b'}
    t1: dict[str, object] = dict(index=0, id="c1", type="function", function=f1)
    t2: dict[str, object] = dict(index=0, id="c2", type="function", function=f2)
    r65 = (c(reasoning="trace"), c(content="", finish_reason="length", usage=u65))
    ok = (c(tool_calls=[t1]), c(finish_reason="tool_calls"))
    bad, uk = (c(tool_calls=[t2]),), (c(reasoning="thought"),)
    cf_s, rf_s, tc_s = "content_filter", "response_filter", "tool_calls"
    cf, rf = (c(content="", finish_reason=cf_s),), (c(content="", finish_reason=rf_s),)
    name = "reasoning_only_65536_length"
    ex = ts(name, r65, "reasoning_budget_exhausted", False, True, "length")
    n = 65_536
    ex = replace(ex, expected_completion_tokens=n, expected_reasoning_tokens=n)
    pt_s, uk_s = "partial_tool_abort", "reasoning_only_no_answer"
    return (
        ex,
        ts("content_filter_terminal", cf, cf_s, False, False, cf_s),
        ts("response_filter_terminal", rf, rf_s, False, False, rf_s),
        ts("valid_tool_calls_only", ok, "success_tool_only", True, False, tc_s),
        ts("partial_tool_fragment_abort", bad, pt_s, False, False, None),
        ts("reasoning_only_unknown_finish", uk, uk_s, False, True, None),
    )


def synthetic_709s_liveness_timeline() -> tuple[LivenessTimelineEvent, ...]:
    """709s реального прогресса reasoning + keepalive-комментарии моста (L-LIVE/v1)."""
    rows = (
        (0.2, "headers", 64, False),
        (10.0, "reasoning_delta", 256, True),
        (15.0, "keepalive", 13, False),
        (120.0, "reasoning_delta", 512, True),
        (300.0, "reasoning_delta", 512, True),
        (500.0, "keepalive", 13, False),
        (708.929, "reasoning_delta", 128, True),
        (SYNTHETIC_709S_TOTAL_S, "terminal", 96, True),
    )
    return tuple(LivenessTimelineEvent(*r) for r in rows)


def keepalive_only_stall_timeline() -> tuple[LivenessTimelineEvent, ...]:
    """Только keepalive-события моста без реального прогресса upstream."""
    ev = LivenessTimelineEvent
    return tuple(ev(float(s), "keepalive", 13, False) for s in (15, 30, 45, 60, 75))


def legacy_telemetry_ddl() -> str:
    """DDL таблицы bridge_requests до добавления nullable finish_reason."""
    return f"CREATE TABLE bridge_requests ({_LEGACY_SCHEMA_SPEC})"


def fresh_telemetry_ddl() -> str:
    """DDL новой таблицы bridge_requests с nullable finish_reason VARCHAR (AD-004)."""
    spec = _LEGACY_SCHEMA_SPEC
    return f"CREATE TABLE bridge_requests ({spec}, finish_reason VARCHAR)"


def historical_incident1_telemetry_record() -> dict[str, object]:
    """Историческая запись req_80bf1bdec8646f4b без finish_reason (нельзя подделывать)."""
    keys = "request_id ts_epoch ts_iso model route_mode backend_id stream status_code total_ms prompt_tokens completion_tokens cached_tokens reasoning_tokens total_tokens usage_present cache_creation_tokens usage_missing_reason".split()
    values: list[object] = [INCIDENT1_REQUEST_ID, 1766052000.0, "2025-12-18T10:00:00Z"]
    values += [DEEPSEEK_FLASH_MODEL, "opencode-go", "opencode-go-synth"]
    values += [True, 200, 708_929.0, 9_914, 65_536, 0, 65_536]
    values += [75_450, True, 0, None]
    return dict(zip(keys, values, strict=True))


def new_telemetry_record(
    *, finish_reason: str | None = "length", request_id: str = "req_new_flash_0001"
) -> dict[str, object]:
    """Новая запись телеметрии с фактическим finish_reason (или None)."""
    rec = historical_incident1_telemetry_record()
    rec["request_id"], rec["finish_reason"] = request_id, finish_reason
    return rec
