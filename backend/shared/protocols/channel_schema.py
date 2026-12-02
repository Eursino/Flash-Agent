"""Channel settings 单一契约源（WC-001~006 / DEF-008 / DEF-009）。

Console 写入校验、OpenAPI 文档、Runtime 生效配置消费三处共用本模块，避免
「前端提交 - 后端白名单 - 适配器 ``WeComConfig``」三方漂移（DEF-009 根因）。

每个键都带类型、默认值与取值范围；``channel_settings_contract()`` 输出的结构直接作为
``GET /api/v1/channels/settings-schema`` 的契约（前端据此对齐表单，无需读源码）。

**两层默认值（勿混用）**

* ``default`` / ``defaults``：**运行期合并语义**。``""`` 在这些键上有既定含义
  （``long_connection_url`` 留空=不做长连接、``outbound_url`` 留空=走长连接回帧出站），
  ``apply_channel_defaults()`` 只认这一层，改不得。
* ``creation_default`` / ``creation_defaults``：**创建期默认层**。只用于 Console
  「新建 Channel」表单预填（人体工学：省掉每次手填官方网关地址），**不参与**运行期
  合并，也不由服务端在创建时自动注入。它仍然是本模块的单一事实源，前端不得二次硬编码。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

CODE_INVALID_TYPE = "INVALID_CHANNEL_TYPE"
CODE_INVALID_SETTING = "INVALID_CHANNEL_SETTING"

#: 企微官方长连接网关（部署指南 07 章 §企微：专用 ws 网关，**不是**
#: ``https://qyapi.weixin.qq.com/cgi-bin/websocket``）。Runtime 协议层
#: （``runtime.channels.wecom_protocol.DEFAULT_BOT_WS_URL``）与创建期默认层都引用本常量，
#: 避免同一地址出现第二份字面量。
WECOM_OFFICIAL_LONG_CONNECTION_URL = "wss://openws.work.weixin.qq.com"


class _CreationDefaultUnset:
    """哨兵：该键未声明创建期默认（新建表单直接回落到运行期 ``default``）。"""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - 仅调试可读性
        return "<creation-default-unset>"


CREATION_DEFAULT_UNSET = _CreationDefaultUnset()


class ChannelSettingError(ValueError):
    """Channel 设置非法（``code`` 直接映射到 API 错误码）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """单个设置键的契约（类型 / 默认值 / 范围 / 说明）。"""

    type: str  # string | boolean | integer | number | string_list | endpoint
    default: Any
    description: str = ""
    max_length: int | None = None
    max_items: int | None = None
    item_max_length: int | None = None
    minimum: float | None = None
    maximum: float | None = None
    schemes: tuple[str, ...] = ("http", "https")
    type_error: str | None = None
    range_error: str | None = None
    length_error: str | None = None
    secret: bool = False
    deprecated: bool = False
    #: 创建期默认层：仅用于「新建 Channel」表单预填；未声明时回落到 ``default``。
    creation_default: Any = CREATION_DEFAULT_UNSET
    labels: dict[str, Any] = field(default_factory=dict)

    def json_schema(self) -> dict[str, Any]:
        """OpenAPI / 契约端点用的 JSON Schema 片段。"""
        if self.type == "string_list":
            schema: dict[str, Any] = {
                "type": "array",
                "items": {"type": "string", "minLength": 1,
                          "maxLength": self.item_max_length or 128},
            }
            if self.max_items:
                schema["maxItems"] = self.max_items
        elif self.type == "boolean":
            schema = {"type": "boolean"}
        elif self.type == "integer":
            schema = {"type": "integer"}
        elif self.type == "number":
            schema = {"type": "number"}
        elif self.type == "endpoint":
            schema = {"type": "string", "format": "uri"}
        else:
            schema = {"type": "string"}
            if self.max_length:
                schema["maxLength"] = self.max_length
        if self.minimum is not None:
            schema["minimum"] = self.minimum
        if self.maximum is not None:
            schema["maximum"] = self.maximum
        if self.schemes and self.type == "endpoint":
            schema["x-allowed-schemes"] = list(self.schemes)
        schema["description"] = self.description
        schema["default"] = self.default
        if self.deprecated:
            schema["deprecated"] = True
        if self.labels:
            schema["x-labels"] = dict(self.labels)
        return schema

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": self.type,
            "default": self.default,
            "description": self.description,
            "schema": self.json_schema(),
        }
        if self.minimum is not None:
            payload["minimum"] = self.minimum
        if self.maximum is not None:
            payload["maximum"] = self.maximum
        if self.max_length is not None:
            payload["max_length"] = self.max_length
        if self.max_items is not None:
            payload["max_items"] = self.max_items
        if self.type == "endpoint":
            payload["schemes"] = list(self.schemes)
        if self.secret:
            payload["secret_reference"] = True
        if self.deprecated:
            payload["deprecated"] = True
        return payload


_WECOM: dict[str, SettingSpec] = {
    "bot_id": SettingSpec(
        "string", "", "企微智能机器人 BotID（长连接身份，非密钥）",
        max_length=128, length_error="bot_id 过长",
        labels={"title": "机器人 ID"},
    ),
    "app_id": SettingSpec(
        "string", "", "企微应用 ID（历史字段，长连接模式不消费；保留仅为兼容旧配置）",
        max_length=128, length_error="app_id 过长", deprecated=True,
    ),
    "agent_id": SettingSpec(
        "string", "", "企微应用 AgentId（历史字段，长连接模式不消费；保留仅为兼容旧配置）",
        max_length=128, length_error="agent_id 过长", deprecated=True,
    ),
    "long_connection_url": SettingSpec(
        "endpoint", "", "长连接网关地址（ws/wss）；留空表示运行时不做长连接（仅出站）",
        max_length=500, schemes=("ws", "wss"),
        type_error="long_connection_url 必须是 ws/wss URL",
        # 创建期默认层：新建表单预填企微官方网关（部署指南 07 §企微）。
        # 运行期 ``default`` 仍是 ""（留空=不做长连接），两者互不影响。
        creation_default=WECOM_OFFICIAL_LONG_CONNECTION_URL,
    ),
    "outbound_url": SettingSpec(
        "endpoint", "", "出站发送地址（http/https POST）；留空表示走长连接回帧",
        max_length=500, schemes=("http", "https"),
        type_error="outbound_url 必须是 http(s) URL",
        # 创建期默认层显式写空：企微机器人标准出站就是长连接回帧，无需 URL。
        # 与运行期 default 一致，但显式声明让「别让人误填 URL」在契约里可见。
        creation_default="",
    ),
    "secret_env": SettingSpec(
        "string", "FA_WECOM_BOT_SECRET",
        "BotSecret 所在环境变量名（SecretRef 注入点）；留空表示不注入凭据（仅限 Mock）",
        max_length=64, length_error="secret_env 过长", secret=True,
    ),
    # v1.3.1 方案乙（WECOM-SECRET-REF）：BotSecret 的 **SecretRef 名**（密钥管理里
    # 保存 bot secret 的密钥名称/ id）。Runtime 优先解析它：Console 在 CONFIG_FETCH
    # 应答里按引用注入明文（与 provider.api_key_ref 同口径），Runtime 落 0600
    # secrets.json 后动态取值 —— 新增通道/轮换密钥不需要改容器 env、重启容器，也不
    # 需要动 provisioning 的 ENV_KEYS 白名单（node 自动建容器拿不到 FA_WECOM_* 的根因）。
    # 留空时回落 ``secret_env``（旧部署兼容）。
    "bot_secret_ref": SettingSpec(
        "string", "",
        "BotSecret 的 SecretRef 名（密钥管理里的名称或 id，Console 下发时动态注入）；"
        "留空则回落 secret_env（兼容旧配置）",
        max_length=128, length_error="bot_secret_ref 过长", secret=True,
        labels={"title": "机器人密钥引用"},
    ),
    "allowed_users": SettingSpec(
        "string_list", [],
        "允许触发的用户白名单；**留空 = 不限制用户（允许所有人入站）**，一旦登记用户则"
        "**仅白名单内用户**可触发（v1.1.1 FIX-D9 人类裁决 2026-11-27，覆盖 AUD-004 的"
        " fail-closed 默认：不再回执「通道未配置允许用户」）",
        max_items=500, item_max_length=128,
    ),
    "allowed_groups": SettingSpec(
        "string_list", [], "允许触发的群 chat_id 白名单；空表示不限制群",
        max_items=500, item_max_length=128,
    ),
    "require_mention": SettingSpec(
        "boolean", True, "群聊必须 @机器人 才响应",
    ),
    "ack_message": SettingSpec(
        "string", "", "即时确认语（WC-004）；确认不代表任务已成功执行",
        max_length=200, length_error="ack_message 最长 200 字符",
    ),
    "max_segment_chars": SettingSpec(
        "integer", 1200, "单条回复最大字符数，超出按此分段（WC-005）",
        minimum=100, maximum=4096,
        type_error="max_segment_chars 必须是整数",
        range_error="max_segment_chars 必须在 100~4096",
    ),
    "write_approval_required": SettingSpec(
        "boolean", True, "写类任务需人工审批后才执行（WC-006）",
    ),
    "approvers": SettingSpec(
        "string_list", [],
        "企微审批人映射，条目形如「企微 userid=Console 用户名」（v1.1.1 F3 P0：企微内"
        "「批准/拒绝 <approval_id>」文本指令的授权名单）。**留空 = 回落 allowed_users**："
        "通道既有的入站用户白名单即审批人，保证升级后开箱可用；若 allowed_users 也留空"
        "则为**会话者模式**（v1.3.5 FIX-CONVERSATION-APPROVAL）：任何入站会话用户可审批，"
        "审批卡片发给本次会话发起者（不再因无人可批而静默不弹），四眼 require_four_eyes "
        "若开启仍要求审批人≠发起者。配置后只有名单内的企微用户能审批，其余用户回执"
        "「不在审批人名单内」且不落库。保存时校验条目格式，并要求 userid 同时出现在"
        " allowed_users 内（R1 MINOR-3/4；allowed_users 留空时不做该交叉校验）",
        max_items=100, item_max_length=160,
    ),
    "approval_ttl_seconds": SettingSpec(
        "integer", 900,
        "企微文本审批指令有效期（秒）：超过该时限的「批准/拒绝」指令一律拒绝，"
        "需重新发起任务（F3 P0 防重放）",
        minimum=60, maximum=86400, type_error="approval_ttl_seconds 必须是整数",
        range_error="approval_ttl_seconds 必须在 60~86400",
    ),
    "require_four_eyes": SettingSpec(
        "boolean", False,
        "四眼原则（设计 D9，默认关闭）：开启后**发起人不能审批自己发起的任务**。"
        "卡片点击与文本指令共用同一判定，自批一律拒绝（SELF_APPROVAL_FORBIDDEN，"
        "审批单保持待审批）。默认关闭是因为单人小团队开启后无人可批；"
        "v1.3.1 F3 P1 FIX 起真正生效（此前 fix_log 声称复用但代码未实现）",
        labels={"title": "四眼（禁止自批）"},
    ),
    "approval_card_enabled": SettingSpec(
        "boolean", True,
        "审批挂起时是否向审批人发送企微原生按钮卡片（v1.3.1 F3 P1，U1–U4 真机取证后"
        "启用）。关闭后回退 v1.1.1 文本指令审批（P0 保留作兜底），审批链路不受影响",
        labels={"title": "原生审批卡片"},
    ),
    "approval_card_business_write": SettingSpec(
        "boolean", False,
        "是否也把 business_write 风险级的审批挂起推成原生卡片（默认只推 privileged；"
        "文本指令审批两者都覆盖）",
        labels={"title": "业务写也推卡片"},
    ),
    "dedupe_ttl_seconds": SettingSpec(
        "integer", 300, "msg_id 去重窗口（秒），断线补发不重复响应（WC-002）",
        minimum=30, maximum=86400, type_error="dedupe_ttl_seconds 必须是整数",
        range_error="dedupe_ttl_seconds 超过范围",
    ),
    "reconnect_max_seconds": SettingSpec(
        "number", 30.0, "断线重连指数退避上限（秒，硬上限 30）",
        minimum=1, maximum=30, type_error="reconnect_max_seconds 必须是数字",
        range_error="reconnect_max_seconds 必须在 1~30（需求硬上限 30 秒）",
    ),
    "heartbeat_seconds": SettingSpec(
        "number", 15.0, "长连接心跳间隔（秒）",
        minimum=5, maximum=120, type_error="heartbeat_seconds 必须是数字",
        range_error="heartbeat_seconds 超过范围",
    ),
}

_SHARED_MINIMAL: dict[str, SettingSpec] = {
    "allowed_users": _WECOM["allowed_users"],
    "require_mention": _WECOM["require_mention"],
    "ack_message": _WECOM["ack_message"],
    "max_segment_chars": _WECOM["max_segment_chars"],
}

CLI_SETTINGS: dict[str, SettingSpec] = {
    "ack_message": _WECOM["ack_message"],
    "max_segment_chars": _WECOM["max_segment_chars"],
}

CHANNEL_SETTINGS: dict[str, dict[str, SettingSpec]] = {
    "wecom": _WECOM,
    "web": _SHARED_MINIMAL,
    "cli": CLI_SETTINGS,
    "other": _SHARED_MINIMAL,
}

CHANNEL_TYPES = tuple(CHANNEL_SETTINGS)


def channel_setting_keys(channel_type: str) -> frozenset[str]:
    return frozenset(CHANNEL_SETTINGS.get(channel_type, {}))


def channel_settings_defaults(channel_type: str) -> dict[str, Any]:
    """运行期默认值（``apply_channel_defaults`` 用的那一层）。"""
    return {key: spec.default for key, spec in CHANNEL_SETTINGS.get(channel_type, {}).items()}


def channel_settings_creation_defaults(channel_type: str) -> dict[str, Any]:
    """**创建期默认层**：新建 Channel 表单的预填值 = 运行期默认值叠加创建期覆盖。

    只服务前端表单预填（见模块文档「两层默认值」），**不参与**运行期合并——
    因此 ``long_connection_url`` 的 ``""`` 语义（留空=不做长连接）不受影响；
    服务端创建接口也不自动注入本层（用户不填就还是空）。
    """
    return {
        key: (spec.default if spec.creation_default is CREATION_DEFAULT_UNSET
              else spec.creation_default)
        for key, spec in CHANNEL_SETTINGS.get(channel_type, {}).items()
    }


def channel_settings_contract() -> dict[str, Any]:
    """全部通道类型的设置契约（类型/默认值/范围/说明 + 创建期默认层）。"""
    return {
        "channel_types": {
            channel_type: {
                "keys": {key: spec.as_dict() for key, spec in specs.items()},
                "defaults": {key: spec.default for key, spec in specs.items()},
                # 新建表单预填（人体工学层）：前端建 Channel 时直接用这组值，
                # 不要拿 ``defaults``（那是运行期语义，"" 有含义）。
                "creation_defaults": channel_settings_creation_defaults(channel_type),
            }
            for channel_type, specs in CHANNEL_SETTINGS.items()
        },
        "unknown_key_behavior": {
            "status": 400,
            "code": CODE_INVALID_SETTING,
            "message": "未知设置: ['<key>']",
        },
    }


def _coerce_string(key: str, spec: SettingSpec, value: Any) -> str:
    text = str(value)
    if spec.max_length is not None and len(text) > spec.max_length:
        raise ChannelSettingError(CODE_INVALID_SETTING, spec.length_error or f"{key} 过长")
    return text


def _coerce_string_list(key: str, spec: SettingSpec, value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ChannelSettingError(
            CODE_INVALID_SETTING, f"{key} 必须是最多 {spec.max_items or 500} 项的数组"
        )
    if spec.max_items is not None and len(value) > spec.max_items:
        raise ChannelSettingError(
            CODE_INVALID_SETTING, f"{key} 必须是最多 {spec.max_items} 项的数组"
        )
    limit = spec.item_max_length or 128
    for item in value:
        if not isinstance(item, str) or not item or len(item) > limit:
            raise ChannelSettingError(CODE_INVALID_SETTING, f"{key} 含非法条目")
    return list(value)


def _validate_approvers(
    key: str, entries: list[str], allowed_users: Any
) -> list[str]:
    """``approvers`` 条目的格式/交叉校验（MINOR-3 + MINOR-4）。

    - 格式（security MINOR-3）：条目必须是「企微 userid」或「企微 userid=Console 用户名」。
      userid 内含空白/``=`` 右侧为空/空白条目一律 400 —— 否则配置里一个笔误就会被
      ``approver_mapping`` 静默解析成**另一个身份**，审计里的 ``decided_by`` 指向不存在
      的账号（保存侧的存在性/active/``channels:write`` 校验属 v1.2 F3 P1，需 Console DB）。
      规范化后写回（去首尾空白），空白条目直接丢弃（不产生「万能审批人」）。
    - 交叉（MINOR-4）：``approvers`` 的企微 userid 必须同时在 ``allowed_users`` 内
      （``allowed_users`` 留空 = 放行所有入站用户，见 v1.1.1 FIX-D9，此时无需交叉校验）。
      旧实现两者取交集且**静默**：登记在 approvers 却不在 allowed_users 的用户发指令会被
      入站白名单直接 ``ignored``（无回执、审批一直 pending），管理员只能看到「审批没人批」。
    """
    validated: list[str] = []
    for entry in entries:
        value = str(entry).strip()
        if not value:
            continue
        userid, sep, username = value.partition("=")
        userid = userid.strip()
        username = username.strip()
        if not userid or any(char.isspace() for char in userid) or (sep and not username):
            raise ChannelSettingError(
                CODE_INVALID_SETTING,
                f"{key} 条目必须是「企微 userid」或「企微 userid=Console 用户名」"
                f"（userid 不含空白），收到: {value!r}",
            )
        if sep and "=" in username:
            raise ChannelSettingError(
                CODE_INVALID_SETTING, f"{key} 条目只允许一个 '='，收到: {value!r}"
            )
        validated.append(f"{userid}={username}" if sep else userid)
    allowed = [
        str(user).strip()
        for user in (allowed_users if isinstance(allowed_users, list) else [])
        if isinstance(user, str) and str(user).strip()
    ]
    if validated and allowed:
        allowed_set = set(allowed)
        missing = [
            entry.split("=", 1)[0]
            for entry in validated
            if entry.split("=", 1)[0] not in allowed_set
        ]
        if missing:
            raise ChannelSettingError(
                CODE_INVALID_SETTING,
                f"{key} 的企微 userid 必须同时出现在 allowed_users 内，否则审批指令会被"
                f"入站白名单静默丢弃（缺失: {sorted(set(missing))}）",
            )
    return validated


def _coerce_integer(key: str, spec: SettingSpec, value: Any) -> int:
    if isinstance(value, bool):
        raise ChannelSettingError(CODE_INVALID_SETTING, spec.type_error or f"{key} 必须是整数")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ChannelSettingError(
            CODE_INVALID_SETTING, spec.type_error or f"{key} 必须是整数"
        ) from exc
    return _check_range(key, spec, number)


def _coerce_number(key: str, spec: SettingSpec, value: Any) -> float:
    if isinstance(value, bool):
        raise ChannelSettingError(CODE_INVALID_SETTING, spec.type_error or f"{key} 必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ChannelSettingError(
            CODE_INVALID_SETTING, spec.type_error or f"{key} 必须是数字"
        ) from exc
    # MINOR-01：NaN / ±Infinity 能通过 JSON 解析与范围比较（比较恒为 False），
    # 但写入 SQLite 会得到非法 JSON（``json_valid=0`` 触发 CHECK → 500 数据库错误）。
    # 契约层必须拒绝非有限数值，保持「非法输入一律 400」的口径。
    if not math.isfinite(number):
        raise ChannelSettingError(
            CODE_INVALID_SETTING, spec.type_error or f"{key} 必须是有限数字"
        )
    return _check_range(key, spec, number)


def _check_range(key: str, spec: SettingSpec, number: float) -> Any:
    if spec.minimum is not None and number < spec.minimum:
        raise ChannelSettingError(CODE_INVALID_SETTING, spec.range_error or f"{key} 超过范围")
    if spec.maximum is not None and number > spec.maximum:
        raise ChannelSettingError(CODE_INVALID_SETTING, spec.range_error or f"{key} 超过范围")
    return number


def _coerce_endpoint(
    key: str, spec: SettingSpec, value: Any,
    url_validator: Callable[[str, SettingSpec, str], str] | None,
) -> str:
    text = str(value).strip()
    if spec.max_length is not None and len(text) > spec.max_length:
        raise ChannelSettingError(CODE_INVALID_SETTING, spec.length_error or f"{key} 过长")
    if not text:
        return ""
    if url_validator is not None:
        # MINOR-02：把设置键名一并交给校验器，400 消息才能指名是哪个字段
        # （此前只能报笼统的 "channel endpoint 必须是 …"，与部署文档示例不一致）。
        return url_validator(text, spec, key)
    try:
        parsed = urlparse(text)
    except ValueError as exc:
        raise ChannelSettingError(
            CODE_INVALID_SETTING, spec.type_error or f"{key} 不是合法 URL"
        ) from exc
    if parsed.scheme not in spec.schemes or not parsed.hostname:
        raise ChannelSettingError(
            CODE_INVALID_SETTING, spec.type_error or f"{key} 不是合法 URL"
        )
    return text


def normalize_channel_settings(
    channel_type: str,
    settings: dict[str, Any] | None,
    *,
    url_validator: Callable[[str, SettingSpec, str], str] | None = None,
) -> dict[str, Any]:
    """按通道类型白名单校验并规范化设置；未知键抛 ``INVALID_CHANNEL_SETTING``。"""
    specs = CHANNEL_SETTINGS.get(channel_type)
    if specs is None:
        raise ChannelSettingError(
            CODE_INVALID_TYPE, f"channel_type 必须是 {sorted(CHANNEL_SETTINGS)}"
        )
    raw = dict(settings or {})
    unknown = set(raw) - set(specs)
    if unknown:
        raise ChannelSettingError(CODE_INVALID_SETTING, f"未知设置: {sorted(unknown)}")
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        spec = specs[key]
        if spec.type == "string_list":
            cleaned[key] = _coerce_string_list(key, spec, value)
        elif spec.type == "boolean":
            cleaned[key] = bool(value)
        elif spec.type == "integer":
            cleaned[key] = _coerce_integer(key, spec, value)
        elif spec.type == "number":
            cleaned[key] = _coerce_number(key, spec, value)
        elif spec.type == "endpoint":
            cleaned[key] = _coerce_endpoint(key, spec, value, url_validator)
        else:
            cleaned[key] = _coerce_string(key, spec, value)
    # MINOR-3/4：``approvers`` 的条目格式与「∩ allowed_users」交叉校验在**保存侧**完成
    # （Runtime 消费端只做 fail-closed 匹配，不可能替人类发现配置笔误）。
    if "approvers" in cleaned:
        cleaned["approvers"] = _validate_approvers(
            "approvers", cleaned["approvers"], cleaned.get("allowed_users")
        )
    return cleaned


def apply_channel_defaults(channel_type: str, settings: dict[str, Any] | None) -> dict[str, Any]:
    """补全默认值（Runtime 消费端用；写入端保持「只存用户显式给的值」）。"""
    merged = channel_settings_defaults(channel_type)
    merged.update(dict(settings or {}))
    return merged
