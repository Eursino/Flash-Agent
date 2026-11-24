"""内置工具 ``local_exec``：在工作区内执行命令（t_a7e0a397）。

**为什么需要它**：技能以前只是 ``system_prompt`` 里的一段文本。模型读到 SKILL.md 的
「运行 scripts/x.py」时没有任何执行手段 —— 人类实测「技能写了却用不了」。
``local_exec`` 让模型真的能运行落盘到工作区的技能脚本。

安全设计（需求 §2.4 工具分级 / SEC-008 / ME-003）：

====================  ==========================================================
约束                  实现
====================  ==========================================================
风险级                ``privileged``：**每次调用**都由 ``ToolApprovalPolicy`` 在执行前
                      挂起，人工批准后才执行（拒绝 → 不执行并如实回执）
审批不可被通道开关绕过  ``approvals.ToolApprovalPolicy`` 对 privileged 有单独分支：
                      通道关闭写审批也不能直通，只有「人工批准后的重放」/ DryRun 例外
工作目录              ``workdir`` 必须是**工作区内相对路径**（realpath 包含检查，
                      拒绝绝对路径 / ``..`` / 反斜杠 / 盘符 / 符号链接逃逸）
超时                  默认 20s，上限 120s；超时对**整个进程组** SIGKILL（不会留下
                      子进程继续写文件）
输出上限              每条流 64KB，超出截断并标记 ``stdout_truncated``
环境变量              白名单（PATH/LANG/TZ/HOME=workdir/FA_WORKSPACE），不传 Provider
                      密钥等任何 ``FA_*`` 敏感变量
隔离层                **容器即隔离层**：命令在 Runtime 容器内执行，只能看到挂载进容器
                      的工作区与容器文件系统，不接触宿主（部署边界见
                      ``docs/deployment/05_runtime.md``）；本工具不做额外的
                      namespace/chroot 沙箱
效果账本              声明为写工具（``read_only=False``），由
                      ``GuardedToolExecutor`` 包装：同一 call_id 不会重复执行
====================  ==========================================================

配置开关：``tools.local_exec``（缺省 = 启用；``false`` → 工具不下发、执行端也拒绝）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any, Callable

from runtime.approvals import RISK_PRIVILEGED
from runtime.local_tools import LocalTool, register_local_tool
from runtime.media_context import resolve_workspace_root
from runtime.types import ToolCall, ToolResult

logger = logging.getLogger("flashagent.runtime.local_exec")

TOOL_NAME = "local_exec"

#: 默认/最大执行时长（秒）：超时对整个进程组 SIGKILL。
DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_TIMEOUT_SECONDS = 120.0

#: 每条输出流的保留上限（超出截断并标记）。
MAX_OUTPUT_BYTES = 64 * 1024

#: 命令字符串长度上限（防御异常 payload）。
MAX_COMMAND_CHARS = 8192

#: 允许透传给子进程的环境变量（其余一律不传，尤其是不传 Provider 密钥）。
ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "PYTHONIOENCODING",
)

DESCRIPTION = (
    "在工作区（容器内 /workspace）里执行一条 shell 命令，用于运行技能脚本"
    "（例如 python3 scripts/run.py）。workdir 只能填工作区内的相对目录（默认工作区根），"
    "命令在容器内执行，不接触宿主机。高危操作：每次调用都需要人工审批，批准后才会执行；"
    "超时会强制终止整个进程组，输出有大小上限。"
)

PARAMETERS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["command"],
    "properties": {
        "command": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_COMMAND_CHARS,
            "description": "要执行的 shell 命令（bash -lc）。相对路径以 workdir 为基准。",
        },
        "workdir": {
            "type": "string",
            "maxLength": 200,
            "description": "工作区内的相对目录（默认工作区根）；拒绝绝对路径与 .. 穿越。",
        },
        "timeout": {
            "type": "number",
            "minimum": 1,
            "maximum": MAX_TIMEOUT_SECONDS,
            "description": f"执行时长上限（秒，默认 {DEFAULT_TIMEOUT_SECONDS:.0f}）。",
        },
    },
}


# ---------------------------------------------------------------------------
# 配置开关
# ---------------------------------------------------------------------------
def local_exec_enabled(config: dict[str, Any] | None) -> bool:
    """``tools.local_exec`` 开关：缺省启用；显式 ``false`` → 管理员禁用。

    兼容历史上可能出现的对象形态 ``{"enabled": false}``（只认 ``enabled`` 键，
    其余键忽略，不因此变成「不知道怎么读 → 假装启用」）。
    """
    tools = (config or {}).get("tools")
    if not isinstance(tools, dict) or "local_exec" not in tools:
        return True
    value = tools.get("local_exec")
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        if "enabled" not in value:
            return True
        return bool(value.get("enabled"))
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return True


# ---------------------------------------------------------------------------
# 路径与命令校验
# ---------------------------------------------------------------------------
class LocalExecError(RuntimeError):
    """参数/环境校验失败（映射成结构化工具错误，不执行任何命令）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _workspace_root(workspace_root: str | Path | None) -> Path:
    root = Path(workspace_root) if workspace_root is not None else resolve_workspace_root()
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def resolve_workdir(root: Path, workdir: str | None) -> tuple[Path, str]:
    """把 ``workdir`` 解析成工作区内的绝对目录；返回 ``(绝对目录, 相对路径)``。

    拒绝：绝对路径、``~``、反斜杠、盘符、NUL、``..``/空片段、realpath 越界、非目录。
    """
    raw = str(workdir or "").strip()
    if not raw:
        return root, "."
    if len(raw) > 200:
        raise LocalExecError("LOCAL_EXEC_WORKDIR_INVALID", "workdir 过长")
    if "\\" in raw or "\x00" in raw or ":" in raw:
        raise LocalExecError("LOCAL_EXEC_WORKDIR_INVALID", "workdir 不允许反斜杠/盘符/控制字符")
    if raw.startswith("/") or raw.startswith("~"):
        raise LocalExecError("LOCAL_EXEC_WORKDIR_INVALID", "workdir 必须是工作区内相对路径")
    parts = [part for part in raw.split("/") if part]
    if any(part in {".", ".."} for part in parts):
        raise LocalExecError("LOCAL_EXEC_WORKDIR_INVALID", "workdir 不允许 . 或 .. 片段")
    candidate = root.joinpath(*parts) if parts else root
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise LocalExecError("LOCAL_EXEC_WORKDIR_ESCAPE", "workdir 解析后越出工作区，已拒绝")
    if not resolved.is_dir():
        raise LocalExecError("LOCAL_EXEC_WORKDIR_INVALID", f"workdir 不存在或不是目录: {raw}")
    relative = "." if resolved == root else resolved.relative_to(root).as_posix()
    return resolved, relative


def validate_command(command: Any) -> str:
    text = command if isinstance(command, str) else ""
    if not text.strip():
        raise LocalExecError("LOCAL_EXEC_COMMAND_INVALID", "command 不能为空")
    if len(text) > MAX_COMMAND_CHARS:
        raise LocalExecError(
            "LOCAL_EXEC_COMMAND_INVALID", f"command 超过 {MAX_COMMAND_CHARS} 字符上限"
        )
    if "\x00" in text:
        raise LocalExecError("LOCAL_EXEC_COMMAND_INVALID", "command 不允许 NUL 字符")
    return text


def resolve_timeout(value: Any) -> float:
    """timeout 参数：缺省 20s，超过上限按上限截断（不静默改成无限）。"""
    if value is None or value == "":
        return DEFAULT_TIMEOUT_SECONDS
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise LocalExecError("LOCAL_EXEC_ARGUMENT_INVALID", "timeout 必须是数字") from exc
    if seconds != seconds or seconds <= 0:  # NaN / 非正
        raise LocalExecError("LOCAL_EXEC_ARGUMENT_INVALID", "timeout 必须大于 0")
    return min(seconds, MAX_TIMEOUT_SECONDS)


def _safe_env(workdir: Path, root: Path) -> dict[str, str]:
    env = {name: os.environ[name] for name in ENV_ALLOWLIST if name in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env["HOME"] = str(workdir)
    env["FA_WORKSPACE"] = str(root)
    env["PWD"] = str(workdir)
    return env


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------
async def _read_capped(stream: asyncio.StreamReader, cap: int) -> tuple[bytes, bool]:
    buffer = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if len(buffer) < cap:
            room = cap - len(buffer)
            buffer.extend(chunk[:room])
            if len(chunk) > room:
                truncated = True
        else:
            truncated = True
    return bytes(buffer), truncated


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """对整个进程组 SIGKILL（start_new_session=True，pgid == pid）。"""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def execute_local_command(
    *,
    command: str,
    workdir: Path,
    relative_workdir: str,
    root: Path,
    timeout_seconds: float,
) -> dict[str, Any]:
    """真正跑命令；返回结构化结果（超时/log/输出都在里面，不抛）。"""
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            "/bin/bash", "-lc", command,
            cwd=str(workdir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_safe_env(workdir, root),
            start_new_session=True,
        )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return {
            "ok": False,
            "error_code": "LOCAL_EXEC_UNAVAILABLE",
            "message": f"无法启动命令执行器: {type(exc).__name__}: {exc}",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    async def _collect() -> tuple[bytes, bool, bytes, bool]:
        assert proc.stdout is not None and proc.stderr is not None
        out, err = await asyncio.gather(
            _read_capped(proc.stdout, MAX_OUTPUT_BYTES),
            _read_capped(proc.stderr, MAX_OUTPUT_BYTES),
        )
        return out[0], out[1], err[0], err[1]

    timed_out = False
    try:
        stdout, stdout_truncated, stderr, stderr_truncated = await asyncio.wait_for(
            _collect(), timeout=timeout_seconds
        )
    except (asyncio.TimeoutError, TimeoutError):
        timed_out = True
        _kill_process_group(proc)
        try:
            stdout, stdout_truncated, stderr, stderr_truncated = await asyncio.wait_for(
                _collect(), timeout=5.0
            )
        except (asyncio.TimeoutError, TimeoutError):
            stdout, stdout_truncated, stderr, stderr_truncated = b"", False, b"", False
    exit_code = await proc.wait()
    duration_ms = int((time.monotonic() - started) * 1000)
    return {
        "ok": True,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
        "workdir": relative_workdir,
        "timeout_seconds": timeout_seconds,
        "stdout": stdout.decode("utf-8", "replace"),
        "stderr": stderr.decode("utf-8", "replace"),
        "stdout_truncated": stdout_truncated,
        "stderr_truncated": stderr_truncated,
        "killed_process_group": timed_out,
    }


def _result(call_id: str, content: dict[str, Any], *, code: str | None = None) -> ToolResult:
    return ToolResult(
        call_id=call_id,
        name=TOOL_NAME,
        content=json.dumps(content, ensure_ascii=False),
        is_error=code is not None,
        error_code=code,
    )


def make_local_exec_handler(
    *,
    config_provider: Callable[[], dict[str, Any] | None],
    workspace_root: str | Path | None = None,
    workspace_root_provider: Callable[[], str | Path | None] | None = None,
) -> Callable[[dict[str, Any]], Any]:
    """构造 ``local_exec`` 处理器（配置/工作区在**调用时**解析，支持运行期收敛）。"""

    def _root_path() -> Path:
        if workspace_root_provider is not None:
            return _workspace_root(workspace_root_provider())
        return _workspace_root(workspace_root)

    async def handler(arguments: dict[str, Any], call: ToolCall | None = None) -> ToolResult:
        call_id = str(getattr(call, "id", "") or "")
        config = config_provider() or {}
        if not local_exec_enabled(config):
            return _result(
                call_id,
                {"ok": False, "error_code": "LOCAL_EXEC_DISABLED",
                 "message": "管理员已禁用本地执行工具（tools.local_exec=false）"},
                code="LOCAL_EXEC_DISABLED",
            )
        try:
            command = validate_command(arguments.get("command"))
            root = _root_path()
            workdir, relative = resolve_workdir(root, arguments.get("workdir"))
            timeout_seconds = resolve_timeout(arguments.get("timeout"))
        except LocalExecError as exc:
            return _result(call_id, {"ok": False, "error_code": exc.code,
                                     "message": exc.message}, code=exc.code)
        outcome = await execute_local_command(
            command=command, workdir=workdir, relative_workdir=relative,
            root=root, timeout_seconds=timeout_seconds,
        )
        if not outcome.get("ok"):
            return _result(
                call_id,
                {"ok": False, "error_code": outcome.get("error_code"),
                 "message": outcome.get("message")},
                code=str(outcome.get("error_code") or "LOCAL_EXEC_UNAVAILABLE"),
            )
        if outcome.get("timed_out"):
            return _result(
                call_id,
                {"ok": False, "error_code": "LOCAL_EXEC_TIMEOUT",
                 "message": f"命令超过 {timeout_seconds:.0f}s，已强制终止整个进程组（SIGKILL）",
                 **outcome},
                code="LOCAL_EXEC_TIMEOUT",
            )
        logger.info(
            "local_exec exit=%s workdir=%s duration_ms=%s truncated=%s",
            outcome.get("exit_code"), relative, outcome.get("duration_ms"),
            outcome.get("stdout_truncated") or outcome.get("stderr_truncated"),
        )
        return _result(call_id, outcome)

    return handler


def register_local_exec_tool(
    *,
    config_provider: Callable[[], dict[str, Any] | None],
    workspace_root: str | Path | None = None,
    workspace_root_provider: Callable[[], str | Path | None] | None = None,
) -> LocalTool:
    """注册内置工具（覆盖同名注册，便于测试夹具重复调用）。"""
    return register_local_tool(
        TOOL_NAME,
        make_local_exec_handler(
            config_provider=config_provider,
            workspace_root=workspace_root,
            workspace_root_provider=workspace_root_provider,
        ),
        description=DESCRIPTION,
        parameters=PARAMETERS,
        read_only=False,
        risk_level=RISK_PRIVILEGED,
        enabled_for=local_exec_enabled,
    )


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_OUTPUT_BYTES",
    "MAX_TIMEOUT_SECONDS",
    "PARAMETERS",
    "TOOL_NAME",
    "LocalExecError",
    "execute_local_command",
    "local_exec_enabled",
    "make_local_exec_handler",
    "register_local_exec_tool",
    "resolve_timeout",
    "resolve_workdir",
    "validate_command",
]
