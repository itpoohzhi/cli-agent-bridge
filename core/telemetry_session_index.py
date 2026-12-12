"""Ротационный индексатор транскриптов сессий: mtime/ino-чекпойнт, DDL отдельной БД индекса, текст не хранится (ADR-5, DoD-3).

Отдельный файл индекса (~/.dsh/telemetry/session_index.duckdb): НЕ трогает живой стор моста (изоляция lock, RSK-2),
индексатор — единственный writer своего файла. Транскрипты открываются r/o; zstd -dc распаковывает в временный ndjson
(read_json_auto инструмент по контракту), в индекс пишутся только счётчики/метаданные, без текста строк.

CLI: python -m core.telemetry_session_index --root ~/.dsh/sessions --index ~/.dsh/telemetry/session_index.duckdb --ckpt ~/.dsh/telemetry/session_index.ckpt.json [--dry-run]
Выход: 0 + JSON-итог (files_scanned, indexed, unchanged, errors); текст не хранится (SQL-проверка absence — DoD-3).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from typing import Any

try:
    import duckdb  # type: ignore[import-not-found]
except Exception:  # noqa: BLE001 - duckdb опционален; CLI падает с причиной
    duckdb = None

INDEX_DDL = (
    "CREATE TABLE IF NOT EXISTS session_index ("
    "session_id VARCHAR, path VARCHAR, mtime DOUBLE, ino BIGINT, bytes BIGINT, "
    "turns INTEGER, steps INTEGER, tool_calls INTEGER, first_ts DOUBLE, last_ts DOUBLE, indexed_at DOUBLE"
    ")"
)

_ERROR_LIMIT = 200
_ZSTD_BINARY = "zstd"


def _walk_files(
    root: str,
    exts: tuple[str, ...] = (".v4.jsonl.zstd", ".jsonl.zstd", ".jsonl", ".ndjson"),
) -> list[tuple[str, os.stat_result]]:
    found: list[tuple[str, os.stat_result]] = []
    if not os.path.isdir(root):
        return found
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if not name.endswith(exts):
                continue
            path = os.path.join(dirpath, name)
            try:
                found.append((path, os.stat(path)))
            except OSError:
                continue
    return found


def decompress_zstd(path: str) -> bytes | None:
    """zstd -dc в байты (контракт: zstd -dc файл). При недоступности zstd/ошибке — None (файл пропускается с причиной, без падения)."""
    if duckdb is None:
        return None
    try:
        proc = subprocess.run(
            [_ZSTD_BINARY, "-dc", path], capture_output=True, timeout=120
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    return proc.stdout


def parse_counts(
    decompressed: bytes,
) -> tuple[int, int, int, float | None, float | None]:
    """Счётчики без хранения текста: turn/step/tool_calls + первый/последний ts, если поле есть в строке (иначе None)."""
    turns = steps = tool_calls = 0
    first_ts: float | None = None
    last_ts: float | None = None
    text = decompressed.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, Mapping):
            continue
        kind = str(obj.get("event") or obj.get("type") or "")
        if kind in ("turn/start", "turn_start"):
            turns += 1
        elif kind in ("step/start", "step_start"):
            steps += 1
        elif kind in (
            "tool/call",
            "tool/call:result",
            "tool_call",
            "tool_result",
        ) or kind.startswith("tool/"):
            tool_calls += 1
        ts = obj.get("ts") or obj.get("ts_epoch") or obj.get("timestamp")
        if isinstance(ts, bool) or not isinstance(ts, (int, float, str)):
            continue
        try:
            tsf = float(ts)
        except (TypeError, ValueError):
            continue
        if tsf > 0:
            if first_ts is None or tsf < first_ts:
                first_ts = tsf
            if last_ts is None or tsf > last_ts:
                last_ts = tsf
    return turns, steps, tool_calls, first_ts, last_ts


class SessionIndex:
    """Индексатор: mtime/ino чекпойнт, идемпотентный проход по новым/изменённым, duckdb r/w своего файла."""

    def __init__(
        self, index_path: str, ckpt_path: str, *, dry_run: bool = False
    ) -> None:
        if duckdb is None:
            raise RuntimeError(
                "duckdb недоступен: индексатор требует duckdb (pip: duckdb)"
            )
        self.index_path = os.path.expanduser(index_path)
        self.ckpt_path = os.path.expanduser(ckpt_path)
        self.dry_run = dry_run
        self.con: Any = None

    def open(self) -> None:
        folder = os.path.dirname(self.index_path) or "."
        os.makedirs(folder, mode=0o700, exist_ok=True)
        self.con = duckdb.connect(self.index_path)
        self.con.execute(INDEX_DDL)
        os.chmod(self.index_path, 0o600)

    def close(self) -> None:
        try:
            if self.con is not None:
                self.con.close()
        except Exception:  # noqa: BLE001 - закрытие не роняет проход
            pass
        self.con = None

    def _load_ckpt(self) -> dict[str, tuple[float, int]]:
        try:
            body = json.load(open(self.ckpt_path, encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out: dict[str, tuple[float, int]] = {}
        for name, v in (body or {}).items():
            if (
                isinstance(v, dict)
                and isinstance(v.get("mtime"), (int, float))
                and isinstance(v.get("ino"), int)
            ):
                out[name] = (float(v["mtime"]), int(v["ino"]))
        return out

    def _save_ckpt(self, ckpt: dict[str, tuple[float, int]]) -> None:
        folder = os.path.dirname(self.ckpt_path) or "."
        os.makedirs(folder, mode=0o700, exist_ok=True)
        body = {
            name: {"mtime": mtime, "ino": ino} for name, (mtime, ino) in ckpt.items()
        }
        tmp = f"{self.ckpt_path}.{os.getpid()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(body, fh)
            os.replace(tmp, self.ckpt_path)
        except OSError:
            pass

    def index_root(self, root: str) -> dict[str, Any]:
        """Один проход: только новые/изменённые (mtime/ino), текст не пишется, повторно — 0 новых строк. Возвращает JSON-итог."""
        summary: dict[str, Any] = {
            "files_scanned": 0,
            "indexed": 0,
            "unchanged": 0,
            "skipped_no_zstd": 0,
            "errors": 0,
            "error_paths": [],
        }
        ckpt = self._load_ckpt()
        files = _walk_files(root)
        summary["files_scanned"] = len(files)
        for path, st in files:
            key = os.path.relpath(path, root) if path.startswith(root) else path
            try:
                if (
                    key in ckpt
                    and abs(ckpt[key][0] - st.st_mtime) < 1e-3
                    and ckpt[key][1] == st.st_ino
                ):
                    summary["unchanged"] += 1
                    continue
                raw = decompress_zstd(path)
                if raw is None:
                    summary["skipped_no_zstd"] += 1
                    continue
                turns, steps, tool_calls, first_ts, last_ts = parse_counts(raw)
                session_id = (
                    os.path.splitext(os.path.splitext(key)[0])[0]
                    if key.endswith(".zstd")
                    else os.path.splitext(key)[0]
                )
                if not self.dry_run:
                    self.con.execute(
                        "INSERT INTO session_index (session_id, path, mtime, ino, bytes, turns, steps, tool_calls, first_ts, last_ts, indexed_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            session_id,
                            path,
                            st.st_mtime,
                            st.st_ino,
                            st.st_size,
                            turns,
                            steps,
                            tool_calls,
                            first_ts,
                            last_ts,
                            time.time(),
                        ],
                    )
                summary["indexed"] += 1
                ckpt[key] = (st.st_mtime, st.st_ino)
            except Exception as exc:  # noqa: BLE001 - один файл не роняет проход
                summary["errors"] += 1
                if len(summary["error_paths"]) < _ERROR_LIMIT:
                    summary["error_paths"].append(f"{key}:{type(exc).__name__}")
        if not self.dry_run and (summary["indexed"] > 0 or summary["errors"] > 0):
            self._save_ckpt(ckpt)
        return summary


def _close_quiet(con: Any) -> None:
    try:
        con.close()
    except Exception:  # noqa: BLE001
        pass


contextlib_close = _close_quiet


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ротационный индексатор транскриптов (mtime/ino чекпойнт, текст не хранится, DoD-3)."
    )
    parser.add_argument(
        "--root",
        default="~/.dsh/sessions",
        help="корень транскриптов (индексируются только транскрипты; spool исключён, ADR-5/OPEN-02)",
    )
    parser.add_argument(
        "--index",
        default="~/.dsh/telemetry/session_index.duckdb",
        help="свой файл индекса (НЕ живой стор моста — изоляция lock, RSK-2)",
    )
    parser.add_argument(
        "--ckpt",
        default="~/.dsh/telemetry/session_index.ckpt.json",
        help="чекпойнт mtime/ino",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="пройти и посчитать, ничего не писать"
    )
    args = parser.parse_args(argv)
    if duckdb is None:
        print(json.dumps({"exit": 2, "error": "duckdb недоступен"}), flush=True)
        return 2
    index = SessionIndex(args.index, args.ckpt, dry_run=args.dry_run)
    try:
        index.open()
        summary = index.index_root(os.path.expanduser(args.root))
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps(
                {
                    "exit": 1,
                    "error": f"{type(exc).__name__}:{exc}"[:_ERROR_LIMIT],
                    "summary": {"errors": 1},
                }
            ),
            flush=True,
        )
        return 1
    finally:
        try:
            index.close()
        except Exception:  # noqa: BLE001
            pass
    print(json.dumps({"exit": 0, **summary}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
