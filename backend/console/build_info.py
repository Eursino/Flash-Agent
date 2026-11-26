"""构建版本 / 部署镜像 tag 的唯一来源（v1.1 旅程缺陷 P3-4）。

为什么需要
----------
注册向导返回的部署命令由 Console 构造（``shared/protocols/enrollment.py``），镜像引用
来自 ``FA_DEPLOYMENT_RUNTIME_IMAGE`` / ``FA_DEPLOYMENT_NODE_IMAGE``。这两个配置的历史默认
值是 ``flash-agent-runtime:latest`` / ``flash-agent-node:latest``，而镜像发布时按**版本 tag**
打标签（现场：``flash-agent-runtime:36d48994``，宿主上根本没有 ``latest``）。
照抄命令即 ``pull access denied``（P3-4）。

口径
----
镜像 tag = 本次构建的版本 tag：

1. ``FA_BUILD_VERSION``：镜像构建期注入（``docker build --build-arg FA_BUILD_VERSION=...``，
   见 ``deploy/Dockerfile.*``），与三件套镜像的 tag 同源；
2. ``BUILD_VERSION`` 文件（**可选兜底**：构建脚本/运维写入镜像根，供读 env 不便的入口使用）；
3. 兜底 ``APP_VERSION``（= ``pyproject.toml::version``，发布版本的常规 tag，如 ``0.1.0``）。

**不再有 ``latest`` 兜底** —— 落到 ``latest`` 就是 P3-4 本身。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: 与 ``pyproject.toml::version`` 保持一致（容器内没有 .git / packaging 元数据可读）。
APP_VERSION = "0.1.0"

BUILD_VERSION_ENV = "FA_BUILD_VERSION"
#: 镜像根 ``BUILD_VERSION`` 文件（可选兜底：构建脚本/运维可写入镜像根；本仓三件套
#: Dockerfile 走 ``FA_BUILD_VERSION`` env 注入，env 是第一优先路径）。
BUILD_VERSION_FILE = Path(__file__).resolve().parents[1] / "BUILD_VERSION"

#: Docker tag 允许的字符（不接受 ``/``、``:``、空白，避免拼出非法镜像引用）。
_TAG_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")


def build_version() -> str:
    """本次构建的版本 tag（未注入时返回空串）。"""
    value = (os.environ.get(BUILD_VERSION_ENV) or "").strip()
    if value:
        return value
    try:
        text = BUILD_VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text.splitlines()[0].strip() if text else ""


def deployment_image_tag() -> str:
    """部署命令里使用的镜像 tag（构建版本 tag，兜底发布版本号；**永不** latest）。"""
    tag = build_version() or APP_VERSION
    if not _TAG_PATTERN.match(tag):
        raise ValueError(f"非法镜像 tag：{tag!r}（只允许 [A-Za-z0-9._-]）")
    return tag


def default_deployment_image(repository: str) -> str:
    """``<repository>:<tag>`` —— 与发布镜像的实际 tag 同源。"""
    return f"{repository}:{deployment_image_tag()}"
