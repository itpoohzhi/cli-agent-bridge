"""CLI-обёртка quarantine-machine v2 с явным --now (без time.time()/datetime.now())."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .config import QuarantineConfig
from .context import EngineContext
from .housekeeping import gc
from .migration import migrate_v1_to_v2
from .models import Event
from .preflight import decide
from .probe import acquire_probe
from .state_machine import clear, record_event
from .tick import tick


def _add_common(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--state-dir", required=True)
    sub.add_argument("--hard-exclude", required=True)
    sub.add_argument("--model-notes", default=None)
    sub.add_argument("--mode", choices=["enforcing", "shadow"], default="enforcing")
    sub.add_argument("--now", type=float, required=True)


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="quarantine-machine")
    sp = ap.add_subparsers(dest="cmd", required=True)

    p_dec = sp.add_parser("decide")
    _add_common(p_dec)
    p_dec.add_argument("--key", required=True)

    p_ev = sp.add_parser("event")
    _add_common(p_ev)
    p_ev.add_argument("--key", required=True)
    p_ev.add_argument("--klass", required=True)
    p_ev.add_argument("--source", choices=["traffic", "probe"], default="traffic")
    p_ev.add_argument("--quota-reset", type=float, default=None)

    p_pr = sp.add_parser("acquire-probe")
    _add_common(p_pr)
    p_pr.add_argument("--key", required=True)

    _add_common(sp.add_parser("tick"))
    _add_common(sp.add_parser("gc"))

    p_cl = sp.add_parser("clear")
    _add_common(p_cl)
    p_cl.add_argument("--key", required=True)
    p_cl.add_argument("--keep-escalation", action="store_true")

    p_mig = sp.add_parser("migrate")
    p_mig.add_argument("--v1-snapshot", required=True)
    p_mig.add_argument("--v2-ledger", required=True)
    p_mig.add_argument("--now", type=float, required=True)
    p_mig.add_argument("--default-transport", default=None)
    p_mig.add_argument("--allow-drop-active", action="store_true")
    return ap


def _make_ctx(ns: argparse.Namespace) -> EngineContext:
    cfg = QuarantineConfig(MODE=ns.mode)
    return EngineContext(
        cfg=cfg,
        state_dir=Path(ns.state_dir),
        hard_exclude_path=Path(ns.hard_exclude),
        model_notes_path=Path(ns.model_notes) if ns.model_notes else None,
    )


def _dispatch(ns: argparse.Namespace) -> object:
    if ns.cmd == "migrate":
        added = migrate_v1_to_v2(
            Path(ns.v1_snapshot),
            Path(ns.v2_ledger),
            ns.now,
            default_transport=ns.default_transport,
            allow_drop_active_penalties=ns.allow_drop_active,
        )
        return {"added": added}
    ctx = _make_ctx(ns)
    if ns.cmd == "decide":
        return asdict(decide(ctx, ns.key, ns.now))
    if ns.cmd == "event":
        ev = Event(ns.key, ns.klass, ns.source, ns.quota_reset)
        return {"record": record_event(ctx, ev, ns.now)}
    if ns.cmd == "acquire-probe":
        return asdict(acquire_probe(ctx, ns.key, ns.now))
    if ns.cmd == "tick":
        return {"ok": tick(ctx, ns.now)}
    if ns.cmd == "gc":
        return {"removed": gc(ctx, ns.now)}
    return asdict(clear(ctx, ns.key, ns.now, reset_escalation=not ns.keep_escalation))


def main(argv: list[str] | None = None) -> int:
    ns = _build_parser().parse_args(argv)
    try:
        result = _dispatch(ns)
    except (OSError, ValueError, TypeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
