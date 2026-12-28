"""Локальный файловый кэш графа с ключом по содержимому исходников."""

from __future__ import annotations

import math
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from .cache_store import (
    CacheLimits,
    _Inputs,
    _json_bytes,
    _load,
    _locked_directory,
    _store,
)
from .graph import DependencyGraph
from .io_safe import capture_sources, list_tracked_files
from .models import GraphHooks

try:
    import fcntl
except ImportError:
    fcntl = None

__all__ = [
    "RULES_VERSION", "CacheConfig", "CacheLimits", "CacheResult",
    "compute_input_digest", "get_cached_graph", "load_cached_graph",
]

RULES_VERSION = "dep-graph-core/v2"
_INVALID_ENTRY = (ValueError, TypeError, LookupError, AttributeError, RecursionError, OverflowError)
_DEFAULT_LIMITS = CacheLimits()
_DEFAULT_HOOKS = GraphHooks()


@dataclass(frozen=True)
class CacheConfig:
    """Для разных правил построения рёбер используйте разные метки адаптера."""

    limits: CacheLimits = _DEFAULT_LIMITS
    adapter_tag: str = "default"
    hooks: GraphHooks = _DEFAULT_HOOKS


_DEFAULT_CONFIG = CacheConfig()


@dataclass(frozen=True)
class CacheResult:
    """Граф и результат обращения к кэшу."""

    status: Literal["hit", "miss", "disabled"]
    reason: str
    graph: DependencyGraph
    cache_key: str
    elapsed_ms: float


def _input_digest(sources: Mapping[str, bytes]) -> str:
    fingerprints = [(rel, sha256(sources[rel]).hexdigest()) for rel in sorted(sources)]
    return sha256(_json_bytes(fingerprints)).hexdigest()


def compute_input_digest(repo: Path, py_files: Sequence[str]) -> str:
    """Хэш путей и содержимого всех доступных обычных Python-файлов."""
    return _input_digest(capture_sources(repo.resolve(), py_files).sources)


def _capture(root: Path, tracked: Sequence[str], adapter_tag: str) -> _Inputs:
    snapshot = capture_sources(root, tracked)
    key = sha256(_json_bytes((
        RULES_VERSION, sys.version_info[:2], adapter_tag, tracked,
        _input_digest(snapshot.sources), [asdict(failure) for failure in snapshot.failures],
    )))
    return _Inputs(root, tracked, snapshot, key.hexdigest())


def _get_or_build(
    directory: int, inputs: _Inputs, config: CacheConfig, started: float,
) -> CacheResult:
    try:
        graph = _load(directory, inputs, config.limits, config.hooks)
    except FileNotFoundError:
        reason = "entry missing"
    except OSError as exc:
        reason = f"cache read error ({type(exc).__name__})"
    except _INVALID_ENTRY as exc:
        reason = f"invalid cache entry ({exc})"
    else:
        return CacheResult("hit", "entry found", graph, inputs.key, (time.perf_counter() - started) * 1000)

    graph = DependencyGraph(inputs.repo, inputs.tracked, config.hooks, snapshot=inputs.snapshot)
    if failure := _store(directory, inputs.key, graph, config.limits):
        reason = f"{reason}, {failure}"
    return CacheResult("miss", reason, graph, inputs.key, (time.perf_counter() - started) * 1000)


def _disabled_reason(cache_dir: str | Path | None, limits: CacheLimits) -> str:
    if cache_dir is None:
        return "no cache directory"
    if fcntl is None:
        return "locking_unavailable"
    quotas = (limits.max_entries, limits.max_entry_bytes, limits.max_total_bytes)
    try:
        valid_ttl = math.isfinite(limits.ttl_s) and limits.ttl_s >= 0
    except (TypeError, ValueError, OverflowError):
        valid_ttl = False
    if not valid_ttl or any(type(quota) is not int or quota < 0 for quota in quotas):
        return "invalid_limits"
    if limits.ttl_s == 0:
        return "ttl_disabled"
    return "quota_disabled" if not all(quotas) else ""


def load_cached_graph(
    repo: str | Path, *, cache_dir: str | Path | None, tracked_files: Sequence[str] | None = None,
    config: CacheConfig = _DEFAULT_CONFIG,
) -> CacheResult:
    """Получить граф рабочего дерева из кэша или построить его заново."""
    started = time.perf_counter()
    root = Path(repo).resolve()
    tracked = tuple(list_tracked_files(root) if tracked_files is None else tracked_files)
    if reason := _disabled_reason(cache_dir, config.limits):
        graph = DependencyGraph(root, tracked, config.hooks)
        return CacheResult("disabled", reason, graph, "", (time.perf_counter() - started) * 1000)
    assert cache_dir is not None
    inputs = _capture(root, tracked, config.adapter_tag)
    try:
        with _locked_directory(Path(cache_dir), fcntl) as directory:
            return _get_or_build(directory, inputs, config, started)
    except OSError as exc:
        graph = DependencyGraph(root, tracked, config.hooks, snapshot=inputs.snapshot)
        reason = f"cache directory error ({exc.strerror or str(exc)})"
    return CacheResult("miss", reason, graph, inputs.key, (time.perf_counter() - started) * 1000)


def get_cached_graph(
    repo: str | Path, *, cache_dir: str | Path | None, tracked_files: Sequence[str] | None = None,
    limits: CacheLimits = _DEFAULT_LIMITS, adapter_tag: str = "default",
) -> CacheResult:
    """Совместимый интерфейс для графа со стандартными правилами."""
    return load_cached_graph(
        repo, cache_dir=cache_dir, tracked_files=tracked_files, config=CacheConfig(limits, adapter_tag)
    )
