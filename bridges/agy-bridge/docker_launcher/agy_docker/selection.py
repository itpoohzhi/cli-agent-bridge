"""Slot selection snapshots and non-secret runtime identity derivation.

Token validation uses stat metadata only, never token contents.
Tokens sharing an inode with the host token fail closed.
Selection file replacements produce fresh selection epochs.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

from .contracts import DockerConfig, FallbackReason, RuntimeIdentity, SlotSnapshot
from .state_runtime import build_slot_runtime_state_plan

_SLOT_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")
_TOKEN_REL: tuple[str, ...] = (".gemini", "jetski-standalone-oauth-token")
TOKEN_REL = _TOKEN_REL
_GENERATION_NAME = ".slot-generation"
_GENERATION_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_MAX_SLOT_NAME = 32
_CONFIG_DIGEST_CHARS = 12
_IDENTITY_DIGEST_CHARS = 16


def _epoch_of(st: os.stat_result) -> str:
    """Identity of the selection file instance (mtime_ns + inode + size)."""
    return f"{st.st_mtime_ns}:{st.st_ino}:{st.st_size}"


def _first_line(path: Path) -> str | None:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.readline().strip()
    except OSError:
        return None


def _is_off(raw: str) -> bool:
    return not raw or raw.lower() == "off"


def _is_safe_name(raw: str) -> bool:
    if raw in {".", ".."} or not (1 <= len(raw) <= _MAX_SLOT_NAME):
        return False
    return _SLOT_NAME_RE.fullmatch(raw) is not None


def _slot_dir_reason(slot_dir: Path) -> FallbackReason:
    """A slot dir must be a real, private (0o700) directory owned by the caller."""
    if slot_dir.is_symlink() or (slot_dir / ".gemini").is_symlink():
        return FallbackReason.SLOT_UNSAFE
    try:
        st = slot_dir.stat()
    except OSError:
        return FallbackReason.SLOT_UNPROVISIONED
    if not stat.S_ISDIR(st.st_mode):
        return FallbackReason.SLOT_UNSAFE
    if st.st_uid != os.getuid() or (st.st_mode & 0o777) != 0o700:
        return FallbackReason.SLOT_UNSAFE
    return FallbackReason.NONE


def _token_reason(token: Path, host_token_path: Path | None) -> FallbackReason:
    """Classify the slot token by metadata only; the file is never opened."""
    if token.is_symlink():
        return FallbackReason.SLOT_UNSAFE
    try:
        st = token.stat()
    except OSError:
        return FallbackReason.SLOT_UNPROVISIONED
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        return FallbackReason.SLOT_UNSAFE
    host = host_token_path if host_token_path is not None else Path.home().joinpath(*_TOKEN_REL)
    try:
        host_st = host.stat()
    except OSError:
        return FallbackReason.NONE
    if (st.st_dev, st.st_ino) == (host_st.st_dev, host_st.st_ino):
        return FallbackReason.SLOT_UNSAFE
    return FallbackReason.NONE


def _read_generation(slot_dir: Path) -> str:
    """Read the non-secret generation marker; invalid or absent means ``0``."""
    path = slot_dir / _GENERATION_NAME
    try:
        if path.is_symlink() or not path.is_file():
            return "0"
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "0"
    return text if _GENERATION_RE.fullmatch(text) is not None else "0"


def _select_slot(
    cfg: DockerConfig,
    raw: str,
    epoch: str,
    host_token_path: Path | None,
) -> SlotSnapshot:
    """Apply identical validation to file-based and explicit selections."""
    if not _is_safe_name(raw):
        return SlotSnapshot(raw, raw, None, None, "", epoch, FallbackReason.INVALID_SLOT, True)
    slot_dir = cfg.slots_root / raw
    dir_reason = _slot_dir_reason(slot_dir)
    if dir_reason is not FallbackReason.NONE:
        deny = dir_reason is FallbackReason.SLOT_UNSAFE
        return SlotSnapshot(raw, raw, slot_dir, None, "", epoch, dir_reason, deny)
    token = slot_dir.joinpath(*_TOKEN_REL)
    host = host_token_path if host_token_path is not None else cfg.real_home.joinpath(*_TOKEN_REL)
    tok_reason = _token_reason(token, host)
    if tok_reason is not FallbackReason.NONE:
        deny = tok_reason is FallbackReason.SLOT_UNSAFE
        return SlotSnapshot(raw, raw, slot_dir, token, "", epoch, tok_reason, deny)
    generation = _read_generation(slot_dir)
    plan = build_slot_runtime_state_plan(cfg, raw, generation)
    return SlotSnapshot(
        raw, raw, slot_dir, token, generation, epoch, FallbackReason.NONE, False,
        runtime_state_plan=plan,
    )


def read_slot_snapshot(cfg: DockerConfig, host_token_path: Path | None = None) -> SlotSnapshot:
    """Read and validate the CLI slot selection, failing closed on unsafe state."""
    try:
        st = cfg.slot_file.stat()
    except OSError:
        return SlotSnapshot("", "", None, None, "", "absent", FallbackReason.NO_SLOT, False)
    epoch = _epoch_of(st)
    raw = _first_line(cfg.slot_file)
    if raw is None:
        return SlotSnapshot("", "", None, None, "", epoch, FallbackReason.NO_SLOT, False)
    if _is_off(raw):
        return SlotSnapshot(raw, "", None, None, "", f"off:{epoch}", FallbackReason.NO_SLOT, False)
    return _select_slot(cfg, raw, epoch, host_token_path)


def select_slot(
    cfg: DockerConfig,
    slot_name: str,
    host_token_path: Path | None = None,
) -> SlotSnapshot:
    """Validate an explicit slot without reading the selection file."""
    return _select_slot(cfg, slot_name, f"explicit:{slot_name}", host_token_path)


def build_runtime_identity(mode: str, snapshot: SlotSnapshot, cfg: DockerConfig) -> RuntimeIdentity:
    """Derive short non-secret digests describing config, layout and selection."""
    plan = snapshot.runtime_state_plan
    layout_digest = plan.layout.layout_digest if plan is not None else ""
    config_basis = (
        f"{cfg.mode}|{cfg.image}|{cfg.network}|{int(cfg.use_proxy)}|{cfg.proxy_url}|"
        f"{cfg.runtime_state.config_digest}|{layout_digest}"
    )
    config_digest = hashlib.sha256(config_basis.encode("utf-8")).hexdigest()[:_CONFIG_DIGEST_CHARS]
    basis = (
        f"{mode}|{snapshot.slot}|{snapshot.slot_generation}|"
        f"{snapshot.selection_epoch}|{config_digest}"
    )
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:_IDENTITY_DIGEST_CHARS]
    return RuntimeIdentity(
        mode=mode,
        slot=snapshot.slot,
        slot_generation=snapshot.slot_generation,
        selection_epoch=snapshot.selection_epoch,
        config_digest=config_digest,
        digest=digest,
    )
