"""Дельта resume для claude -p (AD-005/CD-006): только новый хвост сообщений и reasoning.effort.

Леджер хранит лишь (count, chain digest) на (key_digest, session_id) — без текста.
Запись делается на этапе плана: любой сбой инвалидирует сессию (новый session_id).
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, Protocol, TypeVar

from core.claude_session import SessionLease, SessionMode, SessionPlan

ENV_RESUME_DELTA: Final[str] = "CLAUDE_P_BRIDGE_RESUME_DELTA"
DEFAULT_MAX_ENTRIES: Final[int] = 1024
_OFF: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})
_BARRED_ROLES: Final[frozenset[str]] = frozenset({"system", "developer"})

PromptFor = Callable[[dict[str, Any], Any, list[Any], Any], str]
ImagesFor = Callable[[dict[str, Any]], list[Any]]


class _TurnLike(Protocol):
    @property
    def req(self) -> object: ...

    @property
    def tools(self) -> object: ...

    @property
    def mode_spec(self) -> object: ...

    def _replace(self, **kwargs: Any) -> Any: ...


_T = TypeVar("_T", bound=_TurnLike)


def is_resume_delta_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Kill switch CLAUDE_P_BRIDGE_RESUME_DELTA (по умолчанию включено)."""
    src = os.environ if env is None else env
    raw = src.get(ENV_RESUME_DELTA, "").strip().lower()
    return raw not in _OFF


def _clean_effort(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text or None


def resolve_reasoning_effort(req: Mapping[str, Any]) -> str | None:
    """reasoning_effort, затем reasoning.effort; нестроки и пустые значения игнорируются."""
    direct = _clean_effort(req.get("reasoning_effort"))
    if direct:
        return direct
    nested = req.get("reasoning")
    return _clean_effort(nested.get("effort")) if isinstance(nested, Mapping) else None


def _message_digest(message: object) -> str:
    blob = json.dumps(message, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8", "backslashreplace")).hexdigest()


def chain_digests(messages: Sequence[object]) -> list[str]:
    """Накопительные digest'ы: элемент i покрывает сообщения 0..i."""
    out: list[str] = []
    prev = ""
    for message in messages:
        prev = hashlib.sha256((prev + _message_digest(message)).encode("ascii")).hexdigest()
        out.append(prev)
    return out


def _prefix_digest(messages: Sequence[object], count: int) -> str:
    chain = chain_digests(messages[:count])
    return chain[-1] if chain else ""


def _role(message: object) -> str:
    role = message.get("role") if isinstance(message, Mapping) else None
    return role.strip().lower() if isinstance(role, str) else ""


class ResumeLedger:
    """Потокобезопасный LRU-леджер (count, chain digest) по (key_digest, session_id)."""

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        self._max = max(1, int(max_entries))
        self._entries: OrderedDict[tuple[str, str], tuple[int, str]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key_digest: str, session_id: str) -> tuple[int, str] | None:
        with self._lock:
            entry = self._entries.get((key_digest, session_id))
            if entry is not None:
                self._entries.move_to_end((key_digest, session_id))
            return entry

    def record(self, key_digest: str, session_id: str, messages: Sequence[object]) -> None:
        """Запоминает только число сообщений и digest их цепочки."""
        entry = (len(messages), _prefix_digest(messages, len(messages)))
        with self._lock:
            self._entries[(key_digest, session_id)] = entry
            self._entries.move_to_end((key_digest, session_id))
            while len(self._entries) > self._max:
                _ = self._entries.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


DEFAULT_LEDGER: Final[ResumeLedger] = ResumeLedger()


def select_resume_messages(
    ledger: ResumeLedger, key_digest: str, session_id: str, messages: Sequence[object]
) -> list[object] | None:
    """Хвост без assistant при совпавшем префиксе; None при расхождении, system/developer или без записи."""
    entry = ledger.get(key_digest, session_id)
    if entry is None:
        return None
    count, digest = entry
    if count > len(messages) or _prefix_digest(messages, count) != digest:
        return None
    tail = list(messages[count:])
    if not tail or any(_role(m) in _BARRED_ROLES for m in tail):
        return None
    return [m for m in tail if _role(m) != "assistant"]


def resume_delta_turn(
    turn: _T,
    lease: SessionLease,
    key_digest: str,
    prompt_for: PromptFor,
    images_for: ImagesFor,
    ledger: ResumeLedger | None = None,
) -> _T:
    """План сессии в turn; на RESUME с дельтой — prompt/images только из дельты. Всегда пишет в леджер."""
    book = DEFAULT_LEDGER if ledger is None else ledger
    changes: dict[str, Any] = {"session_plan": SessionPlan(lease.mode, lease.session_id)}
    if not is_resume_delta_enabled():
        return turn._replace(**changes)
    req = turn.req
    raw = req.get("messages") if isinstance(req, Mapping) else None
    if isinstance(req, Mapping) and isinstance(raw, list):
        messages: list[object] = list(raw)
        delta = None
        if lease.mode is SessionMode.RESUME:
            delta = select_resume_messages(book, key_digest, lease.session_id, messages)
        if delta:
            sub: dict[str, Any] = {**dict(req), "messages": delta}
            images = images_for(sub)
            changes.update(prompt=prompt_for(sub, turn.tools, images, turn.mode_spec), images=images)
        book.record(key_digest, lease.session_id, messages)
    return turn._replace(**changes)
