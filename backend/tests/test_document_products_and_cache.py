"""T1（#105）行为用例：文档规格深模块、全管线共享 KV 缓存前缀、澄清归档与缓存计量。

先于实现落地（红 → 绿），全部跨公开接缝断言外部可观察结果，离线、零 LLM Key。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, AsyncIterator

import pytest
from langchain_core.messages import AIMessageChunk, BaseMessage

from backend.core.contracts import DOCUMENT_KINDS, StreamEvent
from backend.core.engine import session_scope
from backend.repositories.chat_turn_repo import ChatTurnRepository
from backend.repositories.job_attempt_repo import JobAttemptRepository
from backend.repositories.solution_repo import SolutionRepository
from backend.services import (
    auth_service,
    doc_skeleton,
    document_service,
    document_store,
    job_stream,
    job_inputs,
    job_runtime,
    job_service,
    job_ticket,
    llm_factory,
    prd_skill,
)
from backend.services.llm_meter import RunMeter, use_meter
from backend.services.stream_reply import astream_text


@pytest.fixture(autouse=True)
def _clean_job_state() -> Any:
    job_runtime.reset_for_tests()
    job_stream.job_bus.reset_for_tests()
    yield
    job_runtime.reset_for_tests()
    job_stream.job_bus.reset_for_tests()


def _create_user(username: str) -> int:
    user = auth_service.create_user_direct(username, "TestPass123!")
    return int(user.id or 0)


class _CapturingLLM:
    """记录每次调用收到的完整 messages，按顺序吐出预设回复（支持自定义 usage_metadata）。"""

    def __init__(self, replies: list[tuple[str, dict[str, Any] | None]]) -> None:
        self._replies = list(replies)
        self.calls: list[list[BaseMessage]] = []

    async def astream(
        self, messages: list[BaseMessage], **kwargs: Any  # noqa: ARG002
    ) -> AsyncIterator[AIMessageChunk]:
        self.calls.append(list(messages))
        text, usage = self._replies.pop(0)
        yield AIMessageChunk(
            content=text,
            response_metadata={"finish_reason": "stop"},
            usage_metadata=usage,
        )

    def bind_tools(self, tools: list[dict[str, Any]], **kwargs: Any) -> Any:  # noqa: ARG002
        return self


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
# 1. 文档规格深模块与删除测试
# ---------------------------------------------------------------------------


def test_product_spec_registry_complete_and_fail_fast() -> None:
    """三种文档种类全部在登记表里有完整一行；未知种类与半填假第四行当场报错。"""
    from backend.services.document_products import (
        PRODUCT_SPECS,
        ProductSpec,
        product_spec,
        validate_product_registry,
    )

    assert tuple(PRODUCT_SPECS.keys()) == DOCUMENT_KINDS
    for kind in DOCUMENT_KINDS:
        spec = product_spec(kind)
        assert spec.doc_kind == kind
        assert spec.doc_type
        assert spec.label
        assert spec.clarify_stage
        assert spec.export_filename.endswith(".md")

    with pytest.raises(ValueError):
        product_spec("unknown_doc_kind")

    half_baked = dict(PRODUCT_SPECS)
    half_baked["design_doc"] = ProductSpec(  # type: ignore[assignment]
        doc_kind="design_doc",  # type: ignore[arg-type]
        doc_type="design_doc",
        label="",
        clarify_stage="",
        upstream_kinds=(),
        export_filename="",
        skill_keys=(),
        rewrite_reference_keys=(),
        outline_structure=(),
        outline_source_note="",
        outline_hints={},
        product_rules="",
    )
    with pytest.raises(ValueError):
        validate_product_registry(half_baked)


def test_deleted_shallow_duplicates_are_gone() -> None:
    """通不过删除测试的浅包装与退役函数必须消失。"""
    assert not hasattr(prd_skill, "load_prd_skill_artifacts")
    assert not hasattr(document_store, "DOWNSTREAM_KINDS")
    assert not hasattr(doc_skeleton, "skeletonize")


# ---------------------------------------------------------------------------
# 2. 现网缺陷修复：提示词生成审核 / 重审 / 修复后重审一律给上游全文（含代码块）
# ---------------------------------------------------------------------------


def test_prompts_review_all_three_paths_receive_full_upstream_codeblocks() -> None:
    """生成审核、重新审核、修复后重审三条路都必须收到接口文档 JSON 代码块全文。"""

    async def _run() -> None:
        prd = "# 产品需求文档\n\n## 1. 产品概述\n\n记账工具。\n"
        api_docs = (
            "# API 接口文档\n\n## 1. 接口列表\n\n"
            "### POST /api/records\n\n```json\n"
            '{"record_code": "ALPHA_9981", "amount_cents": 1200}\n'
            "```\n"
        )
        prompts_doc = "# 提示词套件\n\n## 1. 提示词清单\n\n使用 record_code 字段。\n"
        pass_json = '{"verdict": "pass", "issues": [], "instruction": ""}'

        # (a) 生成链路内审核
        gen_llm = _CapturingLLM([(prompts_doc, None), (pass_json, None)])
        svc_gen = document_service.DocumentService(llm=gen_llm)
        svc_gen._review_llm = gen_llm
        async for _ in svc_gen.generate_prompts_stream(prd, api_docs, review_enabled=True):
            pass
        assert len(gen_llm.calls) == 2
        gen_review_text = "\n".join(_message_text(m) for m in gen_llm.calls[1])
        assert "ALPHA_9981" in gen_review_text

        # (b) 重新审核（当前现网缺陷：此处仍调 skeletonize 丢失 ALPHA_9981）
        rev_llm = _CapturingLLM([(pass_json, None)])
        svc_rev = document_service.DocumentService(llm=rev_llm)
        svc_rev._review_llm = rev_llm
        async for _ in svc_rev.review_document_stream(
            doc_kind="prompts",
            document=prompts_doc,
            prd_content=prd,
            api_docs_content=api_docs,
        ):
            pass
        assert len(rev_llm.calls) == 1
        rereview_text = "\n".join(_message_text(m) for m in rev_llm.calls[0])
        assert "ALPHA_9981" in rereview_text

        # (c) 修复后重审（当前现网缺陷：此处也仍调 skeletonize 丢失 ALPHA_9981）
        fix_llm = _CapturingLLM([(prompts_doc, None), (pass_json, None)])
        svc_fix = document_service.DocumentService(llm=fix_llm)
        svc_fix._review_llm = fix_llm
        conclusion = {
            "kind": "prompts",
            "verdict": "revise",
            "summary": "修正字段说明",
            "issues": [
                {
                    "where": "## 1. 提示词清单",
                    "category": "contradiction",
                    "severity": "high",
                    "detail": "字段名笔误",
                }
            ],
            "rewritten": False,
        }
        async for _ in svc_fix.fix_document_stream(
            doc_kind="prompts",
            document=prompts_doc,
            conclusion=conclusion,
            prd_content=prd,
            api_docs_content=api_docs,
        ):
            pass
        assert len(fix_llm.calls) == 2
        post_fix_review_text = "\n".join(_message_text(m) for m in fix_llm.calls[1])
        assert "ALPHA_9981" in post_fix_review_text

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. 全管线共享 KV 缓存前缀顺序、字节对齐与 Anthropic 断点
# ---------------------------------------------------------------------------


def test_shared_kv_prefix_is_byte_identical_across_all_document_actions() -> None:
    """同一方案内，撰写/审核/修复/优化/按澄清改写/AI自行澄清的部署级+方案级前缀逐字一致。"""

    async def _run() -> None:
        from backend.services.document_products import (
            SolutionContext,
            apply_anthropic_cache_control,
        )

        sol_ctx = SolutionContext(
            requirements_text="产品名称：晨光记账\n目标：个人收支追踪",
            clarify_threads={
                "requirement": [{"role": "user", "content": "需求澄清：只做 Web 端"}],
                "prd-clarify": [{"role": "user", "content": "PRD 澄清：登录用邮箱验证码"}],
                "api-docs-clarify": [{"role": "user", "content": "接口澄清：统一 snake_case"}],
                "prompts-clarify": [{"role": "user", "content": "提示词澄清：输出 JSON 严格校验"}],
            },
            prd_content="# PRD 正文\n\n## 1. 概述\n\n晨光记账。\n",
            api_docs_content="# API 文档\n\n## 1. 接口列表\n\nPOST /api/ledger\n",
        )

        doc_body = "# API 文档\n\n## 1. 接口列表\n\nPOST /api/ledger\n"
        pass_json = '{"verdict": "pass", "issues": [], "instruction": ""}'
        conclusion = {
            "kind": "api_docs",
            "verdict": "revise",
            "summary": "修正一处",
            "issues": [
                {"where": "## 1. 接口列表", "category": "vague", "severity": "medium", "detail": "缺说明"}
            ],
            "rewritten": False,
        }

        llm = _CapturingLLM(
            [
                (doc_body, None),   # generate write
                (pass_json, None),  # generate review
                (pass_json, None),  # re-review
                (doc_body, None),   # fix rewrite
                (pass_json, None),  # fix re-review
                (doc_body, None),   # optimize
                (doc_body, None),   # clarify
                (doc_body, None),   # auto_clarify
            ]
        )
        svc = document_service.DocumentService(llm=llm)
        svc._review_llm = llm

        async for _ in svc.generate_api_docs_stream(
            sol_ctx.prd_content, review_enabled=True, solution_context=sol_ctx
        ):
            pass
        async for _ in svc.review_document_stream(
            doc_kind="api_docs",
            document=doc_body,
            prd_content=sol_ctx.prd_content,
            solution_context=sol_ctx,
        ):
            pass
        async for _ in svc.fix_document_stream(
            doc_kind="api_docs",
            document=doc_body,
            conclusion=conclusion,
            prd_content=sol_ctx.prd_content,
            solution_context=sol_ctx,
        ):
            pass
        async for _ in svc.optimize_document_stream(
            doc_body, "补充错误码说明", doc_kind="api_docs", solution_context=sol_ctx
        ):
            pass
        async for _ in svc.apply_clarification_stream(
            doc_body,
            sol_ctx.clarify_threads["api-docs-clarify"],
            doc_kind="api_docs",
            solution_context=sol_ctx,
        ):
            pass
        async for _ in svc.auto_clarify_stream(
            doc_body,
            [{"id": "A-1", "priority": "P1", "question": "确认错误码前缀"}],
            doc_kind="api_docs",
            solution_context=sol_ctx,
        ):
            pass

        assert len(llm.calls) == 8

        # 每一次调用都有：messages[0]=部署级 SystemMessage，messages[1]=方案级共享前缀，messages[2]=本次指令与可变内容
        first_deploy = _message_text(llm.calls[0][0])
        first_solution = _message_text(llm.calls[0][1])

        # 方案级前缀必须包含全部 4 条澄清线程且顺序固定（需求 → PRD → 接口 → 提示词 → 上游全文）
        pos_req = first_solution.index("需求澄清：只做 Web 端")
        pos_prd_c = first_solution.index("PRD 澄清：登录用邮箱验证码")
        pos_api_c = first_solution.index("接口澄清：统一 snake_case")
        pos_prm_c = first_solution.index("提示词澄清：输出 JSON 严格校验")
        pos_prd_doc = first_solution.index("晨光记账。")
        assert pos_req < pos_prd_c < pos_api_c < pos_prm_c < pos_prd_doc

        for idx, call_msgs in enumerate(llm.calls):
            assert len(call_msgs) >= 3, f"第 {idx} 次调用缺少三段消息结构"
            assert _message_text(call_msgs[0]) == first_deploy, f"第 {idx} 次调用部署级前缀漂移"
            assert _message_text(call_msgs[1]) == first_solution, f"第 {idx} 次调用方案级前缀漂移"

        # Anthropic 适配器在部署级末尾与方案级末尾挂 cache_control 断点
        marked = apply_anthropic_cache_control(llm.calls[0])
        assert isinstance(marked[0].content, list)
        assert marked[0].content[-1].get("cache_control") == {"type": "ephemeral"}
        assert isinstance(marked[1].content, list)
        assert marked[1].content[-1].get("cache_control") == {"type": "ephemeral"}
        assert isinstance(marked[2].content, str)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. 整篇重新生成成功收尾归档澄清线程，归档后对话页隐藏但审核仍可读
# ---------------------------------------------------------------------------


def test_whole_doc_regeneration_archives_clarify_thread_and_review_still_reads_it(
    isolated_db: Any,  # noqa: ARG001
) -> None:
    """整篇生成成功收尾同事务归档 `<doc>-clarify`；对话页看不到，后续重审仍读得到；失败不归档。"""

    async def _run() -> None:
        user_id = _create_user("archive_user")
        with session_scope() as session:
            sol = SolutionRepository(session).create(
                user_id,
                title="归档测试方案",
                mode="prd-quick",
                stage="form",
                state={
                    "quick_requirements": "构建一款离线笔记工具",
                    "quick_product_name": "墨迹笔记",
                },
            )
            sol_id = int(sol.id or 0)
            turns = ChatTurnRepository(session)
            turns.create(
                user_id,
                sol_id,
                stage="prd-clarify",
                role="user",
                content="用户拍板：离线数据采用本地加密导出",
            )
            turns.create(
                user_id,
                sol_id,
                stage="requirement",
                role="user",
                content="目标用户是研发工程师",
            )

        # (a) 失败生成不归档澄清线程
        async def _failing_prd_stream() -> AsyncIterator[StreamEvent]:
            yield StreamEvent(type="stage", content="撰写", data={"stage": "writing"})
            yield StreamEvent(type="error", content="模型失败", code="LLM_UPSTREAM_ERROR")

        fail_ticket = job_ticket.build_job_ticket(
            owner_id=user_id,
            solution_id=sol_id,
            kind="prd",
            request={},
            event_stream_source=lambda _kind, _req: _failing_prd_stream(),
        )
        fail_reg = job_ticket.register_job_ticket(fail_ticket)
        job_ticket.start_registered_job(fail_reg)
        async for _ in job_service.open_stream(user_id, fail_reg.job_id):
            pass

        with session_scope() as session:
            assert len(ChatTurnRepository(session).list_thread(user_id, sol_id, "prd-clarify")) == 1

        # (b) 成功整篇生成同事务归档 prd-clarify
        async def _ok_prd_stream() -> AsyncIterator[StreamEvent]:
            yield StreamEvent(type="stage", content="撰写", data={"stage": "writing"})
            yield StreamEvent(type="chunk", content="# 墨迹笔记 PRD\n\n## 1. 产品概述\n\n本地加密导出。")
            yield StreamEvent(
                type="done",
                content="",
                data={"reply": "# 墨迹笔记 PRD\n\n## 1. 产品概述\n\n本地加密导出。", "pending_items": []},
            )

        ok_ticket = job_ticket.build_job_ticket(
            owner_id=user_id,
            solution_id=sol_id,
            kind="prd",
            request={},
            event_stream_source=lambda _kind, _req: _ok_prd_stream(),
        )
        ok_reg = job_ticket.register_job_ticket(ok_ticket)
        job_ticket.start_registered_job(ok_reg)
        async for _ in job_service.open_stream(user_id, ok_reg.job_id):
            pass

        with session_scope() as session:
            turns = ChatTurnRepository(session)
            assert turns.list_thread(user_id, sol_id, "prd-clarify") == []
            assert len(turns.list_thread(user_id, sol_id, "requirement")) == 1
            archived = turns.list_thread(user_id, sol_id, "prd-clarify", include_archived=True)
            assert len(archived) == 1
            assert archived[0].archived_at

        # 随后的重审输入解析必须仍然带出已归档的 prd-clarify 决策
        review_inputs = job_inputs.resolve_runtime_inputs("review", user_id, sol_id, doc_kind="prd")
        all_threads = review_inputs.get("clarify_threads") or {}
        prd_thread = all_threads.get("prd-clarify") or []
        assert any("本地加密导出" in item.get("content", "") for item in prd_thread)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. KV 缓存命中计量（方舟映射 → stream_reply → RunMeter → job_attempts）
# ---------------------------------------------------------------------------


def test_cached_input_tokens_flow_from_ark_and_anthropic_to_ledger(
    isolated_db: Any,  # noqa: ARG001
) -> None:
    """方舟 prompt_tokens_details.cached_tokens 与 LangChain cache_read 统一记入计量与执行账本。"""

    async def _run() -> None:
        # 5.1 方舟 usage 映射不丢 cached_tokens
        ark_usage = SimpleNamespace(
            prompt_tokens=2000,
            completion_tokens=150,
            total_tokens=2150,
            prompt_tokens_details=SimpleNamespace(cached_tokens=1800),
        )
        mapped = llm_factory._ark_usage_metadata(ark_usage)
        assert mapped is not None
        assert mapped["input_token_details"]["cache_read"] == 1800

        # 5.2 stream_reply.astream_text 经 RunMeter 累加 cached_input_tokens
        llm = _CapturingLLM(
            [
                (
                    "测试正文",
                    {
                        "input_tokens": 2000,
                        "output_tokens": 150,
                        "total_tokens": 2150,
                        "input_token_details": {"cache_read": 1800},
                    },
                )
            ]
        )
        meter = RunMeter(kind="prd", protocol="ark", model="doubao-test")
        meter.set_phase("writing")
        with use_meter(meter):
            chunks = [c async for c in astream_text(llm, [])]
        assert "".join(chunks) == "测试正文"
        usage = meter.usage()
        assert usage["cached_input_tokens"] == 1800
        assert usage["steps"][0]["cached_input_tokens"] == 1800

        # 5.3 任务收尾写入 job_attempts.cached_input_tokens
        user_id = _create_user("cache_ledger_user")
        with session_scope() as session:
            sol = SolutionRepository(session).create(
                user_id,
                title="缓存账本方案",
                mode="prd-quick",
                stage="form",
                state={"quick_requirements": "测试"},
            )
            sol_id = int(sol.id or 0)

        async def _stream_with_meter() -> AsyncIterator[StreamEvent]:
            async for text in astream_text(
                _CapturingLLM(
                    [
                        (
                            "# 测试 PRD\n\n正文",
                            {
                                "input_tokens": 3000,
                                "output_tokens": 200,
                                "total_tokens": 3200,
                                "input_token_details": {"cache_read": 2400},
                            },
                        )
                    ]
                ),
                [],
            ):
                yield StreamEvent(type="chunk", content=text)
            yield StreamEvent(
                type="done",
                content="",
                data={"reply": "# 测试 PRD\n\n正文", "pending_items": []},
            )

        ticket = job_ticket.build_job_ticket(
            owner_id=user_id,
            solution_id=sol_id,
            kind="prd",
            request={},
            event_stream_source=lambda _kind, _req: _stream_with_meter(),
        )
        reg = job_ticket.register_job_ticket(ticket)
        job_ticket.start_registered_job(reg)
        async for _ in job_service.open_stream(user_id, reg.job_id):
            pass

        with session_scope() as session:
            attempts = JobAttemptRepository(session).list_by_job(user_id, reg.job_id)
            assert len(attempts) == 1
            assert attempts[0].cached_input_tokens == 2400

    asyncio.run(_run())
