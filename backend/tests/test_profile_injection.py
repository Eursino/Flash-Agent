"""Profile 注入对话链路（人类指令 t_e8b3677c）的验收用例。

覆盖人类指令的 1~5 点与「配置回滚 → profile 随之回滚」：

1. schema 放开 ``profile`` 键（含草稿引用形态 / 已发布内联形态）；
2. Console 发布时把该 profile 下**已发布**的 SOUL/AGENTS/skills/*/SKILL.md 内联进
   ``body.profile``，manifest 记 path+sha256+version（逐字核验）；未发布制品不得入线上配置；
3. runtime 启动与配置收敛时缓存 ``body.profile``，``_channel_runner`` 把拼装结果当作
   ``ExecuteRequest.system_prompt``（SOUL → AGENTS → 各 SKILL，分隔行隔开）；
4. system_prompt 末尾的模型自述行由 provider 段生成（换模型只改配置）；
5. 超长（>65536）发布期拒绝 + 运行期兜底截断。

端到端用例用**真实 Runtime app + 真实 HTTP mock-llm**，断言 mock-llm 实际收到的
``messages[0].role == "system"`` 且内容含 SOUL 与自述行（不是「代码里存在变量」）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import uuid
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, Request

from console.api.errors import ApiError
from console.db.models import Runtime
from console.services import config_service, resource_service
from mocks import mock_llm
from runtime.channels.wecom import InboundMessage
from runtime.config_store import RuntimeStateStore
from runtime.service import ExecuteRequest, create_app as create_runtime_app
from shared.protocols.config_schema import RUNTIME_CONFIG_SCHEMA, default_runtime_config
from shared.protocols.profile_prompt import (
    PROFILE_PROMPT_MAX_CHARS,
    SECTION_SEPARATOR,
    TRUNCATION_MARKER,
    assemble_documents,
    build_system_prompt,
    model_identity_line,
)
from tests.skill_model_testkit import make_skill, mount_skills

SOUL_V1 = "# SOUL\n\n你是财务助手「小财」，只回答财务相关问题。\n"
AGENTS_V1 = "# AGENTS\n\n给用户报价前必须先查价目表。\n"
SKILL_V1 = "# SKILL invoice-lookup\n\n调用 invoice_lookup 工具时按发票号检索。\n"


def now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 夹具辅助：Profile / 制品 / 配置版本
# ---------------------------------------------------------------------------
def make_profile(app, *, name: str = "财务助手", slug: str | None = None) -> str:
    with app.state.session_factory() as db:
        profile = resource_service.create_profile(
            db,
            name=name,
            slug=slug or f"prof-{uuid.uuid4().hex[:8]}",
            description="",
            created_by=None,
        )
        db.commit()
        return profile.id


def add_artifact(
    app,
    profile_id: str,
    *,
    kind: str,
    path: str,
    body: str,
    published: bool = True,
) -> None:
    from console.db.models import Profile

    with app.state.session_factory() as db:
        profile = db.get(Profile, profile_id)
        resource_service.create_artifact(
            db,
            profile=profile,
            kind=kind,
            path=path,
            body=body,
            created_by=None,
            status="published" if published else "draft",
        )
        db.commit()


def publish_config(app, *, body: dict[str, Any], scope_type: str = "global",
                   scope_id: str = "", name: str | None = None) -> str:
    """建模板 → 建草稿 → 校验 → 发布，返回版本 id。"""
    template_name = name or f"tpl-{uuid.uuid4().hex[:8]}"
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=template_name, scope_type=scope_type, scope_id=scope_id,
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="profile 注入",
            created_by=None,
        )
        outcome = config_service.validate_version(db, version.id)
        assert outcome.valid, outcome.errors
        config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        db.commit()
        return version.id


def make_runtime(app, name: str = "rt-profile") -> str:
    runtime_id = str(uuid.uuid4())
    with app.state.session_factory() as db:
        db.add(Runtime(
            id=runtime_id, node_id=None, name=name, status="online",
            runtime_version="0.1.0", protocol_version="1.0", capabilities_json="[]",
            created_at=now(), updated_at=now(),
        ))
        db.commit()
    return runtime_id


def body_with_profile(profile_id: str, **provider_overrides: Any) -> dict[str, Any]:
    body = default_runtime_config()
    body["provider"] = {
        "base_url": "http://mock-llm:8090/v1",
        "model": "mock-small",
        "vendor": "openai_compatible",
        **provider_overrides,
    }
    body["profile"] = {"profile_id": profile_id}
    return body


# ---------------------------------------------------------------------------
# 1. schema：profile 键放开（草稿引用 + 发布内联两种形态）
# ---------------------------------------------------------------------------
def test_schema_allows_profile_reference_and_inline_forms() -> None:
    schema_profile = RUNTIME_CONFIG_SCHEMA["properties"]["profile"]
    assert schema_profile["type"] == "object"
    assert schema_profile["additionalProperties"] is False
    # 草稿引用形态
    assert {"profile_id", "slug"} <= set(schema_profile["properties"])
    # 发布内联形态
    assert {"documents", "manifest", "assembled_sha256", "prompt_chars"} <= set(
        schema_profile["properties"]
    )


def test_validate_config_body_accepts_profile_reference() -> None:
    body = body_with_profile("prof-1")
    assert config_service.validate_config_body(body).valid is True


def test_validate_config_body_rejects_unknown_profile_key() -> None:
    body = body_with_profile("prof-1")
    body["profile"]["unknown_key"] = 1
    outcome = config_service.validate_config_body(body)
    assert outcome.valid is False
    assert any("profile" in error for error in outcome.errors)


# ---------------------------------------------------------------------------
# 2. 发布期内联：已发布制品 + manifest 逐字核验
# ---------------------------------------------------------------------------
def test_publish_inlines_published_artifacts_with_manifest_sha256(app) -> None:
    profile_id = make_profile(app)
    add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_V1)
    add_artifact(app, profile_id, kind="AGENTS", path="AGENTS.md", body=AGENTS_V1)
    # v1.1 W2-3（D3）：SKILL 制品写入已下线，技能改由独立技能库挂载后解析内联
    # （覆盖在 test_skill_publish_integration.py）。
    # USER/MEMORY 不进 system_prompt
    add_artifact(app, profile_id, kind="USER", path="USER.md", body="用户档案")
    add_artifact(app, profile_id, kind="MEMORY", path="MEMORY.md", body="长期记忆")

    version_id = publish_config(app, body=body_with_profile(profile_id))

    with app.state.session_factory() as db:
        from console.db.models import ConfigVersion

        stored = db.get(ConfigVersion, version_id)
        body = json.loads(stored.body_json)
        profile = body["profile"]

        # 引用被打成完整内联，且只含 SOUL/AGENTS（技能段来自绑定解析）
        assert profile["profile_id"] == profile_id
        assert [doc["path"] for doc in profile["documents"]] == [
            "SOUL.md", "AGENTS.md",
        ]
        assert [doc["kind"] for doc in profile["documents"]] == ["SOUL", "AGENTS"]

        # manifest 记 path+sha256+version，且 sha256 与该制品 body 逐字一致
        manifest = profile["manifest"]
        assert [entry["path"] for entry in manifest] == ["SOUL.md", "AGENTS.md"]
        bodies = {"SOUL.md": SOUL_V1, "AGENTS.md": AGENTS_V1}
        for entry, document in zip(manifest, profile["documents"]):
            expected = sha(bodies[entry["path"]])
            assert entry["sha256"] == expected == document["sha256"]
            assert document["body"] == bodies[entry["path"]]
            assert entry["version"] == document["version"] == 1
            assert entry["kind"] == document["kind"]

        # 拼装指纹与字符数如实记录（发布校验与 UI manifest 共用）
        assert profile["prompt_chars"] == len(assemble_documents(profile))
        assert profile["prompt_limit"] == PROFILE_PROMPT_MAX_CHARS

        # body_sha256 随内联内容刷新：下发的 sha 与库内 body 一致
        assert stored.body_sha256 == config_service.body_sha256(body)
        assert stored.status == "published"


def test_publish_assembled_sha256_covers_documents_only(app) -> None:
    """assembled_sha256 只覆盖文档段（不含随 provider 变化的模型自述行）。"""
    profile_id = make_profile(app)
    add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_V1)
    version_id = publish_config(app, body=body_with_profile(profile_id))
    with app.state.session_factory() as db:
        from console.db.models import ConfigVersion

        profile = json.loads(db.get(ConfigVersion, version_id).body_json)["profile"]
    docs_only = assemble_documents(profile)
    assert profile["assembled_sha256"] == sha(docs_only)
    assert "你当前使用" not in docs_only


# ---------------------------------------------------------------------------
# 2b. 未发布制品不得入线上配置
# ---------------------------------------------------------------------------
def test_publish_uses_published_version_not_newer_draft(app) -> None:
    profile_id = make_profile(app)
    add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_V1, published=True)
    # 新草稿：绝不能入线上配置
    add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body="# SOUL v2 草稿", published=False)

    version_id = publish_config(app, body=body_with_profile(profile_id))
    with app.state.session_factory() as db:
        from console.db.models import ConfigVersion

        profile = json.loads(db.get(ConfigVersion, version_id).body_json)["profile"]
    assert len(profile["documents"]) == 1
    assert profile["documents"][0]["body"] == SOUL_V1
    assert profile["documents"][0]["version"] == 1
    assert profile["manifest"][0]["sha256"] == sha(SOUL_V1)


def test_profile_with_only_drafts_is_rejected(app) -> None:
    profile_id = make_profile(app)
    add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_V1, published=False)
    body = body_with_profile(profile_id)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="draft only", created_by=None,
        )
        outcome = config_service.validate_version(db, version.id)
        assert outcome.valid is False
        assert any("没有任何已发布的 SOUL/AGENTS/Skills" in error for error in outcome.errors)
        # 绕过校验直接发布也必须被拦住（发布是最后一道闸）
        version.status = "validated"
        db.add(version)
        db.flush()
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        assert excinfo.value.code == "PROFILE_NO_PUBLISHED_ARTIFACT"


def test_manual_inline_documents_are_rejected(app) -> None:
    """手写 documents/manifest 绕过 Profile 发布语义 → 400 PROFILE_INLINE_MANUAL。"""
    body = default_runtime_config()
    body["profile"] = {
        "documents": [{"kind": "SOUL", "path": "SOUL.md", "version": 1,
                       "sha256": sha("X"), "body": "X"}],
        "manifest": [],
    }
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="manual inline",
            created_by=None,
        )
        version.status = "validated"
        db.add(version)
        db.flush()
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        assert excinfo.value.code == "PROFILE_INLINE_MANUAL"


def test_unknown_profile_reference_reports_not_found(app) -> None:
    body = body_with_profile("no-such-profile")
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="missing", created_by=None,
        )
        version.status = "validated"
        db.add(version)
        db.flush()
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        assert excinfo.value.code == "PROFILE_NOT_FOUND"


def test_artifact_sha_mismatch_is_refused(app) -> None:
    """manifest 记的 sha256 必须与逐字内容一致（数据完整性守卫）。"""
    profile_id = make_profile(app)
    add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_V1)
    with app.state.session_factory() as db:
        from sqlalchemy import select

        from console.db.models import ProfileArtifact

        artifact = db.scalar(
            select(ProfileArtifact).where(ProfileArtifact.profile_id == profile_id)
        )
        artifact.sha256 = "0" * 64  # 模拟脏数据
        db.commit()
    body = body_with_profile(profile_id)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="dirty sha", created_by=None,
        )
        version.status = "validated"
        db.add(version)
        db.flush()
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        assert excinfo.value.code == "PROFILE_ARTIFACT_SHA_MISMATCH"


# ---------------------------------------------------------------------------
# 3. 拼装顺序 / 分隔行 / 模型自述行
# ---------------------------------------------------------------------------
def test_prompt_order_and_separator_lines(app) -> None:
    profile_id = make_profile(app)
    add_artifact(app, profile_id, kind="AGENTS", path="AGENTS.md", body=AGENTS_V1)
    add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body=SOUL_V1)
    # v1.1 W2-3：技能走独立技能库 + 挂载（顺序 = skills/<slug>/SKILL.md 路径升序）
    with app.state.session_factory() as db:
        zeta, _ = make_skill(db, "zeta", skill_md="# zeta\n\nSKILL Z\n")
        alpha, _ = make_skill(db, "alpha", skill_md="# alpha\n\nSKILL A\n")
        mount_skills(db, profile_id, [zeta, alpha])
        db.commit()
    version_id = publish_config(app, body=body_with_profile(profile_id))
    with app.state.session_factory() as db:
        from console.db.models import ConfigVersion

        profile = json.loads(db.get(ConfigVersion, version_id).body_json)["profile"]

    prompt = build_system_prompt(
        profile,
        provider={"vendor": "openai_compatible", "model": "mock-small",
                  "base_url": "http://mock-llm:8090/v1"},
    )
    # 顺序：SOUL → AGENTS → 各 SKILL（同类按 path 升序）
    assert prompt.index(SOUL_V1) < prompt.index(AGENTS_V1)
    assert prompt.index(AGENTS_V1) < prompt.index("SKILL A")
    assert prompt.index("SKILL A") < prompt.index("SKILL Z")
    # 四段文档 + 一段自述行 = 4 个分隔行
    assert prompt.count(SECTION_SEPARATOR) == 4
    # 自述行在末尾
    assert prompt.rstrip().endswith("被问到用什么模型时如实回答这个标识。")
    assert "你当前使用" in prompt


def test_model_identity_line_is_generated_from_provider_preset() -> None:
    """换模型/供应商只改配置：同一 profile 的自述行随 provider 段变化。"""
    profile = {"documents": [{"kind": "SOUL", "path": "SOUL.md", "version": 1,
                             "sha256": sha(SOUL_V1), "body": SOUL_V1}]}
    for vendor, label, model, base_url in (
        ("strata", "Strata", "strata-72b", "http://strata.internal/v1"),
        ("llama_cpp", "llama.cpp (OpenAI 兼容)", "qwen2.5-7b", "http://llm.internal:8080/v1"),
        ("vllm", "vLLM (OpenAI 兼容)", "mock-small", "http://vllm.internal/v1"),
    ):
        prompt = build_system_prompt(
            profile, provider={"vendor": vendor, "model": model, "base_url": base_url}
        )
        expected = f"你当前使用 {label} 的 {model}（endpoint {base_url}）；"
        assert prompt.rstrip().endswith(expected + "被问到用什么模型时如实回答这个标识。")
        # SOUL 内容始终在（自述行只是追加，不覆盖）
        assert SOUL_V1 in prompt


def test_identity_line_without_profile_still_injected() -> None:
    """没有 profile 也要注入自述行（「企微通道必须注入 system_prompt」的下限）。"""
    prompt = build_system_prompt(
        None, provider={"vendor": "strata", "model": "m1", "base_url": "http://x/v1"}
    )
    assert prompt == model_identity_line(vendor="strata", model="m1", base_url="http://x/v1")
    assert "你当前使用 Strata 的 m1" in prompt


# ---------------------------------------------------------------------------
# 5. 超长策略：发布期拒绝 + 运行期兜底截断
# ---------------------------------------------------------------------------
def test_publish_rejects_overlong_prompt(app) -> None:
    profile_id = make_profile(app)
    add_artifact(app, profile_id, kind="SOUL", path="SOUL.md", body="x" * 70000)
    body = body_with_profile(profile_id)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name=f"tpl-{uuid.uuid4().hex[:8]}", scope_type="global", scope_id="",
            body=body, created_by=None,
        )
        version = config_service.create_version(
            db, template_id=template.id, body=body, change_summary="too long", created_by=None,
        )
        # 校验阶段就给出可读错误
        outcome = config_service.validate_version(db, version.id)
        assert outcome.valid is False
        assert any("超过 system_prompt 上限" in error for error in outcome.errors)
        # 发布是最后一道闸
        version.status = "validated"
        db.add(version)
        db.flush()
        with pytest.raises(ApiError) as excinfo:
            config_service.publish_version(db, version_id=version.id, publisher_id="tester")
        assert excinfo.value.code == "PROFILE_PROMPT_TOO_LONG"
        assert excinfo.value.details["chars"] > PROFILE_PROMPT_MAX_CHARS
        assert excinfo.value.details["limit"] == PROFILE_PROMPT_MAX_CHARS


def test_runtime_truncates_overlong_prompt_but_keeps_identity_line() -> None:
    profile = {"documents": [{"kind": "SOUL", "path": "SOUL.md", "version": 1,
                             "sha256": sha("x"), "body": "x" * 70000}]}
    prompt = build_system_prompt(
        profile, provider={"vendor": "strata", "model": "m1", "base_url": "http://x/v1"},
        truncate=True,
    )
    assert len(prompt) <= PROFILE_PROMPT_MAX_CHARS
    assert TRUNCATION_MARKER in prompt
    assert prompt.endswith("被问到用什么模型时如实回答这个标识。")


def test_execute_request_rejects_oversized_system_prompt() -> None:
    with pytest.raises(Exception):
        ExecuteRequest(messages=[{"role": "user", "content": "hi"}],
                       system_prompt="x" * (PROFILE_PROMPT_MAX_CHARS + 1))


# ---------------------------------------------------------------------------
# API 层：发布响应/版本详情如实返回 body.profile manifest（前端契约同源）
# ---------------------------------------------------------------------------
def test_publish_api_returns_inlined_profile_manifest(client, admin_headers) -> None:
    headers = {**admin_headers, "Content-Type": "application/json"}
    created = client.post(
        "/api/v1/profiles",
        json={"name": "API 财务", "slug": f"api-{uuid.uuid4().hex[:8]}", "description": ""},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    profile_id = created.json()["data"]["id"]

    SOUL = "# SOUL API\n\n你是 API 链路验证用的财务助手。\n"
    artifact = client.post(
        f"/api/v1/profiles/{profile_id}/artifacts",
        json={"kind": "SOUL", "path": "SOUL.md", "body": SOUL},
        headers=headers,
    )
    assert artifact.status_code == 201, artifact.text
    artifact_id = artifact.json()["data"]["id"]
    published = client.post(
        f"/api/v1/profiles/{profile_id}/artifacts/{artifact_id}:publish",
        json={}, headers=headers,
    )
    assert published.status_code == 200, published.text

    body = body_with_profile(profile_id)
    template = client.post(
        "/api/v1/config-templates",
        json={"name": f"api-tpl-{uuid.uuid4().hex[:8]}", "scope_type": "global",
              "scope_id": "", "body": body},
        headers=headers,
    )
    assert template.status_code == 201, template.text
    template_id = template.json()["data"]["id"]
    version = client.post(
        "/api/v1/config-versions",
        json={"template_id": template_id, "body": body, "change_summary": "API profile 注入"},
        headers=headers,
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["data"]["id"]
    validated = client.post(f"/api/v1/config-versions/{version_id}/validate",
                            json={}, headers=headers)
    assert validated.status_code == 200, validated.text
    assert validated.json()["data"]["valid"] is True, validated.json()
    published_version = client.post(f"/api/v1/config-versions/{version_id}/publish",
                                    json={}, headers=headers)
    assert published_version.status_code == 200, published_version.text

    payload = published_version.json()["data"]["version"]
    manifest = payload["body"]["profile"]["manifest"]
    assert manifest == [{"kind": "SOUL", "path": "SOUL.md", "version": 1, "sha256": sha(SOUL)}]
    listing = client.get("/api/v1/config-versions",
                         params={"template_id": template_id}, headers=headers)
    assert listing.status_code == 200, listing.text
    row = next(item for item in listing.json()["items"] if item["id"] == version_id)
    stored_body = row["body"]
    assert stored_body["profile"]["documents"][0]["body"] == SOUL
    assert stored_body["profile"]["prompt_chars"] > 0


# ---------------------------------------------------------------------------
# 3b. Runtime 侧缓存：启动（从 config.json 恢复）与配置收敛
# ---------------------------------------------------------------------------
def _runtime_body(profile_documents: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "provider": {"base_url": "http://mock-llm:8090/v1", "model": "mock-small",
                     "vendor": "openai_compatible"},
        "runner": {"engine": "flash", "mode": "flash", "max_model_calls": 2,
                   "max_tool_rounds": 0},
        "profile": {
            "profile_id": "p-1", "profile_slug": "p-1", "profile_name": "P",
            "documents": profile_documents,
            "manifest": [{k: doc[k] for k in ("kind", "path", "version", "sha256")}
                         for doc in profile_documents],
        },
    }


def _soul_doc(body: str, version: int = 1) -> dict[str, Any]:
    return {"kind": "SOUL", "path": "SOUL.md", "version": version,
            "sha256": sha(body), "body": body}


def test_store_caches_prompt_at_startup_and_on_convergence(tmp_path: Path) -> None:
    root = tmp_path / "runtime"
    store = RuntimeStateStore(root)
    store.apply_config(
        version_id="v1", version_no=1, sha256="a" * 64,
        body=_runtime_body([_soul_doc(SOUL_V1)]), change_class="hot_reload",
    )
    first = store.channel_system_prompt()
    assert SOUL_V1 in first and "你当前使用 OpenAI 兼容通用端点 的 mock-small" in first

    # 进程重启：新实例从 config.json 恢复 profile 并缓存拼装结果（不依赖 Console）
    restarted = RuntimeStateStore(root)
    assert restarted.effective_profile() is not None
    assert SOUL_V1 in restarted.channel_system_prompt()

    # 配置收敛：apply_config 刷新缓存
    restarted.apply_config(
        version_id="v2", version_no=2, sha256="b" * 64,
        body=_runtime_body([_soul_doc("# SOUL v2\n你是新的助手。", 2)]), change_class="hot_reload",
    )
    converged = restarted.channel_system_prompt()
    assert "你是新的助手。" in converged
    assert SOUL_V1 not in converged

    # 生效配置回退 last_good（N-11 健康信号）→ profile 也回退
    restarted.mark_unhealthy(error_code="RUNNER_EXECUTION_FAILURES")
    rolled = restarted.channel_system_prompt()
    assert SOUL_V1 in rolled and "你是新的助手。" not in rolled


# ---------------------------------------------------------------------------
# 回滚：配置版本回退 → profile 内容回退
# ---------------------------------------------------------------------------
def test_config_rollback_restores_previous_profile(app) -> None:
    profile_a = make_profile(app, name="A", slug="prof-a")
    add_artifact(app, profile_a, kind="SOUL", path="SOUL.md", body="# SOUL A\n财务人设。")
    profile_b = make_profile(app, name="B", slug="prof-b")
    add_artifact(app, profile_b, kind="SOUL", path="SOUL.md", body="# SOUL B\n客服人设。")

    runtime_id = make_runtime(app)
    with app.state.session_factory() as db:
        template = config_service.create_template(
            db, name="rollback-tpl", scope_type="global", scope_id="",
            body=body_with_profile(profile_a), created_by=None,
        )
        template_id = template.id
        v1 = config_service.create_version(
            db, template_id=template_id, body=body_with_profile(profile_a),
            change_summary="profile A", created_by=None,
        )
        config_service.validate_version(db, v1.id)
        config_service.publish_version(db, version_id=v1.id, publisher_id="tester")
        v2 = config_service.create_version(
            db, template_id=template_id, body=body_with_profile(profile_b),
            change_summary="profile B", created_by=None,
        )
        config_service.validate_version(db, v2.id)
        config_service.publish_version(db, version_id=v2.id, publisher_id="tester")
        db.commit()
        v1_id, v2_id = v1.id, v2.id

    with app.state.session_factory() as db:
        runtime = db.get(Runtime, runtime_id)
        runtime.desired_version_id = v2_id
        runtime.applied_version_id = v2_id
        runtime.last_good_version_id = v1_id
        db.add(runtime)
        db.commit()

    with app.state.session_factory() as db:
        effective = config_service.effective_config(db, runtime_id)
        assert effective["profile"]["profile_id"] == profile_b
        assert "# SOUL B" in assemble_documents(effective["profile"])
        db.rollback()

    with app.state.session_factory() as db:
        result = config_service.rollback_runtime(db, runtime_id, v1_id)
        assert result["target_version_id"] == v1_id
        db.commit()

    with app.state.session_factory() as db:
        effective = config_service.effective_config(db, runtime_id)
        assert effective["profile"]["profile_id"] == profile_a
        rolled_text = assemble_documents(effective["profile"])
        assert "# SOUL A" in rolled_text and "# SOUL B" not in rolled_text


# ---------------------------------------------------------------------------
# 通道 E2E：真实 Runtime app + 真实 HTTP mock-llm
# ---------------------------------------------------------------------------
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Server:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.port = _free_port()
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                                log_level="warning", lifespan="off", access_log=False)
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(), name=f"uvicorn-{self.port}")
        for _ in range(300):
            if self._server.started:
                return
            await asyncio.sleep(0.02)
        raise TimeoutError("uvicorn 启动超时")

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
            self._server.force_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()


def _outbound_sink() -> tuple[FastAPI, list[dict[str, Any]]]:
    app = FastAPI(title="wecom outbound sink")
    received: list[dict[str, Any]] = []

    @app.post("/out")
    async def out(request: Request) -> dict[str, Any]:  # noqa: D401
        received.append(await request.json())
        return {"errcode": 0}

    return app, received


@pytest.mark.asyncio
async def test_channel_e2e_injects_profile_into_model_request(tmp_path: Path) -> None:
    """mock-llm 实际收到的 system 消息必须含 SOUL 内容与模型自述行。"""
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    llm = _Server(mock_llm.app)
    sink_app, delivered = _outbound_sink()
    sink = _Server(sink_app)
    await llm.start()
    await sink.start()
    try:
        profile_documents = [
            {"kind": "SOUL", "path": "SOUL.md", "version": 1,
             "sha256": sha(SOUL_V1), "body": SOUL_V1},
            {"kind": "AGENTS", "path": "AGENTS.md", "version": 1,
             "sha256": sha(AGENTS_V1), "body": AGENTS_V1},
            {"kind": "SKILL", "path": "skills/invoice-lookup/SKILL.md", "version": 1,
             "sha256": sha(SKILL_V1), "body": SKILL_V1},
        ]
        body = {
            "provider": {
                "base_url": f"http://127.0.0.1:{llm.port}/v1",
                "model": "mock-small",
                "vendor": "strata",
                "context_window": 32768,
            },
            "runner": {"engine": "flash", "max_model_calls": 2, "max_tool_rounds": 0},
            "profile": {
                "profile_id": "p-e2e", "profile_slug": "p-e2e", "profile_name": "E2E",
                "documents": profile_documents,
                "manifest": [{k: doc[k] for k in ("kind", "path", "version", "sha256")}
                             for doc in profile_documents],
            },
            "channels": [{
                "name": "profile-e2e-wecom",
                "channel_type": "wecom",
                "settings": {
                    "bot_id": "bot-profile-e2e",
                    # v1.1.1 FIX-D9：白名单留空=允许所有人（覆盖 AUD-004 fail-closed）；
                    # 本用例验证 Profile 注入，仍显式登记被测用户（不依赖开放态）。
                    "allowed_users": ["ZhuJun"],
                    "write_approval_required": False,
                    "ack_message": "",
                    "require_mention": False,
                    "max_segment_chars": 1200,
                    "outbound_url": f"http://127.0.0.1:{sink.port}/out",
                },
            }],
        }
        store = RuntimeStateStore(tmp_path / "runtime")
        store.apply_config(version_id="v-e2e", version_no=1, sha256="0" * 64,
                           body=body, change_class="hot_reload")
        app = create_runtime_app(store=store, client=None,
                                 state_dir=str(tmp_path / "runtime"), enable_channels=True)
        manager = app.state.channel_manager
        assert manager is not None
        await manager.apply_config(store.effective_config())
        channel = manager.channels["profile-e2e-wecom"].channel

        result = await channel.handle(InboundMessage(
            msg_id="m-e2e-1", user_id="ZhuJun", chat_type="single",
            text="这笔发票能报吗？",
        ))
        assert result.status == "replied", result

        sent = [record for record in mock_llm.app.state.requests]
        assert sent, "mock-llm 没收到任何请求"
        messages = sent[-1]["body"]["messages"]
        assert messages[0]["role"] == "system", messages[:1]
        system_prompt = messages[0]["content"]
        assert SOUL_V1 in system_prompt, "SOUL 未注入模型请求"
        assert AGENTS_V1 in system_prompt
        assert SKILL_V1 in system_prompt
        assert "你当前使用 Strata 的 mock-small" in system_prompt
        assert f"endpoint http://127.0.0.1:{llm.port}/v1" in system_prompt
        # 顺序：SOUL → AGENTS → SKILL
        assert system_prompt.index(SOUL_V1) < system_prompt.index(AGENTS_V1) < system_prompt.index(SKILL_V1)

        # 配置收敛（新版本换人设）→ 下一条消息用新 profile，旧内容不残留
        mock_llm.app.state.requests = []
        new_soul = "# SOUL v2\n你是售后客服助手。\n"
        new_body = json.loads(json.dumps(body))
        new_body["profile"]["documents"][0] = {
            "kind": "SOUL", "path": "SOUL.md", "version": 2,
            "sha256": sha(new_soul), "body": new_soul,
        }
        store.apply_config(version_id="v-e2e-2", version_no=2, sha256="1" * 64,
                           body=new_body, change_class="hot_reload")
        await manager.apply_config(store.effective_config())
        second = await channel.handle(InboundMessage(
            msg_id="m-e2e-2", user_id="ZhuJun", chat_type="single", text="你好",
        ))
        assert second.status == "replied", second
        updated_prompt = mock_llm.app.state.requests[-1]["body"]["messages"][0]["content"]
        assert new_soul in updated_prompt
        assert SOUL_V1 not in updated_prompt
        assert "你当前使用 Strata 的 mock-small" in updated_prompt
        assert result.reply and second.reply, "通道必须把模型回复如实返回给用户"
    finally:
        await llm.stop()
        await sink.stop()
