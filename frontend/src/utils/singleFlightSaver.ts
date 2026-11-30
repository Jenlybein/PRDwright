/**
 * 防抖 + 单飞串行保存器（票 #110）。
 *
 * `stores/solutions.ts`（1500ms）与 `stores/documents.ts`（800ms）此前各自维护一套
 * 近百行的 `timer / dirty / changeEpoch / inFlight / scheduleSave / flush` 状态机。
 * 抽成纯进程内工具后，两处共享同一份并发保证：
 * - **防抖合并**：连续修改只触发一次落库；
 * - **严格单飞**：任一时刻至多一次 `run()` 在途，杜绝创建竞态与交错覆盖；
 * - **在途补存**：请求在途期间若再次 `markDirty()`，当前请求结束后自动再跑一次；
 * - **失败不死循环**：`run()` 返回 `false` 或抛错时保留 `dirty=true`，不立即重试，
 *   留给下一次变更或 `flush()` 再试。
 */

export interface SingleFlightSaverOptions {
  /** 防抖毫秒数 */
  debounceMs: number
  /**
   * 执行一次落库。
   * 返回 `true` 表示本轮落库干净（若期间无新改动则清 `dirty`）；
   * 返回 `false` 表示仍有未落库项（保留 `dirty`、不自动死循环重试）。
   */
  run: () => Promise<boolean>
  /** 可选：开始/结束在途请求时通知外部（用于驱动 `saving` ref） */
  onSavingChange?: (saving: boolean) => void
  /** 可选：判断外部队列是否仍有未落库内容（如 `documents.ts` 的 `pending.size > 0`） */
  hasExtraPending?: () => boolean
}

export interface SingleFlightSaver {
  /** 标记有新改动并重新计时防抖 */
  markDirty: () => void
  /** 立即冲盘并等待整条保存链排空；返回 `true` 表示没有遗留未保存项 */
  flush: () => Promise<boolean>
  /** 取消挂起的定时器，可选同时清脏位（如删除方案 / 整份重置） */
  cancel: (options?: { clearDirty?: boolean; bumpEpoch?: boolean }) => void
  /** 仅清掉挂起的定时器，不动脏位 */
  clearTimer: () => void
  /** 当前是否有尚未落库的改动 */
  hasPending: () => boolean
  /** 当前是否有请求正在途中 */
  isSaving: () => boolean
}

export function createSingleFlightSaver(options: SingleFlightSaverOptions): SingleFlightSaver {
  let timer: ReturnType<typeof setTimeout> | undefined
  let dirty = false
  let changeEpoch = 0
  let inFlight: Promise<void> | null = null

  function clearTimer(): void {
    if (timer !== undefined) {
      clearTimeout(timer)
      timer = undefined
    }
  }

  function scheduleSave(): void {
    if (inFlight) return
    clearTimer()
    const epochAtStart = changeEpoch
    options.onSavingChange?.(true)
    const runPromise = (async () => {
      try {
        const clean = await options.run()
        // 只在「本轮干净且在途期间无新改动」时清脏位；
        // 失败（clean=false）或抛错时保留 dirty，留待下一次改动或 flush 再试。
        if (clean && changeEpoch === epochAtStart) {
          dirty = false
        }
      } catch {
        // 错误已由 run() 自行记入 saveError；这里不吞掉 dirty，也不触发无尽重试
      } finally {
        options.onSavingChange?.(false)
        inFlight = null
        if (changeEpoch !== epochAtStart && (dirty || options.hasExtraPending?.())) {
          scheduleSave()
        }
      }
    })()
    inFlight = runPromise
  }

  function markDirty(): void {
    dirty = true
    changeEpoch += 1
    clearTimer()
    timer = setTimeout(() => {
      timer = undefined
      scheduleSave()
    }, options.debounceMs)
  }

  async function flush(): Promise<boolean> {
    clearTimer()
    if (dirty || options.hasExtraPending?.()) {
      scheduleSave()
    }
    while (inFlight) {
      await inFlight
    }
    return !dirty && !options.hasExtraPending?.()
  }

  function cancel(opts?: { clearDirty?: boolean; bumpEpoch?: boolean }): void {
    clearTimer()
    if (opts?.clearDirty) dirty = false
    if (opts?.bumpEpoch) changeEpoch += 1
  }

  function hasPending(): boolean {
    return dirty || Boolean(options.hasExtraPending?.())
  }

  function isSaving(): boolean {
    return inFlight !== null
  }

  return {
    markDirty,
    flush,
    cancel,
    clearTimer,
    hasPending,
    isSaving,
  }
}
