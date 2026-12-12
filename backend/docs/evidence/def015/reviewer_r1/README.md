# DEF-015 审查证据（backend_reviewer / t_7d293b24）

全部为本会话**独立重跑**的产物，未采信修复方自报日志。

## 1. Console API + 真实 Runtime 代码路径端到端探针

```
cd backend/flash-agent-backend
.venv/bin/python <本目录>/probe_api.py > <本目录>/probe_stdout.txt 2>&1   # exit=0, 32/32 PASS
```

- 结构：`console.main.create_app`（真实迁移库 + 真实登录/CSRF/角色）
  → 探针替身 hub 调 **`runtime.service._channel_command`**（真实闭包）
  → `ChannelManager`（真实对象）→ `WeComChannel` / `ApprovalStore`（真实落盘）。
- 结果：`probe_stdout.txt`（PASS 行）+ `probe_result.json`（结构化 32 项）。
- 覆盖：401 / viewer `channels:read` 可读 / viewer 决策 403 / 无 CSRF 403 /
  批准 executed 且只执行一次 / 重复批准 200 `already_executed` 不再执行 /
  已执行再拒绝 409 `ALREADY_DECIDED` / 拒绝终态且拒绝后批准 409 /
  未知 id 404 `APPROVAL_NOT_FOUND` / 未知通道 404 / 跨通道 id 404 /
  列表派生状态 / status 过滤 / 分页 / 非法 status 400 / Runtime 离线 503 /
  审计 `channel.approve` 7 条（3 success / 4 failure，detail 含 channel_id+approval_id）/
  `write_approval_required=false` 通道无审批项且直接执行 / 落盘与内存一致。

## 2. 失败路径探针（MAJOR-01 取证）

```
.venv/bin/python <本目录>/probe_failpaths.py > <本目录>/probe_failpaths_stdout.txt 2>&1
```

- runner 抛错：`approve#1 raised RuntimeError` → 存储 `{status: approved, executed: false, claimed: true}`
  → 列表派生 `status=approved`（既非 executed 也非 rejected）→ 重试 `in_progress`（永久 409）。
- `no_runner`：返回 `{ok:false, result.status:"no_runner"}`，同样 `claimed=true` 不可恢复。

## 3. 契约 81 paths 导出逐字节

```
.venv/bin/python scripts/export_openapi.py \
  --output /opt/data/profiles/backend_reviewer/cache/scratch/def015/openapi_project.json \
  --repo-output var/openapi_review_copy.json
sha256sum 两副本 + 项目级 + 仓库级  → openapi_sha256.txt
```

## 4. 全量 pytest（独立一次）

见 `pytest_full_reviewer.log` / `reviewer_full.xml`（junit 计数以 XML 为准）。
