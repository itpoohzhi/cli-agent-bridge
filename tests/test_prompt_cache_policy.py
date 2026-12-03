from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

from core import prompt_cache_policy as policy


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    policy.clear_ssot_cache()
    monkeypatch.delenv(policy.SSOT_ENV_VAR, raising=False)
    monkeypatch.delenv(policy.ROLLOUT_ENV_VAR, raising=False)
    monkeypatch.setattr(policy, "DEFAULT_GIGARC_PATH", tmp_path / "absent.json")
    yield
    policy.clear_ssot_cache()


@pytest.fixture
def ssot(tmp_path: Path) -> Path:
    path = tmp_path / "ssot.json"
    _ = path.write_bytes(policy.DEFAULT_SSOT_PATH.read_bytes())
    return path


def _read_json_dict(path: Path) -> dict[str, object]:
    return cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))


def replace_field(path: Path, section: str, key: str, value: object) -> None:
    data = _read_json_dict(path)
    cast(dict[str, object], data[section])[key] = value
    _ = path.write_text(json.dumps(data), encoding="utf-8")


def test_schema_hash_and_copy(ssot: Path) -> None:
    data, sha = policy.load_ssot(ssot)
    assert data["schema_version"] == policy.SCHEMA_VERSION
    assert sha == hashlib.sha256(ssot.read_bytes()).hexdigest()
    data.clear()
    again, again_sha = policy.load_ssot(ssot)
    assert again["schema_version"] == policy.SCHEMA_VERSION
    assert again_sha == sha


def test_store_reload_clear_and_force(ssot: Path) -> None:
    store = policy.PromptCacheSsotStore()
    original = ssot.read_bytes()
    stat = ssot.stat()
    _, first = store.load(ssot)
    changed = original.replace(b"2560", b"2561")
    _ = ssot.write_bytes(changed)
    os.utime(ssot, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert store.load(ssot)[1] == first
    _, forced = store.load(ssot, force_reload=True)
    assert forced == hashlib.sha256(changed).hexdigest()
    _ = ssot.write_bytes(original)
    os.utime(ssot, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    assert store.load(ssot)[1] == first
    _ = ssot.write_bytes(original + b"\n")
    os.utime(ssot, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    assert store.load(ssot)[1] != first
    _ = ssot.write_bytes(changed + b"\n")
    os.utime(ssot, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    store.clear()
    assert store.load(ssot)[1] == hashlib.sha256(changed + b"\n").hexdigest()


def test_default_cache_clear_and_env(ssot: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(policy.SSOT_ENV_VAR, str(ssot))
    _, first = policy.load_ssot()
    stat = ssot.stat()
    _ = ssot.write_bytes(ssot.read_bytes().replace(b"2560", b"2561"))
    os.utime(ssot, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert policy.load_ssot()[1] == first
    policy.clear_ssot_cache()
    assert policy.load_ssot()[1] != first
    assert policy.get_min_chars_cli() == 2561


@pytest.mark.parametrize("value", ["", "   ", "\t\n "])
def test_empty_ssot_env_uses_default(ssot: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr(policy, "DEFAULT_SSOT_PATH", ssot)
    monkeypatch.setenv(policy.SSOT_ENV_VAR, value)
    data, sha = policy.PromptCacheSsotStore().load()
    assert data["schema_version"] == policy.SCHEMA_VERSION
    assert sha == hashlib.sha256(ssot.read_bytes()).hexdigest()
    assert policy.load_ssot() == (data, sha)


@pytest.mark.parametrize("raw", [b"{", b"[]", b"null", b"{}", b'{"schema_version":"wrong"}', b"\xff"])
def test_bad_document(ssot: Path, raw: bytes) -> None:
    _ = ssot.write_bytes(raw)
    with pytest.raises(policy.PromptCacheSsotError):
        _ = policy.load_ssot(ssot)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(policy.PromptCacheSsotError):
        _ = policy.load_ssot(tmp_path / "missing")


@pytest.mark.parametrize("section", ["stage", "breakpoints", "min_cacheable_tokens", "legacy_char_weights", "calibrated_corpus_weights", "economics", "rollout", "transport_caps"])
def test_missing_section(ssot: Path, section: str) -> None:
    data = _read_json_dict(ssot)
    del data[section]
    _ = ssot.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(policy.PromptCacheSsotError):
        _ = policy.load_ssot(ssot)


@pytest.mark.parametrize("value", [0, -1, True, "2560", None, float("inf"), float("nan")])
def test_invalid_positive_number(ssot: Path, value: object) -> None:
    replace_field(ssot, "stage", "min_chars_cli", value)
    with pytest.raises(policy.PromptCacheSsotError):
        _ = policy.load_ssot(ssot)


@pytest.mark.parametrize(("key", "value"), [("allowed_modes", []), ("allowed_modes", "on"), ("allowed_modes", ["bad"]), ("allowed_modes", [None]), ("default_mode", "bad"), ("canary_family", ""), ("kill_switch_key", None)])
def test_invalid_rollout(ssot: Path, key: str, value: object) -> None:
    replace_field(ssot, "rollout", key, value)
    with pytest.raises(policy.PromptCacheSsotError):
        _ = policy.load_ssot(ssot)


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "anthropic/claude-sonnet-5-5", "anthropic/claude-3-5-sonnet", "anthropic.claude-3", "anthropic.claude-v2", "claude-unknown", " CLAUDE-X ", "claude-x:latest"])
def test_claude(model: str) -> None:
    assert policy.is_claude_family(model)


@pytest.mark.parametrize("model", [None, "", "   ", "gpt-4o", "qwen4-max", "gemini-4-hydrogen", "deepseek-v4.1-flash", "provider:claude-x", "claude/x", 1])
def test_non_claude(model: object) -> None:
    assert not policy.is_claude_family(model)


@pytest.mark.parametrize("mode", ["off", "shadow", "canary", "on"])
def test_config_priority(ssot: Path, tmp_path: Path, mode: str) -> None:
    cfg = tmp_path / "gigarc.json"
    _ = cfg.write_text(json.dumps({"prompt_cache_rollout_mode": f" {mode.upper()} "}), encoding="utf-8")
    assert policy.resolve_rollout_mode(cfg, {policy.ROLLOUT_ENV_VAR: "invalid"}, ssot_path=ssot) == mode


@pytest.mark.parametrize("raw", ["{", "[]", "null", '{"prompt_cache_rollout_mode":false}', '{"prompt_cache_rollout_mode":"invalid"}', '{"prompt_cache_rollout_mode":""}'])
def test_config_fail_closed(ssot: Path, tmp_path: Path, raw: str) -> None:
    cfg = tmp_path / "gigarc.json"
    _ = cfg.write_text(raw, encoding="utf-8")
    assert policy.resolve_rollout_mode(cfg, {policy.ROLLOUT_ENV_VAR: "on"}, ssot_path=ssot) == "off"


@pytest.mark.parametrize(("value", "expected"), [("", "on"), (" OFF ", "off"), ("shadow", "shadow"), ("canary", "canary"), ("on", "on"), ("bad", "off"), ("   ", "off")])
def test_environment(ssot: Path, value: str, expected: str) -> None:
    assert policy.resolve_rollout_mode(environ={policy.ROLLOUT_ENV_VAR: value}, ssot_path=ssot) == expected


def test_config_fallback(ssot: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "gigarc.json"
    env = {policy.ROLLOUT_ENV_VAR: "shadow"}
    assert policy.resolve_rollout_mode(cfg, env, ssot_path=ssot) == "shadow"
    for data in ({}, {"prompt_cache_rollout_mode": None}):
        _ = cfg.write_text(json.dumps(data), encoding="utf-8")
        assert policy.resolve_rollout_mode(cfg, env, ssot_path=ssot) == "shadow"
    assert policy.resolve_rollout_mode(environ={}, ssot_path=ssot) == "on"
    monkeypatch.setenv(policy.ROLLOUT_ENV_VAR, "canary")
    assert policy.resolve_rollout_mode(ssot_path=ssot) == "canary"


@pytest.mark.parametrize(("model", "chars", "mode", "reason", "maximum"), [("claude-x", 2559, "on", "BELOW_MIN_CHARS", 1), ("claude-x", 2560, "on", "ACTIVE", 1), ("gpt-4o", 0, "off", "ROLLOUT_OFF", 0), ("gpt-4o", 2560, "on", "NON_CLAUDE_MODEL_SKIP", 0), ("claude-x", 2560, "shadow", "SHADOW_MODE_DRY_RUN", 1), ("claude-x", 2560, "canary", "ACTIVE", 1), ("claude-x", 2559, "shadow", "BELOW_MIN_CHARS", 1)])
def test_decision(ssot: Path, model: str, chars: int, mode: str, reason: str, maximum: int) -> None:
    result = policy.decide_prompt_cache(model, chars, ssot_path=ssot, environ={policy.ROLLOUT_ENV_VAR: mode})
    assert result.reason_code == reason
    assert result.active is (reason == "ACTIVE")
    assert result.rollout_mode == mode
    assert result.min_chars == 2560
    assert result.max_breakpoints == maximum
    assert result.ssot_sha256 == hashlib.sha256(ssot.read_bytes()).hexdigest()
    assert result.static_prefix_id == (f"pcache-{result.ssot_sha256[:12]}" if result.active else None)


def test_accessors(ssot: Path) -> None:
    assert policy.get_token_floors(ssot) == (4096, 1024)
    assert policy.get_min_chars_cli(ssot) == 2560
    assert policy.get_legacy_char_weights(ssot) == (0.25, 0.5, 1.0)
    assert policy.get_breakpoint_limits(ssot) == {"min_chars_direct_default": 2048, "min_chars_direct_sonnet_opus": 3267, "min_chars_direct_haiku": 13067, "max_breakpoints": 1, "max_breakpoints_legacy_cap": 2, "ephemeral_ttl_s": 300, "ttl_1h_s": 3600}
    assert policy.get_calibrated_corpus_weights(ssot) == {"en": 0.3135, "ru": 0.3861, "arl": 0.4, "mixed_ru_code": 0.4167, "code_py": 0.4237, "json": 0.5208, "cjk_wide": 1.0, "unknown": 0.3135}


@pytest.mark.parametrize(("text", "corpus", "expected"), [("", None, 0), ("abcd", None, 1), ("a", None, 1), ("а" * 100, None, 50), ("漢字", None, 2), ("a" * 100, "en", 32), ("а" * 100, "ru", 39), ("a" * 100, "arl", 40), ("a" * 100, "mixed_ru_code", 42), ("a" * 100, "code_py", 43), ("a" * 100, "json", 53), ("a" * 100, "missing", 32), ("a" * 100, "unknown", 32), ("漢字ab", "en", 3), ("", "en", 0), ("\x7f" * 4, None, 1), ("\x80" * 4, None, 2)])
def test_estimate(ssot: Path, text: str, corpus: str | None, expected: int) -> None:
    assert policy.estimate_tokens(text, corpus, ssot_path=ssot) == expected


@pytest.mark.parametrize(("low", "high"), [(0x2E80, 0x9FFF), (0xAC00, 0xD7AF), (0xF900, 0xFAFF)])
def test_wide_boundaries(ssot: Path, low: int, high: int) -> None:
    for cp in (low, high):
        assert policy.estimate_tokens(chr(cp) * 4, ssot_path=ssot) == 4
    for cp in (low - 1, high + 1):
        assert policy.estimate_tokens(chr(cp) * 4, ssot_path=ssot) == 2


def test_kana(ssot: Path) -> None:
    assert policy.estimate_tokens("\u3040\u30ff", ssot_path=ssot) == 2
