# FA-03 等价 L4 证据包

任务 `t_7a48ff3f`；分支 `v1.4/fa03-equiv-l4`；基线 `d985719`。

## 关键证据

| 文件 | 内容 |
|---|---|
| `t02_t03_probe.json` | 企微 vs 等价 L4 首轮脱敏对照、Profile/预算/工具一致性、T03 零工具数据面 |
| `t02_t03_probe.log` | 独立探针实跑日志（1 passed） |
| `fa02_replay_after_fa03.json` | FA-03 HEAD 重放 FA-02 等价 harness 的脱敏结果 |
| `fa02_harness_compare.log` | 与 FA-04 合入前归档比较：request diff 0、result diff 6 |
| `fa02_replay_attribution.md` | 6 处 result diff 逐字段归因（全部为 FA-04 合法变更） |
| `focused_regression_final.log` | FA-03 + FA-01/02/04 + Console/控制面/预置/策略聚焦回归（214 passed） |
| `contract_guards.log` | OpenAPI 契约护栏（6 passed） |
| `openapi_md5.txt` / `openapi_sha256.txt` | 四份契约副本哈希 |
| `frontend_typecheck.log` | 前端 `vue-tsc --noEmit` |
| `frontend_contract_tests.log` | 前端契约/对齐测试（52 passed） |
| `postgres_matrix.xml` / `postgres_matrix.log` | HEAD `45172ed` 全量 PG 矩阵原始 JUnit 与日志（2854 passed / 0 failed / 8 skipped） |
| `postgres_matrix_summary.json` | JUnit 权威计数与 skip 原因 |
| `postgres_matrix_attempt1.*` / `postgres_matrix_summary_attempt1.json` | 首轮矩阵原始证据（唯一失败为探针 sys.path 引导，已修复） |
| `matrix_failure_fix.log` / `matrix_failure_fix.xml` | 修复后静态护栏 + T02/T03 探针定向复验（2 passed） |
| `credential_scan.json` | 真实 PASSWORD 值只读扫描（2093 文件 / 3 值 / 0 命中） |
| `static_check.py` / `static_check.log` | Python 编译与行宽检查（15 文件 / 0 超长） |

## 复跑

```bash
WT=/opt/data/projects/flash-agent/backend/flash-agent-backend/.worktrees/v14-fa03
PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
cd "$WT"

FA03_OUT="${TMPDIR:-/tmp}/fa03_t02_t03_probe.json" \
  PYTHONPATH=$PWD $PY -m pytest -o addopts="" -q scripts/probes/fa03_equivalence_probe.py

FA02_OUT="${TMPDIR:-/tmp}/fa02_fa03_replay.json" \
  PYTHONPATH=$PWD $PY -m pytest -o addopts="" -q scripts/probes/fa02_equivalence_probe.py
$PY scripts/probes/fa02_compare_equivalence.py \
  /opt/data/projects/flash-agent/backend/flash-agent-backend/docs/evidence/v14_fa02_fix_r2/replay_after.json \
  "${TMPDIR:-/tmp}/fa02_fa03_replay.json"
# 比较器预期 exit=1：request_diff_count=0，result_diff_count=6；逐项理由见 fa02_replay_attribution.md。

set -a; . /opt/data/projects/flash-agent/secret/pg.env; set +a
export FA_TEST_PG_URL="postgresql+psycopg://${PG_OWNER_USER}:${PG_OWNER_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}?sslmode=disable"
export FA_TEST_DB_DIALECT=postgres
PYTHONPATH=$PWD $PY -m pytest -o addopts="" -q \
  tests/test_fa03_integration.py tests/test_fa03_console.py tests/test_fa03_runtime.py \
  tests/test_conversation_builder.py tests/baseline_v14 tests/test_fa02_fix_r1.py \
  tests/test_fr013_test_center.py tests/test_operation_jobs.py tests/test_ui12_runner_policy.py \
  tests/test_test_cases_reports.py tests/test_control_protocol.py

PYTHON=$PY JUNIT_DIR="$PWD/docs/evidence/v14_fa03_equiv_l4" \
  scripts/test_matrix.sh postgres -q -p no:cacheprovider
$PY docs/evidence/v14_fa03_equiv_l4/collect_summary.py
$PY scripts/probes/fa02_scan_credentials.py --root $PWD \
  --scan runtime console shared tests scripts docs
```

### T02/T03 重放比较口径

- 重放产物必须写库外 scratch；`docs/evidence/v14_fa03_equiv_l4/t02_t03_probe.json` 是归档证据，不得被复跑改写。
- `profile.wecom.sha256` 与 `profile.equivalent.prompt_hash` 含 system prompt 自述行的 loopback Provider 端口，每次启动进程会变化；比较时仅排除这两个叶子，其余字段按排序后的规范 JSON 逐字节比较。

```bash
$PY scripts/probes/fa03_compare_probe.py \
  docs/evidence/v14_fa03_equiv_l4/t02_t03_probe.json \
  "${TMPDIR:-/tmp}/fa03_t02_t03_probe.json"
# exit=0 且 equal=true：除上述两个易变叶子外，规范 JSON 字节一致。
```

## 安全边界

- 仅使用进程内 loopback Provider/ERP 替身；无真实外部连接。
- 等价 L4 只读请求提供的合成历史，生产 Session 字节不变。
- 工具执行全部 replay/mock，业务工具调用 0。
- 逐轮证据不含消息正文、凭据或真实 call id；动态合同号与端口已归一化。
