"""批次 1 后端运行与运维止血回归用例（B1-1 ~ B1-4）。

覆盖范围：
1. `/admin/jobs` 终态任务的 `duration_seconds` 必须冻结在 `updated_at - created_at`，
   不再随 `now` 持续递增；在途任务仍计算 `now - created_at`。
2. 机器探针 `/healthz` 与 `/readyz` 返回 200 时不写 `request.completed` 访问日志；
   返回 503 等异常状态时仍照常记录，方便排障。
3. `MAX_REWRITE_SECTIONS == 2`：命中 3 节高危问题直接退回整篇重写（不串行发 3 次请求）。
4. `DOC_REWRITE_PROMPT` 明确提醒保留/重算末尾 `<!-- PENDING:BEGIN -->` 标记块。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from backend.api import deps
from backend.core.models import GenerationJob
from backend.repositories.generation_job_repo import AdminJob, STATUS_RUNNING, STATUS_SUCCEEDED
from backend.services import admin_service, document_review
from backend.services.prompts import DOC_REWRITE_PROMPT


def test_admin_job_duration_freezes_for_terminal_and_ticks_for_active(monkeypatch) -> None:
    """终态任务耗时定格在 updated - created；在途任务按 now - created 计算。"""
    created = datetime(2026, 12, 1, 4, 0, 0)
    updated = created + timedelta(seconds=29)
    now = created + timedelta(hours=10)
    monkeypatch.setattr(admin_service, "utc_now", lambda: now)

    finished_job = GenerationJob(
        id=48,
        owner_id=1,
        kind="prd",
        status=STATUS_SUCCEEDED,
        created_at=created.isoformat(),
        updated_at=updated.isoformat(),
    )
    running_job = GenerationJob(
        id=49,
        owner_id=1,
        kind="api_docs",
        status=STATUS_RUNNING,
        created_at=created.isoformat(),
        updated_at=updated.isoformat(),
    )

    finished_view = admin_service._job_view(AdminJob(job=finished_job, owner_name="admin"))
    running_view = admin_service._job_view(AdminJob(job=running_job, owner_name="admin"))

    assert finished_view["duration_seconds"] == 29
    assert running_view["duration_seconds"] == 36000


def test_probe_200_skips_access_log_but_503_and_normal_routes_still_log(caplog) -> None:
    """/healthz 与 /readyz 正常 200 不写 request.completed；503 与普通路径照常写。"""
    with caplog.at_level(logging.INFO, logger="backend.api.access"):
        deps._log_request({"method": "GET", "path": "/readyz"}, "req-1", 200, 0.0)
        deps._log_request({"method": "GET", "path": "/healthz"}, "req-2", 200, 0.0)
        deps._log_request({"method": "GET", "path": "/readyz"}, "req-3", 503, 0.0)
        deps._log_request({"method": "GET", "path": "/api/solutions"}, "req-4", 200, 0.0)

    logged_paths = [
        (getattr(rec, "path", None), getattr(rec, "status", None))
        for rec in caplog.records
        if getattr(rec, "event", None) == "request.completed"
    ]
    assert logged_paths == [("/readyz", 503), ("/api/solutions", 200)]


def test_section_rewrite_falls_back_to_whole_document_at_three_sections() -> None:
    """命中 3 节高危问题时直接退回整篇重写（MAX_REWRITE_SECTIONS == 2）。"""
    assert document_review.MAX_REWRITE_SECTIONS == 2
    doc = (
        "# 文档\n\n"
        "## 1. 一节\n\n内容一\n\n"
        "## 2. 二节\n\n内容二\n\n"
        "## 3. 三节\n\n内容三\n\n"
        "## 4. 四节\n\n内容四\n"
    )
    review = document_review.DocumentReviewResult(
        verdict="revise",
        issues=[
            {"severity": "high", "where": "1. 一节", "detail": "问题1"},
            {"severity": "high", "where": "2. 二节", "detail": "问题2"},
            {"severity": "high", "where": "3. 三节", "detail": "问题3"},
        ],
    )
    assert document_review.plan_section_rewrites(doc, review) is None


def test_doc_rewrite_prompt_reminds_pending_marker_block() -> None:
    """整篇改写提示词末尾压入 `{pending_spec}` 并在渲染后明确要求末尾机器标记块。"""
    assert DOC_REWRITE_PROMPT.rstrip().endswith("{pending_spec}")
    review = document_review.DocumentReviewResult(
        verdict="revise",
        issues=[{"severity": "high", "where": "## 1. 概述", "detail": "问题"}],
        instruction="修正",
    )
    rendered = str(
        document_review.rewrite_whole_document_messages(
            document="# 文档\n\n正文", review=review, writing_rules="规范"
        )[-1].content
    )
    assert "<!-- PENDING:BEGIN -->" in rendered
    assert "<!-- PENDING:END -->" in rendered
