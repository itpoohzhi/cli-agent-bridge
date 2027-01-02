"""Контрактные тесты AD-009 v2: порядок резервных транспортов backup_order."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from core import fallback_route_select
from core.routing_backup_order import build_backup_rank
from core.routing_weights_domain import (
    BACKUP_ORDER_SCHEMA_VERSION,
    SUPPORTED_SCHEMA_VERSIONS,
    WeightsOverrideDoc,
    WeightsValidationError,
    apply_weight_overrides,
    validate_weights_document,
)

_MODEL = "gpt-6.1-sol"
_ORDER = ["one", "two", "three", "four"]


def _raw_v2(backup_order: object) -> dict[str, object]:
    """Формирует минимальный v2-документ с заданным backup_order."""
    return {"schema_version": 2, "providers": {}, "models": {}, "backup_order": backup_order}


def _routing() -> dict[str, object]:
    """Один взвешенный маршрут и три резервных с обратным порядком priority."""
    specs = (("one", 100, 40), ("two", 0, 30), ("three", 0, 20), ("four", 0, 10))
    routes = [{"route_id": b, "backend": b, "weight": w, "priority": p} for b, w, p in specs]
    return {"enabled": True, "routes": routes}


def test_schema_constants() -> None:
    """Фиксирует поддерживаемые версии схемы."""
    assert BACKUP_ORDER_SCHEMA_VERSION == 2
    assert SUPPORTED_SCHEMA_VERSIONS == (1, 2)


@pytest.mark.parametrize("order", [{}, {_MODEL: ["codex"]}])
def test_v1_rejects_backup_order_key(order: object) -> None:
    """В схеме v1 ключ backup_order запрещён даже пустым."""
    with pytest.raises(WeightsValidationError, match="invalid_root_keys"):
        validate_weights_document({**_raw_v2(order), "schema_version": 1})


def test_v1_to_dict_has_no_backup_order() -> None:
    """Сериализация v1 не содержит нового ключа."""
    assert set(WeightsOverrideDoc.empty().to_dict()) == {
        "schema_version", "updated_at", "updated_by", "providers", "models",
    }


def test_v2_without_backup_order_roundtrip() -> None:
    """v2 без backup_order валиден и сериализуется с пустым отображением."""
    doc = validate_weights_document({"schema_version": 2, "providers": {}, "models": {}})
    assert doc.backup_order == {}
    assert doc.to_dict()["backup_order"] == {}
    assert validate_weights_document(doc.to_dict()) == doc


def test_v2_with_backup_order_is_frozen_and_roundtrips() -> None:
    """Порядок сохраняется кортежем, защищён от мутаций и переживает to_dict()."""
    source = ["codex", "droid"]
    doc = validate_weights_document(_raw_v2({_MODEL: source}))
    source.append("late")
    assert doc.backup_order[_MODEL] == ("codex", "droid")
    with pytest.raises(TypeError):
        cast(dict[str, tuple[str, ...]], doc.backup_order)[_MODEL] = ()
    assert doc.to_dict()["backup_order"] == {_MODEL: ["codex", "droid"]}
    assert validate_weights_document(doc.to_dict()) == doc


def test_v2_store_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Roundtrip v2 через стор в изолированных путях."""
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dynamic.json"))
    monkeypatch.setenv("BRIDGE_ROUTING_WEIGHTS_PATH", str(tmp_path / "weights.json"))
    from core.routing_weights_runtime import RoutingWeightsStore

    store = RoutingWeightsStore()
    store.mutate(None, lambda _current: validate_weights_document(_raw_v2({_MODEL: ["codex", "droid"]})))
    assert store.load_strict().backup_order[_MODEL] == ("codex", "droid")
    store.mutate(None, lambda current: replace(current, providers={"codex": 5}))
    loaded = store.load_strict()
    assert loaded.schema_version == 2
    assert loaded.providers == {"codex": 5}
    assert loaded.backup_order[_MODEL] == ("codex", "droid")


def test_v2_rejects_duplicate_backends() -> None:
    """Повтор backend в списке одной модели запрещён."""
    with pytest.raises(WeightsValidationError, match="duplicate_backup_order_backend"):
        validate_weights_document(_raw_v2({_MODEL: ["codex", "droid", "codex"]}))


@pytest.mark.parametrize(
    "order",
    [
        [], "codex", None,
        {"bad id": ["codex"]}, {1: ["codex"]},
        {_MODEL: ["../x"]}, {_MODEL: [""]}, {_MODEL: [1]},
        {_MODEL: "codex"}, {_MODEL: b"codex"}, {_MODEL: bytearray(b"codex")},
        {_MODEL: {"codex": 1}}, {_MODEL: 5},
    ],
)
def test_v2_rejects_invalid_backup_order(order: object) -> None:
    """Отвергает не-отображения, плохие идентификаторы и не-списки."""
    with pytest.raises(WeightsValidationError):
        validate_weights_document(_raw_v2(order))


def test_apply_overrides_attaches_order_without_touching_weights_or_bans() -> None:
    """backup_order добавляется, веса, хеш и операторские запреты не меняются."""
    routes = [
        {"route_id": "codex", "backend": "codex", "weight": 20, "priority": 10, "enabled": False},
        {"route_id": "droid", "backend": "droid", "weight": 0, "priority": 20},
    ]
    routing: dict[str, object] = {"routes": routes, "disabled_backend": "codex"}
    plain = apply_weight_overrides(_MODEL, routing, WeightsOverrideDoc(2))
    ordered_doc = WeightsOverrideDoc(2, backup_order={_MODEL: ("codex", "droid")})
    ordered = apply_weight_overrides(_MODEL, routing, ordered_doc)

    assert "backup_order" not in plain
    assert ordered == {**plain, "backup_order": ["codex", "droid"]}
    assert ordered["routes"][0]["enabled"] is False
    assert ordered["disabled_backend"] == "codex"
    assert "backup_order" not in routing


def _host(penalized: set[str], disabled: set[str]) -> SimpleNamespace:
    """Строит минимальный host с адаптерами и трекером штрафов по транспорту."""
    adapters = {
        name: SimpleNamespace(id=name, handle=lambda: None, config={"enabled": name not in disabled})
        for name in _ORDER
    }

    def get_model_status(model: str, transport: str | None = None) -> dict[str, object]:
        return {"is_penalized": transport in penalized}

    return SimpleNamespace(
        FLEET={"models": {_MODEL: {"routing": _routing()}}},
        BACKENDS=SimpleNamespace(adapter_for_model=lambda _model: adapters["one"], get=adapters.get),
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda _model: False),
        _quarantine_denial=lambda _model, _subagent: None,
        _PENALTY_TRACKER=SimpleNamespace(get_model_status=get_model_status),
    )


@pytest.mark.parametrize(
    ("penalized", "disabled", "with_order", "expected"),
    [
        (set(), set(), True, "one"),
        ({"one"}, set(), True, "two"),
        ({"one", "two"}, set(), True, "three"),
        ({"one"}, {"two"}, True, "three"),
        ({"one"}, set(), False, "four"),
        ({"one", "four"}, set(), False, "three"),
    ],
)
def test_select_fallback_route_follows_backup_order(
    monkeypatch: pytest.MonkeyPatch, penalized: set[str], disabled: set[str], with_order: bool, expected: str
) -> None:
    """Резерв идёт по backup_order, а без него по priority, как в v1."""
    order = {_MODEL: tuple(_ORDER)} if with_order else {}
    doc = WeightsOverrideDoc(2, backup_order=order)
    monkeypatch.setattr(
        fallback_route_select,
        "effective_model_routing",
        lambda model, _entry: apply_weight_overrides(model, _routing(), doc),
    )
    selected = fallback_route_select.select_fallback_route(
        _host(penalized, disabled), SimpleNamespace(headers={}), {"model": _MODEL}, None
    )
    assert selected.adapter.id == expected
    assert selected.is_primary is (expected == "one")


@pytest.mark.parametrize(
    "routing",
    [None, {}, {"backup_order": None}, {"backup_order": "codex"}, {"backup_order": b"codex"},
     {"backup_order": {"codex": 1}}, {"backup_order": 5}],
)
def test_build_backup_rank_ignores_missing_or_non_sequence(routing: dict[str, object] | None) -> None:
    """Отсутствующий или не-последовательный порядок даёт пустой ранг."""
    assert build_backup_rank(routing) == {}


def test_build_backup_rank_first_occurrence_wins() -> None:
    """Дубликаты и мусорные элементы не перезаписывают первую позицию."""
    assert build_backup_rank({"backup_order": ["a", "b", "a", "", 7]}) == {"a": 0, "b": 1}


def test_build_backup_rank_is_dense() -> None:
    """Пропущенные и повторные элементы не оставляют дыр в рангах."""
    assert build_backup_rank({"backup_order": ["", "a", "a", "b"]}) == {"a": 0, "b": 1}


def test_v1_document_with_backup_order_fails_closed() -> None:
    """Документ схемы v1 с backup_order отклоняется валидатором."""
    from importlib import import_module

    weights = import_module(WeightsOverrideDoc.__module__)
    payload = WeightsOverrideDoc(1, backup_order={_MODEL: ("codex",)}).to_dict()
    with pytest.raises(weights.WeightsValidationError):
        weights.validate_weights_document(payload)
