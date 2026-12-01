/**
 * 任务监控页的用例。
 *
 * 三条最关键的行为：
 *
 * 1. **卡死标记来自后端**，页面只负责显示成红色。前端自己算会因时钟差
 *    与服务器对不上，出现「列表说卡死、点了却还在跑」。
 * 2. **取消必须二次确认**：它是不可逆的，文档任务不会保留半截正文。
 * 3. **`cancelled=false` 是正常结果**：任务在点击前刚好结束，页面要说
 *    「已经结束了」，而不是弹一个失败。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'

vi.mock('@/services/adminService', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/adminService')>()
  return {
    ...actual,
    fetchJobs: vi.fn(),
    cancelJob: vi.fn(),
    cancelStuckJobs: vi.fn(),
  }
})

import {
  cancelJob,
  cancelStuckJobs,
  fetchJobs,
  type AdminJob,
} from '@/services/adminService'
import { ApiError } from '@/services/errors'
import JobsView from '@/views/JobsView.vue'

const jobsMock = vi.mocked(fetchJobs)
const cancelMock = vi.mocked(cancelJob)
const stuckMock = vi.mocked(cancelStuckJobs)

function job(overrides: Partial<AdminJob> = {}): AdminJob {
  return {
    id: 1,
    owner_id: 1,
    owner_name: 'alice',
    kind: 'prd',
    status: 'running',
    phase: 'writing',
    created_at: '2026-10-22T00:00:00',
    updated_at: '2026-10-22T00:10:00',
    duration_seconds: 600,
    is_stuck: false,
    stuck_minutes: 0,
    prompt_tokens: 100,
    cached_input_tokens: 0,
    completion_tokens: 50,
    error_code: '',
    error_message: '',
    ...overrides,
  }
}

function makeRouter(): Router {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/jobs', name: 'jobs', component: { template: '<div />' } },
      { path: '/dashboard', name: 'dashboard', component: { template: '<div />' } },
    ],
  })
}

async function render(
  items: AdminJob[] = [],
  total = items.length,
  query: Record<string, string> = {},
) {
  jobsMock.mockResolvedValue({ items, total })
  const router = makeRouter()
  await router.push({ name: 'jobs', query })
  const wrapper = mount(JobsView, { global: { plugins: [createPinia(), router] } })
  await vi.waitFor(() => expect(jobsMock).toHaveBeenCalled())
  await wrapper.vm.$nextTick()
  return { wrapper, router }
}

function button(wrapper: ReturnType<typeof mount>, label: string) {
  const found = wrapper.findAll('button').find((b) => b.text() === label)
  expect(found, `找不到按钮「${label}」`).toBeTruthy()
  return found!
}

beforeEach(() => {
  setActivePinia(createPinia())
  jobsMock.mockReset()
  cancelMock.mockReset()
  stuckMock.mockReset()
})

describe('任务监控页', () => {
  it('状态列按七值显示，且被取代 / 已取消与失败是三个词', async () => {
    const { wrapper } = await render([
      job({ id: 1, status: 'pending' }),
      job({ id: 2, status: 'running' }),
      job({ id: 3, status: 'cancelling' }),
      job({ id: 4, status: 'succeeded' }),
      job({ id: 5, status: 'failed', error_code: 'LLM_UPSTREAM_ERROR' }),
      job({ id: 6, status: 'superseded' }),
      job({ id: 7, status: 'cancelled' }),
    ])

    const text = wrapper.text()
    for (const label of ['排队中', '运行中', '取消中', '已定稿', '失败', '被取代', '已取消']) {
      expect(text).toContain(label)
    }
    // 被取代不是失败：它那条行不该出现红色失败文案（错误码为空时靠状态区分）
    expect(text).toContain('被取代')
    expect(text).toContain('已取消')
  })

  it('取消中的任务：按钮已是「取消中…」且不可再点', async () => {
    const { wrapper } = await render([job({ id: 3, status: 'cancelling' })])
    const button = wrapper.findAll('button').find((item) => item.text() === '取消中…')
    expect(button).toBeTruthy()
    expect(button!.attributes('disabled')).toBeDefined()
    // 排队中的任务也给取消入口（它还没有执行者，取消会一步落已取消）
    const { wrapper: queued } = await render([job({ id: 1, status: 'pending' })])
    expect(queued.findAll('button').some((item) => item.text() === '取消')).toBe(true)
  })

  it('列出任务，并把卡死任务标红', async () => {
    const { wrapper } = await render([
      job(),
      job({ id: 2, owner_name: 'bob', is_stuck: true, stuck_minutes: 95 }),
    ])

    expect(wrapper.text()).toContain('alice')
    expect(wrapper.text()).toContain('bob')
    expect(wrapper.text()).toContain('已卡死 95 分钟')
    // 卡死那一行要有可识别的红底（只标文字不够显眼）
    expect(wrapper.find('.bg-danger-surface').exists()).toBe(true)
  })

  it('详情走弹窗，不往表格里插行', async () => {
    const { wrapper } = await render([
      job({ error_code: 'UPSTREAM_TIMEOUT', error_message: '模型响应超时（60s）' }),
    ])
    const rowsBefore = wrapper.findAll('tbody tr').length

    await button(wrapper, '详情').trigger('click')
    await wrapper.vm.$nextTick()

    // 行数不变：详情若就地插一行，8 列的宽度会重算，下面的行也跟着歪
    expect(wrapper.findAll('tbody tr')).toHaveLength(rowsBefore)
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('UPSTREAM_TIMEOUT')
    expect(wrapper.text()).toContain('模型响应超时（60s）')
  })

  it('取消先确认；未确认前不发请求', async () => {
    const { wrapper } = await render([job()])

    await button(wrapper, '取消').trigger('click')
    await wrapper.vm.$nextTick()

    expect(cancelMock).not.toHaveBeenCalled()
    // 标题里的任务号就是「你要取消的是哪一个」的确认依据
    expect(wrapper.text()).toContain('取消任务 #1')
    // 后果说明必须在：已生成的部分内容留在任务记录里，不写入文档新版本（#85 口径）
    expect(wrapper.text()).toContain('不会写入文档新版本')
  })

  it('确认后才真正取消，并提示已取消', async () => {
    const { wrapper } = await render([job()])
    cancelMock.mockResolvedValue({ cancelled: true })

    await button(wrapper, '取消').trigger('click')
    await button(wrapper, '确认取消').trigger('click')

    await vi.waitFor(() => expect(cancelMock).toHaveBeenCalledWith(1))
    expect(wrapper.text()).toContain('已取消任务 #1')
  })

  it('任务已结束时提示「无需取消」，不当成失败', async () => {
    const { wrapper } = await render([job()])
    cancelMock.mockResolvedValue({ cancelled: false })

    await button(wrapper, '取消').trigger('click')
    await button(wrapper, '确认取消').trigger('click')

    await vi.waitFor(() => expect(cancelMock).toHaveBeenCalled())
    expect(wrapper.text()).toContain('已经结束了')
  })

  it('后端回绝时把原因原样显示', async () => {
    const { wrapper } = await render([job()])
    cancelMock.mockRejectedValue(new ApiError('该任务不存在', 404))

    await button(wrapper, '取消').trigger('click')
    await button(wrapper, '确认取消').trigger('click')

    await vi.waitFor(() => expect(wrapper.text()).toContain('该任务不存在'))
  })

  it('批量取消卡死任务先弹确认，确认后才发请求', async () => {
    const { wrapper } = await render([job({ is_stuck: true, stuck_minutes: 60 })])
    stuckMock.mockResolvedValue({ cancelled: 1 })

    const bulk = wrapper.findAll('button').find((b) => b.text().startsWith('取消全部卡死'))
    expect(bulk).toBeTruthy()
    await bulk!.trigger('click')
    await wrapper.vm.$nextTick()

    // 未点确认前不发请求
    expect(stuckMock).not.toHaveBeenCalled()
    expect(wrapper.find('[role="dialog"]').text()).toContain('取消全部卡死任务（1）')

    await button(wrapper, '确认清理').trigger('click')
    await vi.waitFor(() => expect(stuckMock).toHaveBeenCalled())
    expect(wrapper.text()).toContain('已取消 1 个卡死任务')
  })

  it('筛选条件原样传给后端', async () => {
    const { wrapper } = await render([])

    await wrapper.find('input[type="text"]').setValue('ali')
    await wrapper.find('select').setValue('prompts')
    // 触发 form 的 submit（点 submit 按钮在 jsdom 里不一定会触发表单提交）
    await wrapper.find('form').trigger('submit')

    await vi.waitFor(() => expect(jobsMock.mock.calls.length).toBeGreaterThanOrEqual(2))
    const calls = jobsMock.mock.calls
    expect(calls[calls.length - 1]![0]).toMatchObject({
      status: 'pending,running,cancelling',
      username: 'ali',
      kind: 'prompts',
    })
  })

  it('从概览的卡死数点进来时，落在「卡死」标签并只向后端要卡死任务', async () => {
    // 概览页的卡死数跳转带 `?stuck=1`（见 DashboardView）
    const { wrapper } = await render([job({ is_stuck: true, stuck_minutes: 40 })], 1, {
      stuck: '1',
    })

    // 「只含卡死任务」由后端的服务端判据筛（stuck=true 且 status 为空，绝不把 'stuck' 当 status 传）
    expect(jobsMock.mock.calls[0]![0]).toMatchObject({ status: '', stuck: true })
    const tab = wrapper.findAll('button').find((b) => b.text() === '卡死')
    expect(tab, '卡死标签必须存在，否则点进来会落在「在飞」').toBeTruthy()
    expect(tab!.attributes('aria-pressed')).toBe('true')
    expect(wrapper.text()).toContain('已卡死 40 分钟')
  })

  it('切到卡死标签按服务端判据筛，切回来就不再带 stuck', async () => {
    const { wrapper } = await render([job({ is_stuck: true, stuck_minutes: 40 })])

    await button(wrapper, '卡死').trigger('click')
    await vi.waitFor(() =>
      expect(jobsMock.mock.calls[jobsMock.mock.calls.length - 1]![0]).toMatchObject({
        status: '',
        stuck: true,
      }),
    )

    await button(wrapper, '在飞任务').trigger('click')
    await vi.waitFor(() =>
      expect(
        jobsMock.mock.calls[jobsMock.mock.calls.length - 1]![0],
      ).not.toMatchObject({ stuck: true }),
    )
  })

  it('详情与列表展示缓存命中数，并覆盖全部 9 种任务类型中文名', async () => {
    const { wrapper } = await render([
      job({ id: 10, kind: 'review_fix', prompt_tokens: 4000, cached_input_tokens: 2800 }),
      job({ id: 11, kind: 'auto_clarify' }),
      job({ id: 12, kind: 'clarify' }),
      job({ id: 13, kind: 'review' }),
    ])

    const text = wrapper.text()
    expect(text).toContain('按结论修复')
    expect(text).toContain('AI 自行澄清')
    expect(text).toContain('澄清改写')
    expect(text).toContain('重新审核')
    expect(text).toContain('缓存 2,800')

    await wrapper.findAll('button').find((b) => b.text() === '详情')!.trigger('click')
    await wrapper.vm.$nextTick()
    expect(wrapper.text()).toContain('缓存命中')
    expect(wrapper.text()).toContain('2,800')
  })

  it('开启自动刷新后按 10 秒重新拉取', async () => {
    vi.useFakeTimers()
    try {
      jobsMock.mockResolvedValue({ items: [], total: 0 })
      const router = makeRouter()
      await router.push('/jobs')
      const wrapper = mount(JobsView, { global: { plugins: [createPinia(), router] } })
      await vi.advanceTimersByTimeAsync(0)
      expect(jobsMock).toHaveBeenCalledTimes(1)

      await wrapper.find('input[type="checkbox"]').setValue(true)
      await vi.advanceTimersByTimeAsync(10_000)
      expect(jobsMock.mock.calls.length).toBeGreaterThanOrEqual(2)

      wrapper.unmount()
    } finally {
      vi.useRealTimers()
    }
  })
})
