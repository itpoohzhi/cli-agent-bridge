from __future__ import annotations

import ast
import copy
import inspect
import logging
import textwrap
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import adapters.stdio_drivers.agy_stream_driver as agy_stream_driver
from adapters.stdio_drivers.agy_pool_session import PoolFrame
from adapters.stdio_drivers.agy_resident_turn import (
    is_slot_early_stop_latched,
    new_early_stop_latch,
    record_slot_early_stop_on_retire,
    slot_epoch_key,
)
from adapters.stdio_drivers.agy_stream_driver import PoolDeps, ResidentAgyPool
from core.agy_native_early_stop import (
    NATIVE_TOOL_EARLY_STOP_ERR,
    EpochEarlyStopLatch,
)
from core.backend_adapter import TurnResult

_ENV_ON: dict[str, str] = {"BRIDGE_EARLY_STOP_ISOLATION_ENABLED": "true"}
_ENV_OFF: dict[str, str] = {"BRIDGE_EARLY_STOP_ISOLATION_ENABLED": "false"}


def _fake_result(error_kind: str = "") -> TurnResult:
    return cast(TurnResult, cast(object, SimpleNamespace(error_kind=error_kind)))


def _make_pool(
    monkeypatch: pytest.MonkeyPatch,
    base_env: Mapping[str, str],
) -> ResidentAgyPool:
    monkeypatch.setattr(
        agy_stream_driver,
        "build_default_pool_runtime",
        lambda *args, **kwargs: (SimpleNamespace(), SimpleNamespace(), False),
    )
    deps = PoolDeps(
        base_env=dict(base_env),
        driver=cast(Any, SimpleNamespace()),
        reasoning_policy_eval=cast(
            Any,
            lambda *args, **kwargs: SimpleNamespace(
                allowed=True, floor=0, reason="ok"
            ),
        ),
        max_idx_fn=cast(Any, lambda *args, **kwargs: 0),
    )
    return ResidentAgyPool(
        "/fake/launcher",
        cast(Any, SimpleNamespace()),
        deps=deps,
    )


def _make_slot(slot_key: str, epoch: int) -> Any:
    key = SimpleNamespace(canonical_key=lambda: slot_key)
    return SimpleNamespace(
        key=key,
        epoch=epoch,
        turns=1,
        spawn_policy_digest="pol-1",
        spawn_shape_fp="fp-1",
        spawn_print_timeout_s=120.0,
        last_fingerprint="fp-1",
        last_checkpoint=None,
        reasoning_state=SimpleNamespace(),
        transport=SimpleNamespace(is_alive=lambda: True),
    )


def _compile_in_driver(param_names: list[str], body: list[ast.stmt]) -> Callable[..., Any]:
    fn = ast.FunctionDef(
        name="_run",
        args=ast.arguments(
            posonlyargs=[],
            args=[ast.arg(arg=name) for name in param_names],
            kwonlyargs=[],
            kw_defaults=[],
            defaults=[],
        ),
        body=body,
        decorator_list=[],
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ast.fix_missing_locations(mod)
    ns: dict[str, Any] = {}
    exec(compile(mod, "<agy_stream_driver_branch>", "exec"), agy_stream_driver.__dict__, ns)
    return cast(Callable[..., Any], ns["_run"])


def _compile_acquire_reuse_branch() -> Callable[..., Any]:
    src = textwrap.dedent(inspect.getsource(ResidentAgyPool._acquire_slot))
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == "reused"
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.IsNot)
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value is None
        ):
            tail = ast.parse("return (None, 'retired', retry, None, next_gen)").body[0]
            return _compile_in_driver(
                ["self", "reused", "key", "ctx", "turn", "policy", "fingerprint", "required_s", "next_gen"],
                [copy.deepcopy(node), tail],
            )
    raise AssertionError("if reused is not None branch not found in _acquire_slot")


def _compile_execute_retire_branch() -> Callable[..., Any]:
    src = textwrap.dedent(inspect.getsource(ResidentAgyPool._execute_on_slot))
    tree = ast.parse(src)
    for node in ast.walk(tree):
        for _, value in ast.iter_fields(node):
            if not isinstance(value, list):
                continue
            for idx in range(len(value) - 1):
                first, second = value[idx], value[idx + 1]
                if (
                    isinstance(first, ast.Assign)
                    and isinstance(first.value, ast.Call)
                    and isinstance(first.value.func, ast.Name)
                    and first.value.func.id == "read_pool_turn"
                    and isinstance(second, ast.If)
                ):
                    tail = ast.parse("return result").body[0]
                    return _compile_in_driver(
                        ["self", "stream", "payload", "read", "lane", "slot", "epoch", "owns_slot"],
                        [copy.deepcopy(first), copy.deepcopy(second), tail],
                    )
    raise AssertionError("read_pool_turn retire branch not found in _execute_on_slot")


def test_new_early_stop_latch_and_pool_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    latch_a = new_early_stop_latch()
    latch_b = new_early_stop_latch()
    assert isinstance(latch_a, EpochEarlyStopLatch)
    assert latch_a is not latch_b
    latch_a.record_early_stop(slot_epoch_key("slot-x", 1))
    latch_a.retire_epoch(slot_epoch_key("slot-x", 1))
    assert latch_b.active_count() == 0
    assert latch_b.retired_count() == 0

    pool_a = _make_pool(monkeypatch, _ENV_OFF)
    pool_b = _make_pool(monkeypatch, _ENV_ON)
    assert isinstance(pool_a._early_stop_latch, EpochEarlyStopLatch)
    assert pool_a._early_stop_latch is not pool_b._early_stop_latch


def test_is_slot_early_stop_latched_flag_off_ignores_populated_latch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_EARLY_STOP_ISOLATION_ENABLED", "true")
    latch = new_early_stop_latch()
    key = slot_epoch_key("slot-a", 2)
    latch.record_early_stop(key)
    latch.retire_epoch(key)
    assert latch.is_latched(key) is True
    assert is_slot_early_stop_latched(latch, "slot-a", 2, {}) is False
    assert is_slot_early_stop_latched(latch, "slot-a", 2, _ENV_OFF) is False
    assert is_slot_early_stop_latched(latch, "slot-a", 2, _ENV_ON) is True


def test_record_slot_early_stop_on_retire_flag_off_noop(caplog: pytest.LogCaptureFixture) -> None:
    latch = new_early_stop_latch()
    logger = logging.getLogger("test.early_stop.off")
    with caplog.at_level(logging.INFO, logger=logger.name):
        res = record_slot_early_stop_on_retire(
            latch, "slot-a", 1, _fake_result(NATIVE_TOOL_EARLY_STOP_ERR), _ENV_OFF, logger
        )
    assert res is False
    assert latch.active_count() == 0
    assert latch.retired_count() == 0
    assert "early_stop_latch_recorded" not in caplog.text


@pytest.mark.parametrize(
    "error_kind",
    ["", "rate_limit", "quota_exceeded", "infra_error", "http_429"],
)
def test_record_slot_early_stop_ignores_non_early_stop_errors(error_kind: str) -> None:
    latch = new_early_stop_latch()
    logger = logging.getLogger("test.early_stop.other")
    res = record_slot_early_stop_on_retire(
        latch, "slot-a", 3, _fake_result(error_kind), _ENV_ON, logger
    )
    assert res is False
    assert latch.active_count() == 0
    assert latch.retired_count() == 0
    assert is_slot_early_stop_latched(latch, "slot-a", 3, _ENV_ON) is False


def test_record_slot_early_stop_flag_on_logs_and_retires_epoch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    latch = new_early_stop_latch()
    logger = logging.getLogger("test.early_stop.on")
    with caplog.at_level(logging.INFO, logger=logger.name):
        latched = record_slot_early_stop_on_retire(
            latch, "slot-a", 4, _fake_result(NATIVE_TOOL_EARLY_STOP_ERR), _ENV_ON, logger
        )
    assert isinstance(latched, bool)
    assert latch.retired_count() == 1
    assert latch.active_count() == 0
    assert is_slot_early_stop_latched(latch, "slot-a", 4, _ENV_ON) is True
    assert is_slot_early_stop_latched(latch, "slot-a", 5, _ENV_ON) is False
    assert "early_stop_latch_recorded" in caplog.text
    assert "epoch_key=slot-a:4" in caplog.text
    assert f"reason={NATIVE_TOOL_EARLY_STOP_ERR}" in caplog.text


@pytest.mark.parametrize("flag_on", [True, False])
def test_acquire_slot_refuses_latched_epoch_when_flag_on_only(
    monkeypatch: pytest.MonkeyPatch,
    flag_on: bool,
) -> None:
    pool = _make_pool(monkeypatch, _ENV_ON if flag_on else _ENV_OFF)
    reused = _make_slot("slot-reuse", 5)
    key_str = slot_epoch_key("slot-reuse", 5)
    pool._early_stop_latch.record_early_stop(key_str)
    pool._early_stop_latch.retire_epoch(key_str)

    retired: list[Any] = []
    monkeypatch.setattr(pool, "_retire", lambda slot: retired.append(slot) or True)
    monkeypatch.setattr(agy_stream_driver, "policy_digest_of", lambda _pol: "pol-1")
    monkeypatch.setattr(
        agy_stream_driver,
        "warm_frame",
        lambda *args, **kwargs: replace(PoolFrame("warm"), frame=b"{}"),
    )
    monkeypatch.setattr(
        agy_stream_driver,
        "prepare_warm_turn",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, floor=0, reason="ok"),
    )

    run_reuse = _compile_acquire_reuse_branch()
    slot_out, mode, frame_out, _floor, next_gen = run_reuse(
        pool, reused, reused.key, SimpleNamespace(), SimpleNamespace(turn_policy=None),
        SimpleNamespace(), "fp-1", 30.0, 1,
    )
    if flag_on:
        assert slot_out is None
        assert mode == "retired"
        assert frame_out.reason == "early_stop_latched"
        assert retired == [reused]
        assert next_gen == 2
    else:
        assert slot_out is reused
        assert mode == "hit_reuse"
        assert frame_out.frame == b"{}"
        assert retired == []


def test_execute_on_slot_healthy_and_teardown_do_not_retire_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _make_pool(monkeypatch, _ENV_ON)
    slot = _make_slot("slot-healthy", 2)
    retired: list[Any] = []
    monkeypatch.setattr(pool, "_retire", lambda s: retired.append(s) or True)
    monkeypatch.setattr(
        agy_stream_driver,
        "read_pool_turn",
        lambda *args, **kwargs: (_fake_result(""), True),
    )

    run_exec = _compile_execute_retire_branch()
    out = run_exec(pool, SimpleNamespace(), b"{}", SimpleNamespace(), None, slot, 2, lambda: True)
    assert getattr(out, "error_kind", "") == ""
    assert retired == []
    assert pool._early_stop_latch.retired_count() == 0
    assert pool._early_stop_latch.active_count() == 0

    teardown_fn = getattr(ResidentAgyPool, "_finish_teardown", None)
    if teardown_fn is not None:
        teardown_src = inspect.getsource(teardown_fn)
        assert "retire_epoch" not in teardown_src
        assert "record_slot_early_stop_on_retire" not in teardown_src


def test_execute_on_slot_early_stop_latches_and_blocks_next_reuse(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pool = _make_pool(monkeypatch, _ENV_ON)
    slot = _make_slot("slot-e2e", 7)
    retired: list[Any] = []
    monkeypatch.setattr(pool, "_retire", lambda s: retired.append(s) or True)
    monkeypatch.setattr(
        agy_stream_driver,
        "read_pool_turn",
        lambda *args, **kwargs: (_fake_result(NATIVE_TOOL_EARLY_STOP_ERR), False),
    )
    monkeypatch.setattr(
        agy_stream_driver,
        "evaluate_parse_error_retention",
        lambda *args, **kwargs: SimpleNamespace(reason="native_tool_early_stop"),
    )
    monkeypatch.setattr(agy_stream_driver, "log_pool_retire", lambda *args, **kwargs: None)
    monkeypatch.setattr(agy_stream_driver, "policy_digest_of", lambda _pol: "pol-1")
    monkeypatch.setattr(
        agy_stream_driver,
        "warm_frame",
        lambda *args, **kwargs: replace(PoolFrame("warm"), frame=b"{}"),
    )
    monkeypatch.setattr(
        agy_stream_driver,
        "prepare_warm_turn",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, floor=0, reason="ok"),
    )

    run_exec = _compile_execute_retire_branch()
    with caplog.at_level(logging.INFO):
        run_exec(pool, SimpleNamespace(), b"{}", SimpleNamespace(), None, slot, 7, lambda: True)

    assert retired == [slot]
    assert pool._early_stop_latch.retired_count() == 1
    assert pool._early_stop_latch.active_count() == 0
    assert "early_stop_latch_recorded" in caplog.text
    assert "epoch_key=slot-e2e:7" in caplog.text

    run_reuse = _compile_acquire_reuse_branch()
    _, mode_old, frame_old, _, _ = run_reuse(
        pool, slot, slot.key, SimpleNamespace(), SimpleNamespace(turn_policy=None),
        SimpleNamespace(), "fp-1", 30.0, 1,
    )
    assert mode_old == "retired"
    assert frame_old.reason == "early_stop_latched"

    fresh_slot = _make_slot("slot-e2e", 8)
    reused_new, mode_new, _, _, _ = run_reuse(
        pool, fresh_slot, fresh_slot.key, SimpleNamespace(), SimpleNamespace(turn_policy=None),
        SimpleNamespace(), "fp-1", 30.0, 1,
    )
    assert reused_new is fresh_slot
    assert mode_new == "hit_reuse"


def test_agy_stream_driver_line_count_within_cap() -> None:
    driver_path = (
        Path(__file__).resolve().parent.parent
        / "adapters"
        / "stdio_drivers"
        / "agy_stream_driver.py"
    )
    assert len(driver_path.read_text(encoding="utf-8").splitlines()) <= 299
    assert driver_path.read_bytes().count(b"\n") <= 300
