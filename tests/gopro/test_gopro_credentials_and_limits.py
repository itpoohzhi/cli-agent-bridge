"""VER-004/005/014: SSOT, приватность учётных данных и запрет редиректов."""

from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from dataclasses import fields
from http import HTTPStatus
from pathlib import Path
from typing import cast
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import pytest

from core.gopro_credentials import (
    CREDENTIAL_NOT_READY,
    check_readiness,
    load_gopro_credentials,
    redact_auth_text,
)
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.provider_manifest import read_yaml_file
from tests.gopro.fake_upstream import FakeUpstream

ROOT = Path(__file__).resolve().parents[2]
CANARY_USER = "gopro-user-canary-private"
CANARY_SECRET = "gopro-secret-canary-private"
ALLOW: tuple[Mapping[str, object], ...] = (
    {"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443},
)


def _mapping(value: object) -> dict[str, object]:
    """Сужает тип загруженного документа без неявного Any."""
    assert isinstance(value, Mapping)
    return dict(cast("Mapping[str, object]", value))


@pytest.fixture
def config() -> dict[str, object]:
    """Читает оба слоя SSOT, не повторяя эксплуатационные значения."""
    raw = (ROOT / "adapters/gigachat_gopro_defaults.json").read_text(encoding="utf-8")
    defaults = _mapping(cast("object", json.loads(raw)))
    manifest = _mapping(cast("object", read_yaml_file(ROOT / "providers.d/gigachat-corp.yaml")))
    return defaults | _mapping(_mapping(manifest["transport"])["bridge"])


@pytest.fixture
def limits(config: dict[str, object]) -> GoProLimits:
    return load_gopro_limits(config)


def _private_env(tmp_path: Path, url: str, *, aliases: bool = False) -> Path:
    """Создаёт приватный файл; ничего не экспортирует в окружение."""
    path = tmp_path / "private.env"
    user_key = "GIGACHAT_CORP_CLIENT_ID" if aliases else "GIGACHAT_CORP_USER"
    secret_key = (
        "GIGACHAT_CORP_CLIENT_SECRET" if aliases else "GIGACHAT_CORP_PROD_PASS"
    )
    _ = path.write_text(
        f"{user_key}='{CANARY_USER}'\n"
        + f"{secret_key}=\"{CANARY_SECRET}\"\n"
        + f"GIGACHAT_CORP_PROD_URL={url}\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def test_ver004_limits_have_no_numeric_literals() -> None:
    """Gate 15: валидатор не содержит скрытых числовых fallback."""
    tree = ast.parse((ROOT / "core/gopro_limits.py").read_text(encoding="utf-8"))
    literals = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float))
        and not isinstance(node.value, bool)
    ]
    assert not literals, f"Числовые литералы вне SSOT: {literals}"


def _is_nonempty_literal(value: ast.expr | None) -> bool:
    return (
        isinstance(value, ast.Constant)
        and isinstance(value.value, (int, float, str))
        and not isinstance(value.value, bool)
        and value.value != ""
    )


def _node_assign_violation(node: ast.AST, names: set[str]) -> int | None:
    if isinstance(node, ast.Assign):
        targets, value = node.targets, node.value
    elif isinstance(node, ast.AnnAssign):
        targets, value = [node.target], node.value
    else:
        return None
    if not _is_nonempty_literal(value):
        return None
    ids = [
        p.id if isinstance(p, ast.Name) else p.attr
        for t in targets for p in ast.walk(t) if isinstance(p, (ast.Name, ast.Attribute))
    ]
    return node.lineno if any(n.lower().strip("_") in names for n in ids) else None


def test_ver004_operational_assignments_use_ssot(config: dict[str, object]) -> None:
    """Gate 15: именованные эксплуатационные настройки не дублируют SSOT."""
    names = set(config) | {"refresh_margin_s", "idle_timeout_s", "safety_cap_s"}
    paths = sorted((ROOT / "core").glob("gopro_*.py")) + sorted((ROOT / "adapters").glob("gigachat_gopro*.py"))
    assert paths
    violations = [
        f"{p.name}:{ln}"
        for p in paths
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
        if (ln := _node_assign_violation(node, names)) is not None
    ]
    assert not violations, f"Эксплуатационные литералы вне SSOT: {violations}"


def test_ver004_every_required_key_fails_closed(config: dict[str, object]) -> None:
    """Каждый обязательный ключ проверяется и на отсутствие, и на null."""
    required = {field.name for field in fields(GoProLimits)} - {"refresh_margin_s"}
    for key in sorted(required):
        missing = dict(config)
        del missing[key]
        with pytest.raises(ValueError, match=key):
            _ = load_gopro_limits(missing)
        with pytest.raises(ValueError, match=key):
            _ = load_gopro_limits(config | {key: None})


@pytest.mark.parametrize("invalid", [False, True, 0, -1, "", "15", float("inf"), float("nan")])
def test_ver004_numeric_validation(config: dict[str, object], invalid: object) -> None:
    """Числовые поля отвергают bool, строки, неположительные и NaN/Inf."""
    loaded = load_gopro_limits(config)
    for field in fields(loaded):
        current = cast("object", getattr(loaded, field.name))
        if field.name == "refresh_margin_s" or not isinstance(current, (int, float)):
            continue
        with pytest.raises(ValueError, match=field.name):
            _ = load_gopro_limits(config | {field.name: invalid})


def test_ver004_refresh_margin_is_derived(limits: GoProLimits) -> None:
    assert limits.refresh_margin_s == limits.safety_cap_s + limits.token_timeout_s


@pytest.mark.parametrize("aliases", [False, True])
def test_ver005_private_credentials(
    tmp_path: Path,
    limits: GoProLimits,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    aliases: bool,
) -> None:
    """Секреты остаются в RAM и не наследуются дочерним процессом."""
    path = _private_env(tmp_path, "https://gigachat.sberdevices.ru", aliases=aliases)
    before = dict(os.environ)

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Загрузчик попытался изменить окружение процесса")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "putenv", forbidden)
        scoped.setattr(os, "unsetenv", forbidden)
        credentials = load_gopro_credentials(
            limits, ALLOW, env={limits.env_file_env: str(path)}
        )
    assert credentials.is_ready()
    assert credentials.client_id == CANARY_USER
    assert credentials.client_secret == CANARY_SECRET
    assert dict(os.environ) == before
    assert check_readiness(credentials) == ()
    diagnostic = redact_auth_text(
        f"{CANARY_USER} {CANARY_SECRET} Bearer bearer-canary Basic basic-canary",
        credentials.secrets(),
    )
    child = subprocess.run(
        [sys.executable, "-c", "import os; print(dict(os.environ))"],
        capture_output=True,
        text=True,
        check=True,
        timeout=limits.token_timeout_s,
    )
    visible = repr(credentials) + str(credentials) + caplog.text + diagnostic
    visible += child.stdout + child.stderr
    for secret in (CANARY_USER, CANARY_SECRET, "bearer-canary", "basic-canary"):
        assert secret not in visible


def test_ver005_missing_credentials_warn(
    tmp_path: Path, limits: GoProLimits
) -> None:
    credentials = load_gopro_credentials(
        limits, ALLOW, env={limits.env_file_env: str(tmp_path / "absent.env")}
    )
    assert not credentials.is_ready()
    assert check_readiness(credentials) == (CREDENTIAL_NOT_READY,)
    assert check_readiness(None) == (CREDENTIAL_NOT_READY,)


@pytest.mark.parametrize(
    "url",
    [
        "https://untrusted.invalid",
        "http://gigachat.sberdevices.ru",
        "https://gigachat.sberdevices.ru.evil.invalid",
        "https://gigachat.sberdevices.ru:444",
        "https://user:password@gigachat.sberdevices.ru",
        "https://gigachat.sberdevices.ru/private",
        "https://gigachat.sberdevices.ru?query=secret",
        "https://gigachat.sberdevices.ru#fragment",
    ],
)
def test_ver014_disallowed_origin_is_not_ready(
    tmp_path: Path, limits: GoProLimits, url: str
) -> None:
    path = _private_env(tmp_path, url)
    credentials = load_gopro_credentials(
        limits, ALLOW, env={limits.env_file_env: str(path)}
    )
    assert credentials.base_url == ""
    assert check_readiness(credentials) == (CREDENTIAL_NOT_READY,)


def test_ver014_empty_allowlist_fails_closed(
    tmp_path: Path, limits: GoProLimits
) -> None:
    path = _private_env(tmp_path, "https://gigachat.sberdevices.ru")
    credentials = load_gopro_credentials(
        limits, (), env={limits.env_file_env: str(path)}
    )
    assert not credentials.is_ready()


def _production_redirect_handler() -> type[HTTPRedirectHandler]:
    """Находит реальный защитный обработчик, а не его тестовую копию."""
    paths = sorted((ROOT / "core").glob("gopro_*.py"))
    paths += sorted((ROOT / "adapters").glob("gigachat_gopro*.py"))
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(
            isinstance(node, ast.ClassDef) and node.name == "NoRedirectHandler"
            for node in ast.walk(tree)
        ):
            module = importlib.import_module(".".join(path.relative_to(ROOT).with_suffix("").parts))
            handler = cast("object", getattr(module, "NoRedirectHandler"))
            assert isinstance(handler, type)
            assert issubclass(handler, HTTPRedirectHandler)
            return handler
    pytest.fail("Production NoRedirectHandler отсутствует")


@pytest.fixture(scope="module")
def redirect_pair() -> Iterator[tuple[FakeUpstream, FakeUpstream]]:
    """Поднимает пару локальных серверов один раз на модуль со сбросом между кейсами."""
    defaults = _mapping(cast("object", json.loads((ROOT / "adapters/gigachat_gopro_defaults.json").read_text("utf-8"))))
    manifest = _mapping(cast("object", read_yaml_file(ROOT / "providers.d/gigachat-corp.yaml")))
    mod_limits = load_gopro_limits(defaults | _mapping(_mapping(manifest["transport"])["bridge"]))
    with FakeUpstream(mod_limits) as sink, FakeUpstream(mod_limits) as source:
        yield sink, source


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("endpoint", ["token_path", "models_path", "chat_path", "openai_chat_path"])
def test_ver014_redirect_never_forwards_authorization(
    limits: GoProLimits, redirect_pair: tuple[FakeUpstream, FakeUpstream], status: int, endpoint: str
) -> None:
    handler = _production_redirect_handler()
    sink, source = redirect_pair
    sink.reset()
    source.reset()
    source.faults.redirect_url, source.faults.redirect_status = sink.base_url + limits.models_path, HTTPStatus(status)
    path = cast("str", getattr(limits, endpoint))
    auth = "Bearer redirect-canary"
    req = Request(source.base_url + path, data=None if endpoint == "models_path" else b"{}", headers={"Authorization": auth})
    opener = build_opener(ProxyHandler({}), handler())
    with pytest.raises((HTTPError, RuntimeError)) as caught:
        _ = cast("object", opener.open(req, timeout=limits.connect_timeout_s))
    err = caught.value
    if isinstance(err, HTTPError):
        assert err.code == status
        err.close()
    else:
        assert f"gopro_redirect_forbidden_{status}" in str(err)
    assert auth not in str(err) and len(source.requests) == 1
    assert source.requests[0].headers.get("Authorization") == auth and sink.requests == ()
