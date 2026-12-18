#!/usr/bin/env python3
# pyright: strict
"""CLI-загрузчик процесса моста: common env, runtime-квитанция и execve (Phase 1)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, TextIO, cast

_REPO_ROOT: Final[str] = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from adapters.bridge_runtime_receipt import write_runtime_receipt  # noqa: E402
from core.bridge_env_schema import BridgeEnvError, BridgeProfileName  # noqa: E402
from deploy.bridge_launch_command import LaunchSpec, build_launch_spec  # noqa: E402

EX_CONFIG: Final[int] = 78
_VALUE_FLAGS: Final[frozenset[str]] = frozenset({"--profile", "--root", "--python"})


@dataclass(frozen=True)
class _CliArgs:
    profile: BridgeProfileName
    root: Path
    python_bin: str
    dry_run_json: bool
    server_cmd: tuple[str, ...] | None
    extra_args: tuple[str, ...]


def _extract_server_cmd(first_token: str, rest: Sequence[str]) -> tuple[str, ...]:
    """Извлекает аргументы переопределения команды запуска из `--server-cmd`."""
    if first_token.startswith("--server-cmd="):
        head = first_token.split("=", 1)[1]
        items = ([head] if head else []) + list(rest)
    else:
        items = list(rest)
    if items and items[0] == "--":
        items = items[1:]
    return tuple(items)


def _split_argv(
    raw_argv: Sequence[str],
) -> tuple[list[str], tuple[str, ...] | None, tuple[str, ...]]:
    """Отделяет флаги CLI от `--server-cmd <cmd...>` и хвостовых аргументов после `--`."""
    tokens = list(raw_argv)
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in _VALUE_FLAGS:
            idx += 2
            continue
        if tok == "--server-cmd" or tok.startswith("--server-cmd="):
            return tokens[:idx], _extract_server_cmd(tok, tokens[idx + 1 :]), ()
        if tok == "--":
            after = tokens[idx + 1 :]
            if after and (after[0] == "--server-cmd" or after[0].startswith("--server-cmd=")):
                return tokens[:idx], _extract_server_cmd(after[0], after[1:]), ()
            return tokens[:idx], None, tuple(after)
        idx += 1
    return tokens, None, ()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bridge_start",
        description="Bootstrap bridge effective env, write runtime receipt, and exec server.",
        epilog="Optional override: pass '-- --server-cmd <cmd...>' (or '--server-cmd <cmd...>') to replace server argv.",
    )
    _ = parser.add_argument("--profile", required=True, choices=("hub", "agy"))
    _ = parser.add_argument("--root", required=True, help="Bridge release/entrypoint directory")
    _ = parser.add_argument(
        "--python",
        dest="python_bin",
        default=sys.executable,
        help="Python interpreter path for server.py",
    )
    mode = parser.add_mutually_exclusive_group()
    _ = mode.add_argument(
        "--dry-run-json",
        action="store_true",
        help="Print non-secret JSON summary of effective env, argv, and cwd without exec",
    )
    _ = mode.add_argument(
        "--exec",
        dest="do_exec",
        action="store_true",
        help="Write optional runtime receipt and exec target process (default)",
    )
    return parser


def _parse_cli_args(raw_argv: Sequence[str]) -> _CliArgs:
    flag_tokens, server_cmd, extra_args = _split_argv(raw_argv)
    ns = _build_parser().parse_args(flag_tokens)
    raw_profile = cast(str, ns.profile)
    if raw_profile == "hub":
        profile: BridgeProfileName = "hub"
    elif raw_profile == "agy":
        profile = "agy"
    else:
        raise BridgeEnvError("INVALID_PROFILE", f"unsupported bridge profile: {raw_profile!r}")
    return _CliArgs(
        profile=profile,
        root=Path(cast(str, ns.root)),
        python_bin=cast(str, ns.python_bin),
        dry_run_json=bool(cast(bool, ns.dry_run_json)),
        server_cmd=server_cmd,
        extra_args=extra_args,
    )


def _emit_dry_run_json(spec: LaunchSpec, out_stream: TextIO) -> None:
    payload = spec.to_dry_run_payload()
    _ = out_stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
    out_stream.flush()


def _exec_launch(spec: LaunchSpec) -> int:
    if spec.receipt_path is not None:
        _ = write_runtime_receipt(spec.receipt_path, spec.effective)
    os.chdir(spec.cwd)
    exec_fn = cast(Callable[[str, list[str], Mapping[str, str]], object], os.execve)
    _ = exec_fn(spec.argv[0], list(spec.argv), spec.effective.env_dict())
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Точка входа CLI: строит `LaunchSpec`, печатает dry-run JSON или выполняет execve."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    env_source: Mapping[str, str] = os.environ if base_env is None else base_env
    out_stream: TextIO = sys.stdout if stdout is None else stdout
    err_stream: TextIO = sys.stderr if stderr is None else stderr
    try:
        args = _parse_cli_args(raw_argv)
        spec = build_launch_spec(
            profile=args.profile,
            repo_root=args.root,
            python_bin=args.python_bin,
            base_env=env_source,
            extra_args=args.extra_args,
            server_cmd=args.server_cmd,
        )
        if args.dry_run_json:
            _emit_dry_run_json(spec, out_stream)
            return 0
        return _exec_launch(spec)
    except BridgeEnvError as exc:
        _ = err_stream.write(f"bridge_start error code={exc.code}\n")
        err_stream.flush()
        return EX_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())
