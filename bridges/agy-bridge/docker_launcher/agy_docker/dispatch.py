"""Fail-closed dispatch between the host CLI and the docker launcher."""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NoReturn

from core.agy_storage_policy import apply_agy_storage_policy

from .audit import append_fallback_log
from .contracts import (
    AuditWriteError,
    DecisionKind,
    DockerConfig,
    FallbackReason,
    PolicyDecision,
    load_docker_config,
)
from .policy import evaluate_policy

_CLI_WRAPPER_NAME = "agy-cli.sh"


def _request_id(eff_env: Mapping[str, str]) -> str:
    """Reuse a bridge-provided request id, else mint a short random one."""
    return (
        eff_env.get("AGY_DOCKER_REQ_ID")
        or eff_env.get("AGY_REQUEST_ID")
        or uuid.uuid4().hex[:12]
    )


def _is_cli_recursion(cfg: DockerConfig, eff_env: Mapping[str, str]) -> bool:
    """RATCHET-NO-RECURSE-001: host_cli must not (even via symlink) be agy-cli.sh.

    Only active when the call originates from the CLI wrapper. A symlink that
    cannot be resolved (broken/cyclic) is treated fail-closed as recursion.
    """
    if eff_env.get("AGY_DOCKER_FROM_CLI", "").strip() != "1":
        return False
    if cfg.host_cli.name == _CLI_WRAPPER_NAME:
        return True
    try:
        return cfg.host_cli.resolve().name == _CLI_WRAPPER_NAME
    except (OSError, RuntimeError):
        return True


def _audit_refusal(
    cfg: DockerConfig,
    reason: FallbackReason,
    slot: str,
    work_cwd: Path,
    req_id: str,
) -> None:
    """Best-effort audit of a refusal; the caller always returns without exec.

    Audit errors are swallowed only because every caller refuses (126/75)
    afterwards, so a failed audit write can never lead to a host exec.
    """
    try:
        append_fallback_log(
            cfg.dispatch_log,
            reason=reason,
            slot=slot,
            cwd=str(work_cwd),
            req_id=req_id,
        )
    except (AuditWriteError, OSError):
        pass


def _exec_host(
    cfg: DockerConfig,
    decision: PolicyDecision,
    argv: Sequence[str],
    work_cwd: Path,
    eff_env: Mapping[str, str],
) -> int:
    """Refuse seat fallback; an unlogged host fallback is never allowed."""
    req_id = _request_id(eff_env)
    # RATCHET-SEAT-ISO-001: seat mode never degrades to a host run.
    if cfg.require_slot:
        _audit_refusal(
            cfg,
            FallbackReason.SEAT_HOST_REFUSED,
            decision.identity.slot,
            work_cwd,
            req_id,
        )
        _ = sys.stderr.write(
            "agy-docker-dispatch REFUSE: seat_host_refused "
            f"({decision.reason.value}: {decision.detail})\n"
        )
        return 126
    try:
        append_fallback_log(
            cfg.dispatch_log,
            reason=decision.reason,
            slot=decision.identity.slot,
            cwd=str(work_cwd),
            req_id=req_id,
        )
    except (AuditWriteError, OSError) as exc:
        _ = sys.stderr.write(f"agy-docker-dispatch AUDIT_UNSAFE: {exc}\n")
        return 126
    os.execve(
        str(cfg.host_cli),
        [str(cfg.host_cli), *argv],
        apply_agy_storage_policy(os.environ),
    )


def _child_env(
    eff_env: Mapping[str, str], decision: PolicyDecision, req_id: str
) -> dict[str, str]:
    """Clean child env: drop caller-supplied input paths, pin identity."""
    child = dict(eff_env)
    _ = child.pop("AGY_INPUT_PATHS_JSON", None)
    child["AGY_DOCKER_EXPECTED_ID"] = decision.identity.digest
    child["AGY_DOCKER_REQ_ID"] = req_id
    child["AGY_ISO_SLOT"] = decision.identity.slot
    return child


def _exec_docker(
    cfg: DockerConfig,
    decision: PolicyDecision,
    argv: Sequence[str],
    eff_env: Mapping[str, str],
    req_id: str,
) -> NoReturn:
    """Hand off to the docker launcher from the effective working dir."""
    if decision.effective_cwd == cfg.sandbox_dir.resolve():
        decision.effective_cwd.mkdir(parents=True, exist_ok=True)
        os.chmod(decision.effective_cwd, 0o700)
    child_env = _child_env(eff_env, decision, req_id)
    os.chdir(str(decision.effective_cwd))
    os.execve(str(cfg.launcher_bin), [str(cfg.launcher_bin), *argv], child_env)


def run_dispatch(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Route one CLI invocation; DENY never degrades to a host run."""
    eff_env = dict(os.environ if env is None else env)
    cfg = load_docker_config(eff_env)
    work_cwd = (Path.cwd() if cwd is None else cwd).resolve()
    decision = evaluate_policy(cfg, work_cwd, argv)
    if decision.kind is DecisionKind.DENY:
        _ = sys.stderr.write(
            f"agy-docker-dispatch DENY: {decision.reason.value} ({decision.detail})\n"
        )
        return 126
    # RATCHET-NO-RECURSE-001: independent of require_slot.
    if _is_cli_recursion(cfg, eff_env):
        _audit_refusal(
            cfg, FallbackReason.RECURSION_REFUSED, decision.identity.slot, work_cwd, _request_id(eff_env)
        )
        _ = sys.stderr.write(
            "agy-docker-dispatch REFUSE: recursion_refused (host_cli points to agy-cli.sh)\n"
        )
        return 126
    expected = eff_env.get("AGY_DOCKER_EXPECTED_ID", "").strip()
    if expected and expected != decision.identity.digest:
        _audit_refusal(
            cfg, FallbackReason.STALE_SELECTION, decision.identity.slot, work_cwd, _request_id(eff_env)
        )
        _ = sys.stderr.write(
            "agy-docker-dispatch stale_selection: runtime identity changed\n"
        )
        return 75
    if decision.kind is DecisionKind.HOST:
        return _exec_host(cfg, decision, argv, work_cwd, eff_env)
    return _exec_docker(cfg, decision, argv, eff_env, _request_id(eff_env))
