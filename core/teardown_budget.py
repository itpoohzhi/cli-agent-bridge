"""Pure zero-I/O teardown budget and descendant PID selector."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass

MAX_KILL_GRACE_S = 1.0
MAX_TEARDOWN_TOTAL_S = 2.0


@dataclass(frozen=True)
class TeardownBudget:
    """Bounded PGID + descendant teardown timing budget (<= 2.0s total)."""

    term_grace_s: float = 0.5
    kill_grace_s: float = 1.0
    max_total_s: float = 2.0

    def __post_init__(self) -> None:
        clamped_term = max(0.05, min(float(self.term_grace_s), 1.0))
        clamped_kill = max(0.05, min(float(self.kill_grace_s), MAX_KILL_GRACE_S))
        clamped_total = max(
            clamped_kill,
            min(float(self.max_total_s), clamped_kill + 1.0, MAX_TEARDOWN_TOTAL_S),
        )
        object.__setattr__(self, "term_grace_s", clamped_term)
        object.__setattr__(self, "kill_grace_s", clamped_kill)
        object.__setattr__(self, "max_total_s", clamped_total)


def select_descendants(tree: Mapping[int, int], leader_pid: int) -> list[int]:
    """Return sorted descendant PIDs of leader_pid from a {pid: ppid} mapping."""
    if leader_pid <= 0:
        return []
    children_by_ppid: dict[int, list[int]] = {}
    for pid, ppid in tree.items():
        if pid > 0 and pid != leader_pid:
            children_by_ppid.setdefault(ppid, []).append(pid)

    descendants: list[int] = []
    seen: set[int] = {leader_pid}
    queue: deque[int] = deque([leader_pid])
    while queue:
        cur = queue.popleft()
        for child in sorted(children_by_ppid.get(cur, ())):
            if child not in seen:
                seen.add(child)
                descendants.append(child)
                queue.append(child)
    return sorted(descendants)
