"""澄清对话线程契约守卫（`core/chat_kinds.py` ↔ `frontend/src/types/index.ts`）。

`core/chat_kinds.py` 的 docstring 早已约定由本文件盯住前后端线程标识集合一致，
避免新增或改名一条澄清线程时只改了一端、消息静默落错线程。
"""

from __future__ import annotations

import re
from pathlib import Path

from backend.core.chat_kinds import CHAT_STAGES

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FRONTEND_TYPES = _REPO_ROOT / "frontend" / "src" / "types" / "index.ts"

_CHAT_STAGE_TYPE_RE = re.compile(
    r"export\s+type\s+ChatStage\s*=\s*(?P<body>[^;\n]+)",
)
_CHAT_STAGES_ARRAY_RE = re.compile(
    r"export\s+const\s+CHAT_STAGES\b[^=]*=\s*\[(?P<body>.*?)\]",
    re.DOTALL,
)
_QUOTED_RE = re.compile(r"['\"]([a-z0-9-]+)['\"]")


def test_frontend_chat_stage_type_matches_backend() -> None:
    """前端 `ChatStage` 联合类型与后端 `CHAT_STAGES` 集合严格一致。"""
    source = _FRONTEND_TYPES.read_text(encoding="utf-8")
    match = _CHAT_STAGE_TYPE_RE.search(source)
    assert match is not None, f"在 {_FRONTEND_TYPES} 中未找到 export type ChatStage"
    frontend_stages = tuple(_QUOTED_RE.findall(match.group("body")))
    assert frontend_stages == CHAT_STAGES, (
        f"前端 ChatStage ({frontend_stages}) 与后端 CHAT_STAGES ({CHAT_STAGES}) 不一致"
    )


def test_frontend_chat_stages_array_order_matches_backend() -> None:
    """前端 `CHAT_STAGES` 数组顺序与后端一致（顺序即标签展示顺序）。"""
    source = _FRONTEND_TYPES.read_text(encoding="utf-8")
    match = _CHAT_STAGES_ARRAY_RE.search(source)
    assert match is not None, f"在 {_FRONTEND_TYPES} 中未找到 export const CHAT_STAGES"
    frontend_stages = tuple(_QUOTED_RE.findall(match.group("body")))
    assert frontend_stages == CHAT_STAGES, (
        f"前端 CHAT_STAGES ({frontend_stages}) 与后端 CHAT_STAGES ({CHAT_STAGES}) 不一致"
    )
