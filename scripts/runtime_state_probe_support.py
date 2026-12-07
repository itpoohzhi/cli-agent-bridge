# pyright: reportMissingImports=false
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path
from typing import cast

from docker_launcher.agy_docker import token_guard
from docker_launcher.agy_docker.contracts import load_docker_config
from docker_launcher.agy_docker.state_profile import AGY_CLI_STATE_PROFILE
from runtime_state import (
    RuntimeStateIdentity,
    build_runtime_state_layout,
    load_runtime_state_config,
)

@dataclass(frozen=True)
class ProbeConfig:
    hub_url: str
    bridge_url: str
    model: str
    slot: str
    report_dir: Path
    expected_slots: int
    restart_between_turns: bool
    require_cache_hit: bool
def _mapping(value: object) -> dict[str, object]:
    if isinstance(value, Mapping):
        return {str(k): v for k, v in cast(Mapping[object, object], value).items()}
    if is_dataclass(value) and not isinstance(value, type):
        return cast(dict[str, object], asdict(value))
    raise ValueError("Expected a mapping or dataclass")
def _layout(root: Path, slot: str) -> dict[str, object]:
    config = load_runtime_state_config(env={
        "BRIDGE_RUNTIME_STATE_ENABLED": "1", "BRIDGE_RUNTIME_STATE_ROOT": str(root),
    })
    return _mapping(build_runtime_state_layout(
        config, RuntimeStateIdentity(slot_name=slot, generation="0"),
        Path("/home/agy"), AGY_CLI_STATE_PROFILE,
    ))
def _write_report(directory: Path, name: str, report: dict[str, object]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(report, stream, sort_keys=True, indent=2)
        stream.write("\n")
    try:
        temporary.replace(directory / name)
    finally:
        temporary.unlink(missing_ok=True)
def _guard_slot(docker_cfg: object, slot: str) -> bool:
    try:
        result = cast(Callable[..., object], token_guard.check_slot)(docker_cfg, slot)
        return result is None or result is True
    except (OSError, ValueError):
        return False
def _safe_mode(path: Path, mode: int, directory: bool = False) -> bool:
    info = path.lstat()
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    return correct_type and stat.S_IMODE(info.st_mode) == mode
def _slot_metadata(path: Path) -> dict[str, object]:
    token = path / ".gemini" / "jetski-standalone-oauth-token"
    return {
        "slot": path.name, "directory_ok": _safe_mode(path, 0o700, True),
        "token_mode_ok": _safe_mode(token, 0o600),
    }
def _in_generation(path: Path, root: Path) -> bool:
    parts = path.relative_to(root).parts
    if path.name == ".lock":
        return len(parts) == 4 and parts[0] == "v1"
    return any(name == "gen" and index + 2 < len(parts) for index, name in enumerate(parts))
def _runtime_scan(root: Path) -> dict[str, int]:
    symlinks, misplaced = int(root.is_symlink()), 0
    if root.is_symlink():
        return {"symlinks": symlinks, "misplaced_tokens": misplaced}
    for directory, directories, files in os.walk(root, followlinks=False):
        for name in directories + files:
            path = Path(directory) / name
            symlinks += int(path.is_symlink())
            sensitive = name in {
                "token.json", "jetski-standalone-oauth-token", "oauth", ".env", ".lock",
            }
            if sensitive and not _in_generation(path, root):
                misplaced += 1
    return {"symlinks": symlinks, "misplaced_tokens": misplaced}
def _dead_snapshot(path: Path) -> int:
    if path.is_symlink() or not path.is_dir():
        return 1
    match = re.fullmatch(r"snap-([1-9][0-9]*)-.+", path.name)
    if match is None:
        return 1
    try:
        os.kill(int(match.group(1)), 0)
    except ProcessLookupError:
        return 1
    except PermissionError:
        return 0
    return 0
def _snapshot_scan(snapshots_root: Path) -> int:
    if snapshots_root.is_symlink():
        raise ValueError("Symlinked snapshot root")
    if not snapshots_root.exists():
        return 0
    return sum(_dead_snapshot(entry) for entry in snapshots_root.iterdir())

def _audit_scan(root: Path, enabled: bool, launch: Path) -> dict[str, int]:
    scan = {"symlinks": 0, "misplaced_tokens": 0}
    if enabled and (root.exists() or root.is_symlink()):
        scan.update(_runtime_scan(root))
    scan["stale_dead_pid_snapshots"] = _snapshot_scan(launch / "token-snapshots")
    return scan

def _slots_ok(metadata: list[dict[str, object]], cfg: ProbeConfig) -> bool:
    return (
        len(metadata) == cfg.expected_slots
        and any(item["slot"] == cfg.slot for item in metadata)
        and all(item["directory_ok"] and item["token_mode_ok"] for item in metadata)
    )

def run_r5_audit(cfg: ProbeConfig) -> dict[str, object]:
    report: dict[str, object] = {"ok": False, "kind": "r5"}
    try:
        docker_cfg = load_docker_config()
        layout = build_runtime_state_layout(
            docker_cfg.runtime_state, RuntimeStateIdentity(slot_name=cfg.slot, generation="0"),
            Path(docker_cfg.container_home), AGY_CLI_STATE_PROFILE,
        )
        report["layout"] = {
            "root": str(layout.root), "mount_specs": [str(spec) for spec in layout.mount_specs],
            "reader_dirs": [str(path) for path in layout.reader_dirs],
        }
        slots = Path(docker_cfg.slots_root)
        if slots.is_symlink() or not slots.is_dir():
            raise ValueError("Invalid slots root")
        metadata = [_slot_metadata(path) for path in sorted(slots.iterdir())]
        scan = _audit_scan(
            Path(docker_cfg.runtime_state.root), docker_cfg.runtime_state.enabled,
            Path(docker_cfg.launch_root),
        )
        guard_ok = _guard_slot(docker_cfg, cfg.slot)
        report.update({"slots": metadata, "scan": scan, "guard_ok": guard_ok})
        report["ok"] = _slots_ok(metadata, cfg) and guard_ok and all(value == 0 for value in scan.values())
    except Exception:
        report["error"] = "audit_failed"
    _write_report(cfg.report_dir, "r5-report.json", report)
    return report

def _post(url: str, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=120) as response:
            body: object = json.loads(response.read(4 * 1024 * 1024))
            return response.status, _mapping(body)
    except urllib.error.HTTPError as error:
        return error.code, {}

def _cid(response: dict[str, object]) -> str | None:
    for key in ("conversation_id", "cid"):
        value = response.get(key)
        if isinstance(value, str) and value:
            return value
    return None

def _cached(response: dict[str, object]) -> int:
    usage = response.get("usage")
    if not isinstance(usage, Mapping):
        return 0
    details = _mapping(usage).get("prompt_tokens_details")
    if not isinstance(details, Mapping):
        return 0
    value = _mapping(details).get("cached_tokens")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0

def _restart(cfg: ProbeConfig) -> bool:
    slot = urllib.parse.quote(cfg.slot, safe="")
    status, _ = _post(f"{cfg.bridge_url.rstrip('/')}/admin/slots/{slot}/restart", {})
    return status == 200

def _probe_mode(cfg: ProbeConfig, mode: str) -> dict[str, object]:
    messages: list[dict[str, object]] = [{"role": "user", "content": "Reply: ready"}]
    payload: dict[str, object] = {
        "model": cfg.model, "slot": cfg.slot, "mode": mode, "messages": messages, "stream": False,
    }
    endpoint = f"{cfg.hub_url.rstrip('/')}/v1/chat/completions"
    first_status, first = _post(endpoint, payload)
    cid = _cid(first)
    restart_ok = not cfg.restart_between_turns or _restart(cfg)
    choices = first.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("Missing first-turn assistant message")
    assistant = _mapping(_mapping(cast(list[object], choices)[0]).get("message"))
    messages.extend([assistant, {"role": "user", "content": "Repeat your answer."}])
    if cid is not None:
        payload["conversation_id"] = cid
    second_status, second = _post(endpoint, payload)
    same_cid, cached = cid is not None and cid == _cid(second), _cached(second)
    return {
        "mode": mode, "http_status": [first_status, second_status],
        "same_cid": same_cid, "cached_tokens": cached, "restart_ok": restart_ok,
        "ok": first_status == second_status == 200 and same_cid and restart_ok
        and (not cfg.require_cache_hit or cached > 0),
    }

def run_matrix_probe(cfg: ProbeConfig) -> dict[str, object]:
    rows: list[dict[str, object]] = []
    for mode in ("plain", "agentic"):
        try:
            rows.append(_probe_mode(cfg, mode))
        except Exception:
            rows.append({"mode": mode, "ok": False, "error": "probe_failed"})
    report: dict[str, object] = {"ok": all(row.get("ok") is True for row in rows), "matrix": rows}
    _write_report(cfg.report_dir, "resume-report.json", report)
    return report

def _synthetic_slot(slot: Path) -> None:
    cli = slot / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True, mode=0o700)
    for path in (slot.parent, slot, slot / ".gemini", cli):
        path.chmod(0o700)
    token = slot / ".gemini" / "jetski-standalone-oauth-token"
    token.write_text(json.dumps({
        "access_token": "synthetic", "refresh_token": "synthetic",
        "token_type": "Bearer", "expiry": 4102444800,
    }), encoding="utf-8")
    token.chmod(0o600)
    (cli / "antigravity-oauth-token").symlink_to("../jetski-standalone-oauth-token")

def _check_audit(cfg: ProbeConfig, ok: bool, stale: int) -> None:
    report = run_r5_audit(cfg)
    if report["ok"] is not ok or _mapping(report["scan"])["stale_dead_pid_snapshots"] != stale:
        raise ValueError("Unexpected synthetic audit result")

def _audit_self_test(target: Path) -> None:
    overrides = {
        "BRIDGE_RUNTIME_STATE_ENABLED": "1", "BRIDGE_RUNTIME_STATE_ROOT": str(target / "state"),
        "AGY_DOCKER_SLOTS_ROOT": str(target / "slots"), "AGY_LAUNCH_ROOT": str(target / "launch"),
    }
    previous = {key: os.environ.get(key) for key in overrides}
    try:
        os.environ.update(overrides)
        docker_cfg = load_docker_config()
        slots = Path(docker_cfg.slots_root)
        if slots != target / "slots" or Path(docker_cfg.launch_root) != target / "launch":
            raise ValueError("Synthetic configuration was not isolated")
        slot = slots / "synthetic-slot"
        _synthetic_slot(slot)
        root = Path(docker_cfg.runtime_state.root)
        root.mkdir(parents=True, exist_ok=True)
        cfg = ProbeConfig("", "", "", slot.name, target / "reports", 1, False, False)
        snapshots = target / "launch" / "token-snapshots"
        (snapshots / f"snap-{os.getpid()}-live").mkdir(parents=True)
        _check_audit(cfg, True, 0)
        dead = snapshots / "snap-999999-dead"
        dead.mkdir()
        _check_audit(cfg, False, 1)
        dead.rmdir()
        (root / "unsafe-link").symlink_to(slot, target_is_directory=True)
        if run_r5_audit(cfg)["ok"] is not False:
            raise ValueError("Symlinked synthetic audit passed")
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

def run_self_test() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="runtime-probe-") as directory:
        target = Path(directory).resolve()
        if _layout(target / "state", "synthetic-slot") == _layout(
            target / "state", "synthetic-slot-other"
        ):
            raise ValueError("Slot identity did not affect layout")
        for name in ("r5-report.json", "resume-report.json"):
            sample: dict[str, object] = {"ok": True, "synthetic": True}
            _write_report(target, name, sample)
            if json.loads((target / name).read_text(encoding="utf-8")) != sample:
                raise ValueError("Report serialization failed")
        _audit_self_test(target)
    return {"ok": True, "layout": True, "identity": True, "serialization": True, "r5": True}
