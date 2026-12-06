"""Прямой HTTP-барьер AGY: Zero-Canon, kill-switch и отсутствие запуска CLI."""

from __future__ import annotations

import importlib
import importlib.util
import io
import json
import sys
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import Protocol, cast
from unittest.mock import Mock

import pytest

from core.agy_zero_canon import AgyZeroCanonPlan

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = ROOT / "bridges" / "agy-bridge"


class Profile(Protocol):
    """Типизированный контракт динамически загружаемого профиля."""

    def prepare_http_turn(
        self,
        headers: object,
        req: dict[str, object],
        send_error_fn: Callable[[int, str, str], None],
        config_path: Path | None = None,
    ) -> AgyZeroCanonPlan | None: ...

    def resolve_agy_mode(
        self, req: dict[str, object], *, zc_active: bool = False
    ) -> str: ...


@pytest.fixture
def profile(monkeypatch: pytest.MonkeyPatch) -> Profile:
    monkeypatch.setattr(sys, "path", [str(BRIDGE_DIR), *sys.path])
    return cast(
        Profile, cast(object, importlib.import_module("agy_runtime.zero_canon_profile"))
    )


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("AGY_ZERO_CANON_ENABLED", raising=False)
    return tmp_path / "dynamic_config.json"


def _flag(config: Path, enabled: int) -> None:
    _ = config.write_text(
        json.dumps({"AGY_ZERO_CANON_ENABLED": bool(enabled)}), encoding="utf-8"
    )


def _headers(exec_profile: str | None = None) -> Message:
    headers = Message()
    headers["X-Review-Profile"] = "Zero-Canon"
    if exec_profile is not None:
        headers["X-Exec-Profile"] = exec_profile
    return headers


@pytest.mark.parametrize("enabled", (0, 1))
@pytest.mark.parametrize(
    "case",
    (
        ({"agent_tools": True}, None, "zero_canon_capability_forbidden"),
        ({"emulate_tools": True}, None, "zero_canon_capability_forbidden"),
        ({"autonomy": "high"}, None, "zero_canon_capability_forbidden"),
        ({}, "coder", "zero_canon_capability_forbidden"),
        ({"tools": [{"type": "function"}]}, None, "zero_canon_tools_forbidden"),
        (
            {"extra_body": {"review_profile": "standard"}},
            None,
            "zero_canon_capability_forbidden",
        ),
    ),
)
def test_direct_zc_rejects_capabilities(
    profile: Profile,
    config: Path,
    enabled: int,
    case: tuple[dict[str, object], str | None, str],
) -> None:
    _flag(config, enabled)
    payload, exec_profile, code = case
    reject = Mock()
    plan = profile.prepare_http_turn(_headers(exec_profile), payload, reject, config)
    assert plan is None
    assert reject.call_count == 1
    assert reject.call_args.args[:2] == (400, code)


def test_direct_zc_copies_nested_cwd_and_forces_ask(
    profile: Profile,
    config: Path,
) -> None:
    _flag(config, 1)
    original: dict[str, object] = {"cwd": "/tmp", "keep": 1}
    req: dict[str, object] = {"extra_body": original}
    reject = Mock()
    plan = profile.prepare_http_turn(_headers(), req, reject, config)
    assert plan is not None and plan.enabled
    assert plan.use_zc_home and plan.use_empty_cwd
    assert plan.force_disable_slash_commands and plan.isolate_builtin_ro
    assert req == {"extra_body": {"keep": 1}}
    assert original == {"cwd": "/tmp", "keep": 1}
    assert req["extra_body"] is not original
    reject.assert_not_called()
    for payload in ({}, {"agent_tools": True}, {"tools": [{"type": "function"}]}):
        assert profile.resolve_agy_mode(payload, zc_active=True) == "ask"


@pytest.mark.parametrize(
    ("payload", "exec_profile"),
    (
        ({}, None),
        ({"extra_body": {"cwd": "/tmp", "keep": 1}}, None),
        ({"agent_tools": False, "emulate_tools": False, "autonomy": "off"}, None),
    ),
)
def test_direct_zc_disabled_clean_request_returns_503(
    profile: Profile,
    config: Path,
    payload: dict[str, object],
    exec_profile: str | None,
) -> None:
    _flag(config, 0)
    reject = Mock()
    assert (
        profile.prepare_http_turn(_headers(exec_profile), payload, reject, config)
        is None
    )
    assert reject.call_count == 1
    assert reject.call_args.args[:2] == (503, "zero_canon_unsupported_by_driver")


@pytest.mark.parametrize("enabled", (0, 1))
@pytest.mark.parametrize("review", (None, "standard"))
def test_standard_keeps_legacy_modes(
    profile: Profile,
    config: Path,
    enabled: int,
    review: str | None,
) -> None:
    _flag(config, enabled)
    headers = Message()
    if review is not None:
        headers["X-Review-Profile"] = review
    reject = Mock()
    for req, mode in (({"agent_tools": True}, "agent"), ({}, "ask")):
        plan = profile.prepare_http_turn(headers, req, reject, config)
        assert plan is not None and not plan.enabled
        assert not plan.use_zc_home and not plan.use_empty_cwd
        assert profile.resolve_agy_mode(req) == mode
    reject.assert_not_called()


@pytest.fixture
def server(profile: Profile, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Загружает настоящий модуль без запуска listener или CLI."""
    _ = profile
    name = "agy_exec_barrier_server_under_test"
    spec = importlib.util.spec_from_file_location(name, BRIDGE_DIR / "server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("AGY_BRIDGE_KEY", "test-agy-exec-barrier")
    monkeypatch.setenv("AGY_BRIDGE_ENABLE_SESSION_PERSISTENCE", "0")
    spec.loader.exec_module(module)
    return module


def _handler(
    server: ModuleType, payload: dict[str, object], exec_profile: str | None
) -> Mock:
    raw = json.dumps(
        {"messages": [{"role": "user", "content": "hi"}], **payload}
    ).encode()
    handler = Mock(spec=cast(object, getattr(server, "Handler")))
    headers = _headers(exec_profile)
    headers["Content-Length"] = str(len(raw))
    handler.headers = headers
    handler.rfile = io.BytesIO(raw)
    handler.path = "/v1/chat/completions"
    return handler


def _block_effects(
    server: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> tuple[Mock, ...]:
    spies: list[Mock] = []
    for name in ("spawn_registered", "Run", "_session_claim", "_cid_acquire"):
        spy = Mock(side_effect=AssertionError(f"Барьер пропустил эффект: {name}"))
        monkeypatch.setattr(server, name, spy)
        spies.append(spy)
    return tuple(spies)


@pytest.mark.parametrize("enabled", (0, 1))
@pytest.mark.parametrize(
    "case",
    (
        ({"agent_tools": True}, None, "zero_canon_capability_forbidden"),
        ({"emulate_tools": True}, None, "zero_canon_capability_forbidden"),
        ({"autonomy": "high"}, None, "zero_canon_capability_forbidden"),
        ({}, "coder", "zero_canon_capability_forbidden"),
        ({"tools": [{"type": "function"}]}, None, "zero_canon_tools_forbidden"),
        (
            {"extra_body": {"review_profile": "standard"}},
            None,
            "zero_canon_capability_forbidden",
        ),
    ),
)
def test_real_handler_rejection_never_launches(
    server: ModuleType,
    config: Path,
    monkeypatch: pytest.MonkeyPatch,
    enabled: int,
    case: tuple[dict[str, object], str | None, str],
) -> None:
    _assert_handler_rejection(server, config, monkeypatch, enabled, case)


def _assert_handler_rejection(
    server: ModuleType,
    config: Path,
    monkeypatch: pytest.MonkeyPatch,
    enabled: int,
    case: tuple[dict[str, object], str | None, str],
) -> None:
    _flag(config, enabled)
    payload, exec_profile, code = case
    handler = _handler(server, payload, exec_profile)
    spies = _block_effects(server, monkeypatch)
    monkeypatch.setattr(server, "DYNAMIC_CONFIG_PATH", config)
    monkeypatch.setattr(server, "_auth_ok", Mock(return_value=True))
    monkeypatch.setattr(server, "_budget", None)
    monkeypatch.setattr(server, "FLEET", {"image_limits": {"max_body_bytes": 4096}})
    post = cast(Callable[[object], None], getattr(server, "Handler").do_POST)
    post(handler)
    assert tuple(spy.call_count for spy in spies) == (0, 0, 0, 0)
    cast(Mock, handler._serve_json).assert_not_called()
    cast(Mock, handler._serve_sse).assert_not_called()
    cast(Mock, handler._reject).assert_called_once()
    expected = (503 if code == "zero_canon_unsupported_by_driver" else 400, code)
    assert cast(Mock, handler._reject).call_args.args[:2] == expected


@pytest.mark.parametrize(
    "payload",
    (
        {},
        {"extra_body": {"cwd": "/tmp", "keep": 1}},
        {"agent_tools": False, "emulate_tools": False, "autonomy": "off"},
    ),
)
def test_real_handler_disabled_clean_zc_never_launches(
    server: ModuleType,
    config: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
) -> None:
    _assert_handler_rejection(
        server,
        config,
        monkeypatch,
        0,
        (payload, None, "zero_canon_unsupported_by_driver"),
    )
