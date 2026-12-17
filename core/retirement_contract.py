# pyright: strict
"""Pure domain contract for Phase 1 bridge retirement; performs no I/O."""

from dataclasses import dataclass
from typing import Final, Literal

RETIRED_PROVIDER_IDS: Final[frozenset[str]] = frozenset({"claude-p-bridge-http"})
RETIRED_LAUNCHD_PLISTS: Final[frozenset[str]] = frozenset({
    "com.user.dsh-muse-bridge.plist", "com.user.dsh-claude-p-bridge.plist",
})
RETIRED_PORTS: Final[frozenset[int]] = frozenset({9881, 9886})
RETIRED_DEPRECATED_BRIDGES: Final[frozenset[str]] = frozenset({
    "bridges/muse-bridge", "bridges/claude-p-bridge",
})
PRESERVED_RESIDENT_PROVIDERS: Final[frozenset[str]] = frozenset({"claude-p", "muse"})
CLAUDE_IMAGE_FALLBACK_MODELS: Final[tuple[str, ...]] = (
    "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5",
)

Classification = Literal[
    "active_production", "deprecated_archive", "historical_telemetry", "test_or_doc"
]


@dataclass(frozen=True)
class CallerMatch:
    file_path: str
    line_no: int
    classification: Classification
    detail: str


@dataclass(frozen=True)
class RetirementReport:
    active_violations: tuple[CallerMatch, ...]
    non_active_matches: tuple[CallerMatch, ...]
    preserved_resident_ok: bool
    passed: bool


def classify_repo_path(rel_path: str) -> Classification:
    """Classify by complete path components, without consulting the filesystem."""
    path = rel_path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    path = path.rstrip("/")
    if any(path == root or path.startswith(root + "/") for root in RETIRED_DEPRECATED_BRIDGES):
        return "deprecated_archive"
    if any(path == root or path.startswith(root + "/")
           for root in ("tests", "docs", ".ai-team", ".planning")):
        return "test_or_doc"
    return "active_production"


def is_retired_provider(provider_id: str) -> bool:
    return provider_id in RETIRED_PROVIDER_IDS


def is_retired_port(port: int) -> bool:
    return port in RETIRED_PORTS


def is_retired_plist(filename: str) -> bool:
    return filename in RETIRED_LAUNCHD_PLISTS
