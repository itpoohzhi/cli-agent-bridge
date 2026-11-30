"""Wave 0 Red Repro: контрактные тесты табличного разбора §1/§2 model-notes в hard_exclude."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.quarantine_machine.hard_exclude import (
    StaticLayer,
    is_hard_excluded,
    load_static_layer,
    parse_model_notes_bundle,
    parse_model_notes_text,
)


def _s1_table(*rows: str) -> str:
    header = (
        "## 1. Оперативные квотные блокировки (`LIMIT-BLOCKED` / `QUOTA_EXHAUSTED`)\n\n"
        "| Модель / транспорт | Статус | Причина | Обновлено | Условие снятия / обход |\n"
        "|---|---|---|---|---|\n"
    )
    return header + "\n".join(rows) + "\n"


def _s2_table(*rows: str) -> str:
    header = (
        "## 2. Постоянные запреты и выведенные из оркестрации модели (`BANNED` / `RETIRED`)\n\n"
        "| Группа | Что | Статус | Нюанс / дата |\n"
        "|---|---|---|---|\n"
    )
    return header + "\n".join(rows) + "\n"


def _write_json(path: Path, payload: dict[str, object]) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _load_notes_layer(tmp_path: Path, notes_text: str) -> StaticLayer:
    he_path = _write_json(tmp_path / "hard-exclude.json", {"version": 1, "entries": {}})
    notes_path = tmp_path / "model-notes.md"
    notes_path.write_text(notes_text, encoding="utf-8")
    return load_static_layer(he_path, notes_path)


def test_section1_quota_blocks_do_not_enter_static_layer(tmp_path: Path) -> None:
    text = _s1_table(
        "| `muse-wonder-1.0` / `muse`, `muse-cli.sh`, `:9882` "
        "| LIMIT-BLOCKED / QUOTA_EXHAUSTED | квоты исчерпаны | 2026-11-28 | до 2030-01-01 12:00 MSK |",
        "| `muse-ember-1.0` / `muse`, `:9882` "
        "| QUOTA_EXHAUSTED | 429 | 2026-11-28 | до смоука PONG |",
        "| `gpt-6.1-sol` / `codex` "
        "| LIMIT-BLOCKED | quota_window | 2026-11-28 | до 2030-01-01T09:00:00Z |",
    )
    parsed = parse_model_notes_text(text)
    assert parsed == {}

    layer = _load_notes_layer(tmp_path, text)
    assert layer.verified is True
    assert layer.entries == {}
    assert layer.count == 0
    assert is_hard_excluded(layer, "muse-wonder-1.0|muse") is False
    assert is_hard_excluded(layer, "muse-ember-1.0|muse") is False
    assert is_hard_excluded(layer, "gpt-6.1-sol|codex") is False


def test_section1_and_section2_real_format_parse_without_error(tmp_path: Path) -> None:
    text = (
        _s1_table(
            "| `muse-wonder-1.0` / `muse`, `:9882` "
            "| LIMIT-BLOCKED / QUOTA_EXHAUSTED | квоты | 2026-11-28 | до смоука |"
        )
        + "\n"
        + _s2_table(
            "| Транспорты | `droid`, все модели | RETIRED / BANNED | выпилен 21.11.2026 |",
            "| Транспорты | `neuralwatt-flex`, все модели | BANNED | отключён |",
            "| Модели | `gemini-4-argon*` | RETIRED | выведен из ролей |",
            "| Модели | `gpt-5.6-terra*` (устаревшее поколение), `fable`, `gpt-6-astra` "
            "| RETIRED | сняты со всех ролей |",
            "| Модели | `kimi-k3.1-pro-flex*` | RETIRED / BANNED | запрещена |",
            "| Модели | `muse-spark-1.3` | RETIRED | снята со всех ролей |",
            "| Модели | `legacy-banned` | BANNED | выведена |",
            "| Модели | `mimo-v2.6-pro-flex` | OK (узкий допуск `Reviewer`) | допущена узко |",
        )
    )
    parsed = parse_model_notes_text(text)
    assert "muse-wonder-1.0" not in parsed
    assert "muse-wonder-1.0|muse" not in parsed
    assert "muse-spark-1.3" in parsed
    assert "legacy-banned" in parsed

    layer = _load_notes_layer(tmp_path, text)
    assert layer.verified is True
    assert layer.error is None
    assert "muse-wonder-1.0" not in layer.entries
    assert "muse-wonder-1.0|muse" not in layer.entries
    assert is_hard_excluded(layer, "muse-wonder-1.0|muse") is False
    assert is_hard_excluded(layer, "muse-spark-1.3|muse") is True
    assert is_hard_excluded(layer, "legacy-banned|agy") is True
    assert is_hard_excluded(layer, "mimo-v2.6-pro-flex|opencode-go") is False


def test_section2_globs_match_effort_variants_without_false_positives(tmp_path: Path) -> None:
    text = _s2_table(
        "| Модели | `kimi-k3.1-pro-flex*` | RETIRED / BANNED | полностью запрещена |",
        "| Модели | `gemini-4-argon*` | RETIRED | выведен из оркестрации |",
        "| Модели | `gpt-5.6-terra*` (устаревшее поколение), `fable`, `gpt-6-astra` "
        "| RETIRED | сняты со всех ролей |",
    )
    layer = _load_notes_layer(tmp_path, text)
    assert layer.verified is True

    assert is_hard_excluded(layer, "kimi-k3.1-pro-flex-high|neuralwatt-flex") is True
    assert is_hard_excluded(layer, "gemini-4-argon-high|agy") is True
    assert is_hard_excluded(layer, "gpt-5.6-terra-high|codex") is True
    assert is_hard_excluded(layer, "fable|claude-p") is True
    assert is_hard_excluded(layer, "gpt-6-astra|codex") is True

    assert is_hard_excluded(layer, "kimi-k3.1-pro|dashscope-intl") is False
    assert is_hard_excluded(layer, "gemini-4-neon-high|agy") is False
    assert is_hard_excluded(layer, "gpt-6.1-terra-high|codex") is False
    assert is_hard_excluded(layer, "mimo-v2.6-pro-flex|neuralwatt-flex") is False


def test_base_model_ban_matches_effort_suffix_variants(tmp_path: Path) -> None:
    text = _s2_table(
        "| Модели | `kimi-k3.1-pro-flex` | RETIRED / BANNED | полностью запрещена |",
        "| Модели | `glm-5.3-flex`, `glm-5.3` | RETIRED / BANNED | выведена |",
    )
    layer = _load_notes_layer(tmp_path, text)
    assert layer.verified is True

    assert is_hard_excluded(layer, "kimi-k3.1-pro-flex|neuralwatt-flex") is True
    assert is_hard_excluded(layer, "kimi-k3.1-pro-flex-high|neuralwatt-flex") is True
    assert is_hard_excluded(layer, "glm-5.3-medium|neuralwatt-flex") is True
    assert is_hard_excluded(layer, "glm-5.3-flash|neuralwatt") is False
    assert is_hard_excluded(layer, "kimi-k3.1-pro|dashscope-intl") is False


def test_banned_transports_reject_all_models_and_allow_other_transports(tmp_path: Path) -> None:
    text = _s2_table(
        "| Транспорты | `droid`, все модели | RETIRED / BANNED | Factory Droid выпилен |",
        "| Транспорты | `neuralwatt-flex`, все модели | BANNED | запрещённый транспорт |",
    )
    parse_model_notes_text(text)
    layer = _load_notes_layer(tmp_path, text)
    assert layer.verified is True

    assert is_hard_excluded(layer, "claude-sonnet-5-5|droid") is True
    assert is_hard_excluded(layer, "gpt-6.1-sol|droid") is True
    assert is_hard_excluded(layer, "mimo-v2.6-pro-flex|neuralwatt-flex") is True

    assert is_hard_excluded(layer, "claude-sonnet-5-5|claude-p") is False
    assert is_hard_excluded(layer, "mimo-v2.6-pro-flex|opencode-go") is False


def test_qwen4_max_does_not_false_positive_on_qwen4(tmp_path: Path) -> None:
    text = _s2_table("| Модели | `qwen4` | RETIRED | выпилен |")
    notes_layer = _load_notes_layer(tmp_path, text)
    assert notes_layer.verified is True
    assert is_hard_excluded(notes_layer, "qwen4|dashscope-intl") is True
    assert is_hard_excluded(notes_layer, "qwen4-high|dashscope-intl") is True
    assert is_hard_excluded(notes_layer, "qwen4-max|dashscope-intl") is False

    he_path = _write_json(
        tmp_path / "qwen-v1.json",
        {"version": 1, "entries": {"qwen4": {"status": "RETIRED", "source": "hard-exclude.json"}}},
    )
    json_layer = load_static_layer(he_path)
    assert json_layer.verified is True
    assert is_hard_excluded(json_layer, "qwen4|dashscope-intl") is True
    assert is_hard_excluded(json_layer, "qwen4-high|dashscope-intl") is True
    assert is_hard_excluded(json_layer, "qwen4-max|dashscope-intl") is False


def test_fail_closed_when_static_layer_unverified(tmp_path: Path) -> None:
    unverified = StaticLayer(verified=False, entries={}, digest="", count=0, error="broken")
    assert is_hard_excluded(unverified, "claude-sonnet-5-5|claude-p") is True
    assert is_hard_excluded(unverified, "qwen4-max|dashscope-intl") is True

    missing_layer = load_static_layer(tmp_path / "missing-hard-exclude.json")
    assert missing_layer.verified is False
    assert is_hard_excluded(missing_layer, "claude-sonnet-5-5|claude-p") is True

    bad_notes_layer = _load_notes_layer(tmp_path, "## 2. Постоянные запреты\n```markdown\nunclosed\n")
    assert bad_notes_layer.verified is False
    assert is_hard_excluded(bad_notes_layer, "claude-sonnet-5-5|claude-p") is True


def test_legacy_directives_and_commonmark_fences_backward_compat(tmp_path: Path) -> None:
    text = (
        "## §1\n"
        "legacy-banned: BANNED\n"
        "```markdown\n"
        "fenced-backtick: BANNED\n"
        "```\n"
        "## §2\n"
        "`pair-retired|agy`: RETIRED\n"
        "- legacy-undated: UNDATED\n"
        "~~~\n"
        "fenced-tilde|codex: RETIRED\n"
        "~~~\n"
    )
    parsed = parse_model_notes_text(text)
    assert set(parsed) == {"legacy-banned", "pair-retired|agy", "legacy-undated"}

    layer = _load_notes_layer(tmp_path, text)
    assert layer.verified is True
    assert is_hard_excluded(layer, "legacy-banned|codex") is True
    assert is_hard_excluded(layer, "pair-retired|agy") is True
    assert is_hard_excluded(layer, "pair-retired|codex") is False
    assert is_hard_excluded(layer, "legacy-undated|agy") is True
    assert is_hard_excluded(layer, "fenced-backtick|agy") is False
    assert is_hard_excluded(layer, "fenced-tilde|codex") is False

    with pytest.raises(ValueError, match="unclosed fenced code block"):
        parse_model_notes_text("## §1\n```\nstill-open: BANNED\n")


def test_v1_hard_exclude_json_without_prefixes_or_banned_transports(tmp_path: Path) -> None:
    dict_path = _write_json(
        tmp_path / "v1-dict.json",
        {
            "version": 1,
            "entries": {
                "legacy-m": {"status": "BANNED", "source": "hard-exclude.json"},
                "scoped-m|agy": {"status": "RETIRED", "source": "hard-exclude.json"},
            },
        },
    )
    dict_layer = load_static_layer(dict_path)
    assert dict_layer.verified is True
    assert dict_layer.error is None
    assert dict_layer.count == 2
    assert is_hard_excluded(dict_layer, "legacy-m|codex") is True
    assert is_hard_excluded(dict_layer, "scoped-m|agy") is True
    assert is_hard_excluded(dict_layer, "scoped-m|codex") is False
    assert is_hard_excluded(dict_layer, "claude-sonnet-5-5|claude-p") is False

    empty_layer = load_static_layer(_write_json(tmp_path / "v1-empty.json", {}))
    assert empty_layer.verified is True
    assert empty_layer.count == 0
    assert is_hard_excluded(empty_layer, "claude-sonnet-5-5|claude-p") is False

    list_path = _write_json(tmp_path / "v1-list.json", {"version": 1, "entries": ["list-banned"]})
    list_layer = load_static_layer(list_path)
    assert list_layer.verified is True
    assert is_hard_excluded(list_layer, "list-banned|agy") is True


def test_digest_is_canonical_for_prefix_order_and_notes(tmp_path: Path) -> None:
    payload = {"version": 1, "entries": {}, "prefixes": ["b-", "a-"]}
    first = load_static_layer(_write_json(tmp_path / "first.json", payload))
    payload["prefixes"] = ["a-", "b-"]
    second = load_static_layer(_write_json(tmp_path / "second.json", payload))
    assert first.prefixes == second.prefixes == ("a-", "b-")
    assert first.digest == second.digest

    notes = _s2_table("| Модели | `a-*`, `b-*` | RETIRED | canonical prefixes |")
    notes_layer = _load_notes_layer(tmp_path, notes)
    assert notes_layer.prefixes == ("a-", "b-")
    assert notes_layer.digest == first.digest


def test_model_notes_bundle_round_trips_through_compiled_json(tmp_path: Path) -> None:
    notes = _s2_table(
        "| Транспорты | `neuralwatt-flex`, все модели | BANNED | transport |",
        "| Транспорты | `agy`, все модели | BANNED | transport |",
        "| Модели | `kimi-k3.1-pro-flex*` | RETIRED | model |",
        "| Модели | `gemini-4-argon*` | RETIRED | model |",
        "| Модели | `gpt-5.6-terra*` | RETIRED | model |",
    )
    entries, prefixes, transports = parse_model_notes_bundle(notes, "notes.md")
    compiled = _write_json(
        tmp_path / "compiled.json",
        {
            "version": 1,
            "entries": entries,
            "prefixes": list(prefixes),
            "banned_transports": sorted(transports),
        },
    )
    layer = load_static_layer(compiled, None)
    assert all(
        is_hard_excluded(layer, key)
        for key in (
            "kimi-k3.1-pro-flex-high|neuralwatt-flex",
            "gemini-4-argon-high|agy",
            "gpt-5.6-terra-high|codex",
        )
    )
    assert is_hard_excluded(layer, "claude-sonnet-5-5|claude-p") is False
