"""证伪探针（t_9bd98757 / MAJOR-2）：``.env`` 里的 token 上限对 providers 是否可见。

同一份文件在 ``before``（9f76b16）与 ``after``（修复分支）上跑；打印三件事：

1. ``Settings()`` 是否看得见 ``.env`` 的值（pydantic env_file）；
2. providers 是否看得见（``max_output_tokens()``）—— 这是**真正生效**的那个；
3. 把 ``.env`` 改成另一个值后（不重启进程）providers 是否跟着变。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from shared.protocols import providers


def _write(path: Path, value: int) -> None:
    path.write_text(f"# probe\nFA_CONFIG_MAX_OUTPUT_TOKENS={value}\n", encoding="utf-8")


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="probe-dotenv-"))
    env_file = tmp / ".env"
    _write(env_file, 524288)
    os.chdir(tmp)
    os.environ.pop("FA_CONFIG_MAX_OUTPUT_TOKENS", None)
    os.environ.pop("FA_CONFIG_MAX_INPUT_TOKENS", None)

    from console.config import Settings

    settings = Settings(database_url="postgresql+psycopg://unused:unused@localhost:5432/unused")
    seen = getattr(settings, "config_max_output_tokens", "<no such Setting field>")
    print("PROBE M2 settings.config_max_output_tokens =", seen)
    print("PROBE M2 os.environ has FA_CONFIG_MAX_OUTPUT_TOKENS =", "FA_CONFIG_MAX_OUTPUT_TOKENS" in os.environ)
    print("PROBE M2 providers.max_output_tokens() =", providers.max_output_tokens())

    _write(env_file, 1048576)  # 改 .env（不重启、不动进程环境）
    print("PROBE M2 after editing .env -> 1048576: max_output_tokens() =", providers.max_output_tokens())

    os.environ["FA_CONFIG_MAX_OUTPUT_TOKENS"] = "524288"  # 真进程环境变量
    print("PROBE M2 after real os.environ=524288: max_output_tokens() =", providers.max_output_tokens())


if __name__ == "__main__":
    main()
