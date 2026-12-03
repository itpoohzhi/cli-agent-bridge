from __future__ import annotations

import hashlib
import json
import math
import os
import threading
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import cast

SCHEMA_VERSION = "prompt-cache-ssot/v1"
SSOT_ENV_VAR = "PROMPT_CACHE_SSOT_PATH"
ROLLOUT_ENV_VAR = "PROMPT_CACHE_ROLLOUT_MODE"
DEFAULT_SSOT_PATH = Path(__file__).resolve().with_name("prompt_cache_ssot.json")
DEFAULT_GIGARC_PATH = Path("~/.dsh/gigarc.json")
_REQUIRED = {
    "stage": "min_chars_cli system_prompt_filename",
    "breakpoints": "min_chars_direct_default min_chars_direct_sonnet_opus min_chars_direct_haiku max_breakpoints max_breakpoints_legacy_cap ephemeral_ttl_s ttl_1h_s",
    "min_cacheable_tokens": "haiku sonnet opus",
    "legacy_char_weights": "ascii non_ascii cjk_wide",
    "calibrated_corpus_weights": "en ru arl mixed_ru_code code_py json cjk_wide unknown",
    "economics": "cache_write_5m_mult cache_write_1h_mult cache_read_mult break_even_calls_5m break_even_calls_1h switch_1h_hit_rate_lt ev_variable_payload_p_gt ab_repeat_window_s",
    "rollout": "default_mode allowed_modes canary_family kill_switch_key min_sample_window fast_burst_fail_count fast_burst_window error_rate_max p95_trigger_s p95_hard_cap_s",
    "transport_caps": "stdio_chunk_bytes stdio_frame_bytes stream_line_max_bytes",
}
_STRING_FIELDS = frozenset({"system_prompt_filename", "default_mode", "canary_family", "kill_switch_key"})
_MODES = frozenset({"off", "shadow", "canary", "on"})


class PromptCacheSsotError(ValueError):
    """Ошибка чтения или проверки SSOT; продолжать небезопасно."""


def _object(raw: bytes) -> dict[str, object]:
    """Декодировать JSON и проверить корневой объект."""
    raw_obj: object = cast(object, json.loads(raw.decode("utf-8")))
    if not isinstance(raw_obj, dict):
        raise PromptCacheSsotError("Ожидался JSON object")
    return cast(dict[str, object], raw_obj)


def _section(data: Mapping[str, object], name: str) -> dict[str, object]:
    value = data.get(name)
    if not isinstance(value, dict):
        raise PromptCacheSsotError(f"Нет секции {name}")
    return deepcopy(cast(dict[str, object], value))


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PromptCacheSsotError("Ожидалось число")
    try:
        result = float(value)
    except OverflowError as exc:
        raise PromptCacheSsotError("Число вне диапазона") from exc
    if not math.isfinite(result) or result <= 0:
        raise PromptCacheSsotError("Ожидалось конечное положительное число")
    return result


def _validate_field(key: str, value: object) -> None:
    if key in _STRING_FIELDS:
        if not isinstance(value, str) or not value.strip():
            raise PromptCacheSsotError(f"Пустая строка {key}")
    elif key == "allowed_modes":
        if not isinstance(value, list):
            raise PromptCacheSsotError("Пустой список allowed_modes")
        modes = cast(list[object], value)
        if not modes:
            raise PromptCacheSsotError("Пустой список allowed_modes")
        if any(not isinstance(mode, str) or mode not in _MODES for mode in modes):
            raise PromptCacheSsotError("Некорректный allowed_modes")
    else:
        _ = _number(value)


def _validate(data: dict[str, object]) -> None:
    if data.get("schema_version") != SCHEMA_VERSION:
        raise PromptCacheSsotError("Неверная schema_version")
    for name, fields in _REQUIRED.items():
        section = _section(data, name)
        for key in fields.split():
            if key not in section:
                raise PromptCacheSsotError(f"Нет поля {name}.{key}")
            _validate_field(key, section[key])
    rollout = _section(data, "rollout")
    allowed = cast(list[str], rollout["allowed_modes"])
    if rollout["default_mode"] not in allowed:
        raise PromptCacheSsotError("default_mode отсутствует в allowed_modes")


class PromptCacheSsotStore:
    """Потокобезопасный кэш с проверкой метаданных файла."""

    def __init__(self) -> None:
        self._lock: threading.RLock = threading.RLock()
        self._entries: dict[Path, tuple[int, int, dict[str, object], str]] = {}

    def load(self, path: Path | None = None, *, force_reload: bool = False) -> tuple[dict[str, object], str]:
        env_path = os.environ.get(SSOT_ENV_VAR, "").strip()
        selected = path if path is not None else (Path(env_path) if env_path else DEFAULT_SSOT_PATH)
        try:
            selected = selected.expanduser().resolve()
            with self._lock:
                stat = selected.stat()
                cached = self._entries.get(selected)
                if not force_reload and cached is not None and cached[:2] == (stat.st_mtime_ns, stat.st_size):
                    return deepcopy(cached[2]), cached[3]
                raw = selected.read_bytes()
                data = _object(raw)
                _validate(data)
                sha = hashlib.sha256(raw).hexdigest()
                self._entries[selected] = (stat.st_mtime_ns, stat.st_size, data, sha)
                return deepcopy(data), sha
        except (OSError, ValueError, UnicodeError, RuntimeError) as exc:
            raise PromptCacheSsotError(f"Ошибка SSOT {selected}: {exc}") from exc

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_DEFAULT_STORE = PromptCacheSsotStore()


def load_ssot(path: Path | None = None, *, force_reload: bool = False) -> tuple[dict[str, object], str]:
    return _DEFAULT_STORE.load(path, force_reload=force_reload)


def clear_ssot_cache() -> None:
    _DEFAULT_STORE.clear()


def is_claude_family(model: object) -> bool:
    if not isinstance(model, str):
        return False
    norm = model.strip().lower().rsplit("/", 1)[-1]
    return norm.startswith("claude") or norm.startswith("anthropic.claude")


def resolve_rollout_mode(config_path: Path | None = None, environ: Mapping[str, str] | None = None, *, ssot_path: Path | None = None) -> str:
    ssot, _ = load_ssot(ssot_path)
    rollout = _section(ssot, "rollout")
    allowed = cast(list[str], rollout["allowed_modes"])
    key = str(rollout["kill_switch_key"])
    try:
        cfg = (config_path or DEFAULT_GIGARC_PATH).expanduser()
        if cfg.exists():
            data = _object(cfg.read_bytes())
            value = data.get(key)
            if value is not None:
                return value.strip().lower() if isinstance(value, str) and value.strip().lower() in allowed else "off"
    except (OSError, ValueError, UnicodeError, RuntimeError):
        return "off"
    env = os.environ if environ is None else environ
    value = env.get(ROLLOUT_ENV_VAR)
    if value:
        return value.strip().lower() if value.strip().lower() in allowed else "off"
    return str(rollout["default_mode"])


@dataclass(frozen=True, slots=True)
class Decision:
    active: bool
    reason_code: str
    ssot_sha256: str
    rollout_mode: str
    static_prefix_id: str | None
    min_chars: int
    max_breakpoints: int


def decide_prompt_cache(model: object, payload_chars: int, *, ssot_path: Path | None = None, config_path: Path | None = None, environ: Mapping[str, str] | None = None) -> Decision:
    ssot, sha = load_ssot(ssot_path)
    minimum = int(_number(_section(ssot, "stage")["min_chars_cli"]))
    maximum = int(_number(_section(ssot, "breakpoints")["max_breakpoints"]))
    mode = resolve_rollout_mode(config_path, environ, ssot_path=ssot_path)
    if mode == "off":
        return Decision(False, "ROLLOUT_OFF", sha, mode, None, minimum, 0)
    if not is_claude_family(model):
        return Decision(False, "NON_CLAUDE_MODEL_SKIP", sha, mode, None, minimum, 0)
    if payload_chars < minimum:
        return Decision(False, "BELOW_MIN_CHARS", sha, mode, None, minimum, maximum)
    if mode == "shadow":
        return Decision(False, "SHADOW_MODE_DRY_RUN", sha, mode, None, minimum, maximum)
    return Decision(True, "ACTIVE", sha, mode, f"pcache-{sha[:12]}", minimum, maximum)


def get_token_floors(ssot_path: Path | None = None) -> tuple[int, int]:
    ssot, _ = load_ssot(ssot_path)
    floors = _section(ssot, "min_cacheable_tokens")
    return int(_number(floors["haiku"])), int(_number(floors["sonnet"]))


def get_legacy_char_weights(ssot_path: Path | None = None) -> tuple[float, float, float]:
    ssot, _ = load_ssot(ssot_path)
    weights = _section(ssot, "legacy_char_weights")
    return _number(weights["ascii"]), _number(weights["non_ascii"]), _number(weights["cjk_wide"])


def get_calibrated_corpus_weights(ssot_path: Path | None = None) -> dict[str, float]:
    ssot, _ = load_ssot(ssot_path)
    return {key: _number(value) for key, value in _section(ssot, "calibrated_corpus_weights").items()}


def get_breakpoint_limits(ssot_path: Path | None = None) -> dict[str, int]:
    ssot, _ = load_ssot(ssot_path)
    return {key: int(_number(value)) for key, value in _section(ssot, "breakpoints").items()}


def get_min_chars_cli(ssot_path: Path | None = None) -> int:
    ssot, _ = load_ssot(ssot_path)
    return int(_number(_section(ssot, "stage")["min_chars_cli"]))


def _is_cjk_wide(cp: int) -> bool:
    return 0x2E80 <= cp <= 0x9FFF or 0xAC00 <= cp <= 0xD7AF or 0xF900 <= cp <= 0xFAFF or 0x3040 <= cp <= 0x30FF


def estimate_tokens(text: str, corpus_class: str | None = None, *, ssot_path: Path | None = None) -> int:
    if not text:
        return 0
    if corpus_class is None:
        ascii_w, non_ascii_w, cjk_w = get_legacy_char_weights(ssot_path)
        total = sum(cjk_w if _is_cjk_wide(ord(ch)) else ascii_w if ord(ch) <= 0x7F else non_ascii_w for ch in text)
    else:
        weights = get_calibrated_corpus_weights(ssot_path)
        base_w = weights.get(corpus_class, weights["unknown"])
        total = sum(weights["cjk_wide"] if _is_cjk_wide(ord(ch)) else base_w for ch in text)
    return max(1, math.ceil(total))
