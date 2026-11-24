"""Runtime 侧二次确认闸（SEC-007 语义复用 / 审查 MAJOR-3）。

问题（审查亲跑）：``/v1/compare`` 的 ``dry_run`` 默认 True 是对的，但 ``dry_run=false``
只要再给 ``write_authorized=true`` 就会把**同一业务写执行两次**（两引擎各一次，call
id 不同）。方向性默认值不是护栏 —— 没有确认闸，「一次误操作」就是两笔真实副作用。

本模块把 SEC-007（``console/services/confirmation_service.py``，commit b6d7cf3）的
三段式**语义**搬到 Runtime 侧（Runtime 没有 Console 的数据库/RBAC，但同样需要闸门）：

1. ``POST /v1/compare/confirmation``：对**一份具体的对比意图**发起确认，服务端生成
   一次性 token（只回显一次，落盘只存 sha256），并算出 ``intent_sha256``；
2. ``POST /v1/compare/confirmation/{id}/confirm``：申请人拿 token 二次确认（证明
   「我确实持有发起时下发的凭据」）；
3. ``POST /v1/compare``（``dry_run=false``）必须带 ``X-Confirmation-Id`` +
   ``X-Confirm-Token``：服务端按**同一份 payload** 重算摘要并校验
   「动作/目标/摘要/未过期/已确认/未使用」，全通过后标记 ``consumed``（一次性）。

为什么绑定 ``intent_sha256``：只绑 id 会被"偷换"——拿一次无害对比的确认去执行另一
个任务（另一批工具、另一段 prompt）。执行侧用同一份 payload 重算，不符直接 403。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

#: 受闸门保护的动作（单一事实源）。
ACTION_COMPARE_REAL_WRITE = "compare.real_write"

STATUS_PENDING = "pending"
STATUS_CONFIRMED = "confirmed"
STATUS_CONSUMED = "consumed"
STATUS_EXPIRED = "expired"

DEFAULT_TTL_SECONDS = 300
MIN_TTL_SECONDS = 30
MAX_TTL_SECONDS = 3600


class ConfirmationError(Exception):
    """确认闸拒绝（带机器可读 code，API 层映射为 HTTP 状态码）。"""

    def __init__(self, code: str, message: str, *, status_code: int = 403) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def intent_sha256(action: str, intent: Any) -> str:
    """把「动作 + 规范化意图」取摘要（键序无关，中文原样）。"""
    payload = {"action": action, "intent": intent if intent is not None else {}}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class ConfirmationRecord:
    id: str
    action: str
    intent_sha256: str
    status: str = STATUS_PENDING
    token_sha256: str = ""
    created_at: str = ""
    expires_at: str = ""
    confirmed_at: str | None = None
    consumed_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "intent_sha256": self.intent_sha256,
            "status": self.status,
            "token_sha256": self.token_sha256,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "confirmed_at": self.confirmed_at,
            "consumed_at": self.consumed_at,
        }

    def public(self) -> dict[str, Any]:
        return {
            "confirmation_id": self.id,
            "action": self.action,
            "intent_sha256": self.intent_sha256,
            "status": self.status,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "confirmed_at": self.confirmed_at,
            "consumed_at": self.consumed_at,
        }


class ConfirmationStore:
    """一次性确认凭据存储（Runtime 状态目录，重启后仍生效）。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._records: dict[str, ConfirmationRecord] = {}
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._load()

    # --- 持久化 ---
    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for key, raw in (payload.get("entries") or {}).items():
            try:
                self._records[key] = ConfirmationRecord(**raw)
            except TypeError:
                continue

    def _persist(self) -> None:
        if self.path is None:
            return
        payload = {"version": 1, "entries": {k: v.as_dict() for k, v in self._records.items()}}
        fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), prefix=f".{self.path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    # --- 三段式 ---
    def create(
        self,
        *,
        action: str,
        intent: Any,
        ttl_seconds: int | None = None,
    ) -> tuple[ConfirmationRecord, str]:
        ttl = DEFAULT_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)
        if ttl < MIN_TTL_SECONDS or ttl > MAX_TTL_SECONDS:
            raise ConfirmationError(
                "CONFIRMATION_TTL_INVALID",
                f"ttl_seconds 必须在 {MIN_TTL_SECONDS}~{MAX_TTL_SECONDS} 之间",
                status_code=400,
            )
        token = secrets.token_urlsafe(32)
        now = utc_now()
        record = ConfirmationRecord(
            id=str(uuid.uuid4()),
            action=action,
            intent_sha256=intent_sha256(action, intent),
            status=STATUS_PENDING,
            token_sha256=token_sha256(token),
            created_at=_iso(now),
            expires_at=_iso(now + timedelta(seconds=ttl)),
        )
        self._records[record.id] = record
        self._persist()
        return record, token

    def _load_record(self, confirmation_id: str) -> ConfirmationRecord:
        record = self._records.get(str(confirmation_id or "").strip())
        if record is None:
            raise ConfirmationError(
                "CONFIRMATION_NOT_FOUND", "确认记录不存在", status_code=404
            )
        return record

    def _check_alive(self, record: ConfirmationRecord) -> None:
        if record.status == STATUS_CONSUMED:
            raise ConfirmationError(
                "CONFIRMATION_ALREADY_USED", "确认凭据已被使用，需重新发起", status_code=409
            )
        if record.expires_at and _parse_ts(record.expires_at) <= utc_now():
            record.status = STATUS_EXPIRED
            self._persist()
            raise ConfirmationError(
                "CONFIRMATION_EXPIRED", "确认凭据已过期，需重新发起", status_code=409
            )

    def confirm(self, confirmation_id: str, token: str | None) -> ConfirmationRecord:
        record = self._load_record(confirmation_id)
        self._check_alive(record)
        if record.status == STATUS_CONFIRMED:
            raise ConfirmationError(
                "CONFIRMATION_ALREADY_DECIDED", "确认凭据已确认，可直接执行", status_code=409
            )
        if not token or not hmac.compare_digest(token_sha256(token), record.token_sha256):
            raise ConfirmationError(
                "CONFIRMATION_TOKEN_INVALID", "确认 token 不正确", status_code=403
            )
        record.status = STATUS_CONFIRMED
        record.confirmed_at = _iso(utc_now())
        self._persist()
        return record

    def consume(
        self,
        confirmation_id: str,
        token: str | None,
        *,
        action: str,
        intent: Any,
    ) -> ConfirmationRecord:
        """执行侧校验并一次性消费：动作/摘要/token/未过期/已确认/未使用 全通过。"""
        record = self._load_record(confirmation_id)
        self._check_alive(record)
        if record.action != action:
            raise ConfirmationError(
                "CONFIRMATION_ACTION_MISMATCH", "确认凭据与本次动作不匹配", status_code=403
            )
        if not token or not hmac.compare_digest(token_sha256(token), record.token_sha256):
            raise ConfirmationError(
                "CONFIRMATION_TOKEN_INVALID", "确认 token 不正确", status_code=403
            )
        if record.status != STATUS_CONFIRMED:
            raise ConfirmationError(
                "CONFIRMATION_NOT_CONFIRMED",
                "确认凭据尚未二次确认（须先 POST /confirm）",
                status_code=409,
            )
        expected = intent_sha256(action, intent)
        if not hmac.compare_digest(expected, record.intent_sha256):
            raise ConfirmationError(
                "CONFIRMATION_INTENT_MISMATCH",
                "确认凭据与本次对比意图不符（任务/工具/引擎不同），拒绝执行",
                status_code=403,
            )
        record.status = STATUS_CONSUMED
        record.consumed_at = _iso(utc_now())
        self._persist()
        return record

    def get(self, confirmation_id: str) -> ConfirmationRecord | None:
        return self._records.get(str(confirmation_id or "").strip())


__all__ = [
    "ACTION_COMPARE_REAL_WRITE",
    "ConfirmationError",
    "ConfirmationRecord",
    "ConfirmationStore",
    "DEFAULT_TTL_SECONDS",
    "intent_sha256",
    "token_sha256",
]
