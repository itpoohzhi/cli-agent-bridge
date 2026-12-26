"""Bind a trusted AGY conversation to one turn in its child namespace."""

from __future__ import annotations

import re
import stat
import threading
from asyncio import CancelledError
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Final, Protocol, TypeGuard

CID_RE_PATTERN: Final = r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}"
_CID_RE: Final = re.compile(CID_RE_PATTERN)


class CidProvenance(str, Enum):
    PRE_SPAWN_RESUME = "pre_spawn_resume"
    NATIVE_CONTROL_FRAME = "native_control_frame"
    UNBOUND = "unbound"


class NamespaceAdmissionStatus(str, Enum):
    ADMITTED = "admitted"
    ZERO_CANON_OFF = "zero_canon_off"
    EPHEMERAL_OFF = "ephemeral_off"
    INVALID_CID = "invalid_cid"
    UNSAFE_DIR = "unsafe_dir"
    UNTRUSTED_PROVENANCE = "untrusted_provenance"
    CID_BUSY = "cid_busy"
    ANCHOR_UNAVAILABLE = "anchor_unavailable"
    PREEXISTING_DB_REJECTED = "preexisting_db_rejected"


def _valid_cid(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _CID_RE.fullmatch(value) is not None


def _control_frame(payload: Mapping[str, object], kind: object) -> bool:
    if kind not in ("init", "step_update"):
        return False
    if payload.get("type", kind) != kind or payload.get("event", kind) != kind:
        return False
    return not any(k in payload for k in ("text", "delta", "text_delta", "tool_output"))


def extract_trusted_control_cid(payload: Mapping[str, object] | None) -> str | None:
    """Accept only native envelopes supplied by the transport's frame decoder."""
    if not isinstance(payload, Mapping):
        return None
    kind = payload.get("type", payload.get("event"))
    if not _control_frame(payload, kind):
        return None
    result = payload.get("result")
    nested = None
    if isinstance(result, Mapping):
        if not _control_frame(result, kind):
            return None
        nested = result.get("conversation_id")
    cid = payload.get("conversation_id", nested)
    if nested is not None and nested != cid:
        return None
    return cid if _valid_cid(cid) else None


def resolve_conversations_dir(
    child_env: Mapping[str, str],
    *,
    is_zero_canon: bool,
    explicit_conv_dir: Path | None = None,
) -> Path | None:
    if is_zero_canon:
        return None
    if explicit_conv_dir is not None:
        return explicit_conv_dir
    home = child_env.get("HOME")
    if not home or not Path(home).is_absolute():
        return None
    return Path(home) / ".gemini" / "antigravity-cli" / "conversations"


@dataclass(frozen=True, slots=True)
class BindRequest:
    """preexisting_db_exists describes the namespace before this spawn."""

    turn_id: str
    cid: str
    provenance: CidProvenance
    conv_dir: Path | None
    generation: int = 0
    watermark: int = 0
    is_resumed: bool = False
    is_zero_canon: bool = False
    is_ephemeral: bool = False
    preexisting_db_exists: bool = False


@dataclass(frozen=True, slots=True)
class BoundConversation:
    cid: str
    provenance: CidProvenance
    generation: int
    watermark: int
    conv_dir: Path
    db_path: Path
    wal_path: Path
    shm_path: Path
    is_resumed: bool


@dataclass(frozen=True, slots=True)
class BindingDecision:
    status: NamespaceAdmissionStatus
    bound: BoundConversation | None
    reason: str


class _ResumeContext(Protocol):
    @property
    def conversation_id(self) -> str: ...

    @property
    def cancel_event(self) -> threading.Event | None: ...

    @property
    def client_gone(self) -> Callable[[], bool] | None: ...


def is_cancelled(ctx: _ResumeContext) -> bool:
    event, gone = ctx.cancel_event, ctx.client_gone
    return bool(event and event.is_set()) or bool(gone and gone())


@dataclass(slots=True)
class _ResumeAnchor:
    ctx: _ResumeContext
    provider: Callable[[str], int | None]
    publish: Callable[[int], None]
    used: bool = False

    def read(self, cid: str) -> int | None:
        if self.used:
            return None
        self.used = True
        try:
            if is_cancelled(self.ctx):
                return None
            anchor = self.provider(cid)
            if is_cancelled(self.ctx):
                return None
        except (Exception, CancelledError):
            return None
        return anchor if type(anchor) is int and anchor >= 0 else None


_RESUME_ANCHOR: Final = ContextVar[_ResumeAnchor | None](
    "agy_resume_anchor", default=None
)


@contextmanager
def resume_anchor_scope(
    ctx: _ResumeContext,
    provider: Callable[[str], int | None] | None,
    publish: Callable[[int], None],
) -> Iterator[None]:
    """Defer a resume anchor to the binder in the synchronous attempt callback."""
    pending = _ResumeAnchor(ctx, provider, publish) if provider is not None else None
    token = _RESUME_ANCHOR.set(pending)
    try:
        yield
    finally:
        if pending is not None:
            pending.used = True
        _RESUME_ANCHOR.reset(token)


def _pending_anchor(bound: BoundConversation) -> _ResumeAnchor | None:
    pending = _RESUME_ANCHOR.get()
    if pending is None or bound.provenance is not CidProvenance.PRE_SPAWN_RESUME:
        return None
    return pending if bound.cid == pending.ctx.conversation_id else None


def _safe_directory(path: Path | None) -> bool:
    if path is None or not path.is_absolute() or ".." in path.parts:
        return False
    try:
        return all(
            stat.S_ISDIR(part.lstat().st_mode)
            for part in (*reversed(path.parents), path)
        )
    except (OSError, ValueError):
        return False


def _admission(request: BindRequest) -> NamespaceAdmissionStatus:
    if request.is_zero_canon:
        return NamespaceAdmissionStatus.ZERO_CANON_OFF
    if request.is_ephemeral:
        return NamespaceAdmissionStatus.EPHEMERAL_OFF
    native = request.provenance is CidProvenance.NATIVE_CONTROL_FRAME
    if not native and request.provenance is not CidProvenance.PRE_SPAWN_RESUME:
        return NamespaceAdmissionStatus.UNTRUSTED_PROVENANCE
    if not _valid_cid(request.cid):
        return NamespaceAdmissionStatus.INVALID_CID
    if not _safe_directory(request.conv_dir):
        return NamespaceAdmissionStatus.UNSAFE_DIR
    if native and not request.is_resumed and request.preexisting_db_exists:
        return NamespaceAdmissionStatus.PREEXISTING_DB_REJECTED
    return NamespaceAdmissionStatus.ADMITTED


@dataclass(frozen=True, slots=True)
class _CidLease:
    turn_id: str


class AgyCidBinder:
    """Share one binder across turns using the same conversation namespace."""

    def __init__(self) -> None:
        self._leases: dict[str, _CidLease] = {}
        self._lock = threading.Lock()

    def admit_and_bind(self, request: BindRequest) -> BindingDecision:
        status = _admission(request)
        directory = request.conv_dir
        if status is not NamespaceAdmissionStatus.ADMITTED or directory is None:
            return BindingDecision(status, None, status.value)

        cid = request.cid
        bound = BoundConversation(
            cid=cid,
            provenance=request.provenance,
            generation=request.generation,
            watermark=request.watermark,
            conv_dir=directory,
            db_path=directory / f"{cid}.db",
            wal_path=directory / f"{cid}.db-wal",
            shm_path=directory / f"{cid}.db-shm",
            is_resumed=request.is_resumed,
        )
        pending = _pending_anchor(bound)
        lease = _CidLease(request.turn_id)
        with self._lock:
            owner = self._leases.setdefault(cid, lease)
        if owner.turn_id != request.turn_id:
            if pending is not None:
                pending.used = True
            busy = NamespaceAdmissionStatus.CID_BUSY
            return BindingDecision(busy, None, busy.value)
        if pending is not None:
            return self._bind_resume_anchor(bound, pending, owner, owner is lease)
        return BindingDecision(status, bound, status.value)

    def _bind_resume_anchor(
        self,
        bound: BoundConversation,
        pending: _ResumeAnchor,
        lease: _CidLease,
        acquired: bool,
    ) -> BindingDecision:
        cid, anchor = bound.cid, None
        try:
            anchor = pending.read(cid)
        finally:
            with self._lock:
                if self._leases.get(cid) is not lease:
                    anchor = None
                elif anchor is None and acquired:
                    del self._leases[cid]
        if anchor is None:
            status = NamespaceAdmissionStatus.ANCHOR_UNAVAILABLE
            return BindingDecision(status, None, status.value)
        watermark = max(bound.watermark, anchor)
        pending.publish(watermark)
        status = NamespaceAdmissionStatus.ADMITTED
        return BindingDecision(
            status, replace(bound, watermark=watermark), status.value
        )

    def release(self, cid: str, turn_id: str) -> None:
        with self._lock:
            owner = self._leases.get(cid)
            if owner is not None and owner.turn_id == turn_id:
                del self._leases[cid]
