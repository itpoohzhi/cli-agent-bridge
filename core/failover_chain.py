"""Состояние и ограничения цепочки failover одного запроса."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final, cast, overload

from core.failover_config import FailoverBudgets, FailoverFlags

_INTERNAL_POOL_HEADERS: Final = frozenset(
    {
        "x-pool-purpose",
        "x-pool-egress-profile",
        "x-pool-slot-id",
        "x-pool-lease-id",
    }
)


@dataclass(frozen=True, slots=True)
class FailoverChainState:
    """Хранит посещённые пары провайдера и группы квот в пределах запроса."""

    visited: frozenset[tuple[str, str]] = frozenset()

    def can_visit(self, provider: str, quota_group: str) -> bool:
        return (provider, quota_group) not in self.visited

    def mark_visited(self, provider: str, quota_group: str) -> FailoverChainState:
        hop = (provider, quota_group)
        if hop in self.visited:
            return self
        return FailoverChainState(visited=self.visited | {hop})


@overload
def strip_internal_pool_headers(headers: Mapping[str, str]) -> dict[str, str]: ...


@overload
def strip_internal_pool_headers(
    headers: Iterable[tuple[str, str]],
) -> list[tuple[str, str]]: ...


def strip_internal_pool_headers(
    headers: Mapping[str, str] | Iterable[tuple[str, str]],
) -> dict[str, str] | list[tuple[str, str]]:
    """Удаляет внутренние заголовки пула, сохраняя порядок и повторы остальных."""
    from_mapping = isinstance(headers, Mapping)
    pairs = cast(Mapping[str, str], headers).items() if from_mapping else headers
    forwarded = (
        (name, value)
        for name, value in pairs
        if name.strip().lower() not in _INTERNAL_POOL_HEADERS
    )
    return dict(forwarded) if from_mapping else list(forwarded)


@dataclass(frozen=True, slots=True)
class FailoverTierPolicy:
    allow_queue_t1: bool = False
    allow_cross_provider_t2: bool = False
    allow_break_glass_t3: bool = False


def tier_policy_for_purpose(
    purpose: str | None,
    *,
    flags: FailoverFlags | None = None,
) -> FailoverTierPolicy:
    """Разрешает уровни только для USER при наличии снимка флагов."""
    if purpose != "USER" or flags is None:
        return FailoverTierPolicy()
    return FailoverTierPolicy(
        allow_queue_t1=flags.m2_queue_enabled,
        allow_cross_provider_t2=flags.m1_presend_failover_enabled,
        allow_break_glass_t3=flags.m4_break_glass_enabled,
    )


def remaining_budget_allows_next_hop(
    remaining_s: float,
    budgets: FailoverBudgets,
    *,
    has_backup: bool,
) -> bool:
    """Допускает попытку, если остаток покрывает её резерв целиком."""
    reserve_s = (
        budgets.split_reserve_next_hop_s
        if has_backup
        else budgets.split_reserve_terminal_s
    )
    return remaining_s >= reserve_s
