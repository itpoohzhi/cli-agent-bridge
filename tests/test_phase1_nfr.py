"""Phase 1 NFR benchmarks and frozen contract guards (CLM-01, CLM-08, CLM-12)."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType
from urllib.request import Request

from adapters.bridge_env_io import load_effective_bridge_config
from core.bridge_env_schema import parse_common_env
from deploy.bridge_launch_command import build_launch_spec
from deploy.rollout_driver import Rollout
from deploy.rollout_model import HUB_PROFILE
from deploy.rollout_transaction import Config

REPO_ROOT = Path(__file__).resolve().parent.parent

FROZEN_ACCEPT_PROXY_SHA256 = (
    "374cb581537833c09fb8b0a1ccf4144e1209212a428a67ae3d602d038bbd69d2"
)
EXPECTED_HEALTH_KEYS = frozenset(
    {"ok", "transport", "model", "active", "max_concurrent", "tool_emulation", "uptime_s"}
)


def _percentile_ms(samples_ms: Sequence[float], pct: float) -> float:
    """Return nearest-rank percentile (0 < pct <= 100) in milliseconds."""
    assert samples_ms, "samples must be non-empty"
    ordered = sorted(samples_ms)
    index = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[index]


def _build_40_key_common_env_bytes(ledger_path: str) -> bytes:
    """Construct a valid 40-key common env payload for the hub profile."""
    lines = [
        "# Phase 1 NFR benchmark common env (40 valid hub keys)",
        f'BRIDGE_OPERATION_LEDGER_PATH={json.dumps(ledger_path)}',
        'BRIDGE_DURABLE_RETRY_LEDGER="false"',
        'BRIDGE_MAX_CONCURRENT="128"',
        'BRIDGE_MAX_HTTP_CONNECTIONS="128"',
        'BRIDGE_EXIT_TIMEOUT_S="30"',
        'BRIDGE_NONSTREAM_FIRST_PROGRESS_TIMEOUT_S="840"',
        'BRIDGE_INSTR_LIMIT="100000"',
        'BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB="2048"',
    ]
    for idx in range(32):
        lines.append(f'BRIDGE_NFR_BENCH_KEY_{idx:02d}={json.dumps(f"val-{idx:02d}")}')
    return ("\n".join(lines) + "\n").encode("utf-8")


def _extract_hub_health_send_call(server_source: str) -> ast.Call:
    """Locate the `self._send(200, {...}, extra_headers={...})` call in `/health`."""
    tree = ast.parse(server_source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != "do_GET":
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.If):
                continue
            if "/health" not in ast.unparse(stmt.test):
                continue
            for inner in ast.walk(stmt):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "_send"
                ):
                    return inner
    raise AssertionError("server.py do_GET /health _send(...) call not found")


def _literal_dict_keys(node: ast.AST) -> set[str]:
    """Extract string literal keys from an AST Dict node."""
    assert isinstance(node, ast.Dict), f"expected dict literal, got {type(node).__name__}"
    keys: set[str] = set()
    for key in node.keys:
        if key is None:
            continue
        assert isinstance(key, ast.Constant) and isinstance(key.value, str)
        keys.add(key.value)
    return keys


class _StubResponse:
    """Minimal HTTP response context manager for `Rollout.probe` contract verification."""

    def __init__(self, body: dict[str, object], headers: dict[str, str], status: int = 200) -> None:
        self.status = status
        self.headers = headers
        self._raw = json.dumps(body).encode("utf-8")

    def read(self, n: int = -1) -> bytes:
        return self._raw[:n] if n >= 0 else self._raw

    def __enter__(self) -> _StubResponse:
        return self

    def __exit__(
        self, _exc_type: type[BaseException] | None, _exc: BaseException | None, _tb: TracebackType | None
    ) -> None:
        return None


def test_parse_common_env_cold_path_p99_under_20ms() -> None:
    """Cold-path `parse_common_env` over 200 iterations on 40 keys has p99 <= 20.0 ms."""
    raw_bytes = _build_40_key_common_env_bytes("/shared/hub/operation_ledger.sqlite3")
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()

    samples_ms: list[float] = []
    for _ in range(200):
        start = time.perf_counter()
        parsed = parse_common_env(raw_bytes, profile="hub")
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        samples_ms.append(elapsed_ms)
        assert len(parsed.entries) == 40
        assert parsed.sha256 == expected_sha

    p99_ms = _percentile_ms(samples_ms, 99.0)
    assert p99_ms <= 20.0, f"parse_common_env p99={p99_ms:.3f} ms exceeds 20.0 ms budget"


def test_bootstrap_load_and_launch_spec_p99_under_100ms(tmp_path: Path) -> None:
    """`load_effective_bridge_config` + `build_launch_spec` over 50 iterations has p99 <= 100.0 ms."""
    resolved_root = tmp_path.resolve()
    common_env_path = resolved_root / "common.env"
    ledger_path = str(resolved_root / "operation_ledger.sqlite3")
    common_env_path.write_bytes(_build_40_key_common_env_bytes(ledger_path))
    common_env_path.chmod(0o600)

    generation_env = {
        "BRIDGE_COMMON_ENV_FILE": str(common_env_path),
        "BRIDGE_PORT": "19882",
        "BRIDGE_STATE_DIR": str(resolved_root / "state"),
        "BRIDGE_WORKSPACE": str(resolved_root / "workspace"),
        "BRIDGE_KEY": "nfr-secret-placeholder",
    }

    samples_ms: list[float] = []
    for _ in range(50):
        start = time.perf_counter()
        effective = load_effective_bridge_config(profile="hub", generation_env=generation_env)
        spec = build_launch_spec(
            profile="hub",
            repo_root=resolved_root,
            python_bin=sys.executable,
            base_env=generation_env,
        )
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        samples_ms.append(elapsed_ms)
        assert effective.managed is True
        assert spec.effective.managed is True
        assert spec.effective.non_secret_snapshot_sha256 == effective.non_secret_snapshot_sha256
        assert spec.argv == (sys.executable, str(resolved_root / "server.py"))

    p99_ms = _percentile_ms(samples_ms, 99.0)
    assert p99_ms <= 100.0, f"bootstrap p99={p99_ms:.3f} ms exceeds 100.0 ms budget"


def test_accept_proxy_sha256_matches_frozen_baseline() -> None:
    """`deploy/accept_proxy.py` must have 0 bytes changed relative to the Phase 1 baseline."""
    accept_proxy_path = REPO_ROOT / "deploy" / "accept_proxy.py"
    assert accept_proxy_path.is_file(), "deploy/accept_proxy.py is missing"
    actual_sha = hashlib.sha256(accept_proxy_path.read_bytes()).hexdigest()
    assert actual_sha == FROZEN_ACCEPT_PROXY_SHA256, (
        f"deploy/accept_proxy.py SHA-256 drifted: {actual_sha} != {FROZEN_ACCEPT_PROXY_SHA256}"
    )


def test_health_seven_key_and_git_head_sha_header_contract(tmp_path: Path) -> None:
    """Verify `X-Bridge-Git-Head-Sha` header contract and frozen 7-key `/health` payload."""
    server_src = (REPO_ROOT / "server.py").read_text(encoding="utf-8")
    agy_server_src = (REPO_ROOT / "bridges" / "agy-bridge" / "server.py").read_text(encoding="utf-8")
    driver_src = (REPO_ROOT / "deploy" / "rollout_driver.py").read_text(encoding="utf-8")

    assert '"X-Bridge-Git-Head-Sha"' in driver_src
    assert '"X-Bridge-Git-Head-Sha"' in agy_server_src

    send_call = _extract_hub_health_send_call(server_src)
    assert len(send_call.args) >= 2
    health_keys = _literal_dict_keys(send_call.args[1])
    assert health_keys == EXPECTED_HEALTH_KEYS, (
        f"/health 7-key contract drifted: {sorted(health_keys)} != {sorted(EXPECTED_HEALTH_KEYS)}"
    )

    extra_headers_kw = next((kw for kw in send_call.keywords if kw.arg == "extra_headers"), None)
    assert extra_headers_kw is not None, "/health response missing extra_headers"
    header_keys = _literal_dict_keys(extra_headers_kw.value)
    assert "X-Bridge-Git-Head-Sha" in header_keys
    assert "X-Bridge-Boot-Ts" in header_keys

    # Runtime driver verification: Rollout.health extracts X-Bridge-Git-Head-Sha with the 7-key body.
    sample_health: dict[str, object] = {
        "ok": True, "transport": "universal-bridge", "model": "hub",
        "active": 0, "max_concurrent": 128, "tool_emulation": True, "uptime_s": 1,
    }
    assert frozenset(sample_health) == EXPECTED_HEALTH_KEYS

    def _opener(request: Request, _timeout: float) -> _StubResponse:
        assert request.full_url.endswith("/health")
        return _StubResponse(
            sample_health,
            {"X-Bridge-Git-Head-Sha": "deadbeef" * 5, "X-Bridge-Boot-Ts": "1700000000.000"},
        )

    cfg = Config(
        tmp_path / "backend.port", tmp_path / "proxy.plist", tmp_path / "blue.plist",
        tmp_path / "green.plist", tmp_path / "LaunchAgents", "gui/501",
        9882, 5.0, 0.1, 65536, profile=HUB_PROFILE,
    )
    driver = Rollout(config=cfg, runner=lambda _cmd, _t: "", opener=_opener)
    assert driver.health(19882, 1.0) == ("deadbeef" * 5, "1700000000.000")
