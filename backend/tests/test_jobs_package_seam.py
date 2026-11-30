"""T7（#112）行为与包边界守卫：生成任务物理内部包、单一提交接缝与零重复夹具。

覆盖本票全部四项硬约束：
1. `backend/src/backend/services/jobs/` 物理成包，顶层 16 个旧 `job_*.py` 彻底退场（仅保留包外 `job_drain.py`）；
2. 包入口 `backend.services.jobs.__all__` 只露真实公开面（不露 `JobRuntime` / `running_runtimes` / 私有名），且包外生产源码零 `backend.services.jobs.<子模块>` 导入；
3. `api/jobs.py` 收口为单一 `jobs.submit_job`，提交后不再多做一次 `get_job()` 查库；`ticket.py` 合并四碎片且无函数体懒导入循环；
4. `conftest.py` 统一 autouse `jobs.reset_for_tests()`，全仓测试零 `_RUNTIMES.clear()` / `_TASKS.clear()` 样板。
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

from conftest import register
from fakes import ScriptedLLM

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND_SRC = _REPO_ROOT / "backend" / "src" / "backend"
_SERVICES_DIR = _BACKEND_SRC / "services"
_JOBS_PKG = _SERVICES_DIR / "jobs"
_TESTS_DIR = Path(__file__).resolve().parent


def test_jobs_package_is_physical_and_legacy_top_level_files_are_gone() -> None:
    """`services/jobs/` 必须是物理包，顶层除包外排空 `job_drain.py` 外不再留 `job_*.py`。"""
    assert _JOBS_PKG.is_dir() and (_JOBS_PKG / "__init__.py").is_file(), (
        "应建立物理包 backend/src/backend/services/jobs/"
    )
    leftover = sorted(
        p.name for p in _SERVICES_DIR.glob("job_*.py") if p.name != "job_drain.py"
    )
    assert leftover == [], f"顶层仍残留未迁入内部包的旧文件：{leftover}"


def test_jobs_public_surface_hides_runtime_and_private_symbols() -> None:
    """包入口 `__all__` 不得泄漏 `JobRuntime`、`running_runtimes` 或任何私有名。"""
    jobs = importlib.import_module("backend.services.jobs")
    exported = set(getattr(jobs, "__all__", ()))
    assert exported, "backend.services.jobs 必须声明 __all__"
    forbidden = {
        "JobRuntime",
        "running_runtimes",
        "_RUNTIMES",
        "_TASKS",
        "_ensure_product_kind",
    }
    leaked = sorted((exported & forbidden) | {n for n in exported if n.startswith("_")})
    assert leaked == [], f"backend.services.jobs.__all__ 泄漏内部符号：{leaked}"
    for required in (
        "submit_job",
        "SubmittedJob",
        "build_job_ticket",
        "register_job_ticket",
        "start_registered_job",
        "ensure_product_kind",
        "get_job",
        "list_jobs",
        "open_stream",
        "parse_usage",
        "cancel_job",
        "cancel_for_user",
        "delete_solution_and_cancel_jobs",
        "reap_orphans",
        "renew_before_action",
        "InFlightHandle",
        "WaitOutcome",
        "in_flight",
        "wait_for_in_flight",
        "start_scheduler",
        "stop_scheduler",
        "active_scheduler",
        "reset_for_tests",
    ):
        assert required in exported, f"公开面缺少 {required}"
        assert hasattr(jobs, required), f"backend.services.jobs 缺少属性 {required}"


def test_production_code_outside_jobs_never_imports_internal_submodules() -> None:
    """包外生产代码不得直引 `backend.services.jobs.<子模块>` 或旧 `backend.services.job_*`。"""
    violations: list[str] = []
    for path in sorted(_BACKEND_SRC.rglob("*.py")):
        if _JOBS_PKG in path.parents:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(_BACKEND_SRC).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("backend.services.jobs.") or (
                        alias.name.startswith("backend.services.job_")
                        and alias.name != "backend.services.job_drain"
                    ):
                        violations.append(f"{rel}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith("backend.services.jobs."):
                    violations.append(f"{rel}:{node.lineno} from {mod} import ...")
                elif mod.startswith("backend.services.job_") and mod != "backend.services.job_drain":
                    violations.append(f"{rel}:{node.lineno} from {mod} import ...")
                elif mod == "backend.services":
                    for alias in node.names:
                        if alias.name.startswith("job_") and alias.name != "job_drain":
                            violations.append(
                                f"{rel}:{node.lineno} from backend.services import {alias.name}"
                            )
    assert violations == [], "包外生产代码穿透了 services/jobs/ 边界：\n" + "\n".join(violations)


def test_api_jobs_uses_single_submit_seam_without_extra_get_job(client, monkeypatch) -> None:
    """`POST /api/jobs` 经单一 `jobs.submit_job` 提交，且不再多做一次 `jobs.get_job()` 查库。"""
    from backend.services import document_service, jobs, llm_factory

    register(client)
    monkeypatch.setattr(
        llm_factory, "get_llm", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no net"))
    )
    monkeypatch.setattr(
        document_service,
        "get_service",
        lambda: document_service.DocumentService(llm=ScriptedLLM(["# PRD\n\n正文"])),
    )

    created_sol = client.post(
        "/api/solutions",
        json={
            "title": "提交接缝方案",
            "state": {
                "entry_mode": "prd-quick",
                "quick_product_name": "测试产品",
                "quick_requirements": "验证单提交接缝",
            },
        },
    )
    assert created_sol.status_code == 201
    sol_id = int(created_sol.json()["id"])

    get_job_calls = 0
    orig_get_job = jobs.get_job

    def _spy_get_job(*args, **kwargs):
        nonlocal get_job_calls
        get_job_calls += 1
        return orig_get_job(*args, **kwargs)

    monkeypatch.setattr(jobs, "get_job", _spy_get_job)

    resp = client.post("/api/jobs", json={"kind": "prd", "solution_id": sol_id})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["job_id"] > 0
    assert body["status"] == "running"
    assert get_job_calls == 0, f"POST /api/jobs 提交后不应再多查一次 get_job()，实际调了 {get_job_calls} 次"


def test_ticket_module_has_no_function_body_circular_imports_and_shares_resume() -> None:
    """`services/jobs/ticket.py` 无内部循环懒导入，且 `scheduler.py` 复用其重建函数。"""
    ticket_path = _JOBS_PKG / "ticket.py"
    scheduler_path = _JOBS_PKG / "scheduler.py"
    assert ticket_path.is_file() and scheduler_path.is_file()

    ticket_tree = ast.parse(ticket_path.read_text(encoding="utf-8"))
    lazy_job_imports: list[str] = []
    for node in ast.walk(ticket_tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if isinstance(child, ast.ImportFrom) and (child.module or "").startswith(
                    "backend.services.jobs"
                ):
                    lazy_job_imports.append(f"{node.name}:{child.lineno} from {child.module}")
    assert lazy_job_imports == [], f"ticket.py 仍存在函数体循环懒导入：{lazy_job_imports}"

    scheduler_src = scheduler_path.read_text(encoding="utf-8")
    assert "rebuild_ticket_for_resume" in scheduler_src, (
        "scheduler.py 应复用 ticket.rebuild_ticket_for_resume 重建任务单"
    )


def test_no_redundant_runtime_clear_boilerplate_in_tests() -> None:
    """`conftest.py` 已统一 autouse `jobs.reset_for_tests()`，测试文件不再手写 `_RUNTIMES.clear()` / `_TASKS.clear()`。"""
    offenders: list[str] = []
    for path in sorted(_TESTS_DIR.glob("test_*.py")):
        if path.name == "test_jobs_package_seam.py":
            continue
        text = path.read_text(encoding="utf-8")
        for idx, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "_RUNTIMES.clear()" in stripped or "_TASKS.clear()" in stripped:
                offenders.append(f"{path.name}:{idx} {stripped}")
    assert offenders == [], "仍有测试手写冗余运行时清理夹具：\n" + "\n".join(offenders)
