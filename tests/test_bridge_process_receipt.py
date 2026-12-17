"""Тесты атомарной runtime-квитанции процесса моста и отсутствия утечек секретов."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from adapters.bridge_runtime_receipt import (
    MAX_RECEIPT_BYTES,
    RECEIPT_SCHEMA_VERSION,
    read_runtime_receipt,
    write_runtime_receipt,
)
from core.bridge_config_domain import EffectiveBridgeConfig, merge_bridge_env
from core.bridge_env_schema import BridgeEnvError, parse_common_env

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_START = REPO_ROOT / "deploy" / "bridge_start.py"


def _build_sample_config(common_env_path: Path) -> EffectiveBridgeConfig:
    raw_lines = [
        'BRIDGE_OPERATION_LEDGER_PATH="/var/tmp/ops.sqlite"',
        'BRIDGE_DURABLE_RETRY_LEDGER="true"',
        'BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB="1024"',
    ]
    parsed = parse_common_env(("\n".join(raw_lines) + "\n").encode("utf-8"), profile="hub")
    return merge_bridge_env(
        profile="hub",
        generation_env={
            "BRIDGE_COMMON_ENV_FILE": str(common_env_path),
            "BRIDGE_PORT": "19882",
            "BRIDGE_KEY": "super-secret-val",
            "AGY_BRIDGE_KEY": "secret-agy",
            "FACTORY_API_KEY": "secret-factory-key",
        },
        common_env=parsed,
        common_env_path=str(common_env_path),
    )


def test_write_and_read_runtime_receipt_atomic_0600_and_zero_secrets(tmp_path: Path) -> None:
    """Атомарная запись 0600, схема, pid/hashes, размер <= 8192 и 0 утечек секретов."""
    root = tmp_path.resolve()
    receipt_path = root / "runtime-receipt.json"
    cfg = _build_sample_config(root / "common.env")

    written = write_runtime_receipt(receipt_path, cfg, pid=42424)
    st = receipt_path.stat()
    assert stat.S_IMODE(st.st_mode) == 0o600
    assert st.st_size <= MAX_RECEIPT_BYTES
    assert list(root.glob(".runtime-receipt.json.*.tmp")) == []

    raw_bytes = receipt_path.read_bytes()
    for secret in (b"super-secret-val", b"secret-agy", b"secret-factory-key", b"BRIDGE_KEY", b"AGY_BRIDGE_KEY"):
        assert secret not in raw_bytes

    loaded = read_runtime_receipt(receipt_path)
    assert loaded == written
    assert loaded.schema_version == RECEIPT_SCHEMA_VERSION
    assert loaded.pid == 42424
    assert loaded.managed is True
    assert loaded.common_env_sha256 == cfg.common_env_sha256
    assert loaded.non_secret_snapshot_sha256 == cfg.non_secret_snapshot_sha256
    assert loaded.operation_ledger_path == "/var/tmp/ops.sqlite"
    assert loaded.durable_retry_ledger is True
    assert loaded.non_secret_env["BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB"] == "1024"

    # Повторная атомарная перезапись сохраняет режим 0600 и обновляет pid.
    updated = write_runtime_receipt(receipt_path, cfg, pid=51515)
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    assert read_runtime_receipt(receipt_path) == updated
    assert read_runtime_receipt(receipt_path).pid == 51515


def test_receipt_trims_oversized_non_secret_env_within_8192_bytes(tmp_path: Path) -> None:
    """Квитанция ужимает крупные несекретные env-значения, гарантируя размер <= 8192 байт."""
    root = tmp_path.resolve()
    receipt_path = root / "bounded.json"
    gen_env = {f"BRIDGE_BULK_{i:02d}": "x" * 900 for i in range(16)}
    gen_env["BRIDGE_KEY"] = "super-secret-val"
    gen_env["AGY_BRIDGE_KEY"] = "secret-agy"
    cfg = merge_bridge_env(profile="hub", generation_env=gen_env, common_env=None)

    written = write_runtime_receipt(receipt_path, cfg, pid=7777)
    raw_bytes = receipt_path.read_bytes()
    assert len(raw_bytes) <= MAX_RECEIPT_BYTES
    assert b"super-secret-val" not in raw_bytes
    assert b"secret-agy" not in raw_bytes
    loaded = read_runtime_receipt(receipt_path)
    assert loaded == written
    assert loaded.non_secret_snapshot_sha256 == cfg.non_secret_snapshot_sha256


def test_read_runtime_receipt_rejects_symlink_and_secret_key(tmp_path: Path) -> None:
    """read_runtime_receipt отвергает symlink и квитанцию с секретным ключом внутри."""
    root = tmp_path.resolve()
    real_receipt = root / "real.json"
    cfg = _build_sample_config(root / "common.env")
    _ = write_runtime_receipt(real_receipt, cfg, pid=1234)

    link = root / "link.json"
    link.symlink_to(real_receipt)
    with pytest.raises(BridgeEnvError) as exc_link:
        _ = read_runtime_receipt(link)
    assert exc_link.value.code == "SYMLINK_FORBIDDEN"

    tampered = root / "tampered.json"
    payload = cast(dict[str, object], json.loads(real_receipt.read_text(encoding="utf-8")))
    non_secret = cast(dict[str, str], payload["non_secret_env"])
    non_secret["BRIDGE_KEY"] = "leaked"
    _ = tampered.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(BridgeEnvError) as exc_secret:
        _ = read_runtime_receipt(tampered)
    assert exc_secret.value.code == "SECRET_KEY_FORBIDDEN"


@pytest.mark.parametrize(("profile", "durable"), [("hub", "true"), ("agy", "false")])
def test_bridge_start_writes_receipt_with_actual_exec_pid_and_no_secrets(
    tmp_path: Path,
    profile: str,
    durable: str,
) -> None:
    """E2E: deploy/bridge_start.py пишет BRIDGE_RUNTIME_RECEIPT_PATH с реальным PID процесса."""
    root = tmp_path.resolve()
    home_dir = root / "home"
    home_dir.mkdir(parents=True)
    common_env = root / f"common-{profile}.env"
    ledger = root / "shared" / f"{profile}-ops.sqlite"
    common_lines = [
        f'BRIDGE_OPERATION_LEDGER_PATH="{ledger}"',
        f'BRIDGE_DURABLE_RETRY_LEDGER="{durable}"',
        'BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB="1024"',
    ]
    _ = common_env.write_text("\n".join(common_lines) + "\n", encoding="utf-8")
    common_env.chmod(0o600)
    receipt_path = root / f"{profile}-receipt.json"
    env = {
        "HOME": str(home_dir),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "BRIDGE_COMMON_ENV_FILE": str(common_env),
        "BRIDGE_RUNTIME_RECEIPT_PATH": str(receipt_path),
        "BRIDGE_KEY": "super-secret-val",
        "AGY_BRIDGE_KEY": "secret-agy",
    }
    proc = subprocess.run(
        [
            sys.executable,
            str(BRIDGE_START),
            "--profile",
            profile,
            "--root",
            str(REPO_ROOT),
            "--python",
            sys.executable,
            "--exec",
            "--server-cmd",
            sys.executable,
            "-c",
            "import os; print(os.getpid())",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    actual_pid = int(proc.stdout.strip())
    assert receipt_path.exists()
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    raw_bytes = receipt_path.read_bytes()
    assert len(raw_bytes) <= MAX_RECEIPT_BYTES
    assert b"super-secret-val" not in raw_bytes
    assert b"secret-agy" not in raw_bytes

    receipt = read_runtime_receipt(receipt_path)
    assert receipt.schema_version == RECEIPT_SCHEMA_VERSION
    assert receipt.profile == profile
    assert receipt.pid == actual_pid
    assert receipt.managed is True
    assert receipt.common_env_sha256 is not None
    assert len(receipt.common_env_sha256) == 64
    assert len(receipt.non_secret_snapshot_sha256) == 64
    assert receipt.operation_ledger_path == str(ledger)
    assert receipt.durable_retry_ledger is (durable == "true")
