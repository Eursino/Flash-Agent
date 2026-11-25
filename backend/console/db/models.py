"""Console SQLite 数据模型：DDL 基线 25 张 fa_ 表 + 会话表。

字段、CHECK 约束、外键动作、索引与 docs/FlashAgent_Console_SQLite_schema_v1.sql
保持一致；tests/test_db_schema.py 会对比迁移产物与 ORM 元数据的列集合。
所有时间字段为 UTC RFC3339 文本，ID 由应用生成（UUID/ULID）。
"""

from __future__ import annotations

from sqlalchemy import (
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from console.db.base import Base
from console.db.json import JSONText


def _text(pk: bool = False, nullable: bool = False, default: str | None = None) -> Mapped[str]:
    kwargs: dict[str, object] = {"nullable": nullable}
    if default is not None:
        kwargs["server_default"] = default
    if pk:
        return mapped_column(Text, primary_key=True, **kwargs)  # type: ignore[return-value]
    return mapped_column(Text, **kwargs)  # type: ignore[return-value]


class User(Base):
    __tablename__ = "fa_users"

    id: Mapped[str] = _text(pk=True)
    username: Mapped[str] = mapped_column(
        # v1.0 语义：用户名大小写不敏感（SQLite ``COLLATE NOCASE``）。PG 没有同名排序
        # 规则，唯一性由迁移 0001 的 ``lower(username)`` 唯一索引保证；比较侧统一用
        # ``func.lower()``（见 auth_service / bootstrap / users 路由）。
        Text().with_variant(Text(collation="NOCASE"), "sqlite"), nullable=False, unique=True
    )
    display_name: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    last_login_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint("status IN ('active','disabled','locked')", name="ck_fa_users_status"),
    )


class Role(Base):
    __tablename__ = "fa_roles"

    id: Mapped[str] = _text(pk=True)
    code: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    permissions_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="[]")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint("json_valid(permissions_json)", name="ck_fa_roles_permissions_json"),
    )


class UserRole(Base):
    __tablename__ = "fa_user_roles"

    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="CASCADE"), nullable=False
    )
    role_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_roles.id", ondelete="CASCADE"), nullable=False
    )
    scope_type: Mapped[str] = mapped_column(Text, nullable=False, server_default="global")
    scope_id: Mapped[str] = mapped_column(Text, nullable=False, server_default="")

    __table_args__ = (
        PrimaryKeyConstraint("user_id", "role_id", "scope_type", "scope_id"),
        CheckConstraint(
            "scope_type IN ('global','runtime_group','runtime')", name="ck_fa_user_roles_scope_type"
        ),
    )


class Node(Base):
    __tablename__ = "fa_nodes"

    id: Mapped[str] = _text(pk=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    host_label: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    version: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    protocol_version: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    capabilities_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="[]")
    last_seen_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','online','degraded','offline','revoked')",
            name="ck_fa_nodes_status",
        ),
        CheckConstraint("json_valid(capabilities_json)", name="ck_fa_nodes_capabilities_json"),
        Index("idx_node_status", "status", "last_seen_at"),
    )


class ConfigTemplate(Base):
    __tablename__ = "fa_config_templates"

    id: Mapped[str] = _text(pk=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    scope_type: Mapped[str] = mapped_column(Text, nullable=False)
    scope_id: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    schema_version: Mapped[str] = mapped_column(Text, nullable=False, server_default="1.0")
    body_json: Mapped[str] = mapped_column(JSONText, nullable=False)
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("name", "scope_type", "scope_id", name="uq_fa_config_templates_name_scope"),
        CheckConstraint(
            "scope_type IN ('global','runtime_group','runtime')",
            name="ck_fa_config_templates_scope_type",
        ),
        CheckConstraint("json_valid(body_json)", name="ck_fa_config_templates_body_json"),
    )


class ConfigVersion(Base):
    __tablename__ = "fa_config_versions"

    id: Mapped[str] = _text(pk=True)
    template_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_config_templates.id", ondelete="RESTRICT"), nullable=False
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="draft")
    schema_version: Mapped[str] = mapped_column(Text, nullable=False, server_default="1.0")
    body_json: Mapped[str] = mapped_column(JSONText, nullable=False)
    body_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    change_summary: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 0003：发布后的应用生命周期（基线 status CHECK 不含 applying/applied 等状态）
    apply_status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="", default=""
    )
    applied_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    rolled_back_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    applied_config_json: Mapped[str | None] = mapped_column(JSONText, nullable=True)
    # 0013（v1.1 W2-2）：privileged 技能发布确认（ack）记录 —— 只在 Console 侧，
    # **不进线协议**（ADR-002）。``sha256`` 是本次解析到的 privileged 技能集摘要
    # （skill_id + version_id + manifest_sha256），用来把「确认过的是哪一份技能集」钉死。
    privileged_ack_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    privileged_ack_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    privileged_ack_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("template_id", "version_no", name="uq_fa_config_versions_template_version"),
        CheckConstraint("version_no >= 1", name="ck_fa_config_versions_version_no"),
        CheckConstraint(
            "status IN ('draft','validated','published','retired')",
            name="ck_fa_config_versions_status",
        ),
        CheckConstraint(
            "apply_status IN ('', 'applying', 'applied', 'failed', 'rolled_back')",
            name="ck_fa_config_versions_apply_status",
        ),
        CheckConstraint("json_valid(body_json)", name="ck_fa_config_versions_body_json"),
        Index("idx_config_status", "template_id", "status", "version_no"),
    )


class Runtime(Base):
    __tablename__ = "fa_runtimes"

    id: Mapped[str] = _text(pk=True)
    node_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_nodes.id", ondelete="RESTRICT"), nullable=True
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    runtime_version: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    protocol_version: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    capabilities_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="[]")
    desired_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_config_versions.id", ondelete="SET NULL"), nullable=True
    )
    applied_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_config_versions.id", ondelete="SET NULL"), nullable=True
    )
    last_good_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_config_versions.id", ondelete="SET NULL"), nullable=True
    )
    effective_config_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    applied_config_json: Mapped[str | None] = mapped_column(JSONText, nullable=True)
    #: MINOR-2（AUD-005 审查 R1）：最近一次心跳上报的**组件健康**（JSON 对象）。
    #: ``mark_applied`` 用它复算 degraded 的成因：组件仍异常就不把状态抹成 online，
    #: 状态收敛只由心跳负责（否则会出现最长一个心跳周期的假 online）。
    health_components_json: Mapped[str] = mapped_column(
        JSONText, nullable=False, server_default="{}"
    )
    last_seen_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("node_id", "name", name="uq_fa_runtimes_node_name"),
        CheckConstraint(
            "status IN ('pending','online','degraded','offline','revoked')",
            name="ck_fa_runtimes_status",
        ),
        CheckConstraint("json_valid(capabilities_json)", name="ck_fa_runtimes_capabilities_json"),
        Index("idx_runtime_status", "status", "last_seen_at"),
        Index("idx_runtime_node", "node_id", "status"),
    )


class RuntimeGroup(Base):
    __tablename__ = "fa_runtime_groups"

    id: Mapped[str] = _text(pk=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)


class RuntimeGroupMember(Base):
    __tablename__ = "fa_runtime_group_members"

    group_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_runtime_groups.id", ondelete="CASCADE"), nullable=False
    )
    runtime_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_runtimes.id", ondelete="CASCADE"), nullable=False
    )

    __table_args__ = (PrimaryKeyConstraint("group_id", "runtime_id"),)


class RuntimeTag(Base):
    """CM-006：Runtime 自由标签（运维视角的业务归属，与「分组」互补）。

    - 一台 Runtime 可带多个标签（≤20），同一标签可跨 Runtime 复用；
    - ``(runtime_id, tag)`` 唯一，重复添加幂等；
    - Runtime **物理删除**时由外键 ``ON DELETE CASCADE`` 一并清理；注销
      （``status='revoked'``）只是软状态，标签保留、仍计数进词表/筛选 ——
      要排除已注销机器请显式加 ``?status=online`` 之类的条件（R1 审查 MINOR m2）。
    """

    __tablename__ = "fa_runtime_tags"

    id: Mapped[str] = _text(pk=True)
    runtime_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_runtimes.id", ondelete="CASCADE"), nullable=False
    )
    tag: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("runtime_id", "tag", name="uq_fa_runtime_tags_runtime_tag"),
        CheckConstraint(
            "length(tag) BETWEEN 1 AND 32", name="ck_fa_runtime_tags_tag_len"
        ),
        Index("idx_runtime_tags_tag", "tag", "runtime_id"),
        # 标签筛选是大小写不敏感语义（``lower(tag) IN (...)``）：表达式索引让该查询
        # 真正走索引（迁移 0009，R1 审查 MINOR m6）。
        Index("idx_runtime_tags_tag_lower", text("lower(tag)"), text("runtime_id")),
    )


class EnrollmentToken(Base):
    __tablename__ = "fa_enrollment_tokens"

    id: Mapped[str] = _text(pk=True)
    device_type: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    expires_at: Mapped[str] = mapped_column(Text, nullable=False)
    consumed_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    revoked_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint("device_type IN ('node','runtime')", name="ck_fa_enrollment_tokens_device_type"),
        Index("idx_enroll_target", "device_type", "target_id", "expires_at"),
    )


class DeviceCredential(Base):
    __tablename__ = "fa_device_credentials"

    id: Mapped[str] = _text(pk=True)
    device_type: Mapped[str] = mapped_column(Text, nullable=False)
    device_id: Mapped[str] = mapped_column(Text, nullable=False)
    credential_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    issued_at: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[str] = mapped_column(Text, nullable=False)
    revoked_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_used_at: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("device_type IN ('node','runtime')", name="ck_fa_device_credentials_device_type"),
        CheckConstraint(
            "status IN ('active','rotating','revoked','expired')",
            name="ck_fa_device_credentials_status",
        ),
        Index("idx_device_status", "device_type", "device_id", "status", "expires_at"),
    )


class Secret(Base):
    __tablename__ = "fa_secrets"

    id: Mapped[str] = _text(pk=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    encrypted_value: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_version: Mapped[int] = mapped_column(Integer, nullable=False)
    algorithm: Mapped[str] = mapped_column(Text, nullable=False, server_default="AES-256-GCM")
    rotated_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (CheckConstraint("key_version >= 1", name="ck_fa_secrets_key_version"),)


class SecretBinding(Base):
    __tablename__ = "fa_secret_bindings"

    id: Mapped[str] = _text(pk=True)
    secret_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_secrets.id", ondelete="RESTRICT"), nullable=False
    )
    resource_type: Mapped[str] = mapped_column(Text, nullable=False)
    resource_id: Mapped[str] = mapped_column(Text, nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("secret_id", "resource_type", "resource_id", "purpose",
                         name="uq_fa_secret_bindings_target"),
        CheckConstraint(
            "resource_type IN ('provider','mcp','channel','runtime','node','memory')",
            name="ck_fa_secret_bindings_resource_type",
        ),
    )


class ProviderPreset(Base):
    __tablename__ = "fa_provider_presets"

    id: Mapped[str] = _text(pk=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    model_id: Mapped[str] = mapped_column(Text, nullable=False)
    provider_kind: Mapped[str] = mapped_column(Text, nullable=False, server_default="openai_compatible")
    options_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="{}")
    secret_ref_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_secrets.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "provider_kind IN ('openai_compatible','custom_adapter')",
            name="ck_fa_provider_presets_kind",
        ),
        CheckConstraint("json_valid(options_json)", name="ck_fa_provider_presets_options_json"),
    )


class Profile(Base):
    __tablename__ = "fa_profiles"

    id: Mapped[str] = _text(pk=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)


class ProfileArtifact(Base):
    __tablename__ = "fa_profile_artifacts"

    id: Mapped[str] = _text(pk=True)
    profile_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # 0005：草稿/发布状态（M-09 / UI-08）。只有 published 版本生效；
    # 生效版本 = 同 (profile_id, kind, path) 下 published_at 最新的一条。
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="draft")
    published_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("profile_id", "kind", "path", "version",
                         name="uq_fa_profile_artifacts_version"),
        CheckConstraint(
            "kind IN ('SOUL','AGENTS','SKILL','USER','MEMORY','OTHER')",
            name="ck_fa_profile_artifacts_kind",
        ),
        CheckConstraint(
            "status IN ('draft','published')", name="ck_fa_profile_artifacts_status"
        ),
        CheckConstraint("version >= 1", name="ck_fa_profile_artifacts_version"),
        Index("idx_profile_artifacts", "profile_id", "kind", "version"),
    )


class McpServer(Base):
    __tablename__ = "fa_mcp_servers"

    id: Mapped[str] = _text(pk=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    transport: Mapped[str] = mapped_column(Text, nullable=False)
    endpoint: Mapped[str | None] = mapped_column(Text, nullable=True)
    settings_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="{}")
    risk_level: Mapped[str] = mapped_column(Text, nullable=False, server_default="read_only")
    secret_ref_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_secrets.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint("transport IN ('stdio','http','sse')", name="ck_fa_mcp_servers_transport"),
        CheckConstraint(
            "risk_level IN ('read_only','business_write','privileged')",
            name="ck_fa_mcp_servers_risk_level",
        ),
        CheckConstraint("json_valid(settings_json)", name="ck_fa_mcp_servers_settings_json"),
    )


class Channel(Base):
    __tablename__ = "fa_channels"

    id: Mapped[str] = _text(pk=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    channel_type: Mapped[str] = mapped_column(Text, nullable=False)
    #: 通道归属的 Runtime（复审 MAJOR-02）：生效配置只下发给归属命中项，
    #: 避免多 Runtime 用同一个 bot_id 重复建连（企微侧互踢 → 重连风暴）。
    #: ``NULL`` = 历史未归属（仅由「最早创建的 Runtime」兜底承接，见
    #: ``config_service.channels_section``）；单 Runtime 部署升级后行为不变。
    runtime_id: Mapped[str | None] = mapped_column(
        Text,
        ForeignKey("fa_runtimes.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    settings_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="{}")
    secret_ref_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_secrets.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "channel_type IN ('wecom','web','cli','other')", name="ck_fa_channels_type"
        ),
        CheckConstraint("json_valid(settings_json)", name="ck_fa_channels_settings_json"),
    )


class ConfigAssignment(Base):
    __tablename__ = "fa_config_assignments"

    id: Mapped[str] = _text(pk=True)
    runtime_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_runtimes.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    desired_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_config_versions.id", ondelete="SET NULL"), nullable=True
    )
    applied_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_config_versions.id", ondelete="SET NULL"), nullable=True
    )
    last_good_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_config_versions.id", ondelete="SET NULL"), nullable=True
    )
    reconcile_status: Mapped[str] = mapped_column(Text, nullable=False, server_default="in_sync")
    last_error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_reconciled_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: MAJOR-1（AUD-005 审查 R1）：**针对当前期望版本**已确认的应用失败次数。
    #: 只有 ``apply_attempts_version_id`` 仍等于期望版本时计数才有效 —— 换了期望版本
    #: （新修复版 / 回滚）计数自动归零，避免「上一版本的失败次数」卡死新版本下发。
    apply_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    apply_attempts_version_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "reconcile_status IN ('in_sync','pending','applying','drift','failed','unknown')",
            name="ck_fa_config_assignments_reconcile_status",
        ),
        Index("idx_config_reconcile", "reconcile_status", "updated_at"),
    )


class Operation(Base):
    __tablename__ = "fa_operations"

    id: Mapped[str] = _text(pk=True)
    runtime_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_runtimes.id", ondelete="RESTRICT"), nullable=True
    )
    node_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_nodes.id", ondelete="RESTRICT"), nullable=True
    )
    operation_type: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="queued")
    phase: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    requested_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    request_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="{}")
    result_json: Mapped[str | None] = mapped_column(JSONText, nullable=True)
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    finished_at: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("requested_by", "idempotency_key", name="uq_fa_operations_idempotency"),
        CheckConstraint(
            "operation_type IN ('config_apply','config_rollback','restart','start','stop',"
            "'recreate','upgrade','rollback')",
            name="ck_fa_operations_type",
        ),
        CheckConstraint(
            "status IN ('queued','accepted','running','succeeded','failed','timed_out',"
            "'cancelled','unknown','reconcile_required')",
            name="ck_fa_operations_status",
        ),
        CheckConstraint("json_valid(request_json)", name="ck_fa_operations_request_json"),
        CheckConstraint(
            "result_json IS NULL OR json_valid(result_json)", name="ck_fa_operations_result_json"
        ),
        Index("idx_operation_status", "status", "created_at"),
        Index("idx_operation_runtime", "runtime_id", "created_at"),
    )


class OperationEvent(Base):
    __tablename__ = "fa_operation_events"

    id: Mapped[str] = _text(pk=True)
    operation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_operations.id", ondelete="RESTRICT"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    phase: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    status: Mapped[str] = mapped_column(Text, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("operation_id", "sequence", name="uq_fa_operation_events_sequence"),
        CheckConstraint("sequence >= 1", name="ck_fa_operation_events_sequence"),
        Index("idx_operation_events", "operation_id", "sequence"),
    )


class TestRun(Base):
    __tablename__ = "fa_test_runs"

    # N-09：类名以 Test 开头会被 pytest 当成测试类收集（PytestCollectionWarning），
    # 这是 ORM 模型，显式声明不参与收集。
    __test__ = False

    id: Mapped[str] = _text(pk=True)
    runtime_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_runtimes.id", ondelete="RESTRICT"), nullable=False
    )
    level: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False, server_default="fast_tool")
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="queued")
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    request_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="{}")
    metrics_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="{}")
    result_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="{}")
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    finished_at: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("created_by", "idempotency_key", name="uq_fa_test_runs_idempotency"),
        CheckConstraint(
            "level IN ('health','provider','mcp','agent_e2e','release_smoke')",
            name="ck_fa_test_runs_level",
        ),
        CheckConstraint(
            "status IN ('queued','running','succeeded','failed','timed_out','cancelled')",
            name="ck_fa_test_runs_status",
        ),
        CheckConstraint("json_valid(request_json)", name="ck_fa_test_runs_request_json"),
        CheckConstraint("json_valid(metrics_json)", name="ck_fa_test_runs_metrics_json"),
        CheckConstraint("json_valid(result_json)", name="ck_fa_test_runs_result_json"),
        Index("idx_test_runtime", "runtime_id", "created_at"),
    )


class MetricSample(Base):
    __tablename__ = "fa_metric_samples"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    runtime_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_runtimes.id", ondelete="RESTRICT"), nullable=False
    )
    bucket_start: Mapped[str] = mapped_column(Text, nullable=False)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    ttft_p95_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ttfv_p95_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_p95_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model_calls_avg: Mapped[float | None] = mapped_column(Float, nullable=True)
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("runtime_id", "bucket_start", name="uq_fa_metric_samples_bucket"),
        CheckConstraint("sample_count >= 0", name="ck_fa_metric_samples_sample_count"),
        Index("idx_metric_time", "runtime_id", "bucket_start"),
    )


class AuditEvent(Base):
    __tablename__ = "fa_audit_events"

    id: Mapped[str] = _text(pk=True)
    actor_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    actor_type: Mapped[str] = mapped_column(Text, nullable=False, server_default="user")
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[str] = mapped_column(Text, nullable=False)
    request_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    before_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="{}")
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "actor_type IN ('user','runtime','node','system')", name="ck_fa_audit_events_actor_type"
        ),
        CheckConstraint(
            "outcome IN ('allowed','denied','success','failure')", name="ck_fa_audit_events_outcome"
        ),
        CheckConstraint("json_valid(detail_json)", name="ck_fa_audit_events_detail_json"),
        Index("idx_audit_time", "created_at"),
        Index("idx_audit_actor", "actor_id", "created_at"),
    )


class Backup(Base):
    __tablename__ = "fa_backups"

    id: Mapped[str] = _text(pk=True)
    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checksum: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[str] = mapped_column(Text, nullable=False)
    completed_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # v1.1 备份元数据（0014；设计 `01_postgresql_migration.md` §5.6）：
    # 同一张表同时容纳 SQLite 文件库与 PG custom 归档，恢复/审计时按方言分流。
    db_dialect: Mapped[str | None] = mapped_column(Text, nullable=True)
    backup_format: Mapped[str | None] = mapped_column(Text, nullable=True)
    server_version: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('running','succeeded','failed','restored')", name="ck_fa_backups_status"
        ),
    )


class ControlMessage(Base):
    """控制协议入站消息去重（§7.5 重放保护 / 幂等）。

    ``(device_type, device_id, direction, message_id)`` 唯一：同一 message_id 重复到达时
    直接返回已记录的 ``response_json``，不重复执行命令。Console 重启后仍然生效。
    """

    __tablename__ = "fa_control_messages"

    id: Mapped[str] = _text(pk=True)
    device_type: Mapped[str] = mapped_column(Text, nullable=False)
    device_id: Mapped[str] = mapped_column(Text, nullable=False)
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    message_id: Mapped[str] = mapped_column(Text, nullable=False)
    message_type: Mapped[str] = mapped_column(Text, nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[str] = mapped_column(Text, nullable=False)
    response_json: Mapped[str | None] = mapped_column(JSONText, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "device_type", "device_id", "direction", "message_id",
            name="uq_fa_control_messages_message",
        ),
        CheckConstraint(
            "device_type IN ('node','runtime')", name="ck_fa_control_messages_device_type"
        ),
        CheckConstraint(
            "direction IN ('inbound','outbound')", name="ck_fa_control_messages_direction"
        ),
        Index("idx_control_messages_time", "received_at"),
    )


class CanaryRelease(Base):
    """CFG-008 灰度发布过程（migration 0004）。

    试点先应用；``advance`` 才扩大到一个分组；试点或扩大阶段失败即停止，
    剩余 Runtime 保持原配置不变（``results_json`` 记录逐台结果与差异）。

    0007 追加：
    - ``batch_size``：扩大阶段每批下发的成员数（1 = 逐台扩大），进度可算；
    - ``batches_json``：**不可变的批次流水**（seq / 成员 / 状态 / 起止时间 / 停止原因），
      与 ``audit_service`` 的 ``config.canary.batch`` 审计行互为佐证。

    0009 追加：
    - ``idempotency_key``：``(created_by, idempotency_key)`` 唯一（部分索引，空键不约束），
      前端重试/双击不会建出第二条灰度；
    - ``phase`` 语义不变；``status`` 仍只有 pending/pilot_applied/expanding/succeeded/
      stopped/failed（人工取消也用 ``stopped`` + ``stop_reason=ABORTED``，不新增枚举）。
    """

    __tablename__ = "fa_canary_releases"

    id: Mapped[str] = _text(pk=True)
    group_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_runtime_groups.id", ondelete="RESTRICT"), nullable=False
    )
    config_version_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_config_versions.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    phase: Mapped[str] = mapped_column(Text, nullable=False, server_default="pilot")
    pilot_runtime_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_runtimes.id", ondelete="SET NULL"), nullable=True
    )
    members_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="[]")
    results_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="{}")
    batch_size: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    batches_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="[]")
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    stop_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','pilot_applied','expanding','succeeded','stopped','failed')",
            name="ck_fa_canary_releases_status",
        ),
        CheckConstraint("json_valid(members_json)", name="ck_fa_canary_members_json"),
        CheckConstraint("json_valid(results_json)", name="ck_fa_canary_results_json"),
        Index("idx_canary_group", "group_id", "created_at"),
        Index("idx_canary_status", "status", "updated_at"),
        # 0009：幂等键唯一。空键（存量行 / 未走 API 的内部调用）不参与唯一约束，
        # 因此用部分索引而不是 UniqueConstraint —— 否则存量行会互相冲突。
        Index(
            "uq_canary_idempotency", "created_by", "idempotency_key",
            unique=True, sqlite_where=text("idempotency_key <> ''"),
        ),
    )


class UserSession(Base):
    """服务端会话（migration 0002）。

    需求 SEC-001 要求「会话过期、强制退出」，需要可撤销的服务端状态；
    基线 DDL 的 25 张表没有会话表，因此以独立迁移引入，不修改基线表结构。
    只存 token 的 SHA-256 摘要，不存明文。
    """

    __tablename__ = "fa_user_sessions"

    id: Mapped[str] = _text(pk=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    csrf_hash: Mapped[str] = mapped_column(Text, nullable=False)
    user_agent: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    ip_address: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[str] = mapped_column(Text, nullable=False)
    revoked_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_seen_at: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (Index("idx_user_sessions_user", "user_id", "expires_at"),)


class Confirmation(Base):
    """高风险操作的二次确认凭据（SEC-007）。

    一行 = 一次「发起 → 确认 → 执行」的完整凭据链：

    - ``intent_sha256`` 把凭据**绑定到具体的变更内容**（不是只有目标 id）：
      确认了「把密钥 A 轮换成 X」就拿不到「把密钥 A 轮换成 Y」的执行权；
    - ``token_sha256`` 只存摘要，明文一次性 token 仅在 ``POST /confirmations``
      响应里出现一次，服务端事后无法回放；
    - ``status``：``pending``（待确认）→ ``confirmed``（已确认，可执行一次）→
      ``consumed``（已用掉，不可重放）；``cancelled`` 为人工撤销。
    - 执行后 ``consumed_at`` / ``consumed_by`` 与 ``confirmed_by`` 一起构成审计链，
      证明「谁申请、谁确认、谁执行」。
    """

    __tablename__ = "fa_confirmations"

    id: Mapped[str] = _text(pk=True)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[str] = mapped_column(Text, nullable=False)
    intent_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    token_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    requested_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    request_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_at: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[str] = mapped_column(Text, nullable=False)
    confirmed_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    confirmed_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirm_method: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    consumed_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    consumed_at: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','confirmed','consumed','cancelled')",
            name="ck_fa_confirmations_status",
        ),
        CheckConstraint(
            "confirm_method IN ('','token','approver')",
            name="ck_fa_confirmations_method",
        ),
        Index("idx_confirmations_status", "status", "expires_at"),
        Index("idx_confirmations_target", "target_type", "target_id"),
    )


# ---------------------------------------------------------------------------
# v1.1 Skill 资源独立化（迁移 0012；设计见 docs/design/v1.1/02_skill_model.md §4）
#
# 六表把 Skill 从「profile 下 kind='SKILL' 的按路径版本行」升级为全局一级资源：
# 技能库（fa_skills）→ 不可变版本（fa_skill_versions）→ 版本文件集/依赖
# → Profile 挂载（fa_skill_bindings）→ 配置版本使用面快照。
#
# 列口径与 0012 迁移逐列一致。JSON 列此处沿用既有基线写法（TEXT + json_valid），
# 生产 DDL 由 0012 的双方言分支生成（PG 侧 JSONB + jsonb_typeof）；W3「PG 唯一化」
# 会把全部 JSON 列统一改为 console.db.json.JSONDoc。
# ---------------------------------------------------------------------------
class Skill(Base):
    """技能库条目：全局唯一 ``name``（同现状技能目录名正则），首次发布后不可改名。"""

    __tablename__ = "fa_skills"

    id: Mapped[str] = _text(pk=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    #: read_only | business_write | privileged（版本含脚本时必须 privileged）
    risk_level: Mapped[str] = mapped_column(Text, nullable=False, server_default="read_only")
    #: active | deprecated | archived（archived 不可再绑定；不物理删除）
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    labels_json: Mapped[str] = mapped_column(JSONText, nullable=False, server_default="[]")
    owner_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "risk_level IN ('read_only','business_write','privileged')",
            name="ck_fa_skills_risk_level",
        ),
        CheckConstraint(
            "status IN ('active','deprecated','archived')", name="ck_fa_skills_status"
        ),
        CheckConstraint("json_valid(labels_json)", name="ck_fa_skills_labels_json"),
        Index("idx_skills_status", "status", "updated_at"),
    )


class SkillVersion(Base):
    """技能版本（不可变）：``draft → published → revoked``。

    - 发布后文件/元数据只能通过新版本（``version+1``）修改；
    - ``published`` ⇔ ``published_at IS NOT NULL``（DDL CHECK 兜底）；
    - 体积不变量：≤64 文件、单文件 ≤256KB、版本总量 ≤2MiB；
    - ``manifest_sha256`` = sha256(按 ``rel_path`` 排序的 ``rel_path\\0sha256\\n``)。
    """

    __tablename__ = "fa_skill_versions"

    id: Mapped[str] = _text(pk=True)
    skill_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_skills.id", ondelete="RESTRICT"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="draft")
    entry_rel_path: Mapped[str] = mapped_column(Text, nullable=False, server_default="SKILL.md")
    manifest_sha256: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    total_bytes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    changelog: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    based_on_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    revoked_at: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("skill_id", "version", name="uq_fa_skill_versions_number"),
        CheckConstraint("version >= 1", name="ck_fa_skill_versions_version"),
        CheckConstraint(
            "status IN ('draft','published','revoked')", name="ck_fa_skill_versions_status"
        ),
        CheckConstraint(
            "file_count >= 0 AND file_count <= 64", name="ck_fa_skill_versions_file_count"
        ),
        CheckConstraint(
            "total_bytes >= 0 AND total_bytes <= 2097152",
            name="ck_fa_skill_versions_total_bytes",
        ),
        # 已发布版本必须有 published_at，反之亦然（防止「半发布」状态入库）
        CheckConstraint(
            "(status = 'published') = (published_at IS NOT NULL)",
            name="ck_fa_skill_versions_published_at",
        ),
        Index("idx_skill_versions_status", "skill_id", "status", "version"),
    )


class SkillFile(Base):
    """版本文件集：``rel_path`` 相对**技能根**（``SKILL.md`` / ``scripts/x.py``）。

    下载/落盘路径由 ``skills/<skill.name>/<rel_path>`` 派生，避免技能改名导致路径漂移；
    ``size_bytes`` 上限 256KB 与 SEC-008 上传约束一致。
    """

    __tablename__ = "fa_skill_files"

    id: Mapped[str] = _text(pk=True)
    skill_version_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_skill_versions.id", ondelete="RESTRICT"), nullable=False
    )
    rel_path: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    content_kind: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("skill_version_id", "rel_path", name="uq_fa_skill_files_path"),
        CheckConstraint(
            "size_bytes >= 0 AND size_bytes <= 262144", name="ck_fa_skill_files_size_bytes"
        ),
        CheckConstraint(
            "content_kind IN ('doc','script','asset')", name="ck_fa_skill_files_content_kind"
        ),
        Index("idx_skill_files_version", "skill_version_id"),
    )


class SkillDependency(Base):
    """技能依赖：``version_constraint`` 形如 ``exact:<n>`` / ``>=:<n>``。

    ``optional=1`` 的依赖缺失不阻塞发布；非可选依赖必须指向已发布版本且无环。
    """

    __tablename__ = "fa_skill_dependencies"

    id: Mapped[str] = _text(pk=True)
    skill_version_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_skill_versions.id", ondelete="RESTRICT"), nullable=False
    )
    depends_on_skill_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_skills.id", ondelete="RESTRICT"), nullable=False
    )
    version_constraint: Mapped[str] = mapped_column(Text, nullable=False)
    optional: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    __table_args__ = (
        UniqueConstraint(
            "skill_version_id", "depends_on_skill_id", name="uq_fa_skill_dependencies_target"
        ),
        CheckConstraint("optional IN (0,1)", name="ck_fa_skill_dependencies_optional"),
    )


class SkillBinding(Base):
    """Profile × Skill 挂载（有序）。

    - ``version_policy='follow_published'`` + ``pinned_version_id IS NULL``：
      默认策略，发布期解析为该技能**最新 published 版本**；
    - ``version_policy='pinned'``：``pinned_version_id`` 必填（DDL CHECK 兜底），
      锁定到指定已发布版本，版本被下架时发布 fail-closed；
    - ``priority`` 决定同一 profile 内的注入顺序（与 ``name`` 共同排序）；
    - ``(profile_id, skill_id)`` 唯一：同一 profile 不重复挂载同一技能。
    """

    __tablename__ = "fa_skill_bindings"

    id: Mapped[str] = _text(pk=True)
    profile_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_profiles.id", ondelete="CASCADE"), nullable=False
    )
    skill_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_skills.id", ondelete="RESTRICT"), nullable=False
    )
    version_policy: Mapped[str] = mapped_column(Text, nullable=False, server_default="pinned")
    pinned_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_skill_versions.id", ondelete="SET NULL"), nullable=True
    )
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
    enabled: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("fa_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("profile_id", "skill_id", name="uq_fa_skill_bindings_profile_skill"),
        CheckConstraint(
            "version_policy IN ('pinned','follow_published')",
            name="ck_fa_skill_bindings_policy",
        ),
        CheckConstraint("enabled IN (0,1)", name="ck_fa_skill_bindings_enabled"),
        CheckConstraint(
            "version_policy <> 'pinned' OR pinned_version_id IS NOT NULL",
            name="ck_fa_skill_bindings_pinned",
        ),
        Index("idx_skill_bindings_profile", "profile_id", "priority"),
    )


class ConfigSkillSnapshot(Base):
    """配置版本 → 技能版本固化的使用面快照（发布期写入，一技能一行）。

    配置版本不可变：技能后续升级/下架不回溯已发布配置，快照就是「这版配置用了哪版技能」
    的权威来源（审计 / usages 查询 / 回滚判断）。
    """

    __tablename__ = "fa_config_skill_snapshots"

    config_version_id: Mapped[str] = mapped_column(
        Text, ForeignKey("fa_config_versions.id", ondelete="CASCADE"), primary_key=True
    )
    skill_id: Mapped[str] = mapped_column(Text, primary_key=True)
    skill_version_id: Mapped[str] = mapped_column(Text, nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    resolved_at: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        Index("idx_config_skill_snapshots_skill", "skill_id", "skill_version_id"),
    )


__all__ = [
    "User", "Role", "UserRole", "Node", "ConfigTemplate", "ConfigVersion", "Runtime",
    "RuntimeGroup", "RuntimeGroupMember", "EnrollmentToken", "DeviceCredential", "Secret",
    "SecretBinding", "ProviderPreset", "Profile", "ProfileArtifact", "McpServer", "Channel",
    "ConfigAssignment", "Operation", "OperationEvent", "TestRun", "MetricSample", "AuditEvent",
    "Backup", "ControlMessage", "CanaryRelease", "UserSession", "Confirmation",
    "Skill", "SkillVersion", "SkillFile", "SkillDependency", "SkillBinding",
    "ConfigSkillSnapshot",
]
