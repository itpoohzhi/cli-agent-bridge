from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import unittest.mock
from pathlib import Path

import pytest

from core.agy_resume_json import exceeds_object_depth, safe_canonical_digest, safe_dumps_json
from core.agy_resume_json_depth import _primitive_len
from core.telemetry_log_wiring import configure_info_logger

# Измерено локально на M5 Max: линейный обход стартует за ~0.034–0.035s; запас >40x.
_DAG_SUBPROCESS_TIMEOUT_S = 5.0
_DIAMOND_CODE = "import json\nfrom unittest.mock import patch\nfrom core.agy_resume_json import safe_dumps_json\nd={}\nfor _ in range(30): d={'l':d,'r':d}\nwith patch.object(json,'dumps',wraps=json.dumps) as s:\n assert safe_dumps_json({'z':d}, max_depth=64) is None\n assert s.call_count == 0\n"
_SCALAR_DICT_BOMB_CODE = "from core.agy_resume_json import exceeds_object_depth, safe_dumps_json\nleaf={'s'*64:'x'*32768}\nfor _ in range(14): leaf={'l':leaf,'r':leaf}\nassert exceeds_object_depth(leaf, max_depth=64) is True\nassert safe_dumps_json(leaf, max_depth=64) is None\n"
_SCALAR_LIST_BOMB_CODE = "from core.agy_resume_json import exceeds_object_depth, safe_canonical_digest, safe_dumps_json\np=['x'*64]*256\nfor _ in range(14): p=[p,p]\nassert exceeds_object_depth(p, max_depth=64) is True\nassert safe_dumps_json(p, max_depth=64) is None\nassert safe_canonical_digest(p) is None\n"


def _run_py(code: str) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=_DAG_SUBPROCESS_TIMEOUT_S, check=False, env=env)


def test_configure_info_logger_routes_info_and_exc_idempotently() -> None:
    emitted: list[str] = []
    name = "tests.telemetry_probe_logger"
    raw_logger = logging.getLogger(name)
    prev_level, prev_prop, prev_handlers = raw_logger.level, raw_logger.propagate, list(raw_logger.handlers)
    try:
        logger = configure_info_logger(name, emitted.append)
        logger = configure_info_logger(name, emitted.append)
        assert logger.propagate is False and logger.level == logging.INFO
        logger.info("agy_resume_decision action=resume reason=resumed")
        try:
            raise RuntimeError("inner")
        except RuntimeError:
            logger.exception("boom")
        assert emitted[0] == "agy_resume_decision action=resume reason=resumed"
        assert "boom" in emitted[1] and "RuntimeError: inner" in emitted[1]
    finally:
        for h in list(raw_logger.handlers):
            raw_logger.removeHandler(h)
        for h in prev_handlers:
            raw_logger.addHandler(h)
        raw_logger.setLevel(prev_level)
        raw_logger.propagate = prev_prop


@pytest.mark.parametrize("script", [_DIAMOND_CODE, _SCALAR_DICT_BOMB_CODE, _SCALAR_LIST_BOMB_CODE])
def test_acyclic_dag_bombs_fail_fast_without_full_dumps(script: str) -> None:
    proc = _run_py(script)
    assert proc.returncode == 0, proc.stderr


def test_linear_trees_and_singletons_never_trip_shared_dag_guard() -> None:
    for seq in ([True] * 8194, [None] * 8194, [0] * 20000):
        assert exceeds_object_depth(seq, max_depth=8) is False
        assert isinstance(safe_canonical_digest(seq), str)
    tool_msgs = [{"role": "assistant", "content": [{"type": "tool_use", "id": f"c{i}", "name": "read_file", "input": {"path": f"/p/{i}"}}]} for i in range(500)]
    chat_msgs = [{"role": "user", "content": f"msg {i}"} for i in range(2000)]
    assert exceeds_object_depth(tool_msgs, max_depth=16) is False and isinstance(safe_canonical_digest(tool_msgs), str)
    assert exceeds_object_depth(chat_msgs, max_depth=16) is False and isinstance(safe_canonical_digest(chat_msgs), str)
    for mapping in ({i: str(i) for i in range(16385)}, {i: f"v{i}" for i in range(1000, 18000)}):
        assert exceeds_object_depth(mapping, max_depth=8) is False
        assert isinstance(safe_dumps_json(mapping, max_depth=8), str)
    large = [{"role": "prompt", "content": "x" * 100_000}]
    assert exceeds_object_depth(large, max_depth=8) is False and isinstance(safe_canonical_digest(large, scope="fp"), str)


def test_subclasses_tuple_keys_and_bad_keys_rejected_safely() -> None:
    class SneakyList(list[object]):
        def __init__(self, inner: object) -> None:
            super().__init__([inner])

    class BadKey:
        calls = 0

        def __str__(self) -> str:
            BadKey.calls += 1
            raise RuntimeError("must not be called")

    d: dict[str, object] = {}
    for _ in range(30):
        d = {"l": d, "r": d}
    with unittest.mock.patch("core.agy_resume_json.json.dumps") as mock_dumps:
        assert safe_dumps_json(SneakyList(d), max_depth=64) is None
        assert safe_dumps_json({BadKey(): 1}, default_str=True) is None
        mock_dumps.assert_not_called()
    assert BadKey.calls == 0
    t: object = ("x" * 32768,)
    for _ in range(15):
        t = (t, t)
    assert exceeds_object_depth({t: 1}, max_depth=8) is True
    assert safe_dumps_json({t: 1}, max_depth=64, default_str=True) is None


def test_default_str_single_call_shared_blob_and_errors() -> None:
    class _Stateful:
        calls = 0

        def __str__(self) -> str:
            self.calls += 1
            return "x" if self.calls == 1 else "x" * 100_000

    obj = _Stateful()
    assert safe_dumps_json({"a": obj}, default_str=True, max_expanded_chars=10) == '{"a":"x"}'
    assert obj.calls == 1

    class _Blob:
        def __str__(self) -> str:
            return "b" * 20_000

    blob = _Blob()
    with unittest.mock.patch("core.agy_resume_json.json.dumps") as mock_dumps:
        assert safe_dumps_json({"a": blob, "b": blob, "c": blob}, default_str=True) is None
        mock_dumps.assert_not_called()
    for exc in (ValueError("v"), TypeError("t"), RecursionError("r")):
        class _Bad:
            def __str__(self, e: Exception = exc) -> str:
                raise e

        assert safe_dumps_json({"a": _Bad()}, default_str=True) is None


def test_explicit_max_expanded_chars_and_primitive_bounds() -> None:
    for empty in ({}, [], ()):
        for bad in (-1, 0, 1):
            assert exceeds_object_depth(empty, max_depth=8, max_expanded_chars=bad) is True
        assert exceeds_object_depth(empty, max_depth=8, max_expanded_chars=2) is False
        assert safe_dumps_json(empty, max_depth=8, max_expanded_chars=0) is None
    for val in (0, -1, 10**100, -(10**100), 1.0 / 3.0, -1.7976931348623157e308, True, False, None, 'a"b\\c\n\x00', "привет"):
        assert _primitive_len(val) >= len(json.dumps(val, ensure_ascii=False))
