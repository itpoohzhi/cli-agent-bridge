#!/usr/bin/env python3
"""Deterministic offline prefix/breaker replay & bounded live Zero-Canon Muse A/B harness (W0)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.stdio_drivers.muse_driver import MuseMspDriver  # noqa: E402
from core.muse_budget_breaker import MuseBudgetConfig, evaluate_snapshot  # noqa: E402
from core.muse_usage_client import MuseUsageSnapshot  # noqa: E402
from core.zc_static_cwd_and_source import resolve_zero_canon_cwd  # noqa: E402


def build_deterministic_prefix(repeats: int = 95) -> str:
    """Return fixed prompt prefix matching Zero-Canon judge/ARL prefix regime."""
    clause = (
        "Invariant Verification Rubric Clause: verify determinism, isolation, fail-closed bounds, "
        "SSOT configuration, explicit exit codes, non-overlapping write sets, sliding timeouts, "
        "provenance receipts, and telemetry reconciliation.\n"
    )
    return clause * repeats


def simulate_offline_pack(
    usage_jsonl: Path,
    *,
    limit: int = 270,
    static_cwd_enabled: bool = True,
    window_pct: float | None = 95.0,
) -> dict[str, Any]:
    """Deterministically simulate CWD stability and breaker trips over historical usage records."""
    records: list[dict[str, Any]] = []
    if usage_jsonl.is_file():
        with usage_jsonl.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and str(obj.get("model") or "").startswith("muse-"):
                    records.append(obj)
                    if len(records) >= limit:
                        break

    driver = MuseMspDriver()
    env = {"BRIDGE_MUSE_STATIC_ZC_CWD_ENABLED": "1" if static_cwd_enabled else "0"}
    cwds: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="ab-sim-") as tmp_root:
        static_dir = Path(tmp_root) / "static-muse-cwd"
        env["BRIDGE_MUSE_STATIC_ZC_CWD_PATH"] = str(static_dir)
        for idx, _ in enumerate(records or [{"request_id": "synthetic"}]):
            cwds.add(resolve_zero_canon_cwd(driver, f"{tmp_root}/turn-{idx}", environ=env))

    cfg = MuseBudgetConfig(router_enabled=True, window_pct=window_pct, weekly_pct=90.0)
    sample_snap = MuseUsageSnapshot(
        status="ok",
        tier="Muse Code Max Usage",
        window_used_percent=96.0,
        weekly_used_percent=20.0,
        reset_at=None,
        as_of_ms=int(time.time() * 1000),
        source="mint",
    )
    breaker_trip = evaluate_snapshot(sample_snap, cfg).status == "exhausted"
    prefix_sha = hashlib.sha256(build_deterministic_prefix().encode("utf-8")).hexdigest()
    return {
        "mode": "offline-sim",
        "records_sampled": len(records),
        "static_cwd_enabled": static_cwd_enabled,
        "distinct_cwd_count": len(cwds),
        "prefix_sha256": prefix_sha,
        "breaker_trips_at_96pct": breaker_trip,
    }


def _read_bridge_key() -> str:
    for name in ("BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY"):
        val = os.environ.get(name, "").strip()
        if val:
            return val
    env_file = Path("~/.dsh/.env").expanduser()
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            k, sep, v = raw.strip().removeprefix("export ").lstrip().partition("=")
            if sep and k.strip() in {"BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY"}:
                cleaned = v.strip().strip('"').strip("'")
                if cleaned:
                    return cleaned
    return ""


def _read_muse_usage() -> dict[str, Any] | None:
    wrapper = str(Path("~/.config/muse-launch/muse-cli.sh").expanduser())
    try:
        proc = subprocess.run([wrapper, "usage", "--json"], capture_output=True, text=True, timeout=20, check=False)
        return json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _parse_sse_usage(raw_sse: str) -> tuple[dict[str, Any], str]:
    usage: dict[str, Any] = {}
    chunks: list[str] = []
    for line in raw_sse.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            choices = obj.get("choices")
            if isinstance(choices, list) and choices:
                delta = (choices[0] or {}).get("delta") or {}
                if isinstance(delta.get("content"), str):
                    chunks.append(delta["content"])
    return usage, "".join(chunks)


def run_live_ab(
    *,
    base_url: str,
    model: str,
    limit: int,
    tag: str,
    effort: str,
) -> dict[str, Any]:
    """Execute bounded live Zero-Canon SSE probes and compute cache hit ratio."""
    prefix = build_deterministic_prefix()
    prefix_sha = hashlib.sha256(prefix.encode("utf-8")).hexdigest()
    key = _read_bridge_key()
    usage_before = _read_muse_usage()
    results: list[dict[str, Any]] = []
    total_prompt = 0
    total_cached = 0
    ok_calls = 0

    for idx in range(1, limit + 1):
        sub_id = f"ab-probe-{tag}-{(idx - 1) % 2 + 1}"
        body = {
            "model": model,
            "reasoning_effort": effort,
            "max_tokens": 128,
            "temperature": 0,
            "stream": True,
            "stream_options": {"include_usage": True},
            "prompt_cache_key": f"pck-ab-{tag}-seat1",
            "messages": [
                {"role": "system", "content": prefix},
                {"role": "user", "content": f"Turn {idx}. Reply with exactly: OK-{idx}"},
            ],
        }
        headers = {
            "Content-Type": "application/json",
            "X-Review-Profile": "Zero-Canon",
            "X-Subagent-Id": sub_id,
            "X-Subagent-Role": "skeptic",
        }
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(base_url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
        t0 = time.monotonic()
        status = 0
        raw_text = ""
        err = ""
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                status = resp.status
                raw_text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw_text = exc.read().decode("utf-8", errors="replace")
            err = str(exc)
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
        dt_s = round(time.monotonic() - t0, 3)
        usage, reply = _parse_sse_usage(raw_text)
        p_tok = int(usage.get("prompt_tokens") or 0)
        details = usage.get("prompt_tokens_details")
        c_raw = details.get("cached_tokens") if isinstance(details, dict) else usage.get("cached_tokens")
        c_tok = int(c_raw or 0)
        if 200 <= status < 300:
            ok_calls += 1
            total_prompt += p_tok
            total_cached += c_tok
        results.append(
            {
                "idx": idx,
                "subagent_id": sub_id,
                "status": status,
                "dt_s": dt_s,
                "prompt_tokens": p_tok,
                "cached_tokens": c_tok,
                "reply_preview": reply[:60],
                "error": err or None,
            }
        )

    usage_after = _read_muse_usage()
    hit_pct = round(100.0 * total_cached / total_prompt, 2) if total_prompt > 0 else 0.0
    return {
        "mode": "live-ab",
        "tag": tag,
        "model": model,
        "prefix_sha256": prefix_sha,
        "limit": limit,
        "ok_calls": ok_calls,
        "total_prompt_tokens": total_prompt,
        "total_cached_tokens": total_cached,
        "cache_hit_pct": hit_pct,
        "usage_before": usage_before,
        "usage_after": usage_after,
        "calls": results,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("offline-sim", "live-ab"), default="offline-sim")
    ap.add_argument("--jsonl", type=Path, default=Path("~/.dsh/telemetry/usage.jsonl").expanduser())
    ap.add_argument("--base-url", default="http://127.0.0.1:9882/v1/chat/completions")
    ap.add_argument("--model", default="muse-ember-1.0")
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--tag", default="probe")
    ap.add_argument("--limit", type=int, default=6)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)

    if args.mode == "offline-sim":
        out = simulate_offline_pack(args.jsonl, limit=args.limit)
    else:
        out = run_live_ab(base_url=args.base_url, model=args.model, limit=args.limit, tag=args.tag, effort=args.effort)
    encoded = json.dumps(out, indent=2, ensure_ascii=False)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
