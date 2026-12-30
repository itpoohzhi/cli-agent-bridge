"""L1/L2 тесты подключения evaluate_delivery_capacity в AgyRuntime._build_delivery_plan."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from adapters import agy_runtime
from adapters.agy_config import AGY_DYNAMIC_CONFIG_ENV, AgyConfigResolver, AgyConfigSnapshot
from adapters.agy_runtime import AgyRuntime
from core.backend_adapter import TurnContext
from core.context_overflow_wire import build_context_overflow_request_error
from core.lossless_chunker import ChunkLimitExceededError
from core.lossless_delivery_capacity import evaluate_delivery_capacity
from core.resident_identity import ResidentRequestError

_RRE_CLS = type(build_context_overflow_request_error(detail="probe", prompt_raw=b"x", reason="probe"))
_SECRET_SENTINEL = "SECRET_PROMPT_SENTINEL_9f42a8c1_NEVER_LOG"


def _discover_limit_inputs() -> tuple[dict[str, str], dict[str, object]]:
    return {"AGY_BRIDGE_LOSSLESS_MAX_CHUNKS": "16"}, {"lossless_max_chunks": 12}


def _build_resolver(cfg_path: Path, env: dict[str, str], agy_data: dict[str, object]) -> AgyConfigResolver:
    del agy_data
    resolved_env: dict[str, str] = {
        AGY_DYNAMIC_CONFIG_ENV: str(cfg_path),
        "BRIDGE_AGY_LAZY_RELOAD_ENABLED": "true",
        **env,
    }
    return AgyConfigResolver(cfg_path.parent, env=resolved_env)


def _make_runtime_and_snap(resolver: object, snap_source: AgyConfigResolver) -> tuple[AgyRuntime, AgyConfigSnapshot, TurnContext]:
    runtime = object.__new__(AgyRuntime)
    setattr(runtime, "_config_resolver", resolver)
    snap = snap_source.snapshot()
    ctx = cast(TurnContext, cast(object, SimpleNamespace(emulate_tools=False)))
    return runtime, snap, ctx


def _make_chunk_limit_error(max_chunks: int = 4) -> ChunkLimitExceededError:
    return ChunkLimitExceededError(
        f"exceeds max_chunks={max_chunks}",
        estimated_chunks=max_chunks + 1,
        max_chunks=max_chunks,
    )


def _make_rre(http_status: int, code: str, message: str) -> Exception:
    try:
        return cast(Callable[..., Exception], _RRE_CLS)(http_status, code, message)
    except TypeError:
        err = object.__new__(_RRE_CLS)
        Exception.__init__(err, message)
        object.__setattr__(err, "http_status", http_status)
        object.__setattr__(err, "code", code)
        return err


def _assert_redacted_warning(
    caplog: pytest.LogCaptureFixture,
    expected_src: str,
    expected_shadowed: bool,
    sentinel: str,
) -> None:
    recs = [r for r in caplog.records if "delivery_capacity_rejected" in r.getMessage()]
    assert len(recs) == 1
    rec = recs[0]
    msg = rec.getMessage()
    assert sentinel not in msg
    assert f"shadowed={expected_shadowed}" in msg
    assert isinstance(rec.args, tuple) and len(rec.args) == 2
    payload, shadowed_val = rec.args
    assert isinstance(payload, dict)
    assert payload.get("limit_source") == expected_src
    assert "max_chunks" in payload
    assert payload.get("truncated") is False
    assert shadowed_val is expected_shadowed
    assert sentinel not in repr(payload)


def test_limit_source_for_snapshot_no_lazy_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_map, file_data = _discover_limit_inputs()
    cfg_path = tmp_path / "bridge.json"
    cfg_path.write_text(json.dumps({"agy": file_data, **file_data}), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_AGY_LAZY_RELOAD_ENABLED", "true")

    assert _build_resolver(cfg_path, env_map, file_data).limit_source_for_snapshot() == ("env", True)
    assert _build_resolver(tmp_path / "missing.json", {}, {}).limit_source_for_snapshot() == ("default", False)

    r_file = _build_resolver(cfg_path, {}, file_data)
    assert r_file.limit_source_for_snapshot() == ("file", False)

    reload_calls = 0
    snapshot_calls = 0
    orig_snapshot = r_file.snapshot

    def _spy_snapshot() -> AgyConfigSnapshot:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return orig_snapshot()

    monkeypatch.setattr(r_file, "snapshot", _spy_snapshot)
    orig_reload = getattr(r_file, "reload", None)
    if callable(orig_reload):
        def _spy_reload(*args: object, **kwargs: object) -> object:
            nonlocal reload_calls
            reload_calls += 1
            return orig_reload(*args, **kwargs)
        monkeypatch.setattr(r_file, "reload", _spy_reload)

    cfg_path.write_text("{}", encoding="utf-8")
    stat = cfg_path.stat()
    os.utime(cfg_path, (stat.st_atime + 10, stat.st_mtime + 10))
    assert r_file.limit_source_for_snapshot() == ("file", False)
    assert reload_calls == 0
    assert snapshot_calls == 0


@pytest.mark.parametrize("env_val", [None, "false"])
def test_flag_off_chunk_limit_exceeded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env_val: str | None,
) -> None:
    if env_val is None:
        monkeypatch.delenv("BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED", env_val)
    resolver = _build_resolver(tmp_path / "missing.json", {}, {})
    runtime, snap, ctx = _make_runtime_and_snap(resolver, resolver)
    chunk_err = _make_chunk_limit_error(max_chunks=7)

    def _raise_chunk(*args: object, **kwargs: object) -> object:
        raise chunk_err

    def _fail_eval(*args: object, **kwargs: object) -> object:
        raise AssertionError("evaluate_delivery_capacity must not run when flag is OFF")

    monkeypatch.setattr(agy_runtime, "build_cold_turn_frames", _raise_chunk)
    monkeypatch.setattr(agy_runtime, "evaluate_delivery_capacity", _fail_eval)
    with caplog.at_level(logging.WARNING, logger="adapters.agy_runtime"), pytest.raises(_RRE_CLS) as exc_info:
        runtime._build_delivery_plan(f"hello {_SECRET_SENTINEL}", ctx, snap)
    assert getattr(exc_info.value, "http_status", None) == 413
    assert getattr(exc_info.value, "code", None) == "context_length_exceeded"
    assert exc_info.value.__cause__ is chunk_err
    assert "delivery_capacity_rejected" not in caplog.text


def test_flag_off_rre_413_reraised_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED", raising=False)
    resolver = _build_resolver(tmp_path / "missing.json", {}, {})
    runtime, snap, ctx = _make_runtime_and_snap(resolver, resolver)
    orig_err = build_context_overflow_request_error(detail="single frame overflow", prompt_raw=b"x", reason="frame_too_large")

    def _raise_rre(*args: object, **kwargs: object) -> object:
        raise orig_err

    def _fail_eval(*args: object, **kwargs: object) -> object:
        raise AssertionError("evaluate_delivery_capacity must not run when flag is OFF")

    monkeypatch.setattr(agy_runtime, "build_cold_turn_frames", _raise_rre)
    monkeypatch.setattr(agy_runtime, "evaluate_delivery_capacity", _fail_eval)
    with caplog.at_level(logging.WARNING, logger="adapters.agy_runtime"), pytest.raises(_RRE_CLS) as exc_info:
        runtime._build_delivery_plan("short prompt", ctx, snap)
    assert exc_info.value is orig_err
    assert "delivery_capacity_rejected" not in caplog.text


def test_flag_on_happy_path_single_framing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED", "true")
    resolver = _build_resolver(tmp_path / "missing.json", {}, {})
    runtime, snap, ctx = _make_runtime_and_snap(resolver, resolver)
    orig_build = agy_runtime.build_cold_turn_frames
    calls = 0

    def _spy_build(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return orig_build(*args, **kwargs)

    def _fail_eval(*args: object, **kwargs: object) -> object:
        raise AssertionError("evaluate_delivery_capacity must not run on happy path")

    monkeypatch.setattr(agy_runtime, "build_cold_turn_frames", _spy_build)
    monkeypatch.setattr(agy_runtime, "evaluate_delivery_capacity", _fail_eval)
    plan = runtime._build_delivery_plan("hello happy path", ctx, snap)
    assert plan is not None
    assert calls == 1


def test_flag_on_chunk_limit_exceeded_evaluates_and_logs_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED", "true")
    env_map, file_data = _discover_limit_inputs()
    cfg_path = tmp_path / "bridge.json"
    cfg_path.write_text(json.dumps({"agy": file_data, **file_data}), encoding="utf-8")
    resolver = _build_resolver(cfg_path, env_map, file_data)
    runtime, snap, ctx = _make_runtime_and_snap(resolver, resolver)
    chunk_err = _make_chunk_limit_error(max_chunks=4)
    seen_sources: list[str] = []

    def _raise_chunk(*args: object, **kwargs: object) -> object:
        raise chunk_err

    def _spy_eval(*args: object, **kwargs: object) -> object:
        seen_sources.append(str(kwargs.get("limit_source")))
        return evaluate_delivery_capacity(*args, **kwargs)

    monkeypatch.setattr(agy_runtime, "build_cold_turn_frames", _raise_chunk)
    monkeypatch.setattr(agy_runtime, "evaluate_delivery_capacity", _spy_eval)
    with caplog.at_level(logging.WARNING, logger="adapters.agy_runtime"), pytest.raises(_RRE_CLS) as exc_info:
        runtime._build_delivery_plan(f"payload {_SECRET_SENTINEL}", ctx, snap)
    assert seen_sources == ["env"]
    assert getattr(exc_info.value, "http_status", None) == 413
    assert getattr(exc_info.value, "code", None) == "context_length_exceeded"
    assert exc_info.value.__cause__ is chunk_err
    assert _SECRET_SENTINEL not in str(exc_info.value)
    _assert_redacted_warning(caplog, "env", True, _SECRET_SENTINEL)


def test_flag_on_rre_413_evaluates_and_logs_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED", "true")
    _, file_data = _discover_limit_inputs()
    cfg_path = tmp_path / "bridge.json"
    cfg_path.write_text(json.dumps({"agy": file_data, **file_data}), encoding="utf-8")
    resolver = _build_resolver(cfg_path, {}, file_data)
    runtime, snap, ctx = _make_runtime_and_snap(resolver, resolver)
    orig_err = build_context_overflow_request_error(detail="frame overflow", prompt_raw=b"x", reason="frame_too_large")
    seen_sources: list[str] = []

    def _raise_rre(*args: object, **kwargs: object) -> object:
        raise orig_err

    def _spy_eval(*args: object, **kwargs: object) -> object:
        seen_sources.append(str(kwargs.get("limit_source")))
        return evaluate_delivery_capacity(*args, **kwargs)

    monkeypatch.setattr(agy_runtime, "build_cold_turn_frames", _raise_rre)
    monkeypatch.setattr(agy_runtime, "evaluate_delivery_capacity", _spy_eval)
    with caplog.at_level(logging.WARNING, logger="adapters.agy_runtime"), pytest.raises(_RRE_CLS) as exc_info:
        runtime._build_delivery_plan(f"payload {_SECRET_SENTINEL}", ctx, snap)
    assert seen_sources == ["file"]
    assert getattr(exc_info.value, "http_status", None) == 413
    assert getattr(exc_info.value, "code", None) == "context_length_exceeded"
    assert exc_info.value.__cause__ is orig_err
    assert _SECRET_SENTINEL not in str(exc_info.value)
    _assert_redacted_warning(caplog, "file", False, _SECRET_SENTINEL)


def test_flag_on_non_413_rre_reraised_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED", "true")
    resolver = _build_resolver(tmp_path / "missing.json", {}, {})
    runtime, snap, ctx = _make_runtime_and_snap(resolver, resolver)
    err_400 = _make_rre(400, "bad_request", "boom")

    def _raise_400(*args: object, **kwargs: object) -> object:
        raise err_400

    def _fail_eval(*args: object, **kwargs: object) -> object:
        raise AssertionError("evaluate_delivery_capacity must not run for non-413 error")

    monkeypatch.setattr(agy_runtime, "build_cold_turn_frames", _raise_400)
    monkeypatch.setattr(agy_runtime, "evaluate_delivery_capacity", _fail_eval)
    with caplog.at_level(logging.WARNING, logger="adapters.agy_runtime"), pytest.raises(_RRE_CLS) as exc_info:
        runtime._build_delivery_plan("boom prompt", ctx, snap)
    assert exc_info.value is err_400
    assert "delivery_capacity_rejected" not in caplog.text


def test_flag_on_fake_resolver_fallback_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED", "true")
    real_resolver = _build_resolver(tmp_path / "missing.json", {}, {})
    fake_resolver = SimpleNamespace(
        snapshot=real_resolver.snapshot,
        scrubbed_child_env=real_resolver.scrubbed_child_env,
    )
    assert not hasattr(fake_resolver, "limit_source_for_snapshot")
    runtime, snap, ctx = _make_runtime_and_snap(fake_resolver, real_resolver)
    seen_sources: list[str] = []

    def _raise_chunk(*args: object, **kwargs: object) -> object:
        raise _make_chunk_limit_error(max_chunks=3)

    def _spy_eval(*args: object, **kwargs: object) -> object:
        seen_sources.append(str(kwargs.get("limit_source")))
        return evaluate_delivery_capacity(*args, **kwargs)

    monkeypatch.setattr(agy_runtime, "build_cold_turn_frames", _raise_chunk)
    monkeypatch.setattr(agy_runtime, "evaluate_delivery_capacity", _spy_eval)
    with caplog.at_level(logging.WARNING, logger="adapters.agy_runtime"), pytest.raises(_RRE_CLS):
        runtime._build_delivery_plan(f"payload {_SECRET_SENTINEL}", ctx, snap)
    assert seen_sources == ["default"]
    _assert_redacted_warning(caplog, "default", False, _SECRET_SENTINEL)


def test_agy_runtime_line_cap() -> None:
    runtime_path = Path(__file__).resolve().parents[1] / "adapters" / "agy_runtime.py"
    assert runtime_path.read_bytes().count(b"\n") <= 434


def _run_unmocked_overflow_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    safe_frame_bytes: int,
    hard_frame_clamp_bytes: int,
    max_chunks: int,
    framing_enabled: bool,
    prompt: str,
    expected_reason: str,
    lossless_enabled: bool = True,
) -> tuple[str, dict[str, object], str]:
    import dataclasses
    import logging
    import traceback
    from types import SimpleNamespace
    from typing import cast

    import adapters.agy_runtime as agy_runtime_mod
    from core.lossless_contracts import LosslessLimits

    resolver = AgyConfigResolver(tmp_path, env={})
    limits = LosslessLimits(
        safe_frame_bytes=safe_frame_bytes,
        hard_frame_clamp_bytes=hard_frame_clamp_bytes,
        max_chunks=max_chunks,
        lossless_enabled=lossless_enabled,
    )
    snap = dataclasses.replace(
        resolver.snapshot(),
        lossless=limits,
        chunk_framing_enabled=framing_enabled,
    )
    runtime = object.__new__(AgyRuntime)
    setattr(runtime, "_config_resolver", resolver)
    monkeypatch.setenv("BRIDGE_DELIVERY_CAPACITY_SSOT_ENABLED", "true")
    agy_logger = logging.getLogger("adapters.agy_runtime")
    monkeypatch.setattr(agy_logger, "propagate", True)
    ctx = cast(TurnContext, cast(object, SimpleNamespace(emulate_tools=False)))

    with caplog.at_level(logging.WARNING, logger="adapters.agy_runtime"):
        with pytest.raises(ResidentRequestError) as exc_info:
            runtime._build_delivery_plan(prompt, ctx, snap)

    exc = exc_info.value
    assert exc.http_status == 413
    assert exc.code == "context_length_exceeded"

    rejected_records = [
        rec
        for rec in caplog.records
        if rec.name == "adapters.agy_runtime" and "delivery_capacity_rejected" in rec.getMessage()
    ]
    assert len(rejected_records) == 1
    rec = rejected_records[0]
    log_msg = rec.getMessage()
    rec_args = rec.args
    assert isinstance(rec_args, tuple)
    assert len(rec_args) >= 1
    first_arg = rec_args[0]
    assert isinstance(first_arg, dict)
    payload = cast(dict[str, object], first_arg)
    assert payload["reason"] == expected_reason
    assert payload["truncated"] is False

    encoder = agy_runtime_mod.AgyStreamJsonDriver(snap.resident).encode_turn
    decision = agy_runtime_mod.evaluate_delivery_capacity(
        prompt,
        single_frame_encoder=encoder,
        limits=snap.lossless,
        framing_enabled=snap.chunk_framing_enabled,
        tool_emulation=False,
        limit_source="default",
    )
    assert decision.allowed is False
    assert decision.reason == expected_reason

    exc_text = f"{exc} {getattr(exc, 'message', '')} {getattr(exc, 'detail', '')}"
    assert _SECRET_SENTINEL not in log_msg
    assert _SECRET_SENTINEL not in caplog.text
    assert _SECRET_SENTINEL not in repr(payload)
    assert _SECRET_SENTINEL not in exc_text
    assert _SECRET_SENTINEL not in repr(exc)
    cause = exc.__cause__
    assert _SECRET_SENTINEL not in repr(cause)
    assert _SECRET_SENTINEL not in str(cause)
    if cause is not None:
        assert _SECRET_SENTINEL not in repr(cause.args)
        assert _SECRET_SENTINEL not in repr(getattr(cause, "__dict__", {}))
    formatted_chain = "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )
    assert _SECRET_SENTINEL not in formatted_chain
    assert _SECRET_SENTINEL not in repr(vars(exc))
    return exc_text, payload, log_msg


def test_flag_on_unmocked_chunk_limit_overflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    prompt = f"{_SECRET_SENTINEL} " + ("x" * 110_000)
    exc_text, payload, _log_msg = _run_unmocked_overflow_case(
        tmp_path,
        monkeypatch,
        caplog,
        safe_frame_bytes=16384,
        hard_frame_clamp_bytes=98304,
        max_chunks=2,
        framing_enabled=True,
        prompt=prompt,
        expected_reason="lossless_max_chunks_exceeded",
        lossless_enabled=True,
    )
    assert payload["reason"] == "lossless_max_chunks_exceeded"
    assert "lossless max_chunks (2)" in exc_text


def test_flag_on_unmocked_single_frame_clamp_overflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    prompt = f"{_SECRET_SENTINEL} " + ("x" * 110_000)
    exc_text, payload, _log_msg = _run_unmocked_overflow_case(
        tmp_path,
        monkeypatch,
        caplog,
        safe_frame_bytes=16384,
        hard_frame_clamp_bytes=98304,
        max_chunks=2,
        framing_enabled=False,
        prompt=prompt,
        expected_reason="single_frame_clamp_exceeded",
        lossless_enabled=False,
    )
    assert payload["reason"] == "single_frame_clamp_exceeded"
    assert "single_frame_clamp_exceeded" in exc_text
    assert "lossless max_chunks" not in exc_text
