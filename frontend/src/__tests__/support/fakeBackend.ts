/**
 * 测试共享的有状态内存后端客户端（票 #110）。
 *
 * 通过 `installBackend(fake)` 接入生产真接缝 `services/backend.ts`：
 * - 全部方法默认带真实内存状态（方案 CRUD、文档手改与版本锁、版本链、对话轮次、任务创建/取消）；
 * - 全部方法都是 `vi.fn()` 间谍，既可断言调用记录，也可按用例定向覆写流式或故障行为；
 * - 错误类型一律使用生产真实的 `@/services/errors`，零手抄假错误类。
 */

import { vi, type Mock } from 'vitest'

import type { BackendClient } from '@/services/backend'
import type {
  CreateJobPayload,
  DocumentStreamResult,
  JobCreated,
  JobStatusSummary,
  StreamHandlers,
  StreamResult,
  SummarySyncResult,
} from '@/services/api'
import {
  DocumentsNotFoundError,
  DocumentVersionConflictError,
  SolutionNotFoundError,
} from '@/services/errors'
import { normalizeStatePayload } from '@/services/codec'
import type {
  AuthUser,
  ChatMessage,
  ChatStage,
  DocKind,
  DocumentKind,
  DocumentRecord,
  DocumentVersionDetail,
  DocumentVersionSummary,
  JobState,
  LoginPayload,
  RegisterPayload,
  RequirementsSummary,
  SolutionDetail,
  SolutionSavePayload,
  SolutionSummary,
} from '@/types'

/** 把对象的函数属性递归包成 Vitest `Mock` 类型，方便测试直接 `.mockImplementation` / `.mock.calls` */
type Spyify<T> = {
  [K in keyof T]: T[K] extends (...args: infer A) => infer R
    ? Mock<(...args: A) => R>
    : T[K] extends Record<string, unknown>
      ? Spyify<T[K]>
      : T[K]
}

export interface FakeBackendState {
  currentUser: AuthUser | null
  solutions: Map<number, SolutionDetail>
  turns: Map<number, ChatMessage[]>
  documents: Map<number, Map<DocumentKind, DocumentRecord>>
  versions: Map<string, DocumentVersionDetail[]>
  activeJobs: JobStatusSummary[]
  nextSolutionId: number
  nextJobId: number
  nextVersionId: number
  unauthorizedListener: ((message: string) => void) | null
}

export type FakeBackendClient = Spyify<BackendClient> & {
  state: FakeBackendState
  /** 模拟后端任意接口返回 401 时触发全局未登录监听 */
  triggerUnauthorized: (message?: string) => void
  /** 预置一条方案（摘要 + 状态） */
  seedSolution: (detail: SolutionDetail) => void
  /** 预置某方案的文档记录 */
  seedDocuments: (solutionId: number, records: DocumentRecord[]) => void
  /** 预置某方案的对话轮次 */
  seedTurns: (solutionId: number, messages: ChatMessage[]) => void
}

function versionKey(solutionId: number, kind: DocumentKind): string {
  return `${solutionId}:${kind}`
}

function nowIso(): string {
  return '2026-04-01T12:00:00Z'
}

export function createFakeBackend(options?: {
  user?: AuthUser | null
}): FakeBackendClient {
  const state: FakeBackendState = {
    currentUser: options && 'user' in options ? (options.user ?? null) : { id: 1, username: 'alice' },
    solutions: new Map(),
    turns: new Map(),
    documents: new Map(),
    versions: new Map(),
    activeJobs: [],
    nextSolutionId: 1,
    nextJobId: 1,
    nextVersionId: 1,
    unauthorizedListener: null,
  }

  function ensureSolutionDocs(solutionId: number): Map<DocumentKind, DocumentRecord> {
    let map = state.documents.get(solutionId)
    if (!map) {
      map = new Map()
      state.documents.set(solutionId, map)
    }
    return map
  }

  const client: FakeBackendClient = {
    state,
    triggerUnauthorized(message = '请先登录后再使用该功能') {
      state.unauthorizedListener?.(message)
    },
    seedSolution(detail: SolutionDetail) {
      state.solutions.set(detail.id, {
        ...detail,
        state: normalizeStatePayload(detail.state),
      })
      if (detail.id >= state.nextSolutionId) {
        state.nextSolutionId = detail.id + 1
      }
    },
    seedDocuments(solutionId: number, records: DocumentRecord[]) {
      const map = new Map<DocumentKind, DocumentRecord>()
      for (const rec of records) {
        map.set(rec.kind, { ...rec })
      }
      state.documents.set(solutionId, map)
    },
    seedTurns(solutionId: number, messages: ChatMessage[]) {
      state.turns.set(solutionId, [...messages])
    },

    onUnauthorized: vi.fn((listener: (message: string) => void) => {
      state.unauthorizedListener = listener
    }),

    auth: {
      login: vi.fn(async (payload: LoginPayload): Promise<AuthUser> => {
        const user: AuthUser = { id: 1, username: payload.username }
        state.currentUser = user
        return user
      }),
      register: vi.fn(async (payload: RegisterPayload): Promise<AuthUser> => {
        const user: AuthUser = { id: 1, username: payload.username }
        state.currentUser = user
        return user
      }),
      logout: vi.fn(async (): Promise<void> => {
        state.currentUser = null
      }),
      fetchCurrentUser: vi.fn(async (): Promise<AuthUser | null> => state.currentUser),
    },

    solutions: {
      list: vi.fn(async (): Promise<SolutionSummary[]> => {
        return [...state.solutions.values()].map(({ state: _state, ...summary }) => ({ ...summary }))
      }),
      get: vi.fn(async (id: number): Promise<SolutionDetail> => {
        const found = state.solutions.get(id)
        if (!found) throw new SolutionNotFoundError()
        return { ...found, state: normalizeStatePayload(found.state) }
      }),
      create: vi.fn(async (payload: SolutionSavePayload): Promise<SolutionSummary> => {
        const id = state.nextSolutionId++
        const ts = nowIso()
        const detail: SolutionDetail = {
          id,
          title: payload.title,
          mode: payload.mode,
          stage: payload.stage,
          created_at: ts,
          updated_at: ts,
          content_updated_at: ts,
          state: normalizeStatePayload(payload.state),
        }
        state.solutions.set(id, detail)
        const { state: _state, ...summary } = detail
        return summary
      }),
      update: vi.fn(
        async (id: number, payload: SolutionSavePayload): Promise<SolutionDetail | null> => {
          const existing = state.solutions.get(id)
          if (!existing) return null
          const ts = nowIso()
          const updated: SolutionDetail = {
            ...existing,
            title: payload.title,
            mode: payload.mode,
            stage: payload.stage,
            updated_at: ts,
            content_updated_at: payload.content_changed ? ts : existing.content_updated_at,
            state: normalizeStatePayload(payload.state),
          }
          state.solutions.set(id, updated)
          return { ...updated, state: normalizeStatePayload(updated.state) }
        },
      ),
      delete: vi.fn(async (id: number): Promise<void> => {
        state.solutions.delete(id)
        state.turns.delete(id)
        state.documents.delete(id)
      }),
      fetchTurns: vi.fn(async (id: number, stage?: ChatStage): Promise<ChatMessage[]> => {
        const list = state.turns.get(id) ?? []
        if (!stage) return [...list]
        return list.filter((m) => (m.stage ?? 'requirement') === stage)
      }),
      clearTurns: vi.fn(async (id: number, stage: ChatStage): Promise<void> => {
        const list = state.turns.get(id) ?? []
        state.turns.set(
          id,
          list.filter((m) => (m.stage ?? 'requirement') !== stage),
        )
      }),
    },

    documents: {
      list: vi.fn(async (solutionId: number): Promise<DocumentRecord[]> => {
        const map = state.documents.get(solutionId)
        if (!map) return []
        return [...map.values()].map((rec) => ({ ...rec }))
      }),
      fetchDeliveryZip: vi.fn(async (solutionId: number): Promise<Blob> => {
        if (!state.solutions.has(solutionId) && !state.documents.has(solutionId)) {
          throw new DocumentsNotFoundError()
        }
        return new Blob(['PK'], { type: 'application/zip' })
      }),
      save: vi.fn(
        async (
          solutionId: number,
          kind: DocumentKind,
          content: string,
          expectedVersionNo?: number,
        ): Promise<DocumentRecord> => {
          const docs = ensureSolutionDocs(solutionId)
          const existing = docs.get(kind)
          const currentVersionNo = existing?.versionNo ?? 0
          if (expectedVersionNo !== undefined && expectedVersionNo !== currentVersionNo) {
            throw new DocumentVersionConflictError()
          }
          const nextVersionNo = currentVersionNo === 0 ? 1 : currentVersionNo
          const record: DocumentRecord = {
            kind,
            content,
            runSummary: existing?.runSummary ?? null,
            pendingItems: existing?.pendingItems ?? [],
            review: existing?.review ?? null,
            reviewFailedAt: existing?.reviewFailedAt ?? null,
            versionNo: nextVersionNo,
            partial: existing?.partial ?? false,
            updatedAt: nowIso(),
            stale: existing?.stale ?? false,
            derivedFrom: existing?.derivedFrom ?? null,
          }
          docs.set(kind, record)
          return { ...record }
        },
      ),
      fetchVersions: vi.fn(
        async (solutionId: number, kind: DocumentKind): Promise<DocumentVersionSummary[]> => {
          const list = state.versions.get(versionKey(solutionId, kind)) ?? []
          return list.map((v) => ({
            versionId: v.versionId,
            versionNo: v.versionNo,
            source: v.source,
            note: v.note,
            contentSha: `sha-${v.versionId}`,
            contentLength: v.content.length,
            createdAt: v.createdAt,
            isCurrent: v.isCurrent,
            partial: v.partial,
          }))
        },
      ),
      fetchVersion: vi.fn(
        async (
          solutionId: number,
          kind: DocumentKind,
          versionId: number,
        ): Promise<DocumentVersionDetail> => {
          const list = state.versions.get(versionKey(solutionId, kind)) ?? []
          const found = list.find((v) => v.versionId === versionId)
          if (!found) throw new Error('版本不存在')
          return { ...found }
        },
      ),
      checkpoint: vi.fn(
        async (
          solutionId: number,
          kind: DocumentKind,
          content: string,
          note = '',
        ): Promise<DocumentRecord> => {
          const docs = ensureSolutionDocs(solutionId)
          const existing = docs.get(kind)
          const versionNo = (existing?.versionNo ?? 0) + 1
          const versionId = state.nextVersionId++
          const key = versionKey(solutionId, kind)
          const prev = (state.versions.get(key) ?? []).map((v) => ({ ...v, isCurrent: false }))
          const entry: DocumentVersionDetail = {
            versionId,
            versionNo,
            content,
            pendingItems: existing?.pendingItems ?? [],
            runSummary: existing?.runSummary ?? null,
            reviewFailedAt: null,
            source: 'checkpoint',
            note,
            partial: false,
            createdAt: nowIso(),
            updatedAt: nowIso(),
            isCurrent: true,
          }
          state.versions.set(key, [entry, ...prev])
          const record: DocumentRecord = {
            kind,
            content,
            runSummary: existing?.runSummary ?? null,
            pendingItems: existing?.pendingItems ?? [],
            review: existing?.review ?? null,
            reviewFailedAt: null,
            versionNo,
            partial: false,
            updatedAt: nowIso(),
            stale: false,
            derivedFrom: existing?.derivedFrom ?? null,
          }
          docs.set(kind, record)
          return { ...record }
        },
      ),
      restore: vi.fn(
        async (
          solutionId: number,
          kind: DocumentKind,
          versionId: number,
        ): Promise<DocumentRecord> => {
          const key = versionKey(solutionId, kind)
          const list = state.versions.get(key) ?? []
          const source = list.find((v) => v.versionId === versionId)
          if (!source) throw new Error('版本不存在')
          return client.documents.checkpoint(solutionId, kind, source.content, `恢复自 v${source.versionNo}`)
        },
      ),
      deleteVersion: vi.fn(
        async (solutionId: number, kind: DocumentKind, versionId: number): Promise<void> => {
          const key = versionKey(solutionId, kind)
          const list = state.versions.get(key) ?? []
          state.versions.set(
            key,
            list.filter((v) => v.versionId !== versionId),
          )
        },
      ),
    },

    jobs: {
      create: vi.fn(async (_payload: CreateJobPayload): Promise<JobCreated> => {
        const jobId = state.nextJobId++
        return { jobId, status: 'running' }
      }),
      get: vi.fn(async (jobId: number): Promise<JobStatusSummary> => {
        const found = state.activeJobs.find((j) => j.id === jobId)
        if (found) return { ...found }
        return {
          id: jobId,
          kind: 'prd',
          docKind: 'prd',
          chatStage: null,
          status: 'succeeded',
          phase: 'done',
          solutionId: null,
          errorCode: '',
          errorMessage: '',
          createdAt: nowIso(),
          updatedAt: nowIso(),
          usage: null,
        }
      }),
      listActive: vi.fn(
        async (filters: {
          solutionId?: number | null
          kind?: DocKind
          status?: JobState | string
        }): Promise<JobStatusSummary[]> => {
          return state.activeJobs.filter((job) => {
            if (filters.solutionId != null && job.solutionId !== filters.solutionId) return false
            if (filters.kind && job.kind !== filters.kind.replace(/-/g, '_')) return false
            return true
          })
        },
      ),
      readStream: vi.fn(
        async (
          _jobId: number,
          _handlers?: StreamHandlers,
          _signal?: AbortSignal,
          _cursor?: number,
        ): Promise<StreamResult> => ({
          conversationId: '',
          reply: '',
          asks: [],
        }),
      ),
      cancel: vi.fn(async (_jobId: number): Promise<boolean> => true),
    },

    conversation: {
      syncSummary: vi.fn(
        async (payload: {
          summary: RequirementsSummary
          history?: ChatMessage[]
        }): Promise<SummarySyncResult> => ({
          summary: payload.summary,
          changed: false,
        }),
      ),
      optimizeDocumentStream: vi.fn(
        async (
          _payload: { document: string; instruction: string },
          _handlers?: StreamHandlers,
        ): Promise<DocumentStreamResult> => ({
          conversationId: '',
          reply: '',
          asks: [],
        }),
      ),
    },
  }

  return client
}
