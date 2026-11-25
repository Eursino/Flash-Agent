"""探针：preflight 体检是否在 WAL 模式源库上创建 -wal/-shm（MINOR-2）。

用法：python probe_minor2_sidecars.py <migrate_sqlite_to_pg.py 路径> <输出 json>
基线（564a14b，``mode=ro``）与修复后（``mode=ro&immutable=1``）各跑一次对比。
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
from pathlib import Path


def load_tool(path: Path):
    spec = importlib.util.spec_from_file_location("mig_probe", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main() -> int:
    tool_path = Path(sys.argv[1]).resolve()
    out_path = Path(sys.argv[2]).resolve()
    tool = load_tool(tool_path)

    workdir = Path(tempfile.mkdtemp(prefix="minor2_"))
    db = workdir / "console.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE fa_users (id text PRIMARY KEY)")
        connection.execute("INSERT INTO fa_users (id) VALUES ('u-1')")
        connection.commit()
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
    finally:
        connection.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db}{suffix}")
        if sidecar.exists():
            sidecar.unlink()

    result: dict[str, object] = {
        "tool": str(tool_path),
        "sidecars_before": {
            suffix: Path(f"{db}{suffix}").exists() for suffix in ("-wal", "-shm")
        },
    }
    try:
        report = tool.verify_sqlite_source(db)
        result["integrity"] = report.get("integrity")
        result["read_mode"] = report.get("read_mode")
        result["error"] = None
    except Exception as exc:  # noqa: BLE001 - 探针只记录现象
        result["error"] = f"{type(exc).__name__}: {exc}"
    result["sidecars_after"] = {
        suffix: {
            "exists": Path(f"{db}{suffix}").exists(),
            "bytes": Path(f"{db}{suffix}").stat().st_size
            if Path(f"{db}{suffix}").is_file()
            else None,
        }
        for suffix in ("-wal", "-shm")
    }
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
