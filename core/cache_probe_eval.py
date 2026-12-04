"""Чистая оценка проб кэша и отмен запросов (AD-003, BND-005)."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import cast

from core.usage_wire import extract_cache_read_tokens


def required_probe_repeats(confidence: float = 0.95, max_miss_rate: float = 0.10) -> int:
    """Размер серии без промахов по статистическому критерию AD-003."""
    if not 0 < confidence < 1 or not 0 < max_miss_rate < 1:
        raise ValueError("Вероятности должны находиться строго между 0 и 1")
    return math.ceil(math.log(1.0 - confidence) / math.log(1.0 - max_miss_rate))


def mask_secret_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Сохраняет имена заголовков, скрывая секретные значения (AST-01)."""
    sensitive = ("authorization", "cookie", "token", "secret", "key")
    return {key: "***" if any(s in key.lower() for s in sensitive) else value
            for key, value in headers.items()}


def _mapping(value: object) -> Mapping[str, object]:
    """Сужает недоверенный JSON до словаря без преобразования значений."""
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


def _count(value: object) -> int | None:
    """Принимает только неотрицательные целые, исключая логические значения."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _first_count(source: Mapping[str, object], *keys: str) -> int | None:
    """Возвращает первое корректное числовое поле."""
    return next((n for key in keys if (n := _count(source.get(key))) is not None), None)


def extract_usage_cache_stats(usage: Mapping[str, object] | None) -> dict[str, int | None]:
    """Нормализует счётчики usage; отсутствующее значение остаётся неизвестным."""
    source = usage or {}
    return {"cached_tokens": extract_cache_read_tokens(source),
            "prompt_tokens": _first_count(source, "prompt_tokens", "input_tokens"),
            "completion_tokens": _first_count(source, "completion_tokens", "output_tokens")}


def _hub_turn_error(index: int, status: int | None, stats: Mapping[str, int | None]) -> str:
    """Возвращает текст ошибки хода при неверном HTTP-статусе или промахе кэша."""
    if status != 200:
        return f"Ход {index}: HTTP не равен 200"
    cached, prompt = stats["cached_tokens"], stats["prompt_tokens"]
    if index < 2:
        return ""
    if cached is None or cached <= 0 or prompt is None or cached > prompt:
        return f"Ход {index}: отсутствует корректное попадание в кэш"
    return ""


def evaluate_hub_turns(turns: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Проверяет HTTP и кэш со второго хода, выдавая только безопасные поля."""
    rows: list[dict[str, object]] = []
    reason = "Нужно не менее двух ходов" if len(turns) < 2 else ""
    for index, turn in enumerate(turns, 1):
        stats = extract_usage_cache_stats(_mapping(turn.get("usage", turn)))
        status = _count(turn.get("status", turn.get("status_code")))
        rows.append({"turn": index, "status": status, **stats})
        reason = reason or _hub_turn_error(index, status, stats)
    return {"verdict": "FAIL" if reason else "PASS", "reason": reason or "Кэш подтверждён",
            "turns": rows}


def _events(lines: Iterable[str]) -> list[Mapping[str, object]]:
    """Читает JSONL, пропуская служебный текст и повреждённые строки."""
    events: list[Mapping[str, object]] = []
    for line in lines:
        try:
            value = cast(object, json.loads(line))
        except (ValueError, TypeError):
            continue
        if isinstance(value, Mapping):
            events.append(cast(Mapping[str, object], value))
    return events


def _sum_counts(values: Sequence[object]) -> int | None:
    """Суммирует счётчики только при полноте данных."""
    counts = [_count(value) for value in values]
    if not counts or any(value is None for value in counts):
        return None
    return sum(value for value in counts if value is not None)


def _event_window(
    events: Sequence[Mapping[str, object]],
    finishes: Sequence[Mapping[str, object]],
) -> tuple[int | None, int | None]:
    """Возвращает минимальное время начала и максимальное время завершения шагов."""
    starts = [_count(e.get("timestamp")) for e in events if e.get("type") == "step_start"]
    ends = [_count(e.get("timestamp")) for e in finishes]
    return (
        min((n for n in starts if n is not None), default=None),
        max((n for n in ends if n is not None), default=None),
    )


def _token_sums(finishes: Sequence[Mapping[str, object]]) -> dict[str, int | None]:
    """Суммирует счётчики токенов входа и кэша по завершённым шагам."""
    tokens = [_mapping(_mapping(e.get("part")).get("tokens")) for e in finishes]
    return {
        "tokens_input": _sum_counts([t.get("input") for t in tokens]),
        "tokens_cache_read": _sum_counts([_mapping(t.get("cache")).get("read") for t in tokens]),
        "tokens_cache_write": _sum_counts([_mapping(t.get("cache")).get("write") for t in tokens]),
    }


def parse_opencode_events(lines: Iterable[str]) -> dict[str, object]:
    """Извлекает сессию, окно и сумму счётчиков всех завершённых шагов."""
    events = _events(lines)
    sessions = {e["sessionID"] for e in events if isinstance(e.get("sessionID"), str)}
    finishes = [e for e in events if e.get("type") == "step_finish"]
    start, end = _event_window(events, finishes)
    return {"session_id": next(iter(sessions)) if len(sessions) == 1 else None,
            "start_ms": start, "end_ms": end, "window": (start, end),
            **_token_sums(finishes),
            "events_count": len(events),
            "errors_count": sum(e.get("type") == "error" for e in events)}


def _path_matches(path: str | None, path_filter: str | None) -> bool:
    """Проверяет точное или префиксное совпадение пути запроса с фильтром."""
    if path_filter is None:
        return True
    flt = path_filter.strip()
    if not flt:
        return True
    actual = (path or "").strip()
    if flt.endswith("/"):
        return actual.startswith(flt) or actual == flt.rstrip("/")
    return actual == flt or actual.startswith(flt + "/")


def classify_client_cancelled(
    log_lines: Iterable[str], windows: Sequence[tuple[int, int]], *, path_filter: str | None = None,
) -> dict[str, object]:
    """Сопоставляет отмены с включительными окнами в локальном часовом поясе.

    Сырые строки и произвольные поля лога не возвращаются: в них могут быть ключи.
    Отмена вне любого окна классифицируется как benign_post_turn по AD-003.
    """
    records: list[dict[str, object]] = []
    suspect = benign = unparsed = 0
    for line in log_lines:
        fields = dict(re.findall(r"(?:^|\s)([\w-]+)=([^\s]+)", line))
        if fields.get("outcome") != "client_cancelled":
            continue
        if not _path_matches(fields.get("path"), path_filter):
            continue
        try:
            timestamp = int(datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f").timestamp() * 1000)
        except (ValueError, OverflowError, OSError):
            unparsed += 1
            continue
        inside = any(start <= timestamp <= end for start, end in windows)
        label = "suspect_in_window" if inside else "benign_post_turn"
        suspect += int(inside)
        benign += int(not inside)
        records.append({"timestamp_ms": timestamp, "classification": label})
    counts = {"suspect_in_window": suspect, "benign_post_turn": benign,
              "unparsed_count": unparsed}
    return {**counts, "counts": counts, "records": records}
