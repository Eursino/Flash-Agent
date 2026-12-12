"""Provider 模型发现（CR-003 / PV-005）。

Console 代表前端代理调用上游 OpenAI 兼容 ``GET {base_url}/models``，返回 model id 列表，
供 Provider 表单选择。设计要点：

- **凭据零留存**：inline ``api_key`` 只在本模块内存里拼 ``Authorization`` 头，
  不写日志、不进审计、不回显；``secret_ref_id`` 走现有 AES-GCM 解密链路；
- **错误分类明示**：网络不可达 / 超时 / 上游拒绝鉴权（401/403）/ 上游 5xx /
  非兼容响应，各自有独立错误码，前端可据此提示（禁止"连接失败"一句糊过去）；
- **SSRF 收敛**：只允许 http(s)、拒绝 URL 内嵌 userinfo、不跟随重定向、
  限制响应体大小与模型条目数；
- **无密钥可发现**：本地模型（llama.cpp/vLLM）不需要密钥，此时不发送 ``Authorization``。
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from console.api.errors import ApiError
from console.services.url_policy import validate_outbound_url
from shared.protocols.providers import TIMEOUT_MS_RANGE

logger = logging.getLogger("flashagent.console")

#: 发现请求的默认超时（毫秒），可由 ``FA_PROVIDER_DISCOVERY_TIMEOUT_MS`` 覆盖
DEFAULT_DISCOVERY_TIMEOUT_MS = 5000
#: 上游响应体上限，防止把大文件当 JSON 读进内存
MAX_RESPONSE_BYTES = 1_048_576
#: 最多返回的模型条目数（超出截断，避免超大目录打爆前端）
MAX_MODELS = 500


def models_endpoint(base_url: str) -> str:
    """``base_url`` 约定已含版本段（如 ``.../v1``），模型端点即其下的 ``/models``。"""
    return f"{base_url.rstrip('/')}/models"


def _network_error(url: str, exc: BaseException) -> ApiError:
    logger.info("provider discover: network error url=%s err=%s", url, type(exc).__name__)
    return ApiError(
        502, "PROVIDER_DISCOVERY_NETWORK_ERROR",
        f"无法连接上游 {url}（{type(exc).__name__}）：请检查 Base URL、网络与代理设置",
    )


def _parse_models(payload: Any, url: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ApiError(
            502, "PROVIDER_DISCOVERY_INCOMPATIBLE",
            f"上游响应不是 OpenAI 兼容的模型清单（{url} 返回 {type(payload).__name__}）",
        )
    data = payload.get("data")
    if not isinstance(data, list):
        raise ApiError(
            502, "PROVIDER_DISCOVERY_INCOMPATIBLE",
            f"上游响应缺少 data 数组（{url}），可能不是 OpenAI 兼容端点",
        )
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        entry: dict[str, Any] = {"id": model_id}
        owned_by = item.get("owned_by")
        if isinstance(owned_by, str) and owned_by:
            entry["owned_by"] = owned_by
        created = item.get("created")
        if isinstance(created, int) and not isinstance(created, bool):
            entry["created"] = created
        models.append(entry)
        if len(models) >= MAX_MODELS:
            break
    if not models:
        raise ApiError(
            502, "PROVIDER_DISCOVERY_INCOMPATIBLE",
            f"上游未返回任何可用 model id（{url}）",
        )
    return models


def _raise_for_upstream_status(status: int, url: str) -> None:
    """把上游 HTTP 状态分类成可执行的错误码（在读取正文之前判定）。"""
    # MINOR-04：3xx 单独分类——Console 明确不跟随重定向（SSRF 收敛），
    # 提示必须说明「请直接填写最终 Base URL」，而不是落到"不是 JSON"。
    if 300 <= status < 400:
        raise ApiError(
            502, "PROVIDER_DISCOVERY_UPSTREAM_ERROR",
            f"上游返回重定向（HTTP {status}），Console 不跟随重定向，"
            f"请直接填写最终 Base URL（当前请求 {url}）",
        )
    if status in {401, 403}:
        raise ApiError(
            400, "PROVIDER_DISCOVERY_UNAUTHORIZED",
            f"上游拒绝了鉴权（HTTP {status}）：请检查 API Key 是否正确或是否被吊销",
        )
    if status == 404:
        raise ApiError(
            502, "PROVIDER_DISCOVERY_INCOMPATIBLE",
            f"上游没有 /models 端点（HTTP 404）：请确认 Base URL 是否包含正确的版本段（如 /v1）",
        )
    if status >= 400:
        raise ApiError(
            502, "PROVIDER_DISCOVERY_UPSTREAM_ERROR",
            f"上游返回 HTTP {status}：请查看上游服务日志",
        )


def _read_limited_body(response: httpx.Response, url: str) -> bytes:
    """流式读取正文并累加计数：超过 ``MAX_RESPONSE_BYTES`` 立刻停止，不占满内存。"""
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise ApiError(
                502, "PROVIDER_DISCOVERY_INCOMPATIBLE",
                f"上游响应超过 {MAX_RESPONSE_BYTES} 字节，疑似不是模型清单（{url}）",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def discover_models(
    *,
    base_url: str,
    api_key: str | None,
    timeout_ms: int = DEFAULT_DISCOVERY_TIMEOUT_MS,
    transport: httpx.BaseTransport | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """调用上游 ``GET {base_url}/models``，返回 ``(models, upstream_status)``。

    失败一律抛 :class:`ApiError`（已按类别分好错误码）。``transport`` 仅供测试注入。
    """
    low, high = TIMEOUT_MS_RANGE
    timeout_ms = int(timeout_ms)
    if not low <= timeout_ms <= high:
        raise ApiError(
            400, "INVALID_PROVIDER_OPTION", f"timeout_ms 必须在 {low}~{high}"
        )
    # 出站前再校验一次：写入路径已校验，但历史行/直连调用方可能带 query、元数据地址
    base_url = validate_outbound_url(base_url, "base_url")
    url = models_endpoint(base_url)
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    timeout = httpx.Timeout(timeout_ms / 1000, connect=min(10.0, timeout_ms / 1000))
    try:
        with httpx.Client(
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=0),
        ) as client:
            # MINOR-03：边下边计数，超限立刻停止读取（不再先把整个响应体读进内存）；
            # 状态码在读取正文前判定，错误响应体不需要下载。
            with client.stream("GET", url, headers=headers) as response:
                status = response.status_code
                _raise_for_upstream_status(status, url)
                raw = _read_limited_body(response, url)
    except ApiError:
        raise
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError, httpx.NetworkError) as exc:
        raise _network_error(url, exc) from exc
    except httpx.TimeoutException as exc:
        raise ApiError(
            504, "PROVIDER_DISCOVERY_TIMEOUT",
            f"上游 {url} 在 {timeout_ms}ms 内没有响应，请检查服务负载或调大超时",
        ) from exc
    except httpx.InvalidURL as exc:
        raise ApiError(400, "INVALID_URL", f"Base URL 非法: {url}") from exc
    except httpx.HTTPError as exc:  # 兜底：仍归为网络层问题，不泄漏内部细节
        raise _network_error(url, exc) from exc

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise ApiError(
            502, "PROVIDER_DISCOVERY_INCOMPATIBLE",
            "上游返回的不是 JSON（可能不是 OpenAI 兼容端点）",
        ) from exc
    models = _parse_models(payload, url)
    logger.info(
        "provider discover ok url=%s count=%d auth=%s", url, len(models),
        "bearer" if api_key else "none",
    )
    return models, status
