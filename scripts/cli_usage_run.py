"""Opt-in runner usage прямых CLI: `cli_usage_run.py [опции] -- <command> [args...]`.

Тонкий CLI (BND-001): только аргументный контракт и вызов core.cli_usage_runner;
бизнес-логики и vendor routing здесь нет. Sink выключен по умолчанию; включение —
BRIDGE_CLI_USAGE_SINK_ENABLED=1. Покрываются только явные вызовы через этот runner.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.cli_usage_runner import RunMeta, run  # noqa: E402

_DESCRIPTION = """\
Универсальный opt-in runner прямого терминального CLI с fail-open записью usage
в cli-usage.jsonl. Команда передаётся после `--`; stdout стримится без изменений,
stderr наследуется, rc и сигналы ребёнка сохраняются. Sink выключен по умолчанию:
включение BRIDGE_CLI_USAGE_SINK_ENABLED=1; путь — --log-path или
BRIDGE_CLI_USAGE_LOG_PATH; размер хвоста stdout — BRIDGE_CLI_USAGE_TAIL_BYTES
(по умолчанию 65536 байт). Отказ телеметрии никогда не меняет исход CLI."""

_EPILOG = """\
Границы покрытия: учитываются только явные вызовы через этот runner; TUI и вызовы
в обход runner остаются вне покрытия. Вендорские бинари и конфиги
(~/.claude/settings.json, ~/.codex/config.toml), agy-cli.sh и скиллы не изменяются.

Ограничение SIGKILL: runner не перехватывает SIGKILL — эмиссия usage и cleanup
process group при SIGKILL не гарантируются; если этот сценарий критичен, нужен
внешний supervisor. Catchable сигналы (INT/TERM/HUP) пересылаются группе ребёнка."""


def build_parser() -> argparse.ArgumentParser:
    """Аргументный контракт runner (метаданные хода + команда после `--`)."""
    p = argparse.ArgumentParser(prog="cli_usage_run.py", description=_DESCRIPTION,
                                epilog=_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", help="модель вызова")
    p.add_argument("--backend-id", help="backend_id; по умолчанию basename бинаря команды")
    p.add_argument("--route", default="cli-direct", help="route записи (default: cli-direct)")
    p.add_argument("--transport-kind", default="cli-direct", help="transport_kind (default: cli-direct)")
    p.add_argument("--subagent-id", help="идентификатор сабагента")
    p.add_argument("--subagent-role", help="роль сабагента")
    p.add_argument("--request-id", help="request_id; по умолчанию uuid4")
    p.add_argument("--log-path", help="путь cli-usage.jsonl (приоритетнее BRIDGE_CLI_USAGE_LOG_PATH)")
    return p


def split_command(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    """Опции до первого `--`, команда после; без `--` команда пуста."""
    args = list(argv)
    if "--" not in args:
        return args, []
    cut = args.index("--")
    return args[:cut], args[cut + 1:]


def main(argv: Sequence[str] | None = None) -> int:
    """Разобрать аргументы и прогнать команду; rc ребёнка возвращается без изменений."""
    opts, command = split_command(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    ns = parser.parse_args(opts)
    if not command:
        parser.error("нужна команда после --")
    meta = RunMeta(model=ns.model, backend_id=ns.backend_id, route=ns.route,
                   transport_kind=ns.transport_kind, subagent_id=ns.subagent_id,
                   subagent_role=ns.subagent_role, request_id=ns.request_id,
                   log_path=ns.log_path)
    return run(command, meta)


if __name__ == "__main__":
    sys.exit(main())
