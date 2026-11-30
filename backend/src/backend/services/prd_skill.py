"""PRD 需求输入材料格式化工具。

技能包的定位与加载已统一收口至 `skill_registry.load_skill_artifacts` /
`document_products.load_product_skills`（#105），本模块只保留需求摘要、自由文本、
对话记录的纯文本格式化函数，不导入任何业务 service。
"""

from __future__ import annotations

import json
from typing import Any

from backend.services.prompts import SYSTEM_PROMPT

# PRD 生成依赖的技能包目录名（仅作说明性常量；发现统一走 `applies_to`）
PRD_SKILL_NAME = "prd-generator"

# 空对话历史的占位文案（提示词里需要一个明确的「无」而不是空白）
NO_CONVERSATION_PLACEHOLDER = "（无补充对话记录）"


def format_summary_as_requirements(summary: dict[str, Any]) -> str:
    """把结构化需求摘要转成「需求文本」，供 PRD 提示词使用。

    这里刻意保留 schema 原貌（缩进 JSON）而不改写成散文：提示词里已经带了
    `field-schema.json` 字段契约，模型可以据此直接逐字段校验与归一化；
    转成散文反而会丢掉数组结构（MVP 功能逐行、页面清单、范围内外等）。

    Args:
        summary: 结构化需求摘要。

    Returns:
        形如「说明 + JSON 代码块」的需求文本。
    """
    body = json.dumps(summary, ensure_ascii=False, indent=2)
    return (
        "以下为结构化需求摘要（字段与「输入字段契约」一致，数组为逐项录入结果）：\n\n"
        "```json\n"
        f"{body}\n"
        "```"
    )


def format_freeform_requirements(requirements: str, product_name: str = "") -> str:
    """把**自由文本**需求（PRD 快捷入口的一段话描述）转成提示词里的需求文本。

    与 `format_summary_as_requirements` 并列，区别在于输入形态：那条路径输入的是
    与 schema 对齐的 JSON，这条路径输入的是用户随手写下的一段话。提示词里同时带着
    `field-schema.json` 字段契约，若不明说，模型容易误以为输入是结构化摘要、进而
    把契约里的字段当成「用户已提供」；因此这里显式声明输入形态，并重申缺失信息按
    「缺失信息处理」标注「待确认」。

    Args:
        requirements: 用户输入的自由文本需求。
        product_name: 用户在快捷入口单独填写的产品名称，可为空。

    Returns:
        形如「输入形态说明 + 产品名（可选）+ 需求正文 + 缺失信息提醒」的需求文本。
    """
    name = product_name.strip()
    name_line = f"用户填写的产品名称：{name}\n\n" if name else ""
    return (
        "以下为用户用自然语言直接描述的需求（**不是**结构化摘要，也不保证字段齐全）：\n\n"
        f"{name_line}"
        f"{(requirements or '').strip()}\n\n"
        "上述描述中未出现、而「输入字段契约」里列为必填的信息，一律按写作规范的"
        "「缺失信息处理」标注「待确认」，禁止自行补全或编造。"
    )


def format_requirements_text(
    summary: dict[str, Any] | None,
    requirements: str = "",
    product_name: str = "",
) -> str:
    """把两种需求输入归一成**给模型看的需求文本**；两者都空时返回空串。

    **唯一优先级：结构化摘要 > 自由文本**，且两处都先渲染再交给提示词。

    为什么必须只此一处：同一件事（「需求到底是什么」）此前有三份实现，优先级还相反——
    按方案解析的那份把自由文本排在前面（它拿去做输入指纹），分章撰写与重审那份把摘要
    排在前面，旧整篇通道那份干脆不渲染自由文本。于是「同一份方案，生成时用的需求」
    与「指纹记下的需求」可以不是一回事，而两份都自称权威。

    摘要优先的依据：摘要才是用户逐字段确认过的结构化输入；自由文本是快捷入口的替代
    形态，两者同时存在时（先快捷填过、后又走了完整流程）以摘要为准。

    Args:
        summary: 结构化需求摘要；空 dict / None 视为没有。
        requirements: 自由文本需求（快捷入口那一段话）。
        product_name: 快捷入口单独填的产品名，只进自由文本那份渲染。

    Returns:
        可整段放进提示词的需求文本；两者都空时为空串（降级文案由调用方给）。
    """
    if summary:
        return format_summary_as_requirements(summary)
    if (requirements or "").strip():
        return format_freeform_requirements(requirements, product_name)
    return ""


def format_conversation(history: list[dict[str, Any]] | None) -> str:
    """把对话历史（`{role, content}` 列表）拼成易读的 Markdown 文本。

    Args:
        history: 前端回传的对话消息，元素形如 `{"role": ..., "content": ...}`。

    Returns:
        形如 `**用户**：...` / `**AI**：...` 的多行文本；空历史返回占位文案。
    """
    if not history:
        return NO_CONVERSATION_PLACEHOLDER

    lines: list[str] = []
    for item in history:
        role = str(item.get("role", "")).strip().lower()
        content = str(item.get("content", "")).strip()
        if not content:
            continue
        speaker = "用户" if role == "user" else "AI" if role == "assistant" else role or "系统"
        lines.append(f"**{speaker}**：{content}")
    return "\n\n".join(lines) if lines else NO_CONVERSATION_PLACEHOLDER


def build_prd_system_prompt(writing_rules: str) -> str:
    """把默认人设与技能包的写作规范拼成 PRD 生成的系统提示词。

    整篇生成与分章节生成必须用同一套人设与规范，否则两条路径产出的文档风格会不一致，
    因此把拼接逻辑收口在这里，两边共用。

    Args:
        writing_rules: 技能包内 `writing_rules` 资源的全文。

    Returns:
        系统提示词：默认人设 + 分隔线 + 写作规范。
    """
    return (
        f"{SYSTEM_PROMPT}\n\n---\n\n"
        "# PRD 写作规范（生成时必须逐条遵守）\n\n"
        f"{writing_rules}"
    )
