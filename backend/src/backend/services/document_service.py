"""文档业务服务。

负责把对话澄清结果整理成可落地的文档：PRD / 接口文档 / 提示词套件，并支持
对已有文档做优化改写。所有生成都走 LLM 的 `astream` 流式接口，以
`StreamEvent` 事件流的形式逐字推送，与 `conversation_service` 的流式约定一致。

对外暴露三类接口：
- **流式生成**（`*_stream`，供路由层 `StreamingResponse` 消费）：
  - `generate_prd_stream`：根据对话历史 + 问卷答案生成 PRD。
  - `generate_api_docs_stream`：根据 PRD 正文生成接口文档（团队规范由技能包全量注入）。
  - `generate_prompts_stream`：根据 PRD 正文生成提示词套件（产出要求由技能包提供）。
  - `optimize_document_stream`：按用户指令优化既有文档。
- **结构化摘要回填**（`sync_summary_from_conversation`）：从新增对话里抽取用户**明确补充
  或修正**的字段，回填成一份完整摘要，供前端做 Diff 与确认。

提示词模板集中在 `services/prompts.py`，本模块只负责「加载模板 + 拼接变量
+ 调用模型流式生成」，不维护大段提示词文本。

PRD / 接口文档 / 提示词套件三类生成均走技能包驱动：各自从对应技能包
（`skills/prd-generator`、`skills/api-docs-generator`、`skills/prompts-generator`）取用
字段契约、团队规范或产出要求，拼进提示词；技能包缺失时自动降级为 `prompts.py` 里的
内置提示词。这一改动废弃了原先的 RAG 检索：团队规范不再「按 PRD 关键词
挑几条」下发，而是整段注入，避免「检索没命中就悄悄丢规范」的静默降级。

按摘要生成 PRD 与接口文档 / 提示词套件走**同一条整篇生成路径**（票 #92：分章退役）：
大纲 → 整篇撰写 → 整篇审核 → 必要时整篇改写一次。三份产物的事件形状因此一致
（`chunk` 不带章节归属、`part` 只有整段覆盖语义、进度按阶段推进）。

模块划分（避免循环依赖）：
- `llm_utils`：模型输出 → 纯文本 / JSON 的通用处理；
- `prd_skill`：技能包资源定位与输入材料格式化；
- `document_review`：整篇审核 / 改写 / 修复（三份产物共用）。
"""

from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from backend.core.contracts import StreamEvent
from backend.core.errors import AppError, ErrorCode
from backend.core.runtime_config import get_runtime_config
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
from backend.services.job_product_kind import _ensure_product_kind
from backend.services.llm_factory import StreamingChatModel, config_fingerprint, get_llm
from backend.services.llm_utils import extract_json_object
from backend.services.document_review import (
    ProductContext,
    ReviewOutcome,
    conclusion_to_review,
    fix_messages,
    review_event,
    stream_review_and_rewrite,
    stream_review_only,
)
from backend.services.pending_items import (
    PendingBlockSuppressor,
    extract,
    format_pending_items,
    render_spec,
)
from backend.services.prd_skill import (
    NO_CONVERSATION_PLACEHOLDER,
    format_conversation,
    format_requirements_text,
)
from backend.services.prompts import (
    API_DOCS_GENERATION_PROMPT,
    AUTO_CLARIFY_PROMPT,
    CLARIFICATION_REWRITE_PROMPT,
    CONTINUATION_INSTRUCTION,
    NO_API_DOCS_NOTE,
    OPTIMIZE_DOCUMENT_PROMPT_TEMPLATE,
    PRD_GENERATION_PROMPT,
    PRD_SKILL_GENERATION_PROMPT,
    PROMPTS_GENERATION_PROMPT,
    SUMMARY_SYNC_PROMPT_TEMPLATE,
    SUMMARY_SYNC_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
)
from backend.services.skill_registry import load_skill_artifacts
from backend.services.stream_guard import echoes_reference
from backend.services.stream_reply import (
    astream_text,
    collect_reply,
    iter_continuation_events,
    iter_reply_events,
)

logger = logging.getLogger(__name__)

# 续写请求里带多少字符的「上一批结尾」。带**尾部**而不是全文：全文会把续写请求自己
# 顶到上下文窗口上（长文档的正文比它的上游材料还长），而衔接只需要「上一句写到哪」。
CONTINUATION_TAIL_CHARS = 1200

def _product_identity(doc_kind: str) -> tuple[str, str]:
    """取某份产物的事件 `doc_type` 与展示名（统一查文档规格登记表，#105）。"""
    spec = product_spec(doc_kind)
    return spec.doc_type, spec.label


@dataclass(frozen=True, slots=True)
class _PrdPrompt:
    """一份 PRD 整篇生成所需的提示词与配套信息。"""

    # 组装好的三段式共享前缀消息 `[部署级 System, 方案级 Human, 本次任务 Human]`
    messages: list[BaseMessage]
    writing_rules: str
    structure: tuple[str, ...]
    artifacts: dict[str, str] | None = None
    # 写作规范（审核 / 修复要按它核对；技能包缺失时为空串 = 降级）
    writing_rules: str
    # 大纲骨架：模板的一级章节。抽不出时为空元组（大纲随之降级，不发明结构）
    structure: tuple[str, ...]




# ----------------------------------------------------------------------------
# 结构化摘要回填：候选值 → 与原始摘要合并
# ----------------------------------------------------------------------------


def _is_blank(value: Any) -> bool:
    """判断候选值是否「等于没说」：None / 空白串 / 空数组 / 空对象。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    return False


# 结构化集合里允许「原项没填、但前端表单有对应输入框」的子字段。
# 原项缺了这些键时准许模型补上——否则用户说「这个功能的价值是省时间」这类补充
# 会被规则 3 一并丢掉。不在此表里的键仍然一律丢弃（不凭空新增字段）。
LIST_ITEM_KEYS: dict[str, frozenset[str]] = {
    "mvp_features": frozenset({"name", "description", "user_value"}),
    "ui_pages": frozenset({"name", "modules", "notes"}),
}


def _merge_list_item(template_items: list[Any], item: Any, field: str | None = None) -> Any:
    """合并数组里的单个元素。

    对象元素按 `name` 对齐到旧元素做**字段级**合并（模型只回传 `name` 时不会把
    原描述冲掉）；对不上的名称视为用户明确新增的项，保留但只取「旧元素出现过的键 ∪
    `LIST_ITEM_KEYS` 里登记的键」，避免引入摘要里没有、前端也编辑不了的新字段。

    Args:
        template_items: 原始数组，用于按名称对齐与推断允许的键。
        item: 候选数组里的一个元素。
        field: 该数组所属的顶层字段名，用于查 `LIST_ITEM_KEYS`。

    Returns:
        合并后的元素；无法识别时返回 `None`（该元素被丢弃）。
    """
    if isinstance(item, dict):
        extra_keys = LIST_ITEM_KEYS.get(field or "", frozenset())
        name = item.get("name")
        template = next(
            (old for old in template_items if isinstance(old, dict) and old.get("name") == name),
            None,
        )
        if template is None:
            allowed = {key for old in template_items if isinstance(old, dict) for key in old} | extra_keys
            pruned = {key: value for key, value in item.items() if key in allowed} if allowed else dict(item)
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
                # 原项没填、但表单能编辑的子字段：用户明确给了就补上
                merged[key] = item[key]
        return merged

    if isinstance(item, str):
        return item.strip() or None
    if isinstance(item, (int, float, bool)):
        return item
    return None


def _merge_value(old: Any, new: Any, field: str | None = None) -> Any:
    """把候选值合并到原值上。

    Args:
        old: 原始值。
        new: 候选值。
        field: 当前所处的顶层字段名，用于在数组项里判断允许补全的子字段。

    Returns:
        合并后的值；返回 `None` 表示「保持原值」（候选为空、类型不合法或无从判断）。
    """
    # 规则 2：不确定 / 没说的内容保持原值
    if _is_blank(new):
        return None

    if isinstance(old, list):
        if isinstance(new, list):
            merged = [_merge_list_item(old, item, field) for item in new]
            kept = [item for item in merged if item is not None]
            return kept or None
        # 字符串数组允许被「单个字符串」替换（schema 允许数组字段传字符串）
        if isinstance(new, str) and all(isinstance(item, str) for item in old):
            return [new.strip()]
        return None

    if isinstance(old, dict):
        if not isinstance(new, dict):
            return None
        # 规则 3：只认原结构里已有的键，候选里多出来的键直接丢弃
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


def _merge_summary(original: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """把模型给出的候选摘要合并回原始摘要，产出完整的新摘要。

    这是四条回填规则的最后一道闸门：即使模型不守规矩，也不会新增字段、不会把
    已有内容静默清空。规则如下：

    1. 只接受原始摘要里**已存在**的顶层键，候选里多出来的键一律丢弃。
    2. 候选里缺失该键、或候选值为空（`None` / 空串 / 空数组 / 空对象）时，保留原值。
    3. 数组以候选为准（候选数组为空则保留原数组）；对象元素按 `name` 对齐做字段级合并，
       并允许补全 `LIST_ITEM_KEYS` 里登记的子字段。
    4. 只有非空、类型合法的候选值才会覆盖原值。

    Args:
        original: 原始结构化需求摘要。
        candidate: 模型返回的候选摘要。

    Returns:
        合并后的完整摘要（深拷贝，不修改入参）。
    """
    result = copy.deepcopy(original)
    for key, old_value in original.items():
        if key not in candidate:
            continue
        merged = _merge_value(old_value, candidate[key], field=key)
        if merged is not None:
            result[key] = merged
    return result


def review_enabled_for_whole_document(value: bool | None) -> bool:
    """三份整篇类产物本次是否跑「审一次 → 必要时改写一次」。"""
    return value is not False


def format_rewrite_reference(kind: str) -> str:
    """按目标产物取「改写时要对齐的规范」文本（白名单统一取自文档规格登记表，#105）。"""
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


_MAX_SHAPE_ATTEMPTS = 2

"""撰写调用最多试几次「产出文档正文」（不是「重跑整条任务」）。

两次就够：一次原样、一次带硬提示。再多试只会把「模型这条链路不适合写文档」这件事
拖成几分钟的重试风暴，而那种情况用户自己再点一次生成比自动重试更清楚。
"""

# 第二次撰写时追加的硬提示：点明上一次错在哪，并把输出格式讲成「唯一出路」。
# 只追加、不改写原提示词——写作规范、上游材料、模板都还在里面，换掉反而丢信息。
_SHAPE_RETRY_INSTRUCTION = (
    "你上一次的输出被判定为**复述了参考材料**：它把对话记录里的内容当成正文原样写了回来。\n"
    "现在请重新输出这份文档，并严格满足：\n"
    "1. 第一个非空行必须是以 `# ` 开头的一级标题（例如 `# 产品名 产品需求文档（PRD）`）；\n"
    "2. 随后按模板输出全部章节，章节标题用 `## `；\n"
    "3. 不要复述任何对话内容、不要回答对话里的问题、不要写开场白。\n"
    "直接从一级标题开始输出。"
)


def _shape_retry_messages(base: list[BaseMessage]) -> list[BaseMessage]:
    """在首批提示词之后追加一条硬提示，用于「上一次不是文档」的重试。

    Args:
        base: 首批的完整消息（`[SystemMessage, HumanMessage]`）。

    Returns:
        追加一条 `HumanMessage` 后的消息列表；`base` 本身不改。
    """
    return [*base, HumanMessage(content=_SHAPE_RETRY_INSTRUCTION)]


def _continuation_messages(base: list[BaseMessage]) -> Callable[[str], list[BaseMessage]]:
    """三份产物**共用**的续写请求构造器（票 #93）：原提示词 + 上一批结尾 + 「接着写」。

    形状是 `[原系统提示词, 原用户消息, AI(已写正文的尾部), 用户(续写指令)]`：

    - **原提示词原样保留**：写作规范、上游材料都还在里面。续写要的只是「从哪儿接着写」，
      不是把这一批变成一个独立任务——丢了上游材料，模型会开始编；
    - **尾部落进 assistant 回合**而不是再塞一条 user 消息：这既是各家协议都接受的形状
      （连续两条 user 会被 Anthropic 拒绝），也正是「模型自己写的这段」的真实历史。
      模型看到它，才谈得上「接着写」而不是「另写一份」；
    - 只带尾部（`CONTINUATION_TAIL_CHARS`）：全文会把续写请求自己顶到上下文窗口上。

    Args:
        base: 首批的完整消息。

    Returns:
        接收「已写正文」、返回续写请求消息列表的函数。
    """
    head = list(base)

    def build(written: str) -> list[BaseMessage]:
        excerpt = written[-CONTINUATION_TAIL_CHARS:]
        # 上文被截掉时明说一句：不然模型会以为「这份文档开头就是半句」
        prelude = "……（上文从略，以下是已写出正文的结尾）……\n" if len(written) > len(excerpt) else ""
        return [
            *head,
            AIMessage(content=f"{prelude}{excerpt}"),
            HumanMessage(content=CONTINUATION_INSTRUCTION),
        ]

    return build


class DocumentService:
    """文档生成 / 优化服务。

    职责单一：把输入材料（对话、问卷、已有文档）拼进提示词模板，交给 LLM
    流式生成，并包装成 `StreamEvent` 事件流。会话与文档的持久化不在本服务
    内，调用方负责传入完整上下文。
    """

    def __init__(self, llm: StreamingChatModel | None = None) -> None:
        """初始化服务。

        Args:
            llm: 自定义 LLM 实例；不传则在首次使用时通过 `get_llm()` 惰性创建。
        """
        self._llm = llm
        # 显式注入的实例必须**原样复用**：测试靠注入假模型来数调用次数、按系统提示词
        # 分流（如 `TwoStageLLM`），若在它之外再偷偷建一个「审核专用」实例，
        # 那些断言会全部落空。
        self._llm_injected = llm is not None
        # 三个 LLM 实例各自的**配置指纹**：指纹变了就重建。没有它，后台换了供应商/
        # 模型/输出上限之后，已创建的服务实例会一直用旧实例——而接口返回 200、
        # 页面显示已保存，看不出任何异常。
        self._llm_key: tuple[str, str, str, int] | None = None
        self._review_llm_key: tuple[str, str, str, int] | None = None
        # 审核专用的小输出窗口实例（惰性）
        self._review_llm: StreamingChatModel | None = None
        # 构造时是否显式注入了 review_llm（测试用）。注入的一律原样复用。
        self._review_llm_injected = False

    # ------------------------------------------------------------------
    # LLM 惰性获取
    # ------------------------------------------------------------------

    @property
    def llm(self) -> StreamingChatModel:
        """LLM 实例；按配置指纹惰性创建（后台换供应商后下一次调用即换）。"""
        if self._llm_injected:
            return self._llm  # type: ignore[return-value]
        key = config_fingerprint()
        if self._llm is None or self._llm_key != key:
            self._llm = get_llm()
            self._llm_key = key
        return self._llm

    @property
    def review_llm(self) -> StreamingChatModel:
        """**整篇**审核专用的小输出窗口实例（`doc_review_max_tokens`）。

        审核只是「判定 + 批注」，输出量与正文不在一个量级，却默认占着生成用的那个
        巨大上限（`ARK_MAX_TOKENS` 实测是 131072）。给它一个远小的窗口既省时间也
        省 token——顺带堵住「模型在审核输出里复述一大段正文」这条浪费路径。

        ⚠️ 为什么只能是另一个实例而不是调用参数：`VolcanoArkChatModel._astream` 读的
        是 `self.max_tokens`，`astream(..., max_tokens=...)` 不报错也不生效。

        ⚠️ 为什么注入了 `llm` 就直接复用它：见 `__init__` 里的说明。
        """
        if self._review_llm_injected:
            return self._review_llm  # type: ignore[return-value]
        if self._llm_injected:
            return self.llm
        max_tokens = int(get_runtime_config().settings.doc_review_max_tokens)
        key = config_fingerprint(max_tokens)
        if self._review_llm is None or self._review_llm_key != key:
            self._review_llm = get_llm(max_tokens=max_tokens)
            self._review_llm_key = key
        return self._review_llm

    # ------------------------------------------------------------------
    # 模板加载与 Prompt 拼接
    # ------------------------------------------------------------------

    @staticmethod
    def _load_template(name: str) -> str:
        """按名称返回提示词模板。

        模板统一收口在 `services/prompts.py`，这里提供按需取用的入口，便于
        后续扩展（如从文件加载自定义模板）。

        `api_docs` / `prompts` 两类不再走这里：它们的生成提示词由各自的技能包
        提供（`api-docs-generator` 注入团队规范、`prompts-generator` 提供产出要求），
        见 `generate_api_docs_stream` / `generate_prompts_stream`。

        Args:
            name: 模板名，取值 `prd` / `optimize`。

        Returns:
            模板字符串，占位符为 `str.format()` 风格。

        Raises:
            ValueError: 传入了未知的模板名。
        """
        templates: dict[str, str] = {
            "prd": PRD_GENERATION_PROMPT,
            "optimize": OPTIMIZE_DOCUMENT_PROMPT_TEMPLATE,
        }
        if name not in templates:
            raise ValueError(f"未知的文档模板：{name}")
        return templates[name]

    def _build_messages(
        self,
        system_prompt: str,
        user_content: str,
    ) -> list[BaseMessage]:
        """把系统提示词与用户输入组装成 LangChain 消息列表。

        Args:
            system_prompt: 系统提示词。
            user_content: 已填充好变量的用户消息正文。

        Returns:
            `[SystemMessage, HumanMessage]` 两条消息。
        """
        return [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_content),
        ]

    # ------------------------------------------------------------------
    # 结构化摘要回填（非流式，一次性 JSON）
    # ------------------------------------------------------------------

    async def sync_summary_from_conversation(
        self,
        summary: dict[str, Any],
        history: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """读一遍对话历史，把用户**明确表达过的需求**并进结构化摘要。

        规则（提示词与本地合并双重保证，见 `_merge_summary`）：
        - **用户对 AI 提问的结构化作答**（对话里「答：C. 需登录、云端保存」这类）算明确表达，
          按字段收纳口径并进 `platform` / `mvp_features` / `product_goal` / `target_users`；
        - 只写用户真正说过的内容：不润色、不补全、不猜测；
        - 不凭空新增顶层字段（候选里多出来的键由 `_merge_summary` 丢弃）；
        - 返回**完整**摘要，便于前端做 Diff。

        口径演进：v9 之前只认「明确补充或修正」，导致用户与 AI 聊了一轮又一轮、
        对话里的决策全落不进表单（2026-11-18 用户反馈「聊了这么多啥也不回填，白聊了」）。
        现在「作答」被认定为明确表达，仍然守住「不编造、不加字段」两条护栏。

        模型输出非法 JSON 时返回原摘要的深拷贝——回填是「锦上添花」的一步，
        不能因为它把用户已填好的需求弄丢。

        ⚠️ 这个方法在 #92 的大规模删除里被连带删过一次，只留下模块级包装，
        于是每次调用都是 `AttributeError`、被路由层转成 502（4 毫秒返回、日志
        里一个字都不留）。用例 `tests/test_conversation_summary_sync.py` 钉住了它。

        Args:
            summary: 当前结构化需求摘要。
            history: 对话历史（`{role, content}` 列表）。

        Returns:
            更新后的完整结构化摘要；无法回填时等价于原摘要。

        Raises:
            Exception: 模型调用失败时向上抛出，由路由层转成 HTTP 错误。
        """
        if not summary:
            return {}

        user_content = SUMMARY_SYNC_PROMPT_TEMPLATE.format(
            summary=json.dumps(summary, ensure_ascii=False, indent=2),
            conversation=format_conversation(history or []),
        )
        messages = self._build_messages(SUMMARY_SYNC_SYSTEM_PROMPT, user_content)
        raw = await collect_reply(self.llm, messages)

        candidate = extract_json_object(raw)
        if candidate is None:
            logger.warning("摘要回填未返回合法 JSON，保持原摘要不变。原始输出：%s", raw[:500])
            return copy.deepcopy(summary)

        return _merge_summary(summary, candidate)

    # ------------------------------------------------------------------
    # PRD 生成（整篇，与接口文档 / 提示词套件同一条路径）
    # ------------------------------------------------------------------

    async def generate_prd_stream(
        self,
        requirements: str,
        history: list[dict[str, Any]] | None = None,
        review_enabled: bool | None = None,
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """根据需求澄清结果与对话记录生成 PRD。"""
        sol_ctx = solution_context or build_solution_context(
            requirements=requirements,
            history=history,
            doc_kind="prd",
        )
        async for event in self._generate_prd_events(
            requirements_text=requirements,
            conversation=format_conversation(history or []),
            review_enabled=review_enabled,
            solution_context=sol_ctx,
        ):
            yield event

    async def generate_prd_from_summary_stream(
        self,
        summary: dict[str, Any] | None = None,
        requirements: str = "",
        product_name: str = "",
        history: list[dict[str, Any]] | None = None,
        review_enabled: bool | None = None,
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """根据**结构化需求摘要**或**自由文本需求**生成整篇 PRD。"""
        if not summary and not requirements.strip():
            raise ValueError("summary 与 requirements 至少需要提供一个")

        requirements_text = format_requirements_text(summary, requirements, product_name)
        sol_ctx = solution_context or build_solution_context(
            summary=summary,
            requirements=requirements,
            product_name=product_name,
            history=history,
            doc_kind="prd",
        )
        async for event in self._generate_prd_events(
            requirements_text=requirements_text,
            conversation=format_conversation(history or []),
            review_enabled=review_enabled,
            solution_context=sol_ctx,
        ):
            yield event

    def _prd_prompt(
        self,
        requirements_text: str,
        conversation: str,
        solution_context: SolutionContext,
    ) -> _PrdPrompt:
        """组装 PRD 整篇生成的三段式共享前缀消息与大纲骨架。"""
        artifacts = load_product_skills("prd")
        if artifacts is None:
            task_prompt = self._load_template("prd").format(
                requirements=requirements_text,
                conversation=conversation,
                pending_spec=render_spec(),
            )
            return _PrdPrompt(
                messages=build_shared_prefix_messages(
                    "prd", solution_context, task_prompt=task_prompt, artifacts=None
                ),
                writing_rules="",
                structure=(),
                artifacts=None,
            )

        template = artifacts["prd_template"]
        task_prompt = PRD_SKILL_GENERATION_PROMPT.format(
            requirements=requirements_text,
            conversation=conversation,
            field_schema=artifacts["field_schema"],
            prd_template=template,
            pending_spec=render_spec(),
        )
        return _PrdPrompt(
            messages=build_shared_prefix_messages(
                "prd", solution_context, task_prompt=task_prompt, artifacts=artifacts
            ),
            writing_rules=artifacts["writing_rules"],
            structure=tuple(extract_headings(template)),
            artifacts=artifacts,
        )

    async def _generate_prd_events(
        self,
        *,
        requirements_text: str,
        conversation: str,
        review_enabled: bool | None,
        solution_context: SolutionContext,
    ) -> AsyncIterator[StreamEvent]:
        """PRD 的整篇生成事件流（统一使用文档规格登记表与全管线共享前缀）。"""
        prompt = self._prd_prompt(requirements_text, conversation, solution_context)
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
                solution_context=solution_context,
                artifacts=prompt.artifacts,
            ),
            echo_reference=conversation,
        ):
            yield event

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
        """三份产物**唯一**的整篇生成循环：撰写 →（可选）审核 + 改写一次 → `done`。

        为什么收成一份（P1-1）：三个入口此前各写一遍这段循环（约 110 行重复），于是
        「失败时把抑制器里扣住的尾字吐出来」**只在 PRD 那一份里**做了。接口文档 /
        提示词套件在生成途中失败时，最后十几个字（短正文时甚至是整段）还滞留在抑制器
        的 carry 缓冲里——而失败收尾落的那一版「部分完成」（#85）正是拿这份已产出内容
        写的，于是用户拿到的版本**比模型实际写出来的少一截**，界面上却没有任何地方能
        看出这件事。三份产物共用一份实现之后，这种「改一处、漏两处」不再可能。

        `review_context` 是**惰性**的：只在确实要审核时才调用。快捷流程
        （`review_enabled=False`）整段跳过审核，不该为一次用不上的上下文先算一遍骨架。

        Args:
            messages: 已组装好的首批提示词。
            status_text: 首个状态事件的提示语（阶段条要**立刻**亮起）。
            doc_type: 事件里的产物标识（`prd` / `api_doc` / `prompts`）。
            review_enabled: 本次是否跑「整篇审一次 → 有问题改写一次」。
            review_context: 由干净正文造出审核上下文（`ProductContext`）。
            echo_reference: 本次喂给模型的参考材料（PRD 传补充对话记录，其余传空串）。
                只用于判「模型是不是把参考材料复述成了正文」（见 `echoes_reference`），
                不参与生成。
        """
        # 标记块可能被切在 chunk 边界：先用抑制器保证实时 chunk 不含哨兵；
        # `done` 时对完整 reply 再 `extract` 一次，得到干净正文与待确认清单。
        # 撞上输出上限时**接着写**（不把整篇判成失败）：续写请求由 `_continuation_messages`
        # 从「已写正文的尾部」构造，三份产物同一份口径。
        #
        # 铲掉「写着写着变成对话」这种输出：判据在**审核之前**，见下方注释。
        attempt = 0
        body = ""
        items: list[dict[str, Any]] = []
        done_data: dict[str, Any] = {}
        while True:
            attempt += 1
            attempt_messages = (
                messages if attempt == 1 else _shape_retry_messages(messages)
            )
            suppressor = PendingBlockSuppressor()
            captured: dict[str, Any] = {}
            async for event in iter_continuation_events(
                self.llm,
                attempt_messages,
                continuation_messages=_continuation_messages(attempt_messages),
                status_text=status_text,
                extra_data={"doc_type": doc_type},
            ):
                if event.type == "chunk":
                    clean = suppressor.feed(event.content)
                    if clean:
                        yield StreamEvent(type="chunk", content=clean, data=event.data)
                elif event.type == "done":
                    trailing = suppressor.flush()
                    if trailing:
                        yield StreamEvent(type="chunk", content=trailing, data=event.data)
                    reply = str(event.data.get("reply", ""))
                    captured["body"], captured["items"] = extract(reply)
                    captured["done_data"] = dict(event.data or {})
                elif event.type == "error":
                    # 失败也要把抑制器里扣住的尾巴吐出去：它只是「可能被切断的哨兵前缀」，
                    # 不吐会让短正文整段滞留在缓冲里——失败收尾按「已产出内容」落的那一版
                    # 部分完成（#85）会因此丢掉最后十几字，甚至一个字都留不下。
                    trailing = suppressor.flush()
                    if trailing:
                        yield StreamEvent(type="chunk", content=trailing, data=event.data)
                    yield event
                    return
                else:
                    yield event

            body = str(captured.get("body", ""))
            items = list(captured.get("items", []))
            done_data = dict(captured.get("done_data", {}))

            # **复述判据**：模型偶尔会顺着「补充对话记录」把上一轮澄清回复整段当正文
            # 吐出来（线上真出现过：开头「已经拿到你这份结构化需求……」，随后审核还按
            # PRD 的标准挑这段对话的毛病、改写一遍，最后当成一版 PRD 落库）。
            # 提示词是软约束，这条是硬的：疑似复述就不审、不改、不落库。
            if not echoes_reference(body, echo_reference):
                break
            # 这次的内容整段作废：先以 `part{replace}` 清空运行时缓冲与预览，
            # 否则失败收尾会把这段对话文本当成「部分完成」写进版本链（#85 的落字路径）。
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

        # 整篇生成后审一次；有问题则**改写一次**，不再重审。
        # 审核与改写都是整篇量级的调用，静默期很长，因此两步的原始输出
        # 都通过 `stage_chunk` 实时推给前端（见 `stream_review_and_rewrite`）。
        # 初稿已经以 chunk 流出去过，改写稿用 `part{replace}` 整段覆盖，
        # 避免「初稿 + 改稿」在同一份预览里叠字。
        #
        # 快捷流程（`review_enabled=False`）**整段跳过**：连 `review` 结论事件
        # 一起不发。只跳调用、照样发一条「通过」的结论，会被读成「审过了、没问题」，
        # 那是假信号（三份产物同口径）。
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
        """根据 PRD 正文生成接口文档（使用文档规格登记表与全管线共享前缀）。"""
        artifacts = load_product_skills("api_docs")
        api_specs = artifacts.get("api_specs", "") if artifacts else ""
        if not api_specs:
            logger.warning(
                "api-docs-generator 技能包未加载，接口文档生成将退化为不注入团队规范",
                extra={"event": "api_docs.skill_missing"},
            )
            api_specs = "（团队接口规范未加载，请依据通用 REST 规范与产品 PRD 自行设计）"
        doc_type, _label = _product_identity("api_docs")
        sol_ctx = solution_context or build_solution_context(
            prd_content=prd_content, doc_kind="api_docs"
        )
        task_prompt = API_DOCS_GENERATION_PROMPT.format(
            prd_content=prd_content,
            api_specs=api_specs,
            pending_spec=render_spec(),
        )
        messages = build_shared_prefix_messages(
            "api_docs", sol_ctx, task_prompt=task_prompt, artifacts=artifacts
        )
        for outline_event in outline_events(
            "api_docs", upstream=prd_content, doc_type=doc_type
        ):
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
        """根据 PRD 正文（可附带接口文档正文）生成提示词套件（使用文档规格与全管线共享前缀）。"""
        artifacts = load_product_skills("prompts")
        guide = artifacts.get("prompts_guide", "") if artifacts else ""
        if not guide:
            logger.warning(
                "prompts-generator 技能包未加载，使用内置兜底提示词生成提示词套件",
                extra={"event": "prompts.skill_missing"},
            )
            guide = PROMPTS_GENERATION_PROMPT
        sol_ctx = solution_context or build_solution_context(
            prd_content=prd_content,
            api_docs_content=api_docs_content,
            doc_kind="prompts",
        )
        task_prompt = guide.format(
            prd_content=prd_content,
            api_docs_content=api_docs_content.strip() or NO_API_DOCS_NOTE,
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
        """**重新审核**一份已有文档：只产结论，不产正文（与生成审核同源，上游喂全文）。"""
        doc_kind = _ensure_product_kind(doc_kind, action="重新审核")
        sol_ctx = solution_context or build_solution_context(
            summary=summary,
            requirements=requirements,
            product_name=product_name,
            history=history,
            prd_content=prd_content,
            api_docs_content=api_docs_content,
            doc_kind=doc_kind,
        )
        context = self._product_context(
            doc_kind,
            purpose="review",
            solution_context=sol_ctx,
        )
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
        """生成审核、重新审核、修复、修复后重审**唯一共用**的产物上下文构造器（#105 / ADR 0005）。

        不再对上游材料做 `skeletonize()`：四条路径全部吃同一份 `solution_context`（需求输入 +
        四条含归档澄清线程 + 上游全文），保证前缀逐字一致并根治骨架化丢代码块缺陷。
        """
        from backend.services.document_products import solution_prefix

        spec = product_spec(doc_kind)
        purpose_label = "重审" if purpose == "review" else "修复"
        loaded = artifacts if artifacts is not None else load_product_skills(spec.doc_kind)
        writing_rules = loaded.get(spec.review_rules_key, "") if loaded and spec.review_rules_key else ""
        if not writing_rules:
            logger.warning(
                "%s技能包未加载，%s将按通用规范核对",
                spec.label,
                purpose_label,
                extra={"event": f"{spec.doc_kind}.{purpose}_skill_missing"},
            )
            if purpose == "fix":
                if spec.doc_kind == "prompts":
                    writing_rules = PROMPTS_GENERATION_PROMPT
                elif spec.doc_kind == "api_docs":
                    writing_rules = "（团队接口规范未加载，请依据通用 REST 规范与产品 PRD 自行设计）"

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
        """**按审核结论修复**一份已有文档（`review_fix` 任务）。"""
        doc_kind = _ensure_product_kind(doc_kind, action="按结论修复")
        if not (document or "").strip():
            raise AppError(ErrorCode.INVALID_REQUEST, "这份文档还没有正文，无法按结论修复")
        review = conclusion_to_review(conclusion)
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
        context = self._product_context(
            doc_kind,
            purpose="fix",
            solution_context=sol_ctx,
        )

        yield StreamEvent(
            type="stage",
            content=f"正在按审核结论重写{context.label}…",
            data={"stage": "writing", "doc_type": context.doc_type},
        )

        suppressor = PendingBlockSuppressor()
        chunks: list[str] = []
        try:
            async for delta in astream_text(
                self.llm,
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
            ):
                chunks.append(delta)
                clean = suppressor.feed(delta)
                if clean:
                    yield StreamEvent(type="chunk", content=clean, data={"doc_type": context.doc_type})
            trailing = suppressor.flush()
            if trailing:
                yield StreamEvent(
                    type="chunk", content=trailing, data={"doc_type": context.doc_type}
                )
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

        async for event in self._rereview_after_fix(
            context=context,
            document=final_reply,
            pending_items=items,
        ):
            yield event

        yield StreamEvent(
            type="done",
            content="",
            data={"reply": final_reply, "pending_items": items},
        )

    async def _rereview_after_fix(
        self,
        *,
        context: ProductContext,
        document: str,
        pending_items: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """修复后的**重审**：只审不改，沿用同一份全文共享前缀，失败降级成「没有结论」。"""
        try:
            async for event in stream_review_only(
                self.review_llm,
                context=context,
                document=document,
                section_titles="\n".join(extract_headings(document)),
                pending_items=pending_items,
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

    async def optimize_document_stream(
        self,
        document: str,
        instruction: str,
        doc_kind: str = "",
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """按用户指令优化既有文档（有已知文档种类时复用全管线共享前缀）。"""
        user_content = self._load_template("optimize").format(
            instruction=instruction,
            document=document,
            skill_context=format_rewrite_reference(doc_kind),
        )
        if doc_kind in PRODUCT_SPECS:
            sol_ctx = solution_context or build_solution_context(doc_kind=doc_kind)
            messages = build_shared_prefix_messages(
                doc_kind, sol_ctx, task_prompt=user_content
            )
        else:
            messages = self._build_messages(SYSTEM_PROMPT, user_content)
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
        """按本轮澄清对话改写文档（复用全管线共享前缀）。"""
        user_content = CLARIFICATION_REWRITE_PROMPT.format(
            history=format_conversation(history),
            document=document,
            skill_context=format_rewrite_reference(doc_kind),
            pending_spec=render_spec(),
        )
        if doc_kind in PRODUCT_SPECS:
            sol_ctx = solution_context or build_solution_context(
                clarify_history=history, doc_kind=doc_kind
            )
            messages = build_shared_prefix_messages(
                doc_kind, sol_ctx, task_prompt=user_content
            )
        else:
            messages = self._build_messages(SYSTEM_PROMPT, user_content)
        async for event in self._rewrite_stream(
            messages,
            status_text="正在按澄清结果改写文档…",
            doc_type="clarify",
        ):
            yield event

    async def auto_clarify_stream(
        self,
        document: str,
        pending_items: list[dict[str, Any]],
        doc_kind: str = "prd",
        solution_context: SolutionContext | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """让 AI **自己拍板**待确认问题并改写文档（复用全管线共享前缀）。"""
        user_content = AUTO_CLARIFY_PROMPT.format(
            document=document,
            pending_items=format_pending_items(pending_items),
            skill_context=format_rewrite_reference(doc_kind),
            pending_spec=render_spec(),
        )
        if doc_kind in PRODUCT_SPECS:
            sol_ctx = solution_context or build_solution_context(doc_kind=doc_kind)
            messages = build_shared_prefix_messages(
                doc_kind, sol_ctx, task_prompt=user_content
            )
        else:
            messages = self._build_messages(SYSTEM_PROMPT, user_content)
        async for event in self._rewrite_stream(
            messages,
            status_text="正在逐条拍板待确认问题…",
            doc_type="auto_clarify",
        ):
            yield event

    async def _rewrite_stream(
        self,
        messages: list[BaseMessage],
        *,
        status_text: str,
        doc_type: str,
    ) -> AsyncIterator[StreamEvent]:
        """「改写一份既有文档」的公共收尾：流式输出 + 剥离标记块 + 重算清单。"""
        suppressor = PendingBlockSuppressor()
        async for event in iter_reply_events(
            self.llm,
            messages,
            status_text=status_text,
            extra_data={"doc_type": doc_type},
        ):
            if event.type == "chunk":
                clean = suppressor.feed(event.content)
                if clean:
                    yield StreamEvent(type="chunk", content=clean, data=event.data)
            elif event.type == "done":
                trailing = suppressor.flush()
                if trailing:
                    yield StreamEvent(type="chunk", content=trailing, data=event.data)
                reply = str(event.data.get("reply", ""))
                clean_reply, items = extract(reply)
                yield StreamEvent(
                    type="done",
                    content="",
                    data={
                        **(event.data or {}),
                        "reply": clean_reply,
                        "pending_items": items,
                    },
                )
            else:
                yield event


# ----------------------------------------------------------------------------
# 模块级便捷入口：路由层直接调用这些函数，内部委托给默认服务实例
# ----------------------------------------------------------------------------

_default_service: DocumentService | None = None


def get_service() -> DocumentService:
    """获取默认文档服务实例（懒加载单例）。"""
    global _default_service
    if _default_service is None:
        _default_service = DocumentService()
    return _default_service


async def generate_prd_stream(
    requirements: str,
    history: list[dict[str, Any]] | None = None,
) -> AsyncIterator[StreamEvent]:
    """生成 PRD 的流式入口。"""
    async for event in get_service().generate_prd_stream(
        requirements=requirements,
        history=history,
    ):
        yield event


async def generate_prd_from_summary_stream(
    summary: dict[str, Any] | None = None,
    requirements: str = "",
    product_name: str = "",
    history: list[dict[str, Any]] | None = None,
    review_enabled: bool | None = None,
    solution_context: SolutionContext | None = None,
) -> AsyncIterator[StreamEvent]:
    """根据结构化摘要（或自由文本需求）生成 PRD 的流式入口。"""
    async for event in get_service().generate_prd_from_summary_stream(
        summary=summary,
        requirements=requirements,
        product_name=product_name,
        history=history,
        review_enabled=review_enabled,
        solution_context=solution_context,
    ):
        yield event


async def generate_api_docs_stream(
    prd_content: str,
    review_enabled: bool | None = None,
    solution_context: SolutionContext | None = None,
) -> AsyncIterator[StreamEvent]:
    """生成接口文档的流式入口。"""
    async for event in get_service().generate_api_docs_stream(
        prd_content=prd_content,
        review_enabled=review_enabled,
        solution_context=solution_context,
    ):
        yield event


async def sync_summary_from_conversation(
    summary: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """结构化摘要回填入口：对话历史 → 更新后的完整摘要。"""
    return await get_service().sync_summary_from_conversation(
        summary=summary,
        history=history,
    )


async def generate_prompts_stream(
    prd_content: str,
    api_docs_content: str = "",
    review_enabled: bool | None = None,
    solution_context: SolutionContext | None = None,
) -> AsyncIterator[StreamEvent]:
    """生成提示词套件的流式入口（`prompts` 任务走这里）。"""
    async for event in get_service().generate_prompts_stream(
        prd_content=prd_content,
        api_docs_content=api_docs_content,
        review_enabled=review_enabled,
        solution_context=solution_context,
    ):
        yield event


async def review_document_stream(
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
    """重新审核一份已有文档的流式入口（`review` 任务走这里，只审不改）。"""
    async for event in get_service().review_document_stream(
        doc_kind=doc_kind,
        document=document,
        prd_content=prd_content,
        api_docs_content=api_docs_content,
        summary=summary,
        requirements=requirements,
        product_name=product_name,
        history=history,
        pending_items=pending_items,
        solution_context=solution_context,
    ):
        yield event


async def fix_document_stream(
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
    """按审核结论修复一份已有文档的流式入口（`review_fix` 任务走这里）。"""
    async for event in get_service().fix_document_stream(
        doc_kind=doc_kind,
        document=document,
        conclusion=conclusion,
        prd_content=prd_content,
        api_docs_content=api_docs_content,
        summary=summary,
        requirements=requirements,
        product_name=product_name,
        history=history,
        clarify_history=clarify_history,
        pending_items=pending_items,
        solution_context=solution_context,
    ):
        yield event


async def optimize_document_stream(
    document: str,
    instruction: str,
    doc_kind: str = "",
    solution_context: SolutionContext | None = None,
) -> AsyncIterator[StreamEvent]:
    """优化文档的流式入口。"""
    async for event in get_service().optimize_document_stream(
        document=document,
        instruction=instruction,
        doc_kind=doc_kind,
        solution_context=solution_context,
    ):
        yield event


async def apply_clarification_stream(
    document: str,
    history: list[dict[str, Any]] | None = None,
    doc_kind: str = "prd",
    solution_context: SolutionContext | None = None,
) -> AsyncIterator[StreamEvent]:
    """按澄清对话改写文档的流式入口（`clarify` 任务走这里）。"""
    async for event in get_service().apply_clarification_stream(
        document=document,
        history=history,
        doc_kind=doc_kind,
        solution_context=solution_context,
    ):
        yield event


async def auto_clarify_stream(
    document: str,
    pending_items: list[dict[str, Any]],
    doc_kind: str = "prd",
    solution_context: SolutionContext | None = None,
) -> AsyncIterator[StreamEvent]:
    """AI 自行拍板待确认问题并改写文档的流式入口（`auto_clarify` 任务走这里）。"""
    async for event in get_service().auto_clarify_stream(
        document=document,
        pending_items=pending_items,
        doc_kind=doc_kind,
        solution_context=solution_context,
    ):
        yield event
