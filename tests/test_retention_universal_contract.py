"""Universal retention contract, proven against a third synthetic driver.

Deterministic L1/L0 checks: no sockets, subprocesses or sleeps. Two inputs are derived
rather than hard-coded: the clean Termination/Integrity pair comes from the contract's
own verdicts, and the five new modules are found by file name or by the driver-sync
method they define.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field, replace
from functools import lru_cache
from itertools import product
from pathlib import Path

import pytest

from core.stdio_resident.retention_config import (
    DriverSyncPort,
    DriverSyncRegistry,
    DriverTurnContext,
    PreTurnVeto,
    ProbeReceipts,
    RawCursorObservation,
    ResetObservation,
    RetentionConfig,
)
from core.stdio_resident.retention_contract import (
    Capability,
    Disposition,
    Integrity,
    Outcome,
    ProofKind,
    RetentionPolicy,
    Termination,
    classify_turn,
)
from core.stdio_resident.retention_coordinator import (
    ReleasePort,
    ShadowSampleStats,
    TurnOutcomeRecord,
    evaluate_turn_retention,
    shadow_promotion_ready,
)
from core.stdio_resident.retention_proof_router import (
    RawTurnSignals,
    TurnLedger,
    TurnTicket,
    build_turn_facts,
    is_thinking_only_eligible,
)

ROOT = Path(__file__).resolve().parents[1]
CORE = "core/stdio_resident/"
ADAPTERS = "adapters/stdio_drivers/"
ROUTER = CORE + "retention_proof_router.py"
GENERIC = (CORE + "retention_config.py", ROUTER, CORE + "retention_coordinator.py")
# (path, minimum LOC, maximum LOC)
FROZEN = (
    (CORE + "retention_contract.py", 267, 267),
    (CORE + "process_pool.py", 1, 684),
    (CORE + "codex_driver.py", 1, 472),
    (CORE + "codex_protocol_fsm.py", 1, 375),
    (ADAPTERS + "muse_driver.py", 1, 341),
    (ADAPTERS + "muse_session_lifecycle.py", 1, 299),
)
DRIVER_ID = "acme-stub"
PREFIX = "RETENTION_ACME_STUB_"
SESSION = "wire-session-1"
LIMITS = {"MAX_OUTPUT_TOKENS": "100", "MAX_NON_ANSWER_STREAK": "3", "RPC_TIMEOUT_S": "5.0"}
LIVE = {"LIVE": "true", "ALLOW_THINKING_ONLY": "true", "RESUMABLE_CURSOR": "true"} | LIMITS
CURSOR_PROVEN = ProbeReceipts(resumable_cursor_proven=True)
ALL_PROVEN = ProbeReceipts(resumable_cursor_proven=True, fresh_reset_proven=True)
READY = ShadowSampleStats(
    ordinary_turns=1000, thinking_only_turns=30, shadow_rpcs=0,
    shadow_mutations=0, redaction_leaks=0, diverged_turns=0,
)


@dataclass
class StubThirdDriver:
    """A vendor-neutral driver implementing both retention ports."""

    driver_id: str = DRIVER_ID
    supports_affinity_eviction: bool = True
    released: list[str] = field(default_factory=list)
    evicted: list[str] = field(default_factory=list)
    resets: int = 0

    def pre_turn_veto(self, ctx: DriverTurnContext) -> PreTurnVeto:
        if ctx.mcp_active:
            return PreTurnVeto(False, "mcp_active")
        return PreTurnVeto(True)

    def allowed_capabilities(
        self, ctx: DriverTurnContext, configured: frozenset[Capability]
    ) -> frozenset[Capability]:
        return frozenset() if ctx.ephemeral else configured

    def validate_cursor_observation(self, obs: RawCursorObservation) -> tuple[bool, str]:
        ok = obs.driver_id == self.driver_id and bool(obs.wire_turn_id.strip())
        return ok, ("" if ok else "cursor_rejected")

    def validate_reset_observation(self, obs: ResetObservation) -> tuple[bool, str]:
        ok = obs.driver_id == self.driver_id and obs.ack_ok
        return ok, ("" if ok else "reset_rejected")

    def on_keep_fresh_only(self, handle_id: str) -> bool:
        self.evicted.append(handle_id)
        return True

    def release_keep_resumable(self, handle_id: str) -> bool:
        self.released.append("release_keep_resumable")
        return bool(handle_id)

    def release_keep_fresh_only(self, handle_id: str) -> bool:
        self.released.append("release_keep_fresh_only")
        return bool(handle_id)

    def release_retire(self, handle_id: str) -> bool:
        self.released.append("release_retire")
        return bool(handle_id)

    def run_reset(self) -> ResetObservation:
        self.resets += 1
        return ResetObservation(self.driver_id, SESSION, "new", True, True)


def _conforms(candidate: object) -> bool:
    return isinstance(candidate, DriverSyncPort) and isinstance(candidate, ReleasePort)


def _load(flags: dict[str, str]) -> RetentionConfig:
    env = {PREFIX + name: value for name, value in flags.items()}
    return RetentionConfig.for_driver(DRIVER_ID, env)


def _ticket(session: str = SESSION, cursor: str = "cursor-1") -> TurnTicket:
    return TurnLedger().issue_ticket(
        epoch=1, driver_id=DRIVER_ID, wire_session_id=session, previous_cursor=cursor
    )


def _raw_signals(
    text: str, termination: Termination, integrity: Integrity
) -> RawTurnSignals:
    return RawTurnSignals(
        visible_text=text, tool_calls_count=0, reasoning_present=not text,
        termination=termination, integrity=integrity, transport_ok=True,
        isolation_ok=True, auxiliary_lane_clean=True, total_output_tokens=20,
    )


@lru_cache(maxsize=1)
def _clean_terminal() -> tuple[Termination, Integrity]:
    """Find the pair the contract accepts for both an answer and a thinking-only turn."""
    ticket = _ticket()
    policy = RetentionPolicy(
        allow_thinking_only=True, max_output_tokens=100, max_non_answer_streak=3,
        capabilities=frozenset({Capability.FRESH_RESET}),
    )
    for termination, integrity in product(Termination, Integrity):
        answer = build_turn_facts(ticket, _raw_signals("ok", termination, integrity))
        thinking = build_turn_facts(ticket, _raw_signals("", termination, integrity))
        eligible, _ = is_thinking_only_eligible(thinking, policy, PreTurnVeto(True))
        if classify_turn(answer) is Outcome.ANSWER and eligible:
            return termination, integrity
    raise AssertionError("contract accepts no clean Termination/Integrity pair")


def _signals(text: str) -> RawTurnSignals:
    return _raw_signals(text, *_clean_terminal())


def _observation(
    before: str = "cursor-1", after: str = "cursor-2", *,
    session: str = SESSION, turn: str = "wire-turn-1", confirmed: bool = True,
) -> RawCursorObservation:
    return RawCursorObservation(DRIVER_ID, session, turn, before, after, confirmed)


def _evaluate(
    driver: StubThirdDriver, config: RetentionConfig, signals: RawTurnSignals, *,
    obs: RawCursorObservation | None = None, receipts: ProbeReceipts = CURSOR_PROVEN,
    ticket: TurnTicket | None = None,
) -> TurnOutcomeRecord:
    ctx = DriverTurnContext(DRIVER_ID, ephemeral=False, zero_canon=False, mcp_active=False)
    return evaluate_turn_retention(
        config=config, receipts=receipts, port=driver, ctx=ctx,
        ticket=ticket or _ticket(), signals=signals, ledger=TurnLedger(),
        handle_id="handle-1", obs=obs, reset_executor=driver.run_reset,
        release_port=driver,
    )


def _telemetry(record: TurnOutcomeRecord) -> dict[str, object]:
    assert record.telemetry is not None
    return record.telemetry


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _functions(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef)
    return [node for node in ast.walk(tree) if isinstance(node, kinds)]


def _loc(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


@lru_cache(maxsize=1)
def _new_modules() -> tuple[str, ...]:
    frozen = {name for name, _, _ in FROZEN}
    found: set[str] = set(GENERIC)
    for path in (p for base in (CORE, ADAPTERS) for p in (ROOT / base).rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        if name in frozen:
            continue
        methods = {node.name for node in _functions(_tree(path))}
        if "retention" in path.stem or "validate_cursor_observation" in methods:
            found.add(name)
    assert len(found) == 5, f"expected 5 new retention modules, found {sorted(found)}"
    return tuple(sorted(found))


def _mints_sync_proof(tree: ast.Module) -> bool:
    names = {"SyncProof"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names |= {a.asname for a in node.names if a.name == "SyncProof" and a.asname}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in names:
                return True
            if isinstance(func, ast.Attribute) and func.attr == "SyncProof":
                return True
    return False


def test_third_driver_registers_through_public_ports() -> None:
    driver, registry = StubThirdDriver(), DriverSyncRegistry()
    assert _conforms(driver)
    registry.register(driver)
    assert registry.get("ACME-STUB") is driver
    assert registry.registered_ids() == (DRIVER_ID,)
    with pytest.raises(ValueError, match="duplicate_driver_id"):
        registry.register(StubThirdDriver())
    config = _load(LIVE)
    assert (config.driver_id, config.mode, config.config_error) == (DRIVER_ID, "live", None)
    assert (config.max_output_tokens, config.max_non_answer_streak) == (100, 3)
    assert config.rpc_timeout_s == 5.0


@pytest.mark.parametrize("limits", [{}, LIMITS], ids=["no-limits", "limits"])
def test_third_driver_shadow_only_observes(limits: dict[str, str]) -> None:
    driver = StubThirdDriver()
    record = _evaluate(driver, _load({"SHADOW": "true"} | limits), _signals("hello"))
    event = _telemetry(record)
    assert (event["driver"], event["mode"]) == (DRIVER_ID, "shadow")
    assert not {"cursor_digest", "session_id", "prompt", "visible_text"} & event.keys()
    assert (record.reset_rpcs_called, record.release_calls) == (0, ())
    assert (driver.resets, driver.released) == (0, [])


@pytest.mark.parametrize(
    ("text", "obs", "proof"),
    [("hello", None, ProofKind.LEGACY_CURRENT), ("", _observation(), ProofKind.CURRENT_CURSOR)],
    ids=["answer", "thinking-only"],
)
def test_third_driver_live_keeps_resumable(
    text: str, obs: RawCursorObservation | None, proof: ProofKind
) -> None:
    driver = StubThirdDriver()
    record = _evaluate(driver, _load(LIVE), _signals(text), obs=obs)
    assert _telemetry(record)["proof_kind"] == proof.value
    assert record.effective_disposition is Disposition.KEEP_RESUMABLE
    assert record.reset_rpcs_called == driver.resets == 0
    assert record.release_calls == tuple(driver.released) == ("release_keep_resumable",)


@pytest.mark.parametrize(
    "obs",
    [None, _observation(after="cursor-1"), _observation(session="other"),
     _observation(confirmed=False)],
    ids=["missing", "not-advanced", "wrong-session", "unconfirmed"],
)
def test_third_driver_unproven_cursor_retires(obs: RawCursorObservation | None) -> None:
    record = _evaluate(StubThirdDriver(), _load(LIVE), _signals(""), obs=obs)
    assert record.effective_disposition is Disposition.RETIRE
    assert record.release_calls == ("release_retire",)


def test_third_driver_disconnect_retires_without_failure() -> None:
    driver = StubThirdDriver()
    signals = replace(_signals(""), client_disconnected=True)
    record = _evaluate(driver, _load(LIVE), signals, obs=_observation())
    assert record.effective_disposition is Disposition.RETIRE
    assert record.reset_rpcs_called == driver.resets == 0
    assert record.record_failure_called is False
    assert record.synthetic_http_502 is False


def test_inv1_only_router_mints_sync_proof() -> None:
    assert _mints_sync_proof(ast.parse("from c import SyncProof as P; P(kind=1)"))
    assert _mints_sync_proof(ast.parse("rc.SyncProof(kind=1)"))
    assert not _mints_sync_proof(ast.parse("def f(p: SyncProof) -> None: ..."))
    assert [n for n in _new_modules() if _mints_sync_proof(_tree(ROOT / n))] == [ROUTER]


@pytest.mark.parametrize(("name", "low", "high"), FROZEN)
def test_frozen_module_loc(name: str, low: int, high: int) -> None:
    assert low <= _loc(ROOT / name) <= high


def test_new_module_and_function_loc() -> None:
    oversized: list[str] = []
    for name in _new_modules():
        if _loc(ROOT / name) > 300:
            oversized.append(name)
        for node in _functions(_tree(ROOT / name)):
            if (node.end_lineno or node.lineno) - node.lineno + 1 > 40:
                oversized.append(f"{name}:{node.lineno} {node.name}")
    assert oversized == []


@pytest.mark.parametrize("name", GENERIC)
@pytest.mark.parametrize("vendor", ["codex", "muse"])
def test_generic_modules_name_no_vendor(name: str, vendor: str) -> None:
    assert vendor not in (ROOT / name).read_text(encoding="utf-8").lower()


@pytest.mark.parametrize("flags", [{"SHADOW": "true"} | LIMITS, LIVE], ids=["shadow", "live"])
@pytest.mark.parametrize("text", ["SECRET_PROMPT_XYZ", ""], ids=["answer", "thinking-only"])
def test_open10_sentinels_never_reach_telemetry(flags: dict[str, str], text: str) -> None:
    session, cursor, turn = "SECRET_SESSION_XYZ", "SECRET_CURSOR_XYZ", "SECRET_TURN_XYZ"
    ticket = _ticket(session, cursor + "-before")
    obs = _observation(cursor + "-before", cursor, session=session, turn=turn)
    record = _evaluate(StubThirdDriver(), _load(flags), _signals(text), obs=obs, ticket=ticket)
    wire = json.dumps(_telemetry(record))
    digest = TurnLedger().compute_cursor_digest(ticket, turn, cursor)
    for secret in (session, cursor, turn, "SECRET_PROMPT_XYZ", digest):
        assert secret not in wire


def test_shadow_is_zero_rpc_where_live_would_reset() -> None:
    live = RetentionConfig(
        DRIVER_ID, mode="live", allow_thinking_only=True, fresh_reset_enabled=True,
        max_output_tokens=100, max_non_answer_streak=3, rpc_timeout_s=5.0,
    )
    control, driver = StubThirdDriver(), StubThirdDriver()
    kept = _evaluate(control, live, _signals(""), receipts=ALL_PROVEN)
    assert kept.effective_disposition is Disposition.KEEP_FRESH_ONLY
    assert (control.resets, control.released) == (1, ["release_keep_fresh_only"])
    shadow = replace(live, mode="shadow")
    record = _evaluate(driver, shadow, _signals(""), receipts=ALL_PROVEN)
    assert record.contract_decision is not None
    assert record.effective_disposition is None
    assert (record.reset_rpcs_called, record.release_calls) == (0, ())
    assert (driver.resets, driver.released, driver.evicted) == (0, [], [])


def test_flag_off_is_inert() -> None:
    driver, config = StubThirdDriver(), _load({})
    assert config.mode == "off"
    record = _evaluate(driver, config, _signals(""), receipts=ALL_PROVEN)
    assert record == TurnOutcomeRecord(None, None, None, 0, (), False, False, False)
    assert (driver.resets, driver.released, driver.evicted) == (0, [], [])


@pytest.mark.parametrize(
    ("stats", "expected"),
    [
        (READY, (True, "ready")),
        (replace(READY, diverged_turns=5), (True, "ready")),
        (replace(READY, ordinary_turns=999), (False, "insufficient_ordinary")),
        (replace(READY, thinking_only_turns=29), (False, "insufficient_thinking_only")),
        (replace(READY, shadow_rpcs=1), (False, "shadow_rpcs")),
        (replace(READY, shadow_mutations=1), (False, "shadow_mutations")),
        (replace(READY, redaction_leaks=1), (False, "redaction_leaks")),
        (replace(READY, diverged_turns=10), (False, "diverge_rate")),
    ],
)
def test_shadow_promotion_gate(stats: ShadowSampleStats, expected: tuple[bool, str]) -> None:
    assert expected == shadow_promotion_ready(
        stats, min_ordinary=1000, min_thinking_only=30, max_diverge_rate=0.005
    )


def test_r1_post_reset_disconnect_and_refused_retire_and_stale_prev() -> None:
    from adapters.stdio_drivers.codex_retention_adapter import CodexRetentionAdapter
    from adapters.stdio_drivers.muse_retention_adapter import MuseRetentionAdapter
    from core.stdio_resident.retention_config import DriverTurnContext
    from core.stdio_resident.retention_proof_router import TurnLedger, route_passive_proof, route_reset_proof
    from core.stdio_resident.retention_contract import ProofKind

    # 1. Post-reset disconnect re-probe retires instead of keeping fresh-only
    driver = StubThirdDriver()
    live = _load(
        {
            "LIVE": "true",
            "ALLOW_THINKING_ONLY": "true",
            "FRESH_RESET": "true",
            "MAX_OUTPUT_TOKENS": "100",
            "MAX_NON_ANSWER_STREAK": "3",
            "RPC_TIMEOUT_S": "5.0",
        }
    )
    flips = iter([False, False, True])
    ledger = TurnLedger()
    ticket = ledger.issue_ticket(epoch=1, driver_id="acme-stub", wire_session_id=SESSION)
    ctx = DriverTurnContext(driver_id="acme-stub", ephemeral=False, zero_canon=False, mcp_active=False)
    rec = evaluate_turn_retention(
        config=live,
        receipts=ALL_PROVEN,
        port=driver,
        ctx=ctx,
        ticket=ticket,
        signals=_signals(""),
        ledger=ledger,
        handle_id="h-1",
        reset_executor=driver.run_reset,
        disconnect_probe=lambda: next(flips),
        release_port=driver,
    )
    assert rec.effective_disposition is Disposition.RETIRE
    assert rec.contract_decision is not None
    assert rec.contract_decision.disposition is Disposition.RETIRE

    # 2. Stale ticket.previous_cursor & driver_id mismatch rejected in router
    stale_ticket = ledger.issue_ticket(
        epoch=1, driver_id="acme-stub", wire_session_id="s-1", previous_cursor="c-1"
    )
    policy = live.to_policy(ALL_PROVEN)
    assert policy is not None
    from core.stdio_resident.retention_config import RawCursorObservation, ResetObservation
    from core.stdio_resident.retention_proof_router import build_turn_facts
    stale_obs = RawCursorObservation(
        driver_id="acme-stub", wire_session_id="s-1", wire_turn_id="t-2",
        before_cursor="", after_cursor="c-1", terminal_confirmed=True,
    )
    bad_drv = RawCursorObservation(
        driver_id="other", wire_session_id="s-1", wire_turn_id="t-2",
        before_cursor="c-1", after_cursor="c-2", terminal_confirmed=True,
    )
    facts = build_turn_facts(stale_ticket, _signals(""))
    pol_rc = replace(policy, capabilities=frozenset({Capability.RESUMABLE_CURSOR}))
    assert route_passive_proof(stale_ticket, facts, pol_rc, driver, stale_obs, ledger).proof.kind is ProofKind.NONE
    assert route_passive_proof(stale_ticket, facts, pol_rc, driver, bad_drv, ledger).proof.kind is ProofKind.NONE
    bad_rst = ResetObservation(
        driver_id="other", old_resource_id="a", new_resource_id="b", ack_ok=True, resource_distinct=True
    )
    assert route_reset_proof(stale_ticket, driver, bad_rst).proof.kind is ProofKind.NONE

    # 3. Codex rejects placeholder session id & wrong driver_id; Muse gates allowed_capabilities on principal_hash
    codex = CodexRetentionAdapter()
    assert codex.validate_cursor_observation(
        RawCursorObservation("codex", "th-123", "t1", "a", "b", True, True)
    ) == (False, "placeholder_session_id")
    assert codex.validate_cursor_observation(
        RawCursorObservation("other", "real-1", "t1", "a", "b", True, True)
    ) == (False, "driver_mismatch")
    muse = MuseRetentionAdapter(principal_hash_check=lambda: False)
    assert muse.allowed_capabilities(
        DriverTurnContext("muse", False, False, False), frozenset({Capability.RESUMABLE_CURSOR})
    ) == frozenset()
    assert muse.validate_cursor_observation(
        RawCursorObservation("muse", "s1", "t1", "v1:s1:1", "v1:s1:2", True, False)
    ) == (False, "history_head_mismatch")

    # 4. B1: non-bool disconnect_probe fails closed to RETIRE; B2: reset old_resource_id mismatch rejected; config_error reported
    bad_probe_rec = evaluate_turn_retention(
        config=live, receipts=ALL_PROVEN, port=driver, ctx=ctx, ticket=ticket,
        signals=_signals(""), ledger=ledger, handle_id="h-2",
        reset_executor=driver.run_reset, disconnect_probe=lambda: None,  # type: ignore[arg-type,return-value]
        release_port=driver,
    )
    assert bad_probe_rec.effective_disposition is Disposition.RETIRE
    wrong_sess_rst = ResetObservation("acme-stub", "other-sess", "new", True, True)
    blank_sess_rst = ResetObservation("acme-stub", "", "new", True, True)
    assert route_reset_proof(stale_ticket, driver, wrong_sess_rst).proof.kind is ProofKind.NONE
    assert route_reset_proof(stale_ticket, driver, blank_sess_rst).proof.kind is ProofKind.NONE
    conflict_cfg = _load({"SHADOW": "true", "LIVE": "true"})
    conflict_rec = evaluate_turn_retention(
        config=conflict_cfg, receipts=ALL_PROVEN, port=driver, ctx=ctx, ticket=ticket,
        signals=_signals("hi"), ledger=ledger, handle_id="h-3", release_port=driver,
    )
    assert conflict_rec.telemetry is not None
    assert conflict_rec.telemetry["reason"] == "shadow_live_conflict"
