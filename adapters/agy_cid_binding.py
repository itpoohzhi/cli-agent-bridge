"""Bind a trusted AGY conversation to one turn in its child namespace."""

from __future__ import annotations

import re
import stat
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Final, TypeGuard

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


class AgyCidBinder:
    """Share one binder across turns using the same conversation namespace."""

    def __init__(self) -> None:
        self._leases: dict[str, str] = {}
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
        with self._lock:
            if self._leases.setdefault(cid, request.turn_id) != request.turn_id:
                busy = NamespaceAdmissionStatus.CID_BUSY
                return BindingDecision(busy, None, busy.value)
        return BindingDecision(status, bound, status.value)

    def release(self, cid: str, turn_id: str) -> None:
        with self._lock:
            if self._leases.get(cid) == turn_id:
                del self._leases[cid]
