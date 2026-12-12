"""compose 归属 Label + 容器名回归（C-02 / t_5a22757f + t_a1acf44c）。

人类实测 compose 起的 Runtime 容器没有 ``com.flashagent.*`` Label，Node 的归属校验
（``node/ownership.py``）即使启用了 Docker API 也会 fail-closed 拒绝动作。这里把
``deploy/docker-compose.yml`` 的渲染结果钉死：

- ``runtime`` 服务必须声明三个 Label，缺一即回归；
- Label 的 ``runtime_id`` 必须与容器内 ``FA_RUNTIME_ID`` 同源（同一个 ``${FA_RUNTIME_ID}``），
  否则容器身份与 Label 会漂移；
- ``node`` 服务的 ``FA_NODE_RUNTIME_ID``（HTTP 旁路可选强校验）与 Label 同源；
- ``managed`` 必须是字面量 ``"true"``（YAML 布尔会渲染成 ``True``，Docker 侧不等值）；
- **compose 实际创建的 Runtime 容器名必须逐字等于 Node 的 ``FA_NODE_RUNTIME_CONTAINER``**
  （Node 用 ``GET /containers/{name}/json`` 精确查找，Docker 无前缀回退；compose v2 的默认名
  是 ``<project>-<service>-1``，不固定 ``container_name`` 就会得到 ``flash-agent-runtime-1``，
  inspect 404 → 归属校验拿不到 Label → 动作全部失败）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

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


def _render_mapping(
    value: Any, where: str, env: dict[str, str]
) -> dict[str, str]:
    """渲染 labels / environment：compose 允许 mapping 与 ``K=V`` 列表两种写法。"""

    if value is None:
        return {}
    pairs: list[tuple[Any, Any]] = []
    if isinstance(value, dict):
        pairs = list(value.items())
    elif isinstance(value, list):
        for item in value:
            key, _, val = str(item).partition("=")
            pairs.append((key, val))
    else:  # pragma: no cover - 只有改坏 YAML 才会走到
        pytest.fail(f"{where} 既不是 mapping 也不是 list：{type(value)!r}")
    return {str(key): _interpolate(str(val), env) for key, val in pairs}


def _raw() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _service(name: str, env: dict[str, str]) -> dict[str, Any]:
    service = _raw()["services"][name]
    container_name = service.get("container_name")
    return {
        "labels": _render_mapping(service.get("labels"), f"{name}.labels", env),
        "environment": _render_mapping(
            service.get("environment"), f"{name}.environment", env
        ),
        "container_name": (
            _interpolate(str(container_name), env) if container_name else None
        ),
    }


def _rendered_container_name(service: str, env: dict[str, str]) -> str:
    """compose 实际会创建的容器名：``container_name`` 优先，否则按 compose v2 默认规则。"""

    rendered = _service(service, env)["container_name"]
    if rendered:
        return rendered
    project = str(_raw().get("name") or "flash-agent")
    return f"{project}-{service}-1"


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
    """把渲染出的 Label 直接喂给真身校验函数：归属校验必须 ok（否则 Node 会拒绝动作）。

    期望值必须由 **env** 派生（而不是把 Label 自己的值当期望值喂回去）：否则 Label 漂移
    时两边一起变，用例永远 PASS，钉不住任何东西。
    """

    from node.ownership import verify_container_ownership

    for env in ({}, {"FA_RUNTIME_ID": "rt-abc", "FA_NODE_ID": "node-abc"}):
        runtime = _service("runtime", env)
        inspect_payload = {"Config": {"Labels": dict(runtime["labels"])}}
        result = verify_container_ownership(
            inspect_payload,
            node_id=env.get("FA_NODE_ID", "node-dev-1"),
            runtime_id=env.get("FA_RUNTIME_ID", "runtime-dev-1"),
        )
        assert result.ok, result.errors


@pytest.mark.parametrize("env", CASES)
def test_node_target_container_is_the_one_compose_creates(env: dict[str, str]) -> None:
    """第三重根因守卫：Node 的目标容器名必须等于 compose 实际创建的名字。

    Node 侧（``node/backends.py::inspect``）是精确名查找，名字不匹配就是 404；
    compose v2 不写 ``container_name`` 会创建 ``<project>-<service>-1``。
    """

    target = _service("node", env)["environment"]["FA_NODE_RUNTIME_CONTAINER"]
    actual = _rendered_container_name("runtime", env)

    assert "${" not in target, f"node 目标容器名未被渲染：{target!r}"
    assert target == actual, (
        "compose 起的 Runtime 容器名与 Node 的 FA_NODE_RUNTIME_CONTAINER 不一致："
        f"实际 {actual!r} vs 目标 {target!r}（Node 精确名 inspect 会 404）"
    )


def test_node_code_default_container_matches_compose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Node 未设 ``FA_NODE_RUNTIME_CONTAINER`` 时的代码默认值也要对得上 compose。"""

    from node.supervisor import SupervisorConfig

    monkeypatch.delenv("FA_NODE_RUNTIME_CONTAINER", raising=False)
    code_default = SupervisorConfig.from_env().container

    assert code_default == _rendered_container_name("runtime", {})
