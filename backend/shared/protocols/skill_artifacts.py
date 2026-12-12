"""技能制品（SKILL.md + 技能脚本）的共享约束：上传（SEC-008）与落盘（ME-003）。

**背景**（人类实测 t_a7e0a397）：技能以前只是 ``system_prompt`` 里的一段文本，模型
看到「运行 scripts/x.py」也无从执行。现在技能制品除了 ``skills/<name>/SKILL.md``
文档，还可以包含**脚本文件**（``skills/<name>/scripts/x.py``），发布配置时随
``body.profile.skill_files`` 内联下发，Runtime 配置收敛时物化到工作区
``<workspace>/skills/<name>/``，再由内置工具 ``local_exec``（每次人工审批）执行。

本模块只做纯函数约束，Console（上传校验）与 Runtime（落盘）共用同一套口径：

1. 脚本扩展名白名单（:data:`SKILL_SCRIPT_EXTENSIONS`）—— 只允许可被显式解释器执行的
   文本脚本，不收二进制/可执行位；
2. 单文件大小上限（:data:`MAX_SKILL_FILE_BYTES`，与 resource_service 的 256KB 同源）；
3. 路径必须是 ``skills/<name>[/<sub>]/<file>`` 的安全相对路径：禁止绝对路径、``..``、
   反斜杠、盘符、控制字符（防目录穿越 ME-003 / SEC-008）；
4. 技能名只允许 ``[a-z0-9][a-z0-9._-]*``，避免落盘时出现奇怪目录名。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import PurePosixPath

#: 技能目录名（工作区内相对路径）。
SKILL_DIR_NAME = "skills"

#: 技能入口文档（会被内联进 system_prompt）。
SKILL_FILE_NAME = "SKILL.md"

#: 技能脚本扩展名白名单（只收文本脚本；执行一律经过 local_exec 审批）。
SKILL_SCRIPT_EXTENSIONS: tuple[str, ...] = (".py", ".sh", ".js", ".mjs")

#: 单个技能文件大小上限（与 ``console.services.resource_service`` 一致，256KB）。
MAX_SKILL_FILE_BYTES = 256 * 1024

#: 单次配置版本内联的技能文件条数上限（防御异常数据）。
MAX_SKILL_FILES = 64

#: 技能相对路径的最大层级（skills/name/a/b/c/file = 6 段）。
MAX_SKILL_PATH_SEGMENTS = 6

#: 技能名允许的字符（与前端目录命名一致）。
_SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")

#: 路径里允许的字符（与 resource_service 的 _SAFE_PATH 同源）。
_SAFE_PATH = re.compile(r"^[A-Za-z0-9._/-]+$")


class SkillPathError(ValueError):
    """技能路径非法（上传映射为 400，落盘侧直接拒绝写入）。"""


def split_skill_path(path: str | None) -> tuple[str, str]:
    """``skills/<name>/<rest>`` → ``(name, rest)``；不符合结构抛 :class:`SkillPathError`。"""
    candidate = str(path or "").strip()
    parts = candidate.split("/")
    if len(parts) < 3 or parts[0] != SKILL_DIR_NAME:
        raise SkillPathError(f"技能路径必须是 {SKILL_DIR_NAME}/<name>/<file>: {candidate!r}")
    name = parts[1]
    if not _SKILL_NAME.match(name):
        raise SkillPathError(f"技能名非法: {name!r}")
    return name, "/".join(parts[2:])


def is_skill_prompt_path(path: str | None) -> bool:
    """``skills/<name>/SKILL.md`` 才是要注入对话的技能文档。"""
    candidate = str(path or "")
    if not candidate.startswith(SKILL_DIR_NAME + "/") or not candidate.endswith(SKILL_FILE_NAME):
        return False
    middle = candidate[len(SKILL_DIR_NAME) + 1: -len(SKILL_FILE_NAME)]
    return middle.endswith("/") and len(middle.rstrip("/")) > 0


def is_skill_asset_path(path: str | None) -> bool:
    """技能目录下的**非 SKILL.md 文件**（脚本等），即随技能一起落盘的附加文件。"""
    candidate = str(path or "")
    if not candidate.startswith(SKILL_DIR_NAME + "/"):
        return False
    if is_skill_prompt_path(candidate):
        return False
    try:
        split_skill_path(candidate)
    except SkillPathError:
        return False
    return True


def suffix_of(path: str | None) -> str:
    return PurePosixPath(str(path or "")).suffix.lower()


def is_allowed_skill_script(path: str | None) -> bool:
    """技能脚本：在 ``skills/<name>/`` 下且扩展名在白名单内。"""
    return is_skill_asset_path(path) and suffix_of(path) in SKILL_SCRIPT_EXTENSIONS


def validate_skill_file_path(path: str | None) -> str:
    """校验技能文件路径并返回规范形式；非法抛 :class:`SkillPathError`。"""
    candidate = str(path or "").strip()
    if not candidate:
        raise SkillPathError("技能文件路径不能为空")
    if len(candidate) > 200:
        raise SkillPathError("技能文件路径过长")
    if "\\" in candidate or "\x00" in candidate or ":" in candidate:
        raise SkillPathError("技能文件路径不允许反斜杠/盘符/控制字符")
    if candidate.startswith("/") or candidate.startswith("~"):
        raise SkillPathError("技能文件路径必须是相对路径")
    if not _SAFE_PATH.match(candidate):
        raise SkillPathError("技能文件路径含不允许的字符")
    parts = candidate.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise SkillPathError("技能文件路径不允许空片段、. 或 ..")
    if len(parts) > MAX_SKILL_PATH_SEGMENTS:
        raise SkillPathError("技能文件路径层级过深")
    split_skill_path(candidate)  # 结构 + 技能名校验
    return candidate


def validate_skill_file_body(path: str | None, body: str | None) -> str:
    """校验技能文件内容（文本、非空、大小上限、无 NUL）；返回原内容。"""
    text = body if isinstance(body, str) else ""
    if not text.strip():
        raise SkillPathError("技能文件内容不能为空")
    if "\x00" in text:
        raise SkillPathError("技能文件内容不允许 NUL 字符（只收文本脚本）")
    size = len(text.encode("utf-8"))
    if size > MAX_SKILL_FILE_BYTES:
        raise SkillPathError(f"技能文件超过 {MAX_SKILL_FILE_BYTES} 字节上限（实测 {size}）")
    if suffix_of(path) in SKILL_SCRIPT_EXTENSIONS and "%PDF-" in text[:8]:
        raise SkillPathError("技能脚本必须是文本脚本，不收二进制内容")
    return text


def sha256_text(text: str) -> str:
    """技能制品 sha256 口径（UTF-8 文本，与 profile_prompt.document_sha256 同源）。"""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def skill_file_payload(path: str, body: str, *, version: int = 1) -> dict[str, object]:
    """把一件技能文件固化成可内联/可核验的结构（path + version + sha256 + body）。"""
    normalized = validate_skill_file_path(path)
    text = validate_skill_file_body(normalized, body)
    return {
        "path": normalized,
        "version": int(version),
        "sha256": sha256_text(text),
        "body": text,
    }


__all__ = [
    "MAX_SKILL_FILES",
    "MAX_SKILL_FILE_BYTES",
    "MAX_SKILL_PATH_SEGMENTS",
    "SKILL_DIR_NAME",
    "SKILL_FILE_NAME",
    "SKILL_SCRIPT_EXTENSIONS",
    "SkillPathError",
    "is_allowed_skill_script",
    "is_skill_asset_path",
    "is_skill_prompt_path",
    "sha256_text",
    "skill_file_payload",
    "split_skill_path",
    "suffix_of",
    "validate_skill_file_body",
    "validate_skill_file_path",
]
