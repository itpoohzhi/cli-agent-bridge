from __future__ import annotations

import logging
import os
import subprocess
import sys
import unittest.mock
from pathlib import Path

import pytest

from core.agy_resume_json import exceeds_object_depth, safe_canonical_digest, safe_dumps_json
from core.telemetry_log_wiring import configure_info_logger

# Измерено локально на M5 Max: линейный обход стартует за ~0.04–0.12s; запас >40x.
_DAG_SUBPROCESS_TIMEOUT_S = 5.0

_DIAMOND_CODE = """
import json
from unittest.mock import patch
from core.agy_resume_json import safe_dumps_json

d = {}
for _ in range(30):
    d = {"l": d, "r": d}
with patch.object(json, "dumps", wraps=json.dumps) as spy:
    assert safe_dumps_json({"z": d}, max_depth=64) is None
    assert spy.call_count == 0
"""

_SCALAR_DICT_BOMB_CODE = """
from core.agy_resume_json import exceeds_object_depth, safe_dumps_json

leaf = {"s" * 64: "x" * 32768}
for _ in range(14):
    leaf = {"l": leaf, "r": leaf}
assert exceeds_object_depth(leaf, max_depth=64) is True
assert safe_dumps_json(leaf, max_depth=64) is None
"""

_SCALAR_LIST_BOMB_CODE = """
from core.agy_resume_json import exceeds_object_depth, safe_canonical_digest, safe_dumps_json

payload = ["x" * 64] * 256
for _ in range(14):
    payload = [payload, payload]
assert exceeds_object_depth(payload, max_depth=64) is True
assert safe_dumps_json(payload, max_depth=64) is None
assert safe_canonical_digest(payload) is None
"""


def _run_py(code: str) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=_DAG_SUBPROCESS_TIMEOUT_S,
        check=False,
        env=env,
    )


def test_configure_info_logger_routes_info_idempotently() -> None:
    emitted: list[str] = []
    name = "tests.telemetry_probe_logger"
    raw_logger = logging.getLogger(name)
    prev_level, prev_prop, prev_handlers = raw_logger.level, raw_logger.propagate, list(raw_logger.handlers)
    try:
        logger = configure_info_logger(name, emitted.append)
        logger = configure_info_logger(name, emitted.append)
        assert logger.propagate is False
        assert logger.level == logging.INFO
        logger.info("agy_resume_decision action=resume reason=resumed")
        assert emitted == ["agy_resume_decision action=resume reason=resumed"]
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


def test_large_unique_prompt_passes_canonical_digest() -> None:
    large = [{"role": "prompt", "content": "x" * 100_000}]
    assert exceeds_object_depth(large, max_depth=8) is False
    digest = safe_canonical_digest(large, scope="fp")
    assert isinstance(digest, str) and len(digest) >= 16


def test_default_str_shared_object_counted_against_budget() -> None:
    class _Blob:
        def __str__(self) -> str:
            return "b" * 20_000

    blob = _Blob()
    payload = {"a": blob, "b": blob, "c": blob}
    assert exceeds_object_depth(payload, default_str=True) is True
    with unittest.mock.patch("core.agy_resume_json.json.dumps") as mock_dumps:
        assert safe_dumps_json(payload, default_str=True) is None
        mock_dumps.assert_not_called()


def test_explicit_max_expanded_chars_boundary_cases() -> None:
    for empty in ({}, [], ()):
        assert exceeds_object_depth(empty, max_depth=8, max_expanded_chars=-1) is True
        assert exceeds_object_depth(empty, max_depth=8, max_expanded_chars=0) is True
        assert exceeds_object_depth(empty, max_depth=8, max_expanded_chars=1) is True
        assert exceeds_object_depth(empty, max_depth=8, max_expanded_chars=2) is False
        assert safe_dumps_json(empty, max_depth=8, max_expanded_chars=0) is None
    leaf = {"k": "v"}
    payload = {"a": leaf, "b": [leaf, leaf]}
    assert exceeds_object_depth(payload, max_depth=8, max_expanded_chars=64) is False
    assert safe_dumps_json(payload, max_depth=8, max_expanded_chars=64) is not None
