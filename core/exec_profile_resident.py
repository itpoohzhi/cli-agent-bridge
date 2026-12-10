"""Сборка resident-хода и проверка внутреннего execution-ticket."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from core.backend_adapter import strip_bridge_secrets
from core.subbridge_zero_canon import is_zero_canon_profile
from core.zero_canon_fs import _SECRET_ENV_EXACT, _SECRET_ENV_SUFFIXES
from core.exec_profile_host import ExecProfileService, get_exec_service
from core.exec_profile_sessions import ExecTurnLease
from core.exec_profile_types import ExecPlan
from core.resident_identity import ResidentIdentity
from core.resident_turn_envelope import (
    ResidentExecutionTrust,
    ResidentTurnEnvelope,
    unwrap_resident_trust,
)
from core.stdio_resident.claude_turn_wire import attach_claude_content_blocks
from core.stdio_resident.runtime_types import ResidentTurnOptions


if TYPE_CHECKING:
    from adapters.stdio_resident_runtime import ResidentTrustConfig


def sanitize_exec_spawn_env(env: Mapping[str, str]) -> dict[str, str]:
    """Возвращает копию окружения exec-процесса без сервисных секретов моста.

    Вход и ``os.environ`` не мутируются. Имена сверяются без учёта регистра:
    удаляются ``BRIDGE_KEY``, ``BRIDGE_API_KEY``, ``INTERNAL_SERVICE_KEY``,
    ``META_API_KEY``, ``*_BRIDGE_KEY``, ``*_SERVICE_KEY`` и всё, что убирает
    ``strip_bridge_secrets``. Runtime-переменные (``PATH``, ``HOME``, прокси,
    ``FACTORY_API_KEY``, ``OPENAI_*``, ``CODEX_HOME`` и т.д.) сохраняются.
    """
    cleaned = strip_bridge_secrets(dict(env))
    return {
        k: v for k, v in cleaned.items()
        if (u := k.upper()) not in _SECRET_ENV_EXACT and not u.endswith(_SECRET_ENV_SUFFIXES)
    }


@dataclass(frozen=True, slots=True)
class PreparedResidentChat:
    """Подготовленные данные одного хода, не сериализуемые в клиентский запрос."""

    envelope: ResidentTurnEnvelope
    options: ResidentTurnOptions
    extra_turn_context: dict[str, Any]
    usage_sink: list[Any] | None


def build_trusted_execution_trust(
    identity: ResidentIdentity | None, handler: Any
) -> ResidentIdentity | ResidentExecutionTrust | None:
    """Берёт доверие исключительно с серверного HTTP-handler."""
    plan: object = getattr(handler, "_exec_plan", None)
    lease: object = getattr(handler, "_exec_lease", None)
    svc = get_exec_service(handler)
    if plan is None and lease is None:
        return identity
    if not isinstance(plan, ExecPlan) or not isinstance(lease, ExecTurnLease):
        raise PermissionError("exec_profile_forbidden")
    trusted = ResidentExecutionTrust(
        identity=identity, exec_plan=plan, exec_lease=lease, exec_service=svc
    )
    _ = verify_internal_exec_trust(trusted)
    return trusted


def verify_internal_exec_trust(
    trusted: ResidentIdentity | ResidentExecutionTrust | None,
) -> tuple[ExecPlan | None, ExecTurnLease | None, Any]:
    """Проверяет принадлежность ticket сервису, а не только наличие плана."""
    _, plan, lease, svc = unwrap_resident_trust(trusted)
    if plan is None:
        if lease is not None or svc is not None:
            raise PermissionError("exec_profile_forbidden")
        return None, None, None
    if not isinstance(cast(object, plan), ExecPlan):
        raise PermissionError("exec_profile_forbidden")
    if plan.execution_mode != "server":
        return plan, None, None
    if (
        not isinstance(lease, ExecTurnLease)
        or not isinstance(svc, ExecProfileService)
        or lease.plan != plan
        or not svc.revalidate_lease(lease)
    ):
        raise PermissionError("exec_profile_forbidden")
    return plan, lease, svc


def _resident_context(
    adapter: Any, data: Mapping[str, Any], envelope: ResidentTurnEnvelope, prompt: str
) -> dict[str, Any]:
    """Копирует клиентский контекст, удаляя недоверенные execution-поля."""
    raw: object = data.get("turn_context")
    context = dict(cast(Mapping[str, Any], raw)) if isinstance(raw, Mapping) else {}
    for key in ("exec_plan", "_exec_plan", "_exec_lease", "_exec_service", "images"):
        _ = context.pop(key, None)
    context = attach_claude_content_blocks(adapter._protocol, data, envelope, context)
    from core.stdio_resident.inline_image_wire import normalize_inline_images

    # Только серверно-валидированные изображения (data[images]); клиентский turn_context[images] отброшен.
    images = normalize_inline_images(data.get("images"))
    if images:
        context["images"] = images
    identity = envelope.identity
    context["ephemeral"] = bool(identity.ephemeral)
    # Zero-Canon определяется профилем ревью, а не запретом warm reuse (ephemeral).
    profile = str(getattr(envelope, "review_profile", "") or "")
    context["zero_canon"] = is_zero_canon_profile(profile) or bool(getattr(identity, "zero_canon", False))
    context["principal_hash"] = identity.principal_hash
    context["conversation_key"] = "" if identity.ephemeral else identity.scoped_session_id
    context["_full_prompt_fallback"] = prompt
    return context


def prepare_resident_chat(
    adapter: Any, data: Mapping[str, Any], trust: ResidentTrustConfig
) -> PreparedResidentChat:
    """Собирает envelope/options после проверки внутреннего доверия."""
    from adapters.stdio_resident_runtime import build_resident_envelope_from_chat

    exec_plan, exec_lease, exec_service = verify_internal_exec_trust(trust.trusted_identity)
    envelope, raw_prompt = build_resident_envelope_from_chat(
        adapter.id, data, adapter._hmac_secret, trust
    )
    context = _resident_context(adapter, data, envelope, raw_prompt)
    native = exec_plan is not None and exec_plan.execution_mode == "server"
    if native:
        assert exec_plan is not None
        context.update(
            _exec_plan=exec_plan, _exec_lease=exec_lease, _exec_service=exec_service,
            exec_plan=exec_plan, cwd=exec_plan.canonical_cwd or envelope.cwd_norm,
        )
    cancel_event = data.get("_cancel_event")
    if exec_lease is not None and cancel_event is None:
        cancel_event = exec_lease._cancel
    raw_cap = adapter._config.max_turn_output_bytes
    cap = max(1024, int(raw_cap if raw_cap else 4194304))
    options = ResidentTurnOptions(
        argv_builder=partial(adapter._build_argv, envelope), cancel_event=cancel_event,
        require_auth=trust.require_auth, extra_turn_context=context,
        max_output_bytes=cap if envelope.emulate_tools or native else None,
        terminal_validator=data.get("_terminal_validator"), keepalive=data.get("_keepalive"),
    )
    raw_sink = data.get("_turn_usage_sink")
    sink = cast(list[Any], raw_sink) if isinstance(raw_sink, list) else None
    return PreparedResidentChat(envelope, options, context, sink)


def resident_chat_gate(
    adapter: Any, prepared: PreparedResidentChat
) -> AbstractContextManager[Any]:
    """Сохраняет прежний admission и обход для локального mock-stream."""
    from adapters.stdio_drivers.pool_slot_alignment import effective_active_cap
    from adapters.stdio_drivers.qoder_admission import GATE

    mock_stream: object = cast(dict[str, Any], vars(adapter._session_manager)).get("execute_turn_stream")
    active_cap = effective_active_cap(adapter._protocol, adapter._driver_config)
    if active_cap is None or callable(mock_stream):
        return nullcontext()
    return GATE.permit(
        adapter._protocol, active_cap, timeout_s=float(adapter._config.lease_wait_s),
        trace_id=prepared.envelope.identity.scoped_session_id[:16],
    )
