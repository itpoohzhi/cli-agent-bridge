from types import SimpleNamespace

from core.model_modalities import (
    MULTIMODAL_MODELS,
    has_image_route,
    model_modalities,
    supports_images,
)


def test_orchestrator_is_not_a_legacy_image_model() -> None:
    assert "gemini-pro-orchestrator" not in MULTIMODAL_MODELS
    assert supports_images(model_id="gemini-pro-orchestrator") is False


def test_unsupported_dict_overrides_legacy_id() -> None:
    entry = {"id": "gemini-4-neon", "images": {"status": "unsupported"}}
    assert supports_images(model_id="gemini-4-neon") is True
    assert supports_images(entry) is False


def test_unsupported_object_overrides_image_input_and_legacy_prefix() -> None:
    entry = SimpleNamespace(
        input=["text", "image"],
        images=SimpleNamespace(status="unsupported"),
    )
    assert supports_images(entry, "gemini-4-neon-preview") is False
    assert model_modalities(entry, "gemini-4-neon-preview") == ["text"]


def test_confirmed_image_input_is_supported() -> None:
    entry = {"input": ["text", "image"], "images": {"status": "confirmed"}}
    assert supports_images(entry, "custom-vision") is True
    assert model_modalities(entry, "custom-vision") == ["text", "image"]


def test_unverified_text_only_model_is_not_supported() -> None:
    entry = {"input": ["text"], "images": {"status": "unverified"}}
    assert supports_images(entry, "custom-text") is False


def test_has_image_route_requires_an_enabled_route_to_an_enabled_backend() -> None:
    route = {"backend": "vision", "input": ["text", "image"]}
    entry = {"routing": {"routes": [route]}}
    backends = {"vision": {"enabled": True}}
    assert has_image_route(entry, backends) is True
    assert has_image_route(entry, {"vision": {"enabled": False}}) is False

    disabled = {"routing": {"routes": [{**route, "enabled": False}]}}
    assert has_image_route(disabled, backends) is False
