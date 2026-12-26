"""Изоляция blue/green поколений SQ: падение кандидата не трогает файлы и эпоху живого.

Кандидат исполняется отдельным процессом и гибнет через `os._exit(137)`;
все пути лежат в `tmp_path`, сеть и общий кэш хоста не используются.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from sq_test_support import SqPaths, sq_isolation as sq_isolation

from core.bridge_config_domain import merge_bridge_env
from core.bridge_env_schema import (
    GENERATION_ONLY_KEYS,
    BridgeEnvError,
    BridgeProfileName,
    ParsedCommonEnv,
    _is_allowed_key,  # pyright: ignore[reportPrivateUsage]
    parse_common_env,
)
from core.sq_cache_lock import CacheLockError
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_types import Outcome, PairKey
from deploy.generation_invariants import GenerationPairSide, PairInvariantError, validate_generation_pair

ROOT = Path(__file__).resolve().parents[1]
PROFILES: tuple[BridgeProfileName, ...] = ("hub", "agy")
CACHE_KEY, CHECKPOINT_KEY = "BRIDGE_QUOTA_CACHE_PATH", "BRIDGE_SQ_CHECKPOINT_PATH"
BANNED = PairKey("model-banned", "route")
HEALTHY = PairKey("model-healthy", "route")
ENV_REJECTED, CRASHED = 3, 137
CANDIDATE = """
import os, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from core.bridge_env_schema import BridgeEnvError, parse_common_env
from core.sq_composition import SlidingQuarantineRuntime
try:
    common = parse_common_env(Path(sys.argv[2]).read_bytes(), profile=sys.argv[3])
except BridgeEnvError:
    os._exit(3)
os.environ.update(common.as_dict())
if not SlidingQuarantineRuntime().is_enabled():
    os._exit(4)
os._exit(137)
"""


@dataclass(frozen=True)
class Generation:
    cache: Path
    checkpoint: Path

    def runtime(self) -> SlidingQuarantineRuntime:
        return SlidingQuarantineRuntime(cache_path=self.cache, checkpoint_path=self.checkpoint)

    def files(self) -> tuple[bytes, bytes]:
        return self.cache.read_bytes(), self.checkpoint.read_bytes()


def _generation(root: Path) -> Generation:
    root.mkdir()
    return Generation(root / "sq-quota.json", root / "sq-checkpoint.json")


@pytest.fixture
def live(sq_isolation: SqPaths, tmp_path: Path) -> Iterator[tuple[Generation, SlidingQuarantineRuntime]]:
    """Живое поколение с одной карантинной парой, уже записанной на диск."""
    sq_isolation.dynamic_config.write_text(json.dumps({
        "BRIDGE_SLIDING_QUARANTINE_ENABLED": True,
        "sliding_quarantine": {"failure_threshold": 1, "file_lock_timeout_s": 0.05, "file_lock_poll_s": 0.01},
    }), encoding="utf-8")
    generation = _generation(tmp_path / "blue")
    runtime = generation.runtime()
    runtime.record_outcome(BANNED, Outcome.FAIL_429, retry_after_s=3600.0)
    try:
        yield generation, runtime
    finally:
        runtime.stop()


def _crash_candidate(tmp_path: Path, profile: BridgeProfileName, common: dict[str, str],
                     own: Generation) -> int:
    """Собственные пути кандидата идут из plist; общий env перекрывает их, только если схема пустит."""
    common_file = tmp_path / "common.env"
    common_file.write_text("".join(f"{k}={json.dumps(v)}\n" for k, v in common.items()), encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home"),
        "BRIDGE_DYNAMIC_CONFIG_PATH": os.environ["BRIDGE_DYNAMIC_CONFIG_PATH"],
        CACHE_KEY: str(own.cache), CHECKPOINT_KEY: str(own.checkpoint),
    }
    command = [sys.executable, "-I", "-c", CANDIDATE, str(ROOT), str(common_file), profile]
    return subprocess.run(command, env=env, cwd=tmp_path, timeout=25, check=False).returncode


def _assert_live_untouched(generation: Generation, runtime: SlidingQuarantineRuntime,
                           stamp: object, files: tuple[bytes, bytes]) -> None:
    assert runtime.epoch_owner.current() == stamp
    assert generation.files() == files, "кандидат изменил файлы живого поколения"


def test_b1_b2_b3_isolated_candidate_crash_leaves_live_generation(
    live: tuple[Generation, SlidingQuarantineRuntime], tmp_path: Path,
) -> None:
    generation, runtime = live
    stamp, files = runtime.epoch_owner.current(), generation.files()
    candidate = _generation(tmp_path / "green")

    assert _crash_candidate(tmp_path, "hub", {}, candidate) == CRASHED
    assert candidate.checkpoint.exists(), "кандидат обязан был дойти до restore()"
    _assert_live_untouched(generation, runtime, stamp, files)

    assert runtime.effects.flush(time.time(), force=True)
    assert not runtime.decide_route(BANNED.model_id, BANNED.transport_id).allow
    assert runtime.decide_route(HEALTHY.model_id, HEALTHY.transport_id).allow
    runtime.record_outcome(HEALTHY, Outcome.FAIL_429, retry_after_s=3600.0)
    assert runtime.effects.flush(time.time(), force=True)
    assert generation.files() != files, "живое поколение обязано продолжать писать"


@pytest.mark.parametrize("profile", PROFILES)
def test_b1_b2_candidate_with_shared_common_env_cannot_touch_live_files(
    live: tuple[Generation, SlidingQuarantineRuntime], tmp_path: Path, profile: BridgeProfileName,
) -> None:
    generation, runtime = live
    stamp, files = runtime.epoch_owner.current(), generation.files()
    shared = {CACHE_KEY: str(generation.cache), CHECKPOINT_KEY: str(generation.checkpoint)}

    code = _crash_candidate(tmp_path, profile, shared, _generation(tmp_path / "green"))

    assert code in (ENV_REJECTED, CRASHED), f"кандидат упал по посторонней причине: {code}"
    _assert_live_untouched(generation, runtime, stamp, files)


def test_ac4_failed_restore_does_not_advance_epoch_on_disk(
    live: tuple[Generation, SlidingQuarantineRuntime],
) -> None:
    """Зеркало читается, но не публикуется (каталог read-only): restore() обязан не оставить следов."""
    generation, _ = live
    files = generation.files()
    restarted = generation.runtime()
    mirror_dir = generation.cache.parent / "mirror-ro"
    mirror_dir.mkdir()
    readonly_cache = mirror_dir / "sq-quota.json"
    readonly_cache.write_bytes(files[0])
    Path(f"{readonly_cache}.lock").touch(mode=0o600)
    restarted.mirror.cache_path = readonly_cache
    mirror_dir.chmod(0o500)
    try:
        with pytest.raises((CacheLockError, RuntimeError)):
            restarted.is_enabled()
    finally:
        mirror_dir.chmod(0o700)

    assert generation.checkpoint.read_bytes() == files[1], "неудачный restore() продвинул эпоху на диске"
    assert readonly_cache.read_bytes() == files[0]


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("key", (CACHE_KEY, CHECKPOINT_KEY))
def test_b5_common_env_rejects_sq_storage_paths(profile: BridgeProfileName, key: str) -> None:
    assert key in GENERATION_ONLY_KEYS
    assert not _is_allowed_key(key, profile)
    with pytest.raises(BridgeEnvError) as refused:
        parse_common_env(f'{key}="/srv/shared/sq.json"\n'.encode(), profile=profile)
    assert refused.value.code == "GENERATION_ONLY_KEY"


def _side(profile: BridgeProfileName, color: str, cache: str, checkpoint: str) -> GenerationPairSide:
    """Всё различно по поколениям, кроме явно переданных SQ-путей (как в plist, вне `writes`)."""
    base = f"/srv/bridge/{color}"
    common = ParsedCommonEnv(entries=(
        ("BRIDGE_DURABLE_RETRY_LEDGER", "false"),
        ("BRIDGE_OPERATION_LEDGER_PATH", "/srv/bridge/_shared/ledger.sqlite3"),
    ), sha256="a" * 64)
    effective = merge_bridge_env(
        profile=profile, common_env=common, common_env_path="/srv/bridge/_shared/common.env",
        generation_env={"BRIDGE_COMMON_ENV_FILE": "/srv/bridge/_shared/common.env",
                        CACHE_KEY: cache, CHECKPOINT_KEY: checkpoint},
    )
    return GenerationPairSide(
        label=f"{profile}-{color}", profile=profile, release=f"{base}/release", working_dir=f"{base}/work",
        workspace=f"{base}/workspace", state_dir=f"{base}/state",
        writes=(f"{base}/state", f"{base}/workspace", f"{base}/work"), effective=effective,
    )


BLUE_SQ = ("/srv/bridge/blue-sq/quota.json", "/srv/bridge/blue-ck/checkpoint.json")


@pytest.mark.parametrize("profile", PROFILES)
def test_b5_pair_with_distinct_sq_paths_is_valid(profile: BridgeProfileName) -> None:
    green = ("/srv/bridge/green-sq/quota.json", "/srv/bridge/green-ck/checkpoint.json")
    validate_generation_pair(_side(profile, "blue", *BLUE_SQ), _side(profile, "green", *green))


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(("cache", "checkpoint"), (
    (BLUE_SQ[0], "/srv/bridge/green-ck/checkpoint.json"),
    ("/srv/bridge/green-sq/quota.json", BLUE_SQ[1]),
    ("/srv/bridge/blue-sq/other.json", "/srv/bridge/green-ck/checkpoint.json"),
    ("/srv/bridge/green-sq/quota.json", "/srv/bridge/blue-ck/other.json"),
    ("/srv/bridge/green-sq/../blue-sq/quota.json", "/srv/bridge/green-ck/checkpoint.json"),
    ("/srv/bridge/green-sq/quota.json", BLUE_SQ[0]),
), ids=("same-cache", "same-checkpoint", "cache-parent", "checkpoint-parent", "dotdot-alias", "cross-alias"))
def test_b5_pair_with_shared_sq_storage_is_rejected(
    profile: BridgeProfileName, cache: str, checkpoint: str,
) -> None:
    with pytest.raises(PairInvariantError):
        validate_generation_pair(_side(profile, "blue", *BLUE_SQ), _side(profile, "green", cache, checkpoint))
