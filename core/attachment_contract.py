"""Чистые контракты вложений и безопасная фабрика эксплуатационных настроек."""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from types import MappingProxyType
from typing import Final, Literal, cast

PPTX_MIME: Final[str] = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
PDF_MIME: Final[str] = "application/pdf"
TEXT_MIME: Final[str] = "text/plain"
KIND_IMAGE: Final[Literal["image"]] = "image"
KIND_DOCUMENT: Final[Literal["document"]] = "document"
ORIGIN_INLINE: Final[Literal["inline"]] = "inline"
ORIGIN_CONVERTED: Final[Literal["converted"]] = "converted"
ERR_OFFICE_FAILED: Final[str] = "office_conversion_failed"
ERR_OFFICE_DISABLED: Final[str] = "office_converter_disabled"
ERR_OFFICE_FORMAT: Final[str] = "office_format_not_enabled"
ERR_INLINE_DISABLED: Final[str] = "inline_attachments_disabled"
ERR_CLIENT_DISCONNECTED: Final[str] = "client_disconnected"

ATTACHMENT_ERROR_STATUS: MappingProxyType[str, int] = MappingProxyType({
    "attachment_payload_too_large": 413, "attachment_type_not_allowed": 415,
    "attachment_route_format_not_proved": 415, ERR_OFFICE_FORMAT: 415,
    "attachment_invalid_structure": 422, "attachment_external_url": 422,
    "attachment_zip_slip": 422, "attachment_zip_bomb": 413,
    "attachment_macro_forbidden": 422, "attachment_external_link": 422,
    "attachment_unsupported_block_type": 422, "attachment_role_not_supported": 422,
    "attachment_history_budget": 413, "attachment_capacity_exhausted": 429,
    ERR_OFFICE_DISABLED: 503, ERR_INLINE_DISABLED: 503, ERR_OFFICE_FAILED: 422,
    "zero_canon_required": 403, "stdin_write_timeout": 504, ERR_CLIENT_DISCONNECTED: 499,
})

class AttachmentError(ValueError):
    """Ошибка обработки вложения с закрытым кодом и HTTP-статусом."""
    __slots__ = ("code", "http_status", "message", "detail")

    def __init__(self, code: str, message: str, detail: str = "") -> None:
        """Создаёт ошибку, запрещая код вне закрытого реестра."""
        try:
            status = ATTACHMENT_ERROR_STATUS[code]
        except KeyError as error:
            raise ValueError(f"Неизвестный код ошибки вложения: {code!r}") from error
        self.code = code
        self.http_status = status
        self.message = message
        self.detail = detail
        super().__init__(message)

def make_attachment_error(code: str, message: str, detail: str = "") -> AttachmentError:
    """Фабрика типизированных ошибок вложений."""
    return AttachmentError(code, message, detail)

@dataclass(frozen=True, slots=True)
class AttachmentBlock:
    """Неизменяемый бинарный блок вложения и его проверенные метаданные."""
    kind: Literal["image", "document"]
    mime: str
    data: bytes
    sha256: str
    byte_length: int
    width: int | None = None
    height: int | None = None
    page_count: int | None = None
    token_estimate: int = 0
    source_turn: int = 0
    source_index: int = 0
    origin: Literal["inline", "converted"] = ORIGIN_INLINE
    origin_sha256: str | None = None

@dataclass(frozen=True, slots=True)
class HistoryMarker:
    """Маркер вытесненного вложения для последующей истории."""
    source_turn: int
    source_index: int
    sha256: str
    byte_length: int
    mime: str
    kind: str
    text: str

@dataclass(frozen=True, slots=True)
class AttachmentSet:
    """Неизменяемый набор блоков и маркеров с итоговыми бюджетами."""
    version: int = 1
    blocks: tuple[AttachmentBlock, ...] = ()
    markers: tuple[HistoryMarker, ...] = ()
    total_bytes: int = 0
    total_tokens: int = 0
    images_present: int = 0
    documents_present: int = 0

@dataclass(frozen=True, slots=True)
class HistoryPlan:
    """План истории: активные блоки, маркеры и режим доставки."""
    active_set: AttachmentSet
    markers: tuple[HistoryMarker, ...]
    rebase: bool
    ephemeral: bool
    reason: str
    deduped_count: int = 0
    evicted_count: int = 0

@dataclass(frozen=True, slots=True)
class WritePolicy:
    """Политика полной записи stdin без скрытых эксплуатационных констант."""
    chunk_bytes: int = 65536
    timeout_s: float = 30.0
    poll_slice_s: float = 0.1
    kill_grace_s: float = 2.0
    enabled: bool = True

@dataclass(frozen=True, slots=True)
class AttachmentSettings:
    """Единый SSOT лимитов, флагов kill-switch и таймаутов вложений."""
    enabled: bool = False
    inline_enabled: bool = False
    documents_enabled: bool = False
    office_enabled: bool = False
    history_window_enabled: bool = False
    heavy_admission_enabled: bool = False
    stdin_full_write_enabled: bool = True
    max_images: int = 64
    max_image_bytes: int = 67_108_864
    max_total_image_bytes: int = 201_326_592
    max_documents: int = 8
    max_document_bytes: int = 134_217_728
    max_total_attachment_bytes: int = 201_326_592
    max_body_bytes: int = 268_435_456
    max_image_pixels: int = 40_000_000
    max_pdf_pages: int = 300
    max_zip_entries: int = 1000
    max_zip_uncompressed_bytes: int = 268_435_456
    max_zip_ratio: float = 50.0
    max_pdf_objstm_bytes: int = 16_777_216
    heavy_body_threshold_bytes: int = 8_388_608
    heavy_max_inflight: int = 2
    office_max_inflight: int = 1
    max_total_slots: int = 4
    heavy_rate_rps: float = 2.0
    heavy_burst: int = 4
    rss_recalibration_pct: float = 10.0
    office_timeout_s: float = 120.0
    office_gc_max_age_s: float = 3600.0
    stdin_chunk_bytes: int = 65536
    stdin_write_timeout_s: float = 30.0
    stdin_poll_slice_s: float = 0.1
    stdin_kill_grace_s: float = 2.0
    history_window_turns: int = 1
    history_max_bytes: int = 201_326_592
    pdf_base_tokens: int = 1500
    pdf_tokens_per_page: int = 1450
    image_tokens_divisor: int = 750
    image_tokens_min: int = 256
    image_tokens_max: int = 4096
    allowed_image_types: tuple[str, ...] = ("image/png", "image/jpeg", "image/gif", "image/webp")
    required_proof_types: tuple[str, ...] = ("image/png",)
    allowed_document_types: tuple[str, ...] = (PDF_MIME, TEXT_MIME, PPTX_MIME)
    office_enabled_types: tuple[str, ...] = (PPTX_MIME,)
    office_binary: str = "soffice"
    sandbox_exec_binary: str = "/usr/bin/sandbox-exec"
    admission_token_cost: int = 1
    admission_cap_floor: int = 1
    admission_recalibrated_cap: int = 1
    history_digest_preview_chars: int = 12
    marker_chars_per_token: int = 4
    poisoned_kill_grace_s: float = stdin_kill_grace_s  # Общий дефолт завершения процесса.
    webp_max_chunks: int = 256  # Ограничение числа RIFF-чанков в недоверенном WebP.
    office_boot_marker: str = ".cab-office-boot"
    document_text_max_bytes: int = 1_048_576
    pdftotext_binary: str = "pdftotext"

_ENV_NAMES: MappingProxyType[str, str] = MappingProxyType({
    "enabled": "BRIDGE_ATTACHMENTS_ENABLED",
    "inline_enabled": "BRIDGE_CLAUDE_P_INLINE_ATTACHMENTS_ENABLED",
    "documents_enabled": "BRIDGE_CLAUDE_P_DOCUMENTS_ENABLED",
    "office_enabled": "BRIDGE_CLAUDE_P_OFFICE_ENABLED",
    "history_window_enabled": "BRIDGE_CLAUDE_P_HISTORY_WINDOW_ENABLED",
    "heavy_admission_enabled": "BRIDGE_CLAUDE_P_HEAVY_ADMISSION_ENABLED",
    "stdin_full_write_enabled": "BRIDGE_CLAUDE_P_STDIN_FULL_WRITE_ENABLED",
    "max_total_slots": "BRIDGE_CLAUDE_P_MAX_TOTAL_SLOTS",
    "heavy_max_inflight": "BRIDGE_CLAUDE_P_HEAVY_MAX_INFLIGHT",
    "office_max_inflight": "BRIDGE_CLAUDE_P_OFFICE_MAX_INFLIGHT",
    "stdin_write_timeout_s": "BRIDGE_CLAUDE_P_STDIN_WRITE_TIMEOUT_S",
    "office_timeout_s": "BRIDGE_CLAUDE_P_OFFICE_TIMEOUT_S",
    "history_window_turns": "BRIDGE_CLAUDE_P_HISTORY_WINDOW_TURNS",
    "office_binary": "BRIDGE_CLAUDE_P_OFFICE_BINARY",
    "admission_token_cost": "BRIDGE_CLAUDE_P_ADMISSION_TOKEN_COST",
    "admission_cap_floor": "BRIDGE_CLAUDE_P_ADMISSION_CAP_FLOOR",
    "admission_recalibrated_cap": "BRIDGE_CLAUDE_P_ADMISSION_RECALIBRATED_CAP",
    "history_digest_preview_chars": "BRIDGE_CLAUDE_P_HISTORY_DIGEST_PREVIEW_CHARS",
    "marker_chars_per_token": "BRIDGE_CLAUDE_P_MARKER_CHARS_PER_TOKEN",
    "poisoned_kill_grace_s": "BRIDGE_CLAUDE_P_POISONED_KILL_GRACE_S",
    "webp_max_chunks": "BRIDGE_CLAUDE_P_WEBP_MAX_CHUNKS",
    "office_boot_marker": "BRIDGE_CLAUDE_P_OFFICE_BOOT_MARKER",
    "document_text_max_bytes": "BRIDGE_DOCUMENT_TEXT_MAX_BYTES",
    "pdftotext_binary": "BRIDGE_PDFTOTEXT_BINARY",
})
_BOOL_VALUES: MappingProxyType[str, bool] = MappingProxyType({
    "true": True, "1": True, "yes": True, "on": True,
    "false": False, "0": False, "no": False, "off": False,
})

def _parse_bool(raw: object) -> bool | None:
    """Разбирает булево значение, не принимая неоднозначный мусор."""
    if isinstance(raw, bool):
        return raw
    return _BOOL_VALUES.get(raw.strip().lower()) if isinstance(raw, str) else None

def _parse_int(raw: object) -> int | None:
    """Разбирает целое без приведения bool и нецелых чисел."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError:
            return None
    return None

def _parse_float(raw: object) -> float | None:
    """Разбирает конечное число, отвергая bool, NaN и бесконечность."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    return value if math.isfinite(value) else None

def _parse_string_tuple(raw: object) -> tuple[str, ...] | None:
    """Принимает только список или кортеж строк для типовых allowlist."""
    if not isinstance(raw, (list, tuple)):
        return None
    items = cast(list[object] | tuple[object, ...], raw)
    if not all(isinstance(item, str) for item in items):
        return None
    return tuple(cast(list[str] | tuple[str, ...], raw))

def _parse_value(raw: object, default: object) -> object | None:
    """Выбирает строгий разбор по типу безопасного значения по умолчанию."""
    if isinstance(default, bool):
        return _parse_bool(raw)
    if isinstance(default, int):
        return _parse_int(raw)
    if isinstance(default, float):
        return _parse_float(raw)
    if isinstance(default, tuple):
        return _parse_string_tuple(raw)
    if isinstance(default, str) and isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None

def _non_empty(raw: object) -> bool:
    """Пустая строка и None не перекрывают нижний приоритет настроек."""
    return raw is not None and (not isinstance(raw, str) or bool(raw.strip()))

def _setting_value(
    name: str, default: object,
    base: Mapping[str, object], environ: Mapping[str, str],
) -> object:
    """Разрешает приоритет non-empty environ > base > safe default."""
    env_name = _ENV_NAMES.get(name)
    parsed = _parse_value(environ.get(env_name) if env_name is not None else None, default)
    if parsed is not None:
        return parsed
    base_raw = base.get(name)
    parsed = _parse_value(base.get(env_name) if env_name and not _non_empty(base_raw) else base_raw, default)
    return default if parsed is None else parsed

def settings_from_mapping(
    base: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> AttachmentSettings:
    """Приоритет non-empty environ > base > default; битый слой пропускается."""
    defaults = AttachmentSettings()
    source: Mapping[str, object] = base or {}
    environment: Mapping[str, str] = environ or {}
    overrides = {
        item.name: _setting_value(item.name, getattr(defaults, item.name), source, environment)
        for item in fields(defaults)
    }
    return replace(defaults, **overrides)

def write_policy_from_settings(settings: AttachmentSettings) -> WritePolicy:
    """Проецирует настройки stdin в неизменяемую политику записи."""
    return WritePolicy(
        chunk_bytes=settings.stdin_chunk_bytes, timeout_s=settings.stdin_write_timeout_s,
        poll_slice_s=settings.stdin_poll_slice_s, kill_grace_s=settings.stdin_kill_grace_s,
        enabled=settings.stdin_full_write_enabled,
    )
