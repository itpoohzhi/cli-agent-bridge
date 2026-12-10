"""Lazy registry discovery; registry I/O never runs under runtime state locks."""
# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from types import MappingProxyType
from typing import Any

from core.sq_probe_contract import ProbeBackendAdapter
from core.sq_probe_dispatch import ProbeDispatcher
from core.sq_probe_gigachat import GigaChatProbeAdapter
from core.sq_probe_http import PassthroughProbeAdapter
from core.sq_probe_runner import IsolatedStdioProbeRunner
from core.sq_probe_senders import ConfiguredHttpProbeSender
from core.sq_probe_stdio import StdioProbeAdapter


@dataclass(frozen=True, slots=True)
class ProbeBinding:
    """Keep registry ID, semantic kind, and physical executor distinct."""

    transport_id: str
    backend_kind: str
    source: Any
    adapter: ProbeBackendAdapter
    executor: ConfiguredHttpProbeSender | IsolatedStdioProbeRunner


def facade_quota_cache_path(
    adapters: tuple[Any, ...], explicit_path: str | Path | None = None
) -> Path | None:
    """An explicit isolated path wins; facade hosts must agree on one cache."""
    if explicit_path is not None:
        return Path(explicit_path)
    hosts = {
        id(adapter.host): adapter.host
        for adapter in adapters
        if getattr(adapter, "host", None) is not None
    }
    if not hosts:
        return None
    if len(hosts) != 1:
        raise ValueError("sq_probe_ambiguous_registry_host")
    host = next(iter(hosts.values()))
    cache = getattr(host, "_QUOTA_CB_CACHE", None)
    path = getattr(cache, "path", None)
    if not isinstance(path, (str, Path)):
        raise ValueError("sq_probe_facade_cache_path_unavailable")
    return Path(path)


class ProbeRegistryWiring:
    """Refresh on the cold path before runtime locking and probe scheduling.

    invalidate_transport removes queued intents and invalidates in-flight results
    for a removed/replaced ID. The runtime owns those state changes. Callbacks
    may acquire its lock; registry discovery and readiness must remain outside it.
    """

    def __init__(
        self,
        backend_getter: Callable[[], Any],
        dispatcher: ProbeDispatcher,
        invalidate_transport: Callable[[str], None],
        *,
        register_transport: Callable[[str, str, ProbeBackendAdapter], None]
        | None = None,
        cache_path: str | Path | None = None,
    ) -> None:
        self._backend_getter = backend_getter
        self._dispatcher = dispatcher
        self._invalidate = invalidate_transport
        self._register = register_transport
        self._explicit_cache_path = cache_path
        self._bindings: dict[str, ProbeBinding] = {}
        self._lock = RLock()
        self.cache_path: Path | None = (
            Path(cache_path) if cache_path is not None else None
        )

    @property
    def bindings(self) -> Mapping[str, ProbeBinding]:
        """Immutable snapshot, safe for callers to retain between refreshes."""
        with self._lock:
            return MappingProxyType(dict(self._bindings))

    @staticmethod
    def _binding(source: Any) -> ProbeBinding | None:
        kind, transport_id = source.kind, source.id
        if kind in ("passthrough", "gigachat_gopro_openai"):
            executor = ConfiguredHttpProbeSender(source)
            adapter = (
                PassthroughProbeAdapter(executor)
                if kind == "passthrough"
                else GigaChatProbeAdapter(executor)
            )
        elif kind == "stdio_resident":
            executor = IsolatedStdioProbeRunner(source)
            adapter = StdioProbeAdapter(executor)
        else:
            return None
        return ProbeBinding(transport_id, kind, source, adapter, executor)

    def refresh(self) -> Mapping[str, ProbeBinding]:
        """Discover first, then replace bindings and cancel stale work."""
        registry = self._backend_getter()
        sources = tuple(registry.adapters()) if registry is not None else ()
        discovered = {source.id: source for source in sources}
        if len(discovered) != len(sources):
            raise ValueError("sq_probe_duplicate_transport_id")
        path = facade_quota_cache_path(sources, self._explicit_cache_path)
        with self._lock:
            for transport_id, binding in tuple(self._bindings.items()):
                current = discovered.get(transport_id)
                if current is binding.source and current.kind == binding.backend_kind:
                    continue
                binding.executor.close()
                self._dispatcher.unregister(transport_id)
                self._invalidate(transport_id)
                del self._bindings[transport_id]
            for transport_id, source in discovered.items():
                if transport_id in self._bindings:
                    continue
                binding = self._binding(source)
                if binding is None:
                    continue
                self._dispatcher.register(transport_id, binding.adapter)
                if self._register is not None:
                    self._register(transport_id, binding.backend_kind, binding.adapter)
                self._bindings[transport_id] = binding
            self.cache_path = path
            return MappingProxyType(dict(self._bindings))

    def close(self) -> None:
        """Cancel only resources owned by these probe bindings."""
        with self._lock:
            for transport_id, binding in tuple(self._bindings.items()):
                binding.executor.close()
                self._dispatcher.unregister(transport_id)
                self._invalidate(transport_id)
                del self._bindings[transport_id]
