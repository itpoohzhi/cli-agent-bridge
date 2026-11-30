"""Unit tests for core.model_notes_filter (Wave 1-B)."""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from core.model_notes_filter import ModelNotesFilter, NotesSnapshot, parse_blocked_models

_EXPIRES_UTC = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc).timestamp()


def _s1(*rows: str) -> str:
    header = (
        "## 1. Оперативные квотные блокировки\n\n"
        "| Модель / транспорт | Статус | Причина | Обновлено | Условие снятия |\n"
        "|---|---|---|---|---|\n"
    )
    return header + "\n".join(rows) + "\n"


def _s1_row(
    cell: str,
    status: str = "LIMIT-BLOCKED",
    until: str = "до 2030-01-01 12:00 MSK",
) -> str:
    return f"| {cell} | {status} | quota | 2026-11-30 | {until} |"


def _s2(*rows: str) -> str:
    header = (
        "## 2. Постоянные запреты\n\n"
        "| Группа | Что | Статус | Нюанс / дата |\n"
        "|---|---|---|---|\n"
    )
    return header + "\n".join(rows) + "\n"


def _spy_read_text(monkeypatch: pytest.MonkeyPatch, target: Path) -> list[int]:
    calls: list[int] = []
    orig = Path.read_text

    def _wrapped(self: Path, *args: object, **kwargs: object) -> str:
        if self == target:
            calls.append(1)
        return orig(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _wrapped)
    return calls


def test_default_ttl_zero_instant_reload_and_4field_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = tmp_path / "model-notes.md"
    notes.write_text(_s1(_s1_row("`muse-wonder-1.0` / `bridge`")), encoding="utf-8")
    flt = ModelNotesFilter(notes)
    assert flt.is_blocked("muse-wonder-1.0") is True
    assert flt.is_blocked("muse-ember-1.0") is False

    # Atomic replace with same length changes inode/ctime -> 4-field signature catches it
    replacement = tmp_path / "model-notes.tmp"
    replacement.write_text(_s1(_s1_row("`muse-ember-1.0` / `bridge`")), encoding="utf-8")
    st_old = notes.stat()
    os.utime(replacement, ns=(st_old.st_atime_ns, st_old.st_mtime_ns))
    replacement.replace(notes)
    assert flt.is_blocked("muse-wonder-1.0") is False
    assert flt.is_blocked("muse-ember-1.0") is True

    # Invalid / negative / non-finite env TTL falls back to 0.0 (instant reload)
    monkeypatch.setenv("BRIDGE_MODEL_NOTES_PATH", str(notes))
    env_flt = ModelNotesFilter()
    for bad in ("bad", "-5", "nan", "inf"):
        monkeypatch.setenv("BRIDGE_MODEL_NOTES_CACHE_TTL_S", bad)
        notes.write_text(_s1(_s1_row(f"`m-{bad}` / `bridge`")), encoding="utf-8")
        assert env_flt.is_blocked(f"m-{bad}") is True


def test_fast_path_skips_read_text_when_signature_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = tmp_path / "model-notes.md"
    notes.write_text(_s1(_s1_row("`claude-sonnet-5-5` / `bridge`")), encoding="utf-8")
    reads = _spy_read_text(monkeypatch, notes)
    flt = ModelNotesFilter(notes)

    assert flt.is_blocked("claude-sonnet-5-5") is True
    assert flt.is_blocked("claude-sonnet-5-5", "agy") is True
    assert flt.is_blocked("other-model", "agy") is False
    assert len(reads) == 1

    notes.write_text(_s1(_s1_row("`other-model` / `agy`")), encoding="utf-8")
    assert flt.is_blocked("other-model", "agy") is True
    assert len(reads) == 2


def test_explicit_ttl_caches_until_expiry_or_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = tmp_path / "model-notes.md"
    notes.write_text(_s1(_s1_row("`muse-wonder-1.0` / `bridge`")), encoding="utf-8")
    reads = _spy_read_text(monkeypatch, notes)
    flt = ModelNotesFilter(notes, ttl_s=10.0)

    assert flt.is_blocked("muse-wonder-1.0") is True
    notes.write_text(_s1(), encoding="utf-8")
    assert flt.is_blocked("muse-wonder-1.0") is True
    assert len(reads) == 1

    flt.expires_at = 0
    assert flt.expires_at == 0.0
    assert flt.is_blocked("muse-wonder-1.0") is False
    assert len(reads) == 2


def test_non_blocking_fallback_when_fs_exceeds_read_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = tmp_path / "model-notes.md"
    notes.write_text(_s1(_s1_row("`muse-wonder-1.0` / `bridge`")), encoding="utf-8")
    flt = ModelNotesFilter(notes)
    assert flt.is_blocked("muse-wonder-1.0") is True

    monkeypatch.setenv("BRIDGE_MODEL_NOTES_READ_BUDGET_S", "0.01")
    notes.write_text(_s1(), encoding="utf-8")
    release, entered = threading.Event(), threading.Event()
    orig_stat = Path.stat

    def _slow_stat(self: Path, *args: object, **kwargs: object) -> object:
        if self == notes:
            entered.set()
            release.wait(0.5)
        return orig_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", _slow_stat)
    started = time.monotonic()
    try:
        assert flt.is_blocked("muse-wonder-1.0") is True
        assert time.monotonic() - started < 0.04
        assert entered.wait(0.05)
        second_start = time.monotonic()
        assert flt.is_blocked("muse-wonder-1.0") is True
        assert time.monotonic() - second_start < 0.01
    finally:
        release.set()
    deadline = time.monotonic() + 0.5
    while flt.is_blocked("muse-wonder-1.0") and time.monotonic() < deadline:
        time.sleep(0.005)
    assert flt.is_blocked("muse-wonder-1.0") is False


def test_fail_open_missing_deleted_and_corrupt_utf8(tmp_path: Path) -> None:
    missing = ModelNotesFilter(tmp_path / "absent.md")
    assert missing.is_blocked("muse-wonder-1.0") is False
    assert missing.is_blocked("muse-wonder-1.0", "muse") is False

    notes = tmp_path / "model-notes.md"
    notes.write_text(_s1(_s1_row("`muse-wonder-1.0` / `bridge`")), encoding="utf-8")
    flt = ModelNotesFilter(notes)
    assert flt.is_blocked("muse-wonder-1.0") is True

    notes.write_bytes(b"\xff\xfe\xfd invalid utf-8 \x80")
    assert flt.is_blocked("muse-wonder-1.0") is False

    notes.write_text(_s1(_s1_row("`muse-wonder-1.0` / `bridge`")), encoding="utf-8")
    assert flt.is_blocked("muse-wonder-1.0") is True
    notes.unlink()
    assert flt.is_blocked("muse-wonder-1.0") is False


def test_section2_and_section1_pair_and_bridge_blocking(tmp_path: Path) -> None:
    text = (
        _s1(
            _s1_row("`muse-wonder-1.0` / `muse`"),
            _s1_row("`claude-sonnet-5-5` / `:9882`"),
            _s1_row("`inert-wildcard` / все транспорты"),
            _s1_row("`inert-tempoff` / `bridge`", status="TEMP OFF"),
        )
        + "\n"
        + _s2(
            "| Транспорты | `droid`, все модели | RETIRED / BANNED | выпилен |",
            "| Модели | `legacy-banned` | BANNED | выведена |",
            "| Модели | `gemini-4-argon*` | RETIRED | снята |",
            "| Модели | `qwen4` | RETIRED | снята |",
            "| Модели | `cond-a` | BANNED | запрещена везде, кроме Architect |",
        )
    )
    notes = tmp_path / "model-notes.md"
    notes.write_text(text, encoding="utf-8")
    flt = ModelNotesFilter(notes)

    assert flt.is_blocked("legacy-banned-high", "agy") is True
    assert flt.is_blocked("GEMINI-4-ARGON-HIGH", "agy") is True
    assert flt.is_blocked("any-model", "droid") is True
    assert flt.is_blocked("qwen4-high", "agy") is True
    assert flt.is_blocked("qwen4-max", "agy") is False
    assert flt.is_blocked("cond-a", "agy") is False
    assert flt.is_blocked("claude-sonnet-5-5", "agy") is True
    assert flt.is_blocked("muse-wonder-1.0", "muse") is True
    assert flt.is_blocked("muse-wonder-1.0", "agy") is False
    assert flt.is_blocked("inert-wildcard", "bridge") is False
    assert flt.is_blocked("inert-tempoff", "bridge") is False


def test_quota_check_and_transport_resolver_injections(tmp_path: Path) -> None:
    text = (
        _s1(_s1_row("`muse-wonder-1.0` / `muse`"))
        + "\n"
        + _s2("| Транспорты | `droid`, все модели | BANNED | выпилен |")
    )
    notes = tmp_path / "model-notes.md"
    notes.write_text(text, encoding="utf-8")
    routes = {"muse-wonder-1.0": "muse", "droid-model": "droid", "free-model": "agy"}
    flt = ModelNotesFilter(
        notes,
        quota_check=lambda m: m == "quota-tripped",
        transport_resolver=lambda m: routes.get(m),
    )

    assert flt.is_blocked("quota-tripped") is True
    assert flt.is_blocked("muse-wonder-1.0") is True
    assert flt.is_blocked("muse-wonder-1.0", "agy") is False
    assert flt.is_blocked("droid-model") is True
    assert flt.is_blocked("droid-model", "agy") is False
    assert flt.is_blocked("free-model") is False


def test_dynamic_expiry_without_rereading_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = tmp_path / "model-notes.md"
    notes.write_text(
        _s1(_s1_row("`claude-sonnet-5-5` / `bridge`", until="до 2030-01-01 12:00 MSK")),
        encoding="utf-8",
    )
    reads = _spy_read_text(monkeypatch, notes)
    flt = ModelNotesFilter(notes)

    monkeypatch.setattr(time, "time", lambda: _EXPIRES_UTC - 1.0)
    assert flt.is_blocked("claude-sonnet-5-5") is True
    monkeypatch.setattr(time, "time", lambda: _EXPIRES_UTC)
    assert flt.is_blocked("claude-sonnet-5-5") is False
    monkeypatch.setattr(time, "time", lambda: _EXPIRES_UTC + 1.0)
    assert flt.is_blocked("claude-sonnet-5-5") is False
    assert len(reads) == 1


def test_parse_blocked_models_projection_and_snapshot_types() -> None:
    text = (
        _s1(
            _s1_row("`muse-wonder-1.0` / `muse`", until="до 2030-01-01 12:00 MSK"),
            _s1_row("`claude-sonnet-5-5` / `:9882`", until="2030-01-01T09:00:00Z"),
            _s1_row("`inert-all` / все транспорты", until="до 2030-01-01 12:00 MSK"),
        )
        + "\n"
        + _s2(
            "| Модели | `legacy-banned` | BANNED | выведена |",
            "| Модели | `cond-only` | BANNED | запрещена везде, кроме Architect |",
        )
    )
    active = parse_blocked_models(text, _EXPIRES_UTC - 1.0)
    assert active == frozenset({"muse-wonder-1.0", "claude-sonnet-5-5", "legacy-banned"})
    assert parse_blocked_models(text, _EXPIRES_UTC - 1.0, transport="muse-cli.sh") == frozenset(
        {"muse-wonder-1.0", "legacy-banned"}
    )
    assert parse_blocked_models(text, _EXPIRES_UTC - 1.0, transport="bridge") == frozenset(
        {"claude-sonnet-5-5", "legacy-banned"}
    )
    assert parse_blocked_models(text, _EXPIRES_UTC) == frozenset({"legacy-banned"})
    assert parse_blocked_models(text, _EXPIRES_UTC + 1.0) == frozenset({"legacy-banned"})

    snap = NotesSnapshot((), frozenset({"a"}), ("p-",), frozenset({"droid"}), (1, 2, 3, 4))
    assert snap.signature == (1, 2, 3, 4)
