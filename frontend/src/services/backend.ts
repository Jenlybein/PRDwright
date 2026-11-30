/**
 * 后端客户端模块级真接缝（票 #110）。
 *
 * 所有 store / composable / AppV2 统一通过 `backend()` 访问后端，不再直接散引
 * `api` / `authService` / `solutionService` / `documentService`。
 *
 * - 生产环境默认装配 `httpBackendClient`（直连真实 HTTP/SSE 适配器）；
 * - 测试环境通过 `installBackend(fake)` 注入共享的内存有状态 `FakeBackendClient`，
 *   彻底消灭 28 处 `vi.mock` 与 10 份手抄假错误类。
 */

import * as api from '@/services/api'
import * as authService from '@/services/authService'
import * as documentService from '@/services/documentService'
import { onUnauthorized as registerHttpUnauthorized } from '@/services/http'
import * as solutionService from '@/services/solutionService'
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
import type {
  CreateJobPayload,
  DocumentStreamResult,
  JobCreated,
  JobStatusSummary,
  StreamHandlers,
  StreamResult,
  SummarySyncResult,
} from '@/services/api'

/** 用户端与后端交互的完整契约 */
export interface BackendClient {
  onUnauthorized: (listener: (message: string) => void) => void
  auth: {
    login: (payload: LoginPayload) => Promise<AuthUser>
    register: (payload: RegisterPayload) => Promise<AuthUser>
    logout: () => Promise<void>
    fetchCurrentUser: () => Promise<AuthUser | null>
  }
  solutions: {
    list: () => Promise<SolutionSummary[]>
    get: (id: number) => Promise<SolutionDetail>
    create: (payload: SolutionSavePayload) => Promise<SolutionSummary>
    update: (id: number, payload: SolutionSavePayload) => Promise<SolutionDetail | null>
    delete: (id: number) => Promise<void>
    fetchTurns: (id: number, stage?: ChatStage) => Promise<ChatMessage[]>
    clearTurns: (id: number, stage: ChatStage) => Promise<void>
  }
  documents: {
    list: (solutionId: number) => Promise<DocumentRecord[]>
    fetchDeliveryZip: (solutionId: number) => Promise<Blob>
    save: (
      solutionId: number,
      kind: DocumentKind,
      content: string,
      expectedVersionNo?: number,
    ) => Promise<DocumentRecord>
    fetchVersions: (solutionId: number, kind: DocumentKind) => Promise<DocumentVersionSummary[]>
    fetchVersion: (
      solutionId: number,
      kind: DocumentKind,
      versionId: number,
    ) => Promise<DocumentVersionDetail>
    checkpoint: (
      solutionId: number,
      kind: DocumentKind,
      content: string,
      note?: string,
    ) => Promise<DocumentRecord>
    restore: (solutionId: number, kind: DocumentKind, versionId: number) => Promise<DocumentRecord>
    deleteVersion: (solutionId: number, kind: DocumentKind, versionId: number) => Promise<void>
  }
  jobs: {
    create: (payload: CreateJobPayload) => Promise<JobCreated>
    get: (jobId: number) => Promise<JobStatusSummary>
    listActive: (filters: {
      solutionId?: number | null
      kind?: DocKind
      status?: JobState | string
    }) => Promise<JobStatusSummary[]>
    readStream: (
      jobId: number,
      handlers?: StreamHandlers,
      signal?: AbortSignal,
      cursor?: number,
    ) => Promise<StreamResult>
    cancel: (jobId: number) => Promise<boolean>
  }
  conversation: {
    syncSummary: (payload: {
      summary: RequirementsSummary
      history?: ChatMessage[]
    }) => Promise<SummarySyncResult>
    optimizeDocumentStream: (
      payload: { document: string; instruction: string },
      handlers?: StreamHandlers,
    ) => Promise<DocumentStreamResult>
  }
}

/** 生产环境的真实 HTTP/SSE 适配器实现 */
export const httpBackendClient: BackendClient = {
  onUnauthorized: registerHttpUnauthorized,
  auth: {
    login: authService.login,
    register: authService.register,
    logout: authService.logout,
    fetchCurrentUser: authService.fetchCurrentUser,
  },
  solutions: {
    list: solutionService.fetchSolutions,
    get: solutionService.fetchSolution,
    create: solutionService.createSolution,
    update: solutionService.updateSolution,
    delete: solutionService.deleteSolution,
    fetchTurns: solutionService.fetchTurns,
    clearTurns: solutionService.clearTurns,
  },
  documents: {
    list: documentService.fetchDocuments,
    fetchDeliveryZip: documentService.fetchDeliveryZip,
    save: documentService.saveDocument,
    fetchVersions: documentService.fetchVersions,
    fetchVersion: documentService.fetchVersion,
    checkpoint: documentService.checkpointDocument,
    restore: documentService.restoreVersion,
    deleteVersion: documentService.deleteVersion,
  },
  jobs: {
    create: api.createJob,
    get: api.fetchJob,
    listActive: api.fetchActiveJobs,
    readStream: api.readJobStream,
    cancel: api.cancelJob,
  },
  conversation: {
    syncSummary: api.syncSummaryFromConversation,
    optimizeDocumentStream: api.optimizeDocumentStream,
  },
}

let activeBackend: BackendClient = httpBackendClient

/** 获取当前生效的后端客户端 */
export function backend(): BackendClient {
  return activeBackend
}

/** 替换当前后端客户端（测试注入用），返回恢复到之前客户端的清理函数 */
export function installBackend(client: BackendClient): () => void {
  const previous = activeBackend
  activeBackend = client
  return () => {
    activeBackend = previous
  }
}

/** 恢复为默认生产 HTTP 客户端 */
export function resetBackend(): void {
  activeBackend = httpBackendClient
}
