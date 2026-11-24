"""compose 归属 Label 回归（C-02 / 本卡：compose 路径补齐 runtime 归属 Label）。

人类实测 compose 起的 Runtime 容器没有 ``com.flashagent.*`` Label，Node 的归属校验
（``node/ownership.py``）即使启用了 Docker API 也会 fail-closed 拒绝动作。这里把
``deploy/docker-compose.yml`` 的渲染结果钉死：

- ``runtime`` 服务必须声明三个 Label，缺一即回归；
- Label 的 ``runtime_id`` 必须与容器内 ``FA_RUNTIME_ID`` 同源（同一个 ``${FA_RUNTIME_ID}``），
  否则容器身份与 Label 会漂移；
- ``node`` 服务的 ``FA_NODE_RUNTIME_ID``（HTTP 旁路可选强校验）与 Label 同源；
- ``managed`` 必须是字面量 ``"true"``（YAML 布尔会渲染成 ``True``，Docker 侧不等值）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "docker-compose.yml"

_INTERP = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _interpolate(value: str, env: dict[str, str]) -> str:
    """compose 变量插值的子集：``${VAR}`` 与 ``${VAR:-default}``。"""

    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name in env and env[name] != "":
            return env[name]
        if default is not None:
            return default
        pytest.fail(f"compose 引用了未设置的变量 {name}（无默认值）")
        return ""  # pragma: no cover - pytest.fail 已抛出

    return _INTERP.sub(repl, value)


def _service(name: str, env: dict[str, str]) -> dict:
    raw = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    service = raw["services"][name]
    return {
        "labels": {
            str(key): _interpolate(str(val), env)
            for key, val in (service.get("labels") or {}).items()
        },
        "environment": {
            str(key): _interpolate(str(val), env)
            for key, val in (service.get("environment") or {}).items()
        },
    }


CASES = [
    pytest.param({}, id="defaults"),
    pytest.param(
        {"FA_RUNTIME_ID": "a22e5536-9bbd-4cb9-bc9b-4b65aa52be7f",
         "FA_NODE_ID": "0bdd4f56-79f5-417b-95b6-7602071ff537"},
        id="registered-ids",
    ),
]


@pytest.mark.parametrize("env", CASES)
def test_runtime_service_declares_ownership_labels(env: dict[str, str]) -> None:
    from node.ownership import LABEL_MANAGED, LABEL_NODE_ID, LABEL_RUNTIME_ID

    runtime = _service("runtime", env)
    labels = runtime["labels"]

    assert set(labels) >= {LABEL_MANAGED, LABEL_NODE_ID, LABEL_RUNTIME_ID}
    assert labels[LABEL_MANAGED] == "true"

    # Label 与容器内 FA_RUNTIME_ID 必须同源：runtime_id 就是 Console 注册的 id。
    assert labels[LABEL_RUNTIME_ID] == runtime["environment"]["FA_RUNTIME_ID"]
    assert labels[LABEL_RUNTIME_ID] == env.get("FA_RUNTIME_ID", "runtime-dev-1")
    # node_id Label 必须等于本机 FA_NODE_ID（node 服务同名变量）。
    assert labels[LABEL_NODE_ID] == env.get("FA_NODE_ID", "node-dev-1")


@pytest.mark.parametrize("env", CASES)
def test_node_bypass_strong_check_uses_same_runtime_id(env: dict[str, str]) -> None:
    runtime = _service("runtime", env)
    node = _service("node", env)
    assert node["environment"]["FA_NODE_RUNTIME_ID"] == runtime["labels"][
        "com.flashagent.runtime_id"
    ]


def test_compose_labels_pass_ownership_verification() -> None:
    """把渲染出的 Label 直接喂给真身校验函数：归属校验必须 ok（否则 Node 会拒绝动作）。"""

    from node.ownership import verify_container_ownership

    for env in ({}, {"FA_RUNTIME_ID": "rt-abc", "FA_NODE_ID": "node-abc"}):
        runtime = _service("runtime", env)
        inspect_payload = {"Config": {"Labels": dict(runtime["labels"])}}
        result = verify_container_ownership(
            inspect_payload,
            node_id=runtime["labels"]["com.flashagent.node_id"],
            runtime_id=runtime["labels"]["com.flashagent.runtime_id"],
        )
        assert result.ok, result.errors
