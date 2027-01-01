"""fleet_check.check_image_census делегирует проверку в core.image_census."""

from __future__ import annotations

import inspect
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fleet_check
from core import image_census

CheckFn = Callable[[Path, dict[str, object], dict[str, object], object], None]
ShaFn = Callable[[Path], str]

CHECK = cast(CheckFn, getattr(fleet_check, "check_image_census"))
SHA = cast(ShaFn, getattr(fleet_check, "sha256_file"))


class _Report:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], dict[str, object]]] = []

    def add(self, name: str, errs: list[str], info: dict[str, object]) -> None:
        self.calls.append((name, errs, info))


@pytest.mark.parametrize(
    ("census", "errors"),
    [
        ({"confirmed": []}, []),
        ({"confirmed": ["ghost"]}, ["mismatch"]),
    ],
    ids=["positive", "negative"],
)
def test_delegates_to_core(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    census: dict[str, list[str]],
    errors: list[str],
) -> None:
    path = tmp_path / "census.json"
    _ = path.write_text(json.dumps(census), encoding="utf-8")
    catalog: dict[str, object] = {"models": []}
    profiles: dict[str, object] = {"main": None}
    seen: list[tuple[object, ...]] = []

    def fake(
        data: object,
        cat: object,
        parsed: object = None,
        *,
        file_sha256: object = None,
        census_sha256: str = "",
    ) -> tuple[list[str], dict[str, object]]:
        seen.append((data, cat, parsed, file_sha256, census_sha256))
        return errors, {"census_confirmed": census["confirmed"]}

    monkeypatch.setattr(image_census, "evaluate_image_census", fake)
    report = _Report()
    CHECK(path, catalog, profiles, report)

    assert seen == [(census, catalog, profiles, SHA, SHA(path))]
    info: dict[str, object] = {
        "path": str(path),
        "census_confirmed": census["confirmed"],
    }
    assert report.calls == [("image_census", errors, info)]


def test_unreadable_census_is_reported_without_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "census.json"
    _ = path.write_text("{", encoding="utf-8")
    monkeypatch.setattr(image_census, "evaluate_image_census", pytest.fail)
    report = _Report()
    CHECK(path, {}, {}, report)

    [(name, errs, info)] = report.calls
    assert name == "image_census"
    assert errs[0].startswith("census не читается:")
    assert info == {"path": str(path)}


def test_wrapper_has_no_droid_hardcode() -> None:
    source = inspect.getsource(CHECK)
    for token in ("droid_binary_path", "droid_binary_sha256", "droid_version"):
        assert token not in source
