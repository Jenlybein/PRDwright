"""文档规格深模块与全管线共享 KV 缓存前缀（票 #105 / ADR 0005）。

## 为什么存在

三种**文档种类**（`prd` / `api_docs` / `prompts`）的所有差异——事件标识、界面名、
澄清线程、上游依赖、技能包资源键、大纲骨架提示、按产物审核口径、导出文件名——
从前散落在 9 个模块的平行 `if doc_kind == ...` 分支里，改一处漏两处直接制造了
「提示词重审与修复后重审仍对上游调 `skeletonize()`」等现网缺陷。

本模块是**文档规格**的唯一真源：
1. **一张登记表**（`PRODUCT_SPECS`），一行一种文档种类，导入时做完整性自检；
   未知种类或半填行在问询当场抛 `ValueError`，绝不猜默认值。
2. **全管线共享前缀**（`build_shared_prefix_messages`）：覆盖全部文档类调用
   （撰写 / 续写 / 审核 / 改写 / 修复 / 重审 + `optimize` / `clarify` / `auto_clarify`），
   按稳定性从高到低固定为三段消息：
   - `messages[0]`（部署级 `SystemMessage`，可跨用户命中）：中性系统人设 + 通用原则 +
     该文档种类的完整技能包资源；
   - `messages[1]`（方案级 `HumanMessage`，同方案跨阶段命中）：需求输入 → 全部澄清线程
     （`requirement` / `prd-clarify` / `api-docs-clarify` / `prompts-clarify`，含已归档、
     固定顺序）→ 上游文档全文（按 `spec.upstream_kinds` 固定为 PRD → 接口文档，不再骨架化）；
   - `messages[2]`（本次调用 `HumanMessage`）：角色指令与本次可变内容。
3. **Anthropic 显式缓存断点**（`apply_anthropic_cache_control`）：在部署级与方案级
   末尾各挂一个 `{"type": "ephemeral"}` 断点，由 `llm_factory` 的 Anthropic 适配器自动调用，
   其余协议保持纯文本。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from backend.core.contracts import DOCUMENT_KINDS, DocumentKind
from backend.services.prd_skill import format_conversation, format_requirements_text
from backend.services.skill_registry import load_skill_artifacts

# 方案级前缀里四条澄清线程的固定顺序：与业务发生顺序一致，保证字节级前缀稳定。
CLARIFY_THREAD_ORDER: tuple[str, ...] = (
    "requirement",
    "prd-clarify",
    "api-docs-clarify",
    "prompts-clarify",
)

CLARIFY_THREAD_LABELS: dict[str, str] = {
    "requirement": "需求澄清对话",
    "prd-clarify": "PRD 澄清对话",
    "api-docs-clarify": "接口文档澄清对话",
    "prompts-clarify": "提示词澄清对话",
}

# 技能资源键的人读标题：拼进部署级前缀与改写参考时共用。
SKILL_KEY_LABELS: dict[str, str] = {
    "overview": "技能总纲",
    "field_schema": "输入字段契约",
    "prd_template": "PRD 模板骨架",
    "writing_rules": "写作规范",
    "api_specs": "团队接口规范",
    "prompts_guide": "提示词产出规范",
}

# 全管线共享的中性系统提示词（部署级前缀第 1 段）。
# 不绑定「撰写者」或「评审员」单一角色——具体角色由本次调用的 `messages[2]` 声明，
# 从而让撰写 / 续写 / 审核 / 改写 / 修复 / 重审 / 就地改写共享逐字相同的 system 前缀。
SHARED_DOC_SYSTEM_PROMPT = (
    "你是一位严谨的产品与软件工程技术文档专家，协同完成结构化文档的撰写、评审、改写、修复与澄清落稿。\n\n"
    "全流程共用底线：\n"
    "- 严格以给定技能包规范与方案级事实材料（需求输入、全部澄清对话、上游文档全文）为依据，禁止编造事实。\n"
    "- 允许基于上游已声明能力按工程必要性做合理配套展开，但推断必须标注「（建议）」并附依据；"
    "无法确定的业务决策标为「待确认」并按要求登记进待确认清单，绝不填虚构默认值。\n"
    "- 具体角色（撰写 / 审核 / 改写 / 修复 / 优化 / 澄清）与输出格式以最后一条任务指令为准。"
)


@dataclass(frozen=True, slots=True)
class ProductSpec:
    """一种文档种类的完整规格（登记表里的一行）。"""

    doc_kind: DocumentKind
    doc_type: str
    label: str
    clarify_stage: str
    upstream_kinds: tuple[DocumentKind, ...]
    export_filename: str
    skill_keys: tuple[str, ...]
    rewrite_reference_keys: tuple[str, ...]
    outline_structure: tuple[str, ...]
    outline_source_note: str
    outline_hints: Mapping[str, tuple[str, ...]]
    product_rules: str
    # 审核侧作为「产出规范」参考的技能资源键（无专属规范时为空串）
    review_rules_key: str = ""
    # 大纲是否支持 PRD 需求摘要字段直映
    uses_requirement_fields: bool = False
    # 大纲里强制吸纳接口条目行（`F-01` / `GET /...`）的目标章节名
    outline_interface_section: str | None = None
    # 缺少次级上游（如 prompts 无接口文档）时的大纲来源说明（留空则沿用 outline_source_note）
    outline_source_note_without_secondary: str = ""
    # 技能包缺失时，审核/修复提示词里使用的降级说明（留空则走通用提示）
    missing_rules_fallback: str = ""


_PRD_OUTLINE_HINTS: dict[str, tuple[str, ...]] = {
    "产品概述": ("产品", "名称", "目标", "用户", "平台", "背景", "问题"),
    "功能需求": ("功能", "mvp", "需求", "能力", "特性", "p0", "p1", "p2"),
    "页面设计": ("页面", "界面", "流程", "交互", "状态", "页"),
    "技术规格": ("技术", "架构", "依赖", "存储", "数据库", "接口", "实现", "鉴权"),
    "非功能需求": ("性能", "安全", "兼容", "可用", "合规", "并发", "秒", "指标"),
    "项目范围": ("范围", "scope", "不做", "边界", "里程碑", "计划", "交付"),
}

_API_DOCS_OUTLINE_HINTS: dict[str, tuple[str, ...]] = {
    "概述": ("概述", "定位", "背景", "目标", "用户", "平台", "产品", "风格"),
    "错误码约定": ("错误", "异常", "失败", "校验", "错误码"),
    "接口列表": ("接口", "api", "登录", "注册", "查询", "创建", "导出", "上传", "列表", "功能"),
    "数据模型": ("数据", "字段", "实体", "模型", "表", "分类", "金额"),
    "附录": ("分页", "时间", "格式", "约束", "兼容", "性能", "安全", "上限"),
}

_PROMPTS_OUTLINE_HINTS: dict[str, tuple[str, ...]] = {
    "提示词设计原则": ("原则", "设计", "约束", "目标", "用户", "场景", "风格", "背景"),
    "提示词清单": ("场景", "功能", "流程", "接口", "页面", "api", "创建", "列表", "登录"),
    "变量约定": ("变量", "字段", "占位", "参数"),
    "调优建议": ("调优", "风险", "问题", "限制", "性能", "建议", "兼容"),
}

_API_DOCS_PRODUCT_RULES = (
    "- **历史接口示例只用于对齐风格与结构**：资源名（`prd-drafts` 还是 `conversations`）、"
    "分组方式按本 PRD 的业务事实定，**与历史示例的命名不一致不记缺陷**。\n"
    "- **与已声明能力直接对应的接口算合理补充**：PRD 写了「提交前检查必填项」，"
    "对应的校验 / 预检接口不记编造；PRD 写了某个实体，它的标准增删改查不记编造。\n"
    "- **不要要求文档枚举产品不支持的取值**：平台列只写 PRD 声明的载体，"
    "把表单里其它可选值都铺进枚举，若会误导实现则记「编造」，反之不记。"
)

_PROMPTS_PRODUCT_RULES = (
    "- **「预期输出示例」与示例数据是示意，不是对上游事实的声明**：示例里出现的产品名、"
    "字段名、接口路径、功能编号都可以是为演示虚构的。只要它们写在「示例 / 预期输出」"
    "之下（或在代码块里）并标明是示例，**不记编造、也不记矛盾**。\n"
    "- 只有当正文把示例内容当成**本产品的事实**陈述（不含示例字样、直接断言「本产品有…」）时，"
    "才按编造 / 矛盾判。\n"
    "- 提示词正文里为教会模型而写的「示例输入」同理，不算上游事实。\n"
    "- 反过来，「示例」不能成为**本产品事实**的挡箭牌：正文声称的页面数、字段清单、"
    "基础 / 高级问题划分这些**事实性断言**仍要与上游一致。\n"
    "- **「推断未标注」不判提示词条目本身**：A-1 / B-1 / C-1 这类命名是**产出物编号**，"
    "每一条提示词都是本产品要交付的设计，不是对上游的推断——只有条目里出现的"
    "**关于本产品的事实性断言**（页面数、字段清单、接口路径、功能编号）才按这一类判。\n"
    "- 提示词正文为了演示嵌套结构而再套一层代码块，属于**排版**问题：只在真正会导致"
    "渲染 / 复制出错时记「结构不符」，不要因为「与写作规范的写法不完全一致」就记。"
)


PRODUCT_SPECS: dict[DocumentKind, ProductSpec] = {
    "prd": ProductSpec(
        doc_kind="prd",
        doc_type="prd",
        label="PRD",
        clarify_stage="prd-clarify",
        upstream_kinds=(),
        export_filename="PRD.md",
        skill_keys=("field_schema", "prd_template", "writing_rules"),
        rewrite_reference_keys=("writing_rules",),
        outline_structure=(),
        outline_source_note="需求输入 + 技能包模板章节",
        outline_hints=_PRD_OUTLINE_HINTS,
        product_rules="",
        review_rules_key="writing_rules",
        uses_requirement_fields=True,
        outline_interface_section=None,
    ),
    "api_docs": ProductSpec(
        doc_kind="api_docs",
        doc_type="api_doc",
        label="接口文档",
        clarify_stage="api-docs-clarify",
        upstream_kinds=("prd",),
        export_filename="API-Docs.md",
        skill_keys=("api_specs",),
        rewrite_reference_keys=("api_specs",),
        outline_structure=("概述", "错误码约定", "接口列表", "数据模型", "附录"),
        outline_source_note="PRD 的接口清单",
        outline_hints=_API_DOCS_OUTLINE_HINTS,
        product_rules=_API_DOCS_PRODUCT_RULES,
        review_rules_key="api_specs",
        uses_requirement_fields=False,
        outline_interface_section="接口列表",
        missing_rules_fallback="（团队接口规范未加载，请依据通用 REST 规范与产品 PRD 自行设计）",
    ),
    "prompts": ProductSpec(
        doc_kind="prompts",
        doc_type="prompts",
        label="提示词套件",
        clarify_stage="prompts-clarify",
        upstream_kinds=("prd", "api_docs"),
        export_filename="Prompts.md",
        skill_keys=("prompts_guide",),
        rewrite_reference_keys=("prompts_guide",),
        outline_structure=("提示词设计原则", "提示词清单", "变量约定", "调优建议"),
        outline_source_note="PRD 的功能与场景 + 接口文档的接口条目",
        outline_source_note_without_secondary="PRD 的功能与场景（本次未提供接口文档）",
        outline_hints=_PROMPTS_OUTLINE_HINTS,
        product_rules=_PROMPTS_PRODUCT_RULES,
        review_rules_key="prompts_guide",
        uses_requirement_fields=False,
        outline_interface_section="提示词清单",
    ),
}


def validate_product_registry(registry: Mapping[str, ProductSpec]) -> None:
    """校验文档规格登记表的完整性；缺行或缺关键列当场抛 `ValueError`。"""
    for kind in DOCUMENT_KINDS:
        if kind not in registry:
            raise ValueError(f"文档规格登记表缺少文档种类：{kind}")
    for key, spec in registry.items():
        if spec.doc_kind != key:
            raise ValueError(f"文档规格登记表键与 doc_kind 不一致：{key!r} != {spec.doc_kind!r}")
        required_strings = {
            "doc_type": spec.doc_type,
            "label": spec.label,
            "clarify_stage": spec.clarify_stage,
            "export_filename": spec.export_filename,
            "outline_source_note": spec.outline_source_note,
        }
        missing = [field_name for field_name, val in required_strings.items() if not (val or "").strip()]
        if missing:
            raise ValueError(f"文档规格 `{key}` 缺少必填列：{', '.join(missing)}")
        if not spec.export_filename.endswith(".md"):
            raise ValueError(f"文档规格 `{key}` 的 export_filename 必须以 .md 结尾")
        if not spec.skill_keys:
            raise ValueError(f"文档规格 `{key}` 至少要声明一个 skill_keys")


validate_product_registry(PRODUCT_SPECS)


def product_spec(doc_kind: str) -> ProductSpec:
    """按文档种类取规格；未知种类当场失败，不猜默认值。"""
    key = (doc_kind or "").strip()
    if key not in PRODUCT_SPECS:
        raise ValueError(f"未知的文档种类：{doc_kind!r}（仅支持 {', '.join(DOCUMENT_KINDS)}）")
    return PRODUCT_SPECS[key]  # type: ignore[index]


def load_product_skills(doc_kind: str) -> dict[str, str] | None:
    """按文档种类统一加载技能包资源（经 `skill_registry.load_skill_artifacts`，按 `applies_to` 发现）。"""
    spec = product_spec(doc_kind)
    return load_skill_artifacts(spec.doc_kind)


# ---------------------------------------------------------------------------
# 全管线共享 KV 缓存前缀（部署级 → 方案级 → 本次调用）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SolutionContext:
    """同一方案内所有文档类调用共享的「方案级事实上下文」。

    只要方案的需求、澄清线程（含已归档）与上游文档正文没变，这份上下文渲染出的
    `solution_prefix` 对同一文档种类的所有调用（撰写 / 续写 / 审核 / 改写 / 修复 /
    重审 / 优化 / 澄清 / 自行澄清）逐字相同，供供应商侧 KV / 前缀缓存命中。
    """

    requirements_text: str = ""
    clarify_threads: Mapping[str, list[dict[str, Any]]] = field(default_factory=dict)
    prd_content: str = ""
    api_docs_content: str = ""


def build_solution_context(
    *,
    summary: dict[str, Any] | None = None,
    requirements: str = "",
    product_name: str = "",
    history: list[dict[str, Any]] | None = None,
    clarify_history: list[dict[str, Any]] | None = None,
    clarify_threads: Mapping[str, list[dict[str, Any]]] | None = None,
    prd_content: str = "",
    api_docs_content: str = "",
    doc_kind: str = "prd",
) -> SolutionContext:
    """把零散调用参数归一成 `SolutionContext`（兼容未传整包 `solution_context` 的直接调用）。"""
    req_text = format_requirements_text(summary, requirements, product_name)
    merged_threads: dict[str, list[dict[str, Any]]] = {}
    if clarify_threads:
        for stage in CLARIFY_THREAD_ORDER:
            turns = clarify_threads.get(stage)
            if turns:
                merged_threads[stage] = list(turns)
    if history and "requirement" not in merged_threads:
        merged_threads["requirement"] = list(history)
    if clarify_history:
        target_stage = product_spec(doc_kind).clarify_stage if doc_kind in PRODUCT_SPECS else "prd-clarify"
        if target_stage not in merged_threads:
            merged_threads[target_stage] = list(clarify_history)
    return SolutionContext(
        requirements_text=req_text,
        clarify_threads=merged_threads,
        prd_content=(prd_content or "").strip(),
        api_docs_content=(api_docs_content or "").strip(),
    )


def deployment_prefix(
    doc_kind: str,
    *,
    artifacts: Mapping[str, str] | None = None,
) -> str:
    """构造**部署级**共享前缀（`messages[0]`，可跨用户命中）。

    组成：中性系统提示词 + 该文档种类的完整技能包资源（按固定键序拼接）。
    """
    spec = product_spec(doc_kind)
    loaded = artifacts if artifacts is not None else load_product_skills(spec.doc_kind)
    blocks = [
        SHARED_DOC_SYSTEM_PROMPT,
        f"## 当前目标文档种类：{spec.label}（`{spec.doc_kind}`）",
    ]
    if loaded:
        ordered_keys = (
            (["overview"] if "overview" in loaded else [])
            + list(spec.skill_keys)
            + sorted(
                key
                for key in loaded
                if key != "overview" and key not in spec.skill_keys
            )
        )
        skill_parts: list[str] = []
        for key in ordered_keys:
            body = (loaded.get(key) or "").strip()
            if not body:
                continue
            title = SKILL_KEY_LABELS.get(key, key)
            skill_parts.append(f"### {title}（`{key}`）\n\n{body}")
        if skill_parts:
            blocks.append("## 技能包规范与参考资料\n\n" + "\n\n".join(skill_parts))
        else:
            fallback = (
                spec.missing_rules_fallback
                or f"（{spec.label}技能包未加载，请遵循通用工程规范与任务指令）"
            )
            blocks.append(f"## 技能包规范与参考资料\n\n{fallback}")
    else:
        fallback = (
            spec.missing_rules_fallback
            or f"（{spec.label}技能包未加载，请遵循通用工程规范与任务指令）"
        )
        blocks.append(f"## 技能包规范与参考资料\n\n{fallback}")
    return "\n\n".join(blocks)


def solution_prefix(doc_kind: str, ctx: SolutionContext) -> str:
    """构造**方案级**共享前缀（`messages[1]`，同方案跨阶段命中）。

    顺序固定（按稳定性从高到低，ADR 0005）：
    1. 需求输入（结构化摘要 / 自由文本）；
    2. 全部澄清线程（`requirement` → `prd-clarify` → `api-docs-clarify` → `prompts-clarify`，含已归档）；
    3. 上游文档全文（按 `spec.upstream_kinds`：PRD → 接口文档，绝不骨架化）。
    """
    spec = product_spec(doc_kind)
    sections: list[str] = [
        "# 方案级共享上下文（唯一事实来源）",
        "## 一、需求输入\n\n" + (ctx.requirements_text.strip() or "（未提供需求输入）"),
    ]

    thread_parts: list[str] = []
    for stage in CLARIFY_THREAD_ORDER:
        turns = ctx.clarify_threads.get(stage)
        if not turns:
            continue
        rendered = format_conversation(list(turns))
        if rendered:
            thread_parts.append(f"### {CLARIFY_THREAD_LABELS[stage]}\n\n{rendered}")
    if thread_parts:
        sections.append("## 二、澄清对话记录（含历史归档决策）\n\n" + "\n\n".join(thread_parts))
    else:
        sections.append("## 二、澄清对话记录（含历史归档决策）\n\n（无澄清对话记录）")

    if spec.upstream_kinds:
        upstream_parts: list[str] = []
        for up_kind in spec.upstream_kinds:
            up_label = product_spec(up_kind).label
            up_text = ctx.prd_content if up_kind == "prd" else ctx.api_docs_content
            upstream_parts.append(
                f"### 上游{up_label}（当前版本全文）\n\n"
                + (up_text.strip() or f"（未提供上游{up_label}）")
            )
        sections.append("## 三、上游文档全文\n\n" + "\n\n".join(upstream_parts))

    return "\n\n".join(sections)


def build_shared_prefix_messages(
    doc_kind: str,
    ctx: SolutionContext,
    *,
    task_prompt: str,
    artifacts: Mapping[str, str] | None = None,
) -> list[BaseMessage]:
    """组装三段式共享前缀消息：`[部署级 System, 方案级 Human, 本次任务 Human]`。"""
    return [
        SystemMessage(content=deployment_prefix(doc_kind, artifacts=artifacts)),
        HumanMessage(content=solution_prefix(doc_kind, ctx)),
        HumanMessage(content=task_prompt),
    ]


def apply_anthropic_cache_control(messages: list[BaseMessage]) -> list[BaseMessage]:
    """为 Anthropic 协议在部署级末尾与方案级末尾挂 `cache_control: ephemeral` 断点。

    只处理标准三段式共享前缀消息（`len >= 3` 且 `messages[0]` 为 `SystemMessage`、
    `messages[1]` 为 `HumanMessage`）；其它消息形态（如澄清对话）保持原样，
    调用方不感知供应商缓存语法。
    """
    if (
        len(messages) < 3
        or not isinstance(messages[0], SystemMessage)
        or not isinstance(messages[1], HumanMessage)
    ):
        return messages

    def _mark(msg: BaseMessage) -> BaseMessage:
        if isinstance(msg.content, str) and msg.content.strip():
            block = [{"type": "text", "text": msg.content, "cache_control": {"type": "ephemeral"}}]
            return msg.model_copy(update={"content": block})
        return msg

    return [_mark(messages[0]), _mark(messages[1]), *messages[2:]]
