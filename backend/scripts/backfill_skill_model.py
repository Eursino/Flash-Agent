"""legacy SKILL 回填 CLI（v1.1 W1-2：migrate + delete + ``--rollback``）。

用法（停机窗口内一次性运维，非应用启动路径）::

    # 1) 只看计划：聚合映射 / 去重 / 后缀 / 待删除清单 / 快照位置；零写入
    python scripts/backfill_skill_model.py --database-url sqlite:////data/flash_agent_console.db --dry-run

    # 2) 实跑：迁移新模型 + 立即删除 legacy kind='SKILL'（D3=立刻删除）
    python scripts/backfill_skill_model.py --database-url sqlite:////data/flash_agent_console.db

    # 3) 回退：依快照逐列还原 legacy 行并清理本次新建的 Skill/绑定
    python scripts/backfill_skill_model.py --database-url sqlite:////data/... --rollback

语义与约束见 ``console/services/skill_backfill_service.py`` 模块文档与
``docs/design/v1.1/02_skill_model.md`` §5.4 / §8。

退出码
------
0 成功（含「没有 legacy SKILL 行 → 无事可做」）
1 实跑存在失败 Profile（其余 Profile 已提交；详情见报告）
2 计划被拒绝执行（严格校验错误 / 快照不可读 / 参数非法）
3 ``--rollback`` 被拒绝：安全门禁（新建行已被后续数据 / 快照之外的绑定引用、
  新旧模型混合态）或回退在数据库层失败（``ROLLBACK_DB_ERROR``，事务整体回滚，
  库内无部分写入）

D1=A 说明：本工具对 SQLite 走 ``create_db_engine``（WAL/写闸基线），对非 SQLite
URL 走通用 ``create_engine``——PostgreSQL 分支在 W3 真实实例上实跑，二者共用同一套
ORM/事务语义，口径不再分叉。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# 直接执行时 sys.path[0] 是 <repo>/scripts（镜像内 /app/scripts），不含仓库根。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from console.db.base import create_db_engine, create_session_factory  # noqa: E402
from console.services import skill_backfill_service as service  # noqa: E402
from shared.protocols.urls import redact_url  # noqa: E402

DEFAULT_DATABASE_URL = "sqlite:///./var/flash_agent_console.db"


def build_runtime(database_url: str) -> tuple[Engine, sessionmaker[Session], bool]:
    """返回 ``(engine, session_factory, begin_write)``。

    ``begin_write`` 只在 SQLite 下为真（``BEGIN IMMEDIATE`` 取写锁，单写入者基线）；
    PG 的事务开始语义不同，走默认事务即可（W3 实跑）。
    """
    if database_url.startswith("sqlite:"):
        engine = create_db_engine(database_url)
        return engine, create_session_factory(engine), True
    engine = create_engine(database_url, future=True, pool_pre_ping=True)
    return engine, create_session_factory(engine), False


def database_identity(database_url: str) -> dict[str, Any]:
    """写进快照/报告的库标识（URL 脱敏后再落盘，禁止把口令写进证据）。"""
    dialect = "sqlite" if database_url.startswith("sqlite:") else database_url.split(":", 1)[0]
    identity: dict[str, Any] = {"dialect": dialect, "url": redact_url(database_url)}
    if dialect == "sqlite":
        try:
            identity["path"] = str(service.default_snapshot_dir(database_url).parent)
        except Exception:  # noqa: BLE001 - 仅用于人读的行标识
            pass
    return identity


def _resolve_snapshot_paths(args: argparse.Namespace, database_url: str, created_at: str) -> tuple[Path, Path]:
    snapshot_dir = (
        Path(args.snapshot_dir).expanduser()
        if args.snapshot_dir
        else service.default_snapshot_dir(database_url)
    )
    if args.snapshot:
        snapshot_path = Path(args.snapshot).expanduser()
    else:
        snapshot_path = snapshot_dir / f"{service.snapshot_file_stem(created_at)}.snapshot.json"
    if args.report:
        report_path = Path(args.report).expanduser()
    else:
        report_path = snapshot_path.with_name(
            snapshot_path.name.replace(".snapshot.json", ".report.json")
        )
    return snapshot_path, report_path


def _short_db_message(exc: SQLAlchemyError, *, limit: int = 400) -> str:
    """DB 异常的**单行**摘要（去 traceback 噪音；不回显绑定参数里的正文）。"""
    text = " ".join(str(getattr(exc, "orig", exc) or exc).split())
    return text[:limit]


def _emit(payload: dict[str, Any], *, as_json: bool, human_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for line in human_lines:
        print(line)


def _plan_human_lines(payload: dict[str, Any], *, mode: str) -> list[str]:
    stats = payload.get("stats") or {}
    lines = [
        f"[{mode}] 扫描 Profile {stats.get('profiles_scanned', 0)} 个，"
        f"含 legacy SKILL 的 Profile {stats.get('profiles_with_legacy_skills', 0)} 个，"
        f"legacy 行 {stats.get('legacy_skill_rows', 0)} 条",
        f"[{mode}] 技能：新建 {stats.get('skills_new', 0)} / 复用 {stats.get('skills_reused', 0)}；"
        f"版本新建 {stats.get('skill_versions_new', 0)}（草稿 {stats.get('skill_versions_draft', 0)}）；"
        f"文件新建 {stats.get('skill_files_new', 0)}；绑定新建 {stats.get('bindings_new', 0)}"
        f"（已存在跳过 {stats.get('bindings_existing_skipped', 0)}）",
        f"[{mode}] 同名异内容冲突 {stats.get('conflicts', 0)} 条；校验错误 {stats.get('errors', 0)} 条",
        f"[{mode}] 快照位置：{payload.get('snapshot_path')}",
    ]
    for conflict in payload.get("conflicts") or []:
        lines.append(
            f"[{mode}] 冲突：{conflict['profile_slug']}:{conflict['source_name']} → {conflict['mapped_name']}"
            "（待人工复核）"
        )
    for error in payload.get("errors") or []:
        lines.append(f"[{mode}] 错误：{error.get('code')} {error.get('message')}")
    for warning in (payload.get("warnings") or [])[:20]:
        lines.append(f"[{mode}] 警告：{warning}")
    return lines


def _run_migrate(
    args: argparse.Namespace,
    factory: sessionmaker[Session],
    begin_write: bool,
    database_url: str,
) -> int:
    with factory() as db:
        plan = service.build_plan(
            db,
            binding_policy=args.binding_policy,
            strict=not args.lenient,
        )

    if not plan.profiles:
        payload = {
            "mode": "dry-run" if args.dry_run else "apply",
            "status": "no-op",
            "message": "没有 legacy kind='SKILL' 记录，无需回填（幂等重跑）",
            "stats": dict(plan.stats),
        }
        _emit(payload, as_json=args.json, human_lines=[payload["message"]])
        return 0

    created_at = service.utc_now()
    snapshot_path, report_path = _resolve_snapshot_paths(args, database_url, created_at)

    if args.dry_run:
        payload = plan.to_dict(
            include_body=args.include_body, snapshot_path=str(snapshot_path)
        )
        payload["mode"] = "dry-run"
        payload["report_path"] = str(report_path)
        _emit(payload, as_json=args.json, human_lines=_plan_human_lines(payload, mode="dry-run"))
        return 2 if plan.blocking else 0

    if plan.blocking:
        payload = plan.to_dict(include_body=False, snapshot_path=str(snapshot_path))
        payload["mode"] = "refused"
        payload["status"] = "blocking"
        _emit(payload, as_json=args.json, human_lines=_plan_human_lines(payload, mode="refused"))
        return 2

    # 快照先落盘（含全部 legacy 原始行 + 本次将创建的行 ID），再做任何写入：
    # 即使进程在提交中途被杀，--rollback 也能按快照幂等还原。
    snapshot = plan.snapshot_payload(
        database=database_identity(database_url), created_at=created_at
    )
    service.write_snapshot(snapshot_path, snapshot)

    result = service.apply_plan(factory, plan, begin_write=begin_write)
    report = {
        "mode": "apply",
        "created_at": created_at,
        "snapshot_path": str(snapshot_path),
        "report_path": str(report_path),
        "conflicts": plan.conflicts,
        "warnings": plan.warnings,
        "errors": plan.errors,
        "plan": plan.to_dict(include_body=False),
        "result": result,
    }
    service.write_report(report_path, report)

    payload = {
        "mode": "apply",
        "status": result["status"],
        "snapshot_path": str(snapshot_path),
        "report_path": str(report_path),
        "stats": result["stats"],
        "result": result,
        "conflicts": plan.conflicts,
        "warnings": plan.warnings,
    }
    lines = _plan_human_lines(
        {**payload, "stats": result["stats"]}, mode=f"apply:{result['status']}"
    )
    for item in result["profiles"]:
        lines.append(
            f"[apply] {item['profile_slug']}: {item['status']} "
            f"技能 {item.get('skills_created', 0)} / 版本 {item.get('versions_created', 0)} / "
            f"文件 {item.get('files_created', 0)} / 绑定 {item.get('bindings_created', 0)} / "
            f"删除 legacy 行 {item.get('legacy_rows_deleted', 0)}"
            + (f" 错误：{item['error']['code']}" if item["status"] != "committed" else "")
        )
    lines.append(f"[apply] 报告：{report_path}")
    _emit(payload, as_json=args.json, human_lines=lines)
    return 0 if result["status"] == "committed" else 1


def _run_rollback(
    args: argparse.Namespace,
    factory: sessionmaker[Session],
    begin_write: bool,
    database_url: str,
) -> int:
    snapshot_path = Path(args.snapshot).expanduser() if args.snapshot else None
    if snapshot_path is None:
        directory = (
            Path(args.snapshot_dir).expanduser()
            if args.snapshot_dir
            else service.default_snapshot_dir(database_url)
        )
        snapshot_path = service.latest_snapshot(directory)
    snapshot = service.read_snapshot(snapshot_path)
    try:
        result = service.rollback(factory, snapshot, begin_write=begin_write)
    except SQLAlchemyError as exc:
        # MAJOR-1（W1-4 R1）：回退期间的 DB 级异常（IntegrityError / FK RESTRICT /
        # 触发器 CHECK / 连接错误）必须收敛成文档化退出码 3 + stdout JSON 错误码，
        # 而不是让 traceback 冒泡成 exit=1（runbook/自动化会误判为「部分 Profile 失败」）。
        raise service.BackfillError(
            "ROLLBACK_DB_ERROR",
            f"回退在数据库层失败（{type(exc).__name__}），事务已整体回滚，库内无部分写入",
            details={
                "exception": type(exc).__name__,
                "sqlstate": getattr(getattr(exc, "orig", None), "sqlstate", None),
                "message": _short_db_message(exc),
                "snapshot_path": str(snapshot_path),
            },
        ) from exc
    payload = {
        "mode": "rollback",
        "status": result["status"],
        "snapshot_path": str(snapshot_path),
        "snapshot_created_at": snapshot.get("created_at"),
        "result": result,
    }
    lines = [
        f"[rollback] 快照：{snapshot_path}（{snapshot.get('created_at')}）",
        f"[rollback] 还原 legacy 行 {result['legacy_rows_restored']} 条"
        f"（已存在跳过 {result['legacy_rows_already_present']} 条）",
        f"[rollback] 清理新建：技能 {result['skills_removed']} / 版本 {result['versions_removed']} / "
        f"文件 {result['files_removed']} / 绑定 {result['bindings_removed']}",
    ]
    _emit(payload, as_json=args.json, human_lines=lines)
    return 0


def _error_payload(mode: str, exc: service.BackfillError) -> dict[str, Any]:
    return {
        "mode": mode,
        "status": "refused" if mode == "rollback" else "error",
        "error": {"code": exc.code, "message": exc.message, "details": exc.details},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="legacy kind='SKILL' 回填（migrate + delete）/ 回退（v1.1 W1-2）"
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help=f"数据库 URL（默认取 FA_DATABASE_URL，否则 {DEFAULT_DATABASE_URL}）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只输出迁移计划，零写入")
    parser.add_argument("--rollback", action="store_true", help="按快照还原 legacy 行并清理新建行")
    parser.add_argument("--snapshot", default=None, help="快照文件路径（默认按时间戳生成）")
    parser.add_argument("--snapshot-dir", default=None, help="快照目录（默认库同级的 skill_backfill/）")
    parser.add_argument("--report", default=None, help="报告文件路径（默认与快照同名 .report.json）")
    parser.add_argument("--lenient", action="store_true", help="脏数据（缺 SKILL.md/非法路径）降级为警告")
    parser.add_argument(
        "--binding-policy",
        default="follow_published",
        choices=list(service.BINDING_POLICIES),
        help="回填绑定的版本策略（默认 follow_published，与 W1-2 卡一致）",
    )
    parser.add_argument("--include-body", action="store_true", help="计划输出包含文件正文（排障用）")
    parser.add_argument("--json", action="store_true", help="stdout 输出机器可读 JSON")
    args = parser.parse_args(argv)

    database_url = (
        args.database_url or os.environ.get("FA_DATABASE_URL") or DEFAULT_DATABASE_URL
    )
    if args.rollback and (args.dry_run or args.lenient or args.include_body):
        print(
            "--rollback 不接受 --dry-run/--lenient/--include-body（回退只按快照执行）",
            file=sys.stderr,
        )
        return 2

    engine: Engine | None = None
    try:
        engine, factory, begin_write = build_runtime(database_url)
        if args.rollback:
            return _run_rollback(args, factory, begin_write, database_url)
        return _run_migrate(args, factory, begin_write, database_url)
    except service.BackfillError as exc:
        payload = _error_payload("rollback" if args.rollback else "apply", exc)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"错误 {exc.code}: {exc.message}", file=sys.stderr)
        return 3 if args.rollback else 2
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
