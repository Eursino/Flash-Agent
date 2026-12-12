"""证伪探针（t_9bd98757 / MAJOR-2(b)）：compose 拓扑下 ``.env`` 里的两个键是否真的进容器环境。

本机没有 ``docker compose``（docker 无 compose 子命令、也拉不到镜像），所以这里做**等价渲染**：
用 PyYAML 解析 ``deploy/docker-compose.yml``（含 ``<<`` 合并键），再按 compose 的
``${VAR:-default}`` 插值口径代入「deploy/.env 的取值」，打印三个服务最终拿到的环境变量。

这不是「跑过 docker compose config」的替代证据 —— 它只证明**接线存在且取值来自 .env**；
真实的 ``docker compose up -d`` 行为由 compose 规范保证（环境变量在容器创建时注入）。
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[4]
COMPOSE = ROOT / "deploy" / "docker-compose.yml"

_INTERP = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}$")


def resolve(value: str, env: dict[str, str]) -> str:
    match = _INTERP.match(str(value))
    if not match:
        return str(value)
    name, default = match.group(1), match.group(2)
    return env.get(name, default if default is not None else "")


def render(env: dict[str, str]) -> None:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    for service in ("console", "runtime", "node"):
        raw = compose["services"][service]["environment"]
        resolved = {key: resolve(value, env) for key, value in raw.items()}
        print(
            f"PROBE M2B {service:8s} FA_CONFIG_MAX_INPUT_TOKENS="
            f"{resolved.get('FA_CONFIG_MAX_INPUT_TOKENS', '<absent>')} "
            f"FA_CONFIG_MAX_OUTPUT_TOKENS={resolved.get('FA_CONFIG_MAX_OUTPUT_TOKENS', '<absent>')}"
        )


def main() -> None:
    print("PROBE M2B deploy/.env 未设置（compose 默认值）")
    render({})
    print("PROBE M2B deploy/.env: FA_CONFIG_MAX_OUTPUT_TOKENS=524288 FA_CONFIG_MAX_INPUT_TOKENS=262144")
    render({"FA_CONFIG_MAX_OUTPUT_TOKENS": "524288", "FA_CONFIG_MAX_INPUT_TOKENS": "262144"})


if __name__ == "__main__":
    main()
