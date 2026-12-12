"""MINOR-09 回归：通道上限 / bot_id 唯一性校验必须与插入在同一写事务内。

复审 R2 发现：``resource_service.create_channel`` 先 ``COUNT(*)`` / 查 bot_id 再插入，
两步不在同一个写事务内。把窗口人为放大后，12 线程并发创建把 15→16 的槽位写成了 **27 条**，
生效配置随之非法（原 MAJOR-03 的 409 故障模式可被并发重新触发）；``bot_id`` 也可能被
两台 Runtime 同时登记。

修复：``create_channel`` / ``update_channel`` 在**任何读之前**取 ``BEGIN IMMEDIATE``，
让「校验 + 插入」成为同一个写事务（跨进程也只有单写者）；已在写事务中时它是幂等的 no-op。

本用例用“在插入前人为 sleep 放大窗口”的方式模拟并发压力（复审用的同类手法）：
修复前会落库超过 ``MAX_CHANNELS`` / 出现重复 bot_id，修复后恰好只成功一个。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import func, select

from console.api.errors import ApiError
from console.db.models import Channel
from console.services import resource_service
from shared.protocols.config_schema import MAX_CHANNELS


def _create_via_service(factory, name: str, **kwargs) -> str:
    with factory() as db:
        try:
            resource_service.create_channel(
                db, name=name, channel_type=kwargs.pop("channel_type", "web"),
                settings=kwargs.pop("settings", None), secret_ref_id=None, **kwargs,
            )
            db.commit()
            return "created"
        except ApiError as exc:
            db.rollback()
            return exc.code
        except Exception as exc:  # noqa: BLE001 - 并发路径必须记录失败类型
            db.rollback()
            return f"{type(exc).__name__}: {exc}"


def test_concurrent_create_cannot_exceed_channel_limit(app, monkeypatch) -> None:
    factory = app.state.session_factory
    for index in range(MAX_CHANNELS - 1):
        assert _create_via_service(factory, f"seed-{index}") == "created"

    # 放大窗口：把「校验之后、插入之前」变成 150ms（复审用的是同类手法）
    original = resource_service._assert_bot_id_available

    def slow_assert(*args, **kwargs):
        time.sleep(0.15)
        return original(*args, **kwargs)

    monkeypatch.setattr(resource_service, "_assert_bot_id_available", slow_assert)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: _create_via_service(factory, f"race-{i}"), range(8)))

    assert results.count("created") == 1, results
    others = set(results) - {"created"}
    assert others == {"CHANNEL_LIMIT_EXCEEDED"}, results
    with factory() as db:
        total = db.scalar(select(func.count()).select_from(Channel))
    assert total == MAX_CHANNELS, f"并发越限：{total} 条（上限 {MAX_CHANNELS}）"


def test_concurrent_same_bot_id_registers_once(app, monkeypatch) -> None:
    factory = app.state.session_factory
    original = resource_service._assert_bot_id_available

    def slow_assert(*args, **kwargs):
        time.sleep(0.15)
        return original(*args, **kwargs)

    monkeypatch.setattr(resource_service, "_assert_bot_id_available", slow_assert)

    def worker(index: int) -> str:
        return _create_via_service(
            factory, f"wecom-dup-{index}", channel_type="wecom", settings={"bot_id": "bot-shared"},
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))

    assert results.count("created") == 1, results
    assert set(results) - {"created"} == {"CHANNEL_BOT_CONFLICT"}, results
    with factory() as db:
        rows = db.scalars(select(Channel).where(Channel.channel_type == "wecom")).all()
    assert len(rows) == 1, [row.name for row in rows]
