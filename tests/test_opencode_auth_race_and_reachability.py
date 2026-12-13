"""Тесты конкурентной записи auth.json (OPEN-06) и достижимости 7 групп (AC-06)."""

from __future__ import annotations

import ast
import importlib
import json
import stat
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from core.tool_emulation import StreamNormalizer
from core.tool_mode import NormalizerSinks, ToollessTagPolicy, ToolMode, build_mode_spec
from core.tool_tail_contract import parse_object_with_allowed_tail
from core.zero_canon_fs import replace_atomic_0600

REPO_ROOT = Path(__file__).resolve().parents[1]
OC_ZC_MOD = ("bridges/opencode-zen-bridge", "zen_bridge.adapters.zero_canon_runtime")
TRAILING_BRACE_OBJ = '{"items": [{"a": 1}]}}>'
TRAILING_BRACE_CALL = (
    '<tool_call>{"name": "read_file", '
    '"arguments": {"items": [{"path": "a.py"}]}}}></tool_call>'
)
AUTH_PAYLOAD = {"provider": {"api": "dummy-key"}}
FEED_METHODS = (
    "feed_text", "feed_content", "feed_chunk", "feed", "push",
    "process_chunk", "process", "on_content", "on_text",
)


def _load_bridge_module(bridge_dir: str, module_name: str) -> Any:
    """Добавляет директорию бриджа в sys.path и импортирует целевой модуль."""
    bridge_root = str(REPO_ROOT / bridge_dir)
    if bridge_root not in sys.path:
        sys.path.insert(0, bridge_root)
    return importlib.import_module(module_name)


def _setup_opencode_dirs(tmp_path: Path) -> tuple[Path, Path]:
    """Создаёт фикстуру real_home с auth.json и пустую директорию workspace."""
    real_home = tmp_path / "real_home"
    auth_src = real_home / ".local" / "share" / "opencode" / "auth.json"
    auth_src.parent.mkdir(parents=True, exist_ok=True)
    auth_src.write_text(json.dumps(AUTH_PAYLOAD), encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    return real_home, workspace


def _resolve_zc_home(ctx: Any, workspace: Path) -> Path:
    """Извлекает путь zero-canon HOME из контекста или структуры workspace."""
    for attr in ("zc_home", "home", "zero_canon_home"):
        if (val := getattr(ctx, attr, None)) is not None:
            return Path(val)
    env = getattr(ctx, "env", None)
    if isinstance(env, dict) and env.get("HOME"):
        return Path(str(env["HOME"]))
    return next(workspace.rglob("auth.json")).parents[3]


def _collect_ast_info(
    rel_path: str,
) -> tuple[set[str], set[str], set[str], set[str], ast.Module]:
    """Парсит AST файла и собирает модули, импорты, ссылки и dotted-атрибуты."""
    tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), rel_path)
    mods, imps, refs, dotted = set[str](), set[str](), set[str](), set[str]()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
            imps.update(a.asname or a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                mods.add(node.module)
            imps.update(a.name for a in node.names)
            imps.update(a.asname for a in node.names if a.asname)
        elif isinstance(node, ast.Name):
            refs.add(node.id)
        elif isinstance(node, ast.Attribute):
            refs.add(node.attr)
            if isinstance(node.value, ast.Name):
                dotted.add(f"{node.value.id}.{node.attr}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            refs.add(node.name)
    return mods, imps, refs, dotted, tree


def _extract_parsed_dict(result: Any) -> dict[str, Any]:
    """Извлекает словарь из результата парсера (dict, JSON-str, tuple или obj)."""
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        loaded = json.loads(result)
        assert isinstance(loaded, dict)
        return loaded
    if isinstance(result, tuple) and result and isinstance(result[0], dict):
        return result[0]
    for attr in ("value", "obj", "data", "parsed", "payload"):
        if isinstance(cand := getattr(result, attr, None), dict):
            return cand
    raise AssertionError(f"Expected dict-bearing parse result, got {result!r}")


def _drive_normalizer(norm: Any, payload: str) -> None:
    """Подаёт текстовый чанк в StreamNormalizer и завершает разбор потока."""
    for name in FEED_METHODS:
        if callable(fn := getattr(norm, name, None)):
            try:
                fn(payload)
                break
            except TypeError:
                continue
    else:
        norm.feed("content", payload)
    for name in ("finish", "finalize", "flush", "close", "end"):
        if callable(fn := getattr(norm, name, None)):
            try:
                fn()
                return
            except TypeError:
                continue


def _normalize_call_record(item: Any) -> dict[str, Any]:
    """Приводит запись tool call из sink к виду {'name': ..., 'arguments': dict}."""
    if isinstance(item, list) and item:
        item = item[0]
    if isinstance(item, dict):
        fn = item.get("function")
        src = fn if isinstance(fn, dict) else item
        name, raw_args = src.get("name"), src.get("arguments")
    else:
        name, raw_args = getattr(item, "name", None), getattr(item, "arguments", None)
    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
    return {"name": name, "arguments": args}


def test_opencode_auth_json_64_writer_concurrency_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """64 потока атомарно пишут auth.json с правами 0o600 без остаточных .tmp."""
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    prepare = _load_bridge_module(*OC_ZC_MOD).prepare_opencode_zero_canon_dirs
    real_home, workspace = _setup_opencode_dirs(tmp_path)
    barrier = threading.Barrier(64, timeout=15.0)

    def _worker(idx: int) -> Any:
        turn_dir = tmp_path / f"turn-{idx}"
        turn_dir.mkdir(parents=True, exist_ok=True)
        barrier.wait()
        return prepare(workspace, real_home=real_home, turn_cwd=turn_dir)

    with ThreadPoolExecutor(max_workers=64) as pool:
        results = [f.result() for f in [pool.submit(_worker, i) for i in range(64)]]

    assert len(results) == 64
    auth_dir = _resolve_zc_home(results[0], workspace) / ".local" / "share" / "opencode"
    auth_dst = auth_dir / "auth.json"
    assert auth_dst.is_file()
    assert json.loads(auth_dst.read_text(encoding="utf-8")) == AUTH_PAYLOAD
    assert stat.S_IMODE(auth_dst.stat().st_mode) == 0o600
    assert [p.name for p in auth_dir.iterdir() if ".tmp" in p.name] == []


def test_opencode_zero_canon_cleans_forbidden_entries_and_rejects_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Очищает AGENTS.md/.opencode и отклоняет symlink (RuntimeError / OSError)."""
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    prepare = _load_bridge_module(*OC_ZC_MOD).prepare_opencode_zero_canon_dirs
    real_home, workspace = _setup_opencode_dirs(tmp_path)
    turn_dir = tmp_path / "turn-0"
    turn_dir.mkdir()
    ctx = prepare(workspace, real_home=real_home, turn_cwd=turn_dir)
    zc_home = _resolve_zc_home(ctx, workspace)
    (zc_home / "AGENTS.md").write_text("stale", encoding="utf-8")
    (zc_home / ".opencode").mkdir(parents=True, exist_ok=True)
    (zc_home / ".opencode" / "settings.json").write_text("{}", encoding="utf-8")
    prepare(workspace, real_home=real_home, turn_cwd=turn_dir)
    assert not (zc_home / "AGENTS.md").exists() and not (zc_home / ".opencode").exists()

    decoy = tmp_path / "decoy.json"
    decoy.write_text('{"safe": true}', encoding="utf-8")
    auth_dst = zc_home / ".local" / "share" / "opencode" / "auth.json"
    auth_dst.unlink()
    auth_dst.symlink_to(decoy)
    with pytest.raises(OSError):
        replace_atomic_0600(auth_dst, b'{"evil": true}')
    with pytest.raises(OSError):
        prepare(workspace, real_home=real_home, turn_cwd=turn_dir)
    assert decoy.read_text(encoding="utf-8") == '{"safe": true}'

    ws_sym, ext_dir = tmp_path / "ws_sym", tmp_path / "ext_dir"
    ws_sym.mkdir()
    ext_dir.mkdir()
    (ws_sym / "opencode-home-zc").symlink_to(ext_dir)
    with pytest.raises(RuntimeError):
        prepare(ws_sym, real_home=real_home, turn_cwd=turn_dir)


@pytest.mark.parametrize(
    ("rel_path", "req_mod", "req_syms", "req_dotted"),
    [
        ("server.py", "core.tool_emulation",
         {"_parse_tool_call_block", "_normalize_tool_call", "sanitize_tool_call"}, ()),
        ("core/passthrough_response_text.py", "", (), ("StreamNormalizer.for_mode",)),
        ("core/stdio_resident/tool_turn_outcome.py", "", (),
         ("StreamNormalizer.for_mode",)),
        ("bridges/agy-bridge/server.py", "",
         {"StreamNormalizer", "evaluate_tool_turn_settle",
          "build_tool_turn_error_body", "decide_session_commit"}, ()),
        ("bridges/claude-p-bridge/server.py", "", (), ("StreamNormalizer.for_mode",)),
        ("bridges/opencode-zen-bridge/server.py", "core.tool_tail_contract",
         {"_recover_trailing_braces", "parse_object_with_allowed_tail"}, ()),
        ("bridges/opencode-zen-bridge/zen_bridge/adapters/zero_canon_runtime.py",
         "core.zero_canon_fs", {"replace_atomic_0600"}, ()),
    ],
)
def test_ac06_caller_groups_ast_reachability(
    rel_path: str, req_mod: str,
    req_syms: set[str] | tuple[str, ...], req_dotted: tuple[str, ...],
) -> None:
    """Проверяет AST-достижимость и импорты продуктовых вызывающих модулей."""
    mods, imps, refs, dotted, _ = _collect_ast_info(rel_path)
    if req_mod:
        assert req_mod in mods or req_mod.rsplit(".", 1)[-1] in imps
    assert set(req_syms) <= (imps | refs)
    assert set(req_dotted) <= dotted


def test_ac06_muse_and_opencode_body_reachability() -> None:
    """Проверяет muse-bridge (группа 6) и тело _recover_trailing_braces (группа 7)."""
    mp_mods, mp_imps, mp_refs, _, _ = _collect_ast_info(
        "bridges/muse-bridge/muse_runtime/tool_parser.py"
    )
    ms_mods, ms_imps, ms_refs, _, _ = _collect_ast_info("bridges/muse-bridge/server.py")
    assert "core.tool_emulation" in (mp_mods | ms_mods)
    assert {"_loads_tolerant", "_recover_trailing_braces"} <= (
        mp_imps | mp_refs | ms_imps | ms_refs
    )
    assert {"tool_parser", "muse_runtime", "_loads_tolerant",
            "_recover_trailing_braces"} & (ms_imps | ms_refs)
    _, _, _, _, oc_tree = _collect_ast_info("bridges/opencode-zen-bridge/server.py")
    for fn in ast.walk(oc_tree):
        if isinstance(fn, ast.FunctionDef) and fn.name == "_recover_trailing_braces":
            names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            assert "parse_object_with_allowed_tail" in names
            consts = {n.value for n in ast.walk(fn) if isinstance(n, ast.Constant)}
            assert "BRIDGE_TOOL_RESILIENCE_MODE" in consts
            import os as _os
            from typing import Any as _Any
            import pytest as _pytest

            ns: dict[str, _Any] = {"os": _os, "_MAX_EXTRA_BRACES": 16, "Any": _Any}
            ns["_log"] = lambda *_a: None
            mod = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
            exec(compile(mod, "<ast>", "exec"), ns)
            recover = ns["_recover_trailing_braces"]
            with _pytest.MonkeyPatch.context() as mp:
                mp.setenv("BRIDGE_TOOL_RESILIENCE_MODE", "off")
                assert recover('{"a":1}}>', False, True) is None
                assert recover('{"a":1}}', False, True) == {"a": 1}
                mp.delenv("BRIDGE_TOOL_RESILIENCE_MODE", raising=False)
                assert recover('{"a":1}}>', False, True) == {"a": 1}


def test_ac06_runtime_boundaries_recover_trailing_braces() -> None:
    """Реальные runtime-вызовы парсеров и StreamNormalizer восстанавливают ...}]}}>."""
    expected_obj = {"items": [{"a": 1}]}
    tool_emul: Any = importlib.import_module("core.tool_emulation")
    muse = _load_bridge_module("bridges/muse-bridge", "muse_runtime.tool_parser")
    for parser_fn in (
        parse_object_with_allowed_tail, tool_emul._loads_tolerant,
        tool_emul._recover_trailing_braces,
        getattr(muse, "_loads_tolerant", tool_emul._loads_tolerant),
        getattr(muse, "_recover_trailing_braces", tool_emul._recover_trailing_braces),
    ):
        assert _extract_parsed_dict(parser_fn(TRAILING_BRACE_OBJ)) == expected_obj
    content, reasoning, calls = list[Any](), list[Any](), list[Any]()
    sinks = NormalizerSinks(content.append, reasoning.append, calls.append)
    spec = build_mode_spec(ToolMode.EMULATE, ToollessTagPolicy.ERROR)
    norm = StreamNormalizer.for_mode(spec, sinks, strict_live=True)
    _drive_normalizer(norm, TRAILING_BRACE_CALL)
    assert len(calls) == 1
    assert _normalize_call_record(calls[0]) == {
        "name": "read_file", "arguments": {"items": [{"path": "a.py"}]},
    }
