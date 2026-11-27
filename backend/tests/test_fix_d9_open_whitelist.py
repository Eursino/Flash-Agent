"""v1.1.1 FIX-D9：企微通道用户白名单「留空 = 允许所有人」。

**人类裁决（2026-11-27，安全权衡已告知）明确覆盖 AUD-004/需求 §6.4 的 fail-closed 默认**：

* ``allowed_users`` 留空（含只有空白字符的条目）→ **放行所有入站用户**；
* 一旦登记用户 → **仅白名单内用户**可触发（命中放行 / 未命中静默忽略，0 回执 0 runner）；
* 其它闸门不变：``allowed_groups`` / ``require_mention`` 与用户白名单正交，开放态不绕过；
* 开放态可审计：首次入站打一条 ``OPEN_WHITELIST_WARNING``，Console 的
  ``channel.create`` / ``channel.update`` 审计 ``detail`` 带 ``whitelist_policy`` 快照。

基线 b81a007 的行为是「空白名单 = 未配置 → 拒绝全部入站 + 回执『通道未配置允许用户』」
（见 ``tests/test_wecom_channel.py`` 的历史注释），本文件即该语义被裁决撤销后的可执行口径。
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import runtime.channels.wecom as wecom_module
from runtime.channels.wecom import (
    InboundMessage,
    WeComChannel,
    WeComConfig,
)
from shared.protocols.channel_schema import apply_channel_defaults


def _config(**overrides) -> WeComConfig:
    base = dict(
        bot_id="bot-d9",
        runtime_id="rt-d9",
        name="d9-channel",
        allowed_users=[],
        allowed_groups=[],
        require_mention=False,
        ack_message="",
        max_segment_chars=1200,
        write_approval_required=True,
        dedupe_ttl_seconds=300,
    )
    base.update(overrides)
    return WeComConfig(**base)


def _msg(text: str = "你好", *, msg_id: str = "m-d9", chat_type: str = "single",
         user_id: str = "anyone", chat_id: str = "", mentions: bool = False) -> InboundMessage:
    return InboundMessage(
        msg_id=msg_id, user_id=user_id, chat_type=chat_type, chat_id=chat_id,
        text=text, mentions_bot=mentions,
    )


class _Recorder:
    def __init__(self, reply: str = "答复") -> None:
        self.calls: list[str] = []
        self.reply = reply

    async def __call__(self, session_key: str, text: str) -> str:
        self.calls.append(text)
        return self.reply


# ---------------------------------------------------------------------------
# 1) 证伪：基线 b81a007「空 = 拒所有」→ 修复后「空 = 放行」
# ---------------------------------------------------------------------------
async def test_empty_whitelist_allows_every_inbound_user(tmp_path) -> None:
    runner = _Recorder()
    channel = WeComChannel(_config(allowed_users=[]), runner=runner, state_dir=tmp_path)

    result = await channel.handle(_msg(msg_id="d9-allow-1", user_id="never-registered"))

    assert result.status == "replied", result
    assert result.reply == "答复"
    assert result.reason != "ALLOWED_USERS_UNCONFIGURED", (
        "「空白名单=未配置」的拒绝原因必须消失（人类裁决覆盖 AUD-004）"
    )
    assert runner.calls == ["你好"], "空白名单必须调用 runner（基线是 0 调用 + 拒绝回执）"


async def test_whitespace_entries_are_treated_as_empty(tmp_path) -> None:
    """只有空白字符的条目等于没登记用户 → 同样按「允许所有人」处理。"""
    runner = _Recorder()
    channel = WeComChannel(_config(allowed_users=["  ", "\t", ""]), runner=runner,
                           state_dir=tmp_path)

    result = await channel.handle(_msg(msg_id="d9-white-1", user_id="never-registered"))

    assert result.status == "replied"
    assert runner.calls == ["你好"]


# ---------------------------------------------------------------------------
# 2) 非空白名单语义保持：命中放行 / 未命中静默忽略
# ---------------------------------------------------------------------------
async def test_non_empty_whitelist_still_restricts_users(tmp_path) -> None:
    runner = _Recorder()
    channel = WeComChannel(_config(allowed_users=["zhangsan", "lisi"]), runner=runner,
                           state_dir=tmp_path)

    hit = await channel.handle(_msg(msg_id="d9-hit", user_id="lisi"))
    assert hit.status == "replied" and hit.reply == "答复"

    miss = await channel.handle(_msg(msg_id="d9-miss", user_id="stranger"))
    assert miss.status == "ignored"
    assert miss.reason == "USER_NOT_ALLOWED"
    assert miss.segments == [] and miss.reply == "", "未命中白名单不得回执/不得暴露白名单内容"

    assert runner.calls == ["你好"], "只有命中白名单的消息可以进 runner"


# ---------------------------------------------------------------------------
# 3) 其它闸门不变：群白名单 / require_mention 在开放态下依旧生效
# ---------------------------------------------------------------------------
async def test_group_gates_are_orthogonal_to_open_whitelist(tmp_path) -> None:
    runner = _Recorder()
    channel = WeComChannel(
        _config(allowed_users=[], allowed_groups=["group-ok"], require_mention=True),
        runner=runner, state_dir=tmp_path,
    )

    ok = await channel.handle(_msg(msg_id="d9-g1", chat_type="group",
                                   chat_id="group-ok", mentions=True))
    assert ok.status == "replied"

    wrong_group = await channel.handle(_msg(msg_id="d9-g2", chat_type="group",
                                            chat_id="group-other", mentions=True))
    assert wrong_group.status == "ignored" and wrong_group.reason == "GROUP_NOT_ALLOWED"

    no_mention = await channel.handle(_msg(msg_id="d9-g3", chat_type="group",
                                           chat_id="group-ok", mentions=False))
    assert no_mention.status == "ignored" and no_mention.reason == "MENTION_REQUIRED"

    assert runner.calls == ["你好"], "开放态下群聊仍只处理「白名单群 + 被 @」的消息"


# ---------------------------------------------------------------------------
# 4) 契约默认值：Runtime 适配器与 Console 契约同源（留空 = 允许所有人）
# ---------------------------------------------------------------------------
def test_contract_default_whitelist_is_empty_and_adapter_treats_it_as_open() -> None:
    settings = apply_channel_defaults("wecom", {"bot_id": "bot-d9"})
    assert settings["allowed_users"] == [], "契约默认必须仍是空列表（不预填任何 userid）"

    config = WeComConfig.from_settings(settings, runtime_id="rt-d9")
    channel = WeComChannel(config)
    allowed, reason = channel._allowed(_msg(user_id="never-registered"))
    assert allowed is True and reason == "", (
        "契约默认（allowed_users=[]）在 Runtime 侧必须是「放行」，不能是 fail-closed"
    )


# ---------------------------------------------------------------------------
# 5) 开放态可审计：一次性 WARNING；收紧后不再打
# ---------------------------------------------------------------------------
async def test_open_whitelist_warning_logged_once(tmp_path) -> None:
    runner = _Recorder()
    channel = WeComChannel(_config(allowed_users=[]), runner=runner, state_dir=tmp_path)

    with patch.object(wecom_module.logger, "warning") as warning:
        await channel.handle(_msg(msg_id="d9-warn-1", user_id="u1"))
        await channel.handle(_msg(msg_id="d9-warn-2", user_id="u2"))

    assert warning.call_count == 1, "开放态告警只打一次（避免每条入站刷屏）"
    template, channel_label = warning.call_args.args
    assert template == wecom_module.OPEN_WHITELIST_WARNING
    assert "覆盖 AUD-004" in template
    assert channel_label == "d9-channel"


async def test_restricted_whitelist_has_no_open_warning(tmp_path) -> None:
    runner = _Recorder()
    channel = WeComChannel(_config(allowed_users=["zhangsan"]), runner=runner,
                           state_dir=tmp_path)

    with patch.object(wecom_module.logger, "warning") as warning:
        await channel.handle(_msg(msg_id="d9-nowarn-1", user_id="zhangsan"))

    assert warning.call_count == 0


def test_console_whitelist_policy_snapshot() -> None:
    """Console 审计标注用的策略快照（留空 open_all / 非空 restricted）。"""
    from console.services.resource_service import channel_whitelist_policy

    assert channel_whitelist_policy({}) == {
        "whitelist_policy": "open_all", "allowed_users_count": 0,
    }
    assert channel_whitelist_policy({"allowed_users": ["  ", ""]}) == {
        "whitelist_policy": "open_all", "allowed_users_count": 0,
    }
    assert channel_whitelist_policy({"allowed_users": [" zhangsan ", "lisi"]}) == {
        "whitelist_policy": "restricted", "allowed_users_count": 2,
    }


# ---------------------------------------------------------------------------
# 6) Console 审计标注（效果级）：create/update 的 detail 记录策略变更
# ---------------------------------------------------------------------------
def test_channel_audit_records_whitelist_policy_change(client, admin_headers) -> None:
    created = client.post(
        "/api/v1/channels",
        json={
            "name": "d9-open-audit", "channel_type": "wecom",
            "settings": {"bot_id": "bot-d9-open-audit", "allowed_users": []},
        },
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    channel_id = created.json()["data"]["id"]

    create_events = client.get(
        "/api/v1/audit-events?action=channel.create", headers=admin_headers
    ).json()["items"]
    create_row = next(e for e in create_events if e["target_id"] == channel_id)
    assert create_row["detail"]["whitelist_policy"] == {
        "whitelist_policy": "open_all", "allowed_users_count": 0,
    }, "创建时留空白名单必须在审计里标注为「对所有人开放」（覆盖 AUD-004 fail-closed）"

    patched = client.patch(
        f"/api/v1/channels/{channel_id}",
        json={"settings": {"bot_id": "bot-d9-open-audit", "allowed_users": ["zhangsan"]}},
        headers=admin_headers,
    )
    assert patched.status_code == 200, patched.text

    update_events = client.get(
        "/api/v1/audit-events?action=channel.update", headers=admin_headers
    ).json()["items"]
    update_row = next(e for e in update_events if e["target_id"] == channel_id)
    assert update_row["detail"]["whitelist_policy_before"] == {
        "whitelist_policy": "open_all", "allowed_users_count": 0,
    }
    assert update_row["detail"]["whitelist_policy_after"] == {
        "whitelist_policy": "restricted", "allowed_users_count": 1,
    }, "从「允许所有人」收紧到白名单必须在审计里留下前后快照"
