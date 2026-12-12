"""Node 容器后端遥测：``docker_tls`` 摘要的收敛与落库（v1.2 OBS N1）。

来源与口径
----------
Node 在**注册**（``POST /api/v1/enroll/node``）、**HELLO**、**心跳**里携带
``docker_tls`` 摘要 —— 与 node 容器内 ``GET /ready`` 的 ``docker_tls`` 是同一份数据
（node 侧 ``node.backends.docker_tls_report``），字段 ``state/enabled/error/degraded/detail``。

修复前这套状态只存在于 node 容器内：Console 既未采集也未下发，``GET /api/v1/nodes``
里只有一个**硬编码**的 ``capabilities`` 列表，无法作为「Docker 后端就绪」的证据
（B2 复验 N1，``docs/evidence/v12_f1_env/b2_reverify.md`` §3）。

Console 侧只做两件事
--------------------
1. **收敛**：设备上报是不可信输入 —— 只接受 ``DOCKER_TLS_STATES`` 内的状态、布尔字段
   强制转换、文本截断；形状非法一律按「未上报」处理（``None``），不把设备原样透传；
2. **落库**：收敛后的摘要写进 ``fa_nodes.docker_tls_json``（可空 TEXT/JSON 列，历史行
   留空 = 未上报），出参时由 :func:`node_docker_tls_view` 组装成 NodeOut 的三个字段。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from console.db.models import Node

logger = logging.getLogger(__name__)

#: 与 node 侧 ``/ready`` 的 ``docker_tls.state`` 枚举逐项一致（node/backends.py
#: ``DOCKER_TLS_STATES``）。Console 不复用 node 包的实现：两侧是独立进程/独立部署单元，
#: 这里只对**协议枚举**做镜像，枚举一旦漂移由契约测试（test_node_docker_tls_observability）兜住。
DOCKER_TLS_STATES: tuple[str, ...] = ("ok", "not_configured", "missing", "error")

#: 这些状态本身即代表降级（服务端复算，不盲信设备自报的 ``degraded``）。
_DEGRADED_STATES = frozenset({"missing", "error"})

_MAX_ERROR = 500
_MAX_DETAIL = 1000


def normalize_docker_tls(raw: Any) -> dict[str, Any] | None:
    """把设备上报的 ``docker_tls`` 收敛成落库形态；非法/缺 state → ``None``。

    - ``state`` 必须命中枚举，否则整条摘要丢弃并告警（不臆造状态）；
    - ``degraded`` = 设备自报的 true **或** state 属于 ``missing``/``error``
      （服务端复算：设备说「没降级」也不能把证书缺失洗成健康）；
    - ``error``/``detail`` 截断，避免设备端异常文本把行撑爆。
    """
    if not isinstance(raw, dict):
        if raw is not None:
            logger.warning("忽略形状非法的 docker_tls 上报: %s", type(raw).__name__)
        return None
    state = str(raw.get("state") or "").strip()
    if state not in DOCKER_TLS_STATES:
        logger.warning("忽略非法 docker_tls.state 上报: %r", raw.get("state"))
        return None
    error_raw = raw.get("error")
    error = None
    if error_raw not in (None, ""):
        error = str(error_raw)[:_MAX_ERROR]
    return {
        "state": state,
        "enabled": bool(raw.get("enabled")),
        "error": error,
        "degraded": bool(raw.get("degraded")) or state in _DEGRADED_STATES,
        "detail": str(raw.get("detail") or "")[:_MAX_DETAIL],
    }


def store_docker_tls(node: Node, raw: Any) -> dict[str, Any] | None:
    """收敛并写入 ORM 对象（由调用方 flush/commit）；返回当前生效的摘要。

    两种情况都**不覆盖**既有值，只返回库里上一次已知状态：

    - 上报缺失（``raw is None``，例如老版本 Node 的心跳没有该字段）—— 一次丢字段不该
      把已知状态清空；
    - 上报形状非法（state 不在枚举内 / 不是对象）—— 告警后按「本次未上报」处理，
      不拿垃圾数据覆盖已知状态，也不臆造一个新状态。
    """
    if raw is None:
        return load_docker_tls(node)
    summary = normalize_docker_tls(raw)
    if summary is None:
        return load_docker_tls(node)
    node.docker_tls_json = json.dumps(summary, ensure_ascii=False, sort_keys=True)
    return summary


def load_docker_tls(node: Node) -> dict[str, Any] | None:
    """从 ORM 读出摘要（库内被改坏/不可解析时按「未上报」处理，绝不让出参 500）。"""
    raw = getattr(node, "docker_tls_json", None)
    if not raw:
        return None
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        logger.warning("node %s 的 docker_tls_json 不可解析，按未上报处理", node.id)
        return None
    return normalize_docker_tls(value)


def node_docker_tls_view(node: Node) -> dict[str, Any]:
    """NodeOut 的三个出参字段：``docker_tls`` / ``degraded`` / ``error``。

    未上报（历史 Node 或首次心跳前）时 ``docker_tls=None``、``degraded=false``、
    ``error=null`` —— 与 ``NodeOut`` 的默认值一致，前端无需区分「缺字段」与「空值」。
    """
    summary = load_docker_tls(node)
    return {
        "docker_tls": summary,
        "degraded": bool(summary and summary["degraded"]),
        "error": (summary or {}).get("error"),
    }
