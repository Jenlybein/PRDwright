"""对话与澄清领域的契约：会话创建 / 接续、工具结果回灌与对话轮次。

从 `backend.api.schemas` 拆出（#7）；对外引用由包的 `__init__` 再导出。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# ============================================================================
# 工具结果回灌与聊天消息（摘要回填 / 对话轮次共用）
# ============================================================================


class ClarificationAnswerItem(BaseModel):
    """结构化选择题里**一道题的作答**（工具结果回灌用）。

    `question` / `texts` 是冗余的自解释字段：工具结果要能独立看懂（对齐
    Claude Code `AskUserQuestion` 的结果形状），不能只给 `A` 这种标号——
    模型还得回头翻自己的工具调用参数才知道 `A` 是什么。
    """

    ask_id: str = Field(description="题目 id（后端分配的 ask-1 / ask-2）")
    labels: list[str] = Field(default_factory=list, description="选中项标号，如 [\"A\", \"B\"]")
    question: str = Field(default="", description="题干（自解释用）")
    texts: list[str] = Field(default_factory=list, description="选中项的选项文本")


class ToolResultPayload(BaseModel):
    """作答回灌的结构化载荷：一次「回答选择题」对应一条工具结果。"""

    tool_call_id: str = Field(description="要回答的工具调用 id（随 done 下发）")
    answers: list[ClarificationAnswerItem] = Field(
        default_factory=list, description="逐题作答；允许只答一部分"
    )


class MessageItem(BaseModel):
    """单条聊天消息，用于前端回传历史（无状态接续对话）。

    带 `tool_calls` / `tool_call_id` / `tool_result` 的消息是**工具调用链**的一环：
    助手提问走 `tool_calls`，用户作答走 `tool` 角色（`tool_result` 带结构化答案）。
    三者都可缺省——普通对话消息不需要它们。
    """

    role: Literal["system", "user", "assistant", "tool"] = Field(description="消息角色")
    content: str = Field(default="", description="消息正文")
    tool_calls: list[dict[str, Any]] = Field(
        default_factory=list,
        description="assistant 消息携带的工具调用，形如 [{id, name, args}]",
    )
    tool_call_id: str = Field(default="", description="tool 消息应答的工具调用 id")
    tool_result: ToolResultPayload | None = Field(
        default=None, description="tool 消息携带的结构化答案（有它时正文由它重新组装）"
    )


# ============================================================================
# 结构化摘要回填（对话 → 摘要）
# ============================================================================


class SummarySyncRequest(BaseModel):
    """摘要回填请求。"""

    summary: dict[str, Any] = Field(
        description="当前结构化需求摘要（与 field-schema.json 对齐）",
    )
    history: list[MessageItem] = Field(
        default_factory=list,
        description="用于回填的对话历史；为空时摘要原样返回",
    )


class SummarySyncResponse(BaseModel):
    """摘要回填响应。

    返回的是**完整**摘要（含所有未改动的字段），前端据此与本地摘要做 Diff 后
    弹面板给用户确认；`changed` 只是便利标志，判定仍以 Diff 结果为准。
    """

    summary: dict[str, Any] = Field(description="更新后的完整结构化需求摘要")
    changed: bool = Field(default=False, description="是否存在任何字段变化")


# ----------------------------------------------------------------------------
# 对话轮次（展示形状）：正文单独走 `GET /api/solutions/{id}/turns`，不塞进方案详情
# ----------------------------------------------------------------------------


class ChatTurn(BaseModel):
    """一条对话轮次（**展示形状**）。

    `role` 只会是 `user` / `assistant` / `system`：存储里的 `tool`（结构化选择题的
    作答，上游协议要求以工具结果回灌）在服务端就被投影成用户气泡。
    前端类型 `ChatMessage.role` 刻意不含 `tool`——让它流过去，会在复建时被
    白名单整条丢掉，表现为「刷新一次消息就没了」，而且不报错。
    """

    id: int = Field(description="轮次 id；同时是排序依据")
    role: str = Field(description="user / assistant / system")
    content: str = Field(default="", description="正文")
    stage: str = Field(default="", description="属于哪条线程")
    asks: list[dict[str, Any]] = Field(
        default_factory=list, description="这一轮附带的结构化选择题；没有则为空数组"
    )
    answers: list[dict[str, Any]] = Field(
        default_factory=list, description="作答回执（界面上这条是用户选的）"
    )
    tool_calls: list[dict[str, Any]] = Field(
        default_factory=list, description="这一轮发起的工具调用；回传上下文时不能裁"
    )
    interrupted: bool = Field(
        default=False, description="是否被用户中途停止（正文保留已生成的部分）"
    )
    created_at: str = Field(default="", description="写入时间（UTC ISO 8601）")


class ChatTurnListResponse(BaseModel):
    """某条线程的轮次列表，按发生顺序排列。"""

    turns: list[ChatTurn] = Field(default_factory=list, description="按 id 升序")
