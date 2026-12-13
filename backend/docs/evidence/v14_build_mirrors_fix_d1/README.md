# v1.4.1 构建加速 D1 微修证据

## 基线与范围

- 基线：`fix/v14-build-mirrors@72958b9`（delta D1 审查报告 approved=true）。
- 实现提交：`5dff7c8`（`72958b9 fix(v1.4): sync env docs and harden trusted-host fallback`）。
- 仅处理 MINOR-N1 与 INFO-N2/N3；INFO-N1 作为历史证据分类注记保留，不改写历史证据。
- 未重做六源参数化、国内默认、7 个覆盖入口、可达性与安全功能闭环。

## 修复对照

| 项 | 修复 |
|---|---|
| MINOR-N1 | `docs/deployment/07_config_secrets.md` §7 标题改为“节选”并明确未列全配置；§7.1 加入与 `deploy/.env.example:19-33` 逐字一致的构建源覆盖块。 |
| INFO-N2 | `docs/deployment/09_troubleshooting.md` §5.2 排障清单补 `PIP_TRUSTED_HOST` / `FA_PIP_TRUSTED_HOST`。 |
| INFO-N3 | 三个 Dockerfile 的 pip 行使用 `${PIP_TRUSTED_HOST:-mirrors.aliyun.com}`，显式空 build-arg 回落国内默认。 |
| INFO-N1 | 仅工程日志注记历史正则漏计 colon userinfo；hard=0 不受影响，审查员独立扫描 4 soft / 0 hard 为准。 |

## 验证结果

- `verify_fix_d1.py`：**RESULT: PASS**。
- §7.1 整个 15 行构建源块与 `.env.example` **逐字节一致**；7/7 覆盖入口齐全，标题/节选说明正确。
- 三场景干跑：**9/9 exit 0**（3 Dockerfile × domestic / international / self_hosted_http）。
- 显式空 build-arg 边界：**3/3 exit 0**；合计 **12/12 exit 0**，使用 `/usr/bin/dash` 与判别型 stub pip。
- compose 与 `72958b9` 逐字节相同；三 Dockerfile 除 pip 行外全部逻辑指令与基线相同；六类构建源参数化、国内默认、非 root、HEALTHCHECK、PG_MAJOR 等安全/功能指令零回退。
- 一致性 grep：`.env.example` 7/7、§7.1 7/7、Dockerfile fallback 3/3、排障清单 1/1。
- 凭据扫描：见 `secret_scan.txt`；真实密钥值 0 命中。新扫描器修正 colon userinfo 分类，但历史 `secret_scan_r1.py` 与历史报告不改写。
- 变更面：5 个实现/卫生文件；业务、契约、测试零改动。

## 复跑

```bash
cd backend/flash-agent-backend/.worktrees/build-mirror
/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v14_build_mirrors_fix_d1/verify_fix_d1.py
/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python \
  docs/evidence/v14_build_mirrors_fix_d1/secret_scan_d1.py
git diff --check 72958b9..HEAD
```

## 边界

- 宿主机 FlashAgent 项目容器 0；未执行完整 `docker build` / `compose up`，未连接真实模型、企微或 ERP。
- 本机无 compose 插件/standalone 二进制，compose 验证使用 YAML 解析 + 同源插值断言；pip 验证使用真实 RUN 体与 stub，不执行真实安装。
- 可达性与 R1 三场景反向控制沿用既有审查证据，本卡未改写历史目录 `v14_build_mirrors/` 或 `v14_build_mirrors_fix_r1/`。
