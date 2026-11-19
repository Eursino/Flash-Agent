"""Console API 的 Pydantic 契约模型（导出 OpenAPI 的单一来源）。"""

from __future__ import annotations

from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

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
class NodeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    host_label: str
    status: str
    version: str
    protocol_version: str
    last_seen_at: str | None = None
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
    created_at: str
    updated_at: str


class RuntimeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    node_id: str | None = Field(default=None, max_length=64)


class EnrollmentOut(BaseModel):
    token_id: str
    enrollment_token: str
    expires_at: str
    device_type: str
    target_id: str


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
    body: dict[str, Any]


class ConfigVersionCreate(BaseModel):
    template_id: str = Field(min_length=1, max_length=64)
    body: dict[str, Any]
    change_summary: str = Field(default="", max_length=500)


class ValidationOut(BaseModel):
    valid: bool
    errors: list[str]


class PublishOut(BaseModel):
    version: ConfigVersionOut
    affected_runtime_ids: list[str]


class DiffOut(BaseModel):
    left: str
    right: str
    changes: dict[str, Any]


# --- operations / tests / metrics / audit / backups ---
class OperationCreate(BaseModel):
    operation_type: Literal[
        "config_apply", "config_rollback", "restart", "start", "stop", "recreate", "upgrade", "rollback"
    ]
    params: dict[str, Any] = Field(default_factory=dict)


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


class AuditEventOut(BaseModel):
    id: str
    actor_id: str | None
    actor_type: str
    action: str
    target_type: str
    target_id: str
    request_id: str | None
    ip_address: str | None
    outcome: str
    created_at: str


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


class HealthOut(BaseModel):
    status: str
    version: str
    database: dict[str, Any]
