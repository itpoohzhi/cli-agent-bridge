"""Unit tests for pure agy security, stderr filter, path guard, and teardown budget."""

from __future__ import annotations

import unicodedata

import pytest

from core.agy_launch_policy import PolicyConfig, decide_launch
from core.agy_path_guard import is_sensitive_path
from core.agy_stderr_filter import filter_agy_stderr_lines, is_benign_agy_stderr_line
from core.teardown_budget import TeardownBudget, select_descendants


@pytest.mark.parametrize(
    ("mode", "cli_mode", "zero_canon", "policy", "expected_skip"),
    [
        ("agent", "auto", False, "scoped", True),
        ("agent", "plan", False, "scoped", True),
        ("agent", "auto", False, "never", False),
        ("agent", "auto", False, "always", True),
        ("ask", "ask", False, "scoped", False),
        ("ask", "ask", False, "always", False),
        ("emulate", "plan", False, "always", False),
        ("plan", "plan", False, "always", False),
        ("agent", "auto", True, "scoped", False),
        ("agent", "auto", True, "always", False),
    ],
)
def test_decide_launch_permission_matrix(
    mode: str,
    cli_mode: str,
    zero_canon: bool,
    policy: str,
    expected_skip: bool,
) -> None:
    dec = decide_launch(
        mode,
        cli_mode,
        zero_canon,
        PolicyConfig(skip_permissions_policy=policy, restrict_tools_in_plan=True),
    )
    assert dec.skip_permissions is expected_skip
    assert dec.restrict_tools is (mode == "plan" or cli_mode == "plan")
    assert f"perm={policy}" in dec.policy_digest_segment


def test_stderr_filter_matches_only_exact_plan_warning() -> None:
    benign = "warning: --mode plan has no effect while slash command expansion is disabled."
    assert is_benign_agy_stderr_line(benign) is True
    assert is_benign_agy_stderr_line("error: interrupted") is False
    assert is_benign_agy_stderr_line(benign + " extra") is False
    kept, dropped = filter_agy_stderr_lines([benign, "fatal: auth failed", benign])
    assert kept == ["fatal: auth failed"]
    assert dropped == 2


def test_path_guard_blocks_case_nfd_ancestor_and_asar() -> None:
    roots = ("/Users/tester/.dsh", "/Users/tester/.config/opencode")
    assert is_sensitive_path("/Users/tester/.DSH/profiles.yaml", roots)[0] is True
    nfd = unicodedata.normalize("NFD", "/Users/tester/.config/opencode/sub")
    assert is_sensitive_path(nfd, roots)[0] is True
    assert is_sensitive_path("/Applications/App.app/Contents/Resources/app.asar/dist", roots)[0] is True
    assert is_sensitive_path("/Users/tester/work/my-repo", roots) == (False, "")


def test_teardown_budget_clamps_and_selects_descendants() -> None:
    budget = TeardownBudget(term_grace_s=5.0, kill_grace_s=10.0, max_total_s=40.0)
    assert budget.kill_grace_s == pytest.approx(1.0)
    assert budget.max_total_s == pytest.approx(2.0)

    tree = {100: 1, 101: 100, 102: 100, 103: 101, 200: 1}
    assert select_descendants(tree, 100) == [101, 102, 103]
    assert select_descendants(tree, 0) == []
