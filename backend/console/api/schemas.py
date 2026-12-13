"""Console API 的 Pydantic 契约模型（导出 OpenAPI 的单一来源）。"""

from __future__ import annotations

from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer

from shared.protocols.providers import (
    CONTEXT_WINDOW_TOKENS_DEFAULT,
    CONTEXT_WINDOW_TOKENS_MIN,
    DEFAULT_MAX_INPUT_TOKENS,
    DEFAULT_MAX_OUTPUT_TOKENS,
    MIN_OUTPUT_TOKENS,
    TIMEOUT_MS_DEFAULT,
    TIMEOUT_MS_RANGE,
    TOKEN_UNIT_PATTERN,
    VENDORS,
)
from shared.protocols.tests import (
    SYNTHETIC_HISTORY_MAX_MESSAGES,
    normalize_synthetic_history,
)

T = TypeVar("T")


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorEnvelope(BaseModel):
    error: ErrorBody
    request_id: str


class DataEnvelope(BaseModel, Generic[T]):
    data: T
    request_id: str


class PageEnvelope(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int
    request_id: str


# --- auth ---
class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class GrantOut(BaseModel):
    role: str
    scope_type: str
    scope_id: str


class MeOut(BaseModel):
    id: str
    username: str
    display_name: str
    status: str
    roles: list[str]
    grants: list[GrantOut]
    permissions: list[str]


class LoginOut(BaseModel):
    user: MeOut
    csrf_token: str
    expires_at: str


# --- users ---
class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    username: str
    display_name: str
    status: str
    last_login_at: str | None = None
    created_at: str
    updated_at: str


class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=12, max_length=256)
    display_name: str = Field(default="", max_length=128)
    roles: list[str] = Field(default_factory=list)
    scope_type: str = "global"
    scope_id: str = ""


class UserPatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=128)
    status: Literal["active", "disabled", "locked"] | None = None
    password: str | None = Field(default=None, min_length=12, max_length=256)


# --- nodes / runtimes ---
class NodeDockerTlsOut(BaseModel):
    """Node 上报的 Docker API 客户端 TLS 摘要（v1.2 OBS N1）。

    数据来自 node ``GET /ready`` 的 ``docker_tls``（Console 在注册/HELLO/心跳时采集，
    落 ``fa_nodes.docker_tls_json``）。``state`` 枚举沿用 node 侧口径：

    - ``ok``：TLS 三件套可用，容器动作可用；
    - ``not_configured``：Node 没配 Docker API（``FA_NODE_DOCKER_API``），不涉及 TLS；
    - ``missing``：配了 Docker API 但 TLS 三件套全空 → 容器动作会 503；
    - ``error``：三件套配了但材料不可用（缺文件/半套/加密私钥…）→ 动作 fail-closed。
    """

    state: Literal["ok", "not_configured", "missing", "error"]
    enabled: bool = False
    error: str | None = None
    degraded: bool = False
    detail: str = ""


class NodeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    host_label: str
    status: str
    version: str
    protocol_version: str
    last_seen_at: str | None = None
    # M-11 / UI-04：Node 详情需要展示能力集与承载的 Runtime 数量。
    # 基线表没有 address/labels/docker_version 列，未臆造；见 docs 报告 §5。
    capabilities: list[str] = Field(default_factory=list)
    runtime_count: int = 0
    runtime_ids: list[str] = Field(default_factory=list)
    # v1.2 OBS（N1）：容器执行后端就绪度 —— Node 注册/HELLO/心跳上报的 docker_tls 摘要。
    # 未上报（历史 Node / 首次心跳前）为 ``null``，含义是「未知」而不是「健康」；
    # ``degraded`` = 该摘要的 degraded（Docker 后端降级，不是 Node 整体状态，整体状态看 status），
    # ``error`` = 该摘要的 error（正常/未上报为 null）。
    docker_tls: NodeDockerTlsOut | None = None
    degraded: bool = False
    error: str | None = None
    created_at: str
    updated_at: str


class NodeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    host_label: str = Field(default="", max_length=128)


class RuntimeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    node_id: str | None
    name: str
    status: str
    runtime_version: str
    protocol_version: str
    desired_version_id: str | None = None
    applied_version_id: str | None = None
    last_good_version_id: str | None = None
    last_seen_at: str | None = None
    # M-11 / UI-04/06：能力集、所属分组、生效配置摘要、在途任务数
    # （在途 = 非终态 fa_operations + 非终态 fa_test_runs）。
    capabilities: list[str] = Field(default_factory=list)
    group_ids: list[str] = Field(default_factory=list)
    effective_config_sha256: str | None = None
    config_status: str = ""
    in_flight_tasks: int = 0
    # CM-006 / CM-003：标签与当前模型（已上报 applied 配置优先，其次期望版本 body；
    # 无纳管配置时为 null）。列表与详情同口径，供服务端筛选与 UI 展示。
    tags: list[str] = Field(default_factory=list)
    model: str | None = None
    created_at: str
    updated_at: str


class RuntimePurgeOut(BaseModel):
    """D1（v1.1.1）：``POST /runtimes/{id}:purge`` 的回执（物理删除已注销/待注册 Runtime）。"""

    id: str
    name: str
    #: 删除前的状态（``pending`` / ``revoked``）——前端据此提示「已移除待注册机器」或「已移除已注销机器」。
    status_before: str
    deleted: bool = True
    #: 连带清理的对象计数（operations / test_runs / …），便于运维核对与审计。
    released: dict[str, int] = Field(default_factory=dict)
    #: v1.2 F1 W2-6（D8-2）：删除前 Console 对受管容器的判定
    #: （``provisioned`` / ``deprovisioned`` / ``never_provisioned`` / ``provision_failed``）。
    container_presence: str = "never_provisioned"
    #: 是否走了 ``force=true`` 强制删除（容器未清理仍然删库，超管专属，已单独审计）。
    forced: bool = False


class RuntimeTagsUpdate(BaseModel):
    """整体覆盖的标签集合（CM-006）。空数组 = 清空。"""

    tags: list[str] = Field(default_factory=list, max_length=20)


class RuntimeTagsOut(BaseModel):
    runtime_id: str
    tags: list[str]


class RuntimeTagSummaryOut(BaseModel):
    tag: str
    runtime_count: int


class RuntimeFilterGroupOption(BaseModel):
    id: str
    name: str


class RuntimeFilterNodeOption(BaseModel):
    id: str
    name: str


class RuntimeFilterOptionsOut(BaseModel):
    """列表筛选下拉数据源（CM-003）：只统计当前主体可见的 Runtime。"""

    statuses: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    versions: list[str] = Field(default_factory=list)
    tags: list[RuntimeTagSummaryOut] = Field(default_factory=list)
    groups: list[RuntimeFilterGroupOption] = Field(default_factory=list)
    nodes: list[RuntimeFilterNodeOption] = Field(default_factory=list)



class RuntimeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    node_id: str | None = Field(default=None, max_length=64)


class DeploymentCommandOut(BaseModel):
    """一次签发的部署命令（``shared/protocols/enrollment.py::DeploymentCommand``）。"""

    device_type: str
    shell: str
    command: str
    image: str
    console_url: str
    token_env: str
    expires_at: str = ""
    notes: list[str] = Field(default_factory=list)


class EnrollmentOut(BaseModel):
    token_id: str
    enrollment_token: str
    expires_at: str
    device_type: str
    target_id: str
    #: 在目标主机直接执行的部署命令（R6-P3-2）；旧消费方不读该字段也不受影响。
    deployment: DeploymentCommandOut | None = None


class EnrollmentRequest(BaseModel):
    enrollment_token: str = Field(min_length=16, max_length=256)
    runtime_name: str = Field(min_length=1, max_length=128)
    node_id: str | None = Field(default=None, max_length=64)
    runtime_version: str = Field(default="", max_length=64)
    protocol_version: str = Field(default="1.0", max_length=32)
    capabilities: list[str] = Field(default_factory=list, max_length=32)


class NodeEnrollmentRequest(BaseModel):
    enrollment_token: str = Field(min_length=16, max_length=256)
    name: str = Field(min_length=1, max_length=128)
    host_label: str = Field(default="", max_length=128)
    version: str = Field(default="", max_length=64)
    protocol_version: str = Field(default="1.0", max_length=32)
    capabilities: list[str] = Field(default_factory=list, max_length=32)
    #: v1.2 OBS N1：node `/ready` 的 docker_tls 摘要（state/enabled/error/degraded/detail）。
    #: 形状由 ``console.services.node_telemetry_service`` 收敛（非法值不上报/不落库），
    #: 这里只做「对象」级类型约束，避免误报让注册整体 422。
    docker_tls: dict[str, Any] | None = None


class DeviceRotationRequest(BaseModel):
    device_type: Literal["node", "runtime"]
    device_credential: str = Field(min_length=16, max_length=512)


class DeviceCredentialOut(BaseModel):
    credential_id: str
    device_credential: str
    expires_at: str


class RuntimeRegistrationOut(BaseModel):
    runtime: RuntimeOut
    device_credential: DeviceCredentialOut


# --- config ---
class ConfigTemplateOut(BaseModel):
    id: str
    name: str
    scope_type: str
    scope_id: str
    schema_version: str
    body: dict[str, Any]
    created_by: str | None
    created_at: str
    updated_at: str


class ConfigTemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    scope_type: Literal["global", "runtime_group", "runtime"] = "global"
    scope_id: str = Field(default="", max_length=64)
    body: dict[str, Any]


class ConfigTemplatePatch(BaseModel):
    """模板部分更新（DEF-017）：只提交要改的字段，未提交的字段保持原值。

    四个字段都是 ``Optional``：``null`` 与「未提交」等价（模板 body 不允许是 null，
    所以不存在「把 body 清空」的语义）。四个字段都不产生实际变化 → ``400 EMPTY_PATCH``。
    """

    name: str | None = Field(default=None, min_length=1, max_length=128)
    scope_type: Literal["global", "runtime_group", "runtime"] | None = None
    scope_id: str | None = Field(default=None, max_length=64)
    body: dict[str, Any] | None = None


class ConfigVersionOut(BaseModel):
    id: str
    template_id: str
    version_no: int
    status: str
    schema_version: str
    body_sha256: str
    change_summary: str
    created_by: str | None
    created_at: str
    published_at: str | None
    apply_status: str = ""
    applied_at: str | None = None
    rolled_back_at: str | None = None
    # M-08：乐观锁令牌，等于 body_sha256（内容变化即变化），用于 If-Match。
    etag: str = ""
    body: dict[str, Any]


class ConfigVersionCreate(BaseModel):
    template_id: str = Field(min_length=1, max_length=64)
    body: dict[str, Any]
    change_summary: str = Field(default="", max_length=500)


class ConfigVersionPatch(BaseModel):
    """草稿编辑（M-08）：只允许改 body / change_summary，且仅限 draft。"""

    body: dict[str, Any] | None = None
    change_summary: str | None = Field(default=None, max_length=500)


class ConfigVersionPublish(BaseModel):
    """发布确认项（v1.1 W2-2，02 §5.3 第 4 点）。

    挂载技能含 ``privileged``（风险级别 privileged 或版本含脚本）时，发布必须显式
    ``acknowledge_privileged_skills=true``，否则 ``409 SKILL_PRIVILEGED_ACK_REQUIRED``。
    确认结果只记 Console 列（发布人 / 时间 / 技能集摘要），不进线协议（ADR-002）。
    其余字段一律拒绝（``extra=forbid``），避免「多传一个 true 就绕过确认」的隐式歧义。
    """

    model_config = ConfigDict(extra="forbid")

    acknowledge_privileged_skills: bool = False


class ValidationIssueOut(BaseModel):
    """校验结论的结构化错误项（W2-minor MINOR-2）：code 与发布期 ApiError 同源。"""

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ValidationOut(BaseModel):
    valid: bool
    errors: list[str]
    #: 与 ``errors`` 一一对应的结构化项（新增字段，旧消费方按 ``errors`` 仍可用）。
    issues: list[ValidationIssueOut] = Field(default_factory=list)


class PublishOut(BaseModel):
    version: ConfigVersionOut
    affected_runtime_ids: list[str]
    # v1.3 B3：下发口径（灰度门控发布的 affected 是 desired 扇出面，不是实际下发面）。
    # ``mode=canary`` 时前端显示 affected_summary（「待灰度下发」），不再自己数 ids。
    distribution_mode: str = "direct"
    affected_summary: str = ""
    confirmed_runtime_count: int = 0
    pending_runtime_count: int = 0


class DiffOut(BaseModel):
    left: str
    right: str
    changes: dict[str, Any]


class ConfigApplyRequest(BaseModel):
    config_version_id: str = Field(min_length=1, max_length=64)
    if_applied_version: int | None = Field(default=None, ge=0)
    deployment_strategy: Literal["rolling", "immediate"] = "rolling"
    dry_run: bool = False


class ConfigApplyOut(BaseModel):
    accepted: bool
    operation_id: str | None
    runtime_id: str
    desired_version_id: str
    desired_version_no: int
    change_class: str
    previous_applied_version_id: str | None = None
    replayed: bool = False
    dry_run: dict[str, Any] | None = None
    #: 存量已发布版本的执行预算越界告警（R6-BE-fix MINOR-3）：下发后运行期会把超限
    #: 字段夹到硬上限（``MODE_CEILING_EXCEEDED``）；一键纠正见
    #: ``scripts/clamp_version_budgets.py``。
    warnings: list[dict[str, Any]] = Field(default_factory=list)


class ConfigRollbackRequest(BaseModel):
    target_version_id: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="", max_length=200)


class ConfigRollbackOut(BaseModel):
    accepted: bool
    operation_id: str | None
    runtime_id: str
    from_version_id: str | None
    target_version_id: str
    target_version_no: int
    change_class: str
    replayed: bool = False
    #: 回滚目标的存量预算越界告警（R6-BE-fix MINOR-3，与 ConfigApplyOut.warnings 同口径）。
    warnings: list[dict[str, Any]] = Field(default_factory=list)


class ConfigReconcileOut(BaseModel):
    runtime_id: str
    desired_version_id: str | None
    applied_version_id: str | None
    last_good_version_id: str | None
    effective_config_sha256: str | None
    reconcile_status: str
    last_error_code: str | None
    has_drift: bool
    last_reconciled_at: str | None
    desired_manifest: dict[str, Any] | None
    evaluated_sha256: str


class ConfigLayerOut(BaseModel):
    scope_type: str
    scope_id: str
    version_id: str | None
    version_no: int | None
    name: str


class EffectiveConfigOut(BaseModel):
    runtime_id: str
    body: dict[str, Any]
    sha256: str
    layers: list[ConfigLayerOut]
    # DEF-001/DEF-002：显式标注解析锚点（desired 指针）与实际 applied 内容，
    # 避免「指针=v1、内容=v4」这种同源错误数据再次出现时被静默接受。
    source: str = "desired"
    desired_version_id: str | None = None
    applied_version_id: str | None = None
    applied_sha256: str | None = None
    in_sync: bool = False


# --- UI-12 Runner 策略（M-09：配置管线之上的便捷门面） ---
class RunnerPolicyFields(BaseModel):
    """UI-12 表单字段（需求 §6.4）。

    范围在这里只做**类型级**兜底（与配置 Schema 同界）；业务级规则（组织上限、
    direct 必须 0 工具批次、模式硬上限）由 ``shared.protocols.runner_policy`` 统一
    校验并给出稳定错误码，避免两处各写一套取值。``extra="forbid"``：策略段是白名单
    语义，拼错的字段名不许被静默忽略（否则用户以为改生效了）。
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["direct", "fast_tool", "complex"] | None = None
    max_model_calls: int | None = Field(default=None, ge=1, le=64)
    max_tool_rounds: int | None = Field(default=None, ge=0, le=16)
    max_visible_tools: int | None = Field(default=None, ge=0, le=50)
    timeout_seconds: int | None = Field(default=None, ge=1, le=600)


class RunnerPolicyUpdate(RunnerPolicyFields):
    runtime_id: str = Field(min_length=1, max_length=64)
    change_summary: str = Field(default="", max_length=200)


class RunnerPolicyDraftOut(BaseModel):
    runtime_id: str
    template_id: str
    version_id: str
    version_no: int
    status: str
    etag: str
    body: dict[str, Any]
    runner: dict[str, Any]
    effective_runner: dict[str, Any]
    changed_paths: list[str] = Field(default_factory=list)
    template_created: bool = False
    reused_draft: bool = False
    unchanged: bool = False
    created_by: str | None = None
    created_at: str


class RunnerPolicyOut(BaseModel):
    runtime_id: str
    effective: dict[str, Any]
    global_default: dict[str, Any]
    sources: dict[str, dict[str, Any]] = Field(default_factory=dict)
    overrides: list[dict[str, Any]] = Field(default_factory=list)
    layers: list[ConfigLayerOut] = Field(default_factory=list)
    limits: dict[str, Any] = Field(default_factory=dict)
    presets: list[dict[str, Any]] = Field(default_factory=list)
    policy_template_id: str | None = None
    draft_version: dict[str, Any] | None = None
    published_version: dict[str, Any] | None = None


class RunnerPolicyPublishRequest(BaseModel):
    version_id: str = Field(min_length=1, max_length=64)
    runtime_id: str | None = Field(default=None, max_length=64)


class RunnerPolicyPublishOut(BaseModel):
    version: ConfigVersionOut
    affected_runtime_ids: list[str] = Field(default_factory=list)
    runtime_id: str | None = None
    effective_runner: dict[str, Any] | None = None


class RunnerPolicyTestRequest(RunnerPolicyFields):
    """在**发布之前**用候选策略试跑（复用测试中心隔离会话，L4 式）。"""

    runtime_id: str = Field(min_length=1, max_length=64)
    prompt: str = Field(default="请回复 pong", max_length=4000)
    tool_policy: Literal["mock_write_tools", "read_only"] = "mock_write_tools"
    save_transcript: bool = False
    tools: list[dict[str, Any]] = Field(default_factory=list, max_length=32)


# --- operations / tests / metrics / audit / backups ---
class OperationCreate(BaseModel):
    operation_type: Literal[
        "config_apply", "config_rollback", "restart", "start", "stop", "recreate", "upgrade", "rollback"
    ]
    params: dict[str, Any] = Field(default_factory=dict)


class ProvisionCreate(BaseModel):
    """``POST /runtimes/{id}:provision`` 请求体（v1.2 F1 W2-5，设计 §4.3）。

    ``extra="allow"`` 是刻意的：未知键必须由服务层映射成 **400
    ``PROVISION_PARAMS_INVALID``**（设计 §5.4），而不是 FastAPI 的 422 校验错误 ——
    两种错误码混用会让前端无法按设计文档分支处理。
    """

    model_config = ConfigDict(extra="allow")

    #: 目标镜像；留空 = 用部署默认镜像（``FA_DEPLOYMENT_RUNTIME_IMAGE``）。
    image: str | None = Field(default=None, max_length=300)
    #: 健康检查超时（秒）；None = 默认 120s。范围校验在服务层做（400 PROVISION_PARAMS_INVALID，
    #: 不用 pydantic 的 422 —— 设计 §5.4 只定义 400，前端按 DESIGN 分支处理）。
    timeout_seconds: int | None = Field(default=None)
    #: 幂等键（也接受 ``Idempotency-Key`` 头；两者都带且不一致 → 400）。
    idempotency_key: str | None = Field(default=None, max_length=128)


class DeprovisionCreate(BaseModel):
    """``POST /runtimes/{id}:deprovision`` 请求体（v1.2 F1 W2-6，设计 §4.2/§6.3）。

    与 ``ProvisionCreate`` 同口径 ``extra="allow"``：未知键由服务层映射成 **400
    ``DEPROVISION_PARAMS_INVALID``**，而不是 FastAPI 的 422 —— 前端只需按错误码分支。

    **卷默认保留**（D8）：``remove_volumes`` 缺省 ``False``；只有显式 ``true`` +
    ``volume_names`` 才会删卷，且必须带二次确认凭据。
    """

    model_config = ConfigDict(extra="allow")

    #: 是否删除数据卷（默认 False = 保留；D8）。类型用 ``Any`` 而不是 ``bool``：非法值
    #: 必须由服务层映射成 **400 DEPROVISION_PARAMS_INVALID**（与未知键同一错误码），
    #: 不能被 pydantic 的 422 抢先 —— 前端只按设计里的错误码分支。
    remove_volumes: Any = Field(default=None)
    #: 要删除的卷名（只在 ``remove_volumes=true`` 时允许，且必须是本 Runtime 的派生卷名）。
    #: 同上：类型校验在服务层做（400），不用 pydantic。
    volume_names: Any = Field(default=None)
    #: 幂等键（也接受 ``Idempotency-Key`` 头；两者都带且不一致 → 400）。
    idempotency_key: str | None = Field(default=None, max_length=128)


class OperationOut(BaseModel):
    id: str
    runtime_id: str | None
    node_id: str | None
    operation_type: str
    status: str
    phase: str
    requested_by: str | None
    error_code: str | None
    error_message: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None


class OperationEventOut(BaseModel):
    id: str
    sequence: int
    phase: str
    status: str
    message: str
    created_at: str


class OperationDetailOut(OperationOut):
    params: dict[str, Any] = Field(default_factory=dict)
    events: list[OperationEventOut] = Field(default_factory=list)
    result: dict[str, Any] | None = None


class OperationListOut(BaseModel):
    """``GET /operations`` 列表信封（M-11 / UI-15）：limit/offset 分页。"""

    items: list[OperationOut]
    total: int
    limit: int
    offset: int
    request_id: str


class TestCreate(BaseModel):
    level: Literal["health", "provider", "mcp", "agent_e2e", "release_smoke"]
    mode: Literal["direct", "fast_tool", "complex"] | None = None
    prompt: str = Field(default="请回复 pong", max_length=4000)
    tool_policy: Literal["mock_write_tools", "read_only"] = "mock_write_tools"
    timeout_seconds: int = Field(default=40, ge=1, le=300)
    save_transcript: bool = False
    profile_id: str | None = Field(default=None, max_length=64)
    execution_profile: Literal["runtime_equivalent", "explicit"] | None = None
    synthetic_history: list[dict[str, Any]] = Field(
        default_factory=list, max_length=SYNTHETIC_HISTORY_MAX_MESSAGES
    )
    tools: list[dict[str, Any]] = Field(default_factory=list, max_length=32)
    #: FR-013 Dry Run：只读工具真实执行、写工具以 mock 替代（不落真实业务），
    #: 测试记录（request/metrics/result）均标记 dry_run。
    dry_run: bool = False
    #: FR-013 对比执行：同一测试任务在指定引擎上各跑一次（目前 flash / native），
    #: 结果写入 result.comparison（调用数/延迟/结果差异，native 不可用如实降级）。
    compare_engines: list[Literal["flash", "native"]] = Field(
        default_factory=list, max_length=2
    )

    @field_validator("synthetic_history")
    @classmethod
    def _normalize_synthetic_history(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return normalize_synthetic_history(value)


class TestOut(BaseModel):
    id: str
    runtime_id: str
    level: str
    level_label: str = ""
    mode: str
    status: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)
    test_session_id: str | None = None
    request: dict[str, Any] = Field(default_factory=dict)
    created_by: str | None = None
    created_at: str
    finished_at: str | None = None


class RunnerPolicyTestOut(BaseModel):
    """UI-12「测试」按钮的响应：测试 Job（隔离会话）+ 本次实际使用的策略。"""

    test: TestOut
    policy: dict[str, Any]
    policy_source: str
    timeout_seconds: int


class RuntimeStateOut(BaseModel):
    runtime_id: str
    status: str
    control_connected: bool
    last_seen_at: str | None
    runtime_version: str
    capabilities: list[str] = Field(default_factory=list)
    applied_version_id: str | None = None
    desired_version_id: str | None = None
    last_good_version_id: str | None = None
    effective_config_sha256: str | None = None
    reconcile: ConfigReconcileOut | None = None


class AuditEventOut(BaseModel):
    id: str
    actor_id: str | None
    actor_name: str | None = None
    actor_type: str
    #: Runtime 来源审计的归属设备（v1.2 F2 W1-4；用户审计为 null）。
    runtime_id: str | None = None
    action: str
    target_type: str
    target_id: str
    request_id: str | None
    ip_address: str | None
    outcome: str
    before_sha256: str | None = None
    after_sha256: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    # 哈希链只在导出端点（/audit-events/export）按全量顺序计算；
    # 列表端点不臆造链值（MINOR-1：链未落库，无法对单页自证）。
    chain_hash: str | None = None
    prev_chain_hash: str | None = None
    created_at: str


class RuntimeLogOut(BaseModel):
    """Runtime 日志/事件摘要（M-08 / UI-16）。

    数据来源是已持久化的 ``fa_audit_events`` 与 ``fa_operation_events``；
    只返回动作与结果摘要，不返回请求正文、Token 或配置内容。
    """

    ts: str
    level: Literal["debug", "info", "warn", "error"]
    message: str
    runtime_id: str
    source: str = "audit"
    operation_id: str | None = None


class MetricOut(BaseModel):
    runtime_id: str
    bucket_start: str
    sample_count: int
    ttft_p95_ms: int | None
    ttfv_p95_ms: int | None
    total_p95_ms: int | None
    model_calls_avg: float | None
    success_count: int
    error_count: int


class BackupOut(BaseModel):
    id: str
    file_path: str
    status: str
    size_bytes: int | None
    checksum: str | None
    started_at: str
    completed_at: str | None
    error_message: str | None
    # v1.1：备份元数据（SQLite 文件库 / PG custom 归档；历史记录为 None）
    db_dialect: str | None = None
    backup_format: str | None = None
    server_version: str | None = None


class HealthOut(BaseModel):
    status: str
    version: str
    database: dict[str, Any]


# --- B-06 资源清单 ---
class ProfileOut(BaseModel):
    id: str
    name: str
    slug: str
    description: str
    created_by: str | None = None
    created_at: str
    updated_at: str


class ProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    slug: str = Field(min_length=2, max_length=63)
    description: str = Field(default="", max_length=500)


class ProfilePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)


class ArtifactOut(BaseModel):
    id: str
    profile_id: str
    kind: str
    path: str
    version: int
    sha256: str
    # M-09 / UI-08：草稿不影响线上 —— 只有 published 版本生效。
    status: Literal["draft", "published"] = "draft"
    published_at: str | None = None
    body: str | None = None
    created_by: str | None = None
    created_at: str


class ArtifactCreate(BaseModel):
    kind: Literal["SOUL", "AGENTS", "SKILL", "USER", "MEMORY", "OTHER"]
    path: str | None = Field(default=None, max_length=200)
    body: str = Field(min_length=1, max_length=262144)


class ProviderPresetOut(BaseModel):
    id: str
    name: str
    base_url: str
    model_id: str
    provider_kind: str
    vendor: str
    options: dict[str, Any]
    capabilities: dict[str, Any]
    secret_ref_id: str | None = None
    secret_configured: bool = False
    created_at: str
    updated_at: str


# BUG-001 / PV-003：ProviderPreset 标准配置项为**一等字段**，契约里显式列出字段名与
# 取值范围（与 ``shared.protocols.providers`` 的常量同源）。服务端仍是校验权威：
# 未知键 → 400 INVALID_PROVIDER_OPTION（错误信息会回列支持的标准配置项）。
# 历史别名 ``context_window`` / ``timeout_seconds`` 仅作为入参兼容接受，
# 不写入响应，也不在契约中声明为可用字段。
PROVIDER_OPTIONS_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "PV-003 标准配置项（一等字段）；PV-004 额外透传参数放进 extra_params 白名单。",
    "properties": {
        "vendor": {
            "type": "string",
            "enum": list(VENDORS),
            "description": "供应商；省略则按 base_url/model_id 自动推断",
        },
        "context_window_tokens": {
            # t_f9c88ee8：接受「整数或带 K/M 单位的字符串」（K=1024 / M=1048576，不分大小写）。
            # 契约里写**默认**上限（1048576），实际上限由 env FA_CONFIG_MAX_INPUT_TOKENS
            # 在服务端每次校验时现取 —— 契约是静态文档，不能把某台机器的 env 固化进去。
            "type": ["integer", "string"],
            "pattern": TOKEN_UNIT_PATTERN,
            "minimum": CONTEXT_WINDOW_TOKENS_MIN,
            "maximum": DEFAULT_MAX_INPUT_TOKENS,
            "default": CONTEXT_WINDOW_TOKENS_DEFAULT,
            "description": (
                "上下文窗口（输入 tokens）：整数，或带 K/M 单位的字符串"
                "（如 262k、1M）。下限 2048；上限默认 1M（1048576），"
                "可由 env FA_CONFIG_MAX_INPUT_TOKENS 调整。"
            ),
            "examples": [32768, "262k", "1M"],
        },
        "timeout_ms": {
            "type": "integer",
            "minimum": TIMEOUT_MS_RANGE[0],
            "maximum": TIMEOUT_MS_RANGE[1],
            "default": TIMEOUT_MS_DEFAULT,
            "description": "上游请求超时（毫秒），1000~600000",
        },
        "max_tokens": {
            "type": ["integer", "string"],
            "pattern": TOKEN_UNIT_PATTERN,
            "minimum": MIN_OUTPUT_TOKENS,
            "maximum": DEFAULT_MAX_OUTPUT_TOKENS,
            "default": 1024,
            "description": (
                "输出 token 上限：整数，或带 K/M 单位的字符串（如 262k、384K、1M）。"
                "上限默认 384K（393216），可由 env FA_CONFIG_MAX_OUTPUT_TOKENS 调整。"
            ),
            "examples": [1024, "262k", "384K"],
        },
        "temperature": {"type": "number", "minimum": 0, "maximum": 2, "default": 0.2},
        "stream": {"type": "boolean", "default": True},
        "enable_thinking": {"type": "boolean"},
        "reasoning_effort": {
            "type": "string",
            "enum": ["none", "low", "medium", "high"],
        },
        "extra_params": {
            "type": "object",
            "description": "PV-004 白名单额外透传参数；受管字段一律拒绝",
        },
    },
}


class ProviderPresetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    base_url: str = Field(min_length=1, max_length=500)
    model_id: str = Field(min_length=1, max_length=200)
    provider_kind: Literal["openai_compatible", "custom_adapter"] = "openai_compatible"
    options: dict[str, Any] = Field(
        default_factory=dict, json_schema_extra=PROVIDER_OPTIONS_JSON_SCHEMA
    )
    # CR-001：Provider 允许无密钥（本地模型）——secret_ref_id 可省略/为 null
    secret_ref_id: str | None = Field(default=None, max_length=64)


class ProviderPresetPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    base_url: str | None = Field(default=None, min_length=1, max_length=500)
    model_id: str | None = Field(default=None, min_length=1, max_length=200)
    provider_kind: Literal["openai_compatible", "custom_adapter"] | None = None
    options: dict[str, Any] | None = Field(
        default=None, json_schema_extra=PROVIDER_OPTIONS_JSON_SCHEMA
    )
    secret_ref_id: str | None = Field(default=None, max_length=64)


# --- CR-003 / PV-005：模型发现（代理上游 OpenAI 兼容 GET /models） ---
class ProviderDiscoverModelsRequest(BaseModel):
    """发现请求：未保存的 ``base_url`` + 密钥，或已存 ``preset_id``（复用其 Base URL/密钥）。"""

    base_url: str | None = Field(
        default=None, max_length=500,
        description="未保存场景的 Base URL（含版本段，如 http://llm:8000/v1）",
    )
    preset_id: str | None = Field(
        default=None, max_length=64, description="已存 Provider Preset，复用其 base_url 与 secret_ref",
    )
    secret_ref_id: str | None = Field(
        default=None, max_length=64, description="已存密钥引用；缺省表示无密钥（本地模型）",
    )
    api_key: str | None = Field(
        default=None, max_length=8192, repr=False,
        description="一次性 inline 密钥：只用于本次上游请求，不落库、不写日志、不回显",
    )
    timeout_ms: int | None = Field(
        default=None, ge=1000, le=600000, description="上游请求超时（毫秒）；缺省用服务端配置",
    )


class DiscoveredModel(BaseModel):
    id: str
    owned_by: str | None = None
    created: int | None = None


class ProviderModelsOut(BaseModel):
    base_url: str
    preset_id: str | None = None
    auth_mode: Literal["none", "inline", "secret_ref", "preset_secret_ref"]
    models: list[DiscoveredModel] = Field(default_factory=list)
    count: int = 0
    upstream_status: int = 200


class McpServerOut(BaseModel):
    id: str
    name: str
    transport: str
    endpoint: str | None = None
    risk_level: str
    settings: dict[str, Any]
    allowed_tools: list[str]
    tools: list[dict[str, Any]] = Field(default_factory=list)
    tool_cache_version: int = 0
    tool_cache_discovered_at: str | None = None
    secret_ref_id: str | None = None
    secret_configured: bool = False
    created_at: str
    updated_at: str


class McpServerCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    transport: Literal["stdio", "http", "sse"]
    endpoint: str | None = Field(default=None, max_length=500)
    settings: dict[str, Any] = Field(default_factory=dict)
    risk_level: Literal["read_only", "business_write", "privileged"] = "read_only"
    secret_ref_id: str | None = Field(default=None, max_length=64)

    @field_validator("transport")
    @classmethod
    def _stdio_not_delivered(cls, value: str) -> str:
        # M-03 / N-02：stdio 与 sse 传输 V1 都不交付 —— 在 Schema 层显式禁用，
        # 而不是存下来却永远无法发现/调用。理由与影响见 docs/schema_deviations.md。
        if value == "stdio":
            raise ValueError(
                "MCP stdio 传输在 V1 不交付（见 docs/schema_deviations.md）；请使用 http"
            )
        if value == "sse":
            raise ValueError(
                "MCP sse 传输在 V1 不交付（Runtime 侧只有 streamable HTTP 实现，见 "
                "docs/schema_deviations.md）；请使用 http"
            )
        return value


class McpServerPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    transport: Literal["stdio", "http", "sse"] | None = None
    endpoint: str | None = Field(default=None, max_length=500)
    settings: dict[str, Any] | None = None
    risk_level: Literal["read_only", "business_write", "privileged"] | None = None
    secret_ref_id: str | None = Field(default=None, max_length=64)
    clear_tool_cache: bool = False

    @field_validator("transport")
    @classmethod
    def _stdio_not_delivered(cls, value: str | None) -> str | None:
        if value == "stdio":
            raise ValueError(
                "MCP stdio 传输在 V1 不交付（见 docs/schema_deviations.md）；请使用 http"
            )
        if value == "sse":
            raise ValueError(
                "MCP sse 传输在 V1 不交付（Runtime 侧只有 streamable HTTP 实现，见 "
                "docs/schema_deviations.md）；请使用 http"
            )
        return value


class ChannelOut(BaseModel):
    id: str
    name: str
    channel_type: str
    runtime_id: str | None = None
    settings: dict[str, Any]
    secret_ref_id: str | None = None
    secret_configured: bool = False
    created_at: str
    updated_at: str


class ChannelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    channel_type: Literal["wecom", "web", "cli", "other"]
    #: 通道归属的 Runtime（MAJOR-02）。单 Runtime 部署可省略（自动归属唯一 Runtime）；
    #: 多 Runtime 时必须显式指定，否则 400 CHANNEL_RUNTIME_REQUIRED。
    runtime_id: str | None = Field(default=None, max_length=64)
    settings: dict[str, Any] = Field(default_factory=dict)
    secret_ref_id: str | None = Field(default=None, max_length=64)


class ChannelPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    channel_type: Literal["wecom", "web", "cli", "other"] | None = None
    runtime_id: str | None = Field(default=None, max_length=64)
    settings: dict[str, Any] | None = None
    secret_ref_id: str | None = Field(default=None, max_length=64)


# --- DEF-008：通道运行时（长连接 / 出站 / 测试）契约 ---
class ChannelRuntimeState(BaseModel):
    """Runtime 侧单通道运行态（不含任何密钥明文）。"""

    name: str
    channel_type: str = "wecom"
    bot_id: str = ""
    status: str
    connected: bool = False
    long_connection: bool = False
    outbound: str = "none"
    heartbeat_seconds: float = 15.0
    reconnect_max_seconds: float = 30.0
    reconnects: int = 0
    heartbeats: int = 0
    inbound_handled: int = 0
    outbound_sent: int = 0
    recent_reconnect_delays: list[float] = Field(default_factory=list)
    credential: str = "none"
    secret_ref_name: str = ""
    #: v1.3.1 方案乙：BotSecret 的 SecretRef 名（只含引用名，绝不含明文）
    bot_secret_ref: str = ""
    last_error: str | None = None
    started_at: str | None = None
    connected_since: str | None = None


class ChannelCommandRequest(BaseModel):
    """send/test 参数。``chat_type=single`` 需 ``user_id``；``group`` 需 ``chat_id``。"""

    text: str | None = Field(default=None, max_length=8000)
    chat_type: Literal["single", "group"] = "single"
    chat_id: str | None = Field(default=None, max_length=128)
    user_id: str | None = Field(default=None, max_length=128)
    timeout_seconds: float = Field(default=15.0, ge=1, le=60)


class ChannelCommandOut(BaseModel):
    """通道命令结果（``connect`` / ``test`` / ``send`` / ``state`` 共用信封）。"""

    model_config = ConfigDict(extra="allow")

    ok: bool
    action: str
    channel_name: str = ""
    runtime_id: str | None = None
    error_code: str | None = None
    message: str | None = None
    channel: dict[str, Any] | None = None
    channels: list[dict[str, Any]] | None = None
    delivery: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    connect: dict[str, Any] | None = None


# --- DEF-015：企微写审批控制面（WC-006） ---
#: 审批派生状态（与 Runtime ``APPROVAL_STATES`` 同源）：``failed`` 表示最近一次执行
#: 尝试失败且已释放领取权（可再次批准），成功执行后由 ``executed`` 覆盖。
ApprovalState = Literal["pending", "approved", "rejected", "executed", "failed"]


class ChannelApprovalOut(BaseModel):
    """审批项（Runtime ``approvals`` 动作与 Console 列表共用结构）。

    ``status`` 是派生状态：``executed`` 优先于 ``failed``，``failed`` 优先于存储状态
    （存储里已执行项仍记为 ``approved``，执行失败项也仍是 ``approved``），因此前端/运维
    可直接按 ``status`` 判定最终执行状态。
    """

    model_config = ConfigDict(extra="allow")

    id: str
    status: ApprovalState = Field(description="pending | approved | rejected | executed | failed")
    executed: bool = False
    user_id: str = ""
    chat_type: str = "single"
    chat_id: str = ""
    msg_id: str = ""
    text: str = ""
    session_key: str = ""
    created_at: str | None = None
    #: v1.1.1 FIX-F3P0：审批项有效期（TTL）；超期后企微文本指令一律拒绝。
    expires_at: str | None = None
    decided_at: str | None = None
    decided_by: str | None = None
    #: v1.3.1 AUDIT-FIX P3-2：真实执行完成时间（未执行/被拒绝为 null）；来源标签与
    #: 「何时执行」都由 Runtime 落库字段直接驱动，不再由前端推断。
    executed_at: str | None = None
    #: 决策来源：``console``（Console UI）/ ``wecom_command``（企微文本指令）/
    #: ``wecom_card``（企微原生卡片点击）；仅历史数据可能为空。
    decided_via: str | None = None
    #: 企微决策者的原始 userid（审计用；``decided_by`` 是它映射到的 Console 用户名）。
    decided_actor: str | None = None
    #: R1 MINOR-3（security）：``decided_by`` 是否来自显式 ``userid=Console 用户名`` 映射。
    #: ``false``/``null`` = 配置字符串或回落 ``allowed_users`` 里的用户名，未经 Console
    #: 账号存在性/active 核验，审计时不得当作真实账号。
    decided_by_verified: bool | None = None
    result: dict[str, Any] | None = None
    #: P3-1（v1.3.4）：审批单的**权威风险级** —— Runtime 判定，取本单待执行调用的最高档
    #: （``read_only`` / ``business_write`` / ``privileged``）。历史审批单 / 无工具的关键词
    #: 兜底审批可能为空串；**空串不等于 business_write**，客户端不得把未知档降级展示。
    risk_level: Literal["read_only", "business_write", "privileged", ""] = Field(
        default="",
        description="权威风险级（Runtime 判定；空串=无待执行调用/历史数据，不得降级为业务写）",
    )
    #: 待执行的工具调用（逐条含 ``risk_level``；即批准后按原样重放的授权范围）。
    pending_tool_calls: list[dict[str, Any]] = Field(
        default_factory=list,
        description="待执行工具调用（call_id/name/arguments/risk_level），批准后按原样重放",
    )


class ChannelApproveRequest(BaseModel):
    """批准/拒绝写任务（``approved=false`` 即拒绝）。

    ``decided_by`` 仅为兼容占位：控制面一律以当前登录用户名记录决策人，
    body 里的值不采信（防止冒名审批）。
    """

    approval_id: str = Field(min_length=1, max_length=64)
    approved: bool
    decided_by: str | None = Field(
        default=None, max_length=128, description="兼容占位：服务端以当前登录用户名为准"
    )
    timeout_seconds: float = Field(default=60.0, ge=1, le=600)

    @field_validator("approval_id")
    @classmethod
    def _approval_id_not_blank(cls, value: str) -> str:
        """MINOR-04：空白串属于参数错误（400），不能下发 Runtime 后变成 502。"""
        stripped = value.strip()
        if not stripped:
            raise ValueError("approval_id 不能为空白字符串")
        return stripped


class ChannelApproveOut(BaseModel):
    """审批决策结果：``status`` ∈ executed|rejected|already_executed|failed。"""

    model_config = ConfigDict(extra="allow")

    ok: bool
    action: str = "approve"
    approval_id: str
    status: str
    executed: bool = False
    runtime_id: str | None = None
    channel_name: str = ""
    approval: ChannelApprovalOut | None = None
    delivery: dict[str, Any] | None = None
    message: str | None = None


class ChannelSettingSpecOut(BaseModel):
    """单个设置键的类型/默认值/取值范围（前端表单直接对齐）。"""

    model_config = ConfigDict(extra="allow")

    type: str
    default: Any = None
    description: str = ""
    minimum: float | None = None
    maximum: float | None = None
    max_length: int | None = None
    max_items: int | None = None
    schemes: list[str] | None = None
    secret_reference: bool | None = None
    deprecated: bool | None = None


class ChannelTypeSettingsOut(BaseModel):
    keys: dict[str, ChannelSettingSpecOut]
    defaults: dict[str, Any]
    #: 新建 Channel 表单预填值（= ``defaults`` 叠加创建期默认层，如企微官方长连接地址）。
    #: 只供前端表单预填，不参与运行期合并；服务端创建接口也不自动注入。
    creation_defaults: dict[str, Any] = Field(default_factory=dict)


class ChannelSettingsSchemaOut(BaseModel):
    """``GET /channels/settings-schema``：channel settings 契约权威声明。"""

    channel_types: dict[str, ChannelTypeSettingsOut]
    unknown_key_behavior: dict[str, Any]


# --- B-07 密钥 / 指标 / 审计 ---
class SecretOut(BaseModel):
    id: str
    name: str
    algorithm: str
    key_version: int
    fingerprint: str
    configured: bool
    rotated_at: str | None = None
    created_at: str
    updated_at: str
    value: str | None = None


class SecretReferrerOut(BaseModel):
    """DEF-016：经由 ``secret_ref_id`` 直接引用该密钥的配置资源。

    删除守卫（``409 SECRET_IN_USE``）早就用同一份数据，但此前没有查询端点，
    Console 只能展示显式 ``SecretBinding``，于是被 Provider/MCP/通道引用的密钥
    仍显示「无绑定，可安全删除」——纯显示误导。
    """

    resource_type: Literal["provider", "mcp", "channel"]
    resource_id: str
    name: str


class SecretReferrersOut(BaseModel):
    secret_id: str
    references: list[SecretReferrerOut]
    references_count: int


class SecretCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:/-]+$")
    # CR-001：不设最小长度（短密钥合法）；空值由服务端以 SECRET_VALUE_REQUIRED 提示，
    # 无密钥场景请不绑定 secret_ref_id 而不是存空密钥。
    value: str = Field(max_length=8192)


class SecretRotate(BaseModel):
    value: str = Field(max_length=8192)


class SecretBindingOut(BaseModel):
    id: str
    secret_id: str
    resource_type: str
    resource_id: str
    purpose: str
    created_at: str


class SecretBindingCreate(BaseModel):
    secret_id: str = Field(min_length=1, max_length=64)
    resource_type: Literal["provider", "mcp", "channel", "runtime", "node", "memory"]
    resource_id: str = Field(min_length=1, max_length=64)
    purpose: str = Field(min_length=1, max_length=128)


# --- CM-006 / CFG-008 / CFG-009 / CFG-010 / RT-008 ---
class RuntimeGroupOut(BaseModel):
    id: str
    name: str
    description: str
    member_count: int
    member_ids: list[str]
    created_at: str


class RuntimeGroupCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=500)


class RuntimeGroupMembers(BaseModel):
    runtime_ids: list[str] = Field(min_length=1, max_length=200)


class BatchPublishRequest(BaseModel):
    config_version_id: str = Field(min_length=1, max_length=64)
    require_ready: bool = True


class CanaryCreate(BaseModel):
    config_version_id: str = Field(min_length=1, max_length=64)
    pilot_runtime_id: str | None = Field(default=None, max_length=64)
    #: 扩大阶段每批成员数：1 = 逐台扩大（默认，最保守）；N = 每批 N 台。
    batch_size: int = Field(default=1, ge=1, le=100)

    @field_validator("batch_size", mode="before")
    @classmethod
    def _reject_bool(cls, value: object) -> object:
        """``batch_size: true`` 不能被宽松转换成 1（复审 INFO-1）：布尔不是批量粒度。"""
        if isinstance(value, bool):
            raise ValueError("batch_size 必须是 1~100 的整数")
        return value


class CanaryOut(BaseModel):
    id: str
    group_id: str
    #: v1.3 方案甲：版本退役删除后历史灰度仍可读 —— 外键 SET NULL，靠 config_version_no 快照。
    config_version_id: str | None = None
    config_version_no: int | None = None
    status: str
    phase: str
    pilot_runtime_id: str | None = None
    members: list[str] = Field(default_factory=list)
    results: dict[str, Any] = Field(default_factory=dict)
    applied_count: int = 0
    member_count: int = 0
    batch_size: int = 1
    #: 批次流水：seq / phase / runtime_ids / status / 起止时间 / stop_reason
    batches: list[dict[str, Any]] = Field(default_factory=list)
    #: 进度：planned_batches / completed_batches / applied_count / percent
    progress: dict[str, Any] = Field(default_factory=dict)
    #: 试点应用后的健康观察结果（checks 逐项 ok）
    pilot_health: dict[str, Any] | None = None
    #: 失败 Runtime 与差异（desired/applied/error/config_diff/health）
    failure: dict[str, Any] | None = None
    stop_reason: str | None = None
    created_by: str | None = None
    created_at: str
    updated_at: str


class DriftCorrectionRequest(BaseModel):
    action: Literal["reapply", "accept_applied", "rollback"]
    target_version_id: str | None = Field(default=None, max_length=64)


class MetricsPurgeRequest(BaseModel):
    retention_days: int = Field(default=30, ge=1, le=3650)


class ConfigImportRequest(BaseModel):
    bundle: dict[str, Any]
    dry_run: bool = False


# --- SEC-007：高风险操作二次确认凭据 ---
class ConfirmationCreate(BaseModel):
    """发起一次高风险操作确认。

    ``intent`` 必须与随后执行接口的请求体**逐字段一致**：服务端只保存它的
    sha256，执行时重算比对，防止「确认 A 执行 B」的偷换。
    """

    action: Literal[
        "secret.rotate", "secret.delete", "secret.rekey",
        "mcp.server.create", "mcp.server.update", "mcp.server.delete",
        "runtime.recreate",
        # v1.2 F1 W2-5（D8-1）：provisioning 与 recreate 同级（新建容器/消耗 Node 容量）。
        "runtime.provision",
        # v1.2 F1 W2-6（D8）：deprovision 删卷（卷默认保留，删卷才需要确认）。
        "runtime.deprovision",
        # v1.2 F1 W2-6（D8-2）：容器未清理仍强制物理删除（超管专属）。
        "runtime.purge_force",
    ]
    target_type: Literal["secret", "mcp_server", "runtime"]
    target_id: str = Field(min_length=1, max_length=128)
    intent: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=500)
    ttl_seconds: int | None = Field(default=None, ge=30, le=3600)


class ConfirmationConfirm(BaseModel):
    #: 二次确认（申请人本人）必填；审批（另一位管理员）留空。
    token: str | None = Field(default=None, max_length=200)


class ConfirmationOut(BaseModel):
    """凭据的可回读视图：**不含 token**（token 只在创建响应出现一次）。"""

    id: str
    action: str
    target_type: str
    target_id: str
    intent_sha256: str
    reason: str = ""
    status: str
    requested_by: str | None = None
    requested_at: str
    expires_at: str
    confirmed_by: str | None = None
    confirmed_at: str | None = None
    confirm_method: str = ""
    consumed_by: str | None = None
    consumed_at: str | None = None


class ConfirmationCreatedOut(ConfirmationOut):
    #: 一次性明文凭据，仅在本响应出现一次，服务端只存 sha256。
    confirm_token: str


# --- v1.1 Skill 独立资源（SKILL-002 / design 02 §6） ---
class SkillReferenceOut(BaseModel):
    """挂载该技能的 Profile 引用摘要（详情页 / 删除守卫 409 共用）。"""

    binding_id: str
    profile_id: str
    profile_name: str
    profile_slug: str
    version_policy: Literal["pinned", "follow_published"]
    pinned_version_id: str | None = None
    priority: int
    enabled: bool


class SkillDependencyReferenceOut(BaseModel):
    """依赖该技能的其他技能（删除守卫第二类引用方；依赖管理在 W2-1b）。"""

    skill_id: str
    skill_name: str
    skill_version_id: str
    version: int
    version_constraint: str
    optional: bool


class SkillFileOut(BaseModel):
    """版本文件（``rel_path`` 相对技能根，不含 ``skills/<name>/`` 前缀）。"""

    rel_path: str
    sha256: str
    size_bytes: int
    content_kind: Literal["doc", "script", "asset"]
    #: 文件正文（SKILL.md / 脚本）。**只有** ``include_body=true`` 的请求才产出该键；
    #: 未请求时服务端不返回 body（`None` 在此语义下恒等于「未请求」，``fa_skill_files.body``
    #: 是 NOT NULL 列）。v1.1 旅程缺陷 P2-1 的根因就在这里：字段未声明 → FastAPI 用
    #: ``response_model`` 序列化时把 service 层已经产出的 ``files[].body`` **静默剥离**，
    #: 前端「另存草稿/基于版本预填」因此拿到空正文 + 0 B 脚本。
    body: str | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_body(self, handler: Any) -> Any:
        """未请求正文时连键都不出现（保持 include_body=false 的历史响应形状）。"""
        data = handler(self)
        if isinstance(data, dict) and data.get("body") is None:
            data.pop("body", None)
        return data

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> Any:
        """契约里保留完整字段表。

        ``model_serializer`` 的返回标注是 ``Any``，pydantic 在**序列化模式**下会把
        整个模型的 JSON schema 塌成 ``{}``（FastAPI 导 OpenAPI 用的正是序列化模式）——
        那样 ``docs/contracts/openapi.json`` 里的 ``SkillFileOut`` 就会变成空对象，
        前端据此生成的类型会丢掉 ``rel_path`` / ``sha256`` / ``size_bytes`` /
        ``content_kind``，比 P2-1 本身更糟。这里剥掉 core schema 上的 ``serialization``
        键再交给 handler，schema 回到「字段全表 + 可选 body」，而运行时丢弃逻辑
        完全由上面的 serializer 决定（用例覆盖两种形状）。
        """
        schema = dict(core_schema) if isinstance(core_schema, dict) else core_schema
        if isinstance(schema, dict):
            schema.pop("serialization", None)
        return handler(schema)


class SkillOut(BaseModel):
    id: str
    name: str
    display_name: str = ""
    description: str = ""
    risk_level: Literal["read_only", "business_write", "privileged"] = "read_only"
    status: Literal["active", "deprecated", "archived"] = "active"
    labels: list[str] = Field(default_factory=list)
    owner_id: str | None = None
    created_at: str
    updated_at: str
    #: 最新版本号 / 最新已发布版本号（无版本时为 null）
    latest_version: int | None = None
    latest_published_version: int | None = None
    #: 被 Profile 挂载的引用计数（详情页同时给出 references 明细）
    binding_count: int = 0
    references: list[SkillReferenceOut] | None = None


class SkillCreate(BaseModel):
    #: 全局唯一技能名（目录名），创建后发布过版本即不可再改；正则校验在服务层
    #: （``skill_service.validate_skill_name``，与需求 SKILL-001 逐字一致）
    name: str = Field(max_length=200)
    display_name: str = Field(default="", max_length=128)
    description: str = Field(default="", max_length=1000)
    labels: list[str] = Field(default_factory=list, max_length=20)
    risk_level: Literal["read_only", "business_write", "privileged"] = "read_only"


class SkillPatch(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    display_name: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=1000)
    labels: list[str] | None = Field(default=None, max_length=20)
    risk_level: Literal["read_only", "business_write", "privileged"] | None = None
    status: Literal["active", "deprecated", "archived"] | None = None


class SkillFileWrite(BaseModel):
    """附属脚本文件（白名单 .py/.sh/.js/.mjs；``sha256`` 可选，提交则必须与内容一致）。"""

    rel_path: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=262144)
    sha256: str | None = Field(default=None, max_length=64)


class SkillVersionCreate(BaseModel):
    #: 入口文档正文（必填、非空、≤256KB）
    skill_md: str = Field(min_length=1, max_length=262144)
    files: list[SkillFileWrite] = Field(default_factory=list, max_length=63)
    changelog: str = Field(default="", max_length=2000)
    based_on_version: int | None = Field(default=None, ge=1)


class SkillVersionOut(BaseModel):
    id: str
    skill_id: str
    version: int
    status: Literal["draft", "published", "revoked"]
    entry_rel_path: str = "SKILL.md"
    manifest_sha256: str = ""
    file_count: int = 0
    total_bytes: int = 0
    changelog: str = ""
    based_on_version: int | None = None
    created_by: str | None = None
    created_at: str
    published_at: str | None = None
    #: 发布者（0012 schema 无该列；由审计 skill.version.publish 的 actor 承载，此处为请求主体回显）
    published_by: str | None = None
    revoked_at: str | None = None
    files: list[SkillFileOut] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# v1.1 W2-1b：Profile 多条挂载（SKILL-003）/ 使用面 / 技能依赖
# ---------------------------------------------------------------------------
class SkillResolutionErrorOut(BaseModel):
    """挂载解析失败的错误口径（与 ``skill_binding_service`` 的 fail-closed 错误码一致）。"""

    code: str
    message: str


class ProfileSkillMountOut(BaseModel):
    """一个 Profile × Skill 挂载（``version_mode`` 是 SKILL-003 口径，映射绑定策略）。"""

    binding_id: str
    skill_id: str
    #: 技能名（目录名，``fa_skills.name``；下发路径 ``skills/<slug>/...`` 用它）
    slug: str
    name: str
    display_name: str = ""
    description: str = ""
    risk_level: Literal["read_only", "business_write", "privileged"] = "read_only"
    skill_status: Literal["active", "deprecated", "archived"] = "active"
    #: latest = 跟随最新已发布版（DB ``follow_published``）/ pinned = 锁定版本
    version_mode: Literal["latest", "pinned"] = "latest"
    pinned_version: int | None = None
    pinned_version_id: str | None = None
    #: 注入顺序（DB ``fa_skill_bindings.priority``，越小越靠前）
    sort_order: int = 100
    enabled: bool = True
    #: 当前生效的已发布版本号（解析失败时为 null，原因见 ``resolution_error``）
    resolved_version: int | None = None
    resolved_version_id: str | None = None
    resolvable: bool = True
    resolution_error: SkillResolutionErrorOut | None = None


class ProfileSkillsOut(BaseModel):
    profile_id: str
    profile_slug: str
    skills: list[ProfileSkillMountOut] = Field(default_factory=list)
    #: 全部挂载都能被解析成可发布技能集（任一失败即 false）
    resolvable: bool = True


class ProfileSkillMountIn(BaseModel):
    skill_id: str = Field(min_length=1, max_length=64)
    version_mode: Literal["latest", "pinned"] = "latest"
    #: 锁定版本号（``version_mode='pinned'`` 必填；必须是已发布版本）
    pinned_version: int | None = Field(default=None, ge=1, le=1_000_000)
    enabled: bool = True
    #: 注入顺序；数组顺序即默认顺序（全部省略时按 10/20/30… 落库）
    sort_order: int | None = Field(default=None, ge=0, le=1_000_000)


class ProfileSkillsPut(BaseModel):
    """批量挂载：整体替换该 Profile 的挂载集（挂载 / 卸载 / 排序 / 版本模式一次提交）。"""

    skills: list[ProfileSkillMountIn] = Field(default_factory=list, max_length=64)


class ProfileSkillsWriteOut(ProfileSkillsOut):
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)


class SkillUsageProfileOut(BaseModel):
    binding_id: str
    profile_id: str
    profile_name: str
    profile_slug: str
    version_mode: Literal["latest", "pinned"] = "latest"
    pinned_version: int | None = None
    resolved_version: int | None = None
    enabled: bool = True
    sort_order: int = 100


class SkillUsageConfigVersionOut(BaseModel):
    config_version_id: str
    template_id: str
    version_no: int
    status: str
    skill_version_id: str
    resolved_at: str


class SkillUsageRuntimeOut(BaseModel):
    runtime_id: str
    name: str
    status: str
    desired_version_id: str | None = None
    applied_version_id: str | None = None


class SkillUsageOut(BaseModel):
    """使用面（design 02 §6）：挂载 Profile / 引用配置版本 / 下发 Runtime。"""

    skill_id: str
    slug: str
    name: str
    profile_count: int = 0
    config_version_count: int = 0
    runtime_count: int = 0
    profiles: list[SkillUsageProfileOut] = Field(default_factory=list)
    config_versions: list[SkillUsageConfigVersionOut] = Field(default_factory=list)
    runtimes: list[SkillUsageRuntimeOut] = Field(default_factory=list)


class SkillDependencyIn(BaseModel):
    depends_on_skill_id: str = Field(min_length=1, max_length=64)
    #: ``exact:<n>`` / ``>=:<n>``（格式校验在服务层，错误码稳定为 400）
    version_constraint: str = Field(min_length=1, max_length=64)
    optional: bool = False


class SkillDependenciesPut(BaseModel):
    dependencies: list[SkillDependencyIn] = Field(default_factory=list, max_length=64)


class SkillDependencyOut(BaseModel):
    depends_on_skill_id: str
    depends_on_skill_name: str
    version_constraint: str
    optional: bool = False
    #: 满足约束的最新已发布版本（不满足时为 null）
    resolved_version: int | None = None
    resolved_version_id: str | None = None
    satisfied: bool = False
    #: 被依赖技能自身/传递后的风险级别（design 02 §4.2 不变量 7）
    risk_level: Literal["read_only", "business_write", "privileged"] = "read_only"
    effective_risk_level: Literal["read_only", "business_write", "privileged"] = "read_only"


class SkillDependenciesOut(BaseModel):
    skill_id: str
    slug: str
    version: int
    version_id: str
    version_status: Literal["draft", "published", "revoked"]
    effective_risk_level: Literal["read_only", "business_write", "privileged"] = "read_only"
    dependencies: list[SkillDependencyOut] = Field(default_factory=list)
