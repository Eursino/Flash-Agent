"""DEF-016 前端浏览器冒烟种子：在 18099 隔离实例上造「企微 bot 密钥被 channel 引用」场景。

镜像后端探针 add_direct_references() 的写库方式（三张表 secret_ref_id），
密钥经真实 HTTP API 创建（201）。另造一个无引用密钥覆盖「可安全删除」分支。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

BASE = "http://127.0.0.1:18099"
ORIGIN = "http://localhost:5173"
DB = "sqlite:////opt/data/profiles/frontend_dev/cache/scratch/def016/smoke.db"


def main() -> int:
    # create_app 不自动 bootstrap（探针亦显式种子）：先建角色矩阵 + admin
    from console.db.bootstrap import bootstrap

    engine = create_engine(DB)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        report = bootstrap(session, admin_username="admin", admin_password="admin12345")
        session.commit()
        print(f"bootstrap: roles={report.roles_created} admin_created={report.admin_created}")

    with httpx.Client(base_url=BASE, timeout=15) as c:
        login = c.post("/api/v1/auth/login",
                       json={"username": "admin", "password": "admin12345"},
                       headers={"Origin": ORIGIN})
        assert login.status_code == 200, login.text
        csrf = login.json()["data"]["csrf_token"]
        headers = {"X-CSRF-Token": csrf, "Origin": ORIGIN}

        created = c.post("/api/v1/secrets",
                         json={"name": "wecom.bot.secret", "value": "sk-smoke-fixture-value"},
                         headers=headers)
        assert created.status_code == 201, created.text
        secret_id = created.json()["data"]["id"]
        print(f"secret_id={secret_id}")

        unused = c.post("/api/v1/secrets",
                        json={"name": "unused.smoke.key", "value": "sk-smoke-unused-value"},
                        headers=headers)
        assert unused.status_code == 201, unused.text
        print(f"unused_id={unused.json()['data']['id']}")

    # 真实写库造配置引用（镜像探针）：provider / mcp / channel 各一条
    from console.db.models import Channel, McpServer, ProviderPreset

    engine = create_engine(DB)
    Session = sessionmaker(bind=engine)
    now = "2026-11-22T09:00:00Z"
    with Session() as session:
        session.add(ProviderPreset(
            id="pp-smoke", name="openai-prod", base_url="http://mock-llm:8090/v1",
            model_id="mock-small", provider_kind="openai_compatible", options_json="{}",
            secret_ref_id=secret_id, created_at=now, updated_at=now,
        ))
        session.add(McpServer(
            id="mcp-smoke", name="crm-mcp", transport="http", endpoint="http://mock-mcp:8091",
            settings_json="{}", risk_level="read_only", secret_ref_id=secret_id,
            created_at=now, updated_at=now,
        ))
        session.add(Channel(
            id="ch-smoke", name="wecom-bot", channel_type="wecom", settings_json="{}",
            secret_ref_id=secret_id, created_at=now, updated_at=now,
        ))
        session.commit()

    with httpx.Client(base_url=BASE, timeout=15) as c:
        login = c.post("/api/v1/auth/login",
                       json={"username": "admin", "password": "admin12345"},
                       headers={"Origin": ORIGIN})
        csrf = login.json()["data"]["csrf_token"]
        refs = c.get(f"/api/v1/secrets/{secret_id}/referrers",
                     headers={"X-CSRF-Token": csrf, "Origin": ORIGIN})
        assert refs.status_code == 200, refs.text
        data = refs.json()["data"]
        print(f"references_count={data['references_count']}")
        for r in data["references"]:
            print(f"  {r['resource_type']} {r['resource_id']} {r['name']}")
        assert data["references_count"] == 3
        assert [r["resource_type"] for r in data["references"]] == ["provider", "mcp", "channel"]
    print("SEED OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())