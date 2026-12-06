"""Bounded container naming, removal, and orphan reaping helpers.

All docker interactions are deadline-bounded; a missing or unreachable
daemon never raises out of this module.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import time

_SLOT_STRIP_RE = re.compile(r"[^a-zA-Z0-9_.-]")
_MAX_NAME_LEN = 63
_NAME_PREFIX = "agy-iso-"
_MIN_HEX = 4
_HEX_TARGET = 12
_MAX_SLOT_CHARS = 24


def make_container_name(slot: str, pid: int, random_bytes: int = 6) -> str:
    """Build a docker-safe name <= 63 chars; the -<pid>-<hex> tail is never cut."""
    clean_slot = _SLOT_STRIP_RE.sub("", slot)
    prefix = _NAME_PREFIX
    pid_part = f"-{pid}-"
    raw_hex = secrets.token_hex(max(1, random_bytes))
    max_slot_and_hex = _MAX_NAME_LEN - len(prefix) - len(pid_part)
    hex_target = max(_MIN_HEX, min(len(raw_hex), _HEX_TARGET))
    slot_part = clean_slot[: min(_MAX_SLOT_CHARS, max(1, max_slot_and_hex - hex_target))]
    hex_budget = max(1, max_slot_and_hex - len(slot_part))
    suffix = raw_hex[:hex_budget]
    return f"{prefix}{slot_part}{pid_part}{suffix}"


def remove_container_bounded(
    docker_bin: str,
    name: str,
    *,
    timeout_s: float = 5.0,
    retry_interval_s: float = 0.1,
) -> bool:
    """Force-remove ``name``, retrying transient errors until the deadline."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    interval = max(0.0, retry_interval_s)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        try:
            proc = subprocess.run(
                [docker_bin, "rm", "-f", name],
                capture_output=True,
                text=True,
                timeout=remaining,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False
        except OSError:
            time.sleep(min(interval, remaining))
            continue
        if proc.returncode == 0:
            return True
        stderr = proc.stderr or ""
        if "No such container" in stderr or "is already in progress" in stderr:
            return True
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


def _parse_ps_line(line: str) -> tuple[str | None, int | None]:
    parts = line.split("\t")
    if len(parts) != 2:
        return None, None
    name = parts[0].strip()
    raw_pid = parts[1].strip()
    if not name or not raw_pid:
        return None, None
    try:
        pid = int(raw_pid)
    except ValueError:
        return None, None
    if pid <= 0:
        return None, None
    return name, pid


def reap_orphan_containers(docker_bin: str, *, timeout_s: float = 5.0) -> list[str]:
    """Remove managed containers whose owner pid is gone; one overall deadline."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
        return []
    try:
        proc = subprocess.run(
            [
                docker_bin,
                "ps",
                "-a",
                "--filter",
                "label=agy.iso.managed=1",
                "--format",
                '{{.Names}}\t{{.Label "agy.iso.owner_pid"}}',
            ],
            capture_output=True,
            text=True,
            timeout=remaining,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    removed: list[str] = []
    for line in (proc.stdout or "").splitlines():
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        name, owner_pid = _parse_ps_line(line)
        if name is None or owner_pid is None:
            continue
        if _pid_alive(owner_pid):
            continue
        if remove_container_bounded(docker_bin, name, timeout_s=remaining):
            removed.append(name)
    return removed
