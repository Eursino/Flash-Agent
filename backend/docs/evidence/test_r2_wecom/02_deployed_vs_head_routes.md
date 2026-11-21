# 部署版本 vs 本地 HEAD 证据（2026-11-21T06:35Z）

## 部署侧（192.168.112.55，容器 flash-agent-console-1 / fa-runtime-1，镜像 tag 6edca1ce）

```
$ docker exec flash-agent-console-1 sh -c 'ls /app'
alembic.ini console deploy mocks node pyproject.toml requirements.txt runtime scripts shared
$ docker exec flash-agent-console-1 sh -c 'grep -c settings-schema /app/console/api/routes/resources.py'
0
$ docker exec flash-agent-console-1 sh -c 'grep -c CHANNEL_COMMAND /app/console/api/routes/resources.py'
0
$ docker exec flash-agent-console-1 sh -c 'grep -n "channels/{channel_id}" /app/console/api/routes/resources.py'
554: @router.get("/channels/{channel_id}" ...
564: @router.patch("/channels/{channel_id}" ...
580: @router.delete("/channels/{channel_id}" ...
（无 /status、/connect、/test、/send）
```

实测四个端点（带有效会话 + CSRF）：

| 方法 | 路径 | 部署返回 |
|---|---|---|
| GET | /api/v1/channels/__probe__/status | 404 `{"detail":"Not Found"}` |
| POST | /api/v1/channels/__probe__/connect | 404 |
| POST | /api/v1/channels/__probe__/test | 404 |
| POST | /api/v1/channels/__probe__/send | 404 |

Runtime 已登记能力（Console `GET /api/v1/runtimes`）：

```json
["flash", "mcp", "config_two_phase", "telemetry", "fast_runner"]
```

缺 `wecom_ws` 与 `channels`（DEF-008 新增）。

Runtime 内部 `/ready`（`docker exec fa-runtime-1`）：

```json
{"status":"ok","runtime_id":"c4843ff3-...","provider":"http://mock-llm:8090/v1",
 "runner_mode":"flash","applied_version_id":"83b1101b-..."}
```

无 `capabilities` / `channels[]` 字段 → 与 DEF-008 修复后的契约不符。

## 本地 HEAD（backend 3c77857）

```
$ grep -n "channels/{channel_id}" console/api/routes/resources.py
584: @router.get("/channels/{channel_id}" ...
594: @router.patch(...)
610: @router.delete(...)
695: @router.get("/channels/{channel_id}/status" ...
712: @router.post("/channels/{channel_id}/connect" ...
733: @router.post("/channels/{channel_id}/test" ...
761: @router.post("/channels/{channel_id}/send" ...
（另有 settings-schema 端点）
```

## 结论

部署版本仍为 DEF-008 修复前的 `6edca1ce`（本地 6 个 commit 未 push），因此 R2 的全部用例
在当前环境不可执行；这是**部署未完成**，不是产品缺陷。
