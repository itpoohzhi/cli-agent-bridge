"""Policy evaluation: decide docker execution, host fallback, or deny.

Checks run in a strict order so that unsafe slots and unsafe paths always
short-circuit before any docker launch decision is produced.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .contracts import (
    DecisionKind,
    DockerConfig,
    FallbackReason,
    MountSpec,
    PolicyDecision,
    SlotSnapshot,
)
from .paths import classify_cwd, parse_add_dirs, validate_add_dirs
from .selection import build_runtime_identity, read_slot_snapshot


def _safe_resolve(cwd: Path) -> Path | None:
    """resolve() may raise (symlink loops, EACCES); never let it escape."""
    try:
        return cwd.resolve()
    except (OSError, RuntimeError):
        return None


def _host_decision(
    cfg: DockerConfig,
    snap: SlotSnapshot,
    req_cwd: Path,
    reason: FallbackReason,
    detail: str,
) -> PolicyDecision:
    return PolicyDecision(
        DecisionKind.HOST,
        reason,
        build_runtime_identity("host", snap, cfg),
        req_cwd,
        req_cwd,
        (),
        None,
        None,
        None,
        True,
        detail,
    )


def _deny_decision(
    cfg: DockerConfig,
    snap: SlotSnapshot,
    req_cwd: Path,
    reason: FallbackReason,
    detail: str,
) -> PolicyDecision:
    return PolicyDecision(
        DecisionKind.DENY,
        reason,
        build_runtime_identity("host", snap, cfg),
        req_cwd,
        req_cwd,
        (),
        None,
        None,
        None,
        False,
        detail,
    )


def _preflight(
    cfg: DockerConfig,
    snap: SlotSnapshot,
    req_cwd: Path,
    argv: Sequence[str],
) -> tuple[PolicyDecision | None, list[str]]:
    """Ordered gates 1-5; returns an early decision or the raw add-dirs."""
    if cfg.mode == "off":
        early = _host_decision(cfg, snap, req_cwd, FallbackReason.MODE_OFF, "AGY_DOCKER_MODE=off")
        return early, []
    if snap.deny:
        return _deny_decision(cfg, snap, req_cwd, snap.error_reason, "unsafe_or_invalid_slot"), []
    if snap.error_reason is not FallbackReason.NONE:
        return _host_decision(cfg, snap, req_cwd, snap.error_reason, snap.error_reason.value), []
    if not cfg.image:
        early = _host_decision(
            cfg, snap, req_cwd, FallbackReason.IMAGE_UNCONFIGURED, "missing_docker_image"
        )
        return early, []
    raw_add_dirs, add_err = parse_add_dirs(argv)
    if add_err is not None:
        return _deny_decision(cfg, snap, req_cwd, FallbackReason.UNSAFE_ADD_DIR, add_err), []
    return None, raw_add_dirs


def evaluate_policy(
    cfg: DockerConfig,
    cwd: Path,
    argv: Sequence[str],
    snapshot: SlotSnapshot | None = None,
) -> PolicyDecision:
    """Evaluate the dispatch policy for ``cwd``/``argv`` under ``cfg``."""
    snap = snapshot if snapshot is not None else read_slot_snapshot(cfg)
    req_cwd = _safe_resolve(cwd)
    if req_cwd is None:
        return _deny_decision(cfg, snap, cwd, FallbackReason.CWD_INELIGIBLE, "cwd_resolve_failed")
    if not cfg.extra_deny_roots_valid:
        return _deny_decision(
            cfg, snap, req_cwd, FallbackReason.UNSAFE_ADD_DIR, "invalid_extra_deny_roots"
        )
    early, raw_add_dirs = _preflight(cfg, snap, req_cwd, argv)
    if early is not None:
        return early
    cls, eff_cwd, mount_root, writable, detail = classify_cwd(cfg, cwd)
    if cls == "deny":
        return _deny_decision(cfg, snap, req_cwd, FallbackReason.CWD_INELIGIBLE, detail)
    if cls == "ineligible":
        return _host_decision(cfg, snap, req_cwd, FallbackReason.CWD_INELIGIBLE, detail)
    add_mounts, val_err = validate_add_dirs(cfg, raw_add_dirs, mount_root, writable)
    if val_err is not None:
        return _deny_decision(cfg, snap, req_cwd, FallbackReason.UNSAFE_ADD_DIR, val_err)
    if snap.slot_dir is None:
        return _deny_decision(
            cfg, snap, req_cwd, FallbackReason.SLOT_UNPROVISIONED, "missing_slot_dir"
        )
    mounts = (MountSpec(mount_root, mount_root, writable), *add_mounts)
    conv_dir: Path | None
    brain_dir: Path | None
    if cls == "ephemeral_ro" or cfg.ephemeral_state:
        # One-shot panel seeds / Zero-Canon runs must not pollute slot conversation state.
        conv_dir = None
        brain_dir = None
    else:
        state_dir = snap.slot_dir / ".gemini" / "antigravity-cli"
        conv_dir = state_dir / "conversations"
        brain_dir = state_dir / "brain"
    return PolicyDecision(
        DecisionKind.DOCKER,
        FallbackReason.NONE,
        build_runtime_identity("docker", snap, cfg),
        req_cwd,
        eff_cwd,
        mounts,
        snap.slot_dir,
        conv_dir,
        brain_dir,
        False,
        detail,
    )
