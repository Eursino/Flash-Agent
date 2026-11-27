"""容器镜像引用校验（C-04 / 需求 §12：固定版本或 Digest）。

Console 与 Node 共用同一规则，避免「控制面放行、执行端拒绝」的不一致。

v1.2 F1 W2-2（D14）：镜像前缀白名单要覆盖「本机/内网仓库」场景，引用必须能表达
``registry:port/repo:tag``（如 ``192.168.112.55:5000/flash-agent-runtime:1.2.0``）。
历史 ``IMAGE_PATTERN`` 只允许单个可选的 ``:tag``，把带端口的 registry 一并拒掉
（``console/config.py`` 里对此有注释）；这里把引用拆成
``[registry[:port]/]repo[:tag][@sha256:digest]`` 三段，仍然**只**接受固定 tag 或 digest：
``latest``、无 tag、无 digest 的裸引用继续拒绝（fail-closed）。
"""

from __future__ import annotations

import re

#: ``[registry[:port]/]repo[:tag][@sha256:<64hex>]``
#: - registry：小写主机名（可带数字端口），只能出现在第一个 ``/`` 前；
#: - repo：小写（Docker 仓库名不允许大写），允许 ``/`` 分层与 ``._-``；
#: - tag：``[A-Za-z0-9._-]{1,64}``；digest：``sha256:<64hex>``。
IMAGE_PATTERN = re.compile(
    r"^(?:[a-z0-9][a-z0-9._-]*(?::\d{1,5})?/)?"
    r"[a-z0-9][a-z0-9._/-]*"
    r"(?::[A-Za-z0-9._-]{1,64})?"
    r"(?:@sha256:[a-f0-9]{64})?$"
)


class ImageRejected(ValueError):
    """镜像引用不在允许模板内。"""


def validate_image(image: str) -> str:
    value = (image or "").strip()
    if not value or len(value) > 300:
        raise ImageRejected("镜像引用为空或过长")
    if not IMAGE_PATTERN.match(value):
        raise ImageRejected("镜像引用格式非法（只允许固定 tag 或 sha256 digest）")
    # 只看最后一段：``registry:5000/repo`` 的 ``:5000`` 是端口，不是 tag。
    last_segment = value.rsplit("/", 1)[-1]
    if value.endswith(":latest") or ("@" not in last_segment and ":" not in last_segment):
        raise ImageRejected("必须使用固定 tag 或 sha256 digest（禁止 latest）")
    return value
