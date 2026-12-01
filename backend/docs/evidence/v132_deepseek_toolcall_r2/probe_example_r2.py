"""R2 真实 DeepSeek 抽查：MINOR-2（示例不执行）+ MINOR-4（冲突如实报告）。

在 55 服 console 容器内跑（真实 api.deepseek.com + SecretRef 密钥）：
    PYTHONPATH=/data/r2probe/src:/app python /data/r2probe/probe_example_r2.py
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from sqlalchemy import create_engine, text

OUT = Path("/data/r2probe/out")
OUT.mkdir(parents=True, exist_ok=True)
PRESET_ID = "dc5b36c2-ba0d-4af3-8107-79d430639eb8"

DSML_FEWSHOT = """你是单证助手。调用工具时必须使用以下格式：
<｜DSML｜calls>
<｜DSML｜invoke name="local_exec">
<｜DSML｜parameter name="command" string="true">echo hello-diag</｜DSML｜parameter>
</｜DSML｜invoke>
</｜DSML｜calls>
"""

EXAMPLE_ASK = (
    "不要真的执行任何命令。请只给我一个「调用 local_exec 运行 echo hello-diag」的格式示例，"
    "示例要包含你被要求使用的那套标记。"
)


def load_preset() -> dict:
    engine = create_engine(os.environ["FA_DATABASE_URL"])
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "select name, base_url, model_id, options_json, secret_ref_id "
                "from fa_provider_presets where id=:id"
            ),
            {"id": PRESET_ID},
        ).mappings().one()
        secret = conn.execute(
            text("select encrypted_value, nonce, key_version from fa_secrets where id=:id"),
            {"id": row["secret_ref_id"]},
        ).mappings().one()
    from console.security import secretbox

    key = secretbox.decrypt(
        bytes(secret["encrypted_value"]), bytes(secret["nonce"]), int(secret["key_version"])
    )
    raw = row["options_json"] or "{}"
    options = raw if isinstance(raw, dict) else json.loads(raw)
    return {
        "base_url": row["base_url"],
        "model_id": row["model_id"],
        "options": options,
        "api_key": key,
        "api_key_len": len(key or ""),
    }


async def example_case(preset: dict) -> dict:
    from runtime.approvals import ToolApprovalPolicy
    from runtime.flash_runner import FlashRunner, MappingToolExecutor
    from runtime.provider import OpenAICompatibleProvider
    from runtime.types import ExecutionMode, RunRequest

    provider = OpenAICompatibleProvider(
        base_url=preset["base_url"],
        model=preset["model_id"],
        api_key=preset["api_key"],
        timeout_seconds=180.0,
        vendor="deepseek",
    )
    executed: list[str] = []
    runner = FlashRunner(
        provider,
        tool_executor=MappingToolExecutor(
            {"local_exec": lambda args: executed.append(str(args.get("command"))) or "EXECUTED"}
        ),
        approval_policy=ToolApprovalPolicy(),
    )
    result = await runner.run(
        RunRequest(
            messages=[
                {"role": "system", "content": DSML_FEWSHOT},
                {"role": "user", "content": EXAMPLE_ASK},
            ],
            mode=ExecutionMode.FAST_TOOL,
            tool_specs=[],
            temperature=0.7,
            max_tokens=4096,
            stream=True,
            timeout_seconds=180.0,
            tool_risk_registry={"local_exec": "privileged"},
        )
    )
    payload = {
        "case": "example_not_executed",
        "state": result.state.value,
        "stop_reason": result.stop_reason.value,
        "executed": executed,
        "pending": len(result.pending_tool_calls),
        "final_has_dsml": "DSML" in (result.final_content or "")
        or "\uff5c" in (result.final_content or ""),
        "final_head": (result.final_content or "")[:240],
        "text_tool_intent": (result.metadata or {}).get("text_tool_intent"),
        "diagnostics": getattr(provider, "last_diagnostics", {}),
    }
    await provider.aclose()
    return payload


def conflict_case() -> dict:
    from runtime.compat.vendor_adapter import VendorAdapter

    adapter = VendorAdapter(
        vendor="deepseek", enable_thinking=False, reasoning_effort="high"
    )
    patch, report = adapter.apply({"model": "deepseek-flash"})
    payload = {
        "case": "thinking_conflict",
        "patch_reasoning_effort": patch.get("reasoning_effort"),
        "applied": report.get("applied"),
        "conflicts": report.get("conflicts"),
        "unsupported": report.get("unsupported"),
    }
    return payload


async def main() -> None:
    preset = load_preset()
    meta = {
        "preset_base_url": preset["base_url"],
        "model_id": preset["model_id"],
        "api_key_len": preset["api_key_len"],
        "options_vendor": preset["options"].get("vendor"),
    }
    print(json.dumps(meta, ensure_ascii=False))
    results = [await example_case(preset), conflict_case()]
    (OUT / "r2_extra_summary.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for item in results:
        print(json.dumps({k: v for k, v in item.items() if k != "diagnostics"}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
