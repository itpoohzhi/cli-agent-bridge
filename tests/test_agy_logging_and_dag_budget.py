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
from core.agy_resume_json_atoms import AtomBudgetState, charge_atom, primitive_json_len
from core.agy_resume_json_snapshot import snapshot_exact
from core.session_continuity import canonical_digest
from core.telemetry_log_wiring import configure_info_logger

# Измерено локально на M5 Max: линейный обход стартует за ~0.034–0.035s; запас >40x.
_DAG_SUBPROCESS_TIMEOUT_S = 5.0
_DIAMOND_CODE = "import json\nfrom unittest.mock import patch\nfrom core.agy_resume_json import safe_dumps_json\nd={}\nfor _ in range(30): d={'l':d,'r':d}\nwith patch.object(json,'dumps',wraps=json.dumps) as s:\n assert safe_dumps_json({'z':d}, max_depth=64) is None\n assert s.call_count == 0\n"
_SCALAR_DICT_BOMB_CODE = "import json\nfrom unittest.mock import patch\nfrom core.agy_resume_json import exceeds_object_depth, safe_dumps_json\nleaf={'s'*64:'x'*32768}\nfor _ in range(14): leaf={'l':leaf,'r':leaf}\nwith patch.object(json,'dumps',wraps=json.dumps) as s:\n assert exceeds_object_depth(leaf, max_depth=64) is True\n assert safe_dumps_json(leaf, max_depth=64) is None\n assert s.call_count == 0\n"
_SCALAR_LIST_BOMB_CODE = "import json\nfrom unittest.mock import patch\nfrom core.agy_resume_json import exceeds_object_depth, safe_canonical_digest, safe_dumps_json\np=['x'*64]*256\nfor _ in range(14): p=[p,p]\nwith patch.object(json,'dumps',wraps=json.dumps) as s:\n assert exceeds_object_depth(p, max_depth=64) is True\n assert safe_dumps_json(p, max_depth=64) is None\n assert safe_canonical_digest(p) is None\n assert s.call_count == 0\n"


def _run_py(code: str) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=_DAG_SUBPROCESS_TIMEOUT_S, check=False, env=env)


def test_configure_info_logger_routes_info_exc_and_stack_idempotently() -> None:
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
        logger.warning("stack-check", stack_info=True)
        assert emitted[0] == "agy_resume_decision action=resume reason=resumed"
        assert "Traceback (most recent call last):" in emitted[1]
        assert "test_configure_info_logger_routes_info_exc_and_stack_idempotently" in emitted[1]
        assert "RuntimeError: inner" in emitted[1] and "Stack (most recent call last):" in emitted[2]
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


def test_linear_json_20k_msgs_5k_pairs_singletons_and_empty_strings_pass() -> None:
    for seq in ([True] * 8194, [None] * 8194, [0] * 20000, [""] * 20000, ["a"] * 20000, [tuple() for _ in range(16386)]):
        assert exceeds_object_depth(seq, max_depth=8) is False
        assert isinstance(safe_dumps_json(seq, max_depth=8), str) and isinstance(safe_canonical_digest(seq), str)
    assert exceeds_object_depth([""] * 10, max_depth=8, max_expanded_chars=10) is True
    msgs20k_py = [{"role": "user", "content": f"msg {i}"} for i in range(20000)]
    msgs20k_json = json.loads(json.dumps(msgs20k_py))
    pairs5k_py = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": f"c{i}", "name": "read_file", "input": {"path": f"/p/{i}"}}]}
        if i % 2 == 0 else {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"c{i-1}", "content": f"res {i}"}]}
        for i in range(10000)
    ]
    for payload in (msgs20k_py, msgs20k_json, pairs5k_py, json.loads(json.dumps(pairs5k_py))):
        assert exceeds_object_depth(payload, max_depth=16) is False
        assert isinstance(safe_dumps_json(payload, max_depth=16), str) and isinstance(safe_canonical_digest(payload), str)
    for mapping in ({i: str(i) for i in range(16385)}, {i: f"v{i}" for i in range(1000, 18000)}):
        assert exceeds_object_depth(mapping, max_depth=8) is False and isinstance(safe_dumps_json(mapping, max_depth=8), str)
    large = [{"role": "prompt", "content": "x" * 100_000}]
    assert exceeds_object_depth(large, max_depth=8) is False and isinstance(safe_canonical_digest(large, scope="fp"), str)


def test_unified_shared_budget_catches_multi_atoms_and_1000_s511() -> None:
    arr: list[str] = []
    for i in range(1000):
        arr.extend([f"{i:04d}" + "x" * 507] * 64)
    a, b, leaf = "a" * 100, "b" * 100, {"k": "c" * 100}
    with unittest.mock.patch("core.agy_resume_json.json.dumps") as mock_jd, unittest.mock.patch("core.agy_resume_json.canonical_digest") as mock_cd:
        for bomb in (["x" * 511] * 70, [10**4000] * 12, arr):
            assert exceeds_object_depth(bomb, max_depth=8) is True
            assert safe_dumps_json(bomb, max_depth=8) is None and safe_canonical_digest(bomb) is None
        assert safe_dumps_json([a, a, b, b], max_depth=8, max_shared_chars=150) is None
        assert safe_dumps_json([leaf, leaf, b, b], max_depth=8, max_shared_chars=150) is None
        mock_jd.assert_not_called()
        mock_cd.assert_not_called()


def test_nested_subclasses_hooks_and_depth_before_default_str() -> None:
    class SneakyList(list[object]):
        calls = 0

        def __str__(self) -> str:
            SneakyList.calls += 1
            return "bad"

    class SneakyStr(str):
        calls = 0

        def __str__(self) -> str:
            SneakyStr.calls += 1
            return "bad"

    class HookMeta(type):
        calls = 0

        def __hash__(cls) -> int:
            HookMeta.calls += 1
            raise RuntimeError("meta hash")

        def __eq__(cls, other: object) -> bool:
            HookMeta.calls += 1
            raise RuntimeError("meta eq")

    class HookObj(metaclass=HookMeta):
        @property
        def __class__(self) -> type:
            HookMeta.calls += 1
            raise RuntimeError("class hook")

    class Counter:
        calls = 0

        def __str__(self) -> str:
            Counter.calls += 1
            return "ok"

    d: dict[str, object] = {}
    for _ in range(30):
        d = {"l": d, "r": d}
    # height=2 subtree: at max_depth=3, visiting via short path (depth=1) succeeds (1+2<=3),
    # then deeper path (depth=2) fits depth+1<=3 but MUST fail on depth+heights[nid]=4>3.
    shared = {"x": {"y": 1}}
    t: object = ("x" * 32768,)
    for _ in range(15):
        t = (t, t)
    with unittest.mock.patch("core.agy_resume_json.canonical_digest") as mock_cd, unittest.mock.patch("core.agy_resume_json.json.dumps") as mock_jd:
        for bad in (SneakyList(d), [SneakyList(d)], {"a": SneakyList(d)}, SneakyStr("z"), [SneakyStr("x" * 100)], {"a": SneakyStr("z")}):
            assert safe_dumps_json(bad, max_depth=64, default_str=True) is None
            assert exceeds_object_depth(bad, max_depth=64) is True and safe_canonical_digest(bad) is None
        for bad_hook in (HookObj(), [HookObj()]):
            assert exceeds_object_depth(bad_hook, max_depth=64) is True and safe_canonical_digest(bad_hook) is None
        assert safe_dumps_json({"a": Counter(), HookObj(): 1}, default_str=True) is None
        assert safe_dumps_json({t: 1}, max_depth=64, default_str=True) is None
        assert safe_dumps_json([(), Counter()], max_depth=1, default_str=True) is None
        assert safe_dumps_json({"b": {"c": shared}, "a": shared, "d": Counter()}, max_depth=3, default_str=True) is None
        mock_cd.assert_not_called()
        mock_jd.assert_not_called()
    assert HookMeta.calls == 0 and Counter.calls == 0 and SneakyList.calls == 0 and SneakyStr.calls == 0
    assert safe_dumps_json([()], max_depth=2) == "[[]]"


def test_default_str_exact_check_single_call_blob_stateful_and_narrow_errors() -> None:
    class SubStr(str):
        pass

    class _RetSub:
        def __str__(self) -> str:
            return SubStr("ok")

    class _Stateful:
        calls = 0

        def __str__(self) -> str:
            self.calls += 1
            return "x" if self.calls == 1 else "x" * 100_000

    class _Blob:
        def __str__(self) -> str:
            return "b" * 20_000

    class _Mutator:
        calls = 0

        def __init__(self, lst: list[object], dct: dict[str, object]) -> None:
            self._lst, self._dct = lst, dct

        def __str__(self) -> str:
            self.calls += 1
            self._lst.append({"late": 1})
            self._dct["late"] = {"nested": 2}
            return "mutated"

    with pytest.raises(TypeError, match="non-exact str"):
        snapshot_exact({"a": _RetSub()}, max_depth=8, default_str=True)
    st, blob = _Stateful(), _Blob()
    assert safe_dumps_json({"a": st}, default_str=True, max_expanded_chars=10) == '{"a":"x"}' and st.calls == 1
    with unittest.mock.patch("core.agy_resume_json.json.dumps") as mock_jd:
        assert safe_dumps_json({"a": blob, "b": blob, "c": blob, "d": blob, "e": blob}, default_str=True) is None
        assert safe_dumps_json({"a": blob, "b": blob, "c": blob}, default_str=True, max_shared_chars=32768) is None
        mock_jd.assert_not_called()
    lst: list[object] = []
    dct: dict[str, object] = {}
    mut = _Mutator(lst, dct)
    lst.append(mut)
    dct["m"] = mut
    assert safe_dumps_json({"l": lst, "d": dct}, default_str=True) == '{"d":{"m":"mutated"},"l":["mutated"]}' and mut.calls == 1
    for exc in (ValueError("v"), TypeError("t"), RecursionError("r"), RuntimeError("rt"), KeyError("k")):
        class _Bad:
            def __str__(self, e: Exception = exc) -> str:
                raise e

        assert safe_dumps_json({"a": _Bad()}, default_str=True) is None
    class _NoCall:
        calls = 0

        def __str__(self) -> str:
            _NoCall.calls += 1
            return "nope"

    with unittest.mock.patch("core.agy_resume_json.json.dumps") as mock_jd:
        assert safe_dumps_json({"a": _NoCall()}, default_str=True, max_expanded_chars=0) is None
        assert safe_dumps_json({"a": _NoCall()}, default_str=True, max_expanded_chars=-1) is None
        assert safe_dumps_json({"a": _NoCall()}, default_str=True, max_shared_chars=-1) is None
        mock_jd.assert_not_called()
    assert _NoCall.calls == 0
    with unittest.mock.patch("core.agy_resume_json.exceeds_object_depth", side_effect=KeyError("bug")):
        with pytest.raises(KeyError, match="bug"):
            safe_dumps_json({"a": 1})
    with unittest.mock.patch("core.agy_resume_json.exceeds_object_depth", side_effect=RuntimeError("race")):
        assert safe_canonical_digest([{"a": 1}]) is None
    with unittest.mock.patch("core.agy_resume_json.canonical_digest", side_effect=KeyError("cd_bug")):
        with pytest.raises(KeyError, match="cd_bug"):
            safe_canonical_digest([{"a": 1}])


def test_order_independence_key_quotes_empty_tuples_and_bounds() -> None:
    f, g = 1.5, 2.5
    assert safe_dumps_json({f: f, g: f}, max_shared_chars=48) == safe_dumps_json({g: f, f: f}, max_shared_chars=48)
    assert safe_dumps_json({f: f, g: f}, max_shared_chars=47) is None
    assert safe_dumps_json({g: f, f: f}, max_shared_chars=47) is None
    fwd = [{"role": "system", "content": "x" * 100_000}] + [{"role": "assistant", "content": ""} for _ in range(3000)]
    rev = list(reversed(fwd))
    assert exceeds_object_depth(fwd, max_depth=16) is False and exceeds_object_depth(rev, max_depth=16) is False
    st_et = AtomBudgetState(max_expanded_chars=None, max_shared_chars=None)
    assert exceeds_object_depth([(), ()], max_depth=2) is False
    assert charge_atom(1.5, st_et, is_key=True) == 26 and charge_atom(1.5, st_et, is_key=False) == 24
    st = AtomBudgetState(max_expanded_chars=None, max_shared_chars=None)
    flt = -1.7976931348623157e308
    assert charge_atom(flt, st, is_key=True) == 26 and charge_atom(flt, st, is_key=False) == 24
    assert st.unique_chars == 26 and st.shared_chars == 24
    with unittest.mock.patch("core.agy_resume_json_atoms.primitive_json_len", wraps=primitive_json_len) as spy:
        s = "cached-string-value"
        assert exceeds_object_depth([s, s, s], max_depth=8) is False
        assert spy.call_count == 1
    sample = [{"role": "user", "meta": (1, 2, {"k": "v"})}]
    assert safe_canonical_digest(sample, scope="sc") == canonical_digest(sample, scope="sc")  # type: ignore[arg-type]
    for empty in ({}, [], ()):
        for bad in (-1, 0, 1):
            assert exceeds_object_depth(empty, max_depth=8, max_expanded_chars=bad) is True
        assert exceeds_object_depth(empty, max_depth=8, max_expanded_chars=2) is False
    for val in (0, -1, 10**100, -(10**100), 1.0 / 3.0, flt, True, False, None, 'a"b\\c\n\x00', "привет"):
        assert primitive_json_len(val) >= len(json.dumps(val, ensure_ascii=False))
