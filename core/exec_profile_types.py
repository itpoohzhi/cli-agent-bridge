"""Неизменяемые контракты серверных профилей исполнения."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Literal

from core.zc_tools_request_policy import ToolsFacts

ALLOWED_EXEC_PROFILES: Final[frozenset[str]] = frozenset({"ro", "coder", "direct-full"})
type ExecMode = Literal["legacy", "client", "server", "toolless"]
type ExecutionOwner = Literal["SERVER_LOOP", "EXISTING_NATIVE", "LEGACY"]
EXEC_MODES: Final[frozenset[ExecMode]] = frozenset(
    {"legacy", "client", "server", "toolless"}
)
EXECUTION_OWNERS: Final[frozenset[ExecutionOwner]] = frozenset(
    {"SERVER_LOOP", "EXISTING_NATIVE", "LEGACY"}
)
# Закрытый перечень причин отказа: без путей, корней, inode и текстов исключений.
type CwdReasonDetail = Literal[
    "not_in_granted_roots",
    "root_chain_unsafe",
    "cwd_chain_unsafe",
    "identity_changed",
    "neutral_chain_unsafe",
    "cwd_missing",
    "not_a_directory_or_symlink",
    "io_denied",
]
ERR_INVALID_EXEC_PROFILE: Final = "invalid_exec_profile"
ERR_EXEC_PROFILE_FORBIDDEN: Final = "exec_profile_forbidden"
ERR_EXEC_UNSUPPORTED: Final = "exec_profile_unsupported_by_backend"
ERR_EXEC_TOOLS_CONFLICT: Final = "exec_tools_conflict"
ERR_EXEC_CWD_REQUIRED: Final = "exec_cwd_required"
ERR_INVALID_EXEC_CWD: Final = "invalid_exec_cwd"
ERR_CWD_OUTSIDE_ROOTS: Final = "cwd_outside_roots"
ERR_SENSITIVE_CWD: Final = "sensitive_cwd"
ERR_EXEC_BUSY: Final = "exec_busy"
ERR_EXEC_LEASE_REVOKED: Final = "exec_lease_revoked"


@dataclass(frozen=True, slots=True)
class ExecRequest:
    requested_profile: str | None
    header_raw_values: tuple[str, ...] = ()
    header_invalid: bool = False
    review_profile_zc: bool = False
    requested_cwd: str | None = None
    autonomy: str | None = None
    subagent_id: str | None = None
    subagent_readonly: bool = False
    has_client_tools: bool = False
    has_reserved_fields: bool = False
    zc_facts: ToolsFacts | None = None


@dataclass(frozen=True, slots=True)
class ExecGrant:
    grant_id: str
    allowed_profiles: frozenset[str]
    allowed_cwd_roots: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ExecConfigSnapshot:
    enabled: bool
    valid: bool
    generation: int
    content_sha256: str = field(repr=False)
    grants: Mapping[str, ExecGrant] = field(repr=False)
    sensitive_roots: tuple[str, ...]
    default_cwd: str | None = None
    error: str | None = None
    max_active_leases: int = 40
    max_cwd_waiters: int = 40
    cwd_wait_timeout_s: float = 30.0
    safety_cap_s: float = 3600.0
    cli_server_loop_enabled: bool = False
    cli_server_loop_transports: tuple[str, ...] = ()
    cli_coder_max_slots: int = 20
    cli_rss_watermark_bytes: int = 512 * 1024 * 1024

    def __post_init__(self) -> None:
        """Копия исключает изменение снимка через исходный mapping."""
        object.__setattr__(self, "grants", MappingProxyType(dict(self.grants)))


@dataclass(frozen=True, slots=True)
class CwdFacts:
    provided: bool
    valid: bool
    canonical_cwd: str | None = None
    inside_allowed_roots: bool = False
    is_sensitive: bool = False
    error_code: str | None = None
    dev_ino: tuple[int, int] | None = None
    dir_fd: int | None = field(default=None, repr=False)
    reason_detail: CwdReasonDetail | None = None


@dataclass(frozen=True, slots=True)
class BackendExecCapabilities:
    adapter_kind: str
    protocol: str
    supported_profiles: frozenset[str]
    supports_server_native: bool
    supports_client_tools: bool
    translator_id: str | None = None
    capability_fingerprint: str = ""


@dataclass(frozen=True, slots=True)
class ExecPolicyInput:
    request: ExecRequest
    feature_enabled: bool
    snapshot_valid: bool
    config_generation: int
    principal_id: str | None
    grant: ExecGrant | None
    capabilities: BackendExecCapabilities | None
    cwd_facts: CwdFacts | None


@dataclass(frozen=True, slots=True)
class ExecPlan:
    requested_profile: str | None
    effective_profile: str
    execution_mode: ExecMode
    canonical_cwd: str | None
    capabilities: BackendExecCapabilities | None
    authorization_scope: str
    grant_id: str | None
    config_generation: int
    allow_warm_reuse: bool = False
    requires_cwd_lock: bool = False
    strip_keys: tuple[str, ...] = ()
    strip_extra_body_keys: tuple[str, ...] = ()
    execution_owner: ExecutionOwner = "LEGACY"
    exec_protocol: str | None = None


@dataclass(frozen=True, slots=True)
class ExecReject:
    http_status: int
    code: str
    reason: str
    headers: tuple[tuple[str, str], ...] = ()
    detail: CwdReasonDetail | None = None


@dataclass(frozen=True, slots=True)
class ExecDecision:
    plan: ExecPlan | None
    reject: ExecReject | None

    @property
    def allowed(self) -> bool:
        return self.plan is not None and self.reject is None


def parse_exec_profile_header(raw_values: Sequence[str]) -> tuple[str | None, bool]:
    """Принимает только одно точное значение без нормализации."""
    if not raw_values:
        return None, False
    if len(raw_values) != 1 or raw_values[0] not in ALLOWED_EXEC_PROFILES:
        return None, True
    return raw_values[0], False
