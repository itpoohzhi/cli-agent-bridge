"""CLI-гигиена конфига Codex: read-only аудит и удаление сломанных MCP-секций (stdlib-only)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BROKEN_MCP_SERVERS = ("time", "fetch", "git", "openaiDeveloperDocs", "computer-use")
SECRET_TOKENS = frozenset({"TOKEN", "SECRET", "PASSWORD", "PASSWD", "APIKEY", "OAUTH", "BEARER", "KEY"})  # границы токенов: KEYRING ≠ KEY
DEFAULT_CONFIG = Path.home() / ".codex" / "config.toml"
DEFAULT_BACKUP_DIR = Path.home() / "work" / "backups" / "codex-hygiene"
_NAME = r"(?:\"([^\"]*)\"|'([^']*)'|([A-Za-z0-9_-]+))"
_HEADER_RE = re.compile(r"^\s*\[\s*mcp_servers\s*\.\s*" + _NAME + r"\s*(?:\.[^\]]*)?\]\s*(?:#.*)?$")
_DOTTED_RE = re.compile(r"^\s*mcp_servers\s*\.\s*" + _NAME + r"\s*[.=]")
_ANY_HEADER_RE = re.compile(r"^\s*\[{1,2}(?:\"(?:\\.|[^\"\\])*\"|'[^']*'|[^\]])*\]{1,2}\s*(?:#.*)?$")


def _secret_paths(node: Any, prefix: str = "") -> list[str]:
    """Пути ключей с plaintext-секретами; сами значения никогда не возвращаются."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, str) and value and any(t in SECRET_TOKENS for t in re.split(r"[^A-Z0-9]+", str(key).upper())):
                found.append(path)
            found.extend(_secret_paths(value, path))
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            found.extend(_secret_paths(value, f"{prefix}[{idx}]"))
    return found


def _audit(data: dict[str, Any]) -> dict[str, Any]:
    mcp = data.get("mcp_servers", {})
    names = sorted(mcp) if isinstance(mcp, dict) else []
    plugins = data.get("plugins", {})
    projects = data.get("projects", {})
    return {
        "mcp_total": len(names),
        "mcp_broken_present": [n for n in names if n in BROKEN_MCP_SERVERS],
        "mcp_working": [n for n in names if n not in BROKEN_MCP_SERVERS],
        "plugins_count": len(plugins) if isinstance(plugins, (dict, list)) else 0,
        "projects_trust_count": len(projects) if isinstance(projects, dict) else 0,
        "model_reasoning_effort": data.get("model_reasoning_effort"),
        "plaintext_secrets": _secret_paths(data),
    }


def _broken_name(line: str) -> str | None:
    match = _HEADER_RE.match(line) or _DOTTED_RE.match(line)
    if match is None:
        return None
    return next(g for g in match.groups() if g is not None)


def strip_broken_tables(text: str) -> tuple[str, list[str]]:
    """Удаляет таблицы сломанных MCP и подтаблицы, сохраняя остальной текст и комментарии."""
    kept: list[str] = []
    removed: list[str] = []
    pending: list[str] = []
    skipping = in_ml = False
    for line in text.splitlines(keepends=True):
        if (line.count('"""') + line.count("'''")) % 2:
            in_ml = not in_ml
        if in_ml:
            if skipping:
                pending.clear()
            else:
                kept.append(line)
            continue
        name = _broken_name(line)
        if _ANY_HEADER_RE.match(line):
            if name is not None and name in BROKEN_MCP_SERVERS:
                skipping = True
                pending.clear()
                if name not in removed:
                    removed.append(name)
                continue
            skipping = False
            kept.extend(pending)
            pending.clear()
        elif skipping:
            if line.strip() == "" or line.lstrip().startswith("#"):
                pending.append(line)
            else:
                pending.clear()
            continue
        elif name is not None and name in BROKEN_MCP_SERVERS:
            if name not in removed:
                removed.append(name)
            continue
        if not skipping:
            kept.append(line)
    return "".join(kept), removed


def _write_backup(raw: bytes, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir / f"config-{stamp}.toml"
    suffix = 0
    while target.exists():
        suffix += 1
        target = backup_dir / f"config-{stamp}-{suffix}.toml"
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(target, 0o600)
    return target


def _atomic_write(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o777
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp")
    try:
        with tmp:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp.name, mode)
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def _expected_after(before: dict[str, Any]) -> dict[str, Any]:
    """Копия before без сломанных MCP-секций; опустевший mcp_servers не ожидается (before не мутируется)."""
    mcp = before.get("mcp_servers")
    kept = {k: v for k, v in mcp.items() if k not in BROKEN_MCP_SERVERS} if isinstance(mcp, dict) else None
    extra = {"mcp_servers": kept} if kept or (isinstance(mcp, dict) and not mcp) else {}
    return {k: v for k, v in before.items() if k != "mcp_servers"} | extra


def _apply(args: argparse.Namespace, raw: bytes, report: dict[str, Any]) -> int:
    cleaned, removed = strip_broken_tables(raw.decode("utf-8"))
    if not removed:
        report.update(backup=None, read_back_ok=True)
        return 0
    report["removed"] = removed
    expected = _expected_after(tomllib.loads(raw.decode("utf-8")))
    try:
        if tomllib.loads(cleaned) != expected:
            print("error: инварианты очистки нарушены: файл не изменён", file=sys.stderr)
            return 2
    except tomllib.TOMLDecodeError as exc:
        print(f"error: результат очистки невалиден: {exc}", file=sys.stderr)
        return 2
    report["backup"] = str(_write_backup(raw, args.backup_dir))
    _atomic_write(args.config, cleaned)
    try:
        if tomllib.loads(args.config.read_bytes().decode("utf-8")) != expected:
            print("error: read-back: содержимое не совпадает с ожидаемым", file=sys.stderr)
            return 2
    except (OSError, ValueError) as exc:
        print(f"error: read-back не удался: {exc}", file=sys.stderr)
        return 2
    report["read_back_ok"] = True
    return 0


def _emit(report: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    print(f"config: {report['config']}")
    print(f"mode: {report['mode']}")
    print(f"mcp_servers: total={report['mcp_total']} working={len(report['mcp_working'])}")
    print("broken_present: " + (", ".join(report["mcp_broken_present"]) or "-"))
    print("working: " + (", ".join(report["mcp_working"]) or "-"))
    print(f"plugins: {report['plugins_count']}")
    print(f"projects_trust: {report['projects_trust_count']}")
    print(f"model_reasoning_effort: {report['model_reasoning_effort']}")
    for path in report["plaintext_secrets"]:
        print(f"WARNING plaintext secret: {path} (значение не выводится)")
    if report["mode"] == "apply":
        print("removed: " + (", ".join(report.get("removed", [])) or "-"))
        print(f"backup: {report.get('backup')}")
        print(f"read_back_ok: {report.get('read_back_ok', False)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Гигиена ~/.codex/config.toml: аудит и удаление сломанных MCP")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="аудит без изменений (режим по умолчанию)")
    modes.add_argument("--apply", action="store_true", help="удалить сломанные MCP-секции с бэкапом")
    parser.add_argument("--json", action="store_true", dest="as_json", help="машинный вывод")
    args = parser.parse_args(argv)
    try:
        raw = args.config.read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"error: {args.config}: {exc}", file=sys.stderr)
        return 2
    report: dict[str, Any] = {"config": str(args.config), "mode": "apply" if args.apply else "check"}
    report.update(_audit(data))
    if args.apply:
        report.update(removed=[], backup=None, read_back_ok=False)
    rc = _apply(args, raw, report) if args.apply else 0
    _emit(report, args.as_json)
    if rc:
        return rc
    return 1 if not args.apply and (report["mcp_broken_present"] or report["plaintext_secrets"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())