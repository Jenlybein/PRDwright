"""任务收尾与终态落库（`job_service` 的拆分子模块）。

`_finalize` 置终态、落用量、写正文 / 写审核结论、广播 `run_summary`；
`_document_kind` / `_regenerates_whole_document` / `_build_derived_from` / `_write_document`
决定「写哪份产物、追加还是就地改」。

## 事务边界（票 #81：原子收尾）

成功收尾的五件事——**宣布成功 / 记一条账 / 写正文新版本 / 写审核结论 / 广播回执**——
全部落在 `_finalize` 的**一个** `session_scope()` 里：

1. `job_state.transition(..., session=session)` 一次条件写占住终态，账本那一笔（#80）
   套在保存点里跟着这一笔走；
2. 正文写入走 `document_store.write_document(..., session=session)`（统一入口，带版本锁）；
3. 重审的结论写入走 `document_store.commit_review(..., session=session)`。

任一步抛错 → 事务整批回滚 → **任务仍是 `running`**（不谎报成功、也不凭空判死），
留一条 `job.closeout_rolled_back` warning，由恢复机制（#82 的租约 / 启动回收）接手。
例外是**重审结论写不进去**：那一次执行的唯一产出就是结论，写不成必须让任务失败并说明
原因——调用方据此再开一笔只落失败的事务（`_ReviewGateFailure`）。**版本锁拒绝**同理：
就地改写撞上「当前版本已经不是我以为那一版」时整批回滚，再以 `CONTENT_CHANGED` 判失败。

## 账本与硬事务的口径取舍（#80 vs #81）

正文与状态是**权威**，账本是**审计**：写正文失败整批回滚（AC1/AC5），而账本写失败
只丢这一行账（`#80` 的保存点口径）。两者在同一个 `job_state.transition(session=...)`
里同时满足——硬事务边界只在正文 / 状态 / 结论，账本用 `SAVEPOINT` 自保。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from backend.core.clock import utc_now_text
from backend.core.contracts import DOCUMENT_KINDS, StreamEvent
from backend.core.digest import content_fingerprint
from backend.core.engine import session_scope
from backend.core.errors import ErrorCode
from backend.core.request_context import current_request_id
from backend.repositories.chat_turn_repo import ChatTurnRepository
from backend.repositories.generation_job_repo import (
    STATUS_CANCELLED,
    STATUS_CANCELLING,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    STATUS_SUPERSEDED,
)
from backend.repositories.solution_repo import SolutionRepository
from backend.services import document_store
from backend.services.jobs import state as job_state, stream as job_stream
from backend.services.jobs.product_kind import target_product_kind

if TYPE_CHECKING:
    from backend.services.jobs.runtime import JobRuntime

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _ReviewWriteFailure:
    """重审收尾没能把结论写进去时，任务该报的失败码与文案。

    `error_code` 存的是 `ErrorCode` 的**取值**（`str`）：任务终态列与 SSE 的
    `error.code` 都是纯字符串，而前端码表按值逐字镜像后端枚举（见 `core/errors.py`）。
    构造处一律写 `ErrorCode.XXX.value`，不在这一层再拼一份字面量。
    """

    error_code: str
    error_message: str


class _ReviewGateFailure(Exception):
    """重审结论写不进去：**必须**把这次收尾改判失败（一次执行的唯一产出没落库）。

    在成功事务内部抛它 → 那一笔（状态 + 账本 + 结论）整批回滚 → 调用方再开一笔只落
    失败的事务，把「为什么没写成」如实写进任务终态与账本。
    """

    def __init__(self, failure: _ReviewWriteFailure) -> None:
        super().__init__(failure.error_message)
        self.failure = failure


class _CloseoutVersionConflict(Exception):
    """正文写入被版本锁拒绝（就地改写的「我以为当前是第几版」已不是当前版本）。

    在成功事务内部抛它 → 整批回滚（任务不进已定稿）→ 调用方再开一笔失败事务，
    以 `CONTENT_CHANGED` + `VERSION_CONFLICT_MESSAGE` 让用户知道该刷新重试。
    """


# 一次收尾的载荷：正文 / 章节 / 用量 / 待确认清单 / token 两列 / 耗时 / 部分完成标记。
# 与 `job_state.FinishPayload` 同形；抽出来是因为一次收尾可能要发两次（见模块 docstring）。
def _finish_payload(
    runtime: JobRuntime, summary: dict[str, Any], draft: str, *, partial: bool = False
) -> job_state.FinishPayload:
    return job_state.FinishPayload(
        draft_content=draft,
        usage=json.dumps(summary, ensure_ascii=False),
        pending_items=runtime.pending_items,
        prompt_tokens=int(summary.get("prompt_tokens") or 0),
        completion_tokens=int(summary.get("completion_tokens") or 0),
        cached_input_tokens=int(summary.get("cached_input_tokens") or 0),
        # 账本要回答「跑了多久」：与 `usage.duration_ms` 同源，一次算好两处用。
        duration_ms=int(summary.get("duration_ms") or 0),
        # 「有内容可用但不完整」（票 #85）：与终态同一条语句落库，界面的两个问题
        #（这次任务怎么结束的 / 这份正文能不能用）因此不会各说各话。
        partial=partial,
    )


def _closeout_once(
    runtime: JobRuntime,
    status: str,
    summary: dict[str, Any],
    draft: str,
    *,
    error_code: str,
    error_message: str,
) -> job_state.TransitionResult:
    """**一个事务**里跑完一次收尾：方案在场检查 → 状态机 → 账本 → 过程事件 → 正文/结论。

    - 方案存在性与状态机条件写在同一 `session_scope()` 内完成（票 #108），杜绝
      「检查时方案还在、落库时方案已删」的跨事务窗口；
    - 传入 `runtime=runtime` 后，事务提交由 `job_state` 自动结算内存、回滚自动丢弃；
    - `transition` 改到 0 行 = 本次结果被丢弃，什么都不写；
    - 任一步抛错整批回滚（任务仍为 `running`，不谎报成功）。
    """
    with session_scope() as session:
        solution_present = (
            True
            if runtime.solution_id is None
            else SolutionRepository(session).exists(runtime.owner_id, runtime.solution_id)
        )
        if status == STATUS_SUCCEEDED and not solution_present:
            # 删除与收尾可能赛跑：同事务内发现方案已没，改判取消，不写文档。
            status = STATUS_CANCELLED
            error_code = ""
            error_message = "方案已删除，任务已取消"
            summary["status"] = STATUS_CANCELLED
            logger.warning(
                "生成任务收尾时方案已不存在，不再写入文档",
                extra={
                    "event": "job.solution_gone",
                    "job_id": runtime.job_id,
                    "solution_id": runtime.solution_id,
                },
            )

        event = _event_of(status)
        partial_content = (
            ""
            if status in (STATUS_SUCCEEDED, STATUS_SUPERSEDED) or not solution_present
            else _partial_document_content(runtime, draft, solution_present=solution_present)
        )
        payload = _finish_payload(
            runtime,
            summary,
            draft,
            partial=bool(runtime.partial) if status == STATUS_SUCCEEDED else bool(partial_content),
        )
        result = job_state.transition(
            event,
            job_state.job_scope(runtime.owner_id, runtime.job_id),
            runtime=runtime,
            payload=payload,
            error_code=error_code,
            error_message=error_message,
            session=session,
            lease_token=runtime.lease_token,
        )
        if not result.applied:
            return result

        # 过程日志（#86 / #108）：待写事件 + 本次回执，与终态写**同一笔事务**提交。
        cursor = job_stream.flush_pending(
            runtime, session, extra=(job_stream.run_summary_event(summary),)
        )

        if status == STATUS_SUCCEEDED:
            if runtime.kind == "review":
                # 重审的产出只有结论：先写结论，写不成整批回滚并改判失败（见下方 catch）。
                gate = _write_review(runtime, session=session)
                if gate is not None:
                    raise _ReviewGateFailure(gate)
            else:
                _write_document(runtime, summary, session=session)
                # 整篇生成成功收尾同事务归档该文档的澄清线程（#105 / ADR 0005）：
                # 对话页隐藏旧问答，但库里保留并继续供后续撰写与审核作为事实来源。
                if runtime.kind in DOCUMENT_KINDS and runtime.solution_id is not None:
                    from backend.services.document_products import product_spec

                    ChatTurnRepository(session).archive_thread(
                        runtime.owner_id,
                        runtime.solution_id,
                        product_spec(runtime.kind).clarify_stage,
                    )
        elif status == STATUS_CANCELLED:
            # 取消不写 review_failed_at（用户主动停止不是审核失败），仅落半截正文。
            if runtime.kind != "review" and partial_content:
                _write_partial_document(runtime, summary, partial_content, session=session)
        elif status == STATUS_FAILED:
            if runtime.kind == "review":
                _mark_review_failed(runtime, session=session)
            elif partial_content:
                _write_partial_document(runtime, summary, partial_content, session=session)
        # superseded：终态已由登记路径落下，这里只补载荷（正文不写）。
    # 事务提交之后才清空待写缓冲：整批回滚时那一批事件必须还在（下一次收尾重写）。
    job_stream.mark_flushed(runtime, cursor)
    return result


# 收尾结局 → 状态机事件的唯一映射（四个终态一一对应）。
_CLOSEOUT_EVENTS = {
    STATUS_SUCCEEDED: job_state.JobEvent.SUCCEED,
    STATUS_FAILED: job_state.JobEvent.FAIL,
    STATUS_CANCELLED: job_state.JobEvent.CONFIRM_CANCEL,
    STATUS_SUPERSEDED: job_state.JobEvent.CONFIRM_SUPERSEDED,
}


def _event_of(status: str) -> job_state.JobEvent:
    """把收尾结局翻成状态机事件；未知结局属于程序错误。"""
    try:
        return _CLOSEOUT_EVENTS[status]
    except KeyError:  # pragma: no cover - 调用方只会传四个终态
        raise ValueError(f"未知的收尾结局：{status}") from None


def _gate_failure_event(code: str, message: str) -> StreamEvent:
    """收尾里才发现的那条失败（重审结论写不进去 / 版本锁拒绝）对应的 `error` 事件。

    它必须**先记进过程日志、再随第二笔收尾事务一起提交**，最后才广播：按游标续读的
    读者只从表里取事件，只广播不落盘的话，这条「为什么失败」永远读不到。
    """
    return StreamEvent(
        type="error",
        content=message,
        data={"error_type": "JobFailed"},
        code=code,
    )


def _finalize(
    runtime: JobRuntime,
    status: str,
    *,
    error_code: str = "",
    error_message: str = "",
) -> None:
    """收尾：置终态、落库（含用量）、成功时写正文/结论、提交后唤醒订阅者。

    内存结算由 `job_state` 在事务提交后自动完成；事务回滚时内存与缓冲均保持原状。
    """
    # —— 内存闸：本协程的第二次收尾到此为止 ——
    if runtime.status not in (STATUS_RUNNING, STATUS_CANCELLING):
        logger.info(
            "生成任务已是终态，本次收尾丢弃",
            extra={
                "event": "job.finalize_discarded",
                "job_id": runtime.job_id,
                "user_id": runtime.owner_id,
                "status": runtime.status,
                "attempted_status": status,
            },
        )
        return

    # —— 结局裁决：意图标记优先于调用方想落的终态 ——
    if runtime.cancelled or status == STATUS_CANCELLED:
        status = STATUS_CANCELLED
        if not error_message:
            error_message = runtime.cancel_message or (
                "已停止生成"
                if runtime.kind == "chat" and runtime.chat_interrupted
                else "任务已取消"
            )
    elif runtime.superseded:
        status = STATUS_SUPERSEDED
        error_message = "被同一份文档的新任务取代，本次结果不再写入"

    draft = job_stream.draft_of(runtime)
    summary = job_stream.summary_data(runtime, status)

    if status == STATUS_SUCCEEDED:
        requested_code = ""
        requested_message = ""
    elif status == STATUS_SUPERSEDED:
        requested_code = ""
        requested_message = error_message
    elif status == STATUS_CANCELLED:
        requested_code = ""
        requested_message = error_message or "任务已取消"
    else:
        requested_code = error_code or runtime.error_code or ErrorCode.INTERNAL_ERROR.value
        requested_message = error_message or runtime.error_message or "生成失败"

    try:
        result = _closeout_once(
            runtime,
            status,
            summary,
            draft,
            error_code=requested_code,
            error_message=requested_message,
        )
    except _ReviewGateFailure as failure:
        _finalize_gate_failure(
            runtime,
            draft,
            error_code=failure.failure.error_code,
            error_message=failure.failure.error_message,
        )
        return
    except _CloseoutVersionConflict:
        _finalize_gate_failure(
            runtime,
            draft,
            error_code=ErrorCode.CONTENT_CHANGED.value,
            error_message=document_store.VERSION_CONFLICT_MESSAGE,
        )
        return
    except Exception:  # noqa: BLE001 - 收尾整体兜底：整批已回滚，任务保持执行中
        logger.warning(
            "收尾事务失败，整批回滚，任务保持执行中（由恢复机制接手）",
            extra={
                "event": "job.closeout_rolled_back",
                "job_id": runtime.job_id,
                "user_id": runtime.owner_id,
                "kind": runtime.kind,
                "attempted_status": status,
                "error_code": requested_code,
                "request_id": current_request_id(),
            },
            exc_info=True,
        )
        return

    if not result.applied:
        # 改到 0 行：本次结果被丢弃（`job_state` 已留丢弃日志、不改内存），不写稿、不唤醒。
        return

    settled_status = runtime.status or status
    logger.info(
        "生成任务收尾：%s",
        settled_status,
        extra={
            "event": f"job.{settled_status}",
            "job_id": runtime.job_id,
            "user_id": runtime.owner_id,
            "solution_id": runtime.solution_id,
            "kind": runtime.kind,
            "duration_ms": summary.get("duration_ms"),
            "total_calls": summary.get("total_calls"),
            "prompt_tokens": summary.get("prompt_tokens"),
            "completion_tokens": summary.get("completion_tokens"),
            "error_code": runtime.error_code,
            "request_id": current_request_id(),
        },
    )

    # 对话的产物是一条轮次，必须在唤醒订阅者之前写完：前端收到 `run_summary` 后会立刻拉轮次表。
    if runtime.kind == "chat":
        _write_chat_turn(runtime)

    job_stream.job_bus.wake(runtime.job_id)


def _finalize_gate_failure(
    runtime: JobRuntime,
    draft: str,
    *,
    error_code: str,
    error_message: str,
) -> None:
    """收尾闸门失败（重审结论写不进去 / 版本锁拒绝）的统一回退事务（票 #108 合并两段重复逻辑）。

    第一笔成功事务已经整批回滚；这里开第二笔只落 `failed` 的事务，将 `error` 事件与
    `run_summary` 一同写进 `job_events`，提交后由 `job_state` 自动结算内存再唤醒订阅者。
    """
    status = STATUS_FAILED
    summary = job_stream.summary_data(runtime, status)
    failure_event = _gate_failure_event(error_code, error_message)
    job_stream.record(runtime, failure_event)
    try:
        result = _closeout_once(
            runtime,
            status,
            summary,
            draft,
            error_code=error_code,
            error_message=error_message,
        )
        if result.applied:
            settled_status = runtime.status or status
            logger.info(
                "生成任务收尾：%s",
                settled_status,
                extra={
                    "event": f"job.{settled_status}",
                    "job_id": runtime.job_id,
                    "user_id": runtime.owner_id,
                    "solution_id": runtime.solution_id,
                    "kind": runtime.kind,
                    "duration_ms": summary.get("duration_ms"),
                    "total_calls": summary.get("total_calls"),
                    "prompt_tokens": summary.get("prompt_tokens"),
                    "completion_tokens": summary.get("completion_tokens"),
                    "error_code": error_code,
                    "request_id": current_request_id(),
                },
            )
            job_stream.job_bus.wake(runtime.job_id)
    except Exception:  # noqa: BLE001 - 失败事务也写不进去：保持执行中，交给恢复机制
        logger.warning(
            "收尾失败事务写不进去，任务保持执行中（由恢复机制接手）",
            extra={
                "event": "job.closeout_rolled_back",
                "job_id": runtime.job_id,
                "user_id": runtime.owner_id,
                "kind": runtime.kind,
                "attempted_status": status,
                "error_code": error_code,
                "request_id": current_request_id(),
            },
            exc_info=True,
        )


def _expected_version_no(runtime: JobRuntime) -> int | None:
    """任务单上定格的「我以为当前是第几版」（就地改写用；整篇生成不带版本期望）。

    `optimize` / `clarify` / `auto_clarify` 的正文由客户端给，版本号也随任务单一起定格；
    对不上就拒绝写入（见 `document_store.write_document` 的版本锁）。没有这个字段的旧
    客户端不持版本期望，退化成 `None`（不比对），行为与本改造前一致。
    """
    raw = runtime.request.get("expected_version_no")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    return None


def _review_body_changed(runtime: JobRuntime, *, session: Any) -> bool:
    """重审的正文在「建任务那一刻」与「收尾写结论」之间被改过没有。

    被审的那一份正文由 `job_inputs._review_inputs` 在建任务那一刻从库里取，随任务单进
    `runtime.request["document"]`；而结论只能写到「此刻的当前版本」上。两处指纹不一致，
    就说明用户在这段时间里手改过——此时写结论等于**给一份没审过的正文发判定**。

    取不到当前版本（文档被删、方案没了）时返回 `False`：那属于「写不进去」，
    由 `commit_review` 的 `missing` 分支处理，不该在这里报「正文已变更」。

    `session` 是收尾事务：读当前版本与写结论在同一个快照里，避免「比较之后、写入之前」
    再有第二次读看到不同的库状态。
    """
    kind = _document_kind(runtime)
    if kind is None or runtime.solution_id is None:
        return False
    meta = document_store.current_version_meta(
        runtime.owner_id, runtime.solution_id, kind, session=session
    )
    if meta is None:
        return False
    reviewed_sha = content_fingerprint(str(runtime.request.get("document") or ""))
    current_sha = str(meta.get("content_sha") or "")
    return bool(current_sha) and reviewed_sha != current_sha


def _write_chat_turn(runtime: JobRuntime) -> None:
    """把这一轮回复写成一条 `assistant` 轮次（对话收尾的唯一落点）。

    与文档 `_write_document` 的三点不同
    ----------------------------------
    1. **失败也写**：文档失败时半截正文会污染产物，所以不写；对话的半截回复
       是「用户已经看到的内容」，丢掉只会让界面和心理预期对不上。只有正文为空
       （一个字的没出）才跳过。
    2. **停止也写**：用户按停止通常是「够了」而不是「不要了」，轮次上打
       `interrupted` 让界面显示「已停止」。
    3. **落点是 `chat_turns`，不是 `documents`**：对话不产出文档。

    幂等由 `ux_chat_turns_job_role` 保证——重连、重试、取消与正常结束撞车，
    都不可能多写一条。

    写库出错只记日志、不改变任务终态：与 `_write_document` 同一口径，
    正文已经在 `generation_jobs.draft_content` 里有一份，丢的只是「升格成轮次」。
    """
    if runtime.solution_id is None or not runtime.chat_stage:
        return
    # 优先用定稿正文；没有 `done`（出错 / 被停止）时退回「已定稿 + 实时缓冲」的尽力还原
    content = (runtime.final_reply or "").strip() or job_stream.draft_of(runtime).strip()
    asks = runtime.chat_asks or None
    tool_calls = runtime.chat_tool_calls or None
    # 跳过的判据是「这一轮没有任何用户可见内容」，**不是**「正文是空串」：
    # AI 追问时常常只发一个 `ask_clarification_questions` 工具调用、正文一个字都没有，
    # 但用户当场看到的是题目卡片。按正文判空会把这一轮整条丢掉，表现为
    # 「最新的 AI 消息刷新一下就没了」（2026-11-18 线上事故）。
    if not content and not asks and not tool_calls:
        return
    try:
        # 轮次与会话 id 必须在**同一个事务**里写（同时在事务内确认方案仍在）。
        with session_scope() as session:
            if not SolutionRepository(session).exists(runtime.owner_id, runtime.solution_id):
                return
            ChatTurnRepository(session).create(
                runtime.owner_id,
                runtime.solution_id,
                stage=runtime.chat_stage,
                role="assistant",
                content=content,
                job_id=runtime.job_id,
                asks=asks,
                tool_calls=tool_calls,
                interrupted=bool(runtime.chat_interrupted),
            )
    except Exception:  # noqa: BLE001 - 落库失败不该让已经成功的一轮变成失败
        logger.exception(
            "写入对话轮次失败",
            extra={
                "event": "job.chat_turn_failed",
                "job_id": runtime.job_id,
                "solution_id": runtime.solution_id,
            },
        )


def _regenerates_whole_document(kind: str) -> bool:
    """这次任务是否是「整篇重生成上游产物」——只有它会追加新版本并重算上游锚点。

    依据是产物依赖链（`document_store.DOWNSTREAM_KINDS`）：下游由上游正文推导而来，
    上游换了一版，下游就不再成立。反过来，`optimize`（按指令就地优化）与 `clarify`
    （按澄清改写）动的都是**同一份**文档的局部，其它产物仍然是按同一份上游推出来的，
    不该被顺手删掉。

    这个判断现在同时驱动两件事，且二者**恒等**（故合成一个 `append_version` 标志）：
    整篇生成 → 追加新版本 + 重算锚点；就地改写 → 改当前版本、不动锚点。

    **`review_fix` 也算整篇重生成**：它重写的是整篇正文，语义上换了一版产物，
    因此同样追加版本、重算 `derived_from`——下游据此按既有规则亮出过期黄条
    （C-R2：修复追加新版本）。

    ⚠️ 这条判断以前是隐式的（一律 `invalidate_downstream=True`），后果是「优化接口文档」
    会把基于它生成的提示词悄悄删掉——用户看不到任何提示，只是下次打开方案时东西不见了。
    """
    return kind in DOCUMENT_KINDS or kind == "review_fix"


def _document_kind(runtime: JobRuntime) -> str | None:
    """任务要写的产物类型；无法确定时返回 `None`（宁可不写，也不写错位置）。

    直接用 `_target_product_kind`：它与「回执报哪个包」用的是同一份判断，两处不会分叉。

    ⚠️ `optimize` / `clarify` 缺 `doc_kind` 时**刻意返回 None**：猜一个默认值（比如 prd）
    会让「优化接口文档」的结果覆盖掉 PRD 正文，那是**静默的数据损坏**。宁可这次不落库
    （改动只留在当次会话里），也不要写错位置。
    """
    return target_product_kind(runtime.kind, runtime.request)


def _build_derived_from(
    runtime: JobRuntime, kind: str, *, session: Any
) -> dict[str, Any] | None:
    """为下游版本记录生成时的上游锚点（版本号 + 内容指纹）。

    只对首次 / 整篇重生成 / 修复生效；`optimize` 虽追加版本但沿用当前版本的既有锚点，
    `clarify` / `auto_clarify` 是就地改写同样不动锚点。
    取不到上游（还没生成 PRD）时不写——空锚点会让后续「是否过期」的判断误报。

    `session` 是收尾事务：锚点读的是与写入同一个快照里的上游版本。
    """
    from backend.services.document_products import PRODUCT_SPECS

    spec = PRODUCT_SPECS.get(kind)  # type: ignore[arg-type]
    if spec is None or not spec.upstream_kinds or runtime.solution_id is None:
        return None
    prd = document_store.current_version_meta(
        runtime.owner_id, runtime.solution_id, "prd", session=session
    )
    if not prd:
        return None
    derived: dict[str, Any] = {"prd": prd}
    if (
        "api_docs" in spec.upstream_kinds
        and (runtime.request.get("api_docs_content") or "").strip()
    ):
        api = document_store.current_version_meta(
            runtime.owner_id, runtime.solution_id, "api_docs", session=session
        )
        if api:
            derived["api_docs"] = api
    return {"derived_from": derived}


def _partial_document_content(
    runtime: JobRuntime, draft: str, *, solution_present: bool = True
) -> str:
    """失败 / 取消收尾时「值得升格成一版「部分完成」」的正文；空串表示没有可落的内容。"""
    if runtime.superseded or not solution_present or runtime.solution_id is None:
        return ""
    if not _regenerates_whole_document(runtime.kind):
        return ""
    if _document_kind(runtime) is None:
        return ""
    return (runtime.final_reply or "").strip() or draft.strip()


def _write_partial_document(
    runtime: JobRuntime, summary: dict[str, Any], content: str, *, session: Any
) -> None:
    """把失败 / 取消时已经写出来的正文升格成一版「部分完成」（票 #85）。

    走 #81 的**唯一写入入口** `document_store.write_document(mode="append")`，
    并显式把审核两列传成 `None`：

    - `review=None`：这一版没审过。旧结论属于**别的正文**，搬过来会被读成本次结果；
    - `review_failed_at=None`：这次也没有「审核失败」这件事可记（审核可能压根没跑），
      把上一版的时间带过来同样是在说一件没发生过的事。

    追加（而不是就地改当前版本）：用户手里那份完整正文不能被半截稿替换，部分完成只进
    版本链——它可读、可下载、可恢复，但不会让「当前版本」变成一份残缺稿。
    """
    kind = _document_kind(runtime)
    if kind is None or runtime.solution_id is None:  # pragma: no cover - 调用方已判过
        return
    result = document_store.write_document(
        runtime.owner_id,
        runtime.solution_id,
        kind,
        content,
        mode="append",
        pending_items=runtime.pending_items,
        run_summary=summary,
        # 两列都显式给 None：不带旧结论，也不带旧的审核失败时间（AC2）。
        review=None,
        review_failed_at=None,
        partial=True,
        source=runtime.kind,
        metadata=_build_derived_from(runtime, kind, session=session),
        session=session,
    )
    # `result` 可能为 None：测试注入的替身（记录调用）不返回结果对象。真实入口
    # 总是给 `DocumentWriteResult`，因此只在拿到它时读结果码。
    if result is not None and result.outcome == "missing":
        logger.warning(
            "失败收尾未能写入部分完成版本（方案不存在或归属不符）",
            extra={
                "event": "job.partial_document_write_skipped",
                "job_id": runtime.job_id,
                "kind": kind,
                "solution_id": runtime.solution_id,
            },
        )


def _write_document(
    runtime: JobRuntime, summary: dict[str, Any], *, session: Any
) -> None:
    """把本次任务的权威正文写进 `documents`（成功收尾的唯一落点）。

    用 `done.reply` 而不是 `_draft()`：前者是流水线**定稿**的完整正文，后者是
    「已定稿段落 + 实时缓冲」的尽力还原，两者在正常情况下一致，但定稿值才是权威。

    写入走**唯一入口** `document_store.write_document(..., session=session)`：
    整篇生成 / 修复 / 恢复 / `optimize` 是 `append`（追加新版本，其中 `optimize` 仍持
    乐观版本锁并继承上一版的 `derived_from` 锚点，保留优化前原稿供对比或恢复），
    `clarify` / `auto_clarify` 是 `replace`（就地改当前版本，带版本锁）。

    无方案可挂（`solution_id` 为空，如快捷入口的逃生口）或归属不符时静默跳过——
    这属于「这次生成没地方落」，不该让一个已经成功的任务变成失败。

    **写库本身出意外不再吞掉**（#81 / AC1）：异常直接抛出，由 `_closeout_once` 的事务
    回滚把「宣布成功 + 账本 + 正文」整批撤销，任务保持执行中。旧实现的
    「记一条 warning 继续报成功」正是「任务报完成、正文其实没进库」。

    **重新审核（`kind='review'`）不走这里**：它不产出正文，收尾做的是「把结论写进
    被审的那一版」（`_write_review`）。
    """
    if runtime.kind == "review":
        # 显式排除，而不是靠「final_reply 恰好为空」这条偶然防线（见 #79 勘察 §3.2）。
        return
    kind = _document_kind(runtime)
    if kind is None or runtime.solution_id is None:
        return
    content = runtime.final_reply
    if not content.strip():
        return
    regenerates_whole = _regenerates_whole_document(runtime.kind)
    # 三件正交决策分开判定：
    # 1. 写入形态：整篇生成 / 修复 / AI 优化都追加新版本（保留历史原稿）；澄清改写就地替换。
    # 2. 乐观版本锁：基于当前稿加工的动作（optimize / clarify / auto_clarify）一律校验
    #    expected_version_no，防并发覆盖或基于旧稿写出分叉版本（#81）。
    # 3. 上游锚点：只有整篇重生成 / 修复重算 derived_from；optimize 继承旧版既有锚点，
    #    避免误清 stale 状态或丢失后续过期检测基准。
    append_version = regenerates_whole or runtime.kind == "optimize"
    if regenerates_whole:
        metadata = _build_derived_from(runtime, kind, session=session)
    elif runtime.kind == "optimize":
        metadata = document_store.current_metadata(
            runtime.owner_id, runtime.solution_id, kind, session=session
        )
    else:
        metadata = None
    result = document_store.write_document(
        runtime.owner_id,
        runtime.solution_id,
        kind,
        content,
        mode="append" if append_version else "replace",
        expected_version_no=None if regenerates_whole else _expected_version_no(runtime),
        pending_items=runtime.pending_items,
        run_summary=summary,
        # 审核结论与正文**同批写入**：它描述的就是这一版正文，分两次写就会出现
        # 「正文换了、结论还是旧的那条」。没审成时是 `None`，不写占位。
        review=runtime.review,
        # 「审核试过但没跑成」要把失败本身落成事实（`review_failed_at`）：
        # 刷新后面板才仍旧显示「审核失败（时间）」，而不是退化成「未审核」。
        # 两条链路同一列、同一展示：生成时审核失败（PRD / 接口文档 / 提示词）
        # 与修复后的重审失败。判据是运行态上那个**显式的「试过」标记**——
        # 显式关闭审核的入口（快捷流程）连 `review` 事件都不发，因此不写。
        review_failed_at=(
            utc_now_text() if runtime.review is None and runtime.review_attempted else None
        ),
        # 「部分完成」标记跟着这一版正文走（票 #85）：章节重试用尽后落的是失败占位，
        # 管线照常收尾，但这份正文可用而不完整——标记随正文同批写入新版本。
        partial=bool(runtime.partial),
        source=runtime.kind,
        metadata=metadata,
        session=session,
    )
    if result.outcome == "version_conflict":
        raise _CloseoutVersionConflict()
    if result.outcome == "missing":
        logger.warning(
            "生成任务收尾未能写入文档（方案不存在或归属不符）",
            extra={
                "event": "job.document_write_skipped",
                "job_id": runtime.job_id,
                "kind": kind,
                "solution_id": runtime.solution_id,
            },
        )


def _mark_review_failed(runtime: JobRuntime, *, session: Any) -> None:
    """把「这次重审没跑成」记到当前版本上（US3：失败是持久化事实）。

    为什么值得一次写库：失败只说在会话内存里，刷新后就退化成「未审核」——用户再也
    看不出这份正文被审过、且没审成。时间戳落在**被审的那一版**上（与结论同一行），
    重审成功或拿到新结论时由 `commit_review` 清空。

    取不到当前版本（文档被删）时静默跳过：没有「哪一版失败」可言，任务失败本身已经
    写进 `generation_jobs`。

    `session` 是收尾事务：失败时间戳与任务终态 / 账本同一个事务（#81 AC4）。
    """
    kind = _document_kind(runtime)
    if kind is None or runtime.solution_id is None:
        return
    try:
        document_store.mark_review_failed(
            runtime.owner_id, runtime.solution_id, kind, session=session
        )
    except Exception:  # noqa: BLE001 - 记失败不该把收尾再炸一次
        logger.warning(
            "记录审核失败时间失败（面板刷新后会退化成未审核）",
            extra={
                "event": "job.review_failed_not_recorded",
                "job_id": runtime.job_id,
                "kind": kind,
            },
            exc_info=True,
        )


def _write_review(
    runtime: JobRuntime, *, session: Any
) -> _ReviewWriteFailure | None:
    """重新审核收尾：把结论写进**当前版本**的 `review` 列（不追加版本、不改正文）。

    返回 `None` 表示写成功了；否则返回任务该报的失败码与文案——**调用方据此把任务判失败**，
    并且此刻会补一条 `error` 事件给仍在线的订阅者。

    为什么失败必须让任务失败（而不是只记日志）：重审的**唯一产出就是判定**。结论没写进去，
    用户看到「任务成功、结论还是上一次那条」，会以为这次审过了——那是最误导人的结果
    （C-R1：没有结论 ≠ 通过）。

    三处口径：

    - **没有结论就不写**（`runtime.review is None`）：审核没跑成不是「通过」，
      写个占位就是一条假记录（C-R1）；
    - 归属不符 / 目标缺失（`commit_review` 返回 `missing`）：结论无处可写，同样判失败；
    - 写库出意外：判失败。这一次的结论确实没落库，报成功就是撒谎。

    两道条件写各司其职：`_review_body_changed` 是**事前比较**（建任务那一刻的快照
    vs 收尾时的当前版本），`expected_content_sha` 是**写入 SQL 里的条件**（关掉「比较之后、
    写入之前」那点时间窗）。两道都要判失败，结论也都原样保留。

    `session` 是收尾事务：结论与任务终态 / 账本同事务（#81 AC4）。
    """
    kind = _document_kind(runtime)
    if kind is None or runtime.solution_id is None:
        return _ReviewWriteFailure(
            ErrorCode.REVIEW_TARGET_MISSING.value,
            "这份文档已不存在或还没有正文，本次审核结论未写入，请重新生成后再审核",
        )
    if runtime.review is None:
        logger.warning(
            "重新审核没有给出结论，本次不写入（没有结论 ≠ 通过）",
            extra={
                "event": "job.review_skipped",
                "job_id": runtime.job_id,
                "kind": kind,
                "solution_id": runtime.solution_id,
            },
        )
        return _ReviewWriteFailure(
            ErrorCode.LLM_UPSTREAM_ERROR.value,
            "重新审核没有给出结论，本次审核结论未写入，请重新审核",
        )
    if _review_body_changed(runtime, session=session):
        # 结论一旦落在没审过的正文上，它看起来完全正常，却是错的（见 §3.8 / C-R1）。
        logger.warning(
            "重新审核的正文在审的过程中被改过，本次不写入",
            extra={
                "event": "job.review_body_changed",
                "job_id": runtime.job_id,
                "kind": kind,
                "solution_id": runtime.solution_id,
            },
        )
        return _ReviewWriteFailure(
            ErrorCode.CONTENT_CHANGED.value, "正文已变更，本次审核结论未写入，请重新审核"
        )
    reviewed = str(runtime.request.get("document") or "")
    expected_sha = content_fingerprint(reviewed) if reviewed.strip() else None
    try:
        outcome = document_store.commit_review(
            runtime.owner_id,
            runtime.solution_id,
            kind,
            runtime.review,
            expected_content_sha=expected_sha,
            session=session,
        )
    except Exception:  # noqa: BLE001 - 落库意外同样是「这次没写成」，任务照实失败
        logger.warning(
            "重新审核结论写入失败",
            extra={
                "event": "job.review_write_failed",
                "job_id": runtime.job_id,
                "kind": kind,
            },
            exc_info=True,
        )
        return _ReviewWriteFailure(
            ErrorCode.INTERNAL_ERROR.value,
            "审核结论写入失败，本次审核结论未写入，请重新审核",
        )
    if outcome == "ok":
        return None
    if outcome == "content_changed":
        # 第二道闸门命中：比较之后、写入之前，正文被改过。与事前比较同一句文案，
        # 用户不必分辨「是哪一道拦下的」。
        logger.warning(
            "重新审核结论未写入：条件写未命中（正文在写入前变了）",
            extra={
                "event": "job.review_write_skipped",
                "job_id": runtime.job_id,
                "kind": kind,
                "solution_id": runtime.solution_id,
                "outcome": outcome,
            },
        )
        return _ReviewWriteFailure(
            ErrorCode.CONTENT_CHANGED.value, "正文已变更，本次审核结论未写入，请重新审核"
        )
    logger.warning(
        "重新审核结论未写入：目标不存在（%s）",
        outcome,
        extra={
            "event": "job.review_write_skipped",
            "job_id": runtime.job_id,
            "kind": kind,
            "solution_id": runtime.solution_id,
            "outcome": outcome,
        },
    )
    return _ReviewWriteFailure(
        ErrorCode.REVIEW_TARGET_MISSING.value,
        "这份文档已不存在或还没有正文，本次审核结论未写入，请重新生成后再审核",
    )
