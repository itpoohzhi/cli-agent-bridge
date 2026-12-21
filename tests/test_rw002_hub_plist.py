"""Проверки сохранения launchd-контракта при разделении конфигурации."""

from pathlib import Path
import plistlib
from xml.sax.saxutils import escape

import pytest


@pytest.mark.parametrize("generation", ("blue", "green"))
def test_deploy_hub_plist_renders_agy_split(generation):
    template = (
        Path(__file__).resolve().parents[1]
        / "deploy/launchd/com.user.dsh-hub-generation.plist.in"
    ).read_text(encoding="utf-8")
    release_dir = f"/fixture/releases/{generation}"
    state_dir = f"/fixture/state/{generation}"
    replacements = {
        "@GENERATION@": generation,
        "@RELEASE_DIR@": release_dir,
        "@STATE_DIR@": state_dir,
        "@WORKSPACE_DIR@": f"/fixture/workspaces/{generation}",
        "@COMMON_ENV_FILE@": "/fixture/config/common.env",
        "@DYNAMIC_CONFIG_PATH@": "/fixture/config/hub.json",
        "@AGY_DYNAMIC_CONFIG_PATH@": "/fixture/config/agy.json",
        "@BACKEND_PORT@": "19001",
        "__HOME__": "/fixture/home",
    }
    rendered = template
    for token, value in replacements.items():
        rendered = rendered.replace(token, escape(value))

    plist = plistlib.loads(rendered.encode("utf-8"))
    environment = plist["EnvironmentVariables"]

    assert environment["AGY_BRIDGE_DYNAMIC_CONFIG_PATH"] == replacements[
        "@AGY_DYNAMIC_CONFIG_PATH@"
    ]
    assert environment["BRIDGE_DYNAMIC_CONFIG_PATH"] == replacements[
        "@DYNAMIC_CONFIG_PATH@"
    ]
    assert environment["BRIDGE_HOST"] == "127.0.0.1"
    assert environment["BRIDGE_RUNTIME_RECEIPT_PATH"] == (
        f"{state_dir}/runtime-receipt.json"
    )
    assert plist["ThrottleInterval"] == 5
    assert plist["StandardOutPath"] == f"{release_dir}/logs/launchd.stdout.log"
    assert plist["StandardErrorPath"] == f"{release_dir}/logs/launchd.stderr.log"
