# pyright: strict
"""Detect names of legacy dotenv flags missing from managed bridge environments."""

from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Final

from core.bridge_env_schema import (
    BridgeProfileName, FORBIDDEN_COMMON_KEYS, GENERATION_ONLY_KEYS, is_secret_key,
)

CRITICAL_HUB_NONSECRET_FLAGS: Final[frozenset[str]] = frozenset({
    "BRIDGE_MODEL_FALLBACK_ENABLED", "BRIDGE_NONSTREAM_FIRST_PROGRESS_TIMEOUT_S",
    "BRIDGE_STDIO_HANDSHAKE_TIMEOUT_S", "BRIDGE_OPENCODE_RESIDENT_ENABLED",
    "BRIDGE_STABLE_SESSION_AFFINITY_ENABLED",
})
CRITICAL_AGY_NONSECRET_FLAGS: Final[frozenset[str]] = frozenset()
_EXTRA_SECRET_SUBSTRS: Final[tuple[str, ...]] = (
    "KEY", "TOKEN", "SECRET", "PASSWORD", "PASS", "AUTH", "CRED", "COOKIE",
    "SALT", "PRIVATE", "CERT", "BEARER",
)
_DOTENV_KEY: Final[re.Pattern[str]] = re.compile(r"^\s*(?:export\s+)?(BRIDGE_[A-Za-z0-9_]+)=")
_ACK_KEY: Final[re.Pattern[str]] = re.compile(r"[A-Z][A-Z0-9_]+")


@dataclass(frozen=True)
class EnvParityReport:
    """Names only: legacy flags absent from the effective managed environment."""

    ok: bool
    profile: BridgeProfileName
    dropped_critical: tuple[str, ...]
    dropped_other: tuple[str, ...]


def extract_nonsecret_dotenv_keys(raw_text: str, *, profile: BridgeProfileName) -> tuple[str, ...]:
    """Extract unique safe hub key names without parsing or retaining values."""
    if profile == "agy":
        return ()
    keys: set[str] = set()
    for line in raw_text.splitlines():
        match = _DOTENV_KEY.match(line)
        if match is None:
            continue
        key = match.group(1)
        if (key in FORBIDDEN_COMMON_KEYS or key in GENERATION_ONLY_KEYS
                or is_secret_key(key) or any(part in key.upper() for part in _EXTRA_SECRET_SUBSTRS)):
            continue
        keys.add(key)
    return tuple(sorted(keys))


def check_common_env_dotenv_parity(
    *, profile: BridgeProfileName, dotenv_nonsecret_keys: Collection[str],
    effective_keys: Collection[str], acknowledged_dropped_keys: Collection[str] = (),
) -> EnvParityReport:
    """Block missing critical names unless their removal was explicitly acknowledged."""
    missing = sorted(set(dotenv_nonsecret_keys) - set(effective_keys) - set(acknowledged_dropped_keys))
    critical = CRITICAL_HUB_NONSECRET_FLAGS if profile == "hub" else CRITICAL_AGY_NONSECRET_FLAGS
    dropped_critical = tuple(key for key in missing if key in critical)
    dropped_other = tuple(key for key in missing if key not in critical)
    return EnvParityReport(not dropped_critical, profile, dropped_critical, dropped_other)


def parse_ack_dropped_keys(raw: str | None) -> frozenset[str]:
    """Accept only comma-separated uppercase environment key names."""
    return frozenset(key for item in (raw or "").split(",") if _ACK_KEY.fullmatch(key := item.strip()))


def check_managed_dotenv_file_parity(
    *, profile: BridgeProfileName, effective_keys: Collection[str], dotenv_path: Path,
    acknowledged_dropped_keys: Collection[str] = (),
) -> EnvParityReport:
    """Read a regular, non-symlink dotenv file and report names only."""
    if not dotenv_path.is_file() or dotenv_path.is_symlink():
        return EnvParityReport(True, profile, (), ())
    return check_common_env_dotenv_parity(
        profile=profile,
        dotenv_nonsecret_keys=extract_nonsecret_dotenv_keys(
            dotenv_path.read_text(encoding="utf-8", errors="replace"), profile=profile,
        ),
        effective_keys=effective_keys, acknowledged_dropped_keys=acknowledged_dropped_keys,
    )
