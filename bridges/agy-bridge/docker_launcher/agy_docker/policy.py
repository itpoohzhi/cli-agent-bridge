"""Policy evaluation: decide docker execution, host fallback, or deny.

Unsafe slots and paths short-circuit before docker launch decisions.
Enabled runtime state must have a valid guarded plan for docker execution.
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
from .state_runtime import assemble_runtime_state_plan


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
    ident = build_runtime_identity("host", snap, cfg)
    return PolicyDecision(
        DecisionKind.HOST,
        reason,
        ident,
        req_cwd,
        req_cwd,
        (),
        None,
        None,
        None,
        True,
        detail,
        runtime_state_plan=None,
        process_identity=ident.digest,
    )


def _deny_decision(
    cfg: DockerConfig,
    snap: SlotSnapshot,
    req_cwd: Path,
    reason: FallbackReason,
    detail: str,
) -> PolicyDecision:
    ident = build_runtime_identity("host", snap, cfg)
    return PolicyDecision(
        DecisionKind.DENY,
        reason,
        ident,
        req_cwd,
        req_cwd,
        (),
        None,
        None,
        None,
        False,
        detail,
        runtime_state_plan=None,
        process_identity=ident.digest,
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


def _state_dirs(
    cfg: DockerConfig,
    snap: SlotSnapshot,
    cls: str,
) -> tuple[Path | None, Path | None]:
    """Use guarded runtime readers when enabled, otherwise preserve legacy state."""
    plan = snap.runtime_state_plan
    if cfg.runtime_state.enabled and plan is not None:
        readers = dict(plan.layout.reader_dirs)
        return readers["conversations"], readers["brain"]
    if cls == "ephemeral_ro" or cfg.ephemeral_state or snap.slot_dir is None:
        return None, None
    state_dir = snap.slot_dir / ".gemini" / "antigravity-cli"
    return state_dir / "conversations", state_dir / "brain"


def _runtime_context(
    cfg: DockerConfig,
    snap: SlotSnapshot,
    mounts: tuple[MountSpec, ...],
    identity_digest: str,
) -> tuple[tuple[MountSpec, ...], str]:
    """Attach runtime mounts and include the layout in process identity."""
    plan = snap.runtime_state_plan
    process_identity = identity_digest
    if plan is not None:
        process_identity = (
            f"{identity_digest}:{cfg.runtime_state.config_digest}:{plan.layout.layout_digest}"
        )
    if cfg.runtime_state.enabled and plan is not None:
        translated = assemble_runtime_state_plan(
            plan.layout, config_digest=cfg.runtime_state.config_digest
        )
        mounts = (*mounts, *translated.mount_specs)
    return mounts, process_identity


def _docker_decision(
    cfg: DockerConfig,
    snap: SlotSnapshot,
    req_cwd: Path,
    context: tuple[Path, tuple[MountSpec, ...], str, str],
) -> PolicyDecision:
    """Construct a docker decision after all policy gates have passed."""
    eff_cwd, mounts, detail, cls = context
    slot_dir = snap.slot_dir
    if slot_dir is None:
        return _deny_decision(
            cfg, snap, req_cwd, FallbackReason.SLOT_UNPROVISIONED, "missing_slot_dir"
        )
    ident = build_runtime_identity("docker", snap, cfg)
    mounts, process_identity = _runtime_context(cfg, snap, mounts, ident.digest)
    conv_dir, brain_dir = _state_dirs(cfg, snap, cls)
    return PolicyDecision(
        DecisionKind.DOCKER,
        FallbackReason.NONE,
        ident,
        req_cwd,
        eff_cwd,
        mounts,
        slot_dir,
        conv_dir,
        brain_dir,
        False,
        detail,
        runtime_state_plan=snap.runtime_state_plan,
        process_identity=process_identity,
    )


def _evaluate_paths(
    cfg: DockerConfig,
    snap: SlotSnapshot,
    req_cwd: Path,
    cwd: Path,
    raw_add_dirs: list[str],
) -> PolicyDecision:
    """Validate working paths and state before constructing a docker decision."""
    cls, eff_cwd, mount_root, writable, detail = classify_cwd(cfg, cwd)
    if cls == "deny":
        return _deny_decision(cfg, snap, req_cwd, FallbackReason.CWD_INELIGIBLE, detail)
    if cls == "ineligible":
        return _host_decision(cfg, snap, req_cwd, FallbackReason.CWD_INELIGIBLE, detail)
    add_mounts, val_err = validate_add_dirs(cfg, raw_add_dirs, mount_root, writable)
    if val_err is not None:
        return _deny_decision(cfg, snap, req_cwd, FallbackReason.UNSAFE_ADD_DIR, val_err)
    plan = snap.runtime_state_plan
    if cfg.runtime_state.enabled and (plan is None or not plan.guard_ok):
        return _deny_decision(
            cfg, snap, req_cwd, FallbackReason.STATE_PATH_UNSAFE, "runtime_state_plan_invalid"
        )
    mounts = (MountSpec(mount_root, mount_root, writable), *add_mounts)
    return _docker_decision(cfg, snap, req_cwd, (eff_cwd, mounts, detail, cls))


def evaluate_policy(
    cfg: DockerConfig,
    cwd: Path,
    argv: Sequence[str] = (),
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
    return _evaluate_paths(cfg, snap, req_cwd, cwd, raw_add_dirs)
