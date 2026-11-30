"""单进程后台调度循环：三个维护单元的生产调用者（票 #112 迁入 `services/jobs` 包内）。

按周期驱动「领到期任务（`claimer.claim_once`）→ 收口过期租约（`recovery.recover_once`）
→ 清理过期过程日志（`stream.purge_expired_events`）」，派发前复用 `ticket.rebuild_ticket_for_resume`
重建任务单。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from backend.core.config import Settings, get_settings
from backend.core.errors import AppError, ErrorCode
from backend.services.jobs import (
    claimer as job_claimer,
    recovery as job_recovery,
    state as job_state,
    stream as job_stream,
    ticket as job_ticket,
)
from backend.services.jobs.ticket import (
    MESSAGE_JOB_ROW_GONE,
    MESSAGE_UNRESUMABLE_KIND,
    RESUMABLE_KINDS,
    RegisteredJobTicket,
    dispatch_registered,
    rebuild_ticket_for_resume,
)

logger = logging.getLogger(__name__)

MESSAGE_TICKET_FAILED = "重新组装任务单失败，任务已中断"


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """一轮领取里某一条任务的去向（派发成功 / 重建失败后已判失败）。"""

    job_id: int
    owner_id: int
    kind: str
    dispatched: bool
    detail: str = ""


def _resume_ticket(lease: job_claimer.Lease) -> RegisteredJobTicket:
    """复用 `ticket.rebuild_ticket_for_resume` 按库行重建任务单。"""
    return rebuild_ticket_for_resume(lease)


def _fail_lease(lease: job_claimer.Lease, *, error_code: str, error_message: str) -> None:
    """把一条已经领到、但无法派发的任务经状态机收成失败。"""
    job_state.transition(
        job_state.JobEvent.FAIL,
        job_state.job_scope(lease.owner_id, lease.job_id),
        payload=job_state.FinishPayload(),
        error_code=error_code,
        error_message=error_message,
        lease_token=lease.token,
    )


class JobScheduler:
    """三个周期任务的所有者：`start()` 起、`stop()` 停，中间只做补漏。"""

    def __init__(
        self,
        *,
        claim_interval: float,
        recovery_interval: float,
        purge_interval: float,
        claim_batch: int = 5,
    ) -> None:
        self._claim_interval = claim_interval
        self._recovery_interval = recovery_interval
        self._purge_interval = purge_interval
        self._claim_batch = claim_batch
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def running(self) -> bool:
        """是否还有周期任务在跑（`stop()` 之后恒为 False）。"""
        return any(not task.done() for task in self._tasks)

    @property
    def tasks(self) -> tuple[asyncio.Task[None], ...]:
        """当前持有的周期任务（用例据此断言关闭后没有悬挂 task）。"""
        return tuple(self._tasks)

    def start(self) -> None:
        """在当前事件循环里起三个周期任务。"""
        if self._tasks:
            raise RuntimeError("调度循环已经在跑：先 stop() 再 start()")
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._claim_loop(), name="job-scheduler-claim"),
            loop.create_task(self._recovery_loop(), name="job-scheduler-recovery"),
            loop.create_task(self._purge_loop(), name="job-scheduler-purge"),
        ]
        logger.info(
            "调度循环已启动",
            extra={
                "event": "scheduler.started",
                "claim_interval": self._claim_interval,
                "recovery_interval": self._recovery_interval,
                "purge_interval": self._purge_interval,
                "claim_batch": self._claim_batch,
            },
        )

    async def stop(self) -> None:
        """取消并等三个周期任务真的退出（不留悬挂 task）。"""
        tasks, self._tasks = self._tasks, []
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        logger.info(
            "调度循环已退出",
            extra={"event": "scheduler.stopped", "tasks": len(tasks)},
        )

    async def _claim_loop(self) -> None:
        while True:
            await asyncio.sleep(self._claim_interval)
            await self._guarded("claim", self.run_once)

    async def _recovery_loop(self) -> None:
        while True:
            await asyncio.sleep(self._recovery_interval)
            await self._guarded("recovery", self.recover_expired)

    async def _purge_loop(self) -> None:
        while True:
            await asyncio.sleep(self._purge_interval)
            await self._guarded("purge", self.purge_events)

    @staticmethod
    async def _guarded(step: str, action: Callable[[], Awaitable[Any]]) -> None:
        """跑一轮；任何异常都只留痕、不打断循环（取消信号照旧向上抛）。"""
        try:
            await action()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 一轮写失败不该让循环静默死掉
            logger.warning(
                "调度循环的一轮失败，下一轮继续",
                exc_info=True,
                extra={"event": "scheduler.round_failed", "step": step},
            )

    async def run_once(self) -> list[DispatchOutcome]:
        """领一批到期的排队任务并派发，返回各自的去向。"""
        leases = await asyncio.to_thread(job_claimer.claim_once, self._claim_batch)
        outcomes = [await self._dispatch(lease) for lease in leases]
        if outcomes:
            logger.info(
                "调度循环领取了一轮任务",
                extra={
                    "event": "scheduler.claimed",
                    "claimed": len(outcomes),
                    "dispatched": sum(1 for item in outcomes if item.dispatched),
                },
            )
        return outcomes

    async def _dispatch(self, lease: job_claimer.Lease) -> DispatchOutcome:
        """把一条领到的任务派发出去；重建任务单失败就地判失败。"""
        try:
            ticket = await asyncio.to_thread(job_ticket.rebuild_ticket_for_resume, lease)
        except AppError as exc:
            await asyncio.to_thread(
                _fail_lease, lease, error_code=exc.code.value, error_message=exc.message
            )
            logger.warning(
                "调度循环领到的任务无法派发，已按失败收口",
                extra={
                    "event": "scheduler.dispatch_failed",
                    "job_id": lease.job_id,
                    "user_id": lease.owner_id,
                    "kind": lease.kind,
                    "error_code": exc.code.value,
                },
            )
            return DispatchOutcome(
                job_id=lease.job_id,
                owner_id=lease.owner_id,
                kind=lease.kind,
                dispatched=False,
                detail=exc.message,
            )
        except Exception:  # noqa: BLE001 - 读库 / 组装出意外同样要收口，不能留尸体
            await asyncio.to_thread(
                _fail_lease,
                lease,
                error_code=ErrorCode.INTERNAL_ERROR.value,
                error_message=MESSAGE_TICKET_FAILED,
            )
            logger.warning(
                "调度循环重建任务单出意外，已按失败收口",
                exc_info=True,
                extra={
                    "event": "scheduler.dispatch_failed",
                    "job_id": lease.job_id,
                    "user_id": lease.owner_id,
                    "kind": lease.kind,
                },
            )
            return DispatchOutcome(
                job_id=lease.job_id,
                owner_id=lease.owner_id,
                kind=lease.kind,
                dispatched=False,
                detail=MESSAGE_TICKET_FAILED,
            )

        dispatch_registered(ticket, lease)
        return DispatchOutcome(
            job_id=lease.job_id,
            owner_id=lease.owner_id,
            kind=lease.kind,
            dispatched=True,
        )

    async def recover_expired(self) -> job_recovery.RecoveryReport:
        """收口一批过期租约 / 取消中的任务（一轮）。"""
        return await asyncio.to_thread(job_recovery.recover_once)

    async def purge_events(self) -> int:
        """清理一批超过保留期的过程日志，返回删除行数（一轮）。"""
        return await asyncio.to_thread(job_stream.purge_expired_events)


_active: JobScheduler | None = None


def active() -> JobScheduler | None:
    """当前在跑的调度循环；没有起（配置关闭 / 已停止）时返回 None。"""
    return _active


def start(settings: Settings | None = None) -> JobScheduler | None:
    """按配置起循环；`job_scheduler_enabled` 为 false 时返回 None。"""
    global _active
    config = settings or get_settings()
    if not config.job_scheduler_enabled:
        logger.info(
            "调度循环按配置未启用",
            extra={"event": "scheduler.disabled"},
        )
        return None
    if _active is not None:
        raise RuntimeError("本进程已经有一个调度循环在跑")
    scheduler = JobScheduler(
        claim_interval=config.job_scheduler_claim_interval,
        recovery_interval=config.job_scheduler_recovery_interval,
        purge_interval=config.job_scheduler_purge_interval,
        claim_batch=config.job_scheduler_claim_batch,
    )
    scheduler.start()
    _active = scheduler
    return scheduler


async def stop(scheduler: JobScheduler | None = None) -> None:
    """停掉给定的（或当前进程里的那个）循环，并清空观测句柄。"""
    global _active
    target = scheduler if scheduler is not None else _active
    if target is not None:
        await target.stop()
    if _active is target:
        _active = None


__all__ = [
    "DispatchOutcome",
    "JobScheduler",
    "MESSAGE_JOB_ROW_GONE",
    "MESSAGE_TICKET_FAILED",
    "MESSAGE_UNRESUMABLE_KIND",
    "RESUMABLE_KINDS",
    "active",
    "start",
    "stop",
]
