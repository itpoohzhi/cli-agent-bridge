from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from adapters.agy_resume_guard import ResumeLineGuard
from adapters.agy_turn_resume import AgyTurnResume, ResumeAttempt, ResumeRequest
from core.agy_conversation_store import AgyConversationStore
from core.agy_resume_json import exceeds_object_depth, safe_dumps_json
from core.agy_resume_plan import build_echo
from core.backend_adapter import TurnContext, TurnResult, Usage

_SUBPROCESS_CODE = """
from core.agy_resume_plan import build_echo

c = {}
c["self"] = c
d = {}
for _ in range(40):
    d = {"l": d, "r": d}
args = {"a": c, "z": d}
call = {"id": "c1", "name": "echo", "arguments": args}
assert build_echo("ok", tool_calls=[call]) == ()
"""


class _FakeProc:
    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0


def _cyclic_args() -> dict[str, object]:
    c: dict[str, object] = {}
    c["self"] = c
    d: dict[str, object] = {}
    for _ in range(40):
        d = {"l": d, "r": d}
    return {"a": c, "z": d}


def _call_obj(args: object) -> Any:
    return cast(
        "Any",
        SimpleNamespace(id="c1", function=SimpleNamespace(name="echo", arguments=args)),
    )


def _ctx(prompt: str) -> TurnContext:
    return TurnContext(
        model="m",
        effort="high",
        prompt=prompt,
        images=(),
        emulate_tools=True,
        resident_identity=cast("Any", SimpleNamespace(scoped_session_id="s1", ephemeral=False)),
        owner_hash="owner",
        conversation_id="",
        conversation_ephemeral=False,
        cwd="/w",
    )


def test_diamond_with_cycle_terminates_quickly_and_rejects() -> None:
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    start = time.monotonic()
    completed = subprocess.run(
        [sys.executable, "-c", _SUBPROCESS_CODE],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        env=env,
    )
    elapsed = time.monotonic() - start
    assert completed.returncode == 0, completed.stderr
    assert elapsed < 5.0


def test_diamond_with_cycle_settle_keeps_success_result_without_commit() -> None:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    call = _call_obj(_cyclic_args())
    expected = TurnResult(
        state="done",
        rc=0,
        text="ok",
        tool_calls=(call,),
        usage=Usage(input_tokens=50),
    )

    def execute(attempt: ResumeAttempt) -> TurnResult:
        guard = ResumeLineGuard(enabled=True)
        list(guard.wrap(iter(['{"type":"result","event":"result","result":{"conversation_id":"cid-1","response":"ok"}}'])))
        attempt.guard = guard
        return attempt.settle(cast("Any", _FakeProc()), expected)

    res = resume.run(ResumeRequest(_ctx("hello"), "hello", "/w", False), execute)
    assert res is expected
    assert res.state == "done"
    assert res.rc == 0
    assert store.size() == 0


def test_shared_acyclic_subgraph_is_allowed_and_not_flagged_as_cycle() -> None:
    shared = {"k": "v"}
    payload = {"a": shared, "b": [shared, shared]}
    assert exceeds_object_depth(payload, max_depth=4) is False
    assert safe_dumps_json(payload, max_depth=4) is not None
    assert build_echo("ok", tool_calls=[_call_obj(payload)]) != ()


def test_shared_subgraph_depth_exceeded_via_longer_path() -> None:
    leaf = {"k": 1}
    short = leaf
    long = {"x": {"y": {"z": leaf}}}
    for payload in ({"a": short, "b": long}, {"b": long, "a": short}):
        assert exceeds_object_depth(payload, max_depth=4) is True
        assert safe_dumps_json(payload, max_depth=4) is None
        assert exceeds_object_depth(payload, max_depth=5) is False
