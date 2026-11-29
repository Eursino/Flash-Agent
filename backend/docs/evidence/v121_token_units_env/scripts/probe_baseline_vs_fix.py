"""t_f9c88ee8 证伪探针：同一脚本在基线 f899870 与修复 HEAD 上各跑一次。

用法（在待测 checkout 根目录执行）：:

    cd <checkout> && PYTHONPATH=$PWD <python> <本脚本>

输出是 ``key=value`` 行，baseline/fix 两份日志直接并列比对。基线没有的符号
（``parse_token_limit`` / ``max_output_tokens`` / ``sync_token_bounds``）打印 ``n/a``，
不会因为 ImportError 中断 —— 结论仍可读。
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, ".")

from console.services.config_service import validate_config_body  # noqa: E402
from shared.protocols import config_schema as cs  # noqa: E402


def show(key: str, value: object) -> None:
    print(f"{key}={value}")


def _valid(body: dict) -> tuple[bool, str]:
    outcome = validate_config_body(body, partial=True)
    first = outcome.errors[0] if outcome.errors else "-"
    return outcome.valid, first


def main() -> int:
    provider_node = cs.RUNTIME_CONFIG_SCHEMA["properties"]["provider"]["properties"]
    show("schema.max_tokens.maximum", provider_node["max_tokens"].get("maximum"))
    show("schema.max_tokens.type", json.dumps(provider_node["max_tokens"].get("type")))
    show("schema.context_window.maximum", provider_node["context_window"].get("maximum"))
    show("schema.context_window.type", json.dumps(provider_node["context_window"].get("type")))

    try:
        from shared.protocols import providers as p
    except Exception:  # pragma: no cover
        p = None
    has = lambda name: p is not None and hasattr(p, name)  # noqa: E731
    show("providers.has_unit_parser", has("parse_token_limit"))
    show("providers.max_output_tokens", p.max_output_tokens() if has("max_output_tokens") else "n/a")
    show("providers.max_input_tokens", p.max_input_tokens() if has("max_input_tokens") else "n/a")

    for raw in ["1M", "262k", "384K", "1.5M", "1G", "-1k"]:
        if has("parse_token_limit"):
            try:
                show(f"parse[{raw!r}]", p.parse_token_limit(raw))
            except Exception as exc:  # TokenUnitError
                show(f"parse[{raw!r}]", f"rejected:{type(exc).__name__}")
        else:
            show(f"parse[{raw!r}]", "n/a")

    # 输出上限（默认口径）
    for raw in ["262k", "384K", 131072, 393216, "1M"]:
        valid, first = _valid({"provider": {"max_tokens": raw}})
        show(f"validate.max_tokens[{raw!r}].valid", valid)
        if not valid:
            show(f"validate.max_tokens[{raw!r}].first_error", first)

    # 输入窗口
    for raw in ["1M", "512k"]:
        valid, first = _valid({"provider": {"context_window": raw}})
        show(f"validate.context_window[{raw!r}].valid", valid)
        if not valid:
            show(f"validate.context_window[{raw!r}].first_error", first)

    # env 上限实时生效：设为 524288 后 500K 应接受、1M 应拒绝
    os.environ["FA_CONFIG_MAX_OUTPUT_TOKENS"] = "524288"
    sync = getattr(cs, "sync_token_bounds", None)
    show("env.has_sync_token_bounds", bool(sync))
    if sync:
        sync()
    show("env.max_output_tokens", p.max_output_tokens() if has("max_output_tokens") else "n/a")
    show("env.schema.max_tokens.maximum", provider_node["max_tokens"].get("maximum"))
    for raw in ["500K", "1M"]:
        valid, first = _valid({"provider": {"max_tokens": raw}})
        show(f"env(524288).validate[{raw!r}].valid", valid)
        if not valid:
            show(f"env(524288).validate[{raw!r}].first_error", first)
    os.environ.pop("FA_CONFIG_MAX_OUTPUT_TOKENS", None)

    # 非法 env 回落
    os.environ["FA_CONFIG_MAX_INPUT_TOKENS"] = "abc"
    if sync:
        sync()
    show(
        "env(abc).max_input_tokens",
        p.max_input_tokens() if has("max_input_tokens") else "n/a",
    )
    os.environ.pop("FA_CONFIG_MAX_INPUT_TOKENS", None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
