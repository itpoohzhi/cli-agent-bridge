from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from core.agy_resume_json import exceeds_object_depth, safe_dumps_json
from core.telemetry_log_wiring import configure_info_logger

_DIAMOND_CODE = """
from core.agy_resume_json import safe_dumps_json

d = {}
for _ in range(30):
    d = {"l": d, "r": d}
assert safe_dumps_json({"z": d}, max_depth=64) is None
"""


def test_configure_info_logger_routes_info_idempotently() -> None:
    emitted: list[str] = []
    name = "tests.telemetry_probe_logger"
    logger = configure_info_logger(name, emitted.append)
    logger = configure_info_logger(name, emitted.append)
    assert logger.propagate is False
    assert logger.level == logging.INFO
    logger.info("agy_resume_decision action=resume reason=resumed")
    assert emitted == ["agy_resume_decision action=resume reason=resumed"]


def test_acyclic_diamond_hits_expanded_node_budget_fast() -> None:
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-c", _DIAMOND_CODE],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr


def test_small_shared_acyclic_graph_passes_budget() -> None:
    leaf = {"k": "v"}
    payload = {"a": leaf, "b": [leaf, leaf]}
    assert exceeds_object_depth(payload, max_depth=8, max_expanded_nodes=16) is False
    assert safe_dumps_json(payload, max_depth=8, max_expanded_nodes=16) is not None
