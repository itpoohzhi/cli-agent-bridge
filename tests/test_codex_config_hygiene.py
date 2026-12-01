"""Тесты CLI-гигиены codex config: строго на tmp_path-копиях, боевой ~/.codex не трогаем."""

from __future__ import annotations

import json
import runpy
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "scripts" / "codex_config_hygiene.py"
BROKEN: tuple[str, ...] = runpy.run_path(str(_SCRIPT))["BROKEN_MCP_SERVERS"]
WORKING = ("memory", "sequential-thinking", "desktop-commander", "playwright", "github", "context7")
SECRET_VALUE = "sk-secret-value-123"
COMMENT = "# важный комментарий — сохранить"

CONFIG = "\n".join(
    [
        'model_reasoning_effort = "high"',
        "",
        COMMENT,
        "[shell_environment_policy]",
        'inherit = "core"',
        "[shell_environment_policy.set]",
        f'OPENAI_API_KEY = "{SECRET_VALUE}"',
        'SAFE = "ok"',
        "",
        "[mcp_servers.time]",
        'command = "uvx"',
        "[mcp_servers.time.env]",
        'TZ = "UTC"',
        "",
        '[mcp_servers."computer-use"]',
        'command = "npx"',
        '[mcp_servers."computer-use".env]',
        'FOO = "bar"',
        "",
        *[f'[mcp_servers.{n}]\ncommand = "uvx"\n' for n in ("fetch", "git", "openaiDeveloperDocs")],
        *[f"[mcp_servers.{n}]\ncommand = \"uvx\"\n" for n in WORKING],
        *[f"[plugins.{n}]\nenabled = true\n" for n in ("alpha", "beta", "gamma")],
        *[f'[projects."/tmp/{n}"]\ntrust_level = "trusted"\n' for n in ("a", "b")],
    ]
)


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG, encoding="utf-8")
    return path


def _run(cfg: Path, *extra: str, backup: Path | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(_SCRIPT), "--config", str(cfg), *extra]
    if backup is not None:
        cmd += ["--backup-dir", str(backup)]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)


def test_check_read_only_audit_and_secret_masking(config: Path, tmp_path: Path) -> None:
    before = config.read_bytes()
    mtime = config.stat().st_mtime_ns
    backup = tmp_path / "backups"
    proc = _run(config, "--check", "--json", backup=backup)
    assert proc.returncode == 1, proc.stderr
    report = json.loads(proc.stdout)
    assert report["mcp_total"] == len(BROKEN) + len(WORKING)
    assert report["mcp_broken_present"] == sorted(BROKEN)
    assert report["mcp_working"] == sorted(WORKING)
    assert report["plugins_count"] == 3
    assert report["projects_trust_count"] == 2
    assert report["model_reasoning_effort"] == "high"
    assert "shell_environment_policy.set.OPENAI_API_KEY" in report["plaintext_secrets"]
    assert SECRET_VALUE not in proc.stdout + proc.stderr
    assert config.read_bytes() == before
    assert config.stat().st_mtime_ns == mtime
    assert not backup.exists()


def test_check_clean_config_exit_zero(tmp_path: Path) -> None:
    cfg = tmp_path / "clean.toml"
    cfg.write_text('model_reasoning_effort = "low"\n[mcp_servers.memory]\ncommand = "uvx"\n', encoding="utf-8")
    proc = _run(cfg, "--json")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["mcp_broken_present"] == [] and report["plaintext_secrets"] == []


def test_apply_removes_only_broken_and_preserves_rest(config: Path, tmp_path: Path) -> None:
    proc = _run(config, "--apply", "--json", backup=tmp_path / "backups")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert sorted(report["removed"]) == sorted(BROKEN)
    assert report["read_back_ok"] is True
    text = config.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert sorted(data["mcp_servers"]) == sorted(WORKING)
    assert len(data["plugins"]) == 3 and len(data["projects"]) == 2
    assert data["model_reasoning_effort"] == "high"
    assert data["shell_environment_policy"]["set"]["OPENAI_API_KEY"] == SECRET_VALUE
    assert COMMENT in text
    assert "TZ" not in text and "FOO" not in text
    assert "[mcp_servers.time]" not in text and '[mcp_servers."computer-use"]' not in text


def test_backup_exact_bytes_and_permissions(config: Path, tmp_path: Path) -> None:
    original = config.read_bytes()
    backup = tmp_path / "backups"
    proc = _run(config, "--apply", backup=backup)
    assert proc.returncode == 0, proc.stderr
    files = list(backup.iterdir())
    assert len(files) == 1
    assert files[0].name.startswith("config-") and files[0].name.endswith(".toml")
    assert files[0].stat().st_mode & 0o777 == 0o600
    assert files[0].read_bytes() == original


def test_apply_idempotent_and_preserves_mode(config: Path, tmp_path: Path) -> None:
    config.chmod(0o640)
    backup = tmp_path / "backups"
    first = _run(config, "--apply", "--json", backup=backup)
    assert first.returncode == 0, first.stderr
    cleaned = config.read_bytes()
    second = _run(config, "--apply", "--json", backup=backup)
    assert second.returncode == 0, second.stderr
    report = json.loads(second.stdout)
    assert report["removed"] == [] and report["read_back_ok"] is True
    assert report["backup"] is None
    assert len(list(backup.iterdir())) == 1  # повторный --apply не создаёт второй бэкап
    assert config.read_bytes() == cleaned
    assert config.stat().st_mode & 0o777 == 0o640
    tomllib.loads(config.read_text(encoding="utf-8"))


def test_comment_attached_to_working_section_preserved(tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        '[mcp_servers.time]\ncommand = "uvx"\n\n# комментарий к memory\n[mcp_servers.memory]\ncommand = "uvx"\n',
        encoding="utf-8",
    )
    proc = _run(cfg, "--apply", backup=tmp_path / "b")
    assert proc.returncode == 0, proc.stderr
    text = cfg.read_text(encoding="utf-8")
    assert "# комментарий к memory" in text
    assert "[mcp_servers.time]" not in text
    assert sorted(tomllib.loads(text)["mcp_servers"]) == ["memory"]


def test_invalid_toml_refused_without_damage(tmp_path: Path) -> None:
    cfg = tmp_path / "broken.toml"
    raw = b'[mcp_servers.time\ncommand = "uvx"\n'
    cfg.write_bytes(raw)
    backup = tmp_path / "backups"
    for mode in ("--apply", "--check"):
        proc = _run(cfg, mode, backup=backup)
        assert proc.returncode == 2
        assert cfg.read_bytes() == raw
    assert not backup.exists()


def test_apply_preserves_project_header_with_brackets(tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        '[mcp_servers.time]\ncommand = "uvx"\n[projects."/Users/dev/app/[id]"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )
    proc = _run(cfg, "--apply", "--json", backup=tmp_path / "b")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["removed"] == ["time"] and report["read_back_ok"] is True
    text = cfg.read_text(encoding="utf-8")
    assert '[projects."/Users/dev/app/[id]"]' in text
    data = tomllib.loads(text)
    assert data["projects"]["/Users/dev/app/[id]"]["trust_level"] == "trusted"
    assert "time" not in data.get("mcp_servers", {})


def test_apply_invariant_violation_fails_closed(
    config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    backup = tmp_path / "backups"
    original = config.read_bytes()
    monkeypatch.syspath_prepend(str(_SCRIPT.parent))
    import codex_config_hygiene as mod

    def corrupt(text: str) -> tuple[str, list[str]]:
        return text.replace('model_reasoning_effort = "high"', 'model_reasoning_effort = "low"'), ["time"]

    monkeypatch.setattr(mod, "strip_broken_tables", corrupt)
    rc = mod.main(["--config", str(config), "--apply", "--json", "--backup-dir", str(backup)])
    assert rc == 2
    report = json.loads(capsys.readouterr().out)
    assert report["read_back_ok"] is False and report["backup"] is None
    assert config.read_bytes() == original
    assert not backup.exists()


def test_secret_heuristic_token_boundaries(tmp_path: Path) -> None:
    secrets = {
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-fake",
        "OPENAI_API_KEY": "sk-openai-fake",
        "MY_SECRET": "secret-fake",
        "DB_PASSWORD": "password-fake",
        "AUTH_TOKEN": "auth-token-fake",
    }
    lines = ['cli_auth_credentials_store = "file"', 'NODE_TLS_REJECT_UNAUTHORIZED = "0"']
    lines += [f'{k} = "{v}"' for k, v in secrets.items()]
    cfg = tmp_path / "c.toml"
    cfg.write_text("\n".join(lines), encoding="utf-8")
    proc = _run(cfg, "--check", "--json")
    assert proc.returncode == 1, proc.stderr
    report = json.loads(proc.stdout)
    assert sorted(report["plaintext_secrets"]) == sorted(secrets)
    assert all(v not in proc.stdout + proc.stderr for v in secrets.values())