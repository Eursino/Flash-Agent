"""P3-4（v1.1 旅程缺陷）：注册向导部署命令的镜像 tag 必须是构建版本 tag。

现场：命令里是 ``flash-agent-runtime:latest``，而宿主上只有 ``flash-agent-runtime:36d48994``
（``docker images`` 无任何 ``latest``）—— 照抄命令即 ``pull access denied``。

修复口径：配置默认值由 ``console/build_info.py`` 派生（``FA_BUILD_VERSION`` →
``BUILD_VERSION`` 文件 → ``APP_VERSION``），**永不** ``latest``；显式配置成 ``latest``
在启动期 fail-closed（否则会产出一条必然失败的部署命令）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from console.build_info import APP_VERSION
from console.config import ConfigValidationError, Settings
from shared.protocols.images import validate_image

DB_URL = "postgresql+psycopg://someone:secret@127.0.0.1:5432/db"


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """这些用例只关心默认值派生，屏蔽宿主上的部署配置。"""
    for name in (
        "FA_DEPLOYMENT_RUNTIME_IMAGE",
        "FA_DEPLOYMENT_NODE_IMAGE",
        "FA_BUILD_VERSION",
    ):
        monkeypatch.delenv(name, raising=False)


def test_default_images_use_build_tag_not_latest() -> None:
    settings = Settings(database_url=DB_URL)
    assert settings.deployment_runtime_image == f"flash-agent-runtime:{APP_VERSION}"
    assert settings.deployment_node_image == f"flash-agent-node:{APP_VERSION}"
    # 两个引用都必须能过镜像校验（validate_image 明确拒绝 latest）
    validate_image(settings.deployment_runtime_image)
    validate_image(settings.deployment_node_image)
    assert "latest" not in settings.deployment_runtime_image


def test_build_version_env_overrides_default_tag(monkeypatch) -> None:
    monkeypatch.setenv("FA_BUILD_VERSION", "36d48994")
    settings = Settings(database_url=DB_URL)
    assert settings.deployment_runtime_image == "flash-agent-runtime:36d48994"
    assert settings.deployment_node_image == "flash-agent-node:36d48994"


def test_explicit_image_config_wins(monkeypatch) -> None:
    monkeypatch.setenv("FA_DEPLOYMENT_RUNTIME_IMAGE", "registry.internal:5000/flash-agent-runtime:0.2.0")
    settings = Settings(database_url=DB_URL)
    assert settings.deployment_runtime_image == "registry.internal:5000/flash-agent-runtime:0.2.0"


@pytest.mark.parametrize("value", ["flash-agent-runtime:latest", "flash-agent-runtime"])
def test_latest_image_rejected_fail_closed(monkeypatch, value: str) -> None:
    monkeypatch.setenv("FA_DEPLOYMENT_RUNTIME_IMAGE", value)
    with pytest.raises(ConfigValidationError):
        Settings(database_url=DB_URL)


def _make_runtime(app, name: str) -> str:
    from console.db.base import begin_immediate
    from console.db.models import Runtime

    runtime_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status="pending",
            runtime_version="0.1.0", protocol_version="1.0",
            capabilities_json='["fast_runner"]', created_at=now, updated_at=now,
        ))
        db.commit()
    return runtime_id


def test_enrollment_command_uses_version_tag(client, admin_headers) -> None:
    """HTTP 端到端：响应里的 image / 命令文本都带版本 tag（无 latest）。"""
    settings = client.app.state.settings
    runtime_id = _make_runtime(client.app, "p34-rt")
    response = client.post(f"/api/v1/runtimes/{runtime_id}/enrollment", headers=admin_headers)
    assert response.status_code == 201, response.text
    deployment = response.json()["data"]["deployment"]
    assert deployment["image"] == settings.deployment_runtime_image
    assert ":latest" not in deployment["command"]
    assert deployment["image"] in deployment["command"]
