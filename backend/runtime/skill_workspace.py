"""技能文件物化到 Runtime 工作区（t_a7e0a397「技能写了却用不了」的落盘半边）。

技能以前只是 ``system_prompt`` 里的一段文本；模型看到 SKILL.md 说「运行 scripts/x.py」
却没有任何执行手段。本模块把配置版本里内联的 ``body.profile.skill_files`` 与
``body.profile.documents[kind=SKILL]`` **物化**成真实文件：
``<workspace>/skills/<name>/scripts/x.py``、``<workspace>/skills/<name>/SKILL.md``，随后由
内置工具 ``local_exec``（每次人工审批）执行。SKILL.md 也落盘（v1.3.5 FIX-SKILL-WORKDIR-UX）
让「提示词承诺的目录」与磁盘一致：纯文档技能同样有 ``skills/<name>/``，模型传该 workdir
不会报 ``LOCAL_EXEC_WORKDIR_INVALID``。

安全边界（ME-003 / SEC-008）：

1. **路径防穿越**：目标路径必须落在工作区 ``skills/`` 子树内（逐段校验 + realpath 包含
   检查），拒绝 ``..``/绝对路径/反斜杠/符号链接逃逸；
2. **sha256 核验**：写入前按声明 sha256 复核逐字内容，不符的条目不写盘并记入 errors；
3. **版本切换清理**：只删除**本模块写过**的文件（记录在
   ``skills/.fa_manifest.json``），不碰用户/其他系统放进工作区的文件；清理后顺带删除
   空目录，避免旧版本脚本残留被模型误用；
4. **原子写**：``tmp + os.replace``，Runtime 崩溃不会留下半个脚本。

错误不会让配置收敛失败（那会把「一个坏脚本」放大成「整个 Runtime 起不来」），
而是累积到 :class:`SkillSyncResult.errors`，通过 ``RuntimeStateStore.last_skill_sync()``
可诊断。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shared.protocols.profile_prompt import document_sha256, prompt_documents
from shared.protocols.skill_artifacts import (
    SKILL_DIR_NAME,
    SkillPathError,
    is_skill_prompt_path,
    validate_skill_file_body,
    validate_skill_file_path,
)

logger = logging.getLogger("flashagent.runtime.skills")

#: 本模块写过的文件清单（相对工作区根，与内容 sha256）。
MANIFEST_NAME = ".fa_manifest.json"
MANIFEST_VERSION = 1


@dataclass(slots=True)
class SkillSyncResult:
    """一次物化的结果（可 JSON 化，便于日志/诊断暴露）。"""

    written: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    #: 已落盘（目录真实存在）的技能名 —— 提示词只对这些名字宣称「已落盘」。
    skills: list[str] = field(default_factory=list)
    #: 其中含**可执行文件**（非 SKILL.md）的技能名；``skills - exec_skills`` = 纯文档技能。
    exec_skills: list[str] = field(default_factory=list)
    workspace: str = ""

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "workspace": self.workspace,
            "skills": list(self.skills),
            "exec_skills": list(self.exec_skills),
            "doc_only_skills": [name for name in self.skills if name not in set(self.exec_skills)],
            "written": list(self.written),
            "unchanged": list(self.unchanged),
            "removed": list(self.removed),
            "errors": list(self.errors),
        }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _read_manifest(skills_dir: Path) -> dict[str, str]:
    manifest_path = skills_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return {}
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    files = payload.get("files")
    if not isinstance(files, dict):
        return {}
    return {str(key): str(value) for key, value in files.items()}


def _resolve_within(root: Path, relative: str) -> Path:
    """把相对路径解析到 ``root`` 子树内；越界/符号链接逃逸抛 :class:`SkillPathError`。"""
    candidate = (root / relative)
    resolved_root = root.resolve()
    # 逐级检查已有父目录不是符号链接（避免先建链再写穿透）
    current = root
    for part in Path(relative).parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise SkillPathError(f"技能落盘路径含符号链接，已拒绝: {relative}")
    resolved = candidate.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise SkillPathError(f"技能落盘路径越出工作区: {relative}")
    if candidate.is_symlink():
        raise SkillPathError(f"技能落盘目标已是符号链接，已拒绝: {relative}")
    return candidate


def sync_skill_workspace(
    profile: dict[str, Any] | None, workspace_root: str | Path
) -> SkillSyncResult:
    """把 ``profile.skill_files`` 物化到 ``<workspace>/skills/`` 并清理旧版本文件。

    返回 :class:`SkillSyncResult`；**不抛异常**（错误逐条记录），调用方决定是否告警。
    """
    root = Path(workspace_root)
    result = SkillSyncResult(workspace=str(root))
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result.errors.append({"code": "WORKSPACE_UNAVAILABLE", "detail": str(exc)})
        return result
    skills_dir = root / SKILL_DIR_NAME
    if skills_dir.is_symlink():
        result.errors.append(
            {"code": "SKILL_DIR_SYMLINK", "path": str(skills_dir),
             "detail": "工作区 skills/ 是符号链接，拒绝落盘"}
        )
        return result
    skills_dir.mkdir(parents=True, exist_ok=True)

    desired: dict[str, str] = {}
    raw_items = profile.get("skill_files") if isinstance(profile, dict) else None
    for entry in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(entry, dict):
            result.errors.append({"code": "SKILL_FILE_INVALID", "detail": "条目必须是对象"})
            continue
        try:
            relative = validate_skill_file_path(entry.get("path"))
            body = validate_skill_file_body(relative, entry.get("body"))
        except SkillPathError as exc:
            result.errors.append(
                {"code": "SKILL_FILE_INVALID", "path": str(entry.get("path") or ""),
                 "detail": str(exc)}
            )
            continue
        digest = document_sha256(body)
        declared = str(entry.get("sha256") or "")
        if declared and declared != digest:
            result.errors.append(
                {"code": "SKILL_FILE_SHA_MISMATCH", "path": relative,
                 "detail": f"声明 sha256={declared} 与内容 {digest} 不符，未落盘"}
            )
            continue
        desired[relative] = body

    # 2) SKILL.md 文档也物化（v1.3.5 FIX-SKILL-WORKDIR-UX）。
    #    纯文档技能（没有白名单脚本）以前在 ``skills/`` 下**没有目录**，而提示词却告诉
    #    模型「已落盘」，模型传 ``workdir=skills/<name>`` 必然 WORKDIR_INVALID。
    #    把内联文档写成 ``skills/<name>/SKILL.md``（同 sha 核验、同 manifest 管理）后，
    #    「提示词承诺的目录」与「磁盘实际目录」由同一份数据生成，且模型可 cat 原文。
    for document in prompt_documents(profile):
        path = document.get("path")
        if not is_skill_prompt_path(path):
            continue
        raw_body = document.get("body")
        if not isinstance(raw_body, str) or not raw_body.strip():
            continue  # 空文档不进 system_prompt（assemble_documents 同口径），也不落盘
        try:
            relative = validate_skill_file_path(path)
            body = validate_skill_file_body(relative, raw_body)
        except SkillPathError as exc:
            result.errors.append(
                {"code": "SKILL_DOC_INVALID", "path": str(path or ""), "detail": str(exc)}
            )
            continue
        if relative in desired:
            continue  # skill_files 已带同路径条目：以它为准（同一 sha 校验口径）
        digest = document_sha256(body)
        declared = str(document.get("sha256") or "")
        if declared and declared != digest:
            result.errors.append(
                {"code": "SKILL_DOC_SHA_MISMATCH", "path": relative,
                 "detail": f"声明 sha256={declared} 与内容 {digest} 不符，未落盘"}
            )
            continue
        desired[relative] = body

    previous = _read_manifest(skills_dir)
    for relative in sorted(desired):
        try:
            target = _resolve_within(root, relative)
        except SkillPathError as exc:
            result.errors.append(
                {"code": "SKILL_PATH_ESCAPE", "path": relative, "detail": str(exc)}
            )
            continue
        body = desired[relative]
        digest = document_sha256(body)
        if target.is_file() and not target.is_symlink():
            try:
                if target.read_text(encoding="utf-8") == body:
                    result.unchanged.append(relative)
                    continue
            except (OSError, UnicodeDecodeError):
                pass
        try:
            _atomic_write_text(target, body)
        except OSError as exc:
            result.errors.append(
                {"code": "SKILL_WRITE_FAILED", "path": relative, "detail": str(exc)}
            )
            continue
        result.written.append(relative)
        previous[relative] = digest

    # 版本切换：删除**上一版 manifest 记录过**、本版不再出现的文件（不碰其他文件）。
    for relative in sorted(set(previous) - set(desired)):
        try:
            target = _resolve_within(root, relative)
        except SkillPathError:
            previous.pop(relative, None)
            continue
        if target.is_file() and not target.is_symlink():
            try:
                target.unlink()
                result.removed.append(relative)
            except OSError as exc:
                result.errors.append(
                    {"code": "SKILL_REMOVE_FAILED", "path": relative, "detail": str(exc)}
                )
        previous.pop(relative, None)

    files = {relative: document_sha256(desired[relative]) for relative in sorted(desired)}
    try:
        _atomic_write_text(
            skills_dir / MANIFEST_NAME,
            json.dumps(
                {"version": MANIFEST_VERSION, "files": files}, ensure_ascii=False, indent=2,
                sort_keys=True,
            ),
        )
    except OSError as exc:
        result.errors.append({"code": "MANIFEST_WRITE_FAILED", "detail": str(exc)})
    _prune_empty_dirs(skills_dir)
    result.skills = sorted({path.split("/")[1] for path in desired if path.count("/") >= 2})
    result.exec_skills = sorted({
        path.split("/")[1]
        for path in desired
        if path.count("/") >= 2 and not is_skill_prompt_path(path)
    })
    if result.errors:
        logger.warning("技能落盘部分失败: %s", result.errors)
    elif result.written or result.removed:
        logger.info(
            "技能落盘完成 written=%s removed=%s skills=%s",
            result.written, result.removed, result.skills,
        )
    return result


def _prune_empty_dirs(skills_dir: Path) -> None:
    """删除技能目录下的空目录（自底向上，不删 skills/ 本身）。"""
    try:
        directories = sorted(
            (path for path in skills_dir.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        )
    except OSError:
        return
    for directory in directories:
        try:
            if not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            continue


__all__ = ["MANIFEST_NAME", "SkillSyncResult", "sync_skill_workspace"]
