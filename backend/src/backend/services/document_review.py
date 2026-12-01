"""整篇文档审核与一次改写（接口文档 / 提示词套件共用）。

为什么单独一个模块而不是塞进 `document_service`：
- PRD 是**按章节**审核的，每章一次、带前序章节上下文；
- 接口文档与提示词是**整篇**生成的，只审一次整篇。
两者共用「结构化 JSON 判定」的形态，但上下文与调用位置不同，混在一起会让
那里同时管三份产物的生成与下游改写，整篇审核再叠进去更难读。

审核失败不阻断生成、改写失败保留初稿：这两步是锦上添花，不能因为它们挂掉就把已经
生成的正文丢掉。但「不阻断」不等于「报成通过」——审核没跑成时结论判定为空串、
落库侧不写结论（没有结论 ≠ 通过，见 ADR 0002）。

两个入口，一段审核代码：
- `stream_review_and_rewrite`：生成链路（审一次 → 有问题改写一次）；
- `stream_review_only`：**重新审核**链路（只产结论，不写正文）。后者把「审核失败」
  当失败处理——它的唯一产出就是判定，把没审成报成通过会落一条假记录。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Mapping

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from backend.core.clock import utc_now_text
from backend.core.contracts import StreamEvent
from backend.core.errors import AppError, ErrorCode
from backend.services.runtime_config_service import get_runtime_config
from backend.services.doc_skeleton import (
    DocSection,
    extract_headings,
    join_sections,
    normalize_heading,
    resolve_where,
    sections_field_of,
    split_sections,
    strip_heading,
)
from backend.services.document_products import (
    SolutionContext,
    build_shared_prefix_messages,
    load_product_skills,
)
from backend.services.llm_factory import StreamingChatModel
from backend.services.llm_utils import extract_json_object
from backend.services.pending_items import (
    extract,
    finalize_items,
    render_spec,
)
from backend.services.prompts import (
    DOC_FIX_PROMPT,
    DOC_REVIEW_PROMPT,
    DOC_REVIEW_SYSTEM_PROMPT,
    DOC_REWRITE_PROMPT,
    DOC_SECTION_REWRITE_PROMPT,
)
from backend.services.review_defects import (
    finalize_verdict,
    issues_text as defects_text,
    normalize_issues,
    render_category_rules,
    render_product_rules,
    render_pending_list,
    render_pending_section,
)
from backend.services.stream_reply import astream_filtered_text, astream_text

logger = logging.getLogger(__name__)

_REWRITE_SYSTEM_PROMPT = "你是一位严谨的技术文档撰写者。直接输出完整的 Markdown 正文，不要解释。"

# 严重度排序：`high` 最严重，改写门槛按「rank <= 门槛的 rank」判定
_SEVERITY_RANK: dict[str, int] = {"high": 0, "medium": 1, "low": 2}

# 一次分节改写最多重写几节。超过 2 节时串行多次请求既拉长耗时又重复携带前缀 token，
# 且有跨节口径不一致的风险，直接退回 1 次整篇重写更省钱也更干脆。
MAX_REWRITE_SECTIONS = 2

# 拼回后的正文如果比原文短这么多，说明分节改写把内容弄丢了，退回整篇重写
_MIN_KEPT_RATIO = 0.6

# 整篇改写稿如果比初稿短这么多，同样视为「改写把内容删掉了」——**直接不采用改稿**。
# 线上实证（2026-11-19）：接口文档初稿 11439 字符，改写后只剩 6154（54%），
# 被改写掉的不是「该删的冗余」，而是整节接口清单。改写只被允许修正被点名的问题，
# 没有任何一类判据要求「写得更短」，所以缩水到这个比例就不可能是合规的改写。
_MIN_REWRITE_RATIO = _MIN_KEPT_RATIO

# 但「缩水」只在正文有一定体量时才判：夹具里的文档常常只有几十个字符，
# 拿它算比例等于把「样例短」当成「内容丢了」。
_MIN_REWRITE_GUARD_CHARS = 200

# `detail` 的软截断长度。模型偶尔会把整段原文塞进 detail，截断只是兜底——
# 真正的防线是提示词里那条「严禁摘录原文」。
_MAX_DETAIL_CHARS = 60


def _clip(text: str, limit: int = _MAX_DETAIL_CHARS) -> str:
    """把 `detail` 截断到指定长度（超长加省略号）。"""
    stripped = (text or "").strip()
    return stripped if len(stripped) <= limit else f"{stripped[:limit].rstrip()}…"


def reaches_severity(severity: str, min_severity: str) -> bool:
    """该严重度是否达到门槛（`high` 是最严重的一档）。

    整篇链路与分章节链路共用这一处判定——两条链路的改写门槛必须是同一个口径，
    否则「同一份文档在 PRD 侧改、在接口文档侧不改」就成了配置玄学。

    等级缺失或非法一律返回 `False`：与 `pending_items` 的重要性等级同口径，
    **不替模型猜等级**。

    Args:
        severity: 该条问题的严重度。
        min_severity: 门槛（`high` / `medium` / `low`）。

    Returns:
        是否达到门槛。
    """
    rank = _SEVERITY_RANK.get(str(severity or "").strip().lower())
    if rank is None:
        return False
    return rank <= _SEVERITY_RANK.get(str(min_severity).strip().lower(), 0)


@dataclass
class DocumentReviewResult:
    """一次整篇审核的判定。字段与 PRD 的单章节审核保持一致的语义。"""

    verdict: str
    issues: list[dict[str, Any]] = field(default_factory=list)
    instruction: str = ""

    @property
    def needs_revision(self) -> bool:
        return self.verdict == "revise" and bool(self.issues or self.instruction.strip())

    def triggers_rewrite(self, min_severity: str = "high") -> bool:
        """是否真的要动笔改写：审核认为有问题，且**严重度达到门槛**。

        为什么与 `needs_revision` 分开：审核的判定与「要不要花一次调用去改」是两件事。
        `verdict=revise` 只说明「有问题」，而 medium 里的「结构不符」「空泛表述」
        这类口径几乎必然命中——按它改写会让「审一次 → 改一次」变成常态，
        时延翻倍而收益极小。因此改写只看 high，medium 照样报给用户，只是不自动改。

        Args:
            min_severity: 触发改写的最低严重度（`high` / `medium` / `low`）。

        Returns:
            是否触发改写。
        """
        if not self.needs_revision:
            return False
        if not self.issues:
            # 只给了指令、没有逐条问题：无从按等级筛选，按原口径放行
            return True
        for issue in self.issues:
            if reaches_severity(str(issue.get("severity") or ""), min_severity):
                return True
        return False

    def issues_text(self) -> str:
        """把问题清单排成给改写提示词用的编号列表（`[severity] where：detail`）。

        空清单的占位句与 `detail` 的截断（60 字）是这条链路的既有口径，
        实现在 `review_defects.issues_text` 一处（与 PRD 章节链路共用）。
        """
        return defects_text(
            self.issues, empty_text="（审核未给出逐条问题）", clip=_clip
        )

    def summary(self) -> str:
        """一句话结论：优先第一条 high，否则第一条问题；没有问题时给明「未发现缺陷」。

        没有问题的结论不能留空：`review` 事件的 `content` 与落库的 `summary` 都是这一句
        （界面在通过态下直接显示它）。空串读起来像「没审」，与「审过且没问题」混在一起。
        生成时被服务端丢光的条目也走这里——那时判定已降成 `pass`，这句就是唯一说明。
        """
        for issue in self.issues:
            if str(issue.get("severity") or "") == "high":
                return str(issue.get("detail") or "")
        return str(self.issues[0].get("detail") or "") if self.issues else "未发现缺陷"


@dataclass
class ReviewOutcome:
    """一次「审核 + 改写」的最终产物。

    异步生成器不能有返回值，因此结果由调用方传入一个空壳、由 `stream_review_and_rewrite`
    回填。调用方在**消费完事件流之后**读它，拿到的就是可以写进 `done` 的正文与清单。
    """

    # 最终正文：没改写就是初稿，改写成功则是改写稿（干净、已剥离标记块）
    final_reply: str = ""
    # 随最终正文一起定下来的待确认清单（由后端重新分配 id）
    pending_items: list[dict[str, Any]] = field(default_factory=list)
    # 是否真的发生了一次改写（供 review 结论标记）
    rewritten: bool = False


@dataclass(frozen=True, slots=True)
class ProductContext:
    """一条审核 / 修复链路需要的**一份产物的上下文**，收成一个小结构。

    为什么不是几个平行参数：`doc_type`（SSE 事件字段）、`doc_kind`（结论归属 / 落库目标）、
    `label`（阶段文案）三者描述的是**同一份产物**，必须自洽；各收一个字符串时，
    调用方随手写 `doc_type="api_doc"` + `kind="prompts"` 也能通过类型检查，症状只是
    「事件里说接口文档、结论记到了提示词上」。收成结构之后，它们只能一起给。

    `writing_rules` 是该产物的产出规范（技能包整段注入，可能为空 = 降级）；
    `upstream` 是审核 / 修复用的上游材料（审核侧骨架化、修复侧全文，见
    `document_service._product_context`）。
    """

    doc_kind: str
    doc_type: str
    label: str
    writing_rules: str = ""
    upstream: str = ""
    # 全管线共享前缀（#105 / ADR 0005）：传入时，审核 / 改写 / 修复均以
    # `[部署级 System, 方案级 Human, 本次任务 Human]` 组装消息，保证前缀逐字一致。
    solution_context: SolutionContext | None = None
    skill_artifacts: Mapping[str, str] | None = None


def _resolve_tail_rules_and_artifacts(
    *,
    shared_prefix: bool,
    doc_kind: str,
    writing_rules: str,
    skill_artifacts: Mapping[str, str] | None,
) -> tuple[str, Mapping[str, str] | None]:
    """统一计算尾消息里的产出规范说明，并与部署级前缀的技能包加载实况保持一致。

    技能包已加载且走共享前缀时只放简洁引用（避免重复注入数万字符削弱 KV 缓存）；
    技能包缺失时如实给出降级说明（含 `ProductSpec.missing_rules_fallback`），
    避免 `messages[0]` 写「未加载」而 `messages[2]` 却宣称「已完整注入」。
    """
    if not shared_prefix:
        return (writing_rules or "（未提供产出规范，按通用规范核对）"), skill_artifacts
    loaded = skill_artifacts if skill_artifacts is not None else load_product_skills(doc_kind)
    has_rules = bool(loaded and any((v or "").strip() for v in loaded.values()))
    if has_rules:
        return "（产出规范已完整注入上方部署级前缀，请严格对齐。）", loaded
    return (writing_rules or "（技能包未加载，请按通用规范核对。）"), loaded


def _assemble_messages(
    *,
    system_prompt: str,
    user_body: str,
    shared_prefix: bool,
    doc_kind: str,
    solution_context: SolutionContext | None,
    loaded_artifacts: Mapping[str, str] | None,
) -> list[BaseMessage]:
    """按是否启用全管线共享前缀，组装三段式或两段式消息。"""
    if shared_prefix and solution_context is not None:
        return build_shared_prefix_messages(
            doc_kind,
            solution_context,
            task_prompt=f"{system_prompt}\n\n{user_body}",
            artifacts=loaded_artifacts,
        )
    return _build_messages(system_prompt, user_body)


def review_messages(
    *,
    document: str,
    writing_rules: str,
    requirements: str,
    section_titles: str = "",
    pending_section: str = "",
    doc_kind: str = "",
    solution_context: SolutionContext | None = None,
    skill_artifacts: Mapping[str, str] | None = None,
) -> list[BaseMessage] | None:
    """组装整篇审核的消息；正文为空时返回 `None`（无可审核的内容）。

    传入 `solution_context` 时走三段式全管线共享前缀（`messages[0]` 部署级 +
    `messages[1]` 方案级 + `messages[2]` 评审指令与待审正文）；未传入时保留既有
    两段式形态，兼容直接调本函数的纯单测。
    """
    text = (document or "").strip()
    if not text:
        return None
    shared_prefix = solution_context is not None and bool(doc_kind)
    rules_in_tail, loaded = _resolve_tail_rules_and_artifacts(
        shared_prefix=shared_prefix,
        doc_kind=doc_kind,
        writing_rules=writing_rules,
        skill_artifacts=skill_artifacts,
    )
    upstream_in_tail = (
        "（需求输入、全部澄清记录与上游全文已完整注入上方方案级上下文，请逐条比对。）"
        if shared_prefix
        else (requirements or "（未提供上游材料）")
    )
    user_body = DOC_REVIEW_PROMPT.format(
        writing_rules=rules_in_tail,
        requirements=upstream_in_tail,
        section_titles=section_titles.strip() or "（未能识别章节标题，无法定位的问题请写空串）",
        document=text,
        category_rules=render_category_rules(),
        product_rules=render_product_rules(doc_kind),
        pending_section=pending_section,
    )
    return _assemble_messages(
        system_prompt=DOC_REVIEW_SYSTEM_PROMPT,
        user_body=user_body,
        shared_prefix=shared_prefix,
        doc_kind=doc_kind,
        solution_context=solution_context,
        loaded_artifacts=loaded,
    )


def parse_review_text(raw: str, *, allow_missing_pending: bool = False) -> DocumentReviewResult:
    """把模型吐出的审核文本解析成判定。

    **永不抛异常**：JSON 解析不出来时按「通过」处理（保留给直接调用解析器的纯单测；
    生产流式审核入口 `stream_review_and_rewrite` / `stream_review_only` 均在调用本函数前
    检查 `extract_json_object`，非法/截断 JSON 按 C-R1 判未审成、不写假通过）。

    Args:
        raw: 模型输出的原始文本。
        allow_missing_pending: 这一时点是否允许「清单漏登记」。生成链路传 `False`
            （服务端强制：那时清单还没抽出来，该判定不可能成立，报了也不进结论）；
            重审 / 修复后的重审传 `True`。严重度一律按类别覆写，见 `review_defects`。
    """
    parsed = extract_json_object(raw)
    if parsed is None:
        logger.warning(
            "整篇文档审核返回的不是合法 JSON，按通过处理",
            extra={"event": "doc.review_invalid_json"},
        )
        return DocumentReviewResult(verdict="pass")

    issues = parsed.get("issues")
    raw_issues = [item for item in issues if isinstance(item, dict)] if isinstance(issues, list) else []
    normalized_issues = normalize_issues(raw_issues, allow_missing_pending=allow_missing_pending)
    instruction = str(parsed.get("instruction") or "")
    verdict = str(parsed.get("verdict") or "").strip().lower()
    if verdict not in ("pass", "revise"):
        verdict = "revise" if normalized_issues else "pass"
    verdict, instruction = finalize_verdict(
        verdict,
        issues=normalized_issues,
        instruction=instruction,
        dropped=len(raw_issues) - len(normalized_issues),
    )
    return DocumentReviewResult(
        verdict=verdict,
        issues=normalized_issues,
        instruction=instruction,
    )


def rewrite_whole_document_messages(
    *,
    document: str,
    review: DocumentReviewResult,
    writing_rules: str,
    doc_kind: str = "",
    solution_context: SolutionContext | None = None,
    skill_artifacts: Mapping[str, str] | None = None,
) -> list[BaseMessage]:
    """组装「按审核问题重写全文」的消息。"""
    shared_prefix = solution_context is not None and bool(doc_kind)
    rules_in_tail, loaded = _resolve_tail_rules_and_artifacts(
        shared_prefix=shared_prefix,
        doc_kind=doc_kind,
        writing_rules=writing_rules,
        skill_artifacts=skill_artifacts,
    )
    body = DOC_REWRITE_PROMPT.format(
        issues=review.issues_text(),
        instruction=review.instruction or "按问题清单逐条修正",
        writing_rules=rules_in_tail,
        document=document,
        pending_spec=render_spec(),
    )
    return _assemble_messages(
        system_prompt=_REWRITE_SYSTEM_PROMPT,
        user_body=body,
        shared_prefix=shared_prefix,
        doc_kind=doc_kind,
        solution_context=solution_context,
        loaded_artifacts=loaded,
    )


def section_rewrite_messages(
    *,
    section_heading: str,
    section_text: str,
    review: DocumentReviewResult,
    writing_rules: str,
    doc_kind: str = "",
    solution_context: SolutionContext | None = None,
    skill_artifacts: Mapping[str, str] | None = None,
) -> list[BaseMessage]:
    """组装「只重写某一节」的消息。"""
    shared_prefix = solution_context is not None and bool(doc_kind)
    rules_in_tail, loaded = _resolve_tail_rules_and_artifacts(
        shared_prefix=shared_prefix,
        doc_kind=doc_kind,
        writing_rules=writing_rules,
        skill_artifacts=skill_artifacts,
    )
    body = DOC_SECTION_REWRITE_PROMPT.format(
        issues=review.issues_text(),
        instruction=review.instruction or "按问题清单逐条修正",
        section_heading=section_heading,
        section_text=section_text or "（该节当前没有内容）",
        writing_rules=rules_in_tail,
        pending_spec=render_spec(),
    )
    return _assemble_messages(
        system_prompt=_REWRITE_SYSTEM_PROMPT,
        user_body=body,
        shared_prefix=shared_prefix,
        doc_kind=doc_kind,
        solution_context=solution_context,
        loaded_artifacts=loaded,
    )


def fix_messages(
    *,
    document: str,
    review: DocumentReviewResult,
    writing_rules: str,
    upstream: str,
    pending_items: list[dict[str, Any]] | None = None,
    doc_kind: str = "",
    solution_context: SolutionContext | None = None,
    skill_artifacts: Mapping[str, str] | None = None,
) -> list[BaseMessage]:
    """组装「按审核结论修复全文」的消息（`review_fix` 任务的重写那一步）。"""
    shared_prefix = solution_context is not None and bool(doc_kind)
    rules_in_tail, loaded = _resolve_tail_rules_and_artifacts(
        shared_prefix=shared_prefix,
        doc_kind=doc_kind,
        writing_rules=writing_rules,
        skill_artifacts=skill_artifacts,
    )
    upstream_in_tail = (
        "（需求输入、全部澄清记录与上游全文已完整注入上方方案级上下文，请严格对齐修复。）"
        if shared_prefix
        else (upstream or "（未提供上游材料，仅依据当前正文与产出规范修复）")
    )
    body = DOC_FIX_PROMPT.format(
        issues=review.issues_text(),
        instruction=review.instruction or "按问题清单逐条修正",
        upstream=upstream_in_tail,
        writing_rules=rules_in_tail,
        document=document,
        pending_spec=render_spec(),
        pending_list=render_pending_list(pending_items),
    )
    return _assemble_messages(
        system_prompt=_REWRITE_SYSTEM_PROMPT,
        user_body=body,
        shared_prefix=shared_prefix,
        doc_kind=doc_kind,
        solution_context=solution_context,
        loaded_artifacts=loaded,
    )


def conclusion_to_review(
    conclusion: dict[str, Any] | None, *, label: str = ""
) -> DocumentReviewResult:
    """把**落库的审核结论**还原成修复用的判定；不是「有问题」就 400。

    为什么必须校验而不是「有多少条问题就改多少」：修复的唯一起点是那条结论
    （「有问题」才可点，见 ARCHITECTURE §3.8）。没有这条校验，一次迟到的请求
    也能把一份**审核通过**的正文悄悄换掉——用户只会看到正文变了，却不知道为什么。

    **这道把关只有一处**：建任务那一刻（`job_inputs._fix_inputs`）与真正开跑那一刻
    （`document_service.fix_document_stream`）都调它，不各自再写一遍 `verdict == revise`——
    两处写法一旦漂移，就会出现「门口放行、开跑时拒绝」这种自相矛盾的表现。

    结论里没有 `instruction` 这一列（落库形状见 `review_data`），这里用一句话总结兜底：
    逐条问题仍然原样喂给提示词，那才是模型真正要改的东西。

    Args:
        conclusion: `document_versions.review` 解出来的对象；`None` 表示这一版没审过。
        label: 产物名（「接口文档」等），用来让文案直接说清是哪一份不能修；空串时用
            「当前版本」这种通用说法。

    Returns:
        可直接喂给 `fix_messages` 的判定（`verdict` 恒为 `revise`）。

    Raises:
        AppError: 结论缺失或不是 `revise`（`INVALID_REQUEST`，400）。
    """
    data = conclusion if isinstance(conclusion, dict) else {}
    verdict = str(data.get("verdict") or "").strip().lower()
    if verdict != "revise":
        subject = label or "当前版本"
        raise AppError(
            ErrorCode.INVALID_REQUEST,
            f"{subject}的审核结论不是「有问题」，无法按结论修复。请先重新审核，"
            "确认确实有问题后再修复。",
        )
    issues: list[dict[str, Any]] = []
    for item in data.get("issues") or []:
        if not isinstance(item, dict):
            continue
        issue = dict(item)
        # PRD 的结论按章定位（`section_title`），整篇结论用 `where`；统一到 `where`
        # 一处，`issues_text()` 才不必知道「这份文档是哪种产物」。
        if not str(issue.get("where") or "").strip():
            issue["where"] = str(issue.get("section_title") or "")
        issues.append(issue)
    return DocumentReviewResult(
        verdict="revise",
        issues=issues,
        instruction=str(data.get("summary") or "").strip(),
    )


def review_data(
    kind: str,
    *,
    verdict: str,
    summary: str,
    issues: list[dict[str, Any]] | None = None,
    rewritten: bool = False,
    attempted: bool = True,
) -> dict[str, Any]:
    """构造审核结论的数据形状——**事件与入库共用同一份**。

    为什么必须有这一个函数：SSE 的 `review` 事件负责订阅期间的即时展示，落库那条
    才是刷新 / 换设备后的唯一来源。两处各拼一份 dict 的后果不是报错，而是「同一次
    审核在界面上与刷新后长得不一样」——那种偏差只能靠人眼发现。

    三份产物的结论形状**逐字相同**（票 #94）：`kind` 只回答「这是哪一份产物的结论」，
    不引入任何按产物分叉的字段。分章时代那个 `failed_sections`（失败章节清单）已随
    分章链路退役——它恒为空，留在契约里只会让人以为「哪天会有值」。

    Args:
        kind: 产物类型（`prd` / `api_docs` / `prompts`）。
        verdict: `pass` / `revise`；**空串表示没审成**（不是通过）。
        summary: 一句话结论。
        issues: 逐条问题与严重度。
        rewritten: 本次是否真的执行了改写。
        attempted: 这次审核**有没有真的试过**。它是「审失败」与「没审」的分界：
            调用挂了、回的不是 JSON 都是「试过但没成」；`review_enabled=false` 的
            入口（快捷流程）连事件都不发，压根不存在这个字段。**别靠判定空串去猜**：
            空串是「没审成」的结果，而不是「试过」的证据（空正文那条路同样是空串，
            但它不是失败）。

    Returns:
        可 JSON 序列化的结论对象，含审核时间 `reviewed_at`（UTC ISO 8601）。
    """
    return {
        "kind": kind,
        "verdict": verdict,
        "summary": summary,
        "issues": list(issues or []),
        "rewritten": bool(rewritten),
        "reviewed_at": utc_now_text(),
        "attempted": bool(attempted),
    }


def review_event(
    kind: str,
    review: DocumentReviewResult | None,
    *,
    rewritten: bool = False,
    attempted: bool = True,
) -> StreamEvent:
    """构造 `review` 事件（订阅期间的即时展示；落库另走收尾）。

    `review is None` 表示**没审成**：判定给空串、总结说「审核未完成」。
    它**绝不能报成 `pass`**——把失败伪装成通过是最误导人的一条假记录，
    而落库侧也据此不写结论（没有结论 ≠ 通过，界面标「审核失败」）。

    `attempted=False` 只给「没什么可审」那条路（正文为空）：它同样没有结论，但
    **不是一次失败**，因此收尾不写 `review_failed_at`（见 `review_data` 的同名参数）。
    """
    if review is None:
        summary = "审核未完成"
        return StreamEvent(
            type="review",
            content=summary,
            data=review_data(
                kind,
                verdict="",
                summary=summary,
                rewritten=rewritten,
                attempted=attempted,
            ),
        )
    summary = review.summary()
    return StreamEvent(
        type="review",
        content=summary,
        data=review_data(
            kind,
            verdict=review.verdict,
            summary=summary,
            issues=review.issues,
            rewritten=rewritten,
            attempted=attempted,
        ),
    )


def stage_chunk_event(stage: str, text: str, doc_type: str) -> StreamEvent:
    """构造「阶段内的流式文本」事件（审核意见 / 改写稿）。

    它与正文 `chunk` 是两条独立通道：`chunk` 描述的是**产物正文**，前端会拼进预览；
    `stage_chunk` 描述的是**当前阶段模型的原始输出**，前端只在一个附属面板里滚动展示。
    混用会让审核意见跑到文档正文里去，所以宁可多一个事件类型。
    """
    return StreamEvent(
        type="stage_chunk",
        content=text,
        data={"stage": stage, "doc_type": doc_type},
    )


@dataclass
class _RewritePlan:
    """一次分节改写的计划：哪些节要重写、各自背着哪些问题。"""

    preamble: str
    sections: list[DocSection]
    targets: list[tuple[DocSection, list[dict[str, Any]]]]


def plan_section_rewrites(
    document: str, review: DocumentReviewResult
) -> _RewritePlan | None:
    """决定这次走「分节改写」还是「整篇重写」。

    返回 `None` 表示**退回整篇重写**。兜底条件（宁可多花一次调用，也不要改错地方
    或把正文改坏）：

    - 文档切不出任何 `## ` 章节——无从定位；
    - `where` 一条都对不上——模型没给定位，或给了文档里不存在的章节名；
    - 命中的章节超过 `MAX_REWRITE_SECTIONS`——问题铺得太开，逐节重写要发 N 次调用，
      还要承担「N 节之间口径不一致」的风险，不如整篇重写一次来得干净。

    Args:
        document: 待改写的完整正文（已剥离标记块）。
        review: 审核结论。

    Returns:
        改写计划；`None` 表示走整篇重写。
    """
    preamble, sections = split_sections(document)
    if not sections:
        return None

    grouped: dict[str, list[dict[str, Any]]] = {}
    for issue in review.issues:
        section = resolve_where(str(issue.get("where") or ""), sections)
        if section is None:
            continue  # 无人认领的问题：交整篇重写一并处理
        grouped.setdefault(section.heading, []).append(issue)

    if not grouped or len(grouped) > MAX_REWRITE_SECTIONS:
        return None

    return _RewritePlan(
        preamble=preamble,
        sections=sections,
        targets=[
            (section, grouped[section.heading])
            for section in sections
            if section.heading in grouped
        ],
    )


def merge_pending_items(
    base: list[dict[str, Any]],
    extra: list[dict[str, Any]],
    *,
    rewritten_headings: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """合并改前与改后的待确认清单，**重新排序并重新分配 id**。

    为什么需要它：分节改写只重写其中几节，重新 `extract` 拿到的只有那几节的新项。
    若直接覆盖，未改写章节的待确认项会**整批丢失**——用户会发现「改了一节，
    清单里少了一半问题」。

    合并规则：
    - 属于**被改写章节**的旧项出局（该节的问题已被重新判定：解决了的会消失，
      还在的新稿里会重新出现）；
    - 新稿的项 + 保留的旧项，按 `question` 去重（新稿优先）；
    - 最后统一走 `finalize_items` 重新排序、重新分配 id，保证 id 连续不重号。

    Args:
        base: 改写前的清单。
        extra: 改写节新 `extract` 出来的项。
        rewritten_headings: 本次真正被改写的章节标题行。

    Returns:
        合并后的清单。
    """
    targets = [text for text in (normalize_heading(h) for h in rewritten_headings) if text]

    def belongs_to_rewritten(item: dict[str, Any]) -> bool:
        for field in (normalize_heading(name) for name in sections_field_of(item)):
            if not field:
                continue
            for target in targets:
                if field == target or field in target or target in field:
                    return True
        return False

    kept = [item for item in base if not belongs_to_rewritten(item)]

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in list(extra) + kept:
        question = str(item.get("question") or "").strip()
        if question:
            if question in seen:
                continue
            seen.add(question)
        merged.append(item)
    return finalize_items(merged)


async def _stream_whole_rewrite(
    llm: StreamingChatModel,
    *,
    document: str,
    review: DocumentReviewResult,
    writing_rules: str,
    doc_type: str,
    label: str,
    outcome: ReviewOutcome,
    doc_kind: str = "",
    solution_context: SolutionContext | None = None,
    skill_artifacts: Mapping[str, str] | None = None,
) -> AsyncIterator[StreamEvent]:
    """整篇重写一次（改造前的原行为，现在是分节改写的兜底路径）。

    事件序列与改造前**逐字一致**：若干 `stage_chunk(rewriting)` → 一条
    `part{replace}`。改写失败保留初稿，不抛异常。
    """
    chunks: list[str] = []
    try:
        async for clean in astream_filtered_text(
            llm,
            rewrite_whole_document_messages(
                document=document,
                review=review,
                writing_rules=writing_rules,
                doc_kind=doc_kind,
                solution_context=solution_context,
                skill_artifacts=skill_artifacts,
            ),
            raw_chunks=chunks,
        ):
            yield stage_chunk_event("rewriting", clean, doc_type)

        rewritten_text = "".join(chunks).strip()
        if rewritten_text:
            final_reply, items = extract(rewritten_text)
            if (
                len(document) >= _MIN_REWRITE_GUARD_CHARS
                and len(final_reply) < len(document) * _MIN_REWRITE_RATIO
            ):
                # 改写把正文删掉了一大半：不采用这一稿，保留初稿。改写只允许修正被点名
                # 的问题，没有任何判据要求「写短」——缩水到这个比例只能是内容丢了
                # （线上实证：接口文档 11439 → 6154 字符，整节接口清单被删）。
                logger.warning(
                    "%s 改写稿从 %d 字符缩到 %d，已保留初稿",
                    label,
                    len(document),
                    len(final_reply),
                    extra={"event": "doc.rewrite_shrunk"},
                )
                yield StreamEvent(
                    type="stage",
                    content="改写稿明显缩水，已保留初稿",
                    data={"stage": "rewriting", "doc_type": doc_type, "note": "改写稿缩水"},
                )
                return
            outcome.final_reply = final_reply
            outcome.pending_items = items
            outcome.rewritten = True
            # 初稿已经以 `chunk` 流出去过，改写稿必须整段覆盖，否则预览里会叠字
            yield StreamEvent(
                type="part",
                content="",
                data={"text": final_reply, "replace": True},
            )
    except Exception:  # noqa: BLE001 - 改写失败保留初稿
        logger.warning(
            "%s改写失败，保留初稿", label, exc_info=True, extra={"event": "doc.rewrite_failed"}
        )


async def _stream_section_rewrites(
    llm: StreamingChatModel,
    *,
    plan: _RewritePlan,
    review: DocumentReviewResult,
    document: str,
    writing_rules: str,
    doc_type: str,
    label: str,
    outcome: ReviewOutcome,
    doc_kind: str = "",
    solution_context: SolutionContext | None = None,
    skill_artifacts: Mapping[str, str] | None = None,
) -> AsyncIterator[StreamEvent]:
    """按计划逐节重写，拼回全文后整段覆盖。

    只重写命中的那几节，输出量从「整篇」降到「N 节」——这是整条链路里最贵的一次
    调用，也是省时的主要来源。

    兜底：
    - **单节**失败或返回空 → 只保留该节原稿，其余节照常替换，**不**连累整篇；
    - 一节都没改成 → 退回整篇重写。

    ⚠️ 退回整篇重写时，此前已经流出去的分节 `stage_chunk` 会残留在阶段面板里
    （前端只在换阶段时清空，而两步同属 `rewriting`）。这是罕见路径，宁可面板上
    多一段，也不能把正文改坏。
    """
    final_sections = list(plan.sections)
    rewritten_headings: list[str] = []
    new_items: list[dict[str, Any]] = []

    for target, issues in plan.targets:
        # 只把归属本节的问题喂给改写：其它节的问题与它无关，混进去会诱导顺带改写
        scoped = DocumentReviewResult(
            verdict="revise", issues=issues, instruction=review.instruction
        )
        chunks: list[str] = []
        try:
            async for clean in astream_filtered_text(
                llm,
                section_rewrite_messages(
                    section_heading=target.heading,
                    section_text=target.body,
                    review=scoped,
                    writing_rules=writing_rules,
                    doc_kind=doc_kind,
                    solution_context=solution_context,
                    skill_artifacts=skill_artifacts,
                ),
                raw_chunks=chunks,
            ):
                yield stage_chunk_event("rewriting", clean, doc_type)
        except Exception:  # noqa: BLE001 - 单节失败不影响其它节
            logger.warning(
                "章节 %s 改写失败，保留原稿",
                target.heading,
                exc_info=True,
                extra={"event": "doc.section_rewrite_failed"},
            )
            continue

        # 模型常把标题行再输出一遍，`join_sections` 也会加一次——去掉，否则标题重复
        section_body = strip_heading("".join(chunks).strip(), target.heading)
        if not section_body:
            continue
        clean_body, items = extract(section_body)
        new_items.extend(items)
        final_sections = [
            DocSection(target.heading, clean_body)
            if section.heading == target.heading
            else section
            for section in final_sections
        ]
        rewritten_headings.append(target.heading)

    if not rewritten_headings:
        logger.warning(
            "%s 分节改写没有产出任何内容，退回整篇重写",
            label,
            extra={"event": "doc.section_rewrite_empty"},
        )
        async for event in _stream_whole_rewrite(
            llm,
            document=document,
            review=review,
            writing_rules=writing_rules,
            doc_type=doc_type,
            label=label,
            outcome=outcome,
            doc_kind=doc_kind,
            solution_context=solution_context,
            skill_artifacts=skill_artifacts,
        ):
            yield event
        return

    merged_text = join_sections(plan.preamble, final_sections)
    if len(merged_text) < len(document) * _MIN_KEPT_RATIO:
        # 拼回来比原文短太多 = 内容被弄丢了。整篇重写一次，别把残稿交给用户。
        logger.warning(
            "%s 分节改写后正文从 %d 字符缩到 %d，退回整篇重写",
            label,
            len(document),
            len(merged_text),
            extra={"event": "doc.section_rewrite_shrunk"},
        )
        async for event in _stream_whole_rewrite(
            llm,
            document=document,
            review=review,
            writing_rules=writing_rules,
            doc_type=doc_type,
            label=label,
            outcome=outcome,
            doc_kind=doc_kind,
            solution_context=solution_context,
            skill_artifacts=skill_artifacts,
        ):
            yield event
        return

    outcome.final_reply = merged_text
    outcome.pending_items = merge_pending_items(
        outcome.pending_items, new_items, rewritten_headings=tuple(rewritten_headings)
    )
    outcome.rewritten = True
    # 预览里的正文是整篇：这里必须整段覆盖，不能只发被改写的那一节
    yield StreamEvent(
        type="part",
        content="",
        data={"text": merged_text, "replace": True},
    )


async def stream_review_and_rewrite(
    llm: StreamingChatModel,
    *,
    context: ProductContext,
    document: str,
    outcome: ReviewOutcome,
    review_llm: StreamingChatModel | None = None,
    section_titles: str = "",
) -> AsyncIterator[StreamEvent]:
    """整篇审核 →（必要时）改写一次，**全程把模型输出流给前端**。

    为什么要流：审核与改写都是整篇量级的调用，静默期动辄几十秒，用户看不到任何进展，
    只能怀疑卡死了。这里把两步的原始输出实时推出去，前端挂在阶段条下方滚动展示，
    「正在审核 / 正在改写」于是有了可感知的证据。

    产出的事件序列：
    - `stage(reviewing)` → 若干 `stage_chunk`（审核意见原文）
    - 需要改写时 `stage(rewriting)` → 若干 `stage_chunk`（改写稿原文）
    - 改写成功时 `part{replace}`（定稿正文，整段覆盖初稿）
    - 末尾一条 `review`（结论；订阅期间即时展示，收尾时随正文一起落库）

    改写优先走**分节改写**（只重写受影响的章节），定位不到或面太大时退回整篇重写
    （见 `plan_section_rewrites`）。

    Args:
        llm: 流式模型（撰写用的大窗口实例）。
        context: 这份产物的上下文（产出规范 / 事件身份 / 展示名，见 `ProductContext`）。
            `context.solution_context` 承载全管线共享方案级上游全文（ADR 0005，不再骨架化）。
        document: 待审的完整正文（已剥离标记块的干净正文）。
        outcome: **输出参数**。生成器没有返回值，最终正文与清单回填到这里；
            调用方在消费完事件流后读取。审核通过且无须改写时它保持调用方给的原值。
        review_llm: 审核专用的**小输出窗口**实例。审核只吐 JSON 批注，用不着生成级
            的输出上限；不传则退回 `llm`（测试注入的假模型正是走这条路）。
        section_titles: 本文档的章节标题清单，作为审核 `where` 的取值域。

    审核失败（调用异常或返回非合法/截断 JSON）均不写结论（`review=None, attempted=True`，
    遵守 C-R1，界面标「审核失败」）、改写失败保留初稿——正文不受影响，任务仍可成功落库。
    """
    settings = get_runtime_config().settings
    auditor = review_llm or llm
    doc_type = context.doc_type
    label = context.label

    messages = review_messages(
        document=document,
        writing_rules=context.writing_rules,
        requirements=context.upstream,
        section_titles=section_titles,
        doc_kind=context.doc_kind,
        solution_context=context.solution_context,
        skill_artifacts=context.skill_artifacts,
    )
    if messages is None:
        # 正文为空：没什么可审的。给一条「没审成」的结论收场（不写一条「通过」——
        # 没有结论 ≠ 通过），但 `attempted=False`：这不是一次失败，收尾不该记失败时间。
        yield review_event(context.doc_kind, None, attempted=False)
        return

    yield StreamEvent(
        type="stage",
        content=f"正在审核{label}…",
        data={"stage": "reviewing", "doc_type": doc_type},
    )
    raw_chunks: list[str] = []
    try:
        async for delta in astream_text(auditor, messages):
            raw_chunks.append(delta)
            yield stage_chunk_event("reviewing", delta, doc_type)
    except Exception:  # noqa: BLE001 - 审核调用异常按未审成降级（C-R1：不写结论，保正文）
        logger.warning(
            "整篇文档审核失败，按未审成降级（不写结论，保留正文）",
            exc_info=True,
            extra={"event": "doc.review_degraded"},
        )
        yield review_event(context.doc_kind, None)
        return

    raw = "".join(raw_chunks)
    if extract_json_object(raw) is None:
        # 遵守 C-R1：JSON 被截断或格式非法属于「未审成」，绝不落一条假「通过」结论，
        # 保留已生成的正文并写 `review_failed_at`（界面标「审核失败」）。
        logger.warning(
            "整篇文档审核返回的不是合法 JSON，按未审成降级（不写结论，保留正文）",
            extra={"event": "doc.review_invalid_json"},
        )
        yield review_event(context.doc_kind, None)
        return

    review = parse_review_text(raw)
    # 门槛：审核结论照给（含 medium），但只有达到门槛才真动笔——
    # medium 里的口径几乎必然命中，按它改写会把「审一次 → 改一次」变成常态
    if not review.triggers_rewrite(settings.review_rewrite_min_severity):
        yield review_event(context.doc_kind, review)
        return

    yield StreamEvent(
        type="stage",
        content="审核发现问题，正在改写…",
        data={
            "stage": "rewriting",
            "doc_type": doc_type,
            "note": review.summary(),
            "issues": review.issues,
        },
    )

    plan = plan_section_rewrites(document, review) if settings.doc_section_rewrite_enabled else None
    if plan is None:
        async for event in _stream_whole_rewrite(
            llm,
            document=document,
            review=review,
            writing_rules=context.writing_rules,
            doc_type=doc_type,
            label=label,
            outcome=outcome,
            doc_kind=context.doc_kind,
            solution_context=context.solution_context,
            skill_artifacts=context.skill_artifacts,
        ):
            yield event
    else:
        async for event in _stream_section_rewrites(
            llm,
            plan=plan,
            review=review,
            document=document,
            writing_rules=context.writing_rules,
            doc_type=doc_type,
            label=label,
            outcome=outcome,
            doc_kind=context.doc_kind,
            solution_context=context.solution_context,
            skill_artifacts=context.skill_artifacts,
        ):
            yield event

    yield review_event(context.doc_kind, review, rewritten=outcome.rewritten)


def _build_messages(system_prompt: str, user_content: str) -> list[BaseMessage]:
    return [SystemMessage(content=system_prompt), HumanMessage(content=user_content)]


async def stream_review_only(
    llm: StreamingChatModel,
    *,
    context: ProductContext,
    document: str,
    section_titles: str = "",
    pending_items: list[dict[str, Any]] | None = None,
) -> AsyncIterator[StreamEvent]:
    """**只审不改**：整篇审核一次，产出结论，不产生任何正文（重新审核专用）。

    与 `stream_review_and_rewrite` 的关系
    ------------------------------------
    同一段审核（同一条提示词、同一个解析、同一个 `review_event` 构造），差别只有三处：

    - **不进入改写**：无论判定如何都不调用模型去改稿（C-R2：重审只更新结论）；
    - **不复用「审核失败按通过处理」**：生成链路里审核是锦上添花，失败可以放行；而一条
      只做审核的任务，失败就是失败——把「没审成」报成 `pass` 会落一条假结论（C-R1）。
      因此这里抛 `AppError`，由任务层转成 `error` 事件（任务判失败、不写结论）；
    - 事件只有 `stage(reviewing)` / `stage_chunk` / `review`，没有 `part`：调用方据此知道
      「这次没有正文可写」。

    Args:
        llm: 审核用的**小输出窗口**实例（只吐 JSON 批注）。
        context: 这份产物的上下文。`context.solution_context` 承载全管线共享方案级上游全文
            （ADR 0005，不再压骨架），`context.writing_rules` 是产出规范，`doc_kind` / `doc_type` /
            `label` 决定结论归属、事件字段与阶段文案。
        document: 待审正文（当前版本全文）。
        section_titles: 本文档的章节标题清单，作为审核 `where` 的取值域。
        pending_items: **当前版本**的待确认清单。重审是「六类全开」的那个时点，清单必须
            整份注入——否则既判不出「漏登记」，也分不清「已登记过的不算缺陷」。

    Raises:
        AppError: 正文为空、调用失败或返回的不是合法 JSON。三种都是「没审成」，
            而不是「审了没问题」。
    """
    messages = review_messages(
        document=document,
        writing_rules=context.writing_rules,
        requirements=context.upstream,
        section_titles=section_titles,
        pending_section=render_pending_section(pending_items),
        doc_kind=context.doc_kind,
        solution_context=context.solution_context,
        skill_artifacts=context.skill_artifacts,
    )
    if messages is None:
        raise AppError(ErrorCode.INVALID_REQUEST, "这份文档还没有正文，无法重新审核")

    yield StreamEvent(
        type="stage",
        content=f"正在审核{context.label}…",
        data={"stage": "reviewing", "doc_type": context.doc_type},
    )
    raw_chunks: list[str] = []
    try:
        async for delta in astream_text(llm, messages):
            raw_chunks.append(delta)
            yield stage_chunk_event("reviewing", delta, context.doc_type)
    except Exception as exc:  # noqa: BLE001 - 统一转成任务失败，绝不报成通过
        logger.warning(
            "%s重新审核失败", context.label, exc_info=True, extra={"event": "doc.rereview_failed"}
        )
        raise AppError(
            ErrorCode.LLM_UPSTREAM_ERROR, f"{context.label}审核没有跑成：{exc}"
        ) from exc

    raw = "".join(raw_chunks)
    if extract_json_object(raw) is None:
        # 与生成链路不同：那边「解析不出来 = 通过」是为了不为难已经生成好的正文，
        # 而这里唯一的产出就是判定，糊掉的判定不能当成没有意见。
        logger.warning(
            "%s重新审核返回的不是合法 JSON，判本次失败",
            context.label,
            extra={"event": "doc.rereview_invalid_json"},
        )
        raise AppError(
            ErrorCode.LLM_UPSTREAM_ERROR, f"{context.label}审核返回的判定无法解析，请再试一次"
        )
    yield review_event(context.doc_kind, parse_review_text(raw, allow_missing_pending=True))


async def stream_fix_and_rereview(
    llm: StreamingChatModel,
    *,
    review_llm: StreamingChatModel,
    context: ProductContext,
    document: str,
    conclusion: dict[str, Any] | None,
    pending_items: list[dict[str, Any]] | None = None,
) -> AsyncIterator[StreamEvent]:
    """按审核结论修复文档并在修复后重审一次（票 #109：审核/改写/修复闭环全部收口在本模块）。"""
    if not (document or "").strip():
        raise AppError(ErrorCode.INVALID_REQUEST, "这份文档还没有正文，无法按结论修复")
    review = conclusion_to_review(conclusion)

    yield StreamEvent(
        type="stage",
        content=f"正在按审核结论重写{context.label}…",
        data={"stage": "writing", "doc_type": context.doc_type},
    )

    chunks: list[str] = []
    try:
        async for clean in astream_filtered_text(
            llm,
            fix_messages(
                document=document,
                review=review,
                writing_rules=context.writing_rules,
                upstream=context.upstream,
                pending_items=pending_items,
                doc_kind=context.doc_kind,
                solution_context=context.solution_context,
                skill_artifacts=context.skill_artifacts,
            ),
            raw_chunks=chunks,
        ):
            yield StreamEvent(type="chunk", content=clean, data={"doc_type": context.doc_type})
    except Exception as exc:  # noqa: BLE001 - 重写失败必须判失败（正文与版本都不动）
        logger.warning(
            "%s按结论修复失败，正文与版本都不动",
            context.label,
            exc_info=True,
            extra={"event": "doc.fix_failed"},
        )
        raise AppError(
            ErrorCode.LLM_UPSTREAM_ERROR, f"{context.label}修复没有跑成：{exc}"
        ) from exc

    rewritten = "".join(chunks).strip()
    if not rewritten:
        raise AppError(
            ErrorCode.LLM_UPSTREAM_ERROR, f"{context.label}修复没有产出正文，请再试一次"
        )
    final_reply, items = extract(rewritten)
    if not final_reply.strip():
        raise AppError(
            ErrorCode.LLM_UPSTREAM_ERROR, f"{context.label}修复产出的正文为空，请再试一次"
        )
    yield StreamEvent(
        type="part",
        content="",
        data={"text": final_reply, "replace": True},
    )

    # 修复后重审：只审不改，沿用同一份全文共享前缀，失败降级为「没有结论」（正文照落库）。
    try:
        async for event in stream_review_only(
            review_llm,
            context=context,
            document=final_reply,
            section_titles="\n".join(extract_headings(final_reply)),
            pending_items=items,
        ):
            yield event
    except Exception:  # noqa: BLE001 - 正文已经写好了，这次重审是加成，不该连坐
        logger.warning(
            "%s修复后的重审没有跑成：正文照落库，结论留空",
            context.label,
            exc_info=True,
            extra={"event": "doc.fix_rereview_failed"},
        )
        yield review_event(context.doc_kind, None)

    yield StreamEvent(
        type="done",
        content="",
        data={"reply": final_reply, "pending_items": items},
    )
