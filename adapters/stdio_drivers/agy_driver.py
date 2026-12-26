"""NDJSON-драйвер `agy` для резидентного stdio-пула (AD-003); дефолт — выключено."""

from __future__ import annotations

import hashlib
import logging
import math
import os
from collections.abc import Mapping
from dataclasses import asdict, replace
from typing import ClassVar, SupportsFloat, cast, override

from core.agy_egress_env import apply_agy_egress_env
from core.cli_turn_flags import format_print_timeout
from core.context_overflow_wire import OVERFLOW_ERROR_CODE, OVERFLOW_MESSAGE_PREFIX
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.resident_identity import ResidentRequestError

from adapters.agy_cid_binding import extract_trusted_control_cid
from adapters.stdio_drivers.agy_config import (
    FLAG_AGY_RESIDENT,
    AgyResidentConfig,
    build_agy_pool_config,
    encode_json_bytes,
    load_agy_resident_config,
)
from core.stdio_resident.protocol_driver import (
    DecodedChunk,
    DriverCapabilities,
    StreamJsonDriver,
)
from core.stdio_resident.usage_extract import extract_agy_usage
from core.turn_usage import UsageScope

__all__ = [
    "FLAG_AGY_RESIDENT",
    "AgyResidentConfig",
    "AgyStreamJsonDriver",
    "build_agy_pool_config",
    "load_agy_resident_config",
]

_Dict = dict[str, object]
_Map = Mapping[str, object]
_LOG = logging.getLogger(__name__)
_INTERNAL_CTX_KEYS = frozenset({"turn_sandbox", "cwd", "review_profile"})
_REASONING_KEYS = ("reasoning", "thinking", "thought", "reasoning_content")
_EVENT_KEYS = ("type", "event")
_THINK_TYPES = ("thinking", "reasoning")
_THINK_KEYS = ("thinking", "reasoning", "text")
_TOOL_TYPES = ("tool_use", "tool_call")
# Tool-шаги: преамбула приходит полем text_delta; ключи text/content у tool-шагов
# не извлекаются — в них лежат сырые payload результатов инструментов, а не
# сервисный текст (раунд Совета R2).
_TOOL_STEP_KINDS = frozenset({"tool", "tool_use", "tool_call"})
# step_type, чей текст — заведомо сервисный (протокол agy): маршрутизация в reasoning
# не требует журналирования. Незнакомый тип с текстом — возможный дрейф протокола
# (например, новое поле финального ответа): текст уйдёт в reasoning, факт фиксируется
# предупреждением (инцидент dsh-agy-content-leak, раунды Совета R1/R2).
_SERVICE_STEP_KINDS = _TOOL_STEP_KINDS.union(
    ("reasoning", "thinking", "thought", "todo", "skill", "plan")
)
# Ключи таймаутов разделены: явный print-timeout vs бюджеты (progress/idle/total/safety).
_PRINT_TIMEOUT_KEYS = ("print_timeout", "print_timeout_s")
_BUDGET_TIMEOUT_KEYS = (
    "first_progress_timeout_s",
    "idle_timeout_s",
    "turn_total_timeout_s",
    "safety_cap_s",
)


class AgyStreamJsonDriver(StreamJsonDriver):
    _capabilities: ClassVar[DriverCapabilities] = DriverCapabilities(
        "agy-stream-json", supports_soft_cancel=True
    )

    def __init__(self, config: AgyResidentConfig | None = None) -> None:
        self._config: AgyResidentConfig = config or AgyResidentConfig()
        # Реестр дрейфа протокола (раунд Совета R2): счётчик повторов текста
        # незнакомых step_type по kind; WARNING — один раз на уникальный kind.
        self._step_text_drift: dict[str, int] = {}

    @property
    def config(self) -> AgyResidentConfig:
        return self._config

    @staticmethod
    def _set_pair(argv: list[str], flag: str, value: str) -> None:
        prefix = f"{flag}="
        eq_idx = next((i for i, a in enumerate(argv) if a.startswith(prefix)), None)
        fl_idx = next((i for i, item in enumerate(argv) if item == flag), None)
        if not isinstance(eq_idx, type(None)):
            argv[eq_idx] = f"{flag}={value}"
        elif not isinstance(fl_idx, type(None)):
            pos = fl_idx + 1
            argv[pos : pos + 1] = [value]
        else:
            argv.extend((flag, value))

    @staticmethod
    def _parse_timeout_val(value: object) -> float:
        try:
            fv = float(cast("SupportsFloat | str | bytes", value))
            if isinstance(value, bool) or not math.isfinite(fv) or fv > 86400:
                raise ValueError("invalid timeout")
            return fv
        except (TypeError, ValueError, OverflowError) as exc:
            raise ResidentRequestError(400, "invalid_request") from exc

    @classmethod
    def validate_timeout(cls, options: _Map) -> int:
        keys = (*_PRINT_TIMEOUT_KEYS, *_BUDGET_TIMEOUT_KEYS)
        raw_vals = [options.get(k) for k in keys]
        parsed = [cls._parse_timeout_val(v) for v in raw_vals if v is not None]
        positives = [math.ceil(v) for v in parsed if v > 0]
        return min(max(1, min(positives)), 86400) if positives else 30

    @override
    def build_argv(self, base_argv: list[str], options: _Map) -> list[str]:
        argv = list(base_argv)
        self._ensure_pair(argv, "--input-format", "stream-json")
        self._ensure_pair(argv, "--output-format", "stream-json")
        print_timeout = format_print_timeout(self.validate_timeout(options))
        self._set_pair(argv, "--print-timeout", print_timeout)
        if model := self._option_str(options, "model"):
            self._ensure_pair(argv, "--model", model)
        if effort := self._option_str(options, "effort"):
            if bool({effort.strip().lower()} - {"", "off"}):
                self._ensure_pair(argv, "--effort", effort)
        if cid := self._option_str(options, "conversation", "conversation_id", "cid"):
            self._ensure_pair(argv, "--conversation", cid)
        return argv

    def build_env(
        self, base_env: Mapping[str, str], *, turn_sandbox: str | None = None
    ) -> dict[str, str]:
        """Применяет SSOT выделенного контура Antigravity к окружению резидентного процесса."""
        _ = turn_sandbox
        return apply_agy_egress_env(base_env, source_env=os.environ)

    @override
    def encode_turn(self, prompt: str, turn_context: _Map | None = None) -> bytes:
        msg: _Dict = {"role": "user", "content": [{"type": "text", "text": prompt}]}
        payload: _Dict = {"type": "user", "event": "user", "message": msg}
        for key, value in (turn_context or {}).items():
            if key not in _INTERNAL_CTX_KEYS and key not in payload:
                payload[key] = value
        frame = encode_json_bytes(payload) + b"\n"
        if len(frame) > HARD_FRAME_CLAMP_BYTES:
            raise ResidentRequestError(
                http_status=413,
                code=OVERFLOW_ERROR_CODE,
                message=(
                    f"{OVERFLOW_MESSAGE_PREFIX}: resident single-line stdin frame "
                    f"({len(frame)} B) exceeds HARD_FRAME_CLAMP_BYTES ({HARD_FRAME_CLAMP_BYTES} B)"
                ),
            )
        return frame

    @override
    def decode_line(self, raw_line: str) -> DecodedChunk | None:
        payload = self._mapping(self._parse_object(raw_line))
        if payload is None:
            return None
        event = self._first_str(payload, _EVENT_KEYS)
        if event == "result":
            return self._decode_result(payload)
        step = self._mapping(payload.get("step_update"))
        if step is not None or event == "step_update":
            return self._decode_step(payload, step or {})
        text, think, calls = self._generic_parts(payload)
        return self._chunk(payload, text, think, calls, self._error_text(payload))

    def extract_control_cid(self, source: str | DecodedChunk | None) -> str | None:
        """CID только из нативного control-кадра init/step_update, не из текста модели.

        Доверие решает `extract_trusted_control_cid` по конверту кадра; содержимое
        текстовых полей не разбирается, поэтому вложенный в ответ JSON CID не даёт.
        """
        raw = source.raw if isinstance(source, DecodedChunk) else None
        if isinstance(source, str):
            raw = self._parse_object(source)
        return extract_trusted_control_cid(self._mapping(raw))

    @override
    def is_terminal(self, raw_line: str, decoded: DecodedChunk | None) -> bool:
        if decoded is not None and decoded.is_terminal:
            return True
        payload = self._mapping(self._parse_object(raw_line))
        return payload is not None and self._first_str(payload, _EVENT_KEYS) == "result"

    @override
    def is_tool_stop(self, raw_line: str, decoded: DecodedChunk | None) -> bool:
        chunk = decoded if decoded is not None else self.decode_line(raw_line)
        return bool(chunk is not None and chunk.is_tool_stop)

    @override
    def compute_fingerprint(self) -> str:
        config = asdict(self._config)
        obj = {"protocol": "agy-stream-json", "version": "v1", "config": config}
        return hashlib.sha256(encode_json_bytes(obj, sort_keys=True)).hexdigest()

    def _decode_result(self, payload: _Dict) -> DecodedChunk:
        raw, fs = payload.get("result"), self._first_str
        inner = self._mapping(raw) or {}
        text = (
            raw if isinstance(raw, str) else fs(inner, ("response", "result", "text"))
        )
        text = text or fs(payload, ("text",))
        err = self._result_error(payload, inner, text)
        think = self._extract_string(payload, _REASONING_KEYS)
        calls = self._calls(payload)
        chunk = self._chunk(payload, text, think, calls, err)
        # num_turns > 1: result.usage — накопленная сумма сессии, не снимок хода.
        num_turns = inner.get("num_turns", payload.get("num_turns"))
        session = type(num_turns) is int and num_turns > 1
        scope = UsageScope.SESSION_COUNTER if session else UsageScope.TURN_SNAPSHOT
        usage = extract_agy_usage(payload, scope=scope)
        return replace(chunk, is_terminal=True, is_tool_stop=False, usage=usage)

    def _result_error(self, payload: _Dict, inner: _Dict, text: str) -> str | None:
        if (error := self._error_text(inner) or self._error_text(payload)) is not None:
            return error
        status = str(inner.get("status") or payload.get("status") or "").lower()
        failed = status == "error" or payload.get("is_error") is True
        return (text or "agy error") if failed else None

    def _decode_step(self, payload: _Dict, step: _Dict) -> DecodedChunk:
        kind = str(step.get("step_type") or step.get("type") or "")
        calls = self._calls(step) or self._calls(payload)
        text, think, calls = self._step_fields(kind, step, calls)
        err = self._error_text(step) or self._error_text(payload)
        chunk = self._chunk(payload, text, think, calls, err)
        if str(step.get("state") or "").upper() == "DONE" and step.get("usage"):
            usage = extract_agy_usage(step, scope=UsageScope.TURN_SNAPSHOT)
            return replace(chunk, usage=usage)
        return chunk

    def _step_fields(
        self, kind: str, step: _Dict, calls: list[_Dict]
    ) -> tuple[str, str, list[_Dict]]:
        """Разметка полей шага: user-facing только `agent_response` (протокол agy 1.3.1).

        Прочие step_type (tool/todo/skill/plan/…) — сервисные кадры агента: их текст,
        включая преамбулы tool-шагов, уходит в reasoning-лейн, а не в content
        (инвариант L2 «Изоляция блока мышления», инцидент dsh-agy-content-leak).
        У tool-шагов извлекается только text_delta (преамбула): ключи text/content
        несут сырые payload результатов, fallback `_REASONING_KEYS` для tool-шагов
        отключён. У agent_response reasoning извлекается как прежде (fallback на
        общем уровне — раунд Совета R3, дефект потери мышления). Текст незнакомого
        step_type — возможный дрейф протокола: маршрутизация в reasoning остаётся
        fail-closed, факт журналируется (дедуп по kind).
        """
        fs, text, think = self._first_str, "", ""
        if kind == "agent_response":
            text = fs(step, ("text_delta", "text", "content", "delta"))
            think = fs(step, _REASONING_KEYS)
        elif kind in _TOOL_STEP_KINDS:
            if not calls:
                calls = [dict(step)]
            think = fs(step, ("text_delta",))
        else:
            think = fs(step, ("text_delta", "text", "content"))
            think = think or fs(step, _REASONING_KEYS)
        if kind != "agent_response" and think and kind not in _SERVICE_STEP_KINDS:
            self._note_step_text_drift(kind)
        return text, think, calls

    def _note_step_text_drift(self, kind: str) -> None:
        """Зафиксировать дрейф протокола: текст незнакомого step_type ушел в reasoning.

        WARNING пишется один раз на уникальный kind (дедуп против спама
        progressive-дельт); повторы считаются по kind в реестре экземпляра.
        Реестр растёт только со словарём протокола — без TTL и числовых лимитов.
        """
        counts = self._step_text_drift
        counts[kind] = counts.get(kind, 0) + 1
        if counts[kind] == 1:
            _LOG.warning("agy_step_text_routed_to_reasoning kind=%r", kind)

    def _generic_parts(self, payload: _Dict) -> tuple[str, str, list[_Dict]]:
        text = self._extract_string(payload, ("content", "delta", "text", "response"))
        think = self._extract_string(payload, _REASONING_KEYS)
        calls = self._calls(payload)
        if (msg := self._mapping(payload.get("message"))) is not None:
            mt, mr, mc = self._message_parts(msg)
            text, think, calls = text or mt, think or mr, calls or mc
        if (ev := self._mapping(payload.get("event"))) is not None:
            text = text or self._extract_string(ev, ("text", "delta", "content"))
            think = think or self._extract_string(ev, _REASONING_KEYS)
            calls = calls or self._calls(ev)
        return text, think, calls

    def _message_parts(self, message: _Dict) -> tuple[str, str, list[_Dict]]:
        content = message.get("content")
        if isinstance(content, str):
            return content, "", self._calls(message)
        texts: list[str] = []
        thinks: list[str] = []
        calls: list[_Dict] = []
        blocks = cast("list[object]", content) if isinstance(content, list) else []
        for item in (m for b in blocks if (m := self._mapping(b)) is not None):
            kind = item.get("type")
            if kind == "text":
                texts.append(self._first_str(item, ("text",)))
            elif kind in _THINK_TYPES:
                thinks.append(self._first_str(item, _THINK_KEYS))
            elif kind in _TOOL_TYPES:
                calls.append(item)
        return "".join(texts), "".join(thinks), calls or self._calls(message)

    def _calls(self, payload: _Dict) -> list[_Dict]:
        return [dict(c) for c in self._extract_tool_calls(payload)]

    @staticmethod
    def _chunk(
        raw: _Dict, text: str, think: str, calls: list[_Dict], err: str | None
    ) -> DecodedChunk:
        return DecodedChunk(text, think, calls, err is not None, bool(calls), raw, err)

    @staticmethod
    def _error_text(container: _Map) -> str | None:
        raw = container.get("error")
        if isinstance(raw, str):
            return raw if raw.strip() else None
        if isinstance(raw, dict):
            err = cast("_Dict", raw)
            msg = err.get("message") or err.get("error")
            return str(msg) if msg else "agy error"
        return str(raw) if raw else None

    @staticmethod
    def _first_str(container: _Map, keys: tuple[str, ...]) -> str:
        return next(
            (v for k in keys if isinstance(v := container.get(k), str) and v), ""
        )

    @staticmethod
    def _option_str(options: _Map, *keys: str) -> str:
        values = (options.get(k) for k in keys)
        return next((s for v in values if v is not None and (s := str(v).strip())), "")

    @staticmethod
    def _ensure_pair(argv: list[str], flag: str, value: str) -> None:
        if all(i != flag and not i.startswith(f"{flag}=") for i in argv):
            argv.extend((flag, value))

    @staticmethod
    def _mapping(value: object) -> _Dict | None:
        return cast("_Dict", value) if isinstance(value, dict) else None
