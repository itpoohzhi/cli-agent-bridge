"""Единые транспортные ключи и зеркало активного карантина в quota cache."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol


class QuotaCache(Protocol):
    """Минимальный контракт записи квотного запрета."""

    def record_429(self, model_id: str, ttl_s: float, reason: str) -> None: ...


def canonical_transport(transport: str) -> str:
    """HTTP-маршрут и адаптер используют одну транспортную пару."""
    return transport.removesuffix("-bridge-http")


def cooldown_floor() -> float:
    """Настраиваемая нижняя граница TTL зеркала и legacy Retry-After."""
    return max(0.0, float(os.environ.get("BRIDGE_QUOTA_CACHE_MIN_TTL_S", "60")))


def _record_file_429(path: Path, scope: str, ttl_s: float, reason: str, now: float) -> None:
    """Атомарно обновляет файл квот без загрузки HTTP-фасада."""
    temporary = None
    try:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        entries = {
            k: v for k, v in data.items()
            if isinstance(v, dict) and isinstance(v.get("expires_at"), (int, float))
            and v["expires_at"] > now
        }
        expires = max(entries.get(scope, {}).get("expires_at", 0), now + ttl_s)
        entries[scope] = {"expires_at": expires, "reason": reason}
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", delete=False,
        ) as stream:
            temporary = stream.name
            os.fchmod(stream.fileno(), 0o600)
            json.dump(entries, stream)
        os.replace(temporary, path)
    except (OSError, ValueError):
        pass
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def mirror_quarantine(
    key: str, record: Mapping[str, object] | None, now: float, mode: str,
    cache: QuotaCache | None = None,
) -> None:
    """Зеркалирует только действующий enforcing-карантин, сохраняя изоляцию пути."""
    if mode != "enforcing" or record is None or record.get("state") != "QUARANTINE":
        return
    until = record.get("quarantine_until")
    if not isinstance(until, (int, float)) or until <= now:
        return
    model, transport = key.split("|", 1)
    scope, ttl_s = f"{model}@{canonical_transport(transport)}", max(cooldown_floor(), until - now)
    path = os.environ.get("BRIDGE_QUOTA_CACHE_PATH")
    if cache is None and not path:
        for name in ("__main__", "server"):
            cache = getattr(sys.modules.get(name), "_QUOTA_CB_CACHE", None)
            if cache is not None:
                break
    if cache is not None:
        cache.record_429(scope, ttl_s, "quarantine_v2")
    else:
        _record_file_429(Path(path or "/tmp/cli-agent-bridge-429-cache.json"), scope, ttl_s, "quarantine_v2", now)
