/**
 * 内部 HTTP + SSE 传输基座（票 #110）。
 *
 * 下沉到所有业务服务之下，彻底切断 `api.ts ↔ authService / solutionService / documentService`
 * 的循环与重复：
 * - 单一 axios 实例（`withCredentials: true` + 统一 401 拦截）；
 * - 单一 `onUnauthorized` 监听注册；
 * - 单一 `extractBackendMessage` 错误文案提取；
 * - 单一 `readStreamRequest` SSE 分帧与事件分发。
 */

import axios from 'axios'

import {
  parseChunkEvent,
  parseClarificationAsks,
  parsePartEvent,
  parseSnapshotEvent,
  parseStageChunkEvent,
  parseStageEvent,
  parseToolCalls,
  readString,
} from '@/services/codec'
import {
  ApiError,
  BACKEND_ERROR_CODES,
  UnauthorizedError,
  toErrorCode,
  type BackendErrorCode,
} from '@/services/errors'
import { parseReview } from '@/utils/review'
import { normalizeRunSummary } from '@/utils/runSummary'
import type {
  ClarificationAsk,
  JobSnapshot,
  ReviewConclusion,
  RunSummary,
  StreamChunk,
  StreamDocumentPart,
  StreamStageChunk,
  StreamStageEvent,
  ToolCallRef,
} from '@/types'

/**
 * 全局 axios 实例。
 * 请求走 Vite 的 /api 代理转发到后端，保持同源且显式携带 HttpOnly Cookie。
 */
export const http = axios.create({
  baseURL: '/',
  timeout: 30_000,
  withCredentials: true,
  headers: {
    'Content-Type': 'application/json',
  },
})

/** 认证接口前缀：它们返回 401 是正常业务结果，不触发全局登录弹窗 */
const AUTH_PREFIX = '/api/auth'

/** 收到 401 时的全局回调（由 AppV2 注册） */
let unauthorizedListener: ((message: string) => void) | null = null

/** 注册「接口返回 401」的处理函数 */
export function onUnauthorized(listener: (message: string) => void): void {
  unauthorizedListener = listener
}

function isAuthEndpoint(url: string | undefined): boolean {
  return typeof url === 'string' && url.startsWith(AUTH_PREFIX)
}

/**
 * 从后端 axios 错误响应中提取可直接展示给用户的中文说明（全仓唯一实现）。
 *
 * - 字符串 `detail` 原样透传；
 * - 数组 `detail`（FastAPI 422）统一折成校验提示文案；
 * - 其余情形回落到调用方给定的 `fallback`。
 */
export function extractBackendMessage(
  error: unknown,
  fallback: string,
  validationFallback = '提交的内容不符合要求，请检查后重试',
): string {
  if (!axios.isAxiosError(error)) return fallback

  const data: unknown = error.response?.data
  if (!data || typeof data !== 'object' || !('detail' in data)) return fallback

  const detail = (data as { detail: unknown }).detail
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) return validationFallback
  return fallback
}

http.interceptors.response.use(
  (response) => response,
  (error) => {
    if (!axios.isAxiosError(error) || error.response?.status !== 401) {
      return Promise.reject(error)
    }

    const message = extractBackendMessage(error, '请先登录后再使用该功能')
    if (!isAuthEndpoint(error.config?.url)) {
      unauthorizedListener?.(message)
      return Promise.reject(new UnauthorizedError(message))
    }
    return Promise.reject(error)
  },
)

// ============================================================================
// SSE 流式传输
// ============================================================================

/** 后端推送的 SSE 事件，与 `backend/core/contracts.py` 的 `StreamEvent` 一一对应 */
export interface StreamEventPayload {
  type:
    | 'status'
    | 'chunk'
    | 'part'
    | 'stage'
    | 'done'
    | 'error'
    | 'tool_call'
    | 'document'
    | 'snapshot'
    | 'run_summary'
    | 'review'
    | 'stage_chunk'
  content: string
  data: Record<string, unknown>
  code?: BackendErrorCode
  eventId?: number
}

/** 流式回复过程中可注册的回调 */
export interface StreamHandlers {
  onStatus?: (text: string) => void
  onChunk?: (chunk: StreamChunk) => void
  onPart?: (part: StreamDocumentPart) => void
  onStage?: (event: StreamStageEvent) => void
  onStageChunk?: (chunk: StreamStageChunk) => void
  onSnapshot?: (snapshot: JobSnapshot) => void
  onRunSummary?: (summary: RunSummary) => void
  onReview?: (review: ReviewConclusion) => void
  onCursor?: (cursor: number) => void
}

/** 一次流式请求的结果 */
export interface StreamResult {
  conversationId: string
  reply: string
  asks: ClarificationAsk[]
  toolCallId?: string
  toolCalls?: ToolCallRef[]
}

const SSE_DONE = '[DONE]'

/** 解析单个 SSE 事件块 */
export function parseSseBlock(block: string): StreamEventPayload | null {
  const dataLines: string[] = []
  let eventName = ''
  let eventId: number | undefined

  for (const rawLine of block.split('\n')) {
    const line = rawLine.trimEnd()
    if (line.startsWith('event:')) {
      eventName = line.slice('event:'.length).trim()
    } else if (line.startsWith('id:')) {
      const raw = line.slice('id:'.length).trim()
      const parsed = Number(raw)
      if (raw && Number.isInteger(parsed) && parsed >= 0) eventId = parsed
    } else if (line.startsWith('data:')) {
      dataLines.push(line.slice('data:'.length).replace(/^ /, ''))
    }
  }

  if (!dataLines.length) return null

  const payload = dataLines.join('\n')
  if (payload === SSE_DONE) return null

  try {
    const parsed = JSON.parse(payload) as Partial<StreamEventPayload>
    const type = parsed.type ?? eventName
    if (!type) return null
    return {
      type: type as StreamEventPayload['type'],
      content: parsed.content ?? '',
      data: parsed.data ?? {},
      ...(typeof parsed.code === 'string' ? { code: toErrorCode(parsed.code) } : {}),
      ...(typeof eventId === 'number' ? { eventId } : {}),
    }
  } catch {
    return null
  }
}

/** 一次流式请求的描述 */
export interface StreamRequest {
  method: 'POST' | 'GET'
  path: string
  body?: unknown
  signal?: AbortSignal
}

/**
 * 执行一次 SSE 流式请求并消费事件流（POST 与 GET 共用同一解析管线）。
 */
export async function readStreamRequest(
  request: StreamRequest,
  handlers: StreamHandlers = {},
): Promise<StreamResult> {
  const hasBody = request.body !== undefined
  const response = await fetch(request.path, {
    method: request.method,
    credentials: 'same-origin',
    headers: {
      ...(hasBody ? { 'Content-Type': 'application/json' } : {}),
      Accept: 'text/event-stream',
    },
    ...(hasBody ? { body: JSON.stringify(request.body) } : {}),
    ...(request.signal ? { signal: request.signal } : {}),
  })

  if (response.status === 401) {
    unauthorizedListener?.('请先登录后再使用该功能')
    throw new UnauthorizedError()
  }
  if (!response.ok) {
    throw new Error(`请求失败（HTTP ${response.status}）`)
  }
  if (!response.body) {
    throw new Error('当前浏览器不支持流式响应')
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let conversationId = ''
  let reply = ''
  let asks: ClarificationAsk[] = []
  let toolCallId = ''
  let toolCalls: ToolCallRef[] = []
  let failure: ApiError | null = null

  function handleBlock(block: string): void {
    const event = parseSseBlock(block)
    if (!event) return

    if (typeof event.eventId === 'number') handlers.onCursor?.(event.eventId)

    switch (event.type) {
      case 'status':
        handlers.onStatus?.(event.content)
        conversationId = readString(event.data, 'conversation_id') || conversationId
        break
      case 'chunk':
        handlers.onChunk?.(parseChunkEvent(event.content))
        break
      case 'part':
        handlers.onPart?.(parsePartEvent(event.data))
        break
      case 'stage':
        handlers.onStage?.(parseStageEvent(event.data))
        break
      case 'stage_chunk':
        handlers.onStageChunk?.(parseStageChunkEvent(event.content, event.data))
        break
      case 'done':
        conversationId = readString(event.data, 'conversation_id') || conversationId
        reply = readString(event.data, 'reply') || reply
        asks = parseClarificationAsks(event.data)
        toolCallId = readString(event.data, 'tool_call_id')
        toolCalls = parseToolCalls(event.data)
        break
      case 'snapshot': {
        const snapshot = parseSnapshotEvent(event.data)
        if (!reply) reply = snapshot.finalizedText + snapshot.liveBuffer
        handlers.onSnapshot?.(snapshot)
        break
      }
      case 'run_summary': {
        const summary = normalizeRunSummary(event.data)
        if (summary) handlers.onRunSummary?.(summary)
        break
      }
      case 'review': {
        const review = parseReview(event.data)
        if (review) handlers.onReview?.(review)
        break
      }
      case 'error':
        failure = new ApiError(
          event.content || '生成失败',
          event.code ?? BACKEND_ERROR_CODES.INTERNAL_ERROR,
        )
        break
      default:
        break
    }
  }

  while (true) {
    const { done, value } = await reader.read()
    if (done) break

    buffer += decoder.decode(value, { stream: true })
    const blocks = buffer.split('\n\n')
    buffer = blocks.pop() ?? ''
    for (const block of blocks) handleBlock(block)
  }

  handleBlock(buffer)

  if (failure) throw failure

  return {
    conversationId,
    reply,
    asks,
    ...(toolCallId ? { toolCallId } : {}),
    ...(toolCalls.length ? { toolCalls } : {}),
  }
}

export { UnauthorizedError }
export default http
