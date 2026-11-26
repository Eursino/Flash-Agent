"""生成「修复版减去 advisory lock」的变异脚本（仅用于证伪：并发用例必须变红）。"""

from __future__ import annotations

import sys
from pathlib import Path

LOCK_BLOCK = """            connection.execute(
                text("SELECT pg_advisory_lock(CAST(:key AS bigint))"),
                {"key": MIGRATION_LOCK_KEY},
            )"""
MUTATION = """            connection.execute(text("SELECT 1"))  # MUTATION：故意去掉 advisory lock"""

CLAIM = 'print(f"[migrate] 已取得迁移锁 pg_advisory_lock({MIGRATION_LOCK_KEY})（会话级，独立连接）")'
CLAIM_MUT = 'print("[migrate] MUTATION 未加锁（证伪对照）")'


def main() -> int:
    src_path = Path(sys.argv[1])
    dst_path = Path(sys.argv[2])
    source = src_path.read_text(encoding="utf-8")
    if LOCK_BLOCK not in source or CLAIM not in source:
        raise SystemExit("变异点未找到：脚本结构与预期不符")
    mutated = source.replace(LOCK_BLOCK, MUTATION).replace(CLAIM, CLAIM_MUT)
    dst_path.write_text(mutated, encoding="utf-8")
    print("written:", dst_path, "bytes:", len(mutated))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
