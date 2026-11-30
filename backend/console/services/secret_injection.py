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

D2（v1.1.1）：引用既可以写**密钥名称**，也可以写**密钥 id**。Console 的密钥管理返回
``{id, name}`` 两项，「从资源插入 Provider 预设」写入的是 ``secret_ref_id``（id，形如
``e070cfbe-…``），而早期解析实现只按 ``Secret.name`` 查 → 同一枚密钥被误报「不存在或
无法解密」（实测库内 ``rt-1-scope-r4`` 模板的 ``api_key_ref`` 就是密钥 id）。因此：
**先按名称查，再按 id 查**；两条失败路径必须可区分（不存在 / 存在但解密失败），
否则排障时会把主密钥问题误读成「忘了建密钥」。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from console.db.models import Secret
from console.services import secret_service

logger = logging.getLogger("flashagent.console.secret_injection")

#: 配置体中出现的 SecretRef 字段位置（新增用途时在这里登记，不要散落各处）。
_PROVIDER_REF_KEYS = ("api_key_ref",)
#: Channel settings 里承载 SecretRef 的键（v1.3.1 方案乙：企微 BotSecret 走动态注入）。
_CHANNEL_REF_KEYS = ("bot_secret_ref",)


@dataclass(frozen=True, slots=True)
class SecretResolution:
    """一次解析的结果（区分「不存在」与「存在但解密失败」）。

    - ``values``：引用 → 明文（只含成功解析的）；
    - ``missing``：库内既无同名也无同 id 的密钥（产品侧「忘了建密钥」）；
    - ``undecryptable``：密钥存在但解不开（``FA_MASTER_KEY``/``key_version`` 不一致、
      密文损坏）；**不是**「不存在」。
    """

    values: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    undecryptable: list[str] = field(default_factory=list)

    @property
    def unresolved(self) -> list[str]:
        """兼容旧口径的「未解析」列表（不存在 + 解不开）。"""
        return [*self.missing, *self.undecryptable]


def _refs_in_mapping(mapping: Any) -> list[str]:
    if not isinstance(mapping, dict):
        return []
    return [str(mapping.get(key) or "").strip() for key in _PROVIDER_REF_KEYS]


def collect_api_key_refs(body: dict[str, Any] | None) -> list[str]:
    """配置体里所有 Provider SecretRef 引用（去重、保持稳定顺序）。"""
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


def collect_channel_secret_refs(body: dict[str, Any] | None) -> list[str]:
    """Channel settings 里的 SecretRef 名（v1.3.1：企微 ``bot_secret_ref``）。

    只扫 ``channels[].settings``（不是通道行上的 ``secret_ref_id`` 绑定），且返回的是
    **引用名**——配置体/版本快照/导出里永远不出现明文。引用可填密钥名称或密钥 id
    （与 provider ``api_key_ref`` 同口径，解析见 :func:`find_secret_by_ref`）。
    """
    if not isinstance(body, dict):
        return []
    refs: list[str] = []
    for entry in body.get("channels") or []:
        if not isinstance(entry, dict):
            continue
        settings = entry.get("settings")
        if not isinstance(settings, dict):
            continue
        refs.extend(
            str(settings.get(key) or "").strip() for key in _CHANNEL_REF_KEYS
        )
    return sorted({ref for ref in refs if ref})


def collect_runtime_secret_refs(body: dict[str, Any] | None) -> list[str]:
    """一份生效配置里 Runtime 需要解析的**全部** SecretRef（Provider + Channel）。

    ``CONFIG_FETCH`` 注入与配置校验都必须用这个全集，否则「通道写了 ref 但没注入」
    会让 Runtime 只能 ``SECRET_REF_UNRESOLVED``（配了不生效）。
    """
    return sorted(set(collect_api_key_refs(body)) | set(collect_channel_secret_refs(body)))


def find_secret_by_ref(db: Session, ref: str) -> Secret | None:
    """按引用找密钥：**先名称、后 id**（D2：两种写法都接受）。

    名称优先：``Secret.name`` 是引用的一等语义（UI 文案、文档、审计都用名称），id 只是
    「从资源插入」路径写进来的等价写法。名称与 id 同时命中不同行时取名称那一行。
    """
    value = str(ref or "").strip()
    if not value:
        return None
    by_name = db.scalar(select(Secret).where(Secret.name == value))
    if by_name is not None:
        return by_name
    return db.get(Secret, value)


def resolve_secret_refs_detailed(db: Session, refs: list[str]) -> SecretResolution:
    """→ :class:`SecretResolution`；解密失败归入 ``undecryptable``（fail-closed）。"""
    names = sorted({str(ref or "").strip() for ref in refs or [] if str(ref or "").strip()})
    if not names:
        return SecretResolution()
    # 一次查回「名称命中 或 id 命中」的全部行，再按引用逐个匹配（避免 N+1）。
    rows = db.scalars(
        select(Secret).where(or_(Secret.name.in_(names), Secret.id.in_(names)))
    ).all()
    by_name: dict[str, Secret] = {row.name: row for row in rows}
    by_id: dict[str, Secret] = {row.id: row for row in rows}
    resolution = SecretResolution()
    for name in names:
        row = by_name.get(name) or by_id.get(name)
        if row is None:
            resolution.missing.append(name)
            continue
        try:
            resolution.values[name] = secret_service.decrypt_secret(row)
        except Exception as exc:  # noqa: BLE001 - 解密失败一律按未解析处理（不泄漏细节）
            logger.warning(
                "secret ref decrypt failed ref=%s secret_id=%s error=%s",
                name, row.id, type(exc).__name__,
            )
            resolution.undecryptable.append(name)
    return resolution


def resolve_secret_refs(db: Session, refs: list[str]) -> tuple[dict[str, str], list[str]]:
    """→ ``(引用 → 明文, 未解析引用)``；解密失败归入未解析（fail-closed）。

    需要区分「不存在 / 解不开」的调用方（配置校验）用
    :func:`resolve_secret_refs_detailed`。
    """
    resolution = resolve_secret_refs_detailed(db, refs)
    return resolution.values, resolution.unresolved


def runtime_secret_values(db: Session, body: dict[str, Any] | None) -> dict[str, str]:
    """CONFIG_FETCH 下发的注入值（只含能成功解析的引用）。

    v1.3.1 方案乙：Provider ``api_key_ref`` 与 Channel ``bot_secret_ref`` 共用这一份
    ``secrets`` map（引用名 → 明文），Runtime 落 0600 ``secrets.json`` 后按引用取用。
    """
    refs = collect_runtime_secret_refs(body)
    resolution = resolve_secret_refs_detailed(db, refs)
    if resolution.unresolved:
        logger.warning("secret refs unresolved refs=%s", ",".join(resolution.unresolved))
    if resolution.values:
        logger.info(
            "secret refs injected refs=%s", ",".join(sorted(resolution.values))
        )
    return resolution.values


def unresolved_refs(db: Session, body: dict[str, Any] | None) -> list[str]:
    """校验期用：无法解析的引用（调用方把它变成可读的 400/422）。"""
    refs = collect_runtime_secret_refs(body)
    return resolve_secret_refs_detailed(db, refs).unresolved


__all__ = [
    "SecretResolution",
    "collect_api_key_refs",
    "collect_channel_secret_refs",
    "collect_runtime_secret_refs",
    "find_secret_by_ref",
    "resolve_secret_refs",
    "resolve_secret_refs_detailed",
    "runtime_secret_values",
    "unresolved_refs",
]
