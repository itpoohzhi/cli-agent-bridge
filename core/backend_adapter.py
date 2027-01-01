"""Контракт и реестр адаптеров (ADR 0002). Фасад владеет HTTP, адаптер запускает CLI.
Зависимость направлена от adapters к core. Виды из fleet разрешаются через переданный реестр.
"""

from __future__ import annotations

import re
import threading
import inspect
from abc import ABC, abstractmethod
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from types import MappingProxyType
from typing import Any, Callable, Literal, Mapping, NamedTuple, Optional, Sequence, TypeVar, cast, get_type_hints
from core import backend_routing_models as _routing_models
from core import url_origin_policy as _origin_policy
from core import delivery_methods as _delivery
from core.adapter_hooks import AdapterHooksMixin
from core.delivery_methods import IMPLEMENTED_METHODS as IMPLEMENTED_METHODS
from core.office_converter import convert_office
from core.attachment_admission import AdmissionLease, AttachmentAdmission
from core.attachment_contract import ERR_INLINE_DISABLED, AttachmentBlock, AttachmentError, AttachmentSet, AttachmentSettings, settings_from_mapping
from core.document_materializer import extracted_document_prompt
from core.attachment_ingress_parser import parse_attachment_source_blocks
from core.attachment_validation import validate_attachment_set
from core.backend_params import validate_backend_params
from core.effort_policy import EFFORT_LEVELS as _RANKED_EFFORT_LEVELS
from core.image_proof import _effort_ok
from core.stdio_resident.parallel_reap import map_parallel
from core.route_attempts import ALLOWED_FAILOVER_STATUSES
from core.routing_contract import FleetViolation as FleetViolation
from core.sq_types import Outcome, PairKey

# Версия контракта: адаптер обязан подтверждать её в qualify() (несовпадение = модели недоступны).
ADAPTER_API = 1
ADAPTER_APIS = (1, 2)

SESSIONS_RESIDENT = "resident"
SESSIONS_NONE = "none"
STREAMING_NATIVE = "native"
STREAMING_EMULATED = "emulated"

StreamSink = Callable[[str, str], bool]
PollCallback = Callable[[], bool]
_AttachmentRequest = TypeVar("_AttachmentRequest", bound=Mapping[str, object])
_CollectImages = Callable[[_AttachmentRequest, _AttachmentRequest, str], list[Mapping[str, str | bytes]]]
_IngressEnv = tuple[Mapping[str, object], Mapping[str, str], Mapping[str, str]]


def _attachment_mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


class InlineAttachmentIngress:
    """Владеет допуском до конца POST, вне HTTP — до конца проверки."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._settings = AttachmentSettings()
        self._admission = AttachmentAdmission(self._settings)
        self.pending_turn = ContextVar[ExitStack | None]("pending_attachment_turn")

    def _admission_for(self, settings: AttachmentSettings, local: ExitStack | None = None) -> AttachmentAdmission:
        with self._lock:
            if settings != self._settings:
                self._admission = AttachmentAdmission(settings)
                self._settings = settings
            admission = self._admission
        if local is not None and (owner := self.pending_turn.get(local)) is not None:
            owner.enter_context(admission.acquire_lease(0, heavy=True))
            if owner is not local:
                self.pending_turn.set(None)
        return admission

    def acquire_pre_body_lease(self, length: int, environ: Mapping[str, str], limits: object = None) -> AdmissionLease | None:
        gate = self._admission_for(settings_from_mapping(_attachment_mapping(limits), environ))
        return gate.acquire_lease(length, heavy=True) if gate.is_heavy_request(length, has_attachments=False) else None

    def wrap_collector(
        self, fleet: Callable[[], Mapping[str, object]], environ: Mapping[str, str], extensions: Mapping[str, str],
    ) -> Callable[[_CollectImages[_AttachmentRequest]], _CollectImages[_AttachmentRequest]]:
        def decorate(legacy: _CollectImages[_AttachmentRequest]) -> _CollectImages[_AttachmentRequest]:
            @wraps(legacy)
            def collect(request: _AttachmentRequest, model: _AttachmentRequest, effort: str) -> list[Mapping[str, str | bytes]]:
                admitted = self._validate(request.get("messages"), model, effort, (fleet(), environ, extensions))
                return legacy(request, model, effort) if admitted is None else admitted
            return collect
        return decorate

    def _validate(self, messages: object, model: Mapping[str, object], effort: str,
                  env: _IngressEnv) -> list[Mapping[str, str | bytes]] | None:
        fleet, environ, extensions = env
        _delivery.set_active_attachment_set(None)  # keep-alive поток не наследует прошлый запрос
        route = _attachment_mapping(model.get("images"))
        mode = _delivery.resolve_document_mode(model, fleet)
        if mode is None:
            return None
        blocks, role = _delivery.collect_inline_blocks(messages)
        if mode != "inline" and not any(b.get("type") in _delivery.DOCUMENT_BLOCK_TYPES for b in blocks):
            return None
        if not blocks:
            return []
        settings = settings_from_mapping(_attachment_mapping(fleet.get("image_limits")), environ)
        if not settings.enabled or not (settings.inline_enabled if mode == "inline" else settings.documents_enabled):
            raise AttachmentError(ERR_INLINE_DISABLED, "Inline-доставка вложений выключена")
        proof = _attachment_mapping(route.get("proof"))
        formats = _delivery.effective_formats(model, fleet)
        if effort and not _effort_ok(proof, effort):
            formats = frozenset()
        with ExitStack() as local:
            admission = self._admission_for(settings, local)
            attachments = validate_attachment_set(parse_attachment_source_blocks(blocks, role, settings=settings), settings, formats)
            if mode == "inline" and any(block.mime == _delivery.PPTX_MIME for block in attachments.blocks):
                with admission.acquire_lease(0, office=True):
                    attachments = _delivery.coerce_claude_attachments(attachments, settings, convert_office)
            _delivery.set_active_attachment_set(attachments)
            return _delivery.inline_image_parts(attachments, extensions)

    def extract_prompt(self, attachments: AttachmentSet, settings: AttachmentSettings) -> str:
        """Разделяет с inline-конвертацией общий бюджет одновременных запусков Office."""
        admission = self._admission_for(settings)

        def convert(data: bytes, mime: str, effective: AttachmentSettings) -> AttachmentBlock:
            with admission.acquire_lease(0, office=True):
                return convert_office(data, mime, effective)

        return extracted_document_prompt(attachments, settings, convert_office_fn=convert)


def attachment_rejection(
    error: BaseException | None, status: int, code: str, message: str,
    reject_code: Callable[[int, str, str | int], str | int],
) -> tuple[int, str, str, str | int]:
    """Сохраняет тип ошибки вложения при общем отказе POST по ValueError."""
    if isinstance(error, AttachmentError) and (status, code) in ((400, "invalid_request"), (error.http_status, error.code)):
        return error.http_status, error.code, error.message, error.code
    return status, code, message, reject_code(status, code, code if code == "model_not_found" else status)


class PreSendTransientError(ConnectionError):
    """Сетевой отказ до ответа клиенту. Адаптер закрывает соединение в finally.
    Upstream мог получить запрос, поэтому произвольный CLI-ход переигрывать нельзя.
    """

    def __init__(
        self, message: str, *,
        status_code: int | None = None,
        response_headers: tuple[tuple[str, str], ...] = (),
        response_body: bytes | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_headers = response_headers
        self.response_body = response_body


# Секреты хаба в окружении потомков (ADR 0015, BLOCKER-SAFETY B1): `BRIDGE_KEY`, любое имя на
# `_BRIDGE_KEY`, `CODEX_LB_API_KEY` и любое вида `BRIDGE_*KEY`; регистр не важен.
_BRIDGE_SECRET_NAME = re.compile(r"(?:^|_)BRIDGE_[A-Z0-9_]*KEY|.*_BRIDGE_KEY$|CODEX_LB_API_KEY$", re.IGNORECASE)


def is_bridge_secret_name(name: str) -> bool:
    """Имя переменной — ключ моста или upstream (его нельзя отдавать потомку)."""
    if name.upper() == "FACTORY_API_KEY":
        return False
    return _BRIDGE_SECRET_NAME.search(name) is not None


def strip_bridge_secrets(env: dict) -> dict:
    """Удаляет из `env` (на месте) ключи мостов и upstream; возвращает тот же словарь."""
    for name in [n for n in env if is_bridge_secret_name(n)]:
        del env[name]
    return env


class Qualification(NamedTuple):
    """Типизированный результат допуска без изменения пары ok/reason."""

    ok: bool
    reason: str


@dataclass(frozen=True)
class Capabilities:
    """Возможности адаптера, проверяемые при регистрации."""

    sessions: str = SESSIONS_NONE
    streaming: str = STREAMING_EMULATED
    autonomy: bool = False
    usage: str = "estimated"


from core.backend_routing_models import (  # noqa: E402
    ImageAttachment as ImageAttachment, ToolCall as ToolCall, ToolFunction as ToolFunction,
    Transcript as Transcript, TranscriptItem as TranscriptItem, TurnEvent as TurnEvent,
    TurnResult as TurnResult, Usage as Usage,
)


@dataclass(frozen=True)
class TurnContext:
    """Контекст нового seam; opaque handler нужен лишь legacy-конвертеру Droid."""

    model: str
    effort: str
    prompt: str
    backend: str = ""
    route: str = "nokey"
    key_hash: str = ""
    rpc: Transcript = field(default_factory=Transcript)
    instr: tuple[int, str, int] = (0, "-", 0)
    model_len: int = 0
    effort_source: str = "request"
    autonomy: str = "high"
    autonomy_source: str = "default"
    images: tuple[ImageAttachment, ...] = ()
    cwd: str = ""
    emulate_tools: bool = False
    tool_schemas: dict[str, Any] | None = None
    tag: str = ""
    stream: bool = False
    handler: object | None = None
    keepalive: PollCallback | None = None
    client_gone: PollCallback | None = None
    rid: str = ""
    turn_id: str = ""
    idle_timeout_s: float = 300.0
    safety_cap_s: float = 3600.0
    on_activity: Callable[[str], None] | None = None
    register_pgid: Callable[[int], None] | None = None
    managed_turn: Any = None
    detach_on_disconnect: bool = False
    cancel_event: Any = None
    resident_identity: Any = None
    owner_hash: str = ""
    conversation_id: str = ""
    conversation_ephemeral: bool = True
    cache_key: str = ""
    # Санитизированный extra_body.env (ADR-0016). Скрыт из repr, поддержка опциональна.
    fwd_env: dict[str, str] | None = field(default=None, repr=False)
    target_model: str = ""
    attachment_set: AttachmentSet | None = field(default=None, repr=False)
    attachment_settings: AttachmentSettings | None = field(default=None, repr=False)


@dataclass(frozen=True)
class BackendModel:
    """Представление модели на границе адаптер/реестр/HTTP."""

    id: str
    backend: str
    context_window: int


# Ключи schema 3 для общей проверки загрузчика и fleet_check (RW-005).
BACKEND_KEYS = frozenset({
        "kind", "enabled", "required", "owned_by", "max_concurrent", "wrapper", "technical_ref",
        "proxy_port", "idle_timeout_s", "safety_cap_s", "base_url", "api_key_env", "api_key",
        "options", "api_key_ref", "headers_from_json", "per_request_headers", "default_body_extra",
        "failover_statuses", "failover_error_types", "failover_message_markers", "failover_pool",
        "failover_pool_label", "quota_failover_opt_in", "params", "trusted_tool_sanitizer", "quota_group",
        "supports_staged_documents", "bridge_only",
})
# Необязательные upstream-параметры видов с base_url.
UPSTREAM_PARAM_KEYS = frozenset({
        "api_key_ref", "headers_from_json", "per_request_headers", "default_body_extra",
        "failover_statuses", "failover_error_types", "failover_message_markers",
        "failover_pool", "failover_pool_label", "quota_failover_opt_in",
})
TECHNICAL_REF_KEYS = frozenset({"version", "binary_path", "binary_sha256", "native_binary_path", "native_binary_sha256"})
PROXY_PORT_MIN = 1
PROXY_PORT_MAX = 65535
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
PIN_REQUIRED_KINDS = frozenset({"muse"})  # AD-007: проверка образа при qualify().
PASSTHROUGH_KIND = "passthrough"  # ADR 0011: raw HTTP к base_url.
# Корпоративный GoPro (AD-001): удалённый HTTPS, credentials в RAM.
GIGACHAT_GOPRO_KIND = "gigachat_gopro"
GIGACHAT_GOPRO_OPENAI_KIND = "gigachat_gopro_openai"

def _str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def upstream_params_error(entry: Mapping[str, Any]) -> str:
    """Причина отказа необязательных upstream-параметров шва ('' — валидны или не заданы)."""
    ref = entry.get("api_key_ref")
    if ref is not None and (
        not isinstance(ref, str)
        or not ref.startswith("file:")
        or not ref[len("file:") :].strip()
    ):
        return "backend_api_key_ref_invalid"
    headers = entry.get("headers_from_json")
    if headers is not None and (
        not isinstance(headers, dict)
        or set(headers) - {"file", "json_path", "pick"}
        or not isinstance(headers.get("file"), str)
        or not headers["file"].strip()
        or not _str_list(headers.get("json_path"))
        or not _str_list(headers.get("pick"))
    ):
        return "backend_headers_from_json_invalid"
    per_request = entry.get("per_request_headers")
    if per_request is not None and (
        not isinstance(per_request, dict)
        or not all(
            isinstance(k, str) and k and isinstance(v, str)
            for k, v in per_request.items()
        )
    ):
        return "backend_per_request_headers_invalid"
    extra = entry.get("default_body_extra")
    if extra is not None and (
        not isinstance(extra, dict) or not all(isinstance(k, str) for k in extra)
    ):
        return "backend_default_body_extra_invalid"
    statuses = entry.get("failover_statuses")
    if statuses is not None and (
        not isinstance(statuses, list)
        or not statuses
        or any(
            isinstance(value, bool) or not isinstance(value, int)
            or value not in ALLOWED_FAILOVER_STATUSES
            for value in statuses
        )
    ):
        return "backend_failover_statuses_invalid"
    types = entry.get("failover_error_types")
    if types is not None and not _str_list(types):
        return "backend_failover_error_types_invalid"
    markers = entry.get("failover_message_markers")
    if markers is not None and not _str_list(markers):
        return "backend_failover_message_markers_invalid"
    for key in ("failover_pool", "failover_pool_label"):
        value = entry.get(key)
        if value is not None and (not isinstance(value, str) or not value):
            return f"backend_{key}_invalid"
    quota_opt_in = entry.get("quota_failover_opt_in")
    if quota_opt_in is not None and type(quota_opt_in) is not bool:
        return "backend_quota_failover_opt_in_invalid"
    if statuses is None and any(
        entry.get(key) is not None
        for key in ("failover_error_types", "failover_message_markers",
                    "failover_pool", "failover_pool_label", "quota_failover_opt_in")
    ):
        # Тот же инвариант, что в манифесте: детали failover без статусов мертвы.
        return "backend_failover_statuses_invalid"
    return ""


@dataclass(frozen=True)
class KindConstraints:
    """Ограничения адаптера из CONSTRAINTS при BRIDGE_PROVIDER_CONSTRAINTS_ENABLED.
    Манифест провайдера может только сузить ограничения.
    """

    max_concurrent_max: Optional[int] = None  # None = без потолка
    pin_required: bool = False
    base_url_allowed: bool = False  # для видов raw-HTTP шва
    api_key_env_allowed: bool = False
    # Удалённый https-origin сверх loopback (манифест дополнительно требует env-разрешения).
    remote_https_allowed: bool = False
    # ключ options -> допустимые значения; пустая схема = options запрещены
    options_schema: Mapping[str, tuple] = MappingProxyType({})


@dataclass(frozen=True)
class AllowEntry:
    """Запись allowlist базового URL бэкенда (loopback-only по умолчанию)."""

    scheme: str = "http"
    host: str = "127.0.0.1"
    port: int = 0
    path_prefix: str = "/v1"

    def matches(self, url: str) -> bool:
        """Совпадает ли `url` со схемой, хостом, портом и границей префикса пути."""
        return _origin_policy.host_matches_allowlist(
            url, ({"scheme": self.scheme, "host": self.host, "port": self.port, "path_prefix": self.path_prefix},),
        )


# Строка regex fullmatch из BRIDGE_DEFAULT_BASE_URL_POLICY.
DEFAULT_BASE_URL_POLICY = _origin_policy.DEFAULT_BASE_URL_POLICY


def kind_constraints(kinds: Mapping[str, Any], kind: str) -> KindConstraints:
    """Ограничения вида из класса адаптера (нет атрибута — ничего не ограничено)."""
    found = getattr(kinds.get(kind), "CONSTRAINTS", None)
    return found if isinstance(found, KindConstraints) else KindConstraints()


def _loopback_origin_valid(base_url: str) -> bool:
    """Loopback-origin и безопасность пути по единой политике (AD-002), независимо от env."""
    return _origin_policy.loopback_origin_valid(base_url)


def _base_url_allowed(
    backend_id: str,
    base_url: Any,
    allowlist: Optional[Mapping[str, Sequence[AllowEntry]]],
    *,
    kind: str = PASSTHROUGH_KIND,
    remote_https_allowed: bool = False,
) -> bool:
    """Единая политика origin (AD-002) плюс allowlist базовых URL конкретного бэкенда."""
    if not isinstance(base_url, str) or not _origin_policy.base_url_allowed(
        kind, base_url, remote_https_allowed=remote_https_allowed
    ):
        return False
    entries = (allowlist or {}).get(backend_id)
    return not entries or any(entry.matches(base_url) for entry in entries)


def backend_entry_error(
    backend_id: Any, entry: Any, kinds: Mapping[str, Any], *,
    constraints_enabled: bool = False,
    allowlist: Optional[Mapping[str, Sequence[AllowEntry]]] = None,
) -> str:
    """Возвращает безопасный slug ошибки schema 3 или пустую строку.
    При constraints_enabled действуют KindConstraints реестра и allowlist URL.
    """
    if not isinstance(backend_id, str) or not backend_id:
        return "backend_invalid"
    if not isinstance(entry, dict):
        return "backend_invalid"
    if set(entry) - BACKEND_KEYS:
        return "backend_key_unknown"
    if reason := validate_backend_params(entry.get("params")):
        return reason
    kind = entry.get("kind")
    if not isinstance(kind, str) or kind not in kinds:
        return "backend_kind_unknown"
    constraints = kind_constraints(kinds, kind) if constraints_enabled else None
    for key in ("api_key_env", "api_key"):
        if key in entry:
            if constraints is not None:
                if not constraints.api_key_env_allowed:
                    return "backend_key_unknown"
            elif kind != PASSTHROUGH_KIND:  # legacy: BRIDGE_PROVIDER_CONSTRAINTS_ENABLED
                return "backend_key_unknown"
            if not isinstance(entry[key], str):
                return f"backend_{key}_invalid"
    for flag, default in (
        ("enabled", True), ("required", False), ("trusted_tool_sanitizer", False),
        ("supports_staged_documents", False), ("bridge_only", False),
    ):
        if not isinstance(entry.get(flag, default), bool):
            return "backend_invalid"
    if "quota_group" in entry:
        group = entry["quota_group"]
        if not isinstance(group, str) or not group.strip():
            return "backend_quota_group_invalid"
    cap = entry.get("max_concurrent", 1)
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        return "backend_max_concurrent_invalid"
    if constraints is not None:
        ceiling = constraints.max_concurrent_max
        if ceiling is not None and cap > ceiling:
            return "backend_max_concurrent_invalid"
    if "options" in entry:
        options = entry["options"]
        if constraints is not None:
            schema = constraints.options_schema
            if not schema or not isinstance(options, dict) or set(options) - set(schema):
                return "backend_options_invalid"
            for opt_key, opt_value in options.items():
                if opt_value not in schema[opt_key]:
                    return f"backend_{opt_key}_invalid"
        else:
            # legacy: BRIDGE_PROVIDER_CONSTRAINTS_ENABLED
            if kind in ("stdio_resident", PASSTHROUGH_KIND):
                if not isinstance(options, dict):
                    return "backend_options_invalid"
                kc = kind_constraints(kinds, kind)
                schema = kc.options_schema if kc is not None else {}
                if not options:
                    pass
                elif not schema or set(options) - set(schema):
                    return "backend_options_invalid"
                else:
                    for opt_key, opt_value in options.items():
                        try:
                            valid = opt_value in schema[opt_key]
                        except TypeError:
                            valid = False
                        if not valid:
                            return f"backend_{opt_key}_invalid"
            elif (
                kind != "muse"
                or not isinstance(options, dict)
                or set(options) - {"streaming_mode"}
            ):
                return "backend_options_invalid"
            elif options.get("streaming_mode", "exec") not in ("exec", "serve"):
                return "backend_streaming_mode_invalid"
    base_url_kind = (
        constraints.base_url_allowed if constraints is not None else kind in _origin_policy.PASSTHROUGH_FAMILY_KINDS
    )
    if base_url_kind:
        base_url = entry.get("base_url")
        if base_url is None:
            return "backend_base_url_missing"
        if constraints is not None:
            if not _base_url_allowed(
                backend_id, base_url, allowlist, kind=kind, remote_https_allowed=constraints.remote_https_allowed,
            ):
                return "backend_base_url_invalid"
        elif not isinstance(base_url, str) or not _origin_policy.base_url_allowed(
            kind, base_url, remote_https_allowed=kind in (GIGACHAT_GOPRO_KIND, GIGACHAT_GOPRO_OPENAI_KIND)
        ):
            # legacy: BRIDGE_PROVIDER_CONSTRAINTS_ENABLED — та же единая политика origin.
            return "backend_base_url_invalid"
        reason = upstream_params_error(entry)
        if reason:
            return reason
    elif "base_url" in entry:
        return "backend_base_url_unexpected"
    elif UPSTREAM_PARAM_KEYS & set(entry):
        return "backend_key_unknown"
    owned_by = entry.get("owned_by", backend_id)
    if not isinstance(owned_by, str) or not owned_by:
        return "backend_invalid"
    if "wrapper" in entry and (
        not isinstance(entry["wrapper"], str) or not entry["wrapper"].strip()
    ):
        return "backend_wrapper_invalid"
    if "proxy_port" in entry:
        port = entry["proxy_port"]
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not PROXY_PORT_MIN <= port <= PROXY_PORT_MAX
        ):
            return "backend_proxy_port_invalid"
    for timeout_key in ("idle_timeout_s", "safety_cap_s"):
        if timeout_key in entry and entry[timeout_key] is not None:
            timeout_val = entry[timeout_key]
            if (
                isinstance(timeout_val, bool)
                or not isinstance(timeout_val, (int, float))
                or timeout_val <= 0
            ):
                return f"backend_{timeout_key}_invalid"
    pin_required = (
        constraints.pin_required if constraints is not None else kind in PIN_REQUIRED_KINDS
    )
    if "technical_ref" not in entry:
        return "backend_technical_ref_missing" if pin_required else ""
    ref = entry.get("technical_ref")
    if not isinstance(ref, dict) or set(ref) - TECHNICAL_REF_KEYS:
        return "backend_technical_ref_invalid"
    if "version" in ref and not isinstance(ref["version"], str):
        return "backend_technical_ref_invalid"
    path = ref.get("binary_path")
    digest = ref.get("binary_sha256")
    if (
        not isinstance(path, str)
        or not path.strip()
        or not isinstance(digest, str)
        or not _SHA256_HEX.fullmatch(digest)
    ):
        return "backend_technical_ref_incomplete"
    return ""


FLEET_TOP_KEYS = frozenset({
    "schema_version", "catalogue", "default_model", "policy_ref", "technical_ref",
    "image_limits", "admission", "backends", "models", "aliases",
})
FLEET_MODEL_KEYS = _routing_models.FLEET_MODEL_KEYS
# Шкала каталога: `off` (отключённый reasoning) плюс ранжированные уровни политики effort.
EFFORT_LEVELS = ("off", *_RANKED_EFFORT_LEVELS)
IMAGE_STATUSES = ("unsupported", "unverified", "probe", "confirmed")

IMPLICIT_DROID_BACKEND = {
    "kind": "droid", "enabled": True, "required": True,
    "owned_by": "factory-droid", "max_concurrent": 4,
}


def _validate_proof(model_id: str, images: dict, method: str, efforts: list) -> None:
    return _routing_models.validate_proof(model_id, images, method, efforts)


def _normalize_model(
    item: dict, mid: str, schema: int, backends: Mapping[str, Any], image_probe: bool,
) -> Optional[dict]:
    """Проверка и нормализация одной записи модели; None — бэкенд выключен (модель пропущена)."""
    return cast(Optional[dict], _routing_models.normalize_model(item, mid, schema, backends, image_probe))


def build_catalog(
    data: Any, kinds: Mapping[str, Any], *,
    env_model: str = "",
    image_probe: bool = False,
    mode: Literal["strict", "isolate"] = "strict",
    constraints_enabled: bool = False,
    allowlist: Optional[Mapping[str, Sequence[AllowEntry]]] = None,
) -> dict:
    """Проверяет и нормализует schema 2/3 без I/O.
    strict отклоняет весь каталог. isolate записывает в rejected дефекты отдельных
    моделей и необязательных бэкендов. Глобальные дефекты фатальны в обоих режимах.
    """
    isolate = mode == "isolate"
    if not isinstance(data, dict):
        raise FleetViolation("fleet_unreadable")
    schema = data.get("schema_version")
    if isinstance(schema, bool) or schema not in (2, 3):
        raise FleetViolation("schema_version_invalid")
    rejected: dict[str, str] = {}
    rejected_backends: dict[str, str] = {}
    if schema == 2:
        if "backends" in data:
            raise FleetViolation("backends_in_schema_2")
        backends = {"droid": dict(IMPLICIT_DROID_BACKEND)}
    else:
        if set(data) - FLEET_TOP_KEYS:
            raise FleetViolation("fleet_key_unknown")
        raw = data.get("backends")
        if not isinstance(raw, dict) or not raw:
            raise FleetViolation("backends_invalid")
        backends = {}
        for bid, entry in raw.items():
            reason = backend_entry_error(
                bid, entry, kinds, constraints_enabled=constraints_enabled, allowlist=allowlist,
            )
            if reason:
                required = isinstance(entry, dict) and entry.get("required") is True
                if not isolate or required or not isinstance(bid, str):
                    raise FleetViolation(reason, str(bid))
                rejected_backends[bid] = reason
                continue
            normalized = dict(entry)
            normalized.update(
                enabled=entry.get("enabled", True),
                required=entry.get("required", False),
                owned_by=entry.get("owned_by") or bid,
                max_concurrent=entry.get("max_concurrent", 1),
            )
            backends[bid] = normalized
        if not any(b["enabled"] for b in backends.values()):
            raise FleetViolation("backends_none_enabled")
    limits = data.get("image_limits")
    if not isinstance(limits, dict):
        raise FleetViolation("limits_invalid")
    for key in (
        "max_images", "max_image_bytes", "max_total_image_bytes", "max_body_bytes",
    ):
        if (
            not isinstance(limits.get(key), int)
            or isinstance(limits.get(key), bool)
            or limits[key] <= 0
        ):
            raise FleetViolation("limits_invalid")
    if (
        not isinstance(limits.get("types"), list)
        or not limits["types"]
        or not all(isinstance(t, str) for t in limits["types"])
    ):
        raise FleetViolation("limits_invalid")
    admission = data.get("admission")
    if not isinstance(admission, dict):
        raise FleetViolation("admission_invalid")
    for key in ("max_http_connections", "max_inflight_body_bytes"):
        if (
            not isinstance(admission.get(key), int)
            or isinstance(admission.get(key), bool)
            or admission[key] <= 0
        ):
            raise FleetViolation("admission_invalid")
    raw_models = data.get("models")
    if not isinstance(raw_models, list) or not raw_models:
        raise FleetViolation("models_invalid")
    models = {}
    order = []
    seen: set = set()
    for index, item in enumerate(raw_models):
        mid = item.get("id") if isinstance(item, dict) else None
        try:
            if not isinstance(item, dict):
                raise FleetViolation("model_invalid")
            if not isinstance(mid, str) or not mid:
                raise FleetViolation("model_invalid")
            if mid in seen:
                raise FleetViolation("duplicate_id", mid)
            seen.add(mid)
            owner = item.get("backend") if schema == 3 else None
            if isinstance(owner, str) and owner in rejected_backends:
                rejected[mid] = rejected_backends[owner]
                continue
            normalized_model = _normalize_model(item, mid, schema, backends, image_probe)
        except FleetViolation as violation:
            if not isolate:
                raise
            key = mid if isinstance(mid, str) and mid else f"#{index}"
            rejected[key] = violation.reason
            continue
        if normalized_model is None:
            continue
        models[mid] = normalized_model
        order.append(mid)
    default_model = data.get("default_model")
    if not isinstance(default_model, str) or default_model not in models:
        raise FleetViolation("default_model_invalid")
    if env_model and env_model not in models:
        raise FleetViolation("env_model_invalid", env_model)
    ref = (
        data.get("technical_ref") if isinstance(data.get("technical_ref"), dict) else {}
    )
    return {
        "schema_version": schema,
        "catalogue": str(data.get("catalogue") or ""),
        "default_model": default_model,
        "backends": backends,
        "backend_order": list(backends),
        "order": order,
        "models": models,
        "aliases": _routing_models.validate_aliases(data.get("aliases", {}), seen) if schema == 3 else data.get("aliases", {}),
        "image_limits": {**limits, "max_types": [t.lower() for t in limits["types"]]},
        "admission": {
            key: int(admission[key])
            for key in ("max_http_connections", "max_inflight_body_bytes")
        },
        "technical_ref": {
            key: str(ref.get(key) or "")
            for key in ("droid_version", "droid_binary_sha256", "droid_binary_path")
        },
        "rejected": rejected,
    }


class BackendError(Exception):
    """Базовая ошибка бэкенда; `reason` — короткий slug для журнала (без prompt-текста)."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class BackendUnavailable(BackendError):
    """Бэкенд недоступен или не допущен (-> 503 launcher_unavailable)."""


class BackendProtocolError(BackendError):
    """Бэкенд нарушил протокол / вернул пустой ответ (-> 502 proxy_error)."""


class BackendTimeout(BackendError):
    """Ход превысил дедлайн (-> 504, процесс убит)."""


class BackendNotSupported(BackendError):
    """Операция не поддерживается бэкендом (например, spawn_session при sessions=none)."""


class BackendAdapter(AdapterHooksMixin, ABC):
    uses_resident_identity: bool = False

    def resident_identity_config(self) -> tuple[bytes, str, bool] | None:
        return None

    """Интерфейс адаптера; текущий каталог моделей читается через catalog_source лениво."""

    kind: str = ""
    adapter_api: int = ADAPTER_API
    capabilities: Capabilities = Capabilities()
    # Жёсткие транспортные ограничения вида (замена вендорских литералов каталога).
    CONSTRAINTS: KindConstraints = KindConstraints()

    def __init__(
        self, backend_id: str, config: Mapping[str, Any],
        catalog_source: Callable[[], Mapping[str, Any]], host: Any = None,
    ):
        self.id = backend_id
        self.config = dict(config)
        self._catalog_source = catalog_source
        self.host = host

    @property
    def owned_by(self) -> str:
        return str(self.config.get("owned_by") or self.id)

    @property
    def required(self) -> bool:
        return bool(self.config.get("required", False))

    @property
    def max_concurrent(self) -> int:
        return int(self.config.get("max_concurrent") or 1)

    def _catalog_models(self) -> list[BackendModel]:
        """Модели каталога, привязанные к этому бэкенду, в порядке fleet.json."""
        catalog = cast(_routing_models.ModelCatalog, self._catalog_source())
        return _routing_models.catalog_models(catalog, self.id, BackendModel)

    def validate_client_token(self, token: str) -> bool:
        """Проверяет, авторизует ли клиентский токен напрямую на этом бэкенде."""
        return False

    def preflight(self) -> Qualification:
        """Дешёвая проверка перед ходом: (ok, reason). По умолчанию — is_healthy()."""
        return Qualification(True, "") if self.is_healthy() else Qualification(False, "backend_unhealthy")

    @abstractmethod
    def get_models(self) -> list[BackendModel]:
        """Модели бэкенда (записи каталога); чистая функция конфигурации, без spawn."""

    @abstractmethod
    def qualify(self) -> Qualification:
        """Допуск бинарника: (ok, причина-slug). Результат может кэшироваться."""

    @abstractmethod
    def is_healthy(self) -> bool:
        """Дёшево и без spawn: бэкенд способен принять ход."""

    @abstractmethod
    def spawn_session(self, ctx: TurnContext) -> object:
        """Открыть резидентную сессию (sessions=none -> BackendNotSupported)."""

    @abstractmethod
    def execute_turn(self, ctx: TurnContext, sse_writer: Optional[StreamSink]) -> TurnResult:
        """Выполнить ход и вернуть TurnResult; tool_call разбирает фасад core.tool_emulation."""

    @abstractmethod
    def close_session(self, sid: str) -> None:
        """Закрыть сессию по идентификатору (идемпотентно)."""

    @abstractmethod
    def shutdown(self) -> None:
        """Остановить дочерние процессы адаптера (вызывается при остановке хаба)."""


class AdapterRegistry:
    """Реестр адаптеров хаба: маппинг `backend id -> адаптер` и `model id -> адаптер`."""

    def __init__(self) -> None:
        self._adapters: dict[str, BackendAdapter] = {}
        self._catalog_source: Callable[[], Mapping[str, Any]] | None = None
        self._lock = threading.Lock()
        self._spi_v2_breaker: Any = None

    def notify_sq_outcome(self, pair: PairKey, outcome: Outcome) -> None:
        from core.sq_composition import get_runtime
        runtime = get_runtime()
        if runtime.is_enabled():
            runtime.record_outcome(pair, outcome)

    @property
    def spi_v2_breaker(self) -> Any:
        with self._lock:
            if self._spi_v2_breaker is None:
                from core.spi_v2_gateway import SpiV2Breaker
                self._spi_v2_breaker = SpiV2Breaker()
            return self._spi_v2_breaker

    def register(self, adapter: BackendAdapter) -> None:
        caps = adapter.capabilities
        if (
            adapter.adapter_api not in ADAPTER_APIS
            or not isinstance(caps, Capabilities)
            or caps.sessions not in (SESSIONS_NONE, SESSIONS_RESIDENT)
            or caps.streaming not in (STREAMING_NATIVE, STREAMING_EMULATED)
            or not isinstance(caps.autonomy, bool)
            or caps.usage not in ("exact", "estimated")
        ):
            raise ValueError("adapter_contract_capabilities")
        try:
            hints = get_type_hints(adapter.execute_turn)
            qualify_hints = get_type_hints(adapter.qualify)
            inspect.signature(adapter.execute_turn).bind(object(), None)
        except (TypeError, ValueError, NameError) as exc:
            raise ValueError("adapter_contract_signature") from exc
        if (
            hints.get("ctx") is not TurnContext
            or hints.get("return") is not TurnResult
            or qualify_hints.get("return") is not Qualification
        ):
            raise ValueError("adapter_contract_types")
        with self._lock:
            if adapter.id in self._adapters:
                raise ValueError(f"duplicate_backend_id:{adapter.id}")
            self._adapters[adapter.id] = adapter

    @classmethod
    def from_fleet(
        cls, catalog: Mapping[str, Any], kinds: Mapping[str, Any],
        catalog_source: Callable[[], Mapping[str, Any]], host: Any = None,
    ) -> "AdapterRegistry":
        """Создаёт включённые адаптеры в порядке fleet из переданного реестра классов.
        Неизвестный вид вызывает ValueError.
        """
        registry = cls()
        registry._catalog_source = catalog_source
        backends = catalog.get("backends") or {}
        for backend_id in catalog.get("backend_order") or list(backends):
            config = backends[backend_id]
            if not config.get("enabled", True):
                continue
            kind = str(config.get("kind") or "")
            factory = kinds.get(kind)
            if factory is None:
                raise ValueError(f"unknown_backend_kind:{kind}")
            registry.register(factory(backend_id, config, catalog_source, host))
        return registry

    def unregister(self, backend_id: str) -> None:
        """Удаляет адаптер из реестра (откат частичной регистрации при старте)."""
        with self._lock:
            self._adapters.pop(backend_id, None)

    def get(self, backend_id: str) -> "BackendAdapter | None":
        return self._adapters.get(backend_id)

    def adapters(self) -> list[BackendAdapter]:
        return list(self._adapters.values())

    def adapter_for_model(self, model_id: str) -> "BackendAdapter | None":
        """Адаптер, обслуживающий модель (по текущему каталогу); None — модели нет."""
        return _routing_models.registry_adapter(self._adapters, self._catalog_source, model_id)

    def models(self) -> list[tuple[BackendAdapter, BackendModel]]:
        """Объединение моделей всех активных адаптеров: [(адаптер, модель)] в порядке реестра."""
        return [(a, m) for a in self._adapters.values() for m in a.get_models()]

    def active_total(self) -> int:
        return sum(a.active_count() for a in self._adapters.values())

    def max_concurrent_total(self) -> int:
        return sum(a.max_concurrent for a in self._adapters.values())

    def shutdown(self, exclude: tuple = ()) -> None:
        """Остановить адаптеры параллельно (кроме `exclude` по id); сбой одного не мешает остальным."""
        _ = map_parallel(lambda a: a.shutdown(), [a for a in self._adapters.values() if a.id not in exclude], quiet=True)
