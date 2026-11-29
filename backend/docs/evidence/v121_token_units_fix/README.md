# 证据包：v1.2.1 TOKEN-UNITS-FIX（t_9bd98757）

修复 `t_1e241507` 审查（`docs/code_review_report_v121_token_units_be_r1.md`）的 2 MAJOR + 5 MINOR。

- **基线**：`9f76b16`（`v1.2.1/token-units-env` HEAD）—— 用独立 detached worktree 跑探针，未改基线树
- **修复**：`83b0db0`（`v1.2.1/token-units-fix`）
- **数据库**：测试服务器真实 PostgreSQL（`FA_TEST_PG_URL`，每用例独立 `t_<hex>` schema）
- **解释器**：主仓 `.venv`（Python 3.13），`PYTHONPATH=<worktree>`

## 文件索引

| 文件 | 内容 | 结论 |
|---|---|---|
| `baseline_9f76b16_http_probe.log` | 3 输入 × 3 写接口（基线） | **9 次 500**（`INTERNAL_ERROR`） |
| `fix_83b0db0_http_probe.log` | 同上（修复） | **0 次 500**（草稿 201 / Preset 400） |
| `baseline_9f76b16_dotenv.log` | `.env` 可见性（基线） | providers 看不到 `.env`（393216 ≠ 524288），改 `.env` 无效 |
| `fix_83b0db0_dotenv.log` | 同上（修复） | `.env` 生效，改完**下一请求**即变（524288 → 1048576），真 env 仍优先 |
| `baseline_9f76b16_compose_env.log` | compose 渲染（基线） | console/runtime/node **都没有**两个键 |
| `fix_83b0db0_compose_env.log` | compose 渲染（修复） | 三服务都拿到 `${FA_CONFIG_MAX_*}`（默认 1048576/393216；`.env` 改值即跟随） |
| `targeted_regression.log` | 定向回归（新 48 + 既有 70 用例） | **118 passed** |
| `postgres_matrix.log` / `postgres_matrix.xml` | 全量 PG 矩阵 | 见文件末尾统计（0 failed） |
| `mutation_m1.log` / `mutation_m2.log` / `mutation_m6.log` | 变异承重 | m1 6F / m2 3F / m6 1F（审查报告里 m2、m6 曾存活） |
| `credential_scan.log` | 凭据真实值扫描（改动面 + 本目录） | `needles=5 real_value_hits=0` |
| `scripts/probe_http_matrix.py` | M-1 探针（同一份跑两棵树，不断言） | — |
| `scripts/probe_dotenv_visibility.py` | M-2(a) 探针（`Settings` vs providers） | — |
| `scripts/probe_compose_env.py` | M-2(b) 探针（PyYAML 解析 + `${VAR:-default}` 等价渲染） | — |

## 说明

- 本机**没有** `docker compose`（docker 无 compose 子命令、镜像也拉不到），因此 compose 侧证据是
  「PyYAML 解析 + compose 插值口径的等价渲染」，**不声称跑过 `docker compose config`**。
  真实容器行为由 compose 规范保证（环境变量在容器创建时注入 ⇒ 改 `.env` 需 `up -d` 重建）。
- `.env` 现读的缓存键是 `(mtime_ns, size, inode)`：同一秒内改成**同长度**的值在极少数文件系统上
  可能命中缓存（生产关注度低：运维改 `.env` 通常伴随重启/重建），文档写明按形态的生效时效。
