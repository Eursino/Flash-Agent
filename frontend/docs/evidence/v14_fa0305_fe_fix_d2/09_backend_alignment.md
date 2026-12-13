# D2 后端实机口径取证（只读，未改后端/契约）

- 后端仓：`/opt/data/projects/flash-agent/backend/flash-agent-backend`
- 后端 HEAD：**`ffdd00f10dfb35efd4a421bf501717e0618d20c3`**（`docs(fa05): archive R1 fixes and full postgres verification`，与 D2 审查报告 §2.1 所用 HEAD 一致）
- 前端分支：`v1.4/fa03-05-fe`（worktree `.worktrees/v14-fe`），基线 `cc52dc8`
- 取证方式：只读 `sed -n` / `grep -n` 抽取原文行（行号即后端文件真实行号），未执行后端、未改任何后端文件

---

## 一、D2-MINOR-1：provider-presets 错误码**实机分派形状**

后端 `POST /provider-presets` 与 `PATCH /provider-presets/{id}` 的校验分**两层**，且**顺序固定**：Pydantic 请求体校验 → 服务层 `validate_provider_options`。

### 1.1 第一层（Pydantic）→ 400 `VALIDATION_ERROR`

路由（`console/api/routes/resources.py`）：

```
404|@router.post("/provider-presets", response_model=DataEnvelope[ProviderPresetOut],
405|             status_code=201, summary="创建模型预设")
406|def create_provider_preset(payload: ProviderPresetCreate, request: Request, db: DbSession,
...
431|@router.patch("/provider-presets/{preset_id}", response_model=DataEnvelope[ProviderPresetOut],
432|              summary="更新模型预设")
433|def patch_provider_preset(preset_id: str, payload: ProviderPresetPatch, request: Request,
...
439|    changes = payload.model_dump(exclude_unset=True)
441|    resource_service.update_provider_preset(db, preset, **changes)
```

Schema（`console/api/schemas.py:924-944`）—— 只有**信封字段**受 Pydantic 约束，`options` 仅约束「必须是 JSON 对象」（`dict[str, Any]`，**值不校验**）：

```
924|class ProviderPresetCreate(BaseModel):
925|    name: str = Field(min_length=1, max_length=128)
926|    base_url: str = Field(min_length=1, max_length=500)
927|    model_id: str = Field(min_length=1, max_length=200)
928|    provider_kind: Literal["openai_compatible", "custom_adapter"] = "openai_compatible"
929|    options: dict[str, Any] = Field(
930|        default_factory=dict, json_schema_extra=PROVIDER_OPTIONS_JSON_SCHEMA
931|    )
933|    secret_ref_id: str | None = Field(default=None, max_length=64)
936|class ProviderPresetPatch(BaseModel):
937|    name: str | None = Field(default=None, min_length=1, max_length=128)
938|    base_url: str | None = Field(default=None, min_length=1, max_length=500)
939|    model_id: str | None = Field(default=None, min_length=1, max_length=200)
940|    provider_kind: Literal["openai_compatible", "custom_adapter"] | None = None
941|    options: dict[str, Any] | None = Field(
```

全局处理器（`console/api/errors.py:151-161`）—— Pydantic 失败一律 400 `VALIDATION_ERROR`：

```
151|    @app.exception_handler(RequestValidationError)
152|    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
153|        return JSONResponse(
154|            status_code=400,
155|            content=error_payload(
156|                request,
157|                "VALIDATION_ERROR",
158|                "请求参数校验失败",
159|                {"fields": _sanitize_errors(exc.errors())},
160|            ),
161|        )
```

> **顺序结论**：Pydantic 先于服务层执行 → 只要 `name` / `base_url` / `model_id` / `provider_kind` / `secret_ref_id` 任意一项不合法（即使同时存在非法 token），请求在服务层之前即被拒 → **400 `VALIDATION_ERROR`**。

### 1.2 第二层（服务层 token 族）→ 400 `INVALID_PROVIDER_OPTION`

`console/services/resource_service.py`：

```
402|def validate_provider_options(
403|    db: Session, *, base_url: str, model_id: str, provider_kind: str,
404|    options: dict[str, Any] | None,
405|) -> dict[str, Any]:
...
409|    try:
410|        options, _aliases = canonicalize_provider_options(options)
411|    except ProviderSpecError as exc:
412|        raise ApiError(400, "INVALID_PROVIDER_OPTION", str(exc)) from exc
...
436|def _token_limit(key: str, bounds: tuple[int, int], default: int) -> None:
...
444|    value = options.get(key, default)
445|    try:
446|        parsed = parse_token_limit(value)
447|    except TokenUnitError as exc:
448|        raise ApiError(400, "INVALID_PROVIDER_OPTION", f"{key} 类型非法：{exc}") from exc
449|    low, high = bounds
450|    if not (low <= parsed <= high):
451|        # v1.3 B4：文案双写人类口径（``1~384K（393216）``），判定仍用精确 int。
452|        raise ApiError(
453|            400, "INVALID_PROVIDER_OPTION",
454|            f"{key} 必须在 {humanize_token_limit(low)}~{humanize_token_limit(high)}",
455|        )
...
471|    output_bounds = max_tokens_range()
472|    _token_limit(OPTION_MAX_TOKENS, output_bounds, _token_default(MAX_TOKENS_DEFAULT, output_bounds))
...
475|    input_bounds = context_window_tokens_range()
476|    _token_limit(
477|        OPTION_CONTEXT_WINDOW_TOKENS,
478|        input_bounds,
479|        _token_default(CONTEXT_WINDOW_TOKENS_DEFAULT, input_bounds),
480|    )
```

调用链（创建 / 更新）：

```
498|def create_provider_preset(
...
504|    base_url = validate_provider_base_url(base_url)
505|    cleaned = validate_provider_options(
506|        db, base_url=base_url, model_id=model_id, provider_kind=provider_kind, options=options
507|    )
528|def update_provider_preset(db: Session, preset: ProviderPreset, **changes: Any) -> ProviderPreset:
...
540|    if "options" in changes:
541|        submitted = changes.get("options") or {}
542|        if not isinstance(submitted, dict):
543|            raise ApiError(400, "INVALID_PROVIDER_OPTION", "options 必须是 JSON 对象")
544|        cleaned = validate_provider_options(
545|            db, base_url=base_url, model_id=model_id, provider_kind=provider_kind,
546|            options={**stored, **submitted},
547|        )
```

### 1.3 输入形状 → 实机分派对照表（本卡按此分派，非一刀切）

| mock `validateProviderForm` 错误键 | 输入形状示例 | 后端判定层 | 后端实机 code | 本卡处理 |
|---|---|---|---|---|
| `max_tokens`（非法单位） | `options.max_tokens='1G'` / `'²'` / `'9007199254740992k'` | `_token_limit` :447-448 | **400 `INVALID_PROVIDER_OPTION`** | ✅ 改为 `INVALID_PROVIDER_OPTION` |
| `max_tokens`（越界） | `options.max_tokens=400000`（> 上限 393216） | `_token_limit` :450-455 | **400 `INVALID_PROVIDER_OPTION`** | ✅ 同上 |
| `context_window_tokens`（非法单位/越界） | `options.context_window_tokens='1G'` / 越界 | `_token_limit` :447-455 | **400 `INVALID_PROVIDER_OPTION`** | ✅ 同上（同一 token 族键） |
| `name` | `name=''` / 超 128 | Pydantic `schemas.py:925` | 400 `VALIDATION_ERROR` | ✅ 保持 `VALIDATION_ERROR` |
| `base_url` | `base_url=''` / 超 500 | Pydantic `schemas.py:926` | 400 `VALIDATION_ERROR` | ✅ 保持（服务层 URL 策略另有 code，见 §三 遗留 2） |
| `model_id` | `model_id=''` / 超 200 | Pydantic `schemas.py:927` | 400 `VALIDATION_ERROR` | ✅ 保持 |
| 混合（token 族 + 非 token 族） | `name=''` + `max_tokens='1G'` | Pydantic 先于服务层 | 400 `VALIDATION_ERROR` | ✅ 保持（守卫用例锁定） |

> mock 侧实现：`src/mocks/handlers/resources.ts` `providerFormError()`（`TOKEN_OPTION_ERROR_KEYS = ['max_tokens','context_window_tokens']`）——**非 token 族错误存在 → `VALIDATION_ERROR`；仅 token 族 → `INVALID_PROVIDER_OPTION`**；`message`（「表单校验失败」）与 `details` 形状保持既有，仅错误码分派。

---

## 二、D2-INFO-2：`POST /secret-bindings` 触发条件与实机 code

路由（`console/api/routes/secrets.py:208-224`）：

```
208|@router.post("/secret-bindings", response_model=DataEnvelope[SecretBindingOut],
209|             status_code=201, summary="绑定密钥到资源")
210|def create_binding(payload: SecretBindingCreate, request: Request, db: DbSession,
211|                   principal: PrincipalDep):
212|    principal.require_global(Permission.SECRETS_WRITE)
213|    binding = secret_service.bind_secret(
214|        db, secret_id=payload.secret_id, resource_type=payload.resource_type,
215|        resource_id=payload.resource_id, purpose=payload.purpose,
216|    )
```

服务层（`console/services/secret_service.py:259-263`）—— **触发条件 = 绑定目标 secret 不存在**：

```
259|def bind_secret(
260|    db: Session, *, secret_id: str, resource_type: str, resource_id: str, purpose: str
261|) -> SecretBinding:
262|    if db.get(Secret, secret_id) is None:
263|        raise ApiError(404, "SECRET_NOT_FOUND", "密钥不存在")
```

Schema（`console/api/schemas.py:1319-1323`，Pydantic 层与本卡无关、仍 400 `VALIDATION_ERROR`）：

```
1319|class SecretBindingCreate(BaseModel):
1320|    secret_id: str = Field(min_length=1, max_length=64)
1321|    resource_type: Literal["provider", "mcp", "channel", "runtime", "node", "memory"]
1322|    resource_id: str = Field(min_length=1, max_length=64)
1323|    purpose: str = Field(min_length=1, max_length=128)
```

| 输入形状 | 后端实机 | 本卡处理 |
|---|---|---|
| `secret_id` 指向不存在的密钥（`sec-not-exist`） | **404 `SECRET_NOT_FOUND`**（`secret_service.py:262-263`） | ✅ mock `400 VALIDATION_ERROR` → **404 `SECRET_NOT_FOUND`** |
| `secret_id` 指向已存在密钥 | 201 + 绑定记录（幂等：已存在同四元组则返回既有行，`:264-273`） | ✅ 不变（对照用例锁定） |

---

## 三、本卡**未**改动的既有近似（如实登记，超出「token 族 + secret-bindings」边界）

1. `timeout_ms` / `temperature` 越界或类型错：后端 `_range`（`resource_service.py:426-434`）同样返回 **400 `INVALID_PROVIDER_OPTION`**（`:431` 类型非法 / `:433` 越界）；mock `validateProviderForm` 这两个键仍回 `VALIDATION_ERROR`。**非 token 族**，按卡面边界不在本卡范围。
2. `base_url` 非空但不合 URL 策略（如非 http(s)、含 userinfo、带 query/fragment、指向链路本地）：后端服务层 `url_policy.py:68-93` 返回 **400 `INVALID_URL` / `URL_TOO_LONG`**；mock 仍归 `VALIDATION_ERROR`（空串/超长走 Pydantic 与实机一致）。
3. 未知 option 键：后端 `resource_service.py:415-420` → `INVALID_PROVIDER_OPTION`（列出支持项）；`extra_params` 受管字段 → `:492` `PROVIDER_EXTRA_PARAM_REJECTED`；mock 未实现这两类校验（未知键直接落库）。
4. 同名预设：后端 `resource_service.py:502-503` → **409 `PROVIDER_NAME_TAKEN`**；mock 仍为 `409 DUPLICATE`（`resources.ts` POST 分支，未在本卡范围）。
5. `POST /secret-bindings` 错误文案：mock 保持既有「Secret 不存在」，后端为「密钥不存在」（`secret_service.py:263`）——本卡只对齐状态码与错误码，文案未动。
6. mock-only 更严规则：`max_tokens > context_window_tokens` 交叉校验（后端无此规则）；该键落在 token 族，随分派取 `INVALID_PROVIDER_OPTION`（与后端该字段族的真实 code 一致）。
7. 既有登记项（不在本卡范围）：`admin.ts:110` `LAST_ADMIN` mock-only 规则；`device.ts:53` `device_id` 字段名差异。
