from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

from core import first_progress_header as header
from core import first_progress_policy as first
from core import sterile_runtime_tree as tree
from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident import rate_limit_env as env
from core.stdio_resident import retry_strategy as retry
from core.stream_deadline_contract import DeadlineInputs

Probe = Callable[[pytest.MonkeyPatch, Path], None]

_ENV_KEYS = (
    "BRIDGE_FIRST_PROGRESS_HEADER_ENABLED",
    env.ZC_RECONNECT_FAST_FAIL_ENV,
    env.ZC_WILL_RETRY_MAX_COUNT_ENV,
    env.WILL_RETRY_MAX_COUNT_ENV,
)


@dataclass(frozen=True)
class _Baseline:
    first_event_s: float = 120.0
    idle_s: float = 41.0
    safety_cap_s: float = 900.0


def _resolve_baseline(_inputs: DeadlineInputs) -> _Baseline:
    return _Baseline()


def _probe_qoder(patch: pytest.MonkeyPatch, root: Path) -> None:
    patch.setenv("HOME", str(root))
    patch.setenv("BRIDGE_FIRST_PROGRESS_HEADER_ENABLED", "false")
    patch.setenv(env.ZC_RECONNECT_FAST_FAIL_ENV, "false")
    patch.chdir(root)
    qoder = Path(os.environ["HOME"]) / ".qoder"
    scan = qoder / "plugins" / "data" / "security-scan"
    scan.mkdir(parents=True, mode=0o700)
    for directory in (qoder, scan.parent.parent, scan.parent, scan):
        directory.chmod(0o700)
    assert tree.verify_qoder_runtime_plugins_tree(qoder) == (True, "ok")

    evil = scan / "evil.txt"
    _ = evil.write_text("untrusted", encoding="utf-8")
    assert tree.verify_qoder_runtime_plugins_tree(qoder) == (
        False, "zero_canon_dirty_home"
    )
    evil.unlink()
    assert tree.verify_qoder_runtime_plugins_tree(qoder) == (True, "ok")

    target = root / "empty-target"
    target.mkdir(mode=0o700)
    scan.rmdir()
    scan.symlink_to(target, target_is_directory=True)
    assert tree.verify_qoder_runtime_plugins_tree(qoder) == (
        False, "zero_canon_dirty_home"
    )
    scan.unlink()
    scan.mkdir(mode=0o700)
    assert tree.verify_qoder_runtime_plugins_tree(qoder) == (True, "ok")


def _probe_header(patch: pytest.MonkeyPatch, _root: Path) -> None:
    patch.setenv("BRIDGE_FIRST_PROGRESS_HEADER_ENABLED", "true")
    patch.setenv(env.ZC_RECONNECT_FAST_FAIL_ENV, "false")
    patch.setattr(first, "resolve_deadlines", _resolve_baseline)
    assert first.is_header_feature_enabled()

    valid = header.parse_first_progress_header(
        {header.FIRST_PROGRESS_HEADER_NAME: "240"},
        resolved_safety_cap_s=900.0,
    )
    assert valid.present
    assert valid.value_s == 240.0
    invalid: tuple[header.HeaderInput, ...] = (
        {header.FIRST_PROGRESS_HEADER_NAME: "2.4e2"},
        [
            (header.FIRST_PROGRESS_HEADER_NAME, "240"),
            (header.FIRST_PROGRESS_HEADER_NAME.lower(), "240"),
        ],
        {header.FIRST_PROGRESS_HEADER_NAME: "1200.01"},
    )
    for headers in invalid:
        with pytest.raises(header.InvalidFirstProgressHeaderError):
            _ = header.parse_first_progress_header(headers)

    inputs = cast(DeadlineInputs, object())
    enabled = first.bind_first_progress_snapshot(
        inputs,
        header_override_s=valid.value_s,
        enabled=first.is_header_feature_enabled(),
        total_budget_s=2000.0,
    )
    patch.setenv("BRIDGE_FIRST_PROGRESS_HEADER_ENABLED", "false")
    disabled = first.bind_first_progress_snapshot(
        inputs,
        header_override_s=valid.value_s,
        enabled=first.is_header_feature_enabled(),
        total_budget_s=2000.0,
    )
    assert enabled.enabled
    assert enabled.effective_first_event_s == 240.0
    assert enabled.header_override_s == 240.0
    assert not disabled.enabled
    assert disabled.effective_first_event_s == 120.0
    assert disabled.header_override_s is None
    for snapshot in (enabled, disabled):
        assert snapshot.baseline_idle_s == 41.0
        assert snapshot.baseline_safety_cap_s == 900.0
        assert snapshot.baseline_first_event_s == 120.0


def _probe_reconnect(patch: pytest.MonkeyPatch, _root: Path) -> None:
    patch.setenv("BRIDGE_FIRST_PROGRESS_HEADER_ENABLED", "false")
    patch.setenv(env.ZC_RECONNECT_FAST_FAIL_ENV, "true")
    patch.delenv(env.ZC_WILL_RETRY_MAX_COUNT_ENV, raising=False)
    patch.delenv(env.WILL_RETRY_MAX_COUNT_ENV, raising=False)
    policy = env.load_retry_policy_snapshot(zero_canon=True)
    baseline = env.load_retry_policy_snapshot(zero_canon=False)
    assert policy.enabled
    assert policy.max_will_retry_count == 2
    assert baseline.max_will_retry_count == 3
    assert not baseline.enabled

    patch.setenv(env.ZC_WILL_RETRY_MAX_COUNT_ENV, "9")
    assert policy.max_will_retry_count == 2
    assert env.load_retry_policy_snapshot(
        zero_canon=True
    ).max_will_retry_count == 9
    state = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.TURN_ACTIVE,
        epoch=11,
        thread_id="thread",
        turn_id="turn",
        zero_canon=True,
        retry_policy=policy,
    )
    event = fsm.ProtocolEvent(
        kind=fsm.EventKind.SERVER_FRAME,
        epoch=11,
        payload={
            "jsonrpc": "2.0",
            "method": "error",
            "params": {
                "threadId": "thread",
                "turnId": "turn",
                "willRetry": True,
                "error": {"message": "connection interrupted"},
            },
        },
    )
    terminal_count = 0
    for index in range(6):
        previous = state
        state, effects = fsm.transition(state, event)
        terminal_count += sum(
            effect.kind in (
                fsm.EffectKind.EMIT_ERROR,
                fsm.EffectKind.EMIT_TERMINAL,
            )
            for effect in effects
        )
        if index < 2:
            assert state.phase is fsm.ProtocolPhase.TURN_ACTIVE
        else:
            assert state.phase is fsm.ProtocolPhase.FAILED
        if previous.phase is fsm.ProtocolPhase.FAILED:
            assert state == previous
            assert effects == ()
    assert terminal_count == 1

    reconnect = retry.ReconnectState(
        seen=2, thread_id="thread", turn_id="turn", epoch=11
    )
    progress = retry.on_useful_progress(
        reconnect, thread_id="thread", turn_id="turn", epoch=11
    )
    assert progress.state.seen == 0
    assert not progress.state.terminal
    terminal = retry.ReconnectState(
        seen=3, terminal=True, thread_id="thread", turn_id="turn", epoch=11
    )
    for _ in range(3):
        decision = retry.on_will_retry(
            terminal, policy, thread_id="thread", turn_id="turn", epoch=11
        )
        assert decision.state == terminal
        assert not decision.should_fail
        assert decision.reason == "already_terminal"


_PROBES: dict[str, Probe] = {
    "qoder": _probe_qoder,
    "header": _probe_header,
    "reconnect": _probe_reconnect,
}


@pytest.mark.parametrize(
    "order",
    (
        ("qoder", "header", "reconnect"),
        ("header", "reconnect", "qoder"),
        ("reconnect", "qoder", "header"),
    ),
    ids=("T-ISO-I2", "T-ISO-I3", "T-ISO-I4"),
)
@pytest.mark.parametrize("reverse", (False, True), ids=("forward", "reverse"))
def test_features_are_order_isolated(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    order: tuple[str, ...],
    reverse: bool,
) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    baseline_environment = dict(os.environ)
    baseline_cwd = Path.cwd()
    baseline_resolver = first.resolve_deadlines
    execution_order = tuple(reversed(order)) if reverse else order

    # Repeating within the same process also catches residue from a prior pass.
    for repetition in range(2):
        for index, name in enumerate(execution_order):
            root = tmp_path / f"{repetition}-{index}-{name}"
            root.mkdir(mode=0o700)
            with monkeypatch.context() as scoped:
                _PROBES[name](scoped, root)
            assert dict(os.environ) == baseline_environment
            assert Path.cwd() == baseline_cwd
            assert first.resolve_deadlines is baseline_resolver
            assert not first.is_header_feature_enabled()
            restored = env.load_retry_policy_snapshot(zero_canon=True)
            assert not restored.enabled
            assert restored.max_will_retry_count == 3
            assert retry.ReconnectState() == retry.ReconnectState(
                seen=0, terminal=False, epoch=0
            )
