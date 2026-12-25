"""Селектируемые контрактные тесты DeepSeek V4.1 Flash (W0 red repros, AD-001..AD-009)."""

from __future__ import annotations

import copy
import importlib
import json
import sqlite3
from collections.abc import Callable, Sequence
from typing import cast

import pytest

from tests import flash_incident_fixtures as fx

_SECRET_MARKERS = ("sk-", "Bearer ", "AIza", "ghp_", "xoxb-")


def _attr(obj: object, name: str, default: object = None) -> object:
    """Безопасное чтение атрибута будущего W1/W2 результата без Any."""
    return cast(object, getattr(obj, name, default))


def _require_callable(module_name: str, symbol: str) -> Callable[..., object]:
    """Ленивый импорт контракта W1/W2 без skip и без падения --collect-only."""
    module = importlib.import_module(module_name)
    assert hasattr(module, symbol), f"{module_name}.{symbol} is not implemented"
    target = _attr(module, symbol)
    assert callable(target), f"{module_name}.{symbol} must be callable"
    return target


def _naive_chars_tokens(payload: dict[str, object]) -> int:
    return len(json.dumps(payload, ensure_ascii=False)) // 3


def test_flash_incident_fixtures_sanitized_and_deterministic() -> None:
    """Санитизация фикстур W0: нет секретов, воспроизводимое раздутие chars/3 и 709s."""
    for sc in fx.multimodal_scenarios():
        assert _naive_chars_tokens(sc.payload) >= sc.expected_naive_tokens_min, sc.name
        wire = json.dumps(sc.payload, ensure_ascii=False)
        assert all(marker not in wire for marker in _SECRET_MARKERS)
    timeline = fx.synthetic_709s_liveness_timeline()
    assert timeline[-1].at_s == fx.SYNTHETIC_709S_TOTAL_S
    assert any(
        ev.kind == "keepalive" and not ev.is_upstream_progress for ev in timeline
    )
    assert all(not ev.is_upstream_progress for ev in fx.keepalive_only_stall_timeline())
    hist = fx.historical_incident1_telemetry_record()
    assert hist["request_id"] == fx.INCIDENT1_REQUEST_ID and "finish_reason" not in hist
    assert "finish_reason VARCHAR" in fx.fresh_telemetry_ddl()
    assert "finish_reason" not in fx.legacy_telemetry_ddl()


def test_budget_incident1_missing_null_and_lower_limit_contract() -> None:
    """AD-001: omitted/null -> route cap, lower limit сохранён, overflow -> reject."""
    resolve = _require_callable("core.output_budget_policy", "resolve_output_budget")
    for sc in fx.budget_scenarios():
        res = resolve(
            sc.payload,
            context_window=sc.context_window,
            route_output_cap=sc.route_output_cap,
            input_upper_bound=sc.input_upper_bound,
            bound_provenance=sc.bound_provenance,
            safety_margin=sc.safety_margin,
            is_compaction=sc.is_compaction,
        )
        assert _attr(res, "error_code") == sc.expected_error_code, sc.name
        assert _attr(res, "effective_output_limit") == sc.expected_output_limit, sc.name


def test_budget_fallback_parity_and_idempotence_contract() -> None:
    """AD-001: адаптация primary/fallback идемпотентна и не мутирует исходный request."""
    resolve = _require_callable("core.output_budget_policy", "resolve_output_budget")
    original = fx.make_budget_incident_payload()
    snapshot = copy.deepcopy(original)
    for route in fx.make_fallback_parity_routes():
        kw: dict[str, object] = {
            "context_window": route.context_window,
            "route_output_cap": route.route_output_cap,
            "input_upper_bound": 9_914,
            "bound_provenance": "exact",
        }
        first, second = resolve(original, **kw), resolve(original, **kw)
        assert first == second
        assert _attr(first, "effective_output_limit") == route.route_output_cap
    assert original == snapshot


def test_budget_unknown_input_bound_does_not_blindly_inject_cap_contract() -> None:
    """AD-001/F-007: при unknown provenance нельзя вслепую инжектировать 384000."""
    resolve = _require_callable("core.output_budget_policy", "resolve_output_budget")
    res = resolve(
        fx.make_budget_incident_payload(),
        context_window=fx.DEEPSEEK_CONTEXT_WINDOW,
        route_output_cap=fx.DEEPSEEK_OUTPUT_CAP,
        input_upper_bound=None,
        bound_provenance="unknown",
    )
    assert _attr(res, "effective_output_limit") != fx.DEEPSEEK_OUTPUT_CAP


def test_multimodal_compaction_12_and_31_images_structural_accounting() -> None:
    """AD-005/QA-005: 12/31 base64-изображений не раздувают токены и заменяются."""
    prepare = _require_callable(
        "core.multimodal_input_policy", "prepare_multimodal_compaction_request"
    )
    for sc in fx.multimodal_scenarios():
        if sc.alias != fx.COMPACTION_ALIAS or sc.expected_text_overflow:
            continue
        original = copy.deepcopy(sc.payload)
        res = prepare(sc.payload, alias=sc.alias, strip_images=sc.strip_images)
        assert sc.payload == original
        wire = json.dumps(_attr(res, "payload", res), ensure_ascii=False)
        assert fx.IMAGE_OMISSION_PLACEHOLDER in wire
        assert (
            "data:image/png;base64," not in wire and fx.SANITIZED_IMAGE_URL not in wire
        )
        assert _attr(res, "image_count", 0) == sc.image_count
        est = _attr(res, "estimated_input_tokens", sc.candidate_context_window)
        assert isinstance(est, int) and est < sc.candidate_context_window


def test_multimodal_vision_preserves_images_and_real_text_overflow_fails() -> None:
    """AD-005: обычный vision-маршрут сохраняет картинки, реальный text overflow падает."""
    prepare = _require_callable(
        "core.multimodal_input_policy", "prepare_multimodal_compaction_request"
    )
    by_name = {sc.name: sc for sc in fx.multimodal_scenarios()}
    vis = by_name["vision_route_preserves_images"]
    vis_res = prepare(vis.payload, alias=vis.alias, strip_images=vis.strip_images)
    vis_wire = json.dumps(_attr(vis_res, "payload", vis_res), ensure_ascii=False)
    assert (
        fx.IMAGE_OMISSION_PLACEHOLDER not in vis_wire
        and "data:image/png;base64," in vis_wire
    )
    ovf = by_name["text_only_real_overflow"]
    ovf_res = prepare(ovf.payload, alias=ovf.alias, strip_images=ovf.strip_images)
    est = _attr(ovf_res, "estimated_input_tokens", 0)
    assert isinstance(est, int) and est > ovf.candidate_context_window


def test_multimodal_fallback_admission_separates_local_rejections_from_quota() -> None:
    """CD-006: локальные исключения кандидатов отделяются от сетевых попыток и квот."""
    build = _require_callable(
        "core.fallback_admission", "build_fallback_admission_report"
    )
    report = build(
        alias=fx.COMPACTION_ALIAS,
        candidate_rejections=(
            {"candidate": "claude-p", "reason": "context_overflow", "local": True},
        ),
        network_attempts=0,
        estimate_provenance="structural",
    )
    rejections = _attr(report, "candidate_rejections", ())
    assert _attr(report, "network_attempts", -1) == 0
    assert isinstance(rejections, Sequence) and len(rejections) == 1
    assert _attr(report, "is_quota_exhaustion", True) is False


def test_terminal_reasoning_65536_length_exhaustion_and_filter_contract() -> None:
    """AD-002/AD-003: reasoning-only 65536 length -> exhaustion без penalty; filter != empty."""
    classify = _require_callable(
        "core.turn_terminal_facts", "classify_turn_terminal_outcome"
    )
    by_name = {sc.name: sc for sc in fx.terminal_stream_scenarios()}
    keys = (
        "reasoning_only_65536_length",
        "content_filter_terminal",
        "response_filter_terminal",
        "reasoning_only_unknown_finish",
    )
    for key in keys:
        sc = by_name[key]
        facts = classify(sc.chunks)
        assert _attr(facts, "outcome") == sc.expected_outcome, key
        assert _attr(facts, "useful_output_seen") is sc.expected_useful_output, key
        assert _attr(facts, "replay_safe") is sc.expected_replay_safe, key
        assert _attr(facts, "slot_penalty") is sc.expected_slot_penalty, key
        assert _attr(facts, "finish_reason") == sc.expected_finish_reason, key
        if sc.expected_reasoning_tokens is None:
            assert _attr(facts, "reasoning_tokens") is None, key


def test_terminal_valid_tool_calls_vs_partial_tool_fragment_replay_safety() -> None:
    """QA-003: валидный tool_calls-ответ успешен, частичный фрагмент запрещает replay."""
    classify = _require_callable(
        "core.turn_terminal_facts", "classify_turn_terminal_outcome"
    )
    by_name = {sc.name: sc for sc in fx.terminal_stream_scenarios()}
    ok_sc, bad_sc = (
        by_name["valid_tool_calls_only"],
        by_name["partial_tool_fragment_abort"],
    )
    ok_facts, bad_facts = classify(ok_sc.chunks), classify(bad_sc.chunks)
    assert _attr(ok_facts, "outcome") == ok_sc.expected_outcome
    assert _attr(ok_facts, "useful_output_seen") is True
    assert _attr(bad_facts, "useful_output_seen") is False
    assert _attr(bad_facts, "replay_safe") is False


def test_terminal_liveness_709s_progress_vs_keepalive_only_contract() -> None:
    """L-LIVE/v1/QA-002: 709s реального прогресса выживает, keepalive не сбрасывает idle."""
    eval_live = _require_callable(
        "core.turn_terminal_facts", "evaluate_stream_liveness"
    )
    alive = eval_live(fx.synthetic_709s_liveness_timeline(), idle_timeout_s=300.0)
    assert _attr(alive, "survived") is True
    assert _attr(alive, "last_upstream_progress_s", 0.0) == pytest.approx(
        fx.SYNTHETIC_709S_TOTAL_S
    )
    stalled = eval_live(fx.keepalive_only_stall_timeline(), idle_timeout_s=30.0)
    assert _attr(stalled, "survived") is False
    assert _attr(stalled, "last_upstream_progress_s") is None


def test_telemetry_usage_schema_and_manifest_finish_reason_contract() -> None:
    """AD-004: nullable finish_reason в V2 optional и manifest без слома 18 legacy-полей."""
    from core import telemetry_contracts, usage_schema

    assert "finish_reason" not in usage_schema.USAGE_LOG_FIELDS
    assert len(usage_schema.USAGE_LOG_FIELDS) == 18
    assert "finish_reason" in usage_schema.USAGE_LOG_V2_OPTIONAL_FIELDS
    assert "finish_reason" in telemetry_contracts.BRIDGE_REQUESTS_SCHEMA_MANIFEST
    norm = usage_schema.normalize_usage_record_aliases(
        fx.historical_incident1_telemetry_record()
    )
    assert norm.get("finish_reason") is None


def test_telemetry_usage_log_preserves_null_and_actual_finish_reason() -> None:
    """AD-004/QA-004: историческая запись -> finish_reason=None, новая -> фактическое значение."""
    from core import usage_log

    legacy_out = usage_log.row_to_usage_record(
        fx.historical_incident1_telemetry_record()
    )
    assert legacy_out.get("finish_reason") is None
    new_out = usage_log.row_to_usage_record(
        fx.new_telemetry_record(finish_reason="length")
    )
    assert new_out.get("finish_reason") == "length"
    assert "reasoning_content" not in new_out


def test_telemetry_duckdb_legacy_migration_and_sql_columns_contract() -> None:
    """AD-004: fresh/legacy миграция идемпотентна, исторический finish_reason остаётся NULL."""
    from core import telemetry_backend, telemetry_sql

    assert "finish_reason" in telemetry_sql.NAMES
    assert ("finish_reason", "VARCHAR") in telemetry_sql.MIGRATION_COLUMNS
    con = sqlite3.connect(":memory:")
    try:
        _ = con.execute(fx.legacy_telemetry_ddl())
        cols = [name for name, _ in fx.LEGACY_TELEMETRY_COLUMNS]
        hist = fx.historical_incident1_telemetry_record()
        marks = ", ".join("?" * len(cols))
        _ = con.execute(
            f"INSERT INTO bridge_requests ({', '.join(cols)}) VALUES ({marks})",
            tuple(hist.get(col) for col in cols),
        )
        telemetry_backend.migrate_legacy_schema(con, "sqlite")
        telemetry_backend.migrate_legacy_schema(con, "sqlite")
        _ = con.execute(
            telemetry_sql.INSERT_SQL,
            telemetry_sql.make_row(fx.new_telemetry_record(finish_reason="length")),
        )
        raw = cast(
            list[tuple[str, str | None]],
            con.execute(
                "SELECT request_id, finish_reason FROM bridge_requests"
            ).fetchall(),
        )
        rows = dict(raw)
        assert (
            rows[fx.INCIDENT1_REQUEST_ID] is None
            and rows["req_new_flash_0001"] == "length"
        )
    finally:
        con.close()
