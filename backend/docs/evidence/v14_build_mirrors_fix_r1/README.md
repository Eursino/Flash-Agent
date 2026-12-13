# v1.4.0 构建加速 R1 微修证据

## 基线与范围

- 基线：`fix/v14-build-mirrors@fb75352`（审查报告 `docs/code_review_report_build_mirrors_r1.md`，approved=true）。
- 实现提交：`b7f4f6e`（`fix(v1.4): clear build mirror review minors`）。
- 仅处理 3 MINOR + INFO-2/3；六类构建源参数化、国内默认、可达性与回退干跑结论沿用 R1 证据，不回退。

## 修复对照

| 项 | 修复 |
|---|---|
| MINOR-1 | 仓库根 `README.md:92` 改为 `dockerproxy.net/pgvector/pgvector:pg16`，并标注 `FA_PG_IMAGE` 可覆盖。 |
| MINOR-2 | `deploy/.env.example` 的 PG 镜像注释/示例同步国内默认；新增 7 个注释型覆盖入口：`FA_BASE_IMAGE`、`FA_PIP_INDEX`、`FA_PIP_TRUSTED_HOST`、`FA_APT_MIRROR`、`FA_PGDG_MIRROR`、`FA_PGDG_KEY_URL`、`FA_PG_MAJOR`。 |
| MINOR-3 | 三个 Dockerfile 新增 `ARG PIP_TRUSTED_HOST=mirrors.aliyun.com`，pip 行改为 `--trusted-host "${PIP_TRUSTED_HOST}"`；compose 新增 `PIP_TRUSTED_HOST: ${FA_PIP_TRUSTED_HOST:-mirrors.aliyun.com}`。 |
| INFO-2 | `docs/deployment/01_prerequisites.md:85` 上游名统一为 dockerproxy 路径；同节 trusted-host 说明同步参数化。 |
| INFO-3 | `docs/evidence/v14_build_mirrors/daocloud_probe.tsv` 两处过期 `X-Amz-*` query 脱敏为 `X-Amz-*=<redacted>`，HTTP 状态与 digest 记录保持不变。 |

## 验证结果

- `verify_fix_r1.py`：**RESULT: PASS**。
- trusted-host 三场景干跑：**9/9 exit 0**（3 Dockerfile × domestic / international / self_hosted_http）。
  - domestic：`https://mirrors.aliyun.com/pypi/simple` + `mirrors.aliyun.com`
  - international：`https://pypi.org/simple` + `mirrors.aliyun.com`（HTTPS 默认不受影响）
  - self_hosted_http：`http://pypi.internal.example/simple` + `pypi.internal.example`
- compose：YAML/anchors 解析通过；默认值与三场景 `FA_PIP_INDEX` / `FA_PIP_TRUSTED_HOST` 插值逐值一致。
- 安全不回退：三个 Dockerfile 的 `USER` / `HEALTHCHECK` / `EXPOSE` / `CMD` / `PG_MAJOR` / entrypoint 相关指令与 `fb75352` 快照完全相同。
- 一致性 grep：README/.env.example/compose 三处 PG 国内默认各 1 命中；`.env.example` 7 个覆盖入口齐全；三 Dockerfile ARG 与变量引用各 3 命中；旧硬编码 trusted-host 0 命中；过期预签名 query 0 命中。
- 变更面：8 个实现/卫生文件，无业务、契约、测试改动。
- 凭据扫描：见 `secret_scan.txt`，真实密钥值 0 命中。

## 复跑

```bash
cd backend/flash-agent-backend/.worktrees/build-mirror
/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v14_build_mirrors_fix_r1/verify_fix_r1.py
/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v14_build_mirrors_fix_r1/secret_scan_r1.py
git diff --check fb75352..HEAD
```

## 边界

- 宿主机项目容器 0；未执行完整 `docker build` / `compose up`，未连接真实模型、企微或 ERP。
- 本机无 compose 插件/standalone 二进制，compose 验证使用 YAML 解析 + 与 Dockerfile 同源的插值干跑。
- 默认站点可达性引用 R1 审查报告与 `docs/evidence/v14_build_mirrors/reachability.tsv`；trusted-host 参数化不改变 HTTPS 国内/国际默认。
- 旧目录 `v14_build_mirrors/` 保留 `fb75352` 的历史证据；其 `verify_build_config.py` 是基线快照脚本。R1 当前树复跑以本目录 `verify_fix_r1.py` 为准。
