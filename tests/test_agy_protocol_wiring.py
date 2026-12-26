"""Контракт wiring-верификатора протокольных фич AGY (Council cycle 2/3, F-001)."""

from __future__ import annotations

import ast
from pathlib import Path
from types import MappingProxyType
from unittest.mock import Mock, call, patch

import pytest

from adapters import agy_turn_delivery as td
from adapters.agy_config import AgyConfigSnapshot
from adapters.agy_reasoning_runner import AgyReasoningRunner, RunnerConfig
from adapters.agy_turn_resume import ResumeRequest
from core.backend_adapter import TurnContext

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = "adapters/agy_runtime.py"
DELIVERY = "adapters/agy_turn_delivery.py"
RUNNER = "adapters/agy_reasoning_runner.py"
STREAM = "adapters/agy_turn_stream.py"

# Флаг читается только для health, источник reasoning не создаётся.
HEARTBEAT_ONLY = """
from adapters.agy_reasoning_runner import evaluate_sqlite_reasoning_policy

def health_snapshot():
    enabled = evaluate_sqlite_reasoning_policy().enabled
    return {"sqlite_reasoning_mode": "live" if enabled else "off"}
"""


def _call_name(call: ast.Call) -> str:
    """Имя вызываемого, для getattr с литералом имя запрошенного атрибута."""
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if not isinstance(func, ast.Name):
        return ""
    if func.id == "getattr" and isinstance(call.args[1], ast.Constant):
        return str(call.args[1].value)
    return func.id


def _import_aliases(nodes: list[ast.AST]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
    return aliases


def _function_bodies(nodes: list[ast.AST], name: str) -> list[ast.FunctionDef]:
    return [n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == name]


def _function_calls(bodies: list[ast.FunctionDef]) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for body in bodies:
        calls.extend(n for n in ast.walk(body) if isinstance(n, ast.Call))
    return calls


def _called_names(path: str, function: str) -> set[str]:
    """Имена, вызванные внутри функции, с раскрытием as-импортов."""
    nodes = list(ast.walk(ast.parse((ROOT / path).read_text(encoding="utf-8"))))
    real = _import_aliases(nodes)
    calls = _function_calls(_function_bodies(nodes, function))
    return {real.get(name, name) for name in map(_call_name, calls)}


def _has_top_level_base(module: ast.Module, class_name: str, base_name: str) -> bool:
    return any(
        isinstance(base, ast.Name) and base.id == base_name
        for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == class_name
        for base in node.bases
    )


@pytest.mark.parametrize(
    "wiring_ref",
    (
        "core/agy_protocol_parity.py:tree",
        "core/agy_protocol_parity.py:walk",
        "core/agy_protocol_parity.py:agy_parity_gate",
        "core/agy_protocol_parity.py:importlib",
        "core/agy_protocol_parity.py:evaluate_parity",
        "core/gopro_sse.py:_integer",
        "core/gopro_sse.py:as_int",
    ),
)
def test_wiring_verified_branches(wiring_ref: str) -> None:
    """Каждая ветка AST-матчера wiring подтверждается положительным кейсом."""
    from core import agy_protocol_parity as parity

    assert parity._wiring_verified(wiring_ref) is True


def test_wiring_verified_negative_cases() -> None:
    """Отрицательные кейсы wiring: битый файл и отсутствующее имя."""
    from core import agy_protocol_parity as parity

    assert parity._wiring_verified("core/definitely_missing_module.py:name") is False
    assert (
        parity._wiring_verified("core/agy_protocol_parity.py:definitely_missing_symbol")
        is False
    )


@pytest.mark.parametrize(
    "feature",
    ("sqlite_reasoning", "tool_emulation", "zero_canon", "lossless_delivery"),
)
def test_wired_features_covered(feature: str) -> None:
    """Подключённые на agy-пути контракты обязаны быть covered."""
    from core import agy_protocol_parity as parity

    assert feature in parity.hub_feature_coverage()


@pytest.mark.parametrize(
    "feature",
    ("ban_dash_p", "effort_required", "session_continuity", "tool_call_cap"),
)
def test_unwired_features_unknown(feature: str) -> None:
    """Неподключённые контракты остаются unknown до Phase 4 (AD-001)."""
    from core import agy_protocol_parity as parity

    assert feature not in parity.hub_feature_coverage()


@pytest.mark.parametrize(
    ("path", "function", "symbol"),
    (
        (DELIVERY, "_eligible_dir", "evaluate_sqlite_reasoning_policy"),
        (DELIVERY, "_read_anchor", "read_sqlite_max_idx"),
        (DELIVERY, "__init__", "AgyTurnStream"),
        (DELIVERY, "bind", "attach_runner"),
        (DELIVERY, "_advance", "_read_anchor"),
        (RUNTIME, "execute_turn", "_run_attempt"),
        (RUNTIME, "_run_attempt", "_eligible_dir"),
        (RUNTIME, "_run_attempt", "prepare"),
        (RUNTIME, "prepare", "TurnRunner"),
        (RUNTIME, "guarded", "extract_control_cid"),
        (RUNTIME, "_deliver_framed", "start"),
        (RUNNER, "evaluate_sqlite_reasoning_policy", "resolve_sqlite_reasoning_flag"),
        (STREAM, "_close_reasoning_lane", "stop_and_drain"),
    ),
)
def test_sqlite_reasoning_turn_path_calls(
    path: str, function: str, symbol: str
) -> None:
    """Источник вызывается на пути хода, запись в health_snapshot не в счёт."""
    assert symbol in _called_names(path, function)


def test_runtime_delegates_to_turn_delivery() -> None:
    """В prepare имя AgyReasoningRunner ссылается на подкласс из модуля доставки."""
    runtime = ast.parse((ROOT / RUNTIME).read_text(encoding="utf-8"))
    imports = {
        alias.asname or alias.name: alias.name
        for node in runtime.body
        if isinstance(node, ast.ImportFrom)
        and node.module == "adapters.agy_turn_delivery"
        for alias in node.names
    }
    assert imports["_Delivery"] == "_Delivery"
    assert imports["_eligible_dir"] == "_eligible_dir"
    assert imports["AgyReasoningRunner"] == "TurnRunner"
    delivery = ast.parse((ROOT / DELIVERY).read_text(encoding="utf-8"))
    assert _has_top_level_base(delivery, "TurnRunner", "AgyReasoningRunner")


def test_sqlite_reasoning_every_wiring_ref_verified() -> None:
    """any() в coverage скрыл бы устаревшую ссылку, поэтому проверяется каждая."""
    from core import agy_protocol_parity as parity

    refs = parity.PROTOCOL_FEATURE_WIRING["sqlite_reasoning"]
    assert refs
    assert [ref for ref in refs if not parity._wiring_verified(ref)] == []


@pytest.mark.parametrize("case", ("empty", "missing_symbol", "heartbeat_only"))
def test_sqlite_reasoning_drops_without_consumer(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Пустая декларация, чужой символ и один heartbeat не дают covered."""
    from core import agy_protocol_parity as parity

    heartbeat = tmp_path / "heartbeat.py"
    heartbeat.write_text(HEARTBEAT_ONLY, encoding="utf-8")
    real = parity.PROTOCOL_FEATURE_WIRING
    symbols = [ref.partition(":")[2] for ref in real["sqlite_reasoning"]]
    refs = {
        "empty": (),
        "missing_symbol": (f"{RUNTIME}:definitely_missing_symbol",),
        "heartbeat_only": tuple(f"{heartbeat}:{symbol}" for symbol in symbols),
    }[case]
    before = parity.hub_feature_coverage()
    patched = MappingProxyType({**real, "sqlite_reasoning": refs})
    monkeypatch.setattr(parity, "PROTOCOL_FEATURE_WIRING", patched)

    assert set(before) - set(parity.hub_feature_coverage()) == {"sqlite_reasoning"}


@pytest.mark.parametrize("timed_out", [True, False])
def test_stop_skips_timed_out_or_joined_runner(timed_out: bool) -> None:
    runner = td.TurnRunner(RunnerConfig(), Mock())
    if timed_out:
        runner.timed_out = True
    else:
        assert runner.stop_and_drain(allow_final_drain=False)
    assert runner.metrics().joined is not timed_out
    with patch.object(AgyReasoningRunner, "stop_and_drain") as drain:
        runner._stop(False)
    drain.assert_not_called()


@pytest.fixture
def delivery(tmp_path: Path) -> td._Delivery:
    ctx = TurnContext("m", "e", "p")
    request = ResumeRequest(ctx, ctx.prompt, "", False)
    snap = AgyConfigSnapshot(1, tmp_path / "agy.json", None, ext_idle_timeout_s=3)
    attempt = request.attempt("cold", None)
    turn = td._Delivery(attempt, snap, None, tmp_path)
    turn.clock = lambda: 5.0
    turn.deadline = 15.0
    return turn


def test_wait_timeout_caps_only_before_first_delta(delivery: td._Delivery) -> None:
    assert delivery.wait_timeout() == 10
    delivery.runner = Mock(spec=AgyReasoningRunner)
    assert delivery.wait_timeout() == 3
    delivery.extend(15.0)
    assert delivery.wait_timeout() == 10


@pytest.mark.parametrize("missing", ["runner", "directory"])
def test_bind_missing_dependency(delivery: td._Delivery, missing: str) -> None:
    runner = Mock(spec=AgyReasoningRunner)
    if missing == "directory":
        delivery.directory = None
        delivery.runner = runner
    with patch.object(delivery, "begin") as begin:
        delivery.bind("cid", None, 1)
    begin.assert_not_called()
    runner.arm.assert_not_called()
    assert delivery.cid == ""


def test_synthetic_cid_after_ack_cancels_runner(delivery: td._Delivery) -> None:
    runner = Mock(spec=AgyReasoningRunner)
    delivery.runner = runner
    delivery.post_ack()
    delivery.bind("cid", None, 1)
    assert runner.method_calls == [call.cancel("late_cid_after_ack")]
    assert delivery.cid == ""


def test_failed_resume_anchor_stops_bind_before_ack(delivery: td._Delivery) -> None:
    runner = Mock(spec=AgyReasoningRunner)
    delivery.runner = runner
    delivery.attempt.is_resume = True
    with patch.object(delivery, "_advance", return_value=False) as advance:
        delivery.bind("cid", 7, 1)
    advance.assert_called_once_with("resume_anchor_failed", 1)
    runner.begin_ack.assert_not_called()
    runner.start.assert_not_called()


def test_failed_post_ack_anchor_cancels_and_drains(delivery: td._Delivery) -> None:
    runner = Mock(spec=AgyReasoningRunner)
    delivery.runner = runner
    delivery.bind("cid", None, 1)
    runner.begin_ack.assert_called_once_with()
    runner.reset_mock()
    advance = delivery._advance

    def checked_advance(reason: str, generation: int) -> bool:
        assert (reason, generation) == ("ack_anchor_failed", 2)
        outcome = advance(reason, generation)
        assert outcome is False
        return outcome

    with (
        patch.object(td, "_read_anchor", return_value=None),
        patch.object(delivery, "_advance", checked_advance),
    ):
        delivery.post_ack()
    assert runner.method_calls == [
        call.cancel("ack_anchor_failed"),
        call.stop_and_drain(allow_final_drain=False),
    ]
    assert delivery.cid == "" and delivery.attempt.anchor_idx is None
