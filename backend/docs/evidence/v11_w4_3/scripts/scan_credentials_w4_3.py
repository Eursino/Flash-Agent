"""W4-3 凭据零泄漏扫描（真实口令值扫描，不是正则猜测）。

- 口令来源：secret/pg.env（只在本进程内存里使用，不回显）
- 扫描范围：本卡改动的全部受跟踪文件 + 新文件 + 证据目录 + 探针输出
- 判据：命中任一真实口令值 = 泄漏；另扫描 ``postgresql+psycopg://user:pass@`` 形式的明文 DSN
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

def _repo_root(start: Path) -> Path:
    for candidate in [start, *start.parents]:
        if (candidate / ".git").exists() or (candidate / "deploy" / "docker-compose.yml").is_file():
            return candidate
    raise SystemExit(f"无法定位仓库根目录（从 {start} 向上未找到 deploy/docker-compose.yml）")


WT = _repo_root(Path(__file__).resolve())
SECRET = Path("/opt/data/projects/flash-agent/secret/pg.env")
OUT = WT / "docs" / "evidence" / "v11_w4_3" / "leak_scan_w4_3.json"

values = []
for line in SECRET.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, _, value = line.partition("=")
    value = value.strip().strip('"').strip("'")
    if key.endswith(("PASSWORD", "SECRET", "TOKEN")) and len(value) >= 8:
        values.append((key, value))

changed = subprocess.run(
    ["git", "-C", str(WT), "status", "--porcelain"],
    capture_output=True,
    text=True,
    check=True,
).stdout.splitlines()
paths = []
for entry in changed:
    path = entry[3:].strip().strip('"')
    candidate = WT / path
    if candidate.is_dir():
        paths.extend(p for p in candidate.rglob("*") if p.is_file())
    elif candidate.is_file():
        paths.append(candidate)
paths.extend(p for p in (WT / "var").rglob("*") if p.is_file())

# 只扫文本文件，跳过二进制/大文件
hits = []
scanned = 0
for path in paths:
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            continue
        text = path.read_text(encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, OSError):
        continue
    scanned += 1
    for key, value in values:
        if value in text:
            hits.append({"file": str(path.relative_to(WT)), "secret_key": key, "kind": "raw_value"})

dsn_plain = re.compile(r"postgresql\+psycopg://[^\s:@/]+:(?!<|\*|\$|\{)[^\s@]{8,}@")
for path in paths:
    try:
        if path.suffix in {".xml", ".dump"} or path.name == Path(__file__).name:
            continue  # 扫描器自身的正则样例不算泄漏
        text = path.read_text(encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, OSError):
        continue
    for match in dsn_plain.finditer(text):
        snippet = match.group(0)
        # 占位符（<password>/***/${VAR}/placeholder）不算泄漏
        if any(token in snippet for token in ("<", "*", "$", "placeholder", "***")):
            continue
        hits.append(
            {"file": str(path.relative_to(WT)), "kind": "plaintext_dsn", "snippet": snippet[:40]}
        )

result = {
    "secret_keys_checked": [key for key, _ in values],
    "files_scanned": scanned,
    "hits": hits,
    "ok": not hits,
}
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps(result, ensure_ascii=False, indent=2))
sys.exit(0 if not hits else 1)
