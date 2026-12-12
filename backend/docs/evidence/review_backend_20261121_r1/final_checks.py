"""收尾核对：busy_timeout 策略边界 + NaN 设置落库失败根因。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path("/opt/data/projects/flash-agent/backend/flash-agent-backend")
sys.path.insert(0, str(ROOT))

from console.db import base  # noqa: E402
from shared.protocols.channel_schema import (  # noqa: E402
    ChannelSettingError, normalize_channel_settings,
)

out: dict[str, object] = {}
for raw in (None, "250", "1000", "inf", "nan", "abc", ""):
    if raw is None:
        os.environ.pop("FA_SQLITE_BUSY_TIMEOUT_MS", None)
    else:
        os.environ["FA_SQLITE_BUSY_TIMEOUT_MS"] = raw
    out[f"busy_{raw!r}"] = base.sqlite_busy_timeout_ms()
os.environ.pop("FA_SQLITE_BUSY_TIMEOUT_MS", None)

gate: dict[str, object] = {}
for raw in (None, "100", "250", "6000", "600000", "inf", "1e999", "nan", "abc", ""):
    if raw is None:
        os.environ.pop("FA_WRITE_GATE_TIMEOUT_MS", None)
    else:
        os.environ["FA_WRITE_GATE_TIMEOUT_MS"] = raw
    try:
        gate[raw] = base.write_gate_timeout_ms()
    except Exception as exc:  # noqa: BLE001
        gate[raw] = f"RAISED {type(exc).__name__}"
os.environ.pop("FA_WRITE_GATE_TIMEOUT_MS", None)
out["write_gate_ms"] = gate

# NaN 设置：契约校验是否放行 + SQLite json_valid 是否接受
nan_settings = normalize_channel_settings("wecom", {"heartbeat_seconds": "nan"})
out["nan_setting_accepted"] = {k: repr(v) for k, v in nan_settings.items()}
payload = json.dumps(nan_settings)
out["nan_json"] = payload
conn = sqlite3.connect(":memory:")
try:
    out["sqlite_json_valid"] = conn.execute("select json_valid(?)", (payload,)).fetchone()[0]
except sqlite3.Error as exc:
    out["sqlite_json_valid"] = f"ERROR {exc}"

# 17 通道 maxItems 边界（契约里 channels maxItems=16）
from shared.protocols.config_schema import RUNTIME_CONFIG_SCHEMA  # noqa: E402

out["channels_max_items"] = RUNTIME_CONFIG_SCHEMA["properties"]["channels"]["maxItems"]

# 07 文档示例 URL 是否满足当前契约
try:
    normalize_channel_settings("wecom", {"long_connection_url": "https://qyapi.weixin.qq.com/cgi-bin/websocket"})
    out["doc_example_https"] = "ACCEPTED"
except ChannelSettingError as exc:
    out["doc_example_https"] = f"REJECTED {exc.code}: {exc.message}"

Path("/opt/data/profiles/backend_reviewer/cache/scratch/rv2/final_checks.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(out, ensure_ascii=False, indent=2))
