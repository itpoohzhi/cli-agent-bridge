from __future__ import annotations

# pyright: reportPrivateUsage=false

import dataclasses
import hashlib
import hmac
import uuid
from collections.abc import Callable, Mapping
from dataclasses import InitVar, dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Final, Protocol, cast, override

from core.backend_routing_models import ImageAttachment, Transcript
from core.exec_profile_types import ExecPlan
from core.resident_canonical import (
    DEFAULT_SAFE_FWD_ENV_KEYS as DEFAULT_SAFE_FWD_ENV_KEYS,
    _canon_key as _canon_key,
    _canonical as _canonical,
    _fail_if as _fail_if,
    assert_emulate_tools_bool as assert_emulate_tools_bool,
    compute_tool_contract_fingerprint as compute_tool_contract_fingerprint,
    deep_freeze as deep_freeze,
    normalize_child_env as normalize_child_env,
    strip_bridge_secrets as strip_bridge_secrets,
    thaw_frozen_value as thaw_frozen_value,
    validate_canonical_depth as validate_canonical_depth,
)
from core.resident_identity import IdentityInputs, ResidentIdentity, ResidentRequestError, resolve_resident_identity, validate_hmac_secret
from core.subbridge_zero_canon import normalize_review_profile
from core.stdio_resident.config import suppress_builtin_tools_enabled
from core.stdio_resident.types import SLOT_PROFILE_TOOLS_SUPPRESSED, SlotAffinityKey, resolve_slot_profile
from core.zero_canon_fs import read_gigarc_bool, resolve_hub_dynamic_config

WARM_DELTA_INTEGRITY_FLAG: Final[str] = "BRIDGE_CODEX_WARM_DELTA_INTEGRITY_ENABLED"


@dataclass(frozen=True, slots=True)
class ResidentExecutionTrust:
    """Внутренний доверенный контекст, не принимаемый из тела запроса."""

    identity: ResidentIdentity | None = None
    exec_plan: ExecPlan | None = None
    exec_lease: object | None = field(default=None, repr=False)
    exec_service: object | None = field(default=None, repr=False)


class ResidentIdentityTrust(Protocol):
    @property
    def trusted_identity(self) -> ResidentIdentity | ResidentExecutionTrust | None: ...
    @property
    def trusted_owner_hash(self) -> object: ...
    @property
    def require_auth(self) -> bool: ...
    @property
    def protocol(self) -> str: ...


def unwrap_resident_trust(
    trusted: ResidentIdentity | ResidentExecutionTrust | None,
) -> tuple[ResidentIdentity | None, ExecPlan | None, object | None, object | None]:
    """Разворачивает только типизированные серверные объекты."""
    if isinstance(trusted, ResidentExecutionTrust):
        return trusted.identity, trusted.exec_plan, trusted.exec_lease, trusted.exec_service
    return trusted if isinstance(trusted, ResidentIdentity) else None, None, None, None


def scope_identity_for_exec(identity: ResidentIdentity, exec_plan: ExecPlan | None) -> ResidentIdentity:
    """Разделяет историю по полномочиям и отключает тёплое переиспользование."""
    if exec_plan is None or exec_plan.execution_mode != "server":
        return identity
    return dataclasses.replace(
        identity,
        scoped_session_id=f"{identity.scoped_session_id}|exec:{exec_plan.authorization_scope}",
        ephemeral=identity.ephemeral or not exec_plan.allow_warm_reuse,
    )


def resolve_exec_cwd(exec_plan: ExecPlan | None, fallback: Callable[[], str]) -> str:
    """Проверенный серверный cwd имеет приоритет над данными клиента."""
    if exec_plan is not None and exec_plan.execution_mode == "server":
        if not exec_plan.canonical_cwd:
            raise ResidentRequestError(400, "invalid_exec_cwd")
        return exec_plan.canonical_cwd
    return fallback()


def _identity_text(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    _fail_if(value is not None and not isinstance(value, str), ResidentRequestError(400, "invalid_request"))
    return cast(str, value) if value is not None else ""


def resolve_chat_identity(data: Mapping[str, object], secret: bytes, trust: ResidentIdentityTrust) -> ResidentIdentity:
    """Разрешает прежнюю идентичность и добавляет доверенный execution scope."""
    identity, exec_plan, _, _ = unwrap_resident_trust(trust.trusted_identity)
    if identity is None:
        headers = data.get("_headers")
        identity = resolve_resident_identity(
            IdentityInputs(
                request=data,
                headers=cast(Mapping[str, str], headers) if isinstance(headers, Mapping) else None,
                extra=data,
                secret=secret,
                trusted_principal_hash=trust.trusted_owner_hash,
                scope=data.get("scope", ""),
                subagent_id=data.get("subagent_id", ""),
                review_profile=normalize_review_profile(_identity_text(data, "review_profile")),
                protocol=trust.protocol,
                require_auth=bool(trust.require_auth),
                force_ephemeral=bool(data.get("force_ephemeral", False)),
                turn_id=_identity_text(data, "turn_id"),
            )
        )
    return scope_identity_for_exec(identity, exec_plan)


def is_warm_delta_integrity_enabled(
    environ: Mapping[str, str] | None = None, config_path: Path | None = None
) -> bool:
    """Kill-switch целостности warm delta (`dynamic_config.json > env > False`)."""
    path = config_path if config_path is not None else resolve_hub_dynamic_config(environ)
    return read_gigarc_bool(WARM_DELTA_INTEGRITY_FLAG, path, environ=environ, default=False)


def _system_digest(rpc: Transcript | None, supplied: str) -> str:
    res = supplied
    if not res:
        items = rpc.items if rpc else ()
        texts = [item.text for item in items if not bool({item.role} - {"system"})]
        lead = getattr(rpc, "system", None)
        if lead and is_warm_delta_integrity_enabled():
            texts = [lead, *texts]
        res = hashlib.sha256("\n\n".join(texts).encode("utf-8")).hexdigest()
    return res


def _translate_depth_error(exc: ValueError) -> None:
    _fail_if(exc.args[:1] == ("nesting_too_deep",), ResidentRequestError(400, "invalid_request"))
    raise exc


@dataclass(frozen=True, slots=True, kw_only=True)
class ResidentTurnEnvelope:
    identity: ResidentIdentity
    backend_id: str
    model: str
    effort: str
    cwd_norm: str
    secret: InitVar[bytes]
    review_profile: str = "standard"
    rpc: Transcript | None = field(default_factory=Transcript)
    full_prompt: str = ""
    emulate_tools: bool = False
    tool_choice: object = None
    tool_schemas: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))
    images: tuple[ImageAttachment, ...] = ()
    fwd_env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), repr=False)
    system_digest: str = ""
    tool_contract_fingerprint: str = ""
    env_digest: str = ""
    slot_profile: str = ""
    exec_plan: ExecPlan | None = field(default=None, repr=False)

    def __post_init__(self, secret: bytes) -> None:
        text_values = (
            self.backend_id,
            self.model,
            self.effort,
            self.cwd_norm,
            self.review_profile,
            self.full_prompt,
            self.system_digest,
        )
        _fail_if(not all(isinstance(cast(object, value), str) for value in text_values), TypeError("resident envelope text fields must be str"))
        _ = validate_hmac_secret(secret)
        try:
            fingerprint = compute_tool_contract_fingerprint(
                self.emulate_tools,
                self.tool_schemas,
                self.tool_choice,
            )
            schemas = cast(Mapping[str, object], deep_freeze(self.tool_schemas))
            choice = deep_freeze(self.tool_choice)
            images = cast(tuple[ImageAttachment, ...], deep_freeze(self.images))
        except ValueError as exc:
            _translate_depth_error(exc)
            raise AssertionError("unreachable") from exc
        frozen_env = MappingProxyType(dict(self.fwd_env))
        env_payload = _canon_key(sorted(frozen_env.items())).encode("ascii")
        object.__setattr__(self, "tool_schemas", schemas)
        object.__setattr__(self, "tool_choice", choice)
        object.__setattr__(self, "images", images)
        object.__setattr__(self, "fwd_env", frozen_env)
        object.__setattr__(self, "system_digest", _system_digest(self.rpc, self.system_digest))
        object.__setattr__(self, "tool_contract_fingerprint", fingerprint)
        object.__setattr__(self, "env_digest", hmac.new(secret, env_payload, hashlib.sha256).hexdigest()[:32])
        self._resolve_slot_profile()

    def _resolve_slot_profile(self) -> None:
        if self.exec_plan is not None and self.exec_plan.execution_mode == "server":
            profile = f"exec:{self.exec_plan.effective_profile}:{self.exec_plan.authorization_scope}"
            object.__setattr__(self, "slot_profile", profile)
        elif not self.slot_profile:
            suppress = suppress_builtin_tools_enabled()
            if suppress is True:
                profile = SLOT_PROFILE_TOOLS_SUPPRESSED
            else:
                profile = resolve_slot_profile(self.emulate_tools, False)
            object.__setattr__(self, "slot_profile", profile)

    @override
    def __repr__(self) -> str:
        values = ", ".join(
            f"{item.name}={getattr(self, item.name)!r}"
            for item in dataclasses.fields(self)
            if item.repr
        )
        return f"ResidentTurnEnvelope({values})"

    def with_ephemeral_identity(self, reason: str = "admission_cap") -> ResidentTurnEnvelope:
        new_identity = dataclasses.replace(
            self.identity,
            ephemeral=True,
            cache_key="",
            scoped_session_id=uuid.uuid4().hex,
            degradation_reason=reason,
        )
        clone = object.__new__(type(self))
        for item in dataclasses.fields(self):
            value = new_identity if all((item.repr, not bool({item.name} - {"identity"}))) else getattr(self, item.name)
            object.__setattr__(clone, item.name, value)
        return cast(ResidentTurnEnvelope, clone)

    def affinity_key(self) -> SlotAffinityKey:
        return SlotAffinityKey(
            owner_hash=self.identity.principal_hash,
            chat_key=self.identity.scoped_session_id,
            backend_id=self.backend_id,
            model=self.model,
            effort=self.effort,
            cwd_norm=self.cwd_norm,
            review_profile=self.review_profile,
            env_digest=self.env_digest,
            slot_profile=self.slot_profile,
        )
