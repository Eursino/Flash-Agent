"""企微入站媒体（图片/文件）端到端：真实协议 Mock + 真实 Runtime + 真实 mock-llm。

人类实测缺口（t_fd917460）：企微发图片/附件给 Runtime，``runtime 完全没收到``。
根因是 ``InboundMessage`` 只有 text、``extract_text`` 只产出 ``[图片]`` 占位符。

本文件是**效果级**验证（不是结构断言）：

1. mock 企微注入 ``msgtype=image``（``image.url`` + 加密的 ``aeskey``）帧 →
   工作区出现**解密正确**的文件（逐字节比对）+ mock-llm 实收 base64 多模态；
2. 同一帧在 ``vision.enabled=false`` 时 → mock-llm 实收「类型 + 名称 + 工作区路径」
   文字摘要，用户收到**如实回执**「当前模型不支持视觉解析，已保存至工作区」；
3. ``file`` 帧 → 落盘 + 上下文含工作区路径与原始文件名；
4. 双 provider（主模型 + 视觉模型）→ 看图请求走视觉端点、对话请求走主模型；
5. 白名单外发送者的媒体 → 被拒且**不下载**（工作区无文件）；
6. 未知 msgtype（location）→ 如实回执 + 分类计数（WC-002），不再静默丢弃；
7. 解密失败（aeskey 错）→ 如实回执「解密失败」，不把密文当文件落盘。
"""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest
import uvicorn

from mocks import mock_llm
from mocks.mock_wecom import app as mock_wecom_app
from mocks.mock_wecom import reset_state as reset_mock_state
from runtime.channels.media import (
    MediaIngestor,
    MediaLimits,
    MediaRef,
    decrypt_media,
    sniff_image,
)
from runtime.config_store import RuntimeStateStore
from runtime.media_context import parse_attachments
from runtime.service import create_app as create_runtime_app
from shared.protocols.config_schema import RUNTIME_CONFIG_SCHEMA

# 1x1 PNG（真实图片魔数，供落盘类型嗅探与 base64 断言使用）
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB"
    "AAG0Hz1HAAAAAElFTkSuQmCC"
)
#: 企微 aeskey 形态：32 字节密钥的 base64（43 字符，无填充）
AES_KEY_B64 = base64.b64encode(bytes(range(32))).decode("ascii").rstrip("=")


@pytest.fixture(autouse=True)
def _allow_loopback_media_downloads(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试用的媒体服务器跑在 ``127.0.0.1`` 明文 http 上 —— 显式登记为受控主机。

    生产默认策略是 **https-only + 拒绝私网/回环/链路本地/元数据网段**（MAJOR-M4），
    这些默认值由 ``tests/test_media_ssrf.py`` 的用例专门断言；这里只放开本机回环，
    否则端到端用例根本下载不到 mock 媒体的内容。
    """
    monkeypatch.setenv("FA_MEDIA_HTTP_ALLOWED_HOSTS", "127.0.0.1")
    monkeypatch.setenv("FA_MEDIA_ALLOW_PRIVATE_HOSTS", "127.0.0.1")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _ThreadServer:
    """进程内 uvicorn（线程模式；同步/异步测试都能用）。"""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.port = _free_port()
        self.http = f"http://127.0.0.1:{self.port}"
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_ThreadServer":
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="error", lifespan="off",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                httpx.get(f"{self.http}/health", timeout=0.5)
                return self
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError("mock 服务启动超时")

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)

    def state(self) -> dict[str, Any]:
        return httpx.get(f"{self.http}/__mock/state", timeout=5).json()

    def push(self, **payload: Any) -> dict[str, Any]:
        return httpx.post(f"{self.http}/__mock/push", json=payload, timeout=5).json()

    def register_media(self, name: str, plaintext: bytes, aeskey: str) -> dict[str, Any]:
        return httpx.post(
            f"{self.http}/__mock/media",
            json={"name": name, "aeskey": aeskey,
                  "plaintext_b64": base64.b64encode(plaintext).decode("ascii")},
            timeout=5,
        ).json()

    def media_url(self, name: str) -> str:
        return f"{self.http}/__mock/media/{name}"

    def replies_for(self, msgid: str) -> list[dict[str, Any]]:
        return [item for item in self.state()["replies"] if item.get("msgid") == msgid]


@pytest.fixture()
def wecom():
    reset_mock_state()
    with _ThreadServer(mock_wecom_app) as server:
        yield server


@pytest.fixture()
def llm():
    mock_llm.app.state.requests = []
    mock_llm.app.state.scenario_override = None
    with _ThreadServer(mock_llm.app) as server:
        yield server


async def _wait_for(predicate: Callable[[], Any], *, timeout: float = 15.0,
                    label: str = "") -> Any:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        last = value
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError(f"等待超时：{label}（最后值={last!r}）")


def _config(
    *, ws_url: str, provider: dict[str, Any], channels: list[dict[str, Any]] | None = None,
    providers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema_version": "1.0",
        "runner": {"engine": "flash", "mode": "fast_tool",
                   "max_model_calls": 2, "max_tool_rounds": 0},
        "provider": provider,
        "channels": channels or [],
    }
    if providers:
        body["providers"] = providers
    return body


def _channel_entry(ws_url: str, **settings: Any) -> dict[str, Any]:
    base = {
        "bot_id": "bot-media",
        "allowed_users": ["zhangsan"],
        "require_mention": False,
        "write_approval_required": False,
        "max_segment_chars": 1200,
        "heartbeat_seconds": 1.0,
        "reconnect_max_seconds": 1.0,
        "long_connection_url": ws_url,
        "secret_env": "",
    }
    base.update(settings)
    return {"name": "wecom-media", "channel_type": "wecom", "enabled": True,
            "settings": base}


async def _runtime(store: RuntimeStateStore, body: dict[str, Any], state_dir: Path):
    store.apply_config(version_id="v-media", version_no=1, sha256="0" * 64,
                       body=body, change_class="component_restart")
    app = create_runtime_app(store=store, client=None, state_dir=str(state_dir),
                             enable_channels=True)
    manager = app.state.channel_manager
    assert manager is not None
    await manager.apply_config(store.effective_config())
    await _wait_for(
        lambda: manager.state("wecom-media").get("connected") is True, label="长连接建立"
    )
    return app, manager


def _media_files(workspace: Path) -> list[Path]:
    root = workspace / "media"
    return sorted(path for path in root.rglob("*") if path.is_file()) if root.exists() else []


def _last_model_request(llm_server: _ThreadServer, *, model: str | None = None) -> dict:
    requests = list(mock_llm.app.state.requests)
    if model is not None:
        requests = [item for item in requests
                    if str(item["body"].get("model")) == model]
    assert requests, f"mock-llm 没收到 model={model} 的请求"
    return requests[-1]["body"]


# ---------------------------------------------------------------------------
# 1. 图片：下载 → AES 解密 → 落盘 → 原生多模态进模型
# ---------------------------------------------------------------------------
async def test_image_frame_downloaded_decrypted_and_sent_multimodal(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    registered = wecom.register_media("photo.png", PNG_BYTES, AES_KEY_B64)
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={
            "base_url": f"{llm.http}/v1",
            "model": "mock-small",
            "vision": {"enabled": True, "max_images": 4, "max_bytes": 5 * 1024 * 1024},
        },
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(
            msgtype="image", user_id="zhangsan", msg_id="m-img-1",
            content={"url": wecom.media_url(registered["name"]), "aeskey": AES_KEY_B64},
        )
        replies = await _wait_for(lambda: wecom.replies_for("m-img-1"), label="回包")
        assert replies, "图片消息必须收到回复（不许静默丢弃）"

        files = _media_files(workspace)
        assert len(files) == 1, files
        assert files[0].name.startswith("m-img-1"), files[0].name
        assert files[0].suffix == ".png"
        # 解密正确：逐字节等于宿主登记的明文（不是密文，也不是空文件）
        assert files[0].read_bytes() == PNG_BYTES

        request = _last_model_request(llm, model="mock-small")
        user_messages = [m for m in request["messages"] if m.get("role") == "user"]
        assert user_messages, request["messages"]
        content = user_messages[-1]["content"]
        assert isinstance(content, list), f"vision=true 必须构造多模态 content: {content!r}"
        images = [part for part in content if part.get("type") == "image_url"]
        assert len(images) == 1, content
        expected = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
        assert images[0]["image_url"]["url"] == expected
        # 上下文里同样带工作区路径（模型可以再引用文件），且不重复注入两份附件清单
        joined = json.dumps(content, ensure_ascii=False)
        assert joined.count("media/dm_zhangsan/m-img-1_0.png") == 1, joined
        assert "当前模型不支持视觉" not in "".join(item["text"] for item in replies)
        # 分类计数（WC-002）
        assert manager.state("wecom-media")["inbound_types"].get("image") == 1
        assert manager.state("wecom-media")["media_ingested"] == 1
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 2. 图片：vision=false → 文字摘要 + 如实回执（不静默）
# ---------------------------------------------------------------------------
async def test_image_without_vision_gets_text_summary_and_honest_receipt(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    registered = wecom.register_media("photo2.png", PNG_BYTES, AES_KEY_B64)
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={"base_url": f"{llm.http}/v1", "model": "mock-small"},  # 无 vision
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(
            msgtype="image", user_id="zhangsan", msg_id="m-img-2",
            content={"url": wecom.media_url(registered["name"]), "aeskey": AES_KEY_B64},
        )
        replies = await _wait_for(lambda: wecom.replies_for("m-img-2"), label="回包")
        reply_text = "".join(item["text"] for item in replies)
        assert "当前模型不支持视觉解析" in reply_text, reply_text
        assert "已保存至工作区" in reply_text

        files = _media_files(workspace)
        assert len(files) == 1 and files[0].read_bytes() == PNG_BYTES

        request = _last_model_request(llm, model="mock-small")
        content = request["messages"][-1]["content"]
        assert isinstance(content, str), "vision=false 不得发多模态 content"
        assert "media/dm_zhangsan/m-img-2_0.png" in content
        assert "图片" in content and "image/png" in content
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 3. 文件帧：落盘 + 上下文含路径/名称/类型
# ---------------------------------------------------------------------------
async def test_file_frame_saved_and_path_injected(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    payload = b"%PDF-1.4 fake invoice content"
    registered = wecom.register_media("invoice.pdf", payload, AES_KEY_B64)
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={"base_url": f"{llm.http}/v1", "model": "mock-small"},
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(
            msgtype="file", user_id="zhangsan", msg_id="m-file-1",
            content={"url": wecom.media_url(registered["name"]), "aeskey": AES_KEY_B64,
                     "name": "invoice.pdf"},
        )
        await _wait_for(lambda: wecom.replies_for("m-file-1"), label="回包")
        files = _media_files(workspace)
        assert len(files) == 1 and files[0].suffix == ".pdf"
        assert files[0].read_bytes() == payload

        content = _last_model_request(llm, model="mock-small")["messages"][-1]["content"]
        assert isinstance(content, str)
        assert "invoice.pdf" in content
        assert "media/dm_zhangsan/m-file-1_0.pdf" in content
        assert "application/pdf" in content
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 4. 双 provider：看图走视觉端点，对话走主模型
# ---------------------------------------------------------------------------
async def test_dual_provider_routes_image_to_vision_endpoint(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    registered = wecom.register_media("photo3.png", PNG_BYTES, AES_KEY_B64)
    # 视觉端点 = 同一个 mock-llm 服务，但模型名不同（请求体里可区分路由）
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={
            "base_url": f"{llm.http}/v1",
            "model": "mock-small",
            "vision": {"enabled": True, "provider": "vision-1"},
        },
        providers=[{"name": "vision-1", "base_url": f"{llm.http}/v1",
                    "model": "vision-model"}],
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(
            msgtype="image", user_id="zhangsan", msg_id="m-img-dual",
            content={"url": wecom.media_url(registered["name"]), "aeskey": AES_KEY_B64},
        )
        await _wait_for(lambda: wecom.replies_for("m-img-dual"), label="回包")

        vision_request = _last_model_request(llm, model="vision-model")
        vision_content = vision_request["messages"][-1]["content"]
        assert isinstance(vision_content, list), vision_content
        assert any(part.get("type") == "image_url" for part in vision_content), vision_content

        main_request = _last_model_request(llm, model="mock-small")
        main_content = main_request["messages"][-1]["content"]
        assert isinstance(main_content, str), "双 provider 下主模型收文字描述，不收图片"
        assert "视觉模型" in main_content
        assert "media/dm_zhangsan/m-img-dual_0.png" in main_content
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 4b. 双 provider 的凭证隔离（审查 MAJOR-M2）：视觉端点只收视觉自己的密钥
# ---------------------------------------------------------------------------
async def test_dual_provider_vision_endpoint_gets_its_own_secret(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视觉端点收到 ``api_key_ref`` 解析出的密钥；主模型收到主密钥（不互相串）。"""
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    monkeypatch.setenv("FA_PROVIDER_API_KEY", "MAIN-KEY-AAA")
    monkeypatch.delenv("FA_VISION_API_KEY", raising=False)
    registered = wecom.register_media("photo-vk.png", PNG_BYTES, AES_KEY_B64)
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={
            "base_url": f"{llm.http}/v1",
            "model": "mock-small",
            "vision": {"enabled": True, "provider": "vision-1",
                       "api_key_ref": "vision-secret"},
        },
        providers=[{"name": "vision-1", "base_url": f"{llm.http}/v1",
                    "model": "vision-model", "api_key_ref": "vision-secret"}],
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    # Console 侧 CONFIG_FETCH 注入的等价值（Runtime 0600 落盘）
    store.save_secret_values({"vision-secret": "VISION-KEY-222"})
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(
            msgtype="image", user_id="zhangsan", msg_id="m-img-vk",
            content={"url": wecom.media_url(registered["name"]), "aeskey": AES_KEY_B64},
        )
        await _wait_for(lambda: wecom.replies_for("m-img-vk"), label="回包")

        vision_requests = [item for item in mock_llm.app.state.requests
                           if item["body"].get("model") == "vision-model"]
        assert vision_requests, "视觉端点必须收到看图请求"
        assert vision_requests[-1]["authorization"] == "Bearer VISION-KEY-222", (
            "视觉端点收到的是主模型密钥（M2 回归）"
        )

        main_requests = [item for item in mock_llm.app.state.requests
                         if item["body"].get("model") == "mock-small"]
        assert main_requests, "主模型必须收到对话请求"
        assert main_requests[-1]["authorization"] == "Bearer MAIN-KEY-AAA"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 5. 白名单外媒体：被拒且不下载
# ---------------------------------------------------------------------------
async def test_media_from_unauthorized_user_is_rejected_without_download(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    registered = wecom.register_media("secret.png", PNG_BYTES, AES_KEY_B64)
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={"base_url": f"{llm.http}/v1", "model": "mock-small"},
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(
            msgtype="image", user_id="eve", msg_id="m-img-eve",
            content={"url": wecom.media_url(registered["name"]), "aeskey": AES_KEY_B64},
        )
        # 等分类日志可见：被拒消息不产生回复，也不应产生文件
        await _wait_for(
            lambda: manager.state("wecom-media")["inbound_types"].get("image") == 1,
            label="入站分类计数",
        )
        await asyncio.sleep(0.4)
        assert _media_files(workspace) == [], "未授权发送者的附件绝不能落盘"
        assert wecom.replies_for("m-img-eve") == [], "被拒消息不回复"
        assert mock_llm.app.state.requests == [], "被拒消息不得进模型"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 6. 未知 msgtype：如实回执 + 分类计数
# ---------------------------------------------------------------------------
async def test_unknown_msgtype_gets_honest_receipt(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(tmp_path / "workspace"))
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={"base_url": f"{llm.http}/v1", "model": "mock-small"},
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(msgtype="location", user_id="zhangsan", msg_id="m-loc-1",
                   content={"latitude": 31.2, "longitude": 121.5})
        replies = await _wait_for(lambda: wecom.replies_for("m-loc-1"), label="回包")
        text = "".join(item["text"] for item in replies)
        assert "暂不支持该消息类型" in text and "location" in text, text
        assert manager.state("wecom-media")["inbound_types"].get("location") == 1
        assert mock_llm.app.state.requests == [], "不支持的类型不得进模型"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 7. 解密失败：如实回执，不落盘密文
# ---------------------------------------------------------------------------
async def test_decrypt_failure_reports_honestly(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    registered = wecom.register_media("photo4.png", PNG_BYTES, AES_KEY_B64)
    wrong_key = base64.b64encode(b"x" * 32).decode("ascii").rstrip("=")
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={"base_url": f"{llm.http}/v1", "model": "mock-small"},
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(
            msgtype="image", user_id="zhangsan", msg_id="m-img-bad",
            content={"url": wecom.media_url(registered["name"]), "aeskey": wrong_key},
        )
        replies = await _wait_for(lambda: wecom.replies_for("m-img-bad"), label="失败回执")
        text = "".join(item["text"] for item in replies)
        assert "未能接收附件" in text and "解密失败" in text, text
        assert _media_files(workspace) == [], "解密失败不得把密文当文件落盘"
        assert mock_llm.app.state.requests == [], "失败媒体不得进模型"
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 7b. video 帧（审查 MAJOR-M1：SUPPORTED_MSG_TYPES 缺 video → 死路径）
# ---------------------------------------------------------------------------
async def test_video_frame_downloaded_decrypted_and_reported(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用户发视频 → 下载 → 解密 → 落盘 → 上下文带「视频 + 工作区路径」，不许回「暂不支持」。"""
    from runtime.channels.wecom_protocol import SUPPORTED_MSG_TYPES

    assert "video" in SUPPORTED_MSG_TYPES, "video 必须在支持集合内（否则媒体管线不可达）"
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    # 真实 MP4 头（ftyp box）+ 任意载荷：落盘按扩展名判定，字节必须逐字节还原
    payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"video-bytes" * 64
    registered = wecom.register_media("clip.mp4", payload, AES_KEY_B64)
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={"base_url": f"{llm.http}/v1", "model": "mock-small"},
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(
            msgtype="video", user_id="zhangsan", msg_id="m-video-1",
            content={"url": wecom.media_url(registered["name"]), "aeskey": AES_KEY_B64,
                     "name": "clip.mp4"},
        )
        replies = await _wait_for(lambda: wecom.replies_for("m-video-1"), label="视频回包")
        reply_text = "".join(item["text"] for item in replies)
        assert "暂不支持" not in reply_text, reply_text

        files = _media_files(workspace)
        assert len(files) == 1, files
        assert files[0].name.startswith("m-video-1") and files[0].suffix == ".mp4"
        assert files[0].read_bytes() == payload, "视频必须解密后逐字节落盘"

        content = _last_model_request(llm, model="mock-small")["messages"][-1]["content"]
        assert isinstance(content, str)
        assert "视频" in content and "media/dm_zhangsan/m-video-1_0.mp4" in content, content
        assert manager.state("wecom-media")["inbound_types"].get("video") == 1
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 7c. 大图 + 小上下文窗口（审查 MAJOR-M3：多模态绕过上下文预算）
# ---------------------------------------------------------------------------
async def test_oversized_image_cannot_bypass_context_budget(
    tmp_path: Path, wecom: _ThreadServer, llm: _ThreadServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``context_window=4096`` 下推 2MiB 图片：请求体不得被图片撑大，回执必须如实降级。

    旧实现（fit_context 之后才读图）会让请求体涨到 ~2.7MiB —— 预算形同虚设。
    """
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("FA_RUNTIME_WORKSPACE", str(workspace))
    big_png = PNG_BYTES + b"\x00" * (2 * 1024 * 1024)
    registered = wecom.register_media("huge.png", big_png, AES_KEY_B64)
    body = _config(
        ws_url=f"ws://127.0.0.1:{wecom.port}/ws",
        provider={
            "base_url": f"{llm.http}/v1",
            "model": "mock-small",
            "context_window": 4096,
            "vision": {"enabled": True, "max_images": 4, "max_bytes": 5 * 1024 * 1024},
        },
        channels=[_channel_entry(f"ws://127.0.0.1:{wecom.port}/ws")],
    )
    store = RuntimeStateStore(tmp_path / "runtime")
    app, manager = await _runtime(store, body, tmp_path / "runtime")
    try:
        wecom.push(
            msgtype="image", user_id="zhangsan", msg_id="m-img-budget",
            content={"url": wecom.media_url(registered["name"]), "aeskey": AES_KEY_B64},
        )
        replies = await _wait_for(lambda: wecom.replies_for("m-img-budget"), label="回包")
        reply_text = "".join(item["text"] for item in replies)
        assert "已保存至工作区" in reply_text, reply_text
        assert "上下文预算" in reply_text or "视觉输入上限" in reply_text, reply_text

        # 图片仍然完整落盘（降级只影响「注入模型」，不影响「保存」）
        files = _media_files(workspace)
        assert len(files) == 1 and len(files[0].read_bytes()) == len(big_png)

        request = _last_model_request(llm, model="mock-small")
        body_bytes = len(json.dumps(request, ensure_ascii=False).encode("utf-8"))
        assert body_bytes < 200_000, f"请求体被图片撑到 {body_bytes} 字节（预算未生效）"
        content = request["messages"][-1]["content"]
        assert isinstance(content, str), "预算不足时必须降级为文字说明，不得注入多模态"
        assert "media/dm_zhangsan/m-img-budget_0.png" in content
    finally:
        await manager.aclose()


# ---------------------------------------------------------------------------
# 8. 模块级：解密管线 / 路径白名单 / 大小上限（不经网络）
# ---------------------------------------------------------------------------
def test_decrypt_roundtrip_and_wrong_key() -> None:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = base64.b64decode(AES_KEY_B64 + "=")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(PNG_BYTES) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    assert decrypt_media(ciphertext, AES_KEY_B64) == PNG_BYTES
    with pytest.raises(Exception):
        decrypt_media(ciphertext, base64.b64encode(b"y" * 32).decode().rstrip("="))


def test_sniff_image_rejects_non_image() -> None:
    assert sniff_image(PNG_BYTES) is not None
    assert sniff_image(b"%PDF-1.4") is None


def test_parse_attachments_rejects_path_escape_and_absolute(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "media" / "dm_x").mkdir(parents=True)
    good = workspace / "media" / "dm_x" / "a.png"
    good.write_bytes(PNG_BYTES)
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret")
    items, errors = parse_attachments(
        [
            {"kind": "image", "path": "media/dm_x/a.png", "mime": "image/png"},
            {"kind": "file", "path": "../secret.txt"},
            {"kind": "file", "path": str(secret)},
            {"kind": "image", "path": "media/dm_x/a.png", "mime": "text/html"},
        ],
        workspace=workspace,
    )
    assert [item.path for item in items] == ["media/dm_x/a.png"]
    codes = [error["code"] for error in errors]
    assert "PATH_ESCAPE_REJECTED" in codes
    assert "ABSOLUTE_PATH_REJECTED" in codes
    assert "IMAGE_TYPE_REJECTED" in codes


async def test_ingestor_rejects_non_image_bytes_and_oversize(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"

    class _Fetcher:
        def __init__(self, payload: bytes) -> None:
            self.payload = payload

        async def fetch(self, url: str, *, max_bytes: int, timeout: float) -> bytes:
            return self.payload

    ingestor = MediaIngestor(
        root=workspace, fetcher=_Fetcher(b"%PDF-1.4 not an image"),
        limits=MediaLimits(max_bytes=1024, max_files=2, timeout_seconds=1),
    )
    result = await ingestor.ingest(
        [MediaRef(kind="image", url="http://x/a.png", aeskey="")],
        session_id="dm_x", msg_id="m1",
    )
    assert result.attachments == []
    assert result.errors[0]["code"] == "TYPE_REJECTED"

    ingestor2 = MediaIngestor(
        root=workspace, fetcher=_Fetcher(b"z" * 2048),
        limits=MediaLimits(max_bytes=1024, max_files=2, timeout_seconds=1),
    )
    result2 = await ingestor2.ingest(
        [MediaRef(kind="file", url="http://x/a.bin", aeskey="", name="a.bin")],
        session_id="dm_x", msg_id="m2",
    )
    assert result2.attachments == []
    assert result2.errors[0]["code"] == "TOO_LARGE"


def test_config_schema_accepts_vision_and_rejects_unknown_vision_key() -> None:
    import jsonschema

    ok = {
        "schema_version": "1.0",
        "runner": {"mode": "fast_tool", "max_model_calls": 1, "max_tool_rounds": 0},
        "provider": {
            "base_url": "http://mock-llm:8090/v1",
            "model": "mock-small",
            "vision": {"enabled": True, "max_images": 4, "max_bytes": 5000000,
                       "provider": "vision-1"},
        },
        "providers": [{"name": "vision-1", "base_url": "http://mock-llm:8090/v1",
                       "model": "vision-model", "api_key_ref": "sec-1"}],
    }
    jsonschema.validate(ok, RUNTIME_CONFIG_SCHEMA)

    bad = json.loads(json.dumps(ok))
    bad["provider"]["vision"]["bogus"] = True
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, RUNTIME_CONFIG_SCHEMA)
