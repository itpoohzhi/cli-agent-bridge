#!/usr/bin/env python3
# pyright: strict
"""Phase 1 offline thin blue/green preparation (read-only plan by default)."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import stat
import sys
from typing import Final, Literal, TextIO, cast

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from adapters.bridge_env_io import load_common_env  # noqa: E402
from core.bridge_config_domain import merge_bridge_env, parse_bool_flag  # noqa: E402
from core.bridge_env_schema import BridgeEnvError, BridgeProfileName, ParsedCommonEnv, parse_common_env  # noqa: E402
from core.bridge_layout import ProfileLayout, default_profile_layout, paths_overlap  # noqa: E402
from deploy.generation_invariants import GenerationPairSide, PairInvariantError, validate_cross_profile_ledgers, validate_generation_pair  # noqa: E402
from deploy.rollout_model import PROFILES, RolloutError  # noqa: E402

MANIFEST_FILENAME: Final[str] = "manifest.json"
MANIFEST_SCHEMA_VERSION: Final[str] = "1.0"
O_CLOEXEC: Final[int] = getattr(os, "O_CLOEXEC", 0)
FileKind = Literal["env", "plist"]

class PreparationError(RolloutError):
    """Fail-closed error for Phase 1 preparation with machine code."""
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"STOP: {code}: {message}")
        self.code: str = code
        self.message: str = message

def _call[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    try:
        return fn(*args, **kwargs)
    except (BridgeEnvError, PairInvariantError) as exc:
        raise PreparationError(exc.code, exc.message) from exc

@dataclass(frozen=True)
class PlannedFile:
    target: Path
    kind: FileKind
    profile: BridgeProfileName
    mode: int
    content: bytes
    sha256: str

@dataclass(frozen=True)
class PreparationResult:
    mode: Literal["plan_only", "apply"]
    sandbox_root: Path
    backup_dir: Path
    manifest_path: Path | None
    shared_ledger_paths: dict[BridgeProfileName, str]
    planned_files: tuple[PlannedFile, ...]
    def to_payload(self) -> dict[str, object]:
        files = [{"target": str(f.target), "kind": f.kind, "profile": f.profile, "mode": oct(f.mode), "sha256": f.sha256} for f in self.planned_files]
        return {"mode": self.mode, "sandbox_root": str(self.sandbox_root), "backup_dir": str(self.backup_dir), "manifest_path": str(self.manifest_path) if self.manifest_path else None, "shared_ledger_paths": dict(self.shared_ledger_paths), "files": files}

def protected_live_host_paths(home: Path | None = None) -> tuple[Path, ...]:
    base = Path.home() if home is None else home
    return (base / "Library" / "LaunchAgents", base / ".dsh", base / ".config" / "cli-agent-bridge")

def read_nofollow_regular(path: Path) -> tuple[bytes, int]:
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PreparationError("SYMLINK_FORBIDDEN", f"symlink not allowed: {path}") from exc
        raise
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise PreparationError("NOT_REGULAR_FILE", f"expected regular file: {path}")
    with os.fdopen(fd, "rb") as handle:
        return handle.read(), stat.S_IMODE(st.st_mode)

def write_atomic_nofollow(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_fd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | O_CLOEXEC)
    tmp = f".{path.name}.tmp.{os.urandom(16).hex()}"
    try:
        with suppress(FileNotFoundError):
            if stat.S_ISLNK(os.lstat(path.name, dir_fd=dir_fd).st_mode):
                raise PreparationError("SYMLINK_FORBIDDEN", f"refusing to overwrite symlink: {path}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | O_CLOEXEC, mode, dir_fd=dir_fd)
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            _ = handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    except Exception:
        with suppress(OSError):
            os.unlink(tmp, dir_fd=dir_fd)
        raise
    finally:
        os.close(dir_fd)

def _verify_owner_ack(owner_ack_path: Path) -> None:
    try:
        parsed: object = cast(object, json.loads(read_nofollow_regular(owner_ack_path)[0].decode("utf-8")))
    except (PreparationError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PreparationError("HOST_AUTHORIZATION_REQUIRED", f"invalid owner ack {owner_ack_path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise PreparationError("HOST_AUTHORIZATION_REQUIRED", "owner ack receipt must be a JSON object")
    rec = {str(k): v for k, v in cast(dict[object, object], parsed).items()}
    keys = ("approved", "authorized", "allow_live_host", "acknowledged", "ack")
    if any(rec.get(k) is False for k in keys) or not any(rec.get(k) is True for k in keys) or ("owner" in rec and (not isinstance(rec["owner"], str) or not rec["owner"].strip())):
        raise PreparationError("HOST_AUTHORIZATION_REQUIRED", "owner ack receipt lacks valid approval")

def assert_host_authorization(targets: Sequence[Path], *, owner_ack_path: Path | None = None, home: Path | None = None) -> None:
    """Fail closed with HOST_AUTHORIZATION_REQUIRED unless live-host targets have verified owner ack."""
    if owner_ack_path is not None:
        return _verify_owner_ack(owner_ack_path)
    protected = tuple(p for prot in protected_live_host_paths(home) for p in (os.path.abspath(str(prot.expanduser())), str(prot.expanduser().resolve())))
    for target in targets:
        exp = target.expanduser()
        if any(paths_overlap(c, p) for c in (os.path.abspath(str(exp)), str(exp.resolve())) for p in protected):
            raise PreparationError("HOST_AUTHORIZATION_REQUIRED", f"live host path requires --allow-live-host-with-owner-ack: {target}")

def _check_durable_flag(raw: object, source: str) -> None:
    if not isinstance(raw, (bool, str)) and raw is not None:
        raise PreparationError("INVALID_BOOL", f"invalid BRIDGE_DURABLE_RETRY_LEDGER in {source}")
    if raw if isinstance(raw, bool) else _call(parse_bool_flag, raw, default=False, key="BRIDGE_DURABLE_RETRY_LEDGER"):
        raise PreparationError("LEDGER_MIGRATION_REQUIRED", f"BRIDGE_DURABLE_RETRY_LEDGER=True in {source} (OPEN-03)")

def _sqlite_db_is_non_empty(db_path: Path) -> bool:
    wal = Path(f"{db_path}-wal")
    if db_path.is_symlink() or wal.is_symlink():
        raise PreparationError("SYMLINK_FORBIDDEN", f"symlink ledger database forbidden: {db_path}")
    has_wal = wal.is_file() and wal.stat().st_size > 0
    if not db_path.is_file() or (db_path.stat().st_size == 0 and not has_wal):
        return False
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
            rows = cast(list[tuple[object, ...]], conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall())
            tables = [str(r[0]) for r in rows if r and isinstance(r[0], str)]
            return has_wal if not tables else any(conn.execute(f'SELECT 1 FROM "{t.replace(chr(34), chr(34) * 2)}" LIMIT 1').fetchone() is not None for t in tables)
    except sqlite3.Error:
        return True

def _check_existing_generation_state(layout: ProfileLayout, launch_agents: Path) -> None:
    common_path = Path(layout.common_env_path)
    if common_path.exists() or common_path.is_symlink():
        for line in read_nofollow_regular(common_path)[0].decode("utf-8", errors="replace").splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k.strip() == "BRIDGE_DURABLE_RETRY_LEDGER":
                _check_durable_flag(cast(object, json.loads(v)) if v.startswith('"') and v.endswith('"') else v, str(common_path))
    for color in ("blue", "green"):
        plist_path = launch_agents / f"com.user.dsh-{layout.profile}-generation.{color}.plist"
        if plist_path.exists() or plist_path.is_symlink():
            loaded: object = cast(object, plistlib.loads(read_nofollow_regular(plist_path)[0]))
            env_obj: object = cast(dict[object, object], loaded).get("EnvironmentVariables") if isinstance(loaded, dict) else {}
            if isinstance(env_obj, dict):
                _check_durable_flag(cast(dict[object, object], env_obj).get("BRIDGE_DURABLE_RETRY_LEDGER"), str(plist_path))
    for gen_dir, all_db in ((Path(layout.blue_state_dir), True), (Path(layout.green_state_dir), True), (Path(layout.blue_workspace), False), (Path(layout.green_workspace), False)):
        if gen_dir.is_symlink():
            raise PreparationError("SYMLINK_FORBIDDEN", f"symlink generation dir forbidden: {gen_dir}")
        for e in sorted(gen_dir.rglob("*")) if gen_dir.is_dir() else ():
            if (e.name in {"retry-ledger.sqlite3", "operation_ledger.sqlite3"} or (e.name.endswith((".sqlite3", ".db")) and (all_db or "ledger" in e.name.lower()))) and _sqlite_db_is_non_empty(e):
                raise PreparationError("LEDGER_MIGRATION_REQUIRED", f"non-empty generation-local SQLite ledger: {e}")

def _render_common_env(layout: ProfileLayout, extra: Mapping[str, str] | None) -> tuple[bytes, ParsedCommonEnv]:
    defaults = {"BRIDGE_EXIT_TIMEOUT_S": "300", "BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB": "1024"} if layout.profile == "hub" else {"BRIDGE_EXIT_TIMEOUT_S": "180", "AGY_RESIDENT_MAX_RSS_MB": "512"}
    entries: dict[str, str] = {**defaults, "BRIDGE_OPERATION_LEDGER_PATH": layout.operation_ledger_path, "BRIDGE_DURABLE_RETRY_LEDGER": "false"}
    if extra and "BRIDGE_DURABLE_RETRY_LEDGER" in extra:
        _check_durable_flag(extra["BRIDGE_DURABLE_RETRY_LEDGER"], "override")
    entries.update({k: v for k, v in (extra or {}).items() if k != "BRIDGE_DURABLE_RETRY_LEDGER"})
    raw = "".join(f"{k}={json.dumps(v)}\n" for k, v in sorted(entries.items())).encode("utf-8")
    return raw, _call(parse_common_env, raw, profile=layout.profile)

def _render_generation_plist(layout: ProfileLayout, color: Literal["blue", "green"], sandbox_root: Path, parsed_common: ParsedCommonEnv) -> tuple[bytes, GenerationPairSide]:
    profile, base = layout.profile, sandbox_root / f"{layout.profile}-{color}"
    release = base / "release"
    state_dir, workspace = (layout.blue_state_dir, layout.blue_workspace) if color == "blue" else (layout.green_state_dir, layout.green_workspace)
    port, sub = ((19882, 19883) if profile == "hub" else (19887, 19888))[color == "green"], PROFILES[profile].release_subpath
    text = (_REPO_ROOT / "deploy" / "launchd" / f"com.user.dsh-{profile}-generation.plist.in").read_text(encoding="utf-8")
    for token, val in (("@COMMON_ENV_FILE@", layout.common_env_path), ("@DYNAMIC_CONFIG_PATH@", str(base / "dynamic" / "dynamic_config.json")), ("@AGY_DYNAMIC_CONFIG_PATH@", str(base / "dynamic" / "agy_dynamic_config.json")), ("@BACKEND_PORT@", str(port)), ("@STATE_DIR@", state_dir), ("@WORKSPACE_DIR@", workspace), ("@RELEASE_DIR@", str(release)), ("@RELEASE_BRIDGE_ROOT@", str(release / sub if sub else release)), ("@CLEAN_HOME_DIR@", str(base / "clean-home")), ("@GENERATION@", color), ("__HOME__", str(sandbox_root / "home"))):
        text = text.replace(token, val)
    if match := re.search(r"@[A-Z0-9_]+@|__HOME__", text):
        raise PreparationError("UNRESOLVED_PLACEHOLDER", f"unresolved template placeholder: {match.group(0)}")
    plist_obj = cast(dict[str, object], plistlib.loads(raw := text.encode("utf-8")))
    gen_env, working = cast(dict[str, str], plist_obj["EnvironmentVariables"]), cast(str, plist_obj["WorkingDirectory"])
    logs = tuple(str(Path(cast(str, plist_obj[k])).parent) for k in ("StandardOutPath", "StandardErrorPath") if k in plist_obj)
    extra_w = [gen_env[k] for k in ("AGY_WORKSPACE", "AGY_BRIDGE_CLEAN_HOME", "BRIDGE_DYNAMIC_CONFIG_PATH") if gen_env.get(k)]
    effective = _call(merge_bridge_env, profile=profile, generation_env=gen_env, common_env=parsed_common, common_env_path=layout.common_env_path)
    return raw, GenerationPairSide(cast(str, plist_obj["Label"]), profile, str(release), working, workspace, state_dir, (state_dir, workspace, working, *extra_w, *logs), effective)

def _write_backups_and_manifest(backup_dir: Path, sandbox_root: Path, shared_ledgers: Mapping[BridgeProfileName, str], planned: Sequence[PlannedFile]) -> Path:
    entries: list[dict[str, object]] = []
    for idx, item in enumerate(planned):
        entry: dict[str, object] = {"target": str(item.target), "kind": item.kind, "profile": item.profile, "existed": False, "mode": item.mode}
        if item.target.exists() or item.target.is_symlink():
            old_bytes, old_mode = read_nofollow_regular(item.target)
            rel = f"files/{idx:02d}_{item.profile}_{item.kind}_{item.target.name}"
            write_atomic_nofollow(backup_dir / rel, old_bytes, 0o600)
            entry.update({"existed": True, "mode": old_mode, "backup_rel": rel, "sha256": hashlib.sha256(old_bytes).hexdigest()})
        entries.append(entry)
    manifest_path, payload = backup_dir / MANIFEST_FILENAME, {"schema_version": MANIFEST_SCHEMA_VERSION, "sandbox_root": str(sandbox_root), "shared_ledger_paths": dict(shared_ledgers), "entries": entries}
    write_atomic_nofollow(manifest_path, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"), 0o600)
    return manifest_path

def prepare_phase1(*, sandbox_root: Path, backup_dir: Path | None = None, apply: bool = False, owner_ack_path: Path | None = None, home: Path | None = None, durable_retry_ledger: bool | str = False, extra_common_env: Mapping[BridgeProfileName, Mapping[str, str]] | None = None) -> PreparationResult:
    """Prepare Phase 1 thin blue/green common env and generation plists strictly inside sandbox_root."""
    raw_root, raw_backups = sandbox_root.expanduser(), (sandbox_root.expanduser() / "backups") if backup_dir is None else backup_dir.expanduser()
    if raw_root.is_symlink() or raw_backups.is_symlink():
        raise PreparationError("SYMLINK_FORBIDDEN", "symlink sandbox_root or backup_dir forbidden")
    root, backups = raw_root.resolve(), raw_backups.resolve()
    assert_host_authorization((raw_root, root, raw_backups, backups), owner_ack_path=owner_ack_path, home=home)
    _check_durable_flag(durable_retry_ledger, "flag")
    profiles: tuple[BridgeProfileName, ...] = ("hub", "agy")
    layouts = {p: default_profile_layout(p, shared_root=str(root / "shared"), blue_root=str(root / f"{p}-blue"), green_root=str(root / f"{p}-green")) for p in profiles}
    launch_agents, planned = root / "LaunchAgents", cast(list[PlannedFile], [])
    for profile in profiles:
        layout = layouts[profile]
        _check_existing_generation_state(layout, launch_agents)
        env_bytes, parsed_common = _render_common_env(layout, None if extra_common_env is None else extra_common_env.get(profile))
        planned.append(PlannedFile(Path(layout.common_env_path), "env", profile, 0o600, env_bytes, hashlib.sha256(env_bytes).hexdigest()))
        (b_bytes, b_side), (g_bytes, g_side) = _render_generation_plist(layout, "blue", root, parsed_common), _render_generation_plist(layout, "green", root, parsed_common)
        _call(validate_generation_pair, b_side, g_side, require_agy_storage=(profile == "hub"))
        planned.extend(PlannedFile(launch_agents / f"com.user.dsh-{profile}-generation.{c}.plist", "plist", profile, 0o644, pb, hashlib.sha256(pb).hexdigest()) for c, pb in (("blue", b_bytes), ("green", g_bytes)))
    shared_ledgers: dict[BridgeProfileName, str] = {p: layouts[p].operation_ledger_path for p in profiles}
    _call(validate_cross_profile_ledgers, shared_ledgers["hub"], shared_ledgers["agy"])
    assert_host_authorization(tuple(f.target for f in planned), owner_ack_path=owner_ack_path, home=home)
    if any(paths_overlap(str(backups), p) for p in (str(root / "shared"), str(launch_agents), *(str(f.target) for f in planned))):
        raise PreparationError("BACKUP_DIR_COLLISION", f"backup_dir overlaps preparation targets: {backups}")
    if not apply:
        return PreparationResult("plan_only", root, backups, None, shared_ledgers, tuple(planned))
    manifest_path = _write_backups_and_manifest(backups, root, shared_ledgers, planned)
    for item in planned:
        write_atomic_nofollow(item.target, item.content, item.mode)
        if item.kind == "env":
            _ = _call(load_common_env, item.target, profile=item.profile)
    return PreparationResult("apply", root, backups, manifest_path, shared_ledgers, tuple(planned))

def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    p = argparse.ArgumentParser(prog="phase1_preparation", description="Phase 1 offline thin blue/green preparation (plan-only by default).")
    _ = p.add_argument("--sandbox-root", required=True), p.add_argument("--backup-dir", default=None), p.add_argument("--allow-live-host-with-owner-ack", dest="owner_ack", default=None), p.add_argument("--durable-retry-ledger", nargs="?", const="true", default="false")
    mode = p.add_mutually_exclusive_group()
    _ = mode.add_argument("--plan-only", action="store_true"), mode.add_argument("--apply", action="store_true")
    ns = p.parse_args(list(sys.argv[1:] if argv is None else argv))
    out, err = (sys.stdout if stdout is None else stdout), (sys.stderr if stderr is None else stderr)
    try:
        ack, bdir = cast(str | None, ns.owner_ack), cast(str | None, ns.backup_dir)
        res = prepare_phase1(sandbox_root=Path(cast(str, ns.sandbox_root)), backup_dir=Path(bdir) if bdir else None, apply=bool(cast(bool, ns.apply)), owner_ack_path=Path(ack) if ack else None, durable_retry_ledger=cast(str, ns.durable_retry_ledger))
        _ = out.write(json.dumps(res.to_payload(), indent=2, sort_keys=True) + "\n")
        return 0
    except RolloutError as exc:
        _ = err.write(f"{exc}\n")
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
