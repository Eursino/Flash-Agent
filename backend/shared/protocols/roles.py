"""角色与权限目录（需求 §3.1 / §7.3 的唯一代码来源）。

规则：
- 角色（RBAC）决定「能做什么动作」；
- 资源 scope（global / runtime_group / runtime）决定「能对哪些资源做」；
- 两者同时满足才放行（SEC-002 双重校验）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

SCOPE_GLOBAL = "global"
SCOPE_RUNTIME_GROUP = "runtime_group"
SCOPE_RUNTIME = "runtime"
VALID_SCOPE_TYPES = frozenset({SCOPE_GLOBAL, SCOPE_RUNTIME_GROUP, SCOPE_RUNTIME})


class RoleCode(str, Enum):
    SYSTEM_ADMIN = "system_admin"
    RUNTIME_ADMIN = "runtime_admin"
    CONFIG_EDITOR = "config_editor"
    TESTER = "tester"
    AUDITOR = "auditor"
    VIEWER = "viewer"


class Permission(str, Enum):
    # 用户与角色
    USERS_READ = "users:read"
    USERS_WRITE = "users:write"
    # 节点与运行时
    NODES_READ = "nodes:read"
    NODES_WRITE = "nodes:write"
    RUNTIMES_READ = "runtimes:read"
    RUNTIMES_WRITE = "runtimes:write"
    RUNTIMES_OPERATE = "runtimes:operate"
    # 配置中心
    CONFIGS_READ = "configs:read"
    CONFIGS_WRITE = "configs:write"
    CONFIGS_PUBLISH = "configs:publish"
    # 测试与指标
    TESTS_READ = "tests:read"
    TESTS_WRITE = "tests:write"
    METRICS_READ = "metrics:read"
    # 审计与备份
    AUDIT_READ = "audit:read"
    BACKUPS_READ = "backups:read"
    BACKUPS_WRITE = "backups:write"
    # 密钥与资源清单
    SECRETS_READ = "secrets:read"
    SECRETS_WRITE = "secrets:write"
    PROVIDERS_READ = "providers:read"
    PROVIDERS_WRITE = "providers:write"
    PROFILES_READ = "profiles:read"
    PROFILES_WRITE = "profiles:write"
    MCP_READ = "mcp:read"
    MCP_WRITE = "mcp:write"
    CHANNELS_READ = "channels:read"
    CHANNELS_WRITE = "channels:write"


_READ_ONLY = frozenset(
    {
        Permission.NODES_READ,
        Permission.RUNTIMES_READ,
        Permission.CONFIGS_READ,
        Permission.TESTS_READ,
        Permission.METRICS_READ,
        Permission.PROVIDERS_READ,
        Permission.PROFILES_READ,
        Permission.MCP_READ,
        Permission.CHANNELS_READ,
    }
)

# 需求 §3.1 的六角色授权矩阵。
ROLE_PERMISSIONS: dict[RoleCode, frozenset[Permission]] = {
    RoleCode.SYSTEM_ADMIN: frozenset(Permission),
    RoleCode.RUNTIME_ADMIN: frozenset(
        {
            Permission.NODES_READ,
            Permission.NODES_WRITE,
            Permission.RUNTIMES_READ,
            Permission.RUNTIMES_WRITE,
            Permission.RUNTIMES_OPERATE,
            Permission.CONFIGS_READ,
            Permission.CONFIGS_WRITE,
            Permission.CONFIGS_PUBLISH,
            Permission.TESTS_READ,
            Permission.TESTS_WRITE,
            Permission.METRICS_READ,
            Permission.AUDIT_READ,
            Permission.PROVIDERS_READ,
            Permission.PROFILES_READ,
            Permission.MCP_READ,
            Permission.CHANNELS_READ,
        }
    ),
    # 配置编辑者可编辑草稿/测试连接/申请发布，但不能发布或重建容器。
    RoleCode.CONFIG_EDITOR: frozenset(_READ_ONLY | {Permission.CONFIGS_WRITE, Permission.TESTS_WRITE}),
    RoleCode.TESTER: frozenset(
        {Permission.RUNTIMES_READ, Permission.CONFIGS_READ, Permission.TESTS_READ,
         Permission.TESTS_WRITE, Permission.METRICS_READ, Permission.PROVIDERS_READ,
         Permission.PROFILES_READ, Permission.MCP_READ}
    ),
    RoleCode.AUDITOR: frozenset(
        _READ_ONLY | {Permission.AUDIT_READ, Permission.BACKUPS_READ}
    ),
    RoleCode.VIEWER: frozenset(
        _READ_ONLY - {Permission.CONFIGS_READ}
    ),
}

ROLE_DISPLAY_NAMES: dict[RoleCode, str] = {
    RoleCode.SYSTEM_ADMIN: "系统管理员",
    RoleCode.RUNTIME_ADMIN: "运行时管理员",
    RoleCode.CONFIG_EDITOR: "配置编辑者",
    RoleCode.TESTER: "测试人员",
    RoleCode.AUDITOR: "审计员",
    RoleCode.VIEWER: "观察者",
}


@dataclass(frozen=True, slots=True)
class RoleGrant:
    """一条 fa_user_roles 记录。"""

    role: RoleCode
    scope_type: str = SCOPE_GLOBAL
    scope_id: str = ""

    def __post_init__(self) -> None:
        if self.scope_type not in VALID_SCOPE_TYPES:
            raise ValueError(f"invalid scope_type: {self.scope_type}")
        if self.scope_type == SCOPE_GLOBAL and self.scope_id:
            raise ValueError("global scope must not carry scope_id")
        if self.scope_type != SCOPE_GLOBAL and not self.scope_id:
            raise ValueError(f"{self.scope_type} scope requires scope_id")


def role_has_permission(role: RoleCode, permission: Permission) -> bool:
    return permission in ROLE_PERMISSIONS[role]


def permissions_for_roles(roles: set[RoleCode]) -> set[Permission]:
    granted: set[Permission] = set()
    for role in roles:
        granted |= ROLE_PERMISSIONS[role]
    return granted


def grant_covers(grant: RoleGrant, scope_type: str | None, scope_id: str | None) -> bool:
    """判断授权条目是否覆盖目标资源。

    - global 授权覆盖一切；
    - runtime_group 授权覆盖该分组本身与其下 runtime（scope_id 由调用方解析后传入 group 链）；
    - runtime 授权只覆盖该 runtime。
    """
    if grant.scope_type == SCOPE_GLOBAL:
        return True
    if scope_type is None or scope_id is None:
        return False
    if grant.scope_type == SCOPE_RUNTIME:
        return scope_type == SCOPE_RUNTIME and grant.scope_id == scope_id
    if grant.scope_type == SCOPE_RUNTIME_GROUP:
        return grant.scope_id == scope_id if scope_type == SCOPE_RUNTIME_GROUP else False
    return False
