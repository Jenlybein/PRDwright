/**
 * 后端任务与非任务会话接口的 HTTP 适配器（票 #110 瘦身版）。
 *
 * 传输基座在 `services/http.ts`，线协议编解码在 `services/codec.ts`；
 * 业务层（store / composable）一律经 `services/backend.ts` 的 `backend()` 调用，
 * 本文件仅负责把调用映射到真实 HTTP/SSE 端点（供 `httpBackendClient` 与 HTTP 单测使用）。
 *
 * 旧直连对话流（`startConversationStream` / `continueConversationStream`）已随后端
 * `#109` 路由退役一并删除。
 */

import {
  describeJobError,
  toBackendKind,
  toJobStatus,
  type JobStatusSummary,
} from '@/services/codec'
import {
  http,
  onUnauthorized,
  readStreamRequest,
  UnauthorizedError,
  type StreamEventPayload,
  type StreamHandlers,
  type StreamResult,
} from '@/services/http'
import { parseReview } from '@/utils/review'
import type {
  ChatMessage,
  ChatStage,
  DocKind,
  DocumentKind,
  JobState,
  PendingItem,
  RequirementsSummary,
} from '@/types'

export {
  describeJobError,
  http,
  onUnauthorized,
  parseReview,
  UnauthorizedError,
  type JobStatusSummary,
  type StreamEventPayload,
  type StreamHandlers,
  type StreamResult,
}

// ============================================================================
// 结构化摘要回填与文档就地优化
// ============================================================================

/** 摘要回填响应：后端返回完整摘要（含未改动字段），Diff 由前端计算 */
export interface SummarySyncResult {
  summary: RequirementsSummary
  changed: boolean
}

/**
 * 从对话历史回填结构化需求摘要。
 * 对应后端 `POST /api/conversation/sync-summary-from-conversation`。
 */
export async function syncSummaryFromConversation(payload: {
  summary: RequirementsSummary
  history?: ChatMessage[]
}): Promise<SummarySyncResult> {
  const { data } = await http.post<SummarySyncResult>(
    '/api/conversation/sync-summary-from-conversation',
    {
      summary: payload.summary,
      history: (payload.history ?? []).map(({ role, content }) => ({ role, content })),
    },
  )
  return data
}

/** 流式优化文档结果 */
export type DocumentStreamResult = StreamResult

/**
 * 按用户指令优化文档，SSE 流式接收优化后的正文。
 * 对应后端 `POST /api/conversation/optimize-document-stream`。
 */
export function optimizeDocumentStream(
  payload: { document: string; instruction: string },
  handlers?: StreamHandlers,
): Promise<DocumentStreamResult> {
  return readStreamRequest(
    {
      method: 'POST',
      path: '/api/conversation/optimize-document-stream',
      body: {
        document: payload.document,
        instruction: payload.instruction,
      },
    },
    handlers,
  )
}

// ============================================================================
// 生成任务（jobs）：创建 / 查询 / 订阅 / 取消
// ============================================================================

/** 创建任务响应 */
export interface JobCreated {
  jobId: number
  status: JobState
}

/** `createJob` 入参：`kind` + 各类型各自的字段（上游正文一律由后端从方案读取） */
export interface CreateJobPayload {
  kind: DocKind
  solutionId?: number | null
  docKind?: DocumentKind
  document?: string
  instruction?: string
  expectedVersionNo?: number
  pendingItems?: PendingItem[]
  reviewEnabled?: boolean
  chatStage?: ChatStage
  chatMode?: 'start' | 'continue'
  formData?: Record<string, unknown> | null
  content?: string
  toolResult?: Record<string, unknown> | null
  profileKey?: string
}

/** 创建生成任务。对应后端 `POST /api/jobs`。 */
export async function createJob(payload: CreateJobPayload): Promise<JobCreated> {
  let data: { job_id?: number; status?: string }
  try {
    ;({ data } = await http.post<{ job_id: number; status: string }>('/api/jobs', {
      kind: toBackendKind(payload.kind),
      solution_id: payload.solutionId ?? null,
      doc_kind: payload.docKind ? toBackendKind(payload.docKind) : null,
      document: payload.document ?? '',
      instruction: payload.instruction ?? '',
      expected_version_no: payload.expectedVersionNo ?? null,
      pending_items: payload.pendingItems ?? [],
      review_enabled: payload.reviewEnabled ?? null,
      stage: payload.chatStage ?? '',
      chat_mode: payload.chatMode ?? 'continue',
      form_data: payload.formData ?? null,
      content: payload.content ?? '',
      tool_result: payload.toolResult ?? null,
      profile_key: payload.profileKey ?? '',
    }))
  } catch (error) {
    throw new Error(describeJobError(error))
  }
  return {
    jobId: typeof data?.job_id === 'number' ? data.job_id : 0,
    status: (typeof data?.status === 'string' ? data.status : 'pending') as JobState,
  }
}

/** 读取单个任务的状态摘要。对应后端 `GET /api/jobs/{id}`。 */
export async function fetchJob(jobId: number): Promise<JobStatusSummary> {
  const { data } = await http.get(`/api/jobs/${jobId}`)
  return toJobStatus(data)
}

/** 按条件查询任务列表。对应后端 `GET /api/jobs`。 */
export async function fetchActiveJobs(filters: {
  solutionId?: number | null
  kind?: DocKind
  status?: JobState | string
}): Promise<JobStatusSummary[]> {
  const params: Record<string, string | number> = {}
  if (filters.solutionId != null) params.solution_id = filters.solutionId
  if (filters.kind) params.kind = toBackendKind(filters.kind)
  if (filters.status) params.status = filters.status
  const { data } = await http.get<{ jobs?: unknown[] }>('/api/jobs', { params })
  const jobs = Array.isArray(data?.jobs) ? data.jobs : []
  return jobs.map(toJobStatus)
}

/** 订阅生成任务的事件流（SSE，GET）。对应后端 `GET /api/jobs/{id}/stream`。 */
export function readJobStream(
  jobId: number,
  handlers?: StreamHandlers,
  signal?: AbortSignal,
  cursor?: number,
): Promise<StreamResult> {
  const path =
    cursor === undefined
      ? `/api/jobs/${jobId}/stream`
      : `/api/jobs/${jobId}/stream?cursor=${cursor}`
  return readStreamRequest({ method: 'GET', path, signal }, handlers)
}

/** 停止一次任务。对应后端 `POST /api/jobs/{id}/cancel`。 */
export async function cancelJob(jobId: number): Promise<boolean> {
  const { data } = await http.post<{ ok: boolean; cancelled: boolean }>(
    `/api/jobs/${jobId}/cancel`,
  )
  return data?.cancelled === true
}

export default http
