"""Unified canonical serialization and domain-separated hashing (`canon-bridge/v1`).

This module implements a strict Python-only canonicalizer explicitly named
`canon-bridge/v1` (NOT RFC 8785 / JCS). It enforces:
1. Unicode NFC normalization on both mapping keys and string values, with
   fail-closed rejection (`ValueError`) of lone UTF-16 surrogates (`\\ud800..`).
2. Strict `str`-only mapping keys and fail-closed detection of NFC key
   collisions (e.g. `"e\\u0301"` vs `"\\u00e9"`).
3. Strict number canonicalization: `bool` stays JSON `true`/`false` (never a
   number), `NaN`/`Inf` raise `ValueError`, `-0.0 -> 0`, integer-valued floats
   like `1.0 -> 1`.
4. Lossless preservation of multimodal prompt payloads (both `str` and
   structured lists of text/image/digest blocks).
5. Deterministic compact UTF-8 JSON (`ensure_ascii=False`, sorted NFC keys,
   no whitespace drift) and full 64-hex SHA-256 domain-separated digests.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os.path
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any, cast

CANON_VERSION = "canon-bridge/v1"
_MAX_DEPTH = 256


def has_lone_surrogate(text: str) -> bool:
    """Return True if `text` contains any lone UTF-16 surrogate code point."""
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def validate_no_surrogates(text: str) -> str:
    """Reject non-strings or strings containing lone surrogates fail-closed."""
    if not isinstance(text, str):
        raise ValueError(f"expected str, got {type(text).__name__}")
    if has_lone_surrogate(text):
        raise ValueError("lone surrogate in canonical input")
    return text


def canonical_str(text: str) -> str:
    """Validate against lone surrogates and normalize `text` to Unicode NFC."""
    return unicodedata.normalize("NFC", validate_no_surrogates(text))


def _normalize_number(value: int | float) -> int | float:
    if isinstance(value, int):
        return int(value)
    if not math.isfinite(value):
        raise ValueError("non-finite float in canonical input")
    if value == 0.0:
        return 0
    if value.is_integer():
        return int(value)
    return float(value)


def _normalize_mapping(mapping: Mapping[object, object], depth: int) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for raw_key, raw_val in mapping.items():
        if not isinstance(raw_key, str):
            raise ValueError(
                f"non-string dict key in canonical input: {type(raw_key).__name__}"
            )
        norm_key = canonical_str(raw_key)
        if norm_key in normalized:
            raise ValueError(f"NFC key collision in canonical mapping: {norm_key!r}")
        normalized[norm_key] = _normalize_value(raw_val, depth + 1)
    return {key: normalized[key] for key in sorted(normalized)}


def _normalize_value(value: object, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        raise RecursionError("canonical nesting depth exceeded")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return canonical_str(value)
    if isinstance(value, (int, float)):
        return _normalize_number(value)
    if isinstance(value, Mapping):
        return _normalize_mapping(cast("Mapping[object, object]", value), depth)
    if isinstance(value, (list, tuple)):
        return [
            _normalize_value(item, depth + 1)
            for item in cast("Sequence[object]", value)
        ]
    raise TypeError(
        f"unsupported value type for canonical_bytes: {type(value).__name__}"
    )


def canonical_text(value: Any) -> str:
    """Serialize `value` to deterministic compact NFC UTF-8 JSON text."""
    normalized = _normalize_value(value)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_bytes(value: Any) -> bytes:
    """Serialize `value` to deterministic compact UTF-8 JSON bytes."""
    return canonical_text(value).encode("utf-8")


def canonicalize_prompt_payload(payload: Any) -> Any:
    """Normalize a prompt payload while preserving multimodal structure.

    Accepts a plain string, a structured sequence of multimodal blocks (text,
    image_url, image source, digests, audio/file parts), or a mapping payload.
    Structured parts are never flattened or discarded.
    """
    if isinstance(payload, str):
        return canonical_str(payload)
    if isinstance(payload, (list, tuple)):
        return [_normalize_value(part, 1) for part in cast("Sequence[object]", payload)]
    if isinstance(payload, Mapping):
        return _normalize_mapping(cast("Mapping[object, object]", payload), 0)
    raise TypeError(f"unsupported prompt payload type: {type(payload).__name__}")


def _validate_domain_label(label: str, field_name: str) -> str:
    if not isinstance(label, str) or not label:
        raise ValueError(f"{field_name} must be a non-empty string")
    if "\x00" in label:
        raise ValueError(f"{field_name} must not contain NUL bytes")
    return canonical_str(label)


def domain_hash(
    domain: str,
    value: Any,
    *,
    version: str = CANON_VERSION,
) -> str:
    """Compute a full 64-hex SHA-256 domain-separated digest of `value`."""
    norm_version = _validate_domain_label(version, "version")
    norm_domain = _validate_domain_label(domain, "domain")
    prefix = f"{norm_version}\0{norm_domain}\0".encode("utf-8")
    return hashlib.sha256(prefix + canonical_bytes(value)).hexdigest()


def domain_hmac(
    secret: bytes,
    domain: str,
    value: Any,
    *,
    version: str = CANON_VERSION,
) -> str:
    """Compute a full 64-hex HMAC-SHA256 domain-separated digest of `value`."""
    norm_version = _validate_domain_label(version, "version")
    norm_domain = _validate_domain_label(domain, "domain")
    prefix = f"{norm_version}\0{norm_domain}\0".encode("utf-8")
    return hmac.new(secret, prefix + canonical_bytes(value), hashlib.sha256).hexdigest()


def normalize_cwd(path: str) -> str:
    """Normalize a working directory path via strip + NFC + `os.path.realpath`.

    Resolves platform symlinks such as `/tmp` vs `/private/tmp` on macOS while
    failing closed on non-string values, lone surrogates, or ASCII controls.
    """
    if not isinstance(path, str):
        raise ValueError(f"cwd must be a string, got {type(path).__name__}")
    validate_no_surrogates(path)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise ValueError("control character in cwd")
    stripped = path.strip()
    if not stripped:
        return ""
    resolved = os.path.realpath(unicodedata.normalize("NFC", stripped))
    return unicodedata.normalize("NFC", resolved)
