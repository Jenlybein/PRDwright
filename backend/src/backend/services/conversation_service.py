"""无状态会话业务服务（票 #109：以 `chat_turns` 为唯一历史真源，移除进程内会话缓存）。

职责：
- 统一读取 `core/question_config.json` 问卷配置（路由与格式化共用同一读点）；
- 把问卷答案整理成模型可读上下文，把历史轮次与本轮输入组装成 LangChain 消息列表；
- 按 `profile_key` 从 `services/prompts.py` 的对话档案取系统人设与首轮开场白；
- 绑定 `ask_clarification_questions` 工具流式输出回复，完全无状态（不持有 `_conversations`）。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, Literal, NotRequired, TypedDict

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from backend.core.contracts import QuestionsConfig, StreamEvent
from backend.core.errors import AppError, ErrorCode
from backend.services.clarification_ask import asks_from_tool_calls, build_ask_tool
from backend.services.llm_factory import StreamingChatModel, get_cached_llm
from backend.services.prompts import (
    CLARIFICATION_ASK_REMINDER,
    DEFAULT_CONVERSATION_PROFILE,
    DOC_CLARIFICATION_PROFILE_KEY,
    ConversationProfile,
    resolve_profile,
)
from backend.services.stream_reply import iter_reply_events_with_tools

logger = logging.getLogger(__name__)

# 问卷配置文件唯一路径定义：backend/src/backend/core/question_config.json
QUESTION_CONFIG_PATH = Path(__file__).resolve().parents[1] / "core" / "question_config.json"

MessageRole = Literal["system", "user", "assistant", "tool"]


class FrontendMessage(TypedDict):
    """前端/轮次表聊天消息结构。"""

    role: MessageRole
    content: str
    tool_calls: NotRequired[list[dict[str, Any]]]
    tool_call_id: NotRequired[str]
    tool_result: NotRequired[dict[str, Any]]


_ROLE_ALIASES: dict[str, MessageRole] = {
    "system": "system",
    "developer": "system",
    "user": "user",
    "human": "user",
    "assistant": "assistant",
    "ai": "assistant",
    "model": "assistant",
    "bot": "assistant",
    "tool": "tool",
    "function": "tool",
}


def _normalize_role(role: Any) -> MessageRole:
    """把任意写法的角色名归一化成标准角色，无法识别时按 `user` 处理。"""
    return _ROLE_ALIASES.get(str(role).strip().lower(), "user")


def _normalize_value(value: Any) -> str:
    """把问卷答案的任意取值转成展示文本。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple, set)):
        return "、".join(str(item) for item in value if str(item))
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def require_questions_config(path: Path | None = None) -> QuestionsConfig:
    """严格读取问卷配置（供 `/api/conversation/questions` 路由用），缺失或非法抛 `AppError`。"""
    target = path or QUESTION_CONFIG_PATH
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, f"问卷配置文件不存在：{target}") from exc
    try:
        return QuestionsConfig.model_validate_json(raw)
    except ValueError as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, f"问卷配置文件不是合法 JSON：{exc}") from exc


def load_questions_config(path: Path | None = None) -> QuestionsConfig | None:
    """容错读取问卷配置，用于把答案 key 还原成题目文案；读取失败返回 `None`。"""
    try:
        return require_questions_config(path)
    except AppError:
        return None


def format_form_data(
    form_data: dict[str, Any],
    questions: QuestionsConfig | None = None,
) -> str:
    """把问卷答案字典转成易读的 Markdown 文本，并在末尾汇总未填题目。"""
    if not form_data:
        return "（用户尚未填写任何需求信息）"

    if questions is None:
        questions = load_questions_config()
        if questions is None:
            logger.warning(
                "问卷配置未加载，本次无法汇总「未填写」的题目",
                extra={"event": "requirements.config_missing"},
            )

    ordered: list[tuple[str, str]] = []
    if questions is not None:
        for question in [*questions.base_questions, *questions.advanced_questions]:
            ordered.append((question.name, question.label))

    lines: list[str] = []
    handled: set[str] = set()
    unfilled: list[str] = []

    for name, label in ordered:
        handled.add(name)
        text = _normalize_value(form_data.get(name))
        if text:
            lines.append(f"- **{label}**：{text}")
        else:
            unfilled.append(label)

    for key, value in form_data.items():
        if key in handled:
            continue
        text = _normalize_value(value)
        if text:
            lines.append(f"- **{key}**：{text}")

    if unfilled:
        lines.append(f"以下题目用户未填写：{'、'.join(unfilled)}")

    return "\n".join(lines) if lines else "（用户尚未填写任何需求信息）"


def _tool_result_content(tool_result: dict[str, Any] | None, fallback: str = "") -> str:
    """把结构化作答渲染成工具结果正文。"""
    answers = (tool_result or {}).get("answers")
    if isinstance(answers, list) and answers:
        return json.dumps(answers, ensure_ascii=False)
    return fallback or "（用户未选择任何选项）"


def _build_lc_messages(
    system_prompt: str,
    history: Iterable[FrontendMessage | dict[str, Any]] | None = None,
    user_message: str | None = None,
    tool_result: dict[str, Any] | None = None,
) -> list[BaseMessage]:
    """把系统提示词、历史消息与本轮输入组装成 LangChain 消息列表。"""
    messages: list[BaseMessage] = [SystemMessage(content=system_prompt)]
    pending: dict[str, int] = {}

    def _answer(call_id: str, body: str) -> None:
        at = pending.pop(call_id, len(messages))
        messages.insert(at, ToolMessage(content=body, tool_call_id=call_id))
        for cid in list(pending):
            if pending[cid] >= at:
                pending[cid] += 1

    for item in history or []:
        role = _normalize_role(item.get("role"))
        content = str(item.get("content", "") or "")
        tool_calls = [c for c in (item.get("tool_calls") or []) if isinstance(c, dict)]
        tool_call_id = str(item.get("tool_call_id") or "")
        tool_result_item = item.get("tool_result")

        if role == "assistant":
            if tool_calls:
                messages.append(AIMessage(content=content, tool_calls=tool_calls))
                for call in tool_calls:
                    call_id = str(call.get("id") or "")
                    if call_id:
                        pending[call_id] = len(messages)
            elif content:
                messages.append(AIMessage(content=content))
            continue

        if role == "tool":
            body = _tool_result_content(
                tool_result_item if isinstance(tool_result_item, dict) else None,
                content,
            )
            if tool_call_id in pending:
                _answer(tool_call_id, body)
            elif body:
                messages.append(HumanMessage(content=body))
            continue

        if not content:
            continue

        if role == "user":
            if pending:
                for cid in list(pending):
                    _answer(cid, content)
            else:
                messages.append(HumanMessage(content=content))
            continue

        messages.append(SystemMessage(content=content))

    if tool_result is not None:
        body = _tool_result_content(tool_result, user_message or "")
        call_id = str(tool_result.get("tool_call_id") or "")
        matched = call_id in pending
        if matched:
            _answer(call_id, body)
        for cid in list(pending):
            _answer(cid, user_message or body)
        if not matched:
            text = user_message or body
            last = messages[-1] if len(messages) > 1 else None
            if not (isinstance(last, HumanMessage) and last.content == text):
                messages.append(HumanMessage(content=text))
        return messages

    if user_message:
        if pending:
            for cid in list(pending):
                _answer(cid, user_message)
            return messages
        last = messages[-1] if len(messages) > 1 else None
        if not (isinstance(last, HumanMessage) and last.content == user_message):
            messages.append(HumanMessage(content=user_message))

    return messages


def _reminded_history(
    history: Iterable[FrontendMessage | dict[str, Any]],
    profile: ConversationProfile,
) -> list[FrontendMessage | dict[str, Any]]:
    """续聊轮次在历史末尾追加一条「格式重申」系统消息（仅本轮发送，不落库）。"""
    if profile.key not in (DEFAULT_CONVERSATION_PROFILE, DOC_CLARIFICATION_PROFILE_KEY):
        return list(history)
    reminded: list[FrontendMessage | dict[str, Any]] = list(history)
    reminded.append({"role": "system", "content": CLARIFICATION_ASK_REMINDER})
    return reminded


class ConversationService:
    """无状态会话服务：每轮直接依据 `chat_turns` 历史与对话档案驱动模型流式回复。"""

    def __init__(
        self,
        llm: StreamingChatModel | None = None,
        profile_key: str = DEFAULT_CONVERSATION_PROFILE,
    ) -> None:
        resolve_profile(profile_key)
        self.profile_key = profile_key
        self._llm = llm
        self._llm_injected = llm is not None

    @property
    def llm(self) -> StreamingChatModel:
        """LLM 实例；未显式注入时走 `llm_factory.get_cached_llm()`。"""
        if self._llm_injected:
            return self._llm  # type: ignore[return-value]
        return get_cached_llm()

    def resolve_request_profile(self, profile_key: str) -> ConversationProfile:
        """解析本次请求要用的对话档案；未注册标识当场抛 `INVALID_REQUEST`。"""
        try:
            return resolve_profile(profile_key or self.profile_key)
        except KeyError as exc:
            raise AppError(ErrorCode.INVALID_REQUEST, str(exc)) from exc

    @staticmethod
    def _opening_context(
        profile: ConversationProfile, form_data: dict[str, Any]
    ) -> dict[str, str]:
        """按档案声明的占位符名收集开场白取值（`requirements` 由本地问卷格式化产出）。"""
        requirements_text = format_form_data(form_data)
        context: dict[str, str] = {}
        for name in profile.opening_fields:
            if name == "requirements":
                context[name] = requirements_text
            else:
                context[name] = _normalize_value(form_data.get(name))
        return context

    async def _stream_with_asks(
        self,
        messages: list[BaseMessage],
        *,
        status_text: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """流式产出回复，并把工具调用里的结构化选择题解析进 `done`。"""
        bound = self.llm.bind_tools(
            [build_ask_tool()], tool_choice="auto", parallel_tool_calls=False
        )
        async for event in iter_reply_events_with_tools(
            bound,
            messages,
            status_text=status_text,
        ):
            if event.type == "done":
                reply = str(event.data.get("reply", ""))
                tool_calls = list(event.data.get("tool_calls", []) or [])
                asks = asks_from_tool_calls(tool_calls)
                logger.info(
                    "澄清选择题解析结果",
                    extra={
                        "event": "ask.result",
                        "tool_called": bool(tool_calls),
                        "asks_count": len(asks),
                    },
                )
                logger.debug(
                    "澄清回复工具调用",
                    extra={"event": "ask.raw_reply", "tool_calls": tool_calls},
                )
                done_data: dict[str, Any] = {
                    **(event.data or {}),
                    "reply": reply,
                    "clarification_asks": asks,
                }
                for call in tool_calls:
                    if isinstance(call, dict) and call.get("id"):
                        done_data["tool_call_id"] = str(call["id"])
                        break
                yield StreamEvent(type="done", content="", data=done_data)
            else:
                yield event

    async def start_conversation_stream(
        self,
        form_data: dict[str, Any],
        title: str = "",
        profile_key: str = "",
        on_opening: Callable[[str], None] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """提交表单/文档后开启无状态首轮澄清，流式返回模型首轮回复。"""
        _ = title  # 保持调用签名兼容；标题由方案自身维护
        profile = self.resolve_request_profile(profile_key)
        status_text = (
            "已读取文档，正在梳理待确认项…"
            if profile.key == DOC_CLARIFICATION_PROFILE_KEY
            else "已收到你的需求，正在整理分析…"
        )
        yield StreamEvent(type="status", content=status_text, data={})

        first_message = profile.opening.format(**self._opening_context(profile, form_data))
        if on_opening is not None:
            on_opening(first_message)
        messages = _build_lc_messages(
            system_prompt=profile.system_prompt,
            user_message=first_message,
        )
        async for event in self._stream_with_asks(messages):
            yield event

    async def continue_conversation_stream(
        self,
        user_message: str,
        *,
        history: list[FrontendMessage] | None = None,
        profile_key: str = "",
        tool_result: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """无状态接续对话：纯依据传入的 `chat_turns` 历史与对话档案生成回复。"""
        profile = self.resolve_request_profile(profile_key)
        base_history: list[FrontendMessage] = list(history or [])
        messages = _build_lc_messages(
            system_prompt=profile.system_prompt,
            history=_reminded_history(base_history, profile),
            user_message=user_message,
            tool_result=tool_result,
        )
        async for event in self._stream_with_asks(messages, status_text="正在思考…"):
            yield event


_default_service: ConversationService | None = None


def get_service() -> ConversationService:
    """获取默认会话服务实例（懒加载单例）。"""
    global _default_service
    if _default_service is None:
        _default_service = ConversationService()
    return _default_service


def check_profile_key(profile_key: str) -> None:
    """校验请求要用的对话档案；未注册标识当场抛 `AppError(INVALID_REQUEST)`。"""
    get_service().resolve_request_profile(profile_key)
