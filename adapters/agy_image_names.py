from __future__ import annotations

import os
import re

__all__ = ("staged_image_name",)

_SAFE_IMAGE_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
_ALLOWED_IMAGE_SUFFIXES: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
)


def staged_image_name(raw: object, index: int) -> str:
    """Безопасный basename изображения; всё вне allowlist расширений получает нейтральное `.bin`."""
    name = os.path.basename(raw) if isinstance(raw, str) else ""
    suffix = os.path.splitext(name)[1].lower()
    if suffix not in _ALLOWED_IMAGE_SUFFIXES:
        return f"image-{index}.bin"
    if _SAFE_IMAGE_NAME_RE.fullmatch(name):
        return name
    return f"image-{index}{suffix}"
