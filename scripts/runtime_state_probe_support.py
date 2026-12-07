# pyright: reportMissingImports=false
from __future__ import annotations

import importlib
import json
import os
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path
from typing import cast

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


def _layout(
    root: Path | None = None, slot: str = "synthetic-slot"
) -> dict[str, object]:
    cfg = load_runtime_state_config(
        env={
            "BRIDGE_RUNTIME_STATE_ENABLED": "1",
            "BRIDGE_RUNTIME_STATE_ROOT": str(
                root or Path(tempfile.gettempdir()) / "rs-selftest"
            ),
        }
    )
    identity = RuntimeStateIdentity(slot_name=slot, generation="0")
    return _mapping(
        build_runtime_state_layout(
            cfg, identity, Path("/home/agy"), AGY_CLI_STATE_PROFILE
        )
    )


def _path(layout: Mapping[str, object], names: tuple[str, ...]) -> Path:
    for name in names:
        value = layout.get(name)
        if isinstance(value, (str, Path)):
            return Path(value)
    raise ValueError("Missing runtime_state path projection")


def _write_report(directory: Path, name: str, report: dict[str, object]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, delete=False
    ) as stream:
        temporary = Path(stream.name)
        json.dump(report, stream, sort_keys=True, indent=2)
        stream.write("\n")
    try:
        temporary.replace(directory / name)
    finally:
        temporary.unlink(missing_ok=True)


def _guard_slot(slot_dir: Path) -> bool:
    module = importlib.import_module("token_guard")
    check = cast(Callable[..., object], getattr(module, "check_slot"))
    result = check(slot_dir)
    if isinstance(result, bool):
        return result
    metadata = _mapping(result)
    valid = metadata.get("status") == "VALID_JSON"
    return valid and metadata.get("ok", True) is True


def _token_valid(path: Path) -> bool:
    module = importlib.import_module("token_guard")
    sanitize = cast(Callable[..., object], getattr(module, "sanitize_token_bytes"))
    raw = path.read_bytes()
    try:
        result = sanitize(raw)
        if isinstance(result, bool):
            return result
        if isinstance(result, str):
            return result == "VALID_JSON"
        if isinstance(result, Mapping):
            metadata = _mapping(result)
            return metadata.get("status") == "VALID_JSON"
        if isinstance(result, tuple):
            return any(item == "VALID_JSON" for item in cast(tuple[object, ...], result))
        return False
    finally:
        del raw


def _slot_metadata(path: Path) -> dict[str, object]:
    info = path.lstat()
    directory_ok = stat.S_ISDIR(info.st_mode) and not path.is_symlink()
    token = path / "token.json"
    token_ok = False
    if directory_ok and token.exists() and not token.is_symlink():
        token_info = token.lstat()
        token_ok = (
            stat.S_ISREG(token_info.st_mode)
            and stat.S_IMODE(token_info.st_mode) == 0o600
            and _token_valid(token)
        )
    return {
        "directory_ok": directory_ok,
        "token_mode_ok": token_ok,
        "valid_json": token_ok,
        "guard_ok": directory_ok and _guard_slot(path),
    }


def _negative_scan(root: Path, slots: Path) -> dict[str, object]:
    symlinks = 0
    misplaced_tokens = 0
    stale = 0
    for directory, directories, files in os.walk(root, followlinks=False):
        for name in directories + files:
            path = Path(directory) / name
            if path.is_symlink():
                symlinks += 1
                continue
            if name == "token.json" and path.parent.parent != slots:
                misplaced_tokens += 1
            if "snapshot" in name.lower() and path.is_file():
                stale += _dead_snapshot(path)
    return {
        "symlinks": symlinks,
        "misplaced_tokens": misplaced_tokens,
        "stale_dead_pid_snapshots": stale,
    }


def _dead_snapshot(path: Path) -> int:
    try:
        metadata = _mapping(cast(object, json.loads(path.read_text(encoding="utf-8"))))
        pid = metadata.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return 1
        os.kill(pid, 0)
    except ProcessLookupError:
        return 1
    except PermissionError:
        return 0
    except (OSError, ValueError, TypeError):
        return 1
    return 0


def run_r5_audit(cfg: ProbeConfig) -> dict[str, object]:
    report: dict[str, object] = {"ok": False, "kind": "r5"}
    try:
        layout = _layout(slot=cfg.slot)
        root = _path(layout, ("runtime_root", "root"))
        slots = _path(layout, ("slots_dir", "slots_root", "slots"))
        if root.is_symlink() or slots.is_symlink():
            raise ValueError("Symlinked runtime layout")
        if not root.is_dir() or not slots.is_dir() or not slots.is_relative_to(root):
            raise ValueError("Invalid runtime layout")
        entries = sorted(slots.iterdir())
        metadata = [_slot_metadata(path) for path in entries]
        scan = _negative_scan(root, slots)
        report.update({"slots": metadata, "scan": scan})
        report["ok"] = (
            len(entries) == cfg.expected_slots
            and any(path.name == cfg.slot for path in entries)
            and all(all(value is True for value in item.values()) for item in metadata)
            and all(value == 0 for value in scan.values())
        )
    except Exception:
        report["error"] = "audit_failed"
    _write_report(cfg.report_dir, "r5-report.json", report)
    return report


def _post(url: str, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=120) as response:
            status = response.status
            body: object = json.loads(response.read(4 * 1024 * 1024))
            return status, _mapping(body)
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
    status, _ = _post(
        f"{cfg.bridge_url.rstrip('/')}/admin/slots/{slot}/restart", {}
    )
    return status == 200


def _probe_mode(cfg: ProbeConfig, mode: str) -> dict[str, object]:
    messages: list[dict[str, object]] = [{"role": "user", "content": "Reply: ready"}]
    payload: dict[str, object] = {
        "model": cfg.model, "slot": cfg.slot, "mode": mode,
        "messages": messages, "stream": False,
    }
    endpoint = f"{cfg.hub_url.rstrip('/')}/v1/chat/completions"
    first_status, first = _post(endpoint, payload)
    cid = _cid(first)
    restart_ok = not cfg.restart_between_turns or _restart(cfg)
    choices = first.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("Missing first-turn assistant message")
    choice = _mapping(cast(list[object], choices)[0])
    assistant = _mapping(choice.get("message"))
    messages.extend([assistant, {"role": "user", "content": "Repeat your answer."}])
    if cid is not None:
        payload["conversation_id"] = cid
    second_status, second = _post(endpoint, payload)
    same_cid = cid is not None and cid == _cid(second)
    cached = _cached(second)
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
    report: dict[str, object] = {
        "ok": all(row.get("ok") is True for row in rows), "matrix": rows,
    }
    _write_report(cfg.report_dir, "resume-report.json", report)
    return report


def run_self_test() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="runtime-probe-") as directory:
        target = Path(directory)
        first = _layout(target / "state", "synthetic-slot")
        second = _layout(target / "state", "synthetic-slot-other")
        if first == second:
            raise ValueError("Slot identity did not affect layout")
        for name in ("r5-report.json", "resume-report.json"):
            sample: dict[str, object] = {"ok": True, "synthetic": True}
            _write_report(target, name, sample)
            restored: object = json.loads((target / name).read_text(encoding="utf-8"))
            if restored != sample:
                raise ValueError("Report serialization failed")
    return {"ok": True, "layout": True, "identity": True, "serialization": True}
