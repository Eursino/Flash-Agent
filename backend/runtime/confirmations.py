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
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

#: 受闸门保护的动作（单一事实源）。
ACTION_COMPARE_REAL_WRITE = "compare.real_write"

STATUS_PENDING = "pending"
STATUS_CONFIRMED = "confirmed"
#: N2：执行侧已占用（预留），尚未提交 —— 失败可 release 回 confirmed 重试。
STATUS_RESERVED = "reserved"
STATUS_CONSUMED = "consumed"
STATUS_EXPIRED = "expired"

DEFAULT_TTL_SECONDS = 300
MIN_TTL_SECONDS = 30
MAX_TTL_SECONDS = 3600

#: N3：确认存储容量上限（只淘汰**终态**记录：consumed/expired）。
MAX_CONFIRMATION_ENTRIES = int(
    os.environ.get("FA_CONFIRMATION_MAX_ENTRIES", "500") or 500
)
#: N3：终态记录保留时长（秒）—— 超过即淘汰，避免状态文件无限增长。
CONFIRMATION_RETENTION_SECONDS = int(
    os.environ.get("FA_CONFIRMATION_RETENTION_SECONDS", "3600") or 3600
)
#: N3：`create` 速率上限（窗口内最多签发多少条凭据；持内部令牌者不能无限撑大文件）。
CONFIRMATION_CREATE_LIMIT = int(
    os.environ.get("FA_CONFIRMATION_CREATE_LIMIT", "60") or 60
)
CONFIRMATION_CREATE_WINDOW_SECONDS = float(
    os.environ.get("FA_CONFIRMATION_CREATE_WINDOW_SECONDS", "60") or 60
)
_TERMINAL_STATUSES = frozenset({STATUS_CONSUMED, STATUS_EXPIRED})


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
    #: N2：执行侧预留时间（reserve 时写入；release 时清空）。
    reserved_at: str | None = None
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
            "reserved_at": self.reserved_at,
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
            "reserved_at": self.reserved_at,
            "consumed_at": self.consumed_at,
        }


class ConfirmationStore:
    """一次性确认凭据存储（Runtime 状态目录，重启后仍生效）。"""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        max_entries: int | None = None,
        retention_seconds: int | None = None,
        create_limit: int | None = None,
        create_window_seconds: float | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self._records: dict[str, ConfirmationRecord] = {}
        # N3：容量/保留/限流全部可配（测试可注入小值）。终态记录淘汰，未决记录保留。
        self.max_entries = MAX_CONFIRMATION_ENTRIES if max_entries is None else int(max_entries)
        self.retention_seconds = (
            CONFIRMATION_RETENTION_SECONDS if retention_seconds is None
            else int(retention_seconds)
        )
        self.create_limit = CONFIRMATION_CREATE_LIMIT if create_limit is None else int(create_limit)
        self.create_window_seconds = (
            CONFIRMATION_CREATE_WINDOW_SECONDS if create_window_seconds is None
            else float(create_window_seconds)
        )
        self._create_stamps: list[float] = []
        self.pruned_entries = 0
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

    def _prune(self) -> None:
        """N3：淘汰终态记录（先按保留时长，再按容量上限）；未决/预留记录永远保留。

        ``started`` 式的"进行中"状态不允许清理：清掉 pending/confirmed/reserved
        记录只会让运行中的确认凭空失效，而不是减少攻击面。
        """
        if self.retention_seconds > 0:
            now = utc_now()
            for key, record in list(self._records.items()):
                if record.status not in _TERMINAL_STATUSES:
                    continue
                stamp = record.consumed_at or record.confirmed_at or record.created_at
                try:
                    age = (now - _parse_ts(stamp)).total_seconds()
                except (TypeError, ValueError):
                    continue
                if age > self.retention_seconds:
                    self._records.pop(key, None)
                    self.pruned_entries += 1
        overflow = len(self._records) - self.max_entries
        if overflow <= 0:
            return
        candidates = [
            record for record in self._records.values() if record.status in _TERMINAL_STATUSES
        ]
        candidates.sort(key=lambda record: (record.created_at or "", record.id))
        for record in candidates[:overflow]:
            self._records.pop(record.id, None)
            self.pruned_entries += 1

    def _persist(self) -> None:
        self._prune()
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
    def _check_rate_limit(self) -> None:
        """N3：签发速率上限（滑动窗口）。持内部令牌者不能无限签发把状态文件撑大。"""
        if self.create_limit <= 0:
            return
        now = time.monotonic()
        window = self.create_window_seconds
        self._create_stamps = [stamp for stamp in self._create_stamps if now - stamp < window]
        if len(self._create_stamps) >= self.create_limit:
            raise ConfirmationError(
                "CONFIRMATION_RATE_LIMITED",
                f"确认凭据签发过于频繁（{self.create_limit}/{int(window)}s），请稍后重试",
                status_code=429,
            )
        self._create_stamps.append(now)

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
        self._check_rate_limit()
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
        # 过期判定必须早于「预留中」：进程在执行中被杀会留下 reserved 记录，
        # 若先报 IN_PROGRESS，该凭据会永久卡住（TTL 到了也解不开）。
        if record.expires_at and _parse_ts(record.expires_at) <= utc_now():
            record.status = STATUS_EXPIRED
            record.reserved_at = None
            self._persist()
            raise ConfirmationError(
                "CONFIRMATION_EXPIRED", "确认凭据已过期，需重新发起", status_code=409
            )
        if record.status == STATUS_RESERVED:
            # N2：另一路执行已占用该凭据（正在跑），不允许并发进入真实写。
            raise ConfirmationError(
                "CONFIRMATION_IN_PROGRESS",
                "确认凭据正被另一次执行占用（一次性语义），请勿并发重放",
                status_code=409,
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

    def reserve(
        self,
        confirmation_id: str,
        token: str | None,
        *,
        action: str,
        intent: Any,
    ) -> ConfirmationRecord:
        """执行前**预留**凭据：动作/摘要/token/未过期/已确认/未使用 全通过后标记 reserved。

        N2：凭据生命周期改成「预留 → 执行 → 提交/释放」——
        - 执行**成功**才 ``commit``（标记 consumed，一次性）；
        - 执行失败 ``release``（回到 confirmed，可**用同一凭据重试**）；
        - 预留期间并发的第二次请求得到 ``CONFIRMATION_IN_PROGRESS``，
          不会被放行成第二笔真实写。
        """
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
        record.status = STATUS_RESERVED
        record.reserved_at = _iso(utc_now())
        self._persist()
        return record

    def commit(self, confirmation_id: str) -> ConfirmationRecord:
        """N2：执行成功后提交（reserved → consumed，一次性生效）。"""
        record = self._load_record(confirmation_id)
        if record.status != STATUS_RESERVED:
            raise ConfirmationError(
                "CONFIRMATION_NOT_RESERVED",
                f"确认凭据当前状态为 {record.status}，不能提交（须先 reserve）",
                status_code=409,
            )
        record.status = STATUS_CONSUMED
        record.consumed_at = _iso(utc_now())
        self._persist()
        return record

    def release(self, confirmation_id: str, *, reason: str = "") -> ConfirmationRecord:
        """N2：执行失败时释放（reserved → confirmed，同凭据可重试直到 TTL 用完）。"""
        record = self._load_record(confirmation_id)
        if record.status != STATUS_RESERVED:
            # 幂等：已经 release/consume 过的调用不再报错，避免把"清理失败"变成主错误。
            return record
        record.status = STATUS_CONFIRMED
        record.reserved_at = None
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
        """兼容入口：预留 + 立即提交（一次性消费，等价于旧的 ``consume``）。"""
        self.reserve(confirmation_id, token, action=action, intent=intent)
        return self.commit(confirmation_id)

    def get(self, confirmation_id: str) -> ConfirmationRecord | None:
        return self._records.get(str(confirmation_id or "").strip())


__all__ = [
    "ACTION_COMPARE_REAL_WRITE",
    "CONFIRMATION_CREATE_LIMIT",
    "CONFIRMATION_CREATE_WINDOW_SECONDS",
    "CONFIRMATION_RETENTION_SECONDS",
    "ConfirmationError",
    "ConfirmationRecord",
    "ConfirmationStore",
    "DEFAULT_TTL_SECONDS",
    "MAX_CONFIRMATION_ENTRIES",
    "STATUS_RESERVED",
    "intent_sha256",
    "token_sha256",
]
