"""守卫：生成任务用例只跨「造单 → 登记 → 派发 → 订阅」主接缝断言（票 #39 / #112 升级）。

用 AST 找**真实调用 / 属性访问 / 下标**，不做纯文本 grep：
- 禁止调用内部零件（`JobRuntime` / `_finalize` / `_apply_event` / `_snapshot_event` 等）；
- 禁止访问进程内运行时登记表与保活集合（`_RUNTIMES` / `_TASKS`）：票 #112 已由
  `conftest.py` 统一 autouse `jobs.reset_for_tests()` 接管清理，空状态请改用
  公开句柄 `jobs.in_flight() == []`。
"""

from __future__ import annotations

import ast
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent

# 内部零件名：测试里出现这些**调用**，就是把断言架在了内部实现上。
_FORBIDDEN_CALLS = frozenset(
    {
        "JobRuntime",
        "_finalize",
        "_apply_event",
        "_snapshot_event",
        "_db_snapshot_event",
        "_write_document",
        "_write_chat_turn",
        "_draft",
    }
)

# 进程内运行时登记表与保活集合：任何属性访问或下标都算穿透内部实现（票 #112 升级）。
_FORBIDDEN_REGISTRIES = frozenset({"_RUNTIMES", "_TASKS"})


def _called_name(node: ast.AST) -> str | None:
    """取调用目标的末级名字（`js._apply_event` → `_apply_event`）。"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _violations(path: Path) -> list[str]:
    """扫一份测试文件，返回所有内部摆位与登记表穿透的行号与说明。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _called_name(node.func)
            if name in _FORBIDDEN_CALLS:
                found.append(f"{path.name}:{node.lineno} 直调内部零件 {name}(")
        elif isinstance(node, ast.Subscript):
            name = _called_name(node.value)
            if name in _FORBIDDEN_REGISTRIES:
                found.append(f"{path.name}:{node.lineno} 探内部登记表 {name}[...]")
        elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_REGISTRIES:
            found.append(f"{path.name}:{node.lineno} 访问内部登记表 .{node.attr}")
    return found


def test_job_tests_assert_only_through_public_ticket_seam() -> None:
    """测试不得构造裸运行时、不得摆内部登记表、不得直调收尾 / 快照 / 落点零件。"""
    violations: list[str] = []
    for path in sorted(_TESTS_DIR.glob("test_*.py")):
        violations.extend(_violations(path))
    assert violations == [], (
        "以下用例仍把断言架在内部摆位上；请改走 "
        "build_job_ticket → register_job_ticket → start_registered_job → open_stream：\n"
        + "\n".join(violations)
    )
