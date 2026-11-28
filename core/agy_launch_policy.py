"""Pure zero-I/O launch permission & tool-restriction policy for agy-bridge."""

from __future__ import annotations

from dataclasses import dataclass

_NON_AGENT_MODES = frozenset({"ask", "emulate", "plan"})
_VALID_POLICIES = frozenset({"scoped", "never", "always"})


@dataclass(frozen=True)
class PolicyConfig:
    """Configuration for agy.real permission and plan-mode tool flags."""

    skip_permissions_policy: str = "scoped"
    restrict_tools_in_plan: bool = False


@dataclass(frozen=True)
class LaunchDecision:
    """Deterministic launch decision for agy.real subprocess flags."""

    skip_permissions: bool
    restrict_tools: bool
    policy_digest_segment: str


def decide_launch(
    mode: str,
    cli_mode: str,
    zero_canon: bool,
    cfg: PolicyConfig,
) -> LaunchDecision:
    """Compute scoped permission and tool-restriction flags without FS/env I/O."""
    m = (mode or "").strip().lower()
    cm = (cli_mode or "").strip().lower()
    pol = (cfg.skip_permissions_policy or "scoped").strip().lower()
    if pol not in _VALID_POLICIES:
        pol = "never"

    blocked_by_mode = zero_canon or (m in _NON_AGENT_MODES)
    skip_permissions = (not blocked_by_mode) and (pol in {"scoped", "always"})
    restrict_tools = bool(cfg.restrict_tools_in_plan and (m == "plan" or cm == "plan"))
    digest = f"perm={pol}:skip={int(skip_permissions)}:rtool={int(restrict_tools)}"
    return LaunchDecision(
        skip_permissions=skip_permissions,
        restrict_tools=restrict_tools,
        policy_digest_segment=digest,
    )
