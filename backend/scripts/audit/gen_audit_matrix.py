"""生成 SEC-005 写端点 × 审计 before/after 矩阵文档。

用法::

    .venv/bin/python scripts/audit/gen_audit_matrix.py

读取 ``console/api/routes/*.py`` 的 AST（穿透本地 ``_audit`` 包装与 service 层函数），
输出 ``docs/security/audit_before_after.md``。文档是可复核产物：CI/审查时重跑即可
确认「每个写端点都接了审计、且审计带前后态」。
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ROUTES = ROOT / "console" / "api" / "routes"
SERVICE_DIRS = [ROOT / "console" / "api" / "routes", ROOT / "console" / "services",
                ROOT / "console" / "control"]
WRITE = {"post", "put", "patch", "delete"}
OUT = ROOT / "docs" / "security" / "audit_before_after.md"

HEADER = """# SEC-005：写操作审计 before/after hash 口径

> 本文由 `scripts/audit/gen_audit_matrix.py` 从源码 AST 生成（勿手改表格，改代码后重跑）。

需求：操作日志含 `actor / action / target / before hash / after hash / IP / request_id / result`。
补证轮审计结论：「字段齐全，但 `before_sha256`/`after_sha256` 多为 null」——本文定义**不再有
null 的口径**，并把每个写端点接到哪条审计、如何取前后态固定下来。

## 口径

| 场景 | `before` | `after` | 说明 |
|---|---|---|---|
| 创建 / 首次登记 / 首次签发 | `{"exists": false}`（`NO_PRIOR_VALUE`） | 资源快照 | 无旧值不是「省略」，而是显式语义快照 |
| 更新（PATCH/PUT） | 变更前快照 | 变更后快照 | 前后哈希必须不同（相同即视为没抓到变更） |
| 删除 / 注销 / 解绑 | 删除前快照 | `{"exists": false}`（`NO_POST_VALUE`） | 目标已不存在 |
| 命令（登录/登出/校验/发布/应用/对账/发现/发送/审批…） | 迁移前状态 | 迁移后状态 | 没有「资源新增/删除」，但有明确的状态迁移 |
| 失败 / 拒绝 | 决策前状态 | 拒绝后的状态与错误码 | 失败路径同样必须留痕并提交 |

- 哈希：`sha256(json.dumps(value, ensure_ascii=False, sort_keys=True))`，由
  `console/services/audit_service.py::content_hash` 统一计算。
- **敏感值永不进审计**：密钥明文/密文、设备明文凭证、会话 token 一律不落；只记元数据
  （name / key_version / credential_id / fingerprint）。
- 失败路径（`ApiError` 抛出前）的审计必须显式 `db.commit()`，否则依赖层 rollback 会把它丢掉。
- 新加写端点要求：至少一条 `record_audit(...)`，且显式给 `before=`/`after=`
  （`tests/test_sec005_audit_before_after.py::test_no_record_audit_site_omits_before_after`
  会在漏项时失败）。

## 逐端点矩阵

| 方法 | 端点 | 处理函数 | 审计 action | before | after |
|---|---|---|---|---|---|
"""


def _load_functions() -> dict[str, list[dict]]:
    funcs: dict[str, list[dict]] = {}
    for directory in SERVICE_DIRS:
        for path in sorted(directory.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    funcs.setdefault(node.name, []).append({"module": path.name, "node": node})
    return funcs


def _router_prefix(tree: ast.Module) -> str:
    for node in ast.walk(tree):
        call = node if isinstance(node, ast.Call) else (
            node.value if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) else None
        )
        if call is None:
            continue
        name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
        if name != "APIRouter":
            continue
        for kw in call.keywords:
            if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                return str(kw.value.value)
    return ""


def _audits(fn: dict, funcs: dict[str, list[dict]], seen: set[str] | None = None) -> list[dict]:
    seen = seen if seen is not None else set()
    key = f"{fn['module']}:{fn['node'].name}:{fn['node'].lineno}"
    if key in seen:
        return []
    seen.add(key)
    found: list[dict] = []
    calls = [node for node in ast.walk(fn["node"]) if isinstance(node, ast.Call)]
    for call in calls:
        name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
        if name == "record_audit":
            action = None
            for kw in call.keywords:
                if kw.arg == "action" and isinstance(kw.value, ast.Constant):
                    action = str(kw.value.value)
            found.append(
                {
                    "action": action,
                    "before": any(kw.arg == "before" for kw in call.keywords),
                    "after": any(kw.arg == "after" for kw in call.keywords),
                }
            )
            continue
        if name in {None, "wraps"}:
            continue
        for target in funcs.get(name, []):
            found.extend(_audits(target, funcs, seen))
    return found


def main() -> None:
    funcs = _load_functions()
    rows: list[str] = []
    for path in sorted(ROUTES.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        prefix = _router_prefix(tree)
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            route = None
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call):
                    attr = getattr(dec.func, "attr", None)
                    if attr in WRITE:
                        sub = dec.args[0].value if dec.args and isinstance(
                            dec.args[0], ast.Constant) else ""
                        route = (attr.upper(), str(sub))
            if route is None:
                continue
            audits = _audits({"module": path.name, "node": node}, funcs)
            actions = sorted({a["action"] or "（动态，见 _audit 调用）" for a in audits})
            before = "✓" if audits and all(a["before"] for a in audits) else "✗"
            after = "✓" if audits and all(a["after"] for a in audits) else "✗"
            if not audits:
                actions = ["**未接审计**"]
                before = after = "✗"
            rows.append(
                f"| {route[0]} | `{prefix + route[1]}` | `{node.name}` | "
                f"{'<br>'.join(actions)} | {before} | {after} |"
            )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(HEADER + "\n".join(rows) + f"\n\n共 {len(rows)} 个写端点。\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(rows)} write endpoints)")


if __name__ == "__main__":
    main()
