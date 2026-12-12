"""CM-003 / CM-006 效果级回归：Runtime 列表服务端筛选/排序/检索 + 标签 CRUD。

审计 E12（G-06）的证伪方式是「造 50 条 Runtime，12 组筛选参数全部被忽略；第 1 页搜
第 3 页的机器查不到」。本文件把修复固化成**效果断言**：

- 真造 50 条 Runtime（走真实 ``POST /runtimes``，不是直接插库蒙混）；
- 每个维度（status/group/node/model/version/keyword/tag/组合）断言命中集合**精确相等**，
  而不是「接口 200 / 参数被回显」；
- 断言 ``total`` 是筛选后的总数、跨页关键词在第 1 页就能命中；
- 断言排序是全表排序（不是当前页排序）、分页拼接无漏条/重复；
- 标签 CRUD 走 HTTP，断言读回效果、幂等、校验错误与审计记录；
- 量 50 台时的检索延迟（P95），并断言一个宽松上界（同机 CI 抖动不影响结论）。

用后清理：删除造数 Runtime，断言总数回到基线且标签级联清空。
"""

from __future__ import annotations

import json
import math
import time
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from console.db.base import begin_immediate
from console.db.models import Runtime, RuntimeTag
from shared.protocols.config_schema import default_runtime_config
from tests.conftest import ADMIN_PASSWORD, ORIGIN

N = 50
PREFIX = "qa-cm003-"
STATUSES = ("pending", "online", "degraded", "offline", "revoked")
MODELS = ("mock-small", "mock-large", "qwen-7b")
#: 这两台不写 applied 配置，只用 desired 版本 body 携带模型（验证「期望版本」兜底口径）。
DESIRED_ONLY_INDEXES = (10, 11)
DESIRED_ONLY_MODEL = "desired-only-model"


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@pytest.fixture()
def settings(migrated_db: str, storage_dirs: dict):
    """模块级覆盖：关闭控制面。

    控制面 tick 会把「没有控制连接」的 Runtime 一律置 ``offline``（生产正确行为），
    在 TestClient 里没有真实连接，会让 dataset 精心构造的 status 分布被异步改写。
    本模块要断言 status 筛选，因此显式关掉控制面（其余参数与 conftest 一致）。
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


def body_with_model(model: str) -> str:
    body = default_runtime_config()
    body["provider"]["model"] = model
    return json.dumps(body, ensure_ascii=False)


def get(client: TestClient, path: str, headers: dict[str, str]) -> dict:
    response = client.get(path, headers=headers)
    assert response.status_code == 200, f"{path} -> {response.status_code} {response.text[:400]}"
    return response.json()


def get_including_revoked(client: TestClient, path: str, headers: dict[str, str]) -> dict:
    """同上，但显式 ``include_revoked=true``。

    v1.1.1 D1b 起 ``GET /runtimes`` 默认不展示已注销（软删除终态）的 Runtime。本文件
    的 50 台数据集有意造了 10 台 ``status=revoked``（用于验证 status 筛选维度），所以
    「全量 50 台」这类效果断言必须显式要回 revoked，否则测的前提就变了。
    默认口径由 ``tests/test_v111_d1b_list_excludes_revoked.py`` 单独覆盖。
    """
    separator = "&" if "?" in path else "?"
    return get(client, f"{path}{separator}include_revoked=true", headers)


def create_node(client: TestClient, headers: dict[str, str], name: str) -> str:
    response = client.post("/api/v1/nodes", json={"name": name, "host_label": name}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def create_group(client: TestClient, headers: dict[str, str], name: str, runtime_ids: list[str]) -> str:
    response = client.post(
        "/api/v1/runtime-groups", json={"name": name, "description": name}, headers=headers
    )
    assert response.status_code == 201, response.text
    group_id = response.json()["data"]["id"]
    if runtime_ids:
        added = client.post(
            f"/api/v1/runtime-groups/{group_id}/members",
            json={"runtime_ids": runtime_ids},
            headers=headers,
        )
        assert added.status_code == 200, added.text
    return group_id


def publish_model_version(app, name: str, model: str) -> str:
    """建一个已发布的配置版本，body.provider.model = ``model``（供 desired 口径兜底）。"""
    from console.services import config_service

    body = default_runtime_config()
    body["provider"]["model"] = model
    with app.state.session_factory() as db:
        begin_immediate(db)
        template = config_service.create_template(
            db, name=name, scope_type="global", scope_id="", body=body, created_by=None
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="cm003 dataset", created_by=None
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="system")
        db.commit()
        return version.id


def apply_agent_state(app, *, desired_version_id: str, runtimes: list[dict]) -> None:
    """模拟 Runtime 上报后的状态（status/版本/已应用配置），走真实写路径。"""
    with app.state.session_factory() as db:
        begin_immediate(db)
        for item in runtimes:
            runtime = db.get(Runtime, item["id"])
            assert runtime is not None
            runtime.status = item["status"]
            runtime.runtime_version = item["runtime_version"]
            runtime.last_seen_at = item.get("last_seen_at")
            runtime.updated_at = now()
            if item.get("applied_model"):
                runtime.applied_config_json = body_with_model(item["applied_model"])
            if item["index"] in DESIRED_ONLY_INDEXES:
                runtime.desired_version_id = desired_version_id
            db.add(runtime)
        db.commit()


@pytest.fixture()
def dataset(client: TestClient, app, admin_headers: dict[str, str]) -> dict:
    baseline_total = get(client, "/api/v1/runtimes?page_size=100", admin_headers)["total"]
    node_a = create_node(client, admin_headers, "qa-cm003-node-a")
    node_b = create_node(client, admin_headers, "qa-cm003-node-b")
    desired_version_id = publish_model_version(app, "qa-cm003-desired-only", DESIRED_ONLY_MODEL)

    created: list[dict] = []
    for index in range(N):
        response = client.post(
            "/api/v1/runtimes",
            json={"name": f"{PREFIX}{index:02d}", "node_id": node_a if index % 2 == 0 else node_b},
            headers=admin_headers,
        )
        assert response.status_code == 201, response.text
        created.append({"index": index, "id": response.json()["data"]["id"]})

    apply_agent_state(
        app,
        desired_version_id=desired_version_id,
        runtimes=[
            {
                **item,
                "status": STATUSES[item["index"] % len(STATUSES)],
                "runtime_version": ("0.1.0", "0.2.0", "0.3.0")[item["index"] % 3],
                "applied_model": None
                if item["index"] in DESIRED_ONLY_INDEXES
                else MODELS[item["index"] % len(MODELS)],
                "last_seen_at": now() if STATUSES[item["index"] % len(STATUSES)] == "online" else None,
            }
            for item in created
        ],
    )

    group_a = create_group(
        client, admin_headers, "qa-cm003-group-a",
        [item["id"] for item in created if item["index"] % 3 == 0],
    )
    group_b = create_group(
        client, admin_headers, "qa-cm003-group-b",
        [item["id"] for item in created if item["index"] % 3 == 1],
    )

    # 标签：prod=偶数、canary=10 的倍数、qa=前 10 台（走真实 PUT 接口）
    for item in created:
        tags: list[str] = []
        if item["index"] % 2 == 0:
            tags.append("prod")
        if item["index"] % 10 == 0:
            tags.append("canary")
        if item["index"] < 10:
            tags.append("qa")
        if tags:
            response = client.put(
                f"/api/v1/runtimes/{item['id']}/tags",
                json={"tags": tags},
                headers=admin_headers,
            )
            assert response.status_code == 200, response.text

    yield {
        "created": created,
        "ids": [item["id"] for item in created],
        "by_index": {item["index"]: item["id"] for item in created},
        "node_a": node_a,
        "node_b": node_b,
        "group_a": group_a,
        "group_b": group_b,
        "desired_version_id": desired_version_id,
        "baseline_total": baseline_total,
    }

    # 用后清理：DELETE 是「注销」（软状态，revoked 保留可审计），随后把造数行真正
    # 清出测试库，断言总数回到基线、标签被级联清空。
    for runtime_id in [item["id"] for item in created]:
        deleted = client.delete(f"/api/v1/runtimes/{runtime_id}", headers=admin_headers)
        assert deleted.status_code in (200, 204), deleted.text
    revoked = get(client, f"/api/v1/runtimes?status=revoked&page_size=100", admin_headers)
    assert revoked["total"] == N
    with app.state.session_factory() as db:
        begin_immediate(db)
        db.query(Runtime).filter(Runtime.id.in_([item["id"] for item in created])).delete(
            synchronize_session=False
        )
        db.commit()
    for group_id in (group_a, group_b):
        assert client.delete(
            f"/api/v1/runtime-groups/{group_id}", headers=admin_headers
        ).status_code in (200, 204)
    after = get(client, "/api/v1/runtimes?page_size=100", admin_headers)
    assert after["total"] == baseline_total
    with app.state.session_factory() as db:
        leftover = db.query(RuntimeTag).filter(RuntimeTag.runtime_id.in_([i["id"] for i in created])).count()
        assert leftover == 0, "Runtime 注销后标签应被级联清理"


def names(page: dict) -> set[str]:
    return {item["name"] for item in page["items"]}


def test_cm003_list_filters_50_runtimes(client, admin_headers, dataset) -> None:
    by_index = dataset["by_index"]
    base = "/api/v1/runtimes"

    # 0) 全量：50 台都在，total 是筛选基数（显式要回数据集里的 10 台 revoked，见 helper 说明）。
    all_rows = get_including_revoked(client, f"{base}?page_size=100", admin_headers)
    assert all_rows["total"] == dataset["baseline_total"] + N
    assert len(all_rows["items"]) == N

    def expect_total(query: str, expected: int) -> dict:
        payload = get_including_revoked(client, f"{base}?{query}&page_size=100", admin_headers)
        assert payload["total"] == expected, f"{query} total={payload['total']} != {expected}"
        assert len(payload["items"]) == expected
        return payload

    # 1) status：每个状态 10 台
    for status in STATUSES:
        payload = expect_total(f"status={status}", 10)
        assert {row["status"] for row in payload["items"]} == {status}
    # 大小写不敏感 + 多值 OR
    expect_total("status=ONLINE", 10)
    expect_total("status=pending,offline", 20)
    expect_total("status=pending&status=degraded", 20)

    # 2) node：奇偶各 25
    expect_total(f"node_id={dataset['node_b']}", 25)
    expect_total(f"node_id={dataset['node_a']},{dataset['node_b']}", 50)

    # 3) group：groupA=i%3==0(17)，groupB=i%3==1(17)，两组合并 34
    group_a_page = expect_total(f"group_id={dataset['group_a']}", 17)
    assert {row["name"] for row in group_a_page["items"]} == {
        f"{PREFIX}{i:02d}" for i in range(N) if i % 3 == 0
    }
    expect_total(f"group_id={dataset['group_b']}", 17)
    expect_total(f"group_id={dataset['group_a']}&group_id={dataset['group_b']}", 34)
    expect_total(f"group_id={dataset['group_a']},{dataset['group_b']}", 34)
    expect_total("group_id=does-not-exist", 0)

    # 4) model：applied 口径 + desired 版本 body 兜底
    expect_total("model=mock-small", 17)      # i%3==0
    expect_total("model=mock-large", 16)      # i%3==1，去掉 10（desired-only）
    expect_total("model=qwen-7b", 15)         # i%3==2，去掉 11
    expect_total(f"model={DESIRED_ONLY_MODEL}", 2)
    expect_total("model=MOCK-SMALL", 17)      # 大小写不敏感
    desired_page = expect_total(f"model={DESIRED_ONLY_MODEL}", 2)
    assert {row["name"] for row in desired_page["items"]} == {f"{PREFIX}10", f"{PREFIX}11"}
    assert {row["model"] for row in desired_page["items"]} == {DESIRED_ONLY_MODEL}
    expect_total("model=no-such-model", 0)

    # 5) version：runtime_version 子串（i%3==1 ⇒ 0.2.0，共 17 台）
    version_page = expect_total("version=0.2.0", 17)
    assert {row["runtime_version"] for row in version_page["items"]} == {"0.2.0"}
    # 版本 ID 前缀（UI 展示短码）也能定位 desired-only 的两台
    short = dataset["desired_version_id"][:8]
    expect_total(f"version={short}", 2)

    # 6) 关键词/名称：跨页检索（审计的原始失败场景：第 1 页搜第 3 页的机器）
    keyword_page = get_including_revoked(client, f"{base}?keyword={PREFIX}45", admin_headers)
    assert keyword_page["total"] == 1
    assert keyword_page["page"] == 1
    assert [row["name"] for row in keyword_page["items"]] == [f"{PREFIX}45"]
    # 第 45 台按 20/页本该在第 3 页，关键词检索在第 1 页即可命中
    assert get_including_revoked(
        client, f"{base}?page=3&page_size=20&keyword=qa-cm003", admin_headers
    )["total"] == N
    # 别名 q / name 与服务端大小写不敏感
    assert get_including_revoked(client, f"{base}?q={PREFIX}07", admin_headers)["total"] == 1
    assert get_including_revoked(client, f"{base}?name=QA-CM003-07", admin_headers)["total"] == 1
    # 按 ID 也能搜（第 9 台在数据集里是 revoked，故同样显式 include_revoked）
    assert get_including_revoked(client, f"{base}?keyword={by_index[9]}", admin_headers)["total"] == 1
    # LIKE 通配符必须被转义：否则 '%' 会命中全表（SQL 注入式筛选绕过）
    assert get(client, f"{base}?keyword=%25", admin_headers)["total"] == 0
    assert get(client, f"{base}?keyword=_", admin_headers)["total"] == 0

    # 7) 标签：prod=25、canary=5、qa=10；多标签 AND
    expect_total("tag=prod", 25)
    expect_total("tag=PROD", 25)
    expect_total("tag=canary", 5)
    expect_total("tag=qa", 10)
    expect_total("tag=prod&tag=canary", 5)
    expect_total("tag=prod,canary", 5)
    expect_total("tag=prod&tag=qa", 5)

    # 8) 维度组合 AND：online 且 prod ⇒ i%5==1 且偶数 ⇒ {6,16,26,36,46}
    combined = expect_total("status=online&tag=prod", 5)
    assert {row["name"] for row in combined["items"]} == {
        f"{PREFIX}{i:02d}" for i in (6, 16, 26, 36, 46)
    }

    # 9) 响应契约：列表项带 tags/model（前端要展示/二次筛选）
    row = all_rows["items"][0]
    assert "tags" in row and "model" in row
    tagged = next(item for item in all_rows["items"] if item["name"] == f"{PREFIX}00")
    assert tagged["tags"] == ["canary", "prod", "qa"]
    assert tagged["model"] == "mock-small"

    # 10) 非法参数必须显式 400（而不是静默忽略）
    assert client.get(f"{base}?status=bogus", headers=admin_headers).status_code == 400
    assert client.get(f"{base}?sort_by=password", headers=admin_headers).status_code == 400
    assert client.get(f"{base}?sort_order=sideways", headers=admin_headers).status_code == 400
    overlong = client.get(f"{base}?tag={'x' * 33}", headers=admin_headers)
    assert overlong.status_code == 400


def test_cm003_sort_is_global_and_pagination_is_stable(client, admin_headers, dataset) -> None:
    base = "/api/v1/runtimes"

    # 数据集含 10 台 revoked（软删除终态）：本用例验证排序/分页的全表效果，
    # 故显式 include_revoked=true 恢复「50 台」前提（默认口径见 test_v111_d1b_*）。
    asc = get_including_revoked(client, f"{base}?sort_by=name&sort_order=asc&page_size=100", admin_headers)
    asc_names = [row["name"] for row in asc["items"]]
    assert asc_names == sorted(asc_names)
    assert asc_names[0] == f"{PREFIX}00" and asc_names[-1] == f"{PREFIX}49"

    desc = get_including_revoked(
        client, f"{base}?sort_by=name&sort_order=desc&page_size=100", admin_headers
    )
    assert [row["name"] for row in desc["items"]] == list(reversed(asc_names))
    # sort=-field 简写等价
    dashed = get_including_revoked(client, f"{base}?sort=-name&page_size=100", admin_headers)
    assert [row["name"] for row in dashed["items"]] == list(reversed(asc_names))

    # 分页拼接：7/页翻 8 页，恰好 50 条且无重复
    seen: list[str] = []
    for page in range(1, 9):
        payload = get_including_revoked(
            client, f"{base}?sort_by=name&page={page}&page_size=7", admin_headers
        )
        assert payload["total"] == N
        seen.extend(row["name"] for row in payload["items"])
    assert len(seen) == N and len(set(seen)) == N
    assert seen == sorted(seen)


def test_cm006_tags_crud_effect(client, admin_headers, app) -> None:
    created = client.post(
        "/api/v1/runtimes", json={"name": "qa-cm006-tag-target"}, headers=admin_headers
    )
    assert created.status_code == 201, created.text
    runtime_id = created.json()["data"]["id"]
    tags_url = f"/api/v1/runtimes/{runtime_id}/tags"

    # 初始为空
    assert get(client, tags_url, admin_headers)["data"]["tags"] == []

    # 覆盖写：去空白、大小写不敏感去重、保留首个写法
    put = client.put(tags_url, json={"tags": ["  Blue ", "blue", "prod"]}, headers=admin_headers)
    assert put.status_code == 200, put.text
    assert put.json()["data"]["tags"] == ["Blue", "prod"]
    assert get(client, tags_url, admin_headers)["data"]["tags"] == ["Blue", "prod"]

    # 详情/列表同样回读标签（不是只有 tags 子资源能看到）
    detail = get(client, f"/api/v1/runtimes/{runtime_id}", admin_headers)
    assert detail["data"]["tags"] == ["Blue", "prod"]
    listed = get(client, "/api/v1/runtimes?keyword=qa-cm006-tag-target", admin_headers)
    assert listed["items"][0]["tags"] == ["Blue", "prod"]

    # 幂等重放：同请求再打一次，结果不变、不产生重复行
    again = client.put(tags_url, json={"tags": ["Blue", "prod"]}, headers=admin_headers)
    assert again.json()["data"]["tags"] == ["Blue", "prod"]

    # 整体替换会删除未列出的标签
    replaced = client.put(tags_url, json={"tags": ["prod", "canary"]}, headers=admin_headers)
    assert replaced.json()["data"]["tags"] == ["canary", "prod"]
    with app.state.session_factory() as db:
        stored = [row.tag for row in db.query(RuntimeTag).filter(RuntimeTag.runtime_id == runtime_id)]
    assert sorted(stored) == ["canary", "prod"]

    # 删除单个标签（大小写不敏感），重复删除 404
    deleted = client.delete(f"{tags_url}/CANARY", headers=admin_headers)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["tags"] == ["prod"]
    missing = client.delete(f"{tags_url}/canary", headers=admin_headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "TAG_NOT_FOUND"

    # 词表接口：计数准确
    vocabulary = get(client, "/api/v1/runtime-tags?page_size=100", admin_headers)
    counts = {row["tag"].lower(): row["runtime_count"] for row in vocabulary["items"]}
    assert counts.get("prod", 0) >= 1

    # 校验：空标签 / 超长 / 超数量 / 未知 Runtime
    assert client.put(tags_url, json={"tags": [""]}, headers=admin_headers).status_code == 400
    assert client.put(tags_url, json={"tags": ["x" * 33]}, headers=admin_headers).status_code == 400
    too_many = client.put(
        tags_url, json={"tags": [f"t{i}" for i in range(21)]}, headers=admin_headers
    )
    assert too_many.status_code == 400
    assert too_many.json()["error"]["code"] in {"TOO_MANY_TAGS", "VALIDATION_ERROR"}
    unknown = client.put(
        f"/api/v1/runtimes/{uuid.uuid4()}/tags", json={"tags": ["prod"]}, headers=admin_headers
    )
    assert unknown.status_code == 404

    # 权限：viewer 只读可看，写 403（viewer 登录会覆盖 Cookie，事后重新登录 admin）
    from tests.conftest import VIEWER_PASSWORD, auth_headers, login

    viewer_headers = auth_headers(login(client, "viewer", VIEWER_PASSWORD))
    assert get(client, tags_url, viewer_headers)["data"]["tags"] == ["prod"]
    denied = client.put(tags_url, json={"tags": ["hacked"]}, headers=viewer_headers)
    assert denied.status_code == 403
    admin_headers = auth_headers(login(client, "admin", ADMIN_PASSWORD))

    # 审计：标签变更留痕
    audit = get(client, "/api/v1/audit-events?action=runtime.tags.update&page_size=100", admin_headers)
    assert audit["total"] >= 2
    assert audit["items"][0]["target_id"] == runtime_id

    # 清空 + 级联删除（DELETE 接口是注销/软状态；这里再物理删行验证外键级联）
    cleared = client.put(tags_url, json={"tags": []}, headers=admin_headers)
    assert cleared.json()["data"]["tags"] == []
    client.put(tags_url, json={"tags": ["cleanup"]}, headers=admin_headers)
    assert client.delete(f"/api/v1/runtimes/{runtime_id}", headers=admin_headers).status_code in (200, 204)
    with app.state.session_factory() as db:
        assert db.query(RuntimeTag).filter(RuntimeTag.runtime_id == runtime_id).count() == 1
        begin_immediate(db)
        db.query(Runtime).filter(Runtime.id == runtime_id).delete(synchronize_session=False)
        db.commit()
    with app.state.session_factory() as db:
        assert db.query(RuntimeTag).filter(RuntimeTag.runtime_id == runtime_id).count() == 0


def test_cm003_filter_options_and_latency_p95(client, admin_headers, dataset) -> None:
    options = get(client, "/api/v1/runtime-filter-options", admin_headers)["data"]
    assert set(options["statuses"]) == set(STATUSES)
    assert set(options["models"]) == {"mock-small", "mock-large", "qwen-7b", DESIRED_ONLY_MODEL}
    assert {"0.1.0", "0.2.0", "0.3.0"} <= set(options["versions"])
    assert {row["tag"].lower() for row in options["tags"]} == {"prod", "canary", "qa"}
    assert {row["id"] for row in options["groups"]} == {dataset["group_a"], dataset["group_b"]}
    assert {row["id"] for row in options["nodes"]} == {dataset["node_a"], dataset["node_b"]}

    # 检索性能：50 台时反复查询（筛选 / 关键词 / 排序），P95 必须有量级余量。
    queries = [
        "/api/v1/runtimes?tag=prod&page_size=20",
        "/api/v1/runtimes?status=online&sort_by=name&page_size=20",
        "/api/v1/runtimes?keyword=qa-cm003-2&page_size=20",
        "/api/v1/runtimes?model=mock-small&group_id=" + dataset["group_a"],
    ]
    samples: list[float] = []
    for round_no in range(10):
        for query in queries:
            started = time.perf_counter()
            payload = get(client, query, admin_headers)
            samples.append((time.perf_counter() - started) * 1000)
            assert payload["total"] <= N
    samples.sort()
    p95 = samples[max(0, math.ceil(len(samples) * 0.95) - 1)]
    assert p95 < 250, f"P95 检索延迟过高：{p95:.1f}ms（samples={len(samples)}）"
