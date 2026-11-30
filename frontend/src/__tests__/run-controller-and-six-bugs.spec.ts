import { flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useDocumentPipeline } from '@/composables/useDocumentPipeline'
import { installBackend } from '@/services/backend'
import { useDocumentsStore } from '@/stores/documents'
import { useRunsStore } from '@/stores/runs'
import { useSolutionsStore } from '@/stores/solutions'
import { useWorkflowStore } from '@/stores/workflow'
import type { JobSnapshot, RequirementsSummary } from '@/types'
import { createFakeBackend, type FakeBackendClient } from './support/fakeBackend'

let fake: FakeBackendClient
let restoreBackend: (() => void) | null = null

const SUMMARY: RequirementsSummary = {
  product_name: '测试系统',
  product_goal: '自动化需求沉淀',
  target_users: ['研发团队'],
  platform: '网页应用',
  mvp_features: [{ name: '需求澄清', description: '引导补充', user_value: '少返工' }],
}

function makeSnap(overrides: Partial<JobSnapshot> = {}): JobSnapshot {
  return {
    jobId: 12,
    kind: 'prd',
    docKind: 'prd',
    status: 'running',
    phase: 'writing',
    finalizedText: '',
    liveBuffer: '',
    stageText: '',
    solutionId: 1,
    errorCode: '',
    errorMessage: '',
    pendingItems: [],
    partial: false,
    elapsedMs: 0,
    retryAt: null,
    ...overrides,
  }
}

describe('T2 (#111): 运行控制器深模块与 6 处运行态缺陷回归', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    fake = createFakeBackend()
    restoreBackend = installBackend(fake)
  })

  afterEach(() => {
    useRunsStore().detach()
    restoreBackend?.()
    restoreBackend = null
  })

  it('Bug 1: 切方案 A→B→A 时 detach() 原子清游标，回到 A 重连不带旧 cursor（防正文截断）', async () => {
    const workflow = useWorkflowStore()
    const solutions = useSolutionsStore()
    const runs = useRunsStore()
    const pipeline = useDocumentPipeline({ onNotice: vi.fn() })

    workflow.chooseEntry('structured')
    workflow.summary = SUMMARY
    await solutions.flushPendingSave()

    fake.jobs.create.mockResolvedValue({ jobId: 12, status: 'running' })
    fake.jobs.readStream.mockImplementationOnce(async (_jobId, handlers, signal) => {
      handlers?.onCursor?.(7)
      handlers?.onChunk?.({ text: '# 前半段正文' })
      await new Promise<void>((_, reject) => {
        signal?.addEventListener('abort', () => {
          reject(new DOMException('aborted', 'AbortError'))
        })
      })
      return { conversationId: '', reply: '', asks: [] }
    })

    // 1. 方案 A 发起生成并收到游标 7
    const taskA = pipeline.generatePrd()
    await flushPromises()
    expect(runs.preview.content).toBe('# 前半段正文')

    // 2. 切到新方案 B（solutions.startNew() 会调 runs.detach()）
    await solutions.startNew()
    await taskA

    // 3. 切回方案 A 重连任务 12：必须以「新读者」无 cursor 重连，不得带着游标 7 跳过前半段
    fake.jobs.readStream.mockResolvedValueOnce({
      conversationId: '',
      reply: '# 前半段正文\n# 后半段正文',
      asks: [],
    })
    runs.restore({ jobId: 12, solutionId: 1, jobKind: 'prd', docKind: 'prd' })
    await pipeline.reconnectJob(12)

    expect(fake.jobs.readStream).toHaveBeenCalledTimes(2)
    // 第 2 次调用的第 4 个参数（cursor）必须为 undefined
    expect(fake.jobs.readStream.mock.calls[1]?.[3]).toBeUndefined()
  })

  it('Bug 2 (C-C1): 取消或被取代的重新审核绝不标记「审核失败」，只回审阅页并给中性提示', async () => {
    const workflow = useWorkflowStore()
    const documents = useDocumentsStore()
    const notices: string[] = []
    const pipeline = useDocumentPipeline({ onNotice: (msg) => notices.push(msg) })

    workflow.chooseEntry('structured')
    workflow.goTo('review-prd')
    documents.attach(1)
    documents.setLocal('prd', '# PRD 正文')

    for (const terminal of ['cancelled', 'superseded'] as const) {
      notices.length = 0
      fake.jobs.create.mockResolvedValueOnce({ jobId: terminal === 'cancelled' ? 21 : 22, status: 'running' })
      fake.jobs.readStream.mockImplementationOnce(async (jobId, handlers) => {
        handlers?.onSnapshot?.(
          makeSnap({ jobId, kind: 'review', docKind: 'prd', status: terminal }),
        )
        return { conversationId: '', reply: '', asks: [] }
      })

      await pipeline.rereview()
      expect(documents.reviewFailedAtOf('prd')).toBeNull()
      expect(workflow.viewState).toBe('review-prd')
      expect(notices.length).toBeGreaterThan(0)
    }
  })

  it('Bug 3: 5 处生成入口在已有任务在途时先拦重入、绝不提前跳到 generating-* 页', async () => {
    const workflow = useWorkflowStore()
    const documents = useDocumentsStore()
    const runs = useRunsStore()
    const pipeline = useDocumentPipeline({ onNotice: vi.fn() })

    // 模拟已有一支在途任务
    runs.begin({ jobId: 99, solutionId: 1, jobKind: 'prd', docKind: 'prd' })

    workflow.entryMode = 'structured'
    documents.setLocal('prd', '# PRD')
    documents.setLocal('api-docs', '# API')
    workflow.goTo('review-prd')
    await pipeline.handleGenerateApiDocs()
    expect(workflow.viewState).toBe('review-prd')

    workflow.goTo('review-api-docs')
    await pipeline.handleGeneratePrompts()
    expect(workflow.viewState).toBe('review-api-docs')

    workflow.entryMode = 'prompt-debug'
    workflow.debugPrdText = '# 贴入的 PRD'
    workflow.goTo('prompt-debug')
    await pipeline.handleGeneratePromptsFromDebugPrd()
    expect(workflow.viewState).toBe('prompt-debug')

    workflow.entryMode = 'prd-and-api-paste'
    workflow.pastePairInput = { prd: '# 贴入的 PRD', apiDocs: '' }
    workflow.goTo('prd-and-api-paste')
    await pipeline.handleGeneratePromptsFromPair()
    expect(workflow.viewState).toBe('prd-and-api-paste')

    workflow.entryMode = 'structured'
    workflow.summary = SUMMARY
    workflow.goTo('summary-diff')
    await pipeline.confirmSummaryDiff()
    expect(workflow.viewState).toBe('summary-diff')

    expect(fake.jobs.create).not.toHaveBeenCalled()
  })

  it('Bug 4: applyClarification 发起前必须清空上一轮残留预览与错误', async () => {
    const workflow = useWorkflowStore()
    const documents = useDocumentsStore()
    const runs = useRunsStore()
    const pipeline = useDocumentPipeline({ onNotice: vi.fn() })

    workflow.chooseEntry('structured')
    documents.setLocal('prd', '# 原 PRD')
    workflow.chatTab = 'prd-clarify'
    workflow.setTurns([{ role: 'user', content: '补充权限说明', stage: 'prd-clarify' }])
    workflow.goTo('chatting')

    // 预埋上一轮残留预览与错误
    runs.preview.content = '# 上一轮脏预览'
    runs.preview.error = '上一轮残留错误'

    let seenContentOnCreate = 'NOT_CALLED'
    let seenErrorOnCreate = 'NOT_CALLED'
    fake.jobs.create.mockImplementationOnce(async () => {
      seenContentOnCreate = runs.preview.content
      seenErrorOnCreate = runs.preview.error
      return { jobId: 30, status: 'running' }
    })
    fake.jobs.readStream.mockResolvedValueOnce({
      conversationId: '',
      reply: '# 改写后的 PRD',
      asks: [],
    })

    await pipeline.applyClarification()
    expect(seenContentOnCreate).toBe('')
    expect(seenErrorOnCreate).toBe('')
  })

  it('Bug 5: 三份产物整篇生成初始阶段统一为 outlining', async () => {
    const workflow = useWorkflowStore()
    const documents = useDocumentsStore()
    const runs = useRunsStore()
    const pipeline = useDocumentPipeline({ onNotice: vi.fn() })

    workflow.chooseEntry('structured')
    workflow.summary = SUMMARY
    documents.setLocal('prd', '# PRD')
    documents.setLocal('api-docs', '# API')

    const seenPhases: Record<string, string> = {}
    fake.jobs.create.mockImplementation(async (payload) => {
      seenPhases[payload.kind] = runs.preview.docPhase
      return { jobId: Math.floor(Math.random() * 1000) + 40, status: 'running' }
    })
    fake.jobs.readStream.mockResolvedValue({
      conversationId: '',
      reply: '# 产出正文',
      asks: [],
    })

    await pipeline.handleGenerateApiDocs()
    await pipeline.handleGeneratePrompts()

    expect(seenPhases['api-docs']).toBe('outlining')
    expect(seenPhases.prompts).toBe('outlining')
  })

  it('Bug 6: 离屏失败统一给提示、整篇生成收尾 refreshTurns 同步归档，且 runs 删 3 处死符号', async () => {
    const workflow = useWorkflowStore()
    const solutions = useSolutionsStore()
    const documents = useDocumentsStore()
    const runs = useRunsStore()
    const notices: string[] = []
    const pipeline = useDocumentPipeline({ onNotice: (msg) => notices.push(msg) })

    // 1. runs 不再保留 3 个死符号
    expect('isRunning' in runs).toBe(false)
    expect('runOf' in runs).toBe(false)
    expect('refineDocKind' in runs).toBe(false)

    // 2. 离屏失败（生成接口文档中途切回 PRD 页，随后失败）必须弹失败提示
    workflow.chooseEntry('structured')
    workflow.summary = SUMMARY
    await solutions.flushPendingSave()
    documents.setLocal('prd', '# PRD')

    fake.jobs.create.mockResolvedValueOnce({ jobId: 51, status: 'running' })
    fake.jobs.readStream.mockImplementationOnce(async () => {
      workflow.goTo('review-prd')
      throw new Error('模型上游超时')
    })

    await pipeline.handleGenerateApiDocs()
    expect(notices.some((msg) => msg.includes('接口文档生成失败') && msg.includes('模型上游超时'))).toBe(true)

    // 3. 整篇生成成功后同步调用 refreshTurns() 与后端澄清归档对齐
    fake.solutions.fetchTurns.mockClear()
    fake.jobs.create.mockResolvedValueOnce({ jobId: 52, status: 'running' })
    fake.jobs.readStream.mockResolvedValueOnce({
      conversationId: '',
      reply: '# 新版 PRD',
      asks: [],
    })
    await pipeline.generatePrd()
    await flushPromises()
    expect(fake.solutions.fetchTurns).toHaveBeenCalled()
  })

  it('Code Review 回归: 双击在 jobs.create 尚未返回时被 runs.running 拦截，不会发起两次请求', async () => {
    const workflow = useWorkflowStore()
    const solutions = useSolutionsStore()
    const documents = useDocumentsStore()
    const pipeline = useDocumentPipeline({ onNotice: vi.fn() })

    workflow.chooseEntry('structured')
    workflow.summary = SUMMARY
    await solutions.flushPendingSave()
    documents.setLocal('prd', '# PRD')
    workflow.goTo('review-prd')

    let resolveCreate!: (value: { jobId: number; status: 'running' }) => void
    fake.jobs.create.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveCreate = resolve
        }),
    )
    fake.jobs.readStream.mockResolvedValueOnce({
      conversationId: '',
      reply: '# API 文档',
      asks: [],
    })

    // 第一次点击：卡在 jobs.create 等待中，此时 runs.begin 尚未执行但 runs.running 必须为 true
    const first = pipeline.handleGenerateApiDocs()
    await flushPromises()
    // 第二次连点：必须被 isRunInFlight 拦截，不得发起第二次 jobs.create
    await pipeline.handleGenerateApiDocs()

    expect(fake.jobs.create).toHaveBeenCalledTimes(1)

    resolveCreate({ jobId: 61, status: 'running' })
    await first
  })

  it('Code Review 回归: jobs.create 等待期间切换方案，sessionEpoch 守卫立即中止并不挂载旧任务', async () => {
    const workflow = useWorkflowStore()
    const solutions = useSolutionsStore()
    const documents = useDocumentsStore()
    const runs = useRunsStore()
    const pipeline = useDocumentPipeline({ onNotice: vi.fn() })

    workflow.chooseEntry('structured')
    workflow.summary = SUMMARY
    await solutions.flushPendingSave()
    documents.setLocal('prd', '# PRD')
    workflow.goTo('review-prd')

    let resolveCreate!: (value: { jobId: number; status: 'running' }) => void
    fake.jobs.create.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveCreate = resolve
        }),
    )

    const pendingRun = pipeline.handleGenerateApiDocs()
    await flushPromises()

    // 在 jobs.create 返回前切到新方案（solutions.startNew 会递增 sessionEpoch 并 detach）
    await solutions.startNew()

    // 晚到的 jobs.create 响应不得把旧方案的任务挂到新方案的 activeRun 上，也不得开启 SSE 流
    resolveCreate({ jobId: 62, status: 'running' })
    await pendingRun

    expect(runs.activeRun).toBeNull()
    expect(fake.jobs.readStream).not.toHaveBeenCalled()
  })

  it('Code Review 二轮回归: 切换方案后旧方案 jobs.create 晚到拒绝不得污染新方案的 runs.lastError', async () => {
    const workflow = useWorkflowStore()
    const solutions = useSolutionsStore()
    const documents = useDocumentsStore()
    const runs = useRunsStore()
    const pipeline = useDocumentPipeline({ onNotice: vi.fn() })

    workflow.chooseEntry('structured')
    workflow.summary = SUMMARY
    await solutions.flushPendingSave()
    documents.setLocal('prd', '# PRD')
    workflow.goTo('review-prd')

    let rejectCreate!: (reason: Error) => void
    fake.jobs.create.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectCreate = reject
        }),
    )

    const pendingRun = pipeline.handleGenerateApiDocs()
    await flushPromises()

    // 切走方案后旧请求才拒绝
    await solutions.startNew()
    rejectCreate(new Error('旧方案请求超时'))
    await pendingRun

    expect(runs.lastError).toBe('')
    expect(runs.error).toBe('')
  })
})
