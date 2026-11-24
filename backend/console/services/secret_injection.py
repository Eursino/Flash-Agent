"""SecretRef → Runtime 注入（MAJOR-M2）。

配置体只出现**引用**（``provider.api_key_ref`` / ``provider.vision.api_key_ref`` /
``providers[].api_key_ref``），明文永不进配置体、版本快照、导出与日志。Runtime 真正
需要的值在 ``CONFIG_FETCH`` 下发时由本模块解析一次并作为应答里的独立字段
``secrets``（引用名 → 明文）交付；Runtime 侧落盘 0600 状态文件（``secrets.json``）。

边界与 fail-closed 口径：

- 引用名必须对应一个已存在的密钥，否则**校验期**就报错（配置页 400，而不是「配了
  不生效」）；
- 解密失败（主密钥缺失/密文损坏）按「未解析」处理：不下发该引用，Runtime 侧会
  fail-closed 并如实回执，绝不回落主模型密钥；
- 只注入一份明文 map（按引用去重），不按用途扩散；日志里只出现引用名。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.db.models import Secret
from console.services import secret_service

logger = logging.getLogger("flashagent.console.secret_injection")

#: 配置体中出现的 SecretRef 字段位置（新增用途时在这里登记，不要散落各处）。
_PROVIDER_REF_KEYS = ("api_key_ref",)


def _refs_in_mapping(mapping: Any) -> list[str]:
    if not isinstance(mapping, dict):
        return []
    return [str(mapping.get(key) or "").strip() for key in _PROVIDER_REF_KEYS]


def collect_api_key_refs(body: dict[str, Any] | None) -> list[str]:
    """配置体里所有 SecretRef 引用名（去重、保持稳定顺序）。"""
    if not isinstance(body, dict):
        return []
    refs: list[str] = []
    provider = body.get("provider")
    if isinstance(provider, dict):
        refs.extend(_refs_in_mapping(provider))
        refs.extend(_refs_in_mapping(provider.get("vision")))
    for entry in body.get("providers") or []:
        refs.extend(_refs_in_mapping(entry))
    return sorted({ref for ref in refs if ref})


def resolve_secret_refs(
    db: Session, refs: list[str]
) -> tuple[dict[str, str], list[str]]:
    """→ ``(引用名 → 明文, 未解析引用名)``；解密失败归入未解析（fail-closed）。"""
    names = sorted({str(ref or "").strip() for ref in refs or [] if str(ref or "").strip()})
    if not names:
        return {}, []
    rows = db.scalars(select(Secret).where(Secret.name.in_(names))).all()
    by_name: dict[str, Secret] = {row.name: row for row in rows}
    values: dict[str, str] = {}
    unresolved: list[str] = []
    for name in names:
        row = by_name.get(name)
        if row is None:
            unresolved.append(name)
            continue
        try:
            values[name] = secret_service.decrypt_secret(row)
        except Exception as exc:  # noqa: BLE001 - 解密失败一律按未解析处理（不泄漏细节）
            logger.warning(
                "secret ref decrypt failed ref=%s error=%s", name, type(exc).__name__
            )
            unresolved.append(name)
    return values, unresolved


def runtime_secret_values(db: Session, body: dict[str, Any] | None) -> dict[str, str]:
    """CONFIG_FETCH 下发的注入值（只含能成功解析的引用）。"""
    refs = collect_api_key_refs(body)
    values, unresolved = resolve_secret_refs(db, refs)
    if unresolved:
        logger.warning("secret refs unresolved refs=%s", ",".join(unresolved))
    if values:
        logger.info(
            "secret refs injected refs=%s", ",".join(sorted(values))
        )
    return values


def unresolved_refs(db: Session, body: dict[str, Any] | None) -> list[str]:
    """校验期用：无法解析的引用名（调用方把它变成可读的 400/422）。"""
    refs = collect_api_key_refs(body)
    _, unresolved = resolve_secret_refs(db, refs)
    return unresolved


__all__ = [
    "collect_api_key_refs",
    "resolve_secret_refs",
    "runtime_secret_values",
    "unresolved_refs",
]
