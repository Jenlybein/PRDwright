import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { useRunsStore } from '@/stores/runs'

/**
 * 任务流订阅登记表测试（票 #111 已吸收进 `stores/runs.ts`）。
 */

function controller(): { controller: AbortController; aborted: () => boolean } {
  const c = new AbortController()
  return { controller: c, aborted: () => c.signal.aborted }
}

let runs: ReturnType<typeof useRunsStore>

beforeEach(() => {
  setActivePinia(createPinia())
  runs = useRunsStore()
  runs.resetSubscriptionsForTests()
})

describe('runs 订阅登记表', () => {
  it('登记后能查到，释放后查不到；重复释放不影响别的登记', () => {
    const first = controller()
    runs.registerSubscription(12, first.controller)
    expect(runs.isSubscribed(12)).toBe(true)

    // 后一次订阅覆盖同一 jobId 时，前一次必须被中止——同一任务不允许两路并行
    const second = controller()
    runs.registerSubscription(12, second.controller)
    expect(first.aborted()).toBe(true)
    expect(second.aborted()).toBe(false)

    // 前一次的 finally 迟到释放：不能把后一次的登记摘掉
    runs.releaseSubscription(12, first.controller)
    expect(runs.isSubscribed(12)).toBe(true)

    runs.releaseSubscription(12, second.controller)
    expect(runs.isSubscribed(12)).toBe(false)
  })

  it('detachSubscription 只退订点名的那一支', () => {
    const a = controller()
    const b = controller()
    runs.registerSubscription(12, a.controller)
    runs.registerSubscription(13, b.controller)

    runs.detachSubscription(12)

    expect(a.aborted()).toBe(true)
    expect(b.aborted()).toBe(false)
    expect(runs.isSubscribed(12)).toBe(false)
    expect(runs.isSubscribed(13)).toBe(true)
  })

  it('detach 退订全部在途订阅（切方案的语义）', () => {
    const a = controller()
    const b = controller()
    runs.registerSubscription(12, a.controller)
    runs.registerSubscription(13, b.controller)

    runs.detach()

    expect(a.aborted()).toBe(true)
    expect(b.aborted()).toBe(true)
    expect(runs.isSubscribed(12)).toBe(false)
    expect(runs.isSubscribed(13)).toBe(false)
  })

  it('detach 之后的 abort 事件照常派发（退订 = 中止本地读取，不取消服务端任务）', () => {
    const a = controller()
    const onAbort = vi.fn()
    a.controller.signal.addEventListener('abort', onAbort)
    runs.registerSubscription(12, a.controller)

    runs.detach()

    expect(onAbort).toHaveBeenCalledTimes(1)
  })
})
