"""Unit tests for core.lossless_ack_policy bool-flag resolution (pure; no I/O)."""

from __future__ import annotations

import pytest

from core import lossless_ack_policy as ap


# ---- bool flags ------------------------------------------------------------


@pytest.mark.parametrize("word", ["1", "true", "YES", " On "])
def test_flag_truthy_words(word: str) -> None:
    assert ap.resolve_bool_flag({"K": word}, None, "K", "c", default=False) == (
        True,
        "env",
    )


@pytest.mark.parametrize("word", ["0", "false", "No", " OFF "])
def test_flag_falsy_words(word: str) -> None:
    assert ap.resolve_bool_flag({"K": word}, None, "K", "c", default=True) == (
        False,
        "env",
    )


def test_flag_env_beats_dynamic_beats_default() -> None:
    assert ap.resolve_bool_flag({"K": "0"}, {"c": True}, "K", "c") == (False, "env")
    assert ap.resolve_bool_flag({}, {"c": False}, "K", "c") == (False, "dynamic")
    assert ap.resolve_bool_flag({}, {"c": "off"}, "K", "c") == (False, "dynamic")
    assert ap.resolve_bool_flag({}, {}, "K", "c", default=False) == (False, "default")
    assert ap.resolve_bool_flag({}, None, "K", "c") == (True, "default")


def test_flag_invalid_values_fall_through() -> None:
    assert ap.resolve_bool_flag({"K": "maybe"}, {"c": False}, "K", "c") == (
        False,
        "dynamic",
    )
    assert ap.resolve_bool_flag({"K": ""}, {"c": 7}, "K", "c") == (True, "default")
    assert ap.resolve_bool_flag({"K": "x"}, {"c": "y"}, "K", "c", default=False) == (
        False,
        "default",
    )


def test_flag_non_mapping_dynamic_is_ignored() -> None:
    assert ap.resolve_bool_flag({}, "garbage", "K", "c") == (True, "default")  # type: ignore[arg-type]


def test_named_flags_default_on_and_resolution() -> None:
    assert ap.ack_sliding_enabled({}) is True
    assert ap.failure_detail_enabled({}) is True
    assert (
        ap.ack_sliding_enabled(
            {ap.ENV_ACK_SLIDING_ENABLED: "0"}, {ap.CFG_ACK_SLIDING_ENABLED: True}
        )
        is False
    )
    assert ap.ack_sliding_enabled({}, {ap.CFG_ACK_SLIDING_ENABLED: False}) is False
    assert ap.failure_detail_enabled({ap.ENV_FAILURE_DETAIL_ENABLED: "off"}) is False
    assert (
        ap.failure_detail_enabled({}, {ap.CFG_FAILURE_DETAIL_ENABLED: "false"}) is False
    )
    assert (
        ap.failure_detail_enabled(
            {ap.ENV_FAILURE_DETAIL_ENABLED: "1"}, {ap.CFG_FAILURE_DETAIL_ENABLED: False}
        )
        is True
    )


def test_flag_constants() -> None:
    assert ap.ENV_ACK_SLIDING_ENABLED == "AGY_BRIDGE_LOSSLESS_ACK_SLIDING_ENABLED"
    assert ap.CFG_ACK_SLIDING_ENABLED == "lossless_ack_sliding_enabled"
    assert ap.ENV_FAILURE_DETAIL_ENABLED == "AGY_BRIDGE_LOSSLESS_FAILURE_DETAIL_ENABLED"
    assert ap.CFG_FAILURE_DETAIL_ENABLED == "lossless_failure_detail_enabled"
    assert ap.RESOLUTION_ORDER == ("env", "dynamic", "default")
