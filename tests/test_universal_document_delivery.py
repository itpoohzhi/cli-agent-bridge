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
from core.http_post_dispatch import (
    _bind_documents, _native_inputs, _passthrough, _render_native, _run_native_scoped, dispatch_route,
)
from core.http_post_routing import PostRoute
from core.stdio_resident.codex_driver import CodexAppServerDriver, CodexAppServerV2Driver
from core.stdio_resident.codex_protocol_fsm import ProtocolPhase, ProtocolState
from core.turn_dispatch import dispatch_turn
from scripts.attachment_probe_support import _part, _sample

_LIMITS = {"enabled": True, "documents_enabled": True, "office_enabled": True, "types": ["image/png"]}
_FLEET = {"image_limits": _LIMITS, "backends": {"local": {"kind": "agy", "supports_staged_documents": True}, "proxy": {"kind": "passthrough"}}}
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
        assert _stdin_limit({}) == 255_852_544
    encoded = ((settings.max_total_attachment_bytes + 2) // 3) * 4
    assert settings.max_body_bytes - encoded == 16 << 20
    assert fleet["backends"]["agy"]["supports_staged_documents"] is True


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
        assert ingress._validate(_request()["messages"], _model("claude-inline-image"), "", (_FLEET, {}, {})) == []
        for method in (_CODEX, _URL):
            for body in (_request(), _request(_part(*_sample("png")))):
                dm.set_active_attachment_set(AttachmentSet())
                assert ingress._validate(body["messages"], _model(method), "", (_FLEET, {}, {})) is None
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


@pytest.mark.parametrize("flag", [None, False, True])
def test_staging_requires_explicit_capability(flag: bool | None) -> None:
    backend: dict[str, object] = {"kind": "agy"}
    if flag is not None:
        backend["supports_staged_documents"] = flag
    fleet = {"backends": {"local": backend}}
    assert dm.resolve_document_mode(_model(_URL), fleet) == ("staged" if flag else None)


def test_unsupported_document_mode_rejected() -> None:
    with dm.attachment_set_scope():
        dm.set_active_attachment_set(_validate(_CODEX, _TEXT))
        with patch("core.http_post_dispatch.resolve_document_mode", return_value="unsupported"), \
             pytest.raises(AttachmentError, match="Unsupported document mode: unsupported") as err:
            _bind_documents(Mock(), {}, {})
        assert err.value.code == "attachment_type_not_allowed"


def test_office_slot_only_during_conversion() -> None:
    ingress = InlineAttachmentIngress()
    settings = AttachmentSettings(office_enabled=True, heavy_admission_enabled=True)
    admission = ingress._admission_for(settings)
    files = _validate(_CODEX, _part(*_sample("pptx")))
    pdf = _validate(_CODEX, _part(*_sample("pdf"))).blocks[0]
    observed: list[int | float] = []

    def observe(result: Any) -> Any:
        observed.append(admission.snapshot()["office_inflight"])
        return result

    with patch("core.backend_adapter.convert_office", side_effect=lambda *_: observe(pdf)), \
         patch("core.document_materializer._pdf_text", side_effect=lambda *a, **kw: observe(("converted", ""))):
        assert "converted" in ingress.extract_prompt(files, settings)
    assert observed == [1, 0]


def test_passthrough_preserves_documents_and_adjacent_image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "FLEET", _FLEET)
    handler = Mock(path="/v1/chat/completions")
    image = _part(*_sample("png"))
    body = _request(_TEXT, {"type": "input_file", "filename": "/private/secret.pdf", "file_data": "QUJDRA=="}, image)
    expected = json.loads(json.dumps(body["messages"]))
    ingress = PostRequestContext(handler, server)
    route = PostRoute(ingress, body, "m", "m", 1, _model(_URL, "proxy"))
    assert dm.resolve_document_mode(route.model, _FLEET) is None
    handler._serve_resilient.side_effect = lambda backend, serve: serve()
    with patch("core.http_post_dispatch.log_route"), \
         patch("core.http_post_dispatch._prepare_legacy_passthrough", side_effect=lambda r, b: dict(b.request)), \
         patch("core.http_post_dispatch._apply_passthrough_transforms", side_effect=lambda p, *_: p), \
         patch.object(server, "flag_enabled", return_value=False):
        _passthrough(route, Mock(), None)
    _, raw, prepared, _ = handler._serve_passthrough.call_args.args
    assert json.loads(raw) == prepared
    assert prepared["messages"] == body["messages"] == expected


@pytest.mark.parametrize("v2", [True, False])
@pytest.mark.parametrize("reject", ["", "env", "identity"])
def test_http_codex_prompt_reaches_wire_once(v2: bool, reject: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "FLEET", _FLEET)
    monkeypatch.setattr(server, "_image_proof_reason", Mock(return_value=""))
    monkeypatch.setattr(server, "_owner_token_hash", Mock(return_value="test-owner"))
    handler = Mock(path="/v1/chat/completions", headers={"X-DSH-Chat-Id": "test-chat"})
    handler._attachment_lease = None
    body = _request(_TEXT, _part(*_sample("png")))
    handler._context_gate.return_value = (body, None)
    handler._forwarded_env.return_value = False if reject == "env" else None
    if reject == "identity":
        handler.headers["X-Turn-Id"] = "invalid turn id\n"
    adapter = Mock(uses_resident_identity=True)
    adapter.preflight.return_value = (True, "")
    adapter.resident_identity_config.return_value = (bytes(32), "codex-app-server", False)
    monkeypatch.setattr(server, "BACKENDS", {"local": adapter})
    route = PostRoute(PostRequestContext(handler, server), body, "m", "m", 1, _model(_CODEX))
    prefix = "core.http_post_dispatch."
    ingress = server._inline_attachments
    with patch(prefix + "selected_route_allowed", return_value=True), patch(prefix + "guard_route_payload", return_value=True), \
         patch(prefix + "_resolve_first_progress_snapshot", return_value=None), patch(prefix + "finalize_route_execution"), \
         patch(prefix + "authorize_route_execution", return_value=(None, None)), patch(prefix + "apply_exec_plan_to_ctx", return_value=True), \
         patch(prefix + "_native_parameters", return_value={"effort": "high"}), patch(prefix + "_run_native_scoped") as serve, \
         patch.object(ingress, "extract_prompt", wraps=ingress.extract_prompt) as extract:
        dispatch_route(route)
    handler._forwarded_env.assert_called_once()
    if reject:
        extract.assert_not_called()
        handler._prompt_guard.assert_not_called()
        serve.assert_not_called()
        return
    extract.assert_called_once()
    ctx = serve.call_args.args[1]
    assert ctx["conversation_ephemeral"] and ctx["route"] == "mixed"
    assert "REPORT-71" in str(handler._prompt_guard.call_args.args[0])
    assert "REPORT-71" in str(ctx["rpc"]) and "base64" not in ctx["prompt"]
    driver = _driver() if v2 else CodexAppServerDriver()
    wire = json.loads(driver.encode_turn(ctx["prompt"], {"images": ctx["images"]}))
    text, image = wire["params"]["input"]
    assert text["text"].count("REPORT-71") == 1 and image["type"] == "image"
    assert image["url"].startswith("data:image/png;base64,")


@pytest.mark.parametrize("header", ["X-DSH-Chat-Id", "X-Subagent-Id"])
def test_staged_turn_delivers_attachments_and_skips_text_only_pool(header: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "FLEET", _FLEET)
    monkeypatch.setattr(server, "_owner_token_hash", Mock(return_value="test-owner"))
    body = _request(_TEXT)
    handler = Mock(path="/v1/chat/completions", headers={header: "test-chat"})
    handler._context_gate.return_value = (body, None)
    handler._forwarded_env.return_value = None
    handler._serve_resilient.side_effect = lambda backend, serve: serve()
    handler._serve_json.side_effect = lambda ctx: dispatch_turn(handler, ctx, None)
    adapter = Mock(id="local", kind="agy", adapter_api=1, uses_resident_identity=True)
    adapter.preflight.return_value = (True, "")
    adapter.execute_turn.return_value = TurnResult()
    monkeypatch.setattr(server, "BACKENDS", {"local": adapter})
    monkeypatch.setattr(server, "_is_detached_enabled", lambda: False)
    adapter.resident_identity_config.return_value = (bytes(32), "agy-stream-json", False)
    route = PostRoute(PostRequestContext(handler, server), body, "m", "m", 1, _model(_URL))
    data: dict[str, Any] = {"model": "m", "backend": "local", "effort": "high"}
    with dm.attachment_set_scope(), patch("core.http_post_dispatch.log_route"):
        assert _native_inputs(route, data) is adapter
        assert _render_native(route, data, adapter)
        _run_native_scoped(route, data, adapter)
    assert data["conversation_ephemeral"] and data["attachment_set"].documents_present == 1
    assert data["owner_hash"] == "test-owner"
    adapter.execute_turn.assert_called_once()
    turn = adapter.execute_turn.call_args.args[0]
    assert isinstance(turn, TurnContext)
    assert turn.attachment_set is data["attachment_set"]
    assert turn.attachment_settings is data["attachment_settings"]
    assert turn.attachment_settings is not None and turn.attachment_settings.documents_enabled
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
    assert ctx.attachment_settings is not None and ctx.attachment_settings.documents_enabled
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
    from core.document_materializer import materialize_documents_to_dir
    with patch("adapters.agy_runtime.materialize_documents_to_dir", wraps=materialize_documents_to_dir) as stage:
        if mixed:
            with pytest.raises(RuntimeError, match="interrupted"):
                runtime.execute_turn(ctx, None)
        else:
            runtime.execute_turn(ctx, None)
    assert stage.call_args.args[2] is ctx.attachment_settings
    resume.run.assert_called_once()
    assert not state.hygiene_images.active_img_dirs and not list((tmp_path / "img").iterdir())
