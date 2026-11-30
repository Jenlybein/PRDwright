"""应用配置（环境变量这一侧）。

除**模型接入**外，所有配置都从环境变量读取，并允许被后端项目根目录
（backend/.env）下的本地 .env 文件覆盖。复制 .env.example 为 .env 即可开始使用。

⚠️ 模型接入（供应商 / 协议 / 地址 / 型号 / 输出上限 / 思考开关 / **密钥**）**不在这里**，
它只住在 `model_providers` 表里，由管理后台维护。本文件里连字段都
不声明——写了也不会有任何效果。密钥用主密钥加密后以密文存库，
加密与解密在 `core/crypto.py`；本文件里**没有也不该有**任何密钥。

使用方式::

    from backend.core.config import get_settings

    settings = get_settings()
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# config.py -> core/ -> backend/(包) -> src/ -> backend/(项目根目录)
BACKEND_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = BACKEND_ROOT / ".env"


@dataclass(frozen=True, slots=True)
class HotConfigMeta:
    """挂在 `Settings` 字段注解上的热配置元数据（白名单 / 分组 / 展示文案唯一真源，票 #113）。"""

    group: str
    label: str
    help: str
    danger: bool = False


class Settings(BaseSettings):
    """后端服务的运行时配置。"""

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=False,  # 环境变量名不区分大小写
        extra="ignore",  # 忽略 .env 中出现的多余变量
    )

    # --- 模型接入 ------------------------------------------------------------
    # ⚠️ **这里刻意一个字段都没有**。
    #
    # 接哪家、走哪个协议、地址是什么、用哪个型号、输出上限多少、要不要开思考与加密后的密钥——
    # 全部作为运行时数据住在 `model_providers` 表里，由管理后台维护（密钥用主密钥加密落库，
    # 见 `core/crypto.py`）。

    # --- Token 预算（事前） --------------------------------------------------
    # 事后计量（llm_meter）只能告诉你「刚才花了多少」；这几个开关负责在调用
    # **发出之前**拦住明显失控的请求（如章节上下文滚雪球）。详见 services/token_budget.py。
    llm_budget_enabled: Annotated[
        bool,
        HotConfigMeta(
            group="llm",
            label="启用事前预算检查",
            help="关闭后只做事后计量、不做拦截。仅在排查「是不是误拦了正常请求」时临时关闭。",
            danger=True,
        ),
    ] = Field(
        default=True,
        description="是否在调用模型前做 token 预算检查。关闭后只做事后计量，"
        "不做任何拦截——仅在排查「是不是误拦了正常请求」时临时关闭。",
    )
    llm_budget_default_cap: Annotated[
        int,
        HotConfigMeta(
            group="llm",
            label="默认业务顶（token）",
            help="有效预算 = min(物理顶, 业务顶)。物理顶＝当前配置的上下文窗口 − 预留输出，"
            "业务顶＝这一项。故意设得比物理顶小：让输入在逼近模型极限前就收束，"
            "而不是等上游返回一句厂商自己的报错（那时钱已经花了）。",
        ),
    ] = Field(
        default=120_000,
        ge=1,
        description="业务顶的默认值（token）。故意小于模型的物理窗口：让用户在逼近"
        "模型极限之前就先收束，而不是等到上游返回一句厂商自己的报错。",
    )
    llm_budget_caps: Annotated[
        str,
        HotConfigMeta(
            group="llm",
            label="按步骤覆盖业务顶",
            help="形如 prd:writing=60000,api_docs=40000。写错的项会被忽略而不是让服务起不来。",
        ),
    ] = Field(
        default="",
        description="按 step 覆盖业务顶，形如 `prd:writing=60000,api_docs=40000`。"
        "step 是「任务类型:阶段」（如 prd:writing / prd:reviewing）；只写任务类型"
        "（如 `prd=60000`）则对该类型下所有阶段生效。未列出的 step 用 "
        "llm_budget_default_cap；格式写错的项会被忽略而不是让服务起不来。",
    )
    llm_budget_warn_ratio: Annotated[
        float,
        HotConfigMeta(
            group="llm",
            label="预算告警比例",
            help="估算值达到有效预算的这个比例时记一条告警（随回执返回）。只提示、不拦截。",
        ),
    ] = Field(
        default=0.8,
        gt=0,
        le=1,
        description="估算值达到有效预算的这个比例时记一条告警（随 run_summary 回传）。"
        "只提示、不拦截。",
    )

    # ⚠️ 这里原本还有一个 `llm_context_window`（全局覆盖上下文窗口）。
    # 它已删除：配置条目自己就有 `context_window` / `max_output`，
    # 而全局那个值会**静默覆盖**条目的设置（`settings.llm_context_window or ...`）
    # ——后台给某条填了 128k 却仍按 env 的 32k 判预算，症状是「换了大窗口还老报超顶」。

    # --- 每日额度（每人每天能生成多少） --------------------------------------
    # 为什么需要：邀请码只管「谁能进来」，不管「进来后用多少」。没有这一层，
    # 一个账号跑一百份 PRD 就能把预算烧掉一大截，而事前没有任何拦截手段。
    #
    # 三个默认值全是 0（不限）——这是刻意的：升级后不配置就等于没这回事，
    # 「零变化」是结构保证，不是靠人记得别设值。
    # 单个用户的覆盖值在 `users` 表的三列里（-1 跟随这里，0 不限，N 具体值）。
    quota_daily_task_limit: Annotated[
        int,
        HotConfigMeta(
            group="quota",
            label="每人每日生成次数",
            help="0 表示不限。只统计已收尾与在飞的任务——失败与被取消的不吃额度，"
            "否则一次上游故障就会把所有人的额度清零。",
        ),
    ] = Field(
        default=0,
        ge=0,
        description="每个用户每天最多**发起**多少次生成；0 表示不限。"
        "只统计已收尾与在飞的任务，失败与被取消的不吃额度（系统故障不该罚用户）。",
    )
    quota_daily_token_limit: Annotated[
        int,
        HotConfigMeta(
            group="quota",
            label="每人每日 Token 上限",
            help="0 表示不限，统计输入 + 输出。只算任务收尾时落库的实际用量，"
            "所以在飞任务尚未计入——它必须与并发上限一起用，单靠它拦不住同时开多个大任务。",
            danger=True,
        ),
    ] = Field(
        default=0,
        ge=0,
        description="每个用户每天最多消耗多少 token（输入 + 输出）；0 表示不限。"
        "按任务收尾时落库的实际用量统计，运行中的消耗尚未计入——"
        "所以它必须与并发上限配合，单靠它拦不住同时开多个大任务。",
    )
    quota_max_running: Annotated[
        int,
        HotConfigMeta(
            group="quota",
            label="每人同时运行任务数",
            help="0 表示不限。这一项防的不是钱而是队列：一个人开满并发会拖慢所有人的生成。",
        ),
    ] = Field(
        default=0,
        ge=0,
        description="每个用户同时最多几个任务在跑；0 表示不限。"
        "这一项防的不是钱而是队列：一个人开满并发会拖慢所有人的生成。",
    )
    quota_enforce: Annotated[
        bool,
        HotConfigMeta(
            group="quota",
            label="超限时真的拦截",
            help="关闭后只记日志不拒绝（事件名 quota.exceeded），用于先观察真实用量分布。",
            danger=True,
        ),
    ] = Field(
        default=True,
        description="False 时**只记日志不拦截**：用于刚开放额度、想先看真实用量分布"
        "而不想立刻拒绝用户的场景。日志里的事件名是 `quota.exceeded`。",
    )
    quota_timezone_offset_minutes: Annotated[
        int,
        HotConfigMeta(
            group="quota",
            label="每日重置时区（分钟）",
            help="默认 480（东八区，即北京时间 00:00 重置）。必须由服务端定，"
            "否则用户改一下浏览器时区就能把日界挪走、绕开额度。",
        ),
    ] = Field(
        default=480,
        ge=-720,
        le=840,
        description="「每天」按哪个时区重置，单位分钟，默认 480（东八区）。"
        "**必须由服务端决定**：若接受前端传值，用户改一下浏览器时区就能把日界挪走。",
    )

    # --- 超时与重试（单次调用自愈） ------------------------------------------
    # 背景：三家 SDK 各自带着「默认重试 2 次 + 默认超时 600 秒」在跑，而项目从未显式
    # 配置过它们——不知道重试在发生，比没有重试更糟。下面四个开关把这件事摆到明面上，
    # 并把重试收归 `stream_reply` 自己管，让废弃的尝试也能被计量。
    llm_timeout: Annotated[
        float,
        HotConfigMeta(
            group="llm",
            label="帧间隔超时（秒）",
            help="相邻两次数据之间最多等多久。0 表示沿用各家 SDK 默认值。"
            "⚠️ 它不是总时长：一个每 59 秒才吐一个字的模型，能把调用无限拖下去而不触发它。"
            "要约束总时长请用下面的「墙钟硬顶」。",
        ),
    ] = Field(
        default=60.0,
        ge=0,
        description="单次调用的**帧间隔**超时（秒）：相邻两次数据之间最多等多久。"
        "注意它不是总时长——httpx 的 read timeout 是 inter-byte 语义，"
        "一个每 59 秒才吐一个字的模型会把这次调用无限拖下去（要约束总时长请配 "
        "llm_total_timeout）。0 表示沿用各家 SDK 自己的默认值（实测三家均为 600 秒）。",
    )
    llm_total_timeout: Annotated[
        float,
        HotConfigMeta(
            group="llm",
            label="单次调用墙钟硬顶（秒）",
            help="帧间隔超时管不住「一直在吐、只是很慢」的模型，用它兜底。0 表示不设硬顶。",
        ),
    ] = Field(
        default=1800.0,
        ge=0,
        description="单次调用的墙钟硬顶（秒），超时即取消这次调用。"
        "由上一条推导而来：帧间隔超时管不住「一直在吐、只是很慢」的情况。"
        "0 表示不设硬顶。此范围要留足余量——触发时机是按章节调用，不是整份 PRD。",
    )
    llm_max_retries: Annotated[
        int,
        HotConfigMeta(
            group="llm",
            label="单次调用重试次数",
            help="只在「尚未产出任何内容」时重试；已经开始吐字就不再重试（增量撤不回）。",
        ),
    ] = Field(
        default=1,
        ge=0,
        description="单次调用在**尚未产出任何内容之前**失败时，最多额外重试几次。"
        "一旦已经向前端交付过增量就不再重试（增量撤不回，重来会产生重复内容）。"
        "各适配器的 `max_retries` 会显式设为 0，避免 SDK 内部再重试一层。",
    )
    llm_retry_delay: Annotated[
        float,
        HotConfigMeta(
            group="llm",
            label="重试间隔（秒）",
            help="固定退避。次数只有一次，用不上指数退避；留一点间隔是为了避开上游刚抖动完的那几个瞬间。",
        ),
    ] = Field(
        default=1.5,
        ge=0,
        description="两次尝试之间的等待秒数（固定退避）。次数只有一次，"
        "用不上指数退避；留一点间隔是为了避开上游刚抖动完的那几个瞬间。",
    )

    # --- 文档审核（三份产物共用，票 #92 起 PRD 也整篇审） ----------------------
    # 审核只是「判定 + 批注」，输出量与正文不在一个量级。给它一个远小于生成的上限，
    # 既省时间也省 token；万一被截断，按「审核失败 → 通过」处理（审核是锦上添花，
    # 不能反向拖垮已经生成好的正文）。
    #
    # ⚠️ 这个上限只能靠**换一个模型实例**生效：`VolcanoArkChatModel._astream` 只读
    # `self.max_tokens`，`astream()` 传 kwargs 不生效（见 `services/llm_factory.py`）。
    doc_review_max_tokens: Annotated[
        int,
        HotConfigMeta(
            group="review",
            label="整篇审核输出上限",
            help="审核只吐一段 JSON 批注，不需要生成级的上限。太小会导致 JSON 被截断、审核失败不写结论（界面标「审核失败」）。",
        ),
    ] = Field(
        default=2048,
        ge=256,
        description="整篇文档（PRD / 接口文档 / 提示词套件）审核这次调用的 max_tokens。",
    )
    review_rewrite_min_severity: Annotated[
        Literal["high", "medium", "low"],
        HotConfigMeta(
            group="review",
            label="触发改写的最低严重度",
            help="默认 high。选 medium 会让「几乎必然命中」的批注也触发改写，时延翻倍而收益很小。",
            danger=True,
        ),
    ] = Field(
        default="high",
        description="触发改写的最低严重度，三份产物共用。"
        "默认 `high`：medium 里有「空泛表述」「结构不符」这类几乎必然命中的口径，"
        "按它改写会把「审一次 → 改一次」变成常态，时延翻倍而收益极小。"
        "审核结论里的 issues 不受此影响——medium 照样报给用户，只是不自动改。",
    )
    doc_section_rewrite_enabled: Annotated[
        bool,
        HotConfigMeta(
            group="review",
            label="整篇改写按章节进行",
            help="关闭后退回整篇重写：更省调用次数，但改动更容易溢出到无关章节。",
        ),
    ] = Field(
        default=True,
        description="整篇文档改写是否走「分节改写」（只重写受影响的章节）。"
        "关掉即退回整篇重写——这是分节改写出问题时的一键回退开关。",
    )

    # --- 技能包（PRD 生成的提示词资产） --------------------------------------
    skills_dir: str = Field(
        default="",
        validation_alias=AliasChoices("PRDWRIGHT_SKILLS_DIR", "SKILLS_DIR"),
        description="技能包根目录覆盖路径；留空时默认定位仓库根目录下的 skills/。",
    )
    skills_strict: bool = Field(
        default=False,
        # ⚠️ 这一项的名字和字段名不一致，所以必须显式声明别名：pydantic 默认按
        # **字段名**匹配 env（`SKILLS_STRICT`），而模板与运维口径一直写的是
        # `PRDWRIGHT_SKILLS_STRICT`（与 `PRDWRIGHT_SKILLS_DIR` 成对）。不声明的话，
        # 模板里那一行会被 `extra="ignore"` 静默吃掉——部署时「设了 fail-fast 却仍然
        # 悄悄降级」，而这正是这个开关要防的事。
        # 两个名字都认：老部署里写 `SKILLS_STRICT` 的不会因为这次修正而失效。
        validation_alias=AliasChoices("PRDWRIGHT_SKILLS_STRICT", "SKILLS_STRICT"),
        description="技能资源缺失时是否中止启动（fail-fast）。默认 false 以便本地调试："
        "技能包不在位时服务照常起，只是本次生成退回内置提示词（会在回执上显式标出）。"
        "**部署环境应设为 true**——漏打包 skills/ 目录应在起服务时就炸出来，"
        "而不是等某次生成的 PRD 风格悄悄变了才被发现。",
    )

    # --- 排空（容器重启的收尾，issue #13） -----------------------------------
    drain_timeout_seconds: float = Field(
        default=30.0,
        ge=0,
        # 与 `skills_strict` 同一口径：运维口径写带 `PRDWRIGHT_` 前缀的那一个。
        # 不带前缀的也认，免得有人照着别的项目习惯写 `DRAIN_TIMEOUT` 却静默无效
        # （`extra="ignore"` 会把不认识的变量直接吃掉，症状是「设了没生效」）。
        validation_alias=AliasChoices("PRDWRIGHT_DRAIN_TIMEOUT", "DRAIN_TIMEOUT"),
        description="收到终止信号后等待在途任务的**上限**（秒），默认 30。"
        "这是上限不是必等：任务都结束了就立刻退出。超过它仍在跑的任务被标成已取消并"
        "落终态，订阅者收到 error 事件。容器的 `stop_grace_period` 必须大于这个值，"
        "否则进程会在排空走完之前被硬杀，任务又变回 `running` 的尸体。",
    )

    # --- 调度循环（票 #89 的遗留，本票 P0-1 接上） ---------------------------
    # 三个维护单元（`claim_once` / `recover_once` / `purge_expired_events`）此前只有
    # 用例在调，没有生产调用者：退避到期的行没人领、卡住的取消没人兜底、过程日志
    # 永不清理。这一组开关把「谁、多久扫一次」变成配置。
    #
    # 为什么默认开：它就是生产行为。**测试默认关**（`tests/conftest.py` 把它置 false）：
    # 一千多条用例各自起一个后台循环只会互相干扰（抢同一批行、在用例收尾时还在跑）。
    # 少量集成用例显式打开它来验证循环本身。
    job_scheduler_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("PRDWRIGHT_JOB_SCHEDULER_ENABLED", "JOB_SCHEDULER_ENABLED"),
        description="是否在应用启动时起单进程后台调度循环（领到期任务 / 收口过期租约 / "
        "清理过期过程日志）。关掉后这三个动作只能由用例或运维手动调用。",
    )
    job_scheduler_claim_interval: float = Field(
        default=1.0,
        ge=0.05,
        validation_alias=AliasChoices(
            "PRDWRIGHT_JOB_SCHEDULER_CLAIM_INTERVAL", "JOB_SCHEDULER_CLAIM_INTERVAL"
        ),
        description="领取到期任务的扫描周期（秒）。它**只负责补漏**：新建任务仍在登记后"
        "立刻抢占派发，交互延迟不经过这个周期。",
    )
    job_scheduler_recovery_interval: float = Field(
        default=30.0,
        ge=1.0,
        validation_alias=AliasChoices(
            "PRDWRIGHT_JOB_SCHEDULER_RECOVERY_INTERVAL", "JOB_SCHEDULER_RECOVERY_INTERVAL"
        ),
        description="收口过期租约 / 取消中任务的扫描周期（秒）。租约本身 120 秒到期，"
        "30 秒一轮意味着「执行者消失」最多被发觉晚半分钟。",
    )
    job_scheduler_purge_interval: float = Field(
        default=3600.0,
        ge=60.0,
        validation_alias=AliasChoices(
            "PRDWRIGHT_JOB_SCHEDULER_PURGE_INTERVAL", "JOB_SCHEDULER_PURGE_INTERVAL"
        ),
        description="清理过期过程日志（保留 7 天）的周期（秒）。它删的是 `job_events`，"
        "权威正文一个字都不动。",
    )
    job_scheduler_claim_batch: int = Field(
        default=5,
        ge=1,
        validation_alias=AliasChoices(
            "PRDWRIGHT_JOB_SCHEDULER_CLAIM_BATCH", "JOB_SCHEDULER_CLAIM_BATCH"
        ),
        description="一轮最多领几条到期任务。补漏是逐条收口的维护动作，"
        "一次领太多会把一批写压在同一轮里。",
    )

    # --- 可观测性（日志） ----------------------------------------------------
    log_level: str = Field(
        default="INFO",
        description="日志级别（DEBUG / INFO / WARNING / ERROR）。认不出的名字退回 INFO，"
        "不让一个拼错的配置把服务拦在启动之外。",
    )
    log_format: Literal["text", "json"] = Field(
        default="text",
        description="日志格式。`text` 给人看（本地开发默认）；`json` 一行一条 JSON，"
        "给日志采集用（部署建议设为 json）。两者带**同一组字段**，"
        "所以切换格式不会丢信息——尤其是每条日志里的 `request_id`。",
    )

    # --- 日志持久化 ----------------------------------------------------------
    # 没有这一组，日志就只活在 stdout 里：进程一停历史全没，管理员后台也就无从查起。
    # 采集分两路双写：文件永远开（兜底「不丢」），落库可关（检索用，见 `log_db_enabled`）。
    log_dir: str = Field(
        default="",
        description="日志轮转文件所在目录；留空则使用后端项目根目录下的 logs/。",
    )
    log_file_max_bytes: int = Field(
        default=5 * 1024 * 1024,
        ge=1024,
        description="单个日志文件的大小上限（字节），超过即轮转到下一个文件。",
    )
    log_file_backups: int = Field(
        default=5,
        ge=0,
        description="保留的轮转文件份数。超出后最旧的那个被删除。",
    )
    log_db_enabled: bool = Field(
        default=True,
        description="是否把日志额外写进 `app_logs` 表。关掉后仍然写文件——"
        "**落库是可被牺牲的那一半，文件不是**。后台的日志检索依赖它，"
        "默认开启是因为「想看的时候才发现没存」是不可挽回的。",
    )
    log_db_min_level: str = Field(
        default="INFO",
        description="落库的最低级别。默认 `INFO`：DEBUG 的量级不可控，"
        "只在调试期临时下调，日常开会把库迅速撑大。",
    )
    log_retention_days: int = Field(
        default=7,
        ge=1,
        description="日志保留天数，超期的行会被裁剪掉。",
    )
    log_max_rows: int = Field(
        default=50_000,
        ge=1000,
        description="`app_logs` 表的行数上限，超出后按时间淘汰最旧的部分。"
        "它与 `log_retention_days` 是两个独立的闸门，谁先触发谁生效。",
    )
    log_db_batch_size: int = Field(
        default=100,
        ge=1,
        description="攒够多少条日志就写一次库。批量插入是为了不让每条日志都开一次事务。",
    )
    log_db_flush_interval: float = Field(
        default=1.0,
        ge=0.1,
        description="距上次写库超过多少秒就强制写一次（秒）。"
        "它与 `log_db_batch_size` 一起决定落库的延迟上限，"
        "保证低流量时日志也不会长时间攒在内存里。",
    )
    log_db_queue_size: int = Field(
        default=5000,
        ge=100,
        description="待落库队列的容量。**满了就丢弃新日志**（并降级告警），"
        "绝不让日志写不动反过来拖垮生成主链路。",
    )

    # --- 认证（登录 / 注册） --------------------------------------------------
    auth_enabled: bool = Field(
        default=True,
        description="是否启用登录鉴权。开启时除白名单接口外一律要求登录；"
        "关闭时所有接口放行，并以内置的 dev 用户身份运行，便于本地功能调试。"
        "**生产环境必须保持开启**。",
    )
    auth_session_ttl_hours: Annotated[
        int,
        HotConfigMeta(
            group="auth",
            label="会话有效期（小时）",
            help="默认 168（7 天）。⚠️ 只影响新登录：已发出会话的过期时间在签发时就"
            "写死在库里，改小它不会让现有登录立刻失效——想立刻踢人用用户页的「强制下线」。",
        ),
    ] = Field(
        default=168,
        ge=1,
        description="登录会话的有效时长（小时），默认 7 天。过期后需要重新登录。",
    )
    auth_cookie_name: str = Field(
        default="prdwright_session",
        description="存放会话 token 的 Cookie 名称。",
    )
    auth_cookie_secure: Annotated[
        bool,
        HotConfigMeta(
            group="auth",
            label="会话 Cookie 仅走 HTTPS",
            help="部署到 HTTPS 后应打开。⚠️ 本地 http 调试必须关闭，否则浏览器不回传 Cookie，"
            "表现为「登录提示成功、刷新又变未登录」。",
            danger=True,
        ),
    ] = Field(
        default=False,
        description="会话 Cookie 是否只允许通过 HTTPS 传输。"
        "本地 http 调试必须为 false，部署到 HTTPS 环境后应改为 true。",
    )
    invite_code: str = Field(
        default="123456",
        description="初始邀请码。首次启动且 invite_codes 表为空时自动播种这一条"
        "（不限使用次数、永不过期）；注册时必须填写有效的邀请码。",
    )
    auth_allow_register: Annotated[
        bool,
        HotConfigMeta(
            group="auth",
            label="开放自助注册",
            help="关闭后注册接口一律拒绝，已有账号登录不受影响；新账号只能由管理员或运维脚本创建。",
        ),
    ] = Field(
        default=True,
        description="是否开放自助注册。关闭后注册接口一律拒绝，新账号只能由管理员"
        "或运维脚本创建。已有账号的登录不受影响。",
    )
    login_max_attempts: Annotated[
        int,
        HotConfigMeta(
            group="auth",
            label="登录失败次数阈值",
            help="同一账号在窗口内失败超过这个次数后，每次登录都会先等一会儿（2/4/8 秒封顶）。"
            "刻意不锁账号：硬锁会被人故意拿来把别人挡在门外。0 表示不限流。",
        ),
    ] = Field(
        default=5,
        ge=0,
        description="同一账号在一个时间窗内允许的失败次数。超过后每次登录都会被"
        "**递增延时**（2/4/8 秒封顶）而不是锁定账号——锁定会被人拿来把别人挡在门外。"
        "填 0 表示完全不限流（不建议）。",
    )
    login_failure_window_minutes: Annotated[
        int,
        HotConfigMeta(
            group="auth",
            label="登录失败计数窗口（分钟）",
            help="只统计这段时间内的失败。窗口外的记录会在下次登录时顺手清掉，表不会无限增长。",
        ),
    ] = Field(
        default=15,
        ge=1,
        description="登录失败次数的统计窗口（分钟）。窗口外的失败不再计入，"
        "也由登录链路顺手清理，表不会无限增长。",
    )
    init_admin_user: str = Field(
        default="",
        description="初始管理员用户名，仅在 users 表为空时自动创建，用于初始化首个账号。"
        "留空则不自动创建。",
    )
    init_admin_password: str = Field(
        default="",
        description="初始管理员密码，配合 init_admin_user 使用。",
    )

    # --- 数据库 --------------------------------------------------------------
    database_url: str = Field(
        default="",
        description=(
            "数据库地址（唯一入口，本项目只支持 Postgres）。形态："
            "postgresql+psycopg://user:pass@host:5432/prdwright。"
            "**没有默认值**：留空（或指向 SQLite / MySQL / 旧 DB_PATH）时服务拒绝启动，"
            "见 core/database.py::database_url。"
        ),
    )
    db_path: str = Field(
        default="",
        description=(
            "【已退役】SQLite 时代的库文件路径。现在只用于「检测到旧库痕迹」时把路径"
            "写进拒绝启动的报错里——它不会被读取，也不会被自动迁移。"
        ),
    )
    db_pool_size: int = Field(
        default=4,
        ge=1,
        description="连接池里**固定的**连接条数（T15）。运行期不扩容——"
        "连接只在启动时一次性建满，这样「多线程同时首次映射 WAL -shm」没有发生的时机。"
        "调大它只在「借不到连接（见 stats.wait_ms_max）」时才有意义。",
    )

    # --- 服务配置 ------------------------------------------------------------
    cors_origins: str = Field(
        default="http://localhost:5173,http://localhost:5174",
        description="允许跨域访问的来源，多个用英文逗号分隔。"
        "默认含 5173（用户端）与 5174（管理员端 `frontend_admin`）两个开发源。",
    )
    host: str = Field(
        default="0.0.0.0",
        description="服务监听地址。",
    )
    port: int = Field(
        default=8000,
        description="服务监听端口。",
    )

    @property
    def budget_step_caps(self) -> dict[str, int]:
        """把 `llm_budget_caps` 解析成 `{step: cap}`。

        解析不了的项**静默丢弃**：这是配置项，写错一个不该让整个服务起不来；
        未配置任何项时返回空字典，由调用方回落到 `llm_budget_default_cap`。
        """
        caps: dict[str, int] = {}
        for item in self.llm_budget_caps.split(","):
            name, sep, raw = item.partition("=")
            name = name.strip()
            if not sep or not name:
                continue
            try:
                value = int(raw.strip())
            except ValueError:
                continue
            if value > 0:
                caps[name] = value
        return caps

    @property
    def cors_origins_list(self) -> list[str]:
        """把 cors_origins 按逗号拆分并清洗，返回来源列表。"""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def db_file(self) -> Path:
        """旧 SQLite 库文件的绝对路径（**只用于拒绝启动时点名**，不参与连接）。

        未显式配置 `db_path` 时，指向后端项目根目录下的 `prdwright.db`。
        """
        if self.db_path:
            return Path(self.db_path).expanduser().resolve()
        return BACKEND_ROOT / "prdwright.db"

    @property
    def log_dir_path(self) -> Path:
        """日志轮转文件所在目录的绝对路径。

        与 `db_file` 同样的规则：显式配置优先，否则落在后端项目根目录下的 `logs/`。
        """
        if self.log_dir:
            return Path(self.log_dir).expanduser().resolve()
        return BACKEND_ROOT / "logs"


def hot_config_fields() -> dict[str, HotConfigMeta]:
    """从 `Settings.model_fields` 的 `HotConfigMeta` 注解派生全部热配置项（唯一真源）。"""
    result: dict[str, HotConfigMeta] = {}
    for name, info in Settings.model_fields.items():
        for meta in info.metadata:
            if isinstance(meta, HotConfigMeta):
                result[name] = meta
                break
    return result


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """返回进程内共享的配置单例（带缓存）。"""
    return Settings()


settings: Settings = get_settings()
