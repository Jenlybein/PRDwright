"""会话与就地优化相关路由（票 #109 退役旧 `/start-stream` 与 `/continue-stream` 路由）。

本层只做参数解析与响应封装：
- `GET /api/conversation/questions`：统一经 `conversation_service.require_questions_config()` 读取问卷配置；
- `POST /api/conversation/sync-summary-from-conversation`：委托给 `summary_sync.sync_summary_from_conversation`；
- `POST /api/conversation/optimize-document-stream`：委托给 `document_service.get_service().optimize_document_stream`。

三份产物的生成与多轮澄清对话统一走任务通道（`POST /api/jobs` + `GET /api/jobs/{id}/stream`）。
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from backend.api import schemas
from backend.api.sse import (  # noqa: F401 - SSE_DONE/SSE_HEADERS/make_sse_generator 仅作再导出
    SSE_DONE,
    SSE_HEADERS,
    make_sse_generator,
    sse_response,
)
from backend.core.errors import AppError, ErrorCode
from backend.services import conversation_service, document_service, summary_sync

router = APIRouter(prefix="/api/conversation", tags=["conversation"])


@router.get("/questions", response_model=schemas.QuestionsConfig, summary="获取需求澄清问卷")
async def get_questions() -> schemas.QuestionsConfig:
    """读取问卷配置并返回，前端据此渲染表单（唯一读取点在 `conversation_service`）。"""
    return conversation_service.require_questions_config()


@router.post(
    "/sync-summary-from-conversation",
    response_model=schemas.SummarySyncResponse,
    summary="从对话历史回填结构化需求摘要",
)
async def sync_summary_from_conversation(
    payload: schemas.SummarySyncRequest,
) -> schemas.SummarySyncResponse:
    """从对话历史里抽取用户明确表达过的字段，回填成一份完整摘要。"""
    if not payload.summary:
        return schemas.SummarySyncResponse(summary={}, changed=False)

    history = [{"role": m.role, "content": m.content} for m in payload.history] or None
    try:
        updated = await summary_sync.sync_summary_from_conversation(
            summary=payload.summary,
            history=history,
        )
    except Exception as exc:  # noqa: BLE001 - 模型调用失败统一转成 502
        raise AppError(
            ErrorCode.LLM_UPSTREAM_ERROR,
            f"需求摘要回填失败：{exc}",
        ) from exc

    return schemas.SummarySyncResponse(summary=updated, changed=updated != payload.summary)


@router.post("/optimize-document-stream", summary="优化文档（SSE 流式返回）")
async def optimize_document_stream(
    payload: schemas.OptimizeDocumentStreamRequest,
) -> StreamingResponse:
    """按用户指令流式返回优化后的文档。"""
    events = document_service.get_service().optimize_document_stream(
        document=payload.document,
        instruction=payload.instruction,
    )
    return sse_response(events)
