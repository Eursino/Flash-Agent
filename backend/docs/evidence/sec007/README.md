# SEC-007 证据目录

- 卡片：`t_1852d808`
- 范围：高风险 MCP（privileged）/ 容器重建（recreate）/ 密钥轮换·删除·rekey 的后端二次确认闸。

## 文件

| 文件 | 内容 |
|---|---|
| `full_pytest.log` | 全量回归（`-o addopts=""`，junit 统计见末尾） |
| `targeted_sec007.log` | SEC-007 专项 18 个效果级用例 |
| `openapi_export.log` | 契约重新导出 + `cmp` 字节一致 |
| `r1_sec007_targeted.log` | **R1**：SEC-007 专项 24 个效果级用例（新增 discover 闸门 / delete 消费 / intent HMAC） |
| `r1_full_pytest_tail.log` | **R1**：全量回归尾部摘要 + junit 统计（`tests=964 / 15 failed`，入库后终态采集） |
| `r1_attribution.md` | **R1**：23 条红灯的隔离树对照归因（均与 R1 三项修复无关） |
| `r1_spec_diff.log` | **R1**：`discover` 等三条 operation 的 spec 与「无本卡改动」的树逐字节一致 |

## 复核命令

```bash
cd /opt/data/projects/flash-agent/backend/flash-agent-backend
# 专项
.venv/bin/python -m pytest -o addopts="" tests/test_sec007_confirmation_gate.py -v
# 全量（以 junit 统计为准，日志只看尾部摘要）
.venv/bin/python -m pytest -o addopts="" --junitxml=/tmp/full.xml > /tmp/full.log 2>&1
tail -3 /tmp/full.log
# 契约
.venv/bin/python scripts/export_openapi.py \
  --output ../../docs/contracts/openapi.json --repo-output docs/contracts/openapi.json
cmp ../../docs/contracts/openapi.json docs/contracts/openapi.json && echo BYTE_IDENTICAL
```

## 关键断言（效果级，不是状态断言）

- 无凭据 `POST /secrets/{id}/rotate` → 403 `CONFIRMATION_REQUIRED`，随后 `:reveal` 仍是**旧值**；
- 有凭据 → 200，`:reveal` 是**新值**；同一凭据重放 → 409 `CONFIRMATION_ALREADY_USED` 且值不变；
- 确认「换成 A」后执行「换成 B」 → 403 `CONFIRMATION_INTENT_MISMATCH`，值不变；
- `DELETE /secrets/{id}` 无凭据 → 403 且密钥仍在列表；有凭据 → 204 且 `:reveal` 404；
- `recreate` 无凭据 → 403 且 `fa_operations` 行数 0；有凭据 → 201 且恰好 1 行；
- `restart` 无凭据 → 201（闸门范围精确，不误拦）；
- 审计 `GET /audit-events?action=secret.rotate` 的 `detail.confirmation.confirmed_by` 非空，
  与 `confirmation.confirm` 事件的 actor 一致；第二个管理员审批时该值 = 审批人 id。
