"""W4-3b 并发探针：两子进程同库同 fresh schema 同时启动迁移脚本。

用法: with_pg.sh <venv-python> w4_3b_probe_concurrent.py <worktree> <script-rel-path> [label]

输出（JSON）：两次 exit code、关键标记计数、alembic_version、表数、错误签名计数。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

#: 证据脱敏：任何 ``scheme://user:pass@host`` 形态的口令都替换成 ``***``
#: （基线脚本的 configparser 报错会把原始 URL 打进 stderr，见 README §3）。
CREDENTIAL_RE = re.compile(r"(://[^:/@\s]+:)[^@\s]*@")


def _redact(text_: str) -> str:
    return CREDENTIAL_RE.sub(r"\1***@", text_)


def main() -> int:
    worktree, script_rel = sys.argv[1], sys.argv[2]
    label = sys.argv[3] if len(sys.argv) > 3 else "run"
    venv_python = sys.executable
    base = os.environ["FA_TEST_PG_URL"]
    schema = "t_w43b" + uuid.uuid4().hex[:10]
    admin = create_engine(base, poolclass=NullPool, future=True)
    with admin.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')

    db_url = (
        make_url(base)
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False)
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(
        {
            "PYTHONPATH": worktree,
            "FA_ALLOW_INSECURE_PG": "1",
            "FA_DATABASE_URL": db_url,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    argv = [
        venv_python,
        os.path.join(worktree, script_rel),
        "--database-url",
        db_url,
        "--admin-username",
        "admin",
        "--admin-password",
        "Probe-Passw0rd!" + uuid.uuid4().hex[:8],
    ]
    started = time.time()
    procs = [
        subprocess.Popen(argv, cwd=worktree, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(2)
    ]
    outs = [proc.communicate(timeout=900) for proc in procs]
    elapsed = round(time.time() - started, 2)

    markers = [
        "[migrate] 已取得迁移锁",
        "[migrate] 已释放迁移锁",
        "[migrate] 执行 alembic upgrade",
        "跳过 upgrade",
        "迁移完成：",
        "already exists",
        "DuplicateTable",
        "UndefinedTable",
        "invalid interpolation syntax",
        "Traceback",
        "MIGRATION_ERROR",
        "ERROR",
    ]
    result: dict[str, object] = {
        "label": label,
        "schema": schema,
        "script": script_rel,
        "elapsed_s": elapsed,
        "exit_codes": [proc.returncode for proc in procs],
        "markers": {},
        "stderr_tail": [],
        "stdout_tail": [],
    }
    combined = [_redact(f"{out}\n{err}") for out, err in outs]
    for marker in markers:
        result["markers"][marker] = sum(text_.count(marker) for text_ in combined)
    for index, (out, err) in enumerate(outs):
        stdout_lines = _redact(out).strip().splitlines()[-8:] if out.strip() else ["<empty>"]
        result["stdout_tail"].append(f"[p{index}] " + " | ".join(stdout_lines))
        result["stderr_tail"].append(
            f"[p{index}] " + (_redact(err).strip()[-1200:] if err.strip() else "<empty>")
        )

    with admin.connect() as conn:
        tables = conn.execute(
            text(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = :s AND table_name LIKE 'fa_%'"
            ),
            {"s": schema},
        ).scalar_one()
        try:
            version_rows = conn.execute(
                text(f'SELECT version_num FROM "{schema}".alembic_version')
            ).all()
            version_values: object = [row[0] for row in version_rows]
        except Exception as exc:  # noqa: BLE001 - 基线可能一张表都没建（正是证伪点）
            version_values = f"<missing: {type(exc).__name__}>"
        try:
            roles = conn.execute(text(f'SELECT count(*) FROM "{schema}".fa_roles')).scalar_one()
            admins = conn.execute(
                text(f'SELECT count(*) FROM "{schema}".fa_users WHERE username = \'admin\'')
            ).scalar_one()
        except Exception as exc:  # noqa: BLE001
            roles = admins = f"<missing: {type(exc).__name__}>"
    result.update(
        {
            "fa_tables": int(tables),
            "alembic_version": version_values,
            "fa_roles": roles,
            "admin_rows": admins,
        }
    )
    with admin.begin() as conn:
        conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    admin.dispose()

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
