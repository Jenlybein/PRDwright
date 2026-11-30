"""任务单、输入指纹、创建去重、登记事务、派发与统一提交入口（票 #112 / T7）。

将原 `job_ticket` + `job_registration` + `job_dedupe` + `job_fingerprint` 四份互环模块
收拢为单一内聚模块：
- 彻底消除 3 向循环依赖与函数体懒导入；
- 保留 `build_job_ticket(event_stream_source=..., config=...)` 的生产真值/测试假值双适配器真接缝；
- 为接口层提供单一 `submit_job(...)` 提交入口（一次完成上游解析 → 指纹 → 造单 → 登记 → 抢占派发，
  直接返回 `SubmittedJob(job_id, status)`，省掉提交后的多余 `get_job()` 查库）；
- 提供 `rebuild_ticket_for_resume(lease)` 供调度循环复用重建逻辑。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from sqlmodel import Session

from backend.services import runtime_config_service as rc
from backend.core.chat_kinds import CHAT_STAGES, is_valid_stage
from backend.core.clock import utc_now
from backend.core.engine import session_scope
from backend.core.errors import AppError, ErrorCode
from backend.core.models import GenerationJob
from backend.core.request_context import current_request_id
from backend.repositories.chat_turn_repo import ChatTurnRepository
from backend.repositories.generation_job_repo import (
    STATUS_CANCELLING,
    STATUS_RUNNING,
    GenerationJobRepository,
)
from backend.repositories.solution_repo import SolutionRepository
from backend.services.doc_skeleton import extract_headings
from backend.services.jobs import claimer as job_claimer
from backend.services.jobs import inputs as job_inputs
from backend.services.jobs import runner as job_runner
from backend.services.jobs import state as job_state
from backend.services.jobs.product_kind import target_product_kind
from backend.services.jobs.runtime import _RUNTIMES, _TASKS, JobRuntime
from backend.services.llm_meter import RunMeter
from backend.services.skill_registry import load_skill_artifacts

logger = logging.getLogger(__name__)

# 「生成事件流来源」：环境侧给的函数，签名与 `runner._build_event_stream` 一致。
EventStreamSource = Callable[[str, Mapping[str, Any]], Any]

# PRD 模板版本。改动 `skills/prd-generator/references/prd-template.md` 章节结构时必须人工 +1。
PRD_TEMPLATE_VERSION = "v2"

# 创建去重滚动时间窗：既有任务 `created_at` 距今不超过这么多秒才可复用（票 #87）。
REUSE_WINDOW_SECONDS = 10

# 能从库里重建输入的任务种类（八种文档类任务；`chat` 依赖未落库的 `input_turn_id`，不可续）。
RESUMABLE_KINDS: frozenset[str] = frozenset(job_inputs.DOCUMENT_JOB_KINDS)

MESSAGE_UNRESUMABLE_KIND = "服务重启后这条任务无法恢复（对话上下文不落库），已中断"
MESSAGE_JOB_ROW_GONE = "任务行已不存在，无法派发"

# 登记的进程内互斥：把「查重 → 顶替 → 建行 → 提交」收进一段临界区（票 #87）。
_REGISTER_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 一、输入指纹（原 `job_fingerprint.py`）
# ---------------------------------------------------------------------------


def _template_structure() -> tuple[str, ...]:
    """模板的一级章节（`## `）：技能包不在位时返回空元组。"""
    artifacts = load_skill_artifacts("prd")
    if not artifacts:
        return ()
    return tuple(extract_headings(artifacts.get("prd_template", "")))


def compute_input_fingerprint(requirements_text: str) -> str:
    """计算一次 PRD 生成输入的 sha256 指纹（需求文本 + 模板版本 + 章节结构）。"""
    fingerprint_source = "\x00".join(
        [
            requirements_text.strip(),
            PRD_TEMPLATE_VERSION,
            "\n".join(_template_structure()),
        ]
    )
    return hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 二、深冻结 / 深还原与两段不可变任务单
# ---------------------------------------------------------------------------


def _freeze_object(value: Any) -> Any:
    """把不可变数据深冻结：dict → 只读映射、list → 元组、其余标量原样。"""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_object(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_object(item) for item in value)
    return value


def thaw_object(value: Any) -> Any:
    """把深冻结数据递归还原成普通 dict / list（单 → 外部 API 的统一出口）。"""
    if isinstance(value, Mapping) or hasattr(value, "items"):
        return {key: thaw_object(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_object(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class JobTicket:
    """单①（造单产物）：不含 id 的不可变任务单。"""

    owner_id: int
    solution_id: int | None
    kind: str
    request_params: Mapping[str, Any]
    event_stream_source: EventStreamSource
    config_snapshot: Mapping[str, Any]
    skill_refs: Sequence[Mapping[str, Any]]
    resolved_inputs: Mapping[str, Any] = field(default_factory=dict)
    runtime_config: Any = None
    input_fingerprint: str | None = None
    doc_kind: str = ""
    chat_stage: str = ""
    chat_mode: str = "continue"
    chat_content: str = ""
    chat_tool_result: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class RegisteredJobTicket:
    """单②（登记产物）：带 id 与四个 chat 派生字段的不可变新单，唯一权威。"""

    job_id: int
    input_turn_id: int
    owner_id: int
    solution_id: int | None
    kind: str
    request_params: Mapping[str, Any]
    event_stream_source: EventStreamSource
    config_snapshot: Mapping[str, Any]
    skill_refs: Sequence[Mapping[str, Any]]
    resolved_inputs: Mapping[str, Any] = field(default_factory=dict)
    runtime_config: Any = None
    chat_stage: str = ""
    reused: bool = False
    # 登记那一刻库里行的状态（新建为 `pending`，去重复用时直接带回既有行的状态）
    initial_status: str = "pending"


@dataclass(frozen=True, slots=True)
class SubmittedJob:
    """单一提交入口 `submit_job` 的返回值：直接携带 `job_id` 与初始 `status`。"""

    job_id: int
    status: str


def build_job_ticket(
    *,
    owner_id: int,
    solution_id: int | None,
    kind: str,
    request: Mapping[str, Any],
    event_stream_source: EventStreamSource | None = None,
    config: Any | None = None,
    input_fingerprint: str | None = None,
    resolved_inputs: Mapping[str, Any] | None = None,
) -> JobTicket:
    """造单：公开正门，产出不含 id 的不可变单①。

    保留流来源（`event_stream_source`）与配置快照（`config`）双适配器真接缝：
    生产给真值、测试给假值，都在这一步传入。
    """
    params = dict(request or {})
    frozen_config = config if config is not None else rc.get_runtime_config()
    projection = job_runner._immutable_projection(  # noqa: SLF001 - 包内互引
        kind, params, config=frozen_config
    )
    if event_stream_source is None:
        event_stream_source = job_runner._build_event_stream  # noqa: SLF001 - 生产真值

    stage = str(params.get("stage") or "") if kind == "chat" else ""
    tool_result = params.get("tool_result")
    if not isinstance(tool_result, dict):
        tool_result = None
    return JobTicket(
        owner_id=owner_id,
        solution_id=solution_id,
        kind=kind,
        request_params=_freeze_object(params),
        event_stream_source=event_stream_source,
        config_snapshot=_freeze_object(projection["config_snapshot"]),
        skill_refs=_freeze_object(projection["skill_refs"]),
        resolved_inputs=_freeze_object(dict(resolved_inputs or {})),
        runtime_config=frozen_config,
        input_fingerprint=input_fingerprint,
        doc_kind=target_product_kind(kind, params) or "",
        chat_stage=stage,
        chat_mode=str(params.get("chat_mode") or "continue"),
        chat_content=str(params.get("content") or ""),
        chat_tool_result=_freeze_object(tool_result) if tool_result is not None else None,
    )


def as_event_request(ticket: RegisteredJobTicket) -> dict[str, Any]:
    """把单②摊平成事件流认识的 request dict（含服务端上游输入与四个 chat 派生字段）。"""
    params = thaw_object(ticket.request_params)
    params.update(thaw_object(ticket.resolved_inputs))
    if ticket.kind == "chat":
        params["input_turn_id"] = ticket.input_turn_id
        params["job_id"] = ticket.job_id
        params["owner_id"] = ticket.owner_id
        params["solution_id"] = ticket.solution_id
    return params


def with_registered_identity(
    ticket: JobTicket,
    *,
    job_id: int,
    input_turn_id: int,
    reused: bool = False,
    initial_status: str = "pending",
) -> RegisteredJobTicket:
    """由单①造出单②（新对象）：不可变数据逐格复制，只补登记产生的身份。"""
    data = {item.name: getattr(ticket, item.name) for item in fields(ticket)}
    data.pop("input_fingerprint", None)
    data.pop("doc_kind", None)
    data.pop("chat_mode", None)
    data.pop("chat_content", None)
    data.pop("chat_tool_result", None)
    return RegisteredJobTicket(
        job_id=job_id,
        input_turn_id=input_turn_id,
        reused=reused,
        initial_status=initial_status,
        **data,
    )


# ---------------------------------------------------------------------------
# 三、创建去重（原 `job_dedupe.py`）
# ---------------------------------------------------------------------------


def window_start(now: datetime | None = None) -> str:
    """窗口下界的时间文本（`now - REUSE_WINDOW_SECONDS`）。"""
    moment = now if now is not None else utc_now()
    return (moment - timedelta(seconds=REUSE_WINDOW_SECONDS)).isoformat()


def find_reusable_job(session: Session, ticket: JobTicket) -> GenerationJob | None:
    """在登记事务里查「这次提交可以复用哪一条既有任务」；没有就返回 `None`。"""
    fingerprint = str(ticket.input_fingerprint or "").strip()
    if not fingerprint:
        return None

    job = GenerationJobRepository(session).find_dedupe_target(
        ticket.owner_id,
        solution_id=ticket.solution_id,
        kind=ticket.kind,
        doc_kind=ticket.doc_kind,
        input_fingerprint=fingerprint,
        created_since=window_start(),
    )
    if job is None:
        return None
    logger.info(
        "重复提交复用既有任务",
        extra={
            "event": "job.dedupe_reused",
            "job_id": int(job.id or 0),
            "user_id": ticket.owner_id,
            "solution_id": ticket.solution_id,
            "kind": ticket.kind,
            "doc_kind": ticket.doc_kind,
        },
    )
    return job


# ---------------------------------------------------------------------------
# 四、登记事务与抢占派发（原 `job_registration.py`）
# ---------------------------------------------------------------------------


def _check_solution_exists(session: Any, ticket: JobTicket) -> None:
    """当场查「方案是否仍存在」（与登记落库同事务）。"""
    if ticket.solution_id is None:
        return
    if not SolutionRepository(session).exists(ticket.owner_id, int(ticket.solution_id)):
        raise AppError(ErrorCode.SOLUTION_NOT_FOUND, "方案不存在")


def _validate_chat(ticket: JobTicket) -> None:
    """chat 线程与方案归属的准入校验。"""
    if not is_valid_stage(ticket.chat_stage):
        raise AppError(
            ErrorCode.INVALID_REQUEST,
            f"未知的对话线程：{ticket.chat_stage or '（空）'}"
            f"（可选：{'、'.join(CHAT_STAGES)}）",
        )
    if ticket.solution_id is None:
        raise AppError(ErrorCode.INVALID_REQUEST, "对话任务必须关联一份方案")


def _check_chat_single_writer(session: Any, ticket: JobTicket) -> None:
    """单写者：同一线程同时只允许一轮在跑（内存权威 + 库残留）。"""
    for runtime in _RUNTIMES.values():
        if (
            runtime.owner_id == ticket.owner_id
            and runtime.solution_id == ticket.solution_id
            and runtime.kind == "chat"
            and runtime.chat_stage == ticket.chat_stage
            and runtime.status in (STATUS_RUNNING, STATUS_CANCELLING)
        ):
            raise AppError(
                ErrorCode.INVALID_REQUEST,
                "这条对话还在生成中，等它说完或先点停止",
            )
    active = GenerationJobRepository(session).find_active(
        ticket.owner_id,
        solution_id=ticket.solution_id,
        kind="chat",
        chat_stage=ticket.chat_stage,
    )
    if active is not None:
        raise AppError(ErrorCode.INVALID_REQUEST, "这条对话还在生成中，等它说完或先点停止")


def register_job_ticket(ticket: JobTicket) -> RegisteredJobTicket:
    """登记：一个事务里查方案、去重、顶替双标记、落库投影、写 chat 输入轮次，产出单②。"""
    if ticket.kind == "chat":
        _validate_chat(ticket)

    with _REGISTER_LOCK:
        reused_id: int | None = None
        reused_status = "pending"
        with session_scope() as session:
            repo = GenerationJobRepository(session)
            _check_solution_exists(session, ticket)
            if ticket.kind == "chat":
                _check_chat_single_writer(session, ticket)
            reused_job = find_reusable_job(session, ticket)
            if reused_job is not None:
                reused_id = int(reused_job.id or 0)
                reused_status = str(reused_job.status or "pending")
            else:
                if ticket.kind != "chat":
                    job_state.transition(
                        job_state.JobEvent.SUPERSEDE,
                        job_state.supersede_scope(
                            ticket.owner_id, ticket.solution_id, ticket.kind
                        ),
                        session=session,
                    )
                job = repo.create(
                    ticket.owner_id,
                    ticket.kind,
                    ticket.solution_id,
                    ticket.input_fingerprint,
                    doc_kind=ticket.doc_kind,
                    chat_stage=ticket.chat_stage,
                    request_params=thaw_object(ticket.request_params),
                    config_snapshot=thaw_object(ticket.config_snapshot),
                    skill_refs=thaw_object(ticket.skill_refs),
                )
                job_id = int(job.id or 0)
                created_status = str(job.status or "pending")

                input_turn_id = 0
                if (
                    ticket.kind == "chat"
                    and ticket.chat_mode != "start"
                    and (ticket.chat_content.strip() or ticket.chat_tool_result is not None)
                ):
                    tool_result = (
                        thaw_object(ticket.chat_tool_result)
                        if ticket.chat_tool_result is not None
                        else None
                    )
                    role = "tool" if tool_result is not None else "user"
                    input_turn_id = ChatTurnRepository(session).create(
                        ticket.owner_id,
                        int(ticket.solution_id),
                        stage=ticket.chat_stage,
                        role=role,
                        content=ticket.chat_content,
                        job_id=job_id,
                        tool_call_id=str((tool_result or {}).get("tool_call_id") or ""),
                        tool_result=tool_result,
                        answers=(tool_result or {}).get("answers") if tool_result else None,
                    )

        if reused_id is not None:
            return with_registered_identity(
                ticket,
                job_id=reused_id,
                input_turn_id=0,
                reused=True,
                initial_status=reused_status,
            )

        return with_registered_identity(
            ticket,
            job_id=job_id,
            input_turn_id=input_turn_id,
            initial_status=created_status,
        )


# 内部同义名（供需要显式区分事务层的内部调用方使用）
register_in_transaction = register_job_ticket


def claim_and_dispatch(ticket: RegisteredJobTicket) -> bool:
    """抢占执行权并派发后台协程；返回是否真的领到并派发（#82）。"""
    lease = job_claimer.claim(ticket.owner_id, ticket.job_id)
    if lease is None:
        logger.info(
            "任务已被别的执行者领走（或已不在执行中），本进程不派发",
            extra={
                "event": "job.dispatch_skipped",
                "job_id": ticket.job_id,
                "user_id": ticket.owner_id,
                "kind": ticket.kind,
                "request_id": current_request_id(),
            },
        )
        return False
    dispatch_registered(ticket, lease)
    return True


def dispatch_registered(ticket: RegisteredJobTicket, lease: job_claimer.Lease) -> None:
    """只认单②：构造运行时、按定格值造计量器、在无 await 临界区起后台任务。"""
    config = ticket.runtime_config
    config_snapshot = thaw_object(ticket.config_snapshot)
    active = config_snapshot.get("active_provider") or {}
    meter = RunMeter(
        kind=ticket.kind,
        protocol=str(active.get("provider_protocol") or ""),
        model=str(active.get("provider_model") or ""),
        config_id=str(active.get("provider_config_id") or ""),
        name=str(active.get("provider_name") or ""),
    )
    request = as_event_request(ticket)
    runtime = JobRuntime(
        job_id=ticket.job_id,
        owner_id=ticket.owner_id,
        solution_id=ticket.solution_id,
        kind=ticket.kind,
        request=request,
        chat_stage=ticket.chat_stage,
        chat_input_turn_id=ticket.input_turn_id,
        started_at=time.monotonic(),
        last_flush_at=time.monotonic(),
        meter=meter,
        config=config,
        config_snapshot=config_snapshot if isinstance(config_snapshot, dict) else {},
        lease_owner=lease.lease_owner,
        lease_token=lease.token,
        lease_expire_at=lease.expire_at,
    )
    runtime.skill_refs = thaw_object(ticket.skill_refs)

    task = asyncio.create_task(job_runner.run_job(runtime, ticket.event_stream_source))
    runtime.task = task
    _RUNTIMES[ticket.job_id] = runtime
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    logger.info(
        "生成任务已派发",
        extra={
            "event": "job.started",
            "job_id": ticket.job_id,
            "user_id": ticket.owner_id,
            "solution_id": ticket.solution_id,
            "kind": ticket.kind,
            "request_id": current_request_id(),
        },
    )


def start_registered_job(ticket: RegisteredJobTicket) -> bool:
    """派发：只认单②，先抢占执行权再起后台任务；复用单是空操作。"""
    if not isinstance(ticket, RegisteredJobTicket):
        raise TypeError("派发只接受登记后的任务单（单②）")
    if ticket.reused:
        return False
    return claim_and_dispatch(ticket)


# ---------------------------------------------------------------------------
# 五、单一提交入口（接口层唯一正门）与调度循环重建复用
# ---------------------------------------------------------------------------


def submit_job(
    *,
    owner_id: int,
    solution_id: int | None,
    kind: str,
    request: Mapping[str, Any],
    doc_kind: str | None = None,
    event_stream_source: EventStreamSource | None = None,
    config: Any | None = None,
) -> SubmittedJob:
    """生产提交单一入口：服务端输入解析 → PRD 指纹 → 造单 → 登记 → 抢占派发。

    直接根据登记结果（复用既有行状态）或抢占结果（`True` → `running`，`False` → `pending`）
    返回初始状态，不再多做一次 `get_job()` 查库。
    """
    resolved = job_inputs.resolve_runtime_inputs(kind, owner_id, solution_id, doc_kind)
    fingerprint = (
        compute_input_fingerprint(job_inputs.prd_requirement_text(resolved))
        if kind == "prd"
        else None
    )
    draft = build_job_ticket(
        owner_id=owner_id,
        solution_id=solution_id,
        kind=kind,
        request=request,
        event_stream_source=event_stream_source,
        config=config,
        input_fingerprint=fingerprint,
        resolved_inputs=resolved,
    )
    registered = register_job_ticket(draft)
    dispatched = start_registered_job(registered)
    if registered.reused:
        initial_status = registered.initial_status
    else:
        initial_status = STATUS_RUNNING if dispatched else registered.initial_status
    return SubmittedJob(job_id=registered.job_id, status=initial_status)


def _load_json(text: str, fallback: Any, *, job_id: int) -> Any:
    """把库里的 JSON 文本解回来；坏值退回 `fallback`（脏数据不该卡住调度）。"""
    try:
        return json.loads(text) if text else fallback
    except ValueError:
        logger.warning(
            "任务行的 JSON 列解不开，本次按空值重建任务单",
            extra={"event": "scheduler.bad_json", "job_id": job_id},
        )
        return fallback


def rebuild_ticket_for_resume(lease: job_claimer.Lease) -> RegisteredJobTicket:
    """按库里那一行重建用于续跑/补漏派发的单②（供调度循环复用）。

    上游输入重新解析、配置取当前生效值；对话任务上下文不落库，如实抛 `AppError`。
    """
    with session_scope() as session:
        row = GenerationJobRepository(session).get(lease.owner_id, lease.job_id)
        if row is None:
            raise AppError(ErrorCode.INTERNAL_ERROR, MESSAGE_JOB_ROW_GONE)
        kind = row.kind
        solution_id = row.solution_id
        doc_kind = row.doc_kind or ""
        params = _load_json(row.request_params, {}, job_id=lease.job_id)
        if not isinstance(params, dict):
            params = {}

    if kind not in RESUMABLE_KINDS:
        raise AppError(ErrorCode.INTERNAL_ERROR, MESSAGE_UNRESUMABLE_KIND)

    resolved = job_inputs.resolve_runtime_inputs(
        kind, lease.owner_id, solution_id, doc_kind or None
    )
    draft = build_job_ticket(
        owner_id=lease.owner_id,
        solution_id=solution_id,
        kind=kind,
        request=params,
        config=rc.get_runtime_config(),
        resolved_inputs=resolved,
    )
    return with_registered_identity(draft, job_id=lease.job_id, input_turn_id=0)


__all__ = [
    "EventStreamSource",
    "JobTicket",
    "MESSAGE_JOB_ROW_GONE",
    "MESSAGE_UNRESUMABLE_KIND",
    "PRD_TEMPLATE_VERSION",
    "RESUMABLE_KINDS",
    "REUSE_WINDOW_SECONDS",
    "RegisteredJobTicket",
    "SubmittedJob",
    "as_event_request",
    "build_job_ticket",
    "claim_and_dispatch",
    "compute_input_fingerprint",
    "dispatch_registered",
    "find_reusable_job",
    "rebuild_ticket_for_resume",
    "register_in_transaction",
    "register_job_ticket",
    "start_registered_job",
    "submit_job",
    "thaw_object",
    "window_start",
    "with_registered_identity",
]
