"""多模态上下文预算（审查 MAJOR-M3）：图片 token 估算纳入 ContextBudget 后才 fit_context。

审查证据：
- E6：``context_window=1024``（文本预算约 4KB）下推 2MiB PNG，模型实收**请求体
  2,797,742 字节**且未被裁剪 —— 图片在多模态注入时完全绕过预算；
- E7：``max_images=1`` 时只注入一张（这条行为本身是对的，本次保持）。

修复口径：
1. 图片 → token 估算（确定性、保守）作为 ``ContextBudget.media_tokens`` **固定占用**，
   历史窗口据此收缩，再 ``fit_context``；
2. 单请求图片**总字节**独立硬上限（``FA_VISION_MAX_TOTAL_BYTES``，默认 8MiB）；
3. 超限如实降级（跳过该张并在回执里说明），绝不把超限图片塞进请求。
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from runtime.context_budget import ContextBudget
from runtime.media_context import (
    ImagePlan,
    MediaAttachment,
    estimate_image_tokens,
    image_data_url,
    plan_image_injection,
    prepare_model_input,
)

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB"
    "AAG0Hz1HAAAAAElFTkSuQmCC"
)


def _image(name: str, size: int) -> MediaAttachment:
    return MediaAttachment(kind="image", path=f"media/dm_x/{name}", name=name,
                           mime="image/png", size=size)


# ---------------------------------------------------------------------------
# 1. token 估算
# ---------------------------------------------------------------------------
def test_estimate_image_tokens_is_monotonic_and_has_floor() -> None:
    assert estimate_image_tokens(0) == 85
    assert estimate_image_tokens(1) == 85
    small = estimate_image_tokens(64 * 1024)
    large = estimate_image_tokens(2 * 1024 * 1024)
    assert small < large
    assert large == 4096  # 2MiB / 512 = 4096 tokens（保守估算，见模块常量）


# ---------------------------------------------------------------------------
# 2. ContextBudget 把图片占用算进去
# ---------------------------------------------------------------------------
def test_context_budget_shrinks_history_for_images() -> None:
    base = ContextBudget.for_window(32768)
    with_images = ContextBudget.for_window(32768)
    with_images.media_tokens = 4096
    assert with_images.history_tokens == base.history_tokens - 4096
    payload = with_images.as_dict()
    assert payload["media_tokens"] == 4096
    assert payload["media_token_capacity"] >= 0


def test_context_budget_rejects_overflowing_media() -> None:
    budget = ContextBudget.for_window(4096)
    budget.media_tokens = budget.total_tokens  # 图片自己就撑满窗口
    with pytest.raises(ValueError):
        ContextBudget(
            total_tokens=budget.total_tokens,
            system_prompt_tokens=budget.system_prompt_tokens,
            tool_schema_tokens=budget.tool_schema_tokens,
            output_reserve=budget.output_reserve,
            media_tokens=budget.total_tokens,
        )


def test_media_token_capacity_is_zero_for_smallest_window() -> None:
    """4K 窗口下没有图片预算（固定项 + 最小历史已占满）→ 只能降级，不能硬塞。"""
    assert ContextBudget.for_window(4096).media_token_capacity == 0
    assert ContextBudget.for_window(32768).media_token_capacity > 0


# ---------------------------------------------------------------------------
# 3. 注入计划：四道闸逐条生效
# ---------------------------------------------------------------------------
def test_plan_skips_images_over_token_budget() -> None:
    images = [_image("a.png", 1024 * 1024), _image("b.png", 1024 * 1024)]
    plan = plan_image_injection(
        images, max_images=4, max_bytes=10 * 1024 * 1024,
        total_bytes=8 * 1024 * 1024, token_budget=1500,
    )
    # 1MiB ≈ 2048 tokens > 1500 → 一张都放不下
    assert plan.usable == []
    assert plan.skip_reason == "上下文预算不足"
    assert len(plan.skipped) == 2


def test_plan_skips_images_over_total_bytes_cap() -> None:
    images = [_image(f"{index}.png", 1024 * 1024) for index in range(4)]
    plan = plan_image_injection(
        images, max_images=10, max_bytes=10 * 1024 * 1024,
        total_bytes=2 * 1024 * 1024, token_budget=100_000,
    )
    assert len(plan.usable) == 2, plan.as_dict()
    assert plan.bytes_total <= 2 * 1024 * 1024
    assert plan.skip_reason == "单请求图片总字节上限"


def test_plan_respects_max_images_and_single_image_cap() -> None:
    images = [_image("ok.png", 1024), _image("huge.png", 5 * 1024 * 1024),
              _image("ok2.png", 1024)]
    plan = plan_image_injection(
        images, max_images=2, max_bytes=1024 * 1024,
        total_bytes=8 * 1024 * 1024, token_budget=10_000,
    )
    assert [item.name for item in plan.usable] == ["ok.png", "ok2.png"]
    assert [item.name for item in plan.skipped] == ["huge.png"]
    assert plan.skip_reason == "单张大小上限"


# ---------------------------------------------------------------------------
# 4. 分片 base64：与整块编码逐字符一致（含非 3 字节对齐的尾巴）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("size", [1, 2, 3, 4, 5, 64 * 1024 + 1, 200_000])
def test_image_data_url_matches_whole_file_encoding(tmp_path: Path, size: int) -> None:
    payload = (PNG_BYTES + bytes(range(256)) * 1000)[:size]
    assert len(payload) == size
    path = tmp_path / "img.bin"
    path.write_bytes(payload)
    expected = "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
    assert image_data_url(path, "image/png", chunk_size=7) == expected
    assert image_data_url(path, "image/png") == expected


# ---------------------------------------------------------------------------
# 5. prepare_model_input 按计划执行并如实回执
# ---------------------------------------------------------------------------
async def test_prepare_model_input_degrades_honestly_when_over_budget(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "media" / "dm_x").mkdir(parents=True)
    (workspace / "media" / "dm_x" / "big.png").write_bytes(PNG_BYTES + b"\x00" * 2048)
    attachments = [_image("big.png", 2048 + len(PNG_BYTES))]
    plan = ImagePlan(skipped=list(attachments), skip_reason="上下文预算不足", token_budget=0)
    outcome = await prepare_model_input(
        messages=[{"role": "user", "content": "看下这张图"}],
        attachments=attachments,
        errors=[],
        vision={"enabled": True, "mode": "native", "max_images": 4},
        workspace=workspace,
        plan=plan,
    )
    assert outcome.injected_images == 0
    assert "上下文预算" in outcome.receipt
    assert "已保存至工作区" in outcome.receipt
    content = outcome.messages[-1]["content"]
    assert isinstance(content, str), "预算不足时必须降级成文字，不得注入 image_url"
    assert "media/dm_x/big.png" in content
    assert outcome.plan_stats["skip_reason"] == "上下文预算不足"


async def test_prepare_model_input_injects_when_plan_allows(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "media" / "dm_x").mkdir(parents=True)
    (workspace / "media" / "dm_x" / "ok.png").write_bytes(PNG_BYTES)
    attachments = [_image("ok.png", len(PNG_BYTES))]
    plan = plan_image_injection(
        attachments, max_images=1, max_bytes=1024 * 1024,
        total_bytes=1024 * 1024, token_budget=1000,
    )
    outcome = await prepare_model_input(
        messages=[{"role": "user", "content": "看下这张图"}],
        attachments=attachments,
        errors=[],
        vision={"enabled": True, "mode": "native", "max_images": 4},
        workspace=workspace,
        plan=plan,
    )
    assert outcome.injected_images == 1
    content = outcome.messages[-1]["content"]
    assert isinstance(content, list)
    image_parts = [part for part in content if part.get("type") == "image_url"]
    assert image_parts[0]["image_url"]["url"].endswith(
        base64.b64encode(PNG_BYTES).decode("ascii")
    )
