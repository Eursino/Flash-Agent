"""W4-3 文档/compose 静态验证探针（不依赖 docker/compose 二进制）。

做四件事：
1. PyYAML 解析 deploy/docker-compose.yml（strict：重复 key 报错）+ 手写插值子集
   （${VAR} / ${VAR:-default} / ${VAR:?msg}），证明**不设任何变量**时 compose 会在
   必填项上失败、设置后能解析出合法 PG DSN 与 postgres 服务拓扑；
2. 检查 compose 里引用的宿主相对路径都存在（deploy/postgres/initdb、docker-tls）；
3. 检查文档中出现的关键脚本/flag 在仓库里真实存在；
4. 扫描 docs/deployment + README + deploy 是否仍有「SQLite 默认部署」表述。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

def _repo_root(start: Path) -> Path:
    for candidate in [start, *start.parents]:
        if (candidate / ".git").exists() or (candidate / "deploy" / "docker-compose.yml").is_file():
            return candidate
    raise SystemExit(f"无法定位仓库根目录（从 {start} 向上未找到 deploy/docker-compose.yml）")


WT = _repo_root(Path(__file__).resolve())
issues: list[str] = []
report: dict[str, object] = {}


# ---------------- 1) YAML + 插值 ----------------
class StrictLoader(yaml.SafeLoader):
    """SafeLoader + 重复 key 报错 + 支持 ``<<`` merge（compose 的 x-* 锚点）。"""

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key: {key}", key_node.start_mark
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    StrictLoader.construct_mapping,
)

compose_path = WT / "deploy" / "docker-compose.yml"
raw = compose_path.read_text(encoding="utf-8")
compose = yaml.load(raw, Loader=StrictLoader)

VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?])([^}]*))?\}")


def interpolate(text: str, env: dict[str, str]) -> str:
    def repl(m: re.Match[str]) -> str:
        name, op, arg = m.group(1), m.group(2), m.group(3)
        if op == ":-":
            return env.get(name) or (arg or "")
        if op == ":?":
            value = env.get(name)
            if not value:
                raise KeyError(f"{name}: {arg}")
            return value
        return env.get(name, "")

    return VAR.sub(repl, text)


# 不设任何变量：逐个 ${VAR:?…} 都必须报错（不是只报第一个）
try:
    from sqlalchemy.engine import make_url
except Exception:  # pragma: no cover - 探针环境必定有 SQLAlchemy
    raise
required_vars = sorted({m.group(1) for m in VAR.finditer(json.dumps(compose)) if m.group(2) == ":?"})
missing = []
base_env = {name: "x" * 32 for name in required_vars}
for name in required_vars:
    env_one = dict(base_env)
    env_one[name] = ""  # 空值 / 缺失都必须被 :? 拦下
    try:
        interpolate(json.dumps(compose, ensure_ascii=False), env_one)
        missing.append(f"{name}: 空值未报错")
    except KeyError as exc:
        if name not in str(exc):
            missing.append(f"{name}: 报错项不匹配（{exc}）")
report["required_env_vars"] = required_vars
report["interpolate_without_env_fails_on"] = [f"{name}: 必填（${name}:?）" for name in required_vars]
if missing:
    issues.append(f"必填项未 fail-closed：{missing}")

env = {
    "FA_PG_PASSWORD": "ci-placeholder",
    "FA_MASTER_KEY": "M" * 43,
    "FA_RUNTIME_INTERNAL_TOKEN": "t" * 64,
    "FA_NODE_ACTION_TOKEN": "t" * 64,
}
resolved = interpolate(json.dumps(compose, ensure_ascii=False), env)
resolved_cfg = yaml.safe_load(resolved)
report["services"] = sorted(resolved_cfg["services"])
pg = resolved_cfg["services"]["postgres"]
console = resolved_cfg["services"]["console"]

checks = {
    "postgres service present": "postgres" in resolved_cfg["services"],
    "postgres image is pgvector/pg16": str(pg.get("image", "")).startswith("pgvector/pgvector:pg16"),
    "postgres data volume is named local volume": "postgres-data:/var/lib/postgresql/data"
    in pg.get("volumes", []),
    "postgres initdb mount present": any(
        v.endswith(":/docker-entrypoint-initdb.d:ro") for v in pg.get("volumes", [])
    ),
    "postgres not host-published": "ports" not in pg and pg.get("expose") == ["5432"],
    "postgres healthcheck pg_isready": "pg_isready" in json.dumps(pg.get("healthcheck", {})),
    "console DSN is postgresql+psycopg": console["environment"]["FA_DATABASE_URL"].startswith(
        "postgresql+psycopg://"
    ),
    "console DSN built from FA_PG_*": "postgres:5432" in console["environment"]["FA_DATABASE_URL"],
    "console has no sqlite default": "sqlite" not in json.dumps(console).lower(),
    "console depends_on postgres healthy": console["depends_on"]["postgres"]["condition"]
    == "service_healthy",
    "postgres-data declared in volumes": "postgres-data" in resolved_cfg.get("volumes", {}),
    "synchronous_commit=on pinned": "synchronous_commit=on" in json.dumps(pg.get("command", [])),
}
report["compose_checks"] = checks
issues.extend(name for name, ok in checks.items() if not ok)

# 2) 引用的宿主路径存在
for volume in pg.get("volumes", []):
    host = volume.split(":")[0]
    if host.startswith("./"):
        if not (compose_path.parent / host[2:]).exists():
            issues.append(f"compose 引用的宿主路径不存在：{host}")
report["pg_dsn_after_interpolation"] = console["environment"]["FA_DATABASE_URL"].replace(
    env["FA_PG_PASSWORD"], "***"
)

# ---------------- 3) 文档命令里的脚本/flag 真实存在 ----------------
docs = [WT / "README.md", *sorted((WT / "docs" / "deployment").glob("*.md"))]
refs = set()
flags = set()
for path in docs:
    text = path.read_text(encoding="utf-8")
    refs.update(re.findall(r"(?:python |bash |sh )((?:scripts|deploy)/[\w./-]+\.(?:py|sh|sql))", text))
    refs.update(re.findall(r"`((?:scripts|deploy)/[\w./-]+\.(?:py|sh|sql))", text))
    flags.update(re.findall(r"--(?:source|target|upgrade-source|upgrade-destination|dry-run|resume|fresh|rollback|yes|force-rollback|verify-only|no-schema|allow-empty-json|batch-size|sample-rows|report|json|fail-after|dialect|pg-url|workdir|keep)\b", text))
missing_refs = sorted(
    r
    for r in refs
    if not (WT / r).exists() and r != "scripts/xxx.py"  # 文档里的「反例占位路径」
)
report["doc_script_refs"] = sorted(refs)
report["doc_script_refs_missing"] = missing_refs
issues.extend(f"文档引用了不存在的路径：{r}" for r in missing_refs)

migrate_help = subprocess.run(
    [sys.executable, str(WT / "scripts" / "migrate_sqlite_to_pg.py"), "--help"],
    capture_output=True,
    text=True,
    check=True,
).stdout
report["migrate_tool_flags_in_help"] = sorted(
    set(re.findall(r"--[a-z][a-z-]+", migrate_help))
)
undeclared = sorted(f for f in flags if f not in migrate_help and f not in {
    "--dialect", "--pg-url", "--workdir", "--keep",
})
if undeclared:
    issues.append(f"文档里出现迁移工具不认识的 flag：{undeclared}")
report["flags_checked"] = sorted(flags)

# ---------------- 4) 「SQLite 默认部署」残留 ----------------
banned = []
for path in docs:
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line_l = line.lower()
        if re.search(r"sqlite\s*(?:是)?默认|默认\s*(?:的)?部署.*sqlite", line_l, re.I) and not re.search(
            r"退役|历史|无默认|不再有|v1\.0", line
        ):
            banned.append(f"{path.relative_to(WT)}:{lineno}: {line.strip()[:100]}")
report["sqlite_default_claims"] = banned
issues.extend(f"仍把 SQLite 当默认部署：{b}" for b in banned)

report["issues"] = issues
print(json.dumps(report, ensure_ascii=False, indent=2))
sys.exit(0 if not issues else 1)
