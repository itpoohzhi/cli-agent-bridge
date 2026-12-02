"""Тесты W4: zero-I/O SSE-политика claude-p, честный 503 очереди и nofollow home-sync.

Покрытие: фазы SseStreamState (0 байт до заголовков), решения queue_wait по env,
интеграция очереди моста (конфиг :9881, эфемерный порт) с малым ожиданием,
конкурентная синхронизация credentials 0600 и игнор symlink через O_NOFOLLOW,
санитизация хвоста stderr и AST-запрет I/O-импортов в модуле политики.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import socket
import stat
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.claude_home_sync import ClaudeHomeSync, HomeSyncSpec  # noqa: E402
from core.claude_p_sse_policy import (  # noqa: E402
    ClaudeSsePolicyConfig,
    SseStreamState,
    format_sanitized_stderr_tail,
)

REPO = Path(__file__).resolve().parent.parent
BRIDGE_SERVER = REPO / "bridges" / "claude-p-bridge" / "server.py"
POLICY_PATH = REPO / "core" / "claude_p_sse_policy.py"
CRED_FILES = (".credentials.json", "credentials.json", "auth.json")


def _load_bridge():
    """Загружает модуль моста из файла (env читается на импорте)."""
    spec = importlib.util.spec_from_file_location("claude_p_bridge_w4", BRIDGE_SERVER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_keepalive_strictly_after_headers() -> None:
    """Keepalive запрещён до mark_headers_sent: 0 байт до HTTP/1.1 200 OK."""
    state = SseStreamState()
    assert state.headers_sent is False
    assert state.should_emit_keepalive() is False
    state.enter_ttft()
    assert state.should_emit_keepalive() is False
    state.mark_headers_sent()
    assert state.headers_sent is True
    assert state.should_emit_keepalive() is True


def test_phase_transitions_order() -> None:
    """Фазы строго queue_wait -> ttft_pre_header -> post_header, без отката."""
    state = SseStreamState()
    assert state.phase == "queue_wait"
    state.enter_ttft()
    assert state.phase == "ttft_pre_header"
    state.mark_headers_sent()
    assert state.phase == "post_header"
    state.enter_ttft()
    assert state.phase == "post_header"


def test_queue_wait_default_fail_503() -> None:
    """Без env перегрузка очереди даёт честный fail_503 после ожидания."""
    cfg = ClaudeSsePolicyConfig.from_env({})
    assert cfg.queue_overload_action == "fail_503"
    state = SseStreamState()
    assert state.queue_wait_decision(0.0, cfg) == "wait"
    assert state.queue_wait_decision(cfg.pre_header_wait_s + 0.01, cfg) == "fail_503"
    state.mark_headers_sent()
    assert state.queue_wait_decision(cfg.pre_header_wait_s + 0.01, cfg) == "wait"


def test_queue_wait_env_commit_sse() -> None:
    """Env commit_sse и малое ожидание honored; мусорные значения -> дефолт."""
    cfg = ClaudeSsePolicyConfig.from_env(
        {
            "BRIDGE_CLAUDE_P_QUEUE_OVERLOAD_ACTION": "commit_sse",
            "BRIDGE_CLAUDE_P_PRE_HEADER_WAIT_S": "0.05",
        }
    )
    assert cfg.queue_overload_action == "commit_sse"
    assert cfg.pre_header_wait_s == pytest.approx(0.05)
    state = SseStreamState()
    assert state.queue_wait_decision(0.06, cfg) == "commit_sse"
    bad = ClaudeSsePolicyConfig.from_env(
        {"BRIDGE_CLAUDE_P_QUEUE_OVERLOAD_ACTION": "boom", "BRIDGE_CLAUDE_P_PRE_HEADER_WAIT_S": "-1"}
    )
    assert bad.queue_overload_action == "fail_503"
    assert bad.pre_header_wait_s > 0.0


def test_on_done_decision_phases() -> None:
    """Ошибка до заголовков — HTTP-ошибка; после — SSE-ошибка; успех — SSE."""
    state = SseStreamState()
    assert state.on_done_decision(has_error=True) == "http_error"
    assert state.on_done_decision(has_error=False) == "sse_ok"
    state.mark_headers_sent()
    assert state.on_done_decision(has_error=True) == "sse_error"


def _raw_post(port: int) -> tuple[bytes, bytes]:
    """Сырой POST со stream=True: первый recv и остаток ответа (Connection: close)."""
    payload = json.dumps(
        {"model": "claude-sonnet-5-5", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    ).encode("utf-8")
    req = (
        b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        b"Authorization: Bearer test-key\r\nContent-Type: application/json\r\n"
        b"Connection: close\r\nContent-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
    )
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(req)
        first = sock.recv(4096)
        rest = b""
        while chunk := sock.recv(4096):
            rest += chunk
    return first, rest


def test_queue_overload_honest_503_zero_preheader_bytes(monkeypatch) -> None:
    """Очередь моста (:9881-конфиг, эфемерный порт): 0 байт до заголовков, честный 503."""
    monkeypatch.setenv("CLAUDE_P_BRIDGE_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_P_BRIDGE_MAX_CONCURRENT", "1")
    monkeypatch.setenv("CLAUDE_P_BRIDGE_POLL_INTERVAL_S", "0.01")
    monkeypatch.setenv("BRIDGE_CLAUDE_P_PRE_HEADER_WAIT_S", "0.05")
    monkeypatch.setenv("BRIDGE_CLAUDE_P_QUEUE_OVERLOAD_ACTION", "fail_503")
    mod = _load_bridge()
    server = mod.Server(("127.0.0.1", 0), mod.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    assert mod._slots.acquire(timeout=2)  # единственный слот занят — запрос уходит в очередь
    try:
        first, rest = _raw_post(server.server_address[1])
    finally:
        mod._slots.release()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert first.startswith(b"HTTP/1.1 503"), first[:64]
    whole = first + rest
    assert b": keepalive" not in whole  # ноль SSE-байт до заголовков
    assert b"Retry-After: 1" in whole
    assert b"overloaded" in whole


def _seed_real_home(tmp_path: Path) -> tuple[Path, dict[str, bytes]]:
    """Реальный home с regular credentials-файлами; тела для сверки."""
    real = tmp_path / "real"
    claude = real / ".claude"
    claude.mkdir(parents=True)
    bodies = {name: json.dumps({"token": name, "n": 7}).encode() for name in CRED_FILES}
    for name, body in bodies.items():
        (claude / name).write_bytes(body)
    return real, bodies


def test_concurrent_sync_credentials_0600_no_corruption(tmp_path) -> None:
    """8 воркеров синхронизируют home: все credentials 0600, JSON цел, 0 tmp-мусора."""
    real, bodies = _seed_real_home(tmp_path)
    home = tmp_path / "iso"
    spec = HomeSyncSpec(claude_home=home, real_home=real)
    sync = ClaudeHomeSync()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: sync.sync_claude_home_files(spec), range(16)))
    dest = home / ".claude"
    for name in CRED_FILES:
        path = dest / name
        assert stat.S_ISREG(path.lstat().st_mode)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert json.loads(path.read_bytes()) == json.loads(bodies[name])
    assert not list(dest.glob(".tmp_*"))


def test_concurrent_sync_symlinks_ignored_nofollow(tmp_path) -> None:
    """auth.json -> outside и CA-symlink игнорируются O_NOFOLLOW даже конкурентно."""
    real, _ = _seed_real_home(tmp_path)
    claude = real / ".claude"
    outside = tmp_path / "outside.json"
    outside.write_bytes(b'{"evil": true}')
    (claude / "auth.json").unlink()
    (claude / "auth.json").symlink_to(outside)
    (claude / "ca.pem").symlink_to(outside)
    home = tmp_path / "iso"
    spec = HomeSyncSpec(claude_home=home, real_home=real, ca_files=("ca.pem",))
    sync = ClaudeHomeSync()
    assert sync.read_regular_nofollow(claude / "auth.json") is None
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: sync.sync_claude_home_files(spec), range(16)))
    dest = home / ".claude"
    assert not (dest / "auth.json").exists()
    assert not (dest / "ca.pem").exists()
    for name in (".credentials.json", "credentials.json"):
        assert b"evil" not in (dest / name).read_bytes()
        json.loads((dest / name).read_bytes())
    assert outside.read_bytes() == b'{"evil": true}'  # внешний файл не тронут


def test_stderr_tail_redacted_single_line_512b() -> None:
    """Хвост stderr: секрет Bearer скрыт, одна строка, <= 512 байт; rc=0 -> пусто."""
    cfg = ClaudeSsePolicyConfig.from_env({})
    raw = "boom\nAuthorization: Bearer sk-secret-1234567890abcdef\n" + "x" * 2000
    out = format_sanitized_stderr_tail(raw, 1, cfg=cfg)
    assert out
    assert "sk-secret-1234567890abcdef" not in out
    assert "\n" not in out and "\r" not in out
    assert len(out.encode("utf-8")) <= 512
    assert format_sanitized_stderr_tail(raw, 0, cfg=cfg) == ""
    off = ClaudeSsePolicyConfig.from_env({"BRIDGE_CLAUDE_P_LOG_STDERR_ON_FAIL_ENABLED": "0"})
    assert format_sanitized_stderr_tail(raw, 1, cfg=off) == ""


def test_policy_module_zero_io_imports_ast() -> None:
    """AST: модуль политики не импортирует I/O и не вызывает open."""
    tree = ast.parse(POLICY_PATH.read_text(encoding="utf-8"))
    banned = {
        "os", "sys", "socket", "subprocess", "http", "pathlib", "io",
        "tempfile", "shutil", "threading", "time", "logging", "requests",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            roots = [(node.module or "").split(".")[0]]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "open"
            continue
        else:
            continue
        assert not banned.intersection(roots), roots
