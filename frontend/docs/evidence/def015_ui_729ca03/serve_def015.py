"""DEF-015 浏览器 UI 实测用真实后端 HTTP 服务（127.0.0.1:8000）。

装配与 API 探针同源（assemble.py），独立 DB（console_serve.db），predecide=True：
executed/rejected/failed 各一 + 3 条 pending 供 UI 批准/拒绝演示；failed 项重试可成功。
"""
from __future__ import annotations

from assemble import assemble


def main() -> None:
    import uvicorn

    env = assemble(db_name='console_serve.db', predecide=True)
    print('READY uvicorn 127.0.0.1:8000 channels=ch-def015,ch-fail,ch-norun,ch-free,ch-offline', flush=True)
    uvicorn.run(env.app, host='127.0.0.1', port=8000, log_level='warning')


if __name__ == '__main__':
    main()
