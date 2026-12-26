# pyright: strict
"""B-09: изоляция SQ в паре поколений и на копиях локальных hub plist."""

from __future__ import annotations

import json
import plistlib
import shutil
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import pytest

from core.bridge_config_domain import merge_bridge_env
from core.bridge_env_schema import GENERATION_ONLY_KEYS, BridgeEnvError, BridgeProfileName, parse_common_env
from deploy.generation_invariants import (
    GenerationPairSide,
    PairInvariantError,
    validate_generation_pair,
    validate_sq_generation_isolation,
)
from deploy.rollout_model import generation

CACHE = "BRIDGE_QUOTA_CACHE_PATH"
CHECKPOINT = "BRIDGE_SQ_CHECKPOINT_PATH"
SQ = "BRIDGE_SLIDING_QUARANTINE_ENABLED"
SHORT_SQ = "BRIDGE_SQ_ENABLED"
V2 = "BRIDGE_QUARANTINE_V2_ENABLED"
COMMON = "BRIDGE_COMMON_ENV_FILE"
LIVE_ROOT = Path.home() / "work" / "bridge-generations"
LIVE_PLISTS = tuple(LIVE_ROOT / f"com.user.dsh-hub-generation.{color}.plist" for color in ("blue", "green"))


def _common(root: Path) -> bytes:
    ledger = json.dumps(str(root / "ledger.sqlite3"))
    return f'BRIDGE_OPERATION_LEDGER_PATH={ledger}\nBRIDGE_DURABLE_RETRY_LEDGER="false"\n'.encode()


def _paths(root: Path, color: str, profile: BridgeProfileName = "hub") -> dict[str, str]:
    directory = root / "state" / profile / color / "admission"
    return {CACHE: str(directory / "cooldowns.v2.json"), CHECKPOINT: str(directory / "health.v2.json")}


def _side(
    root: Path, color: str, env: dict[str, str] | None = None, profile: BridgeProfileName = "hub",
) -> GenerationPairSide:
    base = root / profile / color
    shared = root / "shared" / profile
    common = str(shared / "common.env")
    effective = merge_bridge_env(
        profile=profile, common_env=parse_common_env(_common(shared), profile=profile),
        common_env_path=common,
        generation_env={COMMON: common, **(_paths(root, color, profile) if env is None else env)},
    )
    return GenerationPairSide(
        label=f"{profile}-{color}", profile=profile, release=str(base / "release"),
        working_dir=str(base / "work"), workspace=str(base / "workspace"),
        state_dir=str(root / "state" / profile / color), writes=(), effective=effective,
    )


def _reject(blue: GenerationPairSide, green: GenerationPairSide, code: str) -> None:
    with pytest.raises(PairInvariantError) as error:
        validate_generation_pair(blue, green)
    assert error.value.code == code


def _xml_fields(node: ET.Element) -> dict[str, ET.Element]:
    """Индексируем только имена. Значения читаются по явному списку полей."""
    entries = iter(node)
    return {key.text: value for key, value in zip(entries, entries, strict=True) if key.text is not None}


def _copy_hub(source: Path, common: Path, *, drop_keys: tuple[str, ...] = ()) -> GenerationPairSide:
    copy = common.parent / source.name
    shutil.copyfile(source, copy)
    fields = _xml_fields(ET.parse(copy).getroot()[0])
    raw = _xml_fields(fields["EnvironmentVariables"])
    assert COMMON in raw
    allowed = ("BRIDGE_PORT", "BRIDGE_STATE_DIR", "BRIDGE_WORKSPACE", CACHE, CHECKPOINT, SQ, SHORT_SQ, V2)
    env = {key: raw[key].text for key in allowed if key in raw}
    for key in drop_keys:
        env.pop(key, None)
    env[COMMON] = str(common)
    # В загрузчик попадает только очищенная копия с подменённым common.env.
    copy.write_bytes(plistlib.dumps({
        "Label": fields["Label"].text, "WorkingDirectory": fields["WorkingDirectory"].text,
        "ExitTimeOut": int(fields["ExitTimeOut"].text or ""),
        "ProgramArguments": [fields["ProgramArguments"][i].text for i in (0, 1)],
        "EnvironmentVariables": env,
    }))
    item = generation(copy)
    assert (item.quota_cache_path is None) == (CACHE in drop_keys)
    assert (item.sq_checkpoint_path is None) == (CHECKPOINT in drop_keys)
    assert item.effective is not None and item.effective.managed
    assert item.effective.common_env_path == str(common)
    return GenerationPairSide(
        label=item.label, profile="hub", release=str(item.release), working_dir=str(item.writes[2]),
        workspace=str(item.workspace), state_dir=str(item.state), writes=tuple(map(str, item.writes)),
        effective=item.effective,
    )


def _missing_plist() -> bool:
    try:
        for path in LIVE_PLISTS:
            path.stat()
    except FileNotFoundError:
        return True
    return False


def _make_common(tmp_path: Path) -> Path:
    common = tmp_path.resolve() / "common.env"
    common.write_bytes(_common(common.parent))
    common.chmod(0o600)
    return common


@pytest.mark.skipif(_missing_plist(), reason="local hub generation plist missing")
def test_live_plist_copies_enforce_isolated_sq_storage(tmp_path: Path) -> None:
    common = _make_common(tmp_path)
    blue, green = (_copy_hub(path, common, drop_keys=()) for path in LIVE_PLISTS)
    validate_generation_pair(blue, green)
    validate_sq_generation_isolation(blue, green, require_paths=True)


@pytest.mark.skipif(_missing_plist(), reason="local hub generation plist missing")
@pytest.mark.parametrize("drop_keys", [(CACHE,), (CHECKPOINT,), (CACHE, CHECKPOINT)], ids=["no-cache", "no-checkpoint", "no-both"])
def test_live_plist_copies_reject_missing_sq_storage(tmp_path: Path, drop_keys: tuple[str, ...]) -> None:
    common = _make_common(tmp_path)
    blue, green = (_copy_hub(path, common, drop_keys=drop_keys) for path in LIVE_PLISTS)
    with pytest.raises(PairInvariantError) as error:
        validate_sq_generation_isolation(blue, green, require_paths=True)
    assert error.value.code == "SQ_CACHE_PATH_MISSING"
    assert drop_keys[0] in str(error.value)


def test_managed_pair_without_sq_is_compatible_until_strict_check(tmp_path: Path) -> None:
    blue = _side(tmp_path, "blue", {})
    green = _side(tmp_path, "green", {SQ: "off", SHORT_SQ: "true"})
    validate_generation_pair(blue, green)
    with pytest.raises(PairInvariantError) as error:
        validate_sq_generation_isolation(blue, green)
    assert error.value.code == "SQ_CACHE_PATH_MISSING"


@pytest.mark.parametrize("flag", [SQ, SHORT_SQ])
def test_enabled_sq_requires_paths_even_without_binding(tmp_path: Path, flag: str) -> None:
    _reject(_side(tmp_path, "blue", {}), _side(tmp_path, "green", {flag: " ON "}), "SQ_CACHE_PATH_MISSING")


def test_one_bound_side_requires_storage_on_both(tmp_path: Path) -> None:
    blue, green = _side(tmp_path, "blue"), _side(tmp_path, "green", {})
    _reject(blue, green, "SQ_CACHE_PATH_MISSING")
    _reject(green, blue, "SQ_CACHE_PATH_MISSING")


@pytest.mark.parametrize("key", [CACHE, CHECKPOINT])
@pytest.mark.parametrize("value", [None, " ", "relative.json"])
def test_missing_or_relative_storage(tmp_path: Path, key: str, value: str | None) -> None:
    env = _paths(tmp_path, "blue")
    if value is None:
        del env[key]
    else:
        env[key] = value
    code = "SQ_PATH_NOT_ABSOLUTE" if value == "relative.json" else "SQ_CACHE_PATH_MISSING"
    _reject(_side(tmp_path, "blue", env), _side(tmp_path, "green"), code)


@pytest.mark.parametrize("key,code", [(CACHE, "SQ_CACHE_PATH_COLLISION"), (CHECKPOINT, "SQ_CHECKPOINT_PATH_COLLISION")])
@pytest.mark.parametrize("kind", ["same", "sibling", "nested", "symlink"])
def test_storage_collision_outside_writes(tmp_path: Path, key: str, code: str, kind: str) -> None:
    target = tmp_path / "shared" / "sq" / "data.json"
    target.parent.mkdir(parents=True)
    target.touch()
    alias = tmp_path / "alias" / "file.json"
    alias.parent.mkdir()
    alias.symlink_to(target)
    collision = {
        "same": target, "sibling": target.with_name("other.json"),
        "nested": target.parent / "nested" / "different.json", "symlink": alias,
    }[kind]
    blue = _side(tmp_path, "blue", _paths(tmp_path, "blue") | {key: str(target)})
    green = _side(tmp_path, "green", _paths(tmp_path, "green") | {key: str(collision)})
    _reject(blue, green, code)


@pytest.mark.parametrize("directory", ["workspace", "working_dir", "state_dir"])
def test_other_generation_directory_alias(tmp_path: Path, directory: str) -> None:
    green = _side(tmp_path, "green")
    target = Path(getattr(green, directory))
    target.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(target, target_is_directory=True)
    env = _paths(tmp_path, "blue") | {CACHE: str(alias / "private" / "quota.json")}
    _reject(_side(tmp_path, "blue", env), green, "SQ_PATH_INSIDE_OTHER_GENERATION")


def test_cross_storage_alias_with_parent_traversal(tmp_path: Path) -> None:
    blue_cache = tmp_path / "blue-cache" / "data.json"
    blue = _side(tmp_path, "blue", _paths(tmp_path, "blue") | {CACHE: str(blue_cache)})
    target = blue_cache.parent / "nested"
    target.mkdir(parents=True)
    link = tmp_path / "links" / "alias"
    link.parent.mkdir()
    link.symlink_to(target, target_is_directory=True)
    env = _paths(tmp_path, "green") | {CHECKPOINT: str(link / ".." / blue_cache.name)}
    _reject(blue, _side(tmp_path, "green", env), "WRITE_SET_COLLISION")


@pytest.mark.parametrize("in_env", [True, False])
def test_write_alias_conflicts_with_explicit_or_implicit_writes(tmp_path: Path, in_env: bool) -> None:
    blue, green = _side(tmp_path, "blue"), _side(tmp_path, "green")
    target = Path(_paths(tmp_path, "blue")[CACHE]).parent if in_env else tmp_path / "logs"
    target.mkdir(parents=True)
    alias = tmp_path / "other"
    alias.symlink_to(target, target_is_directory=True)
    if not in_env:
        blue = replace(blue, writes=(str(target),))
    green = replace(green, writes=(str(alias / "additional.json"),))
    _reject(blue, green, "WRITE_SET_COLLISION")


@pytest.mark.parametrize("alias", [True, False])
def test_legacy_cache_forbidden_even_on_one_side(tmp_path: Path, alias: bool) -> None:
    legacy = Path("/tmp/cli-agent-bridge-429-cache.json")
    path = tmp_path / "legacy" / "alias" if alias else legacy
    if alias:
        path.parent.mkdir()
        path.symlink_to(legacy)
    env = _paths(tmp_path, "green") | {CACHE: str(path)}
    _reject(_side(tmp_path, "blue"), _side(tmp_path, "green", env), "SQ_CACHE_PATH_COLLISION")


@pytest.mark.parametrize("binding", [SQ, SHORT_SQ, "paths"])
def test_v2_writer_conflict_precedes_missing_paths(tmp_path: Path, binding: str) -> None:
    env = _paths(tmp_path, "green") if binding == "paths" else {binding: "yes"}
    green = _side(tmp_path, "green", env | {V2: "true"})
    _reject(_side(tmp_path, "blue"), green, "QUARANTINE_V2_FILE_WRITER_FORBIDDEN")


def test_separate_generation_and_profile_paths(tmp_path: Path) -> None:
    assert {CACHE, CHECKPOINT} <= GENERATION_ONLY_KEYS
    hub = _side(tmp_path, "blue")
    agy = _side(tmp_path, "blue", profile="agy")
    validate_generation_pair(hub, _side(tmp_path, "green"))
    validate_generation_pair(agy, _side(tmp_path, "green", profile="agy"))
    validate_sq_generation_isolation(hub, agy)


@pytest.mark.parametrize("profile", ["hub", "agy"])
@pytest.mark.parametrize("key", [CACHE, CHECKPOINT])
def test_b5_storage_is_generation_only(tmp_path: Path, profile: BridgeProfileName, key: str) -> None:
    raw = f"{key}={json.dumps(str(tmp_path / 'shared.json'))}\n".encode()
    with pytest.raises(BridgeEnvError) as error:
        parse_common_env(raw, profile=profile)
    assert error.value.code == "GENERATION_ONLY_KEY"
