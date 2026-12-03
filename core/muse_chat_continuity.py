"""Opt-in chat-id continuity for muse sessions (AD-003 / CD-004).

Pure helper: no I/O, no logging. With ``MUSE_BRIDGE_CHAT_ID_CONTINUITY`` on and
no ``prompt_cache_key``, the session id is a digest of the length-prefixed
``(chat_id, subagent_id)`` pair. ``PrefixGuard`` keeps only counts and chain
digests (never raw text) and rotates a generation suffix when the incoming
history is not an append-only extension of the previous request.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from typing import cast

ENV_CONTINUITY = "MUSE_BRIDGE_CHAT_ID_CONTINUITY"
HEADER_CHAT_ID = "x-dsh-chat-id"
HEADER_SUBAGENT_ID = "x-subagent-id"
HEADER_OWNER_HASH = "x-owner-token-hash"
KEY_PREFIX = "dsh:"
MAX_CHAT_ID_LEN = 512
DEFAULT_MAX_ENTRIES = 2048

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SUBAGENT_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_DOMAIN = "muse-chat-continuity/v1"
_EMPTY_CHAIN = hashlib.sha256(b"muse-prefix-guard/v1").hexdigest()


def is_continuity_enabled(environ: Mapping[str, str]) -> bool:
    """True only when the opt-in env flag holds a truthy value (default off)."""
    raw = environ.get(ENV_CONTINUITY)
    return raw is not None and raw.strip().lower() in _TRUTHY


def _field(text: str) -> bytes:
    """Length-prefixed field: no delimiter can shift bytes between fields."""
    raw = text.encode("utf-8", "surrogatepass")
    return len(raw).to_bytes(8, "big") + raw


def scoped_session_key(chat_id: str, subagent_id: str, salt: str = "") -> str:
    """``dsh:`` + sha256 over the length-prefixed (salt, chat, subagent) fields."""
    material = b"".join(_field(x) for x in (_DOMAIN, salt, chat_id, subagent_id))
    return KEY_PREFIX + hashlib.sha256(material).hexdigest()


def sanitize_subagent_id(value: object) -> str | None:
    """Accept ``[A-Za-z0-9._:-]`` up to 128 chars, otherwise None."""
    if isinstance(value, str) and _SUBAGENT_RE.fullmatch(value):
        return value
    return None


def _valid_chat_id(value: object) -> str | None:
    """Strict chat-id profile: stripped, non-empty, bounded, no control chars."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_CHAT_ID_LEN:
        return None
    for ch in text:
        code = ord(ch)
        if code < 32 or code == 127 or 0xD800 <= code <= 0xDFFF:
            return None
    return text


def _header(headers: Mapping[str, object] | None, name: str) -> object:
    """Case-insensitive header lookup that also works for plain dicts."""
    if headers is None:
        return None
    value = headers.get(name)
    if value is not None:
        return value
    for key in headers:
        if str(key).lower() == name:
            return headers[key]
    return None


def _msg_digest(message: object) -> bytes:
    try:
        blob = json.dumps(
            message,
            sort_keys=True,
            ensure_ascii=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        blob = repr(message)
    return hashlib.sha256(blob.encode("utf-8", "backslashreplace")).digest()


def _chain_digests(messages: Sequence[object]) -> list[str]:
    """Chain digest after 0..n messages (index i covers the first i messages)."""
    chain = [_EMPTY_CHAIN]
    for message in messages:
        step = bytes.fromhex(chain[-1]) + _msg_digest(message)
        chain.append(hashlib.sha256(step).hexdigest())
    return chain


class PrefixGuard:
    """Thread-safe, LRU-bounded append-only prefix tracker.

    Stores only ``(count, chain digest, generation)`` per key; no raw text.
    State is in-memory: after a restart or eviction a key starts at generation 0.
    """

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        self._max = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._state: OrderedDict[str, tuple[int, str, int]] = OrderedDict()

    def observe(self, key: str, messages: Sequence[object]) -> int:
        """Record ``messages`` for ``key`` and return the current generation.

        The generation increments when the history is shorter, edited or
        reordered relative to the previous request; an identical retry or an
        append-only extension keeps it.
        """
        chain = _chain_digests(messages)
        count = len(chain) - 1
        with self._lock:
            gen = 0
            prev = self._state.get(key)
            if prev is not None:
                prev_count, prev_digest, gen = prev
                if prev_count > count or chain[prev_count] != prev_digest:
                    gen += 1
            self._state[key] = (count, chain[-1], gen)
            self._state.move_to_end(key)
            while len(self._state) > self._max:
                self._state.popitem(last=False)
            return gen

    def snapshot(self) -> dict[str, tuple[int, str, int]]:
        """Copy of the stored state (for diagnostics and tests)."""
        with self._lock:
            return dict(self._state)

    def __len__(self) -> int:
        with self._lock:
            return len(self._state)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._state


def _as_messages(value: object) -> list[object]:
    if isinstance(value, (list, tuple)):
        return list(cast("Sequence[object]", value))
    return []


def _owner_salt(headers: Mapping[str, object] | None) -> str:
    value = _header(headers, HEADER_OWNER_HASH)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def resolve_session_id(
    legacy_value: str,
    headers: Mapping[str, object] | None,
    messages: object,
    guard: PrefixGuard,
    enabled: bool,
) -> str:
    """Legacy id when disabled, when it is non-empty or when an id is missing.

    Otherwise the scoped key (salted by the optional owner-token-hash header),
    with a ``#<gen>`` suffix once the history has been rewound or edited.
    """
    if not enabled or legacy_value:
        return legacy_value
    chat_id = _valid_chat_id(_header(headers, HEADER_CHAT_ID))
    subagent_id = sanitize_subagent_id(_header(headers, HEADER_SUBAGENT_ID))
    if chat_id is None or subagent_id is None:
        return legacy_value
    key = scoped_session_key(chat_id, subagent_id, _owner_salt(headers))
    gen = guard.observe(key, _as_messages(messages))
    return key if gen == 0 else f"{key}#{gen}"
