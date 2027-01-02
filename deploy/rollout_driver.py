# pyright: strict
"""Драйвер blue/green rollout (FSM фаз A/B/C, CLI entrypoint и координация переключения)."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
import fcntl
from http.client import HTTPException
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import sys
import time
from typing import Final, TypeVar, cast
from urllib.request import Request

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core.agy_protocol_parity import evaluate_hub_protocol_parity  # noqa: E402
from deploy import sq_cutover  # noqa: E402
from deploy.rollout_checks import pre_drain, preflight  # noqa: E402
from deploy.rollout_model import (  # noqa: E402
    HUB_PROFILE, PROFILES, Generation, NotReady, RolloutError, ServiceProfile,
    auth_token, generation, validate_finite_float,
)
from deploy.rollout_transaction import (  # noqa: E402
    Config, Identity, Opener, Runner, Snapshot, active_generation, argument_index,
    capture_effective_env_snapshot, check_exit_timeout, choose_generation, decide_recovery,
    open_local, publish, replace, resolve_replace, run_command, validate_numbers,
)

SINGLE_BRIDGE_RETIRE_GUARD: Final[str] = "parity_gate_pass"
T = TypeVar("T")

def verify_single_bridge_parity(reference_keys: Sequence[str]) -> tuple[bool, tuple[str, ...]]:
    """Гейт паритета single-bridge: без зелёного результата снятие :9887 запрещено (AD-004/AD-007)."""
    if not reference_keys:
        return False, ("reference_keys_required",)
    report = evaluate_hub_protocol_parity(reference_keys)
    failures = tuple(report.missing) + tuple(report.unknown)
    return report.gate_pass, failures

@dataclass
class Rollout:
    config: Config
    runner: Runner
    opener: Opener
    _snapshots: tuple[Snapshot, ...] = field(init=False, default=(), repr=False)
    phase: str = field(init=False, default="A")
    last_env_snapshot: dict[str, object] | None = field(init=False, default=None)
    def probe(
        self, port: int, path: str, timeout: float, token: str = "", data: bytes | None = None,
    ) -> tuple[object, Identity, bool]:
        headers = {"Connection": "close", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(f"http://127.0.0.1:{port}{path}", data, headers)
        try:
            with self.opener(request, timeout) as response:
                if response.status != 200:
                    error = NotReady if response.status >= 500 else RolloutError
                    raise error(f"{path}: HTTP {response.status}")
                identity = (
                    response.headers.get("X-Bridge-Git-Head-Sha", ""),
                    response.headers.get("X-Bridge-Boot-Ts", ""),
                )
                if len(raw := response.read(self.config.response_bytes + 1)) > self.config.response_bytes:
                    raise RolloutError(f"{path}: response too large")
                body: object = cast(object, json.loads(raw))
                draining = response.headers.get("X-Bridge-Draining", "false").lower() != "false"
                return body, identity, draining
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
        matches = cast(list[str], re.findall(rf"^[ \t]*{field}[ \t]*=[ \t]*(\d+)[ \t]*$", output, re.MULTILINE))
        if len(matches) == 1:
            return int(matches[0])
        raise RolloutError(f"launchctl print: missing or ambiguous {field}")

    def _plan(self, active: Generation, candidate: Generation, source: Generation | None) -> tuple[Identity, str, int, str, bytes]:
        c = self.config
        installed = tuple(c.launch_agents / f"{item.label}.plist" for item in (active, candidate))
        paths = (c.control_file, c.proxy_plist, *installed)
        if len({path.resolve() for path in (*paths, active.plist_path, candidate.plist_path)}) != 6:
            raise RolloutError("STOP: overlapping rollout files")
        pair = sq_cutover.validation_pair(source, candidate) if isinstance(source, sq_cutover.LegacyDonor) else (active, candidate)
        preflight(c.profile, *pair, self.runner, c.ready_timeout_s, c.min_free_memory_mb, candidate=candidate)
        self.last_env_snapshot = capture_effective_env_snapshot(active, candidate)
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
        return old, label, pid, sha, plistlib.dumps(proxy, sort_keys=False)

    def switch(self, active: Generation, candidate: Generation) -> None:
        c, source = self.config, _sq_source(active, candidate)
        old, label, pid, sha, aligned = self._plan(active, candidate, source)
        candidate_bytes = candidate.plist_path.read_bytes()
        prepared = sq_cutover.prepare_cutover(source, candidate, now_s=time.time()) if source else None
        bootstrapped = False
        try:
            _ = self.runner(["launchctl", "bootstrap", c.domain, str(candidate.plist_path)], c.ready_timeout_s)
            bootstrapped = True
            check_exit_timeout(self.metadata(candidate.label, "exit timeout"), candidate.exit_timeout)
            identity = self.readiness(candidate.port, sha, lambda: auth_token(c.profile))
            if identity == old or any(Snapshot.read(s.path) != s for s in self._snapshots):
                raise RolloutError("STOP: ambiguous candidate identity or rollout files changed")
            if c.proxy_pid is None and self.metadata(label, "pid") != pid:
                raise RolloutError("STOP: proxy PID changed")
            self.validate_new(old)
            self.last_env_snapshot = capture_effective_env_snapshot(active, candidate)
            write_atomic = resolve_replace(replace)
            def publish_candidate(target: Generation) -> None:
                self.phase = "B"
                publish(c.control_file, target.port, pid)
            if prepared is None:
                publish_candidate(candidate)
            else:
                store = sq_cutover.candidate_store(candidate, prepared.budget_s)
                now = time.time()
                _ = sq_cutover.commit_cutover(prepared, lambda: store.load(now), publish_candidate, now_s=now)
            write_atomic(c.proxy_plist, aligned)
            write_atomic(self._snapshots[3].path, candidate_bytes)
            self.validate_new(identity)
            self.phase = "C"
            if c.profile.pre_drain_path:  # старое поколение дренируется до bootout; сбой не молчит
                pre_drain(self, active.port, c.profile.pre_drain_path, auth_token(c.profile),
                          request_s=c.ready_timeout_s, total_s=c.pre_drain_timeout_s, poll_s=c.poll_interval_s)
            _ = self.runner(["launchctl", "bootout", f"{c.domain}/{active.label}"], active.exit_timeout + c.ready_timeout_s)
            self._snapshots[2].path.unlink(missing_ok=True)
        except (Exception, KeyboardInterrupt):
            if bootstrapped or prepared is not None:
                self.rollback(candidate, old, pid, aligned, candidate_bytes, prepared=prepared)
            raise

    def rollback(self, candidate: Generation, old: Identity, pid: int, proxy: bytes, rendered: bytes,
                 *, prepared: sq_cutover.PreparedCutover | None = None) -> None:
        bootout = ["launchctl", "bootout", f"{self.config.domain}/{candidate.label}"]
        route_restored = self.phase == "A"
        try:
            if not decide_recovery(self.phase):
                _ = self.runner(bootout, self.config.ready_timeout_s)
                return
            control, startup, active, installed = self._snapshots
            assert control.data is not None
            if self.health(int(control.data), self.config.ready_timeout_s) != old:
                raise RolloutError("old generation changed")
            write_atomic = resolve_replace(replace)
            for snapshot, written in (
                (active, active.data), (startup, proxy),
                (control, f"{candidate.port}\n".encode("ascii")), (installed, rendered),
            ):
                if snapshot is installed:
                    os.kill(pid, signal.SIGHUP)
                    self.validate_new(old)
                    route_restored = True
                    _ = self.runner(bootout, self.config.ready_timeout_s)
                if (current := Snapshot.read(snapshot.path).data) not in (snapshot.data, written):
                    raise RolloutError("rollout file changed externally")
                if current != snapshot.data:
                    if snapshot.data is None:
                        snapshot.path.unlink()
                    else:
                        write_atomic(snapshot.path, snapshot.data)
        except (RuntimeError, OSError) as exc:
            raise RolloutError(f"rollback failed: {exc}") from exc
        finally:
            if prepared is not None and route_restored:
                _ = sq_cutover.reverse_cutover(prepared.active, candidate, sync_post_publish_quotas=self.phase != "A")

def _sq_source(active: Generation, candidate: Generation) -> Generation | None:
    if candidate.quota_cache_path is None or candidate.sq_checkpoint_path is None:
        return None
    env = sq_cutover.effective_env(active)
    if active.quota_cache_path is None or active.sq_checkpoint_path is None:
        cache = active.quota_cache_path or Path(env.get(sq_cutover.CACHE, sq_cutover.LEGACY_CACHE))
        health = active.sq_checkpoint_path or Path(env.get(sq_cutover.HEALTH, f"{cache}.sq-checkpoint"))
        return sq_cutover.LegacyDonor._make(active._replace(quota_cache_path=cache, sq_checkpoint_path=health))
    paths = (active.quota_cache_path, active.sq_checkpoint_path, candidate.quota_cache_path, candidate.sq_checkpoint_path)
    if active.effective is None or any(map(os.path.lexists, paths)):
        return active
    return active if any(sq_cutover.SQ_FLAGS & e.keys() or os.path.lexists(e.get("BRIDGE_DYNAMIC_CONFIG_PATH", ""))
                         for e in (env, sq_cutover.effective_env(candidate))) else None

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
    options: tuple[tuple[str, Callable[[str], object], str | None], ...] = (
        ("control-file", Path, None), ("proxy-plist", Path, None), ("blue-plist", Path, None),
        ("green-plist", Path, None), ("launch-agents", Path, None), ("domain", str, f"gui/{os.getuid()}"),
        ("public-port", int, None), ("proxy-pid", int, None), ("ready-timeout-s", float, "30"),
        ("poll-interval-s", float, "0.5"), ("response-bytes", int, "1048576"), ("chat-probe-model", str, None),
        ("pre-drain-timeout-s", float, "900"), ("min-free-memory-mb", float, None), ("profile", str, "hub"),
    )
    for name, kind, fallback in options:
        default = os.environ.get("BRIDGE_ROLLOUT_" + name.upper().replace("-", "_"), fallback)
        _ = parser.add_argument(f"--{name}", type=kind, default=default, required=kind is Path and default is None,
                                choices=tuple(PROFILES) if name == "profile" else None)
    _ = parser.add_argument("--dry-run", action="store_true", default=os.environ.get("BRIDGE_ROLLOUT_DRY_RUN") == "1")
    args = cast(Config, cast(object, parser.parse_args(argv)))
    profile = PROFILES[cast(str, cast(object, args.profile))]
    try:
        rollout(Config(
            args.control_file, args.proxy_plist, args.blue_plist, args.green_plist, args.launch_agents,
            args.domain, args.public_port or profile.public_port, args.ready_timeout_s, args.poll_interval_s,
            args.response_bytes, args.proxy_pid, args.chat_probe_model, args.dry_run, profile,
            args.pre_drain_timeout_s, args.min_free_memory_mb,
        ))
    except (RolloutError, sq_cutover.CutoverError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0

_FACADE_EXPORTS: dict[str, object] = dict(
    Config=Config, Generation=Generation, HUB_PROFILE=HUB_PROFILE, PROFILES=PROFILES, Identity=Identity, NotReady=NotReady,
    Opener=Opener, Rollout=Rollout, RolloutError=RolloutError, Runner=Runner, ServiceProfile=ServiceProfile,
    Snapshot=Snapshot, active_generation=active_generation, argument_index=argument_index, auth_token=auth_token,
    check_exit_timeout=check_exit_timeout, choose_generation=choose_generation, decide_recovery=decide_recovery,
    generation=generation, main=main, open_local=open_local, pre_drain=pre_drain, preflight=preflight, publish=publish,
    replace=replace, rollout=rollout, run_command=run_command, validate_finite_float=validate_finite_float,
    validate_numbers=validate_numbers)

def bind_facade(namespace: dict[str, object], module_name: str) -> None:
    """Populate thin compatibility facade `deploy.blue_green_rollout` and run CLI if `__main__`."""
    namespace.update(_FACADE_EXPORTS, os=os, time=time)
    namespace["__all__"] = tuple(_FACADE_EXPORTS)
    if module_name == "__main__":
        raise SystemExit(main())

if __name__ == "__main__":
    raise SystemExit(main())
