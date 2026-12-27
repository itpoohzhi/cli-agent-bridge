"""Проверки загрузки каталога и публикации лимитов маршрутов."""

import json
from pathlib import Path
from typing import cast

import pytest

from core.model_sizing import AttemptSizing, LimitFact, Mode, TokenLimits
from core.runtime_env import ConfigSnapshotError
from core.sizing_snapshot import (
    SizingSnapshotStore,
    build_legacy_decision,
    build_snapshot_from_fleet,
    get_default_store,
    resolve_attempt_sizing,
)

MODE = "BRIDGE_MODEL_SIZING_MODE"
OUT_BPT = "BRIDGE_SIZING_OUT_MILLI_BPT"
OUT_CEILING = "BRIDGE_SIZING_CEILING_OUT_BYTES"
OPENKODO = ("openkodo", "deepseek-v4.1-flash")
OPENCODE_GO = ("opencode-go", "deepseek-v4.1-flash")
MIB = 1024**2


def _catalog() -> dict[str, list[dict[str, object]]]:
    return {
        "models": [
            {
                "backend": backend,
                "id": model,
                "context_window": 1_000_000,
                "max_tokens": output,
                "output_budget_injection": True,
            }
            for (backend, model), output in ((OPENKODO, 65_536), (OPENCODE_GO, 384_000))
        ]
    }


def test_config_priority_and_off_default() -> None:
    store = SizingSnapshotStore()
    fleet = _catalog()
    store.reload_from_fleet(fleet, {}, {})
    assert store.resolve(OPENCODE_GO).mode == "off"
    assert store.current().routes[OPENCODE_GO].candidate is None

    snapshot = store.reload_from_fleet(fleet, {MODE: "enforce"}, {})
    assert store.resolve(OPENCODE_GO).applied.bytes.frame_max_bytes.stdout == 384_000 * 256
    assert snapshot.memory_budget.limit_bytes == 16 * 1024**3
    assert snapshot.memory_budget.shared_bytes == 256 * MIB
    assert snapshot.memory_budget.rss_budget_milli == 800

    environ = {MODE: "enforce", OUT_BPT: "300000", "BRIDGE_SIZING_RSS_BUDGET_MILLI": "750"}
    snapshot = store.reload_from_fleet(fleet, environ, {})
    assert store.resolve(OPENCODE_GO).applied.bytes.frame_max_bytes.stdout == 384_000 * 300
    assert snapshot.memory_budget.rss_budget_milli == 750

    dynamic = {MODE: "shadow", OUT_BPT: 200_000, "BRIDGE_SIZING_RSS_BUDGET_MILLI": 700}
    snapshot = store.reload_from_fleet(fleet, environ, dynamic)
    attempt = store.resolve(OPENCODE_GO)
    assert attempt.mode == "shadow"
    assert attempt.shadow is not None
    assert attempt.shadow.bytes.frame_max_bytes.stdout == 384_000 * 200
    assert snapshot.memory_budget.rss_budget_milli == 700

    for invalid_milli in (801, 850, 900):
        with pytest.raises(ValueError, match=r"^RSS_BUDGET_MILLI cannot exceed 800$"):
            store.reload_from_fleet(fleet, environ, {**dynamic, "BRIDGE_SIZING_RSS_BUDGET_MILLI": invalid_milli})


@pytest.mark.parametrize("case", ["valid", "missing_error", "corrupt_existing"])
def test_dynamic_config_file_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    cfg = tmp_path / "dynamic_config.json"
    if case != "missing_error":
        cfg.write_text("{corrupt" if case == "corrupt_existing" else json.dumps({MODE: "off"}), encoding="utf-8")

    def read_config(path: str) -> dict[str, object]:
        assert path == str(cfg)
        if case != "valid":
            raise ConfigSnapshotError(path)
        return {MODE: "off"}

    monkeypatch.setattr("core.sizing_snapshot.read_config_snapshot", read_config)
    store = SizingSnapshotStore()
    fleet = _catalog()
    prev = store.reload_from_fleet(fleet, {}, {MODE: "enforce"})
    env = {MODE: "enforce", "BRIDGE_DYNAMIC_CONFIG_PATH": str(cfg)}
    if case == "corrupt_existing":
        with pytest.raises(ValueError, match="dynamic_config_unreadable"):
            store.reload_from_fleet(fleet, env)
        assert store.current() is prev
    else:
        snapshot = store.reload_from_fleet(fleet, env)
        assert snapshot.mode == ("enforce" if case == "missing_error" else "off")


def test_off_shadow_enforce_keep_each_attempt_consistent() -> None:
    store = SizingSnapshotStore()
    fleet = _catalog()
    attempts: dict[Mode, AttemptSizing] = {}
    for mode in ("off", "shadow", "enforce"):
        snapshot = store.reload_from_fleet(fleet, {}, {MODE: mode})
        attempts[mode] = store.resolve(OPENCODE_GO)
        assert attempts[mode].generation == snapshot.generation

    legacy = build_legacy_decision()
    assert legacy.tokens.max_output_tokens == 65_536
    assert legacy.bytes.frame_max_bytes.stdin == legacy.bytes.frame_max_bytes.stdout == 4 * MIB
    assert legacy.bytes.output.stdout_queue_bytes == 4 * MIB
    assert legacy.bytes.output.aggregate_output_bytes == 16 * MIB
    assert legacy.bytes.output.accumulator_bytes == 8 * MIB
    assert legacy.bytes.http_body.request == legacy.bytes.http_body.response == 16 * MIB
    off, shadow, enforce = (attempts[mode] for mode in ("off", "shadow", "enforce"))
    assert off == AttemptSizing(1, "off", legacy, None)
    assert shadow == AttemptSizing(2, "shadow", legacy, enforce.applied)
    assert enforce.mode == "enforce"
    assert enforce.shadow is None
    assert enforce.applied.tokens.max_output_tokens == 384_000
    assert enforce.applied.bytes.output.stdout_queue_bytes > legacy.bytes.output.stdout_queue_bytes


def test_duplicate_canonical_key_leaves_previous_snapshot_untouched() -> None:
    store = SizingSnapshotStore()
    fleet = _catalog()
    previous = store.reload_from_fleet(fleet, {}, {MODE: "enforce"})
    fleet["models"].append({**fleet["models"][0], "backend": " OPENKODO ", "id": "DEEPSEEK-V4.1-FLASH"})

    with pytest.raises(ValueError, match="duplicate_canonical_key"):
        store.reload_from_fleet(fleet, {}, {MODE: "enforce"})

    assert store.current() is previous


def test_nested_routes_override_limits_and_inherit_optional_catalog_fields() -> None:
    row = _catalog()["models"][0]
    row.update(
        safe_input_tokens=340_000,
        effective_context_bp=9500,
        routing={"routes": [
            {"backend": "openkodo", "max_tokens": 65_536},
            {"backend": "opencode-go", "max_tokens": 384_000},
        ]},
    )
    fleet = {"models": {OPENKODO: row}}
    store = SizingSnapshotStore(build_snapshot_from_fleet(fleet, 1, {}, {MODE: "enforce"}))

    openkodo = store.resolve((" OPENKODO ", "DeepSeek-v4.1-flash")).applied
    opencode_go = store.resolve(OPENCODE_GO).applied
    assert store.current().routes.keys() == {OPENKODO, OPENCODE_GO}
    assert openkodo.tokens == TokenLimits(950_000, 65_536, 340_000)
    assert opencode_go.tokens == TokenLimits(950_000, 384_000, 340_000)
    assert openkodo.injection == opencode_go.injection == "inject"


def test_off_publishes_independently_of_invalid_candidate_and_rejects_stale_publish() -> None:
    store = SizingSnapshotStore()
    fleet = _catalog()
    previous = store.reload_from_fleet(fleet, {}, {MODE: "enforce"})
    stale = build_snapshot_from_fleet(fleet, previous.generation + 1, {}, {MODE: "enforce"})
    bad = {MODE: "enforce", OUT_CEILING: 1}
    with pytest.raises(ValueError, match="ceiling_below_need"):
        store.reload_from_fleet(fleet, {}, bad)
    assert store.current() is previous

    off = store.publish_mode_off()
    assert off.generation == previous.generation + 1
    assert store.resolve(OPENCODE_GO) == AttemptSizing(
        off.generation, "off", previous.routes[OPENCODE_GO].legacy, None
    )
    with pytest.raises(ValueError, match="generation"):
        store.publish(stale)
    assert store.current() is off

    fresh_off = store.reload_from_fleet(fleet, {}, {**bad, MODE: "off"})
    assert fresh_off.mode == "off"
    assert all(route.candidate is None for route in fresh_off.routes.values())


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
def test_unknown_key_returns_typed_finite_attempt(mode: Mode) -> None:
    store = SizingSnapshotStore(build_snapshot_from_fleet(_catalog(), 9, {}, {MODE: mode}))
    attempt = resolve_attempt_sizing("missing-backend", "missing-model", store=store)
    assert isinstance(attempt, AttemptSizing)
    assert (attempt.generation, attempt.mode) == (9, mode)
    assert attempt.applied.source is not None
    assert attempt.applied.source.context == LimitFact(None, "unknown")
    assert attempt.applied.source.output == LimitFact(None, "unknown")
    assert attempt.applied.injection == "omit"
    assert attempt.applied.slot_rss_bytes > 0
    assert attempt.applied.bytes.http_body.request > 0
    if mode == "enforce":
        assert attempt.applied.tokens == TokenLimits(128_000, 32_000, 79_616)
    else:
        assert attempt.applied.tokens == build_legacy_decision().tokens
    assert (attempt.shadow is not None) == (mode == "shadow")
    assert get_default_store() is get_default_store()


def test_unknown_policy_and_slot_rss_follow_the_published_profile() -> None:
    config = {
        MODE: "enforce",
        "BRIDGE_SIZING_UNKNOWN_CONTEXT": 160_000,
        "BRIDGE_SIZING_UNKNOWN_OUTPUT": 48_000,
        "BRIDGE_SIZING_RESERVE_TOKENS": 10_000,
        "BRIDGE_SIZING_IN_MILLI_BPT": 80_000,
        "BRIDGE_SIZING_BASE_RSS_BYTES": 4 * MIB,
        "BRIDGE_SIZING_COPY_FACTOR": 2,
        "BRIDGE_SIZING_MARGIN_MILLI": 1000,
    }
    store = SizingSnapshotStore()
    store.reload_from_fleet({"models": []}, {}, config)
    decision = store.resolve(("unknown", "unknown")).applied
    assert decision.tokens == TokenLimits(160_000, 48_000, 102_000)
    stdin = 112_000 * 80
    stdout = 48_000 * 256
    assert decision.bytes.frame_max_bytes.stdin == stdin
    expected_total = 2 * stdin + 2 * stdout + 3 * 16 * MIB
    assert decision.slot_rss_bytes == 4 * MIB + 2 * expected_total


def test_real_fleet_builds_every_route_at_declared_capacity() -> None:
    path = Path(__file__).resolve().parents[1] / "fleet.json"
    fleet = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    models = cast(list[dict[str, object]], fleet["models"])
    snapshot = build_snapshot_from_fleet(fleet, 1, {}, {MODE: "enforce"})
    expected: dict[tuple[str, str], dict[str, object]] = {}
    for row in models:
        model_id = str(row["id"])
        expected[(str(row["backend"]), model_id)] = row
        if "routing" in row:
            routing = cast(dict[str, list[dict[str, object]]], row["routing"])
            for route in routing["routes"]:
                expected[(str(route["backend"]), model_id)] = {**row, **route}
    assert snapshot.routes.keys() == expected.keys()
    for key, route in snapshot.routes.items():
        candidate = route.candidate
        assert candidate is not None, key
        row = expected[key]
        context = cast(int, row["context_window"])
        bp = cast(int, row.get("effective_context_bp", 10_000))
        assert candidate.tokens.effective_context_window == context * bp // 10_000, key
        assert candidate.tokens.max_output_tokens == row["max_tokens"], key
    assert {
        ("codex", "gpt-6.1-sol"),
        ("stepfun-plan", "step-5"),
        OPENKODO,
        OPENCODE_GO,
        ("opencode-go", "deepseek-v4.1-flash-speed"),
        ("opencode-go-subq", "subq-savant-1.4-free"),
    } <= snapshot.routes.keys()
    assert max(route.candidate.tokens.max_output_tokens for route in snapshot.routes.values() if route.candidate) >= 512_000
