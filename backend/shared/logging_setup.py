"""应用日志装配（v1.1 FIX-J3-P1：容器里 ``flashagent.*`` 的 INFO 必须真的可见）。

**为什么要这个模块**：容器以 ``uvicorn <module>:app`` 启动时，uvicorn 只用 ``dictConfig``
配置自己那三个 logger（``uvicorn`` / ``uvicorn.error`` / ``uvicorn.access``）；root
**没有任何 handler**。于是：

- 应用里的 ``logger.info("channel inbound msg_id=…")`` 被 root 的 ``lastResort`` 处理器
  （WARNING 级、无格式）**静默丢弃** → ``docker logs`` 里只剩 uvicorn 的访问日志；
- ``logger.warning(...)`` 虽然会出来，但不带时间/级别/logger 名，无法定位来源。

实测后果（v1.1 真实旅程 J3-3）：Runtime 明明逐条处理了企微入站并回包（协议级 Mock
网关有 3 条回包记录），容器日志却只有 ``GET /health``，验收据此把「INFO 被丢弃」
误判成「热加载后入站不再处理」，升级成 P1 阻断项。日志可见性属于**可观测性契约**，
不能靠「谁记得加 basicConfig」保证。

**边界**：

- 只在部署环境生效 —— 只有设置了 ``FA_LOG_LEVEL``（镜像 ``ENV`` 提供）才动手；
  单元测试/本地脚本没有该变量时是 **no-op**，绝不改写 pytest 的日志捕获行为；
- root 已有 handler（宿主注入/pytest）时不重复安装，只提升 ``flashagent`` 命名空间
  的级别，避免日志重复输出；
- 幂等：多次调用不会叠加 handler。
"""

from __future__ import annotations

import logging
import os
import sys

#: 应用日志的根命名空间（console/runtime/node 的所有模块都在它下面）。
APP_LOGGER_NAME = "flashagent"

_DEFAULT_LEVEL = "INFO"
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
#: 标记我们自己装的 handler，便于幂等判断（不依赖 handler 类型猜测）。
_HANDLER_MARK = "_flashagent_std_logging"


def log_level_from_env() -> int | None:
    """``FA_LOG_LEVEL`` → 级别；未设置返回 ``None``（= 不启用本模块的装配）。"""
    raw = (os.environ.get("FA_LOG_LEVEL") or "").strip()
    if not raw:
        return None
    value = getattr(logging, raw.upper(), None)
    # 非法值不静默降级成 DEBUG；按 INFO 处理（容器日志永远不能变成「什么都看不到」）。
    return value if isinstance(value, int) else logging.INFO


def configure_logging(component: str = "") -> bool:
    """按 ``FA_LOG_LEVEL`` 装配应用日志；返回本次是否真的改了配置。

    ``component`` 只用于把该组件自己的 logger 级别也钉到目标级别（可选）。
    """
    level = log_level_from_env()
    if level is None:
        return False

    root = logging.getLogger()
    if not any(getattr(handler, _HANDLER_MARK, False) for handler in root.handlers):
        if not root.handlers:
            handler = logging.StreamHandler(stream=sys.stderr)
            handler.setFormatter(logging.Formatter(_LOG_FORMAT))
            setattr(handler, _HANDLER_MARK, True)
            root.addHandler(handler)

    app_logger = logging.getLogger(APP_LOGGER_NAME)
    if app_logger.level != level:
        app_logger.setLevel(level)
    if component:
        logging.getLogger(f"{APP_LOGGER_NAME}.{component}").setLevel(level)
    return True


def reset_logging_for_tests() -> None:
    """测试辅助：摘掉本模块安装的 handler 并复位命名空间级别。"""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)
    logging.getLogger(APP_LOGGER_NAME).setLevel(logging.NOTSET)


__all__ = [
    "APP_LOGGER_NAME",
    "configure_logging",
    "log_level_from_env",
    "reset_logging_for_tests",
]
