import json
import math
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_DATASET_PATH: Final[Path] = Path(
    "/private/tmp/cel-runs/agy-stabilization-panel-20261226-1930"
    "/raw/dsh-snapshots/usage-tail2000.jsonl"
)


@dataclass(frozen=True, slots=True)
class TailSample:
    elapsed_ms: float
    request_id: str


@dataclass(frozen=True, slots=True)
class OracleResult:
    n: int
    sql_p99_s: float
    py_p99_s: float
    boundary_req_id: str
    sql_boundary_req_id: str
    max_s: float
    exact_match: bool


def _helium_rows(path: Path) -> Iterator[dict[str, object]]:
    with path.open(encoding="utf-8") as source:
        for line in source:
            if not line.strip():
                continue
            row: dict[str, object] = json.loads(line)
            elapsed_ms = row.get("elapsed_ms")
            if (
                "gemini-helium" in str(row.get("model", ""))
                and elapsed_ms is not None
                and not isinstance(elapsed_ms, bool)
            ):
                yield row


def load_helium_samples(path: Path = DEFAULT_DATASET_PATH) -> list[TailSample]:
    samples: list[TailSample] = []
    for row in _helium_rows(path):
        elapsed_ms = row["elapsed_ms"]
        if not isinstance(elapsed_ms, (int, float, str)):
            raise ValueError("elapsed_ms must be numeric")
        samples.append(TailSample(float(elapsed_ms), str(row["request_id"])))
    return samples


def _validate_quantile(n: int, quantile: float) -> None:
    if n == 0:
        raise ValueError("nearest rank requires at least one sample")
    if not 0.0 < quantile <= 1.0:
        raise ValueError("quantile must be in (0, 1]")


def compute_nearest_rank(
    samples: Sequence[TailSample], quantile: float = 0.99,
) -> tuple[float, str, float]:
    n = len(samples)
    _validate_quantile(n, quantile)
    ranked = sorted(samples, key=lambda sample: (sample.elapsed_ms, sample.request_id))
    idx = math.ceil(quantile * n) - 1
    return (
        round(ranked[idx].elapsed_ms / 1000.0, 3),
        ranked[idx].request_id,
        round(ranked[-1].elapsed_ms / 1000.0, 3),
    )


def compute_sql_nearest_rank(
    samples: Sequence[TailSample], quantile: float = 0.99,
) -> tuple[float, str, float]:
    n = len(samples)
    _validate_quantile(n, quantile)
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            "CREATE TABLE helium_tail(elapsed_ms REAL NOT NULL, request_id TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO helium_tail(elapsed_ms, request_id) VALUES (?, ?)",
            ((sample.elapsed_ms, sample.request_id) for sample in samples),
        )
        elapsed_ms, request_id, max_ms = connection.execute(
            """
            WITH ranked AS (
                SELECT elapsed_ms, request_id,
                       ROW_NUMBER() OVER (ORDER BY elapsed_ms ASC, request_id ASC) AS rn
                FROM helium_tail
            )
            SELECT elapsed_ms, request_id, (
                SELECT elapsed_ms FROM helium_tail
                ORDER BY elapsed_ms DESC, request_id DESC LIMIT 1
            )
            FROM ranked WHERE rn = ?
            """,
            (math.ceil(quantile * n),),
        ).fetchone()
        return round(elapsed_ms / 1000.0, 3), request_id, round(max_ms / 1000.0, 3)
    finally:
        connection.close()


def evaluate_helium_tail(
    samples: Sequence[TailSample], quantile: float = 0.99,
) -> OracleResult:
    sql_p99, sql_req, sql_max = compute_sql_nearest_rank(samples, quantile)
    py_p99, py_req, py_max = compute_nearest_rank(samples, quantile)
    return OracleResult(
        n=len(samples),
        sql_p99_s=sql_p99,
        py_p99_s=py_p99,
        boundary_req_id=py_req,
        sql_boundary_req_id=sql_req,
        max_s=py_max,
        exact_match=sql_p99 == py_p99 and sql_req == py_req and sql_max == py_max,
    )


def audit_helium_missing(path: Path = DEFAULT_DATASET_PATH) -> dict[str, int]:
    counts = dict(total=0, usage_present_true=0, usage_present_false=0, zero_prompt_on_missing=0)
    for row in _helium_rows(path):
        counts["total"] += 1
        present = row.get("usage_present")
        if present is True:
            counts["usage_present_true"] += 1
        elif present is False:
            counts["usage_present_false"] += 1
            prompt = row.get("prompt_tokens")
            if type(prompt) in (int, float) and prompt == 0:
                counts["zero_prompt_on_missing"] += 1
    return counts
