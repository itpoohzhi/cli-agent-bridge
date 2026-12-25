"""Adversarial QA: scope/trust boundaries, honest failures, log hygiene, fleet delta, M-MOD AST oracles."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from adapters.passthrough_adapter import PassthroughAdapter  # noqa: E402
from core.provider_route_scope import backend_matches_provider, scope_routes  # noqa: E402
from core.resident_failover import maybe_raise_sse_precommit_refusal  # noqa: E402
from core.route_attempts import AttemptPhase, AttemptState, RouteRefusal  # noqa: E402
from tests.test_sonnet_bridge_failover import (  # noqa: E402
    BRIDGE, SONNET, _agy_missing, _bridge_json_ok, _bridge_sse_ok,
    _gateway, _go_json_ok, _never_turn, _post, _resident_error,
    isolated_runtime,  # noqa: F401
)

BASE = "46e68a1ebfe94abdce318072668086e40ed94d61"
# Reviewed post-integration ratchet; independent of the historical Sonnet diff.
RATCHET_REF = "bdd278db92e12c8034588d8993430e9c6596a981"
SMALL_PY = ("core/resident_failover.py", "tests/test_sonnet_bridge_failover.py", "tests/test_sonnet_bridge_adversarial.py", "tests/test_sonnet_bridge_auth.py")
MONOLITH_CEILINGS: tuple[tuple[str, int], ...] = (
    ("server.py", 7828), ("core/passthrough_facade.py", 349),
    ("core/http_post_ingress.py", 303), ("core/http_post_routing.py", 352),
    ("core/route_attempts.py", 587),
)


def _git_show(spec: str) -> str:
    return subprocess.run(["git", "show", spec], cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8")


def _monolith_base() -> str:
    configured = os.environ.get("MONOLITH_BASE_REF", "").strip()
    if configured:
        return configured
    result = subprocess.run(["git", "rev-parse", f"{RATCHET_REF}^{{commit}}"], cwd=ROOT, capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout.strip():
        pytest.fail("monolith ratchet unresolved: set MONOLITH_BASE_REF or fetch the reviewed commit")
    return result.stdout.strip()


ZERO_GROWTH_MONOLITHS = frozenset({"server.py", "core/route_attempts.py", "core/passthrough_facade.py"})


def _assert_monolith_numstat(rows: list[list[str]]) -> None:
    changed = {row[2] for row in rows}
    assert changed <= ZERO_GROWTH_MONOLITHS, changed
    for added, deleted, path in rows:
        if path not in ZERO_GROWTH_MONOLITHS:
            assert int(added) == 0 and int(deleted) == 0, (path, added, deleted)
        else:
            assert int(added) - int(deleted) <= 0, (path, added, deleted)


def test_cross_owner_exclusion_scope_fail_closed() -> None:
    assert server.PROVIDER_SCOPES["claude-code"] == ("claude-p-bridge",)
    backends = {bid: SimpleNamespace(owned_by=owner) for bid, owner in (
        ("claude-p", "claude-p-bridge"), (BRIDGE, "claude-p-bridge"),
        ("opencode-go-claude", "opencode-go-claude"), ("agy", "agy-bridge"))}
    scopes = server.PROVIDER_SCOPES
    assert backend_matches_provider(BRIDGE, "claude-code", scopes, backends) is True
    assert backend_matches_provider("claude-p", "claude-code", scopes, backends) is True
    assert backend_matches_provider("opencode-go-claude", "claude-code", scopes, backends) is False
    assert backend_matches_provider("agy", "claude-code", scopes, backends) is False
    routes = [SimpleNamespace(backend=bid) for bid in ("claude-p", BRIDGE, "opencode-go-claude", "agy")]
    kept = scope_routes(routes, "claude-code", scopes, backends)
    assert tuple(r.backend for r in kept) == ("claude-p", BRIDGE)


@pytest.mark.parametrize("path", ["/v1/providers/no-such/v1/chat/completions", "/v1/providers/no-such/chat/completions"])
def test_unknown_provider_404_both_forms(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    with _gateway(monkeypatch, _never_turn, _bridge_json_ok, _agy_missing, _go_json_ok) as (port, bridge_up, agy_up, go_up):
        status, _hdrs, _raw = _post(port, path, SONNET)
    assert status == 404 and bridge_up.post_count == 0 and agy_up.post_count == 0 and go_up.post_count == 0


@pytest.mark.parametrize("url", ["http://10.0.0.5:9881/v1", "http://example.com/v1", "https://127.0.0.1:9881/v1", "http://127.0.0.1:9881/other"])
def test_non_loopback_base_url_rejected_by_existing_policy(url: str) -> None:
    cat: dict[str, Any] = {"schema": 3, "models": {}, "backends": {}}
    cfg = {"kind": "passthrough", "base_url": url, "enabled": True, "max_concurrent": 1, "owned_by": "claude-p-bridge"}
    with pytest.raises(ValueError, match="backend_base_url_invalid"):
        PassthroughAdapter(BRIDGE, cfg, lambda: cat, server)


def test_bridge_unavailable_honest_terminal_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_ctx: Any, _sse: Any) -> Any:
        raise _resident_error(502, "resident_dispatch_failed")

    def bridge_down(up: Any, handler: Any, _body: bytes) -> None:
        up.json(handler, {"error": {"type": "upstream_error", "code": "bridge_down", "message": "bridge down"}}, status=502)

    with _gateway(monkeypatch, fail, bridge_down, _agy_missing, _go_json_ok) as (port, bridge_up, agy_up, go_up):
        status, _hdrs, raw = _post(port, "/v1/chat/completions", SONNET)
    assert status == 503 and b"missing_5_5_on_account" in raw and b"from-bridge" not in raw
    assert bridge_up.post_count == 1 and agy_up.post_count == 1 and go_up.post_count == 0


@pytest.mark.parametrize("mode", ["committed", "headers_sent", "live_chunk"])
def test_postcommit_no_replay_to_bridge(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    stream = mode == "live_chunk"

    def fail(ctx: Any, sse: Any) -> Any:
        handler = ctx.handler
        if mode == "committed":
            handler._transport_attempt.advance_to(AttemptPhase.COMMITTED)
        elif mode == "headers_sent":
            handler._send(200, {"id": "early", "choices": []})
            handler._headers_already_sent = True
        else:
            assert sse is not None and sse("content", "partial") is True
        raise _resident_error(502, "resident_turn_failed")

    respond = _bridge_sse_ok if stream else _bridge_json_ok
    with _gateway(monkeypatch, fail, respond, _agy_missing, _go_json_ok) as (port, bridge_up, agy_up, _go_up):
        status, _hdrs, raw = _post(port, "/v1/chat/completions", SONNET, stream=stream)
    assert bridge_up.post_count == 0 and agy_up.post_count == 0
    assert status == (502 if mode == "committed" else 200) and b"from-bridge" not in raw


def _log_handler(logs: list[str]) -> SimpleNamespace:
    attempt = SimpleNamespace(state=AttemptState(phase=AttemptPhase.CONNECTING, committed=False))
    return SimpleNamespace(_transport_attempt=attempt, _headers_already_sent=False,
                           log_message=lambda fmt, *args: logs.append(fmt % args))


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_log_sanitization_env_gate_single_event(monkeypatch: pytest.MonkeyPatch, enabled: str) -> None:
    monkeypatch.setenv("BRIDGE_RESIDENT_PRECOMMIT_CODE_LOG_ENABLED", enabled)
    logs: list[str] = []
    lease = SimpleNamespace(record_failure=lambda exc: None)
    exc = _resident_error(502, "bad\ncode=200 injected", "prompt secret sk-ant-0123456789")
    with pytest.raises(RouteRefusal):
        maybe_raise_sse_precommit_refusal(_log_handler(logs), lease, exc, 0)
    assert len(logs) == (1 if enabled == "true" else 0)
    for line in logs:
        assert line.startswith("resident_precommit_refusal status=502 code=unknown exc_class=ResidentTurnError reason=")
        assert "sk-ant" not in line and "0123456789" not in line and "\n" not in line and "\r" not in line and "code=200" not in line


def test_log_ineligible_errors_emit_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_RESIDENT_PRECOMMIT_CODE_LOG_ENABLED", "true")
    logs: list[str] = []
    lease = SimpleNamespace(record_failure=lambda exc: None)
    cases = ((RuntimeError("not resident"), 0), (_resident_error(502, "resident_turn_failed"), 3))
    for exc, live_sent in cases:
        assert maybe_raise_sse_precommit_refusal(_log_handler(logs), lease, exc, live_sent) is None
    assert logs == [] and lease.record_failure is not None


def test_fleet_delta_only_allowed_additions() -> None:
    # Later provider/catalogue waves are intentional. Freeze their measured state;
    # any subsequent edit still needs explicit review of this exact snapshot.
    raw = (ROOT / "fleet.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "acb9b77f8cdd82491013dfbfa1e09a6305bf4559a33b473725312199dd0bbd2e"
    cur = json.loads(raw)
    # Single-bridge: agy хостится хабом нативно (kind: agy), без внешнего passthrough.
    assert cur["backends"]["agy"]["kind"] == "agy"
    models = {m["id"]: m for m in cur["models"]}
    routes = models[SONNET]["routing"]["routes"]
    assert any(r["backend"] == "agy" and r["weight"] == 0 for r in routes)
    routes = models["claude-haiku-5-5"]["routing"]["routes"]
    assert any(r["backend"] == "opencode-go-claude" and r["weight"] == 100 for r in routes)


def _complexity(node: ast.AST) -> int:
    score = 1
    for child in ast.walk(node):
        if isinstance(child, (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.IfExp)):
            score += 1
        elif isinstance(child, ast.BoolOp):
            score += len(child.values) - 1
        elif isinstance(child, ast.comprehension):
            score += len(child.ifs)
    return score


def _arg_count(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    args = node.args
    return len(args.posonlyargs) + len(args.args) + len(args.kwonlyargs) + (args.vararg is not None) + (args.kwarg is not None)


def test_modularity_file_and_function_budgets() -> None:
    for rel in SMALL_PY:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert len(text.splitlines()) <= 300, rel
    for rel in SMALL_PY:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.end_lineno - node.lineno + 1 <= 40, (rel, node.name)
                assert _arg_count(node) <= 5, (rel, node.name)
                assert _complexity(node) <= 10, (rel, node.name)


def _import_roots(tree: ast.AST) -> frozenset[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return frozenset(roots)


def test_dependency_dag_no_core_server_no_new_imports() -> None:
    tree = ast.parse((ROOT / "core/resident_failover.py").read_text(encoding="utf-8"))
    roots = _import_roots(tree)
    assert "server" not in roots and "adapters" not in roots
    assert roots == frozenset({"__future__", "inspect", "json", "os", "re", "zlib", "collections", "typing", "core"})
    assert {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} == {
        "__future__", "collections.abc", "typing", "core.route_attempts", "core.runtime_env",
        "core.stdio_resident.resident_poll_slice", "core.stdio_resident.sse_error_bridge",
        "core.stdio_resident.turn_error_sse",
    }
    for domain in ("core/transport_routing.py", "core/routing_contract.py", "core/provider_route_scope.py"):
        domain_roots = _import_roots(ast.parse((ROOT / domain).read_text(encoding="utf-8")))
        assert "server" not in domain_roots and "adapters" not in domain_roots, domain


def _module_names(tree: ast.Module) -> tuple[str, ...]:
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names.extend(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
    return tuple(names)


def test_ownership_no_new_mutable_module_state() -> None:
    for rel in SMALL_PY:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                assert not isinstance(node.value, (ast.List, ast.Dict, ast.Set)), rel
                assert not (isinstance(node.value, ast.Call) and getattr(node.value.func, "id", "") in ("list", "dict", "set")), rel
    base_tree = ast.parse(_git_show(f"{BASE}:core/resident_failover.py"))
    cur_tree = ast.parse((ROOT / "core/resident_failover.py").read_text(encoding="utf-8"))
    assert _module_names(base_tree) == _module_names(cur_tree)


def test_ownership_frozen_monolith_numstat() -> None:
    for rel, ceiling in MONOLITH_CEILINGS:
        path = ROOT / rel
        assert path.exists(), rel
        assert len(path.read_text(encoding="utf-8").splitlines()) <= ceiling, rel
    out = subprocess.run(["git", "diff", "--numstat", _monolith_base(), "--", *(rel for rel, _ in MONOLITH_CEILINGS)], cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8")
    rows = [line.split("\t") for line in out.splitlines() if line.strip()]
    _assert_monolith_numstat(rows)


def test_monolith_guard_rejects_violations(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(AssertionError):
        _assert_monolith_numstat([["200", "200", "core/http_post_ingress.py"]])
    with pytest.raises(AssertionError):
        _assert_monolith_numstat([["5", "2", "server.py"]])
    monkeypatch.delenv("MONOLITH_BASE_REF", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="unresolved"))
    with pytest.raises(pytest.fail.Exception):
        _monolith_base()
