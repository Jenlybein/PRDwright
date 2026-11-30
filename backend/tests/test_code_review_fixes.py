"""Code Review 回归用例：守住双轴评审发现的关键缺陷，防回归。

覆盖范围：
1. `stream_reply.astream_filtered_text` / `filter_pending_events` 在消费者提前 `break`
   （`GeneratorExit`）时不得在 `except` 里继续 `yield`（避免 `RuntimeError: async generator ignored GeneratorExit`）。
2. 全管线共享 KV 缓存前缀激活时，可变尾消息 `messages[2]` 不得重复注入已在 `messages[0]`
   （技能包写作规范）或 `messages[1]`（需求输入 / 上游全文）中的长内容。
3. `count_admins_for_update()` 只统计**启用中的**管理员，存在已停用管理员时仍拒绝停用或降权最后一位活跃管理员。
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

import pytest
from langchain_core.messages import AIMessageChunk, BaseMessage

from backend.core.contracts import StreamEvent
from backend.core.engine import session_scope
from backend.core.errors import AppError
from backend.repositories.auth_repo import UserRepository
from backend.services import admin_service, auth_service, document_service
from backend.services.auth_service import AuthError
from backend.services.document_products import SolutionContext
from backend.services.document_review import (
    DocumentReviewResult,
    fix_messages,
    review_messages,
    rewrite_whole_document_messages,
)
from backend.services.pending_items import BEGIN_SENTINEL
from backend.services.stream_reply import astream_filtered_text, filter_pending_events


class _CapturingLLM:
    """记录每次调用收到的完整 messages，按顺序吐出预设回复。"""

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.calls: list[list[BaseMessage]] = []

    async def astream(
        self, messages: list[BaseMessage], **kwargs: Any  # noqa: ARG002
    ) -> AsyncIterator[AIMessageChunk]:
        self.calls.append(list(messages))
        text = self._replies.pop(0)
        yield AIMessageChunk(
            content=text,
            response_metadata={"finish_reason": "stop"},
        )


def _message_text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return str(content)


# ---------------------------------------------------------------------------
# 1. 异步生成器提前 break（GeneratorExit）不得抛 RuntimeError
# ---------------------------------------------------------------------------


def test_filtered_streams_allow_early_break_without_generator_exit_error() -> None:
    """缓冲中留有待吐尾巴时提前 break，`aclose()` 必须安静退出而不报 RuntimeError。"""
    partial_sentinel = BEGIN_SENTINEL[:8]

    async def _run() -> None:
        # (a) filter_pending_events：第一块超长正文带半截哨兵，抑制器会吐出前缀并保留尾部缓冲
        async def _source_events() -> AsyncIterator[StreamEvent]:
            yield StreamEvent(
                type="chunk",
                content=f"正常第一段很长的正文内容用于超过回看窗口\n{partial_sentinel}",
            )
            yield StreamEvent(type="chunk", content=" 永远不该到达")

        collected_events: list[StreamEvent] = []
        gen = filter_pending_events(_source_events())
        try:
            async for ev in gen:
                collected_events.append(ev)
                if ev.type == "chunk":
                    break
        finally:
            await gen.aclose()
        assert len(collected_events) == 1
        assert collected_events[0].content.startswith("正常第一段")

        # (b) astream_filtered_text：同样在抑制器留有尾部缓冲时提前 break
        class _ChunkedLLM:
            async def astream(
                self, messages: list[BaseMessage], **kwargs: Any  # noqa: ARG002
            ) -> AsyncIterator[AIMessageChunk]:
                yield AIMessageChunk(
                    content=f"先吐一段超过回看窗口的正常正文，末尾带半截{partial_sentinel}"
                )
                yield AIMessageChunk(content="不会被消费的第二块")

        collected_text: list[str] = []
        text_gen = astream_filtered_text(_ChunkedLLM(), [])
        try:
            async for piece in text_gen:
                collected_text.append(piece)
                break
        finally:
            await text_gen.aclose()
        assert len(collected_text) == 1
        assert collected_text[0].startswith("先吐一段")

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. 共享 KV 缓存前缀激活时，尾消息 messages[2] 不得重复注入前缀长文
# ---------------------------------------------------------------------------


def test_shared_prefix_tail_message_does_not_duplicate_upstream_or_rules() -> None:
    """PRD/接口文档/提示词的生成、审核、改写、修复：长需求/上游/规范只出现在前缀，不重复塞进 messages[2]。"""

    req_marker = "UNIQUE_REQ_SENTINEL_7711_跨区域库存强一致"
    prd_marker = "UNIQUE_PRD_SENTINEL_8822_订单拆分规则"
    api_marker = "UNIQUE_API_SENTINEL_9933_POST_v2_settlement"
    rules_marker = "UNIQUE_RULES_SENTINEL_6644_写作规范正文"

    prd_doc = f"# 产品需求文档\n\n## 1. 概述\n\n{prd_marker}\n"
    api_doc = f"# 接口文档\n\n## 1. 接口\n\n{api_marker}\n"
    prompts_doc = "# 提示词套件\n\n## 1. 清单\n\n实现订单与结算。\n"
    pass_json = '{"verdict": "pass", "issues": [], "instruction": ""}'

    ctx = SolutionContext(
        requirements_text=req_marker,
        prd_content=prd_doc,
        api_docs_content=api_doc,
    )

    async def _run() -> None:
        # (a) 生成接口文档 + 审核
        api_llm = _CapturingLLM([api_doc, pass_json])
        svc_api = document_service.DocumentService(llm=api_llm)
        svc_api._review_llm = api_llm
        async for _ in svc_api.generate_api_docs_stream(
            prd_doc, review_enabled=True, solution_context=ctx
        ):
            pass
        assert len(api_llm.calls) == 2
        for call in api_llm.calls:
            assert len(call) == 3
            assert prd_marker in _message_text(call[1])
            assert prd_marker not in _message_text(call[2])
            assert req_marker not in _message_text(call[2])

        # (b) 生成提示词 + 审核
        prompt_llm = _CapturingLLM([prompts_doc, pass_json])
        svc_prompt = document_service.DocumentService(llm=prompt_llm)
        svc_prompt._review_llm = prompt_llm
        async for _ in svc_prompt.generate_prompts_stream(
            prd_doc, api_doc, review_enabled=True, solution_context=ctx
        ):
            pass
        assert len(prompt_llm.calls) == 2
        for call in prompt_llm.calls:
            assert len(call) == 3
            prefix_text = _message_text(call[1])
            tail_text = _message_text(call[2])
            assert prd_marker in prefix_text
            assert api_marker in prefix_text
            assert prd_marker not in tail_text
            assert api_marker not in tail_text

    asyncio.run(_run())

    # (c) document_review 三个消息构造器在传入 solution_context 时同样不重复注入长上游与写作规范
    rev_msgs = review_messages(
        document=api_doc,
        writing_rules=rules_marker,
        requirements=prd_doc,
        doc_kind="api_docs",
        solution_context=ctx,
    )
    assert rev_msgs is not None and len(rev_msgs) == 3
    assert prd_marker in _message_text(rev_msgs[1])
    assert prd_marker not in _message_text(rev_msgs[2])
    assert rules_marker not in _message_text(rev_msgs[2])

    sample_review = DocumentReviewResult(
        verdict="revise",
        issues=[{"severity": "high", "detail": "字段名笔误", "where": "## 1. 接口"}],
        instruction="修正字段",
    )
    rew_msgs = rewrite_whole_document_messages(
        document=api_doc,
        review=sample_review,
        writing_rules=rules_marker,
        doc_kind="api_docs",
        solution_context=ctx,
    )
    assert len(rew_msgs) == 3
    assert prd_marker in _message_text(rew_msgs[1])
    assert prd_marker not in _message_text(rew_msgs[2])
    assert rules_marker not in _message_text(rew_msgs[2])

    f_msgs = fix_messages(
        document=api_doc,
        review=sample_review,
        writing_rules=rules_marker,
        upstream=prd_doc,
        doc_kind="api_docs",
        solution_context=ctx,
    )
    assert len(f_msgs) == 3
    assert prd_marker in _message_text(f_msgs[1])
    assert prd_marker not in _message_text(f_msgs[2])
    assert rules_marker not in _message_text(f_msgs[2])


# ---------------------------------------------------------------------------
# 3. 活跃管理员防锁死守卫（停用的管理员不计入活跃管理员人数）
# ---------------------------------------------------------------------------


def test_cannot_disable_or_demote_last_active_admin_when_inactive_admin_exists() -> None:
    """存在已停用的管理员时，仅剩的一位活跃管理员不可被停用、删除或撤销管理员权限。"""
    active_admin = auth_service.create_user_direct("active_boss", "TestPass123!", is_admin=True)
    inactive_admin = auth_service.create_user_direct("dormant_boss", "TestPass123!", is_admin=True)
    operator = auth_service.create_user_direct("ops_actor", "TestPass123!", is_admin=True)

    # 先停用 dormant_boss，再撤掉 ops_actor，此时全库仅 active_boss 一位「活跃管理员」
    assert inactive_admin.id is not None and active_admin.id is not None and operator.id is not None
    admin_service.set_active(actor=operator, user_id=inactive_admin.id, is_active=False)
    auth_service.set_admin("ops_actor", False)

    with session_scope() as session:
        assert UserRepository(session).count_admins_for_update() == 1

    # 1. 尝试经 auth_service.set_admin 撤销最后一位活跃管理员 → 必须被拒
    with pytest.raises(AuthError):
        auth_service.set_admin("active_boss", False)

    # 2. 尝试经 admin_service.set_active 停用最后一位活跃管理员 → 必须被拒
    with pytest.raises(AppError):
        admin_service.set_active(actor=operator, user_id=active_admin.id, is_active=False)

    # 3. 尝试删除最后一位活跃管理员 → 必须被拒
    with pytest.raises(AppError):
        admin_service.delete_user(actor=operator, user_id=active_admin.id)

    # 4. 已停用的管理员本身仍可被删除或撤销权限（不影响活跃管理员计数）
    auth_service.set_admin("dormant_boss", False)
    admin_service.delete_user(actor=operator, user_id=inactive_admin.id)


# ---------------------------------------------------------------------------
# 4. 二轮评审回归：生成审核截断 JSON 遵守 C-R1、缺技能包降级一致、clarify 不污染需求线程
# ---------------------------------------------------------------------------


def test_generation_review_invalid_json_emits_no_pass_conclusion_per_cr1() -> None:
    """生成链路审核返回截断/非合法 JSON 时按 C-R1 报未审成（review=None），绝不写假「通过」。"""
    from backend.services.document_review import (
        ProductContext,
        ReviewOutcome,
        stream_review_and_rewrite,
    )

    truncated_llm = _CapturingLLM(['{"verdict": "revise", "issues": [{"severity": "hi'])
    outcome = ReviewOutcome(final_reply="# 初始正文", pending_items=[])
    ctx = ProductContext(
        doc_kind="prd",
        doc_type="prd",
        label="PRD",
        writing_rules="规范",
        upstream="需求",
    )

    async def _run() -> list[StreamEvent]:
        return [
            ev
            async for ev in stream_review_and_rewrite(
                truncated_llm,
                context=ctx,
                document="# 初始正文",
                outcome=outcome,
            )
        ]

    events = asyncio.run(_run())
    review_events = [ev for ev in events if ev.type == "review"]
    assert len(review_events) == 1
    assert review_events[0].data["verdict"] == ""
    assert review_events[0].data["attempted"] is True
    assert outcome.final_reply == "# 初始正文"


def test_missing_skills_propagates_fallback_and_never_claims_injected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """技能包缺失时，部署级前缀与尾消息均使用降级规则，绝不宣称「已完整注入上方部署级前缀」。"""
    from backend.services import document_products, document_review

    monkeypatch.setattr(document_products, "load_product_skills", lambda _kind: None)
    monkeypatch.setattr(document_review, "load_product_skills", lambda _kind: None)
    monkeypatch.setattr(document_service, "load_product_skills", lambda _kind: None)

    fallback = document_products.product_spec("api_docs").missing_rules_fallback
    assert fallback

    ctx = SolutionContext(prd_content="# PRD")
    sample_review = DocumentReviewResult(
        verdict="revise",
        issues=[{"severity": "high", "detail": "字段不一致"}],
        instruction="修正",
    )
    f_msgs = fix_messages(
        document="# API",
        review=sample_review,
        writing_rules=fallback,
        upstream="# PRD",
        doc_kind="api_docs",
        solution_context=ctx,
        skill_artifacts={},
    )
    assert fallback in _message_text(f_msgs[0])
    assert fallback in _message_text(f_msgs[2])
    assert "已完整注入上方部署级前缀" not in _message_text(f_msgs[2])

    llm = _CapturingLLM(["# 优化后 API"])
    svc = document_service.DocumentService(llm=llm)

    async def _run_opt() -> None:
        async for _ in svc.optimize_document_stream(
            "# API", "精简", doc_kind="api_docs", solution_context=ctx
        ):
            pass

    asyncio.run(_run_opt())
    assert fallback in _message_text(llm.calls[0][0])
    assert fallback in _message_text(llm.calls[0][2])
    assert "已完整注入上方部署级前缀" not in _message_text(llm.calls[0][2])


def test_clarify_job_inputs_preserves_requirement_history_and_prompts_reads_ctx_api_docs() -> None:
    """clarify 不覆写 requirement 线程 history；仅传 solution_context.api_docs_content 时不误写未提供。"""
    from backend.repositories.chat_turn_repo import ChatTurnRepository
    from backend.repositories.solution_repo import SolutionRepository
    from backend.services.document_products import build_solution_context, solution_prefix
    from backend.services.jobs import inputs as job_inputs
    from backend.services.prompts import NO_API_DOCS_NOTE

    user = auth_service.create_user_direct("clarify_prefix_user", "TestPass123!")
    uid = int(user.id or 0)
    with session_scope() as session:
        sol = SolutionRepository(session).create(
            uid, title="快捷方案", mode="prd-quick", stage="review-prd"
        )
        sid = int(sol.id or 0)
        ChatTurnRepository(session).create(
            uid, sid, stage="prd-clarify", role="user", content="把超时时间改成 30 秒"
        )

    resolved = job_inputs.resolve_runtime_inputs("clarify", uid, sid, doc_kind="prd")
    assert resolved.get("history") is None
    assert resolved.get("clarify_history")
    ctx_clarify = build_solution_context(
        history=resolved.get("history"),
        clarify_history=resolved.get("clarify_history"),
        clarify_threads=resolved.get("clarify_threads"),
        doc_kind="prd",
    )
    prefix = solution_prefix("prd", ctx_clarify)
    assert "### 需求澄清对话" not in prefix
    assert prefix.count("把超时时间改成 30 秒") == 1

    # generate_prompts_stream 仅通过 solution_context 传入 api_docs_content 时不应写 NO_API_DOCS_NOTE
    prompt_llm = _CapturingLLM(["# 提示词套件"])
    svc = document_service.DocumentService(llm=prompt_llm)
    ctx_with_api = SolutionContext(prd_content="# PRD", api_docs_content="# API 文档全文")

    async def _run_prompts() -> None:
        async for _ in svc.generate_prompts_stream(
            "# PRD", "", review_enabled=False, solution_context=ctx_with_api
        ):
            pass

    asyncio.run(_run_prompts())
    assert NO_API_DOCS_NOTE not in _message_text(prompt_llm.calls[0][2])

