"""Deterministic L1 tests for the retention coordinator.

UNVERIFIED: written from the W03 brief without sight of the sibling modules and never
run. The contract and router functions are replaced by fakes, so these tests cover
coordinator sequencing only, not integration with the real contract or router.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.stdio_resident import retention_contract as contract
from core.stdio_resident import retention_coordinator as coordinator
from core.stdio_resident import retention_proof_router as router
from core.stdio_resident.retention_contract import (
    Capability,
    Disposition,
    LifecycleStop,
    ProofKind,
)
from core.stdio_resident.retention_coordinator import (
    ReleasePort,
    ShadowSampleStats,
    TurnOutcomeRecord,
    evaluate_turn_retention,
    shadow_promotion_ready,
)

HANDLE = "handle-1"
BLANK = cast(Any, object())


@dataclass(frozen=True)
class FakeFacts:
    lifecycle_stop: LifecycleStop | None = None


@dataclass(frozen=True)
class FakePolicy:
    capabilities: frozenset[Capability] = frozenset({Capability.FRESH_RESET})


@dataclass
class FakeConfig:
    mode: str
    policy: FakePolicy | None
    driver_id: str = "driver-x"
    config_error: str | None = None

    def to_policy(self, _receipts: object) -> FakePolicy | None:
        return self.policy


@dataclass
class FakePort:
    log: list[str]
    veto: object
    fresh_ok: bool = True
    allowed: frozenset[Capability] = frozenset({Capability.FRESH_RESET})

    def pre_turn_veto(self, _ctx: object) -> object:
        return self.veto

    def allowed_capabilities(self, _ctx: object, _caps: object) -> frozenset[Capability]:
        return self.allowed

    def on_keep_fresh_only(self, _handle_id: str) -> bool:
        self.log.append("on_keep_fresh_only")
        return self.fresh_ok


@dataclass
class FakeRelease:
    log: list[str]
    supports_affinity_eviction: bool = True
    keep_ok: bool = True
    error: Exception | None = None
    handles: list[str] = field(default_factory=list)

    def _keep(self, name: str, handle_id: str) -> bool:
        self.log.append(name)
        self.handles.append(handle_id)
        if self.error is not None:
            raise self.error
        return self.keep_ok

    def release_keep_resumable(self, handle_id: str) -> bool:
        return self._keep("release_keep_resumable", handle_id)

    def release_keep_fresh_only(self, handle_id: str) -> bool:
        return self._keep("release_keep_fresh_only", handle_id)

    def release_retire(self, handle_id: str) -> bool:
        self.log.append("release_retire")
        self.handles.append(handle_id)
        return True


def _routed(kind: ProofKind) -> router.RoutedProof:
    # INVALID is only a placeholder: the coordinator forwards the state untouched.
    proof = cast(Any, SimpleNamespace(kind=kind))
    return router.RoutedProof(proof, router.CursorState.INVALID, "fake")


def _decide(facts: FakeFacts, _policy: object, proof: Any) -> SimpleNamespace:
    disposition = Disposition.RETIRE
    if facts.lifecycle_stop is None and proof.kind is ProofKind.CURRENT_CURSOR:
        disposition = Disposition.KEEP_RESUMABLE
    elif facts.lifecycle_stop is None and proof.kind is ProofKind.RESET_ACK:
        disposition = Disposition.KEEP_FRESH_ONLY
    return SimpleNamespace(disposition=disposition)


class Rig:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.log: list[str] = []
        self.mode = "live"
        self.policy: FakePolicy | None = FakePolicy()
        self.facts = FakeFacts()
        self.passive = ProofKind.NONE
        self.eligible = True
        self.reset_error: Exception | None = None
        self.port = FakePort(self.log, router.PreTurnVeto(allowed=True, reason=""))
        self.release = FakeRelease(self.log)
        fakes: dict[str, Callable[..., object]] = {
            "build_turn_facts": lambda *_: self.facts,
            "route_passive_proof": lambda *_: _routed(self.passive),
            "route_reset_proof": lambda *_: _routed(ProofKind.RESET_ACK),
            "is_thinking_only_eligible": lambda *_: (self.eligible, ""),
        }
        for name, fake in fakes.items():
            monkeypatch.setattr(router, name, fake)
        monkeypatch.setattr(contract, "decide_retention", _decide)
        monkeypatch.setattr(contract, "build_turn_telemetry_event", self._telemetry)

    def _telemetry(
        self, _decision: object, _facts: object, *, correlation_id: str = ""
    ) -> dict[str, object]:
        self.log.append("telemetry")
        return {"correlation_id": correlation_id, "session_id": "leak", "prompt": "leak"}

    def _reset(self) -> Any:
        self.log.append("reset")
        if self.reset_error is not None:
            raise self.reset_error
        return BLANK

    def veto(self) -> None:
        self.port.veto = router.PreTurnVeto(allowed=False, reason="vetoed")

    def run(
        self,
        *,
        probe: Callable[[], bool] | None = None,
        stops: Callable[[], LifecycleStop | None] | None = None,
        legacy: Disposition | None = None,
        with_release: bool = True,
    ) -> TurnOutcomeRecord:
        return evaluate_turn_retention(
            config=cast(Any, FakeConfig(self.mode, self.policy)),
            receipts=BLANK,
            port=cast(Any, self.port),
            ctx=BLANK,
            ticket=BLANK,
            signals=BLANK,
            ledger=BLANK,
            handle_id=HANDLE,
            reset_executor=self._reset,
            disconnect_probe=probe,
            lifecycle_stop_resampler=stops,
            release_port=self.release if with_release else None,
            legacy_disposition=legacy,
            correlation_id="corr-1",
        )


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(monkeypatch)


def _event(record: TurnOutcomeRecord) -> dict[str, object]:
    assert record.telemetry is not None
    return record.telemetry


def _assert_retired(rig: Rig, record: TurnOutcomeRecord) -> None:
    assert record.effective_disposition is Disposition.RETIRE
    assert record.release_calls[-1] == "release_retire"
    assert record.release_calls.count("release_retire") == 1
    assert _event(record)["effective_disposition"] == Disposition.RETIRE.value
    assert rig.log.count("telemetry") == 1
    assert rig.log[-1] == "telemetry"
    assert record.record_failure_called is False
    assert record.synthetic_http_502 is False


def test_off_mode_touches_nothing(rig: Rig) -> None:
    rig.mode = "off"
    rig.port.veto = None  # would raise if it were consulted
    record = rig.run()
    assert record == TurnOutcomeRecord(None, None, None, 0, (), False, False, False)
    assert rig.log == []


@pytest.mark.parametrize(
    ("legacy", "expected"),
    [
        (Disposition.KEEP_RESUMABLE, "MATCH"),
        (Disposition.RETIRE, "DIVERGED"),
        (None, "NOT_COMPARABLE"),
    ],
)
def test_shadow_compares_without_side_effects(
    rig: Rig, legacy: Disposition | None, expected: str
) -> None:
    rig.mode = "shadow"
    rig.passive = ProofKind.CURRENT_CURSOR
    record = rig.run(legacy=legacy)
    assert rig.log == ["telemetry"]
    assert record.effective_disposition is None
    assert (record.reset_rpcs_called, record.release_calls) == (0, ())
    assert _event(record)["legacy_comparison"] == expected
    assert _event(record)["effective_disposition"] is None


def test_shadow_never_resets_an_eligible_turn(rig: Rig) -> None:
    rig.mode = "shadow"
    record = rig.run()
    assert rig.log == ["telemetry"]
    assert record.reset_rpcs_called == 0
    assert _event(record)["proof_kind"] == ProofKind.NONE.value


def test_shadow_limits_unset(rig: Rig) -> None:
    rig.mode, rig.policy = "shadow", None
    record = rig.run(legacy=Disposition.RETIRE)
    assert record.telemetry == {
        "driver": "driver-x",
        "mode": "shadow",
        "legacy_comparison": "NOT_COMPARABLE",
        "reason": "limits_unset",
    }
    assert record.effective_disposition is None
    assert rig.log == []


def test_live_limits_unset_retires(rig: Rig) -> None:
    rig.policy = None
    record = rig.run()
    assert record.effective_disposition is Disposition.RETIRE
    assert record.release_calls == ("release_retire",)
    assert rig.log == ["release_retire"]


def test_invalid_veto_type_raises(rig: Rig) -> None:
    rig.port.veto = True
    with pytest.raises(TypeError):
        rig.run()
    assert rig.log == []


def test_disconnect_fact_short_circuits(rig: Rig) -> None:
    rig.facts = FakeFacts(LifecycleStop.DISCONNECTED)
    record = rig.run()
    assert record.reset_rpcs_called == 0
    assert "reset" not in rig.log
    _assert_retired(rig, record)


@pytest.mark.parametrize("answers", [[True], [False, True]])
def test_disconnect_probe_blocks_reset(rig: Rig, answers: list[bool]) -> None:
    pending = iter(answers)
    record = rig.run(probe=lambda: next(pending))
    assert record.reset_rpcs_called == 0
    assert "reset" not in rig.log
    _assert_retired(rig, record)


def test_disconnect_overrides_current_cursor(rig: Rig) -> None:
    rig.passive = ProofKind.CURRENT_CURSOR
    record = rig.run(probe=lambda: True)
    assert record.release_calls == ("release_retire",)
    _assert_retired(rig, record)


def test_veto_blocks_reset(rig: Rig) -> None:
    rig.veto()
    record = rig.run()
    assert record.reset_rpcs_called == 0
    assert "reset" not in rig.log
    assert _event(record)["veto_reason"] == "vetoed"
    _assert_retired(rig, record)


def test_veto_blocks_keep_resumable(rig: Rig) -> None:
    rig.veto()
    rig.passive = ProofKind.CURRENT_CURSOR
    record = rig.run()
    assert record.release_calls == ("release_retire",)
    _assert_retired(rig, record)


def test_ineligible_turn_skips_reset(rig: Rig) -> None:
    rig.eligible = False
    record = rig.run()
    assert record.reset_rpcs_called == 0
    _assert_retired(rig, record)


def test_driver_can_remove_reset_capability(rig: Rig) -> None:
    rig.port.allowed = frozenset()
    record = rig.run()
    assert record.reset_rpcs_called == 0
    assert _event(record)["capabilities"] == []
    _assert_retired(rig, record)


def test_driver_cannot_widen_capabilities(rig: Rig) -> None:
    rig.policy = FakePolicy(frozenset())
    record = rig.run()
    assert record.reset_rpcs_called == 0
    assert _event(record)["capabilities"] == []


def test_current_cursor_skips_reset_and_keeps(rig: Rig) -> None:
    rig.passive = ProofKind.CURRENT_CURSOR
    record = rig.run()
    assert rig.log == ["release_keep_resumable", "telemetry"]
    assert record.reset_rpcs_called == 0
    assert record.effective_disposition is Disposition.KEEP_RESUMABLE
    assert rig.release.handles == [HANDLE]


def test_reset_ack_keeps_fresh_only(rig: Rig) -> None:
    record = rig.run(probe=lambda: False, stops=lambda: None)
    assert rig.log == [
        "reset",
        "on_keep_fresh_only",
        "release_keep_fresh_only",
        "telemetry",
    ]
    assert record.reset_rpcs_called == 1
    assert record.quarantined is False
    assert record.effective_disposition is Disposition.KEEP_FRESH_ONLY


@pytest.mark.parametrize("error", [RuntimeError("boom"), TimeoutError()])
def test_reset_failure_quarantines_without_retry(rig: Rig, error: Exception) -> None:
    rig.reset_error = error
    record = rig.run()
    assert rig.log == ["reset", "release_retire", "telemetry"]
    assert record.reset_rpcs_called == 1
    assert record.quarantined is True
    assert _event(record)["proof_kind"] == ProofKind.NONE.value
    _assert_retired(rig, record)


@pytest.mark.parametrize("stop", list(LifecycleStop))
def test_post_reset_stop_retires(rig: Rig, stop: LifecycleStop) -> None:
    record = rig.run(stops=lambda: stop)
    assert record.reset_rpcs_called == 1
    assert record.release_calls == ("release_retire",)
    _assert_retired(rig, record)


def test_missing_affinity_eviction_retires(rig: Rig) -> None:
    rig.release.supports_affinity_eviction = False
    record = rig.run()
    assert record.contract_decision is not None
    assert record.contract_decision.disposition is Disposition.KEEP_FRESH_ONLY
    assert "on_keep_fresh_only" not in rig.log
    assert record.release_calls == ("release_retire",)
    _assert_retired(rig, record)


def test_on_keep_fresh_only_refusal_retires(rig: Rig) -> None:
    rig.port.fresh_ok = False
    record = rig.run()
    assert record.release_calls == ("release_retire",)
    _assert_retired(rig, record)


def test_release_keep_fresh_only_refusal_retires(rig: Rig) -> None:
    rig.release.keep_ok = False
    record = rig.run()
    assert record.release_calls == ("release_keep_fresh_only", "release_retire")
    _assert_retired(rig, record)


def test_release_keep_resumable_refusal_updates_telemetry(rig: Rig) -> None:
    rig.passive = ProofKind.CURRENT_CURSOR
    rig.release.keep_ok = False
    record = rig.run()
    assert rig.log == ["release_keep_resumable", "release_retire", "telemetry"]
    assert _event(record)["contract_disposition"] == Disposition.KEEP_RESUMABLE.value
    _assert_retired(rig, record)


def test_release_exception_quarantines_and_retires(rig: Rig) -> None:
    rig.passive = ProofKind.CURRENT_CURSOR
    rig.release.error = RuntimeError("release failed")
    record = rig.run()
    assert record.quarantined is True
    _assert_retired(rig, record)


def test_missing_release_port_reports_retire(rig: Rig) -> None:
    rig.passive = ProofKind.CURRENT_CURSOR
    record = rig.run(with_release=False)
    assert record.effective_disposition is Disposition.RETIRE
    assert record.release_calls == ()


def test_telemetry_is_sanitized(rig: Rig) -> None:
    event = _event(rig.run())
    assert set(event) == {
        "correlation_id",
        "driver",
        "mode",
        "proof_kind",
        "capabilities",
        "cursor_state",
        "contract_disposition",
        "effective_disposition",
        "veto_reason",
        "legacy_comparison",
    }
    assert event["correlation_id"] == "corr-1"
    assert event["capabilities"] == [str(Capability.FRESH_RESET.value)]
    assert "leak" not in repr(event)


def test_release_port_is_runtime_checkable(rig: Rig) -> None:
    assert isinstance(rig.release, ReleasePort)
    assert not isinstance(object(), ReleasePort)


GOOD = ShadowSampleStats(100, 10, 0, 0, 0, 5)


def _ready(
    stats: ShadowSampleStats, ordinary: int = 100, thinking: int = 10, rate: float = 0.05
) -> tuple[bool, str]:
    return shadow_promotion_ready(
        stats,
        min_ordinary=ordinary,
        min_thinking_only=thinking,
        max_diverge_rate=rate,
    )


def test_promotion_ready_at_exact_limits() -> None:
    assert _ready(GOOD) == (True, "ready")


@pytest.mark.parametrize(
    ("stats", "reason"),
    [
        (replace(GOOD, shadow_rpcs=1), "shadow_rpcs"),
        (replace(GOOD, shadow_mutations=1), "shadow_mutations"),
        (replace(GOOD, redaction_leaks=1), "redaction_leaks"),
        (replace(GOOD, ordinary_turns=99), "insufficient_ordinary"),
        (replace(GOOD, thinking_only_turns=9), "insufficient_thinking_only"),
        (replace(GOOD, diverged_turns=6), "diverge_rate"),
        (replace(GOOD, diverged_turns=-1), "diverge_rate"),
    ],
)
def test_promotion_rejects_bad_stats(stats: ShadowSampleStats, reason: str) -> None:
    assert _ready(stats) == (False, reason)


@pytest.mark.parametrize(
    ("ordinary", "thinking", "rate"),
    [(-1, 10, 0.05), (100, -1, 0.05), (100, 10, -0.1), (100, 10, float("nan"))],
)
def test_promotion_rejects_bad_thresholds(
    ordinary: int, thinking: int, rate: float
) -> None:
    assert _ready(GOOD, ordinary, thinking, rate) == (False, "invalid_threshold")


def test_module_static_limits() -> None:
    source = inspect.getsource(coordinator)
    assert len(source.splitlines()) <= 300
    assert not [name for name in ("codex", "muse") if name in source.lower()]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef):
            assert node.end_lineno is not None
            assert node.end_lineno - node.lineno + 1 <= 40, node.name
        if isinstance(node, ast.Call):
            assert not ast.unparse(node.func).endswith("SyncProof")
