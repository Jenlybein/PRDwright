"""结构化需求摘要回填深模块（从 `document_service.py` 独立拆出，票 #109）。

负责读取新增澄清对话记录，通过一次性 JSON 模型调用抽取用户明确表达过的需求，
并经本地字段白名单与类型闸门合并回原摘要：
1. 只接受原摘要里已存在的顶层键，候选里多出来的键一律丢弃；
2. 候选缺失或为空（None / 空串 / 空数组 / 空对象）时保留原值；
3. 数组对象元素按 `name` 对齐做字段级合并，允许补全 `LIST_ITEM_KEYS` 登记的子字段；
4. 模型输出非法 JSON 时返回原摘要深拷贝，不丢失用户输入。
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from backend.services.llm_factory import StreamingChatModel, get_cached_llm
from backend.services.llm_utils import extract_json_object
from backend.services.prd_skill import format_conversation
from backend.services.prompts import SUMMARY_SYNC_PROMPT_TEMPLATE, SUMMARY_SYNC_SYSTEM_PROMPT
from backend.services.stream_reply import collect_reply

logger = logging.getLogger(__name__)

# 结构化集合里允许「原项没填、但前端表单有对应输入框」的子字段。
LIST_ITEM_KEYS: dict[str, frozenset[str]] = {
    "mvp_features": frozenset({"name", "description", "user_value"}),
    "ui_pages": frozenset({"name", "modules", "notes"}),
}


def _is_blank(value: Any) -> bool:
    """判断候选值是否「等于没说」：None / 空白串 / 空数组 / 空对象。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    return False


def _merge_list_item(template_items: list[Any], item: Any, field: str | None = None) -> Any:
    """合并数组里的单个元素（对象按 `name` 对齐做字段级合并）。"""
    if isinstance(item, dict):
        extra_keys = LIST_ITEM_KEYS.get(field or "", frozenset())
        name = item.get("name")
        template = next(
            (old for old in template_items if isinstance(old, dict) and old.get("name") == name),
            None,
        )
        if template is None:
            allowed = {
                key for old in template_items if isinstance(old, dict) for key in old
            } | extra_keys
            pruned = (
                {key: value for key, value in item.items() if key in allowed}
                if allowed
                else dict(item)
            )
            return pruned or None

        merged: dict[str, Any] = {}
        for key in list(template.keys()) + [k for k in extra_keys if k not in template]:
            if key not in item:
                if key in template:
                    merged[key] = template[key]
                continue
            if key in template:
                value = _merge_value(template[key], item[key], field=key)
                merged[key] = template[key] if value is None else value
            elif not _is_blank(item[key]):
                merged[key] = item[key]
        return merged

    if isinstance(item, str):
        return item.strip() or None
    if isinstance(item, (int, float, bool)):
        return item
    return None


def _merge_value(old: Any, new: Any, field: str | None = None) -> Any:
    """把候选值合并到原值上；返回 `None` 表示保持原值。"""
    if _is_blank(new):
        return None

    if isinstance(old, list):
        if isinstance(new, list):
            merged = [_merge_list_item(old, item, field) for item in new]
            kept = [item for item in merged if item is not None]
            return kept or None
        if isinstance(new, str) and all(isinstance(item, str) for item in old):
            return [new.strip()]
        return None

    if isinstance(old, dict):
        if not isinstance(new, dict):
            return None
        merged_dict: dict[str, Any] = {}
        for key, old_value in old.items():
            if key not in new:
                merged_dict[key] = old_value
                continue
            value = _merge_value(old_value, new[key], field=key)
            merged_dict[key] = old_value if value is None else value
        return merged_dict or None

    if isinstance(new, str):
        return new.strip()
    if isinstance(new, (int, float, bool)):
        return new
    return None


def merge_summary(original: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """把模型给出的候选摘要合并回原始摘要，产出完整的新摘要（深拷贝，不改入参）。"""
    result = copy.deepcopy(original)
    for key, old_value in original.items():
        if key not in candidate:
            continue
        merged = _merge_value(old_value, candidate[key], field=key)
        if merged is not None:
            result[key] = merged
    return result


async def sync_summary_from_conversation(
    summary: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
    *,
    llm: StreamingChatModel | None = None,
) -> dict[str, Any]:
    """读一遍对话历史，把用户明确表达过的需求并进结构化摘要。"""
    if not summary:
        return {}

    user_content = SUMMARY_SYNC_PROMPT_TEMPLATE.format(
        summary=json.dumps(summary, ensure_ascii=False, indent=2),
        conversation=format_conversation(history or []),
    )
    messages = [
        SystemMessage(content=SUMMARY_SYNC_SYSTEM_PROMPT),
        HumanMessage(content=user_content),
    ]
    model = llm if llm is not None else get_cached_llm()
    raw = await collect_reply(model, messages)

    candidate = extract_json_object(raw)
    if candidate is None:
        logger.warning("摘要回填未返回合法 JSON，保持原摘要不变。原始输出：%s", raw[:500])
        return copy.deepcopy(summary)

    return merge_summary(summary, candidate)
