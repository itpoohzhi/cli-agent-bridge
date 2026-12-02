"""FS-синхронизация изолированного claude-home: nofollow-чтение и атомарная запись 0600."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

CLAUDE_CREDENTIAL_FILES = (".credentials.json", "credentials.json", "auth.json")
_READ_CHUNK_BYTES = 65536
@dataclass(frozen=True)
class HomeSyncSpec:
    """Спецификация синхронизации: пути, CA-файлы и опциональные фильтры/сериализатор."""
    claude_home: Path
    real_home: Path
    workspace_dir: Path | None = None
    ca_files: tuple[str, ...] = ()
    filter_state_fn: Callable[[dict], dict] | None = None
    filter_settings_fn: Callable[[dict], dict] | None = None
    serialize_fn: Callable[[dict], bytes] | None = None
    use_cache: bool = True
class ClaudeHomeSync:
    """Единственный владелец блокировки и флага инициализации claude-home."""
    def __init__(self) -> None:
        """Создаёт приватную блокировку и сбрасывает флаг инициализации."""
        self._lock = threading.Lock()
        self._initialized_keys: set[tuple[Path, Path]] = set()
    def reset_for_tests(self) -> None:
        """Сбрасывает кеш инициализации (только для тестов)."""
        with self._lock:
            self._initialized_keys.clear()
    def read_regular_nofollow(self, path: Path) -> bytes | None:
        """Читает строго regular file через O_NOFOLLOW; symlink/ошибка -> None (0 TOCTOU)."""
        try:
            fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            return b"".join(iter(lambda: os.read(fd, _READ_CHUNK_BYTES), b""))
        except OSError:
            return None
        finally:
            os.close(fd)
    def write_atomic_0600(self, dest: Path, body: bytes) -> None:
        """Атомарная запись через tmp с fchmod 0600 до записи (0 окна world-readable)."""
        with contextlib.suppress(OSError):
            st = os.lstat(dest)
            same = stat.S_ISREG(st.st_mode) and (st.st_mode & 0o777) == 0o600
            if same and self.read_regular_nofollow(dest) == body:
                return
        fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp_")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(body)
                fh.flush()
                os.fsync(fd)
            os.replace(tmp, dest)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
    def read_json_dict(self, path: Path) -> dict | None:
        """JSON-словарь из regular file; иначе None."""
        try:
            data = json.loads(self.read_regular_nofollow(path) or b"")
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    def _serialize(self, spec: HomeSyncSpec, data: dict) -> bytes:
        """Сериализация: пользовательская функция либо компактный JSON."""
        if spec.serialize_fn is not None:
            return spec.serialize_fn(data)
        return json.dumps(data, ensure_ascii=False).encode("utf-8")
    def _copy_state(self, spec: HomeSyncSpec, claude_dir: Path) -> None:
        """Копирует .claude.json с фильтрацией из .claude либо корня реального home."""
        for src in (spec.real_home / ".claude" / ".claude.json", spec.real_home / ".claude.json"):
            state = self.read_json_dict(src)
            if state is None:
                continue
            if spec.filter_state_fn is not None:
                state = spec.filter_state_fn(state)
            self.write_atomic_0600(claude_dir / ".claude.json", self._serialize(spec, state))
            return
    def sync_claude_home_files(self, spec: HomeSyncSpec) -> None:
        """Создаёт claude_dir 0700 и копирует CA-файлы, credentials и .claude.json."""
        claude_dir = spec.claude_home / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(claude_dir, 0o700)
        for name in spec.ca_files + CLAUDE_CREDENTIAL_FILES:
            body = self.read_regular_nofollow(spec.real_home / ".claude" / name)
            if body is not None:
                self.write_atomic_0600(claude_dir / name, body)
        self._copy_state(spec, claude_dir)
    def prepare_claude_home(self, spec: HomeSyncSpec) -> Path:
        """Полная подготовка home строго под блокировкой; повторные вызовы кешируются."""
        claude_dir = spec.claude_home / ".claude"
        key = (spec.claude_home, spec.real_home)
        with self._lock:
            if spec.use_cache and key in self._initialized_keys and claude_dir.is_dir():
                return spec.claude_home
            self.sync_claude_home_files(spec)
            raw = self.read_json_dict(spec.real_home / ".claude" / "settings.json")
            data = raw if raw is not None else {}
            if spec.filter_settings_fn is not None:
                data = spec.filter_settings_fn(data)
            self.write_atomic_0600(claude_dir / "settings.json", self._serialize(spec, data))
            if spec.use_cache:
                self._initialized_keys.add(key)
            return spec.claude_home

DEFAULT_HOME_SYNC = ClaudeHomeSync()
def prepare_claude_home(spec: HomeSyncSpec) -> Path:
    """Модульная обёртка над общим синглтоном DEFAULT_HOME_SYNC."""
    return DEFAULT_HOME_SYNC.prepare_claude_home(spec)
