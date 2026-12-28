"""Нормализация серверно-валидированных инлайн-изображений.

MSP v1 получает base64Data, Codex — localImage в песочнице хода
или data URL, если песочницы нет.
"""

from __future__ import annotations

import base64
import binascii
import errno
import os
import re
from collections.abc import Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import cast
from uuid import uuid4

_MIME = re.compile(r"image/[A-Za-z0-9][A-Za-z0-9.+-]*")
_MIME_KEYS = ("mime", "mediaType", "media_type", "mime_type")
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


def _decode(raw: object) -> bytes:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, str):
        try:
            return base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            return b""
    return b""


def _field(item: object, key: str) -> object:
    """Читает поле из Mapping или из атрибута объекта (например ImageAttachment)."""
    if isinstance(item, Mapping):
        return cast(Mapping[str, object], item).get(key)
    return getattr(item, key, None)


def _mime(item: object) -> str:
    for key in _MIME_KEYS:
        value = _field(item, key)
        if isinstance(value, str) and _MIME.fullmatch(value):
            return value
    return ""


def _normalize_one(item: object) -> dict[str, object] | None:
    mime, data = _mime(item), _decode(_field(item, "data"))
    return {"mime": mime, "data": data} if mime and data else None


def normalize_inline_images(raw: object) -> list[dict[str, object]]:
    """Возвращает список {mime, data: bytes}; некорректные элементы отбрасываются."""
    if not isinstance(raw, (list, tuple)):
        return []
    normalized = (_normalize_one(item) for item in cast(Sequence[object], raw))
    return [image for image in normalized if image is not None]


def msp_image_parts(images: object) -> list[dict[str, str]]:
    """Транслирует изображения в MSP v1 TurnInputPart (ascii base64 + mediaType)."""
    return [
        {
            "type": "image",
            "base64Data": base64.b64encode(cast(bytes, image["data"])).decode("ascii"),
            "mediaType": cast(str, image["mime"]),
        }
        for image in normalize_inline_images(images)
    ]


def codex_image_parts(images: object) -> list[dict[str, str]]:
    """Транслирует изображения в Codex app-server v2 UserInput (data URL)."""
    return [
        {
            "type": "image",
            "url": f"data:{cast(str, image['mime'])};base64,"
            f"{base64.b64encode(cast(bytes, image['data'])).decode('ascii')}",
        }
        for image in normalize_inline_images(images)
    ]


@contextmanager
def _open_directory(path: Path | str, parent: int | None = None) -> Generator[int]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("expected a non-symlink image staging directory") from exc
        raise
    try:
        yield fd
    finally:
        os.close(fd)


def _stage_images(images: list[dict[str, object]], directory: Path, dir_fd: int) -> list[dict[str, str]]:
    parts: list[dict[str, str]] = []
    nonce = uuid4().hex
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with ExitStack() as rollback:
        for index, image in enumerate(images):
            extension = _EXTENSIONS.get(cast(str, image["mime"]).lower(), "bin")
            name = f"image-{nonce}-{index}.{extension}"
            fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
            _ = rollback.callback(os.unlink, name, dir_fd=dir_fd)
            with os.fdopen(fd, "wb") as stream:
                _ = stream.write(cast(bytes, image["data"]))
            parts.append({"type": "localImage", "path": str(directory / name)})
        _ = rollback.pop_all()
    return parts


def codex_turn_image_parts(images: object, turn_sandbox: object = None) -> list[dict[str, str]]:
    """Не передаём base64 в кадре, который app-server повторяет в stdout."""
    if turn_sandbox is None:
        return codex_image_parts(images)
    normalized = normalize_inline_images(images)
    if not normalized:
        return []
    if not isinstance(turn_sandbox, (str, Path)) or not turn_sandbox:
        raise ValueError("invalid turn sandbox")
    sandbox = Path(turn_sandbox)
    # Разрешаем ссылки в родительском пути (например, /tmp), но не в самой песочнице.
    sandbox = sandbox.parent.resolve(strict=True) / sandbox.name
    with _open_directory(sandbox) as root_fd:
        with suppress(FileExistsError):
            os.mkdir("images", 0o700, dir_fd=root_fd)
        with _open_directory("images", root_fd) as dir_fd:
            os.fchmod(dir_fd, 0o700)
            return _stage_images(normalized, sandbox / "images", dir_fd)
