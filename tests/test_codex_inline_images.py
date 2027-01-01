"""Unit-тесты codex-inline-image: wire, encode_turn, image_proof, каталог."""

from __future__ import annotations

import base64
import copy
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core import exec_profile_codex_context as ctx_mod
from core.image_proof import image_proof_reason
from core.model_modalities import supports_images
from core.stdio_resident import inline_image_wire
from core.stdio_resident.codex_driver import CodexAppServerDriver
from core.stdio_resident.inline_image_wire import codex_image_parts
from tests.test_fleet_compiler import ADAPTER_KINDS, NOW, build_catalog, compile_from_disk

PNG = b"png-bytes-unit"
PNG_B64 = base64.b64encode(PNG).decode("ascii")
IMAGE_PART = {"type": "image", "url": f"data:image/png;base64,{PNG_B64}"}
TEXT_PART = {"type": "text", "text": "hi"}
CODEX_SHA = "c47950395fa4e9ba426d654b5b09ab9f6b6b2f47e2f81ee2df87b02329de57f2"
MODELS = [
    ("gpt-6.1-sol", ["low", "medium", "high", "xhigh", "max"]),
    ("gpt-6.1-terra", ["low", "medium", "high"]),
    ("gpt-6.2-sol", ["low", "medium", "high", "xhigh", "max"]),
    ("gpt-6.3-astra", ["low", "medium", "high", "xhigh", "max"]),
]


@dataclass(frozen=True)
class _Attachment:
    mime: str
    data: bytes


# --- codex_image_parts ---------------------------------------------------


@pytest.mark.parametrize("raw", [None, "x", 5, [], (), {"mime": "image/png"}])
def test_codex_image_parts_empty(raw: object) -> None:
    assert codex_image_parts(raw) == []


def test_codex_image_parts_drops_invalid() -> None:
    raw = [
        {"mime": "text/plain", "data": PNG},
        {"mime": "image/png", "data": b""},
        {"mime": "image/png", "data": "!!not-base64!!"},
        {"data": PNG},
        "junk",
    ]
    assert codex_image_parts(raw) == []


def test_codex_image_parts_formats() -> None:
    raw = [
        {"mime": "image/png", "data": PNG},
        {"mediaType": "image/jpeg", "data": PNG_B64},
        _Attachment("image/webp", PNG),
    ]
    assert codex_image_parts(raw) == [
        IMAGE_PART,
        {"type": "image", "url": f"data:image/jpeg;base64,{PNG_B64}"},
        {"type": "image", "url": f"data:image/webp;base64,{PNG_B64}"},
    ]
    assert codex_image_parts(tuple(raw)) == codex_image_parts(raw)


def test_codex_turn_without_sandbox_keeps_inline() -> None:
    images = [_Attachment("image/png", PNG)]
    assert inline_image_wire.codex_turn_image_parts(images, None) == codex_image_parts(images)


def test_codex_turn_local_images(tmp_path: Path) -> None:
    images = [
        {"mime": "image/png", "data": PNG_B64},
        _Attachment("image/jpeg", b"jpeg"),
        _Attachment("image/gif", b"gif"),
        _Attachment("image/webp", b"webp"),
        _Attachment("image/other", b"other"),
    ]
    parts = inline_image_wire.codex_turn_image_parts(images, tmp_path)
    directory = tmp_path.resolve() / "images"
    assert S_IMODE(directory.stat().st_mode) == 0o700
    expected = [(".png", PNG), (".jpg", b"jpeg"), (".gif", b"gif"), (".webp", b"webp"), (".bin", b"other")]
    for part, (suffix, data) in zip(parts, expected, strict=True):
        path = Path(part["path"])
        assert part == {"type": "localImage", "path": str(path)}
        assert path.parent == directory and path.suffix == suffix
        assert S_IMODE(path.stat().st_mode) == 0o600
        assert path.read_bytes() == data


@pytest.mark.parametrize("leaf", ["sandbox", "images"])
def test_codex_turn_rejects_directory_symlink(tmp_path: Path, leaf: str) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / leaf
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        inline_image_wire.codex_turn_image_parts([_Attachment("image/png", PNG)], link if leaf == "sandbox" else tmp_path)
    assert not list(target.iterdir())


def test_codex_turn_write_failure_rolls_back_only_this_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = _Attachment("image/png", PNG)
    previous = inline_image_wire.codex_turn_image_parts([image], tmp_path)
    original_open = os.open
    created = 0

    def fail_second_open(path: str, flags: int, *args: Any, **kwargs: Any) -> int:
        nonlocal created
        if flags & os.O_CREAT:
            created += 1
            if created == 2:
                raise OSError("disk full")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", fail_second_open)
    with pytest.raises(OSError, match="disk full"):
        inline_image_wire.codex_turn_image_parts([image, image], tmp_path)
    first = Path(previous[0]["path"])
    assert list(first.parent.iterdir()) == [first]
    assert first.read_bytes() == PNG


# --- encode_codex_v2_turn / CodexAppServerDriver.encode_turn -------------


def _fake_driver(monkeypatch: pytest.MonkeyPatch) -> Any:
    mod = ctx_mod
    monkeypatch.delenv("BRIDGE_CODEX_REASONING_SUMMARY", raising=False)
    monkeypatch.setattr(mod, "read_live_fast_flag", lambda env: None)
    monkeypatch.setattr(mod, "effective_env_for_service_tier", lambda env: {})
    monkeypatch.setattr(mod, "_zero_canon", lambda ctx, current: False)
    monkeypatch.setattr(mod, "enrich_service_tier_params", lambda params, **_: params)
    monkeypatch.setattr(mod, "resolve_native_mcp_turn", lambda *a, **kw: (None, None))
    monkeypatch.setattr(
        mod,
        "build_turn_params",
        lambda prompt, ctx, zc: {"threadId": "th", "input": [{"type": "text", "text": prompt}]},
    )
    phase = next(p for p in mod.ProtocolPhase if p is not mod.ProtocolPhase.FAILED)
    state = SimpleNamespace(
        thread_id="th", zero_canon=False, requested_model="gpt-6.1-sol",
        epoch=1, phase=phase, error_code=None,
    )

    def apply(event: Any) -> list[SimpleNamespace]:
        return [SimpleNamespace(kind=mod.EffectKind.SEND_FRAME, payload=event.payload)]

    return SimpleNamespace(
        _state=state,
        _last_turn_state=None,
        _ctx=lambda: SimpleNamespace(last_turn_proof=None, turn_proof=None, commentary_tracker=None),
        _apply=apply,
    )


def _v2(driver: Any, ctx: dict[str, Any]) -> dict[str, Any]:
    return json.loads(ctx_mod.encode_codex_v2_turn(driver, "hi", ctx))


def test_encode_v2_without_images_has_no_extra_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _fake_driver(monkeypatch)
    for ctx in ({}, {"images": []}, {"images": [{"mime": "text/plain", "data": PNG}]}):
        params = _v2(driver, ctx)
        assert params["input"] == [TEXT_PART]
        # `summary` — штатное поле wire-контракта turn/start (инцидент 720s/840s:
        # без него app-server не стримит reasoning-сводки).
        assert set(params) == {"threadId", "input", "exec_plan", "summary"}


def test_encode_v2_with_images(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _fake_driver(monkeypatch)
    params = _v2(driver, {"images": [{"mime": "image/png", "data": PNG}]})
    assert params["input"] == [TEXT_PART, IMAGE_PART]


def test_encode_v2_summary_env_and_ctx_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """C5/C6 (Совет R1): источник summary — os.environ (daemon kill-switch) + явный ctx override."""
    driver = _fake_driver(monkeypatch)
    assert _v2(driver, {})["summary"] == "auto"
    monkeypatch.setenv("BRIDGE_CODEX_REASONING_SUMMARY", "concise")
    assert _v2(driver, {})["summary"] == "concise"
    assert _v2(driver, {"reasoning_summary": "none"})["summary"] == "none"
    with pytest.raises(ValueError):
        _v2(driver, {"reasoning_summary": "verbose"})
    with pytest.raises(ValueError):
        _v2(driver, {"reasoning_summary": 1})


def test_driver_encode_turn_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _fake_driver(monkeypatch)
    ctx: dict[str, Any] = {"thread_id": "th", "images": [{"mime": "image/png", "data": PNG}]}
    self_ = cast(Any, SimpleNamespace(_next_id=1))
    wire = json.loads(CodexAppServerDriver.encode_turn(self_, "hi", ctx))
    assert wire["params"]["input"] == _v2(driver, ctx)["input"] == [TEXT_PART, IMAGE_PART]
    plain = json.loads(CodexAppServerDriver.encode_turn(self_, "hi", {"thread_id": "th"}))
    assert plain["params"]["input"] == [TEXT_PART]


def test_encoders_share_sandbox_without_collisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = {"thread_id": "th", "images": [_Attachment("image/png", PNG)], "turn_sandbox": str(tmp_path)}
    v2 = _v2(_fake_driver(monkeypatch), ctx)
    legacy = json.loads(CodexAppServerDriver().encode_turn("hi", ctx))["params"]
    paths: set[Path] = set()
    for params in (v2, legacy):
        prompt, image = params["input"]
        assert prompt == TEXT_PART
        assert image["type"] == "localImage" and "url" not in image
        path = Path(image["path"])
        assert path.parent == tmp_path.resolve() / "images"
        assert path.read_bytes() == PNG
        paths.add(path)
    assert len(paths) == 2


# --- image_proof_reason на реальном fleet.json ---------------------------


@pytest.fixture(scope="module")
def compiled() -> tuple[Any, Any]:
    fleet = compile_from_disk(kinds=ADAPTER_KINDS, now=NOW).fleet
    catalog = build_catalog(fleet, ADAPTER_KINDS, mode="strict", constraints_enabled=False)
    return fleet, catalog


def _hasher(result: str) -> Callable[[str], str]:
    def hash_path(path: str) -> str:
        path_str = str(path)
        if path_str.endswith("/.local/bin/codex"):
            return result
        if "codex-darwin-arm64" in path_str:
            return "6d04966587a2a8e4673cb93d1e2ea42c750b272b30abfa03c69e70a32012dd53"
        return ""

    return hash_path


def _reason(
    compiled: tuple[Any, Any],
    name: str,
    effort: str,
    sha: str = CODEX_SHA,
    patch: dict[str, object] | None = None,
) -> str:
    fleet, catalog = compiled
    model = copy.deepcopy(catalog["models"][name])
    model["images"]["proof"].update(patch or {})
    return image_proof_reason(model, effort, fleet=fleet, file_sha256=_hasher(sha), method_impl_version=1)


@pytest.mark.parametrize(("name", "efforts"), MODELS)
def test_catalog_confirms_codex_models(compiled: tuple[Any, Any], name: str, efforts: list[str]) -> None:
    model = compiled[1]["models"][name]
    assert model["input"] == ["text", "image"]
    assert model["images"]["status"] == "confirmed"
    assert model["images"]["method"] == "codex-inline-image"
    assert model["images"]["proof"]["efforts_proven"] == efforts


@pytest.mark.parametrize(("name", "efforts"), MODELS)
def test_proof_accepts_every_proven_effort(compiled: tuple[Any, Any], name: str, efforts: list[str]) -> None:
    for effort in efforts:
        assert _reason(compiled, name, effort) == "", (name, effort)


@pytest.mark.parametrize(("name", "efforts"), MODELS)
def test_proof_rejects_wrong_binary_sha(compiled: tuple[Any, Any], name: str, efforts: list[str]) -> None:
    assert _reason(compiled, name, efforts[0], sha="0" * 64) == "binary_sha"


def test_proof_rejects_unproven_effort(compiled: tuple[Any, Any]) -> None:
    assert _reason(compiled, "gpt-6.1-terra", "max") == "effort"


@pytest.mark.parametrize(("name", "efforts"), MODELS)
def test_proof_rejects_impl_version_and_formats(compiled: tuple[Any, Any], name: str, efforts: list[str]) -> None:
    assert _reason(compiled, name, efforts[0], patch={"impl_version": 99}) == "impl_version"
    assert _reason(compiled, name, efforts[0], patch={"formats": []}) == "formats"


def test_terra_supports_images() -> None:
    assert supports_images(None, "gpt-6.1-terra") is True


def _dispatch(method: str, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, object], dict[str, Any]]:
    from types import SimpleNamespace

    from core import http_post_dispatch

    seen: dict[str, object] = {}

    def resolve(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(value="k", keyed=True, route="keyed")

    def overhead(_tools: object, _choice: object, has_images: bool) -> int:
        seen["overhead_images"] = has_images
        return 0

    def guard(*_args: object) -> tuple[int, str, int]:
        return (1, "-", 1)

    def tools(*_args: object) -> list[object]:
        return []

    def transcribe(_route: object, _ctx: object, _tools: object, _choice: object, imgs: object) -> str:
        seen["transcribed_images"] = imgs
        return "T"

    monkeypatch.setattr(http_post_dispatch, "_native_tools", tools)
    monkeypatch.setattr(http_post_dispatch, "safe_transcribe", transcribe)
    host = SimpleNamespace(
        RPC_NAMESPACE="ns", SOURCES_CACHE_KEY_ONLY="src", resolve_chat_key=resolve, compute_tools_budget_overhead=overhead
    )
    handler = SimpleNamespace(_prompt_guard=guard, _instr_truncated=True)
    route = SimpleNamespace(
        request={"tool_choice": None}, host=host, handler=handler,
        model={"images": {"method": method}}, model_id="gpt-6.1-sol", model_len=1,
    )
    ctx: dict[str, Any] = {"images": [{"mime": "image/png", "data": PNG}], "messages": [], "cwd": "/work"}
    render = http_post_dispatch._render_native  # pyright: ignore[reportPrivateUsage]
    assert render(cast(Any, route), ctx, object())
    return seen, ctx


def test_codex_inline_skips_attachments_section(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, ctx = _dispatch("codex-inline-image", monkeypatch)
    assert seen["transcribed_images"] == []
    assert seen["overhead_images"] is False
    assert len(ctx["images"]) == 1


@pytest.mark.parametrize("method", ["passthrough-image-url", "workspace-read"])
def test_passthrough_and_workspace_keep_attachments_section(method: str, monkeypatch: pytest.MonkeyPatch) -> None:
    seen, ctx = _dispatch(method, monkeypatch)
    assert seen["transcribed_images"] == ctx["images"]
    assert seen["overhead_images"] is True
