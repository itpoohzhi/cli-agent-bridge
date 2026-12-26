"""Structured decision logging and conservative echo policy builder for agy resume."""

from __future__ import annotations

import hashlib
import logging
import math
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, cast

from core.agy_echo_projection import EchoPolicy
from core.log_redaction import mask_credential_context
from core.request_id import current_request_id
from core.tool_block_telemetry import resolve_head_sha

if TYPE_CHECKING:
    from core.agy_resume_plan import DeltaDecision
    from core.agy_tool_guard_flags import AgyToolGuardFlags

_LOGGER_NAME: Final[str] = "adapters.agy_turn_resume"
_UNSAFE_FIELD_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._:/@+*-]+")
_HEX8_RE: Final[re.Pattern[str]] = re.compile(r"\A[0-9a-fA-F]{8}\Z")
_DECISION_FMT: Final[str] = (
    "agy_resume_decision action=%s reason=%s model=%s prompt_len=%d delta_len=%d cid_sha8=%s "
    "req_id=%s head_sha=%s dropped=%d dedup_candidate=%s exact_result_mismatch=%s "
    "prepare_ms=%.2f select_delta_ms=%.2f snippet_sha8=%s"
)

@dataclass(frozen=True, slots=True)
class DecisionLogMeta:
    """Telemetry metadata attached to a resume attempt (contains no prompt text)."""
    dropped: int = 0
    dedup_candidate: bool = False
    exact_result_mismatch: bool = False
    prepare_ms: float = 0.0
    select_delta_ms: float = 0.0
    snippet_sha8: str = "-"

EMPTY_DECISION_META: Final[DecisionLogMeta] = DecisionLogMeta()

@dataclass(frozen=True, slots=True)
class DecisionLogEvent:
    """Structured fields for an agy_resume_decision record (no prompts or secrets)."""
    model: str = ""
    prompt_len: int = 0
    delta_len: int = 0
    cid: str = ""
    meta: DecisionLogMeta = EMPTY_DECISION_META

_EMPTY_DECISION_EVENT: Final[DecisionLogEvent] = DecisionLogEvent()

class _LoggableAttempt(Protocol):
    prompt: str
    _model: str
    _full_prompt_len: int
    _meta: DecisionLogMeta

def _safe_field(value: str, *, fallback: str = "-") -> str:
    cleaned = value.strip()
    return (_UNSAFE_FIELD_RE.sub("_", mask_credential_context(cleaned)) or fallback) if cleaned else fallback

def _sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:8]

def _normalize_snippet_sha8(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or cleaned == "-":
        return "-"
    return cleaned.lower() if _HEX8_RE.match(cleaned) else _sha8(cleaned)

def _nonneg_ms(value: float) -> float:
    val = float(value)
    return max(0.0, val) if math.isfinite(val) else 0.0

def elapsed_ms(start_s: float) -> float:
    """Return non-negative elapsed milliseconds since a perf_counter timestamp."""
    return _nonneg_ms((time.perf_counter() - start_s) * 1000.0)

def hash_snippet(prompt: str, offset: int, max_chars: int = 256) -> str:
    """Return an 8-char SHA-256 prefix of the prompt tail without exposing text."""
    if offset < 0 or offset >= len(prompt) or max_chars <= 0:
        return "-"
    snippet = prompt[offset : offset + max_chars]
    return _sha8(snippet) if snippet else "-"

def make_decision_meta(
    decision: DeltaDecision, start_s: float, select_delta_ms: float, prompt: str, offset: int,
) -> DecisionLogMeta:
    """Capture timing, echo flags, and hashed tail snippet for decision logging."""
    return DecisionLogMeta(
        dropped=decision.dropped, dedup_candidate=decision.dedup_candidate,
        exact_result_mismatch=decision.exact_result_mismatch, prepare_ms=elapsed_ms(start_s),
        select_delta_ms=_nonneg_ms(select_delta_ms), snippet_sha8=hash_snippet(prompt, offset),
    )

def _normalize_allowlist(raw: object) -> frozenset[str]:
    if raw is None or isinstance(raw, (str, bytes, Mapping)) or not isinstance(raw, Iterable):
        return frozenset()
    return frozenset(s for item in cast("Iterable[object]", raw) if isinstance(item, str) and (s := item.strip()))


def _extract_schema_tool_names(tool_schemas: object) -> frozenset[str]:
    """Извлечь имена из ключей реестра или из отдельных схем инструментов."""
    if isinstance(tool_schemas, Mapping):
        return _normalize_allowlist(cast("Mapping[object, object]", tool_schemas).keys())
    if isinstance(tool_schemas, (str, bytes)) or not isinstance(tool_schemas, Iterable):
        return frozenset()

    names: set[str] = set()
    for item in cast("Iterable[object]", tool_schemas):
        if not isinstance(item, Mapping):
            continue
        schema = cast("Mapping[object, object]", item)
        direct_name = schema.get("name")
        if isinstance(direct_name, str) and (name := direct_name.strip()):
            names.add(name)
            continue
        function = schema.get("function")
        if isinstance(function, Mapping):
            nested_name = cast("Mapping[object, object]", function).get("name")
            if isinstance(nested_name, str) and (name := nested_name.strip()):
                names.add(name)
    return frozenset(names)


def build_echo_policy(
    flags: AgyToolGuardFlags, tool_schemas: object = None, *, repeatable_tool_names: Iterable[str] | None = None,
) -> EchoPolicy:
    """Распознать схемы как источник разрешённых имён при явном opt-in."""
    if flags.corrupt:
        return EchoPolicy()
    raw = repeatable_tool_names if repeatable_tool_names is not None else getattr(flags, "repeatable_tool_names", None)
    allowlist = _normalize_allowlist(raw)
    if bool(getattr(flags, "echo_dedup_all_tools_enabled", False)):
        allowlist |= _extract_schema_tool_names(tool_schemas)
    return EchoPolicy(flags.echo_dedup_mode, flags.exact_tool_result_mode, allowlist)

def log_resume_decision(
    action: str,
    reason: str,
    event: DecisionLogEvent | None = None,
    *,
    logger: logging.Logger | None = None,
) -> None:
    """Emit structured agy_resume_decision record without prompts, secrets, or tool args."""
    payload = _EMPTY_DECISION_EVENT if event is None else event
    meta = payload.meta
    target = logger if logger is not None else logging.getLogger(_LOGGER_NAME)
    cid_sha8 = _sha8(payload.cid) if payload.cid else ""
    req_id = _safe_field(current_request_id.get() or "", fallback="-")
    head_sha = _safe_field(resolve_head_sha(), fallback="unknown")
    target.info(
        _DECISION_FMT,
        _safe_field(action, fallback="-"), _safe_field(reason, fallback="-"), _safe_field(payload.model, fallback=""),
        int(payload.prompt_len), int(payload.delta_len), cid_sha8, req_id, head_sha, int(meta.dropped),
        "true" if meta.dedup_candidate else "false", "true" if meta.exact_result_mismatch else "false",
        _nonneg_ms(meta.prepare_ms), _nonneg_ms(meta.select_delta_ms), _normalize_snippet_sha8(meta.snippet_sha8),
    )

def log_attempt_decision(
    attempt: _LoggableAttempt, action: str, reason: str, cid: str = "", *, logger: logging.Logger | None = None,
) -> None:
    """Log a decision for a ResumeAttempt using its attached telemetry metadata."""
    event = DecisionLogEvent(
        model=attempt._model, prompt_len=attempt._full_prompt_len,
        delta_len=len(attempt.prompt), cid=cid, meta=attempt._meta,
    )
    log_resume_decision(action, reason, event, logger=logger)
