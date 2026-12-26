# pyright: strict
"""SQ rollout gates. The rollout owner supplies its port publication and rollback callbacks."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import cast
from uuid import uuid4

from core.bridge_config_domain import merge_bridge_env
from core.shared_state_lease import atomic_replace_bytes
from core.sq_bundle_store import BundleState, HealthBundleStore
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_file_lock import file_lock
from core.sq_seed import (
    DEFAULT_BUDGET_S, CutoverBudget, bundle_identity, read_cooldowns, seed_from_v1, validate_seed_paths,
)
from deploy.generation_invariants import GenerationPairSide, validate_sq_generation_isolation
from deploy.rollout_model import Generation


class CutoverPhase(str, Enum):
    PREPARE = "PREPARE"
    SEALED = "SEALED"
    CUT = "CUT"
    ROLLED_BACK = "ROLLED_BACK"


class CutoverError(RuntimeError):
    """No rollout permission can be inferred from a failed step."""


@dataclass(frozen=True, slots=True)
class _Paths:
    cache: Path
    health: Path

    @property
    def marker(self) -> Path:
        return Path(f"{self.health}.cutover")

    @property
    def lock(self) -> Path:
        return Path(f"{self.marker}.lock")


def _side(item: Generation, paths: _Paths) -> GenerationPairSide:
    effective = item.effective
    env = effective.env_dict() if effective else dict(item.env)
    for name, path in (("BRIDGE_QUOTA_CACHE_PATH", paths.cache), ("BRIDGE_SQ_CHECKPOINT_PATH", paths.health)):
        raw = Path(env.setdefault(name, str(path)))
        if not raw.is_absolute() or raw.resolve() != path.resolve():
            raise CutoverError("Generation and SQ environment disagree")
    if effective is None:
        effective = merge_bridge_env(profile="agy" if "AGY_BRIDGE_PORT" in env else "hub",
                                     generation_env=env, common_env=None)
    working = item.writes[2] if len(item.writes) > 2 else item.workspace
    return GenerationPairSide(item.label, effective.profile, str(item.release), str(working),
                              str(item.workspace), str(item.state), tuple(map(str, item.writes)), effective)


def _paths(item: Generation) -> _Paths:
    cache, health = item.quota_cache_path, item.sq_checkpoint_path
    if cache is None or health is None or not cache.is_absolute() or not health.is_absolute():
        raise CutoverError("Absolute SQ cache and checkpoint paths required")
    return _Paths(cache, health)


def _validate(active: Generation, candidate: Generation) -> tuple[_Paths, _Paths]:
    source, target = _paths(active), _paths(candidate)
    left, right = _side(active, source), _side(candidate, target)
    if left.profile != right.profile or active.port == candidate.port:
        raise CutoverError("Incompatible generation profile or port")
    validate_sq_generation_isolation(left, right)
    validate_seed_paths((source.cache, source.health), (target.cache, target.health, target.marker))
    if not target.health.name.endswith(".v2.json"):
        raise CutoverError("Candidate requires an SQ bundle path")
    return source, target


def _readback(target: _Paths, now: float, budget: CutoverBudget) -> tuple[BundleState, str]:
    config = SlidingQuarantineConfigAdapter().current()
    state = HealthBundleStore(target.health, config=config, file_lock_timeout_s=budget.remaining()).load(now)
    if state is None or (state.profile, state.colour) != bundle_identity(target.health):
        raise CutoverError("Missing or foreign SQ candidate")
    quotas = json.dumps(read_cooldowns(target.cache), sort_keys=True, allow_nan=False).encode()
    _ = budget.remaining()
    return state, hashlib.sha256(quotas).hexdigest()


@dataclass(frozen=True, slots=True)
class PreparedCutover:
    active: Generation = field(repr=False)
    candidate: Generation = field(repr=False)
    epoch: int
    boot_id: str
    seal: str
    cooldowns_sha256: str
    marker_path: Path
    nonce: str
    now_s: float
    budget: CutoverBudget
    phase: CutoverPhase = CutoverPhase.SEALED

    def marker_bytes(self, phase: CutoverPhase) -> bytes:
        body = dict(phase=phase.value, active=self.active.label, candidate=self.candidate.label,
                    port=self.candidate.port, epoch=self.epoch, boot_id=self.boot_id, seal=self.seal,
                    nonce=self.nonce, cooldowns_sha256=self.cooldowns_sha256,
                    cache=str(self.candidate.quota_cache_path),
                    health=str(self.candidate.sq_checkpoint_path))
        data = json.dumps(body, sort_keys=True).encode()
        return json.dumps(dict(body, marker_seal=hashlib.sha256(data).hexdigest()), sort_keys=True).encode()


def _prepare(
    active: Generation, candidate: Generation, now: float, budget: CutoverBudget,
) -> PreparedCutover:
    source, target = _validate(active, candidate)
    target.health.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock(target.lock, file_lock_timeout_s=budget.remaining()):
        atomic_replace_bytes(target.marker, b'{"phase":"PREPARE"}', 0o600)
        receipt = None
        if not target.health.exists():
            receipt = seed_from_v1(source.cache, target.cache, target.health, now_s=now,
                                   donor_checkpoint_path=source.health, budget_s=budget.remaining())
        state, digest = _readback(target, now, budget)
        if receipt is not None and (receipt.seal, receipt.epoch) != (state.seal, state.epoch):
            raise CutoverError("SQ seed changed before sealing")
        prepared = PreparedCutover(active, candidate, state.epoch, state.boot_id, state.seal, digest,
                                   target.marker, uuid4().hex, now, budget)
        marker = prepared.marker_bytes(CutoverPhase.SEALED)
        try:
            atomic_replace_bytes(target.marker, marker, 0o600)
            if target.marker.read_bytes() != marker:
                raise CutoverError("SQ ready marker mismatch")
            _ = budget.remaining()
        except Exception:
            atomic_replace_bytes(target.marker, b'{"phase":"PREPARE"}', 0o600)
            raise
        return prepared


def prepare_cutover(
    active: Generation, candidate: Generation, *, now_s: float, budget_s: float = DEFAULT_BUDGET_S,
) -> PreparedCutover:
    """Prepare before bootstrap. Corrupt or foreign files are never silently reseeded."""
    try:
        if budget_s == DEFAULT_BUDGET_S:
            env = candidate.effective.env_dict() if candidate.effective else dict(candidate.env)
            budget_s = float(env.get("BRIDGE_SQ_CUTOVER_BUDGET_S", budget_s))
        return _prepare(active, candidate, now_s, CutoverBudget.start(budget_s))
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as error:
        raise CutoverError("SQ preparation failed") from error


Probe = Callable[[], object]
Publisher = Callable[[Generation], None]


@dataclass(frozen=True, slots=True)
class IngressReadback:
    epoch: int
    boot_id: str | None
    seal: str | None


def verify_candidate_ingress_readback(probe_fn: Probe, *, expected_epoch_min: int) -> IngressReadback:
    """Accept an identified healthy ingress response or a sealed bundle read-back."""
    if type(expected_epoch_min) is not int or expected_epoch_min < 0:
        raise CutoverError("Invalid SQ epoch floor")
    try:
        result = probe_fn()
    except Exception as error:
        raise CutoverError("Candidate ingress probe failed") from error
    if isinstance(result, BundleState):
        epoch, boot, seal = result.epoch, result.boot_id, result.seal
    elif isinstance(result, Mapping):
        result = cast(Mapping[str, object], result)
        if result.get("draining", False) is not False or result.get("ok", True) is not True:
            raise CutoverError("Unhealthy or draining candidate")
        epoch, boot, seal = result.get("epoch"), result.get("boot_id"), result.get("seal")
        if seal is None and (result.get("ok") is not True or boot is None):
            raise CutoverError("No candidate identity or seal")
    else:
        raise CutoverError("Missing ingress read-back")
    if type(epoch) is not int or epoch < expected_epoch_min:
        raise CutoverError("Missing or stale ingress epoch")
    if boot is not None and (not isinstance(boot, str) or not boot.strip()):
        raise CutoverError("Invalid ingress boot identity")
    if seal is not None and (not isinstance(seal, str) or not re.fullmatch("[0-9a-f]{64}", seal)):
        raise CutoverError("Invalid ingress seal")
    return IngressReadback(epoch, boot, seal)


def commit_cutover(prepared: PreparedCutover, probe_fn: Probe, publish_fn: Publisher) -> CutoverPhase:
    """Call the rollout's publisher only after comparing ingress with current candidate state."""
    try:
        _, target = _validate(prepared.active, prepared.candidate)
        with file_lock(target.lock, file_lock_timeout_s=prepared.budget.remaining()):
            if target.marker.read_bytes() != prepared.marker_bytes(CutoverPhase.SEALED):
                raise CutoverError("Missing or superseded SQ marker")
            proof = verify_candidate_ingress_readback(probe_fn, expected_epoch_min=prepared.epoch)
            current, digest = _readback(target, prepared.now_s, prepared.budget)
            if digest != prepared.cooldowns_sha256:
                raise CutoverError("SQ cooldowns changed after sealing")
            if current.epoch == prepared.epoch and current.seal != prepared.seal:
                raise CutoverError("SQ seal changed at the same epoch")
            if proof.epoch != current.epoch or proof.boot_id not in (None, current.boot_id):
                raise CutoverError("Candidate ingress identity mismatch")
            if proof.seal not in (None, current.seal):
                raise CutoverError("Candidate ingress seal mismatch")
            _ = prepared.budget.remaining()
            # Consume the permission before the external call, even if it fails midway.
            atomic_replace_bytes(target.marker, prepared.marker_bytes(CutoverPhase.PREPARE), 0o600)
            _ = prepared.budget.remaining()
            publish_fn(prepared.candidate)
            atomic_replace_bytes(target.marker, prepared.marker_bytes(CutoverPhase.CUT), 0o600)
            return CutoverPhase.CUT
    except CutoverError:
        raise
    except Exception as error:
        raise CutoverError("SQ cutover failed") from error


def reverse_cutover(
    old_active: Generation, failed_candidate: Generation, *, publish_fn: Publisher | None = None,
) -> Generation:
    """Return the rollback destination and optionally republish it, without copying state back."""
    try:
        _, target = _validate(old_active, failed_candidate)
        target.health.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock(target.lock, file_lock_timeout_s=CutoverBudget.start().remaining()):
            atomic_replace_bytes(target.marker, b'{"phase":"PREPARE"}', 0o600)
            if publish_fn is not None:
                publish_fn(old_active)
            atomic_replace_bytes(target.marker, b'{"phase":"ROLLED_BACK"}', 0o600)
        return old_active
    except CutoverError:
        raise
    except Exception as error:
        raise CutoverError("SQ rollback failed") from error
