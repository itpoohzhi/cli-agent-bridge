"""Read-only fail-closed загрузчик статического слоя hard_exclude (AD-010, CD-003)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import parse_pair_key

VALID_STATUSES: frozenset[str] = frozenset({"BANNED", "RETIRED", "UNDATED"})
_ATX_HDR_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]|$)")
_SECTION_HDR_RE = re.compile(
    r"^ {0,3}#{1,4}[ \t]+(?:§\s*[12]\b|[12]\.\s|\S.*§\s*[12]\b)"
)
_OPEN_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CLOSE_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
_DIRECTIVE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?`?([^`:\s|]+(?:\|[^`:\s|]+)?)`?\s*[:\-—]\s*(BANNED|RETIRED|UNDATED)\b"
)
_STATUS_MARKER_RE = re.compile(r"\b(BANNED|RETIRED|UNDATED)\b")


@dataclass(frozen=True)
class StaticLayer:
    verified: bool
    entries: dict[str, dict[str, str]]
    digest: str
    count: int
    error: str | None = None


def _validate_static_key(key: Any) -> str:
    if not isinstance(key, str) or not key or key != key.strip() or "*" in key:
        raise ValueError(f"invalid static key: {key!r}")
    if "|" in key:
        parse_pair_key(key)
    return key


def _parse_entry_obj(key: Any, raw: Any) -> tuple[str, dict[str, str]]:
    clean_key = _validate_static_key(key)
    if not isinstance(raw, dict):
        raise ValueError("entry must be an object")
    status = raw.get("status")
    source = raw.get("source")
    if not isinstance(status, str) or status not in VALID_STATUSES:
        raise ValueError(f"invalid status: {status!r}")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("entry source must be a non-empty string")
    return clean_key, {"status": status, "source": source}


def _parse_entries_container(entries: Any) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    if isinstance(entries, dict):
        for k, v in entries.items():
            ck, item = _parse_entry_obj(k, v)
            out[ck] = item
        return out
    if isinstance(entries, list):
        for elem in entries:
            if isinstance(elem, str):
                ck = _validate_static_key(elem)
                out[ck] = {"status": "BANNED", "source": "hard-exclude.json"}
            elif isinstance(elem, dict) and "key" in elem:
                ck, item = _parse_entry_obj(elem["key"], elem)
                out[ck] = item
            else:
                raise ValueError("list entry must be string or object with 'key'")
        return out
    raise ValueError("entries must be dict or list")


def _load_json_entries(path: Path) -> dict[str, dict[str, str]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("hard-exclude.json root must be an object")
    if raw == {}:
        return {}
    if raw.get("version") != 1 or isinstance(raw.get("version"), bool):
        raise ValueError("hard-exclude.json version must be 1")
    if "entries" not in raw:
        raise ValueError("hard-exclude.json missing entries")
    return _parse_entries_container(raw["entries"])


def _parse_directive_line(ln: str, source_name: str) -> tuple[str, dict[str, str]]:
    m = _DIRECTIVE_RE.match(ln)
    if not m:
        raise ValueError(f"malformed directive line: {ln!r}")
    ck = _validate_static_key(m.group(1))
    return ck, {"status": m.group(2), "source": source_name}


def _heading_level(line: str) -> int:
    match = _ATX_HDR_RE.match(line)
    return len(match.group(1)) if match else 0


def _next_section_level(line: str, current: int) -> int:
    level = _heading_level(line)
    if level == 0:
        return current
    if current > 0 and level > current:
        return current
    return level if _SECTION_HDR_RE.match(line) else 0


def _open_fence(line: str) -> tuple[str, int] | None:
    match = _OPEN_FENCE_RE.match(line)
    if not match:
        return None
    marker, info = match.group(1), match.group(2)
    if marker[0] == "`" and "`" in info:
        return None
    return marker[0], len(marker)


def _is_closing_fence(line: str, fence: tuple[str, int]) -> bool:
    match = _CLOSE_FENCE_RE.match(line)
    if not match:
        return False
    marker = match.group(1)
    return marker[0] == fence[0] and len(marker) >= fence[1]


def _step_fence(
    line: str, fence: tuple[str, int] | None
) -> tuple[tuple[str, int] | None, bool]:
    if fence is not None:
        return (None, True) if _is_closing_fence(line, fence) else (fence, True)
    opened = _open_fence(line)
    return (opened, True) if opened is not None else (None, False)


def _validate_notes_state(fence: tuple[str, int] | None, saw_section: bool) -> None:
    if fence is not None:
        raise ValueError("unclosed fenced code block in model-notes.md")
    if not saw_section:
        raise ValueError("model-notes.md missing §1/§2 section header")


def parse_model_notes_text(
    text: str, source_name: str = "model-notes.md"
) -> dict[str, dict[str, str]]:
    """Строгий CommonMark-парсер §1/§2 model-notes.md (RO-загрузчик и офлайн-компилятор)."""
    if not text.strip():
        raise ValueError("model-notes.md is empty")
    out: dict[str, dict[str, str]] = {}
    section_level = 0
    saw_section = False
    fence: tuple[str, int] | None = None
    for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        fence, skip = _step_fence(ln, fence)
        if skip:
            continue
        if _heading_level(ln) > 0:
            section_level = _next_section_level(ln, section_level)
            if section_level > 0:
                saw_section = True
        elif section_level > 0 and _STATUS_MARKER_RE.search(ln):
            ck, item = _parse_directive_line(ln, source_name)
            out[ck] = item
    _validate_notes_state(fence, saw_section)
    return out


def _compute_digest(entries: dict[str, dict[str, str]]) -> str:
    canonical = json.dumps(entries, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def load_static_layer(hard_exclude_path: Path, model_notes_path: Path | None = None) -> StaticLayer:
    """Загружает hard-exclude.json и опциональный model_notes_path строго fail-closed."""
    try:
        merged = _load_json_entries(Path(hard_exclude_path))
        if model_notes_path is not None:
            notes_text = Path(model_notes_path).read_text(encoding="utf-8")
            notes_entries = parse_model_notes_text(notes_text, str(model_notes_path))
            merged.update(notes_entries)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return StaticLayer(verified=False, entries={}, digest="", count=0, error=str(exc))
    return StaticLayer(
        verified=True,
        entries=merged,
        digest=_compute_digest(merged),
        count=len(merged),
        error=None,
    )


def is_hard_excluded(layer: StaticLayer, key: str) -> bool:
    """Проверяет точное совпадение пары '<model>|<transport>' или '<model>' (fail-closed)."""
    model, _ = parse_pair_key(key)
    if not layer.verified:
        return True
    return key in layer.entries or model in layer.entries
