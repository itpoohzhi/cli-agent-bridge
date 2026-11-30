"""Config-слой owner-salt (W1-06, REQ-009/AD-006): env -> secret-file -> ephemeral CSPRNG.

Приоритет источников:
1. ``BRIDGE_TURN_OWNER_SALT`` — значение из окружения (source ``env``);
2. ``BRIDGE_TURN_OWNER_SALT_FILE`` — secret-file вне репозитория (source ``file``); при отсутствии
   файла он атомарно создаётся с правами 0600 и 32 случайными байтами (hex), без гонок между
   потоками/процессами: победитель публикует полностью записанный файл, проигравшие читают его;
3. process-local CSPRNG (source ``process_csprng``) с одноразовым WARNING и только fingerprint.

Инварианты: значение соли нигде не логируется и не попадает в repr/диагностику (только
source + fingerprint); соль не пишется в репозиторий — относительный путь внутри git-репозитория
отклоняется. Модуль листовой: НЕ импортирует ``core.turn_owner_policy`` (тот реэкспортирует отсюда).
Разрешён ``os.environ`` — это config-слой.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

OWNER_SALT_ENV = "BRIDGE_TURN_OWNER_SALT"
OWNER_SALT_FILE_ENV = "BRIDGE_TURN_OWNER_SALT_FILE"
_SALT_FP_PREFIX = b"turn-owner-salt-fp-v1\x00"
_SALT_BYTES = 32
_FILE_MODE = 0o600
_DIR_MODE = 0o700
_GIT_MARKER = ".git"
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OwnerSaltInfo:
    """Server-side salt material with observable non-secret metadata."""

    salt: bytes
    source: str
    salt_fingerprint: str
    salt_len: int
    is_ephemeral: bool

    def __repr__(self) -> str:
        return (
            f"OwnerSaltInfo(source={self.source!r}, "
            f"salt_fingerprint={self.salt_fingerprint!r}, "
            f"salt_len={self.salt_len}, is_ephemeral={self.is_ephemeral})"
        )


_PROCESS_SALT_LOCK = threading.Lock()
_PROCESS_SALT_STATE: list[bytes] = []
_EPHEMERAL_WARNED_FINGERPRINTS: set[str] = set()


def salt_fingerprint(salt: bytes) -> str:
    """Несекретный идентификатор соли: ``sha256(prefix + salt)[:12]``."""
    return hashlib.sha256(_SALT_FP_PREFIX + salt).hexdigest()[:12]


def _get_or_create_process_salt() -> bytes:
    with _PROCESS_SALT_LOCK:
        if not _PROCESS_SALT_STATE:
            _PROCESS_SALT_STATE.append(secrets.token_bytes(_SALT_BYTES))
        return _PROCESS_SALT_STATE[0]


def reset_process_owner_salt_state() -> None:
    """Сбросить process-local ephemeral salt и одноразовое предупреждение (test/restart hook)."""
    with _PROCESS_SALT_LOCK:
        _PROCESS_SALT_STATE.clear()
        _EPHEMERAL_WARNED_FINGERPRINTS.clear()


def _warn_ephemeral_salt_once(fingerprint: str) -> bool:
    """Одноразовый WARNING при ephemeral-fallback (сырая соль не логируется)."""
    with _PROCESS_SALT_LOCK:
        if fingerprint in _EPHEMERAL_WARNED_FINGERPRINTS:
            return False
        _EPHEMERAL_WARNED_FINGERPRINTS.add(fingerprint)
    _LOGGER.warning(
        "turn_owner_salt_ephemeral salt_fingerprint=%s env=%s "
        "detail=configure_%s_or_%s_for_persisted_snapshots_across_restarts_or_workers",
        fingerprint,
        OWNER_SALT_ENV,
        OWNER_SALT_ENV,
        OWNER_SALT_FILE_ENV,
        extra={
            "event": "turn_owner_salt_ephemeral",
            "salt_fingerprint": fingerprint,
            "env": OWNER_SALT_ENV,
            "is_ephemeral": True,
        },
    )
    return True


def _make_info(raw: bytes, source: str, *, is_ephemeral: bool) -> OwnerSaltInfo:
    return OwnerSaltInfo(
        salt=raw,
        source=source,
        salt_fingerprint=salt_fingerprint(raw),
        salt_len=len(raw),
        is_ephemeral=is_ephemeral,
    )


def _inside_git_repo(start: Path) -> bool:
    """Есть ли ``.git`` в ``start`` или любом из его родителей."""
    return any((p / _GIT_MARKER).exists() for p in (start, *start.parents))


def _resolve_salt_path(configured: str) -> Path:
    """Путь secret-file; любой путь (вкл. `..` и симлинки) внутри git-репозитория отклоняется."""
    raw = Path(configured).expanduser()
    cwd = Path.cwd().resolve()
    if not raw.is_absolute() and _inside_git_repo(cwd):
        raise ValueError("relative owner salt file path inside a git repository is rejected")
    resolved = (raw if raw.is_absolute() else cwd / raw).resolve()
    if _inside_git_repo(resolved.parent) or _inside_git_repo(resolved):
        raise ValueError("owner salt file path inside a git repository is rejected")
    return resolved


def _decode_salt_text(text: str) -> bytes:
    """Содержимое файла -> байты соли: hex декодируется, иначе берётся как UTF-8."""
    stripped = text.strip()
    try:
        return bytes.fromhex(stripped)
    except ValueError:
        return stripped.encode("utf-8")


def _read_salt_file(path: Path) -> bytes:
    raw = _decode_salt_text(path.read_text(encoding="utf-8"))
    if not raw:
        raise ValueError("owner salt file is empty")
    return raw


def _publish_new_salt_file(path: Path) -> None:
    """Атомарно создать secret-file: полная запись во временный файл, затем ``os.link``.

    Читатели никогда не видят частично записанное содержимое; при гонке проигравший получает
    ``FileExistsError`` и просто читает файл победителя.
    """
    path.parent.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    fd = os.open(tmp, flags, _FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secrets.token_hex(_SALT_BYTES))
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, path)
    except FileExistsError:
        pass  # проиграли гонку создания — используем файл победителя
    finally:
        tmp.unlink(missing_ok=True)


def _load_file_salt(configured: str) -> OwnerSaltInfo:
    path = _resolve_salt_path(configured)
    if not path.exists():
        _publish_new_salt_file(path)
    return _make_info(_read_salt_file(path), "file", is_ephemeral=False)


def _ephemeral_salt() -> OwnerSaltInfo:
    info = _make_info(_get_or_create_process_salt(), "process_csprng", is_ephemeral=True)
    _warn_ephemeral_salt_once(info.salt_fingerprint)
    return info


def load_owner_salt(environ: Mapping[str, str] | None = None) -> OwnerSaltInfo:
    """Вернуть соль: env -> secret-file -> ephemeral CSPRNG (с одноразовым WARNING)."""
    env = os.environ if environ is None else environ
    configured = str(env.get(OWNER_SALT_ENV, "")).strip()
    if configured:
        return _make_info(configured.encode("utf-8"), "env", is_ephemeral=False)
    file_path = str(env.get(OWNER_SALT_FILE_ENV, "")).strip()
    if file_path:
        return _load_file_salt(file_path)
    return _ephemeral_salt()


def salt_diagnostic(info: OwnerSaltInfo) -> dict[str, str]:
    """Безопасная диагностика: только source и fingerprint (без значения соли)."""
    return {"source": info.source, "salt_fingerprint": info.salt_fingerprint}
