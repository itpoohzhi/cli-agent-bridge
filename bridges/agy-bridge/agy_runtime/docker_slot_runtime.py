"""Bridge-side SSOT facade docker-слотов agy (AD-002 / BUG-B2, RISK-B3).

Решения dispatch/identity/каталогов делегируются пакету ``docker_launcher.agy_docker``:
модуль лишь адаптирует их к turn-контракту моста и не дублирует политику.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from core.agy_auth_metadata import AGY_SLOT_HEADER, is_safe_agy_slot_id
from core.bridge_response_seam import clear_turn_response_headers, set_turn_response_headers
from docker_launcher.agy_docker import slot_keepalive
from docker_launcher.agy_docker.cleanup import reap_orphan_containers
from docker_launcher.agy_docker.contracts import DecisionKind, load_docker_config
from docker_launcher.agy_docker.policy import evaluate_policy
from docker_launcher.agy_docker.selection import (
    build_runtime_identity,
    read_slot_snapshot,
)
from docker_launcher.agy_docker.slot_keepalive import KeepaliveResult
from runtime_state.contracts import RuntimeStateLayout

from .zc_runtime_paths import resolve_agy_runtime_dirs

__all__ = [
    "TurnRuntimeContext",
    "TurnRuntimeRequest",
    "active_docker_slot_label",
    "active_docker_slot_sig",
    "docker_allow_host_checkpoint",
    "ensure_docker_slot_ready",
    "is_docker_launcher",
    "reap_stale_docker_orphans",
    "resolve_turn_runtime",
    "runtime_state_reader_dirs",
    "scope_session_profile",
    "slot_response_headers",
]

_DOCKER_LAUNCHER_NAME = "agy-docker-dispatch.sh"


def runtime_state_reader_dirs(layout: RuntimeStateLayout) -> tuple[tuple[str, Path], ...]:
    return layout.reader_dirs


def slot_response_headers(docker_slot: object, *, peer_is_loopback: bool) -> dict[str, str]:
    """Раскрывать безопасный идентификатор активного слота только loopback peer."""
    slot = is_safe_agy_slot_id(docker_slot)
    return {AGY_SLOT_HEADER: slot} if peer_is_loopback and slot is not None else {}


@dataclass(frozen=True)
class TurnRuntimeRequest:
    """Вход одного turn: launcher, cwd, argv и zero_canon-каталоги."""

    launcher_path: str
    work_dir: str
    argv: tuple[str, ...]
    zero_canon: bool
    clean_home: Path
    zc_home: Path | None = None
    default_conv_dir: Path | None = None
    default_brain_dir: Path | None = None
    req_id: str = ""


@dataclass(frozen=True)
class TurnRuntimeContext:
    """Результат разрешения runtime для turn (docker / host / deny)."""

    decision_kind: str
    reason: str
    docker_slot: str
    slot_sig: str
    identity_digest: str
    effective_cwd: str
    conv_dir: Path | None
    brain_dir: Path | None
    allow_host_checkpoint: bool
    extra_env: dict[str, str]


def ensure_docker_slot_ready(
    slot: str,
    slot_home: Path,
    *,
    auth_root: Path | None = None,
    threshold_s: float = 3000.0,
) -> KeepaliveResult:
    """Вернуть результат keepalive без подмены ошибки переходом на host."""
    return slot_keepalive.ensure_slot_token_fresh(
        slot, slot_home, auth_root=auth_root, threshold_s=threshold_s
    )


def is_docker_launcher(launcher_path: str, env: Mapping[str, str] | None = None) -> bool:
    """True только для docker-dispatch launcher при не выключенном AGY_DOCKER_MODE."""
    if Path(launcher_path).name != _DOCKER_LAUNCHER_NAME:
        return False
    src = os.environ if env is None else env
    return src.get("AGY_DOCKER_MODE", "auto").strip().lower() != "off"


def _slot_state(launcher_path: str, env: Mapping[str, str] | None) -> tuple[str, str]:
    """Пара (метка слота, slot_sig): единый источник для label/sig-хелперов."""
    if not is_docker_launcher(launcher_path, env):
        return ("off", "")
    cfg = load_docker_config(env)
    snap = read_slot_snapshot(cfg)
    usable = snap.error_reason.value == "none" and not snap.deny and bool(cfg.image)
    identity = build_runtime_identity("docker" if usable else "host", snap, cfg)
    return (snap.slot if usable else "off", identity.slot_sig)


def active_docker_slot_sig(launcher_path: str, env: Mapping[str, str] | None = None) -> str:
    """Сигнатура активного runtime; "" для не-docker launcher."""
    return _slot_state(launcher_path, env)[1]


def active_docker_slot_label(launcher_path: str, env: Mapping[str, str] | None = None) -> str:
    """Имя активного docker-слота или "off"."""
    return _slot_state(launcher_path, env)[0]


def _host_dirs(req: TurnRuntimeRequest) -> tuple[Path | None, Path | None]:
    """Host conversations/brain: только для zero_canon, иначе (None, None)."""
    if not req.zero_canon:
        return (None, None)
    return resolve_agy_runtime_dirs(
        True,
        clean_home=req.clean_home,
        zc_home=req.zc_home,
        default_conv_dir=req.default_conv_dir,
        default_brain_dir=req.default_brain_dir,
    )


def _docker_turn_context(
    sandbox_dir: Path,
    context: TurnRuntimeContext,
    layout: RuntimeStateLayout | None,
) -> TurnRuntimeContext:
    """Применить docker-каталоги, scope и заголовки к контексту turn."""
    if (slot := is_safe_agy_slot_id(context.docker_slot)) is not None:
        set_turn_response_headers({AGY_SLOT_HEADER: slot})
    cwd = Path(context.effective_cwd)
    if cwd == sandbox_dir.resolve():
        cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
    if layout is None:
        return context
    dirs = dict(runtime_state_reader_dirs(layout))
    return replace(
        context,
        conv_dir=dirs.get("conversations", context.conv_dir),
        brain_dir=dirs.get("brain", context.brain_dir),
        extra_env={
            **context.extra_env,
            "AGY_DOCKER_RUNTIME_SCOPE": layout.storage_scope_key,
        },
    )


def resolve_turn_runtime(
    req: TurnRuntimeRequest, env: Mapping[str, str] | None = None
) -> TurnRuntimeContext:
    """Единая точка выбора docker/host/deny; keepalive проверяется launcher-ом."""
    clear_turn_response_headers()
    if not is_docker_launcher(req.launcher_path, env):
        conv, brain = _host_dirs(req)
        return TurnRuntimeContext(
            "host", "launcher_not_docker", "off", "", "", req.work_dir, conv, brain, True, {}
        )
    cfg = load_docker_config(env)
    dec = evaluate_policy(cfg, Path(req.work_dir), req.argv)
    if dec.kind is DecisionKind.DOCKER:
        context = TurnRuntimeContext(
            "docker", dec.reason.value, dec.identity.slot, dec.identity.slot_sig,
            dec.identity.digest, str(dec.effective_cwd), dec.conv_dir, dec.brain_dir, False,
            {"AGY_DOCKER_EXPECTED_ID": dec.identity.digest, "AGY_DOCKER_REQ_ID": req.req_id},
        )
        layout = dec.runtime_state_plan.layout if dec.runtime_state_plan is not None else None
        return _docker_turn_context(cfg.sandbox_dir, context, layout)
    if dec.kind is DecisionKind.DENY:
        clear_turn_response_headers()
        return TurnRuntimeContext(
            "deny", dec.reason.value, "off", dec.identity.slot_sig, dec.identity.digest,
            req.work_dir, None, None, False, {},
        )
    clear_turn_response_headers()
    conv, brain = _host_dirs(req)
    extra = {"AGY_DOCKER_EXPECTED_ID": dec.identity.digest}
    if req.req_id:
        extra["AGY_DOCKER_REQ_ID"] = req.req_id
    return TurnRuntimeContext(
        "host", dec.reason.value, "off", dec.identity.slot_sig, dec.identity.digest,
        req.work_dir, conv, brain, True, extra,
    )


def reap_stale_docker_orphans(
    launcher_path: str, env: Mapping[str, str] | None = None
) -> list[str]:
    """Сбор осиротевших контейнеров только для docker-dispatch launcher."""
    if Path(launcher_path).name != _DOCKER_LAUNCHER_NAME:
        return []
    return list(reap_orphan_containers(load_docker_config(env).docker_bin))


def scope_session_profile(
    review_profile: str, launcher_path: str, env: Mapping[str, str] | None = None
) -> str:
    """Скоупит review-профиль сигнатурой слота, чтобы не смешивать runtime."""
    sig = active_docker_slot_sig(launcher_path, env)
    return f"{review_profile}|{sig}" if sig else review_profile


def docker_allow_host_checkpoint(
    launcher_path: str, env: Mapping[str, str] | None = None
) -> bool:
    """Host-checkpoint разрешён только когда активного docker-слота нет."""
    return active_docker_slot_label(launcher_path, env) == "off"
