"""Регрессионные тесты Cycle 4: F-001 (outage vs poison), F-107 (quarantine gate), F-301/F-306 (ASCII JSON & stub), F-308 (clock guard)."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from typing import Any

import pytest

import core.request_telemetry as rt
from core.request_telemetry import RequestTelemetryStore
from core.telemetry_spool import SpoolIngester, SpoolWriter, resolve_spool_config
from core.telemetry_spool_quarantine import (
    QUARANTINE_NAME,
    _encode_quarantine_line,
    write_quarantine_rows,
)


def _open_store(
    tmp_path: Path, name: str, *, force_sqlite: bool | None = None, **extra: Any
) -> tuple[RequestTelemetryStore, Path]:
    if force_sqlite is False:
        pytest.importorskip("duckdb")
    spool_dir = tmp_path / name / "spool"
    store = RequestTelemetryStore(
        str(tmp_path / name / "bridge_telemetry.duckdb"),
        force_sqlite=bool(force_sqlite),
        autostart=False,
        enabled=True,
        spool_dir=str(spool_dir),
        **extra,
    )
    want = "sqlite3" if force_sqlite or rt.duckdb is None else "duckdb"
    assert store.ensure_open() and store.engine == want
    return store, spool_dir


def _write_events(spool_dir: Path, source: str, rids: tuple[str, ...]) -> None:
    cfg = resolve_spool_config({"spool_dir": str(spool_dir), "spool_enabled": True})
    writer = SpoolWriter(source, cfg)
    for rid in rids:
        assert writer.write_event({"request_id": rid, "status_code": 200})


def _patch_insert(
    store: RequestTelemetryStore, monkeypatch: pytest.MonkeyPatch, fail_pred: Any
) -> None:
    real_insert = store._insert

    def _wrapped(batch: list[tuple[Any, ...]]) -> None:
        if fail_pred(batch):
            raise RuntimeError("injected systemic db outage")
        real_insert(batch)

    monkeypatch.setattr(store, "_insert", _wrapped)


def _read_qrows(spool_dir: Path) -> tuple[Path, bytes, list[dict[str, Any]]]:
    qpath = spool_dir / QUARANTINE_NAME
    raw = qpath.read_bytes()
    assert qpath.is_file() and (qpath.stat().st_mode & 0o777) == 0o600
    return qpath, raw, [json.loads(ln) for ln in raw.decode("ascii").splitlines()]


@pytest.mark.parametrize("force_sqlite", [False, True])
def test_f001_multi_row_systemic_outage_past_min_age_drops_zero_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_sqlite: bool
) -> None:
    """F-001: многострочный батч при отказе БД дольше min_age_s + max_retries не дропается и восстанавливается 100%."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock, blocked = {"t": 100.0}, {"on": True}
    store, spool_dir = _open_store(
        tmp_path,
        f"sys-outage-{int(force_sqlite)}",
        force_sqlite=force_sqlite,
        spool_poison_max_retries=3,
        spool_poison_min_age_s=5.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        _write_events(spool_dir, "agy-9887", ("out-0", "out-1", "out-2"))
        _patch_insert(store, monkeypatch, lambda _b: blocked["on"])
        monkeypatch.setattr(store, "is_db_healthy", lambda: not blocked["on"])
        for ts in (100.0, 102.0, 106.0, 110.0, 115.0):
            clock["t"] = ts
            assert store.flush() == 0
            s = store.spool_status()
            assert (
                s["spool_poison_skipped"],
                s["spool_poison_dropped_rows"],
                s["spool_quarantine_errors"],
                store._stats["dropped_events"],
            ) == (0, 0, 0, 0)
            assert (
                s["spool_lag_bytes"] > 0 and not (spool_dir / QUARANTINE_NAME).exists()
            )

        blocked["on"], clock["t"] = False, 120.0
        assert store.flush() == 3
        p = store.get_telemetry_payload()
        assert (
            p["summary"]["total_requests"],
            p["dropped_events"],
            p["spool_status"]["spool_lag_bytes"],
            p["spool_status"]["spool_poison_dropped_rows"],
        ) == (3, 0, 0, 0)
        assert {r["request_id"] for r in p["recent_requests"]} == {
            "out-0",
            "out-1",
            "out-2",
        }
    finally:
        store.close()


@pytest.mark.parametrize("force_sqlite", [False, True])
def test_f001_single_row_uses_is_db_healthy_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_sqlite: bool
) -> None:
    """F-001: 1-строчный батч при is_db_healthy=False не дропается; при здоровой БД и дефектной строке карантинится."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock, healthy = {"t": 10.0}, {"ok": False}
    store, spool_dir = _open_store(
        tmp_path,
        f"single-probe-{int(force_sqlite)}",
        force_sqlite=force_sqlite,
        batch_size=1,
        spool_poison_max_retries=2,
        spool_poison_min_age_s=2.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        assert store.is_db_healthy() is True
        _write_events(spool_dir, "claude-9881", ("single-row",))
        _patch_insert(store, monkeypatch, lambda _b: True)
        monkeypatch.setattr(store, "is_db_healthy", lambda: healthy["ok"])
        for ts in (10.0, 13.0, 18.0):
            clock["t"] = ts
            assert store.flush() == 0 and store._stats["dropped_events"] == 0
            assert store.spool_status()["spool_lag_bytes"] > 0
            assert not (spool_dir / QUARANTINE_NAME).exists()

        healthy["ok"], clock["t"] = True, 19.0
        assert store.flush() == 0
        s = store.spool_status()
        assert (
            s["spool_poison_skipped"],
            s["spool_poison_dropped_rows"],
            s["spool_lag_bytes"],
            store._stats["dropped_events"],
        ) == (1, 1, 0, 1)
        _, _, qrows = _read_qrows(spool_dir)
        assert [r["request_id"] for r in qrows] == ["single-row"]
    finally:
        store.close()
        assert RequestTelemetryStore.is_db_healthy(store) is False


def test_f107_quarantine_io_error_blocks_commit_and_recovers_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-107: PermissionError/ENOSPC при записи карантина НЕ коммитит offset, инкрементит spool_quarantine_errors и сохраняет батч."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock = {"t": 50.0}
    store, spool_dir = _open_store(
        tmp_path,
        "quarantine-fail",
        batch_size=1,
        spool_poison_max_retries=2,
        spool_poison_min_age_s=2.0,
        spool_clock=lambda: clock["t"],
    )
    try:
        _write_events(spool_dir, "agy-9887", ("poison-io",))
        _patch_insert(store, monkeypatch, lambda _b: True)
        assert store.flush() == 0
        err_box: dict[str, Exception] = {"exc": PermissionError("EACCES")}
        errors = (
            (53.0, PermissionError("EACCES")),
            (54.0, OSError(errno.ENOSPC, "No space left on device")),
        )
        with monkeypatch.context() as mp:
            mp.setattr(
                "core.telemetry_spool_quarantine.write_600",
                lambda *_a, **_kw: (_ for _ in ()).throw(err_box["exc"]),
            )
            for idx, (ts, exc) in enumerate(errors, 1):
                err_box["exc"], clock["t"] = exc, ts
                assert store.flush() == 0 and store._stats["dropped_events"] == 0
                s = store.spool_status()
                assert (s["spool_quarantine_errors"], s["spool_poison_skipped"]) == (
                    idx,
                    0,
                )
                assert s["spool_poison_dropped_rows"] == 0 and s["spool_lag_bytes"] > 0

        clock["t"] = 55.0
        assert store.flush() == 0 and store._stats["dropped_events"] == 1
        s_ok = store.spool_status()
        assert (s_ok["spool_quarantine_errors"], s_ok["spool_poison_skipped"]) == (2, 1)
        assert s_ok["spool_poison_dropped_rows"] == 1 and s_ok["spool_lag_bytes"] == 0
        assert [r["request_id"] for r in _read_qrows(spool_dir)[2]] == ["poison-io"]
    finally:
        store.close()


def _write_surrogate_and_oversized_segment(spool_dir: Path) -> None:
    spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    seg = spool_dir / f"spool-agy-9887-{os.getpid()}-000000.ndjson"
    big = "A" * 1200
    raw = (
        b'{"_spool_id":"m1","request_id":"good-1","status_code":200}\n'
        b'{"_spool_id":"m2","request_id":"surrogate-bad","user_agent":"\\ud800","status_code":200}\n'
        + f'{{"_spool_id":"m3","request_id":"oversize-bad","user_agent":"\\ud800","extra":"{big}","status_code":200}}\n'.encode(
            "ascii"
        )
        + b'{"_spool_id":"m4","request_id":"good-2","status_code":200}\n'
    )
    seg.write_bytes(raw)
    os.chmod(seg, 0o600)


@pytest.mark.parametrize("force_sqlite", [False, True])
def test_f301_f306_mixed_batch_surrogate_and_oversized_valid_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_sqlite: bool
) -> None:
    """F-301 + F-306: смешанный батч с lone surrogate \\ud800 и oversized спасает валидные и пишет валидный ASCII JSON."""
    monkeypatch.setenv("BRIDGE_TELEMETRY_BRIDGES", "1")
    clock = {"t": 200.0}
    store, spool_dir = _open_store(
        tmp_path,
        f"surrogate-{int(force_sqlite)}",
        force_sqlite=force_sqlite,
        batch_size=4,
        spool_poison_max_retries=2,
        spool_poison_min_age_s=1.0,
        spool_quarantine_max_bytes=512,
        spool_clock=lambda: clock["t"],
    )
    try:
        _write_surrogate_and_oversized_segment(spool_dir)
        assert store.flush() == 0
        clock["t"] = 202.0
        assert store.flush() == 2
        s = store.spool_status()
        assert (
            s["spool_ingested"],
            s["spool_poison_skipped"],
            s["spool_poison_dropped_rows"],
            s["spool_quarantine_errors"],
            s["spool_lag_bytes"],
        ) == (2, 1, 2, 0, 0)
        p = store.get_telemetry_payload()
        assert p["dropped_events"] == 2 and {
            r["request_id"] for r in p["recent_requests"]
        } == {"good-1", "good-2"}
        _, raw_bytes, parsed = _read_qrows(spool_dir)
        assert len(raw_bytes) <= 512 and len(parsed) == 2
        assert parsed[0]["request_id"] == "surrogate-bad"
        assert parsed[0]["user_agent"] == "\ud800"
        assert parsed[1]["_quarantine_truncated"] is True
        assert parsed[1]["orig_bytes"] > 512 and "oversize-bad" in parsed[1]["preview"]
    finally:
        store.close()


def test_f301_encoder_small_caps_and_unserializable_and_f308_clock_guard(
    tmp_path: Path,
) -> None:
    """F-301/F-306 edge cases (valid JSON на малых капах, ValueError-зацикленный dict) и F-308 NB (clock TypeError)."""
    row = {"request_id": "big", "ua": "\ud800", "blob": "Q" * 400}
    for cap in (200, 96, 56, 16):
        encoded = _encode_quarantine_line(row, cap)
        assert encoded.endswith(b"\n") and len(encoded) <= cap
        assert isinstance(json.loads(encoded.decode("ascii")), dict)
    assert _encode_quarantine_line(row, 5) == b""

    cyclic: dict[str, Any] = {"request_id": "cyc"}
    cyclic["self"] = cyclic
    assert write_quarantine_rows(str(tmp_path / "cyc"), [cyclic], max_bytes=256) == 0

    cfg = resolve_spool_config(
        {"spool_dir": str(tmp_path / "clk"), "spool_enabled": True}
    )
    for bad_clock in ("not-callable", 123, {"t": 1.0}):
        with pytest.raises(TypeError, match="clock must be callable"):
            SpoolIngester(cfg, clock=bad_clock)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="clock must be callable"):
        RequestTelemetryStore(
            str(tmp_path / "clk" / "t.duckdb"),
            autostart=False,
            enabled=True,
            spool_clock="bad-clock",
        )
