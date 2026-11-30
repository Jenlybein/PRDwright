"""管理端跨端契约守卫与票 #106（T6）核心行为用例。

守住五条管理端不变量：
1. **跨端枚举零漂移**：9 种任务类型、7 种任务状态、全部审计动作、4 组配置分区在
   后端源码与 `frontend_admin/src` 之间严格对齐；改一边就红。
2. **时间格式化唯一落点**：管理端所有视图不再各自实现 `formatTime` / `formatDate` /
   `parseUtc`，统一走 `frontend_admin/src/format.ts`。
3. **非法任务状态显式 400**：`GET /api/admin/jobs?status=stuck` 返回 400 `INVALID_REQUEST`，
   不再静默返回空列表；`?stuck=true` 正常命中卡死任务。
4. **死路由退役 & 缓存命中计量入账**：`GET /api/admin/config/effective` 已删（404）；
   `GET /api/admin/stats` 与 `GET /api/admin/jobs` 准确聚合 `job_attempts.cached_input_tokens`。
5. **单条 Postgres 按日聚合 & 账号写操作单事务**：`AdminStatsRepository.daily(days=30)`
   只发 1 条 SELECT SQL；`create_user` / `set_active` / `delete_user` / `set_user_quota`
   各自在单一写事务内完成。
"""

from __future__ import annotations

import ast
import re
from datetime import timedelta
from pathlib import Path
from typing import Any, get_args

from conftest import login, register
from sqlalchemy import event

from backend.api.schemas import JobKind
from backend.core.clock import utc_now, utc_now_text
from backend.core.engine import get_engine, session_scope
from backend.core.models import GenerationJob, JobAttempt
from backend.repositories import generation_job_repo as job_repo
from backend.repositories.admin_repo import AdminStatsRepository
from backend.repositories.auth_repo import UserRepository
from backend.services import runtime_config_service as admin_config_service, admin_service, auth_service

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ADMIN_SRC = _REPO_ROOT / "frontend_admin" / "src"
_BACKEND_SRC = _REPO_ROOT / "backend" / "src" / "backend"


def _as_admin(client: Any, username: str = "root") -> None:
    register(client, username)
    auth_service.set_admin(username, True)
    login(client, username)


def _extract_ts_object_keys(text: str, const_name: str) -> set[str]:
    """抽取 TS 里 `const NAME: Record<...> = { ... }` 的键集合。"""
    pattern = re.compile(
        rf"const\s+{re.escape(const_name)}\b[^=]*=\s*\{{(?P<body>.*?)\n\}}",
        re.DOTALL,
    )
    match = pattern.search(text)
    assert match is not None, f"未找到常量 {const_name}"
    keys: set[str] = set()
    for line in match.group("body").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        key_match = re.match(r"^(?:['\"]([^'\"]+)['\"]|([a-zA-Z0-9_]+))\s*:", stripped)
        if key_match:
            keys.add(key_match.group(1) or key_match.group(2))
    return keys


def _extract_backend_audit_actions() -> set[str]:
    """用 AST 扫后端 `admin_service` 与 `admin_config_service` 全部审计动作名。"""
    actions: set[str] = set()
    for filename in ("admin_service.py", "runtime_config_service.py"):
        path = _BACKEND_SRC / "services" / filename
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name = node.func.id if isinstance(node.func, ast.Name) else ""
            if (
                func_name in ("_audit", "record_audit")
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                actions.add(node.args[1].value)
    return actions


# ---------------------------------------------------------------------------
# 1. 跨端静态契约守卫
# ---------------------------------------------------------------------------


def test_admin_jobs_kinds_and_statuses_match_backend() -> None:
    """管理端 JobsView 的 9 种任务类型与 7 种状态与后端单一真源完全一致。"""
    jobs_view = (_ADMIN_SRC / "views" / "JobsView.vue").read_text(encoding="utf-8")
    admin_service_ts = (_ADMIN_SRC / "services" / "adminService.ts").read_text(encoding="utf-8")

    backend_kinds = set(get_args(JobKind))
    label_kinds = _extract_ts_object_keys(jobs_view, "KIND_LABELS")
    assert label_kinds == backend_kinds, (
        f"JobsView KIND_LABELS 与后端 JobKind 不一致：缺 {sorted(backend_kinds - label_kinds)}，"
        f"多 {sorted(label_kinds - backend_kinds)}"
    )

    options_match = re.search(r"const\s+KIND_OPTIONS\s*=\s*\[(?P<body>.*?)\]", jobs_view, re.DOTALL)
    assert options_match is not None, "JobsView 缺少 KIND_OPTIONS"
    option_kinds = set(re.findall(r"value:\s*'([^']+)'", options_match.group("body"))) - {""}
    assert option_kinds == backend_kinds, (
        f"JobsView KIND_OPTIONS 与后端 JobKind 不一致：缺 {sorted(backend_kinds - option_kinds)}，"
        f"多 {sorted(option_kinds - backend_kinds)}"
    )

    backend_statuses = set(job_repo.ALL_STATUSES)
    label_statuses = _extract_ts_object_keys(jobs_view, "STATUS_LABELS")
    assert label_statuses == backend_statuses, (
        f"JobsView STATUS_LABELS 与后端 ALL_STATUSES 不一致：{label_statuses ^ backend_statuses}"
    )

    state_match = re.search(
        r"export\s+type\s+AdminJobState\s*=(?P<body>(?:\s*\|\s*'[a-z_]+')+)",
        admin_service_ts,
    )
    assert state_match is not None, "adminService.ts 缺少 AdminJobState"
    ts_statuses = set(re.findall(r"'([a-z_]+)'", state_match.group("body")))
    assert ts_statuses == backend_statuses, (
        f"adminService.ts AdminJobState 与后端 ALL_STATUSES 不一致：{ts_statuses ^ backend_statuses}"
    )


def test_admin_audit_actions_match_backend() -> None:
    """管理端 AuditView 的 ACTION_LABELS 必须覆盖后端全部审计动作且无幽灵键。"""
    audit_view = (_ADMIN_SRC / "views" / "AuditView.vue").read_text(encoding="utf-8")
    backend_actions = _extract_backend_audit_actions()
    frontend_actions = _extract_ts_object_keys(audit_view, "ACTION_LABELS")
    assert backend_actions, "未能从后端提取审计动作"
    assert frontend_actions == backend_actions, (
        f"AuditView ACTION_LABELS 与后端审计动作不一致：缺 {sorted(backend_actions - frontend_actions)}，"
        f"多 {sorted(frontend_actions - backend_actions)}"
    )


def test_admin_nav_config_groups_match_backend() -> None:
    """管理端 nav.ts 的 CONFIG_SECTIONS 覆盖的配置分组与后端 _GROUPS 严格一致（无退役 prd 组）。"""
    nav_ts = (_ADMIN_SRC / "nav.ts").read_text(encoding="utf-8")
    backend_groups = {key for key, _label, _help in admin_config_service._GROUPS}  # noqa: SLF001
    frontend_groups: set[str] = set()
    for match in re.finditer(r"groups:\s*\[([^\]]*)\]", nav_ts):
        frontend_groups.update(re.findall(r"'([a-z_]+)'", match.group(1)))
    assert frontend_groups == backend_groups, (
        f"nav.ts CONFIG_SECTIONS 分组与后端 _GROUPS 不一致：缺 {sorted(backend_groups - frontend_groups)}，"
        f"多 {sorted(frontend_groups - backend_groups)}"
    )


def test_admin_views_share_single_time_formatter() -> None:
    """所有管理端视图统一调用 `@/format` 的本地时间格式化，不再各自写 formatTime / formatDate / parseUtc。"""
    views_dir = _ADMIN_SRC / "views"
    offenders: list[str] = []
    forbidden = re.compile(r"\bfunction\s+(formatTime|formatDate|parseUtc)\s*\(")
    for vue_file in sorted(views_dir.glob("*.vue")):
        content = vue_file.read_text(encoding="utf-8")
        for match in forbidden.finditer(content):
            offenders.append(f"{vue_file.name}: {match.group(1)}")
    assert offenders == [], f"以下视图仍私自定义了时间格式化函数：{offenders}"


# ---------------------------------------------------------------------------
# 2. 现网 Bug 修复、死路由退役与缓存命中聚合
# ---------------------------------------------------------------------------


def test_admin_jobs_rejects_invalid_status_with_400_and_serves_stuck_only(client: Any) -> None:
    """`status=stuck` 等非法状态必须返回 400 INVALID_REQUEST，而 `stuck=true` 正常查出卡死任务。"""
    _as_admin(client)
    with session_scope() as session:
        root = UserRepository(session).get_by_username("root")
        assert root is not None and root.id is not None
        stale_ts = (utc_now() - timedelta(minutes=job_repo.STUCK_MINUTES + 10)).isoformat()
        job = GenerationJob(
            owner_id=root.id,
            kind="prd",
            status=job_repo.STATUS_RUNNING,
            phase="writing",
            created_at=stale_ts,
            updated_at=stale_ts,
            lease_token="tok-1",
            lease_owner="worker-1",
            lease_expire_at=stale_ts,
        )
        session.add(job)

    bad = client.get("/api/admin/jobs", params={"status": "stuck", "stuck": "true"})
    assert bad.status_code == 400, bad.text
    assert bad.json()["code"] == "INVALID_REQUEST"

    good = client.get("/api/admin/jobs", params={"stuck": "true"})
    assert good.status_code == 200, good.text
    body = good.json()
    assert body["total"] == 1
    assert len(body["items"]) == 1
    assert body["items"][0]["is_stuck"] is True


def test_dead_config_effective_route_is_removed(client: Any) -> None:
    """死路由 `GET /api/admin/config/effective` 已删除，访问返回 404。"""
    _as_admin(client)
    resp = client.get("/api/admin/config/effective")
    assert resp.status_code == 404


def test_admin_stats_and_jobs_expose_cached_input_tokens(client: Any) -> None:
    """平台概览与任务列表都能准确聚合 `job_attempts.cached_input_tokens`。"""
    _as_admin(client)
    now = utc_now_text()
    with session_scope() as session:
        root = UserRepository(session).get_by_username("root")
        assert root is not None and root.id is not None
        job = GenerationJob(
            owner_id=root.id,
            kind="prd",
            status=job_repo.STATUS_SUCCEEDED,
            phase="done",
            prompt_tokens=4000,
            completion_tokens=600,
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        session.flush()
        assert job.id is not None
        session.add(
            JobAttempt(
                job_id=job.id,
                attempt_no=1,
                outcome="completed",
                prompt_tokens=2000,
                cached_input_tokens=1500,
                completion_tokens=300,
                created_at=now,
            )
        )
        session.add(
            JobAttempt(
                job_id=job.id,
                attempt_no=2,
                outcome="completed",
                prompt_tokens=2000,
                cached_input_tokens=1700,
                completion_tokens=300,
                created_at=now,
            )
        )

    stats = client.get("/api/admin/stats").json()
    assert stats["cached_input_tokens"] == 3200
    assert stats["prompt_tokens"] == 4000

    jobs = client.get("/api/admin/jobs").json()["items"]
    assert len(jobs) == 1
    assert jobs[0]["cached_input_tokens"] == 3200


# ---------------------------------------------------------------------------
# 3. 按日趋势单条 Postgres GROUP BY & 账号写操作单事务
# ---------------------------------------------------------------------------


def test_admin_daily_stats_executes_single_sql_query(isolated_db: Any) -> None:  # noqa: ARG001
    """`AdminStatsRepository.daily(days=30)` 必须只发 1 条 SELECT，而不是按天循环 30 条。"""
    now = utc_now()
    with session_scope() as session:
        user = auth_service.create_user_direct("daily_owner", "password123")
        session.add(
            GenerationJob(
                owner_id=user.id,
                kind="prd",
                status=job_repo.STATUS_SUCCEEDED,
                prompt_tokens=500,
                completion_tokens=100,
                created_at=now.isoformat(),
                updated_at=now.isoformat(),
            )
        )
        yesterday = (now - timedelta(days=1)).isoformat()
        session.add(
            GenerationJob(
                owner_id=user.id,
                kind="api_docs",
                status=job_repo.STATUS_FAILED,
                prompt_tokens=300,
                completion_tokens=50,
                created_at=yesterday,
                updated_at=yesterday,
            )
        )

    select_sqls: list[str] = []

    def _on_execute(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            select_sqls.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", _on_execute)
    try:
        with session_scope() as session:
            # 顺带验非整小时偏移（+5:30 = 330 分钟）
            rows = AdminStatsRepository(session).daily(days=30, tz_offset_minutes=330)
    finally:
        event.remove(engine, "before_cursor_execute", _on_execute)

    assert len(rows) == 30
    assert sum(row.task_count for row in rows) == 2
    assert sum(row.succeeded_count for row in rows) == 1
    assert sum(row.failed_count for row in rows) == 1
    assert len(select_sqls) == 1, f"30 天趋势应为 1 条 GROUP BY 查询，实际发了 {len(select_sqls)} 条"


def test_admin_account_writes_run_in_single_transaction(isolated_db: Any, monkeypatch: Any) -> None:  # noqa: ARG001
    """`create_user` / `set_active` / `set_user_quota` / `delete_user` 各自只开 1 次业务写事务。"""
    # 审计是独立旁路，屏蔽它以便精确衡量主写操作本身的事务数
    monkeypatch.setattr(admin_service, "record_audit", lambda *a, **kw: None)
    monkeypatch.setattr(admin_service, "_audit", lambda *a, **kw: None)

    actor = auth_service.create_user_direct("tx_admin", "password123")
    auth_service.set_admin("tx_admin", True)
    actor = auth_service.get_user(actor.id) or actor
    # 预热热配置快照，排除首次冷读 `system_config`/`model_providers` 对事务计数的干扰
    from backend.services import runtime_config_service as rc

    rc.get_runtime_config()

    engine = get_engine()
    commits = 0

    def _on_commit(_conn: Any) -> None:
        nonlocal commits
        commits += 1

    event.listen(engine, "commit", _on_commit)
    try:
        commits = 0
        created = admin_service.create_user(actor, "tx_target", "password123", is_admin=True)
        assert created.is_admin is True
        assert commits == 1, f"create_user(is_admin=True) 应为单事务，实际提交 {commits} 次"

        commits = 0
        updated = admin_service.set_active(actor, created.id, False)
        assert updated.is_active is False
        assert commits == 1, f"set_active 应为单事务，实际提交 {commits} 次"

        commits = 0
        quota_row = admin_service.set_user_quota(
            actor,
            created.id,
            daily_task_limit=5,
            daily_token_limit=10000,
            max_running=2,
        )
        assert quota_row["daily_task_limit"] == 5
        assert commits == 1, f"set_user_quota 应为单事务，实际提交 {commits} 次"

        commits = 0
        admin_service.delete_user(actor, created.id)
        assert commits == 1, f"delete_user 应为单事务，实际提交 {commits} 次"
    finally:
        event.remove(engine, "commit", _on_commit)
