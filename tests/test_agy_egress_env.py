from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.agy_egress_env import (
    DEFAULT_NO_PROXY,
    AgyEgressUnavailableError,
    apply_agy_egress_env,
    resolve_agy_egress_contour,
    strip_google_from_no_proxy,
)
from core.stdio_resident import runtime_wire
from core.stdio_resident.runtime_wire import prepare_runtime_spec


def _valid_payload() -> dict[str, object]:
    return {
        "front_alive": True,
        "georouter_alive": True,
        "front_host": "127.0.0.1",
        "front_port": 20920,
        "georouter_host": "127.0.0.1",
        "georouter_port": 20921,
        "proxy_url": "http://127.0.0.1:20920",
    }


def _base_env(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("AGY_EGRESS_ENV_BIN", None)
    env.pop("AGY_REAL_HOME", None)
    env.update(extra)
    return env


def _write_script(
    path: Path,
    payload: object | str,
    *,
    exit_code: int = 0,
    marker: Path | None = None,
) -> Path:
    body = payload if isinstance(payload, str) else json.dumps(payload)
    lines = ["#!/usr/bin/env python3", "import sys"]
    if marker is not None:
        lines.append("from pathlib import Path")
        lines.append(f"Path({str(marker)!r}).write_text('called', encoding='utf-8')")
    lines.append(f"sys.stdout.write({body!r})")
    lines.append(f"raise SystemExit({exit_code})")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _write_resolver(
    tmp_path: Path,
    payload: object | str,
    *,
    exit_code: int = 0,
    marker: Path | None = None,
) -> Path:
    return _write_script(tmp_path / "agy-egress-env", payload, exit_code=exit_code, marker=marker)


def _write_resolver_at(path: Path, payload: object | str) -> Path:
    return _write_script(path, payload)


def test_strip_google_from_no_proxy() -> None:
    value = "localhost, .googleapis.com, 127.0.0.1, google.com, .ru, antigravity.google, accounts.google"
    assert strip_google_from_no_proxy(value) == "localhost,127.0.0.1,.ru,::1"
    assert strip_google_from_no_proxy("google.com, .googleapis.com") == DEFAULT_NO_PROXY


def test_apply_agy_egress_env_happy_path(tmp_path: Path) -> None:
    payload = _valid_payload()
    bin_path = _write_resolver(tmp_path, payload)
    env = _base_env(
        AGY_EGRESS_ENV_BIN=str(bin_path),
        HTTP_PROXY="http://127.0.0.1:10820",
        HTTPS_PROXY="http://127.0.0.1:10820",
        http_proxy="http://127.0.0.1:10820",
        https_proxy="http://127.0.0.1:10820",
        ALL_PROXY="socks5://127.0.0.1:1080",
        all_proxy="socks5://127.0.0.1:1080",
        NO_PROXY="localhost,127.0.0.1,::1,.googleapis.com,.google.com,antigravity.google,accounts.google,.ru",
        no_proxy="localhost,127.0.0.1,::1,.googleapis.com,.google.com,antigravity.google,accounts.google,.ru",
    )

    contour = resolve_agy_egress_contour(env)
    assert contour.front_port == 20920
    assert contour.georouter_port == 20921
    assert contour.proxy_url == "http://127.0.0.1:20920"
    assert contour.cloud_code_url == "http://127.0.0.1:20921/cloudcode"

    out = apply_agy_egress_env(env)
    assert out["HTTP_PROXY"] == "http://127.0.0.1:20920"
    assert out["HTTPS_PROXY"] == "http://127.0.0.1:20920"
    assert out["http_proxy"] == "http://127.0.0.1:20920"
    assert out["https_proxy"] == "http://127.0.0.1:20920"
    assert out["CLOUD_CODE_URL"] == "http://127.0.0.1:20921/cloudcode"
    assert out["AGY_PROXY_PORT"] == "20920"
    assert out["AGY_GEOROUTER_PORT"] == "20921"
    assert "ALL_PROXY" not in out
    assert "all_proxy" not in out
    assert out["NO_PROXY"] == "localhost,127.0.0.1,::1,.ru"
    assert out["no_proxy"] == "localhost,127.0.0.1,::1,.ru"


def test_fail_closed_missing_binary(tmp_path: Path) -> None:
    env = _base_env(AGY_EGRESS_ENV_BIN=str(tmp_path / "missing"))
    with pytest.raises(AgyEgressUnavailableError):
        resolve_agy_egress_contour(env)


def test_fail_closed_non_zero_exit(tmp_path: Path) -> None:
    bin_path = _write_resolver(tmp_path, _valid_payload(), exit_code=1)
    with pytest.raises(AgyEgressUnavailableError):
        resolve_agy_egress_contour(_base_env(AGY_EGRESS_ENV_BIN=str(bin_path)))


def test_fail_closed_invalid_json(tmp_path: Path) -> None:
    bin_path = _write_resolver(tmp_path, "not-json")
    with pytest.raises(AgyEgressUnavailableError):
        resolve_agy_egress_contour(_base_env(AGY_EGRESS_ENV_BIN=str(bin_path)))


@pytest.mark.parametrize("alive_key", ["front_alive", "georouter_alive"])
def test_fail_closed_inactive_contour(tmp_path: Path, alive_key: str) -> None:
    payload = _valid_payload()
    payload[alive_key] = False
    bin_path = _write_resolver(tmp_path, payload)
    with pytest.raises(AgyEgressUnavailableError):
        resolve_agy_egress_contour(_base_env(AGY_EGRESS_ENV_BIN=str(bin_path)))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("front_port", 10820),
        ("georouter_port", 10830),
        ("proxy_url", "http://127.0.0.1:10820"),
    ],
)
def test_fail_closed_legacy_ports(tmp_path: Path, key: str, value: object) -> None:
    payload = _valid_payload()
    payload[key] = value
    bin_path = _write_resolver(tmp_path, payload)
    with pytest.raises(AgyEgressUnavailableError):
        resolve_agy_egress_contour(_base_env(AGY_EGRESS_ENV_BIN=str(bin_path)))


def test_source_env_overrides_ephemeral_home(tmp_path: Path) -> None:
    real_home = tmp_path / "realhome"
    bin_path = real_home / ".config" / "antigravity-egress" / "bin" / "agy-egress-env"
    _write_resolver_at(bin_path, _valid_payload())

    env = _base_env(HOME=str(tmp_path / "ephemeral"))
    source_env = _base_env(HOME=str(real_home))
    out = apply_agy_egress_env(env, source_env=source_env)

    assert out["HOME"] == str(tmp_path / "ephemeral")
    assert out["HTTP_PROXY"] == "http://127.0.0.1:20920"


def test_agy_stream_json_driver_build_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_path = _write_resolver(tmp_path, _valid_payload())
    monkeypatch.setenv("AGY_EGRESS_ENV_BIN", str(bin_path))
    base = _base_env(
        AGY_EGRESS_ENV_BIN="/nonexistent/hijack",
        HOME="/nonexistent/home",
        HTTP_PROXY="http://127.0.0.1:10820",
        ALL_PROXY="socks5://127.0.0.1:1080",
        NO_PROXY="localhost,googleapis.com,.ru",
    )
    driver = object.__new__(AgyStreamJsonDriver)
    out = driver.build_env(base, turn_sandbox=None)
    assert out["HTTP_PROXY"] == "http://127.0.0.1:20920"
    assert "ALL_PROXY" not in out
    assert out["NO_PROXY"] == "localhost,.ru,127.0.0.1,::1"


class _FakeIso:
    def __init__(
        self,
        *,
        active: bool,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.active = active
        self.cwd = cwd
        self._env = env

    def argv(self, argv: list[str], model: str, effort: str) -> list[str]:
        _ = (model, effort)
        return list(argv)

    def env(self, base_env: dict[str, str]) -> dict[str, str]:
        return dict(base_env if self._env is None else self._env)


class _FakeEnvelope:
    def __init__(self, fwd_env: dict[str, str] | None = None) -> None:
        self.model = ""
        self.effort = ""
        self.cwd_norm = "/tmp"
        self.fwd_env = {} if fwd_env is None else fwd_env
        self.exec_plan = None


class _AgyDriver:
    protocol = "agy-stream-json"

    def verify_environment(self) -> tuple[bool, str]:
        return True, ""

    def build_sandbox_args(self) -> list[str]:
        return []

    def build_env(
        self, base_env: dict[str, str], *, turn_sandbox: str | None = None
    ) -> dict[str, str]:
        _ = turn_sandbox
        return apply_agy_egress_env(base_env)


class _NonAgyDriver:
    protocol = "stream-json"

    def verify_environment(self) -> tuple[bool, str]:
        return True, ""

    def build_sandbox_args(self) -> list[str]:
        return []


def test_prepare_runtime_spec_agy_normal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bin_path = _write_resolver(tmp_path, _valid_payload())
    monkeypatch.setenv("AGY_EGRESS_ENV_BIN", str(bin_path))
    monkeypatch.setattr(runtime_wire, "_driver_protocol", lambda driver: getattr(driver, "protocol", ""))

    argv, cwd, spawn_env = prepare_runtime_spec(
        _AgyDriver(), _FakeEnvelope(), ["agy"], _FakeIso(active=False)
    )

    assert argv == ["agy"]
    assert cwd == "/tmp"
    assert spawn_env is not None
    assert spawn_env["HTTP_PROXY"] == "http://127.0.0.1:20920"


def test_prepare_runtime_spec_agy_zero_canon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_path = _write_resolver(tmp_path, _valid_payload())
    monkeypatch.setenv("AGY_EGRESS_ENV_BIN", str(bin_path))
    monkeypatch.setattr(runtime_wire, "_driver_protocol", lambda driver: getattr(driver, "protocol", ""))

    iso = _FakeIso(active=True, env={"HOME": "/ephemeral"})
    argv, cwd, spawn_env = prepare_runtime_spec(_AgyDriver(), _FakeEnvelope(), ["agy"], iso)

    assert argv == ["agy"]
    assert cwd == "/tmp"
    assert spawn_env is not None
    assert spawn_env["HOME"] == "/ephemeral"
    assert spawn_env["HTTP_PROXY"] == "http://127.0.0.1:20920"


def test_prepare_runtime_spec_non_agy_does_not_call_resolver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    marker = tmp_path / "resolver-called"
    bin_path = _write_resolver(tmp_path, _valid_payload(), marker=marker)
    monkeypatch.setenv("AGY_EGRESS_ENV_BIN", str(bin_path))
    monkeypatch.setattr(runtime_wire, "_driver_protocol", lambda driver: getattr(driver, "protocol", ""))

    argv, cwd, spawn_env = prepare_runtime_spec(
        _NonAgyDriver(), _FakeEnvelope(), ["x"], _FakeIso(active=False)
    )

    assert argv == ["x"]
    assert cwd == "/tmp"
    assert spawn_env is None
    assert not marker.exists()


class _Empty:
    def __bool__(self) -> bool:
        return False

    def __len__(self) -> int:
        return 0

    def __iter__(self) -> Iterator[object]:
        return iter(())

    def __getattr__(self, name: str) -> _Empty:
        _ = name
        return _Empty()

    def __call__(self, *args: object, **kwargs: object) -> _Empty:
        _ = (args, kwargs)
        return _Empty()

    def __str__(self) -> str:
        return ""


class _PermissiveCtx:
    def __init__(self, **kwargs: object) -> None:
        self.__dict__.update(kwargs)

    def __getattr__(self, name: str) -> _Empty:
        _ = name
        return _Empty()


def test_agy_runtime_execute_turn_passes_egress_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from collections.abc import Mapping
    from subprocess import Popen
    from typing import Any, cast

    from adapters import agy_runtime
    from adapters.agy_runtime import AgyRuntime

    bin_path = _write_resolver(tmp_path, _valid_payload())
    monkeypatch.setenv("AGY_EGRESS_ENV_BIN", str(bin_path))

    class _Iso:
        env = {"HOME": "/ephemeral"}
        extra_cli_flags: tuple[str, ...] = ()
        cwd: str | None = None
        is_zero_canon = False

    class _IsoCtx:
        def __enter__(self) -> _Iso:
            return _Iso()

        def __exit__(self, *exc: object) -> bool:
            _ = exc
            return False

    monkeypatch.setattr(agy_runtime, "prepare_agy_turn_isolation", lambda *a, **k: _IsoCtx())

    class _StopTest(BaseException):
        pass

    recorded: dict[str, dict[str, str] | None] = {"env": None}

    def spawn(*args: object, **kwargs: object) -> Popen[bytes]:
        _ = args
        env = kwargs.get("env")
        recorded["env"] = env if isinstance(env, dict) else None
        raise _StopTest()

    class _Runtime(AgyRuntime):
        def _build_delivery_plan(self, prompt: str, ctx: Any, snap: Any) -> Any:  # type: ignore[override]
            _ = (prompt, ctx, snap)
            return object()

        def prepare_child_env(
            self, base_env: Mapping[str, str], extra_env: Mapping[str, str] | None = None
        ) -> dict[str, str]:
            _ = (base_env, extra_env)
            return {"HOME": "/ephemeral"}

        def build_command(self, ctx: Any, snap: Any) -> list[str]:  # type: ignore[override]
            _ = (ctx, snap)
            return ["agy"]

    state = _PermissiveCtx(
        namespace_dir=tmp_path,
        admission=_PermissiveCtx(try_admit=lambda *_: True, release_turn=lambda *_: None),
        hygiene_images=_PermissiveCtx(active_img_dirs=set[str]()),
        supervisor_lossless=_PermissiveCtx(supervisor_pgids=set[int]()),
    )
    snap = _PermissiveCtx(
        max_concurrent=1, image_fallback_enabled=False, zero_canon_enabled=False,
    )
    resolver = _PermissiveCtx(snapshot=lambda: snap)
    runtime = _Runtime(cast("Any", state), cast("Any", resolver), spawn_fn=spawn)

    ctx = _PermissiveCtx(fwd_env={}, cwd=None, images=(), model="test-model", prompt="hello")
    with pytest.raises(_StopTest):
        _ = runtime.execute_turn(cast("Any", ctx), None)

    assert recorded["env"] is not None
    assert recorded["env"]["HTTP_PROXY"] == "http://127.0.0.1:20920"
    assert recorded["env"]["HTTPS_PROXY"] == "http://127.0.0.1:20920"
    assert recorded["env"]["CLOUD_CODE_URL"] == "http://127.0.0.1:20921/cloudcode"


@pytest.mark.parametrize("value", ["*", "localhost,*", ".com", "com", ".google"])
def test_strip_google_from_no_proxy_broad_entries(value: str) -> None:
    assert strip_google_from_no_proxy(value) == DEFAULT_NO_PROXY


def test_strip_google_from_no_proxy_domain_boundaries() -> None:
    assert strip_google_from_no_proxy("google.com.example.org") == (
        "google.com.example.org,localhost,127.0.0.1,::1"
    )
    assert strip_google_from_no_proxy(
        "internal.corp", extra_loopback=("georouter.internal",)
    ) == "internal.corp,localhost,127.0.0.1,::1,georouter.internal"


def test_strip_google_from_no_proxy_normalization() -> None:
    value = (
        "LOCALHOST:80,localhost.,[::1]:8080,::1,127.0.0.1:80,"
        ".Internal.Corp.:443,internal.corp,*.googleapis.com:443,"
        "ACCOUNTS.GOOGLE.:443,daily-cloudcode-pa.googleapis.com,a*b.corp"
    )
    assert strip_google_from_no_proxy(value) == (
        "LOCALHOST:80,localhost.,[::1]:8080,::1,127.0.0.1:80,"
        ".Internal.Corp.:443,internal.corp,127.0.0.1"
    )
    assert strip_google_from_no_proxy(
        "GEOROUTER.INTERNAL:80", extra_loopback=("georouter.internal",)
    ) == "GEOROUTER.INTERNAL:80,localhost,127.0.0.1,::1,georouter.internal"


@pytest.mark.parametrize(
    "proxy_url",
    [
        "http://127.0.0.1",
        "http://127.0.0.1:20922",
        "http://other-host:20920",
        "http://127.0.0.1:0",
        "http://u:p@127.0.0.1:20920",
        "http://[",
    ],
)
def test_resolve_agy_egress_contour_rejects_invalid_proxy_url(
    tmp_path: Path, proxy_url: str
) -> None:
    payload = _valid_payload()
    payload["proxy_url"] = proxy_url
    bin_path = _write_resolver(tmp_path, payload)
    with pytest.raises(AgyEgressUnavailableError):
        resolve_agy_egress_contour(_base_env(AGY_EGRESS_ENV_BIN=str(bin_path)))


@pytest.mark.parametrize(
    "georouter_host",
    [
        "127.0.0.1:10820/",
        "user@127.0.0.1",
        "127.0.0.1?x=1",
        "127.0.0.1#f",
        "bad host",
        "-invalid.example",
        "invalid-.example",
    ],
)
def test_resolve_agy_egress_contour_rejects_invalid_georouter_host(
    tmp_path: Path, georouter_host: str
) -> None:
    payload = _valid_payload()
    payload["georouter_host"] = georouter_host
    bin_path = _write_resolver(tmp_path, payload)
    with pytest.raises(AgyEgressUnavailableError):
        resolve_agy_egress_contour(_base_env(AGY_EGRESS_ENV_BIN=str(bin_path)))


def test_resolve_agy_egress_contour_ipv6_georouter(tmp_path: Path) -> None:
    payload = _valid_payload()
    payload["georouter_host"] = "::1"
    bin_path = _write_resolver(tmp_path, payload)
    contour = resolve_agy_egress_contour(_base_env(AGY_EGRESS_ENV_BIN=str(bin_path)))
    assert contour.cloud_code_url == "http://[::1]:20921/cloudcode"


def test_resolve_agy_egress_contour_invalid_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def invalid_utf8(*_args: object, **_kwargs: object) -> None:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    bin_path = _write_resolver(tmp_path, _valid_payload())
    monkeypatch.setattr("core.agy_egress_env.subprocess.run", invalid_utf8)
    with pytest.raises(AgyEgressUnavailableError, match="не удалось запустить"):
        resolve_agy_egress_contour(_base_env(AGY_EGRESS_ENV_BIN=str(bin_path)))


def test_resolve_agy_egress_contour_huge_integer_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import sys

    def huge_integer(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"value":' + "9" * 5000 + "}", stderr=""
        )

    bin_path = _write_resolver(tmp_path, _valid_payload())
    monkeypatch.setattr("core.agy_egress_env.subprocess.run", huge_integer)
    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(4300)
        with pytest.raises(AgyEgressUnavailableError, match="некорректный JSON"):
            resolve_agy_egress_contour(_base_env(AGY_EGRESS_ENV_BIN=str(bin_path)))
    finally:
        sys.set_int_max_str_digits(previous_limit)


@pytest.mark.parametrize(
    ("value", "extra_loopback", "expected"),
    [
        (
            "localhost googleapis.com",
            (),
            "localhost,127.0.0.1,::1",
        ),
        (
            "internal.corp\tgoogle.com",
            (),
            "internal.corp,localhost,127.0.0.1,::1",
        ),
        (
            "googleapis.com:,[::1]:,127.0.0.1:80,internal.corp:80,"
            "internal.corp:443,*.*.googleapis.com,google.com.example.org",
            (),
            "[::1]:,127.0.0.1:80,internal.corp:80,internal.corp:443,"
            "google.com.example.org,localhost,127.0.0.1,::1",
        ),
        (
            "127.0.0.1:80",
            ("127.0.0.1",),
            "127.0.0.1:80,localhost,127.0.0.1,::1",
        ),
        (
            "[::1]:8080",
            (),
            "[::1]:8080,localhost,127.0.0.1,::1",
        ),
        (
            "internal.corp:80,internal.corp:443",
            (),
            "internal.corp:80,internal.corp:443,localhost,127.0.0.1,::1",
        ),
        (
            "127.0.0.1:",
            (),
            "127.0.0.1:,localhost,127.0.0.1,::1",
        ),
        (
            "INTERNAL.corp:80,internal.corp:80,internal.corp:443",
            (),
            "INTERNAL.corp:80,internal.corp:443,localhost,127.0.0.1,::1",
        ),
    ],
)
def test_strip_google_from_no_proxy_tokenization_and_port_scoped_deduplication(
    value: str, extra_loopback: tuple[str, ...], expected: str
) -> None:
    from core.agy_egress_env import strip_google_from_no_proxy

    assert strip_google_from_no_proxy(value, extra_loopback=extra_loopback) == expected

