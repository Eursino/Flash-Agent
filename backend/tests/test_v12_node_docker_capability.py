"""v1.2 F1 W2-2：D14 镜像预构建模型下的 Node Docker 能力（证伪用例）。

覆盖范围（设计 `01_node_provisioning.md` §4.4 / §5.4 / §6.1 + `requirements_v1.2.md` D14）：

- ``image_pull_policy``：``Never``（默认，本地预构建镜像，绝不 pull）/ ``IfNotPresent`` /
  ``Always``；pull 后复查本地存在性；失败码 ``PROVISION_IMAGE_PULL_FAILED`` /
  本地缺失码 ``PROVISION_IMAGE_NOT_PRESENT``；
- 镜像白名单 fail-closed：前缀为空 = 拒绝所有 provisioning，且**一个 HTTP 请求都不发**；
  前缀按组件边界匹配（``flash-agent-runtime`` 不放行 ``flash-agent-runtime-evil``）；
- 网络 / 卷 / 特权 / 参数白名单：host 网络、bind mount、docker.sock、``privileged``、
  ``cap_add``、未知键、未知 env/Label 全部拒绝；
- 独立 create（非 recreate 复制旧容器）：body 只含白名单字段，强制
  ``SecurityOpt=["no-new-privileges"]``、``PortBindings={}``、``Privileged=False``；
- remove / 卷管理：404 幂等；容器名必须 ``fa-`` 前缀（不能拿它删 console/pg 容器）；
- ``init_owner``：命令由 Node 生成（``chown -R uid:gid target...``），无论成败强制删容器；
- ``NoopBackend`` 扩展与真实后端**同源校验**（测试替身不是绕过 fail-closed 的后门），
  既有 stop/start/recreate/rollback 行为不变；``UnavailableBackend`` 全部 503 语义。
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Any

import httpx
import pytest

from node.backends import (
    BackendUnavailable,
    DockerApiBackend,
    NoopBackend,
    ProvisionFailed,
    ProvisionPolicy,
    ProvisionRejected,
    UnavailableBackend,
    ensure_image_allowed,
)
from node.container_spec import (
    CODE_CONTAINER_REMOVE_FAILED,
    CODE_CREATE_FAILED,
    CODE_IMAGE_NOT_PRESENT,
    CODE_IMAGE_PULL_FAILED,
    CODE_IMAGE_REJECTED,
    CODE_NETWORK_NOT_ALLOWED,
    CODE_PARAMS_INVALID,
    CODE_VOLUME_INIT_FAILED,
    CODE_VOLUME_OP_FAILED,
    DEFAULT_OWNER,
    PULL_POLICY_ALWAYS,
    PULL_POLICY_IF_NOT_PRESENT,
    PULL_POLICY_NEVER,
    ContainerSpec,
    normalize_container_spec,
    normalize_pull_policy,
)
from node.ownership import expected_labels, validate_provision_labels
from shared.protocols.images import ImageRejected, validate_image

BASE_URL = "https://docker.test:2376"
IMAGE = "flash-agent-runtime:1.2.0"
REGISTRY_IMAGE = "192.168.112.55:5000/flash-agent-runtime:1.2.0"
NODE_ID = "node-1"
RUNTIME_ID = "rt-1"
LABELS = expected_labels(NODE_ID, RUNTIME_ID)
VOLUMES = [
    {"name": "fa-rt-abc12345-data", "target": "/data"},
    {"name": "fa-rt-abc12345-workspace", "target": "/workspace"},
]
CONTAINER = "fa-runtime-abc12345"


def policy(**overrides: Any) -> ProvisionPolicy:
    base: dict[str, Any] = {
        "allowed_image_prefixes": ("flash-agent-runtime",),
        "allowed_networks": ("flash-agent_default",),
        "volume_prefix": "fa-rt-",
    }
    base.update(overrides)
    return ProvisionPolicy(**base)


def provision_spec(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "container_name": CONTAINER,
        "image": IMAGE,
        "network": "flash-agent_default",
        "labels": dict(LABELS),
        "env": {"FA_RUNTIME_ID": RUNTIME_ID, "FA_CONSOLE_URL": "http://console:8000"},
        "volumes": [dict(item) for item in VOLUMES],
        "restart_policy": "unless-stopped",
        "limits": {"memory_bytes": 0, "nano_cpus": 0},
    }
    spec.update(overrides)
    return spec


class FakeDocker:
    """Docker Engine API 的最小假实现：记录请求 + 按路径返回状态码。"""

    def __init__(
        self,
        *,
        images: set[str] | None = None,
        statuses: dict[str, int] | None = None,
        create_id: str = "ctr-0001",
        wait_code: int = 0,
        verify_after_pull_missing: bool = False,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.images: set[str] = set(images or ())
        self.statuses = dict(statuses or {})
        self.create_id = create_id
        self.wait_code = wait_code
        self.verify_after_pull_missing = verify_after_pull_missing
        self.create_bodies: list[dict[str, Any]] = []
        self.pull_params: list[dict[str, str]] = []

    # --- 断言辅助 ---
    def paths(self, method: str | None = None) -> list[str]:
        return [r.url.path for r in self.requests if method is None or r.method == method]

    def count(self, method: str, needle: str) -> int:
        return sum(1 for r in self.requests if r.method == method and needle in r.url.path)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        method = request.method

        if method == "GET" and path.startswith("/images/") and path.endswith("/json"):
            ref = urllib.parse.unquote(path[len("/images/") : -len("/json")])
            present = ref in self.images
            return httpx.Response(
                200 if present else 404,
                json={"Id": "sha256:deadbeef"} if present else {"message": "no such image"},
            )
        if method == "POST" and path == "/images/create":
            params = dict(request.url.params)
            self.pull_params.append(params)
            ref = params.get("fromImage", "")
            tag = params.get("tag")
            if tag:
                ref = f"{ref}:{tag}"
            status = self.statuses.get("pull", 200)
            if status < 400 and not self.verify_after_pull_missing:
                self.images.add(ref)
            return httpx.Response(status, json=[])
        if method == "POST" and path == "/containers/create":
            self.create_bodies.append(json.loads(request.content or b"{}"))
            return httpx.Response(
                self.statuses.get("create", 201),
                json={"Id": self.create_id, "Warnings": []},
            )
        if method == "DELETE" and path.startswith("/containers/"):
            return httpx.Response(self.statuses.get("remove", 204))
        if method == "POST" and path == "/volumes/create":
            return httpx.Response(self.statuses.get("volume_create", 201), json={})
        if method == "GET" and path.startswith("/volumes/"):
            return httpx.Response(self.statuses.get("volume_get", 200), json={})
        if method == "DELETE" and path.startswith("/volumes/"):
            return httpx.Response(self.statuses.get("volume_remove", 204))
        if method == "POST" and path.endswith("/start"):
            return httpx.Response(self.statuses.get("start", 204))
        if method == "POST" and path.endswith("/wait"):
            return httpx.Response(
                self.statuses.get("wait", 200), json={"StatusCode": self.wait_code}
            )
        return httpx.Response(404, json={"message": f"unhandled {method} {path}"})


def make_backend(fake: FakeDocker, *, policy_: ProvisionPolicy | None = None) -> DockerApiBackend:
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    return DockerApiBackend(BASE_URL, client=client, policy=policy_ or policy())


def assert_rejected(exc_info: pytest.ExceptionInfo[BaseException], code: str) -> ProvisionRejected:
    error = exc_info.value
    assert isinstance(error, ProvisionRejected), error
    assert error.code == code
    return error


def assert_failed(exc_info: pytest.ExceptionInfo[BaseException], code: str) -> ProvisionFailed:
    error = exc_info.value
    assert isinstance(error, ProvisionFailed), error
    assert error.code == code
    return error


# =============================================================================
# 1. 策略与配置（D14 默认 Never / 白名单空 = 关闭 provisioning）
# =============================================================================


def test_default_policy_is_never_and_disabled() -> None:
    default = ProvisionPolicy()
    assert default.pull_policy == PULL_POLICY_NEVER
    assert default.provisioning_enabled is False  # 空镜像前缀 = 拒绝所有 provisioning
    env_default = ProvisionPolicy.from_env({})
    assert env_default.pull_policy == PULL_POLICY_NEVER
    assert env_default.allowed_image_prefixes == ()
    assert env_default.provisioning_enabled is False
    assert env_default.allowed_networks == ("flash-agent_default",)
    assert env_default.volume_prefix == "fa-rt-"


def test_policy_from_env_parses_all_keys() -> None:
    parsed = ProvisionPolicy.from_env(
        {
            "FA_NODE_ALLOWED_IMAGE_PREFIXES": "192.168.112.55:5000/, flash-agent-runtime",
            "FA_NODE_ALLOWED_NETWORKS": "flash-agent_default,flash-agent_ops",
            "FA_NODE_VOLUME_PREFIX": "fa-prod-",
            "FA_NODE_IMAGE_PULL_POLICY": "ifnotpresent",
        }
    )
    assert parsed.allowed_image_prefixes == ("192.168.112.55:5000/", "flash-agent-runtime")
    assert parsed.allowed_networks == ("flash-agent_default", "flash-agent_ops")
    assert parsed.volume_prefix == "fa-prod-"
    assert parsed.pull_policy == PULL_POLICY_IF_NOT_PRESENT
    assert parsed.provisioning_enabled is True


def test_invalid_pull_policy_fails_closed_without_crashing_startup() -> None:
    parsed = ProvisionPolicy.from_env(
        {"FA_NODE_ALLOWED_IMAGE_PREFIXES": "flash-agent-runtime", "FA_NODE_IMAGE_PULL_POLICY": "sometimes"}
    )
    # 不抛：Node 仍能启动（/ready 与既有生命周期动作），但 provisioning 全部 fail-closed
    assert parsed.config_error and "image_pull_policy" in parsed.config_error
    assert parsed.pull_policy == PULL_POLICY_NEVER
    assert parsed.provisioning_enabled is False


@pytest.mark.parametrize("raw", ["Never", "never", "NEVER", "IfNotPresent", "always"])
def test_normalize_pull_policy_accepts_known_values_case_insensitively(raw: str) -> None:
    assert normalize_pull_policy(raw) in {PULL_POLICY_NEVER, PULL_POLICY_IF_NOT_PRESENT, PULL_POLICY_ALWAYS}


def test_normalize_pull_policy_rejects_unknown() -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_pull_policy("OnDemand")
    assert_rejected(excinfo, CODE_PARAMS_INVALID)


# =============================================================================
# 2. pull 策略（D14：默认 Never，本地预构建镜像）
# =============================================================================


async def test_never_with_local_image_does_not_pull() -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake)  # 默认 policy → Never
    result = await backend.pull_image(IMAGE)
    assert result == {"image": IMAGE, "policy": PULL_POLICY_NEVER, "pulled": False, "present": True}
    assert fake.count("POST", "/images/create") == 0


async def test_never_without_local_image_fails_without_pull() -> None:
    fake = FakeDocker()
    backend = make_backend(fake)
    with pytest.raises(ProvisionFailed) as excinfo:
        await backend.pull_image(IMAGE)
    assert_failed(excinfo, CODE_IMAGE_NOT_PRESENT)
    assert fake.count("POST", "/images/create") == 0


async def test_if_not_present_pulls_only_when_missing() -> None:
    fake = FakeDocker()
    backend = make_backend(fake, policy_=policy(pull_policy=PULL_POLICY_IF_NOT_PRESENT))
    result = await backend.pull_image(IMAGE)
    assert result["pulled"] is True
    assert fake.pull_params == [{"fromImage": "flash-agent-runtime", "tag": "1.2.0"}]

    fake2 = FakeDocker(images={IMAGE})
    backend2 = make_backend(fake2, policy_=policy(pull_policy=PULL_POLICY_IF_NOT_PRESENT))
    result2 = await backend2.pull_image(IMAGE)
    assert result2["pulled"] is False
    assert fake2.count("POST", "/images/create") == 0


async def test_always_pulls_even_when_present() -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake, policy_=policy(pull_policy=PULL_POLICY_ALWAYS))
    result = await backend.pull_image(IMAGE)
    assert result["pulled"] is True
    assert fake.count("POST", "/images/create") == 1


async def test_pull_failure_maps_to_pull_failed() -> None:
    fake = FakeDocker(statuses={"pull": 500})
    backend = make_backend(fake, policy_=policy(pull_policy=PULL_POLICY_ALWAYS))
    with pytest.raises(ProvisionFailed) as excinfo:
        await backend.pull_image(IMAGE)
    error = assert_failed(excinfo, CODE_IMAGE_PULL_FAILED)
    assert "500" in str(error)


async def test_pull_success_but_image_missing_fails_verification() -> None:
    fake = FakeDocker(verify_after_pull_missing=True)
    backend = make_backend(fake, policy_=policy(pull_policy=PULL_POLICY_ALWAYS))
    with pytest.raises(ProvisionFailed) as excinfo:
        await backend.pull_image(IMAGE)
    assert_failed(excinfo, CODE_IMAGE_PULL_FAILED)


async def test_digest_pull_uses_full_reference() -> None:
    digest = "sha256:" + "a" * 64
    ref = f"flash-agent-runtime@{digest}"
    fake = FakeDocker()
    backend = make_backend(fake, policy_=policy(pull_policy=PULL_POLICY_IF_NOT_PRESENT))
    result = await backend.pull_image(ref)
    assert result["pulled"] is True
    assert fake.pull_params == [{"fromImage": ref}]
    assert digest in ref


async def test_pull_rejects_image_outside_whitelist_without_http() -> None:
    fake = FakeDocker(images={"alpine:3.20"})
    backend = make_backend(fake)
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.pull_image("alpine:3.20")
    assert_rejected(excinfo, CODE_IMAGE_REJECTED)
    assert fake.requests == []


# =============================================================================
# 3. 镜像白名单（fail-closed）
# =============================================================================


async def test_empty_whitelist_rejects_everything_without_http() -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake, policy_=ProvisionPolicy())
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.create_container(provision_spec(), required_labels=LABELS)
    error = assert_rejected(excinfo, CODE_IMAGE_REJECTED)
    assert "FA_NODE_ALLOWED_IMAGE_PREFIXES" in str(error)
    assert fake.requests == []


async def test_prefix_boundary_rejects_lookalike_repository() -> None:
    fake = FakeDocker(images={"flash-agent-runtime-evil:1.0"})
    backend = make_backend(fake)
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.create_container(
            provision_spec(image="flash-agent-runtime-evil:1.0"), required_labels=LABELS
        )
    assert_rejected(excinfo, CODE_IMAGE_REJECTED)
    assert fake.requests == []


async def test_latest_tag_rejected() -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(
            provision_spec(image="flash-agent-runtime:latest"), policy(), required_labels=LABELS
        )
    assert_rejected(excinfo, CODE_IMAGE_REJECTED)


async def test_non_whitelisted_registry_rejected() -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(
            provision_spec(image=REGISTRY_IMAGE), policy(allowed_image_prefixes=("localhost:5000/",)),
            required_labels=LABELS,
        )
    error = assert_rejected(excinfo, CODE_IMAGE_REJECTED)
    assert REGISTRY_IMAGE in str(error)


def test_registry_with_port_reference_is_allowed() -> None:
    # D14 跨主机场景：本机/内网仓库 ``registry:port/repo:tag`` 必须能通过引用校验
    assert validate_image(REGISTRY_IMAGE) == REGISTRY_IMAGE
    assert validate_image("registry.internal:5000/flash-agent-runtime:0.2.0")
    allowed = policy(allowed_image_prefixes=("192.168.112.55:5000/",))
    assert ensure_image_allowed(REGISTRY_IMAGE, allowed) == REGISTRY_IMAGE


@pytest.mark.parametrize(
    "ref",
    [
        "registry.internal:5000/flash-agent-runtime",  # 无 tag
        "registry.internal:5000/flash-agent-runtime:latest",  # latest
        "registry.internal:abc/flash-agent-runtime:1.0",  # 非数字端口
        "flash-agent-runtime",  # 裸引用
        "flash-agent-runtime:1.2.0/sub",  # tag 后还有路径
    ],
)
def test_registry_reference_still_requires_fixed_tag(ref: str) -> None:
    with pytest.raises(ImageRejected):
        validate_image(ref)


# =============================================================================
# 4. 网络白名单
# =============================================================================


@pytest.mark.parametrize("network", ["host", "none", "bridge", "default"])
def test_reserved_networks_always_rejected(network: str) -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(
            provision_spec(network=network), policy(allowed_networks=(network,))
        )
    assert_rejected(excinfo, CODE_NETWORK_NOT_ALLOWED)


def test_unknown_network_rejected() -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(provision_spec(network="attacker_net"), policy())
    error = assert_rejected(excinfo, CODE_NETWORK_NOT_ALLOWED)
    assert "attacker_net" in str(error)


async def test_allowed_network_reaches_create_body() -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake)
    await backend.create_container(provision_spec(), required_labels=LABELS)
    assert fake.create_bodies[0]["HostConfig"]["NetworkMode"] == "flash-agent_default"


# =============================================================================
# 5. 卷白名单（只允许具名卷；拒绝 bind / docker.sock）
# =============================================================================


@pytest.mark.parametrize(
    "volumes",
    [
        [{"name": "/srv/runtime-data", "target": "/data"}],  # bind 源绝对路径
        [{"name": "fa-rt-x-data", "target": "/var/run/docker.sock"}],  # docker.sock
        [{"name": "other-data", "target": "/data"}],  # 前缀不符
        [{"name": "evil-data", "target": "/data", "source": "/host"}],  # 未知键
        [{"name": "fa-rt-../escape", "target": "/data"}],  # 卷名内路径穿越
        [{"name": "fa-rt-x-data", "target": "/data/../../etc"}],  # 挂载点穿越
    ],
)
def test_dangerous_volumes_rejected(volumes: list[dict[str, Any]]) -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(provision_spec(volumes=volumes), policy(), required_labels=LABELS)
    assert_rejected(excinfo, CODE_PARAMS_INVALID)


async def test_named_volumes_become_binds() -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake)
    await backend.create_container(provision_spec(), required_labels=LABELS)
    binds = fake.create_bodies[0]["HostConfig"]["Binds"]
    assert binds == [
        "fa-rt-abc12345-data:/data",
        "fa-rt-abc12345-workspace:/workspace",
    ]
    assert all(":" in item and not item.startswith("/") for item in binds)


# =============================================================================
# 6. 特权 / 参数白名单（未知键一律拒绝）
# =============================================================================


@pytest.mark.parametrize(
    "dangerous_key",
    [
        "privileged",
        "cap_add",
        "cap_add",
        "devices",
        "pid_mode",
        "ipc_mode",
        "userns_mode",
        "network_mode",
        "ports",
        "port_bindings",
        "binds",
        "cmd",
        "entrypoint",
        "user",
        "host_config",
        "security_opt",
    ],
)
def test_privileged_and_escape_keys_rejected(dangerous_key: str) -> None:
    spec = provision_spec()
    spec[dangerous_key] = True
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(spec, policy(), required_labels=LABELS)
    error = assert_rejected(excinfo, CODE_PARAMS_INVALID)
    assert dangerous_key in str(error)


def test_unknown_top_level_key_rejected() -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(
            provision_spec(image_pull_policy="Always"), policy(), required_labels=LABELS
        )
    assert_rejected(excinfo, CODE_PARAMS_INVALID)


@pytest.mark.parametrize(
    "env",
    [
        {"LD_PRELOAD": "/tmp/evil.so"},
        {"DOCKER_HOST": "tcp://attacker:2375"},
        {"FA_RUNTIME_ID": "rt\nINJECTED=1"},
        {"FA_RUNTIME_ID": "x" * 4097},
    ],
)
def test_env_whitelist_rejected(env: dict[str, str]) -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(provision_spec(env=env), policy(), required_labels=LABELS)
    assert_rejected(excinfo, CODE_PARAMS_INVALID)


def test_labels_must_match_expected_exactly() -> None:
    for broken in (
        {k: v for k, v in LABELS.items() if k != "com.flashagent.runtime_id"},
        {**LABELS, "com.flashagent.evil": "1"},
        {**LABELS, "com.flashagent.node_id": "node-2"},
    ):
        with pytest.raises(ProvisionRejected) as excinfo:
            normalize_container_spec(provision_spec(labels=broken), policy(), required_labels=LABELS)
        assert_rejected(excinfo, CODE_PARAMS_INVALID)


def test_provisioned_by_label_is_node_reserved() -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(
            provision_spec(labels={**LABELS, "com.flashagent.provisioned_by": "console"}),
            policy(),
            required_labels=LABELS,
        )
    assert_rejected(excinfo, CODE_PARAMS_INVALID)


def test_restart_policy_whitelist() -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(provision_spec(restart_policy="always"), policy(), required_labels=LABELS)
    assert_rejected(excinfo, CODE_PARAMS_INVALID)


@pytest.mark.parametrize(
    "limits",
    [
        {"memory_bytes": -1},
        {"memory_bytes": True},
        {"nano_cpus": "1000000000"},
        {"cpu_shares": 1024},
        {"memory_bytes": 1 << 41},
    ],
)
def test_limits_validation(limits: dict[str, Any]) -> None:
    with pytest.raises(ProvisionRejected) as excinfo:
        normalize_container_spec(provision_spec(limits=limits), policy(), required_labels=LABELS)
    assert_rejected(excinfo, CODE_PARAMS_INVALID)


# =============================================================================
# 7. 独立 create（非 recreate 复制旧容器）
# =============================================================================


async def test_create_container_posts_whitelisted_body() -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake)
    result = await backend.create_container(provision_spec(), required_labels=LABELS)

    assert result["container"] == CONTAINER
    assert result["id"] == "ctr-0001"
    assert len(fake.create_bodies) == 1
    body = fake.create_bodies[0]
    assert set(body) == {"Image", "Env", "Labels", "HostConfig"}
    assert body["Image"] == IMAGE
    assert "FA_RUNTIME_ID=rt-1" in body["Env"]
    assert body["Labels"]["com.flashagent.provisioned_by"] == "node"
    assert body["Labels"]["com.flashagent.runtime_id"] == RUNTIME_ID

    host = body["HostConfig"]
    assert set(host) == {
        "Binds",
        "NetworkMode",
        "RestartPolicy",
        "Memory",
        "NanoCpus",
        "SecurityOpt",
        "PortBindings",
        "Privileged",
    }
    assert host["SecurityOpt"] == ["no-new-privileges"]
    assert host["PortBindings"] == {}
    assert host["Privileged"] is False
    assert "CapAdd" not in host and "Devices" not in host
    # create 请求必须显式带 name（不是 recreate 的 rename 流程）
    assert fake.requests[-1].url.params["name"] == CONTAINER


async def test_create_rejects_missing_local_image_before_create() -> None:
    fake = FakeDocker()
    backend = make_backend(fake)
    with pytest.raises(ProvisionFailed) as excinfo:
        await backend.create_container(provision_spec(), required_labels=LABELS)
    assert_failed(excinfo, CODE_IMAGE_NOT_PRESENT)
    assert fake.count("POST", "/containers/create") == 0


async def test_create_failure_maps_to_create_failed() -> None:
    fake = FakeDocker(images={IMAGE}, statuses={"create": 500})
    backend = make_backend(fake)
    with pytest.raises(ProvisionFailed) as excinfo:
        await backend.create_container(provision_spec(), required_labels=LABELS)
    assert_failed(excinfo, CODE_CREATE_FAILED)


async def test_create_container_name_requires_fa_prefix() -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake)
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.create_container(
            provision_spec(container_name="flash-agent-postgres-postgres-1"), required_labels=LABELS
        )
    assert_rejected(excinfo, CODE_PARAMS_INVALID)
    assert fake.requests == []


async def test_create_container_spec_object_still_checked_against_policy() -> None:
    fake = FakeDocker(images={"alpine:3.20"})
    backend = make_backend(fake)
    forged = ContainerSpec(
        container_name=CONTAINER,
        image="alpine:3.20",
        network="flash-agent_default",
        labels=dict(LABELS),
    )
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.create_container(forged)
    assert_rejected(excinfo, CODE_IMAGE_REJECTED)

    # 即使调用方直接构造 ContainerSpec，也要复核 Label 与期望一致
    allowed_forged = ContainerSpec(
        container_name=CONTAINER,
        image=IMAGE,
        network="flash-agent_default",
        labels={"com.flashagent.managed": "false"},
    )
    with pytest.raises(ProvisionRejected) as excinfo2:
        await backend.create_container(allowed_forged, required_labels=LABELS)
    assert_rejected(excinfo2, CODE_PARAMS_INVALID)


# =============================================================================
# 8. remove 容器 / 卷管理（404 幂等）
# =============================================================================


async def test_remove_container_is_idempotent_on_404() -> None:
    fake = FakeDocker(statuses={"remove": 404})
    backend = make_backend(fake)
    result = await backend.remove_container(CONTAINER, force=True)
    assert result == {"container": CONTAINER, "removed": False}
    request = fake.requests[-1]
    assert request.url.params["force"] == "true"
    assert request.url.params["v"] == "false"


async def test_remove_container_conflict_raises() -> None:
    fake = FakeDocker(statuses={"remove": 409})
    backend = make_backend(fake)
    with pytest.raises(ProvisionFailed) as excinfo:
        await backend.remove_container(CONTAINER)
    assert_failed(excinfo, CODE_CONTAINER_REMOVE_FAILED)


@pytest.mark.parametrize(
    "name",
    ["flash-agent-postgres-postgres-1", "fa-runtime/../etc", "", "node-a"],
)
async def test_remove_container_rejects_unmanaged_names(name: str) -> None:
    fake = FakeDocker()
    backend = make_backend(fake)
    with pytest.raises(ProvisionRejected):
        await backend.remove_container(name)
    assert fake.requests == []


async def test_ensure_volume_posts_and_verifies() -> None:
    fake = FakeDocker()
    backend = make_backend(fake)
    result = await backend.ensure_volume("fa-rt-abc12345-data")
    assert result == {"volume": "fa-rt-abc12345-data", "created": True}
    assert fake.count("POST", "/volumes/create") == 1
    assert fake.count("GET", "/volumes/fa-rt-abc12345-data") == 1
    body = json.loads(fake.requests[0].content)
    assert body["Name"] == "fa-rt-abc12345-data"
    assert body["Labels"]["com.flashagent.provisioned_by"] == "node"


async def test_ensure_volume_requires_provisioning_enabled() -> None:
    fake = FakeDocker()
    backend = make_backend(fake, policy_=ProvisionPolicy())
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.ensure_volume("fa-rt-abc12345-data")
    assert_rejected(excinfo, CODE_IMAGE_REJECTED)
    assert fake.requests == []


async def test_ensure_volume_failure_maps_to_volume_op_failed() -> None:
    fake = FakeDocker(statuses={"volume_create": 500})
    backend = make_backend(fake)
    with pytest.raises(ProvisionFailed) as excinfo:
        await backend.ensure_volume("fa-rt-abc12345-data")
    assert_failed(excinfo, CODE_VOLUME_OP_FAILED)


async def test_remove_volume_is_idempotent_and_prefixed() -> None:
    fake = FakeDocker(statuses={"volume_remove": 404})
    backend = make_backend(fake)
    assert await backend.remove_volume("fa-rt-abc12345-data") == {
        "volume": "fa-rt-abc12345-data",
        "removed": False,
    }
    with pytest.raises(ProvisionRejected):
        await backend.remove_volume("flash-agent-postgres_pgdata")


# =============================================================================
# 9. init_owner（一次性 root chown，命令由 Node 生成）
# =============================================================================


async def test_init_owner_runs_fixed_chown_and_cleans_up() -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake)
    result = await backend.init_owner(IMAGE, VOLUMES, container_name="fa-init-test0001")

    assert result["exit_code"] == 0
    assert result["owner"] == DEFAULT_OWNER
    assert result["targets"] == ["/data", "/workspace"]
    body = fake.create_bodies[0]
    assert body["User"] == "0:0"
    assert body["Cmd"] == ["chown", "-R", "10001:10001", "/data", "/workspace"]
    assert body["HostConfig"]["NetworkMode"] == "none"
    assert body["HostConfig"]["SecurityOpt"] == ["no-new-privileges"]
    assert body["HostConfig"]["Privileged"] is False
    assert fake.count("POST", "/containers/fa-init-test0001/start") == 1
    assert fake.count("POST", "/containers/fa-init-test0001/wait") == 1
    # 无论成败都强制删除 init 容器
    assert fake.count("DELETE", "/containers/fa-init-test0001") == 1


async def test_init_owner_nonzero_exit_fails_and_still_removes() -> None:
    fake = FakeDocker(images={IMAGE}, wait_code=1)
    backend = make_backend(fake)
    with pytest.raises(ProvisionFailed) as excinfo:
        await backend.init_owner(IMAGE, VOLUMES, container_name="fa-init-test0002")
    error = assert_failed(excinfo, CODE_VOLUME_INIT_FAILED)
    assert "退出码 1" in str(error)
    assert fake.count("DELETE", "/containers/fa-init-test0002") == 1


@pytest.mark.parametrize("owner", ["root", "0:0; rm -rf /", "10001", "$(id)"])
async def test_init_owner_rejects_command_injection_owner(owner: str) -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake)
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.init_owner(IMAGE, VOLUMES, owner=owner)
    assert_rejected(excinfo, CODE_PARAMS_INVALID)
    assert fake.requests == []


async def test_init_owner_requires_volumes_and_local_image() -> None:
    backend = make_backend(FakeDocker(images={IMAGE}))
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.init_owner(IMAGE, [])
    assert_rejected(excinfo, CODE_PARAMS_INVALID)

    backend2 = make_backend(FakeDocker())
    with pytest.raises(ProvisionFailed) as excinfo2:
        await backend2.init_owner(IMAGE, VOLUMES)
    assert_failed(excinfo2, CODE_IMAGE_NOT_PRESENT)


async def test_init_owner_custom_name_must_be_init_prefixed() -> None:
    fake = FakeDocker(images={IMAGE})
    backend = make_backend(fake)
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.init_owner(IMAGE, VOLUMES, container_name=CONTAINER)
    assert_rejected(excinfo, CODE_PARAMS_INVALID)
    assert fake.requests == []


# =============================================================================
# 10. NoopBackend / UnavailableBackend
# =============================================================================


async def test_noop_backend_is_fail_closed_by_default() -> None:
    backend = NoopBackend()
    assert backend.policy.provisioning_enabled is False
    with pytest.raises(ProvisionRejected) as excinfo:
        await backend.create_container(provision_spec(), required_labels=LABELS)
    assert_rejected(excinfo, CODE_IMAGE_REJECTED)


async def test_noop_backend_full_flow_and_call_log() -> None:
    backend = NoopBackend(policy=policy(), images={IMAGE})
    assert await backend.ensure_volume("fa-rt-abc12345-data") == {
        "volume": "fa-rt-abc12345-data",
        "created": True,
    }
    assert (await backend.ensure_volume("fa-rt-abc12345-data"))["created"] is False
    await backend.init_owner(IMAGE, VOLUMES)
    created = await backend.create_container(provision_spec(), required_labels=LABELS)
    assert created["container"] == CONTAINER
    removed = await backend.remove_container(CONTAINER, remove_volumes=True)
    assert removed["removed"] is True
    assert [call[0] for call in backend.calls] == [
        "ensure_volume",
        "ensure_volume",
        "init_owner",
        "create_container",
        "remove_container",
    ]
    assert backend.volume_names == set()


async def test_noop_backend_pull_policy_semantics() -> None:
    strict = NoopBackend(policy=policy())
    with pytest.raises(ProvisionFailed) as excinfo:
        await strict.pull_image(IMAGE)
    assert_failed(excinfo, CODE_IMAGE_NOT_PRESENT)

    lazy = NoopBackend(policy=policy(pull_policy=PULL_POLICY_IF_NOT_PRESENT))
    assert (await lazy.pull_image(IMAGE))["pulled"] is True

    failing = NoopBackend(policy=policy(pull_policy=PULL_POLICY_ALWAYS), fail_pull=True)
    with pytest.raises(ProvisionFailed) as excinfo2:
        await failing.pull_image(IMAGE)
    assert_failed(excinfo2, CODE_IMAGE_PULL_FAILED)


async def test_noop_backend_keeps_legacy_recreate_semantics() -> None:
    backend = NoopBackend()
    result = await backend.recreate("flash-agent-runtime", "flash-agent-runtime:1.2.0")
    assert result["target_image"] == "flash-agent-runtime:1.2.0"
    assert backend.calls[0][0] == "recreate"
    await backend.stop("flash-agent-runtime")
    await backend.start("flash-agent-runtime")
    assert [call[0] for call in backend.calls[-2:]] == ["stop", "start"]


async def test_unavailable_backend_rejects_all_d14_operations() -> None:
    backend = UnavailableBackend()
    with pytest.raises(BackendUnavailable):
        await backend.image_present(IMAGE)
    with pytest.raises(BackendUnavailable):
        await backend.pull_image(IMAGE)
    with pytest.raises(BackendUnavailable):
        await backend.create_container(provision_spec())
    with pytest.raises(BackendUnavailable):
        await backend.remove_container(CONTAINER)
    with pytest.raises(BackendUnavailable):
        await backend.ensure_volume("fa-rt-abc12345-data")
    with pytest.raises(BackendUnavailable):
        await backend.remove_volume("fa-rt-abc12345-data")
    with pytest.raises(BackendUnavailable):
        await backend.init_owner(IMAGE, VOLUMES)


# =============================================================================
# 11. 创建前的归属 Label 校验（design §4.4 ownership.validate_provision_labels）
# =============================================================================


def test_validate_provision_labels_exact_match() -> None:
    assert validate_provision_labels(dict(LABELS), node_id=NODE_ID, runtime_id=RUNTIME_ID) == LABELS
    with pytest.raises(ProvisionRejected):
        validate_provision_labels(dict(LABELS), node_id=NODE_ID, runtime_id="rt-2")
    with pytest.raises(ProvisionRejected):
        validate_provision_labels(
            {**LABELS, "com.flashagent.provisioned_by": "console"},
            node_id=NODE_ID,
            runtime_id=RUNTIME_ID,
        )
    with pytest.raises(ProvisionRejected):
        validate_provision_labels({k: v for k, v in LABELS.items() if k != "com.flashagent.managed"},
                                  node_id=NODE_ID, runtime_id=RUNTIME_ID)
