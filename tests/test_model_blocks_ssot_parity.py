"""Hermetic unit tests and canonical parity tests for core.model_blocks_ssot."""
from __future__ import annotations

import importlib.util
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

from core import model_blocks_ssot as ssot

DEFAULT_CANON_PATH = str(
    Path.home() / "work/ai_harness/skils/panel-backends/scripts/model_blocks_ssot.py"
)
FIXED_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC).timestamp()

CORPUS_MD = """\
# Model Notes Fixture

## 1. Активные ограничения
| Модель / транспорт | Статус | Причина | Обновлено | Снятие |
| --- | --- | --- | --- | --- |
| `gemini-3.8-flash` / `agy-cli.sh`, `:9882` | **LIMIT-BLOCKED** | 429 | 2026-11-30 | до 2026-11-30 16:00 MSK |
| `qwen4-max` / `dashscope-intl` | QUOTA_EXHAUSTED | quota | 2026-11-30 | 2026-11-30T15:30:00Z |
| `deepseek-v4` / `neuralwatt` | LIMIT-BLOCKED | old | 2026-11-30 | до 2026-11-30 15:00 MSK |
| `muse-1` / `muse` | TEMP OFF | manual | 2026-11-30 | до ручной чистки |
| `openai/gpt-5` / `codex-lb`, `:9882` | LIMIT-BLOCKED | rate | 2026-11-30 | до ручной чистки |
| `claude-haiku-*` / `:10830/go/v1` | LIMIT_BLOCKED | burst | 2026-11-30 | до 2026-11-30 13:00 UTC |
| `gemini-3.8-pro-high` / `agy` | LIMIT-BLOCKED | tier | 2026-11-30 | до 2026-12-01 00:00 UTC |
| `glm-5.3-flash` / все транспорты | LIMIT-BLOCKED | wild | 2026-11-30 | до 2026-12-01 00:00 UTC |
| `mystery-1` / `unknown-tr` | LIMIT-BLOCKED | bad | 2026-11-30 | до 2026-12-01 00:00 UTC |

## 2. Постоянные запреты
| Группа | Модели / транспорты | Статус | Примечание |
| --- | --- | --- | --- |
| Legacy | `old-model`, `legacy-*`, `droid` | **BANNED** | навсегда |
| Retired | `gpt-3.5-turbo`, `o1-preview` | RETIRED | сняты |
| Cond1 | `claude-sonnet-4` | BANNED | кроме критических задач |
| Cond2 | `claude-opus-4` | BANNED | запрещено, но Opus уровни допустимы |
| Active | `gemini-3.8-flash` | ACTIVE | рабочий слот |
"""


def _load_canon_module() -> ModuleType:
    raw_path = os.environ.get("BRIDGE_MODEL_BLOCKS_SSOT_PATH", DEFAULT_CANON_PATH)
    path = Path(raw_path)
    if not path.is_file():
        # CI Parity: внешний sibling-репозиторий skils (macOS Google Drive) отсутствует
        # на GitHub Actions. Skip допустим только для неявного пути в CI; явный override
        # и локальный запуск остаются fail-closed.
        explicit_override = "BRIDGE_MODEL_BLOCKS_SSOT_PATH" in os.environ
        in_ci = os.environ.get("CI", "").lower() in ("1", "true", "yes")
        if not explicit_override and in_ci:
            pytest.skip(f"External sibling repo skils unavailable in CI: {path}")
        pytest.fail(f"Canonical model_blocks_ssot.py missing (fail-closed): {path}")
    spec = importlib.util.spec_from_file_location("_canon_model_blocks_ssot", path)
    if spec is None or spec.loader is None:
        pytest.fail(f"Failed to create import spec for canonical SSOT: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_strip_effort_and_protected_base_models() -> None:
    assert ssot.strip_effort("qwen4-max") == "qwen4-max"
    assert ssot.strip_effort("  QWEN4-MAX ") == "qwen4-max"
    assert ssot.strip_effort("gemini-3.8-flash-high") == "gemini-3.8-flash"
    assert ssot.strip_effort("claude-sonnet-4-xhigh") == "claude-sonnet-4"
    assert ssot.strip_effort("gpt-5-low") == "gpt-5"
    assert ssot.strip_effort("gpt-5-off") == "gpt-5"
    assert ssot.strip_effort("gpt-5-medium") == "gpt-5"
    assert ssot.strip_effort("gpt-5-max") == "gpt-5"
    assert ssot.strip_effort("openai/gpt-5") == "openai/gpt-5"
    derived = ssot.derive_protected_base_models({"custom-max": {}, "other": {}})
    assert derived == frozenset({"custom-max"})
    assert ssot.strip_effort("custom-max", derived) == "custom-max"


def test_normalize_transport_aliases_and_unknown() -> None:
    cases = [
        ("agy-cli.sh", "agy"),
        ("`agy.real`", "agy"),
        (":9882", "bridge"),
        (":10830/go/v1", "opencode-go"),
        (":10830/neuralwatt/v1", "neuralwatt"),
        (":10830/sg-qwen", "dashscope-intl"),
        (":10830/cloudru/v1", "cloudru"),
        ("codex-lb", "codex"),
        (":2455", "codex"),
        ("claude", "claude-p"),
        ("custom-unknown", "custom-unknown"),
    ]
    for raw, expected in cases:
        assert ssot.normalize_transport(raw) == expected


def test_parse_expiry_utc_formats_and_invalid() -> None:
    msk_ts = ssot.parse_expiry_utc("до 2026-11-30 15:00 MSK")
    utc_ts = ssot.parse_expiry_utc("до 2026-11-30 12:00 UTC")
    iso_z = ssot.parse_expiry_utc("2026-11-30T12:00:00Z")
    iso_off = ssot.parse_expiry_utc("2026-11-30T15:00:00+03:00")
    assert msk_ts == FIXED_NOW
    assert utc_ts == FIXED_NOW
    assert iso_z == FIXED_NOW
    assert iso_off == FIXED_NOW
    assert ssot.parse_expiry_utc("до 2026-02-31 12:00 MSK") == 0.0
    assert ssot.parse_expiry_utc("2026-13-45T00:00Z") == 0.0
    assert ssot.parse_expiry_utc("до ручной чистки владельцем") is None
    assert ssot.parse_expiry_utc("") is None


def test_parse_section1_blocks_statuses_expiry_and_slash() -> None:
    entries = ssot.parse_section1_blocks(CORPUS_MD, now_utc=FIXED_NOW)
    models = [e.models for e in entries]
    assert ("gemini-3.8-flash",) in models
    assert ("qwen4-max",) in models
    assert ("openai/gpt-5",) in models
    assert ("claude-haiku-*",) in models
    assert ("deepseek-v4",) not in models
    assert ("muse-1",) not in models

    gpt_entry = next(e for e in entries if e.models == ("openai/gpt-5",))
    assert gpt_entry.transports == frozenset({"codex", "bridge"})
    assert gpt_entry.status == "LIMIT-BLOCKED"
    assert gpt_entry.expires_utc is None

    qwen_entry = next(e for e in entries if e.models == ("qwen4-max",))
    assert qwen_entry.status == "QUOTA_EXHAUSTED"
    assert qwen_entry.transports == frozenset({"dashscope-intl"})

    wild_entry = next(e for e in entries if e.models == ("glm-5.3-flash",))
    assert wild_entry.transports == frozenset()

    all_entries = ssot.parse_section1_blocks(CORPUS_MD, now_utc=None)
    assert any(e.models == ("deepseek-v4",) for e in all_entries)


def test_is_pair_blocked_and_candidate_transports() -> None:
    entries = ssot.parse_section1_blocks(CORPUS_MD, now_utc=FIXED_NOW)
    assert ssot.is_pair_blocked(entries, "gemini-3.8-flash-low", "agy-cli.sh")
    assert ssot.is_pair_blocked(entries, "gemini-3.8-flash", ":9882")
    assert not ssot.is_pair_blocked(entries, "gemini-3.8-flash", "codex")
    assert ssot.is_pair_blocked(entries, "gemini-3.8-pro-high", "agy")
    assert not ssot.is_pair_blocked(entries, "gemini-3.8-pro-low", "agy")
    assert ssot.is_pair_blocked(entries, "openai/gpt-5", "codex")
    assert ssot.is_pair_blocked(entries, "claude-haiku-4.5", "opencode-go")
    assert not ssot.is_pair_blocked(entries, "glm-5.3-flash", None)
    assert not ssot.is_pair_blocked(entries, "muse-1", "muse")
    assert ssot.is_model_blocked_for_transports(
        entries, "gemini-3.8-flash", ("bridge", "agy")
    )
    assert not ssot.is_model_blocked_for_transports(
        entries, "qwen4-max", ("bridge", "dashscope-intl")
    )


def test_parse_section2_bans_and_denied_sets() -> None:
    bans = ssot.parse_section2_bans(CORPUS_MD)
    assert len(bans) == 2
    assert {b.status for b in bans} == {"BANNED", "RETIRED"}
    denied_models, denied_prefixes, denied_trs = ssot.section2_denied_sets(CORPUS_MD)
    assert denied_models == frozenset({"old-model", "gpt-3.5-turbo", "o1-preview"})
    assert denied_prefixes == frozenset({"legacy-"})
    assert denied_trs == frozenset({"droid"})
    assert "claude-sonnet-4" not in denied_models
    assert "claude-opus-4" not in denied_models
    assert "gemini-3.8-flash" not in denied_models


def test_canon_missing_path_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = tmp_path / "does_not_exist_model_blocks_ssot.py"
    monkeypatch.setenv("BRIDGE_MODEL_BLOCKS_SSOT_PATH", str(missing))
    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception):
        _load_canon_module()


def test_canon_missing_default_skips_in_ci(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """В CI без явного override отсутствующий canon-путь по умолчанию даёт skip."""
    missing = tmp_path / "missing_default_model_blocks_ssot.py"
    monkeypatch.delenv("BRIDGE_MODEL_BLOCKS_SSOT_PATH", raising=False)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(sys.modules[__name__], "DEFAULT_CANON_PATH", str(missing))
    with pytest.raises(pytest.skip.Exception):
        _load_canon_module()


def test_public_names_parity_with_canon() -> None:
    canon = _load_canon_module()
    local_names = sorted(n for n in dir(ssot) if not n.startswith("_"))
    canon_names = sorted(n for n in dir(canon) if not n.startswith("_"))
    assert local_names == canon_names
    assert "parse_section1_blocks" in local_names
    assert "section2_denied_sets" in local_names


def _snapshot_helpers(mod: ModuleType) -> dict[str, object]:
    models = ["qwen4-max", "gemini-3.8-flash-high", "openai/gpt-5", "unknown-x"]
    trs = ["agy-cli.sh", ":9882", ":10830/go/v1", "codex-lb", "bogus"]
    exps = [
        "до 2026-11-30 15:00 MSK",
        "до 2026-11-30 12:00 UTC",
        "2026-11-30T15:00:00+03:00",
        "до 2026-02-31 12:00 MSK",
        "до ручной чистки",
    ]
    return {
        "strip": [mod.strip_effort(m) for m in models],
        "protected": mod.derive_protected_base_models({"qwen4-max": 1, "foo": 2}),
        "norm": [mod.normalize_transport(t) for t in trs],
        "cli": [mod.cli_transports(m) for m in models],
        "cand": [mod.all_candidate_transports(m) for m in models],
        "expiry": [mod.parse_expiry_utc(e) for e in exps],
        "fmt": mod.format_msk_until(FIXED_NOW),
        "parse_trs": [mod.parse_transports(p) for p in ("`agy`, `:9882`", "все транспорты", "")],
        "notes_path": mod.resolve_notes_path_pure(None, {"HOME": "/tmp/h"}, "/real", strict_isolated=True),
    }


def _snapshot_parsing_and_matching(mod: ModuleType) -> dict[str, object]:
    entries = mod.parse_section1_blocks(CORPUS_MD, now_utc=FIXED_NOW)
    entries_all = mod.parse_section1_blocks(CORPUS_MD, now_utc=None)
    checks = [
        ("gemini-3.8-flash-high", "agy"),
        ("gemini-3.8-pro-low", "agy"),
        ("openai/gpt-5", "codex"),
        ("claude-haiku-4.5", "opencode-go"),
        ("glm-5.3-flash", None),
    ]
    return {
        "s1_now": entries,
        "s1_all": entries_all,
        "matches": [
            mod.model_matches_pattern(m, p)
            for m, p in [
                ("gemini-3.8-flash-high", "gemini-3.8-flash"),
                ("gemini-3.8-pro-low", "gemini-3.8-pro-high"),
                ("claude-haiku-4.5", "claude-haiku-*"),
                ("qwen4-max", "qwen4-max"),
            ]
        ],
        "pair": [mod.is_pair_blocked(entries, m, t) for m, t in checks],
        "all_tr": [
            mod.is_model_blocked_for_transports(entries, "gemini-3.8-flash", ("bridge", "agy")),
            mod.is_model_blocked_for_transports(entries, "qwen4-max", ("bridge", "dashscope-intl")),
        ],
        "active_pat": [mod.active_patterns_for_transport(entries, t) for t in ("agy", "bridge", None)],
        "blocked_tr": [mod.blocked_transports_for_model(entries, m) for m in ("openai/gpt-5", "muse-1")],
        "s2_bans": mod.parse_section2_bans(CORPUS_MD),
        "s2_denied": mod.section2_denied_sets(CORPUS_MD),
    }


def _snapshot_lint_and_mutation(mod: ModuleType) -> dict[str, object]:
    lint_base = mod.lint_model_notes(CORPUS_MD, now_utc=FIXED_NOW)
    lint_cov = mod.lint_model_notes(
        CORPUS_MD, now_utc=FIXED_NOW, require_full_coverage=("qwen4-max", "gemini-3.8-flash")
    )
    spec_blk = mod.BlockMutationSpec(
        action="block",
        models=("gpt-5",),
        transports=("codex", "bridge"),
        expires="2026-12-01 12:00 MSK",
        reason="smoke",
    )
    plan_blk = mod.plan_block_mutation(CORPUS_MD, spec_blk, now_utc=FIXED_NOW)
    rb_blk = mod.verify_mutation_readback(plan_blk.after_text, spec_blk, now_utc=FIXED_NOW)
    spec_unblk = mod.BlockMutationSpec(action="unblock", models=("openai/gpt-5",), transports=("codex",))
    plan_unblk = mod.plan_block_mutation(CORPUS_MD, spec_unblk, now_utc=FIXED_NOW)
    rb_unblk = mod.verify_mutation_readback(plan_unblk.after_text, spec_unblk, now_utc=FIXED_NOW)
    return {
        "lint_base": lint_base,
        "lint_cov": lint_cov,
        "plan_blk": plan_blk,
        "rb_blk": rb_blk,
        "plan_unblk": plan_unblk,
        "rb_unblk": rb_unblk,
    }


def test_behavioral_parity_with_canon() -> None:
    canon = _load_canon_module()
    assert _snapshot_helpers(ssot) == _snapshot_helpers(canon)
    assert _snapshot_parsing_and_matching(ssot) == _snapshot_parsing_and_matching(canon)
    assert _snapshot_lint_and_mutation(ssot) == _snapshot_lint_and_mutation(canon)


def test_unblock_whole_entry_without_transports() -> None:
    """Снятие без указания транспортов удаляет запись модели со списком транспортов."""
    spec = ssot.BlockMutationSpec(action="unblock", models=("openai/gpt-5",))
    plan = ssot.plan_block_mutation(CORPUS_MD, spec, now_utc=FIXED_NOW)
    assert plan.after_text != CORPUS_MD
    assert all(e.models != ("openai/gpt-5",) for e in ssot.parse_section1_blocks(plan.after_text, now_utc=FIXED_NOW))
