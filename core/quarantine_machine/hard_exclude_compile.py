"""Офлайн-компилятор model-notes.md §1/§2 -> hard-exclude.json (AD-010(7), BND-006).

НЕ импортируется рантайм-модулями. Запускается только явно оператором.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from .hard_exclude import parse_model_notes_text


def _atomic_write_json(target: Path, payload: dict[str, object]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".hard-exclude-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def compile_hard_exclude(model_notes_path: Path, output_path: Path) -> int:
    """Читает model-notes.md §1/§2 и атомарно пишет hard-exclude.json (fail-closed)."""
    text = Path(model_notes_path).read_text(encoding="utf-8")
    entries = parse_model_notes_text(text, source_name=Path(model_notes_path).name)
    _atomic_write_json(Path(output_path), {"version": 1, "entries": entries})
    return len(entries)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compile model-notes.md §1/§2 to hard-exclude.json"
    )
    parser.add_argument("--input", required=True, help="Path to model-notes.md (read-only)")
    parser.add_argument("--output", required=True, help="Path to output hard-exclude.json")
    args = parser.parse_args(argv)
    try:
        count = compile_hard_exclude(Path(args.input), Path(args.output))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"compile_hard_exclude error: {exc}", file=sys.stderr)
        return 1
    print(f"compiled {count} entries -> {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
