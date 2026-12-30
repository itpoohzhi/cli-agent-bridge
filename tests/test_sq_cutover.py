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
from core.sq_bundle_store import BundleCommitError, BundleState, CommitStatus, HealthBundleStore
from core.sq_checkpoint import CheckpointEntry, CheckpointEnvelope, HealthCheckpointStore
from core.sq_mirror_fsm import FENCE_KEY, TOMBSTONES_KEY, Records, stamp_record
from core.sq_seed import PresenceStatus, _archive_key, archive_superseded, read_cooldowns, restore_superseded, seed_from_v1  # pyright: ignore[reportPrivateUsage]
from core.sq_types import HealthState, PairKey
from deploy.generation_invariants import GenerationPairSide, PairInvariantError, validate_sq_generation_isolation
from deploy.phase1_preparation import prepare_phase1
from deploy.rollout_model import Generation
from deploy.sq_cutover import CutoverError, CutoverPhase, PreparedCutover, commit_cutover, prepare_cutover, reverse_cutover
from scripts import shared_state_cleanup
from tests.sq_test_support import sq_isolation as sq_isolation

pytestmark = pytest.mark.usefixtures("sq_isolation")
ROOT = Path(__file__).resolve().parents[1]
CACHE, HEALTH = "BRIDGE_QUOTA_CACHE_PATH", "BRIDGE_SQ_CHECKPOINT_PATH"
NOW, EPOCH, BAN_UNTIL, TIMING_LIMIT_S = 1_800_000_000.0, 7, 1_800_001_200.0, 5.0
PAIR = PairKey("banned", "route")
QUOTAS: Records = {"limited@route": {"expires_at": NOW + 7200, "reason": "quota"}}
BANS: Records = {"banned@route": {**stamp_record(("donor", EPOCH, 2)), "expires_at": BAN_UNTIL, "reason": "sliding_quarantine"}}
CLEARS: Records = {"cleared@route": stamp_record(("donor", EPOCH, 3))}
def make_generation(root: Path, colour: str, *, legacy: bool = False) -> Generation:
    state, adm = root / "hub" / colour, root / "hub" / colour / "admission"
    names = ("sq-quota.json", "sq-checkpoint.json") if legacy else ("cooldowns.v2.json", "health.v2.json")
    return Generation(colour, 19882 if colour == "blue" else 19883, state, root / f"{colour}.plist", root / f"{colour}-release", state / "workspace", 300, quota_cache_path=adm / names[0], sq_checkpoint_path=adm / names[1])
def generation_paths(item: Generation) -> tuple[Path, Path]:
    cache, health = item.quota_cache_path, item.sq_checkpoint_path
    assert cache is not None and health is not None
    return cache, health
def _write_v2(item: Generation, epoch: int, boot: str, entries: tuple[CheckpointEntry, ...], mirror_entries: Records, tombstones: Records, quotas: Records | None, fence_epoch: int, *, ts: float = NOW) -> tuple[Path, Path]:
    cache, health = generation_paths(item)
    cache.parent.mkdir(parents=True, exist_ok=True)
    if quotas is not None:
        cache.write_text(json.dumps(quotas))
    state = BundleState("hub", item.label, epoch, boot, 0, CheckpointEnvelope(boot, epoch, ts, entries), mirror_entries, tombstones, fence_epoch)
    assert HealthBundleStore(health).save_atomic(state) is CommitStatus.COMMITTED
    return cache, health
def make_donor(root: Path, legacy: bool) -> Generation:
    donor, entry = make_generation(root, "blue", legacy=legacy), CheckpointEntry(PAIR, HealthState.QUARANTINED, 1, BAN_UNTIL, 0.0, EPOCH, 2, quarantine_started_at_s=NOW)
    cache, health = generation_paths(donor)
    if legacy:
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({**QUOTAS, **BANS, TOMBSTONES_KEY: CLEARS, FENCE_KEY: {"epoch": EPOCH - 1}}))
        assert HealthCheckpointStore(health).save(CheckpointEnvelope("donor", EPOCH, NOW, (entry,)))
    else:
        _ = _write_v2(donor, EPOCH, "donor", (entry,), BANS, CLEARS, QUOTAS, EPOCH - 1)
    return donor
def snapshot_files(directory: Path) -> dict[Path, tuple[int, int, int, bytes]]:
    return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_ctime_ns, p.read_bytes()) for p in directory.rglob("*") if p.is_file()}
def _load_bundle(item: Generation) -> BundleState:
    state = HealthBundleStore(generation_paths(item)[1]).load(NOW)
    assert state is not None
    return state
def _run_cut(donor: Generation, candidate: Generation) -> tuple[PreparedCutover, BundleState]:
    published: list[Generation] = []
    prepared = prepare_cutover(donor, candidate, now_s=NOW)
    assert commit_cutover(prepared, lambda: _load_bundle(candidate), published.append, now_s=NOW) is CutoverPhase.CUT
    assert published == [candidate]
    return prepared, _load_bundle(candidate)
def _assert_timing(started: float, scenario: str) -> None:
    assert (elapsed := time.monotonic() - started) < TIMING_LIMIT_S, f"{scenario}: {elapsed:.3f}s >= {TIMING_LIMIT_S:.1f}s"
def read_back_candidate(item: Generation) -> BundleState:
    state = _load_bundle(item)
    assert (state.epoch, state.boot_id, state.fence_epoch) == (EPOCH, "donor", EPOCH - 1)
    assert (state.mirror_entries, state.mirror_tombstones, read_cooldowns(generation_paths(item)[0])) == (BANS, CLEARS, QUOTAS)
    entry, = state.checkpoint.records
    assert (entry.pair, entry.state, entry.quarantine_until_s) == (PAIR, HealthState.QUARANTINED, BAN_UNTIL)
    return state
def _fault_preparation(monkeypatch: pytest.MonkeyPatch, donor: Generation, candidate: Generation, status: CommitStatus) -> None:
    _, health = generation_paths(candidate)
    before_replace = status is CommitStatus.ABORTED_BEFORE_REPLACE
    def refuse_replace(store: HealthBundleStore, _source: Path, destination: Path) -> None:
        assert store.path == destination == health and not health.exists()
        raise OSError(errno.EIO, "injected bundle replace failure")
    def refuse_dir_fsync(store: HealthBundleStore, directory: Path) -> None:
        assert store.path == health and directory == health.parent and health.is_file()
        raise OSError(errno.EIO, "injected directory fsync failure")
    with monkeypatch.context() as fault:
        fault.setattr(HealthBundleStore, "_replace" if before_replace else "_fsync_dir", refuse_replace if before_replace else refuse_dir_fsync)
        with pytest.raises(CutoverError, match="SQ preparation failed") as raised:
            _ = prepare_cutover(donor, candidate, now_s=NOW)
    error = raised.value.__cause__
    assert isinstance(error, BundleCommitError) and error.status is status and error.path == health
    assert isinstance(error.__cause__, OSError) and error.__cause__.errno == errno.EIO
    assert health.exists() is (not before_replace) and Path(f"{health}.cutover").read_bytes() == b'{"phase":"PREPARE"}'
    if not before_replace:
        _ = read_back_candidate(candidate)

@pytest.mark.parametrize("cycle", range(25))
@pytest.mark.parametrize("legacy", [True, False], ids=["v1-donor", "v2-donor"])
@pytest.mark.parametrize("status", [CommitStatus.ABORTED_BEFORE_REPLACE, CommitStatus.COMMIT_UNKNOWN])
def test_round_trip_fault_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cycle: int, legacy: bool, status: CommitStatus) -> None:
    root, published = tmp_path / str(cycle), list[Generation]()
    donor, candidate = make_donor(root, legacy), make_generation(root, "green")
    original, started = snapshot_files(donor.state), time.monotonic()
    _fault_preparation(monkeypatch, donor, candidate, status)
    assert snapshot_files(donor.state) == original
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
    assert published == [candidate, donor] and prepared.marker_path.read_bytes() == b'{"phase":"ROLLED_BACK"}'
    with pytest.raises(CutoverError, match="superseded SQ marker"):
        _ = commit_cutover(prepared, lambda: pytest.fail("rolled-back ingress probed"), published.append)
    unchanged, after = {p: v for p, v in candidate_files.items() if ".cutover" not in p.name}, snapshot_files(candidate.state / "admission")
    assert {p: after[p] for p in unchanged} == unchanged and snapshot_files(donor.state) == original
    assert time.monotonic() - started <= 10.0

def _plist_side(profile: BridgeProfileName, path: Path, root: Path) -> GenerationPairSide:
    plist = cast(dict[str, object], plistlib.loads(path.read_bytes()))
    env, working = cast(dict[str, str], plist["EnvironmentVariables"]), str(plist["WorkingDirectory"])
    expected = root / "home/work/bridge-generations/state" / profile / path.stem.rsplit(".", 1)[-1] / "admission"
    assert (Path(env[CACHE]), Path(env[HEALTH])) == (expected / "cooldowns.v2.json", expected / "health.v2.json")
    workspace = env["BRIDGE_WORKSPACE" if profile == "hub" else "AGY_BRIDGE_WORKSPACE"]
    state = env.get("BRIDGE_STATE_DIR", workspace)
    return GenerationPairSide(str(plist["Label"]), profile, working, working, workspace, state, (state, workspace), merge_bridge_env(profile=profile, generation_env=env, common_env=None))
@pytest.mark.parametrize("profile", ["hub", "agy"])
def test_real_generation_plist_renders(tmp_path: Path, profile: BridgeProfileName) -> None:
    plutil = shutil.which("plutil")
    if plutil is None:
        pytest.skip("plutil is unavailable")
    sandbox, sides = tmp_path / "render", list[GenerationPairSide]()
    for item in prepare_phase1(sandbox_root=sandbox, home=tmp_path / "protected-home").planned_files:
        if item.profile == profile and item.kind == "plist":
            copy = tmp_path / item.target.name
            copy.write_bytes(item.content)
            res = subprocess.run([plutil, "-lint", "--", str(copy)], cwd=tmp_path, capture_output=True, text=True, timeout=5, check=False)
            assert res.returncode == 0, res.stdout + res.stderr
            sides.append(_plist_side(profile, copy, sandbox))
    blue, green = sides
    validate_sq_generation_isolation(blue, green, require_paths=True)
    for key, code in ((CACHE, "SQ_CACHE_PATH_COLLISION"), (HEALTH, "SQ_CHECKPOINT_PATH_COLLISION")):
        env = {**green.effective.env_dict(), key: blue.effective.env_dict()[key]}
        with pytest.raises(PairInvariantError, match=code):
            validate_sq_generation_isolation(blue, replace(green, effective=merge_bridge_env(profile=profile, generation_env=env, common_env=None)), require_paths=True)
def test_cleanup_and_legacy_mirror_preserve_v2_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    donor = make_donor(tmp_path, False)
    cache, health = generation_paths(donor)
    monkeypatch.setenv(CACHE, str(cache))
    monkeypatch.setenv(HEALTH, str(health))
    before, port = snapshot_files(donor.state), tmp_path / "port.txt"
    probes = shared_state_gate.SystemProbes(lambda _: 42, lambda _pid, _prefixes: {"BRIDGE_QUARANTINE_V2_ENABLED": "false"}, lambda generation_paths, _own: (), lambda _parts, _own: (), lambda _: None)
    monkeypatch.setattr(shared_state_gate, "default_system_probes", lambda: probes)
    port.write_text("19882\n")
    args = ["--port-file", str(port), "--session-id", "test", "--actor", "test", "--ttl-s", "60", "--quiet-window-s", "0.01", "--lock-wait-s", "0", "--lock-poll-s", "0.01", "--backup-dir"]
    ledger, journal = tmp_path / "ledger-v2.json", tmp_path / "journal.jsonl"
    ledger.write_text('{"schema_version":2,"meta":{},"records":{}}')
    journal.write_bytes(b'{"ts":1}\n{"ts":2}\n')
    assert shared_state_cleanup.main(["fp08-quarantine-v2", "--quarantine-dir", str(tmp_path), "--sentinel-ts", "1", *args, str(tmp_path / "fp08")]) == 0
    assert journal.read_bytes() == b'{"ts":2}\n' and snapshot_files(donor.state) == before
    catalog, schema = tmp_path / "catalog.lock.json", ROOT / "providers.d/_schema/catalog-lock.schema.json"
    catalog.write_text(json.dumps({"schema": "catalog-lock/1", "compiler_version": 1, "fleet_sha256": "a" * 64, "inputs": {}, "models": {}}))
    assert shared_state_cleanup.main(["fp09-catalog-lock", "--catalog-lock", str(catalog), "--schema-path", str(schema), "--adr-ref", "test", "--sq-checkpoint-ref", str(health), *args, str(tmp_path / "fp09")]) == 0
    assert str(health) in catalog.read_text() and snapshot_files(donor.state) == before
    with pytest.raises(BridgeEnvError, match="QUARANTINE_V2_FILE_WRITER_FORBIDDEN"):
        validate_quarantine_v2_binding({CACHE: str(cache), HEALTH: str(health), "BRIDGE_QUARANTINE_V2_ENABLED": "true"})
    mirror_quarantine("limited|route", {"state": "QUARANTINE", "quarantine_until": NOW + 60}, NOW, "shadow")
    assert snapshot_files(donor.state) == before and read_cooldowns(cache) == QUOTAS
@pytest.mark.parametrize("donor_state,cand_state,until", [pytest.param(HealthState.LIVE, HealthState.QUARANTINED, 0.0, id="live-over-quarantined"), pytest.param(HealthState.QUARANTINED, HealthState.LIVE, BAN_UNTIL, id="quarantined-over-live")])
def test_cutover_state_precedence(tmp_path: Path, donor_state: HealthState, cand_state: HealthState, until: float) -> None:
    """Свежий статус донора (включая инцидент 04:44:32Z и обратный случай) вытесняет старый статус кандидата."""
    donor, candidate = make_generation(tmp_path, "blue"), make_generation(tmp_path, "green")
    dq, cq = donor_state is HealthState.QUARANTINED, cand_state is HealthState.QUARANTINED
    d_entry = CheckpointEntry(PAIR, donor_state, int(dq), until, NOW, EPOCH, 5, quarantine_started_at_s=NOW if dq else 0.0)
    c_entry = CheckpointEntry(PAIR, cand_state, int(cq), BAN_UNTIL if cq else 0.0, 0.0, EPOCH - 1, 2, quarantine_started_at_s=NOW - 3660 if cq else 0.0)
    c_bans: Records = {"banned@route": {**stamp_record(("old", EPOCH - 1, 2)), "expires_at": BAN_UNTIL, "reason": "sq"}} if cq else {}
    _ = _write_v2(donor, EPOCH, "donor-p", (d_entry,), BANS if dq else {}, CLEARS, QUOTAS, EPOCH - 1)
    _ = _write_v2(candidate, EPOCH - 1, "cand-old", (c_entry,), c_bans, {}, {}, EPOCH - 2, ts=NOW - 3600)
    started = time.monotonic()
    _, state = _run_cut(donor, candidate)
    _assert_timing(started, f"{donor_state.value}_over_{cand_state.value}")
    entry, = state.checkpoint.records
    assert (state.epoch, entry.state, entry.quarantine_until_s) == (EPOCH, donor_state, until)
    assert state.mirror_entries == (BANS if dq else {}) and state.mirror_tombstones == CLEARS
def test_cutover_preserves_active_and_expired_deadlines(tmp_path: Path) -> None:
    """Действующие и истёкшие абсолютные сроки SQ сохраняются без автосброса."""
    donor, candidate = make_generation(tmp_path, "blue"), make_generation(tmp_path, "green")
    deadlines: Records = {"active_q@route": {"expires_at": NOW + 600, "quarantine_until_s": NOW + 600, "reason": "sq"}, "expired_q@route": {"expires_at": NOW - 600, "quarantine_until_s": NOW - 600, "reason": "sq"}, "active_p@route": {"expires_at": NOW + 300, "penalized_until": NOW + 300, "reason": "penalty"}, "expired_p@route": {"expires_at": NOW - 300, "penalized_until": NOW - 300, "reason": "penalty"}, "active_e@route": {"expires_at": NOW + 900, "reason": "quota"}, "expired_e@route": {"expires_at": NOW - 900, "reason": "quota"}}
    active = CheckpointEntry(PairKey("active", "route"), HealthState.QUARANTINED, 1, NOW + 1200, NOW, EPOCH, 1, quarantine_started_at_s=NOW - 30)
    expired = CheckpointEntry(PairKey("expired", "route"), HealthState.QUARANTINED, 1, NOW - 60, NOW, EPOCH, 2, quarantine_started_at_s=NOW - 120)
    _ = _write_v2(donor, EPOCH, "donor-dl", (active, expired), BANS, {}, deadlines, EPOCH - 1)
    started = time.monotonic()
    _, state = _run_cut(donor, candidate)
    _assert_timing(started, "preserve_deadlines")
    assert read_cooldowns(generation_paths(candidate)[0]) == deadlines
    assert [(e.pair.model_id, e.state, e.quarantine_until_s) for e in state.checkpoint.records] == [("active", HealthState.QUARANTINED, NOW + 1200), ("expired", HealthState.QUARANTINED, NOW - 60)]
def test_cutover_absent_optional_and_corrupt_donor(tmp_path: Path) -> None:
    """Отсутствие optional квот допустимо; повреждённый JSON и ABSENT_REQUIRED дают fail-closed."""
    d_opt, c_opt = make_generation(tmp_path / "opt", "blue"), make_generation(tmp_path / "opt", "green")
    entry = CheckpointEntry(PAIR, HealthState.LIVE, 0, 0.0, NOW, EPOCH, 1, quarantine_started_at_s=0.0)
    d_cache, d_health = _write_v2(d_opt, EPOCH, "donor-opt", (entry,), {}, {}, None, EPOCH - 1)
    c_cache, c_health = generation_paths(c_opt)
    started = time.monotonic()
    receipt = seed_from_v1(d_cache, c_cache, c_health, now_s=NOW, donor_checkpoint_path=d_health)
    assert receipt.cooldowns_presence is PresenceStatus.ABSENT_OPTIONAL and receipt.imported_cooldowns == 0
    _ = _run_cut(d_opt, make_generation(tmp_path / "opt-cut", "green"))
    _assert_timing(started, "absent_optional_donor")
    for kind in ("bad-cache", "bad-health", "missing-health"):
        donor, cand = make_donor(tmp_path / kind, False), make_generation(tmp_path / kind, "green")
        cache, health = generation_paths(donor)
        if kind == "missing-health":
            health.unlink()
        else:
            (cache if kind == "bad-cache" else health).write_text("{broken")
        before, t0 = snapshot_files(donor.state), time.monotonic()
        with pytest.raises(CutoverError, match="SQ preparation failed") as raised:
            _ = prepare_cutover(donor, cand, now_s=NOW)
        _assert_timing(t0, kind)
        assert not generation_paths(cand)[1].exists() and snapshot_files(donor.state) == before
        assert kind != "missing-health" or "ABSENT_REQUIRED" in str(raised.value.__cause__)
def test_cutover_superseded_archive_and_rollbacks(tmp_path: Path) -> None:
    """Архивация .superseded.<ts>, pre-publish восстановление и post-write откат от нового LIVE."""
    donor, cand = make_donor(tmp_path, False), make_generation(tmp_path, "green")
    old_q = CheckpointEntry(PAIR, HealthState.QUARANTINED, 1, NOW + 60, 0.0, EPOCH - 1, 1, quarantine_started_at_s=NOW - 660)
    c_cache, c_health = _write_v2(cand, EPOCH - 1, "cand-prev", (old_q,), {}, {}, {"old@route": {"expires_at": NOW + 300, "reason": "old"}}, EPOCH - 2, ts=NOW - 600)
    old_h, old_c, published, started = c_health.read_bytes(), c_cache.read_bytes(), list[Generation](), time.monotonic()
    _ = prepare_cutover(donor, cand, now_s=NOW)
    assert c_health.with_name(f"{c_health.name}.superseded.{int(NOW)}").read_bytes() == old_h
    assert c_cache.with_name(f"{c_cache.name}.superseded.{int(NOW)}").read_bytes() == old_c
    assert reverse_cutover(donor, cand, publish_fn=published.append, restore_pre_publish=True, now_s=NOW) == donor
    _assert_timing(started, "pre_publish_rollback")
    assert published == [donor] and c_health.read_bytes() == old_h and c_cache.read_bytes() == old_c
    live = CheckpointEntry(PAIR, HealthState.LIVE, 0, 0.0, NOW, EPOCH + 1, 4, quarantine_started_at_s=0.0)
    cand_q: Records = {"limited@route": {"expires_at": NOW + 7200, "reason": "old"}, "fresh@route": {"expires_at": NOW + 9000, "reason": "fresh"}}
    donor_q: Records = {"limited@route": {"expires_at": NOW + 12000, "reason": "longer"}, "donor_keep@route": {"expires_at": NOW + 5000, "reason": "keep"}}
    _ = _write_v2(cand, EPOCH + 1, "cand-live", (live,), {}, CLEARS, cand_q, EPOCH)
    d_cache, d_health = generation_paths(donor)
    d_cache.write_text(json.dumps(donor_q))
    t0 = time.monotonic()
    assert reverse_cutover(donor, cand, publish_fn=published.append, sync_post_publish_quotas=True, now_s=NOW) == donor
    _assert_timing(t0, "post_write_rollback")
    assert _load_bundle(donor).epoch == EPOCH + 1 and _load_bundle(donor).checkpoint.records[0].state is HealthState.LIVE
    assert read_cooldowns(d_cache) == {**donor_q, "fresh@route": cand_q["fresh@route"]}
    newer = CheckpointEntry(PAIR, HealthState.QUARANTINED, 1, BAN_UNTIL + 600, NOW, EPOCH + 2, 9, quarantine_started_at_s=NOW)
    _ = _write_v2(donor, EPOCH + 2, "donor-newer", (newer,), BANS, {}, {"after@route": {"expires_at": NOW + 15000, "reason": "after"}}, EPOCH + 1)
    saved_h, saved_c, t1 = d_health.read_bytes(), d_cache.read_bytes(), time.monotonic()
    assert reverse_cutover(donor, cand, sync_post_publish_quotas=True, now_s=NOW) == donor
    _assert_timing(t1, "post_write_rollback_newer_donor_kept")
    assert d_health.read_bytes() == saved_h and d_cache.read_bytes() == saved_c
def test_archive_backward_clock_skew(tmp_path: Path) -> None:
    """При обратном скачке часов новый архив получает строго больший ключ и выбирается при откате."""
    target = tmp_path / "health.v2.json"
    target.write_bytes(b"v1")
    first = archive_superseded(target, ts=NOW + 1)
    target.write_bytes(b"v2")
    second = archive_superseded(target, ts=NOW)
    assert first is not None and second is not None and _archive_key(second) > _archive_key(first)
    target.write_bytes(b"v3")
    assert restore_superseded(target) == second and target.read_bytes() == b"v2"
def test_paired_rollback_keeps_unarchived_cooldowns(tmp_path: Path) -> None:
    """Откат операции B (архив только health) не возвращает cooldowns к архиву операции A."""
    donor_a, cand = make_donor(tmp_path, False), make_generation(tmp_path, "green")
    old_q = CheckpointEntry(PAIR, HealthState.QUARANTINED, 1, NOW + 60, 0.0, EPOCH - 1, 1, quarantine_started_at_s=NOW - 660)
    c_cache, c_health = _write_v2(cand, EPOCH - 1, "cand-a", (old_q,), {}, {}, {"old@route": {"expires_at": NOW + 300, "reason": "old"}}, EPOCH - 2, ts=NOW - 600)
    _ = prepare_cutover(donor_a, cand, now_s=NOW)
    c_b: Records = {"fresh@route": {"expires_at": NOW + 9000, "reason": "fresh"}}
    c_b_bytes, donor_b = json.dumps(c_b, sort_keys=True, allow_nan=False).encode(), make_generation(tmp_path / "b", "blue")
    _ = _write_v2(donor_b, EPOCH + 2, "donor-b", (CheckpointEntry(PAIR, HealthState.LIVE, 0, 0.0, NOW + 10, EPOCH + 2, 2, quarantine_started_at_s=0.0),), {}, {}, {}, EPOCH + 1, ts=NOW + 10)
    _ = _write_v2(cand, EPOCH + 1, "cand-b", (CheckpointEntry(PAIR, HealthState.LIVE, 0, 0.0, NOW + 10, EPOCH + 1, 1, quarantine_started_at_s=0.0),), {}, {}, c_b, EPOCH, ts=NOW + 10)
    c_cache.write_bytes(c_b_bytes)
    h_b = c_health.read_bytes()
    _ = prepare_cutover(donor_b, cand, now_s=NOW + 10)
    assert c_health.with_name(f"{c_health.name}.superseded.{int(NOW + 10)}").read_bytes() == h_b and not c_cache.with_name(f"{c_cache.name}.superseded.{int(NOW + 10)}").exists()
    assert reverse_cutover(donor_b, cand, restore_pre_publish=True, now_s=NOW + 10) == donor_b
    assert c_health.read_bytes() == h_b and c_cache.read_bytes() == c_b_bytes
