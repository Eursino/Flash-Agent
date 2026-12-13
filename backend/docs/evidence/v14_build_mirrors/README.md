# v1.4.0 构建加速镜像参数化证据

## 交付范围

- 实现提交：`6f139bc`（`deploy/Dockerfile.console`、`Dockerfile.runtime`、`Dockerfile.node`、`docker-compose.yml`）。
- 6 类构建源全部参数化并默认国内加速：Python 基础镜像、Debian apt、PGDG key、PGDG apt 仓库、pip 索引、compose PG 镜像。
- 保留 `PG_MAJOR=16`；compose 新增 `FA_*` 环境变量覆盖入口，与 Dockerfile ARG 同源。
- 同步部署文档：`docs/deployment/01_prerequisites.md` §5、`02_console.md`、`README.md`、`10_security_checklist.md`。

## 镜像站选择（实测）

| 用途 | 采用 | 结果 |
|---|---|---|
| Python / pgvector 镜像 | `dockerproxy.net` | manifest、amd64 manifest、config blob 均 HTTP 200 |
| Debian apt | `mirrors.aliyun.com` | `debian` / `debian-security` Release 均 HTTP 200 |
| PGDG | `mirrors.cloud.tencent.com/postgresql/repos/apt` | key、InRelease、Packages.gz 均 HTTP 200 |
| pip | `mirrors.aliyun.com/pypi/simple` | 索引根与 `/simple/pip/` 均 HTTP 200 |

未采用候选：

- TUNA PGDG：`/postgresql/repos/apt/` 下 key 与 `trixie-pgdg/InRelease` 均 HTTP 404。
- DaoCloud：manifest 与 token 可达，但 config blob 跳转后 HTTP 403。
- 其他 registry 候选仅完成 manifest 挑战/可达性探测，未选用。

原始记录见 `candidate_probe.tsv`、`daocloud_probe.tsv`；最终默认值实测见 `reachability.tsv`。

## 语法与覆盖验证

- `verify_build_config.py`：解析三个 Dockerfile 的全部逻辑指令，检查 ARG 默认值、`FROM ${BASE_IMAGE}`、pip `-i`、compose YAML/anchors/插值，以及国内/国际 APT sed 输出；结果 `RESULT: PASS`。
- 实际基座来源：只读解包 `dockerproxy.net/library/python:3.13-slim` 的 rootfs layer，确认 `/etc/apt/sources.list.d/debian.sources` 为 deb822 格式，内容归档为 `base_sources.deb822` / `base_sources_inspection.txt`。
- 本机 Docker 为 legacy builder，`docker build --check` 返回 `unknown flag`（exit 125）；hadolint 未安装。因此采用上述静态解析与干跑核对，未声称执行过 Docker 原生 check。
- `git diff --check` 通过。
- 凭据扫描：新增 diff 行 + 未跟踪证据文件，高置信 token/私钥模式 0 命中，真实环境变量密钥值 4 个、0 命中。

## 复跑

```bash
# 默认源可达性（只读 HTTP，不起容器）
bash docs/evidence/v14_build_mirrors/probe_reachability.sh

# ARG / compose / apt sed 静态与干跑验证
python3 docs/evidence/v14_build_mirrors/verify_build_config.py

# 凭据扫描（只读）
python3 docs/evidence/v14_build_mirrors/secret_scan.py
```

## 边界

- 本机 Docker Hub 直连不可达，且无 buildx/compose 插件；未执行完整镜像构建或 compose up。
- 完整构建与部署验证由测试服务器运维执行。证据只证明默认 URL 可达、参数化语法/覆盖逻辑正确。
