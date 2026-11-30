"""文档业务服务（票 #109 减负后聚焦整篇生成与就地改写编排）。

职责边界：
- 三份整篇产物（`prd` / `api_docs` / `prompts`）共用同一条整篇生成路径：
  大纲 → 整篇撰写（含分批续写与复述检测）→（可选）整篇审核 + 改写一次 → `done`；
- 审核 / 改写 / 按结论修复与修复后重审全部收口在 `document_review.py`；
- 结构化摘要回填已独立拆出至 `summary_sync.py`；
- LLM 配置指纹缓存统一归口至 `llm_factory.get_cached_llm()`；
- 待确认标记块过滤流统一归口至 `stream_reply.filter_pending_events()`；
- 包外调用统一经 `document_service.get_service()`，不再维护易脱节的同名模块级包装。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from backend.core.contracts import StreamEvent
from backend.core.errors import ErrorCode
from backend.services.runtime_config_service import get_runtime_config
from backend.services.doc_outline import outline_events
from backend.services.doc_skeleton import extract_headings
from backend.services.document_products import (
    PRODUCT_SPECS,
    SKILL_KEY_LABELS,
    SolutionContext,
    build_shared_prefix_messages,
    build_solution_context,
    load_product_skills,
    product_spec,
)
from backend.services.document_review import (
    ProductContext,
    ReviewOutcome,
    stream_fix_and_rereview,
    stream_review_and_rewrite,
    stream_review_only,
)
from backend.services import jobs
from backend.services.llm_factory import StreamingChatModel, get_cached_llm
from backend.services.pending_items import format_pending_items, render_spec
from backend.services.prd_skill import format_conversation, format_requirements_text
from backend.services.prompts import (
    API_DOCS_GENERATION_PROMPT,
    AUTO_CLARIFY_PROMPT,
    CLARIFICATION_REWRITE_PROMPT,
    CONTINUATION_INSTRUCTION,
    NO_API_DOCS_NOTE,
    OPTIMIZE_DOCUMENT_PROMPT_TEMPLATE,
    PRD_GENERATION_PROMPT,
    PROMPTS_GENERATION_PROMPT,
    SYSTEM_PROMPT,
)
from backend.services.skill_registry import load_skill_artifacts
from backend.services.stream_guard import echoes_reference
from backend.services.stream_reply import (
    filter_pending_events,
    iter_continuation_events,
    iter_reply_events,
)

logger = logging.getLogger(__name__)

# 续写请求里带多少字符的「上一批结尾」。
CONTINUATION_TAIL_CHARS = 1200

_MAX_SHAPE_ATTEMPTS = 2

_SHAPE_RETRY_INSTRUCTION = (
    "你上一次的输出被判定为**复述了参考材料**：它把对话记录里的内容当成正文原样写了回来。\n"
    "现在请重新输出这份文档，并严格满足：\n"
    "1. 第一个非空行必须是以 `# ` 开头的一级标题（例如 `# 产品名 产品需求文档（PRD）`）；\n"
    "2. 随后按模板输出全部章节，章节标题用 `## `；\n"
    "3. 不要复述任何对话内容、不要回答对话里的问题、不要写开场白。\n"
    "直接从一级标题开始输出。"
)


def _product_identity(doc_kind: str) -> tuple[str, str]:
    """取某份产物的事件 `doc_type` 与展示名（统一查文档规格登记表）。"""
    spec = product_spec(doc_kind)
    return spec.doc_type, spec.label


@dataclass(frozen=True, slots=True)
class _PrdPrompt:
    """一份 PRD 整篇生成所需的共享前缀消息与大纲骨架。"""

    messages: list[BaseMessage]
    writing_rules: str
    structure: tuple[str, ...]
    artifacts: dict[str, str] | None = None


def review_enabled_for_whole_document(value: bool | None) -> bool:
    """三份整篇类产物本次是否跑「审一次 → 必要时改写一次」。"""
    return value is not False


def format_rewrite_reference(kind: str) -> str:
    """按目标产物取「改写时要对齐的规范」文本（白名单统一取自文档规格登记表）。"""
    spec = PRODUCT_SPECS.get(kind)  # type: ignore[arg-type]
    keys = spec.rewrite_reference_keys if spec is not None else ()
    artifacts = (load_skill_artifacts(kind) or {}) if keys else {}
    blocks = [
        f"### {SKILL_KEY_LABELS.get(key, key)}\n\n{artifacts[key]}"
        for key in keys
        if artifacts.get(key)
    ]
    if not blocks:
        logger.warning(
            "改写时未加载到 %s 的技能包规范，本次按原文风格保持一致",
            kind or "（未知产物）",
            extra={"event": "rewrite.skill_missing", "kind": kind},
        )
        return "（本次未加载产出规范，请严格保持原文的术语、结构与风格。）"
    return "\n\n".join(blocks)


def _shape_retry_messages(base: list[BaseMessage]) -> list[BaseMessage]:
    """在首批提示词之后追加一条硬提示，用于「上一次不是文档」的重试。"""
    return [*base, HumanMessage(content=_SHAPE_RETRY_INSTRUCTION)]


def _continuation_messages(base: list[BaseMessage]) -> Callable[[str], list[BaseMessage]]:
    """三份产物共用的续写请求构造器：原共享前缀消息 + 已写正文尾部 + 续写指令。"""
    head = list(base)

    def build(written: str) -> list[BaseMessage]:
        excerpt = written[-CONTINUATION_TAIL_CHARS:]
        prelude = "……（上文从略，以下是已写出正文的结尾）……\n" if len(written) > len(excerpt) else ""
        return [
            *head,
            AIMessage(content=f"{prelude}{excerpt}"),
            HumanMessage(content=CONTINUATION_INSTRUCTION),
        ]

    return build


class DocumentService:
    """文档生成 / 审核调度 / 就地改写服务。"""

    def __init__(self, llm: StreamingChatModel | None = None) -> None:
        self._llm = llm
        self._llm_injected = llm is not None

    @property
    def llm(self) -> StreamingChatModel:
        """主生成 LLM 实例；未显式注入时走 `llm_factory.get_cached_llm()`。"""
        if self._llm_injected:
            return self._llm  # type: ignore[return-value]
        return get_cached_llm()

    @property
    def review_llm(self) -> StreamingChatModel:
        """整篇审核专用的小输出窗口实例（`doc_review_max_tokens`）。"""
        if self._llm_injected:
            return self.llm
        max_tokens = int(get_runtime_config().settings.doc_review_max_tokens)
        return get_cached_llm(max_tokens=max_tokens)

    @staticmethod
    def _build_messages(system_prompt: str, user_content: str) -> list[BaseMessage]:
        return [SystemMessage(content=system_prompt), HumanMessage(content=user_content)]

    # ------------------------------------------------------------------
    # 三份整篇产物生成（PRD / 接口文档 / 提示词套件）
    # ------------------------------------------------------------------

    async def generate_prd_from_summary_stream(
        self,
        summary: dict[str, Any] | None = None,
        requirements: str = "",
        product_name: str = "",
        history: list[dict[str, Any]] | None = None,
        review_enabled: bool | None = None,
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """根据结构化需求摘要或自由文本需求生成整篇 PRD。"""
        if not summary and not requirements.strip():
            raise ValueError("summary 与 requirements 至少需要提供一个")

        requirements_text = format_requirements_text(summary, requirements, product_name)
        conversation = format_conversation(history or [])
        sol_ctx = solution_context or build_solution_context(
            summary=summary,
            requirements=requirements,
            product_name=product_name,
            history=history,
            doc_kind="prd",
        )
        prompt = self._prd_prompt(sol_ctx)
        doc_type, _label = _product_identity("prd")
        for outline_event in outline_events(
            "prd",
            upstream=requirements_text,
            doc_type=doc_type,
            structure=prompt.structure,
        ):
            yield outline_event

        yield StreamEvent(
            type="stage",
            content="正在生成 PRD…",
            data={"stage": "writing", "doc_type": doc_type},
        )

        async for event in self._stream_whole_document(
            prompt.messages,
            status_text="正在生成 PRD…",
            doc_type=doc_type,
            review_enabled=review_enabled,
            review_context=lambda _clean: self._product_context(
                "prd",
                purpose="review",
                solution_context=sol_ctx,
                artifacts=prompt.artifacts,
            ),
            echo_reference=conversation,
        ):
            yield event

    def _prd_prompt(self, solution_context: SolutionContext) -> _PrdPrompt:
        """组装 PRD 整篇生成的三段式共享前缀消息与大纲骨架。

        技能包总纲（`SKILL.md`）与 `field_schema` / `prd_template` / `writing_rules`
        已全部注入部署级前缀 `messages[0]`；`messages[2]` 只带简洁任务信封。
        """
        artifacts = load_product_skills("prd")
        # 需求文本与全部澄清线程已完整注入方案级前缀 `messages[1]`，尾段只放任务信封避免重复拉长非缓存区。
        task_prompt = PRD_GENERATION_PROMPT.format(
            requirements="（产品需求已完整注入上方方案级上下文，请严格据此撰写。）",
            conversation="（需求澄清对话历史已完整注入上方方案级上下文，已拍板内容请作为事实依据。）",
            pending_spec=render_spec(),
        )
        template = artifacts.get("prd_template", "") if artifacts else ""
        return _PrdPrompt(
            messages=build_shared_prefix_messages(
                "prd", solution_context, task_prompt=task_prompt, artifacts=artifacts
            ),
            writing_rules=artifacts.get("writing_rules", "") if artifacts else "",
            structure=tuple(extract_headings(template)) if template else (),
            artifacts=artifacts,
        )

    async def _stream_whole_document(
        self,
        messages: list[BaseMessage],
        *,
        status_text: str,
        doc_type: str,
        review_enabled: bool | None,
        review_context: Callable[[str], ProductContext],
        echo_reference: str = "",
    ) -> AsyncIterator[StreamEvent]:
        """三份产物唯一的整篇生成循环：撰写 → 复述判据 →（可选）审核改写 → `done`。"""
        attempt = 0
        body = ""
        items: list[dict[str, Any]] = []
        done_data: dict[str, Any] = {}
        while True:
            attempt += 1
            attempt_messages = messages if attempt == 1 else _shape_retry_messages(messages)
            captured: dict[str, Any] = {}
            had_error = False
            async for event in filter_pending_events(
                iter_continuation_events(
                    self.llm,
                    attempt_messages,
                    continuation_messages=_continuation_messages(attempt_messages),
                    status_text=status_text,
                    extra_data={"doc_type": doc_type},
                ),
                emit_done=False,
                captured=captured,
            ):
                yield event
                if event.type == "error":
                    had_error = True
                    break
            if had_error:
                return

            body = str(captured.get("body", ""))
            items = list(captured.get("items", []))
            done_data = dict(captured.get("done_data", {}))

            if not echoes_reference(body, echo_reference):
                break
            yield StreamEvent(type="part", content="", data={"text": "", "replace": True})
            if attempt >= _MAX_SHAPE_ATTEMPTS:
                yield StreamEvent(
                    type="error",
                    content="生成失败：模型把对话记录当成了正文（整段复述），"
                    "重试一次仍如此。本次结果不写入版本，请再点一次生成。",
                    data={"error_type": "EchoedReference", "doc_type": doc_type},
                    code=ErrorCode.MODEL_OUTPUT_NOT_DOCUMENT.value,
                )
                return

        outcome = ReviewOutcome(final_reply=body, pending_items=items)
        if review_enabled_for_whole_document(review_enabled):
            async for review_event_or_chunk in stream_review_and_rewrite(
                self.llm,
                document=body,
                context=review_context(body),
                outcome=outcome,
                review_llm=self.review_llm,
                section_titles="\n".join(extract_headings(body)),
            ):
                yield review_event_or_chunk

        yield StreamEvent(
            type="done",
            content="",
            data={
                **done_data,
                "reply": outcome.final_reply,
                "pending_items": outcome.pending_items,
            },
        )

    async def generate_api_docs_stream(
        self,
        prd_content: str,
        review_enabled: bool | None = None,
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """根据 PRD 正文生成接口文档（技能总纲与团队规范已注入部署级前缀）。"""
        spec = product_spec("api_docs")
        artifacts = load_product_skills("api_docs")
        api_specs = artifacts.get("api_specs", "") if artifacts else ""
        if not api_specs:
            logger.warning(
                "api-docs-generator 技能包未加载，接口文档生成将退化为不注入团队规范",
                extra={"event": "api_docs.skill_missing"},
            )
            api_specs_note = spec.missing_rules_fallback
        else:
            api_specs_note = "（团队接口规范与历史示例已完整注入部署级前缀 `api_specs`，请严格对齐执行。）"
        doc_type, _label = _product_identity("api_docs")
        sol_ctx = solution_context or build_solution_context(
            prd_content=prd_content, doc_kind="api_docs"
        )
        task_prompt = API_DOCS_GENERATION_PROMPT.format(
            prd_content="（上游产品 PRD 全文已完整注入上方方案级上下文，请严格逐条对齐设计。）",
            api_specs=api_specs_note,
            pending_spec=render_spec(),
        )
        messages = build_shared_prefix_messages(
            "api_docs", sol_ctx, task_prompt=task_prompt, artifacts=artifacts
        )
        for outline_event in outline_events("api_docs", upstream=prd_content, doc_type=doc_type):
            yield outline_event
        yield StreamEvent(
            type="stage",
            content="正在生成接口文档…",
            data={"stage": "writing", "doc_type": doc_type},
        )

        async for event in self._stream_whole_document(
            messages,
            status_text="正在生成接口文档…",
            doc_type=doc_type,
            review_enabled=review_enabled,
            review_context=lambda _clean: self._product_context(
                "api_docs",
                purpose="review",
                solution_context=sol_ctx,
                artifacts=artifacts,
            ),
        ):
            yield event

    async def generate_prompts_stream(
        self,
        prd_content: str,
        api_docs_content: str = "",
        review_enabled: bool | None = None,
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """根据 PRD 正文（可选附带接口文档）生成提示词套件（`prompts-guide.md` 作为纯资料不走 `.format()`）。"""
        artifacts = load_product_skills("prompts")
        if not (artifacts and artifacts.get("prompts_guide")):
            logger.warning(
                "prompts-generator 技能包未加载，使用内置任务信封与共用规则生成提示词套件",
                extra={"event": "prompts.skill_missing"},
            )
        sol_ctx = solution_context or build_solution_context(
            prd_content=prd_content,
            api_docs_content=api_docs_content,
            doc_kind="prompts",
        )
        has_api_docs = bool((api_docs_content or sol_ctx.api_docs_content).strip())
        task_prompt = PROMPTS_GENERATION_PROMPT.format(
            prd_content="（上游产品 PRD 全文已完整注入上方方案级上下文，请严格对齐。）",
            api_docs_content=(
                "（上游接口文档全文已完整注入上方方案级上下文，请一并对齐。）"
                if has_api_docs
                else NO_API_DOCS_NOTE
            ),
            pending_spec=render_spec(),
        )
        doc_type, _label = _product_identity("prompts")
        messages = build_shared_prefix_messages(
            "prompts", sol_ctx, task_prompt=task_prompt, artifacts=artifacts
        )
        for outline_event in outline_events(
            "prompts",
            upstream=prd_content,
            secondary=api_docs_content,
            doc_type=doc_type,
        ):
            yield outline_event
        yield StreamEvent(
            type="stage",
            content="正在生成提示词套件…",
            data={"stage": "writing", "doc_type": doc_type},
        )

        async for event in self._stream_whole_document(
            messages,
            status_text="正在生成提示词套件…",
            doc_type=doc_type,
            review_enabled=review_enabled,
            review_context=lambda _clean: self._product_context(
                "prompts",
                purpose="review",
                solution_context=sol_ctx,
                artifacts=artifacts,
            ),
        ):
            yield event

    # ------------------------------------------------------------------
    # 重审与按结论修复（委托至 document_review）
    # ------------------------------------------------------------------

    async def review_document_stream(
        self,
        *,
        doc_kind: str,
        document: str,
        prd_content: str = "",
        api_docs_content: str = "",
        summary: dict[str, Any] | None = None,
        requirements: str = "",
        product_name: str = "",
        history: list[dict[str, Any]] | None = None,
        pending_items: list[dict[str, Any]] | None = None,
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """重新审核一份已有文档：只产结论，不产正文。"""
        doc_kind = jobs.ensure_product_kind(doc_kind, action="重新审核")
        sol_ctx = solution_context or build_solution_context(
            summary=summary,
            requirements=requirements,
            product_name=product_name,
            history=history,
            prd_content=prd_content,
            api_docs_content=api_docs_content,
            doc_kind=doc_kind,
        )
        context = self._product_context(doc_kind, purpose="review", solution_context=sol_ctx)
        async for event in stream_review_only(
            self.review_llm,
            context=context,
            document=document,
            section_titles="\n".join(extract_headings(document)),
            pending_items=pending_items,
        ):
            yield event

    @staticmethod
    def _product_context(
        doc_kind: str,
        *,
        purpose: str,
        solution_context: SolutionContext,
        artifacts: dict[str, str] | None = None,
    ) -> ProductContext:
        """生成审核、重新审核、修复、修复后重审唯一共用的产物上下文构造器。"""
        from backend.services.document_products import solution_prefix

        spec = product_spec(doc_kind)
        purpose_label = "重审" if purpose == "review" else "修复"
        loaded = artifacts if artifacts is not None else load_product_skills(spec.doc_kind)
        writing_rules = (
            loaded.get(spec.review_rules_key, "") if loaded and spec.review_rules_key else ""
        )
        if not writing_rules:
            logger.warning(
                "%s技能包未加载，%s将按通用规范核对",
                spec.label,
                purpose_label,
                extra={"event": f"{spec.doc_kind}.{purpose}_skill_missing"},
            )
            if purpose == "fix" and spec.missing_rules_fallback:
                writing_rules = spec.missing_rules_fallback

        return ProductContext(
            doc_kind=spec.doc_kind,
            doc_type=spec.doc_type,
            label=spec.label,
            writing_rules=writing_rules,
            upstream=solution_prefix(spec.doc_kind, solution_context),
            solution_context=solution_context,
            skill_artifacts=loaded,
        )

    async def fix_document_stream(
        self,
        *,
        doc_kind: str,
        document: str,
        conclusion: dict[str, Any] | None,
        prd_content: str = "",
        api_docs_content: str = "",
        summary: dict[str, Any] | None = None,
        requirements: str = "",
        product_name: str = "",
        history: list[dict[str, Any]] | None = None,
        clarify_history: list[dict[str, Any]] | None = None,
        pending_items: list[dict[str, Any]] | None = None,
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """按审核结论修复一份已有文档并重审（委托至 `document_review.stream_fix_and_rereview`）。"""
        doc_kind = jobs.ensure_product_kind(doc_kind, action="按结论修复")
        sol_ctx = solution_context or build_solution_context(
            summary=summary,
            requirements=requirements,
            product_name=product_name,
            history=history,
            clarify_history=clarify_history,
            prd_content=prd_content,
            api_docs_content=api_docs_content,
            doc_kind=doc_kind,
        )
        context = self._product_context(doc_kind, purpose="fix", solution_context=sol_ctx)
        async for event in stream_fix_and_rereview(
            self.llm,
            review_llm=self.review_llm,
            context=context,
            document=document,
            conclusion=conclusion,
            pending_items=pending_items,
        ):
            yield event

    # ------------------------------------------------------------------
    # 就地改写（优化 / 澄清落稿 / AI 自行澄清）
    # ------------------------------------------------------------------

    def _in_place_messages(
        self,
        *,
        doc_kind: str,
        solution_context: SolutionContext | None,
        render_prompt: Callable[[str], str],
        clarify_history: list[dict[str, Any]] | None = None,
    ) -> list[BaseMessage]:
        """三种就地改写（优化 / 按澄清改写 / AI 自行澄清）共用的消息组装器。

        已知文档种类走全管线共享前缀；技能包实际已加载时尾段只放简洁引用，
        未加载时如实回退至 `missing_rules_fallback` 或通用说明，避免与部署级前缀矛盾。
        """
        if doc_kind in PRODUCT_SPECS:
            artifacts = load_product_skills(doc_kind)
            has_skills = bool(artifacts and any((v or "").strip() for v in artifacts.values()))
            if has_skills:
                skill_ctx = "（本产物的技能总纲与规范已完整注入上方部署级前缀，请严格对齐。）"
            else:
                spec = product_spec(doc_kind)
                skill_ctx = (
                    spec.missing_rules_fallback
                    or "（本产物技能包未加载，请遵循通用工程规范与任务指令。）"
                )
            user_content = render_prompt(skill_ctx)
            sol_ctx = solution_context or build_solution_context(
                clarify_history=clarify_history, doc_kind=doc_kind
            )
            return build_shared_prefix_messages(
                doc_kind, sol_ctx, task_prompt=user_content, artifacts=artifacts
            )
        user_content = render_prompt(format_rewrite_reference(doc_kind))
        return self._build_messages(SYSTEM_PROMPT, user_content)

    async def optimize_document_stream(
        self,
        document: str,
        instruction: str,
        doc_kind: str = "",
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """按用户指令优化既有文档（有已知文档种类时复用全管线共享前缀，尾段不再重复注入技能长文）。"""
        messages = self._in_place_messages(
            doc_kind=doc_kind,
            solution_context=solution_context,
            render_prompt=lambda skill_ctx: OPTIMIZE_DOCUMENT_PROMPT_TEMPLATE.format(
                instruction=instruction,
                document=document,
                skill_context=skill_ctx,
            ),
        )
        async for event in iter_reply_events(
            self.llm,
            messages,
            status_text="正在优化文档…",
            extra_data={"doc_type": "optimize"},
        ):
            yield event

    async def apply_clarification_stream(
        self,
        document: str,
        history: list[dict[str, Any]] | None = None,
        doc_kind: str = "prd",
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """按本轮澄清对话改写文档（复用全管线共享前缀，尾段不再重复注入技能长文）。"""
        messages = self._in_place_messages(
            doc_kind=doc_kind,
            solution_context=solution_context,
            clarify_history=history,
            render_prompt=lambda skill_ctx: CLARIFICATION_REWRITE_PROMPT.format(
                history=format_conversation(history),
                document=document,
                skill_context=skill_ctx,
                pending_spec=render_spec(),
            ),
        )
        async for event in self._rewrite_stream(
            messages, status_text="正在按澄清结果改写文档…", doc_type="clarify"
        ):
            yield event

    async def auto_clarify_stream(
        self,
        document: str,
        pending_items: list[dict[str, Any]],
        doc_kind: str = "prd",
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """让 AI 自己拍板待确认问题并改写文档（复用全管线共享前缀，尾段不再重复注入技能长文）。"""
        messages = self._in_place_messages(
            doc_kind=doc_kind,
            solution_context=solution_context,
            render_prompt=lambda skill_ctx: AUTO_CLARIFY_PROMPT.format(
                document=document,
                pending_items=format_pending_items(pending_items),
                skill_context=skill_ctx,
                pending_spec=render_spec(),
            ),
        )
        async for event in self._rewrite_stream(
            messages, status_text="正在逐条拍板待确认问题…", doc_type="auto_clarify"
        ):
            yield event

    async def _rewrite_stream(
        self,
        messages: list[BaseMessage],
        *,
        status_text: str,
        doc_type: str,
    ) -> AsyncIterator[StreamEvent]:
        """「改写一份既有文档」的公共收尾：流式输出 + 待确认块抑制与重算清单。"""
        async for event in filter_pending_events(
            iter_reply_events(
                self.llm,
                messages,
                status_text=status_text,
                extra_data={"doc_type": doc_type},
            ),
            emit_done=True,
        ):
            yield event


_default_service: DocumentService | None = None


def get_service() -> DocumentService:
    """获取默认文档服务实例（唯一模块级入口，不再保留 10 个易脱节的同名包装）。"""
    global _default_service
    if _default_service is None:
        _default_service = DocumentService()
    return _default_service
