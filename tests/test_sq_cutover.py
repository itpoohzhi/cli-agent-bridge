# pyright: strict
"""CLM-07/08: faulted SQ cutover, sealed ingress, and offline generation isolation."""
from __future__ import annotations

import errno
import json
import plistlib
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from core import shared_state_gate
from core.bridge_config_domain import merge_bridge_env
from core.bridge_env_schema import BridgeEnvError, BridgeProfileName, validate_quarantine_v2_binding
from core.quarantine_cache_sync import mirror_quarantine
from core.shared_state_gate import SystemProbes
from core.sq_bundle_store import BundleCommitError, BundleState, CommitStatus, HealthBundleStore
from core.sq_checkpoint import CheckpointEntry, CheckpointEnvelope, HealthCheckpointStore
from core.sq_mirror_fsm import FENCE_KEY, TOMBSTONES_KEY, Records, stamp_record
from core.sq_seed import read_cooldowns
from core.sq_types import HealthState, PairKey
from deploy.generation_invariants import GenerationPairSide, PairInvariantError, validate_sq_generation_isolation
from deploy.phase1_preparation import prepare_phase1
from deploy.rollout_model import Generation
from deploy.sq_cutover import CutoverError, CutoverPhase, commit_cutover, prepare_cutover, reverse_cutover
from scripts import shared_state_cleanup
from tests.sq_test_support import sq_isolation as sq_isolation

pytestmark = pytest.mark.usefixtures("sq_isolation")
ROOT = Path(__file__).resolve().parents[1]
CACHE, HEALTH = "BRIDGE_QUOTA_CACHE_PATH", "BRIDGE_SQ_CHECKPOINT_PATH"
NOW = 1_800_000_000.0
PAIR = PairKey("banned", "route")
EPOCH = 7
BAN_UNTIL = NOW + 1200
QUOTAS: Records = {"limited@route": {"expires_at": NOW + 7200, "reason": "quota"}}
BANS: Records = {"banned@route": {
    **stamp_record(("donor", EPOCH, 2)), "expires_at": BAN_UNTIL, "reason": "sliding_quarantine",
}}
CLEARS: Records = {"cleared@route": stamp_record(("donor", EPOCH, 3))}


def make_generation(root: Path, colour: str, *, legacy: bool = False) -> Generation:
    state = root / "hub" / colour
    directory = state / "admission"
    cache = directory / ("sq-quota.json" if legacy else "cooldowns.v2.json")
    health = directory / ("sq-checkpoint.json" if legacy else "health.v2.json")
    return Generation(colour, 19882 if colour == "blue" else 19883, state,
                      root / f"{colour}.plist", root / f"{colour}-release", state / "workspace",
                      300, quota_cache_path=cache, sq_checkpoint_path=health)


def generation_paths(item: Generation) -> tuple[Path, Path]:
    cache, health = item.quota_cache_path, item.sq_checkpoint_path
    assert cache is not None and health is not None
    return cache, health


def make_donor(root: Path, legacy: bool) -> Generation:
    donor = make_generation(root, "blue", legacy=legacy)
    cache, health = generation_paths(donor)
    cache.parent.mkdir(parents=True)
    checkpoint = CheckpointEnvelope("donor", EPOCH, NOW, (
        CheckpointEntry(PAIR, HealthState.QUARANTINED, 1, BAN_UNTIL, 0.0, EPOCH, 2, quarantine_started_at_s=NOW),
    ))
    if legacy:
        cache.write_text(json.dumps({**QUOTAS, **BANS, TOMBSTONES_KEY: CLEARS, FENCE_KEY: {"epoch": EPOCH - 1}}))
        assert HealthCheckpointStore(health).save(checkpoint)
    else:
        cache.write_text(json.dumps(QUOTAS))
        state = BundleState("hub", "blue", EPOCH, "donor", 0, checkpoint, BANS, CLEARS, EPOCH - 1)
        assert HealthBundleStore(health).save_atomic(state) is CommitStatus.COMMITTED
    return donor


def snapshot_files(directory: Path) -> dict[Path, tuple[int, int, int, bytes]]:
    return {path: (path.stat().st_ino, path.stat().st_mtime_ns, path.stat().st_ctime_ns, path.read_bytes())
            for path in directory.rglob("*") if path.is_file()}


def read_back_candidate(item: Generation) -> BundleState:
    cache, health = generation_paths(item)
    state = HealthBundleStore(health).load(NOW)
    assert state is not None and (state.epoch, state.boot_id, state.fence_epoch) == (EPOCH, "donor", EPOCH - 1)
    assert (state.mirror_entries, state.mirror_tombstones, read_cooldowns(cache)) == (BANS, CLEARS, QUOTAS)
    entry, = state.checkpoint.records
    assert (entry.pair, entry.state, entry.quarantine_until_s) == (PAIR, HealthState.QUARANTINED, BAN_UNTIL)
    return state


def _fault_preparation(
    monkeypatch: pytest.MonkeyPatch, donor: Generation, candidate: Generation, status: CommitStatus,
) -> None:
    _, health = generation_paths(candidate)
    before_replace = status is CommitStatus.ABORTED_BEFORE_REPLACE

    def refuse_replace(store: HealthBundleStore, _source: Path, destination: Path) -> None:
        assert store.path == destination == health and not health.exists()
        raise OSError(errno.EIO, "injected bundle replace failure")

    def refuse_dir_fsync(store: HealthBundleStore, directory: Path) -> None:
        assert store.path == health and directory == health.parent and health.is_file()
        raise OSError(errno.EIO, "injected directory fsync failure")

    with monkeypatch.context() as fault:
        method, inject = ("_replace", refuse_replace) if before_replace else ("_fsync_dir", refuse_dir_fsync)
        fault.setattr(HealthBundleStore, method, inject)
        with pytest.raises(CutoverError, match="SQ preparation failed") as raised:
            _ = prepare_cutover(donor, candidate, now_s=NOW)
    error = raised.value.__cause__
    assert isinstance(error, BundleCommitError) and error.status is status and error.path == health
    io_error = error.__cause__
    assert isinstance(io_error, OSError) and io_error.errno == errno.EIO
    assert health.exists() is (not before_replace)
    assert Path(f"{health}.cutover").read_bytes() == b'{"phase":"PREPARE"}'
    if not before_replace:
        _ = read_back_candidate(candidate)


@pytest.mark.parametrize("cycle", range(25))
@pytest.mark.parametrize("legacy", [True, False], ids=["v1-donor", "v2-donor"])
@pytest.mark.parametrize("status", [CommitStatus.ABORTED_BEFORE_REPLACE, CommitStatus.COMMIT_UNKNOWN])
def test_round_trip_fault_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cycle: int, legacy: bool, status: CommitStatus,
) -> None:
    root = tmp_path / str(cycle)
    donor, candidate = make_donor(root, legacy), make_generation(root, "green")
    original = snapshot_files(donor.state)
    started = time.monotonic()
    _fault_preparation(monkeypatch, donor, candidate, status)
    assert snapshot_files(donor.state) == original

    published: list[Generation] = []
    stale = prepare_cutover(donor, candidate, now_s=NOW)
    assert stale.marker_path.read_bytes() == stale.marker_bytes(CutoverPhase.SEALED)
    stale.marker_path.write_bytes(b'{"phase":"PREPARE"}')
    with pytest.raises(CutoverError, match="superseded SQ marker"):
        _ = commit_cutover(stale, lambda: pytest.fail("unsealed ingress probed"), published.append)
    assert published == []
    prepared = prepare_cutover(donor, candidate, now_s=NOW)
    with pytest.raises(CutoverError, match="ingress identity mismatch"):
        _ = commit_cutover(prepared, lambda: {"ok": True, "epoch": EPOCH, "boot_id": "wrong"}, published.append)
    assert published == [] and prepared.marker_path.read_bytes() == prepared.marker_bytes(CutoverPhase.SEALED)
    assert commit_cutover(prepared, lambda: read_back_candidate(candidate), published.append) is CutoverPhase.CUT
    assert published == [candidate] and prepared.marker_path.read_bytes() == prepared.marker_bytes(CutoverPhase.CUT)

    candidate_files = snapshot_files(candidate.state / "admission")
    assert reverse_cutover(donor, candidate, publish_fn=published.append) == donor
    assert published == [candidate, donor]
    assert prepared.marker_path.read_bytes() == b'{"phase":"ROLLED_BACK"}'
    with pytest.raises(CutoverError, match="superseded SQ marker"):
        _ = commit_cutover(prepared, lambda: pytest.fail("rolled-back ingress probed"), published.append)
    unchanged = {path: value for path, value in candidate_files.items() if ".cutover" not in path.name}
    after = snapshot_files(candidate.state / "admission")
    assert {path: after[path] for path in unchanged} == unchanged
    assert snapshot_files(donor.state) == original
    assert time.monotonic() - started <= 10.0


def _plist_side(profile: BridgeProfileName, path: Path, root: Path) -> GenerationPairSide:
    plist = cast(dict[str, object], plistlib.loads(path.read_bytes()))
    env = cast(dict[str, str], plist["EnvironmentVariables"])
    working = str(plist["WorkingDirectory"])
    colour = path.stem.rsplit(".", 1)[-1]
    expected = root / "home/work/bridge-generations/state" / profile / colour / "admission"
    assert (Path(env[CACHE]), Path(env[HEALTH])) == (expected / "cooldowns.v2.json", expected / "health.v2.json")
    workspace = env["BRIDGE_WORKSPACE" if profile == "hub" else "AGY_BRIDGE_WORKSPACE"]
    state = env.get("BRIDGE_STATE_DIR", workspace)
    effective = merge_bridge_env(profile=profile, generation_env=env, common_env=None)
    return GenerationPairSide(str(plist["Label"]), profile, working, working, workspace, state, (state, workspace), effective)


@pytest.mark.parametrize("profile", ["hub", "agy"])
def test_real_generation_plist_renders(tmp_path: Path, profile: BridgeProfileName) -> None:
    plutil = shutil.which("plutil")
    if plutil is None:
        pytest.skip("plutil is unavailable")
    sandbox = tmp_path / "render"
    plan = prepare_phase1(sandbox_root=sandbox, home=tmp_path / "protected-home")
    sides: list[GenerationPairSide] = []
    for item in plan.planned_files:
        if item.profile == profile and item.kind == "plist":
            copy = tmp_path / item.target.name
            copy.write_bytes(item.content)
            result = subprocess.run([plutil, "-lint", "--", str(copy)], cwd=tmp_path,
                                    capture_output=True, text=True, timeout=5, check=False)
            assert result.returncode == 0, result.stdout + result.stderr
            sides.append(_plist_side(profile, copy, sandbox))
    blue, green = sides
    validate_sq_generation_isolation(blue, green, require_paths=True)
    for key, code in ((CACHE, "SQ_CACHE_PATH_COLLISION"), (HEALTH, "SQ_CHECKPOINT_PATH_COLLISION")):
        env = {**green.effective.env_dict(), key: blue.effective.env_dict()[key]}
        colliding = replace(green, effective=merge_bridge_env(profile=profile, generation_env=env, common_env=None))
        with pytest.raises(PairInvariantError, match=code):
            validate_sq_generation_isolation(blue, colliding, require_paths=True)


def test_cleanup_and_legacy_mirror_preserve_v2_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    donor = make_donor(tmp_path, False)
    cache, health = generation_paths(donor)
    monkeypatch.setenv(CACHE, str(cache))
    monkeypatch.setenv(HEALTH, str(health))
    before = snapshot_files(donor.state)
    probes = SystemProbes(lambda _: 42, lambda _pid, _prefixes: {"BRIDGE_QUARANTINE_V2_ENABLED": "false"},
                          lambda generation_paths, _own: (), lambda _parts, _own: (), lambda _: None)
    monkeypatch.setattr(shared_state_gate, "default_system_probes", lambda: probes)
    port = tmp_path / "port.txt"
    port.write_text("19882\n")
    args = ["--port-file", str(port), "--session-id", "test", "--actor", "test", "--ttl-s", "60",
            "--quiet-window-s", "0.01", "--lock-wait-s", "0", "--lock-poll-s", "0.01", "--backup-dir"]
    ledger, journal = tmp_path / "ledger-v2.json", tmp_path / "journal.jsonl"
    ledger.write_text('{"schema_version":2,"meta":{},"records":{}}')
    journal.write_bytes(b'{"ts":1}\n{"ts":2}\n')
    assert shared_state_cleanup.main(["fp08-quarantine-v2", "--quarantine-dir", str(tmp_path),
                                      "--sentinel-ts", "1", *args, str(tmp_path / "fp08")]) == 0
    assert journal.read_bytes() == b'{"ts":2}\n' and snapshot_files(donor.state) == before

    catalog = tmp_path / "catalog.lock.json"
    catalog.write_text(json.dumps({"schema": "catalog-lock/1", "compiler_version": 1,
                                  "fleet_sha256": "a" * 64, "inputs": {}, "models": {}}))
    schema = ROOT / "providers.d/_schema/catalog-lock.schema.json"
    assert shared_state_cleanup.main(["fp09-catalog-lock", "--catalog-lock", str(catalog), "--schema-path", str(schema),
                                      "--adr-ref", "test", "--sq-checkpoint-ref", str(health),
                                      *args, str(tmp_path / "fp09")]) == 0
    assert str(health) in catalog.read_text() and snapshot_files(donor.state) == before
    with pytest.raises(BridgeEnvError, match="QUARANTINE_V2_FILE_WRITER_FORBIDDEN"):
        validate_quarantine_v2_binding({CACHE: str(cache), HEALTH: str(health), "BRIDGE_QUARANTINE_V2_ENABLED": "true"})
    mirror_quarantine("limited|route", {"state": "QUARANTINE", "quarantine_until": NOW + 60}, NOW, "shadow")
    assert snapshot_files(donor.state) == before and read_cooldowns(cache) == QUOTAS
