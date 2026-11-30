"""新增 `chat_turns.archived_at` 与 `job_attempts.cached_input_tokens` 两列（票 #105 / ADR 0005）。

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-30

## 这条迁移做什么

1. `chat_turns.archived_at`（`VARCHAR(32) NOT NULL DEFAULT ''`）：
   整篇重新生成成功收尾时，把该文档对应的 `<doc>-clarify` 澄清线程标为已归档——
   对话页隐藏、用户重新开始澄清，但库里保留并继续进入后续撰写与审核的方案级共享前缀。
2. `job_attempts.cached_input_tokens`（`INTEGER NOT NULL DEFAULT 0`）：
   记录本轮执行命中服务端 KV / 前缀缓存的输入 token 数，与 `prompt_tokens` /
   `completion_tokens` 一起留在执行账本里供观测与管理端统计。

两列均为**加列**（非单向门），对存量行安全赋予缺省值（`''` / `0`）。
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: Union[str, Sequence[str], None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade：补齐澄清归档时间列与执行账本缓存命中列。"""
    op.add_column(
        "chat_turns",
        sa.Column(
            "archived_at",
            sa.String(length=32),
            nullable=False,
            server_default="",
        ),
    )
    op.add_column(
        "job_attempts",
        sa.Column(
            "cached_input_tokens",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    """Downgrade：删掉本次新增的两列。"""
    op.drop_column("job_attempts", "cached_input_tokens")
    op.drop_column("chat_turns", "archived_at")
