"""Pure bridge-env parsing, merging, and snapshot contract tests (CLM-02/03)."""

from __future__ import annotations

import hashlib

import pytest

from core.bridge_config_domain import merge_bridge_env, parse_bool_flag
from core.bridge_env_schema import (
    MAX_COMMON_ENV_BYTES,
    MAX_COMMON_ENV_KEYS,
    SHARED_ONLY_KEYS,
    BridgeEnvError,
    parse_common_env,
)


def _parse(raw: bytes, *, profile: str = "hub"):
    return parse_common_env(raw, profile=profile)  # type: ignore[arg-type]


def _line(key: str, value: str) -> bytes:
    return f"{key}={value!r}\n".encode("utf-8")


@pytest.mark.parametrize(
    ("raw", "code"),
    (
        (b'BRIDGE_NOTE="$(touch /tmp/should-not-exist)"\n', "MALFORMED_LINE"),
        (b'BRIDGE_NOTE="`touch /tmp/should-not-exist`"\n', "MALFORMED_LINE"),
        (b'BRIDGE_NOTE="value; touch /tmp/should-not-exist"\n', "MALFORMED_LINE"),
        (b'BRIDGE_NOTE="first\\nsecond"\n', "CONTROL_CHAR"),
        (b'BRIDGE_NOTE="first\\u0000second"\n', "CONTROL_CHAR"),
        (b'BRIDGE_NOTE="first\\rsecond"\n', "CONTROL_CHAR"),
        (b'export BRIDGE_MAX_CONCURRENT="4"\n', "MALFORMED_LINE"),
        (b'BRIDGE_MAX_CONCURRENT="4" ;\n', "MALFORMED_LINE"),
        (b'BRIDGE_MAX_CONCURRENT=\n', "MALFORMED_LINE"),
        (b'BRIDGE_MAX_CONCURRENT 4\n', "MALFORMED_LINE"),
        (b'BRIDGE_MAX_CONCURRENT="4\n', "INVALID_JSON_VALUE"),
        (
            b'BRIDGE_MAX_CONCURRENT="4"\nBRIDGE_MAX_CONCURRENT="5"\n',
            "DUPLICATE_KEY",
        ),
        (b'BRIDGE_MAX_CONCURRENT=123\n', "INVALID_VALUE_TYPE"),
        (b'BRIDGE_MAX_CONCURRENT=true\n', "INVALID_VALUE_TYPE"),
        (b'BRIDGE_MAX_CONCURRENT=[]\n', "INVALID_VALUE_TYPE"),
        (b'BRIDGE_NOTE="\xff"\n', "INVALID_UTF8"),
        (b"bridge_max_concurrent=\"4\"\n", "INVALID_KEY"),
        (b'UNRELATED_SETTING="value"\n', "DISALLOWED_KEY"),
    ),
)
def test_parse_rejects_malformed_or_unsafe_input(raw: bytes, code: str) -> None:
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = _parse(raw)
    assert excinfo.value.code == code


@pytest.mark.parametrize(
    "key", ("PATH", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH")
)
def test_parse_rejects_forbidden_keys(key: str) -> None:
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = _parse(_line(key, '"value"'))
    assert excinfo.value.code == "FORBIDDEN_KEY"


@pytest.mark.parametrize(
    "key",
    (
        "BRIDGE_PORT", "BRIDGE_STATE_DIR", "AGY_BRIDGE_WORKSPACE", "BRIDGE_COMMON_ENV_FILE",
        "AGY_BRIDGE_DYNAMIC_CONFIG_PATH",
    ),
)
def test_parse_rejects_generation_only_keys_in_common_env(key: str) -> None:
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = _parse(_line(key, '"value"'))
    assert excinfo.value.code == "GENERATION_ONLY_KEY"


def test_agy_dynamic_config_path_comes_from_generation_plist_and_survives_merge() -> None:
    common = parse_common_env(b'BRIDGE_MAX_CONCURRENT="4"\n', profile="agy")
    dynamic_path = "/Users/example/.dsh/bridges/agy-bridge/dynamic_config.json"
    effective = merge_bridge_env(
        profile="agy",
        generation_env={"AGY_BRIDGE_DYNAMIC_CONFIG_PATH": dynamic_path},
        common_env=common,
        common_env_path="/tmp/common.env",
    )
    assert effective.env_dict()["AGY_BRIDGE_DYNAMIC_CONFIG_PATH"] == dynamic_path


@pytest.mark.parametrize("key", ("BRIDGE_KEY", "AGY_BRIDGE_KEY", "FOO_TOKEN", "BAR_SECRET"))
def test_parse_rejects_secret_keys_in_common_env(key: str) -> None:
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = _parse(_line(key, '"value"'))
    assert excinfo.value.code == "SECRET_KEY_FORBIDDEN"


def test_parse_rejects_size_above_max_bytes() -> None:
    raw = b"#" + b"x" * MAX_COMMON_ENV_BYTES
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = _parse(raw)
    assert excinfo.value.code == "ENV_TOO_LARGE"


def test_parse_rejects_key_count_above_max_keys() -> None:
    raw = b"".join(
        f'BRIDGE_K{index:03d}=""\n'.encode("ascii")
        for index in range(MAX_COMMON_ENV_KEYS + 1)
    )
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = _parse(raw)
    assert excinfo.value.code == "TOO_MANY_KEYS"


def test_parse_limits_are_inclusive_and_result_is_sorted_with_raw_sha256() -> None:
    at_size_limit = b"#" + b"x" * (MAX_COMMON_ENV_BYTES - 1)
    assert _parse(at_size_limit).entries == ()
    assert _parse(at_size_limit).sha256 == hashlib.sha256(at_size_limit).hexdigest()

    at_key_limit = b"".join(
        f'BRIDGE_K{index:03d}="value"\n'.encode("ascii")
        for index in range(MAX_COMMON_ENV_KEYS)
    )
    parsed = _parse(at_key_limit)
    assert len(parsed.entries) == MAX_COMMON_ENV_KEYS
    assert parsed.entries == tuple(sorted(parsed.entries))
    assert parsed.as_dict()["BRIDGE_K127"] == "value"


def test_parse_skips_blank_lines_and_comments() -> None:
    parsed = _parse(b'\n # comment\nBRIDGE_MAX_CONCURRENT="4"\n\n')
    assert parsed.entries == (("BRIDGE_MAX_CONCURRENT", "4"),)


@pytest.mark.parametrize("raw", ("true", "1", "yes", "on", " TRUE ", "YeS"))
def test_parse_bool_flag_accepts_true_values(raw: str) -> None:
    assert parse_bool_flag(raw, key="FLAG") is True


@pytest.mark.parametrize("raw", ("false", "0", "no", "off", " FALSE ", "OfF"))
def test_parse_bool_flag_accepts_false_values(raw: str) -> None:
    assert parse_bool_flag(raw, default=True, key="FLAG") is False


def test_parse_bool_flag_none_uses_default() -> None:
    assert parse_bool_flag(None, default=True) is True
    assert parse_bool_flag(None) is False


@pytest.mark.parametrize("raw", ("", "   ", "2", "maybe"))
def test_parse_bool_flag_rejects_invalid_values(raw: str) -> None:
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = parse_bool_flag(raw, key="BRIDGE_DURABLE_RETRY_LEDGER")
    assert excinfo.value.code == "INVALID_BOOL"


def test_merge_priority_is_defaults_then_common_then_generation() -> None:
    raw = b'BRIDGE_MAX_CONCURRENT="2"\nBRIDGE_EXIT_TIMEOUT_S="30"\n'
    common = _parse(raw)
    config = merge_bridge_env(
        profile="hub",
        defaults={"BRIDGE_MAX_CONCURRENT": "1", "BRIDGE_GENERATION": "default"},
        common_env=common,
        common_env_path="/secure/common.env",
        generation_env={"BRIDGE_MAX_CONCURRENT": "3", "BRIDGE_GENERATION": "gen-2"},
    )
    assert config.env_dict() == {
        "BRIDGE_EXIT_TIMEOUT_S": "30",
        "BRIDGE_GENERATION": "gen-2",
        "BRIDGE_MAX_CONCURRENT": "3",
    }
    assert config.managed is True
    assert config.common_env_path == "/secure/common.env"
    assert config.common_env_sha256 == common.sha256


def test_legacy_mode_is_unmanaged_with_durable_ledger_default_false() -> None:
    config = merge_bridge_env(
        profile="hub",
        defaults={"BRIDGE_MAX_CONCURRENT": "1"},
        common_env=None,
        generation_env={"BRIDGE_MAX_CONCURRENT": "2"},
    )
    assert config.managed is False
    assert config.common_env_path is None
    assert config.common_env_sha256 is None
    assert config.durable_retry_ledger is False
    assert config.operation_ledger_path is None
    assert config.env_dict()["BRIDGE_MAX_CONCURRENT"] == "2"


def test_legacy_mode_allows_generation_to_supply_shared_only_keys() -> None:
    config = merge_bridge_env(
        profile="hub",
        common_env=None,
        generation_env={
            "BRIDGE_OPERATION_LEDGER_PATH": "/tmp/operations.jsonl",
            "BRIDGE_DURABLE_RETRY_LEDGER": "true",
        },
    )
    assert config.managed is False
    assert config.durable_retry_ledger is True
    assert config.operation_ledger_path == "/tmp/operations.jsonl"


@pytest.mark.parametrize("key", sorted(SHARED_ONLY_KEYS))
def test_managed_mode_rejects_generation_override_of_shared_only_keys(key: str) -> None:
    value = "false" if key == "BRIDGE_DURABLE_RETRY_LEDGER" else "/tmp/other.jsonl"
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = merge_bridge_env(
            profile="hub",
            common_env=_parse(b""),
            generation_env={key: value},
        )
    assert excinfo.value.code == "GENERATION_OVERRIDE_FORBIDDEN"


def test_agy_durable_retry_ledger_fails_closed_in_phase1() -> None:
    common = _parse(b'BRIDGE_DURABLE_RETRY_LEDGER="true"\n', profile="agy")
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = merge_bridge_env(profile="agy", common_env=common, generation_env={})
    assert excinfo.value.code == "AGY_DURABLE_LEDGER_UNSUPPORTED_PHASE1"


def test_non_secret_snapshot_excludes_secrets_and_is_deterministic() -> None:
    common = _parse(b'BRIDGE_EXIT_TIMEOUT_S="30"\n')
    first = merge_bridge_env(
        profile="hub",
        common_env=common,
        defaults={"BRIDGE_KEY": "default-secret", "BRIDGE_MAX_CONCURRENT": "1"},
        generation_env={"FOO_TOKEN": "token-a", "BRIDGE_GENERATION": "gen-2"},
    )
    reordered = merge_bridge_env(
        profile="hub",
        common_env=common,
        defaults={"BRIDGE_MAX_CONCURRENT": "1", "BRIDGE_KEY": "different-secret"},
        generation_env={"BRIDGE_GENERATION": "gen-2", "FOO_TOKEN": "token-b"},
    )
    expected_items = (
        ("BRIDGE_EXIT_TIMEOUT_S", "30"),
        ("BRIDGE_GENERATION", "gen-2"),
        ("BRIDGE_MAX_CONCURRENT", "1"),
    )
    expected_sha = hashlib.sha256(
        "\n".join(f"{key}={value}" for key, value in expected_items).encode("utf-8")
    ).hexdigest()
    assert first.non_secret_snapshot() == dict(expected_items)
    assert list(first.non_secret_snapshot()) == [key for key, _ in expected_items]
    assert first.non_secret_snapshot_sha256 == expected_sha
    assert reordered.non_secret_snapshot_sha256 == expected_sha
    assert "BRIDGE_KEY" in first.env_dict()
    assert "FOO_TOKEN" in first.env_dict()
