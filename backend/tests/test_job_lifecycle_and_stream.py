"""生成任务生命周期与实时事件流双脑收拢（票 #108 / T3）的行为测试。

全部经「造单 → 登记 → 派发 → 订阅」公开接缝断言，钉住本票根治的 6 条不变量：
1. **合并写不被订阅者击穿**：30 条短增量在 300ms / 4KB 窗口内连发且有活跃订阅者，
   `INSERT INTO job_events` 合并为极少次提交（不再每条 chunk 一次事务），同时订阅者
   完整收到全部事件。
2. **`rows == 0` 绝不污染内存**：条件写未命中任何行时，不修改内存运行时的
   `status` / `cancelled` / `error_code`。
3. **消除幽灵 `cancelling`**：`REQUEST_CANCEL` 命中运行中任务后，内存 `status`
   同步进入 `cancelling`，随后的 `SUPERSEDE` 不得覆写其 `superseded` 标记。
4. **提交后自动结算内存（消灭手动 `settle_after_commit`）**：外部事务回滚不结算、
   提交后自动结算，无需调用方额外配对调用。
5. **`job_state.cancel(..., force=True)` 封口管理员强取消**：一步落 `cancelled` 并清租约、
   同步置内存取消意图，`admin_service` 不再保留 `_force_cancel` 穿透。
6. **单一实时事件流模块与同构快照**：`job_stream` 合并四碎片模块，内存快照与 DB 快照
   通过 `open_stream` 返回的字段集合逐字一致，零调用 `cursor_of` 与 5 个旧碎片文件均已删除。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, AsyncIterator

import pytest
from conftest import job_get, register, users
from sqlalchemy import event

from backend.core.contracts import StreamEvent
from backend.core.engine import get_engine
from backend.repositories.generation_job_repo import (
    STATUS_CANCELLED,
    STATUS_CANCELLING,
    STATUS_RUNNING,
)
from backend.services import admin_service
from backend.services import jobs as job_service
from backend.services.jobs import state as job_state
from backend.services.jobs import stream as job_stream
from backend.services.jobs.ticket import start_registered_job
from ticket_support import build_and_register

_SERVICES_DIR = Path(__file__).resolve().parents[1] / "src" / "backend" / "services"


def _alice_id() -> int:
    user = users.get_by_username("alice")
    assert user is not None
    return int(user["id"])


@pytest.fixture
def alice(client: Any) -> int:
    register(client)
    return _alice_id()


def _runtime_of(job_id: int) -> Any:
    """经包内 `runner._running_runtimes()` 定位在途任务运行时（白盒状态机回归）。"""
    from backend.services.jobs import runner

    for rt in runner._running_runtimes():  # noqa: SLF001 - 白盒回归
        if rt.job_id == job_id:
            return rt
    return None


# ---------------------------------------------------------------------------
# 1. 合并写不被订阅者击穿
# ---------------------------------------------------------------------------


def test_rapid_chunks_coalesce_with_active_subscriber(alice: int) -> None:
    """30 条短 chunk 连续吐出且订阅者在线时，不许每条 chunk 触发一次 job_events INSERT。"""

    async def _fast_stream() -> AsyncIterator[StreamEvent]:
        yield StreamEvent(type="stage", content="", data={"stage": "writing"})
        for idx in range(30):
            yield StreamEvent(type="chunk", content=f"字{idx:02d}")
            await asyncio.sleep(0)
        reply = "".join(f"字{idx:02d}" for idx in range(30))
        yield StreamEvent(type="done", content="", data={"reply": reply, "pending_items": []})

    insert_count = 0

    def _on_execute(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal insert_count
        upper = statement.lstrip().upper()
        if upper.startswith("INSERT INTO JOB_EVENTS"):
            insert_count += 1

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", _on_execute)
    try:

        async def _run() -> list[StreamEvent]:
            reg = build_and_register(
                owner_id=alice,
                solution_id=None,
                kind="prd",
                request={},
                event_stream_source=lambda _k, _r: _fast_stream(),
            )
            start_registered_job(reg)
            return [ev async for ev in job_service.open_stream(alice, reg.job_id)]

        events = asyncio.run(_run())
    finally:
        event.remove(engine, "before_cursor_execute", _on_execute)

    chunks = [ev.content for ev in events if ev.type == "chunk"]
    snapshot = next(ev for ev in events if ev.type == "snapshot")
    combined = snapshot.data["finalized_text"] + snapshot.data["live_buffer"] + "".join(chunks)
    assert combined == "".join(f"字{idx:02d}" for idx in range(30))
    assert insert_count <= 4, f"合并写被订阅者击穿：30 条短增量触发了 {insert_count} 次 job_events INSERT"


# ---------------------------------------------------------------------------
# 2. rows == 0 绝不改内存 & 3. 消除幽灵 cancelling
# ---------------------------------------------------------------------------


def test_discarded_transition_never_mutates_runtime_memory(alice: int) -> None:
    """条件写影响 0 行时，内存运行时的 status / cancelled / error_code 必须纹丝不动。"""

    async def _run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def _gated(_k: str, _r: dict[str, Any]) -> AsyncIterator[StreamEvent]:
            started.set()
            await release.wait()
            yield StreamEvent(type="done", content="", data={"reply": "ok", "pending_items": []})

        reg = build_and_register(
            owner_id=alice,
            solution_id=None,
            kind="prd",
            request={},
            event_stream_source=_gated,
        )
        start_registered_job(reg)
        await started.wait()

        rt = _runtime_of(reg.job_id)
        assert rt is not None
        row = job_get(alice, reg.job_id)
        try:
            # 另一路径先把库行落成 succeeded（绕过 rt 模拟跨进程/并发收尾）
            first = job_state.transition(
                job_state.JobEvent.SUCCEED,
                job_state.job_scope(alice, reg.job_id),
                payload=job_state.FinishPayload(draft_content="正文"),
                lease_token=row["lease_token"],
            )
            assert first.applied is True

            # 迟到的 FAIL 与 REQUEST_CANCEL 改到 0 行，绝不许改写内存中的运行态
            rt.status = STATUS_RUNNING
            rt.cancelled = False
            rt.error_code = ""
            late_fail = job_state.transition(
                job_state.JobEvent.FAIL,
                job_state.job_scope(alice, reg.job_id),
                runtime=rt,
                payload=job_state.FinishPayload(draft_content="迟到"),
                error_code="LLM_UPSTREAM_ERROR",
                error_message="迟到的错误",
            )
            assert late_fail.rows == 0
            assert rt.status == STATUS_RUNNING
            assert rt.error_code == ""

            late_cancel = job_state.transition(
                job_state.JobEvent.REQUEST_CANCEL,
                job_state.job_scope(alice, reg.job_id),
                runtime=rt,
                error_message="迟到的取消",
            )
            assert late_cancel.rows == 0
            assert rt.cancelled is False
            assert rt.status == STATUS_RUNNING
        finally:
            release.set()
            if rt.task is not None:
                await rt.task

    asyncio.run(_run())


def test_request_cancel_sets_memory_cancelling_and_blocks_supersede(alice: int) -> None:
    """运行中任务收到取消请求后，内存 status 同步变 cancelling，后续 SUPERSEDE 不染 superseded。"""

    async def _run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def _gated(_k: str, _r: dict[str, Any]) -> AsyncIterator[StreamEvent]:
            started.set()
            await release.wait()
            yield StreamEvent(type="done", content="", data={"reply": "ok", "pending_items": []})

        reg = build_and_register(
            owner_id=alice,
            solution_id=None,
            kind="prd",
            request={},
            event_stream_source=_gated,
        )
        start_registered_job(reg)
        await started.wait()

        rt = _runtime_of(reg.job_id)
        assert rt is not None
        try:
            assert job_service.cancel_job(alice, reg.job_id, message="用户停止") is True
            assert rt.status == STATUS_CANCELLING
            assert rt.cancelled is True

            sup = job_state.transition(
                job_state.JobEvent.SUPERSEDE,
                job_state.supersede_scope(alice, None, "prd"),
            )
            assert sup.rows == 0
            assert rt.superseded is False
            assert rt.status == STATUS_CANCELLING
            assert job_get(alice, reg.job_id)["status"] == STATUS_CANCELLING
        finally:
            release.set()
            if rt.task is not None:
                await rt.task

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. 事务提交后自动结算内存（回滚不结算） & 5. cancel(..., force=True)
# ---------------------------------------------------------------------------


def test_unit_of_work_auto_settles_on_commit_and_skips_on_rollback(alice: int) -> None:
    """外部事务内调 transition 不再需要手动 settle_after_commit；回滚时内存不动。"""

    async def _run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def _gated(_k: str, _r: dict[str, Any]) -> AsyncIterator[StreamEvent]:
            started.set()
            await release.wait()
            yield StreamEvent(type="done", content="", data={"reply": "ok", "pending_items": []})

        reg = build_and_register(
            owner_id=alice,
            solution_id=None,
            kind="prd",
            request={},
            event_stream_source=_gated,
        )
        start_registered_job(reg)
        await started.wait()

        rt = _runtime_of(reg.job_id)
        assert rt is not None
        try:
            with pytest.raises(RuntimeError, match="boom"):
                with job_state.unit_of_work() as session:
                    job_state.transition(
                        job_state.JobEvent.REQUEST_CANCEL,
                        job_state.job_scope(alice, reg.job_id),
                        runtime=rt,
                        error_message="应被回滚",
                        session=session,
                    )
                    assert rt.cancelled is False
                    raise RuntimeError("boom")
            assert rt.cancelled is False
            assert rt.status == STATUS_RUNNING

            with job_state.unit_of_work() as session:
                job_state.transition(
                    job_state.JobEvent.REQUEST_CANCEL,
                    job_state.job_scope(alice, reg.job_id),
                    runtime=rt,
                    error_message="自动结算",
                    session=session,
                )
                assert rt.cancelled is False
            assert rt.cancelled is True
            assert rt.status == STATUS_CANCELLING
        finally:
            release.set()
            if rt.task is not None:
                await rt.task

    asyncio.run(_run())


def test_force_cancel_settles_db_and_memory_without_admin_bypass(alice: int) -> None:
    """`job_service.cancel_job(..., force=True)` 一步落 cancelled、清租约并置内存取消意图。"""
    assert not hasattr(admin_service, "_force_cancel"), "admin_service._force_cancel 应退役"

    async def _run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def _gated(_k: str, _r: dict[str, Any]) -> AsyncIterator[StreamEvent]:
            started.set()
            await release.wait()
            yield StreamEvent(type="done", content="", data={"reply": "ok", "pending_items": []})

        reg = build_and_register(
            owner_id=alice,
            solution_id=None,
            kind="prd",
            request={},
            event_stream_source=_gated,
        )
        start_registered_job(reg)
        await started.wait()

        rt = _runtime_of(reg.job_id)
        assert rt is not None
        try:
            changed = job_service.cancel_job(
                alice, reg.job_id, message="管理员强停", force=True
            )
            assert changed is True
            assert rt.cancelled is True
            assert rt.status == STATUS_CANCELLED
            row = job_get(alice, reg.job_id)
            assert row["status"] == STATUS_CANCELLED
            assert (row["lease_owner"], row["lease_token"], row["lease_expire_at"]) == ("", "", "")
        finally:
            release.set()
            if rt.task is not None:
                await rt.task

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. 单一实时事件流模块、同构快照与碎片清理
# ---------------------------------------------------------------------------


def test_job_stream_unifies_snapshot_shape_and_removes_fragments(alice: int) -> None:
    """4 个事件碎片模块合并为 job_stream、job_backoff 折进 job_state，且内存与 DB 快照键一致。"""
    for retired in (
        "job_backoff.py",
        "job_bus.py",
        "job_events.py",
        "job_runtime_events.py",
        "job_snapshot.py",
    ):
        assert not (_SERVICES_DIR / retired).exists(), f"碎片模块 {retired} 应当已合并删除"
    assert not hasattr(job_stream, "cursor_of"), "零调用的 cursor_of 应当已删除"

    async def _run() -> tuple[StreamEvent, StreamEvent]:
        started = asyncio.Event()
        release = asyncio.Event()

        async def _gated(_k: str, _r: dict[str, Any]) -> AsyncIterator[StreamEvent]:
            yield StreamEvent(type="chunk", content="前半段")
            started.set()
            await release.wait()
            yield StreamEvent(type="done", content="", data={"reply": "前半段", "pending_items": []})

        reg = build_and_register(
            owner_id=alice,
            solution_id=None,
            kind="prd",
            request={},
            event_stream_source=_gated,
        )
        start_registered_job(reg)
        await started.wait()

        # 运行中订阅拿到内存快照
        mem_snap: StreamEvent | None = None
        async for ev in job_service.open_stream(alice, reg.job_id):
            if ev.type == "snapshot":
                mem_snap = ev
                break
        assert mem_snap is not None

        # 放行并等待后台协程结束（运行时已摘除），再次订阅拿到 DB 兜底快照
        rt = _runtime_of(reg.job_id)
        release.set()
        if rt is not None and rt.task is not None:
            await rt.task

        db_events = [ev async for ev in job_service.open_stream(alice, reg.job_id)]
        db_snap = next(ev for ev in db_events if ev.type == "snapshot")
        return mem_snap, db_snap

    mem_snap, db_snap = asyncio.run(_run())
    assert set(mem_snap.data.keys()) == set(db_snap.data.keys()), (
        f"内存快照与 DB 快照键集合不一致：{set(mem_snap.data.keys()) ^ set(db_snap.data.keys())}"
    )
