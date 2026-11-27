"""v1.1.1 D1b 证伪用例：``GET /runtimes`` 默认排除已注销（软删除终态）。

人类反馈 D1「新注册 Runtime 无法删除、状态恒显示已注销」，裁决后方向修正为：
``DELETE /runtimes/{id}`` 的**软注销**（``status='revoked'`` + 撤销凭证/注册令牌）保留，
但**列表默认不应继续展示已注销 Runtime** —— 核心修复是列表过滤，不是物理删除。

基线（分支 ``v1.1.1/fix-be`` @ ce42a1b）：
    列表对 ``revoked`` 与 ``pending/online/offline`` 一视同仁，软注销的行继续出现在
    首页与 ``total`` 里（关键词搜得到、分页数也对得上），客户端因此只能看到一堆
    「已注销」的死机器。本文件里 ``test_list_excludes_revoked_by_default`` 与
    ``test_revoked_rows_not_counted_in_total`` 在基线上是红的（见证据目录
    ``docs/evidence/v111_fix_be_d1b/baseline_*.log``）。

修复（本卡）：
    - 默认 ``Runtime.status != 'revoked'``（在 SQL 层过滤，``total``/分页同口径）；
    - ``include_revoked=true`` 供管理审计把 revoked 与其它状态一起看；
    - 显式 ``?status=revoked`` 仍可查（筛选即查看意图，既有审计用法不被破坏）；
    - ``DELETE`` 的软注销语义不变（行保留、凭证撤销），``:purge`` 才是物理删除。
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from console.db.base import begin_immediate
from console.db.models import Runtime
from tests.conftest import ADMIN_PASSWORD, ORIGIN

API = "/api/v1"


@pytest.fixture()
def settings(migrated_db: str, storage_dirs: dict):
    """模块级覆盖：关闭控制面。

    控制面 tick 会把「没有控制连接」的 Runtime 一律置 ``offline``（生产正确行为）。
    TestClient 里没有真实控制连接，于是本文件里「online/degraded/offline/pending 都照常
    展示」的断言会被异步改写 —— 全量矩阵里实测到 ``online`` 被翻成 ``offline``
    （证据 ``docs/evidence/v111_fix_be_d1b/pg_matrix_first_run.log``）。本文件不测控制面，
    关掉它让状态分布确定。
    """
    from console.config import Settings

    return Settings(
        env="test",
        database_url=migrated_db,
        backup_dir=str(storage_dirs["backups"]),
        session_secret="test-secret-key-with-at-least-32-chars",
        session_ttl_seconds=3600,
        cookie_secure=False,
        allowed_origins=ORIGIN,
        login_rate_limit_window=60,
        login_rate_limit_max=20,
        bootstrap_admin_username="admin",
        bootstrap_admin_password=ADMIN_PASSWORD,
        db_fs_guard_enabled=False,
        control_enabled=False,
    )


# ---------------------------------------------------------------------------
# 造数
# ---------------------------------------------------------------------------
def _create_runtime(client: TestClient, headers: dict[str, str], *, name: str | None = None) -> dict:
    name = name or f"d1b-rt-{uuid.uuid4().hex[:10]}"
    response = client.post(f"{API}/runtimes", json={"name": name, "node_id": None}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _revoke(client: TestClient, headers: dict[str, str], runtime_id: str) -> dict:
    response = client.delete(f"{API}/runtimes/{runtime_id}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "revoked", response.text
    return response.json()["data"]


def _set_status(app, runtime_id: str, status: str) -> None:
    with app.state.session_factory() as db:
        begin_immediate(db)
        runtime = db.get(Runtime, runtime_id)
        runtime.status = status
        db.commit()


def _list(client: TestClient, headers: dict[str, str], **params) -> dict:
    response = client.get(f"{API}/runtimes", params={"page_size": 100, **params}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _ids(payload: dict) -> list[str]:
    return [item["id"] for item in payload["items"]]


# ---------------------------------------------------------------------------
# 核心证伪：默认列表不含 revoked
# ---------------------------------------------------------------------------
def test_list_excludes_revoked_by_default(client: TestClient, admin_headers, app) -> None:
    """软注销的机器默认不出现在列表里（含关键词检索与 total）。"""
    keep = _create_runtime(client, admin_headers)
    gone = _create_runtime(client, admin_headers)

    _revoke(client, admin_headers, gone["id"])

    payload = _list(client, admin_headers)
    ids = _ids(payload)
    assert gone["id"] not in ids, f"软注销的 Runtime 仍出现在默认列表：{ids}"
    assert keep["id"] in ids, f"正常 Runtime 不应被过滤掉：{ids}"
    # 行没被物理删除：审计/详情仍可达
    with app.state.session_factory() as db:
        assert db.get(Runtime, gone["id"]) is not None
    detail = client.get(f"{API}/runtimes/{gone['id']}", headers=admin_headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["status"] == "revoked"

    # 关键词精确搜已注销机器的 id：默认口径搜不到
    searched = _list(client, admin_headers, keyword=gone["id"])
    assert searched["total"] == 0, searched
    assert searched["items"] == []


def test_include_revoked_true_returns_revoked_alongside_others(client: TestClient, admin_headers) -> None:
    """``include_revoked=true`` 是管理审计口子：revoked 与正常机器一起返回。"""
    keep = _create_runtime(client, admin_headers)
    gone = _create_runtime(client, admin_headers)
    _revoke(client, admin_headers, gone["id"])

    payload = _list(client, admin_headers, include_revoked="true")
    rows = {item["id"]: item for item in payload["items"]}
    assert set(rows) == {keep["id"], gone["id"]}, rows.keys()
    assert rows[gone["id"]]["status"] == "revoked"
    assert payload["total"] == 2

    # 非法布尔值被参数校验挡住（项目统一把校验失败映射成 400 VALIDATION_ERROR），
    # 不会静默当成 true
    bad = client.get(f"{API}/runtimes", params={"include_revoked": "yes-please"}, headers=admin_headers)
    assert bad.status_code == 400, bad.text
    error = bad.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert [field["loc"] for field in error["details"]["fields"]] == [["query", "include_revoked"]]


def test_revoked_rows_not_counted_in_total(client: TestClient, admin_headers) -> None:
    """``total``/分页与列表同口径：默认不含 revoked，翻页末页不会多出死行。"""
    alive = [_create_runtime(client, admin_headers)["id"] for _ in range(3)]
    revoked = _create_runtime(client, admin_headers)["id"]
    _revoke(client, admin_headers, revoked)

    default = _list(client, admin_headers)
    assert default["total"] == 3, default
    assert set(_ids(default)) == set(alive)
    assert revoked not in _ids(default)

    # 逐页枚举（page_size=2）拼起来的集合必须等于 total 口径
    seen: list[str] = []
    for page_no in (1, 2):
        page_payload = client.get(
            f"{API}/runtimes", params={"page_size": 2, "page": page_no}, headers=admin_headers
        ).json()
        assert page_payload["total"] == 3
        seen.extend(_ids(page_payload))
    assert set(seen) == set(alive), seen

    with_audit = _list(client, admin_headers, include_revoked="true")
    assert with_audit["total"] == 4, with_audit
    assert revoked in _ids(with_audit)


def test_explicit_status_filter_revoked_still_works(client: TestClient, admin_headers) -> None:
    """显式 ``?status=revoked`` = 查看意图，管理审计入口不被过滤规则吃掉。"""
    alive = _create_runtime(client, admin_headers)["id"]
    revoked = _create_runtime(client, admin_headers)["id"]
    _revoke(client, admin_headers, revoked)

    payload = _list(client, admin_headers, status="revoked")
    assert payload["total"] == 1, payload
    assert _ids(payload) == [revoked]

    # 多值筛选里带 revoked 时同样可见（OR 语义）
    mixed = _list(client, admin_headers, status="revoked,online")
    assert set(_ids(mixed)) == {revoked}, mixed
    assert mixed["total"] == 1

    # 只筛正常状态：revoked 不会因为「没写 include_revoked」而漏掉正常行
    pending_only = _list(client, admin_headers, status="pending")
    assert _ids(pending_only) == [alive]
    assert pending_only["total"] == 1


def test_non_revoked_statuses_all_still_listed(client: TestClient, admin_headers, app) -> None:
    """过滤只针对 revoked：pending/online/degraded/offline 照常展示。"""
    statuses = ("pending", "online", "degraded", "offline")
    expected = {}
    for status in statuses:
        runtime = _create_runtime(client, admin_headers)
        if status != "pending":
            _set_status(app, runtime["id"], status)
        expected[runtime["id"]] = status

    payload = _list(client, admin_headers)
    rows = {item["id"]: item["status"] for item in payload["items"]}
    assert rows == expected, rows
    assert payload["total"] == len(statuses)


def test_purged_runtime_stays_absent_with_include_revoked(client: TestClient, admin_headers, app) -> None:
    """``include_revoked=true`` 不会把物理删除（:purge）的行「复活」进列表。"""
    runtime = _create_runtime(client, admin_headers)
    rid = runtime["id"]
    purged = client.post(f"{API}/runtimes/{rid}:purge", headers=admin_headers)
    assert purged.status_code == 200, purged.text

    payload = _list(client, admin_headers, include_revoked="true")
    assert rid not in _ids(payload)
    assert payload["total"] == 0
    with app.state.session_factory() as db:
        assert db.get(Runtime, rid) is None
