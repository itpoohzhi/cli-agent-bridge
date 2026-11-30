"""Wave 0 Red Repro: контрактные тесты SSOT-семантики model-notes для server.py."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import server

_EXPIRES_UTC = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc).timestamp()


def _s1(*rows: str) -> str:
    return (
        "## 1. Оперативные квотные блокировки\n\n"
        "| Модель / транспорт | Статус | Причина | Обновлено | Условие снятия |\n"
        "|---|---|---|---|---|\n"
        + "\n".join(rows)
        + "\n"
    )


def _s1_row(
    cell: str,
    status: str = "LIMIT-BLOCKED",
    until: str = "до 2030-01-01 12:00 MSK",
    reason: str = "quota",
) -> str:
    return f"| {cell} | {status} | {reason} | 2026-11-30 | {until} |"


def _s2(*rows: str) -> str:
    return (
        "## 2. Постоянные запреты\n\n"
        "| Группа | Что | Статус | Нюанс / дата |\n"
        "|---|---|---|---|\n"
        + "\n".join(rows)
        + "\n"
    )


def _write_filter(tmp_path: Path, text: str) -> tuple[Path, server.ModelNotesFilter]:
    notes = tmp_path / "model-notes.md"
    notes.write_text(text, encoding="utf-8")
    return notes, server.ModelNotesFilter(notes)


def _stub_adapter(monkeypatch: pytest.MonkeyPatch, adapter_id: str | None) -> None:
    adapter = None if adapter_id is None else SimpleNamespace(id=adapter_id)
    monkeypatch.setattr(server.BACKENDS, "adapter_for_model", lambda _m: adapter)


def test_pair_blocking_and_one_arg_adapter_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = _s1(_s1_row("`muse-wonder-1.0` / `muse`"))
    _, flt = _write_filter(tmp_path, text)
    assert flt.is_blocked("muse-wonder-1.0", "muse") is True
    assert flt.is_blocked("muse-wonder-1.0", "agy") is False
    _stub_adapter(monkeypatch, "muse")
    assert flt.is_blocked("muse-wonder-1.0") is True
    _stub_adapter(monkeypatch, "agy")
    assert flt.is_blocked("muse-wonder-1.0") is False


@pytest.mark.parametrize("transport_token", ["`bridge`", "`:9882`"])
def test_bridge_transport_blocks_one_arg_regardless_of_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport_token: str
) -> None:
    text = _s1(_s1_row(f"`claude-sonnet-5-5` / {transport_token}"))
    _, flt = _write_filter(tmp_path, text)
    for adapter_id in ("agy", "muse", None):
        _stub_adapter(monkeypatch, adapter_id)
        assert flt.is_blocked("claude-sonnet-5-5") is True


@pytest.mark.parametrize(
    "model_cell", ["`muse-wonder-1.0`", "`muse-wonder-1.0` / все транспорты"]
)
def test_section1_missing_or_wildcard_transport_is_inert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model_cell: str
) -> None:
    text = _s1(_s1_row(model_cell))
    _, flt = _write_filter(tmp_path, text)
    _stub_adapter(monkeypatch, "muse")
    assert flt.is_blocked("muse-wonder-1.0") is False
    assert flt.is_blocked("muse-wonder-1.0", "muse") is False
    assert flt.is_blocked("muse-wonder-1.0", "bridge") is False
    assert "muse-wonder-1.0" not in server._parse_blocked_models(text)


@pytest.mark.parametrize(
    ("status", "expected"),
    [("LIMIT-BLOCKED", True), ("QUOTA_EXHAUSTED", True), ("TEMP OFF", False)],
)
def test_section1_statuses_active_and_temp_off_inert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, expected: bool
) -> None:
    text = _s1(_s1_row("`muse-wonder-1.0` / `muse`", status=status))
    _, flt = _write_filter(tmp_path, text)
    _stub_adapter(monkeypatch, "muse")
    assert flt.is_blocked("muse-wonder-1.0", "muse") is expected
    assert flt.is_blocked("muse-wonder-1.0") is expected
    assert ("muse-wonder-1.0" in server._parse_blocked_models(text)) is expected


@pytest.mark.parametrize(
    "condition",
    ["до 2030-01-01 12:00 MSK", "до 2030-01-01 09:00 UTC", "2030-01-01T09:00:00Z"],
)
def test_expiry_formats_and_inclusive_boundary_parse(condition: str) -> None:
    text = _s1(_s1_row("`claude-sonnet-5-5` / `bridge`", until=condition))
    assert "claude-sonnet-5-5" in server._parse_blocked_models(text, _EXPIRES_UTC - 1)
    assert "claude-sonnet-5-5" not in server._parse_blocked_models(text, _EXPIRES_UTC)
    assert "claude-sonnet-5-5" not in server._parse_blocked_models(text, _EXPIRES_UTC + 1)


@pytest.mark.parametrize(
    "condition",
    ["до 2030-01-01 12:00 MSK", "до 2030-01-01 09:00 UTC", "2030-01-01T09:00:00Z"],
)
def test_expiry_formats_and_inclusive_boundary_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    text = _s1(_s1_row("`claude-sonnet-5-5` / `bridge`", until=condition))
    _, flt = _write_filter(tmp_path, text)
    monkeypatch.setattr(time, "time", lambda: _EXPIRES_UTC - 1)
    assert flt.is_blocked("claude-sonnet-5-5", "bridge") is True
    monkeypatch.setattr(time, "time", lambda: _EXPIRES_UTC)
    assert flt.is_blocked("claude-sonnet-5-5", "bridge") is False
    monkeypatch.setattr(time, "time", lambda: _EXPIRES_UTC + 1)
    assert flt.is_blocked("claude-sonnet-5-5", "bridge") is False


def test_case_insensitive_and_effort_suffix_matching(tmp_path: Path) -> None:
    text = _s1(
        _s1_row("`claude-sonnet-5-5` / `bridge`"),
        _s1_row("`gemini-3.8-flash-high` / `agy`"),
    )
    _, flt = _write_filter(tmp_path, text)
    assert flt.is_blocked("CLAUDE-SONNET-5-5-HIGH", "bridge") is True
    assert flt.is_blocked("CLAUDE-SONNET-5-5-HIGH") is True
    assert flt.is_blocked("CLAUDE-SONNET-5-5", "bridge") is True
    assert flt.is_blocked("GEMINI-3.8-FLASH-HIGH", "agy") is True
    assert flt.is_blocked("gemini-3.8-flash-medium", "agy") is False


def test_qwen4_max_protected_from_effort_stripping(tmp_path: Path) -> None:
    notes, flt = _write_filter(tmp_path, _s1(_s1_row("`qwen4` / `bridge`")))
    assert flt.is_blocked("qwen4", "bridge") is True
    assert flt.is_blocked("qwen4-high", "bridge") is True
    assert flt.is_blocked("qwen4-max", "bridge") is False
    assert flt.is_blocked("qwen4-max") is False
    notes.write_text(
        _s1(_s1_row("`qwen4-max` / `bridge`", reason="quota exact")), encoding="utf-8"
    )
    assert flt.is_blocked("qwen4-max", "bridge") is True
    assert flt.is_blocked("QWEN4-MAX") is True
    assert flt.is_blocked("qwen4", "bridge") is False


def test_slash_inside_backticks_preserves_model_and_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = _s1(_s1_row("`openai/gpt-5` / `codex`"))
    _, flt = _write_filter(tmp_path, text)
    assert "openai/gpt-5" in server._parse_blocked_models(text)
    assert flt.is_blocked("openai/gpt-5", "codex") is True
    assert flt.is_blocked("openai/gpt-5-high", "codex") is True
    assert flt.is_blocked("openai/gpt-5", "agy") is False
    _stub_adapter(monkeypatch, "codex")
    assert flt.is_blocked("openai/gpt-5") is True
    _stub_adapter(monkeypatch, "agy")
    assert flt.is_blocked("openai/gpt-5") is False


def test_section2_unconditional_banned_retired_and_globs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = _s2(
        "| Модели | `legacy-banned` | BANNED | выведена |",
        "| Модели | `muse-spark-1.3` | RETIRED | снята со всех ролей |",
        "| Модели | `gemini-4-argon*` | RETIRED | выведена из ролей |",
        "| Модели | `kimi-k3.1-pro-flex*` | RETIRED / BANNED | запрещена |",
    )
    _, flt = _write_filter(tmp_path, text)
    _stub_adapter(monkeypatch, "agy")
    assert {"legacy-banned", "muse-spark-1.3"} <= server._parse_blocked_models(text)
    for model in (
        "legacy-banned",
        "muse-spark-1.3",
        "gemini-4-argon-high",
        "kimi-k3.1-pro-flex-high",
    ):
        assert flt.is_blocked(model) is True
        assert flt.is_blocked(model, "agy") is True
        assert flt.is_blocked(model, "bridge") is True
    assert flt.is_blocked("gemini-4-neon-high", "agy") is False
    assert flt.is_blocked("kimi-k3.1-pro", "bridge") is False


def test_section2_conditional_rows_do_not_block_unconditionally(tmp_path: Path) -> None:
    text = _s2(
        "| Модели | `cond-model-a` | BANNED | запрещена везде, кроме Architect |",
        "| Модели | `claude-opus-5-5` | RETIRED | Opus уровни ниже high запрещены |",
    )
    _, flt = _write_filter(tmp_path, text)
    parsed = server._parse_blocked_models(text)
    assert "cond-model-a" not in parsed
    assert "claude-opus-5-5" not in parsed
    assert flt.is_blocked("cond-model-a") is False
    assert flt.is_blocked("cond-model-a", "bridge") is False
    assert flt.is_blocked("claude-opus-5-5") is False
    assert flt.is_blocked("claude-opus-5-5", "claude-p") is False


def test_instant_reload_sees_edits_without_stale_ttl(tmp_path: Path) -> None:
    notes, flt = _write_filter(tmp_path, _s1(_s1_row("`muse-wonder-1.0` / `bridge`")))
    assert flt.is_blocked("muse-wonder-1.0", "bridge") is True
    notes.write_text(_s1(), encoding="utf-8")
    assert flt.is_blocked("muse-wonder-1.0", "bridge") is False
    notes.write_text(
        _s1(_s1_row("`muse-ember-1.0` / `bridge`", reason="quota updated now")),
        encoding="utf-8",
    )
    assert flt.is_blocked("muse-ember-1.0", "bridge") is True
    assert flt.is_blocked("muse-ember-1.0") is True


def test_fail_open_on_missing_or_corrupt_utf8(tmp_path: Path) -> None:
    missing_flt = server.ModelNotesFilter(tmp_path / "missing-model-notes.md")
    assert missing_flt.is_blocked("muse-wonder-1.0") is False
    assert missing_flt.is_blocked("muse-wonder-1.0", "muse") is False
    corrupt = tmp_path / "corrupt-model-notes.md"
    corrupt.write_bytes(b"\xff\xfe\xfd invalid utf-8 \x80\x81")
    corrupt_flt = server.ModelNotesFilter(corrupt)
    assert corrupt_flt.is_blocked("muse-wonder-1.0") is False
    assert corrupt_flt.is_blocked("muse-wonder-1.0", "bridge") is False
    notes, flt = _write_filter(tmp_path, _s1(_s1_row("`muse-wonder-1.0` / `bridge`")))
    assert flt.is_blocked("muse-wonder-1.0", "bridge") is True
    notes.write_bytes(b"\xff\xfe\xfd")
    assert flt.is_blocked("muse-wonder-1.0", "bridge") is False
    notes.unlink()
    assert flt.is_blocked("muse-wonder-1.0", "bridge") is False
