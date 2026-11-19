"""容器镜像引用校验（C-04 / 需求 §12：固定版本或 Digest）。

Console 与 Node 共用同一规则，避免「控制面放行、执行端拒绝」的不一致。
"""

from __future__ import annotations

import re

IMAGE_PATTERN = re.compile(
    r"^[a-z0-9][a-z0-9._/-]*(?::[A-Za-z0-9._-]{1,64})?(?:@sha256:[a-f0-9]{64})?$"
)


class ImageRejected(ValueError):
    """镜像引用不在允许模板内。"""


def validate_image(image: str) -> str:
    value = (image or "").strip()
    if not value or len(value) > 300:
        raise ImageRejected("镜像引用为空或过长")
    if not IMAGE_PATTERN.match(value):
        raise ImageRejected("镜像引用格式非法（只允许固定 tag 或 sha256 digest）")
    if value.endswith(":latest") or (":" not in value and "@sha256:" not in value):
        raise ImageRejected("必须使用固定 tag 或 sha256 digest（禁止 latest）")
    return value
