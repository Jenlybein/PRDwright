/**
 * 批次 3 用户端体验、无障碍与动效修复回归测试（F3-1 ~ F3-4）。
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { enableAutoUnmount, mount } from '@vue/test-utils'

import FormFieldRenderer from '@/components/form/FormFieldRenderer.vue'
import GeneratingStage from '@/components/stages/GeneratingStage.vue'
import ProgressSteps from '@/components/stages/ProgressSteps.vue'
import ReviewStage from '@/components/stages/ReviewStage.vue'
import AppDialog from '@/components/ui/AppDialog.vue'
import VersionDrawer from '@/components/ui/VersionDrawer.vue'
import { useClarificationChat } from '@/composables/useClarificationChat'
import { useRunsStore } from '@/stores/runs'
import { useSolutionsStore } from '@/stores/solutions'
import { useWorkflowStore } from '@/stores/workflow'

enableAutoUnmount(afterEach)

describe('批次 3 用户端交互与无障碍回归', () => {
  it('F3-1: ReviewStage 在 AI 优化期间透传流式正文、按钮进入加载态，结束后自动收起输入框', async () => {
    const wrapper = mount(ReviewStage, {
      props: {
        title: 'PRD',
        content: '# 原文\n\n第一版正文',
        streamingContent: '',
        viewState: 'review-prd',
        hasPrd: true,
        hasApiDocs: false,
        hasPrompts: false,
        updateBusy: false,
      },
    })

    const openBtn = wrapper.findAll('button').find((b) => b.text().includes('AI 优化'))!
    await openBtn.trigger('click')
    await wrapper.vm.$nextTick()

    const input = wrapper.find('#document-optimize-instruction')
    expect(input.exists()).toBe(true)
    await input.setValue('压缩到 300 字')

    await wrapper.setProps({ updateBusy: true, streamingContent: '# 优化中草稿' })
    await wrapper.vm.$nextTick()

    // 按钮进入忙碌禁用态，且 DocumentReview 收到流式内容
    const submitBtn = wrapper.findAll('button').find((b) => b.text().includes('优化中'))!
    expect(submitBtn.exists()).toBe(true)
    expect(submitBtn.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('优化中草稿')

    // 忙碌结束后且无报错，自动收起输入框
    await wrapper.setProps({ updateBusy: false, streamingContent: '', content: '# 新版正文' })
    await wrapper.vm.$nextTick()
    expect(wrapper.find('#document-optimize-instruction').exists()).toBe(false)
  })

  it('F3-2: GeneratingStage 正常生成期间显示「停止生成」按钮且可触发 cancel，不再使用未定义 text-brand-600', async () => {
    const wrapper = mount(GeneratingStage, {
      props: {
        title: 'PRD',
        streamingContent: '# 正在撰写…',
        generating: true,
        cancelling: false,
        canViewCurrentVersion: true,
        elapsedMs: 5000,
      },
    })

    const cancelBtn = wrapper.findAll('button').find((b) => b.text() === '停止生成')
    expect(cancelBtn).toBeTruthy()
    await cancelBtn!.trigger('click')
    expect(wrapper.emitted('cancel')).toHaveLength(1)

    const viewOldBtn = wrapper.findAll('button').find((b) => b.text() === '查看当前版本')
    expect(viewOldBtn).toBeTruthy()
    expect(viewOldBtn!.classes()).not.toContain('text-brand-600')
    expect(viewOldBtn!.classes()).toContain('text-accent')
  })

  it('F3-3: 对话 SSE 结束至 refreshTurns() 返回前保持流式预览不闪烁空态', async () => {
    setActivePinia(createPinia())
    const runs = useRunsStore()
    const solutions = useSolutionsStore()
    const workflow = useWorkflowStore()
    workflow.chatTab = 'requirement'

    let resolveRefresh!: () => void
    const refreshDeferred = new Promise<void>((resolve) => {
      resolveRefresh = resolve
    })

    vi.spyOn(runs, 'start').mockImplementation(async (_kind, _req, handlers) => {
      handlers?.onChunk?.({ text: '这是第一轮 AI 回复' })
      // 模拟 runs.settle() 在 start 返回前已经把 activeRun 清空
      runs.activeRun = null
      return { ok: true, aborted: false, run: null, reply: '这是第一轮 AI 回复' }
    })
    vi.spyOn(solutions, 'refreshTurns').mockImplementation(async () => {
      await refreshDeferred
      workflow.messages.push({
        role: 'assistant',
        content: '这是第一轮 AI 回复',
        stage: 'requirement',
      })
    })
    vi.spyOn(solutions, 'clearChatThread').mockResolvedValue()

    const chat = useClarificationChat(
      { onEnterChat: () => {}, onNotice: () => {} },
      { stage: 'requirement', profileKey: 'requirements_clarifier', clearHistory: false },
    )

    const turnPromise = chat.startConversationWithAnswers({})
    // 等待 runs.start 完成但 refreshTurns 仍在途
    await vi.waitFor(() => {
      expect(solutions.refreshTurns).toHaveBeenCalledTimes(1)
    })

    // 关键断言：此时 activeRun 已清空、workflow.messages 还是空的，但 displayMessages 仍保留流式内容，不闪空态
    expect(runs.activeRun).toBeNull()
    expect(chat.streaming.value).toBe(true)
    expect(chat.displayMessages.value).toHaveLength(1)
    expect(chat.displayMessages.value[0]!.content).toBe('这是第一轮 AI 回复')

    // refreshTurns 完成后无缝交接给权威轮次
    resolveRefresh()
    await turnPromise
    expect(chat.streaming.value).toBe(false)
    expect(chat.displayMessages.value).toHaveLength(1)
    expect(chat.displayMessages.value[0]!.content).toBe('这是第一轮 AI 回复')
  })

  it('F3-4: ProgressSteps 使用原生 button + aria-current，AppDialog Shift+Tab 在面板焦点时正确回绕，VersionDrawer 关闭带 inert', async () => {
    const stepsWrapper = mount(ProgressSteps, {
      props: {
        steps: [
          { id: 'form', label: '描述产品' },
          { id: 'chatting', label: 'AI 对话' },
          { id: 'review-prd', label: 'PRD' },
        ],
        currentIndex: 1,
        reachedIndex: 1,
      },
    })
    const buttons = stepsWrapper.findAll('button')
    expect(buttons).toHaveLength(3)
    expect(buttons.find((b) => b.text().includes('AI 对话'))?.attributes('aria-current')).toBe('step')
    expect(buttons.find((b) => b.text().includes('PRD'))?.attributes('disabled')).toBeDefined()

    // AppDialog: 焦点刚落在 panelEl 上时按 Shift+Tab 应回绕到最后一个可聚焦按钮
    const dialogWrapper = mount(AppDialog, {
      attachTo: document.body,
      props: { modelValue: true, title: '测试弹窗' },
      slots: {
        default: '<button id="dlg-btn-1" type="button">一</button>',
        footer: '<button id="dlg-btn-last" type="button">最后</button>',
      },
    })
    await dialogWrapper.vm.$nextTick()
    const panel = document.querySelector('[role="dialog"]') as HTMLElement
    panel.focus()
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, cancelable: true }))
    expect(document.activeElement?.id).toBe('dlg-btn-last')

    // VersionDrawer: 关闭态带 inert 属性，打开态移除
    const drawerWrapper = mount(VersionDrawer, {
      props: { open: false, title: 'PRD', versions: [] },
    })
    expect(drawerWrapper.find('aside').attributes('inert')).toBeDefined()
    await drawerWrapper.setProps({ open: true })
    expect(drawerWrapper.find('aside').attributes('inert')).toBeUndefined()
  })

  it('P2: FormFieldRenderer 原生 select 不叠加自定义 SVG 箭头或 appearance-none', () => {
    const wrapper = mount(FormFieldRenderer, {
      props: {
        field: {
          key: 'platform',
          label: '目标平台',
          type: 'select',
          placeholder: '请选择',
          options: ['Web', 'iOS'],
        },
        modelValue: '',
      },
    })
    const select = wrapper.find('select')
    expect(select.exists()).toBe(true)
    expect(select.classes()).not.toContain('appearance-none')
    expect(wrapper.find('svg').exists()).toBe(false)
  })
})
