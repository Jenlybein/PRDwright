"""Markdown 标题抽取与按章节切分 / 拼回工具。

自票 #105（ADR 0005）起，审核改为复用全管线共享前缀的上游全文，不再对上游材料做
骨架压缩，原 `skeletonize()` 已退役。本模块保留分节改写、审核 `where` 取值域与大纲
归一所需的纯字符串标题工具，不碰 `api/`、不碰供应商 SDK。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from backend.services.pending_items import collapse_blank_lines

# 各级标题行
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", re.MULTILINE)
# 标题归一化时要抹掉的字符（空格 / 全角空格 / 常见标点）
_NOISE_RE = re.compile(r"[\s　:：,，.。、\-—*`()（）【】\[\]《》]")
# 标题行前导的序号：`1. ` / `1) ` / `1、 `
_LEADING_NO_RE = re.compile(r"^[0-9]+([.)、]\s*)?")


def extract_headings(text: str, *, level: int = 2) -> list[str]:
    """抽取**指定级别**的标题行原文，作为审核 `where` 的**取值域**。

    让模型从这份清单里挑，而不是自由发挥写 `where`——后者经常写出文档里不存在的
    章节名，定位就无从谈起。

    Args:
        text: 正文。
        level: 只要第几级标题。`2`（默认）只取 `## `——H1 是文档头，不属于任何
            一节，把它算进来会让 `where` 取值域混进一个不该被改写的目标。

    Returns:
        标题行原文的列表（形如 `## 2. 接口列表`）。
    """
    return [
        match.group(0).strip()
        for match in _HEADING_RE.finditer(text or "")
        if len(match.group(1)) == level
    ]


@dataclass(frozen=True)
class DocSection:
    """一节的标题行与正文（正文不含标题行本身）。"""

    heading: str
    body: str


def split_sections(text: str, *, level: int = 2) -> tuple[str, list[DocSection]]:
    """按**指定级别**的标题切分正文。

    `preamble`（第一个标题之前的内容）**必须保留**：接口文档 / 提示词套件的 H1 与
    前言都在这里，丢掉会让拼回的全文缺头。

    Args:
        text: 正文。
        level: 按第几级标题切。`2`（默认）按 `## ` 切，此时 H1 与它下面的前言
            一起落在 `preamble` 里——正是我们要的。

    Returns:
        `(preamble, sections)`；文档里没有对应级别的标题时 `sections` 为空列表。
    """
    source = text or ""
    matches = [
        match for match in _HEADING_RE.finditer(source) if len(match.group(1)) == level
    ]
    if not matches:
        return source, []

    preamble = source[: matches[0].start()]
    sections: list[DocSection] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(source)
        sections.append(
            DocSection(heading=match.group(0).strip(), body=source[match.end() : end].strip("\n"))
        )
    return preamble, sections


def join_sections(preamble: str, sections: list[DocSection]) -> str:
    """把 `split_sections` 的结果拼回全文（每个节补回它自己的标题行）。"""
    blocks = [(preamble or "").rstrip("\n")]
    blocks += [f"{section.heading}\n\n{section.body}".rstrip("\n") for section in sections]
    return collapse_blank_lines("\n\n".join(block for block in blocks if block.strip())) + "\n"


def normalize_heading(text: str) -> str:
    """归一化标题用于比较：去 `#`、去前导序号、去空白与常见标点、转小写。

    模型写 `where` 时常常少带 `##`、多带序号、或只写章节名的一半，逐字相等是
    匹配不上的；归一化后既能精确比，也能做「互相包含」的宽松匹配。
    """
    stripped = (text or "").strip().lstrip("#").strip()
    stripped = _LEADING_NO_RE.sub("", stripped)
    return _NOISE_RE.sub("", stripped).lower()


def resolve_where(where: str, sections: list[DocSection]) -> DocSection | None:
    """把审核给的 `where` 映射到实际章节；匹配不上返回 `None`（由调用方降级）。

    两级匹配：① 归一化后精确相等；② 互相包含（模型常少带 / 多带前后缀）。
    **绝不做模糊到「猜一个最近的」** —— 定位错了会改写错误的章节，比不改写更糟。
    """
    target = normalize_heading(where)
    if not target:
        return None
    for section in sections:
        if target == normalize_heading(section.heading):
            return section
    for section in sections:
        normed = normalize_heading(section.heading)
        if target and normed and (target in normed or normed in target):
            return section
    return None


def strip_heading(text: str, heading: str) -> str:
    """去掉正文开头的标题行（模型常把标题行再输出一遍）。

    不去掉的话 `join_sections` 会再加一次，标题就重复了。只处理**开头**的那一处：
    正文中间出现同名标题通常是子结构，不该动。
    """
    body = (text or "").strip()
    first_line = body.splitlines()[0].strip() if body else ""
    if first_line and normalize_heading(first_line) == normalize_heading(heading):
        return body.split("\n", 1)[1].strip() if "\n" in body else ""
    return body


def sections_field_of(item: dict[str, Any]) -> list[str]:
    """取清单项里的 `sections` 字段（模型可能填成字符串或列表）。"""
    raw = item.get("sections")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [str(entry) for entry in raw]
    return []
