"""0010 — 配置应用失败的重试计数 + 组件健康持久化（AUD-005 审查 R1）

Revision ID: 0010_config_apply_retry
Revises: 0009_runtime_tag_lower_index
Create Date: 2026-11-24 (UTC)

> 合并验证（`t_287a83e8`）说明：本迁移原编号 `0009`，与并行卡 CM-003 R1 的
> `0009_runtime_tag_lower_index` 撞号（两个 head）。rebase 时按到达顺序重编号为
> `0010` 并链接在其后，DDL 内容不变。

两处改动都来自 ``code_review_report_aud004_005_r1.md``：

**MAJOR-1（无退避无上限重推）** —— ``_collect_config_pushes`` 在 AUD-005 之后也会向
``degraded`` 的 Runtime 下发配置（自愈路径）。但设备**明确拒绝应用**（``CONFIG_FAILED``）
时，旧实现每个 tick 都把同一版本再推一次：无退避、无上限，且每轮写 ``mark_failed``
+ ``config.apply.failed`` 审计（append-only）→ 一行未收敛的设备可产生 2 行/秒的审计增长。
新增两个只增列：

- ``apply_attempts``：**针对当前期望版本**已确认的失败次数（退避与上限都以它为准）；
- ``apply_attempts_version_id``：该计数归属的期望版本；期望版本变化即视为 0 次。

**MINOR-2（mark_applied 抹平组件故障）** —— ``mark_applied`` 无条件把 ``status`` 置
``online``；AUD-005 让 degraded 也能收配置后，因通道/runner 组件异常 degraded 的
Runtime 一应用配置就显示 online，直到下一次心跳才回到 degraded（假 online 窗口）。
``fa_runtimes.health_components_json`` 记录**最近一次心跳上报的组件健康**，应用配置时
据它复算：组件仍异常就保持 degraded，收敛 online 只由心跳负责。

只加列、不改既有行：``apply_attempts`` 默认 0、``apply_attempts_version_id`` 为 NULL
（NULL ≠ 任何版本 ⇒ 现存记录按「0 次失败」处理），``health_components_json`` 默认
``'{}'``（无组件异常记录 ⇒ 配置应用后可正常收敛）。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0010_config_apply_retry"
down_revision: str | None = "0009_runtime_tag_lower_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SQLITE = "sqlite"
_POSTGRES = "postgresql"

#: PostgreSQL 分支（v1.1 W3-3）：`fa_runtimes.health_components_json` 是对象语义 JSON，
#: PG 用 JSONB + jsonb_typeof（§5.4 列级语义；SQLite 侧 0010 未加 CHECK，保持原样）。
_PG_UPGRADE: tuple[str, ...] = (
    "ALTER TABLE fa_config_assignments "
    "ADD COLUMN apply_attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE fa_config_assignments "
    "ADD COLUMN apply_attempts_version_id TEXT",
    "ALTER TABLE fa_runtimes ADD COLUMN health_components_json JSONB NOT NULL "
    "DEFAULT '{}'::jsonb CHECK (jsonb_typeof(health_components_json) = 'object')",
)

_PG_DOWNGRADE: tuple[str, ...] = (
    "ALTER TABLE fa_runtimes DROP COLUMN health_components_json",
    "ALTER TABLE fa_config_assignments DROP COLUMN apply_attempts_version_id",
    "ALTER TABLE fa_config_assignments DROP COLUMN apply_attempts",
)


def upgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_UPGRADE:
            op.execute(statement)
        return
    op.execute(
        "ALTER TABLE fa_config_assignments "
        "ADD COLUMN apply_attempts INTEGER NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE fa_config_assignments "
        "ADD COLUMN apply_attempts_version_id TEXT"
    )
    op.execute(
        "ALTER TABLE fa_runtimes "
        "ADD COLUMN health_components_json TEXT NOT NULL DEFAULT '{}'"
    )
    op.execute("PRAGMA user_version = 10")


def downgrade() -> None:
    if op.get_bind().dialect.name == _POSTGRES:
        for statement in _PG_DOWNGRADE:
            op.execute(statement)
        return
    op.execute("ALTER TABLE fa_runtimes DROP COLUMN health_components_json")
    op.execute("ALTER TABLE fa_config_assignments DROP COLUMN apply_attempts_version_id")
    op.execute("ALTER TABLE fa_config_assignments DROP COLUMN apply_attempts")
    op.execute("PRAGMA user_version = 9")
