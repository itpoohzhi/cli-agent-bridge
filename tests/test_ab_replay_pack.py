"""Tests for scripts/ab_replay_pack.py deterministic offline simulation (W0)."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.ab_replay_pack import build_deterministic_prefix, simulate_offline_pack


def test_offline_pack_deterministic_and_single_cwd(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("core.zc_static_cwd_and_source.load_dynamic_config_dict", lambda _env=None: {})
    jsonl = tmp_path / "usage.jsonl"
    jsonl.write_text(
        "\n".join(json.dumps({"request_id": f"r-{i}", "model": "muse-ember-1.0"}) for i in range(10)) + "\n",
        encoding="utf-8",
    )
    p1 = build_deterministic_prefix()
    p2 = build_deterministic_prefix()
    assert p1 == p2 and len(p1) > 10000

    res_on = simulate_offline_pack(jsonl, limit=10, static_cwd_enabled=True)
    res_off = simulate_offline_pack(jsonl, limit=10, static_cwd_enabled=False)
    assert res_on["records_sampled"] == 10
    assert res_on["distinct_cwd_count"] == 1
    assert res_off["distinct_cwd_count"] == 10
    assert res_on["prefix_sha256"] == res_off["prefix_sha256"]
    assert res_on["breaker_trips_at_96pct"] is True
