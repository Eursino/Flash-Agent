"""Provider API Key 解析（api_key_ref → 密钥管理取值 → Bearer 注入）。

DEF-PV001-01 的根因是「生产接了、测试没接」：生产路径 ``/v1/execute`` 从
``FA_PROVIDER_API_KEY`` 取密钥，而测试中心执行路径（L1~L4，``runtime/test_executor.py``）
既不解析 ``api_key_ref``、也拿不到环境兜底 → 带密钥端点恒 401。

本模块是**唯一**的密钥解析口径，生产与测试执行路径都必须走它，避免再次分叉。

解析顺序（第一个非空结果胜出）：

1. ``provider.api_key``：显式明文。配置体 Schema 禁止（``additionalProperties:false``），
   只可能来自内部注入/兼容路径；
2. ``injected_api_key``：调用方显式注入（嵌入式使用/单测），如
   ``RuntimeTestExecutor(env_provider={"api_key": ...})``；
3. ``provider.api_key_ref`` → 密钥管理取值：Console SecretRef 名，经设备凭据鉴权拉取
   （见 ``runtime/secret_client.py``），Console 侧只放行该 Runtime 生效配置里引用过的
   引用名并逐次审计；解析失败**回落**到环境变量，不把部署直接打断；
4. 环境变量 ``FA_PROVIDER_API_KEY``（V1 交付方式，兼容既有部署）。

返回值是 ``(value, source)``：``source`` 只用于日志/测试结果诊断，取值
``config`` / ``injected`` / ``api_key_ref`` / ``env`` / ``none``。**任何路径都不得把
``value`` 写进日志、测试结果或报告**（只记 source 与引用名）。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger("flashagent.runtime.provider_credentials")

SOURCE_CONFIG = "config"
SOURCE_INJECTED = "injected"
SOURCE_SECRET_REF = "api_key_ref"
SOURCE_ENV = "env"
SOURCE_NONE = "none"

#: SecretRef 取值回调：``ref -> 明文``；失败时抛异常或返回空串，由本模块回落。
SecretLookup = Callable[[str], Awaitable[str]]

_SECRET_REF_MAX_LEN = 128


def provider_api_key_ref(provider_conf: dict[str, Any] | None) -> str:
    """配置里的 SecretRef 名（纯引用，不是明文）；无引用返回空串。"""
    conf = provider_conf if isinstance(provider_conf, dict) else {}
    return str(conf.get("api_key_ref") or "").strip()[:_SECRET_REF_MAX_LEN]


async def resolve_provider_api_key(
    provider_conf: dict[str, Any] | None,
    *,
    secret_lookup: SecretLookup | None = None,
    injected_api_key: str = "",
    environ: dict[str, str] | None = None,
) -> tuple[str, str]:
    """按统一口径解析 Provider 密钥，返回 ``(value, source)``。

    ``value`` 为空串表示「无密钥模式」（本地模型/免鉴权端点），此时调用方不应发送
    ``Authorization`` 头（无密钥端点不能被塞一个空 Bearer）。
    """
    conf = provider_conf if isinstance(provider_conf, dict) else {}
    direct = str(conf.get("api_key") or "").strip()
    if direct:
        return direct, SOURCE_CONFIG

    injected = str(injected_api_key or "").strip()
    if injected:
        return injected, SOURCE_INJECTED

    ref = provider_api_key_ref(conf)
    if ref and secret_lookup is not None:
        resolved = ""
        try:
            resolved = str(await secret_lookup(ref) or "").strip()
        except Exception as exc:  # noqa: BLE001 - 取值失败必须降级，不能打断请求
            # 只记引用名与异常类型：明文/响应体都不得进日志。
            logger.warning(
                "provider api_key_ref 取值失败 ref=%s error=%s（回落 FA_PROVIDER_API_KEY）",
                ref, type(exc).__name__,
            )
        if resolved:
            return resolved, SOURCE_SECRET_REF
        if not resolved:
            logger.warning(
                "provider api_key_ref 未解析出密钥 ref=%s（回落 FA_PROVIDER_API_KEY）", ref
            )

    env = os.environ if environ is None else environ
    env_key = str(env.get("FA_PROVIDER_API_KEY", "") or "").strip()
    if env_key:
        return env_key, SOURCE_ENV
    return "", SOURCE_NONE


def describe_api_key_source(provider_conf: dict[str, Any] | None, source: str, *, resolved: bool = True) -> dict[str, Any]:
    """给测试结果/日志用的诊断快照：**只有引用名与来源，没有明文**。

    运行期把「密钥从哪来」如实回执，认证类失败（401）时排障不必再靠抓包。
    """
    ref = provider_api_key_ref(provider_conf)
    return {
        "source": source,
        "api_key_ref": ref,
        "resolved": bool(resolved),
        "configured": source != SOURCE_NONE,
    }
