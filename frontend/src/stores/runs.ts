/**
 * 在途任务运行控制器（票 #111 深模块）：本标签页唯一的运行态、订阅、计时器、游标与运行视图接管真源。
 *
 * 合并并取代此前的 `services/runSubscriptions.ts` 与 5 个分散的 `composables/useJob.ts` 实例，
 * 以及 `AppV2.vue` 里的运行视图接管/压制位/徽标/恢复挑单逻辑：
 * - `controllers` / `timers` / `cursors` 全部集中在本 store 内；
 * - `detach()` 原子中止全部连接 + 停全部计时器 + 清全部游标 + 清压制位 + 重置预览，
 *   彻底根治切方案 A→B→A 因局部游标未清导致重连跳过前半段正文的缺陷；
 * - 动作内懒取 `useSolutionsStore()` / `useWorkflowStore()`，避免 Pinia 初始化环依赖。
 */

import { computed, reactive, ref } from 'vue'
import { defineStore } from 'pinia'

import type {
  CreateJobPayload,
  JobStatusSummary,
  StreamHandlers,
  StreamResult,
} from '@/services/api'
import { backend } from '@/services/backend'
import { ApiError } from '@/services/errors'
import { useSolutionsStore } from '@/stores/solutions'
import { useWorkflowStore } from '@/stores/workflow'
import type {
  ChatStage,
  DocKind,
  DocPhase,
  DocumentKind,
  JobSnapshot,
  ReviewConclusion,
  RunSummary,
  ViewState,
} from '@/types'
import { runBadgeLabel } from '@/utils/jobState'
import {
  docKindOfGeneratingState,
  docKindOfState,
  fromBackendJobKind,
  isGeneratingPhase,
  JOB_ACTION_SPECS,
  jobDocumentKind,
  navigatesToRunView,
} from '@/utils/workflow'

/** 一次任务的预览态（正文 / 阶段 / 审核结论 / 错误），整体随运行态清理 */
export interface RunPreview {
  content: string
  docPhase: DocPhase
  stageText: string
  outlineText: string
  continuation: number
  review: ReviewConclusion | null
  error: string
}

/** 快照里的持久指针：刷新后据此重连 */
export interface RunPointer {
  jobId: number
  jobKind: DocKind
  docKind: DocumentKind | null
  chatStage?: ChatStage | null
}

/** 一支在途（或刚收尾）的任务 */
export interface ActiveRun extends RunPointer {
  solutionId: number | null
  status: 'running' | 'settled' | 'detached'
  startedAt: number
  elapsedMs: number
  summary: RunSummary | null
  snapshot: JobSnapshot | null
  cancelRequested: boolean
}

/** 运行视图的临时压制位（「查看当前版本」用） */
export interface RunViewSuppression {
  solutionId: number | null
  docKind: DocumentKind
  jobId: number
}

/** `start` 的输入：任务种类 + 各类型各自的字段（`solutionId` 由控制器自动补） */
export type JobStartInput = Omit<CreateJobPayload, 'kind' | 'solutionId'>

/** 一次任务订阅的结果 */
export interface JobResult {
  reply: string
  ok: boolean
  aborted: boolean
  errorCode?: string
  run: ActiveRun | null
}

interface ElapsedTimer {
  handle: ReturnType<typeof setInterval>
  baseMs: number
  anchorMs: number
}

function emptyPreview(): RunPreview {
  return {
    content: '',
    docPhase: 'idle',
    stageText: '',
    outlineText: '',
    continuation: 0,
    review: null,
    error: '',
  }
}

function targetDocKindOf(kind: DocKind, input: JobStartInput): DocumentKind | null {
  return jobDocumentKind(kind) ?? input.docKind ?? null
}

function isAbortError(caught: unknown): boolean {
  return (
    typeof caught === 'object' &&
    caught !== null &&
    (caught as { name?: unknown }).name === 'AbortError'
  )
}

/**
 * 从「本方案此刻在跑的任务」里挑出该归位的那一条文档任务（修复最优先，排除对话）。
 */
export function pickInFlightDocJob(jobs: JobStatusSummary[]): JobStatusSummary | null {
  const docJobs = jobs.filter((job) => job.kind !== 'chat')
  return docJobs.find((job) => fromBackendJobKind(job.kind) === 'review-fix') ?? docJobs[0] ?? null
}

export const useRunsStore = defineStore('runs', () => {
  /** 当前这一支运行态 */
  const activeRun = ref<ActiveRun | null>(null)

  /** 预览态：与运行态分开，收尾后正文还要继续显示 */
  const preview = reactive<RunPreview>(emptyPreview())

  /** 在途订阅数（`start` 与 `reconnect` 可能交叠，用计数防先结束的一路提前归零） */
  const pendingCalls = ref(0)
  /** 退订代次：`detach()`/`clear()` 递增并归零 `pendingCalls`，避免被退订的迟到流卡住新方案 */
  let detachGeneration = 0

  /** 最近一次任务失败原因；新一轮开始时清空 */
  const lastError = ref('')

  /** 「查看当前版本」压制位（临时阅读意图，不落库；`detach()` 原子清空） */
  const suppressedFor = ref<RunViewSuppression | null>(null)

  // ---- 控制器独占的连接 / 计时器 / 游标三张表（原分散在 runSubscriptions 与 5 个 useJob）----
  const controllers = new Map<number, AbortController>()
  const timers = new Map<number, ElapsedTimer>()
  const cursors = new Map<number, number>()

  // ---- 基础派生 ----
  const hasRunning = computed(() => activeRun.value?.status === 'running')
  const running = computed(() => pendingCalls.value > 0)
  const error = computed(() => lastError.value)
  const phase = computed(() => activeRun.value?.snapshot?.phase ?? '')
  const runSummary = computed<RunSummary | null>(() => activeRun.value?.summary ?? null)
  const snapshot = computed<JobSnapshot | null>(() => activeRun.value?.snapshot ?? null)
  const elapsedMs = computed(() => activeRun.value?.elapsedMs ?? 0)
  const retryAt = computed<string | null>(() => activeRun.value?.snapshot?.retryAt ?? null)

  const cancelling = computed(() => {
    const run = activeRun.value
    if (!run || run.status !== 'running') return false
    return run.cancelRequested || run.snapshot?.status === 'cancelling'
  })

  const pointer = computed<RunPointer | null>(() => {
    const run = activeRun.value
    if (!run || run.status !== 'running') return null
    return {
      jobId: run.jobId,
      jobKind: run.jobKind,
      docKind: run.docKind,
      chatStage: run.chatStage ?? null,
    }
  })

  // ---- 运行视图接管 / 徽标 / 禁用判据（原散在 AppV2.vue）----
  const isFixInFlight = computed(() => isRunningKind('review-fix'))

  const inFlightDocKind = computed<DocumentKind | null>(() => {
    const run = activeRun.value
    if (run === null || !hasRunning.value) return null
    if (!navigatesToRunView(run.jobKind)) return null
    return run.docKind
  })

  const isWaitingRetry = computed(() => hasRunning.value && retryAt.value !== null)

  const runViewStatusLabel = computed(() => {
    const run = activeRun.value
    const state = run?.snapshot?.status ?? 'running'
    const action = run ? JOB_ACTION_SPECS[run.jobKind].badgeAction : 'generate'
    return runBadgeLabel(state, action, {
      waitingRetry: isWaitingRetry.value,
      cancelling: cancelling.value,
    })
  })

  function isRunViewSuppressedFor(
    activeDocKind: DocumentKind | null,
    solutionId: number | null,
  ): boolean {
    const suppressed = suppressedFor.value
    if (suppressed === null || suppressed.solutionId !== solutionId) return false
    return suppressed.jobId === activeRun.value?.jobId && suppressed.docKind === activeDocKind
  }

  function suppressRunView(solutionId: number | null): DocumentKind | null {
    const kind = inFlightDocKind.value
    const run = activeRun.value
    if (kind === null || run === null) return null
    suppressedFor.value = { solutionId, docKind: kind, jobId: run.jobId }
    return kind
  }

  function clearRunViewSuppression(): void {
    suppressedFor.value = null
  }

  function isRunViewVisibleFor(viewState: ViewState, solutionId: number | null): boolean {
    if (isGeneratingPhase(viewState)) return true
    const activeDocKind = docKindOfState(viewState)
    const targetDocKind = activeDocKind ?? docKindOfGeneratingState(viewState)
    const inFlight = inFlightDocKind.value
    const inFlightHere = inFlight !== null && inFlight === targetDocKind
    return inFlightHere && !isRunViewSuppressedFor(activeDocKind, solutionId)
  }

  // ---- 身份判据 ----
  function holds(jobId: number): boolean {
    return activeRun.value?.jobId === jobId
  }

  function isRunningFor(kind: DocumentKind): boolean {
    const run = activeRun.value
    return run?.status === 'running' && run.docKind === kind
  }

  function isRunningForChat(stage: ChatStage): boolean {
    const run = activeRun.value
    return run?.status === 'running' && run.jobKind === 'chat' && run.chatStage === stage
  }

  function isRunningKind(jobKind: DocKind): boolean {
    const run = activeRun.value
    return run?.status === 'running' && run.jobKind === jobKind
  }

  // ---- 订阅表管理（原 services/runSubscriptions.ts）----
  function registerSubscription(jobId: number, controller: AbortController): void {
    const previous = controllers.get(jobId)
    if (previous && previous !== controller) previous.abort()
    controllers.set(jobId, controller)
  }

  function releaseSubscription(jobId: number, controller: AbortController): void {
    if (controllers.get(jobId) === controller) controllers.delete(jobId)
  }

  function isSubscribed(jobId: number): boolean {
    return controllers.has(jobId)
  }

  function detachSubscription(jobId: number): void {
    const controller = controllers.get(jobId)
    if (!controller) return
    controllers.delete(jobId)
    controller.abort()
  }

  function abortAllSubscriptions(): void {
    const pending = [...controllers.values()]
    controllers.clear()
    for (const controller of pending) controller.abort()
  }

  // ---- 已用时计时器 ----
  function stopTimer(jobId: number): void {
    const timer = timers.get(jobId)
    if (!timer) return
    clearInterval(timer.handle)
    timers.delete(jobId)
  }

  function stopAllTimers(): void {
    for (const timer of timers.values()) clearInterval(timer.handle)
    timers.clear()
  }

  function startTimer(jobId: number, baseMs = 0): void {
    stopTimer(jobId)
    const timer: ElapsedTimer = {
      handle: setInterval(() => {
        const live = timers.get(jobId)
        if (!live) return
        setElapsed(jobId, live.baseMs + (Date.now() - live.anchorMs))
      }, 1000),
      baseMs: Math.max(0, baseMs),
      anchorMs: Date.now(),
    }
    timers.set(jobId, timer)
    setElapsed(jobId, timer.baseMs)
  }

  function anchorTimer(jobId: number, serverMs: number): void {
    const timer = timers.get(jobId)
    if (!timer) {
      setElapsed(jobId, serverMs)
      return
    }
    timer.baseMs = Math.max(0, serverMs)
    timer.anchorMs = Date.now()
    setElapsed(jobId, timer.baseMs)
  }

  function settleTimer(jobId: number, totalMs?: number): void {
    stopTimer(jobId)
    if (typeof totalMs === 'number') setElapsed(jobId, totalMs)
  }

  // ---- 状态写入 ----
  function _activateRun(input: {
    jobId: number
    solutionId: number | null
    jobKind: DocKind
    docKind: DocumentKind | null
    chatStage?: ChatStage | null
  }): ActiveRun {
    activeRun.value = {
      jobId: input.jobId,
      solutionId: input.solutionId,
      jobKind: input.jobKind,
      docKind: input.docKind,
      chatStage: input.chatStage ?? null,
      status: 'running',
      startedAt: Date.now(),
      elapsedMs: 0,
      summary: null,
      snapshot: null,
      cancelRequested: false,
    }
    return activeRun.value
  }

  function begin(input: {
    jobId: number
    solutionId: number | null
    jobKind: DocKind
    docKind: DocumentKind | null
    chatStage?: ChatStage | null
  }): ActiveRun {
    return _activateRun(input)
  }

  function restore(pointerValue: RunPointer & { solutionId: number | null }): ActiveRun {
    return _activateRun(pointerValue)
  }

  function applySnapshot(jobId: number, snap: JobSnapshot): void {
    const run = activeRun.value
    if (!run || run.jobId !== jobId) return
    run.snapshot = snap
    if (snap.docKind) run.docKind = snap.docKind
  }

  function setElapsed(jobId: number, ms: number): void {
    const run = activeRun.value
    if (!run || run.jobId !== jobId) return
    run.elapsedMs = Math.max(0, ms)
  }

  function setSummary(jobId: number, summary: RunSummary | null): void {
    const run = activeRun.value
    if (!run || run.jobId !== jobId) return
    run.summary = summary
  }

  function requestCancel(jobId: number): boolean {
    const run = activeRun.value
    if (!run || run.jobId !== jobId || run.status !== 'running') return false
    run.cancelRequested = true
    return true
  }

  function settle(jobId: number): boolean {
    const run = activeRun.value
    if (!run || run.jobId !== jobId) return false
    run.status = 'settled'
    run.cancelRequested = false
    return true
  }

  function resume(jobId: number): boolean {
    const run = activeRun.value
    if (!run || run.jobId !== jobId) return false
    run.status = 'running'
    run.summary = null
    run.snapshot = null
    run.elapsedMs = 0
    run.startedAt = Date.now()
    run.cancelRequested = false
    return true
  }

  // ---- 流订阅编排（原 composables/useJob.ts）----
  function wrapHandlers(jobId: number, handlers: StreamHandlers): StreamHandlers {
    return {
      ...handlers,
      onCursor: (cursor) => {
        cursors.set(jobId, cursor)
        handlers.onCursor?.(cursor)
      },
      onSnapshot: (snap) => {
        applySnapshot(jobId, snap)
        anchorTimer(jobId, snap.elapsedMs)
        handlers.onSnapshot?.(snap)
      },
      onRunSummary: (summary) => {
        setSummary(jobId, summary)
        settleTimer(jobId, summary.durationMs)
        handlers.onRunSummary?.(summary)
      },
    }
  }

  async function subscribeWithResume(
    jobId: number,
    handlers: StreamHandlers,
    signal: AbortSignal,
  ): Promise<StreamResult> {
    const startCursor = cursors.get(jobId)
    for (let attempt = 0; ; attempt += 1) {
      const cursor = attempt === 0 ? startCursor : cursors.get(jobId)
      try {
        const result =
          cursor === undefined
            ? await backend().jobs.readStream(jobId, handlers, signal)
            : await backend().jobs.readStream(jobId, handlers, signal, cursor)
        cursors.delete(jobId)
        return result
      } catch (caught) {
        if (caught instanceof ApiError || isAbortError(caught)) throw caught
        const resumeCursor = cursors.get(jobId)
        if (attempt > 0 || resumeCursor === undefined || resumeCursor === startCursor) throw caught
      }
    }
  }

  function fail(caught: unknown): JobResult {
    if (isAbortError(caught)) {
      return { reply: '', ok: false, aborted: true, run: null }
    }
    lastError.value = caught instanceof Error ? caught.message : String(caught)
    const errorCode = caught instanceof ApiError ? caught.code : undefined
    return { reply: '', ok: false, aborted: false, errorCode, run: null }
  }

  /**
   * 发起任务：确保方案落库 → 创建后端任务 → 切生成态（若动作表指定）→ 登记运行态 →
   * 落盘任务指针 → 订阅事件流（断网按游标续读一次）。
   */
  async function start(
    kind: DocKind,
    input: JobStartInput,
    handlers: StreamHandlers,
  ): Promise<JobResult> {
    // 懒取 store，避免 Pinia 初始化环依赖
    const solutions = useSolutionsStore()
    const workflow = useWorkflowStore()
    const epoch = solutions.sessionEpoch
    const gen = detachGeneration

    pendingCalls.value += 1
    lastError.value = ''
    let run: ActiveRun | null = null

    try {
      await solutions.flushPendingSave()
      if (solutions.sessionEpoch !== epoch) {
        return { reply: '', ok: false, aborted: true, run: null }
      }

      const created = await backend().jobs.create({
        kind,
        solutionId: solutions.currentId,
        ...input,
      })
      if (solutions.sessionEpoch !== epoch) {
        return { reply: '', ok: false, aborted: true, run: null }
      }

      const target = JOB_ACTION_SPECS[kind].generatingState
      if (target) workflow.goTo(target)

      run = begin({
        jobId: created.jobId,
        solutionId: solutions.currentId,
        jobKind: kind,
        docKind: targetDocKindOf(kind, input),
        chatStage: input.chatStage ?? null,
      })

      await solutions.flushPendingSave()
      if (solutions.sessionEpoch !== epoch) {
        return { reply: '', ok: false, aborted: true, run }
      }

      const controller = new AbortController()
      registerSubscription(created.jobId, controller)
      startTimer(created.jobId)
      try {
        const result = await subscribeWithResume(
          created.jobId,
          wrapHandlers(created.jobId, handlers),
          controller.signal,
        )
        return { reply: result.reply, ok: true, aborted: false, run }
      } finally {
        releaseSubscription(created.jobId, controller)
        settleTimer(created.jobId)
      }
    } catch (caught) {
      if (solutions.sessionEpoch !== epoch) {
        return { reply: '', ok: false, aborted: true, run }
      }
      return { ...fail(caught), run }
    } finally {
      if (gen === detachGeneration) {
        pendingCalls.value = Math.max(0, pendingCalls.value - 1)
      }
      if (run) settle(run.jobId)
    }
  }

  /** 静默重连既有任务：先收 snapshot 补全正文，再接 live */
  async function reconnect(jobId: number, handlers: StreamHandlers): Promise<JobResult> {
    const solutions = useSolutionsStore()
    const epoch = solutions.sessionEpoch
    const gen = detachGeneration
    pendingCalls.value += 1
    lastError.value = ''
    const run = holds(jobId) ? activeRun.value : null

    try {
      if (run) resume(jobId)
      const controller = new AbortController()
      registerSubscription(jobId, controller)
      startTimer(jobId)
      try {
        const result = await subscribeWithResume(
          jobId,
          wrapHandlers(jobId, handlers),
          controller.signal,
        )
        return { reply: result.reply, ok: true, aborted: false, run }
      } finally {
        releaseSubscription(jobId, controller)
        settleTimer(jobId)
      }
    } catch (caught) {
      if (solutions.sessionEpoch !== epoch) {
        return { reply: '', ok: false, aborted: true, run }
      }
      return { ...fail(caught), run }
    } finally {
      if (gen === detachGeneration) {
        pendingCalls.value = Math.max(0, pendingCalls.value - 1)
      }
      settle(jobId)
    }
  }

  /** 停止后端任务（`POST /api/jobs/{id}/cancel`） */
  async function cancel(jobId: number): Promise<boolean> {
    try {
      return await backend().jobs.cancel(jobId)
    } catch (caught) {
      lastError.value = caught instanceof Error ? caught.message : String(caught)
      return false
    }
  }

  /**
   * 原子退订一切：中止全部连接 + 停全部计时器 + 清全部游标 + 清压制位 + 清身份与预览。
   * **不动后端任务**：切方案 / 开新方案 / 删方案时调用；切回原方案时从完整快照无游标重连。
   */
  function detach(): void {
    detachGeneration += 1
    pendingCalls.value = 0
    abortAllSubscriptions()
    stopAllTimers()
    cursors.clear()
    suppressedFor.value = null
    if (activeRun.value) activeRun.value.status = 'detached'
    activeRun.value = null
    resetPreview()
  }

  /** 清空身份、压制位、计时器、游标与预览（`workflow.reset()` 用） */
  function clear(): void {
    detachGeneration += 1
    pendingCalls.value = 0
    stopAllTimers()
    cursors.clear()
    suppressedFor.value = null
    activeRun.value = null
    resetPreview()
  }

  /** 只清预览（开新任务 / 重新接流前调用） */
  function resetPreview(): void {
    Object.assign(preview, emptyPreview())
  }

  /** 仅供测试：清空订阅表（不触发 abort） */
  function resetSubscriptionsForTests(): void {
    controllers.clear()
    stopAllTimers()
    cursors.clear()
  }

  return {
    // 状态与派生
    activeRun,
    preview,
    hasRunning,
    running,
    error,
    lastError,
    phase,
    runSummary,
    snapshot,
    elapsedMs,
    retryAt,
    cancelling,
    pointer,
    // 运行视图接管与徽标
    isFixInFlight,
    inFlightDocKind,
    isWaitingRetry,
    runViewStatusLabel,
    suppressedFor,
    isRunViewSuppressedFor,
    suppressRunView,
    clearRunViewSuppression,
    isRunViewVisibleFor,
    // 判据
    holds,
    isRunningFor,
    isRunningForChat,
    isRunningKind,
    // 订阅表
    registerSubscription,
    releaseSubscription,
    isSubscribed,
    detachSubscription,
    resetSubscriptionsForTests,
    // 状态动作
    begin,
    restore,
    applySnapshot,
    setElapsed,
    setSummary,
    settle,
    requestCancel,
    resume,
    // 生命周期控制器动作
    start,
    reconnect,
    cancel,
    detach,
    clear,
    resetPreview,
  }
})
