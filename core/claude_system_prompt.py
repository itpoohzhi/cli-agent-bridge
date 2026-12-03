"""Вынос длинного ведущего system/developer префикса в `--append-system-prompt-file`.

Чистый модуль (без server.py/stdio_resident): извлечение префикса, решение по порогу,
конфиг `dynamic_config.json > env > default` и безопасный staging 0700/0600 + cleanup.
Текст промпта никогда не попадает в argv/логи — только путь к файлу и размеры.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.prompt_cache_policy import get_min_chars_cli, resolve_rollout_mode
from core.prompt_prefix_stability import PrefixStabilityConfig
from core.zero_canon_fs import read_gigarc_bool, resolve_hub_dynamic_config

APPEND_SYSTEM_PROMPT_FLAG = "BRIDGE_CLAUDE_APPEND_SYSTEM_PROMPT_FILE_ENABLED"
APPEND_SYSTEM_PROMPT_MIN_CHARS_KEY = "BRIDGE_CLAUDE_APPEND_SYSTEM_PROMPT_MIN_CHARS"
SYSTEM_ROLES: frozenset[str] = frozenset({"system", "developer"})
SYSTEM_PROMPT_FILENAME = "system_prompt.txt"


@dataclass(frozen=True, slots=True)
class ExtractedSystemPrefix:
    """Результат извлечения ведущего непрерывного system/developer префикса."""

    system_text: str | None
    remaining_messages: list[dict[str, Any]]
    extracted_count: int


@dataclass(frozen=True, slots=True)
class SystemPromptSplit:
    """Итоговое решение: активен ли вынос и какие messages оставить в stdin."""

    active: bool
    system_prompt: str | None
    messages: Sequence[dict[str, Any]]
    extracted_count: int = 0


@dataclass(frozen=True, slots=True)
class StagedSystemPrompt:
    """Хэндл временного 0700-каталога и 0600-файла системного промпта."""

    dir_path: Path
    file_path: Path
    byte_len: int
    char_len: int


def default_dynamic_config_path() -> Path:
    """`BRIDGE_DYNAMIC_CONFIG_PATH` или `~/.config/cli-agent-bridge/dynamic_config.json`."""
    return resolve_hub_dynamic_config()


def is_append_system_prompt_file_enabled(config_path: Path | None = None) -> bool:
    """Kill-switch: `dynamic_config.json > env > True`."""
    return read_gigarc_bool(APPEND_SYSTEM_PROMPT_FLAG, config_path or default_dynamic_config_path(), default=True)


def _strict_int(value: object) -> int | None:
    """`int` без `bool` (в Python `True` — это `int`)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _ssot_override() -> Path | None:
    """Bridge-prefixed override, also supported before policy aliases are available."""
    raw = os.environ.get("BRIDGE_PROMPT_CACHE_SSOT_PATH", "").strip()
    return Path(raw) if raw else None


def resolve_min_system_prompt_chars(
    config_path: Path | None = None,
    default: int | None = None,
) -> int:
    """Порог символов: `dynamic_config.json > env > default`; невалидное -> default, `< 0` -> 0."""
    default = max(0, default) if default is not None else get_min_chars_cli(_ssot_override())
    path = config_path or default_dynamic_config_path()
    value: int | None
    if path.exists():
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default  # битый конфиг: fail-closed к default
        if not isinstance(parsed, dict):
            return default
        if APPEND_SYSTEM_PROMPT_MIN_CHARS_KEY in parsed:
            value = _strict_int(parsed[APPEND_SYSTEM_PROMPT_MIN_CHARS_KEY])
            return default if value is None else max(0, value)
    raw = os.environ.get(APPEND_SYSTEM_PROMPT_MIN_CHARS_KEY, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(0, value)


def _role(message: dict[str, Any]) -> str:
    return str(message.get("role") or "user").strip().lower() or "user"


def _text_block(item: object) -> str | None:
    if isinstance(item, str):
        return item
    if isinstance(item, dict) and item.get("type") in (None, "text") and "image_url" not in item:
        return "" if item.get("text") is None else str(item["text"])
    return None


def _text_of(content: object) -> str | None:
    """Текст system-контента; `None`, если есть нетекстовый блок (вложение) — оставить в stdin."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for item in content:
        text = _text_block(item)
        if text is None:
            return None
        parts.append(text)
    return "\n".join(part for part in parts if part)


def extract_leading_system_prompt(messages: Sequence[dict[str, Any]]) -> ExtractedSystemPrefix:
    """Непрерывный ведущий system/developer префикс; вход не мутируется."""
    prune_marker = PrefixStabilityConfig().prune_marker.strip()
    texts: list[str] = []
    count = 0
    for message in messages:
        if not isinstance(message, dict) or _role(message) not in SYSTEM_ROLES:
            break
        text = _text_of(message.get("content"))
        if text is None or (prune_marker and text.strip() == prune_marker):
            break
        count += 1
        text = text.replace("\x00", "")
        if text.strip():
            texts.append(text)
    return ExtractedSystemPrefix("\n\n".join(texts) or None, list(messages[count:]), count)


def prepare_system_prompt_split(
    messages: Sequence[dict[str, Any]],
    *,
    is_resume: bool = False,
    enabled: bool | None = None,
    min_chars: int | None = None,
    config_path: Path | None = None,
) -> SystemPromptSplit:
    """Решение о выносе; system-only/RESUME/короткий/выключено -> прежний stdin-путь."""
    environ = dict(os.environ)
    if "BRIDGE_PROMPT_CACHE_ROLLOUT_MODE" in environ:
        environ["PROMPT_CACHE_ROLLOUT_MODE"] = environ["BRIDGE_PROMPT_CACHE_ROLLOUT_MODE"]
    if resolve_rollout_mode(config_path=config_path, environ=environ, ssot_path=_ssot_override()) in {"off", "shadow"}:
        return SystemPromptSplit(False, None, tuple(messages), 0)
    inactive = SystemPromptSplit(False, None, list(messages))
    if is_resume:
        return inactive
    if not (is_append_system_prompt_file_enabled(config_path) if enabled is None else enabled):
        return inactive
    extracted = extract_leading_system_prompt(messages)
    threshold = resolve_min_system_prompt_chars(config_path) if min_chars is None else max(0, min_chars)
    text = extracted.system_text
    if not text or len(text) < threshold or not extracted.remaining_messages:
        return inactive
    return SystemPromptSplit(True, text, extracted.remaining_messages)


def cleanup_system_prompt_dir(staged: StagedSystemPrompt | Path | None) -> None:
    """Идемпотентный best-effort: удаляет файл и каталог, не бросает исключений."""
    if staged is None:
        return
    dir_path = staged if isinstance(staged, Path) else staged.dir_path
    try:
        (dir_path / SYSTEM_PROMPT_FILENAME).unlink(missing_ok=True)
    except OSError:
        pass
    shutil.rmtree(dir_path, ignore_errors=True)


def stage_system_prompt_file(text: str, *, base_dir: Path | None = None) -> StagedSystemPrompt:
    """Каталог 0700 + файл 0600 (`O_EXCL|O_NOFOLLOW`); cleanup при любой ошибке записи."""
    dir_path = Path(tempfile.mkdtemp(prefix="claude-sysprompt-", dir=str(base_dir) if base_dir else None))
    try:
        os.chmod(dir_path, 0o700)
        file_path = dir_path / SYSTEM_PROMPT_FILENAME
        payload = text.replace("\x00", "").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(file_path), flags, 0o600)
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
        return StagedSystemPrompt(dir_path, file_path, len(payload), len(text))
    except BaseException:
        cleanup_system_prompt_dir(dir_path)
        raise
