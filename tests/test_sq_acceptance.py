"""W25: сквозная приёмка карантина bridge/skils с полной изоляцией файлов."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import ModuleType
from typing import Protocol, cast

import pytest

from core.sq_cache_lock import LockedCacheMirror
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_probe_contract import ProbeTarget
from core.sq_types import HealthState, Outcome, PairKey, ProbeResult
from sq_test_support import SqPaths, sq_isolation as sq_isolation

_BRIDGE = Path(__file__).resolve().parents[1]
_SKILS = Path("/Users/aazhiry1/tmp/skils/feat-no-ticket-sliding-quarantine--sq")
_SKILS = Path(os.environ.get("SKILS_ROOT") or (
    _SKILS if _SKILS.exists() else Path.home() / "work/ai_harness/skils"
))
_PANEL = _SKILS / "panel-backends/scripts"
_GATE = _SKILS / "ai-sdlc/universal/teamlead-gate/scripts"
_LIVE_CACHE = Path("/tmp/cli-agent-bridge-429-cache.json")
_MODEL = "claude-sonnet-5-5"


class _Blocks(Protocol):
    """Минимальный контракт чистого справочника алиасов."""

    _TRANSPORTS: Mapping[str, str]


class _Selector(Protocol):
    """Контракт выбора блокировок из изолированного кэша."""

    def cache_evidence(self, now: float) -> list[str]: ...

    def blocked_names(self, slot: str, slots: dict[str, object], text: str,
                      *, require_transport: bool = False) -> list[str]: ...


class _HttpFailure(Protocol):
    """Контракт статусной политики запрета CLI-фолбэка."""

    def no_cli_fallback(self, exc: Exception | int, response_body: str = "") -> bool: ...


def _load(path: Path) -> ModuleType:
    """Загружает исходник указанного checkout без изменения sys.path."""
    spec = importlib.util.spec_from_file_location(f"w25_{path.stem}", path)
    assert spec is not None and spec.loader is not None, path
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _live_stat() -> tuple[int, int, int, int] | None:
    """Читает только метаданные рабочего кэша, не создавая файл."""
    try:
        value = _LIVE_CACHE.stat()
    except FileNotFoundError:
        return None
    return value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sq_isolation: SqPaths) -> Iterator[None]:
    """Каждый тест получает свои пути, окружение и модули внешнего селектора."""
    before = _live_stat()
    modules = {key: value for key, value in sys.modules.items() if key.startswith("pol_")}
    for key in modules:
        monkeypatch.delitem(sys.modules, key)
    try:
        yield
    finally:
        for key in tuple(sys.modules):
            if key.startswith("pol_") and key not in modules:
                del sys.modules[key]
        assert _live_stat() == before, "Тест изменил рабочий кэш"


class _SuccessProbe:
    """Детерминированная активная проба без сети и CLI."""

    def __init__(self) -> None:
        """Создаёт независимый журнал физических проб."""
        self.results: list[ProbeResult] = []

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Возвращает успех текущей пары и эпохи через настоящий диспетчер."""
        result = ProbeResult(target.pair, target.epoch, Outcome.SUCCESS, now_s)
        self.results.append(result)
        return result


def _runtime(tmp_path: Path) -> SlidingQuarantineRuntime:
    """Включает SQ через JSON и использует пути окружения для зеркала и настроек."""
    (tmp_path / "dynamic.json").write_text(json.dumps({
        "BRIDGE_SLIDING_QUARANTINE_ENABLED": True,
        "sliding_quarantine": {"probe_interval_s": 0.0,
                               "quarantine_ttl_s": 300.0},
    }), encoding="utf-8")
    runtime = SlidingQuarantineRuntime(
        checkpoint_path=tmp_path / "checkpoint.json",
    )
    assert runtime.is_enabled()
    assert runtime.mirror.cache_path == tmp_path / "quota.json"
    return runtime


def _selected(selector: _Selector, now: float) -> set[str]:
    """Разбирает только настоящий quota.json без заметок и файлов владельца."""
    slots: dict[str, object] = {_MODEL: {"transports": [
        {"transport": "claude-p", "model_id": _MODEL},
        {"transport": "codex", "model_id": _MODEL},
    ]}}
    return {transport for text in selector.cache_evidence(now)
            for transport in selector.blocked_names(
                _MODEL, slots, text, require_transport=True,
            )}


@pytest.mark.skipif(
    not (_PANEL / "model_blocks_ssot.py").is_file()
    or not (_GATE / "sq_http_failure.py").is_file(),
    reason="external skils repo unavailable in CI",
)
@pytest.mark.parametrize("transport", ["claude-p", "claude-p-bridge-http"])
def test_cross_repo_quarantine_and_probe_recovery(tmp_path: Path, transport: str) -> None:
    """Блок появляется в skils и снимается успешной пробой до истечения TTL."""
    blocks = cast(_Blocks, cast(object, _load(_PANEL / "model_blocks_ssot.py")))
    selector = cast(_Selector, cast(object, _load(_GATE / "select_transport_blocks.py")))
    assert blocks._TRANSPORTS[transport] == "claude-p"
    runtime, probe = _runtime(tmp_path), _SuccessProbe()
    runtime.register_transport(transport, "other", probe)
    pair, now = PairKey(_MODEL, transport), time.time()
    mirror = LockedCacheMirror(tmp_path / "quota.json")
    assert mirror.read_active(now) == {}
    assert _selected(selector, now) == set()
    for outcome in (Outcome.SUCCESS, Outcome.FAIL_429, Outcome.SUCCESS, Outcome.FAIL_429):
        runtime.record_outcome(pair, outcome, now)
    assert runtime.decide_route(_MODEL, transport, now).allow
    assert mirror.read_active(now) == {}
    later = now + 300.0
    for outcome in (Outcome.SUCCESS, Outcome.FAIL_429, Outcome.SUCCESS):
        runtime.record_outcome(pair, outcome, later)
    assert runtime.decide_route(_MODEL, transport, later).allow
    assert mirror.read_active(later) == {}
    runtime.record_outcome(pair, Outcome.FAIL_429, later)
    key = f"{_MODEL}@{transport}"
    entry = mirror.read_active(later)[key]
    assert entry["reason"] == "sliding_quarantine"
    assert cast(float, entry["expires_at"]) > later + 1
    assert not runtime.decide_route(_MODEL, transport, later).allow
    assert _selected(selector, later) == {"claude-p"}
    assert runtime.tick(later + 1) == 1
    assert probe.results == [ProbeResult(pair, runtime.epoch_owner.epoch, Outcome.SUCCESS, later + 1)]
    assert runtime.owner.snapshot(pair) is not None
    decision = runtime.decide_route(_MODEL, transport, later + 1)
    assert decision.allow and decision.state is HealthState.LIVE
    assert mirror.read_active(later + 1) == {}
    raw = cast(dict[str, object], json.loads((tmp_path / "quota.json").read_text()))
    assert key not in raw
    assert _selected(selector, later + 1) == set()


@pytest.mark.skipif(
    not (_PANEL / "model_blocks_ssot.py").is_file()
    or not (_GATE / "sq_http_failure.py").is_file(),
    reason="external skils repo unavailable in CI",
)
@pytest.mark.parametrize(("status", "body", "expected"), [
    (429, '{"error":{"type":"model_penalized"}}', True),
    (503, '{"error":{"type":"model_penalized"}}', True),
    (200, "quota exhausted: weekly limit rate_limit_error", False),
    (200, "model_penalized model_limit_blocked quota 429 503", False),
    (503, "quota exhausted: weekly limit", False),
])
def test_http_fallback_uses_status(status: int, body: str, expected: bool) -> None:
    """HTTP 200 не блокируется по словам о квоте или именам ошибок."""
    api = cast(_HttpFailure, cast(object, _load(_GATE / "sq_http_failure.py")))
    assert api.no_cli_fallback(status, body) is expected


def test_default_disabled_without_config_or_env(tmp_path: Path) -> None:
    """Отсутствующие файл и переменная оставляют карантин выключенным."""
    assert not (tmp_path / "dynamic.json").exists()
    assert "BRIDGE_SLIDING_QUARANTINE_ENABLED" not in os.environ
    assert not SlidingQuarantineConfigAdapter().current().enabled
    runtime = SlidingQuarantineRuntime(checkpoint_path=tmp_path / "checkpoint.json")
    pair = PairKey(_MODEL, "claude-p")
    runtime.record_outcome(pair, Outcome.FAIL_429)
    decision = runtime.decide_route(pair.model_id, pair.transport_id)
    assert decision.allow and decision.reason == "disabled"
    assert not (tmp_path / "quota.json").exists()
    assert not (tmp_path / "checkpoint.json").exists()


def test_sq_modules_fit_line_budget() -> None:
    """Все модули и тесты SQ, включая приёмку, укладываются в 300 строк."""
    files = sorted((_BRIDGE / "core").glob("sq_*.py"))
    files += sorted((_BRIDGE / "tests").glob("test_sq_*.py"))
    assert files and Path(__file__).resolve() in files
    oversized = {str(path.relative_to(_BRIDGE)): len(path.read_text().splitlines())
                 for path in files if len(path.read_text().splitlines()) > 300}
    assert oversized == {}


def test_transition_has_no_environment_or_transport_dependencies() -> None:
    """AST автомата не содержит доступа к окружению и запрещённых импортов."""
    tree = ast.parse((_BRIDGE / "core/sq_transition.py").read_text())
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append(node.module or "")
    assert not {name for name in imports if name.split(".")[0] in {
        "os", "subprocess", "server",
    }}
    assert not any(isinstance(node, ast.Attribute) and node.attr == "environ"
                   for node in ast.walk(tree))
