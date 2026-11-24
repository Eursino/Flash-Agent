"""CM-003 / CM-006 真机证据：真实 uvicorn + 真实 HTTP，造 50 条 Runtime 断言筛选效果。

为什么单独脚本（而不是只跑 pytest）：

- 审计 E12 的定性是「**真机** 50 台检索定位失败」；这里用 ``ConsoleHarness`` 拉起
  真实 uvicorn（独立端口 + 独立 SQLite 迁移库），所有请求都是真实 HTTP；
- 断言的是**命中集合**（total + 名称集合），不是「接口 200 / 参数回显」；
- 同时量 50 台时筛选/关键词/排序的延迟分布（P50/P95），作为「检索性能合理」的证据；
- 结束前用真实 DELETE 注销并物理清理造数行，断言总数回到基线、标签级联清空。

用法：
    .venv/bin/python scripts/evidence/cm003_cm006_filters.py
产物：
    docs/evidence/cm003_cm006/evidence.json
"""

from __future__ import annotations

import asyncio
import json
import math
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # 以脚本方式执行时 sys.path[0]=scripts/evidence
    sys.path.insert(0, str(ROOT))
EVIDENCE_DIR = ROOT / "docs" / "evidence" / "cm003_cm006"
N = 50
PREFIX = "qa-cm003-"
STATUSES = ("pending", "online", "degraded", "offline", "revoked")
MODELS = ("mock-small", "mock-large", "qwen-7b")


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _body_with_model(model: str) -> str:
    from shared.protocols.config_schema import default_runtime_config

    body = default_runtime_config()
    body["provider"]["model"] = model
    return json.dumps(body, ensure_ascii=False)


async def run(h: "ConsoleHarness", out: dict) -> None:
    from console.db.base import begin_immediate
    from console.db.models import Runtime, RuntimeTag

    await h.login()
    # 控制面 tick 会把「无控制连接」的 Runtime 置 offline（生产行为）；本脚本要
    # 断言 status 筛选，先停掉 tick，避免异步改写造数状态。
    if h.app is not None:
        await h.app.state.plane.stop()

    async def get(path: str) -> dict:
        response = await h.get(path)
        assert response.status_code == 200, f"{path} -> {response.status_code} {response.text[:300]}"
        return response.json()

    async def total_of(query: str) -> dict:
        return await get(f"/api/v1/runtimes?{query}&page_size=100")

    baseline = (await get("/api/v1/runtimes?page_size=100"))["total"]
    out["baseline_total"] = baseline

    node_ids = []
    for name in ("qa-cm003-node-a", "qa-cm003-node-b"):
        response = await h.post("/api/v1/nodes", {"name": name, "host_label": name})
        assert response.status_code == 201, response.text
        node_ids.append(response.json()["data"]["id"])

    created = []
    for index in range(N):
        response = await h.post(
            "/api/v1/runtimes",
            {"name": f"{PREFIX}{index:02d}", "node_id": node_ids[index % 2]},
        )
        assert response.status_code == 201, response.text
        created.append({"index": index, "id": response.json()["data"]["id"]})

    with h.app.state.session_factory() as db:  # type: ignore[union-attr]
        begin_immediate(db)
        for item in created:
            runtime = db.get(Runtime, item["id"])
            assert runtime is not None
            runtime.status = STATUSES[item["index"] % len(STATUSES)]
            runtime.runtime_version = ("0.1.0", "0.2.0", "0.3.0")[item["index"] % 3]
            runtime.applied_config_json = _body_with_model(MODELS[item["index"] % len(MODELS)])
            runtime.last_seen_at = _now_iso() if runtime.status == "online" else None
            runtime.updated_at = _now_iso()
            db.add(runtime)
        db.commit()

    group_ids = []
    for suffix, remainder in (("a", 0), ("b", 1)):
        response = await h.post(
            "/api/v1/runtime-groups",
            {"name": f"qa-cm003-group-{suffix}", "description": "cm003 evidence"},
        )
        assert response.status_code == 201, response.text
        group_id = response.json()["data"]["id"]
        members = [i["id"] for i in created if i["index"] % 3 == remainder]
        added = await h.post(
            f"/api/v1/runtime-groups/{group_id}/members", {"runtime_ids": members}
        )
        assert added.status_code == 200, added.text
        group_ids.append(group_id)

    # 标签：偶数 prod / 10 的倍数 canary / 前 10 台 qa
    for item in created:
        tags = []
        if item["index"] % 2 == 0:
            tags.append("prod")
        if item["index"] % 10 == 0:
            tags.append("canary")
        if item["index"] < 10:
            tags.append("qa")
        if tags:
            response = await h.http.put(  # type: ignore[union-attr]
                f"/api/v1/runtimes/{item['id']}/tags",
                json={"tags": tags},
                headers={**h.auth_headers, "Origin": "http://localhost:5173"},
            )
            assert response.status_code == 200, response.text

    probes = [
        ("status_online", "status=online", 10),
        ("status_multi", "status=pending,offline", 20),
        ("node_b", f"node_id={node_ids[1]}", 25),
        ("group_a", f"group_id={group_ids[0]}", 17),
        ("model_mock_small", "model=mock-small", 17),
        ("version_020", "version=0.2.0", 17),
        ("keyword_page1", "keyword=qa-cm003-45", 1),
        ("keyword_alias_q", "q=qa-cm003-07", 1),
        ("tag_prod", "tag=prod", 25),
        ("tag_prod_and_canary", "tag=prod&tag=canary", 5),
        ("combined_online_prod", "status=online&tag=prod", 5),
        ("page1_size20", "page=1&page_size=20", N),
    ]
    results = []
    for name, query, expected in probes:
        path = f"/api/v1/runtimes?{query}"
        if "page_size=" not in query:
            path += "&page_size=20"
        response = await h.get(path)
        assert response.status_code == 200, response.text
        body = response.json()
        ok = body["total"] == expected
        if name == "keyword_page1":
            ok = ok and [row["name"] for row in body["items"]] == [f"{PREFIX}45"]
        if name == "page1_size20":
            ok = ok and len(body["items"]) == 20 and body["page"] == 1
        results.append({
            "probe": name,
            "query": query,
            "expected_total": expected,
            "actual_total": body["total"],
            "returned": len(body["items"]),
            "first_name": body["items"][0]["name"] if body["items"] else None,
            "passed": ok,
        })
    out["filters"] = results

    # 排序：name 升/降序，断言全表有序
    asc = await get("/api/v1/runtimes?sort_by=name&sort_order=asc&page_size=100")
    names_asc = [row["name"] for row in asc["items"]]
    desc = await get("/api/v1/runtimes?sort_by=name&sort_order=desc&page_size=100")
    names_desc = [row["name"] for row in desc["items"]]
    out["sort"] = {
        "asc_sorted": names_asc == sorted(names_asc),
        "desc_is_reverse": names_desc == list(reversed(names_asc)),
    }

    # 延迟：4 类查询 × 10 轮
    queries = [
        "/api/v1/runtimes?tag=prod&page_size=20",
        "/api/v1/runtimes?status=online&sort_by=name&page_size=20",
        "/api/v1/runtimes?keyword=qa-cm003-2&page_size=20",
        f"/api/v1/runtimes?model=mock-small&group_id={group_ids[0]}",
    ]
    samples: list[float] = []
    for _ in range(10):
        for query in queries:
            started = time.perf_counter()
            response = await h.get(query)
            samples.append((time.perf_counter() - started) * 1000)
            assert response.status_code == 200, response.text
    samples.sort()
    out["latency_ms"] = {
        "samples": len(samples),
        "p50": round(samples[len(samples) // 2], 2),
        "p95": round(samples[max(0, math.ceil(len(samples) * 0.95) - 1)], 2),
        "max": round(samples[-1], 2),
    }

    # 标签 CRUD 效果 + 错误路径
    target = created[0]["id"]
    tags_url = f"/api/v1/runtimes/{target}/tags"
    put = await h.http.put(  # type: ignore[union-attr]
        tags_url, json={"tags": [" Blue ", "blue", "prod"]}, headers=h.auth_headers
    )
    crud = {
        "normalized": put.json()["data"]["tags"],
        "read_back": (await get(tags_url))["data"]["tags"],
    }
    assert put.status_code == 200
    assert crud["normalized"] == ["Blue", "prod"], crud
    assert crud["read_back"] == ["Blue", "prod"], crud
    delete = await h.http.delete(  # type: ignore[union-attr]
        f"{tags_url}/BLUE", headers=h.auth_headers
    )
    crud["after_delete"] = delete.json()["data"]["tags"]
    assert crud["after_delete"] == ["prod"], crud
    invalid = await h.http.put(  # type: ignore[union-attr]
        tags_url, json={"tags": ["x" * 33]}, headers=h.auth_headers
    )
    crud["invalid_status"] = invalid.status_code
    assert invalid.status_code == 400, invalid.text
    vocabulary = await get("/api/v1/runtime-tags?page_size=100")
    crud["vocabulary"] = {row["tag"]: row["runtime_count"] for row in vocabulary["items"]}
    out["tags_crud"] = crud

    options = (await get("/api/v1/runtime-filter-options"))["data"]
    out["filter_options"] = {
        "models": options["models"],
        "versions": options["versions"],
        "tags": [row["tag"] for row in options["tags"]],
        "groups": len(options["groups"]),
        "nodes": len(options["nodes"]),
    }

    # 用后清理：DELETE（注销）→ 物理删除 → 断言回到基线
    deleted = 0
    for item in created:
        response = await h.http.delete(  # type: ignore[union-attr]
            f"/api/v1/runtimes/{item['id']}", headers=h.auth_headers
        )
        if response.status_code in (200, 204):
            deleted += 1
    revoked_total = (await get("/api/v1/runtimes?status=revoked&page_size=100"))["total"]
    with h.app.state.session_factory() as db:  # type: ignore[union-attr]
        begin_immediate(db)
        db.query(Runtime).filter(Runtime.id.in_([item["id"] for item in created])).delete(
            synchronize_session=False
        )
        db.commit()
    for group_id in group_ids:
        response = await h.http.delete(  # type: ignore[union-attr]
            f"/api/v1/runtime-groups/{group_id}", headers=h.auth_headers
        )
        assert response.status_code in (200, 204), response.text
    after_total = (await get("/api/v1/runtimes?page_size=100"))["total"]
    with h.app.state.session_factory() as db:  # type: ignore[union-attr]
        leftover = (
            db.query(RuntimeTag)
            .filter(RuntimeTag.runtime_id.in_([item["id"] for item in created]))
            .count()
        )
    out["cleanup"] = {
        "revoked_via_api": deleted,
        "revoked_total": revoked_total,
        "after_total": after_total,
        "baseline_total": baseline,
        "leftover_tags": leftover,
        "restored": after_total == baseline and leftover == 0,
    }


async def main() -> int:
    import os

    # 本工作区（/opt/data/projects）本身挂在 nfs4 上；生产热库守卫必须保持默认开启，
    # 这里仅对「证据脚本的临时库」显式关闭（与 tests/conftest.py 同口径）。
    os.environ.setdefault("FA_DB_FS_GUARD_ENABLED", "0")
    from tests.e2e.harness import ConsoleHarness

    root = Path(tempfile.mkdtemp(prefix="cm003-evidence-", dir=str(ROOT / "var")))
    harness = ConsoleHarness(root)
    out: dict = {"tested_at": _now_iso(), "runtime_count": N, "base_url": harness.base_url}
    try:
        harness.migrate()
        await harness.start()
        await run(harness, out)
        failures = [row for row in out.get("filters", []) if not row["passed"]]
        out["passed"] = not failures and out["cleanup"]["restored"] and all(
            out["sort"].values()
        )
        out["failures"] = failures
    finally:
        await harness.aclose()
        shutil.rmtree(root, ignore_errors=True)

    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    target = EVIDENCE_DIR / "evidence.json"
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"EVIDENCE {target}")
    return 0 if out.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
