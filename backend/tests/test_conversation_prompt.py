"""对话提示词的归属与口径锁定。

澄清对话的**系统人设**与**首轮开场白**全部归后端所有，且被打包在同一个
`ConversationProfile` 里（`services/prompts.py`）。

在此之前它们是分居两处的：人设在前端 `useClarificationChat.ts`，开场白在后端
`conversation_service.py`。人设写「1-3 个问题」、开场白写「3-5 个问题」，而开场白是
对话里更靠后、更具体的一条指令，实际把上限盖成了 5，表现为「首轮复述完理解后紧接
一大串问题」。

现在口径由**共享常量**（`CLARIFICATION_QUESTION_RULE`）承载：新增一个澄清类档案只是
引用它，不可能再各抄一个数字。本文件把归属（前端零提示词）、口径（同一档案内一致）
与模板契约（占位符声明 ↔ 模板）三件事一起锁死，且**遍历全部档案**。
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from pathlib import Path
from typing import AsyncIterator

import pytest
from langchain_core.messages import AIMessageChunk, BaseMessage

from backend.api.schemas import JobCreateRequest, SummarySyncRequest
from backend.core.contracts import StreamEvent
from backend.services.conversation_service import ConversationService
from backend.services.prompts import (
    CLARIFICATION_OPENING,
    CLARIFICATION_QUESTION_CAP,
    CLARIFICATION_QUESTION_RULE,
    CONVERSATION_PROFILES,
    DEFAULT_CONVERSATION_PROFILE,
    DOC_CLARIFICATION_OPENING,
    resolve_profile,
)

# 仓库根 → 前端源码目录（守卫用：前端不得再持有任何提示词正文）
_FRONTEND_SRC = Path(__file__).resolve().parents[2] / "frontend" / "src"

# 提示词正文的特征片段：任一处出现在前端源码里，都说明提示词又「漏」回了前端
_PROMPT_MARKERS = (
    "资深产品经理",
    "每轮最多 1-2 个问题",
    "绝不生成 PRD",
    "信息已经足够，可以点击生成 PRD",
)

# 已知的过期口径：它们只该出现在本文件的断言里
_STALE_CAPS = ("1-3 个", "3-5 个")


def test_default_profile_is_registered() -> None:
    """默认档案必须登记在册——对话接口留空档案时，默认值就是唯一入口。"""
    assert DEFAULT_CONVERSATION_PROFILE in CONVERSATION_PROFILES


def test_persona_and_opening_live_in_the_same_profile() -> None:
    """每个档案的人设与开场白都必须同属一个对象，口径才不可能再漂移。"""
    for key, profile in CONVERSATION_PROFILES.items():
        assert profile.key == key
        assert profile.system_prompt.strip()
        assert profile.opening.strip()
        assert profile.label.strip()


def test_question_cap_comes_from_the_shared_rule() -> None:
    """提问上限由共享常量承载：每个档案都引用它，不是各写一个数字。

    这条是「口径不可漂移」的机制性保证——只要有人试图在某个档案里手写一个上限，
    它就不再是共享规则，这里的断言会立刻失败。
    """
    assert CLARIFICATION_QUESTION_RULE in CONVERSATION_PROFILES["clarification"].system_prompt
    for profile in CONVERSATION_PROFILES.values():
        assert CLARIFICATION_QUESTION_RULE in profile.system_prompt, profile.key
        assert f"每轮最多 {CLARIFICATION_QUESTION_CAP} 个问题" in profile.system_prompt


def test_question_cap_is_consistent_across_all_profiles() -> None:
    """每个档案内、以及档案之间，上限口径都一致，且不残留旧数字。"""
    for key, profile in CONVERSATION_PROFILES.items():
        # 开场白（对话里更靠后、更具体的那条指令）同样受这个上限约束
        assert f"{CLARIFICATION_QUESTION_CAP} 个" in profile.opening, key
        for text in (profile.system_prompt, profile.opening):
            for stale in _STALE_CAPS:
                assert stale not in text, f"{key} 残留旧口径：{stale}"


def test_opening_forbids_dumping_the_whole_question_list() -> None:
    """开场白要明确「多轮逐步澄清」，禁止把待澄清清单一次铺完。"""
    for profile in CONVERSATION_PROFILES.values():
        assert "多轮" in profile.opening
        assert "不要把所有" in profile.opening


def test_ask_spec_lives_in_the_shared_rule_and_reaches_every_profile() -> None:
    """结构化选择题的规格写在**共享提问规则**里，因此每个澄清档案都带它。

    写进共享规则（而不是某个 opening）有一个硬理由：`system_prompt` **每轮都在**、
    opening 只在首轮，而这个块是「每轮提问都要产出」的。谁把它挪进某个档案，这条会红。
    """
    from backend.services.clarification_ask import ASK_TOOL_NAME, render_ask_tool_instruction

    assert render_ask_tool_instruction() in CLARIFICATION_QUESTION_RULE
    assert ASK_TOOL_NAME in CLARIFICATION_QUESTION_RULE
    for key, profile in CONVERSATION_PROFILES.items():
        assert ASK_TOOL_NAME in profile.system_prompt, key


def test_ask_spec_goes_into_the_persona_not_the_opening() -> None:
    """规格只能进人设，**不能**进开场白。

    放错地方的表现很隐蔽：首轮有选项卡、之后每一轮退回纯文本——用户会以为功能坏了，
    而日志里什么都看不到。这条与上一条一正一反地钉住落点。
    """
    from backend.services.clarification_ask import ASK_TOOL_NAME

    for key, profile in CONVERSATION_PROFILES.items():
        assert ASK_TOOL_NAME in profile.system_prompt, key
        assert ASK_TOOL_NAME not in profile.opening, key


def test_questions_must_come_with_a_reference_frame() -> None:
    """提问必须带引导：先给「可判断的参照」，再让用户取舍。

    这条口径来自一次真实体验反馈——首轮把「产品的核心功能有哪些？」原样抛回给用户，读起来像在填表：
    用户得从零组织一份清单，而这正是他找 AI 的原因。带参照的提问把用户要做的事从「凭空列举」降级成
    「在摆好的清单上增删」，回答质量也随之提高。

    规则写在共享常量里，所以两个档案一起生效；开场白是对话里更靠后、更具体的那条指令，
    必须在它里面也写明（否则会像历史上的上限口径一样被盖过去）。
    """
    assert "提问要带引导" in CLARIFICATION_QUESTION_RULE
    assert "从零列举" in CLARIFICATION_QUESTION_RULE
    for key, profile in CONVERSATION_PROFILES.items():
        assert "带一点引导" in profile.opening, key
        assert "从零列举" in profile.opening, key


def test_opening_states_what_the_model_received() -> None:
    """第一次进对话时，AI 的第一句要说明「收到了什么、这一轮要做什么」。

    用户不该在开口前先复述一遍背景——需求澄清要确认「已拿到结构化需求」，
    文档澄清要确认「进入剩余问题的澄清」。两者措辞不同，因为场景确实不同。
    """
    assert "已经拿到我这份结构化需求" in CLARIFICATION_OPENING
    assert "接下来是确认它里面剩余的问题" in DOC_CLARIFICATION_OPENING


def test_grading_rule_lives_in_the_shared_rule_not_only_the_opening() -> None:
    """分级澄清（P0 → P6）与「每级播报」必须写在**共享规则**里。

    开场白只在第一轮出现；之后每一轮接续，模型只看人设。分级行为若只写进开场白，
    用户从第二轮起就再也听不到「准备开始 P1 级」的播报了——这是历史上「上限口径被
    盖过去」的同款陷阱，所以这一条必须落在 `CLARIFICATION_QUESTION_RULE`
    （两个档案的 system_prompt 都引用它）。
    """
    for marker in ("P0", "P6", "播报", "准备开始 P0 级问题的确认"):
        assert marker in CLARIFICATION_QUESTION_RULE, marker
    for profile in CONVERSATION_PROFILES.values():
        assert "P0" in profile.system_prompt, profile.key
        assert "播报" in profile.system_prompt, profile.key


def test_doc_clarification_opening_announces_each_level() -> None:
    """文档澄清开场白要说清：按等级顺序走、每级开始前播报、觉得够了随时可改写。"""
    opening = DOC_CLARIFICATION_OPENING
    assert "P0 → P6" in opening
    assert "准备开始 P0 级问题的确认" in opening
    assert "P0 级已确认完毕" in opening
    # 不必问到最后一级：用户觉得够了就能改写
    assert "如果觉得已经足够，就可以开始按澄清结果改写" in opening


def test_grading_is_conditional_so_it_does_not_disturb_requirements() -> None:
    """分级规则是**条件句**：只在「待确认项带等级」时生效。

    需求澄清那一轮手里根本没有带等级的清单，规则如果写成无条件指令，
    会让模型在需求阶段凭空播报不存在的等级。
    """
    assert "待确认项带重要性等级" in CLARIFICATION_QUESTION_RULE


def test_opening_fields_match_the_placeholders() -> None:
    """开场白的占位符声明与模板必须**一一对应**。

    多声明一个会在渲染时 `KeyError`（一条 500），少声明一个则拿不到值、静默填空串——
    两个方向都要挡住，因此这里做的是集合相等而不是「包含」。
    """
    for key, profile in CONVERSATION_PROFILES.items():
        placeholders = set(re.findall(r"\{(\w+)\}", profile.opening))
        assert placeholders == set(profile.opening_fields), key
        assert placeholders, f"{key} 的开场白没有任何占位符"


def test_profile_is_immutable() -> None:
    """档案是冻结对象：人设与开场白不能被就地改写，否则「同口径」就失去保证。"""
    profile = resolve_profile(DEFAULT_CONVERSATION_PROFILE)
    with pytest.raises(dataclasses.FrozenInstanceError):
        profile.system_prompt = "就地改一下"  # type: ignore[misc]


def test_unknown_profile_key_raises() -> None:
    """写错档案名要立刻报错，不能静默退回默认人设。"""
    with pytest.raises(KeyError):
        resolve_profile("does-not-exist")
    with pytest.raises(KeyError):
        ConversationService(profile_key="does-not-exist")


def test_conversation_requests_expose_no_prompt_field() -> None:
    """接口契约里不得再有提示词字段：前端只能提交内容，不能自带提示词。"""
    for model in (JobCreateRequest, SummarySyncRequest):
        assert "system_prompt_override" not in model.model_fields
        assert "profile" not in model.model_fields


class _RecordingLLM:
    """记录收到的消息的假 LLM：用来断言「到底把什么填进了提示词」。

    实现 `StreamingChatModel` 协议的两个方法（`bind_tools` / `astream`），吐一个字就够
    ——本组测试关心的是输入侧，不是输出侧。`bind_tools` 直接返回自己（假模型不在乎
    绑了什么工具），与 `test_conversation_asks_stream.py` 的 `_ScriptedLLM` 同款。
    """

    def __init__(self) -> None:
        self.calls: list[list[BaseMessage]] = []

    def bind_tools(self, tools, *, tool_choice=None, parallel_tool_calls=None, **kwargs):  # noqa: ANN001, ANN003
        return self

    async def astream(self, messages: list[BaseMessage], **kwargs) -> AsyncIterator[AIMessageChunk]:  # noqa: ANN003
        self.calls.append(list(messages))
        yield AIMessageChunk(content="收到")


def _drain(events: AsyncIterator[StreamEvent]) -> list[StreamEvent]:
    """同步跑完一条事件流并收集全部事件。"""

    async def run() -> list[StreamEvent]:
        return [event async for event in events]

    return asyncio.run(run())


def test_doc_clarification_opening_carries_document_and_pending_items() -> None:
    """「文档澄清」的第一条 user 消息里，文档正文与待确认清单都被真正填了进去。

    占位符声明与模板一一对应只保证了「不会 KeyError」，这条保证「填的是对的东西」。
    """
    llm = _RecordingLLM()
    service = ConversationService(llm=llm)

    _drain(
        service.start_conversation_stream(
            form_data={
                "document": "# 演示产品 PRD\n\n正文一段。",
                "pending_items": "1. 分页上限取多少？（涉及章节：4.3）",
            },
            profile_key="doc-clarification",
        )
    )

    first = str(llm.calls[0][-1].content)
    assert "# 演示产品 PRD" in first
    assert "1. 分页上限取多少？" in first
    # 用的是文档澄清的人设，不是需求澄清
    assert "已经写好" in str(llm.calls[0][0].content)


def test_continue_without_record_keeps_the_named_profile() -> None:
    """无状态接续（服务重启 / 会话过期）时靠 `profile_key` 保住场景。

    没有它就只能回退默认档案，于是「文档澄清」会在中途悄悄变回「需求澄清」——
    用户会突然被问「要不要生成 PRD」，而没有任何报错。
    """
    llm = _RecordingLLM()
    service = ConversationService(llm=llm)

    _drain(
        service.continue_conversation_stream(
            user_message="分页上限就定 50。",
            history=[{"role": "assistant", "content": "先问最关键的一个。"}],
            profile_key="doc-clarification",
        )
    )

    assert "已经写好" in str(llm.calls[0][0].content)


def test_unknown_profile_key_is_rejected_not_silently_ignored() -> None:
    """未注册的档案名当场拒绝，绝不静默回退默认人设。"""
    from backend.core.errors import AppError, ErrorCode
    from backend.services.conversation_service import check_profile_key

    # 留空是「没点名」，取默认档案，不报错
    check_profile_key("")

    with pytest.raises(AppError) as excinfo:
        check_profile_key("does-not-exist")
    assert excinfo.value.code is ErrorCode.INVALID_REQUEST


def test_http_rejects_unknown_profile_key_with_400(client) -> None:
    """HTTP 面：通过任务通道传未知档案名是一个真正的 400（旧直连路由已随 #109 退役）。"""
    from conftest import register

    register(client)
    sol = client.post(
        "/api/solutions",
        json={"title": "测档案校验", "mode": "structured", "stage": "clarify", "data": "{}"},
    )
    assert sol.status_code == 201
    sid = int(sol.json()["id"])

    created = client.post(
        "/api/jobs",
        json={
            "kind": "chat",
            "solution_id": sid,
            "stage": "requirement",
            "chat_mode": "start",
            "profile_key": "does-not-exist",
            "form_data": {"summary": "测档案"},
        },
    )
    assert created.status_code == 400

    continued = client.post(
        "/api/jobs",
        json={
            "kind": "chat",
            "solution_id": sid,
            "stage": "requirement",
            "chat_mode": "continue",
            "content": "在吗",
            "profile_key": "does-not-exist",
        },
    )
    assert continued.status_code == 400


def test_frontend_holds_no_prompt_text() -> None:
    """前端源码里不得出现提示词正文。

    测试文件（`__tests__`）除外——它需要引用这些片段来做「不存在」的断言。
    """
    if not _FRONTEND_SRC.exists():  # 单独跑 backend 时前端可能不在
        pytest.skip("前端源码目录不存在，跳过跨端守卫检查")

    offenders: list[str] = []
    for path in _FRONTEND_SRC.rglob("*"):
        if path.suffix not in {".ts", ".vue"} or "__tests__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        offenders.extend(
            f"{path.relative_to(_FRONTEND_SRC)} → {marker}"
            for marker in _PROMPT_MARKERS
            if marker in text
        )

    assert not offenders, "提示词又回到了前端：" + "；".join(offenders)


# ---------------------------------------------------------------------------
# 问卷文本化：已答项 + 未填题目汇总
# ---------------------------------------------------------------------------


def test_form_data_lists_unfilled_questions_in_one_line() -> None:
    """未填的题目要汇总成一行，附在已答项末尾。

    没有这一行，模型只看到「有答案的题」，无从判断某道题是「被问过、用户留空」
    还是「压根不存在这道题」——后者会诱使它自己编一个答案补上。
    """
    from backend.services.conversation_service import format_form_data

    text = format_form_data({"product_name": "演示产品", "core_features": "A、B"})

    assert text.startswith("- **你想做的产品叫什么名字？**：演示产品")
    assert "- **请列出产品的核心功能，建议 3-5 条，一行一条。**：A、B" in text
    assert "以下题目用户未填写：" in text
    # 已答项不出现在未填列表里
    assert "你想做的产品叫什么名字？" not in text.split("以下题目用户未填写：")[1]


def test_form_data_omits_the_line_when_nothing_is_missing() -> None:
    """全部题目都答了就不加这一行——不留一句「以下题目用户未填写：（空）」。"""
    from backend.services.conversation_service import format_form_data, load_questions_config

    questions = load_questions_config()
    assert questions is not None
    answered = {
        question.name: "有内容"
        for question in [*questions.base_questions, *questions.advanced_questions]
    }

    text = format_form_data(answered)

    assert "以下题目用户未填写：" not in text


def test_form_data_treats_blank_string_as_unfilled() -> None:
    """空串与「键不存在」同等看待——两者都是「用户没给这个信息」。"""
    from backend.services.conversation_service import format_form_data

    text = format_form_data({"product_name": "   ", "core_features": "A"})

    assert "- **你想做的产品叫什么名字？**" not in text.split("以下题目用户未填写：")[0]
    assert "你想做的产品叫什么名字？" in text.split("以下题目用户未填写：")[1]


def test_form_data_without_config_keeps_showing_unknown_fields() -> None:
    """配置不可用时退化为直接展示字段名，不把用户的答案丢掉。"""
    from backend.services.conversation_service import format_form_data

    text = format_form_data({"某个新字段": "值"})

    assert "- **某个新字段**：值" in text
