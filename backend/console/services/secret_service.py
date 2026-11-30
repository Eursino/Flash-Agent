"""SecretRef 服务（SEC-004）：创建 / 轮换 / 绑定 / 主密钥 rekey。

所有对外响应默认脱敏：只返回名称、算法、key_version、是否配置与更新时间的指纹，
**不返回明文**。明文只通过显式的 ``reveal``（system_admin + 审计）获得，便于
Provider/Runtime 装配时按需取用；列表/导出永远不含明文。
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Channel, McpServer, ProviderPreset, Secret, SecretBinding
from console.security import secretbox
from console.security.secretbox import SecretDecryptError, SecretKeyUnavailable

MIN_SECRET_LENGTH = 1
MAX_SECRET_LENGTH = 8192

#: 引用方类型的稳定展示顺序（与 ``secret_referrers()`` 的扫描顺序一致）：
#: 先看配置上游 Provider，再看 MCP，最后看通道。查询结果按它 + name 排序，
#: 保证同一份数据每次返回同样顺序（UI diff / 测试断言都稳定）。
_REFERRER_TYPE_ORDER = {"provider": 0, "mcp": 1, "channel": 2}

#: Channel ``settings_json`` 里承载 SecretRef 的键（v1.3.1 方案乙：企微 BotSecret）。
#: 与 ``console.services.secret_injection._CHANNEL_REF_KEYS`` 同一份语义：新增通道级
#: SecretRef 时必须两边同时登记，否则「删除守卫」会漏掉新引用形态。
_CHANNEL_SETTINGS_REF_KEYS = ("bot_secret_ref",)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _fingerprint(name: str) -> str:
    # 只暴露稳定指纹，便于审计/对账时识别「同一个引用」，不能反推明文
    return hashlib.sha256(f"fa-secret-ref:{name}".encode("utf-8")).hexdigest()[:12]


def _validate_value(value: str) -> str:
    """CR-001：密钥**没有最小长度限制**（短密钥/简单密钥合法）。

    仍然拒绝空值：空字符串不是"密钥"，也无法区分"空密钥"和"写漏了"；
    无密钥场景（本地模型）的正确做法是不绑定 ``secret_ref_id``。上限保留，
    防止把超大文件塞进密文列。
    """
    if not isinstance(value, str):
        raise ApiError(400, "SECRET_VALUE_REQUIRED", "密钥值必须是字符串")
    if value == "":
        raise ApiError(
            400, "SECRET_VALUE_REQUIRED",
            "密钥值不能为空；无密钥场景（如本地模型）请不绑定 secret_ref_id",
        )
    if len(value) < MIN_SECRET_LENGTH:  # pragma: no cover - 常量为 1，仅防御
        raise ApiError(400, "SECRET_TOO_SHORT", f"密钥至少 {MIN_SECRET_LENGTH} 个字符")
    if len(value) > MAX_SECRET_LENGTH:
        raise ApiError(400, "SECRET_TOO_LONG", f"密钥最长 {MAX_SECRET_LENGTH} 个字符")
    return value


def create_secret(db: Session, *, name: str, value: str) -> Secret:
    if db.scalar(select(Secret).where(Secret.name == name)) is not None:
        raise ApiError(409, "SECRET_NAME_TAKEN", "密钥名称已存在")
    try:
        ciphertext, nonce, key_version = secretbox.encrypt(_validate_value(value))
    except SecretKeyUnavailable as exc:
        raise ApiError(503, "SECRET_BACKEND_UNAVAILABLE", str(exc)) from exc
    now = utc_now()
    secret = Secret(
        id=str(uuid.uuid4()),
        name=name,
        encrypted_value=ciphertext,
        nonce=nonce,
        key_version=key_version,
        algorithm=secretbox.ALGORITHM,
        created_at=now,
        updated_at=now,
    )
    db.add(secret)
    db.flush()
    return secret


def rotate_secret(db: Session, secret_id: str, *, value: str) -> Secret:
    secret = db.get(Secret, secret_id)
    if secret is None:
        raise ApiError(404, "SECRET_NOT_FOUND", "密钥不存在")
    try:
        ciphertext, nonce, key_version = secretbox.encrypt(_validate_value(value))
    except SecretKeyUnavailable as exc:
        raise ApiError(503, "SECRET_BACKEND_UNAVAILABLE", str(exc)) from exc
    secret.encrypted_value = ciphertext
    secret.nonce = nonce
    secret.key_version = key_version
    secret.rotated_at = utc_now()
    secret.updated_at = secret.rotated_at
    db.add(secret)
    db.flush()
    return secret


def decrypt_secret(secret: Secret) -> str:
    try:
        return secretbox.decrypt(secret.encrypted_value, secret.nonce, secret.key_version)
    except SecretKeyUnavailable as exc:
        raise ApiError(503, "SECRET_BACKEND_UNAVAILABLE", str(exc)) from exc
    except SecretDecryptError as exc:
        raise ApiError(409, "SECRET_DECRYPT_FAILED", str(exc)) from exc


def rekey_all(db: Session) -> dict[str, Any]:
    """把所有密文重新加密到当前主密钥版本（轮换主密钥后调用）。"""
    keys = secretbox.cached_master_keys()
    target_version = secretbox.current_key(keys).version
    rotated = 0
    skipped = 0
    for secret in db.scalars(select(Secret)).all():
        if secret.key_version == target_version:
            skipped += 1
            continue
        plaintext = secretbox.decrypt(
            secret.encrypted_value, secret.nonce, secret.key_version, keys=keys
        )
        ciphertext, nonce, key_version = secretbox.encrypt(plaintext, keys=keys)
        secret.encrypted_value = ciphertext
        secret.nonce = nonce
        secret.key_version = key_version
        secret.rotated_at = utc_now()
        secret.updated_at = secret.rotated_at
        db.add(secret)
        rotated += 1
    db.flush()
    return {"rekeyed": rotated, "skipped": skipped, "key_version": target_version}


def secret_referrers(db: Session, secret_id: str) -> list[dict[str, str]]:
    """列出直接引用该密钥的资源（MINOR-06）。

    这些 FK 都是 ``ondelete="SET NULL"``：删除密钥会**静默解绑**，Provider 此后的
    ``discover-models`` 会降级成 ``auth_mode=none``，需要鉴权的上游直接 401。
    所以删除前显式检查，不做静默降级。

    v1.3.1（审查 MINOR-2）：**除 FK 列外还要扫 ``channels[].settings`` 里的 SecretRef**
    （企微 ``bot_secret_ref``）。它不是 FK —— 引用名写在 ``settings_json`` 里，
    ``secret_ref_issues()`` 在 CONFIG_FETCH/发布前按名解析，删掉密钥后该 Runtime 的
    **整份**配置会变成 ``409 CONFIG_INVALID``（连无关修复一起卡住）。此前查询报
    「无引用」、删除也放行，正是本函数 docstring 承诺的同源口径被打破的地方。
    """
    references: list[dict[str, str]] = []
    for model, resource_type in (
        (ProviderPreset, "provider"),
        (McpServer, "mcp"),
        (Channel, "channel"),
    ):
        rows = db.execute(
            select(model.id, model.name).where(model.secret_ref_id == secret_id)
        ).all()
        references.extend(
            {"resource_type": resource_type, "resource_id": resource_id, "name": name}
            for resource_id, name in rows
        )
    secret = db.get(Secret, secret_id)
    if secret is not None:
        seen = {(item["resource_type"], item["resource_id"]) for item in references}
        for item in _channel_settings_referrers(db, secret):
            key = (item["resource_type"], item["resource_id"])
            if key in seen:
                continue
            seen.add(key)
            references.append(item)
    return references


def _channel_settings_referrers(db: Session, secret: Secret) -> list[dict[str, str]]:
    """扫 ``channels[].settings`` 里的 SecretRef（``bot_secret_ref``）→ 引用清单。

    引用可写**密钥名称**或**密钥 id**（与 ``secret_injection.find_secret_by_ref``
    同口径），所以两种写法都算命中。通道行数有上限（``MAX_CHANNELS``），全表扫的成本
    与 List Channels 同量级。

    只扫**活通道行**：生效配置里的 ``channels`` 段由 ``channels_section()`` 按 Runtime
    归属从通道行现拼（模板/版本 body 里残留的通道段会被整体覆盖或剔除），所以
    「删了这个密钥会不会把 CONFIG_FETCH 变成 409」的判定源就是这里。
    """
    import json  # 局部导入：避免与服务层其它模块的导入环互相牵制

    references: list[dict[str, str]] = []
    rows = db.execute(select(Channel.id, Channel.name, Channel.settings_json)).all()
    for channel_id, name, settings_json in rows:
        try:
            settings = json.loads(settings_json or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(settings, dict):
            continue
        for key in _CHANNEL_SETTINGS_REF_KEYS:
            ref = str(settings.get(key) or "").strip()
            if ref and ref in (secret.name, secret.id):
                references.append(
                    {"resource_type": "channel", "resource_id": channel_id, "name": name}
                )
                break
    return references


def list_referrers(db: Session, secret_id: str) -> dict[str, Any]:
    """DEF-016：把删除守卫用的引用清单暴露成查询结果（幂等、只读、不含明文）。

    与 ``delete_secret`` 共用同一个 ``secret_referrers()``，保证「查询显示有引用」与
    「删除返回 409」永远同源，不会出现 UI 说可删、服务端说不可删的分歧。
    """
    if db.get(Secret, secret_id) is None:
        raise ApiError(404, "SECRET_NOT_FOUND", "密钥不存在")
    references = sorted(
        secret_referrers(db, secret_id),
        key=lambda item: (
            _REFERRER_TYPE_ORDER[item["resource_type"]], item["name"], item["resource_id"],
        ),
    )
    return {
        "secret_id": secret_id,
        "references": references,
        "references_count": len(references),
    }


def delete_secret(db: Session, secret_id: str) -> None:
    secret = db.get(Secret, secret_id)
    if secret is None:
        raise ApiError(404, "SECRET_NOT_FOUND", "密钥不存在")
    bindings = db.scalars(
        select(SecretBinding).where(SecretBinding.secret_id == secret_id)
    ).all()
    if bindings:
        raise ApiError(
            409,
            "SECRET_IN_USE",
            "密钥仍被资源绑定，先解除绑定再删除",
            details={"bindings": len(bindings)},
        )
    references = secret_referrers(db, secret_id)
    if references:
        raise ApiError(
            409,
            "SECRET_IN_USE",
            "密钥仍被 Provider / MCP / 通道引用，先解除引用再删除",
            details={"references": references, "references_count": len(references)},
        )
    db.delete(secret)
    db.flush()


def bind_secret(
    db: Session, *, secret_id: str, resource_type: str, resource_id: str, purpose: str
) -> SecretBinding:
    if db.get(Secret, secret_id) is None:
        raise ApiError(404, "SECRET_NOT_FOUND", "密钥不存在")
    existing = db.scalar(
        select(SecretBinding).where(
            SecretBinding.secret_id == secret_id,
            SecretBinding.resource_type == resource_type,
            SecretBinding.resource_id == resource_id,
            SecretBinding.purpose == purpose,
        )
    )
    if existing is not None:
        return existing
    binding = SecretBinding(
        id=str(uuid.uuid4()),
        secret_id=secret_id,
        resource_type=resource_type,
        resource_id=resource_id,
        purpose=purpose,
        created_at=utc_now(),
    )
    db.add(binding)
    db.flush()
    return binding


def list_bindings(db: Session, *, secret_id: str | None = None) -> list[SecretBinding]:
    query = select(SecretBinding).order_by(SecretBinding.created_at)
    if secret_id:
        query = query.where(SecretBinding.secret_id == secret_id)
    return list(db.scalars(query).all())


def secret_payload(secret: Secret, *, reveal: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": secret.id,
        "name": secret.name,
        "algorithm": secret.algorithm,
        "key_version": secret.key_version,
        "fingerprint": _fingerprint(secret.name),
        "configured": bool(secret.encrypted_value),
        "rotated_at": secret.rotated_at,
        "created_at": secret.created_at,
        "updated_at": secret.updated_at,
    }
    if reveal is not None:
        # 仅 reveal 端点填充；调用方必须已写审计
        payload["value"] = reveal
    return payload
