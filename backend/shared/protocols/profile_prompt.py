"""Profile（SOUL → AGENTS → Skills）注入对话的拼装单一事实源（人类指令 t_e8b3677c）。

Console 发布配置版本时把**已发布**制品内联进 ``body.profile``（结构见
``console.services.profile_inline_service``）；Runtime 在通道对话里用本模块把内联内容
拼成 ``system_prompt``：

    SOUL 文档 → AGENTS 文档 → 各 ``skills/*/SKILL.md``
      ├─ 每段之前一行 ``<!-- profile: KIND path vN sha256=... -->`` 便于取证/回归定位；
      └─ 段与段之间用 ``SECTION_SEPARATOR``（一行 ``---``）隔开。

末尾追加**模型自述行**（运行时常量，不写死在代码里）：

    你当前使用 {vendor} 的 {model}（endpoint {base_url}）；被问到用什么模型时如实回答这个标识。

- ``vendor`` 取 ``shared.protocols.providers.VENDOR_SPECS[...].label``（Provider 预设标识），
  未显式配置时按 base_url/model 推断，因此**换模型/换供应商只改配置，不改代码**；
- ``model`` / ``base_url`` 与 ``runtime/service.py::_execute`` 实际使用的取值同源
  （见 ``runtime.config_store.resolve_provider_identity``）。

超长（>65536）策略（第 5 点，已文档化在 ``docs/fix_log_backend_profile_injection_20261124.md``）：

1. **发布校验期拒绝**（首选，也是线上唯一会发生的路径）：Console 在发布时按真实内联内容
   拼装一次，超限直接 400 ``PROFILE_PROMPT_TOO_LONG``（错误里带实测字符数与上限），
   该版本不会进入线上配置；
2. **运行期兜底截断**（``truncate=True``）：只有「历史配置/手工落盘 body」才会走到这里。
   文档段按上限截断并追加 ``TRUNCATION_MARKER``，**模型自述行永远保留**（它是「你用什么
   模型」的唯一真源，被截掉会让回答失真）。

本模块只做纯字符串处理，不依赖 DB/网络，Console 与 Runtime 共用同一条实现。
"""

from __future__ import annotations

import hashlib
from typing import Any, Iterable

from shared.protocols.providers import VENDOR_SPECS, detect_vendor, normalize_vendor
from shared.protocols.skill_artifacts import (
    SKILL_DIR_NAME,
    SKILL_FILE_NAME,
    is_skill_asset_path,
    is_skill_prompt_path,
    validate_skill_file_path,
    validate_skill_file_body,
)

#: ``ExecuteRequest.system_prompt`` 的上限（``runtime/service.py`` 同值）。
PROFILE_PROMPT_MAX_CHARS = 65536

#: 段落分隔行：一行 ``---``，前后各一个空行。
SECTION_SEPARATOR = "\n\n---\n\n"

#: 每段文档前的一行可追溯标记（HTML 注释，模型不会把它当指令）。
DOCUMENT_HEADER = "<!-- profile: {kind} {path} v{version} sha256={sha256} -->"

#: 拼装顺序（人类指令第 3 点）：SOUL → AGENTS → 各 SKILL。
DOCUMENT_ORDER: tuple[str, ...] = ("SOUL", "AGENTS", "SKILL")

#: Skills 只认 ``skills/*/SKILL.md``（人类指令第 2 点）。
#: 单一事实源：``shared.protocols.skill_artifacts.is_skill_prompt_path``。
SKILL_PATH_PREFIX = SKILL_DIR_NAME + "/"

#: 运行期兜底截断时追加的墓碑。
TRUNCATION_MARKER = "\n\n…[profile 超出 65536 字符上限，已截断]"

#: 模型自述行模板（第 4 点，逐字口径）。
IDENTITY_LINE_TEMPLATE = (
    "你当前使用 {vendor} 的 {model}（endpoint {base_url}）；"
    "被问到用什么模型时如实回答这个标识。"
)

#: provider 段缺省时的 vendor 展示名（模型自述行不能因为配置缺字段就空着）。
UNKNOWN_VENDOR_LABEL = "未知供应商"


class ProfilePromptError(ValueError):
    """内联 profile 结构非法（映射为 400）。"""

    code = "PROFILE_PROMPT_INVALID"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ProfilePromptTooLong(ProfilePromptError):
    """拼装结果超过 ``PROFILE_PROMPT_MAX_CHARS``（发布期拒绝，映射为 400）。"""

    code = "PROFILE_PROMPT_TOO_LONG"

    def __init__(self, chars: int, *, limit: int = PROFILE_PROMPT_MAX_CHARS,
                 details: dict[str, Any] | None = None) -> None:
        payload = {"chars": chars, "limit": limit, **(details or {})}
        super().__init__(
            f"Profile 拼装后 {chars} 字符，超过 system_prompt 上限 {limit}"
            "（请精简 SOUL/AGENTS/Skills 或拆分 profile）",
            details=payload,
        )
        self.chars = chars
        self.limit = limit


def is_prompt_document(document: dict[str, Any]) -> bool:
    """该内联文档是否参与 system_prompt 拼装（USER/MEMORY/OTHER 不注入）。"""
    kind = str(document.get("kind") or "").strip().upper()
    if kind == "SOUL" or kind == "AGENTS":
        return True
    if kind == "SKILL":
        return is_skill_prompt_path(document.get("path"))
    return False


def profile_skill_files(profile: dict[str, Any] | None) -> list[dict[str, Any]]:
    """``body.profile.skill_files``：随技能落盘的组成文件（脚本等，逐条校验）。

    非法条目（路径穿越/非白名单扩展名/内容超限/sha 不符）**跳过**（不落盘、不进内联），
    绝不因为一条脏数据让整个 profile 失效；Console 发布侧按同一份约束写入。
    """
    if not isinstance(profile, dict):
        return []
    raw = profile.get("skill_files")
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        try:
            path = validate_skill_file_path(entry.get("path"))
            body = validate_skill_file_body(path, entry.get("body"))
        except ValueError:
            continue
        digest = document_sha256(body)
        declared = str(entry.get("sha256") or "")
        if declared and declared != digest:
            # 完整性守卫：sha256 与逐字内容不符的条目一律不落盘（可核验可审计）。
            continue
        items.append(
            {
                "path": path,
                "version": int(entry.get("version") or 0),
                "sha256": digest,
                "body": body,
            }
        )
    items.sort(key=lambda item: str(item["path"]))
    return items


def skill_names(profile: dict[str, Any] | None) -> list[str]:
    """该 profile 涉及的全部技能名（有 SKILL.md 或有脚本文件即算），按名称升序。"""
    names: set[str] = set()
    for document in prompt_documents(profile):
        path = str(document.get("path") or "")
        if is_skill_prompt_path(path):
            parts = path.split("/")
            if len(parts) >= 3:
                names.add(parts[1])
    for entry in profile_skill_files(profile):
        parts = str(entry["path"]).split("/")
        if len(parts) >= 3:
            names.add(parts[1])
    return sorted(name for name in names if name)


def skill_workspace_hint(
    profile: dict[str, Any] | None,
    skill_root: str,
    *,
    exec_enabled: bool = True,
    materialized: Iterable[str] | None = None,
    exec_skills: Iterable[str] | None = None,
) -> str:
    """技能目录路径提示（system_prompt 技能段后追加）。

    模型看到 SKILL.md 里的「运行 scripts/x.py」时，必须知道**真实落盘路径**与可用
    的执行手段，否则写了技能也用不了（人类实测 t_a7e0a397）。

    提示词必须与物化结果对齐（v1.3.5 FIX-SKILL-WORKDIR-UX）：旧实现把**所有**技能都
    宣称「已落盘」，而纯文档技能（没有白名单脚本）的目录从来不会创建，模型照着提示词
    传 ``workdir=skills/<name>`` 必然报 ``LOCAL_EXEC_WORKDIR_INVALID``。

    - ``materialized``：实际已落盘的技能名（Runtime 传 ``SkillSyncResult.skills``）；
      ``None`` = 未知（Console 发布校验等无物化上下文的场景），按「全部技能」处理；
    - ``exec_skills``：其中**含可执行文件**的技能名；``None`` 按 ``materialized`` 处理。
    - ``exec_enabled=False``（管理员禁用 local_exec）时如实说明脚本无法执行。
    """
    names = skill_names(profile)
    if not names or not skill_root:
        return ""
    root = str(skill_root).rstrip("/")
    persisted = set(names if materialized is None else materialized)
    executable = set(persisted if exec_skills is None else exec_skills)
    included = [name for name in names if name in persisted]
    missing = [name for name in names if name not in persisted]
    exec_names = [name for name in included if name in executable]
    doc_only = [name for name in included if name not in executable]

    parts: list[str] = []
    if included:
        listed = "、".join(f"{name}（{root}/{name}/）" for name in included)
        parts.append(f"技能文件已落盘到工作区：{listed}。")
    if doc_only:
        doc_listed = "、".join(doc_only)
        parts.append(
            f"其中 {doc_listed} 仅含 SKILL.md 文档、没有可执行脚本："
            "不要为它们设置 workdir 去执行脚本。"
        )
    if missing:
        missing_listed = "、".join(missing)
        parts.append(
            f"技能 {missing_listed} 未落盘（仅文档参考，没有工作区目录）："
            "请勿把 ``workdir`` 指向 ``skills/"
            f"{missing[0]}`` 这类不存在的目录。"
        )
    if exec_names and exec_enabled:
        parts.append(
            "SKILL 文档里提到的 ``scripts/…`` 等脚本请用 ``local_exec`` 工具运行；"
            "``workdir`` 传该技能在**工作区内的相对目录**（例如 ``"
            f"skills/{exec_names[0]}``；省略 ``workdir`` 表示工作区根目录，不要传绝对路径），"
            "命令里用相对路径（例如 ``python3 scripts/run.py``）。"
            "``local_exec`` 属于高危操作，每次执行都需要人工审批。"
        )
    elif exec_names and not exec_enabled:
        parts.append(
            "注意：管理员已禁用本地执行工具 local_exec，脚本暂时无法执行；"
            "请基于 SKILL 文档的内容作答，不要声称已运行脚本。"
        )
    return "".join(parts)


def _order_key(document: dict[str, Any]) -> tuple[int, str]:
    kind = str(document.get("kind") or "").strip().upper()
    try:
        rank = DOCUMENT_ORDER.index(kind)
    except ValueError:  # pragma: no cover - is_prompt_document 已过滤
        rank = len(DOCUMENT_ORDER)
    return rank, str(document.get("path") or "")


def prompt_order_key(document: dict[str, Any]) -> tuple[int, str]:
    """拼装顺序键（SOUL=0 / AGENTS=1 / SKILL=2，同类按 path 升序）。

    Console 发布期内联时用它排 documents/manifest，Runtime 拼装时用同一把键 ——
    发布物与运行时行为不会因为两套排序而错位。
    """
    return _order_key(document)


def prompt_documents(profile: dict[str, Any] | None) -> list[dict[str, Any]]:
    """按 SOUL → AGENTS → SKILL（同类按 path 升序）排出参与拼装的文档。"""
    if not isinstance(profile, dict):
        return []
    documents = profile.get("documents")
    if not isinstance(documents, list):
        return []
    selected = [doc for doc in documents if isinstance(doc, dict) and is_prompt_document(doc)]
    return sorted(selected, key=_order_key)


def document_body(document: dict[str, Any]) -> str:
    body = document.get("body")
    return body if isinstance(body, str) else ""


def document_header(document: dict[str, Any]) -> str:
    return DOCUMENT_HEADER.format(
        kind=str(document.get("kind") or "").strip().upper(),
        path=str(document.get("path") or ""),
        version=int(document.get("version") or 0),
        sha256=str(document.get("sha256") or ""),
    )


def document_sha256(body: str) -> str:
    """制品 sha256 口径（与 ``console.services.resource_service`` 同源：UTF-8 文本）。"""
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def assemble_documents(profile: dict[str, Any] | None) -> str:
    """把内联文档拼成一段文本（SOUL → AGENTS → SKILL，分隔行隔开）。"""
    sections: list[str] = []
    for document in prompt_documents(profile):
        body = document_body(document)
        if not body:
            continue
        sections.append(f"{document_header(document)}\n{body}")
    return SECTION_SEPARATOR.join(sections)


def assembled_sha256(profile: dict[str, Any] | None) -> str:
    """文档段拼装结果的 sha256（不含运行期自述行，随配置版本天然可回滚）。"""
    return document_sha256(assemble_documents(profile))


def vendor_label(vendor: str | None) -> str:
    """Provider 预设标识（``VENDOR_SPECS[...].label``）；未知 vendor 归一为 generic。"""
    resolved = normalize_vendor(vendor)
    spec = VENDOR_SPECS.get(resolved)
    return spec.label if spec is not None else UNKNOWN_VENDOR_LABEL


def resolve_vendor(provider: dict[str, Any] | None) -> str:
    conf = provider or {}
    explicit = conf.get("vendor")
    if explicit:
        return normalize_vendor(str(explicit))
    return detect_vendor(
        base_url=str(conf.get("base_url") or ""), model=str(conf.get("model") or "")
    )


def model_identity_line(*, vendor: str | None, model: str, base_url: str) -> str:
    """模型自述行：vendor 取预设标识，model/base_url 取当次生效 provider 段。"""
    if not model:
        return ""
    return IDENTITY_LINE_TEMPLATE.format(
        vendor=vendor_label(vendor), model=model, base_url=base_url or "未配置"
    )


def build_system_prompt(
    profile: dict[str, Any] | None,
    *,
    provider: dict[str, Any] | None = None,
    max_chars: int = PROFILE_PROMPT_MAX_CHARS,
    truncate: bool = False,
    skill_root: str | None = None,
    exec_enabled: bool = True,
    skill_dirs: Iterable[str] | None = None,
    exec_skills: Iterable[str] | None = None,
) -> str:
    """拼装通道对话用的 ``system_prompt``。

    - ``profile``：配置版本里内联的 ``body.profile``（``None``/空 → 只有自述行）；
    - ``provider``：当次生效的 ``provider`` 段（vendor/model/base_url 决定自述行）；
    - ``skill_root``：技能落盘目录（Runtime 传真实工作区 ``<workspace>/skills``）；
      传入时在技能段后追加「技能目录路径提示」，让模型知道脚本的真实位置与执行方式
      （t_a7e0a397 技能可用性闭环）；
    - ``skill_dirs`` / ``exec_skills``：本次**实际物化**的技能名与其中含可执行文件的技能名
      （Runtime 传 ``SkillSyncResult`` 的对应字段）——提示词只对真实存在的目录宣称
      「已落盘」，杜绝「提示词承诺、物化器从不创建」的 WORKDIR_INVALID（v1.3.5）；
    - ``truncate=False``（Console 发布校验）：超限抛 :class:`ProfilePromptTooLong`；
    - ``truncate=True``（Runtime 兜底）：按上限截断文档段，自述行保留。
    """
    provider = provider or {}
    documents_text = assemble_documents(profile)
    hint = (
        skill_workspace_hint(
            profile,
            skill_root,
            exec_enabled=exec_enabled,
            materialized=skill_dirs,
            exec_skills=exec_skills,
        )
        if skill_root
        else ""
    )
    identity = model_identity_line(
        vendor=resolve_vendor(provider),
        model=str(provider.get("model") or ""),
        base_url=str(provider.get("base_url") or ""),
    )
    parts = [part for part in (documents_text, hint, identity) if part]
    prompt = SECTION_SEPARATOR.join(parts)
    if len(prompt) <= max_chars:
        return prompt
    if not truncate:
        raise ProfilePromptTooLong(len(prompt), limit=max_chars)
    tail = SECTION_SEPARATOR.join(part for part in (hint, identity) if part)
    return _truncate_prompt(documents_text, tail, max_chars)


def _truncate_prompt(documents_text: str, identity: str, max_chars: int) -> str:
    """兜底截断：尽量保留文档前缀，自述行完整保留（永不被截断）。"""
    tail = identity
    if not documents_text:
        return tail[:max_chars]
    budget = max_chars - len(tail) - len(SECTION_SEPARATOR) - len(TRUNCATION_MARKER)
    if budget <= 0:  # 自述行本身已到上限：只能裸截断（极端配置）
        return tail[:max_chars]
    return f"{documents_text[:budget]}{TRUNCATION_MARKER}{SECTION_SEPARATOR}{tail}"


def prompt_char_count(profile: dict[str, Any] | None) -> int:
    """内联文档段（不含自述行）的字符数，供发布校验与 UI manifest 展示。"""
    return len(assemble_documents(profile))


def iter_prompt_documents(profile: dict[str, Any] | None) -> Iterable[dict[str, Any]]:
    return iter(prompt_documents(profile))
