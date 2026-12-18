"""Контракт изображений GoPro OpenAI: data-URI, magic bytes, бюджеты, каталог."""

from __future__ import annotations

import base64
import copy
import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from core.gopro_codec_history import GoProRequestError
from core.gopro_codec_images import strip_image_urls_for_budget
from core.gopro_codec_openai import build_gopro_openai_request
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.image_proof import image_proof_reason
from core.model_modalities import supports_images
from core.provider_manifest import read_yaml_file

ROOT = Path(__file__).resolve().parents[2]
PNG_BYTES: bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
JPEG_BYTES: bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00"
GIF_BYTES: bytes = b"GIF89a\x01\x00\x01\x00"
WEBP_BYTES: bytes = b"RIFF\x10\x00\x00\x00WEBPVP8 "


def _mapping(value: object) -> dict[str, object]:
    assert isinstance(value, Mapping)
    return dict(cast("Mapping[str, object]", value))


def _data_uri(mime: str, raw: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _img_block(url: object, *, detail: object = None, with_detail: bool = False) -> dict[str, object]:
    inner: dict[str, object] = {"url": url}
    if with_detail:
        inner["detail"] = detail
    return {"type": "image_url", "image_url": inner}


@pytest.fixture
def config() -> dict[str, object]:
    defaults = _mapping(cast("object", json.loads((ROOT / "adapters/gigachat_gopro_defaults.json").read_text("utf-8"))))
    manifest = _mapping(cast("object", read_yaml_file(ROOT / "providers.d/gigachat-corp.yaml")))
    return defaults | _mapping(_mapping(manifest["transport"])["bridge"])


@pytest.fixture
def limits(config: dict[str, object]) -> GoProLimits:
    return load_gopro_limits(config)


def _build(
    limits: GoProLimits,
    messages: list[dict[str, object]],
    *,
    safe_input_tokens: int | None = None,
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    body: dict[str, object] = {"messages": messages}
    if extra:
        body.update(extra)
    raw = build_gopro_openai_request(
        body,
        "GigaChat-4-708B-A41B",
        limits.default_max_tokens,
        limits,
        safe_input_tokens=limits.default_safe_input_tokens if safe_input_tokens is None else safe_input_tokens,
    )
    return _mapping(cast("object", json.loads(raw)))


@pytest.mark.parametrize(("mime", "raw"), [("image/png", PNG_BYTES), ("image/jpeg", JPEG_BYTES), ("IMAGE/PNG", PNG_BYTES)])
def test_valid_png_and_jpeg_data_uris_normalized(limits: GoProLimits, mime: str, raw: bytes) -> None:
    uri = _data_uri(mime, raw)
    expected_uri = _data_uri(mime.lower(), raw)
    messages: list[dict[str, object]] = [
        {"role": "user", "content": [{"type": "text", "text": "что тут?", "extra": "drop"}, _img_block(uri)]},
    ]
    result = _build(limits, messages)
    assert result["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "что тут?"}, {"type": "image_url", "image_url": {"url": expected_uri}}]},
    ]


@pytest.mark.parametrize("detail", ["auto", "low", "high"])
def test_valid_detail_levels_preserved(limits: GoProLimits, detail: str) -> None:
    uri = _data_uri("image/png", PNG_BYTES)
    result = _build(limits, [{"role": "user", "content": [_img_block(uri, detail=detail, with_detail=True)]}])
    out_msgs = cast("list[dict[str, object]]", result["messages"])
    assert out_msgs[0]["content"] == [{"type": "image_url", "image_url": {"url": uri, "detail": detail}}]


def test_multiple_images_tool_role_and_multiturn(limits: GoProLimits) -> None:
    png_uri = _data_uri("image/png", PNG_BYTES)
    jpeg_uri = _data_uri("image/jpeg", JPEG_BYTES)
    messages: list[dict[str, object]] = [
        {"role": "system", "content": "Ты визуальный ассистент."},
        {"role": "user", "content": [{"type": "text", "text": "Сравни"}, _img_block(png_uri, detail="low", with_detail=True), _img_block(jpeg_uri)]},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "crop", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": [{"type": "text", "text": "ready"}, _img_block(png_uri, detail="high", with_detail=True)]},
        {"role": "assistant", "content": "Вижу отличия."},
        {"role": "user", "content": "Опиши кратко."},
    ]
    result = _build(limits, messages)
    assert result["messages"] == messages


def test_large_png_passes_prompt_char_guard_without_false_overflow(limits: GoProLimits) -> None:
    # 950 KiB PNG -> ~1.29M base64 chars (> 1.13M default char budget), но в пределах max_image_bytes и max_body_bytes.
    large_png = PNG_BYTES + b"\x00" * (950 * 1024)
    uri = _data_uri("image/png", large_png)
    assert len(uri) > 1_200_000
    messages: list[dict[str, object]] = [
        {"role": "user", "content": [{"type": "text", "text": "Опиши скриншот"}, _img_block(uri)]},
    ]
    original = copy.deepcopy(messages)
    result = _build(limits, messages)
    assert messages == original
    out_msgs = cast("list[dict[str, object]]", result["messages"])
    out_content = cast("list[dict[str, object]]", out_msgs[0]["content"])
    assert _mapping(out_content[1]["image_url"])["url"] == uri


def test_image_budget_chars_and_wire_max_body_bytes_still_enforced(limits: GoProLimits) -> None:
    uri = _data_uri("image/png", PNG_BYTES + b"\x00" * 2048)
    messages: list[dict[str, object]] = [{"role": "user", "content": [_img_block(uri)]}]
    # image_budget_chars=4096 при safe_input_tokens=100 (~289 символов бюджета) должен дать context_length_exceeded.
    with pytest.raises(GoProRequestError) as prompt_err:
        _ = _build(limits, messages, safe_input_tokens=100)
    assert (prompt_err.value.status, prompt_err.value.code) == (400, "context_length_exceeded")

    # Wire-размер по-прежнему ограничен max_body_bytes (HTTP 413).
    tight = replace(limits, max_body_bytes=512)
    with pytest.raises(GoProRequestError) as body_err:
        _ = _build(tight, messages)
    assert (body_err.value.status, body_err.value.code) == (413, "request_too_large")


def test_strip_image_urls_for_budget_does_not_mutate_input() -> None:
    uri = _data_uri("image/png", PNG_BYTES)
    messages: list[dict[str, object]] = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}, _img_block(uri, detail="auto", with_detail=True)]},
        {"role": "assistant", "content": "ok"},
    ]
    snapshot = copy.deepcopy(messages)
    stripped, count = strip_image_urls_for_budget(messages)
    assert count == 1
    assert messages == snapshot
    stripped_content = cast("list[dict[str, object]]", stripped[0]["content"])
    assert _mapping(stripped_content[1]["image_url"]) == {"url": "", "detail": "auto"}


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "https://example.com/image.png",
        "file:///etc/passwd",
        "secret-canary-url",
        "",
        None,
        123,
        "data:image/png,raw-not-base64",
        "data:;base64,iVBORw0KGgo=",
        "data:image/png;charset=utf-8;base64,iVBORw0KGgo=",
    ],
)
def test_rejects_non_data_uri_and_ssrf_urls(limits: GoProLimits, bad_url: object) -> None:
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(limits, [{"role": "user", "content": [_img_block(bad_url)]}])
    assert caught.value.status == 400
    assert "secret-canary-url" not in caught.value.message
    assert "169.254.169.254" not in caught.value.message


@pytest.mark.parametrize(
    "bad_uri",
    [
        "data:image/png;base64,",
        "data:image/png;base64,!!!not-base64!!!",
        "data:image/png;base64,====",
        "data:image/png;base64,iVBOR\nw0KGgo=",
        "data:image/png;base64,привет",
        "data:image/png;base64,ABC",
    ],
)
def test_rejects_empty_or_malformed_base64(limits: GoProLimits, bad_uri: str) -> None:
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(limits, [{"role": "user", "content": [_img_block(bad_uri)]}])
    assert caught.value.status == 400


@pytest.mark.parametrize(
    ("mime", "raw"),
    [
        ("image/gif", GIF_BYTES),
        ("image/webp", WEBP_BYTES),
        ("image/svg+xml", b"<svg></svg>"),
        ("text/plain", b"hello"),
    ],
)
def test_rejects_unsupported_mimes(limits: GoProLimits, mime: str, raw: bytes) -> None:
    uri = _data_uri(mime, raw)
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(limits, [{"role": "user", "content": [_img_block(uri)]}])
    assert caught.value.status == 400


@pytest.mark.parametrize(
    ("mime", "raw"),
    [
        ("image/jpeg", PNG_BYTES),
        ("image/png", JPEG_BYTES),
        ("image/png", b"plain text pretending to be png"),
        ("image/jpeg", b"plain text pretending to be jpeg"),
        ("image/png", b"\x89PNG"),
    ],
)
def test_rejects_magic_bytes_mismatch(limits: GoProLimits, mime: str, raw: bytes) -> None:
    uri = _data_uri(mime, raw)
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(limits, [{"role": "user", "content": [_img_block(uri)]}])
    assert caught.value.status == 400


def test_rejects_unknown_signature_even_if_mime_in_limits(limits: GoProLimits) -> None:
    custom = replace(limits, allowed_image_mimes=("image/webp",))
    uri = _data_uri("image/webp", WEBP_BYTES)
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(custom, [{"role": "user", "content": [_img_block(uri)]}])
    assert caught.value.status == 400


@pytest.mark.parametrize("detail", ["", "ultra", "AUTO", None, True, 1, [], {}])
def test_rejects_invalid_detail(limits: GoProLimits, detail: object) -> None:
    uri = _data_uri("image/png", PNG_BYTES)
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(limits, [{"role": "user", "content": [_img_block(uri, detail=detail, with_detail=True)]}])
    assert caught.value.status == 400


@pytest.mark.parametrize(
    "bad_block",
    [
        {"type": "image_url", "image_url": {"url": _data_uri("image/png", PNG_BYTES), "extra": "x"}},
        {"type": "image_url", "image_url": {"url": _data_uri("image/png", PNG_BYTES)}, "extra": "x"},
        {"type": "image_url", "image_url": {"detail": "auto"}},
        {"type": "image_url", "image_url": "not-a-dict"},
        {"type": "image_url", "image_url": None},
        {"type": "image_url"},
    ],
)
def test_rejects_extra_keys_and_malformed_image_url_object(limits: GoProLimits, bad_block: dict[str, object]) -> None:
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(limits, [{"role": "user", "content": [bad_block]}])
    assert caught.value.status == 400


@pytest.mark.parametrize("role", ["system", "developer", "assistant"])
def test_rejects_image_url_in_disallowed_roles(limits: GoProLimits, role: str) -> None:
    uri = _data_uri("image/png", PNG_BYTES)
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(limits, [{"role": role, "content": [_img_block(uri)]}])
    assert caught.value.status == 400


def test_enforces_max_images_per_request(limits: GoProLimits) -> None:
    uri = _data_uri("image/png", PNG_BYTES)
    tight = replace(limits, max_images_per_request=2)
    ok_msgs: list[dict[str, object]] = [
        {"role": "user", "content": [_img_block(uri)]},
        {"role": "tool", "tool_call_id": "c1", "content": [_img_block(uri)]},
    ]
    assert len(cast("list[object]", _build(tight, ok_msgs)["messages"])) == 2
    too_many = ok_msgs + [{"role": "user", "content": [_img_block(uri)]}]
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(tight, too_many)
    assert caught.value.status == 400


def test_enforces_max_image_bytes(limits: GoProLimits) -> None:
    exact_raw = PNG_BYTES + b"\x00" * 16
    tight = replace(limits, max_image_bytes=len(exact_raw))
    assert _build(tight, [{"role": "user", "content": [_img_block(_data_uri("image/png", exact_raw))]}])
    too_big = exact_raw + b"\x00"
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(tight, [{"role": "user", "content": [_img_block(_data_uri("image/png", too_big))]}])
    assert caught.value.status == 400


def test_enforces_max_total_image_bytes(limits: GoProLimits) -> None:
    chunk = PNG_BYTES + b"\x00" * 20
    uri = _data_uri("image/png", chunk)
    tight = replace(limits, max_image_bytes=len(chunk) * 2, max_total_image_bytes=len(chunk) * 2)
    assert _build(tight, [{"role": "user", "content": [_img_block(uri), _img_block(uri)]}])
    with pytest.raises(GoProRequestError) as caught:
        _ = _build(tight, [{"role": "user", "content": [_img_block(uri), _img_block(uri), _img_block(uri)]}])
    assert caught.value.status == 400


@pytest.mark.parametrize("invalid_mimes", [[], "", "image/png", [""], ["   "], [123], None, True])
def test_load_gopro_limits_validates_allowed_image_mimes(config: dict[str, object], invalid_mimes: object) -> None:
    with pytest.raises(ValueError, match="allowed_image_mimes"):
        _ = load_gopro_limits(config | {"allowed_image_mimes": invalid_mimes})


@pytest.mark.parametrize("key", ["max_images_per_request", "max_image_bytes", "max_total_image_bytes", "image_budget_chars"])
@pytest.mark.parametrize("invalid", [False, True, 0, -1, 1.5, "16", None])
def test_load_gopro_limits_validates_image_int_fields(config: dict[str, object], key: str, invalid: object) -> None:
    with pytest.raises(ValueError, match=key):
        _ = load_gopro_limits(config | {key: invalid})


@pytest.mark.parametrize("model_id", ["gigachat-4-708b-a41", "gigachat-4-708b-a41-openai"])
def test_fleet_catalog_image_proof_and_supports_images(model_id: str) -> None:
    fleet = _mapping(cast("object", json.loads((ROOT / "fleet.json").read_text("utf-8"))))
    models = cast("list[dict[str, object]]", fleet["models"])
    entry = next(m for m in models if m.get("id") == model_id)
    assert entry["input"] == ["text", "image"]
    assert supports_images(entry, model_id) is True
    for effort in ("off", "low", "medium", "high"):
        reason = image_proof_reason(
            entry,
            effort,
            fleet=fleet,
            file_sha256=lambda _p: "",
            method_impl_version=1,
        )
        assert reason == "", (model_id, effort, reason)
