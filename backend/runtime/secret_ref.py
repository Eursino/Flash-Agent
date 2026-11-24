"""SecretRef 解析（MAJOR-M2）：配置体只带引用，明文由 Console 注入到 Runtime。

## 为什么需要这一层

``provider.api_key_ref`` / ``provider.vision.api_key_ref`` / ``providers[].api_key_ref``
在 Schema 里一直是「合法字段」，但 Runtime 过去**从不解析它们**，视觉路由于是回落到
主模型 ``api_key`` —— 主模型供应商的密钥被发往另一家（视觉）供应商的端点，属跨信任
边界的凭证外泄（审查 M2）。``api_key_ref`` 也成了「配了但没生效」的假能力。

## 现在的口径（fail-closed）

1. Console 在 ``CONFIG_FETCH`` 的应答里注入 ``secrets``（引用名 → 明文），Runtime 落盘
   到状态目录 ``secrets.json``（0600，永不进日志/遥测）；
2. 配置里**写了** ``api_key_ref`` 就必须解析成功，否则报错——**绝不**回落主密钥；
3. 没写 ``api_key_ref`` 时只看该用途自己的显式密钥（视觉：``FA_VISION_API_KEY``）；
   只有在「主模型也没有密钥」（本地无鉴权模型）时才允许空密钥，其它情况一律报错。

错误码都是稳定的（``SECRET_REF_UNRESOLVED`` 等），回执里只出现**引用名**，不出现明文。
"""

from __future__ import annotations

from typing import Any, Mapping

#: 引用名允许的形态（与 schema ``maxLength=128`` 对齐）：拒绝空白/换行等可疑字符。
_REF_MAX = 128


class SecretRefError(RuntimeError):
    """SecretRef 无法解析（fail-closed，调用方必须如实报错而不是偷用别的密钥）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_ref(ref: Any) -> str:
    return str(ref or "").strip()[:_REF_MAX]


def resolve_api_key(ref: Any, secrets: Mapping[str, str] | None) -> str:
    """``api_key_ref`` → 明文密钥；缺失/为空 → :class:`SecretRefError`。"""
    name = normalize_ref(ref)
    if not name:
        raise SecretRefError("SECRET_REF_REQUIRED", "未提供密钥引用名")
    value = str((secrets or {}).get(name, "") or "")
    if not value:
        raise SecretRefError(
            "SECRET_REF_UNRESOLVED",
            f"密钥引用 {name} 未被解析（Console 未注入或密钥不存在）",
        )
    return value


def redact_ref(ref: Any) -> str:
    """日志/回执里只暴露引用名本身（不是明文）。"""
    return normalize_ref(ref) or "<empty>"


__all__ = ["SecretRefError", "normalize_ref", "redact_ref", "resolve_api_key"]
