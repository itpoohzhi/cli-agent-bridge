"""Cross-source dedup of telemetry rows by request_id (ingress beats child spool)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from core.telemetry_sql import NAMES

_REQ_IDX = NAMES.index("request_id")
_SOURCE_IDX = NAMES.index("bridge_source")


def _is_ingress(row: tuple[object, ...]) -> bool:
    source = row[_SOURCE_IDX]
    return source is None or source == ""


def _ingress_exists(con: Any, request_id: object) -> bool:
    row = con.execute(
        "SELECT 1 FROM bridge_requests WHERE request_id = ? "
        "AND (bridge_source IS NULL OR bridge_source = '') LIMIT 1",
        [request_id],
    ).fetchone()
    return row is not None


def prepare_cross_source(con: Any, items: Sequence[Any]) -> tuple[list[Any], int]:
    """Удалить дочерние дубли, если есть ingress-строка; ingress замещает ранее вставленную дочернюю."""
    ingress_ids = {it.row[_REQ_IDX] for it in items if _is_ingress(it.row) and it.row[_REQ_IDX]}
    for rid in ingress_ids:
        con.execute(
            "DELETE FROM bridge_requests WHERE request_id = ? "
            "AND bridge_source IS NOT NULL AND bridge_source <> ''",
            [rid],
        )
    kept: list[Any] = []
    duplicates = 0
    for item in items:
        rid = item.row[_REQ_IDX]
        if not rid or _is_ingress(item.row):
            kept.append(item)
            continue
        if rid in ingress_ids or _ingress_exists(con, rid):
            duplicates += 1
            continue
        kept.append(item)
    return kept, duplicates
