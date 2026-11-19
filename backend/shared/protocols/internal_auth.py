"""设备侧内部管理口的共享鉴权（B-03 / SEC-003）。

Runtime 的 ``/v1/execute``、``/v1/drain`` 与 Node 的 ``/actions/{action}`` 都是
**控制面内部的旁路 HTTP**，默认部署下不应可达（compose 不再发布到宿主）。
这里提供统一口径：

- 口令已配置：必须携带且常量时间比较通过，否则 401；
- 口令未配置：**默认拒绝**（fail-closed），只有显式的
  ``FA_ALLOW_INSECURE_INTERNAL=1`` 才放行（仅限本地开发/单测）。

历史实现是 ``if token and x_token != token`` —— 口令为空时整段校验被短路，
等价于「忘配口令 = 全网无鉴权」，因此这里不再接受隐式放行。
"""

from __future__ import annotations

import hmac
import os

INSECURE_FLAG_ENV = "FA_ALLOW_INSECURE_INTERNAL"


def insecure_internal_allowed() -> bool:
    """显式放行开关；只认 ``1``/``true``（大小写不敏感）之外的其它值一律视为关闭。"""
    return os.environ.get(INSECURE_FLAG_ENV, "").strip().lower() in {"1", "true", "yes"}


def token_matches(expected: str, presented: str | None) -> bool:
    """常量时间比较，避免按字符提前返回带来的时序泄漏。"""
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def check_internal_token(expected: str, presented: str | None) -> tuple[bool, str]:
    """返回 ``(是否放行, 拒绝原因)``；原因用于日志与响应 detail，不含任何口令。"""
    if not expected:
        if insecure_internal_allowed():
            return True, ""
        return False, "内部管理口令未配置（已拒绝；仅 FA_ALLOW_INSECURE_INTERNAL=1 时放行）"
    if not token_matches(expected, presented):
        return False, "内部管理口令无效"
    return True, ""
