"""Runtime 侧 SecretRef 取值客户端（DEF-PV001-01）。

``provider.api_key_ref`` 是 Console 密钥管理里的 SecretRef 名（**不是明文**，配置体
Schema 也禁止明文）。Runtime 无主密钥，无法自行解密，因此按设备身份向 Console 取：

    POST {console}/api/v1/runtimes/self/provider-secrets:resolve
    X-Device-Credential: <一次性 enrollment 签发的设备凭证>
    {"refs": ["<ref>"]}

Console 侧约束（见 ``console/api/routes/runtime_self.py``）：
- 只解析**该 Runtime 生效配置里引用过**的 SecretRef 名，其余一律不可解析；
- 每次解析写审计（只记名称/来源，不记明文）；响应 ``Cache-Control: no-store``。

安全边界：
- 凭据只放在请求头，**永不**出现在日志/URL/异常文本里；
- 明文只留在内存缓存（默认 300s TTL、最多 32 条），不落盘、不打日志；
- 取不到就抛 ``SecretResolveError``（由上层统一口径回落 env 并如实标注来源）。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

import httpx

logger = logging.getLogger("flashagent.runtime.secret_client")

RESOLVE_PATH = "/api/v1/runtimes/self/provider-secrets:resolve"
CREDENTIAL_HEADER = "X-Device-Credential"

#: 缓存上限：一个 Runtime 生效配置里最多 8 个 provider + 1 个主 provider + 视觉 provider。
_CACHE_MAX_ENTRIES = 32


class SecretResolveError(RuntimeError):
    """SecretRef 取值失败（Console 不可达/凭据失效/未授权/密钥不存在）。"""


def _value(source: Any) -> str:
    """允许传固定值或惰性取值的 callable（凭据要等 enrollment 之后才有）。"""
    if callable(source):
        try:
            return str(source() or "")
        except Exception:  # noqa: BLE001 - 惰性取值失败按空处理
            return ""
    return str(source or "")


class ConsoleSecretResolver:
    """按 SecretRef 名从 Console 取明文（带 TTL 内存缓存）。"""

    def __init__(
        self,
        *,
        console_url: str | Callable[[], str] = "",
        runtime_id: str | Callable[[], str] = "",
        credential: str | Callable[[], str] = "",
        timeout_seconds: float = 5.0,
        cache_ttl_seconds: float = 300.0,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._console_url = console_url
        self._runtime_id = runtime_id
        self._credential = credential
        self._timeout = float(timeout_seconds)
        self._ttl = float(cache_ttl_seconds)
        self._client_factory = client_factory or httpx.AsyncClient
        #: ref -> (value, expires_at_monotonic)；值只在内存，绝不出现在日志/快照
        self._cache: dict[str, tuple[str, float]] = {}

    # --- 可观测性（不含明文） ---
    @property
    def runtime_id(self) -> str:
        return _value(self._runtime_id)

    def cache_size(self) -> int:
        return len(self._cache)

    def clear(self) -> None:
        self._cache.clear()

    def _url(self) -> str:
        base = _value(self._console_url).rstrip("/")
        if not base:
            raise SecretResolveError("CONSOLE_URL_MISSING: 未配置 Console 地址")
        return f"{base}{RESOLVE_PATH}"

    def _cached(self, ref: str) -> str:
        hit = self._cache.get(ref)
        if hit is None:
            return ""
        value, expires_at = hit
        if expires_at <= time.monotonic():
            self._cache.pop(ref, None)
            return ""
        return value

    def _remember(self, ref: str, value: str) -> None:
        if not value:
            return
        if len(self._cache) >= _CACHE_MAX_ENTRIES:
            # 简单淘汰：不带 TTL 排序，先清过期项，仍满则整表清空（密钥解析是低频操作）
            now = time.monotonic()
            self._cache = {
                key: item for key, item in self._cache.items() if item[1] > now
            }
            if len(self._cache) >= _CACHE_MAX_ENTRIES:
                self._cache.clear()
        self._cache[ref] = (value, time.monotonic() + self._ttl)

    # --- 取值 ---
    async def resolve(self, ref: str) -> str:
        """返回 ``ref`` 的明文；失败抛 ``SecretResolveError``（消息里不含明文）。"""
        name = str(ref or "").strip()
        if not name:
            return ""
        cached = self._cached(name)
        if cached:
            return cached

        credential = _value(self._credential)
        if not credential:
            raise SecretResolveError("DEVICE_CREDENTIAL_MISSING: 尚未取得设备凭证（未注册）")

        url = self._url()
        try:
            async with self._client_factory(timeout=self._timeout) as client:
                response = await client.post(
                    url,
                    headers={CREDENTIAL_HEADER: credential},
                    json={"refs": [name]},
                )
        except SecretResolveError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网络异常统一成可诊断错误
            raise SecretResolveError(
                f"CONSOLE_UNREACHABLE: {type(exc).__name__}"
            ) from exc

        if response.status_code >= 400:
            # 只带状态码与 Console 的结构化错误码：响应体不进异常文本（避免误带明文）。
            code = ""
            try:
                payload = response.json()
                error = payload.get("error") if isinstance(payload, dict) else None
                if isinstance(error, dict):
                    code = str(error.get("code") or "")[:64]
            except ValueError:
                code = ""
            raise SecretResolveError(
                f"RESOLVE_REJECTED: HTTP {response.status_code}{(' ' + code) if code else ''}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise SecretResolveError("RESOLVE_BAD_RESPONSE: 响应不是 JSON") from exc
        data = payload.get("data") if isinstance(payload, dict) else None
        secrets = (data or {}).get("secrets") if isinstance(data, dict) else None
        value = ""
        if isinstance(secrets, dict):
            value = str(secrets.get(name) or "")
        if not value:
            unresolved = (data or {}).get("unresolved") if isinstance(data, dict) else None
            raise SecretResolveError(
                f"SECRET_REF_UNAVAILABLE: ref={name} unresolved={unresolved if isinstance(unresolved, list) else []}"
            )
        self._remember(name, value)
        logger.info("secret ref 已解析 ref=%s runtime=%s", name, self.runtime_id or "-")
        return value
