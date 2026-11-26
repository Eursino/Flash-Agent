"""FIX-J3-P1 回归：企微入站「热加载后不处理」的根因与修复（真实协议级链路）。

缺陷报告（v1.1 旅程 J3-3 / 测试报告 §4 P1-1）称：r6-rt-a 经配置发布/灰度 apply
（``change_class=hot_reload``）后注入 3 条 text，通道状态 ``inbound_types={text:3}``
但 ``inbound_handled=0``、无审批/回执，判定「热加载后入站不再处理」。

现场取证（192.168.112.55 / fa-runtime-r6a）证伪了「不处理」：

1. 协议级 Mock 网关有 3 条回包记录（``msgid=v11j-text-001/002/003``）—— Runtime
   逐条处理并逐条回包；
2. 运行时 ``/data/config.json.history``：07:17/07:18 两次 apply 都是 ``hot_reload``
   且**有效配置 sha 相同**（``e118792f…``，第二次 literally 无变化），本次窗口根本
   没有 channels 变更被下发（真实 channels 变更会被判 ``component_restart``）；
3. ``inbound_handled`` 旧口径统计的是 ``run_once()`` 本轮返回帧数 —— 长连接存活时
   ``run_once`` 一直阻塞在收发循环里，只有断线/被踢才返回，因此健康连接下恒为 0；
4. ``docker logs`` 里只有 ``GET /health``：uvicorn 只配置自己的 logger，root 没有
   handler，``flashagent.*`` 的 INFO 被 lastResort（WARNING）静默丢弃。

本用例把「入站计数如实增长 + apply 后入站仍被处理 + 入站→审批→执行链」钉成回归：

- ``inbound_handled`` 按**已处理消息数**增长（不断线也增长），重连后不重复计数；
- ``hot_reload`` apply（通道段未变）复用 worker，入站继续处理；
- 通道设置真变更时 worker 重建且入站继续处理（``component_restart`` 语义）；
- 通道段变更必须分类为 ``component_restart``，其余段（profile/runner…）仍是
  ``hot_reload``（R6-P2-2 口径）；
- 入站 → 挂起审批 → 批准 → 执行 → 回执全链在长连接上跑通；
- 部署面（镜像 ENV / compose）必须打开应用日志级别，否则「没日志」还会被误读成
  「没处理」。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from runtime.channels.manager import ChannelManager
from runtime.config_store import RuntimeStateStore
from shared.protocols.config_merge import (
    CHANGE_COMPONENT_RESTART,
    CHANGE_HOT_RELOAD,
    classify_config_change,
)
from tests.test_wecom_runtime_wiring import (
    MockWeComServer,
    channel_config,
    wait_for,
    wecom_server,  # noqa: F401 - pytest fixture 复用（真实 WS 协议级 Mock）
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def make_manager(
    tmp_path: Path,
    *,
    runner=None,
    approval_runner=None,
) -> ChannelManager:
    return ChannelManager(
        runtime_id="rt-wecom",
        store=RuntimeStateStore(tmp_path / "rt"),
        state_dir=tmp_path / "channels",
        runner=runner,
        approval_runner=approval_runner,
        environ={},
    )


def _outbound_texts(records: list[dict[str, Any]]) -> str:
    """把 Mock 网关注册的主动发送内容拼成文本（``aibot_send_msg`` 用 markdown 体）。"""
    parts: list[str] = []
    for item in records:
        markdown = (item.get("body") or {}).get("markdown") or {}
        parts.append(str(markdown.get("content") or item.get("text") or ""))
    return "".join(parts)


# ---------------------------------------------------------------------------
# 1. inbound_handled 必须是「已处理消息数」，而不是「本轮收发循环返回的帧数」
# ---------------------------------------------------------------------------
async def test_inbound_handled_counts_messages_while_long_connection_stays_up(
    tmp_path: Path, wecom_server: MockWeComServer
) -> None:
    """健康长连接下逐条入站 → 计数逐条增长（旧实现恒为 0，即 P1 的误判来源）。"""
    seen: list[str] = []

    async def runner(session_key: str, text: str) -> str:
        seen.append(text)
        return "收到"

    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(channel_config(long_connection_url=wecom_server.ws_url))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="长连接建立")
        assert manager.state("wecom-main")["inbound_handled"] == 0

        for index in range(3):
            wecom_server.push(
                text=f"请生成今日日报 #{index}", user_id="zhangsan",
                msg_id=f"j3p1-count-{index}",
            )
        await wait_for(
            lambda: all(wecom_server.replies_for(f"j3p1-count-{i}") for i in range(3)),
            label="三条入站逐条回包",
        )
        state = manager.state("wecom-main")
        assert seen == [f"请生成今日日报 #{i}" for i in range(3)]
        # 关键断言：连接一直没断（``run_once`` 从未返回），计数也必须如实为 3。
        assert state["inbound_handled"] == 3, state
        assert state["inbound_types"] == {"text": 3}
        assert state["connected"] is True

        # 断线重连后计数不重复累加，新入站继续增长（旧实现会在 run_once 返回时再 +3）
        wecom_server.drop()
        await wait_for(lambda: manager.state("wecom-main")["reconnects"] >= 1, label="重连")
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="重连成功")
        assert manager.state("wecom-main")["inbound_handled"] == 3

        wecom_server.push(text="重连后的一条", user_id="zhangsan", msg_id="j3p1-count-3")
        await wait_for(lambda: wecom_server.replies_for("j3p1-count-3"), label="重连后回包")
        assert manager.state("wecom-main")["inbound_handled"] == 4
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 2. hot_reload apply（通道段未变）不得中断入站处理
# ---------------------------------------------------------------------------
async def test_hot_reload_apply_keeps_worker_and_keeps_processing_inbound(
    tmp_path: Path, wecom_server: MockWeComServer
) -> None:
    """对齐 r6-rt-a 现场：配置 apply 后 ``channel_manager.apply_config(body)`` 会再跑一遍。

    通道段未变 → worker 按设计复用（不重建），且入站继续被处理、计数继续增长。
    """
    async def runner(session_key: str, text: str) -> str:
        return "收到"

    config = channel_config(long_connection_url=wecom_server.ws_url)
    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(config)
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="长连接建立")
        started_at = manager.state("wecom-main")["started_at"]
        record_before = manager._record("wecom-main")  # noqa: SLF001 - 仅取引用做断言
        assert record_before is not None
        config_before = record_before.config

        wecom_server.push(text="apply 前", user_id="zhangsan", msg_id="j3p1-hot-1")
        await wait_for(lambda: wecom_server.replies_for("j3p1-hot-1"), label="apply 前回包")

        # 配置应用成功后 control_client 一定会再收敛一次通道（hot_reload 也一样）
        await manager.apply_config(config)
        state = manager.state("wecom-main")
        assert state["started_at"] == started_at, "通道段未变不应重建 worker"
        record_after = manager._record("wecom-main")  # noqa: SLF001
        assert record_after is not None and record_after.config is config_before
        assert state["connected"] is True
        assert state["inbound_handled"] == 1

        wecom_server.push(text="apply 后", user_id="zhangsan", msg_id="j3p1-hot-2")
        replies = await wait_for(
            lambda: wecom_server.replies_for("j3p1-hot-2"), label="apply 后回包"
        )
        assert "".join(item["text"] for item in replies) == "收到"
        assert manager.state("wecom-main")["inbound_handled"] == 2
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 3. 通道设置真变更 → worker 重建（component_restart 语义）且入站继续处理
# ---------------------------------------------------------------------------
async def test_channel_settings_change_rebuilds_worker_and_keeps_processing(
    tmp_path: Path, wecom_server: MockWeComServer
) -> None:
    async def runner(session_key: str, text: str) -> str:
        return "收到"

    manager = make_manager(tmp_path, runner=runner)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, max_segment_chars=120,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="长连接建立")
        first = manager.state("wecom-main")

        # 真实通道设置变更（不是无变化重放）
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, max_segment_chars=240,
        ))
        await wait_for(
            lambda: manager.state("wecom-main")["started_at"] != first["started_at"],
            label="worker 重建",
        )
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="重建后重连")
        rebuilt = manager.state("wecom-main")
        rebuilt_record = manager._record("wecom-main")  # noqa: SLF001
        assert rebuilt_record is not None
        assert rebuilt_record.config.max_segment_chars == 240
        assert rebuilt["inbound_handled"] == 0, "重建后的 worker 计数从 0 开始（新连接）"

        wecom_server.push(text="重建后的一条", user_id="zhangsan", msg_id="j3p1-rebuild-1")
        await wait_for(lambda: wecom_server.replies_for("j3p1-rebuild-1"), label="重建后回包")
        assert manager.state("wecom-main")["inbound_handled"] == 1
    finally:
        await manager.aclose()


def test_channels_change_classified_component_restart_other_sections_hot_reload() -> None:
    """R6-P2-2 口径 + 真实通道变更：channels 段变更必须判 ``component_restart``。

    P1 报告里「channels 变更按 hot_reload 下发」的假设在分类层就不成立：命中
    ``_COMPONENT_RESTART_PREFIXES`` 的路径一律升到 component_restart；而 07:17/07:18
    的两次 apply 只有 profile/runner 变化（有效 sha 相同），才判 hot_reload。
    """
    base: dict[str, Any] = {
        "schema_version": "1.0",
        "runner": {"mode": "fast_tool", "max_model_calls": 2, "max_tool_rounds": 1},
        "provider": {"base_url": "http://mock-llm:8090/v1", "model": "mock-small"},
        "channels": [{
            "name": "r6-wecom-mock", "channel_type": "wecom", "enabled": True,
            "settings": {"bot_id": "r6-mock-bot", "max_segment_chars": 1200},
        }],
    }
    channel_changed = json.loads(json.dumps(base))
    channel_changed["channels"][0]["settings"]["max_segment_chars"] = 240
    classified = classify_config_change(base, channel_changed)
    assert classified.change_class == CHANGE_COMPONENT_RESTART
    assert "channels" in classified.changed_paths
    assert any("需要重启组件" in reason for reason in classified.reasons)

    # 通道段没变、只有 profile/runner 变 → 仍可热加载（r6-rt-a 07:17/07:18 的实际形态）
    profile_changed = json.loads(json.dumps(base))
    profile_changed["runner"]["max_model_calls"] = 3
    profile_changed["profile"] = {"documents": [{"kind": "SOUL", "body": "# v11"}]}
    assert classify_config_change(base, profile_changed).change_class == CHANGE_HOT_RELOAD


# ---------------------------------------------------------------------------
# 4. 入站 → 挂起审批 → 批准 → 执行 → 回执（长连接全链）
# ---------------------------------------------------------------------------
async def test_inbound_to_approval_to_execution_chain_over_long_connection(
    tmp_path: Path, wecom_server: MockWeComServer
) -> None:
    """J3-3 的验收链：审批由工具风险级驱动，批准后按原调用重放并回执。"""
    calls: list[dict[str, Any]] = []

    async def approval_runner(session_key: str, text: str, context) -> dict[str, Any]:
        calls.append({
            "text": text,
            "approved_calls": [dict(item) for item in context.approved_tool_calls],
        })
        if context.approved_tool_calls:
            return {
                "succeeded": True,
                "final_content": "日报已生成：今日 3 项任务全部完成",
                "tool_results": [{
                    "call_id": "call-j3p1-1", "name": "local_exec", "is_error": False,
                    "content": "OK",
                }],
            }
        return {
            "succeeded": True,
            "final_content": "",
            "approval_required": True,
            "pending_tool_calls": [{
                "name": "local_exec",
                "call_id": "call-j3p1-1",
                "arguments": {"command": "python3 skills/v11-journey-daily/scripts/report.py",
                              "workdir": "skills", "timeout": 10},
            }],
        }

    manager = make_manager(tmp_path, approval_runner=approval_runner)
    try:
        await manager.apply_config(channel_config(
            long_connection_url=wecom_server.ws_url, write_approval_required=True,
        ))
        await wait_for(lambda: manager.state("wecom-main")["connected"], label="长连接建立")
        wecom_server.push(text="请生成今日日报", user_id="zhangsan", msg_id="j3p1-chain-1")

        replies = await wait_for(
            lambda: wecom_server.replies_for("j3p1-chain-1"), label="挂起审批回执"
        )
        notice = "".join(item["text"] for item in replies)
        assert "approval_id=" in notice and "local_exec" in notice
        matched = re.search(r"approval_id=([0-9a-f-]{36})", notice)
        assert matched is not None, notice
        approval_id = matched.group(1)
        assert calls and calls[0]["approved_calls"] == [], "挂起阶段不得执行工具"

        pending = manager.approvals("wecom-main")["pending"]
        assert [item["id"] for item in pending] == [approval_id]
        assert manager.state("wecom-main")["inbound_handled"] == 1

        decided = await manager.approve(
            "wecom-main", approval_id=approval_id, approved=True, decided_by="admin",
        )
        assert decided["ok"] is True, decided
        assert decided["result"]["status"] == "executed", decided
        assert calls[1]["approved_calls"], "批准后必须按原工具调用重放"
        assert calls[1]["approved_calls"][0]["name"] == "local_exec"
        delivery = decided["result"]["delivery"]
        assert delivery["ok"] is True, delivery
        assert "日报已生成" in _outbound_texts(wecom_server.outbound_records())
        assert wecom_server.state()["rejected"] == []
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 5. 部署面：应用日志级别必须真的打开（否则「没日志」= 「没处理」的误判会复发）
# ---------------------------------------------------------------------------
def test_images_and_compose_enable_app_log_level() -> None:
    runtime_dockerfile = (REPO_ROOT / "deploy" / "Dockerfile.runtime").read_text(encoding="utf-8")
    console_dockerfile = (REPO_ROOT / "deploy" / "Dockerfile.console").read_text(encoding="utf-8")
    node_dockerfile = (REPO_ROOT / "deploy" / "Dockerfile.node").read_text(encoding="utf-8")
    compose = (REPO_ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    for name, text in (("Dockerfile.runtime", runtime_dockerfile),
                       ("Dockerfile.console", console_dockerfile),
                       ("Dockerfile.node", node_dockerfile)):
        assert "FA_LOG_LEVEL=INFO" in text, f"{name} 缺少应用日志级别默认值"
    assert compose.count("FA_LOG_LEVEL:") >= 3, compose


def _run_logging_probe(env_extra: dict[str, str], *, calls: int = 1) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key != "FA_LOG_LEVEL"}
    env.update(env_extra)
    script = (
        "import logging\n"
        "from shared.logging_setup import configure_logging\n"
        f"for _ in range({calls}):\n"
        "    configure_logging('runtime')\n"
        "log = logging.getLogger('flashagent.runtime.channels')\n"
        "log.info('j3p1-info-probe')\n"
        "log.warning('j3p1-warning-probe')\n"
    )
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=60,
    )


def test_configure_logging_makes_flashagent_info_visible_when_deployed() -> None:
    """部署环境（FA_LOG_LEVEL 存在）时 INFO 必须进 stderr，且带级别/logger 名。"""
    completed = _run_logging_probe({"FA_LOG_LEVEL": "INFO"}, calls=2)  # 幂等：调两次
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr.count("j3p1-info-probe") == 1, completed.stderr
    info_lines = [line for line in completed.stderr.splitlines() if "j3p1-info-probe" in line]
    assert len(info_lines) == 1
    assert "INFO" in info_lines[0]
    assert "flashagent.runtime.channels" in info_lines[0]
    assert "j3p1-warning-probe" in completed.stderr


def test_configure_logging_is_noop_without_fa_log_level() -> None:
    """测试/本地未设置 FA_LOG_LEVEL：不动 root handler，也不让 INFO 冒出来。"""
    completed = _run_logging_probe({})
    assert completed.returncode == 0, completed.stderr
    assert "j3p1-info-probe" not in completed.stderr, completed.stderr
