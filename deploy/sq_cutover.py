# pyright: strict
"""SQ rollout gates. The rollout owner supplies its port publication and rollback callbacks."""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import cast
from uuid import uuid4

from core.bridge_config_domain import merge_bridge_env
from core.bridge_env_schema import validate_quarantine_v2_binding
from core.shared_state_lease import atomic_replace_bytes
from core.sq_bundle_store import BundleState, HealthBundleStore
from core.sq_file_lock import file_lock
from core.sq_policy import ConfigSnapshot, validate_policy_config
from core.sq_seed import (
    DEFAULT_BUDGET_S, CutoverBudget, bundle_identity, merge_legacy_cooldowns,
    read_cooldowns, restore_superseded, seed_from_v1, validate_seed_paths,
)
from deploy.generation_invariants import GenerationPairSide, validate_sq_generation_isolation
from deploy.rollout_model import Generation

LEGACY_CACHE = "/tmp/cli-agent-bridge-429-cache.json"
CACHE, HEALTH = "BRIDGE_QUOTA_CACHE_PATH", "BRIDGE_SQ_CHECKPOINT_PATH"
SQ_FLAGS = {"BRIDGE_SLIDING_QUARANTINE_ENABLED", "BRIDGE_SQ_ENABLED"}

class LegacyDonor(Generation):
    """Only the legacy files belong to this generation, never all of /tmp."""

def effective_env(item: Generation) -> dict[str, str]:
    return item.effective.env_dict() if item.effective else dict(item.env)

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


def _binding(item: Generation, migration: bool) -> Generation:
    paths = _paths(item)
    effective = item.effective
    env = effective_env(item)
    for name, path in ((CACHE, paths.cache), (HEALTH, paths.health)):
        raw = Path(env.setdefault(name, str(path)))
        if not raw.is_absolute() or raw.resolve() != path.resolve():
            raise CutoverError("Generation and SQ environment disagree")
    writes = item.writes
    if migration:
        # Validate the asymmetric pair as explicit write sets, preserving managed preflight.
        validate_quarantine_v2_binding(env)
        writes = writes or (item.state, item.workspace, item.workspace)
        if isinstance(item, LegacyDonor):
            # generation() adds (parent, file) per declared SQ path. Keep only the legacy file.
            files = (paths.cache, paths.health)
            pairs = {(path.parent, path) for path in files}
            writes = tuple(p for i, p in enumerate(writes) if i < 3 or writes[i:i + 2] not in pairs)
            writes += files
        else:
            if Path(LEGACY_CACHE).resolve() in (paths.cache.resolve(), paths.health.resolve()):
                raise CutoverError("Candidate uses the shared legacy cache")
            writes += (paths.cache, paths.health, paths.cache.parent, paths.health.parent)
        env = {k: v for k, v in env.items() if k not in SQ_FLAGS | {CACHE, HEALTH}}
    if effective is None:
        effective = merge_bridge_env(profile="agy" if "AGY_BRIDGE_PORT" in env else "hub",
                                     generation_env=env, common_env=None)
    else:
        effective = replace(effective, merged_env=tuple(env.items()))
    return item._replace(effective=effective, writes=writes)

def validation_pair(active: Generation, candidate: Generation) -> tuple[Generation, Generation]:
    migration = isinstance(active, LegacyDonor)
    return _binding(active, migration), _binding(candidate, migration)

def _side(item: Generation) -> GenerationPairSide:
    effective = item.effective
    assert effective is not None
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
    left, right = map(_side, validation_pair(active, candidate))
    if left.profile != right.profile or active.port == candidate.port:
        raise CutoverError("Incompatible generation profile or port")
    validate_sq_generation_isolation(left, right, require_paths=not isinstance(active, LegacyDonor))
    validate_seed_paths((source.cache, source.health), (target.cache, target.health, target.marker))
    if not target.health.name.endswith(".v2.json"):
        raise CutoverError("Candidate requires an SQ bundle path")
    return source, target

def _candidate_config(candidate: Generation) -> ConfigSnapshot:
    env = effective_env(candidate)
    keys = ("max_pairs", "max_window_samples", "checkpoint_max_bytes", "file_lock_timeout_s", "file_lock_poll_s",
            "window_s", "quarantine_ttl_s", "failure_threshold")
    values = {k: json.loads(env[key]) for k in keys if (key := f"BRIDGE_SQ_{k.upper()}") in env}
    if timeout := env.get("BRIDGE_SQ_FLOCK_TIMEOUT_S", "").strip():
        values["file_lock_timeout_s"] = float(timeout)
    return validate_policy_config(values)

def candidate_store(candidate: Generation, limit: float) -> HealthBundleStore:
    config = _candidate_config(candidate)
    return HealthBundleStore(_paths(candidate).health, config=config,
                             file_lock_timeout_s=min(limit, config.file_lock_timeout_s))

def _readback(candidate: Generation, now: float, budget: CutoverBudget) -> tuple[BundleState, str]:
    target = _paths(candidate)
    state = candidate_store(candidate, budget.remaining()).load(now)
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
    budget_s: float
    phase: CutoverPhase = CutoverPhase.SEALED

    def marker_bytes(self, phase: CutoverPhase) -> bytes:
        body = dict(phase=phase.value, active=self.active.label, candidate=self.candidate.label,
                    port=self.candidate.port, epoch=self.epoch, boot_id=self.boot_id, seal=self.seal,
                    nonce=self.nonce, cooldowns_sha256=self.cooldowns_sha256,
                    cache=str(self.candidate.quota_cache_path),
                    health=str(self.candidate.sq_checkpoint_path))
        data = json.dumps(body, sort_keys=True).encode()
        return json.dumps(dict(body, marker_seal=hashlib.sha256(data).hexdigest()), sort_keys=True).encode()

def _prepare(active: Generation, candidate: Generation, now: float, budget_s: float, fence_fn: Callable[[], None] | None) -> PreparedCutover:
    budget = CutoverBudget.start(budget_s)
    source, target = _validate(active, candidate)
    target.health.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock(target.lock, file_lock_timeout_s=budget.remaining()):
        atomic_replace_bytes(target.marker, b'{"phase":"PREPARE"}', 0o600)
        receipt = seed_from_v1(source.cache, target.cache, target.health, now_s=now, donor_checkpoint_path=source.health, budget_s=budget.remaining(), fence_fn=fence_fn, config=_candidate_config(candidate))
        state, digest = _readback(candidate, now, budget)
        if (receipt.seal, receipt.epoch) != (state.seal, state.epoch):
            raise CutoverError("SQ seed changed before sealing")
        prepared = PreparedCutover(active, candidate, state.epoch, state.boot_id, state.seal, digest, target.marker, uuid4().hex, budget_s)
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

def prepare_cutover(active: Generation, candidate: Generation, *, now_s: float, budget_s: float = DEFAULT_BUDGET_S, fence_fn: Callable[[], None] | None = None) -> PreparedCutover:
    """Подготовить кандидата: безусловный перенос актуального состояния через sq_seed."""
    try:
        if budget_s == DEFAULT_BUDGET_S:
            budget_s = float(effective_env(candidate).get("BRIDGE_SQ_CUTOVER_BUDGET_S", budget_s))
        return _prepare(active, candidate, now_s, budget_s, fence_fn)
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


def commit_cutover(prepared: PreparedCutover, probe_fn: Probe, publish_fn: Publisher, *,
                   now_s: float | None = None) -> CutoverPhase:
    """Call the rollout's publisher only after comparing ingress with current candidate state."""
    try:
        cut_budget = CutoverBudget.start(prepared.budget_s)
        now = time.time() if now_s is None else now_s
        _, target = _validate(prepared.active, prepared.candidate)
        with file_lock(target.lock, file_lock_timeout_s=cut_budget.remaining()):
            if target.marker.read_bytes() != prepared.marker_bytes(CutoverPhase.SEALED):
                raise CutoverError("Missing or superseded SQ marker")
            proof = verify_candidate_ingress_readback(probe_fn, expected_epoch_min=prepared.epoch)
            current, digest = _readback(prepared.candidate, now, cut_budget)
            if digest != prepared.cooldowns_sha256:
                raise CutoverError("SQ cooldowns changed after sealing")
            if current.epoch == prepared.epoch and current.seal != prepared.seal:
                raise CutoverError("SQ seal changed at the same epoch")
            if proof.epoch != current.epoch or proof.boot_id not in (None, current.boot_id):
                raise CutoverError("Candidate ingress identity mismatch")
            if proof.seal not in (None, current.seal):
                raise CutoverError("Candidate ingress seal mismatch")
            _ = cut_budget.remaining()
            # Consume the permission before the external call, even if it fails midway.
            atomic_replace_bytes(target.marker, prepared.marker_bytes(CutoverPhase.PREPARE), 0o600)
            _ = cut_budget.remaining()
            publish_fn(prepared.candidate)
            atomic_replace_bytes(target.marker, prepared.marker_bytes(CutoverPhase.CUT), 0o600)
            return CutoverPhase.CUT
    except CutoverError:
        raise
    except Exception as error:
        raise CutoverError("SQ cutover failed") from error


def reverse_cutover(old_active: Generation, failed_candidate: Generation, *, publish_fn: Publisher | None = None, sync_post_publish_quotas: bool = False, restore_pre_publish: bool = False, fence_fn: Callable[[], None] | None = None, now_s: float | None = None) -> Generation:
    """Трёхфазный откат: pre-publish архив, post-write перенос через sq_seed и публикация."""
    try:
        budget = CutoverBudget.start()
        source, target = _validate(old_active, failed_candidate)
        target.health.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        now = time.time() if now_s is None else now_s
        with file_lock(target.lock, file_lock_timeout_s=budget.remaining()):
            atomic_replace_bytes(target.marker, b'{"phase":"PREPARE"}', 0o600)
            if restore_pre_publish:
                _ = restore_superseded(target.health), restore_superseded(target.cache)
            if sync_post_publish_quotas and source.health.name.endswith(".v2.json"):
                _ = seed_from_v1(target.cache, source.cache, source.health, now_s=now, donor_checkpoint_path=target.health, budget_s=budget.remaining(), fence_fn=fence_fn)
            elif sync_post_publish_quotas:
                merge_legacy_cooldowns(target.cache, source.cache, now_s=now)
            if publish_fn is not None:
                publish_fn(old_active)
            atomic_replace_bytes(target.marker, b'{"phase":"ROLLED_BACK"}', 0o600)
        return old_active
    except CutoverError:
        raise
    except Exception as error:
        raise CutoverError("SQ rollback failed") from error
