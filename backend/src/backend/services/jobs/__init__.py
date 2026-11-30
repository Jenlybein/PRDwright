"""生成任务子系统的唯一公开面（票 #112 / T7）。

包外生产代码（`api/jobs.py`、`api/solutions.py`、`main.py`、`admin_service.py`、
`document_service.py`、`stream_reply.py`、`job_drain.py`）一律只经本入口访问公开动作
与抽象句柄，不跨入包内子模块、不接触 `JobRuntime` 或内部运行时登记表。
"""

from __future__ import annotations

from backend.services.jobs.claimer import renew_before_action
from backend.services.jobs.product_kind import ensure_product_kind
from backend.services.jobs.runner import (
    InFlightHandle,
    WaitOutcome,
    cancel_for_user,
    cancel_in_flight,
    cancel_job,
    delete_solution_and_cancel_jobs,
    get_job,
    in_flight,
    list_jobs,
    open_stream,
    reap_orphans,
    reset_for_tests,
    wait_for_in_flight,
)
from backend.services.jobs.scheduler import (
    active as active_scheduler,
    start as start_scheduler,
    stop as stop_scheduler,
)
from backend.services.jobs.stream import parse_usage
from backend.services.jobs.ticket import (
    EventStreamSource,
    JobTicket,
    RegisteredJobTicket,
    SubmittedJob,
    build_job_ticket,
    register_job_ticket,
    start_registered_job,
    submit_job,
    thaw_object,
    with_registered_identity,
)

__all__ = [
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
]
