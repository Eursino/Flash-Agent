"""一次性注册凭证的「部署命令」契约（R6-P3-2）。

Console 签发注册令牌（``POST /runtimes/{id}/enrollment`` / ``POST /nodes/{id}/enrollment``）
时一并返回**可直接复制到目标主机执行**的部署命令，供前端
``TokenOnceDialog`` / ``RuntimeRegisterView`` 展示与复制。

为什么命令由服务端构造而不是前端拼：

- 前后端各拼一份必然漂移（R6 现场 UI 只能降级成「后端未返回部署命令」的硬编码提示）；
- 命令里的 ``FA_*`` 变量名 / Label / 卷 / 网络名都是**部署契约**，只能有一处事实源
  （与 ``docs/deployment/05_runtime.md`` §3.3、``04_node_supervisor.md`` §3.3 逐项对应）；
- 令牌明文只允许出现在**本次响应**里：服务端把它拼进命令后，前端无需再持有模板。

安全口径：

- 令牌只出现在 ``deployment.command`` 一处（响应里的 ``enrollment_token`` 是同一值，
  两者都只在这一次响应出现，落库的是 SHA-256）；
- 命令**不进日志、不进审计 detail**（调用方只记 token_id / expires_at）；
- 所有用户可控值（Runtime 名义、URL）都经 :func:`shlex.quote` 转义，避免注册名里的
  引号/空格变成 shell 注入。
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from typing import Any

#: 目标主机上 Runtime 的状态目录（镜像里 ``FA_RUNTIME_CONFIG_DIR=/data`` 代码不读，
#: 真正生效的是 ``FA_RUNTIME_STATE_DIR``，见 ``runtime/control_client.py``）。
RUNTIME_STATE_DIR = "/data"
RUNTIME_WORKSPACE_DIR = "/workspace"
#: Node 的状态目录（凭证 ``credential.json`` 落这里，必须挂持久卷）。
NODE_STATE_DIR = "/data"
#: Node 暴露管理口的命令（与镜像 CMD 等价；部署文档显式写出以便同一条命令可复制）。
NODE_SERVICE_CMD = "uvicorn node.service:app --host 0.0.0.0 --port 8092"


@dataclass(frozen=True, slots=True)
class DeploymentCommand:
    """一条部署命令 + 它依赖的元信息（``/enrollments`` 响应的 ``deployment`` 段）。"""

    device_type: str
    shell: str
    command: str
    image: str
    console_url: str
    #: 命令里承载一次性令牌的环境变量名（前端据此提示「令牌已内联」）。
    token_env: str
    expires_at: str = ""
    #: 执行前需要人工确认的事（例如 Node 侧容器名必须与 Runtime ``--name`` 逐字一致）。
    notes: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "device_type": self.device_type,
            "shell": self.shell,
            "command": self.command,
            "image": self.image,
            "console_url": self.console_url,
            "token_env": self.token_env,
            "expires_at": self.expires_at,
            "notes": list(self.notes),
        }


def _q(value: str) -> str:
    return shlex.quote(str(value))


def _short_id(target_id: str) -> str:
    """容器/卷名用的短后缀：取 id 前 8 个字符里的小写字母数字。

    id 可能是 UUID（含 ``-``），也可能是运维登记的自定义 id（可能带点号/下划线），
    Docker 名称只接受 ``[a-zA-Z0-9][a-zA-Z0-9_.-]``，这里统一收敛并兜底到 ``reg``。
    """
    cleaned = "".join(ch for ch in (target_id or "").lower() if ch.isalnum())
    return cleaned[:8] or "reg"


def runtime_container_name(runtime_id: str) -> str:
    """Runtime 容器名（**唯一**派生规则，R6-BE-fix MINOR-4）。

    Runtime 部署命令与 Node 命令里的 ``FA_NODE_RUNTIME_CONTAINER`` 必须逐字一致，
    否则 Node 精确名查找必然 404。旧实现 Node 侧默认取 ``flash-agent-runtime``
    （``console/config.py`` 的历史默认值），与 ``fa-runtime-<id8>`` 不一致 —— 运维照抄
    两条命令就会踩坑。已知 ``runtime_id`` 时两边都从这里派生。
    """
    return f"fa-runtime-{_short_id(runtime_id)}"


def runtime_volume_names(runtime_id: str) -> tuple[str, str]:
    """Runtime 的两个具名卷（**唯一**派生规则）：``(state, workspace)``。

    v1.2 F1 W2-5：Node 自动 provisioning 与人工部署命令必须挂同一对卷名，
    否则「先自动、后人工接手」会看到两套空卷。两处都从这里派生。
    """
    short = _short_id(runtime_id)
    return f"fa-rt-{short}-data", f"fa-rt-{short}-workspace"


def runtime_teardown_command(
    *,
    runtime_id: str,
    remove_volumes: bool = False,
    volume_names: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Runtime 容器清理的**人工回退命令**（v1.2 F1 W2-6）。

    用途：无 Node / 跨网 / 旧 Node（未声明 ``container_provision``）时，Console 的
    ``POST /runtimes/{id}:deprovision`` 无法把删除动作下发下去，运维必须能在目标主机
    上手工完成同一件事。命令与自动路径**同一派生规则**（容器名/卷名都来自本模块），
    避免「自动删了 A、人工删了 B」。

    口径：
    - 默认**只删容器、保留卷**（D8：数据卷默认保留）；
    - ``remove_volumes=True`` 才追加 ``docker volume rm``；未显式给 ``volume_names``
      时用本 Runtime 的两个派生卷名（与 provisioning / 人工部署命令同名）；
    - 命令**不含任何令牌**（清理不需要凭据），可以随便贴进工单/聊天。
    """
    lines = [f"docker rm -f {_q(runtime_container_name(runtime_id))}"]
    if remove_volumes:
        names = [str(name) for name in (volume_names or ())]
        if not names:
            names = list(runtime_volume_names(runtime_id))
        lines.append("docker volume rm " + " ".join(_q(name) for name in names))
    lines.append("# 卷默认保留：本命令不删数据卷（要删卷请显式 remove_volumes=true 并二次确认）")
    return "\n".join(lines)


def runtime_deployment_command(
    *,
    runtime_id: str,
    runtime_name: str,
    enrollment_token: str,
    console_url: str,
    image: str,
    network: str,
    node_id: str | None = None,
    provider_base_url: str = "",
    provider_model: str = "",
    expires_at: str = "",
) -> DeploymentCommand:
    """生成 Runtime 的首次接入命令（``docs/deployment/05_runtime.md`` §3.3 的服务端版本）。"""
    container = runtime_container_name(runtime_id)
    state_volume, workspace_volume = runtime_volume_names(runtime_id)
    labels = [
        "--label com.flashagent.managed=true",
        f"--label com.flashagent.runtime_id={_q(runtime_id)}",
    ]
    if node_id:
        labels.insert(1, f"--label com.flashagent.node_id={_q(node_id)}")
    env = [
        f"-e FA_RUNTIME_ID={_q(runtime_id)}",
        f"-e FA_RUNTIME_NAME={_q(runtime_name)}",
        f"-e FA_CONSOLE_URL={_q(console_url)}",
        f"-e FA_ENROLLMENT_TOKEN={_q(enrollment_token)}",
        f"-e FA_RUNTIME_STATE_DIR={RUNTIME_STATE_DIR}",
        f"-e FA_RUNTIME_WORKSPACE={RUNTIME_WORKSPACE_DIR}",
        # 管理口口令由目标主机现场生成，绝不由 Console 下发（服务端不持有设备口令）。
        "-e FA_RUNTIME_INTERNAL_TOKEN=$(openssl rand -hex 32)",
    ]
    if provider_base_url:
        env.append(f"-e FA_PROVIDER_BASE_URL={_q(provider_base_url)}")
    if provider_model:
        env.append(f"-e FA_PROVIDER_MODEL={_q(provider_model)}")
    lines = [
        f"docker volume create {state_volume}",
        f"docker volume create {workspace_volume}",
        # 首次挂新具名卷时属主是 root:root，镜像以 uid 10001 运行写不进去。
        f"docker run --rm -u root -v {state_volume}:{RUNTIME_STATE_DIR} --entrypoint sh {image} \\",
        f"  -c 'chown -R 10001:10001 {RUNTIME_STATE_DIR}'",
        f"docker run -d --name {container} --network {_q(network)} \\",
        *(f"  {item} \\" for item in labels),
        *(f"  {item} \\" for item in env),
        f"  -v {state_volume}:{RUNTIME_STATE_DIR} \\",
        f"  -v {workspace_volume}:{RUNTIME_WORKSPACE_DIR} \\",
        f"  {image}",
    ]
    notes = [
        f"容器名固定为 {container}；若由 Node 托管，Node 的 FA_NODE_RUNTIME_CONTAINER 必须等于该名字。",
        f"令牌只在本响应出现一次（{expires_at or '默认 1 小时'} 过期）；成功后凭证落盘，"
        "后续重启不再需要 FA_ENROLLMENT_TOKEN。",
    ]
    return DeploymentCommand(
        device_type="runtime",
        shell="bash",
        command="\n".join(lines),
        image=image,
        console_url=console_url,
        token_env="FA_ENROLLMENT_TOKEN",
        expires_at=expires_at,
        notes=tuple(notes),
    )


def node_deployment_command(
    *,
    node_id: str,
    node_name: str,
    enrollment_token: str,
    console_url: str,
    image: str,
    network: str,
    runtime_container: str = "",
    runtime_id: str | None = None,
    expires_at: str = "",
) -> DeploymentCommand:
    """生成 Node Supervisor 的首次接入命令（``04_node_supervisor.md`` §3.3 的服务端版本）。

    ``runtime_id`` 已知时（该 Node 上登记的 Runtime），``FA_NODE_RUNTIME_CONTAINER``
    按 :func:`runtime_container_name` 派生 —— 与 Runtime 命令的 ``--name`` 同一规则，
    避免「照抄两条命令 → Node inspect 404」。未知时才回落到配置默认值
    ``runtime_container``（跨主机/未登记场景）。
    """
    short = _short_id(node_id)
    container = f"fa-node-{short}"
    state_volume = f"fa-node-{short}-data"
    runtime_container = (
        runtime_container_name(runtime_id) if runtime_id else runtime_container
    )
    env = [
        f"-e FA_NODE_ID={_q(node_id)}",
        f"-e FA_NODE_NAME={_q(node_name)}",
        f"-e FA_CONSOLE_URL={_q(console_url)}",
        f"-e FA_NODE_ENROLLMENT_TOKEN={_q(enrollment_token)}",
        f"-e FA_NODE_STATE_DIR={NODE_STATE_DIR}",
        # Node 的动作口令同样由目标主机现场生成。
        "-e FA_NODE_ACTION_TOKEN=$(openssl rand -hex 32)",
        f"-e FA_NODE_RUNTIME_CONTAINER={_q(runtime_container)}",
        "-e FA_NODE_RUNTIME_HEALTH_URL=http://runtime:8080/health",
    ]
    lines = [
        f"docker volume create {state_volume}",
        f"docker run --rm -u root -v {state_volume}:{NODE_STATE_DIR} --entrypoint sh {image} \\",
        f"  -c 'chown -R 10001:10001 {NODE_STATE_DIR}'",
        f"docker run -d --name {container} --network {_q(network)} \\",
        *(f"  {item} \\" for item in env),
        f"  -v {state_volume}:{NODE_STATE_DIR} \\",
        f"  {image} {NODE_SERVICE_CMD}",
    ]
    notes = [
        f"FA_NODE_RUNTIME_CONTAINER={runtime_container} 必须与 Runtime 容器的 --name 逐字一致"
        "（Node 只做精确名查找，名字不符则 restart/start/stop 全部 404）。",
        f"令牌只在本响应出现一次（{expires_at or '默认 1 小时'} 过期）；注册成功后 {state_volume} "
        "里的 credential.json（0600）长期有效。",
    ]
    return DeploymentCommand(
        device_type="node",
        shell="bash",
        command="\n".join(lines),
        image=image,
        console_url=console_url,
        token_env="FA_NODE_ENROLLMENT_TOKEN",
        expires_at=expires_at,
        notes=tuple(notes),
    )
