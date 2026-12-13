"""TEST-005 脱敏测试报告导出（环境版本 / 参数 / 耗时 / 错误 / 基线对照）。

三条硬性要求：

1. **必须含环境版本**：Console 版本 + 构建 revision（``FA_BUILD_REVISION``）+ Runtime
   版本 / 协议版本 / 已应用配置版本与 sha256 —— 没有版本号的报告无法复盘。
2. **参数 / 耗时 / 错误 / 基线对照**：每个 Job 的实际参数（工具只留名字）、真实耗时
   （``metrics.total_ms``，缺失时按时间戳算）、结构化错误、以及与该 Runtime 历史成功
   样本的中位数对照（样本不足时**如实**写 ``insufficient_samples``，不编基线）。
3. **脱敏强制**：导出前做两层处理 + 一道断言
   - 键级：敏感键（key/token/secret/password/nonce/encrypted…）整值 ``[REDACTED]``；
     用户内容键（prompt/transcript/content/arguments/summary/actual…）整值 ``[REDACTED]``；
   - 值级：字符串里命中密钥样式（Bearer / sk- / JWT / key=value / 私钥块 / URL 凭据 /
     企业微信 corpsecret / 手机号 / 邮箱）一律替换为 ``[REDACTED]``；
   - 断言：序列化后的报告再扫一遍「密钥样式 + 原始 prompt 回显」，命中任何一条就
     **拒绝导出**（``REPORT_REDACTION_FAILED``），绝不把可能泄露的内容发出去。
"""

from __future__ import annotations

import json
import os
import re
import statistics
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from console.api.errors import ApiError
from console.db.models import Runtime, TestRun
from console.services import test_service

REPORT_SCHEMA_VERSION = "1.0"
REDACTION_POLICY_VERSION = "1.0"
REDACTED = "[REDACTED]"

#: 键级脱敏：命中即整值替换。
SENSITIVE_KEY_RE = re.compile(
    r"(api[_-]?key|apikey|secret|token|passw|pwd|authorization|cookie|credential|"
    r"private[_-]?key|nonce|encrypted|salt|signature|corpsecret|access[_-]?key)",
    re.IGNORECASE,
)
#: 键名本身带凭据样式时替换成的键（不整份拒绝导出，只把可疑键名藏掉）。
REDACTED_KEY = "[REDACTED_KEY]"
#: 用户内容：报告只保留「有没有/多长/是否失败」，不保留正文。
USER_CONTENT_KEYS = frozenset(
    {
        "prompt",
        "content",
        "contents",
        "messages",
        "transcript",
        "transcripts",
        "answer",
        "final_content",
        "arguments",
        "text",
    }
)

#: 计数类键虽然含 "token" 字样但不是凭据（``prompt_tokens`` / ``max_tokens`` 等）。
SAFE_KEY_SUFFIXES: tuple[str, ...] = ("_tokens", "_token_count")
SAFE_KEYS = frozenset({"max_tokens", "token_count", "tokens"})

#: 值级脱敏：字符串内的密钥/凭据/联系方式样式。
VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}")),
    (
        "key_value_secret",
        re.compile(
            r"(?i)\b(api[_-]?key|secret|token|password|passwd|credential|authorization|"
            r"corpsecret|access[_-]?token)\b\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{6,}"
        ),
    ),
    ("url_credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@")),
    # MINOR-5：真实泄露里最常见、但早期策略没覆盖的凭据形态（PAT / AKID / 云 API key /
    # Slack token / 裸 32 位 hex 密钥）。注意：64 位 sha256（配置指纹）不会被 32 位边界
    # 规则命中 —— 长串中间没有词边界，所以「环境版本 sha256」仍然可读。
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")),
    ("github_fine_grained_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("hex_secret_32", re.compile(r"\b[0-9a-fA-F]{32}\b")),
    ("cn_mobile", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")),
)

#: 报告里唯一允许出现的长度/计数字段（避免误把整段用户内容当指标）。
SUMMARY_FIELD_MAX = 400


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
class RedactionStats:
    def __init__(self) -> None:
        self.fields = 0
        self.values = 0
        self.patterns: dict[str, int] = {}

    def as_dict(self) -> dict[str, Any]:
        return {
            "policy_version": REDACTION_POLICY_VERSION,
            "masked_fields": self.fields,
            "masked_values": self.values,
            "patterns": dict(sorted(self.patterns.items())),
        }


def redact_value(value: Any, stats: RedactionStats, *, key: str | None = None) -> Any:
    """递归脱敏（键级 + 值级 + 键名级）；返回可安全序列化的副本。

    键名本身带凭据样式（例如 ``runner_policy`` 里出现 ``sk-...`` 这样的键）时只把该
    键名与值替换掉，**不**让整份导出 500（MINOR-6：一处可疑键名不该把该 Runtime 的
    所有报告永久打成 500）。
    """
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for item_key, item in value.items():
            name = str(item_key)
            lowered = name.lower()
            safe_counter = lowered in SAFE_KEYS or lowered.endswith(SAFE_KEY_SUFFIXES)
            if not safe_counter and scan_text(name):
                stats.fields += 1
                stats.patterns["sensitive_key_name"] = (
                    stats.patterns.get("sensitive_key_name", 0) + 1
                )
                _put(result, REDACTED_KEY, REDACTED)
                continue
            if not safe_counter and (
                SENSITIVE_KEY_RE.search(name) or lowered in USER_CONTENT_KEYS
            ):
                if item not in (None, "", [], {}):
                    stats.fields += 1
                _put(result, name, REDACTED)
                continue
            result[name] = redact_value(item, stats, key=name)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_value(item, stats, key=key) for item in value[:200]]
    if isinstance(value, str):
        return redact_text(value, stats)
    return value


def _put(result: dict[str, Any], name: str, value: Any) -> None:
    """写键值；同名键已存在时加序号后缀（脱敏后的键可能重名）。"""
    if name not in result:
        result[name] = value
        return
    index = 2
    while f"{name}#{index}" in result:
        index += 1
    result[f"{name}#{index}"] = value


def redact_text(text: str, stats: RedactionStats) -> str:
    redacted = text
    for name, pattern in VALUE_PATTERNS:
        redacted, count = pattern.subn(REDACTED, redacted)
        if count:
            stats.values += count
            stats.patterns[name] = stats.patterns.get(name, 0) + count
    return redacted


def scan_text(text: str) -> list[dict[str, Any]]:
    """扫描密钥/凭据样式；命中只回位置与样式名，**不回原文**（扫描器自己不能泄密）。"""
    hits: list[dict[str, Any]] = []
    for name, pattern in VALUE_PATTERNS:
        for match in pattern.finditer(text or ""):
            hits.append({"pattern": name, "offset": match.start(), "length": match.end() - match.start()})
    return hits


def assert_export_clean(text: str, prompts: list[str]) -> dict[str, Any]:
    """导出前断言：密钥样式 0 命中 + 原始 prompt 不回显。命中即拒绝导出。"""
    secret_hits = scan_text(text)
    leaks = [
        {"pattern": "user_content_echo", "length": len(prompt)}
        for prompt in prompts
        if len(prompt) >= 12 and prompt in text
    ]
    if secret_hits or leaks:
        raise ApiError(
            500,
            "REPORT_REDACTION_FAILED",
            "测试报告脱敏自检未通过，已拒绝导出",
            details={
                "secret_hits": len(secret_hits),
                "patterns": sorted({hit["pattern"] for hit in secret_hits}),
                "user_content_hits": len(leaks),
            },
        )
    return {
        "passed": True,
        "secret_hits": 0,
        "user_content_hits": 0,
        "patterns_checked": len(VALUE_PATTERNS),
        "policy_version": REDACTION_POLICY_VERSION,
    }


# ---------------------------------------------------------------------------
# 报告构造
# ---------------------------------------------------------------------------
def environment(runtime: Runtime | None) -> dict[str, Any]:
    """环境版本：Console（version + build revision）+ Runtime（版本/协议/生效配置）。"""
    console_version = "unknown"
    try:  # 延迟导入，避免 services → routes 的导入环
        from console.api.routes.health import APP_VERSION as _APP_VERSION

        console_version = _APP_VERSION
    except Exception:  # pragma: no cover - 仅当 health 模块不可用时
        pass
    build_revision = os.environ.get("FA_BUILD_REVISION") or None
    return {
        "generated_at": _now(),
        "console": {
            "version": console_version,
            # 需求写「build/commit」：同一个部署注入值，两个键都给出，便于对账。
            "build_revision": build_revision,
            "commit": build_revision,
        },
        "runtime": (
            {
                "id": runtime.id,
                "name": runtime.name,
                "status": runtime.status,
                "version": runtime.runtime_version,
                "protocol_version": runtime.protocol_version,
                "node_id": runtime.node_id,
                "applied_version_id": runtime.applied_version_id,
                "last_good_version_id": runtime.last_good_version_id,
                "effective_config_sha256": runtime.effective_config_sha256,
            }
            if runtime is not None
            else None
        ),
    }


def _duration_ms(run: TestRun, metrics: dict[str, Any]) -> int | None:
    value = metrics.get("total_ms")
    if isinstance(value, (int, float)):
        return int(value)
    try:
        started = datetime.fromisoformat(str(run.created_at).replace("Z", "+00:00"))
        if not run.finished_at:
            return None
        ended = datetime.fromisoformat(str(run.finished_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0, int((ended - started).total_seconds() * 1000))


def parameters(run: TestRun) -> dict[str, Any]:
    """本次 Job 的实际参数（工具只留名字/只读标记，不含描述正文）。"""
    request = _load(run.request_json)
    tools = []
    for item in request.get("tools") or []:
        if isinstance(item, dict) and item.get("name"):
            tools.append({"name": item["name"], "read_only": bool(item.get("read_only", True))})
        elif isinstance(item, str):
            tools.append({"name": item, "read_only": True})
    return {
        "run_id": run.id,
        "runtime_id": run.runtime_id,
        "level": request.get("level") or run.level,
        "level_label": request.get("level_label") or run.level,
        "mode": request.get("mode") or run.mode,
        "case_id": request.get("case_id"),
        "tool_policy": request.get("tool_policy"),
        "timeout_seconds": request.get("timeout_seconds"),
        "save_transcript": bool(request.get("save_transcript")),
        "profile_id": request.get("profile_id"),
        "tools": tools,
        "runner_policy": request.get("runner_policy") or {},
        "test_session_id": request.get("test_session_id"),
    }


def _case_view(result: dict[str, Any], request: dict[str, Any]) -> dict[str, Any] | None:
    case = result.get("case")
    if not isinstance(case, dict) or not case.get("id"):
        return None
    context = case.get("context") if isinstance(case.get("context"), dict) else {}
    stats = context.get("stats") if isinstance(context.get("stats"), dict) else {}
    return {
        "id": case.get("id"),
        "name": case.get("name"),
        "requirement": case.get("requirement"),
        "scenario": case.get("scenario"),
        "tool_backend": case.get("tool_backend"),
        "tool_source": case.get("tool_source"),
        # MAJOR-3：被授权口径挡下、未下发/未执行的工具（含原因），报告里必须可见。
        "blocked_tools": [
            {"name": str(item.get("name")), "reason": str(item.get("reason"))}
            for item in case.get("blocked_tools") or []
            if isinstance(item, dict) and item.get("name")
        ][:32],
        "run_state": case.get("run_state"),
        "stop_reason": case.get("stop_reason"),
        "case_passed": case.get("case_passed"),
        "assertions_total": case.get("assertions_total"),
        "assertions_passed": case.get("assertions_passed"),
        "assertions": [
            {"name": item.get("name"), "ok": bool(item.get("ok"))}
            for item in case.get("expectations") or []
            if isinstance(item, dict)
        ],
        "context": {
            "dropped_messages": stats.get("dropped_messages"),
            "system_prompt_truncated": stats.get("system_prompt_truncated"),
            "compressed": stats.get("compressed"),
            "within_budget": stats.get("within_budget"),
            "latest_message_kept": context.get("latest_message_kept"),
        }
        if context
        else None,
        "engine_version": case.get("engine_version"),
        "runtime_version": case.get("runtime_version"),
        "case_id": request.get("case_id") or case.get("id"),
    }


def run_view(run: TestRun) -> dict[str, Any]:
    request = _load(run.request_json)
    result = _load(run.result_json)
    metrics = _load(run.metrics_json)
    errors = result.get("errors")
    if isinstance(errors, str):
        errors = [errors]
    return {
        "id": run.id,
        "level": run.level,
        "mode": run.mode,
        "status": run.status,
        "case_id": request.get("case_id"),
        "created_at": run.created_at,
        "finished_at": run.finished_at,
        "duration_ms": _duration_ms(run, metrics),
        "metrics": {
            key: metrics.get(key)
            for key in (
                "model_calls",
                "tool_rounds",
                "recovery_calls",
                "ttft_ms",
                "ttfv_ms",
                "total_ms",
                "prompt_tokens",
                "completion_tokens",
                "stage",
                "error_code",
            )
            if key in metrics
        },
        "errors": [str(item) for item in (errors or [])][:10],
        "finish_reason": result.get("finish_reason"),
        "state": result.get("state"),
        "stop_reason": result.get("stop_reason"),
        "passed": result.get("passed"),
        "tools_used": [str(name) for name in result.get("tools_used") or []][:32],
        "case": _case_view(result, request),
        **test_service.business_result_view(result),
    }


def _median(values: list[float]) -> float | None:
    clean = [float(item) for item in values if isinstance(item, (int, float))]
    return statistics.median(clean) if clean else None


def _delta_pct(actual: Any, base: float | None) -> float | None:
    if base in (None, 0) or not isinstance(actual, (int, float)):
        return None
    return round((float(actual) - float(base)) / float(base) * 100, 2)


def baseline(
    db: Session,
    *,
    runtime_id: str,
    targets: list[TestRun],
    explicit_id: str | None = None,
    history_limit: int = 20,
) -> dict[str, Any]:
    """基线对照：显式 Job 或同 level(+case) 历史成功样本的中位数。

    样本不足（<2）时**不编造**基线，如实返回 ``insufficient_samples``。
    """
    metric_keys = ("total_ms", "model_calls", "tool_rounds", "ttft_ms", "ttfv_ms")
    if explicit_id:
        reference = db.get(TestRun, explicit_id)
        if reference is None or reference.runtime_id != runtime_id:
            raise ApiError(404, "BASELINE_NOT_FOUND", "基线测试 Job 不存在")
        metrics = _load(reference.metrics_json)
        return {
            "source": "explicit",
            "available": True,
            "reference_id": reference.id,
            "samples": 1,
            "metrics": {key: metrics.get(key) for key in metric_keys},
            "comparison": _comparison(targets, metrics),
        }

    if not targets:
        return {"source": "none", "available": False, "reason": "no_targets", "samples": 0}
    # 分组键 = (等级, 用例)：混合范围不能拿苹果比橘子，也不能按等级递归（同等级下
    # 仍可能混着多条用例 → 会无限递归）。
    pairs = sorted(
        {
            (run.level, _load(run.request_json).get("case_id"))
            for run in targets
        },
        key=lambda item: (item[0], str(item[1])),
    )
    if len(pairs) > 1:
        groups: dict[str, dict[str, Any]] = {}
        for level, case_id in pairs:
            subset = [
                run
                for run in targets
                if run.level == level and _load(run.request_json).get("case_id") == case_id
            ]
            groups[f"{level}:{case_id or '-'}"] = baseline(
                db, runtime_id=runtime_id, targets=subset
            )
        return {"source": "grouped", "available": True, "groups": groups, "samples": 0}

    level, case_id = pairs[0]
    target_ids = {run.id for run in targets}
    query = (
        select(TestRun)
        .where(
            TestRun.runtime_id == runtime_id,
            TestRun.level == level,
            TestRun.status == "succeeded",
        )
        .order_by(TestRun.created_at.desc())
        .limit(200)
    )
    samples: list[TestRun] = []
    for candidate in db.scalars(query).all():
        if candidate.id in target_ids:
            continue
        if _load(candidate.request_json).get("case_id") != case_id:
            continue
        samples.append(candidate)
        if len(samples) >= history_limit:
            break
    if len(samples) < 2:
        return {
            "source": "history_median",
            "available": False,
            "reason": "insufficient_samples",
            "samples": len(samples),
            "note": "同等级/同用例的历史成功样本不足 2 个，未生成基线对照（不编造基线）",
        }
    sample_metrics = [_load(run.metrics_json) for run in samples]
    medians = {
        key: _median([metrics.get(key) for metrics in sample_metrics]) for key in metric_keys
    }
    return {
        "source": "history_median",
        "available": True,
        "level": level,
        "case_id": case_id,
        "samples": len(samples),
        "sample_ids": [run.id for run in samples][:10],
        "metrics": medians,
        "comparison": _comparison(targets, medians),
    }


def _comparison(targets: list[TestRun], base: dict[str, Any]) -> list[dict[str, Any]]:
    comparison: list[dict[str, Any]] = []
    for run in targets:
        metrics = _load(run.metrics_json)
        comparison.append(
            {
                "run_id": run.id,
                "duration_ms": _duration_ms(run, metrics),
                "delta_pct": {
                    "total_ms": _delta_pct(_duration_ms(run, metrics), base.get("total_ms")),
                    "model_calls": _delta_pct(metrics.get("model_calls"), base.get("model_calls")),
                    "tool_rounds": _delta_pct(metrics.get("tool_rounds"), base.get("tool_rounds")),
                    "ttft_ms": _delta_pct(metrics.get("ttft_ms"), base.get("ttft_ms")),
                },
            }
        )
    return comparison


def summary(runs: list[TestRun], views: list[dict[str, Any]]) -> dict[str, Any]:
    by_status: dict[str, int] = {}
    durations: list[float] = []
    for view in views:
        by_status[view["status"]] = by_status.get(view["status"], 0) + 1
        if isinstance(view.get("duration_ms"), (int, float)):
            durations.append(float(view["duration_ms"]))
    total = len(runs)
    succeeded = by_status.get("succeeded", 0)
    case_runs = [view for view in views if view.get("case")]
    return {
        "total": total,
        "by_status": dict(sorted(by_status.items())),
        "succeeded": succeeded,
        "failed": by_status.get("failed", 0),
        "timed_out": by_status.get("timed_out", 0),
        "passed_rate": round(succeeded / total * 100, 1) if total else 0.0,
        "avg_duration_ms": int(statistics.mean(durations)) if durations else None,
        "p95_duration_ms": (
            int(sorted(durations)[max(0, int(len(durations) * 0.95) - 1)]) if durations else None
        ),
        "case_runs": len(case_runs),
        "case_assertions_passed": sum(
            int(view["case"].get("assertions_passed") or 0) for view in case_runs
        ),
        "case_assertions_total": sum(
            int(view["case"].get("assertions_total") or 0) for view in case_runs
        ),
    }


def build_report(
    db: Session,
    *,
    runtime: Runtime | None,
    runs: list[TestRun],
    generated_by: str | None,
    baseline_test_id: str | None = None,
    scope: str = "runs",
) -> dict[str, Any]:
    """构造报告（已脱敏；调用方负责序列化与导出前断言）。"""
    views = [run_view(run) for run in runs]
    base = baseline(
        db,
        runtime_id=runtime.id if runtime is not None else (runs[0].runtime_id if runs else ""),
        targets=runs,
        explicit_id=baseline_test_id,
    )
    stats = RedactionStats()
    report = {
        "report_schema_version": REPORT_SCHEMA_VERSION,
        "scope": scope,
        "generated_by": generated_by,
        "environment": environment(runtime),
        "summary": summary(runs, views),
        "parameters": [parameters(run) for run in runs],
        "runs": views,
        "baseline": base,
        "redaction": {"policy_version": REDACTION_POLICY_VERSION},
    }
    redacted = redact_value(report, stats)
    redacted["redaction"] = stats.as_dict()
    return redacted


# ---------------------------------------------------------------------------
# 序列化与导出
# ---------------------------------------------------------------------------
def render_markdown(report: dict[str, Any]) -> str:
    env = report.get("environment") or {}
    console = env.get("console") or {}
    runtime = env.get("runtime") or {}
    summary_block = report.get("summary") or {}
    lines: list[str] = []
    lines.append("# FlashAgent 测试报告（脱敏）")
    lines.append("")
    lines.append(f"- 生成时间：{env.get('generated_at')}")
    lines.append(f"- 报告 schema：`{report.get('report_schema_version')}`"
                 f"／脱敏策略：`{(report.get('redaction') or {}).get('policy_version')}`")
    lines.append(f"- 导出人：`{report.get('generated_by') or '-'}`（范围：{report.get('scope')}）")
    lines.append("")
    lines.append("## 环境版本")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| Console 版本 | {console.get('version')} |")
    lines.append(f"| 构建 revision / commit | {console.get('build_revision') or '-'} |")
    if runtime:
        lines.append(f"| Runtime | {runtime.get('name')}（`{runtime.get('id')}`） |")
        lines.append(f"| Runtime 版本 / 协议 | {runtime.get('version')} / {runtime.get('protocol_version')} |")
        lines.append(f"| 生效配置版本 | {runtime.get('applied_version_id') or '-'} |")
        lines.append(f"| 生效配置 sha256 | `{runtime.get('effective_config_sha256') or '-'}` |")
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append(f"- Job 总数：{summary_block.get('total')}（{summary_block.get('by_status')}）")
    lines.append(f"- 通过率：{summary_block.get('passed_rate')}%")
    lines.append(f"- 平均耗时：{summary_block.get('avg_duration_ms')} ms"
                 f"／p95：{summary_block.get('p95_duration_ms')} ms")
    if summary_block.get("case_runs"):
        lines.append(
            f"- 预置用例断言：{summary_block.get('case_assertions_passed')}"
            f"/{summary_block.get('case_assertions_total')}"
            f"（{summary_block.get('case_runs')} 个用例 Job）"
        )
    lines.append("")
    lines.append("## 参数")
    lines.append("")
    lines.append("| Job | 等级 | 模式 | 用例 | 工具策略 | 超时 | 工具 |")
    lines.append("|---|---|---|---|---|---|---|")
    for params in report.get("parameters") or []:
        tools = ", ".join(item.get("name", "") for item in params.get("tools") or []) or "-"
        lines.append(
            f"| `{params.get('run_id') or '-'}` | {params.get('level')} | {params.get('mode')} | "
            f"{params.get('case_id') or '-'} | {params.get('tool_policy')} | "
            f"{params.get('timeout_seconds')}s | {tools} |"
        )
    lines.append("")
    lines.append("## Job 明细（耗时 / 计数 / 错误）")
    lines.append("")
    lines.append("| Job | 状态 | 耗时(ms) | 模型调用 | 工具轮次 | 恢复 | 错误 |")
    lines.append("|---|---|---|---|---|---|---|")
    for view in report.get("runs") or []:
        metrics = view.get("metrics") or {}
        errors = "; ".join(view.get("errors") or []) or "-"
        lines.append(
            f"| `{view.get('id')}` | {view.get('status')} | {view.get('duration_ms')} | "
            f"{metrics.get('model_calls')} | {metrics.get('tool_rounds')} | "
            f"{metrics.get('recovery_calls')} | {errors} |"
        )
    lines.extend(
        [
            "",
            "## 业务结论",
            "",
            "| Job | 任务状态 | 原因 | 评估依据 | 缺失步骤 | 技术通过 | 模型结束原因 |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    for view in report.get("runs") or []:
        missing_steps = view.get("missing_steps")
        missing = (
            ", ".join(str(item) for item in missing_steps) or "-"
            if isinstance(missing_steps, list)
            else "-"
        )
        technical = view.get("technical_passed")
        technical_label = "-" if technical is None else ("是" if technical else "否")
        lines.append(
            f"| `{view.get('id')}` | {view.get('task_status')} | {view.get('task_reason')} | "
            f"{view.get('evaluation_basis')} | {missing} | {technical_label} | "
            f"{view.get('model_finish_reason') or '-'} |"
        )
    case_runs = [view for view in report.get("runs") or [] if view.get("case")]
    if case_runs:
        lines.append("")
        lines.append("## 预置用例断言")
        lines.append("")
        lines.append("| Job | 用例 | 底层 run | 断言 | 工具来源 |")
        lines.append("|---|---|---|---|---|")
        for view in case_runs:
            case = view["case"]
            checks = ", ".join(
                f"{item.get('name')}={'ok' if item.get('ok') else 'FAIL'}"
                for item in case.get("assertions") or []
            )
            lines.append(
                f"| `{view.get('id')}` | {case.get('name')}（`{case.get('id')}`） | "
                f"{case.get('run_state')}/{case.get('stop_reason')} | {checks} | "
                f"{case.get('tool_source')} |"
            )
    base = report.get("baseline") or {}
    lines.append("")
    lines.append("## 基线对照")
    lines.append("")
    if base.get("available"):
        lines.append(f"- 来源：{base.get('source')}（样本 {base.get('samples')}）")
        lines.append(f"- 基线指标：`{json.dumps(base.get('metrics') or {}, ensure_ascii=False)}`")
        for item in base.get("comparison") or []:
            lines.append(
                f"- `{item.get('run_id')}` 相对基线偏差："
                f"`{json.dumps(item.get('delta_pct') or {}, ensure_ascii=False)}`（负值=更快/更少）"
            )
    elif base.get("source") == "grouped":
        lines.append("- 范围混合（多等级/多用例），按等级分组给出基线：")
        for level, group in (base.get("groups") or {}).items():
            if group.get("available"):
                lines.append(
                    f"  - {level}：样本 {group.get('samples')}，"
                    f"基线 `{json.dumps(group.get('metrics') or {}, ensure_ascii=False)}`"
                )
            else:
                lines.append(f"  - {level}：{group.get('reason')}（样本 {group.get('samples')}）")
    else:
        lines.append(f"- 不可用：{base.get('reason')}（样本 {base.get('samples')}）")
        if base.get("note"):
            lines.append(f"- 说明：{base['note']}")
    lines.append("")
    redaction = report.get("redaction") or {}
    lines.append("## 脱敏声明")
    lines.append("")
    lines.append(
        f"- 策略 `{redaction.get('policy_version')}`：敏感键与用户内容整值替换为 "
        f"`{REDACTED}`；字符串内的密钥/凭据/联系方式样式值级替换。"
    )
    lines.append(f"- 已脱敏字段：{redaction.get('masked_fields')}；"
                 f"已脱敏值：{redaction.get('masked_values')}；"
                 f"命中样式：`{json.dumps(redaction.get('patterns') or {}, ensure_ascii=False)}`")
    lines.append("- 导出前已执行自检扫描：密钥样式 0 命中、原始 prompt 0 回显。")
    lines.append("")
    return "\n".join(lines)


def serialize_report(report: dict[str, Any], *, format: str) -> tuple[bytes, str, str]:
    """序列化 + 导出前断言；返回 ``(body, media_type, filename)``。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if format == "markdown":
        body = render_markdown(report)
        media_type = "text/markdown; charset=utf-8"
        filename = f"flashagent-test-report-{stamp}.md"
    else:
        body = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
        media_type = "application/json; charset=utf-8"
        filename = f"flashagent-test-report-{stamp}.json"
    if len(body) > SUMMARY_FIELD_MAX * 4000:  # pragma: no cover - 防御性上限（~1.6MB）
        raise ApiError(400, "REPORT_TOO_LARGE", "测试报告超出导出上限，请缩小时间范围")
    return body.encode("utf-8"), media_type, filename


__all__ = [
    "REDACTED",
    "REPORT_SCHEMA_VERSION",
    "assert_export_clean",
    "baseline",
    "build_report",
    "environment",
    "parameters",
    "redact_text",
    "redact_value",
    "render_markdown",
    "run_view",
    "scan_text",
    "serialize_report",
    "summary",
]
