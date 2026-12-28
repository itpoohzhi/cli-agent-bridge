from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
SAMPLE = "sample.py"
SAMPLE_TEST = "tests/test_sample.py"
CACHE_ENV = "BRIDGE_DEP_GRAPH_CACHE_DIR"
CACHE_KILL_ENV = "BRIDGE_DEP_GRAPH_CACHE_KILL_SWITCH"
LAYER_ENV = "BRIDGE_DEP_GRAPH_LAYER"
FALLBACK_ENV = "BRIDGE_DEP_GRAPH_FALLBACK_TARGET"
MODE_ENV = "DEP_GRAPH_MODE"
KILL_ENV = "DEP_GRAPH_KILL_SWITCH"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.syspath_prepend(str(TOOLS))
    for key in (CACHE_KILL_ENV, LAYER_ENV, FALLBACK_ENV, MODE_ENV, KILL_ENV):
        monkeypatch.delenv(key, raising=False)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(CACHE_ENV, "")
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / SAMPLE).write_text("VALUE = 1\n", encoding="utf-8")
    (root / SAMPLE_TEST).write_text(
        "from sample import VALUE\n\ndef test_value():\n    assert VALUE == 1\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# Fixture\n", encoding="utf-8")
    for args in (
        ("init", "-q"),
        ("add", "--", "."),
        ("commit", "-qm", "fixture"),
    ):
        subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=root,
            check=True,
            capture_output=True,
        )
    return root


def _invoke(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    import run_affected_tests

    rc = run_affected_tests.main(["--repo", str(repo), "--json", *args])
    output = capsys.readouterr()
    report: dict[str, Any] = json.loads(output.out)
    assert report["schema_version"] == "bridge-dep-graph-selector/v1"
    return rc, report, output.err


def _report(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> dict[str, Any]:
    rc, report, stderr = _invoke(repo, capsys, *args)
    assert rc == 0, (report, stderr)
    return report


def _record_pytest(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], object]]:
    import run_affected_tests

    calls: list[tuple[list[str], object]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["stdout"] is sys.stderr
        assert kwargs["check"] is False
        calls.append((command, kwargs["cwd"]))
        return subprocess.CompletedProcess(command, 7)

    # Replace only the facade's subprocess binding; the core can still invoke Git.
    monkeypatch.setattr(run_affected_tests, "subprocess", SimpleNamespace(run=fake_run))
    return calls


def test_core_import_without_site_packages() -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); import dep_graph_core", str(TOOLS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_private_cache_miss_then_hit(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cache = repo.parent / "cache"
    cache.mkdir(mode=0o700)
    args = ("--paths", SAMPLE, "--cache-dir", str(cache))
    first = _report(repo, capsys, *args)
    second = _report(repo, capsys, *args)
    assert first["cache_status"] == "miss"
    assert second["cache_status"] == "hit"
    assert first["affected_tests"] == second["affected_tests"] == [SAMPLE_TEST]


def test_non_python_skips_build_and_selects_fallback(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cache = repo.parent / "unused-cache"
    report = _report(repo, capsys, "--paths", "README.md", "--cache-dir", str(cache))
    assert report["status"] == "SKIPPED_NO_PYTHON"
    assert report["cache_status"] == "disabled"
    assert report["core_report"]["build_s"] == 0.0
    assert report["fallback_recommended"] is True
    assert report["used_fallback"] is True
    assert report["selected_targets"] == ["tests"]
    assert not cache.exists()


def test_empty_diff_does_not_run_pytest(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_pytest(monkeypatch)
    report = _report(repo, capsys, "--base", "HEAD", "--head", "HEAD", "--run")
    assert report["status"] == "SKIPPED_NO_PYTHON"
    assert report["changed_files"] == []
    assert report["used_fallback"] is False
    assert report["selected_targets"] == []
    assert report["executed"] is False
    assert report["pytest_rc"] is None
    assert calls == []


def test_core_kill_switch_overrides_cli_mode(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(KILL_ENV, "1")
    rc, report, stderr = _invoke(repo, capsys, "--paths", SAMPLE, "--dep-graph-mode", "direct")
    assert rc == 0, stderr
    assert KILL_ENV in stderr
    assert report["status"] == "FALLBACK_MODE_OFF"
    assert report["used_fallback"] is True
    assert report["selected_targets"] == ["tests"]


def test_mode_override_does_not_change_environment(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(MODE_ENV, "off")
    exact = _report(repo, capsys, "--paths", SAMPLE, "--layer", "L1", "--dep-graph-mode", "direct")
    assert exact["selected_targets"] == [SAMPLE_TEST]
    assert exact["used_fallback"] is False
    disabled = _report(repo, capsys, "--paths", SAMPLE)
    assert disabled["status"] == "FALLBACK_MODE_OFF"


def test_l1_exact_and_l2_unresolved_loader(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(LAYER_ENV, "L1")
    exact = _report(repo, capsys, "--paths", SAMPLE)
    assert exact["status"] == "OK"
    assert exact["layer"] == "L1"
    assert exact["used_fallback"] is False
    assert exact["selected_targets"] == [SAMPLE_TEST]
    (repo / SAMPLE).write_text("VALUE = 1\n\ndef load(name):\n    return __import__(name)\n", encoding="utf-8")
    fallback = _report(repo, capsys, "--paths", SAMPLE, "--layer", "L2")
    assert fallback["status"] == "OK"
    assert fallback["layer"] == "L2"
    assert fallback["fallback_recommended"] is True
    assert fallback["used_fallback"] is True
    assert fallback["selected_targets"] == ["tests"]


def test_cache_symlink_is_not_written(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    real_dir = repo.parent / "real-cache"
    real_dir.mkdir(mode=0o700)
    link = repo.parent / "linked-cache"
    link.symlink_to(real_dir, target_is_directory=True)
    report = _report(repo, capsys, "--paths", SAMPLE, "--cache-dir", str(link))
    assert report["cache_status"] == "miss"
    assert "directory error" in report["cache_reason"]
    assert link.is_symlink()
    assert list(real_dir.iterdir()) == []


def test_cache_kill_switch_and_empty_override_do_not_create_dirs(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_cache = repo.parent / "env-cache"
    cli_cache = repo.parent / "cli-cache"
    monkeypatch.setenv(CACHE_ENV, str(env_cache))
    empty = _report(repo, capsys, "--paths", SAMPLE, "--cache-dir", "")
    assert empty["cache_status"] == "disabled"
    assert empty["cache_dir"] is None
    monkeypatch.setenv(CACHE_KILL_ENV, "1")
    killed = _report(repo, capsys, "--paths", SAMPLE, "--cache-dir", str(cli_cache))
    assert killed["cache_status"] == "disabled"
    assert killed["cache_dir"] is None
    assert not env_cache.exists()
    assert not cli_cache.exists()


def test_invalid_head_and_env_layer_return_two(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import run_affected_tests

    prefix = ["--repo", str(repo), "--run"]
    assert run_affected_tests.main([*prefix, "--head", "HEAD"]) == 2
    monkeypatch.setenv(LAYER_ENV, "invalid")
    assert run_affected_tests.main([*prefix, "--paths", SAMPLE]) == 2


@pytest.mark.parametrize("fallback", [False, True])
def test_run_uses_selected_targets_and_returns_pytest_rc(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, fallback: bool,
) -> None:
    calls = _record_pytest(monkeypatch)
    monkeypatch.setenv(FALLBACK_ENV, "env-tests")
    mode = "off" if fallback else "direct"
    rc, report, _ = _invoke(
        repo, capsys, "--run", "--layer", "L1", "--paths", SAMPLE,
        "--dep-graph-mode", mode, "--fallback-target", "cli-tests",
    )
    targets = ["cli-tests"] if fallback else [SAMPLE_TEST]
    assert calls == [([sys.executable, "-m", "pytest", "-q", *targets], repo)]
    assert report["selected_targets"] == targets
    assert report["used_fallback"] is fallback
    assert report["executed"] is True
    assert rc == report["pytest_rc"] == 7


def test_core_error_runs_fallback_only_with_run(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import run_affected_tests

    def broken_core(_argv: list[str]) -> int:
        print(json.dumps({"status": "ERROR", "fallback_reasons": ["synthetic failure"]}))
        return 2

    monkeypatch.setattr(run_affected_tests.core_cli, "main", broken_core)
    monkeypatch.setenv(FALLBACK_ENV, "env-tests")
    calls = _record_pytest(monkeypatch)
    rc, dry, _ = _invoke(repo, capsys, "--paths", SAMPLE)
    assert rc == 2
    assert dry["selected_targets"] == []
    assert dry["executed"] is False
    assert calls == []
    rc, run, _ = _invoke(repo, capsys, "--paths", SAMPLE, "--run")
    assert run["status"] == "ERROR"
    assert run["used_fallback"] is True
    assert run["selected_targets"] == ["env-tests"]
    assert calls == [([sys.executable, "-m", "pytest", "-q", "env-tests"], repo)]
    assert rc == run["pytest_rc"] == 7


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "SKIPPED_NO_PYTHON", "fallback_recommended": False},
        {"status": "SKIPPED_NO_PYTHON", "fallback_recommended": False, "changed_files": None},
        {"status": "SKIPPED_NO_PYTHON", "fallback_recommended": False, "changed_files": "README.md"},
    ],
)
def test_invalid_skipped_report_errors_or_falls_back(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
) -> None:
    import run_affected_tests

    def bad_core(_argv: list[str]) -> int:
        print(json.dumps(payload))
        return 0

    monkeypatch.setattr(run_affected_tests.core_cli, "main", bad_core)
    monkeypatch.setenv(FALLBACK_ENV, "env-tests")
    calls = _record_pytest(monkeypatch)
    rc, dry, _ = _invoke(repo, capsys, "--paths", SAMPLE)
    assert rc == 2
    assert dry["status"] == "ERROR"
    assert dry["fallback_reasons"] == ["invalid_core_report"]
    assert dry["selected_targets"] == []
    assert dry["executed"] is False
    assert calls == []
    rc, run, _ = _invoke(repo, capsys, "--paths", SAMPLE, "--run")
    assert run["status"] == "ERROR"
    assert run["used_fallback"] is True
    assert run["selected_targets"] == ["env-tests"]
    assert calls == [([sys.executable, "-m", "pytest", "-q", "env-tests"], repo)]
    assert rc == run["pytest_rc"] == 7


def test_explicit_empty_changed_files_skips_pytest(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import run_affected_tests

    def empty_core(_argv: list[str]) -> int:
        print(json.dumps({
            "status": "SKIPPED_NO_PYTHON",
            "fallback_recommended": False,
            "changed_files": [],
        }))
        return 0

    monkeypatch.setattr(run_affected_tests.core_cli, "main", empty_core)
    calls = _record_pytest(monkeypatch)
    report = _report(repo, capsys, "--paths", SAMPLE, "--run")
    assert report["status"] == "SKIPPED_NO_PYTHON"
    assert report["changed_files"] == []
    assert report["used_fallback"] is False
    assert report["selected_targets"] == []
    assert report["executed"] is False
    assert report["pytest_rc"] is None
    assert calls == []


@pytest.mark.parametrize("target", ["@args.txt", " @args.txt", "-k"])
def test_rejects_at_and_option_fallback_target(
    repo: Path, monkeypatch: pytest.MonkeyPatch, target: str,
) -> None:
    import run_affected_tests

    calls = _record_pytest(monkeypatch)
    prefix = ["--repo", str(repo), "--paths", SAMPLE, "--run"]
    assert run_affected_tests.main([*prefix, f"--fallback-target={target}"]) == 2
    monkeypatch.setenv(FALLBACK_ENV, target)
    assert run_affected_tests.main(prefix) == 2
    assert calls == []


def test_rejects_at_target_from_core_and_accepts_node_id(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import run_affected_tests

    def core_with(targets: list[str]) -> Callable[[list[str]], int]:
        def _fake(_argv: list[str]) -> int:
            print(json.dumps({
                "status": "OK",
                "fallback_recommended": False,
                "changed_files": [SAMPLE],
                "affected_tests": targets,
            }))
            return 0
        return _fake

    monkeypatch.setenv(FALLBACK_ENV, "env-tests")
    calls = _record_pytest(monkeypatch)
    monkeypatch.setattr(run_affected_tests.core_cli, "main", core_with(["@args.txt"]))
    rc, dry, _ = _invoke(repo, capsys, "--paths", SAMPLE)
    assert rc == 2
    assert dry["status"] == "ERROR"
    assert dry["selected_targets"] == []
    assert calls == []
    rc, run, _ = _invoke(repo, capsys, "--paths", SAMPLE, "--run")
    assert run["used_fallback"] is True
    assert run["selected_targets"] == ["env-tests"]
    assert rc == run["pytest_rc"] == 7
    node_id = f"{SAMPLE_TEST}::test_value"
    monkeypatch.setattr(run_affected_tests.core_cli, "main", core_with([SAMPLE_TEST, node_id]))
    ok = _report(repo, capsys, "--paths", SAMPLE)
    assert ok["status"] == "OK"
    assert ok["selected_targets"] == [SAMPLE_TEST, node_id]


def test_missing_home_disables_default_cache(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing_home(_cls: type[Path]) -> Path:
        raise RuntimeError("home unavailable")

    monkeypatch.delenv(CACHE_ENV, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(missing_home))
    py_report = _report(repo, capsys, "--paths", SAMPLE)
    assert py_report["status"] == "OK"
    assert py_report["cache_status"] == "disabled"
    assert py_report["cache_dir"] is None
    assert py_report["selected_targets"] == [SAMPLE_TEST]
    readme_report = _report(repo, capsys, "--paths", "README.md")
    assert readme_report["status"] == "SKIPPED_NO_PYTHON"
    assert readme_report["cache_status"] == "disabled"
    assert readme_report["cache_dir"] is None
    assert readme_report["used_fallback"] is True
    assert readme_report["selected_targets"] == ["tests"]


def test_whitespace_cache_override_disables_cache(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CACHE_ENV, "   ")
    env_report = _report(repo, capsys, "--paths", SAMPLE)
    assert env_report["cache_status"] == "disabled"
    assert env_report["cache_dir"] is None
    cli_report = _report(repo, capsys, "--paths", SAMPLE, "--cache-dir", "   ")
    assert cli_report["cache_status"] == "disabled"
    assert cli_report["cache_dir"] is None
