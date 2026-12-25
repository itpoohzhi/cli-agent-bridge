from __future__ import annotations

import json
import os
import re
from collections.abc import Generator, Iterator, Mapping
from typing import final

from core.agy_capacity_guard import DEFAULT_RAW_MAX_CHARS
from core.backend_adapter import BackendProtocolError

RESUME_PENDING_MAX_BYTES_ENV = "AGY_RESUME_PENDING_MAX_BYTES"
DEFAULT_RESUME_PENDING_MAX_BYTES = DEFAULT_RAW_MAX_CHARS
_CID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_META_KEYS = frozenset({"event", "type", "conversation_id"})


class ResumeCidMismatch(BackendProtocolError): ...


class ResumeStreamTainted(BackendProtocolError): ...


def _parse_obj(line: str) -> dict[str, object] | None:
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def _is_terminal_obj(obj: Mapping[str, object]) -> bool:
    values = (obj.get(key) for key in ("type", "event"))
    return next((v for v in values if isinstance(v, str) and v), "") == "result"


def _extract_from_obj(obj: Mapping[str, object] | None) -> str:
    if obj is None:
        return ""
    result = obj.get("result")
    source = result if isinstance(result, dict) else obj
    raw = source.get("conversation_id")
    return raw if isinstance(raw, str) and _CID_RE.fullmatch(raw) else ""


def _has_payload(obj: Mapping[str, object] | None) -> bool:
    return obj is None or any(key not in _META_KEYS for key in obj)


def _resolve_max_pending_bytes(max_pending_bytes: int | None) -> int:
    value = max_pending_bytes
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    try:
        env_value = int(os.environ.get(RESUME_PENDING_MAX_BYTES_ENV, "0"))
    except ValueError:
        env_value = 0
    return env_value if env_value > 0 else DEFAULT_RESUME_PENDING_MAX_BYTES


def extract_conversation_id(line: str) -> str:
    return _extract_from_obj(_parse_obj(line))


@final
class ResumeLineGuard:
    def __init__(
        self, expected_cid: str = "", *, enabled: bool = True, max_pending_bytes: int | None = None
    ) -> None:
        self._expected_cid, self._enabled = expected_cid, enabled
        self._max_pending_bytes = _resolve_max_pending_bytes(max_pending_bytes)
        self._cid, self._ended_on_result, self._tainted = "", False, False
        self._confirmed, self._emitted = not expected_cid, False

    @property
    def cid(self) -> str:
        return self._cid

    @property
    def ended_on_result(self) -> bool:
        return self._ended_on_result

    @property
    def tainted(self) -> bool:
        return self._tainted

    @property
    def emitted(self) -> bool:
        return self._emitted

    def wrap(self, lines: Iterator[str]) -> Iterator[str]:
        if not self._enabled:
            return lines
        return self._iter_checked(lines)

    def _iter_checked(self, lines: Iterator[str]) -> Iterator[str]:
        pending: list[str] = []
        pending_bytes = 0
        for line in lines:
            obj = _parse_obj(line)
            info = (obj is not None and _is_terminal_obj(obj), _extract_from_obj(obj))
            if not self._expected_cid:
                self._ended_on_result, seen_cid = info
                if seen_cid:
                    if not self._cid:
                        self._cid = seen_cid
                    elif seen_cid != self._cid:
                        self._tainted = True
                yield line
                continue
            if not self._confirmed:
                pending_bytes = yield from self._resume_pending(line, info, pending, pending_bytes)
            else:
                yield from self._resume_confirmed(line, info)
        if self._expected_cid and not self._confirmed:
            raise ResumeCidMismatch("agy_resume_eof_without_cid")

    def _resume_pending(
        self, line: str, info: tuple[bool, str], pending: list[str], pending_bytes: int
    ) -> Generator[str, None, int]:
        terminal, seen_cid = info
        self._ended_on_result = terminal
        if seen_cid:
            if seen_cid != self._expected_cid:
                self._tainted, self._ended_on_result = True, False
                raise ResumeCidMismatch("agy_resume_cid_mismatch")
            self._cid, self._confirmed = seen_cid, True
            for buffered in pending:
                self._emitted |= _has_payload(_parse_obj(buffered))
                yield buffered
            pending.clear()
            self._emitted |= _has_payload(_parse_obj(line))
            yield line
            return 0
        if terminal:
            self._tainted, self._ended_on_result = True, False
            raise ResumeCidMismatch("agy_resume_terminal_without_cid")
        line_bytes = len(line.encode("utf-8")) + 1
        if pending_bytes + line_bytes > self._max_pending_bytes:
            pending.clear()
            self._tainted, self._ended_on_result = True, False
            raise ResumeCidMismatch("agy_resume_buffer_exceeded")
        pending.append(line)
        return pending_bytes + line_bytes

    def _resume_confirmed(self, line: str, info: tuple[bool, str]) -> Iterator[str]:
        terminal, seen_cid = info
        if seen_cid and seen_cid != self._expected_cid:
            self._tainted, self._ended_on_result = True, False
            if self._emitted:
                raise ResumeStreamTainted("agy_resume_stream_tainted")
            raise ResumeCidMismatch("agy_resume_cid_mismatch")
        self._ended_on_result = terminal
        self._emitted |= _has_payload(_parse_obj(line))
        yield line
