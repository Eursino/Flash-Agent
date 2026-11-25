"""DEF-017 B-1 回归：新库首访 ``config:effective`` / ``config:diff`` 并发懒初始化。

缺陷（前端真实浏览器旅程，审查方受控复现）：全新数据库里第一次打开 Runtime「配置」
tab 时，前端 ``onTabChange`` 并发发出 ``config:diff`` 与 ``config:effective``；
两条 GET 都经 ``runtime_layers(..., ensure_defaults=True)`` 懒创建公司默认模板
（模板 + 版本 + 校验 + 发布 + assignment）。旧实现「先查后插」没有临界区：

    A: SELECT 无 global 模板 → B: SELECT 无 global 模板 → A: INSERT 成功 →
    B: INSERT 撞 uq_fa_config_templates_name_scope → IntegrityError → 500「数据库错误」

本文件锁住三条契约：

1. 并发首访（服务层多线程 / 真实 HTTP 多请求）全部成功，且**只有一份**公司默认配置；
2. 首访响应本身就带回三级继承层（不允许「200 但空 layers」——那是把 500 换成另一种不可用）；
3. 懒初始化不再落在 GET 自己的会话里（只读请求写库的 C-02 护栏必须保持干净），
   同时写请求（已持写闸）路径仍然就地创建、不因新加的锁死锁。
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone

import pytest

# v1.1 W3-7：``WRITE_SEEN_KEY``/``holds_write_gate``/``session_scope`` 走 SQLite 方言模块。
from console.db.dialect import sqlite as db_base
from console.services import config_service
from shared.protocols.config_schema import default_runtime_config


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_runtime(app, name: str = "rt-first-hit") -> str:
    from console.db.models import Runtime

    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id,
                node_id=None,
                name=name,
                status="online",
                runtime_version="0.1.0",
                protocol_version="1.0",
                capabilities_json="[]",
                created_at=now(),
                updated_at=now(),
            )
        )
        db.commit()
    return runtime_id


def reset_to_first_visit(app) -> None:
    """把配置链打回「从未懒初始化」状态（等价于全新库首访）。"""
    from sqlalchemy import text

    with app.state.session_factory() as db:
        db.execute(text("DELETE FROM fa_canary_releases"))
        db.execute(
            text(
                "UPDATE fa_runtimes SET desired_version_id = NULL, applied_version_id = NULL, "
                "last_good_version_id = NULL, applied_config_json = NULL"
            )
        )
        db.execute(text("DELETE FROM fa_config_assignments"))
        db.execute(text("DELETE FROM fa_config_versions"))
        db.execute(text("DELETE FROM fa_config_templates"))
        db.commit()


def count_company_default(app) -> tuple[int, int]:
    from sqlalchemy import func, select

    from console.db.models import ConfigTemplate, ConfigVersion

    with app.state.session_factory() as db:
        templates = db.scalar(
            select(func.count())
            .select_from(ConfigTemplate)
            .where(ConfigTemplate.scope_type == "global")
        )
        versions = db.scalar(select(func.count()).select_from(ConfigVersion))
    return int(templates or 0), int(versions or 0)


def test_concurrent_first_hit_service_level_is_idempotent(app) -> None:
    """8 个并发首访者（各自一个会话，与线程池里的请求同形）全部成功且只建一份。"""
    runtime_id = make_runtime(app)
    workers = 8
    barrier = threading.Barrier(workers)
    results: list[dict] = [{} for _ in range(workers)]
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            with app.state.session_factory() as db:
                barrier.wait(timeout=15)
                detail = config_service.effective_config_detail(db, runtime_id)
                # 与 ``get_db`` 的请求收尾一致：成功才提交
                db.commit()
                results[index] = {"layer_count": len(detail["layers"]), "body": detail["body"]}
        except BaseException as exc:  # noqa: BLE001 - 并发用例要看到**哪一个**线程炸
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not errors, f"并发首访出现异常（应为 0）：{errors!r}"
    for result in results:
        assert result, "有线程没有返回结果（疑似挂死）"
        # 首访响应必须**自带**公司默认层，不能是「200 但空」
        assert result["layer_count"] == 1, result
        assert result["body"]["schema_version"], result

    templates, versions = count_company_default(app)
    assert (templates, versions) == (1, 1), "并发首访必须幂等：只允许一份公司默认模板/版本"


def test_concurrent_first_hit_http_mixed_effective_and_diff(client) -> None:
    """真实 HTTP 并发首访（模拟前端 onTabChange 的 diff + effective 同时发）。"""
    from tests.conftest import ORIGIN

    app = client.app
    runtime_id = make_runtime(app)
    per_request = 30
    effective_path = f"/api/v1/runtimes/{runtime_id}/config:effective"
    diff_path = f"/api/v1/runtimes/{runtime_id}/config:diff"
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "AdminPassw0rd!2026"},
        headers={"Origin": ORIGIN},
    )
    assert login.status_code == 200, login.text

    for round_index in range(per_request):
        if round_index > 0:
            reset_to_first_visit(app)
        paths = [diff_path, effective_path, effective_path, diff_path]
        barrier = threading.Barrier(len(paths))
        responses: list = [None] * len(paths)

        def worker(index: int, path: str) -> None:
            barrier.wait(timeout=15)
            responses[index] = client.get(path)

        threads = [
            threading.Thread(target=worker, args=(index, path))
            for index, path in enumerate(paths)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        statuses = [response.status_code for response in responses if response is not None]
        assert len(statuses) == len(paths), f"第 {round_index + 1} 轮有请求未返回"
        assert statuses == [200] * len(paths), (
            f"第 {round_index + 1} 轮并发首访出现非 200："
            f"{[(r.status_code, r.text[:200]) for r in responses]}"
        )

        effective = responses[1].json()["data"]
        assert len(effective["layers"]) == 1, effective
        assert effective["layers"][0]["scope_type"] == "global"
        # diff 也必须能算出内容（applied 为空 → desired 的每一项都是 added）
        diff = responses[0].json()["data"]
        assert diff["changes"], diff

    templates, versions = count_company_default(app)
    assert (templates, versions) == (1, 1)


def test_effective_first_hit_is_idempotent_on_second_call(app) -> None:
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        first = config_service.effective_config_detail(db, runtime_id)
        db.commit()
    with app.state.session_factory() as db:
        second = config_service.effective_config_detail(db, runtime_id)
        db.commit()
    assert first["sha256"] == second["sha256"]
    assert len(first["layers"]) == len(second["layers"]) == 1
    assert count_company_default(app) == (1, 1)


def test_lazy_init_does_not_write_in_the_read_session(app) -> None:
    """C-02 护栏：懒初始化走独立短写事务，GET 自己的会话保持只读。"""
    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        config_service.effective_config_detail(db, runtime_id)
        assert not db.info.get(db_base.WRITE_SEEN_KEY), (
            "懒初始化仍在只读会话里写库（中途升级 DEFERRED 快照的写锁）"
        )
        assert not db_base.holds_write_gate(db)
        db.commit()


@pytest.mark.sqlite_only  # 断言的是 SQLite 进程内写闸（holds_write_gate）语义；
# PG 侧「已持事务就地创建、不再开第二个写连接」由 console.db.dialect.postgres
# .can_write_in_place + test_console_api/test_control_protocol 的 enroll/HELLO 覆盖。
def test_lazy_init_inside_a_write_request_still_works(app) -> None:
    """写请求（已持写闸）路径：就地创建，不得因为新加的短写事务死锁。"""
    runtime_id = make_runtime(app)
    with db_base.session_scope(app.state.session_factory, write=True) as db:
        assert db_base.holds_write_gate(db)
        layers = config_service.runtime_layers(db, runtime_id)
        assert len(layers) == 1
    assert count_company_default(app) == (1, 1)


def test_company_default_body_matches_default_runtime_config(app) -> None:
    """懒初始化写出的 body 仍是默认表达式（回归：修复不得改变内容）。"""
    import json

    from sqlalchemy import select

    from console.db.models import ConfigVersion

    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        config_service.effective_config_detail(db, runtime_id)
        db.commit()
    with app.state.session_factory() as db:
        version = db.scalar(select(ConfigVersion))
        body = json.loads(version.body_json)
    assert body["schema_version"] == default_runtime_config()["schema_version"]
    assert version.status == "published"
