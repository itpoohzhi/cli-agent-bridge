from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from typing import final

from core.backend_adapter import BackendProtocolError

_CID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_EVENT_KEYS = ("type", "event")


class ResumeCidMismatch(BackendProtocolError): ...


def _parse_obj(line: str) -> dict[str, object] | None:
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def _is_terminal_obj(obj: Mapping[str, object]) -> bool:
    for key in _EVENT_KEYS:
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value == "result"
    return False


def _extract_from_obj(obj: Mapping[str, object] | None) -> str:
    if obj is None:
        return ""
    result = obj.get("result")
    raw = (
        result.get("conversation_id")
        if isinstance(result, dict)
        else obj.get("conversation_id")
    )
    if isinstance(raw, str) and bool(_CID_RE.fullmatch(raw)):
        return raw
    return ""


def extract_conversation_id(line: str) -> str:
    return _extract_from_obj(_parse_obj(line))


@final
class ResumeLineGuard:
    def __init__(self, expected_cid: str = "", *, enabled: bool = True) -> None:
        self._expected_cid = expected_cid
        self._enabled = enabled
        self._cid = ""
        self._ended_on_result = False
        self._tainted = False
        self._confirmed = not expected_cid

    @property
    def cid(self) -> str:
        return self._cid

    @property
    def ended_on_result(self) -> bool:
        return self._ended_on_result

    @property
    def tainted(self) -> bool:
        return self._tainted

    def wrap(self, lines: Iterator[str]) -> Iterator[str]:
        if not self._enabled:
            return lines
        return self._iter_checked(lines)

    def _iter_checked(self, lines: Iterator[str]) -> Iterator[str]:
        pending: list[str] = []
        for line in lines:
            obj = _parse_obj(line)
            terminal = obj is not None and _is_terminal_obj(obj)
            seen_cid = _extract_from_obj(obj)
            self._ended_on_result = terminal
            if not self._expected_cid:
                self._track_new_cid(seen_cid)
                yield line
            elif not self._confirmed:
                if seen_cid:
                    if seen_cid != self._expected_cid:
                        raise ResumeCidMismatch("agy_resume_cid_mismatch")
                    self._cid = seen_cid
                    self._confirmed = True
                    yield from pending
                    pending.clear()
                    yield line
                elif terminal:
                    raise ResumeCidMismatch("agy_resume_terminal_without_cid")
                else:
                    pending.append(line)
            else:
                self._track_confirmed_cid(seen_cid)
                yield line
        self._require_confirmation()

    def _track_new_cid(self, seen_cid: str) -> None:
        if not seen_cid:
            return
        if not self._cid:
            self._cid = seen_cid
        elif seen_cid != self._cid:
            self._tainted = True

    def _track_confirmed_cid(self, seen_cid: str) -> None:
        if seen_cid and seen_cid != self._expected_cid:
            self._tainted = True

    def _require_confirmation(self) -> None:
        if self._expected_cid and not self._confirmed:
            raise ResumeCidMismatch("agy_resume_eof_without_cid")
