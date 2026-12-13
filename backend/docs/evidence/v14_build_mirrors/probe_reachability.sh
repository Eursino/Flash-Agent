#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

probe() {
  local label="$1"
  local url="$2"
  local result
  result=$(curl --silent --show-error --location \
    --connect-timeout 8 --max-time 30 \
    --output /dev/null \
    --write-out '%{http_code}\t%{time_total}\t%{size_download}\t%{content_type}\t%{url_effective}' \
    "$url")
  printf '%s\t%s\t%s\n' "$label" "$url" "$result"
}

printf 'measured_at_utc\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
printf 'label\turl\thttp_code\ttime_total_s\tsize_download\tcontent_type\teffective_url\n'
printf 'registry_python\n'
python3 "${SCRIPT_DIR}/registry_probe.py" dockerproxy.net library/python 3.13-slim
printf 'registry_pgvector\n'
python3 "${SCRIPT_DIR}/registry_probe.py" dockerproxy.net pgvector/pgvector pg16
probe apt_debian https://mirrors.aliyun.com/debian/dists/trixie/Release
probe apt_security https://mirrors.aliyun.com/debian-security/dists/trixie-security/Release
probe pgdg_key https://mirrors.cloud.tencent.com/postgresql/repos/apt/ACCC4CF8.asc
probe pgdg_inrelease https://mirrors.cloud.tencent.com/postgresql/repos/apt/dists/trixie-pgdg/InRelease
probe pgdg_packages https://mirrors.cloud.tencent.com/postgresql/repos/apt/dists/trixie-pgdg/main/binary-amd64/Packages.gz
probe pip_index_root https://mirrors.aliyun.com/pypi/simple
probe pip_index_package https://mirrors.aliyun.com/pypi/simple/pip/
