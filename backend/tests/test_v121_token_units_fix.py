"""v1.2.1 TOKEN-UNITS-FIX：修复审查 r1 的 2 MAJOR + MINOR（t_9bd98757）。

审查（``t_1e241507`` / ``docs/code_review_report_v121_token_units_be_r1.md``）在
``9f76b16`` 上亲测出的问题，本文件逐条锁死（基线 9f76b16 上红 → 修复后绿）：

MAJOR-1（安全）
    ``parse_token_limit`` 只捕 ``TokenUnitError``：``"²"`` / ``"1²"`` / 4301 位数字串
    会抛未捕获 ``ValueError`` → ``/config-versions`` / ``/config-templates`` /
    ``/provider-presets`` **500**，Runtime 启动校验同样抛异常而不是 fail-closed。
    修复后：解析器全路径收敛为一条中文校验错误；非 ASCII 数字（全角 / ``²`` / 阿拉伯-
    印度数字）与超 int64 的值一律拒；Runtime ``config_errors`` 只返回错误、不抛。

MAJOR-2（部署接线）
    ``.env`` 里的 ``FA_CONFIG_MAX_*`` 对 providers 不可见（pydantic ``env_file`` 不写
    ``os.environ``），compose 也没把两个键送进容器。修复后：providers 现取
    「进程环境变量 → ``FA_CONFIG_ENV_FILE``/``./.env`` → 默认值」，改 ``.env`` 后**下一请求**
    就按新上限判；compose 的 ``x-config-token-env`` 段把两个键注入 console/runtime/node。

MINOR
    - 非 ASCII 数字不再被静默接受（与契约 ``pattern`` 一致）；
    - ``true`` / ``None`` / 数组 / 浮点的双文案（英文 type + 中文单位）收敛为一条中文；
    - env 低于固定下限时区间不再倒置（钳制 + WARNING），默认值也不再撞自己被收紧的上限；
    - 补两条**承重**用例：不手工 ``sync_token_bounds()`` 的 env 实时性（变异 m2 必红）、
      绕过服务层直接写库后的发布期归一（变异 m6 必红）；
    - Runtime L1 ``_health`` 与 Console 下发判定同源（``config_errors``）。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from fastapi.testclient import TestClient

from console.services.config_service import (
    body_sha256,
    validate_config_body,
)
from shared.protocols import providers as provider_protocols
from shared.protocols.config_schema import (
    config_errors,
    default_runtime_config,
    sync_token_bounds,
)
from shared.protocols.env_source import (
    DEFAULT_ENV_FILE,
    ENV_FILE_VAR,
    env_file_path,
    parse_env_text,
    read_env_value,
    reset_env_file_cache,
)
from shared.protocols.providers import (
    DEFAULT_MAX_INPUT_TOKENS,
    DEFAULT_MAX_OUTPUT_TOKENS,
    ENV_MAX_INPUT_TOKENS,
    ENV_MAX_OUTPUT_TOKENS,
    MAX_TOKEN_VALUE,
    TokenUnitError,
    coerce_token_limit,
    max_input_tokens,
    max_output_tokens,
    parse_token_limit,
)

#: 审查报告 §2 MAJOR-1 的三个输入（第三个是 4301 位十进制）。
MALFORMED_TOKENS: tuple[str, ...] = ("²", "1²", "9" * 4301)
#: 非 ASCII 数字（MINOR-1：审查实测被静默接受）。
NON_ASCII_DIGITS: tuple[str, ...] = ("１００", "١٢٣", "²", "1²")

KIB = 1024


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolated_token_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """默认口径：两个 env 覆盖清掉、``.env`` 指向不存在的文件（宿主机若放了 .env 会带偏结论）。"""
    monkeypatch.delenv(ENV_MAX_INPUT_TOKENS, raising=False)
    monkeypatch.delenv(ENV_MAX_OUTPUT_TOKENS, raising=False)
    monkeypatch.setenv(ENV_FILE_VAR, str(tmp_path / "no-such.env"))
    reset_env_file_cache()
    sync_token_bounds()
    yield
    reset_env_file_cache()


@pytest.fixture()
def client(seeded):
    with TestClient(seeded, base_url="http://testserver") as test_client:
        yield test_client


def _full_config(**provider_fields) -> dict:
    body = default_runtime_config()
    body["provider"].update(provider_fields)
    return body


def _preset_body(options: dict, *, name: str | None = None) -> dict:
    return {
        "name": name or f"token-fix-preset-{uuid.uuid4().hex[:8]}",
        "base_url": "http://mock-llm:8090/v1",
        "model_id": "mock-small",
        "provider_kind": "openai_compatible",
        "options": options,
    }


def _new_template(client: TestClient, headers: dict[str, str], body: dict | None = None) -> str:
    created = client.post(
        "/api/v1/config-templates",
        json={
            "name": f"token-fix-tpl-{uuid.uuid4().hex[:8]}",
            "scope_type": "global",
            "scope_id": "",
            "body": body or _full_config(),
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["data"]["id"]


# ---------------------------------------------------------------------------
# MAJOR-1：解析器任何畸形输入都只能是 TokenUnitError（→ 4xx 校验错误，绝不 500）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw", MALFORMED_TOKENS + NON_ASCII_DIGITS + ("9" * 5000, "1" + "0" * 5000))
def test_parse_token_limit_never_leaks_value_error(raw: str):
    with pytest.raises(TokenUnitError):
        parse_token_limit(raw)


def test_parse_token_limit_rejects_out_of_int64_values():
    """超大值（>int64）拒：否则错误文案里的 ``repr()`` 自己就会抛 ValueError（500）。"""
    with pytest.raises(TokenUnitError) as huge_int:
        parse_token_limit(10**5000)
    assert "超出 token 数可表示范围" in str(huge_int.value)

    with pytest.raises(TokenUnitError):
        parse_token_limit(MAX_TOKEN_VALUE + 1)
    with pytest.raises(TokenUnitError):
        parse_token_limit(1e308)
    with pytest.raises(TokenUnitError):
        parse_token_limit("9" * 19 + "M")
    # 边界值本身仍合法
    assert parse_token_limit(MAX_TOKEN_VALUE) == MAX_TOKEN_VALUE


def test_malformed_token_body_never_500_on_three_write_endpoints(client, admin_headers):
    """审查 §2-M1 的 9 次 500（3 输入 × 3 接口）→ 现在只能是 201（草稿）或 400。"""
    template_id = _new_template(client, admin_headers)

    for raw in MALFORMED_TOKENS:
        # (1) 模板草稿：允许存非法值便于编辑，但**不许 500**
        created = client.post(
            "/api/v1/config-templates",
            json={
                "name": f"token-fix-tpl-{uuid.uuid4().hex[:8]}",
                "scope_type": "global",
                "scope_id": "",
                "body": _full_config(max_tokens=raw),
            },
            headers=admin_headers,
        )
        assert created.status_code == 201, (raw, created.status_code, created.text)

        # (2) 版本草稿 + 校验：校验必须给出一条中文错误（200 + valid=false），不是 500
        version = client.post(
            "/api/v1/config-versions",
            json={
                "template_id": template_id,
                "body": _full_config(max_tokens=raw),
                "change_summary": "畸形 token 值不许 500（MAJOR-1）",
            },
            headers=admin_headers,
        )
        assert version.status_code == 201, (raw, version.status_code, version.text)
        version_id = version.json()["data"]["id"]

        validated = client.post(
            f"/api/v1/config-versions/{version_id}/validate", headers=admin_headers
        )
        assert validated.status_code == 200, (raw, validated.status_code, validated.text)
        data = validated.json()["data"]
        assert data["valid"] is False, data
        assert any("provider/max_tokens" in text for text in data["errors"]), data["errors"]

        # (3) Provider Preset：服务端范围校验 → 400 结构化错误
        preset = client.post(
            "/api/v1/provider-presets", json=_preset_body({"max_tokens": raw}), headers=admin_headers
        )
        assert preset.status_code == 400, (raw, preset.status_code, preset.text)
        assert preset.json()["error"]["code"] == "INVALID_PROVIDER_OPTION"


@pytest.mark.parametrize("raw", MALFORMED_TOKENS)
def test_runtime_startup_validation_is_fail_closed(raw: str):
    """Runtime 启动校验：同样的畸形值只能产出错误清单，**不许抛异常**（启动崩溃）。"""
    from runtime import startup_validation

    body = _full_config(max_tokens=raw)
    assert isinstance(startup_validation.schema_errors(body), list)  # 不抛
    errors = startup_validation.config_errors(body)
    assert any("provider/max_tokens" in text for text in errors), errors
    # 读取路径（Runtime 组装请求）回落默认值，不抛
    assert coerce_token_limit(raw, 1024) == 1024


# ---------------------------------------------------------------------------
# MINOR-1：非 ASCII 数字明确拒绝（与契约 pattern 一致）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw", NON_ASCII_DIGITS)
def test_non_ascii_digits_rejected_by_preset_api(client, admin_headers, raw: str):
    rejected = client.post(
        "/api/v1/provider-presets", json=_preset_body({"max_tokens": raw}), headers=admin_headers
    )
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["error"]["code"] == "INVALID_PROVIDER_OPTION"


@pytest.mark.parametrize("raw", NON_ASCII_DIGITS)
def test_non_ascii_digits_are_validation_errors(raw: str):
    outcome = validate_config_body({"provider": {"max_tokens": raw}}, partial=True)
    assert outcome.valid is False, outcome.errors
    assert len(outcome.errors) == 1, outcome.errors
    assert outcome.errors[0].startswith("provider/max_tokens:")


# ---------------------------------------------------------------------------
# MINOR-2：非标量输入只有一条中文文案（不再英文 type + 中文单位双报）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("value", [True, False, None, [1], {"a": 1}, 1.5])
def test_non_scalar_token_value_reports_single_chinese_message(value):
    outcome = validate_config_body({"provider": {"max_tokens": value}}, partial=True)
    assert outcome.valid is False, outcome.errors
    assert len(outcome.errors) == 1, outcome.errors
    assert outcome.errors[0].startswith("provider/max_tokens:"), outcome.errors
    assert "is not of type" not in outcome.errors[0]
    assert "K/M" in outcome.errors[0]


# ---------------------------------------------------------------------------
# MINOR-3：env 低于固定下限 → 钳制 + 告警，区间永不倒置；默认值不再撞自己被收紧的上限
# ---------------------------------------------------------------------------
def test_env_below_fixed_floor_clamps_instead_of_inverting_range(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(ENV_MAX_INPUT_TOKENS, "1024")  # < CONTEXT_WINDOW_TOKENS_MIN(2048)
    monkeypatch.setenv(ENV_MAX_OUTPUT_TOKENS, "1")

    assert max_input_tokens() == 2048
    assert max_output_tokens() == 1
    for low, high in (
        provider_protocols.context_window_tokens_range(),
        provider_protocols.runtime_context_window_range(),
        provider_protocols.max_tokens_range(),
    ):
        assert low <= high, (low, high)


def test_env_below_floor_logs_warning(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(ENV_MAX_INPUT_TOKENS, "1777")
    with patch.object(provider_protocols.logger, "warning") as warn:
        assert max_input_tokens() == 2048
    assert warn.called
    assert "1777" in str(warn.call_args)


def test_preset_defaults_follow_tightened_env(client, admin_headers, monkeypatch):
    """env 把上限收到默认值以下时，预设的默认值跟着收紧（不再 400「必须在 1~512」）。"""
    monkeypatch.setenv(ENV_MAX_OUTPUT_TOKENS, "512")
    monkeypatch.setenv(ENV_MAX_INPUT_TOKENS, "4096")

    created = client.post("/api/v1/provider-presets", json=_preset_body({}), headers=admin_headers)
    assert created.status_code == 201, created.text
    options = created.json()["data"]["options"]
    assert options["max_tokens"] == 512
    assert options["context_window_tokens"] == 4096

    # 默认 body 也自洽：模板默认配置在收紧后的上限内仍然合规
    assert default_runtime_config()["provider"]["max_tokens"] <= 512


# ---------------------------------------------------------------------------
# MINOR-4a：env 实时性（承重用例 —— 删掉 sync_token_bounds 的两处调用必须变红 / 变异 m2）
# ---------------------------------------------------------------------------
def test_env_ceiling_applies_without_manual_sync(monkeypatch: pytest.MonkeyPatch):
    """**不手工调 sync_token_bounds()**：改 env 后下一条判定就按新上限（m2 变异必红）。"""
    monkeypatch.delenv(ENV_MAX_OUTPUT_TOKENS, raising=False)
    sync_token_bounds()  # 先把契约上限落回默认 393216（保证下面不是靠上一次用例的残留）
    monkeypatch.setenv(ENV_MAX_OUTPUT_TOKENS, "524288")

    errors = config_errors(_full_config(max_tokens=1048576))
    assert any("1048576" in text and "524288" in text for text in errors), errors

    # provider 选项链路同样不手工 sync
    assert validate_config_body({"provider": {"max_tokens": "500K"}}, partial=True).valid is True
    rejected = validate_config_body({"provider": {"max_tokens": "1M"}}, partial=True)
    assert rejected.valid is False, rejected.errors


def test_env_ceiling_applies_to_full_config_validation(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(ENV_MAX_OUTPUT_TOKENS, raising=False)
    sync_token_bounds()
    monkeypatch.setenv(ENV_MAX_OUTPUT_TOKENS, "524288")

    outcome = validate_config_body(_full_config(max_tokens=1048576), partial=False)
    assert outcome.valid is False, outcome.errors
    assert any("524288" in text for text in outcome.errors), outcome.errors


# ---------------------------------------------------------------------------
# MINOR-4b：发布期归一（承重用例 —— 去掉 publish 前归一必须变红 / 变异 m6）
# ---------------------------------------------------------------------------
def test_publish_normalizes_units_written_directly_to_db(client, admin_headers):
    """绕过服务层把库里写成 ``"384K"``：发布必须归一成 int 且 sha256 与 body 一致。"""
    from console.db.models import ConfigVersion

    template_id = _new_template(client, admin_headers)
    version = client.post(
        "/api/v1/config-versions",
        json={
            "template_id": template_id,
            "body": _full_config(max_tokens="262k"),
            "change_summary": "发布期归一承重用例",
        },
        headers=admin_headers,
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["data"]["id"]

    validated = client.post(
        f"/api/v1/config-versions/{version_id}/validate", headers=admin_headers
    )
    assert validated.status_code == 200, validated.text
    assert validated.json()["data"]["valid"] is True, validated.text

    factory = client.app.state.session_factory
    # 直接改库（模拟边缘写入 / 历史数据）：服务层归一被绕过
    with factory() as session:
        row = session.get(ConfigVersion, version_id)
        body = json.loads(row.body_json)
        body["provider"]["max_tokens"] = "384K"
        row.body_json = json.dumps(body, ensure_ascii=False)
        session.add(row)
        session.commit()

    published = client.post(
        f"/api/v1/config-versions/{version_id}/publish", headers=admin_headers
    )
    assert published.status_code == 200, published.text
    assert published.json()["data"]["version"]["status"] == "published"

    with factory() as session:
        row = session.get(ConfigVersion, version_id)
        stored = json.loads(row.body_json)
        assert stored["provider"]["max_tokens"] == 393216
        assert isinstance(stored["provider"]["max_tokens"], int)
        assert row.body_sha256 == body_sha256(stored)


# ---------------------------------------------------------------------------
# MINOR-5：Runtime L1 ``_health`` 与 Console 同源（字符串不再跳过 maximum）
# ---------------------------------------------------------------------------
class _FakeHealthStore:
    def __init__(self, body: dict) -> None:
        self._body = body

    def effective_config(self) -> dict:
        return self._body

    def config_summary(self) -> dict:
        return {"version_id": "v-health", "sha256": "sha-health"}


def test_runtime_health_uses_shared_validation_for_string_units():
    from runtime.test_executor import RuntimeTestExecutor

    body = _full_config(max_tokens="999M")
    executor = RuntimeTestExecutor(_FakeHealthStore(body))
    result = executor._health("health")
    assert result["passed"] is False
    assert any("provider/max_tokens" in text for text in result["errors"]), result


def test_runtime_health_still_passes_for_valid_config():
    from runtime.test_executor import RuntimeTestExecutor

    executor = RuntimeTestExecutor(_FakeHealthStore(_full_config(max_tokens=1024)))
    result = executor._health("health")
    assert result["passed"] is True, result["errors"]


# ---------------------------------------------------------------------------
# MAJOR-2：``.env`` 真正生效（providers 现取；改文件下一请求生效）
# ---------------------------------------------------------------------------
def test_env_file_value_is_visible_without_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 运维按文档写进 .env\nFA_CONFIG_MAX_OUTPUT_TOKENS=524288\n", encoding="utf-8"
    )
    monkeypatch.delenv(ENV_MAX_OUTPUT_TOKENS, raising=False)
    monkeypatch.setenv(ENV_FILE_VAR, str(env_file))
    reset_env_file_cache()

    assert max_output_tokens() == 524288
    assert provider_protocols.token_limits_snapshot()["output"]["source"] == "env_file"
    # 改 .env → 下一请求（下一次读取）就是新值，无需重启
    env_file.write_text("FA_CONFIG_MAX_OUTPUT_TOKENS=1048576\n", encoding="utf-8")
    assert max_output_tokens() == 1048576

    # 校验链路（Console validate）同样按 .env 的新上限判
    env_file.write_text("FA_CONFIG_MAX_OUTPUT_TOKENS=524288\n", encoding="utf-8")
    assert validate_config_body({"provider": {"max_tokens": "500K"}}, partial=True).valid is True
    assert validate_config_body({"provider": {"max_tokens": "1M"}}, partial=True).valid is False


def test_process_env_wins_over_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_file = tmp_path / ".env"
    env_file.write_text("FA_CONFIG_MAX_INPUT_TOKENS=262144\n", encoding="utf-8")
    monkeypatch.setenv(ENV_FILE_VAR, str(env_file))
    monkeypatch.setenv(ENV_MAX_INPUT_TOKENS, "524288")
    reset_env_file_cache()

    assert read_env_value(ENV_MAX_INPUT_TOKENS) == "524288"
    assert max_input_tokens() == 524288
    assert provider_protocols.token_limits_snapshot()["input"]["source"] == "env"


def test_missing_env_file_falls_back_to_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(ENV_FILE_VAR, str(tmp_path / "absent.env"))
    reset_env_file_cache()
    assert max_input_tokens() == DEFAULT_MAX_INPUT_TOKENS
    assert max_output_tokens() == DEFAULT_MAX_OUTPUT_TOKENS
    assert provider_protocols.token_limits_snapshot()["output"]["source"] == "default"


# ---------------------------------------------------------------------------
# R2 MINOR-N1：``FA_CONFIG_ENV_FILE`` 写成展开不了的 ``~用户`` → 不许 500 / 启动失败
# ---------------------------------------------------------------------------
#: 肯定不存在的用户（审查 R2 探针用的 ``~unknownuser`` 同理）。
UNKNOWN_HOME = "~fa-no-such-user-9f3a/deploy/.env"


def test_unexpandable_env_file_path_falls_back_to_default(monkeypatch: pytest.MonkeyPatch):
    """``~未知用户`` → ``expanduser`` 抛 ``RuntimeError``；修复后回落默认 + 一条 WARNING。

    基线 a24a663：``Path(UNKNOWN_HOME).expanduser()`` 直接抛，且沿
    ``read_env_value → max_output_tokens`` 上抛（审查实测 500 / 启动失败）。
    """
    from shared.protocols import env_source as env_source_module

    # 前置：这确实是会引起 RuntimeError 的写法（不是悄悄等价于字面路径）
    with pytest.raises(RuntimeError):
        Path(UNKNOWN_HOME).expanduser()

    monkeypatch.setenv(ENV_FILE_VAR, UNKNOWN_HOME)
    monkeypatch.delenv(ENV_MAX_OUTPUT_TOKENS, raising=False)
    reset_env_file_cache()

    with patch.object(env_source_module.logger, "warning") as warn:
        assert env_file_path() == Path(DEFAULT_ENV_FILE)
        # 同一坏值不重复刷日志（这条路径在每次请求的读取链上）
        assert env_file_path() == Path(DEFAULT_ENV_FILE)
    assert warn.call_count == 1
    assert warn.call_args.args[2] == UNKNOWN_HOME

    # 上限回落默认值：不抛、来源记为 default（进程 env 未配置）
    assert max_output_tokens() == DEFAULT_MAX_OUTPUT_TOKENS
    assert provider_protocols.token_limits_snapshot()["output"]["source"] == "default"

    # 进程 env 仍然优先：坏路径不影响显式注入的上限
    monkeypatch.setenv(ENV_MAX_OUTPUT_TOKENS, "262144")
    assert max_output_tokens() == 262144
    assert provider_protocols.token_limits_snapshot()["output"]["source"] == "env"


def test_unexpandable_env_file_path_does_not_break_startup(
    settings, monkeypatch: pytest.MonkeyPatch
):
    """``create_app`` 的 lifespan 会打 ``token_limits_snapshot()`` —— 坏路径不许让 Console 起不来。"""
    from console.main import create_app

    monkeypatch.setenv(ENV_FILE_VAR, UNKNOWN_HOME)
    monkeypatch.delenv(ENV_MAX_OUTPUT_TOKENS, raising=False)
    reset_env_file_cache()

    app = create_app(settings)
    # 进入 lifespan（基线在这一步抛 RuntimeError: Could not determine home directory）
    with TestClient(app, base_url="http://testserver") as started:
        assert started.get("/health").status_code == 200


def test_unexpandable_env_file_path_keeps_preset_write_201(
    client, admin_headers, monkeypatch: pytest.MonkeyPatch
):
    """请求期校验链路同样不许 500：``FA_CONFIG_ENV_FILE`` 坏掉时 Preset 写入仍是 201。"""
    monkeypatch.setenv(ENV_FILE_VAR, UNKNOWN_HOME)
    monkeypatch.delenv(ENV_MAX_OUTPUT_TOKENS, raising=False)
    reset_env_file_cache()

    created = client.post(
        "/api/v1/provider-presets",
        json=_preset_body({"max_tokens": 4096}),
        headers=admin_headers,
    )
    assert created.status_code == 201, (created.status_code, created.text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("A=1\n# comment\nB=2\n", {"A": "1", "B": "2"}),
        ("export C=3\n", {"C": "3"}),
        ('D="4"\nE=\'5\'\n', {"D": "4", "E": "5"}),
        ("F=a#b\n", {"F": "a#b"}),  # 值里的 # 不当注释（密钥可能带 #）
        ("no_equals_line\nG=7\n", {"G": "7"}),
        ("H=${NOT_EXPANDED}\n", {"H": "${NOT_EXPANDED}"}),  # 不做变量展开
    ],
)
def test_env_file_parser_is_plain_key_value(text: str, expected: dict[str, str]):
    assert parse_env_text(text) == expected


def test_console_settings_see_the_same_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """MAJOR-2(a)：pydantic ``env_file`` 与 providers 的读取口径同源（同一份 .env）。"""
    from console.config import Settings

    (tmp_path / ".env").write_text("FA_CONFIG_MAX_OUTPUT_TOKENS=524288\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ENV_MAX_OUTPUT_TOKENS, raising=False)
    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    reset_env_file_cache()

    settings = Settings(database_url="postgresql+psycopg://unused:unused@localhost:5432/unused")
    assert settings.config_max_output_tokens == "524288"
    # providers 看到的是**同一个值**（不是 pydantic 内部一份、providers 另一份）
    assert max_output_tokens() == 524288


# ---------------------------------------------------------------------------
# MAJOR-2(b)：compose 两个 token 键真的注入了容器环境
# ---------------------------------------------------------------------------
def test_compose_injects_token_limits_into_services():
    compose_path = Path(__file__).resolve().parents[1] / "deploy" / "docker-compose.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))

    shared = compose["x-config-token-env"]
    assert shared["FA_CONFIG_MAX_INPUT_TOKENS"] == "${FA_CONFIG_MAX_INPUT_TOKENS:-1048576}"
    assert shared["FA_CONFIG_MAX_OUTPUT_TOKENS"] == "${FA_CONFIG_MAX_OUTPUT_TOKENS:-393216}"

    for service in ("console", "runtime", "node"):
        environment = compose["services"][service]["environment"]
        assert environment["FA_CONFIG_MAX_INPUT_TOKENS"] == shared["FA_CONFIG_MAX_INPUT_TOKENS"], service
        assert environment["FA_CONFIG_MAX_OUTPUT_TOKENS"] == shared["FA_CONFIG_MAX_OUTPUT_TOKENS"], service


def test_compose_defaults_match_code_defaults():
    compose_path = Path(__file__).resolve().parents[1] / "deploy" / "docker-compose.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    shared = compose["x-config-token-env"]
    assert shared["FA_CONFIG_MAX_INPUT_TOKENS"].endswith(f":-{DEFAULT_MAX_INPUT_TOKENS}}}")
    assert shared["FA_CONFIG_MAX_OUTPUT_TOKENS"].endswith(f":-{DEFAULT_MAX_OUTPUT_TOKENS}}}")
