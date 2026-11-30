/**
 * 前后端线协议编解码唯一落点（票 #110）。
 *
 * 统一收拢从前散在 `api.ts` / `documentService.ts` / `solutionService.ts` /
 * `stores/solutions.ts` / `utils/workflow.ts` 的全部形状转换：
 * - `toBackendKind`：前端连字符 → 后端下划线（`api-docs` → `api_docs`）；
 * - `parsePendingItems`：快照与文档接口共用的待确认清单清洗；
 * - `SolutionStatePayload` 双向转换：`toStatePayload` / `normalizeStatePayload` / `fromStatePayload`；
 * - SSE 载荷与任务摘要解析：`parseSnapshotEvent` / `parseStageEvent` / `toJobStatus` / `describeJobError`。
 */

import { normalizeImportance } from '@/utils/pendingItems'
import { normalizeRunSummary } from '@/utils/runSummary'
import { fromBackendKind } from '@/utils/workflow'
import type {
  ChatStage,
  ClarificationAsk,
  DocKind,
  DocumentKind,
  JobSnapshot,
  JobState,
  PendingItem,
  RunSummary,
  SessionDataV2,
  SolutionStatePayload,
  StreamChunk,
  StreamDocumentPart,
  StreamStageChunk,
  StreamStageEvent,
  ToolCallRef,
  ViewState,
} from '@/types'

/** 后端 `kind` 用下划线，前端 `DocKind` / `DocumentKind` 用连字符——全仓唯一转换点 */
export function toBackendKind(kind: DocKind | DocumentKind): string {
  return kind.replace(/-/g, '_')
}

/** 从未知对象中安全取字符串字段 */
export function readString(data: Record<string, unknown>, key: string): string {
  const value = data[key]
  return typeof value === 'string' ? value : ''
}

/** 从未知对象中安全取有限数字字段（缺失或非数字返回 0） */
export function readNumber(data: Record<string, unknown>, key: string): number {
  const value = data[key]
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

/** 从未知对象中安全取字符串数组（过滤非字符串项） */
export function readStringArray(data: Record<string, unknown>, key: string): string[] {
  const value = data[key]
  if (!Array.isArray(value)) return []
  return value.filter((item): item is string => typeof item === 'string')
}

/** 从未知对象中安全取对象数组（丢弃 null 与原始值） */
export function readObjectArray(
  data: Record<string, unknown>,
  key: string,
): Record<string, unknown>[] {
  const value = data[key]
  if (!Array.isArray(value)) return []
  return value.filter(
    (item): item is Record<string, unknown> => typeof item === 'object' && item !== null,
  )
}

/**
 * 把后端返回的待确认清单数组收敛成前端 `PendingItem[]`（快照与文档接口唯一共用实现）。
 *
 * 逐条校验「有 id、question 且 importance 合法」；脏数据丢弃，不拖垮整份文档或快照。
 */
export function parsePendingItems(rawList: unknown): PendingItem[] {
  if (!Array.isArray(rawList)) return []
  const items: PendingItem[] = []
  for (const entry of rawList) {
    if (typeof entry !== 'object' || entry === null) continue
    const raw = entry as Record<string, unknown>
    const id = raw.id
    const question = raw.question
    if (typeof id !== 'string' || typeof question !== 'string') continue
    const importance = normalizeImportance(raw.importance)
    if (importance === null) continue
    items.push({
      id,
      question,
      sections: readStringArray(raw, 'sections'),
      decider: typeof raw.decider === 'string' ? raw.decider : '',
      importance,
    })
  }
  return items
}

/** 把 `done` 事件里的 `tool_calls` 归一成 `ToolCallRef[]` */
export function parseToolCalls(data: Record<string, unknown>): ToolCallRef[] {
  return readObjectArray(data, 'tool_calls').flatMap((item) => {
    const id = item.id
    const name = item.name
    if (typeof id !== 'string' || !id) return []
    if (typeof name !== 'string' || !name) return []
    const args = item.args
    return [
      {
        id,
        name,
        args:
          typeof args === 'object' && args !== null && !Array.isArray(args)
            ? (args as Record<string, unknown>)
            : {},
      },
    ]
  })
}

/** 把 `done` 事件里的 `clarification_asks` 归一成 `ClarificationAsk[]` */
export function parseClarificationAsks(data: Record<string, unknown>): ClarificationAsk[] {
  return readObjectArray(data, 'clarification_asks').flatMap((item) => {
    const question = item.question
    if (typeof question !== 'string' || !question.trim()) return []

    const options = readObjectArray(item, 'options').flatMap((option, position) => {
      const text = option.text
      if (typeof text !== 'string' || !text.trim()) return []
      const label =
        typeof option.label === 'string' && option.label
          ? option.label
          : String.fromCharCode(65 + position)
      return [{ label, text }]
    })
    if (options.length < 2) return []

    const toolCallId = typeof item.tool_call_id === 'string' ? item.tool_call_id : ''

    return [
      {
        id: typeof item.id === 'string' && item.id ? item.id : `ask-${question.slice(0, 8)}`,
        question,
        background: readString(item, 'background'),
        multiple: item.multiple === true,
        options,
        ...(toolCallId ? { tool_call_id: toolCallId } : {}),
      },
    ]
  })
}

/** 把 `stage` 事件的 `data` 归一成 `StreamStageEvent` */
export function parseStageEvent(data: Record<string, unknown>): StreamStageEvent {
  const rawIssues = data.issues
  const issues = Array.isArray(rawIssues)
    ? rawIssues
        .filter((item): item is Record<string, unknown> => typeof item === 'object' && item !== null)
        .map((item) => ({
          severity: readString(item, 'severity'),
          detail: readString(item, 'detail'),
        }))
    : []

  return {
    stage: readString(data, 'stage'),
    note: readString(data, 'note'),
    issues,
    continuation: readNumber(data, 'continuation'),
  }
}

/** 把 `stage_chunk` 事件归一成 `StreamStageChunk` */
export function parseStageChunkEvent(
  content: string,
  data: Record<string, unknown>,
): StreamStageChunk {
  return {
    stage: readString(data, 'stage'),
    text: content,
  }
}

/** 把 `chunk` 事件归一成 `StreamChunk` */
export function parseChunkEvent(content: string): StreamChunk {
  return { text: content }
}

/** 把 `part` 事件的 `data` 归一成 `StreamDocumentPart` */
export function parsePartEvent(data: Record<string, unknown>): StreamDocumentPart {
  return {
    text: readString(data, 'text'),
    replace: data.replace === true,
  }
}

/** 把任务流 `snapshot` 事件的 `data` 归一成 `JobSnapshot` */
export function parseSnapshotEvent(data: Record<string, unknown>): JobSnapshot {
  const rawSolutionId = data.solution_id
  return {
    jobId: readNumber(data, 'job_id'),
    kind: readString(data, 'kind'),
    docKind: fromBackendKind(data.doc_kind),
    status: readString(data, 'status') as JobState,
    phase: readString(data, 'phase'),
    finalizedText: readString(data, 'finalized_text'),
    liveBuffer: readString(data, 'live_buffer'),
    stageText: readString(data, 'stage_text'),
    solutionId: typeof rawSolutionId === 'number' ? rawSolutionId : null,
    errorCode: readString(data, 'error_code'),
    errorMessage: readString(data, 'error_message'),
    pendingItems: parsePendingItems(data.pending_items),
    partial: data.partial === true,
    elapsedMs: readNumber(data, 'elapsed_ms'),
    retryAt: readString(data, 'next_run_at') || null,
  }
}

/** 任务状态摘要（列表 / 查询共用；不含正文） */
export interface JobStatusSummary {
  id: number
  kind: string
  docKind: DocumentKind | null
  chatStage: ChatStage | null
  status: JobState
  phase: string
  solutionId: number | null
  errorCode: string
  errorMessage: string
  createdAt: string
  updatedAt: string
  usage: RunSummary | null
}

/** 把后端任务状态响应归一成前端结构 */
export function toJobStatus(data: unknown): JobStatusSummary {
  const raw = (data ?? {}) as Record<string, unknown>
  const rawUsage = raw.usage
  return {
    id: typeof raw.id === 'number' ? raw.id : 0,
    kind: typeof raw.kind === 'string' ? raw.kind : '',
    docKind: fromBackendKind(raw.doc_kind),
    chatStage:
      typeof raw.chat_stage === 'string' && raw.chat_stage ? (raw.chat_stage as ChatStage) : null,
    status: (typeof raw.status === 'string' ? raw.status : '') as JobState,
    phase: typeof raw.phase === 'string' ? raw.phase : '',
    solutionId: typeof raw.solution_id === 'number' ? raw.solution_id : null,
    errorCode: typeof raw.error_code === 'string' ? raw.error_code : '',
    errorMessage: typeof raw.error_message === 'string' ? raw.error_message : '',
    createdAt: typeof raw.created_at === 'string' ? raw.created_at : '',
    updatedAt: typeof raw.updated_at === 'string' ? raw.updated_at : '',
    usage:
      typeof rawUsage === 'object' && rawUsage !== null ? normalizeRunSummary(rawUsage) : null,
  }
}

/**
 * 把「任务创建失败」的后端响应翻译成可直接展示的中文提示（适用于全部 9 种任务类型）。
 */
export function describeJobError(error: unknown): string {
  const response = (error as { response?: { status?: number; data?: { detail?: unknown } } })
    ?.response
  const detail = response?.data?.detail

  if (typeof detail === 'string' && detail.trim()) return detail

  if (Array.isArray(detail) && detail.length) {
    return detail
      .map((item) => {
        const entry = item as { loc?: unknown[]; msg?: string }
        const path = Array.isArray(entry.loc)
          ? entry.loc.filter((part) => part !== 'body').join('.')
          : ''
        return path ? `${path}：${entry.msg ?? '不合法'}` : (entry.msg ?? '不合法')
      })
      .join('；')
  }

  if (response?.status === 401) return '登录已过期，请重新登录'
  if (typeof response?.status === 'number') return `发起任务失败（HTTP ${response.status}）`
  return '连不上后端服务，请确认它已经启动'
}

// ---------------------------------------------------------------------------
// 方案状态载荷（SolutionStatePayload ↔ SessionDataV2）唯一双向编解码
// ---------------------------------------------------------------------------

/** 把后端返回的任意 `state` 字段收敛成完整的 `SolutionStatePayload` */
export function normalizeStatePayload(value: unknown): SolutionStatePayload {
  const raw = (value ?? {}) as Partial<SolutionStatePayload>
  const summary = raw.summary
  return {
    view_state: typeof raw.view_state === 'string' ? raw.view_state : '',
    entry_mode: typeof raw.entry_mode === 'string' ? raw.entry_mode : '',
    chat_tab: typeof raw.chat_tab === 'string' ? raw.chat_tab : '',
    summary:
      summary && typeof summary === 'object' && !Array.isArray(summary)
        ? (summary as SolutionStatePayload['summary'])
        : null,
    quick_product_name: typeof raw.quick_product_name === 'string' ? raw.quick_product_name : '',
    quick_requirements: typeof raw.quick_requirements === 'string' ? raw.quick_requirements : '',
    draft_prd_text: typeof raw.draft_prd_text === 'string' ? raw.draft_prd_text : '',
    paste_prd_text: typeof raw.paste_prd_text === 'string' ? raw.paste_prd_text : '',
    paste_api_docs_text:
      typeof raw.paste_api_docs_text === 'string' ? raw.paste_api_docs_text : '',
    active_job_id: typeof raw.active_job_id === 'number' ? raw.active_job_id : null,
    active_job_kind: typeof raw.active_job_kind === 'string' ? raw.active_job_kind : '',
    active_job_doc_kind:
      typeof raw.active_job_doc_kind === 'string' ? raw.active_job_doc_kind : '',
  }
}

/** 前端会话快照 → 后端提交形状（camelCase → snake_case） */
export function toStatePayload(session: SessionDataV2): SolutionStatePayload {
  return {
    view_state: session.viewState,
    entry_mode: session.entryMode ?? '',
    chat_tab: session.chatTab,
    summary: session.summary,
    quick_product_name: session.quickInput.productName,
    quick_requirements: session.quickInput.requirements,
    draft_prd_text: session.debugPrdText,
    paste_prd_text: session.pastePairInput.prd,
    paste_api_docs_text: session.pastePairInput.apiDocs,
    active_job_id: session.activeJobId,
    active_job_kind: session.activeJobKind ?? '',
    active_job_doc_kind: session.activeJobDocKind ?? '',
  }
}

/** 后端结构化状态载荷 → 前端会话快照原始形状（后续由 `normalizeSessionSnapshot` 校验降级） */
export function fromStatePayload(state: SolutionStatePayload | null | undefined): SessionDataV2 {
  const raw = state ?? ({} as Partial<SolutionStatePayload>)
  return {
    viewState: (raw.view_state || 'entry') as ViewState,
    entryMode: (raw.entry_mode || null) as SessionDataV2['entryMode'],
    chatTab: (raw.chat_tab || 'requirement') as ChatStage,
    summary: raw.summary ?? null,
    quickInput: {
      productName: raw.quick_product_name ?? '',
      requirements: raw.quick_requirements ?? '',
    },
    debugPrdText: raw.draft_prd_text ?? '',
    pastePairInput: {
      prd: raw.paste_prd_text ?? '',
      apiDocs: raw.paste_api_docs_text ?? '',
    },
    activeJobId: raw.active_job_id ?? null,
    activeJobKind: raw.active_job_kind ? (raw.active_job_kind as DocKind) : null,
    activeJobDocKind: raw.active_job_doc_kind
      ? (raw.active_job_doc_kind as DocumentKind)
      : null,
    activeChatStage: null,
  }
}
