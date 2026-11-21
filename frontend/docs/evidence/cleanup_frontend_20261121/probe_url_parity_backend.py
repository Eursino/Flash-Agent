"""MINOR-01 清账复核：URL 策略差分矩阵 —— 后端侧（真实函数，非 mock）。

用法（cwd 必须为 backend/flash-agent-backend 以便 import console）：
  .venv/bin/python <本文件> <matrix.json> <out.json>

matrix.json 为复审归档 url_policy_parity.json（取 cases[].mode/value）。
provider 模式 → validate_outbound_url(value, 'base_url')；
channel 模式 → validate_channel_endpoint_url(value, spec(schemes=ws/wss), key='long_connection_url')。
"""
import json
import sys
from types import SimpleNamespace

from console.api.errors import ApiError
from console.services.url_policy import validate_channel_endpoint_url, validate_outbound_url

matrix = json.load(open(sys.argv[1], encoding="utf-8"))
rows = []
for case in matrix["cases"]:
    mode, value = case["mode"], case["value"]
    try:
        if mode == "provider":
            validate_outbound_url(value, "base_url")
        else:
            validate_channel_endpoint_url(
                value, SimpleNamespace(schemes=("ws", "wss")), key="long_connection_url"
            )
        err = None
    except ApiError as e:
        err = e.message
    rows.append({"mode": mode, "value": value, "backend_error": err})

with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump(rows, f, ensure_ascii=False, indent=2)
print(f"backend side: {len(rows)} cases -> {sys.argv[2]}")
