import ast
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

from core.stdio_resident.retention_config import (
    DriverSyncPort,
    DriverSyncRegistry,
    DriverTurnContext,
    PreTurnVeto,
    ProbeReceipts,
    RawCursorObservation,
    ResetObservation,
    RetentionConfig,
)
from core.stdio_resident.retention_contract import Capability

_PREFIX = "RETENTION_TEST_DRIVER_"
_LIMITS = {
    "MAX_OUTPUT_TOKENS": "512",
    "MAX_NON_ANSWER_STREAK": "3",
    "RPC_TIMEOUT_S": "1.25",
}
_FLAGS = {
    "ALLOW_THINKING_ONLY": "true",
    "FRESH_RESET": "yes",
    "RESUMABLE_CURSOR": "on",
    "REVERT": "1",
}
_LIVE = {**_LIMITS, **_FLAGS, "LIVE": "true"}
_PROVEN = ProbeReceipts(True, True)
_BOTH = frozenset({Capability.RESUMABLE_CURSOR, Capability.FRESH_RESET})
_SOURCE = (
    Path(__file__).resolve().parents[1]
    / "core"
    / "stdio_resident"
    / "retention_config.py"
)


def _load(
    values: dict[str, str], receipts: ProbeReceipts | None = None
) -> RetentionConfig:
    env = {_PREFIX + key: value for key, value in values.items()}
    return RetentionConfig.for_driver(" Test-Driver ", env, receipts=receipts)


def _assert_off(config: RetentionConfig, error: str | None) -> None:
    assert config.mode == "off"
    assert config.config_error == error
    assert config.allow_thinking_only is False
    assert config.fresh_reset_enabled is False
    assert config.resumable_cursor_enabled is False
    assert config.revert_enabled is False
    assert config.effective_capabilities(_PROVEN) == frozenset()


def test_empty_environment_defaults_off() -> None:
    config = _load({})
    _assert_off(config, None)
    assert config.driver_id == "test-driver"
    assert config.max_output_tokens is None
    assert config.max_non_answer_streak is None
    assert config.rpc_timeout_s is None
    assert config.to_policy(_PROVEN) is None


def test_off_ignores_mutation_flags() -> None:
    config = _load({**_LIMITS, **_FLAGS})
    _assert_off(config, None)
    policy = config.to_policy(_PROVEN)
    assert policy is not None
    assert policy.capabilities == frozenset()


@pytest.mark.parametrize("driver_id", ["", " ", "\t\n"])
def test_empty_driver_id_rejected(driver_id: str) -> None:
    with pytest.raises(ValueError):
        RetentionConfig.for_driver(driver_id, {})


@pytest.mark.parametrize("value", ["1", "true", " YES ", "On", " TRUE\t"])
def test_true_boolean_spellings(value: str) -> None:
    config = _load({**_LIVE, "LIVE": value})
    assert config.mode == "live"


@pytest.mark.parametrize(
    "value", ["0", "false", "NO", " off ", "", "  ", "2", "enabled", "truthy"]
)
def test_false_and_unrecognized_boolean_spellings(value: str) -> None:
    _assert_off(_load({**_LIVE, "LIVE": value}), None)


def test_conflict_precedes_missing_limits() -> None:
    for limits in ({}, _LIMITS):
        config = _load({**limits, **_FLAGS, "LIVE": "yes", "SHADOW": "true"})
        _assert_off(config, "shadow_live_conflict")
        assert config.to_policy(_PROVEN) is None


@pytest.mark.parametrize("key", tuple(_LIMITS))
@pytest.mark.parametrize(
    "value",
    [None, "", " ", "0", "-1", "NaN", "Inf", "-Inf", "true", "bad", True, False],
)
def test_invalid_live_limit_fails_closed(key: str, value: object) -> None:
    values = _LIVE.copy()
    if value is None:
        del values[key]
    else:
        values[key] = cast(str, value)
    config = _load(values)
    _assert_off(config, "limits_unset")
    assert config.to_policy(_PROVEN) is None


@pytest.mark.parametrize("key", ["MAX_OUTPUT_TOKENS", "MAX_NON_ANSWER_STREAK"])
@pytest.mark.parametrize("value", ["1.5", "1.0", "1e2", "1_000"])
def test_integer_limits_are_strict(key: str, value: str) -> None:
    _assert_off(_load({**_LIVE, key: value}), "limits_unset")


@pytest.mark.parametrize("value", ["1e9999", "1e-9999", "-0.1", "0.0"])
def test_timeout_must_be_positive_and_finite(value: str) -> None:
    _assert_off(_load({**_LIVE, "RPC_TIMEOUT_S": value}), "limits_unset")


def test_live_requires_receipts_at_policy_construction() -> None:
    config = _load(_LIVE, receipts=_PROVEN)
    assert config.mode == "live"
    assert config.config_error is None
    assert config.allow_thinking_only is True
    assert config.fresh_reset_enabled is True
    assert config.resumable_cursor_enabled is True
    assert config.revert_enabled is True
    assert config.rpc_timeout_s == 1.25
    assert config.effective_capabilities(ProbeReceipts()) == frozenset()
    unproven = config.to_policy(ProbeReceipts())
    assert unproven is not None
    assert unproven.capabilities == frozenset()
    proven = config.to_policy(_PROVEN)
    assert proven is not None
    assert proven.allow_thinking_only is True
    assert proven.max_output_tokens == 512
    assert proven.max_non_answer_streak == 3
    assert proven.capabilities == _BOTH


def test_capabilities_require_independent_proofs() -> None:
    config = _load(_LIVE)
    cursor = frozenset({Capability.RESUMABLE_CURSOR})
    reset = frozenset({Capability.FRESH_RESET})
    assert config.effective_capabilities(ProbeReceipts(True, False)) == cursor
    assert config.effective_capabilities(ProbeReceipts(False, True)) == reset
    assert config.effective_capabilities(_PROVEN) == _BOTH
    no_cursor = _load({**_LIVE, "RESUMABLE_CURSOR": "off"})
    no_reset = _load({**_LIVE, "FRESH_RESET": "invalid"})
    assert no_cursor.effective_capabilities(_PROVEN) == reset
    assert no_reset.effective_capabilities(_PROVEN) == cursor


def test_thinking_only_gate_and_config_error_override_proofs() -> None:
    disabled = _load({**_LIVE, "ALLOW_THINKING_ONLY": "false"})
    assert disabled.mode == "live"
    assert disabled.effective_capabilities(_PROVEN) == frozenset()
    invalid = RetentionConfig(
        driver_id="test-driver",
        mode="live",
        allow_thinking_only=True,
        fresh_reset_enabled=True,
        resumable_cursor_enabled=True,
        max_output_tokens=512,
        max_non_answer_streak=3,
        rpc_timeout_s=1.25,
        config_error="invalid",
    )
    assert invalid.effective_capabilities(_PROVEN) == frozenset()
    assert invalid.to_policy(_PROVEN) is None


def test_shadow_policy_does_not_require_timeout() -> None:
    values = {**_LIMITS, **_FLAGS, "SHADOW": "true"}
    del values["RPC_TIMEOUT_S"]
    config = _load(values)
    assert config.mode == "shadow"
    assert config.config_error is None
    assert config.rpc_timeout_s is None
    assert config.effective_capabilities(_PROVEN) == frozenset()
    policy = config.to_policy(_PROVEN)
    assert policy is not None
    assert policy.allow_thinking_only is True
    assert policy.capabilities == frozenset()


@pytest.mark.parametrize("missing", ["MAX_OUTPUT_TOKENS", "MAX_NON_ANSWER_STREAK"])
def test_shadow_missing_policy_limit_stays_shadow(missing: str) -> None:
    values = {**_LIMITS, "SHADOW": "true"}
    del values[missing]
    config = _load(values)
    assert config.mode == "shadow"
    assert config.config_error is None
    assert config.to_policy(_PROVEN) is None
    assert _load({"SHADOW": "true"}).mode == "shadow"


@pytest.mark.parametrize("value", [None, "yes", 1, 0])
def test_pre_turn_veto_rejects_non_bool(value: object) -> None:
    with pytest.raises(TypeError, match="^pre_turn_veto_allowed_must_be_bool$"):
        PreTurnVeto(cast(bool, value))


def test_pre_turn_veto_accepts_bool() -> None:
    assert PreTurnVeto(True).reason == ""
    assert PreTurnVeto(False, "blocked").allowed is False


@dataclass(slots=True)
class _Port:
    driver_id: str

    def pre_turn_veto(self, ctx: DriverTurnContext) -> PreTurnVeto:
        return PreTurnVeto(not ctx.ephemeral)

    def allowed_capabilities(
        self, ctx: DriverTurnContext, configured: frozenset[Capability]
    ) -> frozenset[Capability]:
        return frozenset() if ctx.ephemeral else configured

    def validate_cursor_observation(
        self, obs: RawCursorObservation
    ) -> tuple[bool, str]:
        return obs.terminal_confirmed, ""

    def validate_reset_observation(self, obs: ResetObservation) -> tuple[bool, str]:
        return obs.ack_ok and obs.resource_distinct, ""

    def on_keep_fresh_only(self, handle_id: str) -> bool:
        return bool(handle_id)


def test_registry_normalization_replacement_and_removal() -> None:
    registry = DriverSyncRegistry()
    first = _Port(" Beta ")
    replacement = _Port("BETA")
    assert registry.registered_ids() == ()
    assert registry.get("beta") is None
    registry.register(first)
    registry.register(_Port("Alpha"))
    assert registry.registered_ids() == ("alpha", "beta")
    assert registry.get("beta") is first
    assert registry.get(" BETA ") is first
    with pytest.raises(ValueError):
        registry.register(replacement)
    assert registry.get("beta") is first
    registry.register(replacement, replace=True)
    assert registry.get("beta") is replacement
    registry.unregister(" BeTa ")
    registry.unregister("beta")
    assert registry.get("beta") is None
    assert registry.registered_ids() == ("alpha",)
    with pytest.raises(ValueError):
        registry.register(_Port(" "))


def test_port_protocol_is_runtime_checkable() -> None:
    candidate: object = _Port("sample")
    assert isinstance(candidate, DriverSyncPort)
    assert not isinstance(object(), DriverSyncPort)


def test_core_source_is_vendor_neutral_and_within_size_limits() -> None:
    source = _SOURCE.read_text(encoding="utf-8")
    for forbidden in ("codex", "muse"):
        assert forbidden not in source.casefold()
    assert len(source.splitlines()) <= 300
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.end_lineno is not None
            assert node.end_lineno - node.lineno + 1 <= 40, node.name
