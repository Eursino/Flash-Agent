# ARG / 环境变量覆盖矩阵

| 构建源 | Dockerfile ARG | compose 环境变量 | 国内默认值 | 国际源回退示例 | 验证 |
|---|---|---|---|---|---|
| Python 基础镜像 | `BASE_IMAGE` | `FA_BASE_IMAGE` | `dockerproxy.net/library/python:3.13-slim` | `python:3.13-slim` | 三个 Dockerfile 均为 `ARG` + `FROM ${BASE_IMAGE}`；compose 默认/覆盖插值已核对 |
| Debian apt | `APT_MIRROR` | `FA_APT_MIRROR` | `https://mirrors.aliyun.com` | `https://deb.debian.org` | 对实际基座 `debian.sources` 干跑 sed，国内/国际两种输出均正确 |
| PGDG key | `PGDG_KEY_URL` | `FA_PGDG_KEY_URL` | `https://mirrors.cloud.tencent.com/postgresql/repos/apt/ACCC4CF8.asc` | `https://www.postgresql.org/media/keys/ACCC4CF8.asc` | HTTP 200；`curl -fsSL` 下载后 `gpg --dearmor` |
| PGDG apt 仓库 | `PGDG_MIRROR` | `FA_PGDG_MIRROR` | `https://mirrors.cloud.tencent.com/postgresql/repos/apt` | `https://apt.postgresql.org/pub/repos/apt` | InRelease 与 Packages.gz 均 HTTP 200 |
| PG 客户端大版本 | `PG_MAJOR` | `FA_PG_MAJOR` | `16` | `17`（示例） | ARG 保留；安装包名仍为 `postgresql-client-${PG_MAJOR}` |
| pip 索引 | `PIP_INDEX` | `FA_PIP_INDEX` | `https://mirrors.aliyun.com/pypi/simple` | `https://pypi.org/simple` | 索引根与 `/simple/pip/` 均 HTTP 200；三个 Dockerfile 均传 `-i "${PIP_INDEX}"` |
| compose PG 镜像 | — | `FA_PG_IMAGE` | `dockerproxy.net/pgvector/pgvector:pg16` | `pgvector/pgvector:pg16` | manifest / amd64 manifest / config blob 均 HTTP 200 |

直接 `docker build` 覆盖示例（仅在有 Docker Hub 访问能力或已配 registry-mirror 的环境使用国际回退）：

```bash
docker build \
  --build-arg BASE_IMAGE=python:3.13-slim \
  --build-arg PIP_INDEX=https://pypi.org/simple \
  --build-arg APT_MIRROR=https://deb.debian.org \
  --build-arg PGDG_MIRROR=https://apt.postgresql.org/pub/repos/apt \
  --build-arg PGDG_KEY_URL=https://www.postgresql.org/media/keys/ACCC4CF8.asc \
  -f deploy/Dockerfile.console -t flash-agent-console:test .
```

compose 覆盖示例：

```bash
FA_BASE_IMAGE=python:3.13-slim \
FA_PIP_INDEX=https://pypi.org/simple \
FA_APT_MIRROR=https://deb.debian.org \
FA_PGDG_MIRROR=https://apt.postgresql.org/pub/repos/apt \
FA_PGDG_KEY_URL=https://www.postgresql.org/media/keys/ACCC4CF8.asc \
FA_PG_IMAGE=pgvector/pgvector:pg16 \
docker compose build
```
