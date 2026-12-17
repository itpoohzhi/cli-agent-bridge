#!/usr/bin/env python3
"""Roll out the main bridge behind the stable TCP accept proxy."""
from __future__ import annotations
import argparse
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
import fcntl
from http.client import HTTPException, HTTPResponse
import json
import math
import os
from pathlib import Path
import plistlib
import re
import signal
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time
from typing import NamedTuple, TypeVar, cast
from urllib.request import HTTPHandler, OpenerDirector, Request
# `python3 deploy/blue_green_rollout.py` кладёт в sys.path каталог deploy, а не корень репозитория:
# добавляем корень, чтобы всегда грузился единый канонический `deploy.rollout_model` (одни и те же классы ошибок).
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from deploy.rollout_checks import pre_drain, preflight  # noqa: E402
from deploy.rollout_model import (  # noqa: E402
    HUB_PROFILE, PROFILES, Generation, NotReady, RolloutError, ServiceProfile, auth_token, generation,
    validate_finite_float,
)
@dataclass(frozen=True)
class Config:
    control_file: Path
    proxy_plist: Path
    blue_plist: Path
    green_plist: Path
    launch_agents: Path
    domain: str
    public_port: int
    ready_timeout_s: float
    poll_interval_s: float
    response_bytes: int
    proxy_pid: int | None = None
    chat_probe_model: str | None = None
    dry_run: bool = False
    profile: ServiceProfile = HUB_PROFILE
    pre_drain_timeout_s: float = 900.0
    min_free_memory_mb: float | None = None
Identity = tuple[str, str]  # SHA, boot timestamp
class Snapshot(NamedTuple):
    path: Path
    data: bytes | None
    @classmethod
    def read(cls, path: Path) -> Snapshot:
        if path.is_symlink():
            raise RolloutError("STOP: symlink at rollout file")
        return cls(path, path.read_bytes() if path.exists() else None)
def choose_generation(port: int, blue: Generation, green: Generation) -> tuple[Generation, Generation]:
    if blue.port != green.port and port in (blue.port, green.port):
        return (blue, green) if port == blue.port else (green, blue)
    raise ValueError("STOP: control port does not identify a unique generation")
def decide_recovery(phase: str) -> bool:
    if phase == "C":
        raise RolloutError("phase C: old bootout started; recovery required")
    return phase == "B"
def check_exit_timeout(print_timeout: int, plist_timeout: int) -> None:
    if not 0 < print_timeout <= plist_timeout:
        raise RolloutError(f"candidate ExitTimeOut mismatch (launchd {print_timeout}s, plist {plist_timeout}s)")
    if print_timeout < plist_timeout:
        print(f"WARNING: effective launchd exit timeout {print_timeout}s < plist ExitTimeOut {plist_timeout}s")
def argument_index(args: list[str], flag: str) -> int:
    if args.count(flag) != 1 or any(arg.startswith(flag + "=") for arg in args):
        raise RolloutError(f"STOP: ambiguous proxy {flag}")
    return args.index(flag) + 1
def active_generation(config: Config) -> tuple[Generation, Generation]:
    args = cast(list[str], plistlib.loads(config.proxy_plist.read_bytes())["ProgramArguments"])
    port = int(config.control_file.read_text(encoding="ascii"))
    backend = int(args[argument_index(args, "--backend-port")])
    if (Path(args[argument_index(args, "--control-file")]).resolve() != config.control_file.resolve()
            or int(args[argument_index(args, "--listen-port")]) != config.public_port):
        raise RolloutError("STOP: proxy control file or listener mismatch")
    if port != backend:
        if not config.dry_run:
            raise RolloutError("STOP: port.txt / --backend-port mismatch")
        print("STOP: port.txt / --backend-port mismatch")
    blue, green = generation(config.blue_plist, config.profile), generation(config.green_plist, config.profile)
    ports = (blue.port, green.port, config.public_port)
    if (len(set(ports)) != 3 or not all(0 < item <= 65535 for item in ports)
            or blue.label == green.label or blue.state == green.state):
        raise RolloutError("STOP: invalid or overlapping generation configuration")
    return choose_generation(port, blue, green)
def replace(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), path.stat().st_mode & 0o777 if path.exists() else 0o600)
            _ = handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
def publish(port_txt: Path, port: int, pid: int) -> None:
    replace(port_txt, f"{port}\n".encode("ascii"))
    os.kill(pid, signal.SIGHUP)
Runner = Callable[[Sequence[str], float], str]
Opener = Callable[[Request, float], HTTPResponse]
T = TypeVar("T")
def run_command(argv: Sequence[str], timeout: float) -> str:
    try:
        return subprocess.check_output(argv, timeout=timeout, stderr=subprocess.DEVNULL, text=True)
    except (OSError, subprocess.SubprocessError):
        raise RolloutError(f"{argv[0]} {argv[1]} failed") from None
def open_local(request: Request, timeout: float) -> HTTPResponse:
    director = OpenerDirector()  # Без редиректов и прокси из окружения.
    director.add_handler(HTTPHandler())
    return cast(HTTPResponse, director.open(request, timeout=timeout))
@dataclass
class Rollout:
    config: Config
    runner: Runner
    opener: Opener
    _snapshots: tuple[Snapshot, ...] = field(init=False, default=(), repr=False)
    phase: str = field(init=False, default="A")
    def probe(self, port: int, path: str, timeout: float, token: str = "", data: bytes | None = None) -> tuple[object, Identity, bool]:
        headers = {"Connection": "close", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(f"http://127.0.0.1:{port}{path}", data, headers)
        try:
            with self.opener(request, timeout) as response:
                if response.status != 200:
                    error = NotReady if response.status >= 500 else RolloutError
                    raise error(f"{path}: HTTP {response.status}")
                identity = (response.headers.get("X-Bridge-Git-Head-Sha", ""), response.headers.get("X-Bridge-Boot-Ts", ""))
                if len(raw := response.read(self.config.response_bytes + 1)) > self.config.response_bytes:
                    raise RolloutError(f"{path}: response too large")
                return json.loads(raw), identity, response.headers.get("X-Bridge-Draining", "false").lower() != "false"
        except (OSError, HTTPException):
            raise NotReady(f"{path}: connection failed") from None
        except ValueError:
            raise RolloutError(f"{path}: invalid response") from None
    def wait(self, probe: Callable[[float], T]) -> T:
        deadline = time.monotonic() + self.config.ready_timeout_s  # Новое окно готовности на каждом этапе.
        while True:
            try:
                return probe(max(0.0, deadline - time.monotonic()))
            except NotReady as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RolloutError(f"readiness timeout: {exc}") from None
                time.sleep(min(self.config.poll_interval_s, remaining))
    def health(self, port: int, timeout: float) -> Identity:
        body, identity, draining = self.probe(port, "/health", timeout)
        status = cast(dict[str, object], body) if isinstance(body, dict) else {}
        if status.get("ok") is not True or draining or status.get("draining") is True or not all(identity):
            raise NotReady("/health: ok is not true, draining or missing build identity")
        return identity
    def readiness(self, candidate_port: int, expected_sha: str, auth_token_reader: Callable[[], str]) -> Identity:
        token = auth_token_reader()
        identity = self.wait(lambda limit: self.health(candidate_port, limit))
        if identity[0] != expected_sha:
            raise RolloutError("candidate SHA mismatch")
        _ = self.wait(lambda limit: self.probe(candidate_port, "/v1/models", limit, token))
        if model := self.config.chat_probe_model:
            body = json.dumps({"model": model, "messages": [{"role": "user", "content": "Reply OK."}]}).encode()
            _ = self.probe(candidate_port, "/v1/chat/completions", self.config.ready_timeout_s, token, body)
        return identity
    def validate_new(self, expected: Identity) -> None:
        def check(limit: float) -> None:
            if self.health(self.config.public_port, limit) != expected:
                raise NotReady("proxy route identity mismatch")
        self.wait(check)
    def metadata(self, label: str, field: str) -> int:
        output = self.runner(["launchctl", "print", f"{self.config.domain}/{label}"], self.config.ready_timeout_s)
        match = re.findall(rf"^[ \t]*{field}[ \t]*=[ \t]*(\d+)[ \t]*$", output, re.MULTILINE)
        if len(match) == 1:
            return int(cast(str, match[0]))
        raise RolloutError(f"launchctl print: missing or ambiguous {field}")
    def switch(self, active: Generation, candidate: Generation) -> None:
        c = self.config
        installed = tuple(c.launch_agents / f"{item.label}.plist" for item in (active, candidate))
        paths = (c.control_file, c.proxy_plist, *installed)
        if len(set(path.resolve() for path in (*paths, active.plist_path, candidate.plist_path))) != 6:
            raise RolloutError("STOP: overlapping rollout files")
        preflight(c.profile, active, candidate, self.runner, c.ready_timeout_s, c.min_free_memory_mb)
        self._snapshots = tuple(Snapshot.read(path) for path in paths)
        proxy = cast(dict[str, object], plistlib.loads(c.proxy_plist.read_bytes()))
        old = self.health(active.port, c.ready_timeout_s)
        self.validate_new(old)
        label = cast(str, proxy["Label"])
        pid = self.metadata(label, "pid") if c.proxy_pid is None else c.proxy_pid
        if pid <= 1:
            raise RolloutError("STOP: invalid proxy PID")
        sha = self.runner(["git", "-C", str(candidate.release), "rev-parse", "HEAD"], c.ready_timeout_s).strip()
        args = cast(list[str], proxy["ProgramArguments"])
        args[argument_index(args, "--backend-port")] = str(candidate.port)
        aligned, candidate_bytes = plistlib.dumps(proxy, sort_keys=False), candidate.plist_path.read_bytes()
        _ = self.runner(["launchctl", "bootstrap", c.domain, str(candidate.plist_path)], c.ready_timeout_s)
        try:
            print_timeout = self.metadata(candidate.label, "exit timeout")
            check_exit_timeout(print_timeout, candidate.exit_timeout)
            identity = self.readiness(candidate.port, sha, lambda: auth_token(c.profile))
            if identity == old or tuple(Snapshot.read(path) for path in paths) != self._snapshots:
                raise RolloutError("STOP: ambiguous candidate identity or rollout files changed")
            if c.proxy_pid is None and self.metadata(label, "pid") != pid:
                raise RolloutError("STOP: proxy PID changed")
            self.validate_new(old)
            self.phase = "B"
            publish(c.control_file, candidate.port, pid)
            replace(c.proxy_plist, aligned)
            replace(installed[1], candidate_bytes)
            self.validate_new(identity)
            self.phase = "C"
            if c.profile.pre_drain_path:  # старое поколение дренируется до bootout; сбой не молчит
                pre_drain(self, active.port, c.profile.pre_drain_path, auth_token(c.profile), request_s=c.ready_timeout_s,
                          total_s=c.pre_drain_timeout_s, poll_s=c.poll_interval_s)
            _ = self.runner(["launchctl", "bootout", f"{c.domain}/{active.label}"], active.exit_timeout + c.ready_timeout_s)
            installed[0].unlink(missing_ok=True)
        except (Exception, KeyboardInterrupt):
            self.rollback(candidate, old, pid, aligned, candidate_bytes)
            raise
    def rollback(self, candidate: Generation, old: Identity, pid: int, proxy: bytes, rendered: bytes) -> None:
        bootout = ["launchctl", "bootout", f"{self.config.domain}/{candidate.label}"]
        try:
            if not decide_recovery(self.phase):
                _ = self.runner(bootout, self.config.ready_timeout_s)
                return
            control, startup, active, installed = self._snapshots
            assert control.data is not None
            if self.health(int(control.data), self.config.ready_timeout_s) != old:
                raise RolloutError("old generation changed")
            for snapshot, written in ((active, active.data), (startup, proxy),
                                      (control, f"{candidate.port}\n".encode("ascii")), (installed, rendered)):
                if snapshot is installed:
                    os.kill(pid, signal.SIGHUP)
                    self.validate_new(old)
                    _ = self.runner(bootout, self.config.ready_timeout_s)
                if (current := Snapshot.read(snapshot.path).data) not in (snapshot.data, written):
                    raise RolloutError("rollout file changed externally")
                if current != snapshot.data:
                    if snapshot.data is None:
                        snapshot.path.unlink()
                    else:
                        replace(snapshot.path, snapshot.data)
        except (RuntimeError, OSError) as exc:
            raise RolloutError(f"rollback failed: {exc}") from exc
def validate_numbers(config: Config) -> None:
    """Конечные положительные таймауты и неотрицательный порог памяти — до любых мутаций."""
    for name in ("ready_timeout_s", "poll_interval_s", "pre_drain_timeout_s"):
        _ = validate_finite_float(getattr(config, name), name, allow_zero=False)
    if config.min_free_memory_mb is not None:
        _ = validate_finite_float(config.min_free_memory_mb, "min_free_memory_mb", allow_zero=True)
    if not (math.isfinite(config.response_bytes) and config.response_bytes > 0):
        raise RolloutError("response size must be positive and finite")


def rollout(config: Config, runner: Runner = run_command, opener: Opener = open_local) -> None:
    validate_numbers(config)
    try:
        lock_path = config.control_file.with_name("rollout.lock")
        if not config.dry_run and not lock_path.exists():
            _ = active_generation(config)
        with nullcontext() if config.dry_run else lock_path.open("a") as lock:
            if lock is not None:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            active, candidate = active_generation(config)
            if active.workspace == candidate.workspace or active.release == candidate.release:
                print("WARNING: shared workspace or release directory")
            if config.dry_run:
                print(f"dry-run: {active.label} ({active.port}) -> {candidate.label} ({candidate.port})")
            else:
                Rollout(config, runner, opener).switch(active, candidate)
    except BlockingIOError:
        raise RolloutError("STOP: rollout.lock is held") from None
    except (OSError, ValueError, KeyError, TypeError, IndexError, plistlib.InvalidFileException):
        raise RolloutError("STOP: invalid rollout files or operating-system failure") from None
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name, kind, fallback in (
        ("control-file", Path, None), ("proxy-plist", Path, None), ("blue-plist", Path, None),
        ("green-plist", Path, None), ("launch-agents", Path, None), ("domain", str, f"gui/{os.getuid()}"),
        ("public-port", int, None), ("proxy-pid", int, None), ("ready-timeout-s", float, "30"),
        ("poll-interval-s", float, "0.5"), ("response-bytes", int, "1048576"), ("chat-probe-model", str, None),
        ("pre-drain-timeout-s", float, "900"), ("min-free-memory-mb", float, None), ("profile", str, "hub"),
    ):
        default = os.environ.get("BRIDGE_ROLLOUT_" + name.upper().replace("-", "_"), fallback)
        _ = parser.add_argument(f"--{name}", type=kind, default=default, required=kind is Path and default is None,
                                choices=tuple(PROFILES) if name == "profile" else None)
    _ = parser.add_argument("--dry-run", action="store_true", default=os.environ.get("BRIDGE_ROLLOUT_DRY_RUN") == "1")
    args = cast(Config, cast(object, parser.parse_args(argv)))
    profile = PROFILES[cast(str, cast(object, args.profile))]
    try:
        rollout(Config(args.control_file, args.proxy_plist, args.blue_plist, args.green_plist, args.launch_agents,
                       args.domain, args.public_port or profile.public_port, args.ready_timeout_s, args.poll_interval_s,
                       args.response_bytes, args.proxy_pid, args.chat_probe_model, args.dry_run, profile,
                       args.pre_drain_timeout_s, args.min_free_memory_mb))
    except RolloutError as exc:
        parser.exit(1, f"{exc}\n")
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
