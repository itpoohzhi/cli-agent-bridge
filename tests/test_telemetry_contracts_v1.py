"""Контрактные unit-тесты Layer 0 (`core/telemetry_contracts.py`) и зависимости `duckdb`."""

from __future__ import annotations

import ast
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import cast, final

import pytest

from core import telemetry_sql
from core.telemetry_contracts import (
    BRIDGE_REQUESTS_SCHEMA_MANIFEST,
    EventIdentity,
    EventRecordLike,
    MetricsSnapshot,
    QualityReport,
    SegmentKey,
    SessionIndexSummary,
    SinkAckCursor,
    SinkAdapterProtocol,
    SinkName,
    SinkOverflowGap,
    SinkState,
    SnapshotProvider,
    TelemetryBackendKind,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CONTRACTS_PATH = _REPO_ROOT / "core" / "telemetry_contracts.py"
_PYPROJECT_PATH = _REPO_ROOT / "pyproject.toml"
_FORBIDDEN_IMPORTS = frozenset({"duckdb", "sqlite3", "os", "core", "core.telemetry_sql"})


@final
class _FakeSinkAdapter:
    def __init__(self, sink_name: SinkName) -> None:
        self._sink_name: SinkName = sink_name
        self._seen: list[str] = []

    @property
    def sink_name(self) -> SinkName:
        return self._sink_name

    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        for item in events:
            self._seen.append(str(item.get("request_id", "")))
        return len(events)

    def recover_tail_keys(self, limit: int) -> frozenset[str]:
        return frozenset(self._seen[-limit:]) if limit > 0 else frozenset()


@final
class _FakeSnapshotProvider:
    def __init__(self, snapshot: MetricsSnapshot) -> None:
        self._snapshot: MetricsSnapshot = snapshot

    def get_snapshot(self) -> MetricsSnapshot:
        return self._snapshot


def test_pyproject_declares_duckdb_dependency() -> None:
    """REQ-01 / AC-1: `pyproject.toml` содержит зависимость `duckdb>=1.0.0`."""
    data = cast(Mapping[str, object], tomllib.loads(_PYPROJECT_PATH.read_text(encoding="utf-8")))
    project_obj = data["project"]
    assert isinstance(project_obj, Mapping)
    project = cast(Mapping[str, object], project_obj)
    deps_obj = project["dependencies"]
    assert isinstance(deps_obj, list)
    deps = cast(list[object], deps_obj)
    assert any(isinstance(dep, str) and dep.startswith("duckdb") for dep in deps)
    assert "duckdb>=1.0.0" in deps


def test_schema_manifest_matches_telemetry_sql_names() -> None:
    """AC-4: манифест содержит ровно 45 уникальных колонок и совпадает с `telemetry_sql.NAMES`."""
    assert len(BRIDGE_REQUESTS_SCHEMA_MANIFEST) == 45
    assert len(set(BRIDGE_REQUESTS_SCHEMA_MANIFEST)) == 45
    assert BRIDGE_REQUESTS_SCHEMA_MANIFEST == telemetry_sql.NAMES


def test_enums_and_segment_key_contract() -> None:
    """Проверка значений Enum и унифицированного `SegmentKey` (Consent Stage 2)."""
    assert [item.value for item in TelemetryBackendKind] == ["auto", "duckdb", "sqlite"]
    assert [item.value for item in SinkName] == ["usage_jsonl", "db", "cli_usage_jsonl"]
    assert [item.value for item in SinkState] == [
        "disabled",
        "active",
        "retry_backoff",
        "degraded_overflow",
        "quiescing",
        "quiesced",
    ]
    seg = SegmentKey(segment_uid="seg-1", first_line_sha256="abc", created_ns=10, inode=42)
    assert seg.rel_path == ""
    assert seg.dev == 0
    assert hash(seg) == hash(SegmentKey("seg-1", "abc", 10, 42, "", 0))


def test_frozen_dto_immutability_and_defaults() -> None:
    """Проверка неизменяемости `MetricsSnapshot`, `SegmentKey` и смежных frozen DTO."""
    seg = SegmentKey(segment_uid="u1", first_line_sha256="h1", created_ns=1, inode=2, rel_path="a", dev=3)
    snap = MetricsSnapshot()
    assert snap.schema_version == "1.0"
    assert snap.db_backend_configured == "auto"
    assert snap.db_backend_effective == "sqlite"
    assert snap.quality == QualityReport()
    assert snap.session_index == SessionIndexSummary()
    cursor = SinkAckCursor(SinkName.DB, seg, 128, "evt-1", SinkState.ACTIVE)
    assert cursor.error_count == 0 and cursor.next_retry_epoch == 0.0 and cursor.schema_version == 1
    gap = SinkOverflowGap(SinkName.USAGE_JSONL, seg, 5, 100.5, "queue_full")
    ident = EventIdentity("bridge", "req-1", "deadbeef")
    for obj, attr, val in (
        (snap, "spool_lag_bytes", 1),
        (seg, "inode", 99),
        (cursor, "offset", 256),
        (gap, "dropped_events", 10),
        (ident, "event_id", "req-2"),
    ):
        with pytest.raises(FrozenInstanceError, match="cannot assign to field"):
            setattr(obj, attr, val)


def test_contracts_module_layer0_ast_invariants() -> None:
    """Layer 0: только stdlib, без запрещённых импортов, без `Any` и без `dict`-DTO."""
    source = _CONTRACTS_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_CONTRACTS_PATH))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
                imported.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
            imported.add(node.module.split(".", 1)[0])
            assert all(alias.name != "Any" for alias in node.names)
    assert imported.isdisjoint(_FORBIDDEN_IMPORTS)
    assert all(not mod.startswith("core") for mod in imported)
    ann_ids = {
        n.id
        for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign)
        for n in ast.walk(node.annotation)
        if isinstance(n, ast.Name)
    }
    assert "Any" not in ann_ids
    assert "dict" not in ann_ids


def test_protocols_runtime_and_typing_conformance() -> None:
    """Проверка протоколов `SinkAdapterProtocol` и `SnapshotProvider` на fake-реализациях."""
    sink: SinkAdapterProtocol = _FakeSinkAdapter(SinkName.DB)
    provider: SnapshotProvider = _FakeSnapshotProvider(MetricsSnapshot(spool_lag_bytes=64))
    assert isinstance(sink, SinkAdapterProtocol)
    assert isinstance(provider, SnapshotProvider)
    assert sink.sink_name is SinkName.DB
    assert sink.write_batch([{"request_id": "r1"}, {"request_id": "r2"}]) == 2
    assert sink.recover_tail_keys(1) == frozenset({"r2"})
    assert sink.recover_tail_keys(0) == frozenset()
    assert provider.get_snapshot().spool_lag_bytes == 64
