"""Markdown 标题抽取与分节切分 / 拼回的行为测试。

自票 #105（ADR 0005）起，审核改为复用全管线共享前缀的上游全文，`skeletonize()` 已退役；
本文件保留对标题抽取、分节切分、`where` 归一化定位与去重标题的回归守卫。
"""

from __future__ import annotations

from backend.services.doc_skeleton import (
    DocSection,
    extract_headings,
    join_sections,
    normalize_heading,
    resolve_where,
    split_sections,
    strip_heading,
)

_SAMPLE = (
    "# 演示产品 接口文档\n"
    "\n"
    "## 2. 接口列表\n"
    "\n"
    "| 编号 | 路径 | 说明 |\n"
    "| --- | --- | --- |\n"
    "| F-01 | /api/v1/login | 登录，响应时间 < 200ms |\n"
    "| F-02 | /api/v1/orders | 下单 |\n"
    "\n"
    "## 3. 非功能\n"
    "\n"
    "- 可用性 99.9%\n"
    "- 支持 1000 并发\n"
    "\n"
    "这是一段没有任何数字的说明性文字。\n"
    "\n"
    "```json\n"
    "{\n"
    '  "code": 0,\n'
    '  "data": { "very": "long", "and": "verbose" }\n'
    "}\n"
    "```\n"
)


def test_extract_headings_limits_level() -> None:
    # 默认只要 `## `：H1 是文档头，不该成为 `where` 的取值
    assert extract_headings(_SAMPLE) == ["## 2. 接口列表", "## 3. 非功能"]
    assert extract_headings(_SAMPLE, level=1) == ["# 演示产品 接口文档"]


def test_split_keeps_preamble_and_join_roundtrips() -> None:
    """preamble（H1 与前言）必须保留——丢掉会让拼回的全文缺头。"""
    preamble, sections = split_sections(_SAMPLE)
    assert preamble.strip() == "# 演示产品 接口文档"
    assert [section.heading for section in sections] == ["## 2. 接口列表", "## 3. 非功能"]
    assert "F-01" in sections[0].body

    rejoined = join_sections(preamble, sections)
    assert rejoined.startswith("# 演示产品 接口文档")
    assert rejoined.count("## ") == 2
    assert "99.9%" in rejoined


def test_split_without_headings_returns_whole_text_as_preamble() -> None:
    preamble, sections = split_sections("没有标题的一段话")
    assert preamble == "没有标题的一段话"
    assert sections == []


def test_resolve_where_matches_leniently_but_never_invents() -> None:
    """模型常少带 `##` 或只写章节名的一半，要能匹配；但绝不能猜一个近似的。"""
    _, sections = split_sections("## 2. 接口列表\n\n x\n\n## 3. 错误码\n\n y\n")

    # 精确、带序号、只写章节名——三种写法都要落到同一节
    for where in ("## 2. 接口列表", "2. 接口列表", "接口列表"):
        hit = resolve_where(where, sections)
        assert hit is not None and hit.heading == "## 2. 接口列表", where

    assert resolve_where("## 9. 不存在的章节", sections) is None
    assert resolve_where("", sections) is None

    hit = resolve_where("## 3. 错误码", sections)
    assert hit is not None and hit.heading == "## 3. 错误码"


def test_normalize_heading_ignores_marks_and_punctuation() -> None:
    assert normalize_heading("## 2. 接口列表") == normalize_heading("接口列表")
    assert normalize_heading("## 2. 接口列表") == normalize_heading("2、接口列表")


def test_strip_heading_removes_the_duplicated_first_line_only() -> None:
    """模型常把标题行再输出一遍；只去掉开头那处，正文中段的同名标题不动。"""
    assert strip_heading("## A\n\n正文\n\n## A\n\n再一个", "## A") == "正文\n\n## A\n\n再一个"
    assert strip_heading("正文开头", "## A") == "正文开头"


def test_join_sections_handles_empty_preamble() -> None:
    merged = join_sections("", [DocSection(heading="## A", body="正文A")])
    assert merged.strip() == "## A\n\n正文A"
