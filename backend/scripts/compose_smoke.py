"""容器内冒烟脚本：在 compose 网络里验证 Console + Mock LLM 的完整链路。

用法（宿主机）：
  docker run --rm --network flash-agent_default \
      -v "$PWD/scripts/compose_smoke.py:/smoke.py:ro" \
      flash-agent-console python /smoke.py
"""

from __future__ import annotations

import json
import sys

import httpx

CONSOLE = "http://console:8000"
MOCK = "http://mock-llm:8090"
ORIGIN = "http://localhost:5173"


def main() -> int:
    results: dict[str, object] = {}
    with httpx.Client(timeout=10) as client:
        results["console_health"] = client.get(f"{CONSOLE}/health").json()
        ready = client.get(f"{CONSOLE}/ready")
        results["console_ready"] = ready.json()

        login = client.post(
            f"{CONSOLE}/api/v1/auth/login",
            json={"username": "admin", "password": "AdminPassw0rd!2026"},
            headers={"Origin": ORIGIN},
        )
        results["login_status"] = login.status_code
        csrf = login.json()["data"]["csrf_token"]
        headers = {"X-CSRF-Token": csrf, "Origin": ORIGIN}

        me = client.get(f"{CONSOLE}/api/v1/auth/me")
        results["me"] = {"status": me.status_code, "roles": me.json()["data"]["roles"]}

        backup = client.post(f"{CONSOLE}/api/v1/backups", headers=headers)
        results["backup"] = {"status": backup.status_code,
                             "state": backup.json()["data"]["status"]}

        mock_health = client.get(f"{MOCK}/health").json()
        results["mock_llm_health"] = mock_health

        chat = client.post(
            f"{MOCK}/v1/chat/completions",
            json={"model": "mock-small", "messages": [{"role": "user", "content": "你好"}],
                  "stream": False},
        )
        results["mock_chat"] = {
            "status": chat.status_code,
            "content": chat.json()["choices"][0]["message"]["content"][:32],
        }

        # 流式
        chunks = 0
        with client.stream(
            "POST",
            f"{MOCK}/v1/chat/completions",
            json={"model": "mock-small", "stream": True,
                  "messages": [{"role": "user", "content": "流式"}]},
        ) as response:
            for line in response.iter_lines():
                if line.startswith("data:"):
                    chunks += 1
        results["mock_stream_chunks"] = chunks

    print(json.dumps(results, ensure_ascii=False, indent=2))
    ok = (
        results.get("login_status") == 200
        and results.get("me", {}).get("status") == 200
        and results.get("backup", {}).get("status") == 201
        and results.get("mock_chat", {}).get("status") == 200
        and results.get("mock_stream_chunks", 0) > 1
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
