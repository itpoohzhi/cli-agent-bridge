import json
import logging
from pathlib import Path
from types import SimpleNamespace

from adapters.passthrough_adapter import PassthroughLimits
from core.hash_dual_run import (
    begin_hash_mismatch_scope,
    compute_dual_digest,
    current_request_hash_mismatches,
    get_hash_mismatch_tracker,
)
from core.muse_zen_bridge_telemetry import emit_zen_exit_and_log, finalize_muse_turn
from core.passthrough_override_warning import (
    PassthroughOverrideWarningOwner,
    get_default_override_warning_owner,
)
from core.telemetry_bridge_emit import BridgeTelemetryEmitter
from core.telemetry_hooks import TelemetryHooksMixin


def _spool_records(path: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for file in path.glob("*.ndjson")
        for line in file.read_text().splitlines()
    ]


def test_hash_mismatch_tracker_records_without_callback(monkeypatch):
    tracker = get_hash_mismatch_tracker()
    tracker.reset()
    begin_hash_mismatch_scope()
    monkeypatch.setenv("BRIDGE_CANON_HASH_DUAL_RUN", "1")
    result = compute_dual_digest(
        "chat_key", {"a": 1}, lambda: "leg-1", legacy_equiv_fn=lambda _v: "leg-diff"
    )
    snapshot = tracker.snapshot()
    assert result.mismatch is True
    assert current_request_hash_mismatches() == 1
    assert snapshot["total"] == 1
    assert snapshot["by_domain"]["chat_key"] == 1


def test_telemetry_hooks_and_bridge_emitter_populate_hash_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_CANON_HASH_DUAL_RUN", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SPOOL_DIR", str(tmp_path))
    captured = []

    class _H(TelemetryHooksMixin):
        headers = {}
        command = "POST"
        path = "/v1/chat/completions"
        client_address = ("127.0.0.1", 9882)

    h = _H()
    h._trace = SimpleNamespace(
        request_id="r1", canon_version=None, history_digest_prefix=None,
        fallback_count=0, retry_count=0, hash_mismatch_count=None,
    )
    h.set_telemetry_sink(SimpleNamespace(
        is_enabled=lambda: True, record_request=lambda event: captured.append(event) or True,
    ))
    h._telemetry_begin()
    compute_dual_digest("chat_key", {"a": 1}, lambda: "leg-1", legacy_equiv_fn=lambda _v: "leg-diff")
    h._record_telemetry(status_code=200)
    assert captured[0]["canon_version"] == "canon-bridge/v1"
    assert captured[0]["hash_mismatch_count"] == 1
    assert BridgeTelemetryEmitter(
        "muse-bridge", cfg={"spool_dir": str(tmp_path)}, enabled=True
    ).emit({"model": "m1", "status_code": 200})
    records = _spool_records(tmp_path)
    bridge_record = next(item for item in records if item["bridge_source"] == "muse-bridge")
    assert bridge_record["canon_version"] == "canon-bridge/v1"
    assert bridge_record["hash_mismatch_count"] == 1


def test_override_warning_owner_deduplicates_and_from_env_logs_once(tmp_path, caplog):
    owner = PassthroughOverrideWarningOwner()
    assert owner.should_warn_override("BRIDGE_IDLE_TIMEOUT_S", "60") is True
    assert owner.should_warn_override("BRIDGE_IDLE_TIMEOUT_S", "60") is False
    assert owner.should_warn_override("BRIDGE_IDLE_TIMEOUT_S", "120") is True
    assert isinstance(owner.warned_snapshot(), frozenset)
    config = tmp_path / "dynamic_config.json"
    config.write_text(json.dumps({"idle_timeout_s": 120}))
    default_owner = get_default_override_warning_owner()
    try:
        default_owner.reset()
        env = {"BRIDGE_DYNAMIC_CONFIG_PATH": str(config), "BRIDGE_IDLE_TIMEOUT_S": "60"}
        with caplog.at_level(logging.WARNING):
            for _ in range(5):
                PassthroughLimits.from_env(env)
        matches = [r for r in caplog.records if "passthrough_dynamic_config_overrides_env" in r.message]
        assert len(matches) == 1
    finally:
        default_owner.reset()


def test_muse_and_zen_emitters_noop_when_off_and_write_spool_when_on(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "0")
    monkeypatch.setenv("BRIDGE_TELEMETRY_SPOOL_DIR", str(tmp_path))
    completed, logs = [], []
    manager = SimpleNamespace(complete_turn_from_result=lambda *a, **kw: completed.append((a, kw)))
    turn = SimpleNamespace(turn_id="t1")
    meta = {"model": "muse-1", "p_tok": 10, "c_tok": 4, "parsed_content": "hi", "parsed_calls": [], "duration_s": 0.05}
    assert finalize_muse_turn(manager, turn, {"state": "ok", "rc": 0}, meta) is False
    assert len(completed) == 1
    assert not list(tmp_path.glob("*.ndjson"))
    assert emit_zen_exit_and_log({"model": "zen-1", "status": 200, "mode": "json", "t0": 0.0, "out_chars": 12}, logs.append) is False
    assert "O-EXIT/v1" in logs[0]
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    assert finalize_muse_turn(manager, turn, {"state": "ok", "rc": 0}, meta) is True
    assert emit_zen_exit_and_log({"model": "zen-1", "status": 200, "mode": "json", "t0": 0.0, "out_chars": 12}, logs.append) is True
    sources = {item["bridge_source"] for item in _spool_records(tmp_path)}
    assert {"muse-bridge", "opencode-zen-bridge"} <= sources


def test_wave1_exit_module_line_budgets():
    budgets = {
        "core/request_telemetry.py": 299,
        "core/telemetry_hooks.py": 295,
        "core/http_post_dispatch.py": 299,
        "core/hash_dual_run.py": 300,
        "core/passthrough_override_warning.py": 150,
        "core/muse_zen_bridge_telemetry.py": 300,
    }
    root = Path(__file__).resolve().parents[1]
    for name, limit in budgets.items():
        assert len((root / name).read_text(encoding="utf-8").splitlines()) <= limit
