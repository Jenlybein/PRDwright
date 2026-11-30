"""生成任务的实时事件流深模块（票 #108 收拢 `job_bus` / `job_events` / `job_runtime_events` / `job_snapshot`）。

## 模块职责（单一真源）

本模块统一掌管「生成过程怎么流到客户端、断线怎么续读、刷新怎么补快照」四件耦合在一起的事：

1. **轻量唤醒总线（`JobBus`）**：只承载「有新事件落盘了」的唤醒信号（每订阅者最多 1 个待处理信号，
   不搬运事件体、内存 O(1)）。数据永远来自 `job_events` 表；唤醒**只在事务提交成功后**发出，
   杜绝未落盘事件提前唤醒订阅者、击穿合并写窗口。
2. **过程日志（`job_events`）**：按游标追加与分页续读、7 天过期清理（不碰权威正文）。
   不再提供零调用的 `cursor_of`。
3. **运行时事件归并与合并写**：`apply_event` 把 `StreamEvent` 归并进 `JobRuntime`；
   `maybe_flush` 按「≤300ms 或增量 >4KB」与进度列同一笔事务落盘，提交后清缓冲并唤醒读者。
4. **同构快照（`snapshot_from_runtime` / `snapshot_from_row`）**：内存运行时与 DB 行走
   同一份 `_build_snapshot` 构造器，键集合逐字一致。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlmodel import Session

from backend.core.clock import utc_now
from backend.core.contracts import StreamEvent
from backend.core.engine import session_scope
from backend.core.errors import ErrorCode
from backend.core.request_context import current_request_id
from backend.repositories.generation_job_repo import ACTIVE_STATUSES, GenerationJobRepository
from backend.repositories.job_event_repo import DEFAULT_PAGE, JobEventRepository
from backend.services.jobs import state as job_state
from backend.services.jobs.product_kind import target_product_kind

if TYPE_CHECKING:
    from backend.core.models import JobEvent
    from backend.services.jobs.runtime import JobRuntime

logger = logging.getLogger(__name__)

# 订阅结束的哨兵：读端见到它即退出循环。
CLOSE_SENTINEL: None = None

# 过程日志允许的 `kind` 取值 == 对外 SSE 事件种类（`snapshot` 由快照列现算，不进表）。
EVENT_KINDS: frozenset[str] = frozenset(
    {
        "status",
        "chunk",
        "part",
        "stage",
        "stage_chunk",
        "review",
        "error",
        "done",
        "run_summary",
    }
)

# 终态之后过程日志的保留期（天）。
RETENTION_DAYS = 7

# 订阅的轮询节拍（秒）：没有唤醒时靠它兜底推进；订阅侧仅在超时触发时替卡住的写者补写。
POLL_SECONDS = 0.25

# 合并写的节奏：距上次 flush 超过该秒数，或 live_buffer 增量超过该字节数，就写一次。
_FLUSH_INTERVAL_SECONDS = 0.3
_FLUSH_BYTES = 4096


# ---------------------------------------------------------------------------
# 1. 轻量唤醒原语（只叫醒，不搬运事件体）
# ---------------------------------------------------------------------------


class JobBus:
    """按 `job_id` 分组的进程内轻量唤醒总线。

    队列里只放两种信号：`True`（有新落盘事件可去读表）与 `None`（任务结束哨兵）。
    `wake()` 仅在队列为空时投递一次 `True`，天然合并高频唤醒、内存 O(1)。
    """

    def __init__(self) -> None:
        self._subscribers: dict[int, set[asyncio.Queue]] = {}

    def subscribe(self, job_id: int) -> asyncio.Queue:
        """为某任务新增一个唤醒队列（必须在事件循环内调用）。"""
        queue: asyncio.Queue = asyncio.Queue(maxsize=0)
        self._subscribers.setdefault(job_id, set()).add(queue)
        return queue

    def unsubscribe(self, job_id: int, queue: asyncio.Queue) -> None:
        """移除一个订阅者（幂等）。"""
        subscribers = self._subscribers.get(job_id)
        if not subscribers:
            return
        subscribers.discard(queue)
        if not subscribers:
            self._subscribers.pop(job_id, None)

    def wake(self, job_id: int) -> None:
        """唤醒该任务的全部订阅者去读表（仅在事件事务提交后调用）。"""
        for queue in list(self._subscribers.get(job_id, ())):
            if not queue.empty():
                continue
            try:
                queue.put_nowait(True)
            except asyncio.QueueFull:  # pragma: no cover
                continue

    def close(self, job_id: int) -> None:
        """任务结束：给每个订阅者放哨兵 `None` 并清空订阅表。"""
        subscribers = self._subscribers.pop(job_id, None)
        if not subscribers:
            return
        for queue in subscribers:
            try:
                queue.put_nowait(CLOSE_SENTINEL)
            except asyncio.QueueFull:  # pragma: no cover
                continue

    def reset_for_tests(self) -> None:
        """清空全部订阅表（测试夹具专用）。"""
        self._subscribers.clear()


# 模块级单例：进程内唯一的任务唤醒总线
job_bus = JobBus()


# ---------------------------------------------------------------------------
# 2. 过程事件序列化、读写与过期清理
# ---------------------------------------------------------------------------


def payload_of(event: StreamEvent) -> str:
    """把一个事件序列化成 `job_events.payload`（与 `StreamEvent` 三字段一一对应）。"""
    return json.dumps(
        {"content": event.content, "data": event.data, "code": event.code},
        ensure_ascii=False,
    )


def event_of(row: JobEvent) -> StreamEvent | None:
    """把一行事件还原成 `StreamEvent`；坏行（未知 kind / 非法 JSON）返回 `None`。"""
    kind = str(row.kind)
    if kind not in EVENT_KINDS:
        logger.warning(
            "跳过未知种类的事件行",
            extra={"event": "job_events.unknown_kind", "job_id": row.job_id, "kind": kind},
        )
        return None
    try:
        body = json.loads(row.payload or "{}")
    except (json.JSONDecodeError, TypeError):
        logger.warning(
            "跳过坏事件行",
            extra={"event": "job_events.bad_payload", "job_id": row.job_id, "id": row.id},
        )
        return None
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    code = body.get("code")
    return StreamEvent(
        type=kind,  # type: ignore[arg-type]
        content=str(body.get("content") or ""),
        data=data if isinstance(data, dict) else {},
        code=code if isinstance(code, str) and code else None,
        event_id=int(row.id or 0),
    )


def record(runtime: JobRuntime, event: StreamEvent) -> None:
    """把一条过程事件记进运行时的待写缓冲（纯内存，不碰库、不唤醒）。"""
    if event.type not in EVENT_KINDS:
        return
    runtime.pending_events.append(event)


def flush_pending(
    runtime: JobRuntime, session: Session, *, extra: tuple[StreamEvent, ...] = ()
) -> int:
    """在调用方的事务里把待写事件 + `extra` 落盘，返回本批最后的游标。"""
    events = list(runtime.pending_events) + list(extra)
    if not events:
        return runtime.last_event_id
    rows = [{"kind": event.type, "payload": payload_of(event)} for event in events]
    return JobEventRepository(session).append(runtime.job_id, rows)


def mark_flushed(runtime: JobRuntime, cursor: int) -> None:
    """事务提交之后清空待写缓冲，并推进游标。"""
    runtime.pending_events.clear()
    if cursor > runtime.last_event_id:
        runtime.last_event_id = cursor


def read_after(
    job_id: int, cursor: int, *, limit: int = DEFAULT_PAGE
) -> tuple[list[StreamEvent], int]:
    """按游标读一批事件，返回 `(事件列表, 本页最后一条 id)`。"""
    with session_scope() as session:
        rows = JobEventRepository(session).list_after(job_id, cursor, limit=limit)
        page_last = int(rows[-1].id or 0) if rows else cursor
        events = [event_of(row) for row in rows]
    return [event for event in events if event is not None], page_last


def purge_expired_events(
    *, retention_days: int = RETENTION_DAYS, now: datetime | None = None
) -> int:
    """清理超过保留期的终态任务过程日志，返回删除行数（不动权威正文）。"""
    moment = now or utc_now()
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    cutoff = moment - timedelta(days=retention_days)
    with session_scope() as session:
        deleted = JobEventRepository(session).prune(cutoff=cutoff.isoformat())
    logger.info(
        "清理过期过程日志",
        extra={
            "event": "job_events.purged",
            "deleted": deleted,
            "retention_days": retention_days,
            "cutoff": cutoff.isoformat(),
        },
    )
    return deleted


# ---------------------------------------------------------------------------
# 3. 运行时事件应用、正文拼装与合并写（提交后唤醒）
# ---------------------------------------------------------------------------


def apply_event(runtime: JobRuntime, event: StreamEvent) -> None:
    """把一个事件应用到内存运行时（同步、无 await）。"""
    event_type = event.type
    if event_type == "chunk":
        runtime.live_buffer += event.content
    elif event_type == "stage_chunk":
        stage = str(event.data.get("stage", ""))
        if stage and stage != runtime.phase:
            runtime.stage_text = ""
            runtime.phase = stage
            runtime.meter.set_phase(stage)
        runtime.stage_text += event.content
    elif event_type == "part":
        text = str(event.data.get("text", ""))
        if event.data.get("replace") is True:
            runtime.finalized_parts = [text]
            runtime.live_buffer = ""
            return
        runtime.finalized_parts.append(text)
        runtime.live_buffer = ""
    elif event_type == "stage":
        stage = str(event.data.get("stage", ""))
        if stage != runtime.phase:
            runtime.stage_text = ""
        runtime.phase = stage
        runtime.meter.set_phase(runtime.phase)
        if stage in ("outlining", "writing", "reviewing", "rewriting", "done"):
            logger.info(
                "生成阶段推进：%s",
                stage,
                extra={
                    "event": "job.stage",
                    "job_id": runtime.job_id,
                    "user_id": runtime.owner_id,
                    "kind": runtime.kind,
                    "stage": stage,
                    "request_id": current_request_id(),
                },
            )
    elif event_type == "review":
        data = event.data if isinstance(event.data, dict) else {}
        runtime.review_attempted = runtime.review_attempted or bool(data.get("attempted"))
        verdict = str(data.get("verdict") or "").strip().lower()
        runtime.review = dict(data) if verdict in ("pass", "revise") else None
    elif event_type == "error":
        job_state.note_failure(
            runtime,
            error_code=event.code or ErrorCode.INTERNAL_ERROR.value,
            error_message=event.content,
        )
        logger.warning(
            "生成链路报错",
            extra={
                "event": "job.error",
                "job_id": runtime.job_id,
                "user_id": runtime.owner_id,
                "kind": runtime.kind,
                "error_code": runtime.error_code,
                "request_id": current_request_id(),
            },
        )
    elif event_type == "done":
        runtime.final_reply = str(event.data.get("reply", ""))
        runtime.partial = bool(event.data.get("partial"))
        pending = event.data.get("pending_items")
        runtime.pending_items = pending if isinstance(pending, list) else []
        if runtime.kind == "chat":
            asks = event.data.get("clarification_asks")
            runtime.chat_asks = asks if isinstance(asks, list) else []
            calls = event.data.get("tool_calls")
            runtime.chat_tool_calls = calls if isinstance(calls, list) else []
            runtime.chat_conversation_id = str(event.data.get("conversation_id") or "")


def finalized_text(runtime: JobRuntime) -> str:
    """已定稿正文（不含实时缓冲）。"""
    return "".join(runtime.finalized_parts)


def draft_of(runtime: JobRuntime) -> str:
    """尽力还原的完整正文：已定稿部分 + 实时缓冲。"""
    return finalized_text(runtime) + runtime.live_buffer


def _live_len(runtime: JobRuntime) -> int:
    return len(runtime.live_buffer)


def flush_now(runtime: JobRuntime, *, progress: bool = True, wake: bool = True) -> int:
    """立刻合并写一笔，提交成功后清缓冲并按需唤醒订阅者。

    唤醒信号**严格在事务提交之后**发出，杜绝未落盘数据提前惊醒订阅者击穿合并写。
    """
    had_events = bool(runtime.pending_events)
    with session_scope() as session:
        cursor = flush_pending(runtime, session)
        if progress:
            GenerationJobRepository(session).persist_progress(
                runtime.owner_id,
                runtime.job_id,
                draft_content=draft_of(runtime),
                phase=runtime.phase,
                pending_items=runtime.pending_items,
            )
    mark_flushed(runtime, cursor)
    if progress:
        runtime.last_flush_at = time.monotonic()
        runtime.flushed_len = _live_len(runtime)
    if wake and had_events:
        job_bus.wake(runtime.job_id)
    return cursor


def maybe_flush(runtime: JobRuntime) -> None:
    """按「≤300ms 或增量 >4KB」的节奏合并写一次（进度列 + 过程事件 + 提交后唤醒）。"""
    now = time.monotonic()
    grew = _live_len(runtime) - runtime.flushed_len
    if grew >= _FLUSH_BYTES or (now - runtime.last_flush_at) >= _FLUSH_INTERVAL_SECONDS:
        flush_now(runtime, progress=True, wake=True)


def summary_data(runtime: JobRuntime, status: str) -> dict[str, Any]:
    """组装完整的 `run_summary`（事件与落库 `generation_jobs.usage` 同源）。"""
    duration_ms = int(max(0.0, time.monotonic() - runtime.started_at) * 1000)
    return {
        "kind": runtime.kind,
        "status": status,
        "duration_ms": duration_ms,
        **runtime.meter.usage(),
        "injected_skills": runtime.skill_refs,
        "partial": runtime.partial,
    }


def run_summary_event(data: dict[str, Any]) -> StreamEvent:
    """由汇总数据构造 `run_summary` 事件。"""
    return StreamEvent(type="run_summary", content="", data=data)


# ---------------------------------------------------------------------------
# 4. 容错解析与同构快照（内存与 DB 快照键集合完全一致）
# ---------------------------------------------------------------------------


def parse_usage(raw: Any) -> dict[str, Any] | None:
    """解析 `generation_jobs.usage` 里存的 JSON；缺失或非法时返回 `None`。"""
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _load_pending_items(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _load_immutable_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _load_skill_refs(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _elapsed_ms_from_row(row: dict[str, Any]) -> int:
    try:
        created = datetime.fromisoformat(str(row.get("created_at") or ""))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        end = (
            utc_now()
            if row.get("status") in ACTIVE_STATUSES
            else datetime.fromisoformat(str(row.get("updated_at") or ""))
        )
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        return int(max(0.0, (end - created).total_seconds()) * 1000)
    except (ValueError, TypeError):
        return 0


def _build_snapshot(
    *,
    job_id: Any,
    kind: str,
    doc_kind: str | None,
    status: str,
    phase: str,
    finalized: str,
    live_buffer: str,
    stage_text: str,
    solution_id: int | None,
    error_code: str,
    error_message: str,
    pending_items: list[dict[str, Any]],
    partial: bool,
    elapsed_ms: int,
    next_run_at: str,
    request_params: dict[str, Any],
    config_snapshot: dict[str, Any],
    skill_refs: list[dict[str, Any]],
) -> StreamEvent:
    """内存快照与 DB 兜底快照的唯一构造器：保证两路对外字段集合逐字一致。"""
    return StreamEvent(
        type="snapshot",
        content="",
        data={
            "job_id": job_id,
            "kind": kind,
            "doc_kind": doc_kind,
            "status": status,
            "phase": phase,
            "finalized_text": finalized,
            "live_buffer": live_buffer,
            "stage_text": stage_text,
            "solution_id": solution_id,
            "error_code": error_code,
            "error_message": error_message,
            "pending_items": pending_items,
            "partial": partial,
            "elapsed_ms": elapsed_ms,
            "next_run_at": next_run_at,
            "request_params": request_params,
            "config_snapshot": config_snapshot,
            "skill_refs": skill_refs,
        },
    )


def snapshot_from_runtime(runtime: JobRuntime) -> StreamEvent:
    """由内存运行时构造同构 `snapshot` 事件。"""
    return _build_snapshot(
        job_id=runtime.job_id,
        kind=runtime.kind,
        doc_kind=target_product_kind(runtime.kind, runtime.request),
        status=runtime.status,
        phase=runtime.phase,
        finalized=finalized_text(runtime),
        live_buffer=runtime.live_buffer,
        stage_text=runtime.stage_text,
        solution_id=runtime.solution_id,
        error_code=runtime.error_code,
        error_message=runtime.error_message,
        pending_items=runtime.pending_items,
        partial=runtime.partial,
        elapsed_ms=int(max(0.0, time.monotonic() - runtime.started_at) * 1000),
        next_run_at="",
        request_params=dict(runtime.request),
        config_snapshot=dict(runtime.config_snapshot),
        skill_refs=list(runtime.skill_refs),
    )


def snapshot_from_row(row: dict[str, Any]) -> StreamEvent:
    """由 DB 行构造同构 `snapshot` 事件（运行时未命中时的兜底）。"""
    usage = parse_usage(row.get("usage")) or {}
    return _build_snapshot(
        job_id=row.get("id"),
        kind=str(row.get("kind") or ""),
        doc_kind=row.get("doc_kind") or None,
        status=str(row.get("status") or ""),
        phase=str(row.get("phase") or ""),
        finalized=str(row.get("draft_content") or ""),
        live_buffer="",
        stage_text="",
        solution_id=row.get("solution_id"),
        error_code=str(row.get("error_code") or ""),
        error_message=str(row.get("error_message") or ""),
        pending_items=_load_pending_items(row.get("pending_items")),
        partial=bool(usage.get("partial")),
        elapsed_ms=_elapsed_ms_from_row(row),
        next_run_at=str(row.get("next_run_at") or ""),
        request_params=_load_immutable_object(row.get("request_params")),
        config_snapshot=_load_immutable_object(row.get("config_snapshot")),
        skill_refs=_load_skill_refs(row.get("skill_refs")),
    )
