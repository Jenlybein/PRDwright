"""管理员后台专用的两块读写：用量聚合与操作审计。

为什么单独一个文件
------------------
这两块都只在后台用到，塞进 `auth_repo`（管身份）或 `generation_job_repo`（管任务）
都会让那两个模块背上与自身职责无关的表。单独放也便于一眼看出「后台碰了哪些数据」。

- `AdminStatsRepository`：**只读**，把「每个用户用了多少」变成一条 SQL。
- `AuditRepository`：**只追加**，管理员每次写操作落一行。

为什么聚合结果用 `@dataclass` 而不是裸 `dict`
-------------------------------------------
`GROUP BY` 的结果不是任何一张表的行，没有对应的模型类；但裸 dict 会把「有哪些字段」
变成运行期才知道的事，调用方写错一个键要到用户点开后台才报 500。这里用**不可变投影**
（frozen dataclass）把形状钉死：少一个字段是导入期就能发现的 `TypeError`，
而不是线上的一条 KeyError。

审计为什么不加外键
------------------
`actor_id` 指向 `users(id)` 但**刻意不设外键约束**：管理员账号被删之后，
他做过的操作仍必须看得见。设了外键，那些记录会随删除一起消失——而那恰恰是
最需要保留的部分（「谁删的」往往正是被追责的人）。用户名因此冗余一份。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import DateTime, case, cast, extract, func, select
from sqlmodel import Session

from backend.core.clock import utc_now, utc_now_text
from backend.core.models import AdminAuditLog, GenerationJob, JobAttempt, User
from backend.repositories.generation_job_repo import (
    ACTIVE_STATUSES,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_SUCCEEDED,
    STATUS_SUPERSEDED,
    STUCK_MINUTES,
    stuck_condition,
)


def _utc_day_bounds(day: date, shift: timedelta) -> tuple[str, str]:
    """把「本地日」换成一对 UTC 边界（左闭右开），形态与 `utc_now_text()` 一致。

    ⚠️ 边界必须用 `isoformat()` 的**最短**形态（微秒为 0 时省略）。库里存的是
    `...T12:34:56.789012`；若边界写成 `...T16:00:00.000000`，字典序会让库里
    **整点**的旧值 `...T16:00:00`（更短、更小）落到区间之外——少算一条，且不报错。
    偏移是整分钟，所以“本地零点”的微秒必然是 0，`isoformat()` 会省掉那一段。

    ⚠️ 不能假设偏移是整小时：`tz_offset_minutes` 可以是 330（+5:30）。那种情况下
    「按整小时分组再在应用层合并」会错——整小时桶会横跨两个本地日。
    """
    start_utc = datetime.combine(day, time.min) - shift
    end_utc = start_utc + timedelta(days=1)
    return start_utc.isoformat(), end_utc.isoformat()

# 审计一次最多返回多少行。它是给人翻的，不是给机器导的：
# 真要做全量导出应该另开口子，而不是把这里的上限调到无穷大。
_AUDIT_MAX_ROWS = 500
# 统计口径（票 #84 AC5）：**按状态判，不按错误码猜**。`failed` 就是真失败；
# 「被取代」与「已取消」各是一个状态、各有一列计数——它们长得像（都没有结果），
# 含义却相反，合并统计就再也分不清「用户不要了」还是「被新任务挤掉了」。


@dataclass(frozen=True, slots=True)
class UserUsage:
    """用户列表的一行：账号基本信息 + 累计用量 + 额度覆盖值。"""

    id: int
    username: str
    created_at: str
    is_active: bool
    is_admin: bool
    # 额度覆盖原值（v17）。生效值要靠这三列与全局默认换算——换算规则只在
    # `quota_service.resolve_from` 一处实现，这里只负责把原值带出来。
    daily_task_limit: int
    daily_token_limit: int
    max_running: int
    task_count: int
    prompt_tokens: int
    completion_tokens: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "created_at": self.created_at,
            "is_active": self.is_active,
            "is_admin": self.is_admin,
            "daily_task_limit": self.daily_task_limit,
            "daily_token_limit": self.daily_token_limit,
            "max_running": self.max_running,
            "task_count": self.task_count,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }


@dataclass(frozen=True, slots=True)
class TopUser:
    """排行榜的一行（只列真的生成过任务的人）。"""

    id: int
    username: str
    is_active: bool
    task_count: int
    prompt_tokens: int
    completion_tokens: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "is_active": self.is_active,
            "task_count": self.task_count,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }


@dataclass(frozen=True, slots=True)
class PlatformUsage:
    """平台总量。"""

    user_count: int
    admin_count: int
    task_count: int
    succeeded_count: int
    prompt_tokens: int
    completion_tokens: int
    cached_input_tokens: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "user_count": self.user_count,
            "admin_count": self.admin_count,
            "task_count": self.task_count,
            "succeeded_count": self.succeeded_count,
            "prompt_tokens": self.prompt_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "completion_tokens": self.completion_tokens,
        }


@dataclass(frozen=True, slots=True)
class DailyUsage:
    """按本地日期聚合的一天（七态口径）。`failure_rate` 为 None 表示那天没有已收尾任务。

    `active_count` = 排队中 / 执行中 / 取消中（尚未收尾）；`cancelled_count` 与
    `superseded_count` **分开**——AC5 要求它们在统计里始终是两件事。
    """

    day: str
    task_count: int
    succeeded_count: int
    failed_count: int
    cancelled_count: int
    superseded_count: int
    active_count: int
    prompt_tokens: int
    completion_tokens: int
    failure_rate: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "task_count": self.task_count,
            "succeeded_count": self.succeeded_count,
            "failed_count": self.failed_count,
            "cancelled_count": self.cancelled_count,
            "superseded_count": self.superseded_count,
            "active_count": self.active_count,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "failure_rate": self.failure_rate,
        }


@dataclass(frozen=True, slots=True)
class JobMetrics:
    """管理端「四个数字」（票 #89）：排队数 / 成功率 / 平均耗时 / 卡死数。

    这四个数回答的是**与按日趋势不同的问题**：趋势说「在变好还是变坏」，
    它们说「此刻还有没有压在系统里的活、上一次成功收尾的比例高不高」。
    用来提前发现「重试把任务打成失败」这类恶化——成功率一路下滑时，
    任务总量可能还很平稳。

    为什么 `success_rate` / `avg_duration_seconds` 可以是 `None`
    -----------------------------------------------------------
    它们的分母都是「已收尾」（成功 + 真失败）。一行都没有时返回 `None` 而不是 0：
    0% 成功率会被读成「全都失败了」，0 秒耗时会被读成「任务瞬间失败」，
    而真相是「还没有数据」——这与按日趋势里空日返回 `null` 是同一条口径。

    为什么 `stuck_threshold_minutes` 也回传
    --------------------------------------
    前端要写一句「超过 N 分钟未更新或租约已过期才叫卡死」。N 只在后端有一份
    （`generation_job_repo.STUCK_MINUTES`），前端硬编码一个 30 就是在写第二份规则：
    阈值一改，界面上的口径说明会变成假话。
    """

    queue_count: int
    success_rate: float | None
    avg_duration_seconds: int | None
    stuck_count: int
    stuck_threshold_minutes: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "queue_count": self.queue_count,
            "success_rate": self.success_rate,
            "avg_duration_seconds": self.avg_duration_seconds,
            "stuck_count": self.stuck_count,
            "stuck_threshold_minutes": self.stuck_threshold_minutes,
        }


class AdminStatsRepository:
    """管理员后台的统计查询。全部只读，不产生任何副作用。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    @staticmethod
    def _user_usage_stmt(user_id: int | None = None) -> Any:
        stmt = (
            select(
                User.id,
                User.username,
                User.created_at,
                User.is_active,
                User.is_admin,
                User.daily_task_limit,
                User.daily_token_limit,
                User.max_running,
                func.count(GenerationJob.id).label("task_count"),
                func.coalesce(func.sum(GenerationJob.prompt_tokens), 0).label("prompt_tokens"),
                func.coalesce(func.sum(GenerationJob.completion_tokens), 0).label(
                    "completion_tokens"
                ),
            )
            .select_from(User)
            .join(GenerationJob, GenerationJob.owner_id == User.id, isouter=True)
        )
        if user_id is not None:
            stmt = stmt.where(User.id == user_id)
        return stmt.group_by(User.id).order_by(User.id)

    @staticmethod
    def _row_to_user_usage(row: Any) -> UserUsage:
        return UserUsage(
            id=int(row[0] or 0),
            username=str(row[1]),
            created_at=str(row[2] or ""),
            is_active=bool(row[3]),
            is_admin=bool(row[4]),
            daily_task_limit=int(row[5]),
            daily_token_limit=int(row[6]),
            max_running=int(row[7]),
            task_count=int(row[8]),
            prompt_tokens=int(row[9]),
            completion_tokens=int(row[10]),
        )

    def user_usage(self) -> list[UserUsage]:
        """每个用户的任务数与 Token 合计。

        用 `LEFT JOIN` 而不是先查用户再逐个统计：**没有生成过任务的用户也要出现**
        （一个刚注册的人，任务数就是 0）。若用 `INNER JOIN`，后台会看不见所有新用户，
        表现为「刚注册的账号在用户列表里凭空消失」。

        Token 读的是迁移 v14 加的两列，不是解析 `usage` 的 JSON——
        后者要把每一行取回 Python，量一大就跑不动。
        """
        return [
            self._row_to_user_usage(row)
            for row in self.session.execute(self._user_usage_stmt()).all()
        ]

    def user_usage_by_id(self, user_id: int) -> UserUsage | None:
        """按 id 查单个用户的聚合用量（与 `user_usage()` 共用同一条聚合表达式，避免全表扫）。"""
        row = self.session.execute(self._user_usage_stmt(user_id=user_id)).first()
        return self._row_to_user_usage(row) if row is not None else None

    def platform_usage(self) -> PlatformUsage:
        """平台总量：用户数、任务数、Token 与缓存命中合计。

        单独一条查询而不是把 `user_usage()` 的结果在 Python 里加总——
        列表为了展示可能分页或裁剪，拿它算总量会悄悄算少。
        """

        def _count(from_clause: Any, *where: Any) -> Any:
            stmt = select(func.count()).select_from(from_clause)
            for clause in where:
                stmt = stmt.where(clause)
            return stmt.scalar_subquery()

        def _sum(column: Any) -> Any:
            return select(func.coalesce(func.sum(column), 0)).scalar_subquery()

        row = self.session.execute(
            select(
                _count(User).label("user_count"),
                _count(User, User.is_admin.is_(True)).label("admin_count"),
                _count(GenerationJob).label("task_count"),
                _count(GenerationJob, GenerationJob.status == STATUS_SUCCEEDED).label(
                    "succeeded_count"
                ),
                _sum(GenerationJob.prompt_tokens).label("prompt_tokens"),
                _sum(GenerationJob.completion_tokens).label("completion_tokens"),
                _sum(JobAttempt.cached_input_tokens).label("cached_input_tokens"),
            )
        ).one()
        return PlatformUsage(
            user_count=int(row[0] or 0),
            admin_count=int(row[1] or 0),
            task_count=int(row[2] or 0),
            succeeded_count=int(row[3] or 0),
            prompt_tokens=int(row[4] or 0),
            completion_tokens=int(row[5] or 0),
            cached_input_tokens=int(row[6] or 0),
        )

    def job_metrics(self) -> JobMetrics:
        """**四个数字**一次查全（票 #89）：排队数 / 成功率 / 平均耗时 / 卡死数。

        ## 每个数的口径（与界面上的说明文字一一对应）

        - **排队数** = `status='pending'` 的行数。**包含还在退避等待里的行**
          （`next_run_at` 未到期）：它们没在跑、也还没失败，只是要等一会儿；
          排除它们，排队数会在限流风暴里正好少掉最该被看见的那一批。
        - **成功率** = 已定稿 /（已定稿 + 真失败）。**分母不含 `superseded` 与
          `cancelled`**——两者各有状态、都没有结果，把它们算进分母会让平台显得
          比实际脆弱；分母为 0 时给 `None`。
        - **平均耗时** = 同一批「已收尾」（成功 + 真失败）从 `created_at` 到
          `updated_at` 的平均秒数。取消 / 被取代不进：一条「点了一下就取消」的任务
          会把平均耗时拉低或拉得毫无意义。`updated_at` 是终态写入的时刻，
          所以重试与退避等待都会算进耗时——这正是要观察的部分。
        - **卡死数** = 仓储层 `stuck_condition` 的行数：执行中且（租约已过期 或
          停更超过 `STUCK_MINUTES`）。判据**只有那一处**，列表页的 `stuck_only`
          筛选用同一个表达式。

        ## 平均耗时为什么在库里算

        库里按 `updated_at - created_at` 求平均，而不是把「已收尾」的行全取回 Python
        再逐行相减：那是一张会一直增长的表，把时间戳搬过网络只为算一个平均值，
        后台一打开就先卡住自己。这里用 Postgres 的 `extract(epoch from …)`——
        它是本模块唯一一处库端函数调用（日趋势的区间比较仍然只用字符串比较）。
        **为什么现在可以用库端函数**：#78 起后端只剩 Postgres
        （`core/database.py::SUPPORTED_BACKENDS`），不再需要为一层适配抹平方言。

        空串时间戳（理论上不该有）先被 `!= ''` 挡掉：`CAST('' AS timestamp)` 会
        在库里直接报错，而统计接口不该因为一条坏行整页 500。

        单个查询、五个标量子查询：四个数字彼此独立，不共享聚合维度，
        合成一条 `GROUP BY` 反而要把不同分组的行乘起来（那是这类统计最经典的错法）。
        """

        def _count(where: Any) -> Any:
            return select(func.count()).select_from(GenerationJob).where(where).scalar_subquery()

        finished = (STATUS_SUCCEEDED, STATUS_FAILED)
        # ISO 文本 → timestamp → epoch 秒，差值就是这一行的生命周期长度。
        duration_seconds = extract("epoch", cast(GenerationJob.updated_at, DateTime)) - extract(
            "epoch", cast(GenerationJob.created_at, DateTime)
        )
        avg_duration = (
            select(func.avg(duration_seconds))
            .where(
                GenerationJob.status.in_(finished),
                GenerationJob.created_at != "",
                GenerationJob.updated_at != "",
            )
            .scalar_subquery()
        )
        row = self.session.execute(
            select(
                _count(GenerationJob.status == STATUS_PENDING).label("queue_count"),
                _count(GenerationJob.status == STATUS_SUCCEEDED).label("succeeded_count"),
                _count(GenerationJob.status == STATUS_FAILED).label("failed_count"),
                _count(stuck_condition(now_text=utc_now_text())).label("stuck_count"),
                avg_duration.label("avg_duration_seconds"),
            )
        ).one()
        queue_count = int(row[0] or 0)
        succeeded = int(row[1] or 0)
        failed = int(row[2] or 0)
        stuck_count = int(row[3] or 0)
        settled = succeeded + failed
        average = row[4]
        return JobMetrics(
            queue_count=queue_count,
            success_rate=round(succeeded / settled, 4) if settled else None,
            avg_duration_seconds=(
                # 四舍五入到整秒：界面按「秒」展示，小数位没有信息量。
                max(0, int(round(float(average))) if average is not None else 0)
                if average is not None
                else None
            ),
            stuck_count=stuck_count,
            stuck_threshold_minutes=STUCK_MINUTES,
        )

    def daily(self, days: int, tz_offset_minutes: int) -> list[DailyUsage]:
        """按**本地日期**单条 Postgres `GROUP BY` 聚合最近 `days` 天（含今天），缺数据的日子补 0。

        #78 起后端只剩 Postgres：外层 `WHERE` 用 UTC 窗口字符串范围过滤（仍走 `created_at`
        索引），分组键用 `to_char(CAST(created_at AS timestamp) + interval, 'YYYY-MM-DD')`
        精确处理任意分钟偏移（含 `+330` 这类半小时时区），把 30/365 次往返收成 **1 条 SQL**。
        空白日留在 Python 补 0，保持可读性且保证折线图不会跳过空白日。
        """
        safe_days = max(1, min(int(days), 365))
        shift = timedelta(minutes=int(tz_offset_minutes))
        today = (utc_now() + shift).date()
        first_day = today - timedelta(days=safe_days - 1)
        window_start, _ = _utc_day_bounds(first_day, shift)
        _, window_end = _utc_day_bounds(today, shift)

        local_day = func.to_char(
            cast(GenerationJob.created_at, DateTime) + shift,
            "YYYY-MM-DD",
        ).label("day")
        status_is = lambda value: GenerationJob.status == value  # noqa: E731
        rows = self.session.execute(
            select(
                local_day,
                func.count().label("task_count"),
                func.sum(case((status_is(STATUS_SUCCEEDED), 1), else_=0)).label(
                    "succeeded_count"
                ),
                func.sum(case((status_is(STATUS_FAILED), 1), else_=0)).label("failed_count"),
                func.sum(case((status_is(STATUS_CANCELLED), 1), else_=0)).label(
                    "cancelled_count"
                ),
                func.sum(case((status_is(STATUS_SUPERSEDED), 1), else_=0)).label(
                    "superseded_count"
                ),
                func.sum(
                    case((GenerationJob.status.in_(ACTIVE_STATUSES), 1), else_=0)
                ).label("active_count"),
                func.coalesce(func.sum(GenerationJob.prompt_tokens), 0).label("prompt_tokens"),
                func.coalesce(func.sum(GenerationJob.completion_tokens), 0).label(
                    "completion_tokens"
                ),
            )
            .where(
                GenerationJob.created_at != "",
                GenerationJob.created_at >= window_start,
                GenerationJob.created_at < window_end,
            )
            .group_by(local_day)
        ).all()

        by_day: dict[str, Any] = {str(row._mapping["day"]): row._mapping for row in rows}
        result: list[DailyUsage] = []
        for back in range(safe_days - 1, -1, -1):
            day_str = (today - timedelta(days=back)).isoformat()
            mapping = by_day.get(day_str)
            if mapping is None:
                result.append(
                    DailyUsage(
                        day=day_str,
                        task_count=0,
                        succeeded_count=0,
                        failed_count=0,
                        cancelled_count=0,
                        superseded_count=0,
                        active_count=0,
                        prompt_tokens=0,
                        completion_tokens=0,
                        failure_rate=None,
                    )
                )
                continue
            succeeded = int(mapping["succeeded_count"] or 0)
            failed = int(mapping["failed_count"] or 0)
            finished = succeeded + failed
            result.append(
                DailyUsage(
                    day=day_str,
                    failure_rate=round(failed / finished, 4) if finished else None,
                    task_count=int(mapping["task_count"] or 0),
                    succeeded_count=succeeded,
                    failed_count=failed,
                    cancelled_count=int(mapping["cancelled_count"] or 0),
                    superseded_count=int(mapping["superseded_count"] or 0),
                    active_count=int(mapping["active_count"] or 0),
                    prompt_tokens=int(mapping["prompt_tokens"] or 0),
                    completion_tokens=int(mapping["completion_tokens"] or 0),
                )
            )
        return result

    def top_users(self, limit: int = 10) -> list[TopUser]:
        """用量最高的用户。

        「这个用户用了多少」只能有一个算法，否则用户列表与排行榜会给出两个数
        ——两边都按同一组聚合列来数。

        只列**真的生成过任务**的人：排行榜里塞一堆 0 没有意义，还会把真用户挤下去。
        排序先按任务数、再按总 Token——任务数相同的人里，烧得多的那个更值得注意。
        """
        safe_limit = max(1, min(int(limit), 100))
        total_tokens = func.coalesce(func.sum(GenerationJob.prompt_tokens), 0) + func.coalesce(
            func.sum(GenerationJob.completion_tokens), 0
        )
        stmt = (
            select(
                User.id,
                User.username,
                User.is_active,
                func.count(GenerationJob.id).label("task_count"),
                func.coalesce(func.sum(GenerationJob.prompt_tokens), 0).label("prompt_tokens"),
                func.coalesce(func.sum(GenerationJob.completion_tokens), 0).label(
                    "completion_tokens"
                ),
            )
            .select_from(User)
            .join(GenerationJob, GenerationJob.owner_id == User.id)
            .group_by(User.id)
            .having(func.count(GenerationJob.id) > 0)
            .order_by(
                func.count(GenerationJob.id).desc(),
                total_tokens.desc(),
                User.id.asc(),
            )
            .limit(safe_limit)
        )
        return [
            TopUser(
                id=int(row[0] or 0),
                username=str(row[1]),
                is_active=bool(row[2]),
                task_count=int(row[3]),
                prompt_tokens=int(row[4]),
                completion_tokens=int(row[5]),
            )
            for row in self.session.execute(stmt).all()
        ]


class AuditRepository:
    """管理员操作审计。只追加，不更新、不删除。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def record(
        self,
        *,
        actor_id: int | None,
        actor_name: str,
        action: str,
        target: str = "",
        detail: str = "",
        request_id: str | None = None,
    ) -> None:
        """落一条审计。

        Args:
            actor_id: 操作者 id。账号被删后这里会变空，故用户名另存一份。
            actor_name: 操作者用户名。
            action: 动作名，形如 `user.create` / `invite.delete`。
            target: 被操作对象（用户名、邀请码…）。
            detail: 变更内容。**绝不写密码、会话凭据等敏感值**——审计表是给人看的，
                不是保险箱，写进去等于给下一个读到它的人一份明文口令。
            request_id: 与当次请求的日志对得上，便于顺着一条线追到底。

        写失败由调用方（`admin_service.record_audit`）记警告、不抛：审计是**旁路**，
        一次写不动不该让管理员的删除操作整笔失败——但也不能静默吞掉，
        否则表空了还以为没人操作过。
        """
        self.session.add(
            AdminAuditLog(
                actor_id=actor_id,
                actor_name=actor_name,
                action=action,
                target=target,
                detail=detail,
                request_id=request_id,
                ts=utc_now_text(),
            )
        )

    def list_recent(self, limit: int = 100) -> list[AdminAuditLog]:
        """最近的操作，倒序。上限由 `_AUDIT_MAX_ROWS` 兜住。"""
        safe_limit = max(1, min(int(limit), _AUDIT_MAX_ROWS))
        return list(self.session.execute(select(AdminAuditLog).order_by(AdminAuditLog.id.desc()).limit(safe_limit)).scalars().all())
