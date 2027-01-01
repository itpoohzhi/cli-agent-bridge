"""Допуск запроса к пулу AGY и журнал решения без идентификаторов сессии."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.message import Message
import json
import logging
import re
from typing import Literal, cast

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.agy_clean_home import is_zero_canon_turn
from core.agy_resident_home import PoolPolicy, ResidentAffinityKey, extract_subagent_id, is_known_owner
from core.backend_adapter import TurnContext
from core.chat_key import SRC_HEADER_CHAT_ID, resolve_chat_key
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.resident_retire_telemetry import (
    ALLOWED_RETIRE_REASONS,
    classify_execute_exception,
    normalize_retire_reason,
)
from core.resident_identity import ResidentIdentity, ResidentRequestError

AffinitySource = Literal["subagent", "scoped", "chat_header", "none"]
PoolAction = Literal["hit_cold", "hit_reuse", "retire_respawn", "fallback"]
ModelAllowedFn = Callable[[str], bool]
_LOG = logging.getLogger(__name__)
_LOG_MODEL_CHECKER: ContextVar[ModelAllowedFn | None] = ContextVar("agy_log_model_checker", default=None)
_SECRET_MODEL_RE = re.compile(
    r"^(?:(?:sk|pk|key|tok|token|secret|bearer|xox[abprs]?)[-_:]|aiza|ghp_|gho_|eyj)|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


@contextmanager
def bind_log_model_checker(checker: ModelAllowedFn | None) -> Iterator[None]:
    token = _LOG_MODEL_CHECKER.set(checker)
    try:
        yield
    finally:
        _LOG_MODEL_CHECKER.reset(token)


@dataclass(frozen=True, slots=True)
class EligibilityDecision:
    eligible: bool
    reason: str
    key: ResidentAffinityKey | None = None
    frame: bytes = b""
    affinity_src: AffinitySource = "none"


def _scoped_session(ctx: TurnContext) -> str:
    identity: object = ctx.resident_identity
    if not isinstance(identity, ResidentIdentity) or identity.ephemeral or identity.principal_hash != ctx.owner_hash:
        return ""
    if identity.conversation_id != ctx.conversation_id:
        return ""
    scoped: object = identity.scoped_session_id
    return scoped if isinstance(scoped, str) and scoped.isprintable() and scoped.strip() == scoped else ""


def _chat_header(ctx: TurnContext) -> str:
    headers: object = getattr(ctx.handler, "headers", None)
    if isinstance(headers, (Mapping, Message)):
        # HTTPMessage реализует нужные операции доступа, включая get_all для дублей.
        chat = resolve_chat_key(None, headers=cast("Mapping[str, object]", headers), sources=(SRC_HEADER_CHAT_ID,))
        if chat.keyed:
            return chat.value
    return ""


def _affinity(ctx: TurnContext, scoped: str) -> tuple[AffinitySource, str, str]:
    subagent = extract_subagent_id(ctx)
    conversation = scoped or _chat_header(ctx)
    source: AffinitySource = "scoped" if scoped else "chat_header"
    if subagent and conversation:
        # Отдельный профиль исключает совпадение пары с одиночным subagent ID.
        pair = json.dumps([subagent, conversation], separators=(",", ":"))
        return "subagent", pair, f"subagent:{source}"
    if subagent:
        return "subagent", subagent, "subagent"
    if conversation:
        return source, conversation, source
    return "none", "", "none"


def encode_checked(prompt: str, driver: AgyStreamJsonDriver, policy: PoolPolicy) -> bytes | str:
    try:
        frame = driver.encode_turn(prompt)
    except ResidentRequestError as exc:
        return "frame_oversize" if exc.http_status == 413 else "encode_error"
    except (TypeError, ValueError):
        return "encode_error"
    return "frame_oversize" if len(frame) > min(policy.frame_clamp_bytes, HARD_FRAME_CLAMP_BYTES) else frame


def classify_eligibility(
    ctx: TurnContext, driver: AgyStreamJsonDriver, policy: PoolPolicy, *, check_frame: bool = True,
) -> EligibilityDecision:
    try:
        return _classify_eligibility(ctx, driver, policy, check_frame=check_frame)
    except Exception:
        # execute_if_eligible запишет безопасную причину и оставит запрос холодному пути.
        return EligibilityDecision(False, "classification_error")


def _classify_eligibility(
    ctx: TurnContext, driver: AgyStreamJsonDriver, policy: PoolPolicy, *, check_frame: bool,
) -> EligibilityDecision:
    if is_zero_canon_turn(ctx):
        return EligibilityDecision(False, "zero_canon")
    if ctx.images:
        return EligibilityDecision(False, "images_unsupported_in_pool")
    if not is_known_owner(ctx.owner_hash):
        return EligibilityDecision(False, "unknown_owner")
    scoped = _scoped_session(ctx)
    if ctx.conversation_id and not scoped:
        return EligibilityDecision(False, "external_conversation_id")
    if not ctx.conversation_ephemeral and not scoped:
        return EligibilityDecision(False, "non_ephemeral_conversation")
    source, affinity, affinity_profile = _affinity(ctx, scoped)
    if not affinity:
        return EligibilityDecision(False, "missing_affinity_key")
    profile = f"standard:em={int(ctx.emulate_tools)}:{affinity_profile}"
    key = ResidentAffinityKey(ctx.owner_hash, affinity, ctx.target_model or ctx.model, ctx.effort, profile)
    # При наличии слота лимит применяется к дельте; публичный вызов проверяет полный кадр.
    encoded = encode_checked(ctx.prompt, driver, policy) if check_frame else b""
    if isinstance(encoded, str):
        return EligibilityDecision(False, encoded, affinity_src=source)
    return EligibilityDecision(True, "ok", key, encoded, source)


def _log_identifiers(ctx: TurnContext) -> Iterator[object]:
    yield _chat_header(ctx)
    yield ctx.conversation_id
    identity: object = ctx.resident_identity
    if isinstance(identity, ResidentIdentity):
        yield identity.conversation_id
        yield identity.scoped_session_id
    yield getattr(ctx, "cid", "")
    headers: object = getattr(ctx.handler, "headers", None)
    names = ("x-conversation-id", "x-session-id", "x-dsh-chat-id")
    if isinstance(headers, (Mapping, Message)):
        for name, value in cast("Mapping[str, object]", headers).items():
            if name.lower() in names:
                yield value
    else:
        get_header: object = getattr(headers, "get", None)
        if callable(get_header):
            for name in names:
                yield get_header(name)
                yield get_header(name.title())


def sanitize_model_for_log(ctx: TurnContext, *, is_known_model: ModelAllowedFn | None = None) -> str:
    model: object = ctx.target_model or ctx.model
    if not isinstance(model, str) or len(model) > 48:
        return "invalid"
    if not re.fullmatch(r"[A-Za-z0-9._:/-]+", model) or _SECRET_MODEL_RE.search(model) is not None:
        return "invalid"
    try:
        forbidden = {
            value.strip().casefold() for value in _log_identifiers(ctx)
            if isinstance(value, str) and value
        }
        if model.casefold() in forbidden:
            return "invalid"
        checker = is_known_model if is_known_model is not None else _LOG_MODEL_CHECKER.get()
        if checker is not None and not checker(model):
            return "invalid"
    except Exception:
        return "invalid"
    return model


def log_pool_decision(
    ctx: TurnContext, source: AffinitySource, action: PoolAction, reason: str, *,
    delta_len: int, frame_bytes: int, is_known_model: ModelAllowedFn | None = None,
) -> None:
    if not _LOG.isEnabledFor(logging.INFO):
        return
    safe_model = sanitize_model_for_log(ctx, is_known_model=is_known_model)
    _LOG.info(
        "agy_resident_pool_decision action=%s reason=%s model=%s emulate_tools=%s "
        "affinity_src=%s prompt_len=%d delta_len=%d frame_bytes=%d",
        action, reason, safe_model, ctx.emulate_tools, source, len(ctx.prompt), delta_len, frame_bytes,
    )


_ALLOWED_RETIRE_REASONS = ALLOWED_RETIRE_REASONS
_ALLOWED_RETIRE_PHASES = frozenset({"lane", "execute", "release"})


def _safe_retire_token(value: str, allowed: frozenset[str]) -> str:
    return value if value in allowed else "invalid"


def log_pool_retire(
    reason: str,
    phase: str,
    *,
    exc: BaseException | None = None,
) -> None:
    if not _LOG.isEnabledFor(logging.INFO):
        return
    safe_reason, safe_action = normalize_retire_reason(reason)
    safe_phase = _safe_retire_token(phase, _ALLOWED_RETIRE_PHASES)
    if exc is not None:
        try:
            diag = classify_execute_exception(exc)
            extra = diag.to_suffix()
            code = diag.reason
        except Exception:
            code, extra = "telemetry_error", ""
        if extra:
            _LOG.info(
                "agy_resident_pool_retire reason=%s phase=%s code=%s %s",
                safe_reason,
                safe_phase,
                code,
                extra,
            )
        else:
            _LOG.info(
                "agy_resident_pool_retire reason=%s phase=%s code=%s",
                safe_reason,
                safe_phase,
                code,
            )
        return
    if safe_action is not None:
        _LOG.info(
            "agy_resident_pool_retire reason=%s phase=%s action=%s",
            safe_reason,
            safe_phase,
            safe_action,
        )
    else:
        _LOG.info("agy_resident_pool_retire reason=%s phase=%s", safe_reason, safe_phase)
