"""M-09 两 MAJOR 的独立复现/转绿探针（不复用 tests/test_ui12_runner_policy.py 的 helper）。

审查方证据：docs/code_review_report_ui12_be_r1.md 的 MAJOR-1（发布整份冻结）与 MAJOR-2
（同 scope 第二份 runtime 模板按名字排序遮蔽策略）。

本脚本用**真 Alembic 迁移库 + 真 create_app + 真 HTTP（登录/CSRF）**跑三段场景：
  A. MAJOR-1 复现场景：策略发布后改公司默认 provider/tools → 该 Runtime 生效随之变
  B. MAJOR-2 复现场景：先有 runtime-config（字典序在 runner-policy 之后）→ 策略必须生效
  C. 存量数据：修复前「整份生效配置」写进 runtime 层的历史策略版本 → 解析期裁到 runner 段

用法：.venv/bin/python <本脚本>
"""

from __future__ import annotations

import json
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from console.config import Settings  # noqa: E402
from console.db.bootstrap import bootstrap  # noqa: E402
from console.db.models import ConfigTemplate, ConfigVersion, Runtime  # noqa: E402
from console.main import create_app  # noqa: E402
from console.services import config_service  # noqa: E402
from tests.conftest import ADMIN_PASSWORD, ORIGIN, upgrade  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    CHECKS.append((name, ok, str(detail)))
    print(f"{'PASS' if ok else 'FAIL'} {name} :: {detail}")


def make_runtime(app, name: str) -> str:  # noqa: ANN001
    runtime_id = str(uuid.uuid4())
    now = "2026-11-24T00:00:00Z"
    with app.state.session_factory() as db:
        db.add(
            Runtime(
                id=runtime_id, node_id=None, name=name, status="online",
                runtime_version="0.1.0", protocol_version="1.0",
                capabilities_json="[]", created_at=now, updated_at=now,
            )
        )
        db.commit()
    return runtime_id


def latest_published(db, template_id: str):  # noqa: ANN001, ANN201
    return db.scalar(
        select(ConfigVersion)
        .where(
            ConfigVersion.template_id == template_id,
            ConfigVersion.status == "published",
        )
        .order_by(ConfigVersion.version_no.desc())
        .limit(1)
    )


def publish_global_change(app, *, model=None, allowed=None, runner=None) -> str:  # noqa: ANN001
    """改公司默认：global 模板新版本 + validate + publish（真管线）。"""
    with app.state.session_factory() as db:
        template = db.scalar(
            select(ConfigTemplate).where(ConfigTemplate.scope_type == "global")
        )
        body = json.loads(latest_published(db, template.id).body_json)
        if model is not None:
            body["provider"]["model"] = model
        if allowed is not None:
            body["tools"]["allowed"] = list(allowed)
        if runner:
            body["runner"].update(runner)
        version = config_service.create_version(
            db, template_id=template.id, body=body,
            change_summary="探针：公司默认变更", created_by=None,
        )
        config_service.validate_version(db, version.id)
        config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        db.commit()
        return version.id


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ui12maj-"))
    db_url = f"sqlite:///{tmp / 'console.db'}"
    upgrade(db_url, "head")
    settings = Settings(
        env="test",
        database_url=db_url,
        backup_dir=str(tmp / "backups"),
        session_secret="probe-secret-key-with-at-least-32-chars",
        allowed_origins=ORIGIN,
    )
    (tmp / "backups").mkdir(exist_ok=True)
    app = create_app(settings)
    with app.state.session_factory() as session:
        bootstrap(session, admin_username="admin", admin_password=ADMIN_PASSWORD)
        session.commit()

    with TestClient(app, base_url="http://testserver") as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": ADMIN_PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200, login.text
        headers = {
            "X-CSRF-Token": login.json()["data"]["csrf_token"],
            "Origin": ORIGIN,
        }

        def put_policy(runtime_id: str, **values) -> dict:
            response = client.put(
                "/api/v1/runner-policy",
                json={"runtime_id": runtime_id, **values},
                headers=headers,
            )
            assert response.status_code == 200, response.text
            return response.json()["data"]

        def publish(version_id: str, runtime_id: str) -> dict:
            response = client.post(
                "/api/v1/runner-policy/publish",
                json={"version_id": version_id, "runtime_id": runtime_id},
                headers=headers,
            )
            assert response.status_code == 200, response.text
            return response.json()["data"]

        def effective(runtime_id: str) -> dict:
            response = client.get(
                f"/api/v1/runtimes/{runtime_id}/config:effective", headers=headers
            )
            assert response.status_code == 200, response.text
            return response.json()["data"]["body"]

        # ---------------- A. MAJOR-1 ----------------
        rt_free = make_runtime(app, "probe-rt-free")
        rt_policy = make_runtime(app, "probe-rt-policy")
        draft = put_policy(
            rt_policy, mode="complex", max_model_calls=6, max_tool_rounds=4,
            max_visible_tools=9, timeout_seconds=120,
        )
        check(
            "A01 策略版本体只含 runner 段（不复制 provider/tools/channels）",
            set(draft["body"]) == {"runner"},
            sorted(draft["body"]),
        )
        published = publish(draft["version_id"], rt_policy)
        check(
            "A02 策略发布即生效（响应 effective_runner）",
            published["effective_runner"]["mode"] == "complex"
            and published["effective_runner"]["max_visible_tools"] == 9,
            published["effective_runner"],
        )
        before = effective(rt_policy)
        check(
            "A03 发布后 provider 仍来自全局默认（mock-small）",
            before["provider"]["model"] == "mock-small",
            before["provider"]["model"],
        )

        # 运营改公司默认：换模型端点 + 授权工具 + 调全局可见工具上限
        publish_global_change(
            app, model="mock-company-big",
            allowed=["search_docs", "create_ticket"],
            runner={"max_visible_tools": 20},
        )
        free_after = effective(rt_free)
        policy_after = effective(rt_policy)
        check(
            "A04 对照组 rt_free 跟随全局（C07 口径）",
            free_after["provider"]["model"] == "mock-company-big"
            and free_after["tools"]["allowed"] == ["search_docs", "create_ticket"]
            and free_after["runner"]["max_visible_tools"] == 20,
            (free_after["provider"]["model"], free_after["runner"]["max_visible_tools"]),
        )
        check(
            "A05 [MAJOR-1 转绿] 已发布策略的 Runtime 也跟随全局 provider（原 C09 FAIL）",
            policy_after["provider"]["model"] == "mock-company-big",
            policy_after["provider"]["model"],
        )
        check(
            "A06 [MAJOR-1 转绿] 已发布策略的 Runtime 也跟随全局 tools.allowed",
            policy_after["tools"]["allowed"] == ["search_docs", "create_ticket"],
            policy_after["tools"]["allowed"],
        )
        check(
            "A07 策略段仍以 Runtime 策略为准（继承只作用于策略没覆盖的字段）",
            policy_after["runner"]["mode"] == "complex"
            and policy_after["runner"]["max_model_calls"] == 6
            and policy_after["runner"]["max_visible_tools"] == 9
            and policy_after["runner"]["timeout_seconds"] == 120,
            policy_after["runner"],
        )

        # ---------------- B. MAJOR-2 ----------------
        rt_conf = make_runtime(app, "probe-rt-conf")
        with app.state.session_factory() as db:
            body = {
                "runner": {
                    "mode": "fast_tool", "max_model_calls": 1, "max_tool_rounds": 0,
                    "max_visible_tools": 5, "timeout_seconds": 30,
                },
                "tools": {"allowed": ["search_docs"]},
            }
            template = config_service.create_template(
                db, name="runtime-config", scope_type="runtime", scope_id=rt_conf,
                body=body, created_by=None,
            )
            version = config_service.create_version(
                db, template_id=template.id, body=body,
                change_summary="探针：runtime-config", created_by=None,
            )
            config_service.validate_version(db, version.id)
            config_service.publish_version(db, version_id=version.id, publisher_id="tester")
            db.commit()
        pre = effective(rt_conf)
        check(
            "B01 runtime-config 先生效（fast_tool / 5）",
            pre["runner"]["mode"] == "fast_tool" and pre["runner"]["max_visible_tools"] == 5,
            pre["runner"],
        )
        draft = put_policy(
            rt_conf, mode="complex", max_model_calls=5, max_tool_rounds=3,
            max_visible_tools=9, timeout_seconds=120,
        )
        published = publish(draft["version_id"], rt_conf)
        check(
            "B02 [MAJOR-2 转绿] 同 scope 已有 runtime-config 时发布即生效（原 200 但静默不生效）",
            published["effective_runner"]["mode"] == "complex"
            and published["effective_runner"]["max_visible_tools"] == 9,
            published["effective_runner"],
        )
        post = effective(rt_conf)
        check(
            "B03 config:effective 同源：策略段生效",
            post["runner"]["mode"] == "complex"
            and post["runner"]["max_model_calls"] == 5
            and post["runner"]["max_tool_rounds"] == 3
            and post["runner"]["max_visible_tools"] == 9,
            post["runner"],
        )
        check(
            "B04 runtime-config 的非策略段仍然生效（策略只对 runner 有权威）",
            post["tools"]["allowed"] == ["search_docs"],
            post["tools"]["allowed"],
        )
        view = client.get(
            "/api/v1/runner-policy", params={"runtime_id": rt_conf}, headers=headers
        ).json()["data"]
        check(
            "B05 字段来源如实指向 runner-policy 层（按模板身份绑定）",
            view["sources"]["mode"]["name"] == "runner-policy"
            and view["sources"]["mode"]["scope_type"] == "runtime",
            view["sources"]["mode"],
        )

        # ---------------- C. 存量冻结体（修复前数据） ----------------
        rt_legacy = make_runtime(app, "probe-rt-legacy")
        with app.state.session_factory() as db:
            # 复刻修复前行为：把「当前生效整份配置」+ runner 固化成 runtime 层版本
            full_body = {
                k: v for k, v in config_service.effective_config(db, rt_legacy).items()
                if k != "channels"
            }
            full_body["runner"] = {
                "mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1,
                "max_visible_tools": 7, "timeout_seconds": 45,
            }
            template = config_service.create_template(
                db, name="runner-policy", scope_type="runtime", scope_id=rt_legacy,
                body=full_body, created_by=None,
            )
            version = config_service.create_version(
                db, template_id=template.id, body=full_body,
                change_summary="探针：修复前的整份冻结体", created_by=None,
            )
            config_service.validate_version(db, version.id)
            config_service.publish_version(db, version_id=version.id, publisher_id="tester")
            db.commit()
        publish_global_change(app, model="mock-company-legacy-follow")
        legacy_after = effective(rt_legacy)
        check(
            "C01 [存量数据] 修复前发布的整份冻结体在解析期被裁到 runner 段 → provider 跟随全局",
            legacy_after["provider"]["model"] == "mock-company-legacy-follow",
            legacy_after["provider"]["model"],
        )
        check(
            "C02 [存量数据] 冻结体里的策略值仍然生效",
            legacy_after["runner"]["max_visible_tools"] == 7
            and legacy_after["runner"]["timeout_seconds"] == 45,
            legacy_after["runner"],
        )

        # ---------------- D. 显式报错（不静默） ----------------
        rt_x = make_runtime(app, "probe-rt-x")
        rt_y = make_runtime(app, "probe-rt-y")
        draft = put_policy(rt_x, mode="complex", max_model_calls=5, max_tool_rounds=2)
        bad = client.post(
            "/api/v1/runner-policy/publish",
            json={"version_id": draft["version_id"], "runtime_id": rt_y},
            headers=headers,
        )
        check(
            "D01 版本作用域与 Runtime 不符 → 409 RUNNER_POLICY_SHADOWED（不静默 200）",
            bad.status_code == 409
            and bad.json()["error"]["code"] == "RUNNER_POLICY_SHADOWED",
            bad.json().get("error", {}).get("code"),
        )
        check(
            "D02 报错带 reason / 期望值 / 当前生效值 / 层序",
            bad.json()["error"]["details"].get("reason") == "version_not_applicable"
            and bad.json()["error"]["details"].get("layers"),
            bad.json()["error"]["details"].get("reason"),
        )
        still_draft = client.get(
            "/api/v1/runner-policy", params={"runtime_id": rt_x}, headers=headers
        ).json()["data"]
        check(
            "D03 被拒绝的版本没被发布（仍是草稿，生效值未变）",
            still_draft["draft_version"]["version_id"] == draft["version_id"]
            and still_draft["published_version"] is None
            and still_draft["effective"]["mode"] == "fast_tool",
            (still_draft["published_version"], still_draft["effective"]["mode"]),
        )

    failed = [name for name, ok, _ in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:", failed)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
