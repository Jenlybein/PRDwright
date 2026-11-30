"""守卫：清理掉的死符号不许再悄悄长回来。

为什么值得一条用例
------------------
这一批符号的判据是「**全仓零提及**」——它们没有调用方，也没有可观察行为。删掉不写用例，
退货时同样没人发现：既有 1000+ 条用例不会红，`ruff` 也不会红（`F401` 只管 import，
管不到「定义了但没人用」的函数与常量）。

于是它们会以「读起来像对外接口、其实谁都不调」的形式重新长出来，而这正是本清单
要消灭的那种阅读成本。这条用例是唯一的报警点：**名字回来就红**。

⚠️ 反向的代价说清楚：这条用例拦的是「重新定义同名符号」。将来真有人需要同名能力
（例如某个 `has_turns` 确实有人调用），正确做法是**连这条用例里对应的一行一起改**，
而不是把它注释掉——否则守卫会慢慢变回「永远不红」。

判据与清单来源：`docs/architecture/ARCHITECTURE.md` §5.5「清理判据（三条同时成立才动）」（A6 / A7 沿用原清单编号）。
#40 追加：旧入口、15 行再导出块与实现私有名从 `job_service` 公开面整块退场，
`assert not hasattr` 形态不变；另有公开面 / 包外调用方 / 主接缝覆盖三道守卫。
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

# (模块, 类名或 None, 已删除的符号名)。类名非空表示该符号是类方法。
_REMOVED_SYMBOLS = [
    # A6：被 `delete_solution_and_cancel_jobs` 内联重写覆盖的取消函数
    ("backend.services.jobs", None, "cancel_for_solution"),
    # A7：10 个全仓零提及的符号
    ("backend.core.chat_kinds", None, "normalize_stage"),
    ("backend.core.chat_kinds", None, "is_valid_role"),
    ("backend.core.crypto", None, "master_key_exists"),
    ("backend.core.engine", None, "current_engine"),
    ("backend.services.runtime_config_service", None, "config_service_window"),
    ("backend.services.runtime_config_service", None, "input_ceiling_for"),
    ("backend.services.auth_service", None, "TokenIssuer"),
    ("backend.repositories.chat_session_repo", "ChatSessionRepository", "clear_for_solution"),
    ("backend.repositories.chat_turn_repo", "ChatTurnRepository", "has_turns"),
    ("backend.core.schema", None, "_PLACEHOLDER_URL"),
    # #35 / #112：生成任务公开面不许回流的内部名字
    ("backend.services.jobs", None, "_build_derived_from"),
    ("backend.services.jobs", None, "_document_kind"),
    ("backend.services.jobs", None, "_regenerates_whole_document"),
    ("backend.services.jobs", None, "_SectionLive"),
    ("backend.services.jobs", None, "_FLUSH_BYTES"),
    ("backend.services.jobs", None, "_FLUSH_INTERVAL_SECONDS"),
    ("backend.services.jobs", None, "_finalized_text"),
    ("backend.services.jobs", None, "_live_len"),
    ("backend.services.jobs", None, "_elapsed_ms_from_row"),
    ("backend.services.jobs", None, "_load_pending_items"),
]

# #40 / #112：生成任务物理内部包公开面 `backend.services.jobs` 不再暴露这些旧入口与内部实现。
_JOB_SERVICE_REMOVED_SYMBOLS = [
    "create_job",
    "dispatch",
    "_create_chat_job",
    "_finalize",
    "_write_chat_turn",
    "_write_document",
    "_target_product_kind",
    "_ensure_product_kind",
    "_RUNTIMES",
    "_TASKS",
    "JobRuntime",
    "running_runtimes",
    "_apply_event",
    "_draft",
    "_maybe_flush",
    "_run_summary_event",
    "_summary_data",
    "_db_snapshot_event",
    "_snapshot_event",
    "_immutable_projection",
    "_mark_superseded",
    "_build_event_stream",
    "run_job",
    "_failure_event",
    "_resolve_skill_refs",
]

_REMOVED_SYMBOLS += [
    ("backend.services.jobs", None, symbol)
    for symbol in _JOB_SERVICE_REMOVED_SYMBOLS
]

# 票 #112：物理内部包 `backend.services.jobs.__all__` 的真实公开面。
_JOB_SERVICE_PUBLIC_ACTIONS = frozenset(
    {
        "EventStreamSource",
        "InFlightHandle",
        "JobTicket",
        "RegisteredJobTicket",
        "SubmittedJob",
        "WaitOutcome",
        "active_scheduler",
        "build_job_ticket",
        "cancel_for_user",
        "cancel_in_flight",
        "cancel_job",
        "delete_solution_and_cancel_jobs",
        "ensure_product_kind",
        "get_job",
        "in_flight",
        "list_jobs",
        "open_stream",
        "parse_usage",
        "reap_orphans",
        "register_job_ticket",
        "renew_before_action",
        "reset_for_tests",
        "start_registered_job",
        "start_scheduler",
        "stop_scheduler",
        "submit_job",
        "thaw_object",
        "wait_for_in_flight",
        "with_registered_identity",
    }
)


@pytest.mark.parametrize(
    ("module_name", "class_name", "symbol"),
    _REMOVED_SYMBOLS,
    ids=[f"{module_name.split('.')[-1]}.{symbol}" for module_name, _, symbol in _REMOVED_SYMBOLS],
)
def test_dead_symbol_stays_deleted(module_name: str, class_name: str | None, symbol: str) -> None:
    """符号必须已经不存在（A6 / A7 / #35 / #40 的删除结果不许被悄悄引回）。"""
    target = importlib.import_module(module_name)
    if class_name is not None:
        target = getattr(target, class_name)
    assert not hasattr(target, symbol), (
        f"{module_name}{'.' + class_name if class_name else ''} 又长回了死符号 `{symbol}`："
        "它全仓零调用。要么接上真实调用方，要么按 ARCHITECTURE.md §5.5 的三条判据重新裁决。"
    )


def test_job_service_public_surface_exposes_only_actions() -> None:
    """`from backend.services import jobs` 只能取到公开动作与句柄，不泄漏私有名或 `JobRuntime`。"""
    module = importlib.import_module("backend.services.jobs")
    assert set(getattr(module, "__all__", ())) == _JOB_SERVICE_PUBLIC_ACTIONS
    leaked = sorted(
        name
        for name in dir(module)
        if name.startswith("_") and not name.startswith("__")
    )
    assert leaked == [], f"公开面泄漏了内部私有名：{leaked}"
    for name in _JOB_SERVICE_PUBLIC_ACTIONS:
        assert hasattr(module, name), f"公开符号 {name} 缺失"


# 旧的非任务直连通道（#61 退役 4 条文档生成路由，#109 退役 2 条对话流路由）。
_RETIRED_GENERATION_ROUTES = (
    "/api/conversation/generate-prd-stream",
    "/api/conversation/generate-prd-from-summary-stream",
    "/api/conversation/generate-api-docs-stream",
    "/api/conversation/generate-prompts-stream",
    "/api/conversation/start-stream",
    "/api/conversation/continue-stream",
)

# 退役后必须**还在**的服务入口（住在 `DocumentService` 上，由 `_build_event_stream` 经 `get_service()` 调用）。
_SURVIVING_GENERATION_METHODS = (
    "generate_prd_from_summary_stream",
    "generate_api_docs_stream",
    "generate_prompts_stream",
)


def test_retired_generation_routes_are_gone_from_openapi() -> None:
    """四条旧直连通道不许再出现在 OpenAPI 里（#61 的退役结果）。

    为什么用 OpenAPI 而不是 `hasattr`：这四条是**路由**，它们的「存在」体现为
    OpenAPI 里的一条 path operation 与一组请求模型；文件里还留着一个同名函数却没挂
    router，同样是死代码。反过来，路由删干净时 OpenAPI 是唯一权威的清单。
    """
    from backend.main import app

    paths = set(app.openapi()["paths"])
    leaked = [route for route in _RETIRED_GENERATION_ROUTES if route in paths]
    assert leaked == [], (
        "旧的非任务生成通道又挂回来了："
        f"{leaked}；它们与 `POST /api/jobs` 是同一个能力的两个入口，"
        "按 ARCHITECTURE.md §5.5 三条判据应当只留任务通道。"
    )


def test_generation_service_methods_survive_route_retirement() -> None:
    """退役只删路由层：四个服务方法仍在（任务通道还在直接调它们）。

    这条与上一条成对：只有「路由没了」才可能是删漏了业务逻辑，只有「方法还在」
    也说明不了路由有没有清干净。两条一起才钉住「删路由不删能力」。
    """
    from backend.services import document_service

    svc = document_service.get_service()
    missing = [
        name for name in _SURVIVING_GENERATION_METHODS if not callable(getattr(svc, name, None))
    ]
    assert missing == [], f"退役误伤了服务方法（生成任务会当场跑不起来）：{missing}"


def _external_python_files() -> list[Path]:
    """包外调用方：接口层 / 启动流程 / 其它服务 / 全部测试。"""
    root = Path(__file__).resolve().parents[2] / "backend"
    paths = list((root / "src" / "backend" / "api").glob("*.py"))
    paths += list((root / "src" / "backend").glob("main.py"))
    paths += [
        root / "src" / "backend" / "services" / "admin_service.py",
        root / "src" / "backend" / "services" / "solution_service.py",
    ]
    paths += [
        path
        for path in (root / "tests").glob("*.py")
        if path.name != "test_cleanup_dead_code.py"
    ]
    return [path for path in paths if path.exists()]


def _jobs_module_aliases(tree: ast.AST) -> set[str]:
    """收集本模块中指向 `backend.services.jobs` 的本地绑定名（如 `jobs` / `job_service`）。"""
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "backend.services":
            for alias in node.names:
                if alias.name == "jobs":
                    aliases.add(alias.asname or alias.name)
    return aliases


def test_external_callers_do_not_cross_job_service_interface() -> None:
    """包外调用方不得从 `backend.services.jobs` 取公开面之外的内部名。"""
    violations: list[str] = []
    for path in _external_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _jobs_module_aliases(tree)
        if not aliases:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in aliases
                and node.attr not in _JOB_SERVICE_PUBLIC_ACTIONS
            ):
                violations.append(f"{path.name}:{node.lineno} {node.value.id}.{node.attr}")
    assert violations == [], (
        "以下调用方越过了 `backend.services.jobs` 公开面：\n"
        + "\n".join(violations)
    )


def test_three_step_seam_coverage_survives_legacy_removal() -> None:
    """删掉 2 条旧对拍用例后，主接缝文件仍覆盖造单→登记→派发→订阅。"""
    path = Path(__file__).resolve().parent / "test_job_ticket_three_steps.py"
    source = path.read_text(encoding="utf-8")
    assert "job_service.create_job" not in source, "旧入口对拍用例没删干净"
    assert "job_service.dispatch" not in source, "旧入口对拍用例没删干净"
    for seam in (
        "build_job_ticket",
        "register_job_ticket",
        "start_registered_job",
        "open_stream",
    ):
        assert seam in source, f"主接缝覆盖丢了：{seam}"
    tree = ast.parse(source, filename=str(path))
    tests = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    ]
    assert len(tests) >= 15, f"主接缝用例数掉了：{len(tests)}"
