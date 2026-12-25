"""Vendor-agnostic capabilities of session drivers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Literal

TransportClass = Literal["stdio_resident", "local_sub_bridge", "http_passthrough"]
ZeroCanonAttestation = Literal["none", "codex_v2_proof", "clean_home_stdio"]
CleanHomeFlagMode = Literal["ignore", "reject_false", "require_true"]


@dataclass(frozen=True, slots=True)
class DriverCapabilities:
    vendor_id: str
    protocol: str
    transport_class: TransportClass
    supports_warm_zero_canon: bool = False
    supports_logical_context_reset: bool = False
    supports_keyed_single_turn: bool = False
    supports_clean_home_attest: bool = False
    supports_affinity_routing: bool = False
    max_slots: int = 0
    max_wait_queue: int = 0
    max_rss_mb: int = 512
    certified_binary_hash: str = ""
    zero_canon_attestation: ZeroCanonAttestation = "none"
    backend_ids: tuple[str, ...] = ()
    nonstream_zc_kinds: tuple[str, ...] = ()
    clean_home_flag_mode: CleanHomeFlagMode = "ignore"

    def __post_init__(self) -> None:
        if self.max_wait_queue <= 0 and self.max_slots > 0:
            object.__setattr__(self, "max_wait_queue", 2 * self.max_slots)


def _caps(
    vendor: str,
    protocol: str,
    transport: TransportClass,
    *,
    warm: bool,
    reset: bool,
    slots: int,
    affinity: bool = False,
    certified: str = "",
    zc: ZeroCanonAttestation = "none",
    backends: tuple[str, ...] = (),
) -> DriverCapabilities:
    return DriverCapabilities(
        vendor,
        protocol,
        transport,
        warm,
        reset,
        True,
        warm,
        affinity,
        slots,
        2 * slots,
        certified_binary_hash=certified,
        zero_canon_attestation=zc,
        backend_ids=backends,
    )


# SSOT: providers.d/codex.yaml:13, providers.d/claude-p.yaml:13,
# providers.d/muse.yaml:14, providers.d/opencode-resident.yaml:16,
# providers.d/qoder-acp.yaml:13.
DEFAULT_CAPABILITIES: Mapping[str, DriverCapabilities] = {
    "codex-app-server-v2": _caps(
        "codex",
        "codex-app-server-v2",
        "stdio_resident",
        warm=True,
        reset=True,
        slots=20,
        zc="codex_v2_proof",
        backends=("codex",),
    ),
    "claude-stream-json": _caps(
        "claude",
        "claude-stream-json",
        "stdio_resident",
        warm=True,
        reset=False,
        slots=20,
        zc="clean_home_stdio",
        backends=("claude-p",),
    ),
    "msp-v1": _caps(
        "muse",
        "msp-v1",
        "stdio_resident",
        warm=True,
        reset=True,
        slots=64,
        zc="clean_home_stdio",
        backends=("muse",),
    ),
    "opencode-acp": _caps(
        "opencode",
        "opencode-acp",
        "stdio_resident",
        warm=True,
        reset=True,
        slots=20,
        backends=("opencode-resident",),
    ),
    "qoder-acp": replace(
        _caps(
            "qoder",
            "qoder-acp",
            "stdio_resident",
            warm=True,
            reset=True,
            slots=20,
            zc="clean_home_stdio",
            backends=("qoder-acp",),
        ),
        clean_home_flag_mode="reject_false",
    ),
    "agy-stream-json": replace(
        _caps(
            "agy",
            "agy-stream-json",
            "stdio_resident",
            warm=True,
            reset=True,
            slots=16,
            zc="clean_home_stdio",
            backends=("agy",),
        ),
        nonstream_zc_kinds=("stdio_resident", "agy"),
        clean_home_flag_mode="require_true",
    ),
    "agy-bridge": _caps("agy", "agy-bridge", "local_sub_bridge", warm=True, reset=True, slots=16),
    "opencode-zen": _caps(
        "opencode", "opencode-zen", "local_sub_bridge", warm=False, reset=True, slots=16, affinity=True
    ),
    "http-passthrough": _caps(
        "http", "http-passthrough", "http_passthrough", warm=False, reset=True, slots=64, affinity=True
    ),
}


def _find_caps(table: Mapping[str, DriverCapabilities], key: str) -> DriverCapabilities | None:
    """Ищет capabilities по ключу таблицы, затем по vendor_id или protocol."""
    found = table.get(key)
    if found is not None:
        return found
    return next((item for item in table.values() if item.vendor_id == key or item.protocol == key), None)


def effective_capabilities(
    protocol_or_vendor: str,
    *,
    runtime_binary_hash: str = "",
    registry: Mapping[str, DriverCapabilities] | None = None,
) -> DriverCapabilities:
    """Возвращает capabilities и отключает logical reset при дрейфе бинаря."""
    table = DEFAULT_CAPABILITIES if registry is None else registry
    key = str(protocol_or_vendor or "")
    found = _find_caps(table, key)
    if found is None:
        return DriverCapabilities(key, key, "http_passthrough")
    if found.certified_binary_hash and runtime_binary_hash and runtime_binary_hash != found.certified_binary_hash:
        return replace(found, supports_logical_context_reset=False)
    return found


def clean_home_stdio_zc_backends(
    registry: Mapping[str, DriverCapabilities] | None = None,
) -> frozenset[str]:
    """Собирает backend_ids всех драйверов с clean-home stdio Zero-Canon аттестацией."""
    table = DEFAULT_CAPABILITIES if registry is None else registry
    return frozenset(
        backend_id
        for caps in table.values()
        if caps.zero_canon_attestation == "clean_home_stdio"
        for backend_id in caps.backend_ids
    )


def clean_home_stdio_zc_kinds(
    backend: str,
    registry: Mapping[str, DriverCapabilities] | None = None,
) -> frozenset[str]:
    """Возвращает разрешённые non-stream виды для clean-home бэкенда."""
    table = DEFAULT_CAPABILITIES if registry is None else registry
    for caps in table.values():
        if caps.zero_canon_attestation == "clean_home_stdio" and backend in caps.backend_ids:
            return frozenset({"stdio_resident", *caps.nonstream_zc_kinds})
    return frozenset()


def clean_home_stdio_flag_mode(
    backend: str,
    registry: Mapping[str, DriverCapabilities] | None = None,
) -> CleanHomeFlagMode:
    """Возвращает самый строгий режим флага среди clean-home драйверов бэкенда."""
    table = DEFAULT_CAPABILITIES if registry is None else registry
    modes = {
        caps.clean_home_flag_mode
        for caps in table.values()
        if caps.zero_canon_attestation == "clean_home_stdio" and backend in caps.backend_ids
    }
    if "require_true" in modes:
        return "require_true"
    if "reject_false" in modes:
        return "reject_false"
    return "ignore"
