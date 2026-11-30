import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '@/services/api'
import { describeJobError } from '@/services/api'
import { useDocumentPipeline } from '@/composables/useDocumentPipeline'
import { useSolutionsStore } from '@/stores/solutions'
import { useWorkflowStore } from '@/stores/workflow'
import type { RequirementsSummary } from '@/types'

function sampleSummary(productName = '测试产品'): RequirementsSummary {
  return {
    product_name: productName,
    product_goal: '自动产出结构化 PRD',
    target_users: ['研发团队'],
    platform: '网页应用',
    mvp_features: [{ name: '需求澄清', description: '引导补充需求', user_value: '减少返工' }],
  }
}

describe('T4 (#110): 后端客户端真接缝、单飞保存器与方案会话原子化', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('1. api.ts 退役零调用旧对话流，且 describeJobError 不再写死「发起对话失败」', () => {
    expect('startConversationStream' in api).toBe(false)
    expect('continueConversationStream' in api).toBe(false)

    const http500 = describeJobError({ response: { status: 500, data: {} } })
    expect(http500).not.toContain('发起对话失败')
    expect(http500).toContain('HTTP 500')

    const networkErr = describeJobError(new Error('Network Error'))
    expect(networkErr).not.toContain('对话任务需要后端为最新版本')
  })

  it('2. singleFlightSaver 防抖合并、严格单飞并在途变更自动补存一次，失败不死循环', async () => {
    vi.useFakeTimers()
    const mod = await import('@/utils/singleFlightSaver')
    const { createSingleFlightSaver } = mod

    let resolveFirst!: () => void
    let runs = 0
    const saver = createSingleFlightSaver({
      debounceMs: 500,
      run: async () => {
        runs += 1
        if (runs === 1) {
          await new Promise<void>((resolve) => {
            resolveFirst = resolve
          })
        }
        return true
      },
    })

    // 连续两次标记只触发一次
    saver.markDirty()
    vi.advanceTimersByTime(300)
    saver.markDirty()
    vi.advanceTimersByTime(499)
    expect(runs).toBe(0)

    vi.advanceTimersByTime(1)
    expect(runs).toBe(1)
    expect(saver.isSaving()).toBe(true)

    // 在途期间再次改动：不并发，等第一次结束后自动补跑一次
    saver.markDirty()
    expect(runs).toBe(1)

    const flushPromise = saver.flush()
    resolveFirst()
    await flushPromise
    expect(runs).toBe(2)
    expect(saver.hasPending()).toBe(false)
    expect(saver.isSaving()).toBe(false)

    // 失败时保留 dirty，但不自动重试死循环
    let failRuns = 0
    const failing = createSingleFlightSaver({
      debounceMs: 100,
      run: async () => {
        failRuns += 1
        return false
      },
    })
    failing.markDirty()
    await failing.flush()
    expect(failRuns).toBe(1)
    expect(failing.hasPending()).toBe(true)
  })

  it('3. services/backend.ts 提供模块级真接缝，且 workflow store 移除 6 个 runs 浅转发', async () => {
    const backendMod = await import('@/services/backend')
    const fakeMod = await import('./support/fakeBackend')
    const fake = fakeMod.createFakeBackend()
    const restore = backendMod.installBackend(fake)
    try {
      expect(backendMod.backend()).toBe(fake)
      const workflow = useWorkflowStore()
      for (const removedKey of [
        'activeJobId',
        'activeJobKind',
        'activeJobDocKind',
        'activeChatStage',
        'hasActiveRun',
        'busy',
      ]) {
        expect(removedKey in workflow).toBe(false)
      }
    } finally {
      restore()
    }
  })

  it('4. runSummarySync 受 sessionEpoch 保护：摘要回填在途切方案不串台到新方案', async () => {
    const backendMod = await import('@/services/backend')
    const fakeMod = await import('./support/fakeBackend')
    const fake = fakeMod.createFakeBackend()
    let resolveSync!: (value: { summary: RequirementsSummary; changed: boolean }) => void
    fake.conversation.syncSummary.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSync = resolve
        }),
    )
    const restore = backendMod.installBackend(fake)
    try {
      const workflow = useWorkflowStore()
      const solutions = useSolutionsStore()
      const pipeline = useDocumentPipeline({ onNotice: vi.fn() })

      workflow.entryMode = 'structured'
      workflow.summary = sampleSummary('方案 A')
      workflow.setTurns([
        { role: 'assistant', content: '请问目标用户是谁？', stage: 'requirement' },
      ])
      workflow.goTo('chatting')

      // 触发摘要回填（进入 summary-diff 并处于在途状态）
      const syncTask = pipeline.handleGeneratePrd()
      expect(pipeline.summarySyncing.value).toBe(true)

      // 在途期间切走开新方案
      await solutions.startNew()
      expect(pipeline.summarySyncing.value).toBe(false)
      expect(pipeline.summaryChanges.value).toEqual([])

      // 方案 A 的迟到响应回来：必须被 sessionEpoch 静默丢弃，不得污染新方案
      resolveSync({
        summary: sampleSummary('方案 A（回填后）'),
        changed: true,
      })
      await syncTask

      expect(pipeline.summarySyncing.value).toBe(false)
      expect(pipeline.summaryChanges.value).toEqual([])
      expect(pipeline.summarySyncError.value).toBe('')
    } finally {
      restore()
    }
  })

  it('5. 全仓用户端单测零服务层 vi.mock，且 DOCUMENT_TITLES 为唯一文档标题源', async () => {
    const workflowUtils = await import('@/utils/workflow')
    expect(workflowUtils.DOCUMENT_TITLES).toEqual({
      prd: 'PRD',
      'api-docs': '接口文档',
      prompts: '提示词套件',
    })

    const specSources = import.meta.glob('./*.spec.ts', {
      query: '?raw',
      import: 'default',
      eager: true,
    }) as Record<string, string>
    const offenders: string[] = []
    for (const [file, src] of Object.entries(specSources)) {
      if (file.endsWith('backend-seam-and-session-atomicity.spec.ts')) continue
      if (
        /vi\.mock\(\s*['"](?:\.\.|@)\/services\/(?:api|authService|solutionService|documentService)['"]/.test(
          src,
        )
      ) {
        offenders.push(file)
      }
    }
    expect(offenders).toEqual([])
  })
})
