"""Доставка документов от валидатора до транспорта без живых профилей."""
from __future__ import annotations

import io
import json
import stat
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

import server
from adapters.agy_config import AgyConfigResolver
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from adapters.agy_turn_resume import ResumeRequest
from adapters.stdio_drivers.agy_pool_eligibility import classify_eligibility
from core import delivery_methods as dm
from core.attachment_contract import (
    PDF_MIME, PPTX_MIME, TEXT_MIME, AttachmentError, AttachmentSet, AttachmentSettings,
)
from core.backend_adapter import ImageAttachment, InlineAttachmentIngress, TurnContext, TurnResult
from core.http_post_context import PostRequestContext
from core.http_post_dispatch import _bind_documents, _native_inputs, _render_native
from core.http_post_routing import PostRoute
from core.stdio_resident.codex_driver import CodexAppServerDriver, CodexAppServerV2Driver
from core.stdio_resident.codex_protocol_fsm import ProtocolPhase, ProtocolState
from scripts.attachment_probe_support import _part, _sample

_LIMITS = {"enabled": True, "documents_enabled": True, "office_enabled": True, "types": ["image/png"]}
_FLEET = {"image_limits": _LIMITS, "backends": {"local": {"kind": "agy"}, "proxy": {"kind": "passthrough"}}}
_TEXT = {"type": "document", "source": {"type": "text", "media_type": TEXT_MIME, "data": "REPORT-71"}}
_URL = "passthrough-image-url"
_CODEX = "codex-inline-image"


def _model(method: str, backend: str = "local") -> dict[str, Any]:
    proof = {"formats": ["image/png"], "efforts_proven": ["high"], "method": method, "impl_version": 1}
    return {"backend": backend, "images": {"method": method, "status": "confirmed", "proof": proof}}


def _request(*parts: dict[str, object]) -> dict[str, Any]:
    return {"messages": [{"role": "user", "content": [{"type": "text", "text": "read"}, *parts]}]}


def _validate(method: str, *parts: dict[str, object]) -> AttachmentSet:
    with dm.attachment_set_scope():
        images = InlineAttachmentIngress()._validate(
            _request(*parts)["messages"], _model(method), "high", (_FLEET, {}, {"image/png": "png"}),
        )
        files = dm.get_active_attachment_set()
        assert files is not None and images is not None and len(images) == files.images_present
        return files


def test_limits_match_fleet_and_default_stdin() -> None:
    fleet = json.loads((Path(__file__).parents[1] / "fleet.json").read_bytes())
    settings = AttachmentSettings()
    for name, value in fleet["image_limits"].items():
        if isinstance(value, (int, float, str)):
            assert getattr(settings, name) == value
    from core.stdio_resident.process_io import _stdin_limit
    with patch.dict("os.environ", {}, clear=True):
        assert _stdin_limit({}) == 272_629_760


@pytest.mark.parametrize("method", [_URL, _CODEX])
def test_mixed_and_document_only(method: str) -> None:
    parts = [_part(*_sample(case)) for case in ("png", "pdf", "pptx")]
    files = _validate(method, *parts, _TEXT)
    assert [b.mime for b in files.blocks] == ["image/png", PDF_MIME, PPTX_MIME, TEXT_MIME]
    assert (files.images_present, files.documents_present) == (1, 3)
    assert _validate(method, {"type": "input_file", "filename": "a.txt", "file_data": "eA=="}).blocks[0].data == b"x"


def test_passthrough_and_pure_images_keep_legacy_behavior() -> None:
    ingress = InlineAttachmentIngress()
    with dm.attachment_set_scope():
        proxy = _model(_URL, "proxy")
        assert dm.resolve_document_mode(proxy, _FLEET) is None
        assert dm.resolve_document_mode(_model(_URL), _FLEET) == "staged"
        assert dm.resolve_document_mode(_model(_CODEX), _FLEET) == "text_extract"
        assert dm.resolve_document_mode(_model("claude-inline-image"), _FLEET) == "inline"
        assert ingress._validate(_request(_TEXT)["messages"], proxy, "", (_FLEET, {}, {})) is None
        for method in (_CODEX, _URL):
            dm.set_active_attachment_set(AttachmentSet())
            parts = _request(_part(*_sample("png")))["messages"]
            assert ingress._validate(parts, _model(method), "", (_FLEET, {}, {})) is None
            assert dm.get_active_attachment_set() is None


@pytest.mark.parametrize("flag", ["enabled", "documents_enabled", "office_enabled"])
def test_document_kill_switches(flag: str) -> None:
    fleet = {"image_limits": {**_LIMITS, flag: False}}
    with dm.attachment_set_scope(), pytest.raises(AttachmentError) as error:
        InlineAttachmentIngress()._validate(
            _request(_part(*_sample("pptx")))["messages"], _model(_CODEX), "", (fleet, {}, {}),
        )
    assert error.value.http_status == 503


def test_security_checks_before_delivery() -> None:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("../bad.xml", "unsafe")
    for mime, data, code in (
        (PPTX_MIME, output.getvalue(), "attachment_zip_slip"),
        (PDF_MIME, b"invalid", "attachment_invalid_structure"),
        ("image/jpeg", _sample("jpeg")[1], "attachment_route_format_not_proved"),
        ("image/png", b"invalid", "attachment_invalid_structure"),
    ):
        with pytest.raises(AttachmentError) as error:
            _validate(_URL, _TEXT, _part(mime, data))
        assert error.value.code == code


def _driver() -> CodexAppServerV2Driver:
    driver = CodexAppServerV2Driver()
    driver._state = ProtocolState(phase=ProtocolPhase.THREAD_READY, thread_id="thread")
    return driver


@pytest.mark.parametrize("v2", [True, False])
def test_direct_codex_user_input(v2: bool, tmp_path: Path) -> None:
    tmp_path = tmp_path / "jobs"
    tmp_path.mkdir()
    files = _validate(_CODEX, _TEXT, _part(*_sample("png")))
    ctx = {"attachment_set": files, "images": dm.inline_image_parts(files, {"image/png": "png"})}
    driver = _driver() if v2 else CodexAppServerDriver()
    with patch("tempfile.tempdir", str(tmp_path)):
        wire = json.loads(driver.encode_turn("read", ctx))
    assert not list(tmp_path.iterdir())
    text, image = wire["params"]["input"]
    assert text["type"] == "text" and "REPORT-71" in text["text"] and "cab-codex-doc-" not in text["text"]
    assert image["type"] == "image" and image["url"].startswith("data:image/png;base64,")


def test_http_codex_prompt_reaches_wire_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "FLEET", _FLEET)
    monkeypatch.setattr(server, "_image_proof_reason", Mock(return_value=""))
    handler = Mock(path="/v1/chat/completions")
    body = _request(_TEXT, _part(*_sample("png")))
    route = PostRoute(PostRequestContext(handler, server), body, "m", "m", 1, _model(_CODEX))
    with dm.attachment_set_scope():
        ctx: dict[str, Any] = {"images": server._collect_images(body, route.model, "high"), "effort": "high", "cwd": ""}
        assert _bind_documents(route, ctx, {})["force_ephemeral"]
        assert _render_native(route, ctx, Mock())
    assert ctx["route"] == "mixed" and "document_prompt" not in ctx
    assert "REPORT-71" in str(ctx["rpc"]) and "base64" not in ctx["prompt"]
    wire = json.loads(_driver().encode_turn(ctx["prompt"], {"images": ctx["images"]}))
    text, image = wire["params"]["input"]
    assert text["text"].count("REPORT-71") == 1 and image["type"] == "image"


@pytest.mark.parametrize("header", ["X-DSH-Chat-Id", "X-Subagent-Id"])
def test_staged_turn_does_not_enter_text_only_pool(header: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "FLEET", _FLEET)
    monkeypatch.setattr(server, "_owner_token_hash", Mock(return_value="test-owner"))
    body = _request(_TEXT)
    handler = Mock(path="/v1/chat/completions", headers={header: "test-chat"})
    handler._context_gate.return_value = (body, None)
    handler._forwarded_env.return_value = None
    adapter = Mock(uses_resident_identity=True)
    adapter.resident_identity_config.return_value = (bytes(32), "agy-stream-json", False)
    route = PostRoute(PostRequestContext(handler, server), body, "m", "m", 1, _model(_URL))
    data: dict[str, Any] = {"effort": "high"}
    with dm.attachment_set_scope(), patch("core.http_post_dispatch._native_backend", return_value=adapter):
        assert _native_inputs(route, data) is adapter
    assert data["conversation_ephemeral"] and data["attachment_set"].documents_present == 1
    assert data["owner_hash"] == "test-owner"
    turn = TurnContext(
        "m", "high", "read", handler=handler, owner_hash=data["owner_hash"],
        resident_identity=data["resident_identity"], conversation_id=data["conversation_id"],
        attachment_set=data["attachment_set"], conversation_ephemeral=data["conversation_ephemeral"],
    )
    decision = classify_eligibility(turn, Mock(), Mock(), check_frame=False)
    assert not decision.eligible and decision.reason == "external_conversation_id"


@pytest.mark.parametrize("mixed", [False, True])
def test_staged_paths_and_cleanup_even_on_failure(tmp_path: Path, mixed: bool) -> None:
    parts = [_TEXT, _part(*_sample("png"))] if mixed else [_TEXT]
    with dm.attachment_set_scope():
        dm.set_active_attachment_set(_validate(_URL, *parts))
        route = Mock(model=_model(_URL), host=Mock(FLEET=_FLEET, _image_proof_reason=Mock(return_value="")))
        data: dict[str, Any] = {"images": (), "effort": "high"}
        _bind_documents(route, data, {})
    if mixed:
        data["images"] = (ImageAttachment("img-1.png", *_sample("png")),)
    ctx = TurnContext("m", prompt="read", **data)
    state = AgyAdapterState("test", tmp_path)
    config = AgyConfigResolver(tmp_path, {"AGY_IMAGE_FALLBACK_ENABLED": "1"})
    resume = Mock()
    runtime = AgyRuntime(state, config, resume=resume)

    def verify(request: ResumeRequest, attempt: object) -> TurnResult:
        path = Path(request.prompt.splitlines()[-1])
        assert path.is_absolute() and path.read_bytes() == b"REPORT-71"
        assert str(path.parent) == request.cwd and str(path.parent) in state.hygiene_images.active_img_dirs
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        if mixed:
            assert str(path.parent / "img-1.png") in request.prompt
            raise RuntimeError("interrupted")
        return TurnResult()

    resume.run.side_effect = verify
    if mixed:
        with pytest.raises(RuntimeError, match="interrupted"):
            runtime.execute_turn(ctx, None)
    else:
        runtime.execute_turn(ctx, None)
    resume.run.assert_called_once()
    assert not state.hygiene_images.active_img_dirs and not list((tmp_path / "img").iterdir())
