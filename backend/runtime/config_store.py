"""Runtime 本地状态：last_good 配置缓存、Session 与测试会话隔离（RT-006）。

- 所有写入使用 ``tmp + os.replace`` 原子替换，崩溃不会留下半个文件；
- ``config.json`` 同时保留 ``applied`` 与 ``last_good``：应用失败时运行内核继续用
  last_good 服务（Console 断连/配置坏版本不影响现有服务，AT-011）；
- Session 与测试 Session 分目录存放，测试永远不写生产 Session（TEST-001）；
- 设备凭证单独文件、权限 0600，明文不进入日志。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from shared.protocols.profile_prompt import (
    PROFILE_PROMPT_MAX_CHARS,
    TRUNCATION_MARKER,
    build_system_prompt,
)

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查
    from runtime.startup_validation import StartupValidation

STATE_VERSION = 1

#: 遥测缓冲上限（C-03）：超出时丢弃最旧的样本并计数，防止长时间断连把内存吃满。
MAX_METRICS_BUFFER = 2000
#: 工具审计上报缓冲上限（v1.2 W1-4）：本地 JSONL 已落盘，这里只做 Console 上报队列；
#: 断连过久时丢最旧的（本地文件仍在）。
MAX_TOOL_AUDIT_BUFFER = 512

#: Provider 段落缺省时的兜底（与 ``runtime/service.py::_execute`` 完全同源）。
DEFAULT_PROVIDER_BASE_URL = "http://mock-llm:8090/v1"
DEFAULT_PROVIDER_MODEL = "mock-small"

logger = logging.getLogger("flashagent.runtime.store")


def resolve_provider_identity(provider: dict[str, Any] | None) -> dict[str, str]:
    """``provider`` 段 → **实际会被请求**的 base_url / model / vendor。

    顺序刻意与 ``runtime/service.py::_execute`` 一致（配置 → 环境变量 → 内置默认），
    这样 system_prompt 末尾的模型自述行永远描述真实端点与模型：换模型只改配置即可，
    不需要改代码（人类指令 t_e8b3677c 第 4 点）。
    """
    conf = provider if isinstance(provider, dict) else {}
    return {
        "base_url": str(
            conf.get("base_url") or os.environ.get("FA_PROVIDER_BASE_URL", DEFAULT_PROVIDER_BASE_URL)
        ),
        "model": str(
            conf.get("model") or os.environ.get("FA_PROVIDER_MODEL", DEFAULT_PROVIDER_MODEL)
        ),
        "vendor": str(conf.get("vendor") or ""),
    }


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _int_env(name: str, default: int) -> int:
    """读取非负整数环境变量；非法值回落到默认值（配置错误不应让进程启动失败）。"""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


class RuntimeStateStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "sessions").mkdir(exist_ok=True)
        (self.root / "test_sessions").mkdir(exist_ok=True)
        self._config_path = self.root / "config.json"
        self._credential_path = self.root / "credential.json"
        # MAJOR-M2：Console 在 CONFIG_FETCH 中注入的 SecretRef 明文值（0600）
        self._secrets_path = self.root / "secrets.json"
        self._secrets_cache: dict[str, str] | None = None
        # RT-001：启动期 Schema 校验结论单独落盘（不改变 config.json 的既有契约）。
        self._startup_path = self.root / "startup.json"
        self.startup_validation: dict[str, Any] | None = None
        self._config: dict[str, Any] = self._load_config()
        # M-06：健康观察窗口（秒）。应用成功后在窗口内无异常即由 confirm_healthy()
        # 把该版本推进为 last_good；0 表示不做窗口等待（测试/显式确认场景）。
        self.good_observation_seconds = float(
            os.environ.get("FA_CONFIG_HEALTH_WINDOW_SECONDS", "30") or 0
        )
        # N-11：连续执行失败阈值 —— 达到阈值即把当前 applied 版本标记为异常
        # （0 表示关闭该健康信号）。生产路径由 ``note_execution_result`` 接入。
        self.health_failure_threshold = _int_env("FA_CONFIG_HEALTH_FAILURE_THRESHOLD", 3)
        self._execution_failures = 0
        self.metrics_buffer: list[dict[str, Any]] = []
        self._metrics_seq = 0
        self.metrics_dropped = 0
        # v1.2 F2 W1-4：待上报 Console 的工具审计事件（本地 JSONL 同步落盘，
        # 这里是「已送达」之前的重发队列；语义与 metrics_buffer 一致）。
        self.tool_audit_buffer: list[dict[str, Any]] = []
        self._tool_audit_seq = 0
        self.tool_audit_dropped = 0
        # 人类指令 t_e8b3677c 第 3 点：启动即按本地生效配置缓存 body.profile 拼装结果。
        # t_a7e0a397：同时把技能脚本物化到工作区（启动后就可用，不必等下一次收敛）。
        self._system_prompt = ""
        self._skill_sync: dict[str, Any] | None = None
        self._refresh_channel_system_prompt()

    # --- 基础 IO ---
    def _atomic_write(self, path: Path, payload: dict[str, Any], mode: int | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                os.chmod(tmp_name, mode)
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def _load_config(self) -> dict[str, Any]:
        if not self._config_path.exists():
            return {"state_version": STATE_VERSION, "applied": None, "last_good": None,
                    "last_error": None, "history": []}
        try:
            value = json.loads(self._config_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {"state_version": STATE_VERSION, "applied": None, "last_good": None,
                    "last_error": None, "history": [], "corrupt_recovered": True}

    # --- SecretRef 注入值（MAJOR-M2）---
    def save_secret_values(self, values: dict[str, Any] | None) -> None:
        """保存 Console 注入的「引用名 → 明文」（0600，永不进日志/遥测）。

        与配置版本解耦：配置回滚不改变密钥可用性，密钥轮换由下一次 CONFIG_FETCH 覆盖。
        空 map 表示「当前没有任何可注入的引用」—— 覆盖为空而不是沿用旧值（fail-closed）。
        """
        secrets = {
            str(key): str(value) for key, value in (values or {}).items() if str(key)
        }
        payload = {
            "state_version": STATE_VERSION,
            "updated_at": utc_now(),
            "secrets": secrets,
        }
        self._atomic_write(self._secrets_path, payload, mode=0o600)
        self._secrets_cache = secrets

    def secret_values(self) -> dict[str, str]:
        """当前已注入的 SecretRef 值（引用名 → 明文）；没有则为空 dict。"""
        if self._secrets_cache is None:
            values: dict[str, str] = {}
            if self._secrets_path.exists():
                try:
                    payload = json.loads(self._secrets_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    payload = {}
                raw = payload.get("secrets") if isinstance(payload, dict) else None
                if isinstance(raw, dict):
                    values = {
                        str(key): str(value)
                        for key, value in raw.items()
                        if str(key) and isinstance(value, (str, int, float))
                    }
            self._secrets_cache = values
        return dict(self._secrets_cache)

    # --- 配置 ---
    @property
    def applied(self) -> dict[str, Any] | None:
        return self._config.get("applied")

    @property
    def last_good(self) -> dict[str, Any] | None:
        return self._config.get("last_good")

    @property
    def last_error(self) -> dict[str, Any] | None:
        return self._config.get("last_error")

    def effective_config(self) -> dict[str, Any] | None:
        """当前用于服务的配置：applied 优先；applied 被判定异常时回退 last_good。"""
        applied = self._config.get("applied")
        if (
            applied
            and isinstance(applied.get("body"), dict)
            and self._config.get("unhealthy_version_id") != applied.get("version_id")
        ):
            return applied["body"]
        last_good = self._config.get("last_good")
        if last_good and isinstance(last_good.get("body"), dict):
            return last_good["body"]
        if applied and isinstance(applied.get("body"), dict):
            return applied["body"]
        return None

    def effective_sha256(self) -> str | None:
        applied = self._config.get("applied")
        if (
            applied
            and self._config.get("unhealthy_version_id") != applied.get("version_id")
        ):
            return applied.get("sha256")
        last_good = self._config.get("last_good")
        if last_good:
            return last_good.get("sha256")
        return (applied or {}).get("sha256")

    def applied_version_id(self) -> str | None:
        entry = self.applied or {}
        return entry.get("version_id")

    # --- Profile 注入（人类指令 t_e8b3677c）---
    def effective_profile(self) -> dict[str, Any] | None:
        """生效配置里内联的 ``body.profile``。

        body 整体随 ``config.json`` 落盘（:meth:`apply_config` 写入 ``applied``/``last_good``），
        所以 profile 在**启动**时就从磁盘恢复、在**配置收敛**时随 body 一起更新 —— 与通道
        长连接收敛、Runtime 回退 last_good 使用同一个「生效配置」口径，不会再出现
        「配置里有 profile，但对话里没有」的错位。
        """
        body = self.effective_config() or {}
        profile = body.get("profile")
        return profile if isinstance(profile, dict) and profile else None

    def _refresh_channel_system_prompt(self) -> str:
        """按当前生效配置重算通道 ``system_prompt``（SOUL→AGENTS→Skills + 模型自述行）。

        t_a7e0a397：技能脚本也要在同一时刻物化到工作区（技能可用性闭环的落盘半边），
        并在技能段后追加「技能目录路径提示」，让模型知道脚本的真实位置与执行方式。
        """
        body = self.effective_config() or {}
        profile = self.effective_profile()
        identity = resolve_provider_identity(body.get("provider"))
        skill_root = self.skill_root()
        # 管理员禁用 local_exec 时如实告诉模型「脚本无法执行」（不虚构执行能力）。
        from runtime.local_exec import local_exec_enabled

        # 先物化、再拼提示词：提示词里的「已落盘」目录必须来自真实落盘结果
        # （v1.3.5 FIX-SKILL-WORKDIR-UX：旧顺序让提示词承诺了物化器从不创建的目录）。
        sync = self._sync_workspace_skills(profile) or {}
        prompt = build_system_prompt(
            profile, provider=identity, truncate=True, skill_root=str(skill_root),
            exec_enabled=local_exec_enabled(body),
            skill_dirs=sync.get("skills"), exec_skills=sync.get("exec_skills"),
        )
        # 发布期已拒绝超长；走到截断说明配置绕过了 Console（手工落盘/历史数据），如实告警。
        if TRUNCATION_MARKER in prompt:
            logger.warning(
                "profile system_prompt truncated to %d chars (version=%s)",
                PROFILE_PROMPT_MAX_CHARS,
                self.applied_version_id(),
            )
        self._system_prompt = prompt
        return prompt

    # --- 技能制品落盘（t_a7e0a397）---
    def workspace_root(self) -> Path:
        """工作区根：``FA_RUNTIME_WORKSPACE`` 优先（compose 挂 ``/workspace``）。"""
        explicit = (os.environ.get("FA_RUNTIME_WORKSPACE", "") or "").strip()
        if explicit:
            return Path(explicit)
        return self.root.parent / "workspace"

    def skill_root(self) -> Path:
        """技能落盘目录（``<workspace>/skills``）。"""
        return self.workspace_root() / "skills"

    def _sync_workspace_skills(self, profile: dict[str, Any] | None) -> dict[str, Any]:
        """把生效 profile 的技能文件物化到工作区（结果缓存供诊断，不阻断配置收敛）。

        返回 ``SkillSyncResult.as_dict()``：调用方（提示词拼装）据此只对**真实落盘**的
        技能目录宣称「已落盘」（v1.3.5 FIX-SKILL-WORKDIR-UX）。
        """
        from runtime.skill_workspace import sync_skill_workspace

        try:
            result = sync_skill_workspace(profile, self.workspace_root())
        except Exception as exc:  # noqa: BLE001 - 落盘失败不能让配置收敛整体失败
            logger.warning("技能落盘异常: %s: %s", type(exc).__name__, exc)
            self._skill_sync = {
                "ok": False, "errors": [{"code": "SKILL_SYNC_CRASH", "detail": str(exc)}],
                "skills": [], "exec_skills": [],
            }
            return self._skill_sync
        self._skill_sync = result.as_dict()
        if not result.ok:
            logger.warning("技能落盘存在错误: %s", result.errors)
        return self._skill_sync

    def last_skill_sync(self) -> dict[str, Any] | None:
        """最近一次技能落盘结果（诊断/证据用，不含敏感信息）。"""
        return self._skill_sync

    def channel_system_prompt(self) -> str:
        """通道对话要注入的 ``system_prompt``（启动/收敛时已缓存，逐条消息不重算）。"""
        return self._system_prompt or self._refresh_channel_system_prompt()

    def last_good_version_id(self) -> str | None:
        entry = self.last_good or {}
        return entry.get("version_id")

    def apply_config(
        self,
        *,
        version_id: str,
        version_no: int,
        sha256: str,
        body: dict[str, Any],
        change_class: str,
        previous_version_id: str | None = None,
    ) -> dict[str, Any]:
        """应用新配置（双阶段第二阶段落盘）。

        M-06：``applied`` 与 ``last_good`` 是**两个指针**。落盘只推进 ``applied``；
        ``last_good`` 只会在健康观察窗口确认后由 :meth:`confirm_healthy` 推进，
        因此「应用了坏版本 → 回滚」时回退目标是真正的上一良好版本，而不是刚写下的坏版本。
        """
        now = utc_now()
        entry = {
            "version_id": version_id,
            "version_no": version_no,
            "sha256": sha256,
            "change_class": change_class,
            "body": body,
            "applied_at": now,
        }
        previous_applied = self._config.get("applied") or {}
        self._config["applied"] = entry
        self._config.pop("unhealthy_version_id", None)
        # N-11：新版本重新开始计数，避免旧版本的连续失败串味。
        self._execution_failures = 0
        if not self._config.get("last_good"):
            # 首次配置：没有「上一良好版本」可回退，以当前版本作为唯一基线并标记待确认。
            self._config["last_good"] = {**entry, "promoted_at": None, "bootstrap": True}
        self._config["pending_good_version_id"] = version_id
        self._config["pending_good_since"] = now
        self._config.pop("pending_good_deadline", None)
        if self.good_observation_seconds > 0:
            self._config["pending_good_deadline"] = (
                datetime.now(timezone.utc).timestamp() + self.good_observation_seconds
            )
        self._config["last_error"] = None
        history = self._config.setdefault("history", [])
        history.append(
            {
                "version_id": version_id,
                "sha256": sha256,
                "result": "applied",
                "change_class": change_class,
                "previous_version_id": previous_version_id
                or (previous_applied.get("version_id") or None),
                "at": now,
            }
        )
        self._config["history"] = history[-20:]
        self._atomic_write(self._config_path, self._config)
        # 配置收敛：profile 拼装结果随新 body 一起刷新（人类指令 t_e8b3677c 第 3 点）。
        self._refresh_channel_system_prompt()
        return entry

    # --- last_good 双指针（M-06） ---
    @property
    def pending_good_version_id(self) -> str | None:
        return self._config.get("pending_good_version_id")

    @property
    def unhealthy_version_id(self) -> str | None:
        return self._config.get("unhealthy_version_id")

    @property
    def execution_failure_streak(self) -> int:
        """当前版本的连续执行失败次数（N-11 健康信号的可观测口径）。"""
        return self._execution_failures

    def pending_good_ready(self, *, now_ts: float | None = None) -> bool:
        """健康观察窗口是否已到期（未设置窗口时视为到期，由调用方显式确认）。"""
        pending = self.pending_good_version_id
        if not pending:
            return False
        if (self.applied or {}).get("version_id") != pending:
            return False
        deadline = self._config.get("pending_good_deadline")
        if deadline is None:
            return True
        now_ts = datetime.now(timezone.utc).timestamp() if now_ts is None else now_ts
        return now_ts >= float(deadline)

    def confirm_healthy(self, version_id: str | None = None) -> dict[str, Any] | None:
        """确认版本健康 → 推进 last_good（应用成功后经过观察窗口才调用）。"""
        applied = self.applied or {}
        target = version_id or applied.get("version_id")
        if not target or not applied:
            return None
        if applied.get("version_id") != target:
            # 迟到的确认：已被下一版本替换，不能把 last_good 指回旧版本。
            return None
        entry = {**applied, "promoted_at": utc_now()}
        entry.pop("bootstrap", None)
        self._config["last_good"] = entry
        if self._config.get("pending_good_version_id") == target:
            self._config.pop("pending_good_version_id", None)
            self._config.pop("pending_good_since", None)
            self._config.pop("pending_good_deadline", None)
        if self._config.get("unhealthy_version_id") == target:
            self._config.pop("unhealthy_version_id", None)
        history = self._config.setdefault("history", [])
        history.append({"version_id": target, "result": "last_good_promoted",
                        "at": entry["promoted_at"]})
        self._config["history"] = history[-20:]
        self._atomic_write(self._config_path, self._config)
        self._refresh_channel_system_prompt()
        return entry

    def mark_unhealthy(self, *, error_code: str = "RUNTIME_UNHEALTHY") -> None:
        """版本已应用但运行异常：标记后 ``effective_config`` 回退到 last_good。"""
        applied = self.applied or {}
        if not applied.get("version_id"):
            return
        self._config["unhealthy_version_id"] = applied["version_id"]
        self._config.pop("pending_good_version_id", None)
        self._config.pop("pending_good_deadline", None)
        history = self._config.setdefault("history", [])
        history.append({"version_id": applied["version_id"], "result": "unhealthy",
                        "error_code": error_code, "at": utc_now()})
        self._config["history"] = history[-20:]
        self._atomic_write(self._config_path, self._config)
        # 生效配置回退到 last_good → profile 也必须跟着回退（人类指令 t_e8b3677c）。
        self._refresh_channel_system_prompt()

    def note_execution_result(self, *, success: bool, suspended: bool = False) -> str | None:
        """N-11：把运行期执行结果接入健康信号。

        连续失败达到 :attr:`health_failure_threshold` 时把当前 ``applied`` 版本标记为异常
        （``effective_config`` 立即回退 last_good，观察窗口也不再推进 last_good）；
        成功一次即清零，阈值 ``<= 0`` 表示关闭该信号。返回触发的错误码或 ``None``。

        ``suspended=True``（审批挂起）是**正常业务流**，既不是成功也不是失败：不计入
        连续失败、也不清零（MAJOR-2：3 次挂起不该把配置版本判成不健康并回退上一版）。
        """
        if suspended:
            return None
        if success:
            self._execution_failures = 0
            return None
        if self.health_failure_threshold <= 0:
            return None
        self._execution_failures += 1
        if self._execution_failures < self.health_failure_threshold:
            return None
        applied_version = self.applied_version_id()
        if not applied_version or self.unhealthy_version_id == applied_version:
            return None
        self.mark_unhealthy(error_code="RUNNER_EXECUTION_FAILURES")
        return "RUNNER_EXECUTION_FAILURES"

    def rollback_to_last_good(self) -> dict[str, Any] | None:
        """本地回退：``applied`` 回到 last_good，供后续对账与重连使用。"""
        last_good = self.last_good
        if not last_good:
            return None
        self._config["applied"] = dict(last_good)
        self._config.pop("unhealthy_version_id", None)
        self._config.pop("pending_good_version_id", None)
        self._config.pop("pending_good_deadline", None)
        history = self._config.setdefault("history", [])
        history.append({"version_id": last_good.get("version_id"),
                        "result": "rolled_back_local", "at": utc_now()})
        self._config["history"] = history[-20:]
        self._atomic_write(self._config_path, self._config)
        # 本地回退等同一次配置收敛：profile 拼装结果跟着 applied 回退。
        self._refresh_channel_system_prompt()
        return self._config["applied"]


    def record_failure(
        self, *, version_id: str, error_code: str, message: str, sha256: str | None = None
    ) -> None:
        now = utc_now()
        self._config["last_error"] = {
            "version_id": version_id,
            "error_code": error_code,
            "message": message[:500],
            "sha256": sha256,
            "at": now,
        }
        history = self._config.setdefault("history", [])
        history.append(
            {"version_id": version_id, "result": "failed", "error_code": error_code, "at": now}
        )
        self._config["history"] = history[-20:]
        self._atomic_write(self._config_path, self._config)

    def config_summary(self) -> dict[str, Any]:
        applied = self.applied or {}
        last_good = self.last_good or {}
        return {
            "applied_version_id": applied.get("version_id"),
            "applied_version_no": applied.get("version_no"),
            "applied_sha256": applied.get("sha256"),
            "applied_at": applied.get("applied_at"),
            "change_class": applied.get("change_class"),
            "last_good_version_id": last_good.get("version_id"),
            "last_good_promoted_at": last_good.get("promoted_at"),
            "pending_good_version_id": self.pending_good_version_id,
            "unhealthy_version_id": self.unhealthy_version_id,
            "execution_failure_streak": self._execution_failures,
            "health_failure_threshold": self.health_failure_threshold,
            "effective_config_sha256": self.effective_sha256(),
            "last_error": self.last_error,
            # RT-001：最近一次启动期 Schema 校验的结论（状态如实，不隐瞒拒绝原因）。
            "startup_validation": self.startup_validation,
        }

    # --- 启动期 Schema 校验（RT-001） ---
    def validate_startup(
        self, *, runtime_id: str, declared_runtime_id: str | None = None
    ) -> "StartupValidation":
        """读缓存配置 + Runtime ID 做 Schema 校验（RT-001）。

        - 合法 → ``status=valid``；
        - applied 非法但 last_good 合法 → 回退 last_good 并继续服务（``fallback_last_good``）；
        - 无任何缓存配置 → 按环境变量引导（``env_bootstrap``）；
        - 其余 → ``ok=False``（调用方必须拒绝启动 / 拒绝执行），错误落到
          ``startup.json`` 与 ``config.json`` 的 ``last_error``，日志带明确错误码。
        """
        from runtime.startup_validation import (
            STARTUP_FALLBACK_CODE,
            STARTUP_INVALID_CODE,
            RUNTIME_ID_INVALID_CODE,
            StartupValidation,
            config_errors,
            runtime_id_errors,
            utc_now as _now,
        )

        errors_id = runtime_id_errors(runtime_id, declared=declared_runtime_id)
        applied = self._config.get("applied") or {}
        last_good = self._config.get("last_good") or {}
        applied_body = applied.get("body") if isinstance(applied.get("body"), dict) else None
        last_good_body = last_good.get("body") if isinstance(last_good.get("body"), dict) else None

        ok = False
        status = "invalid"
        source = "none"
        version_id: str | None = None
        fallback_from: str | None = None
        errors: list[str] = list(errors_id)
        applied_errors: list[str] = []

        if applied_body is not None:
            applied_errors = config_errors(applied_body)
            if not applied_errors and not errors_id:
                ok, status, source = True, "valid", "applied"
                version_id = applied.get("version_id")
            elif (
                last_good_body is not None
                and last_good.get("version_id")
                and last_good.get("version_id") != applied.get("version_id")
            ):
                last_good_errors = config_errors(last_good_body)
                if not last_good_errors and not errors_id:
                    # applied 坏、last_good 好：回退继续服务（RT-006/AT-011）。
                    fallback_from = applied.get("version_id")
                    self._config["unhealthy_version_id"] = applied.get("version_id")
                    self._config["last_error"] = {
                        "code": STARTUP_INVALID_CODE,
                        "message": "; ".join(applied_errors[:5]),
                        "version_id": applied.get("version_id"),
                        "at": _now(),
                        "fallback_version_id": last_good.get("version_id"),
                    }
                    self._atomic_write(self._config_path, self._config)
                    self._refresh_channel_system_prompt()
                    ok, status, source = True, "fallback_last_good", "last_good"
                    version_id = last_good.get("version_id")
                else:
                    errors.extend(applied_errors or last_good_errors)
            else:
                errors.extend(applied_errors)
        elif last_good_body is not None:
            last_good_errors = config_errors(last_good_body)
            if not last_good_errors and not errors_id:
                ok, status, source = True, "valid", "last_good"
                version_id = last_good.get("version_id")
            else:
                errors.extend(last_good_errors)
        elif not errors_id:
            # 首次引导：没有缓存配置，按环境变量/内置默认解析 Provider。
            from runtime.config_store import resolve_provider_identity

            identity = resolve_provider_identity(None)
            if identity["base_url"] and identity["model"]:
                ok, status, source = True, "env_bootstrap", "env"
            else:
                errors.append("provider: 无缓存配置且环境变量无法解析出端点/模型")

        code = None
        if not ok:
            code = (
                RUNTIME_ID_INVALID_CODE
                if errors and all(item.startswith(RUNTIME_ID_INVALID_CODE) for item in errors)
                else STARTUP_INVALID_CODE
            )
        validation = StartupValidation(
            ok=ok,
            status=status,
            source=source,
            runtime_id=runtime_id,
            checked_at=_now(),
            errors=errors,
            applied_errors=applied_errors,
            version_id=version_id,
            fallback_from_version_id=fallback_from,
            code=code,
        )
        self.startup_validation = validation.as_dict()
        try:
            self._atomic_write(self._startup_path, self.startup_validation)
        except OSError:  # pragma: no cover - 磁盘不可写不应改变启动结论
            logger.warning("failed to persist startup validation", exc_info=True)
        if ok and status == "fallback_last_good":
            logger.warning(
                "%s runtime=%s applied=%s invalid (%s) → fallback last_good=%s",
                STARTUP_FALLBACK_CODE,
                runtime_id,
                fallback_from,
                "; ".join(applied_errors[:3]),
                version_id,
            )
        elif not ok:
            logger.error(
                "%s runtime=%s status=%s fields=%s",
                STARTUP_INVALID_CODE,
                runtime_id,
                status,
                "; ".join(errors[:8]),
            )
        return validation

    # --- 设备凭证 ---
    def load_credential(self) -> dict[str, Any] | None:
        if not self._credential_path.exists():
            return None
        try:
            return json.loads(self._credential_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def save_credential(self, payload: dict[str, Any]) -> None:
        self._atomic_write(self._credential_path, payload, mode=0o600)

    # --- Session ---
    @staticmethod
    def _session_file(directory: Path, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]
        return directory / f"{digest}.json"

    def append_session_turn(
        self, session_key: str, messages: list[dict[str, Any]], *, test: bool = False
    ) -> dict[str, Any]:
        if not session_key:
            return {}
        directory = self.root / ("test_sessions" if test else "sessions")
        path = self._session_file(directory, session_key)
        record = {"session_key": session_key, "messages": [], "updated_at": utc_now()}
        if path.exists():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        record["messages"] = (record.get("messages") or []) + [
            {"role": message.get("role"), "content": message.get("content")}
            for message in messages
            if message.get("role") in {"user", "assistant", "system"} and message.get("content")
        ]
        record["updated_at"] = utc_now()
        self._atomic_write(path, record)
        return record

    def get_session(self, session_key: str, *, test: bool = False) -> dict[str, Any] | None:
        directory = self.root / ("test_sessions" if test else "sessions")
        path = self._session_file(directory, session_key)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def session_messages(
        self, session_key: str, *, limit: int = 60, test: bool = False
    ) -> list[dict[str, Any]]:
        """恢复最近历史（ME-002）；只返回 user/assistant/system 纯文本消息。"""
        record = self.get_session(session_key, test=test)
        if not record:
            return []
        messages = record.get("messages") or []
        return [
            {"role": m.get("role"), "content": m.get("content")}
            for m in messages[-limit:]
            if m.get("role") in {"user", "assistant", "system"} and m.get("content")
        ]

    def append_session_receipt(
        self, session_key: str, receipt: dict[str, Any], *, test: bool = False
    ) -> dict[str, Any]:
        """把**不进入模型历史**的会话回执追加到会话记录（AUD-007）。

        为什么单独一层：审批执行失败是可重试的，把「用户指令 + 失败提示」写进
        ``messages`` 会让重试时的 ``history + messages[-1:]`` 把同一指令注入两次
        （BUG-R3-001/MINOR-01 的既有约束）。因此失败回执照旧**不落 messages**，
        但必须落进会话记录（``receipts``），会话侧与 ``/v1/sessions`` 才能核验
        「这次审批最后怎么了」。
        """
        if not session_key:
            return {}
        directory = self.root / ("test_sessions" if test else "sessions")
        path = self._session_file(directory, session_key)
        record = {"session_key": session_key, "messages": [], "updated_at": utc_now()}
        if path.exists():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        record["receipts"] = (record.get("receipts") or []) + [dict(receipt)]
        record["updated_at"] = utc_now()
        self._atomic_write(path, record)
        return record

    def session_receipts(self, session_key: str, *, test: bool = False) -> list[dict[str, Any]]:
        """会话回执序列（审批终态回执；不进模型历史）。"""
        record = self.get_session(session_key, test=test) or {}
        return [dict(item) for item in (record.get("receipts") or []) if isinstance(item, dict)]

    def reset_session(self, session_key: str, *, test: bool = False) -> dict[str, Any]:
        """``/new``：清空会话历史但保留 Session 记录与恢复标记。"""
        directory = self.root / ("test_sessions" if test else "sessions")
        path = self._session_file(directory, session_key)
        record = {
            "session_key": session_key,
            "messages": [],
            # AUD-007：``/new`` 视同清空会话 —— 审批回执序列一起清掉，避免下一段
            # 对话还挂着上一段任务的「执行失败/被拒」痕迹。
            "receipts": [],
            "reset_at": utc_now(),
            "updated_at": utc_now(),
        }
        self._atomic_write(path, record)
        return record

    def session_count(self, *, test: bool = False) -> int:
        directory = self.root / ("test_sessions" if test else "sessions")
        return len(list(directory.glob("*.json")))

    # --- 遥测缓冲 ---
    def record_execution(
        self,
        *,
        model_calls: int,
        tool_rounds: int,
        ttft_ms: int | None,
        ttfv_ms: int | None,
        total_ms: int,
        success: bool,
        recovery_calls: int = 0,
        dry_run: bool = False,
        suspended: bool = False,
    ) -> None:
        bucket = utc_now()[:16] + ":00Z"  # 分钟桶
        self._metrics_seq += 1
        self.metrics_buffer.append(
            {
                "_seq": self._metrics_seq,
                "bucket_start": bucket,
                "sample_count": 1,
                # MAJOR-2：审批挂起既不是成功也不是失败（等人确认的正常业务流），
                # 两个计数都不加，另用 ``suspended`` 标记，避免污染失败率/告警。
                "success_count": 1 if (success and not suspended) else 0,
                "error_count": 1 if (not success and not suspended) else 0,
                "suspended": bool(suspended),
                "ttft_p95_ms": ttft_ms,
                "ttfv_p95_ms": ttfv_ms,
                "total_p95_ms": total_ms,
                "model_calls_avg": float(model_calls),
                "tool_rounds_avg": float(tool_rounds),
                "recovery_calls": recovery_calls,
                # FR-013：Dry Run 是「模拟执行」，样本上必须可辨，否则聚合指标会把
                # 演练流量算进生产效应（Console 侧不读该键，仅随样本文本保留）。
                "dry_run": bool(dry_run),
            }
        )

        if len(self.metrics_buffer) > MAX_METRICS_BUFFER:
            overflow = len(self.metrics_buffer) - MAX_METRICS_BUFFER
            del self.metrics_buffer[:overflow]
            self.metrics_dropped += overflow

    def peek_metrics(self, limit: int = 100) -> list[dict[str, Any]]:
        """读取待上报样本但**不出队**（C-03：确认后出队）。

        控制面 NACK/断连时样本仍留在缓冲，下一轮重发；旧实现是"取出即丢弃"，
        一次失败就永久丢数据。
        """
        return [dict(item) for item in self.metrics_buffer[:limit]]

    def ack_metrics(self, samples: list[dict[str, Any]]) -> int:
        """控制面确认后出队；返回移除条数。"""
        seqs = {item.get("_seq") for item in samples if item.get("_seq") is not None}
        if not seqs:
            return 0
        before = len(self.metrics_buffer)
        self.metrics_buffer = [
            item for item in self.metrics_buffer if item.get("_seq") not in seqs
        ]
        return before - len(self.metrics_buffer)

    def drain_metrics(self, limit: int = 100) -> list[dict[str, Any]]:
        """兼容旧调用的「取出即出队」；控制面请用 peek_metrics + ack_metrics。"""
        batch = self.peek_metrics(limit)
        self.ack_metrics(batch)
        return batch

    def metrics_depth(self) -> int:
        return len(self.metrics_buffer)

    # --- 工具审计上报缓冲（v1.2 F2 W1-4） ---
    def record_tool_audit(self, event: dict[str, Any]) -> int:
        """入队一条待上报的 ``TOOL_AUDIT`` 事件；返回内部序号。

        与遥测一样是**内存队列**：本地 JSONL 才是留档载体（``runtime.tool_audit``），
        这里只负责「Console 确认前可重发」。超限丢最旧的（本地文件仍在）。
        """
        self._tool_audit_seq += 1
        item = dict(event)
        item["_seq"] = self._tool_audit_seq
        self.tool_audit_buffer.append(item)
        if len(self.tool_audit_buffer) > MAX_TOOL_AUDIT_BUFFER:
            overflow = len(self.tool_audit_buffer) - MAX_TOOL_AUDIT_BUFFER
            del self.tool_audit_buffer[:overflow]
            self.tool_audit_dropped += overflow
        return self._tool_audit_seq

    def peek_tool_audits(self, limit: int = 32) -> list[dict[str, Any]]:
        """读取待上报事件但**不出队**（ACK 后才出队，发送失败下轮重发）。"""
        return [dict(item) for item in self.tool_audit_buffer[: max(1, int(limit))]]

    def ack_tool_audits(self, events: list[dict[str, Any]]) -> int:
        """Console 确认后出队；返回移除条数。"""
        seqs = {item.get("_seq") for item in events if item.get("_seq") is not None}
        if not seqs:
            return 0
        before = len(self.tool_audit_buffer)
        self.tool_audit_buffer = [
            item for item in self.tool_audit_buffer if item.get("_seq") not in seqs
        ]
        return before - len(self.tool_audit_buffer)

    def tool_audit_depth(self) -> int:
        return len(self.tool_audit_buffer)
