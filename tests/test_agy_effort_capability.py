"""RED tests for REQ-AGY-001 (AGY effort capability and fallback)."""

from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import logging
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_BRIDGE_DIR = REPO_ROOT / "bridges" / "agy-bridge"
_FALLBACK_ENVS = (
    "AGY_EFFORT_REJECT_FALLBACK_ENABLED", "AGY_BRIDGE_EFFORT_REJECT_FALLBACK_ENABLED",
    "EFFORT_REJECT_FALLBACK_ENABLED",
)
_VAR_KINDS = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
_SYNTH_EFFORTLESS = {
    "id": "synthetic-effortless", "name": "Synthetic Effortless",
    "effort_supported": False, "efforts": ["low", "medium", "high"], "default_effort": "medium",
}
sys.path.extend(p for p in (str(REPO_ROOT), str(AGY_BRIDGE_DIR)) if p not in sys.path)


def _import_server_mod():
    name = "agy_bridge_server_effort_test"
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name, AGY_BRIDGE_DIR / "server.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_fleet_models() -> dict[str, dict]:
    data = json.loads((AGY_BRIDGE_DIR / "fleet.json").read_text(encoding="utf-8"))
    models = data.get("models", data)
    if isinstance(models, dict):
        return {str(k): v for k, v in models.items() if isinstance(v, dict)}
    return {str(i.get("id") or i.get("name") or i.get("model")): i for i in models if isinstance(i, dict)}


def _pick_supported_model(models: dict[str, dict]) -> tuple[str, dict]:
    ok = [(m, c) for m, c in models.items() if c.get("effort_supported") is not False]
    ok = [p for p in ok if "high" in p[1].get("efforts", [])]
    return next((p for p in ok if "argon" in p[0].lower()), ok[0])


def _find_catalog_entry(catalog, model_id: str) -> dict:
    items = catalog.get("models", catalog) if isinstance(catalog, dict) else catalog
    if isinstance(items, dict) and model_id in items:
        return items[model_id]
    for item in (items.values() if isinstance(items, dict) else items):
        if isinstance(item, dict) and model_id in (item.get("id"), item.get("name"), item.get("model")):
            return item
    raise KeyError(model_id)


def _find_attr_calls(tree: ast.AST, obj_name: str, attr_name: str) -> list[ast.Call]:
    hits = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    return [n for n in hits if n.func.attr == attr_name
            and isinstance(n.func.value, ast.Name) and n.func.value.id == obj_name]


def _call_run(srv, prompt: str, model: str, effort: str, tmp_dir: Path):
    params = list(inspect.signature(srv.Run).parameters.values())[3:]
    extra = [
        str(tmp_dir) if any(k in p.name.lower() for k in ("dir", "path", "cwd")) else None
        for p in params if p.default is inspect.Parameter.empty and p.kind not in _VAR_KINDS
    ]
    run = srv.Run(prompt, model, effort, *extra)
    try:
        run.proc.wait(timeout=5)
        return run
    finally:
        run.close()


def _expect_400(fn, *args) -> str:
    try:
        res = fn(*args)
    except Exception as exc:
        return str(exc)
    text = repr(res)
    if isinstance(res, tuple) and len(res) >= 2 and res[1]:
        return f"{res[1]} {text}"
    err = getattr(res, "error", None) or getattr(res, "detail", None)
    assert err or getattr(res, "status", None) == 400 or getattr(res, "status_code", None) == 400
    return f"{err or ''} {text}"


def _enable_reject_fallback(monkeypatch, srv, cap) -> None:
    for env_name in _FALLBACK_ENVS:
        monkeypatch.setenv(env_name, "1")
    for obj in (srv, cap):
        if hasattr(obj, "effort_reject_fallback_enabled"):
            cur = getattr(obj, "effort_reject_fallback_enabled")
            value = (lambda *a, **k: True) if callable(cur) else True
            monkeypatch.setattr(obj, "effort_reject_fallback_enabled", value)


def _spy_log_fields(monkeypatch, srv) -> list[tuple]:
    events: list[tuple] = []
    cap_obj = getattr(srv, "_effort_cap", None)
    orig = getattr(cap_obj, "log_fields", None)
    if orig is None:
        return events

    def wrapper(*args, **kwargs):
        events.append((args, kwargs, out := orig(*args, **kwargs)))
        return out

    monkeypatch.setattr(cap_obj, "log_fields", wrapper)
    return events


def test_core_outcome_unsupported_degrades() -> None:
    mod = importlib.import_module("core.effort_outcome")
    out = mod.build_effort_outcome("high", logical="high", source="request", cli_supported=False)
    assert (out.effective, out.stripped, out.degraded) == ("off", True, True)
    assert out.reason == "capability_effort_unsupported"


def test_core_outcome_supported_and_off_no_degradation() -> None:
    mod = importlib.import_module("core.effort_outcome")
    sup = mod.build_effort_outcome("high", logical="high", source="request", cli_supported=True)
    off = mod.build_effort_outcome("off", logical="off", source="request", cli_supported=False)
    assert (sup.effective, sup.stripped, sup.degraded) == ("high", False, False)
    assert (off.stripped, off.degraded) == (False, False)


def test_core_outcome_wire_headers_and_sanitization() -> None:
    mod = importlib.import_module("core.effort_outcome")
    out = mod.build_effort_outcome("high", logical="high", source="request", cli_supported=False)
    headers = mod.wire_headers(out)
    keys = ("X-Effort-Requested", "X-Effort-Effective", "X-Effort-Degraded", "X-Effort-Stripped")
    assert all(k in headers for k in keys)
    assert (headers["X-Effort-Requested"], headers["X-Effort-Effective"]) == ("high", "off")
    dirty = mod.build_effort_outcome("hi\r\nX: y", logical="off", source="request", cli_supported=False)
    dirty_headers = mod.wire_headers(dirty)
    assert dirty_headers["X-Effort-Requested"] == "invalid"
    assert all("\r" not in v and "\n" not in v for v in dirty_headers.values())


def test_core_outcome_log_suffix_fields() -> None:
    mod = importlib.import_module("core.effort_outcome")
    out = mod.build_effort_outcome("high", logical="high", source="request", cli_supported=False)
    suffix = mod.log_suffix(out)
    assert isinstance(suffix, str)
    assert all(f in suffix for f in ("effort_requested", "effort_stripped", "effort_degraded"))


def test_capability_fleet_flash_effort_supported_false() -> None:
    cap = importlib.import_module("agy_runtime.effort_capability")
    assert _SYNTH_EFFORTLESS["effort_supported"] is False
    assert _SYNTH_EFFORTLESS["efforts"] == ["low", "medium", "high"]
    assert cap.declared_support(_SYNTH_EFFORTLESS) is False


def test_capability_cli_effort_and_args() -> None:
    cap = importlib.import_module("agy_runtime.effort_capability")
    models = _load_fleet_models()
    flash, (_, argon) = _SYNTH_EFFORTLESS, _pick_supported_model(models)
    for level in ("low", "medium", "high"):
        assert cap.cli_effort(flash, level) == "off"
        resolved = cap.resolve_request(level, flash)
        outcome = resolved[0] if isinstance(resolved, tuple) else resolved
        assert getattr(outcome, "outcome", outcome).effective == "off"
    assert cap.effort_cli_args("off") == []
    assert cap.cli_effort(argon, "high") == "high"
    assert cap.declared_support({}) is True


def test_capability_resolve_request_rejects_xhigh_and_off_for_flash() -> None:
    cap = importlib.import_module("agy_runtime.effort_capability")
    flash = _SYNTH_EFFORTLESS
    assert "unsupported_reasoning_effort" in _expect_400(cap.resolve_request, "xhigh", flash)
    _expect_400(cap.resolve_request, "off", flash)


def test_capability_response_headers_loopback_only() -> None:
    cap = importlib.import_module("agy_runtime.effort_capability")
    out_mod = importlib.import_module("core.effort_outcome")
    outcome = out_mod.build_effort_outcome("high", logical="high", source="request", cli_supported=False)
    for addr in ("127.0.0.1", "::1"):
        hdrs = cap.response_headers(outcome, addr)
        assert len(hdrs) == 4 and all(k.startswith("X-Effort-") for k in hdrs)
    assert cap.response_headers(outcome, "203.0.113.10") == {}


def test_wiring_catalog_carries_effort_supported() -> None:
    srv = _import_server_mod()
    (fleet := json.loads((AGY_BRIDGE_DIR / "fleet.json").read_text(encoding="utf-8")))["models"].append({**fleet["models"][0], **_SYNTH_EFFORTLESS})
    assert _find_catalog_entry(srv._build_catalog(fleet), "synthetic-effortless")["effort_supported"] is False


def _install_launcher(monkeypatch, srv, tmp_path, reject=False):
    launcher, record = tmp_path / "launcher.sh", tmp_path / "launcher.calls"
    script = f'#!/bin/sh\nprintf "%s\\n" "$*" >> {str(record)!r}\n'
    if reject:
        script += (
            'case " $* " in *" --effort "*)\n'
            'printf "%s\\n" "--effort is not supported for model" >&2; exit 2;; esac\n'
        )
    launcher.write_text(script + 'printf "%s\\n" "ok"\n', encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setattr(srv, "LAUNCHER", str(launcher))
    monkeypatch.setattr(srv, "_launch_env", lambda **_kw: dict(PATH=os.environ["PATH"], HOME=str(tmp_path)))
    monkeypatch.setattr(srv, "WORKSPACE", tmp_path / "ws")
    return record


def test_wiring_single_short_apply_request_effort_facade() -> None:
    src = (AGY_BRIDGE_DIR / "server.py").read_text(encoding="utf-8")
    calls = _find_attr_calls(ast.parse(src), "_effort_cap", "apply_request_effort")
    assert len(calls) == 1
    assert (calls[0].end_lineno - calls[0].lineno + 1) <= 5
    assert src.count("_effort_cap.apply_request_effort(") == 1


def test_wiring_run_flash_omits_effort_flag(monkeypatch, tmp_path) -> None:
    srv = _import_server_mod()
    record = _install_launcher(monkeypatch, srv, tmp_path)
    monkeypatch.setitem(srv.FLEET["models"], "synthetic-effortless", _SYNTH_EFFORTLESS)
    _call_run(srv, "hi", "synthetic-effortless", "high", tmp_path)
    rec = record.read_text(encoding="utf-8").splitlines()
    assert len(rec) == 1
    assert "--effort" not in rec[0].split()


def test_wiring_exec_log_calls_log_fields() -> None:
    src = (AGY_BRIDGE_DIR / "server.py").read_text(encoding="utf-8")
    calls = _find_attr_calls(ast.parse(src), "_effort_cap", "log_fields")
    assert len(calls) >= 1
    assert re.search(r"_effort_cap\.log_fields\s*\(", src) is not None


def test_fallback_retries_without_effort_and_logs_degraded(monkeypatch, tmp_path, caplog) -> None:
    srv, cap = _import_server_mod(), importlib.import_module("agy_runtime.effort_capability")
    fallback = importlib.import_module("agy_runtime.effort_reject_fallback")
    monkeypatch.setattr(fallback, "_REJECTED_PAIRS", fallback.OrderedDict())
    model_id, _ = _pick_supported_model(_load_fleet_models())
    _enable_reject_fallback(monkeypatch, srv, cap)
    record = _install_launcher(monkeypatch, srv, tmp_path, reject=True)
    rejection = {"state": "agy_error", "err": "--effort is not supported for model"}
    with caplog.at_level(logging.DEBUG):
        first = _call_run(srv, "hi", model_id, "high", tmp_path)
        assert first.proc.returncode == 2
        assert len(record.read_text(encoding="utf-8").splitlines()) == 1
        assert fallback.should_fallback_effortless(rejection, "high", already_retried=False)
        assert not fallback.should_fallback_effortless(rejection, "high", already_retried=True)
        fallback.record_effort_rejection(model_id, "high")
        eff, _src = fallback.resolve_effort_with_fallback(model_id, "high", "request")
        tel = fallback.build_effort_telemetry("high", eff, _src)
        assert tel["effort_degraded"] is True
        assert "effort_degraded=1" in cap.log_fields({"effort_telemetry": tel})
        assert (eff, _src) == ("off", "effort_reject_fallback")
        res = _call_run(srv, "hi", model_id, eff, tmp_path)
        assert res.proc.returncode == 0
    rec = record.read_text(encoding="utf-8").splitlines()
    assert len(rec) == 2
    assert "--effort" in rec[0].split()
    assert "--effort" not in rec[1].split()


def test_fallback_disabled_by_default(monkeypatch, tmp_path) -> None:
    for env_name in _FALLBACK_ENVS:
        monkeypatch.delenv(env_name, raising=False)
    srv = _import_server_mod()
    fallback = importlib.import_module("agy_runtime.effort_reject_fallback")
    monkeypatch.setattr(fallback, "_REJECTED_PAIRS", fallback.OrderedDict())
    monkeypatch.setattr(fallback, "read_bool_setting", lambda key, env, default, **kw: default)
    model_id, _ = _pick_supported_model(_load_fleet_models())
    record = _install_launcher(monkeypatch, srv, tmp_path, reject=True)
    rejection = {"state": "agy_error", "err": "--effort is not supported for model"}
    assert not fallback.is_effort_reject_fallback_enabled()
    assert not fallback.should_fallback_effortless(rejection, "high", already_retried=False)
    fallback.record_effort_rejection(model_id, "high")
    assert fallback.resolve_effort_with_fallback(model_id, "high", "request") == ("high", "request")
    run = _call_run(srv, "hi", model_id, "high", tmp_path)
    assert run.proc.returncode == 2
    rec = record.read_text(encoding="utf-8").splitlines()
    assert len(rec) == 1
    assert "--effort" in rec[0].split()


def test_dynamic_default_and_request_override(tmp_path: Path) -> None:
    (cfg_bad := tmp_path / "b.json").write_text('{"default_efforts": ["x"], "default_effort": "low"}', encoding="utf-8")
    assert (cap := importlib.import_module("agy_runtime.effort_capability"))._dynamic_default(cfg_bad, "m1") == "low"
    (cfg_hi := tmp_path / "h.json").write_text('{"default_efforts": {"m1": "high"}}', encoding="utf-8")
    item = {"efforts": ["low", "high"], "default_effort": "low"}
    assert cap.apply_request_effort({"reasoning_effort": "low"}, "m1", item, cfg_hi) == ("low", "request", None)
    assert cap.apply_request_effort({}, "m1", item, tmp_path / "missing.json") == ("low", "default", None)
