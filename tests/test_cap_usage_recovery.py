"""W1-3: восстановление cid/usage и строгий usage-chunk."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Final, cast

import pytest

ROOT: Final = Path(__file__).resolve().parents[1]
AGY_BRIDGE: Final = ROOT / "bridges" / "agy-bridge"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(AGY_BRIDGE) not in sys.path:
    sys.path.append(str(AGY_BRIDGE))


def _load_agy_server() -> ModuleType:
    os.environ.setdefault("AGY_BRIDGE_KEY", "test-key-cap-usage-recovery")
    os.environ.pop("AGY_BRIDGE_FLEET", None)
    spec = importlib.util.spec_from_file_location("agy_bridge_server_cap_test", AGY_BRIDGE / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


bridge_server: Any = _load_agy_server()

from agy_runtime.cap_usage_recovery import (  # noqa: E402
    preserve_source_cid,
    recover_step_usage_snapshot,
)
from agy_runtime.loss_receipt_context import usage_chunk_due  # noqa: E402
from core.turn_usage_fsm import StepUsageSnapshot  # noqa: E402

CID: Final = "a" * 32
TAIL_CID: Final = "b" * 32
CTX_CID: Final = "c" * 32


def _run(run_cid: str = "", tail_cid: str = "") -> SimpleNamespace:
    """Создать минимальный run с cid и tail."""
    return SimpleNamespace(run_cid=run_cid, _tail=SimpleNamespace(cid=tail_cid))


def _empty_snapshot() -> StepUsageSnapshot:
    """Вернуть пустой snapshot сервера без изменения singleton."""
    return getattr(bridge_server, "_EMPTY_USAGE_SNAPSHOT")


def _write_transcript(path: Path, records: list[dict[str, object]]) -> None:
    """Записать JSONL-транскрипт для восстановления usage."""
    with path.open("w", encoding="utf-8") as stream:
        for record in records:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def _planner(step: int, inp: int, out: int, **cache: object) -> dict[str, object]:
    """Создать PLANNER_RESPONSE с параметризованным cache-полем."""
    return {
        "type": "PLANNER_RESPONSE",
        "step_index": step,
        "input_tokens": inp,
        "output_tokens": out,
        **cache,
    }


def _session_commit_decider() -> Callable[..., object]:
    """Найти decide_session_commit среди модулей, загруженных server."""
    for module in tuple(sys.modules.values()):
        decide: Any = getattr(module, "decide_session_commit", None)
        if callable(decide):
            return decide
    raise AssertionError("decide_session_commit не найден")


@pytest.mark.parametrize(
    ("run_cid", "tail_cid", "ctx_cid", "expected"),
    [
        (CID, "", "", CID),
        ("", TAIL_CID, "", TAIL_CID),
        ("", "", CTX_CID, CTX_CID),
        ("bad'; DROP", "", CTX_CID, CTX_CID),
        ("bad'; DROP", "../../etc/passwd", "x" * 65, ""),
        (123, None, CTX_CID, CTX_CID),
    ],
)
def test_preserve_source_cid_recovers_safe_sources(
    run_cid: object, tail_cid: object, ctx_cid: str, expected: str
) -> None:
    """Восстановить безопасный cid и отбросить injection-кандидаты."""
    out: dict[str, object] = {"conversation_id": ""}
    cid = preserve_source_cid(
        out, _run(run_cid, tail_cid), {"conversation_id": ctx_cid}
    )
    assert cid == expected
    assert out["conversation_id"] == expected


def test_preserved_cid_keeps_hot_session_invalidation() -> None:
    """Сохранённый cid сохраняет инвалидирование hot-session."""
    out: dict[str, object] = {"conversation_id": ""}
    cid = preserve_source_cid(out, _run(CID))
    assert (
        _session_commit_decider()(
            state="done",
            rc=0,
            tool_turn_stop=True,
            conversation_id=cid,
            cid_valid=True,
        )
        == "invalidate"
    )


def test_recover_step_usage_snapshot_uses_latest_planner(tmp_path: Path) -> None:
    """Выбрать максимальный step_index и обе cache-семантики."""
    path = tmp_path / "transcript_full.jsonl"
    _write_transcript(
        path,
        [
            _planner(2, 10, 4, cache_read_tokens=3),
            {"type": "OTHER", "step_index": 99},
            _planner(7, 20, 6, cached_tokens=5),
            _planner(3, 1, 1, cache_read_tokens=1),
        ],
    )
    snap = _empty_snapshot()
    recovered = recover_step_usage_snapshot(
        CID, snap, select_transcript_fn=lambda _: path
    )
    assert recovered is not snap
    assert recovered.last_step_usage == (7, 20, 5, 6)


@pytest.mark.parametrize("mode", ["symlink", "broken", "missing_cid"])
def test_recovery_fail_closed(tmp_path: Path, mode: str) -> None:
    """Symlink, битый JSON и отсутствующий cid возвращают исходный snap."""
    path = tmp_path / "transcript_full.jsonl"
    if mode == "symlink":
        _write_transcript(path, [_planner(1, 1, 1, cache_read_tokens=1)])
        link = tmp_path / "link.jsonl"
        link.symlink_to(path)
        path = link
    elif mode == "broken":
        _ = path.write_text("{broken\n", encoding="utf-8")
    snap = _empty_snapshot()
    cid = "missing" if mode == "missing_cid" else CID
    recovered = recover_step_usage_snapshot(
        cid, snap, select_transcript_fn=lambda value: None if value == "missing" else path
    )
    assert recovered is snap


def test_handler_attach_recovers_usage_and_cid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Handler восстанавливает cid и prompt=input+cache из транскрипта."""
    monkeypatch.setenv("AGY_STEP_SCOPED_USAGE_ENABLED", "1")
    path = tmp_path / "transcript_full.jsonl"
    _write_transcript(path, [_planner(4, 100, 10, cache_read_tokens=25)])

    def select(cid: str, **_kwargs: object) -> Path | None:
        """Подменить выбор транскрипта детерминированным путём."""
        return path if cid == CID else None

    monkeypatch.setattr(bridge_server, "_select_transcript_path", select)
    run = SimpleNamespace(
        run_cid=CID,
        _tail=SimpleNamespace(cid=CID, _brain_dir=tmp_path),
        usage_snapshot=lambda: _empty_snapshot(),
    )
    out: dict[str, object] = {"conversation_id": ""}
    bridge_server.Handler._attach_resolved_usage(run, out, "test-model")
    assert out["conversation_id"] == CID
    resolved = out["usage_resolved"]
    assert isinstance(resolved, dict)
    wire = resolved.get("wire")
    assert isinstance(wire, dict)
    assert wire["prompt_tokens"] == 125


def test_handler_restores_cid_when_step_usage_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Выключенный step-scoped usage не мешает восстановлению cid."""
    monkeypatch.setenv("AGY_STEP_SCOPED_USAGE_ENABLED", "0")
    out: dict[str, object] = {"conversation_id": ""}
    bridge_server.Handler._attach_resolved_usage(_run(CID), out, "test-model")
    assert out["conversation_id"] == CID
    assert "usage_resolved" not in out


@pytest.mark.parametrize(
    ("usage", "emit"),
    [
        ({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, True),
        ({"prompt_tokens": True, "completion_tokens": False}, True),
        ({"prompt_tokens": "1", "completion_tokens": 0}, True),
        ({"prompt_tokens": 1, "completion_tokens": 0}, False),
    ],
)
def test_usage_chunk_due_rejects_zero_or_invalid(
    usage: dict[str, object], emit: bool
) -> None:
    """Нулевые, bool и строковые значения не создают usage chunk."""
    assert not usage_chunk_due(usage, {"emit_wire_usage": emit})


@pytest.mark.parametrize(
    ("usage", "emit"),
    [
        ({"prompt_tokens": 1, "completion_tokens": 0}, True),
        ({"prompt_tokens": 0, "completion_tokens": 2}, True),
        ({"prompt_tokens": 0, "x_bridge_loss": {"truncated": True}}, False),
    ],
)
def test_usage_chunk_due_accepts_positive_or_loss(
    usage: dict[str, object], emit: bool
) -> None:
    """Положительные токены или truncated loss требуют usage chunk."""
    assert usage_chunk_due(usage, {"emit_wire_usage": emit})


def test_sse_runner_finish_prefers_tool_calls_on_cap_cutoff() -> None:
    """SSE-раннер при _cap_cutoff предпочитает finish tool_calls, а не length."""
    from agy_runtime.sse_body_runner import _SseBodyRunner  # noqa: E402

    emitted: list[str] = []
    tool_turn = SimpleNamespace(
        finish=lambda: None, ok=True, error="", _cap_cutoff=True,
        calls=[{"id": "call_0"}], error_body=lambda: {})
    session = SimpleNamespace(
        handler=SimpleNamespace(
            _error_body=lambda *_a: None, _usage_payload=lambda u, r=None: {}, _emit=lambda _d: True),
        ctx={"stream_committed": True, "model": "m"}, disconnected=False, resilience=True, emitted=emitted,
        emit=lambda chunk: emitted.append(chunk) or True, commit=lambda: True,
        chunk=lambda d, f=None, **kw: json.dumps({"finish": f, **kw}),
        flush_compaction_guard=lambda: True, tool_turn=tool_turn)
    runner: Any = object.__new__(_SseBodyRunner)
    runner.s = session
    runner.finish({"state": "done", "rc": 0, "conversation_id": CID, "usage": {}})
    frames = [json.loads(x) for x in emitted if isinstance(x, str) and x.startswith("{")]
    assert any(isinstance(f, dict) and f.get("finish") == "tool_calls"
               and f.get("conversation_id") == CID for f in frames)
    assert not any(isinstance(f, dict) and f.get("finish") == "length" for f in frames)


def test_json_serve_strips_compaction_markers() -> None:
    """_serve_json удаляет compaction-маркеры из content через strip_compaction_artifacts."""
    sent: list[tuple[int, dict[str, object]]] = []
    handler = bridge_server.Handler.__new__(bridge_server.Handler)
    handler.connection, handler.client_address, handler._request_id = None, ("127.0.0.1", 1234), "req-1"
    handler._usage_payload = lambda u, r=None: {}
    handler._run_once = lambda *a, **kw: {
        "state": "done", "rc": 0, "text": "[Compaction checkpoint Antigravity: # Resuming...\n]\nЧистый ответ",
        "reasoning": "", "conversation_id": CID, "usage": {}, "result": {}}
    handler._send = lambda code, payload, *_h: sent.append((code, payload))
    handler._error_body = lambda *_a: None
    ctx = {"model": "m", "messages": [], "stream": False, "req_id": "req-1",
           "client_retry_budget": 0, "stream_resilience_enabled": False, "tools": [],
           "emulate_tools": False, "stream_committed": False}
    cast(Any, handler)._serve_json(ctx)
    assert sent and isinstance(sent[0][1], dict)
    content = cast(Any, sent[0][1])["choices"][0]["message"]["content"]
    assert "[Compaction checkpoint" not in content and content.strip() == "Чистый ответ"

