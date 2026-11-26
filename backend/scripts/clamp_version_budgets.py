"""存量已发布版本的执行预算越界 → 生成「夹取后」的 draft 版本（R6-BE-fix MINOR-3）。

背景
----
P3-3 的 validate/publish 双门只拦**新发布**：已经 ``published`` 的版本（R6 现场的
``fast_tool 4/3/180``）仍可被 ``config:apply`` / ``config:rollback`` 下发，运行期
``ModePolicy.clamp()`` 会把它夹到 ``HARD_LIMITS``（fast_tool 2/1）—— 面板显示与实际执行
不一致。apply/rollback 现在会随响应返回 ``warnings``（``MODE_CEILING_EXCEEDED``），
本脚本是那条告警里的「一键纠正」。

**不回溯存量**：已发布版本的 body 是不可变快照（``body_sha256`` 是版本指纹，改写会让
设备侧已应用哈希对不上）。因此纠正动作是**在同模板下新建一个 draft 版本**，把 ``runner``
里越界的预算字段夹到硬上限，其余内容逐字保留；运维校验后再发布、再下发。

用法
----
::

    # 1) 只看计划（默认 dry-run，零写入）
    python scripts/clamp_version_budgets.py --database-url postgresql+psycopg://...

    # 2) 实跑：每个越界的已发布版本生成一个 draft 纠正版本 + 审计
    python scripts/clamp_version_budgets.py --database-url ... --apply

    # 3) 只看某个模板
    python scripts/clamp_version_budgets.py --database-url ... --template-id <id>

退出码
------
0 成功（含「没有越界版本 → 无事可做」）
1 存在生成失败的版本（其余版本已提交，详情见输出）
2 参数/数据库错误
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# 直接执行时 sys.path[0] 是 <repo>/scripts，不含仓库根。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from console.db.base import create_db_engine, create_session_factory  # noqa: E402
from console.db.models import ConfigTemplate, ConfigVersion  # noqa: E402
from console.services import config_service  # noqa: E402
from console.services.audit_service import record_audit  # noqa: E402
from shared.protocols.urls import redact_url  # noqa: E402

DEFAULT_DATABASE_URL = "sqlite:///./var/flash_agent_console.db"
#: 纠正动作的审计 action（与 API 侧 ``config.*`` 同命名空间，便于串起来看）。
AUDIT_ACTION = "config.version.clamp_budgets"


def clamp_budgets(body: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """返回 ``(夹取后的 body, 变更清单)``；不改动入参（深拷贝，R6-BE-fix MINOR-6 同口径）。"""
    cloned = json.loads(json.dumps(body, ensure_ascii=False))
    runner = cloned.get("runner")
    if not isinstance(runner, dict):
        return cloned, []
    mode = runner.get("mode")
    ceiling = config_service.mode_ceiling(mode) if isinstance(mode, str) else {}
    applied: list[dict[str, Any]] = []
    for field_name in ("max_model_calls", "max_tool_rounds", "max_recovery_calls"):
        value = runner.get(field_name)
        limit = ceiling.get(field_name)
        if isinstance(value, bool) or not isinstance(value, int) or limit is None:
            continue
        if value > limit:
            runner[field_name] = limit
            applied.append({"field": field_name, "from": value, "to": limit})
    return cloned, applied


def plan(db: Session, *, template_id: str | None = None) -> list[dict[str, Any]]:
    """枚举越界的已发布版本（只读）。"""
    statement = select(ConfigVersion).where(ConfigVersion.status == "published")
    if template_id:
        statement = statement.where(ConfigVersion.template_id == template_id)
    statement = statement.order_by(ConfigVersion.template_id, ConfigVersion.version_no)
    entries: list[dict[str, Any]] = []
    for version in db.scalars(statement).all():
        warnings = config_service.version_mode_ceiling_warnings(version)
        if not warnings:
            continue
        try:
            body = json.loads(version.body_json or "{}")
        except ValueError:
            body = {}
        clamped, applied = clamp_budgets(body if isinstance(body, dict) else {})
        template = db.get(ConfigTemplate, version.template_id)
        entries.append({
            "version": version,
            "template": template,
            "warnings": warnings,
            "clamped_body": clamped,
            "clamped": applied,
            "clamped_sha256": config_service.body_sha256(clamped),
        })
    return entries


def _already_corrected(db: Session, entry: dict[str, Any]) -> str | None:
    """同模板下已存在夹取后 body 的版本 → 返回其 id（幂等，避免重复生成）。"""
    rows = db.scalars(
        select(ConfigVersion).where(ConfigVersion.template_id == entry["version"].template_id)
    ).all()
    for row in rows:
        if row.body_sha256 == entry["clamped_sha256"]:
            return row.id
    return None


def apply_entry(db: Session, entry: dict[str, Any]) -> dict[str, Any]:
    """为单个越界版本生成 draft 纠正版本 + 审计（调用方负责事务）。"""
    version: ConfigVersion = entry["version"]
    existing = _already_corrected(db, entry)
    if existing:
        return {"version_id": version.id, "skipped": True, "existing_version_id": existing}
    clamped = config_service.create_version(
        db,
        template_id=version.template_id,
        body=entry["clamped_body"],
        change_summary=(
            f"自动纠正执行预算越界（源自 v{version.version_no} {version.id}）："
            + ", ".join(f"{item['field']} {item['from']}→{item['to']}" for item in entry["clamped"])
        )[:500],
        created_by=None,
    )
    record_audit(
        db,
        action=AUDIT_ACTION,
        target_type="config_version",
        target_id=clamped.id,
        outcome="success",
        actor_id=None,
        actor_type="system",
        # 无来源 → 有 draft 纠正版本（SEC-005 要求显式前后态）。
        before={"version_id": None, "source_version_id": version.id,
                "source_version_no": version.version_no},
        after={"version_id": clamped.id, "version_no": clamped.version_no,
               "status": clamped.status, "body_sha256": clamped.body_sha256},
        detail={
            "source_version_id": version.id,
            "source_body_sha256": version.body_sha256,
            "clamped": entry["clamped"],
            "mode_ceiling_warnings": entry["warnings"],
        },
    )
    return {"version_id": version.id, "skipped": False, "created_version_id": clamped.id,
            "created_version_no": clamped.version_no}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="存量配置版本的执行预算越界一键纠正（生成 draft）")
    parser.add_argument("--database-url", default=DEFAULT_DATABASE_URL)
    parser.add_argument("--template-id", default=None)
    parser.add_argument("--apply", action="store_true", help="实跑（默认只打印计划）")
    args = parser.parse_args(argv)

    engine = create_db_engine(args.database_url)
    session_factory = create_session_factory(engine)
    failures = 0
    try:
        with session_factory() as db:
            entries = plan(db, template_id=args.template_id)
            if not entries:
                print("没有执行预算越界的已发布版本（无需纠正）")
                return 0
            print(f"数据库: {redact_url(args.database_url)}")
            print(f"越界版本: {len(entries)} 个（{'实跑' if args.apply else 'dry-run'}）")
            for entry in entries:
                version: ConfigVersion = entry["version"]
                fields = ", ".join(
                    f"{item['field']} {item['from']}→{item['to']}" for item in entry["clamped"]
                )
                print(
                    f"  template={version.template_id} v{version.version_no} ({version.id}) "
                    f"越界: {fields}"
                )
            if not args.apply:
                print("dry-run：未写入任何内容（加 --apply 生成 draft 纠正版本）")
                return 0
            for entry in entries:
                try:
                    result = apply_entry(db, entry)
                except SQLAlchemyError as exc:  # 单条失败不掩盖其余，但如实计失败
                    db.rollback()
                    failures += 1
                    print(f"  !! 生成失败 {entry['version'].id}: {type(exc).__name__}")
                    continue
                db.commit()
                status = (
                    f"已存在纠正版本 {result['existing_version_id']}（跳过）"
                    if result["skipped"]
                    else f"已生成 draft v{result['created_version_no']} ({result['created_version_id']})"
                )
                print(f"  {entry['version'].id} → {status}")
    except SQLAlchemyError as exc:
        print(f"数据库错误: {type(exc).__name__}", file=sys.stderr)
        return 2
    finally:
        engine.dispose()
    return 1 if failures else 0


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
