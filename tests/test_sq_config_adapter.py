"""Single-route protection configuration remains strict and restartless."""

from collections.abc import Callable
from pathlib import Path

import pytest

from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_policy import PolicyValidationError, validate_policy_config
from core.sq_types import ConfigSnapshot
from tests.sq_test_support import (
    SqPaths,
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
)

KEY = "single_route_protection_enabled"
ALIASES = (
    "BRIDGE_SLIDING_QUARANTINE_SINGLE_ROUTE_PROTECTION_ENABLED",
    "BRIDGE_SQ_SINGLE_ROUTE_PROTECTION_ENABLED",
)


def test_protection_defaults_off(sq_isolation: SqPaths) -> None:
    assert not sq_isolation.dynamic_config.exists()
    assert ConfigSnapshot().single_route_protection_enabled is False
    assert validate_policy_config().single_route_protection_enabled is False
    assert (
        SlidingQuarantineConfigAdapter(0).current().single_route_protection_enabled
        is False
    )


@pytest.mark.parametrize("alias", ALIASES)
@pytest.mark.parametrize("raw", ["true", "1", "yes", "on", "false", "0", "no", "off"])
def test_protection_env_bool(
    alias: str,
    raw: str,
    sq_isolation: SqPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del sq_isolation
    monkeypatch.setenv(alias, raw)
    expected = raw in ("true", "1", "yes", "on")
    assert (
        SlidingQuarantineConfigAdapter(0).current().single_route_protection_enabled
        is expected
    )


@pytest.mark.parametrize("key", [KEY, *ALIASES])
@pytest.mark.parametrize("value", [True, False])
def test_protection_flat_json(
    key: str, value: bool, sq_publish_config: Callable[[object], Path]
) -> None:
    sq_publish_config({key: value})
    assert (
        SlidingQuarantineConfigAdapter(0).current().single_route_protection_enabled
        is value
    )


@pytest.mark.parametrize("value", ["yes", 1])
@pytest.mark.parametrize("key", [KEY, *ALIASES, "nested"])
def test_protection_invalid_json_keeps_last_valid(
    value: object,
    key: str,
    sq_publish_config: Callable[[object], Path],
) -> None:
    sq_publish_config({"sliding_quarantine": {KEY: True, "enabled": True}})
    adapter = SlidingQuarantineConfigAdapter(0)
    before = adapter.current()
    assert before.single_route_protection_enabled is True
    with pytest.raises(PolicyValidationError, match=KEY):
        validate_policy_config({KEY: value})
    payload = {"sliding_quarantine": {KEY: value}} if key == "nested" else {key: value}
    sq_publish_config(payload)
    assert adapter.current() == before
