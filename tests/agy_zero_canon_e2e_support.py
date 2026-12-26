from __future__ import annotations

# Harness support for in-process agy Zero-Canon HTTP E2E tests.
import http.client
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import server as hub_server  # noqa: E402
from adapters.agy_adapter import AgyBackendAdapter  # noqa: E402
from adapters.agy_config import AgyConfigResolver  # noqa: E402
from adapters.agy_runtime import AgyRuntime  # noqa: E402
from adapters.agy_state import AgyAdapterState  # noqa: E402
from core.agy_zero_canon import AGY_CANON_FILE_NAMES, AGY_ZC_AUTH_RELPATHS  # noqa: E402
from core.model_penalty import ModelPenaltyTracker  # noqa: E402
from tests.bridge_testlib import load_raw_fleet  # noqa: E402

MODEL = "gemini-4-hydrogen"
AUTH_KEY = "test-key"
MARKER = "ZERO_CANON_E2E_OK"
FAKE_EGRESS_HOST = "127.0.0.1"
FAKE_FRONT_PORT = 20920
FAKE_GEOROUTER_PORT = 20921


@dataclass
class Harness:
    port: int
    root: Path
    real_home: Path
    reports: list[Path]
    server: ThreadingHTTPServer
    thread: threading.Thread

    def post(
        self,
        payload: dict[str, Any],
        headers: Mapping[str, str] | None = None,
        *,
        connection: http.client.HTTPConnection | None = None,
    ) -> tuple[int, bytes]:
        own = connection is None
        conn = connection or http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        req_headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + AUTH_KEY,
            "Connection": "keep-alive",
        }
        req_headers.update(headers or {})
        try:
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=json.dumps(payload).encode("utf-8"),
                headers=req_headers,
            )
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            if own:
                conn.close()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


_STUB = textwrap.dedent(
    """
    import json, os, sys
    from pathlib import Path
    args = sys.argv[1:]
    idx = args.index('--e2e-report')
    argv, report_path = args[:idx], Path(args[idx + 1])
    home, cwd = Path(os.environ.get('HOME', '')), Path.cwd()
    report = {
        'home': str(home), 'xdg_config_home': os.environ.get('XDG_CONFIG_HOME', ''),
        'cwd': str(cwd), 'argv': argv,
        'cwd_entries': sorted(p.name for p in cwd.iterdir()),
        'home_files': sorted(str(p.relative_to(home)) for p in home.rglob('*') if p.is_file()),
    }
    report_path.write_text(json.dumps(report), encoding='utf-8')
    text = 'ZERO_CANON_E2E_OK'
    print(json.dumps({'type': 'assistant', 'text': text, 'message': {
        'role': 'assistant', 'content': [{'type': 'text', 'text': text}],
    }}), flush=True)
    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,
        'result': text, 'text': text, 'session_id': 'agy-e2e', 'num_turns': 1}), flush=True)
    """
).lstrip()


def seed_home(home: Path, *, auth: bool) -> None:
    home.mkdir(parents=True)
    if auth:
        for rel in AGY_ZC_AUTH_RELPATHS:
            target = home / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("{}", encoding="utf-8")
    settings = home / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("{}", encoding="utf-8")
    egress_payload = {
        "front_alive": True,
        "georouter_alive": True,
        "front_host": FAKE_EGRESS_HOST,
        "front_port": FAKE_FRONT_PORT,
        "georouter_host": FAKE_EGRESS_HOST,
        "georouter_port": FAKE_GEOROUTER_PORT,
        "proxy_url": f"http://{FAKE_EGRESS_HOST}:{FAKE_FRONT_PORT}",
    }
    egress_bin = home / ".config" / "antigravity-egress" / "bin" / "agy-egress-env"
    egress_bin.parent.mkdir(parents=True, exist_ok=True)
    egress_bin.write_text(
        f"#!/usr/bin/env python3\nprint({json.dumps(egress_payload)!r})\n",
        encoding="utf-8",
    )
    egress_bin.chmod(0o755)
    for name in AGY_CANON_FILE_NAMES:
        target = home / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("decoy", encoding="utf-8")


def _make_spawn(stub: Path, root: Path) -> tuple[Callable[..., subprocess.Popen[Any]], list[Path]]:
    reports: list[Path] = []

    def spawn(
        argv: Sequence[str],
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        report = root / f"spawn-{len(reports) + 1}.json"
        reports.append(report)
        cmd = [sys.executable, str(stub), *map(str, argv), "--e2e-report", str(report)]
        opts: dict[str, Any] = {
            "stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL, "env": dict(env or os.environ),
            "cwd": cwd, "start_new_session": True,
        }
        opts.update(kwargs)
        return cast(Any, subprocess.Popen)(cmd, **opts)

    return spawn, reports


def _find_handler() -> type[BaseHTTPRequestHandler]:
    for name in ("HubHandler", "BridgeHandler", "Handler", "RequestHandler"):
        val = getattr(hub_server, name, None)
        if isinstance(val, type) and issubclass(val, BaseHTTPRequestHandler):
            return val
    for val in vars(hub_server).values():
        if isinstance(val, type) and val is not BaseHTTPRequestHandler and issubclass(val, BaseHTTPRequestHandler):
            return val
    raise RuntimeError("server HTTP handler not found")


def _configure_env(tmp_path: Path, monkeypatch: Any, enabled: bool) -> tuple[Path, Path, dict[str, str]]:
    real_home = tmp_path / "real-home"
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    agy_dyn = tmp_path / "agy-dynamic.json"
    agy_dyn.write_text(json.dumps({"AGY_ZERO_CANON_ENABLED": enabled}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("AGY_REAL_HOME", raising=False)
    monkeypatch.setenv("TMPDIR", str(tmp_dir))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(real_home / ".config"))
    monkeypatch.setenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", str(agy_dyn))
    monkeypatch.setenv("AGY_ZERO_CANON_ENABLED", str(enabled).lower())
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "missing-dynamic.json"))
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    return real_home, ws_dir, dict(os.environ)


def _patch_hub(monkeypatch: Any, tmp_path: Path, ws_dir: Path) -> Any:
    fleet = hub_server._build_catalog(load_raw_fleet())
    tok_cache = hub_server.TokenCache(path=tmp_path / ".env", environ={"BRIDGE_KEY": AUTH_KEY})
    patches = {
        "FLEET": fleet, "MODEL_ID": MODEL, "AUTH_KEY": AUTH_KEY, "TOKEN_CACHE": tok_cache,
        "WORKSPACE": ws_dir,
        "_PENALTY_TRACKER": ModelPenaltyTracker(storage_path=tmp_path / "penalties.json", max_start_fails=3),
        "_QUOTA_CB_CACHE": hub_server.QuotaCircuitBreakerCache(tmp_path / "quota.json"),
        "_MODEL_NOTES_FILTER": hub_server.ModelNotesFilter(tmp_path / "notes.md"),
        "RECEIPT_REQUIRED": False, "_canon_seen": {},
        "_canon_cache": {"key": None, "digest": ""},
        "GUARD_PROFILES_DIR": str(tmp_path / "profiles-none"),
        "GUARD_CANON": str(tmp_path / "canon-none.md"),
    }
    for attr, value in patches.items():
        monkeypatch.setattr(hub_server, attr, value, raising=False)
    hub_server._reset_rpc_state()
    return fleet


def _mount_agy(registry: Any, fleet: Any, root: Path, env: Mapping[str, str]) -> list[Path]:
    stub = root / "agy_stub.py"
    stub.write_text(_STUB, encoding="utf-8")
    spawn, reports = _make_spawn(stub, root)
    ns = root / "ns"
    ns.mkdir(parents=True, exist_ok=True)
    state = AgyAdapterState(uuid.uuid4().hex, ns)
    runtime = AgyRuntime(state, AgyConfigResolver(root, env), launcher_path="agy", spawn_fn=spawn)
    if registry.get("agy") is not None:
        registry.unregister("agy")
    adapter = AgyBackendAdapter(
        "agy", {}, lambda: fleet, hub_server,
        release_root=root, namespace_dir=state.namespace_dir, env=env, runtime=runtime,
    )
    assert adapter.startup().ok
    registry.register(adapter)
    return reports


def start_hub(tmp_path: Path, monkeypatch: Any, *, enabled: bool, auth: bool) -> Harness:
    real_home, ws_dir, env_snap = _configure_env(tmp_path, monkeypatch, enabled)
    seed_home(real_home, auth=auth)
    fleet = _patch_hub(monkeypatch, tmp_path, ws_dir)
    registry = hub_server.AdapterRegistry.from_fleet(fleet, hub_server.ADAPTER_KINDS, lambda: fleet, hub_server)
    reports = _mount_agy(registry, fleet, tmp_path, env_snap)
    monkeypatch.setattr(hub_server, "BACKENDS", registry)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _find_handler())
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return Harness(
        port=server.server_address[1], root=tmp_path, real_home=real_home,
        reports=reports, server=server, thread=thread,
    )


def payload(stream: bool, **extra: Any) -> dict[str, Any]:
    return {"model": MODEL, "messages": [{"role": "user", "content": "ping"}], "stream": stream, **extra}


def read_report(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


def sse_docs(text: str) -> list[dict[str, Any]]:
    return [
        cast(dict[str, Any], json.loads(line[5:].strip()))
        for line in text.splitlines()
        if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]")
    ]


def error_message(raw: bytes) -> str:
    error = cast(dict[str, Any], json.loads(raw)).get("error")
    return str(error.get("message", "")) if isinstance(error, Mapping) else str(error or "")


def _choice_text(choice: Mapping[str, Any], section: str) -> str:
    node = choice.get(section)
    if not isinstance(node, Mapping):
        return ""
    value = node.get("content")
    return str(value) if isinstance(value, str) else ""


def assert_content(raw: bytes, stream: bool) -> None:
    if stream:
        text = "".join(
            _choice_text(c, "delta")
            for d in sse_docs(raw.decode("utf-8"))
            for c in d.get("choices", ())
        )
    else:
        choices = cast(dict[str, Any], json.loads(raw)).get("choices")
        assert isinstance(choices, list) and choices
        text = _choice_text(choices[0], "message")
    assert MARKER in text


def assert_sse_error(raw: bytes, message: str) -> None:
    text = raw.decode("utf-8")
    assert "data: [DONE]" in text
    docs = sse_docs(text)
    assert any("error" in doc for doc in docs)
    assert any(message in json.dumps(doc.get("error", {})) for doc in docs)
    for doc in docs:
        for choice in doc.get("choices", ()):
            assert not _choice_text(choice, "delta")


def assert_isolated(report: dict[str, Any], real_home: Path, root: Path) -> None:
    home, cwd = Path(str(report["home"])), Path(str(report["cwd"]))
    assert home != real_home and home.is_relative_to(root)
    assert cwd != real_home and cwd.is_relative_to(root)
    assert Path(str(report["xdg_config_home"])).is_relative_to(home)
    assert "--settings" in report["argv"] and not home.exists() and not cwd.exists()
    home_files = set(report["home_files"])
    assert not any(Path(name).name in AGY_CANON_FILE_NAMES for name in home_files)
    assert not set(report["cwd_entries"]) & set(AGY_CANON_FILE_NAMES)
    for relative in AGY_ZC_AUTH_RELPATHS:
        assert relative in home_files


def assert_standard(report: dict[str, Any], real_home: Path) -> None:
    assert report["home"] == str(real_home)
    assert "--settings" not in report["argv"]
