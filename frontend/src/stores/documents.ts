/**
 * 文档 store：三份产物正文在前端的**工作副本**。
 *
 * ## 它是只读镜像，不是真源
 *
 * 「文档所有权在后端」落地后，`documents` 表是唯一真源。本 store 存在的理由只有两个：
 *
 * 1. **读**：打开方案 / 生成收尾后按方案 id 拉一份回来，供界面渲染；
 * 2. **提交用户手改**：审阅页里改的字要送到后端去。
 *
 * 因此这里**没有任何「生成结果写回」的路径**——生成结束时后端已经写好，前端只把
 * `done.reply` 当次展示一下，再重新拉一次确认（两者逐字一致，重新拉是为了顺带
 * 拿到正文之外的清单与回执）。
 *
 * ## 为什么手改要防抖 + 单飞
 *
 * 审阅页的编辑器是「边打边存」的：每敲一个字都发一次请求既浪费又会让最后一次
 * 覆盖前一次。防抖把连续输入合并成一次；单飞保证任一时刻至多一个 PUT 在途，
 * 避免同一份文档被交错写入。这两点在 `stores/solutions.ts` 上已经有成熟写法
 * （`scheduleSave` / `flushPendingSave` / `changeEpoch`），这里沿用同一套。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { backend } from '@/services/backend'
import { DocumentsNotFoundError, DocumentVersionConflictError } from '@/services/errors'
import { createSingleFlightSaver } from '@/utils/singleFlightSaver'
import type {
  DerivedFrom,
  DocumentKind,
  PendingItem,
  ReviewConclusion,
  RunSummary,
} from '@/types'

/** 手改的防抖时长：比方案快照短一些，让「保存」这件事显得更跟手 */
export const DOCUMENT_SAVE_DEBOUNCE_MS = 800

/** 三种产物各自的空值 */
function emptyContents(): Record<DocumentKind, string> {
  return { prd: '', 'api-docs': '', prompts: '' }
}

function emptySummaries(): Record<DocumentKind, RunSummary | null> {
  return { prd: null, 'api-docs': null, prompts: null }
}

/** 三种产物的待确认清单各自的空值 */
function emptyPending(): Record<DocumentKind, PendingItem[]> {
  return { prd: [], 'api-docs': [], prompts: [] }
}

/** 三种产物「是否基于旧版上游」的空值 */
function emptyStale(): Record<DocumentKind, boolean> {
  return { prd: false, 'api-docs': false, prompts: false }
}

/** 三种产物上游锚点的空值 */
function emptyDerived(): Record<DocumentKind, DerivedFrom | null> {
  return { prd: null, 'api-docs': null, prompts: null }
}

/** 三种产物「当前版本的审核记录」的空值 */
function emptyReviewSnapshots(): Record<DocumentKind, ReviewSnapshot> {
  return {
    prd: { review: null, reviewFailedAt: null, versionNo: 0, partial: false },
    'api-docs': { review: null, reviewFailedAt: null, versionNo: 0, partial: false },
    prompts: { review: null, reviewFailedAt: null, versionNo: 0, partial: false },
  }
}

/**
 * 一份文档「当前版本的审核记录」。
 *
 * 三格同源：都描述**同一个版本行**，随同一次 `GET .../documents` 回来。从前它们是三张
 * 平行的 `Record<DocumentKind, …>`，五处接线各写一遍（读、读失败、清空、setReview、
 * setReviewFailed）——加一格就要记得改五处，漏一处只表现为「刷新后某个状态不对」。
 * 收成一条记录之后，「加一格」只剩类型上的一处。
 */
export interface ReviewSnapshot {
  /** 当前版本那一条结论；`null` = 这一版没审过或没审成（**不等于通过**） */
  review: ReviewConclusion | null
  /**
   * 「这一版上一次审核试过但没跑成」的时间；`null` = 没有失败记录。
   *
   * 它是**落库事实**（后端 `document_versions.review_failed_at`），因此刷新、换设备后
   * 仍读得到——「审核失败」不再只活在一次会话里。
   */
  reviewFailedAt: string | null
  /** 当前版本号（0 = 后端没给，界面不显示） */
  versionNo: number
  /**
   * 当前版本是不是「部分完成」（票 #85）：正文可用但不完整。
   *
   * 它改变的是**审核区的读法**：这一版没有结论、也没有「审核失败」可讲（旧结论属于
   * 别的正文）。界面据此提示「已生成的部分可以先用」，并让审核面板显示「未审核」。
   */
  partial: boolean
}

export const useDocumentsStore = defineStore('documents', () => {
  /** 三份正文的工作副本 */
  const contents = ref<Record<DocumentKind, string>>(emptyContents())

  /** 三份文档各自的「最后一次生成」回执；随正文一起从后端取回 */
  const runSummaries = ref<Record<DocumentKind, RunSummary | null>>(emptySummaries())

  /** 三份文档各自的待确认清单；随正文一起从后端取回，前端只读、不修改 */
  const pendingItems = ref<Record<DocumentKind, PendingItem[]>>(emptyPending())

  /**
   * 三份文档各自的「是否基于旧版上游」。
   *
   * 由后端按 `metadata.derived_from` 记录的上游内容指纹与上游**当前**指纹比较得出；
   * 前端只负责展示黄条，不自己算——比较要用上游的 `content_sha`，那是后端才有的。
   */
  const stale = ref<Record<DocumentKind, boolean>>(emptyStale())

  /** 三份文档的上游锚点（用于提示条上说明「基于哪一版」） */
  const derivedFrom = ref<Record<DocumentKind, DerivedFrom | null>>(emptyDerived())

  /**
   * 三份文档**当前版本**的审核记录（结论 / 失败时间 / 版本号），一张表。
   *
   * 它是审阅页结论面板的**唯一真源**：随 `GET .../documents` 返回，因此刷新、换设备、
   * 重连之后读到的仍是同一条。订阅期间收到的 `review` 事件只做**即时更新**
   * （`setReview` / `setReviewFailed`）——落库发生在任务收尾，晚一步才出现在下一次
   * `loadAll` 里。
   */
  const reviewSnapshots = ref<Record<DocumentKind, ReviewSnapshot>>(emptyReviewSnapshots())

  /** 这批内容属于哪份方案；`null` 表示还没有归属（新建中） */
  const solutionId = ref<number | null>(null)

  /** 是否正在从后端拉取 */
  const loading = ref(false)

  /** 最近一次读取 / 保存失败的原因；成功时清空 */
  const saveError = ref('')

  /**
   * **内容写入**计数：每成功写入一次正文就自增。
   *
   * 三份产物的正文住在后端 `documents` / `document_versions` 里，**不经过会话快照**，
   * 因此 `workflow.changeTick` / `contentTick` 完全看不到它们。而「列表要显示的内容时间」
   * 必须把「生成了一份 PRD」「手改了一段」「恢复了某一版」都算进去，否则会出现
   * 「刚生成完 PRD，列表时间还停在填表单那一刻」。
   *
   * 由 `stores/solutions.ts` 消费（它同时依赖本 store 与 `workflow`，天然是两路计数的
   * 汇合点）。放在这里而不是 `workflow`，是因为反向依赖会成环——`workflow` 已经依赖本 store。
   *
   * **只在写成功之后自增**：失败不记，否则一次网络抖动会被当成「内容变了」写进时间轴。
   */
  const contentWriteTick = ref(0)

  // ------------------------------------------------------------------
  // 内部：防抖与并发控制
  // ------------------------------------------------------------------

  /**
   * 待写入后端的改动：`种类 -> 最新正文`。
   *
   * 用「最新值」而不是「所有版本排队」：同一份文档连改三遍，只有最后一遍值得发出去。
   */
  const pending = new Map<DocumentKind, string>()

  /** 本轮保存链里有没有失败（网络 / 版本冲突都算） */
  let saveFailed = false

  /** 版本锁拒绝了写入的种类（票 #81）：在 `reload` / `loadAll` 之后清空 */
  const conflicted = new Set<DocumentKind>()

  /** 加载请求的序号：只有最新一次加载的结果才允许落地 */
  let loadToken = 0

  /** 防抖 + 单飞保存器（与 `stores/solutions.ts` 共用 `utils/singleFlightSaver.ts`） */
  const saver = createSingleFlightSaver({
    debounceMs: DOCUMENT_SAVE_DEBOUNCE_MS,
    run: saveNow,
    hasExtraPending: () => pending.size > 0,
  })

  // ------------------------------------------------------------------
  // 读
  // ------------------------------------------------------------------

  /**
   * 拉取某方案下的全部文档，覆盖工作副本。
   *
   * **未保存的改动会盖回结果之上**：用户刚敲的字还没发出去，此时若因为切阶段触发了
   * 一次重新加载，不能把那些字抹掉——它们才是更新的那一版。
   *
   * 方案不可见（404）时清空内容并记下错误：这时界面不该继续显示上一份方案的正文。
   */
  async function loadAll(id: number): Promise<void> {
    const token = ++loadToken
    solutionId.value = id
    loading.value = true
    saveError.value = ''
    try {
      const records = await backend().documents.list(id)
      if (token !== loadToken) return
      const nextContents = emptyContents()
      const nextSummaries = emptySummaries()
      const nextPending = emptyPending()
      const nextStale = emptyStale()
      const nextDerived = emptyDerived()
      const nextReviews = emptyReviewSnapshots()
      for (const record of records) {
        const local = reviewSnapshots.value[record.kind]
        nextContents[record.kind] = record.content
        nextSummaries[record.kind] = record.runSummary
        nextPending[record.kind] = record.pendingItems
        nextStale[record.kind] = record.stale
        nextDerived[record.kind] = record.derivedFrom
        nextReviews[record.kind] = {
          review: record.review,
          // 失败是**落库事实**，服务端给了就用服务端的；服务端没给、而这一版又确实没有
          // 结论时，保留本会话刚看到的那次失败——生成链路的审核降级不落库（它不是
          // 「重审失败」），本地这条只活到本会话结束。拿到真结论就一并清掉。
          //
          // **部分完成版本例外**（票 #85）：那一版的审核区必须是空的。把本会话里上一版
          // 的失败时间留在这里，会让用户读到「这份没审成的正文失败于某时」——而它
          // 根本没被审过，旧时间戳属于别的正文。
          reviewFailedAt: record.partial
            ? null
            : (record.reviewFailedAt ?? (record.review === null ? local.reviewFailedAt : null)),
          versionNo: record.versionNo,
          partial: record.partial,
        }
      }
      // 尚未落库的手改优先：它们在时间上更新于这次响应
      for (const [kind, content] of pending) nextContents[kind] = content
      contents.value = nextContents
      runSummaries.value = nextSummaries
      pendingItems.value = nextPending
      stale.value = nextStale
      derivedFrom.value = nextDerived
      reviewSnapshots.value = nextReviews
      // 拉回库里的版本之后，本地这个「以为的版本」才重新可信：解除版本冲突的封锁，
      // 之后的手改重新排队（此前一直不排队，避免带旧版本号覆盖已更新的正文）。
      conflicted.clear()
      saveFailed = false
    } catch (error) {
      if (token !== loadToken) return
      if (error instanceof DocumentsNotFoundError) {
        contents.value = emptyContents()
        runSummaries.value = emptySummaries()
        pendingItems.value = emptyPending()
        stale.value = emptyStale()
        derivedFrom.value = emptyDerived()
        reviewSnapshots.value = emptyReviewSnapshots()
      }
      saveError.value = error instanceof Error ? error.message : '无法读取文档'
    } finally {
      if (token === loadToken) loading.value = false
    }
  }

  /**
   * 用**已登记**的方案 id 重新拉取。
   *
   * 生成收尾时调用：那一刻后端刚写完 `documents`，拉一次即与它对齐。
   * 没有归属（方案还没建出来）时什么都不做。
   */
  async function reload(): Promise<void> {
    const id = solutionId.value
    if (id === null) return
    await loadAll(id)
  }

  /**
   * 登记这批内容属于哪份方案，**不发起请求**。
   *
   * 用在「方案刚被创建」的时刻：那时后端还没有任何文档（正文还在生成中），
   * 拉一次只会白跑一趟请求；等生成收尾时自然会重新拉。
   */
  function attach(id: number | null): void {
    solutionId.value = id
  }

  // ------------------------------------------------------------------
  // 写（用户手改）
  // ------------------------------------------------------------------

  /** 只改本地工作副本，不落库（生成收尾时的即时展示用） */
  function setLocal(kind: DocumentKind, content: string): void {
    contents.value[kind] = content
  }

  /**
   * 报告「刚刚写入了一份内容」。
   *
   * 给**不经本 store 的写入**用：生成收尾（后端在 `done` 之前就已落稿）、版本操作
   * （checkpoint / 恢复 / 删历史版本）都改的是后端，本 store 只是在旁边看着。经办方在
   * **写成功之后**调用——失败不报，否则失败的生成也会被记成「内容变了」。
   */
  function markContentWritten(): void {
    contentWriteTick.value += 1
  }

  // ------------------------------------------------------------------
  // 审核结论（订阅期间的即时更新；落库那条以 `loadAll` 为准）
  // ------------------------------------------------------------------

  /**
   * 收到一条**真正跑出来的**结论（`pass` / `revise`）：立刻显示，并清掉「上次没跑成」。
   *
   * 它是 `review` 事件的落点——落库发生在任务收尾，比这条事件晚一步；不即时更新的话，
   * 用户要等一次 `reload` 往返才看得到结论（表现是「审核完了，面板还是空的」）。
   * 版本号不动：这次审核并不产生新版本。
   */
  function setReview(kind: DocumentKind, review: ReviewConclusion): void {
    const current = reviewSnapshots.value[kind]
    reviewSnapshots.value[kind] = { ...current, review, reviewFailedAt: null }
  }

  /**
   * 记一次**没跑成**的审核（`review` 事件判定为空串，或重审任务失败）。
   *
   * **不写结论**：没有结论 ≠ 通过（失败不写占位）。失败时间戳由后端持久化在
   * `document_versions.review_failed_at` 上，刷新后 `loadAll` 会把它读回来；
   * 这里传 `at` 只是为了订阅期间立刻见到「审核失败（时间）」。
   *
   * `at` 缺省取当前时刻：即时展示不必等一次往返，下一次 `loadAll` 以后端的值为准。
   */
  function setReviewFailed(kind: DocumentKind, at: string = new Date().toISOString()): void {
    const current = reviewSnapshots.value[kind]
    reviewSnapshots.value[kind] = { ...current, reviewFailedAt: at }
  }

  /**
   * 提交用户手改：先更新本地（界面立刻可见），再把落库排进防抖队列。
   *
   * 方案还没有 id 时不排队——没有方案可挂，请求发出去只会 404。这种情况只可能
   * 发生在「方案尚未创建」时，而那时也不会有文档可改。
   *
   * **版本冲突未解除时只更新本地、不排队**（票 #81）：带着旧版本号重试只会被后端拒绝，
   * 而这个「拒绝」正是保护「不把旧内容覆盖到刚生成的新正文上」的那道锁。用户的字仍在
   * 工作副本里，提示他刷新后重试。
   */
  function save(kind: DocumentKind, content: string): void {
    contents.value[kind] = content
    if (solutionId.value === null) return
    if (conflicted.has(kind)) return
    pending.set(kind, content)
    saver.markDirty()
  }

  async function saveNow(): Promise<boolean> {
    saveFailed = false
    const batch = [...pending.entries()]
    let savedPrd = false
    for (const [kind, content] of batch) {
      const id = solutionId.value
      if (id === null) return true
      pending.delete(kind)
      try {
        const record = await backend().documents.save(
          id,
          kind,
          content,
          reviewSnapshots.value[kind].versionNo,
        )
        saveError.value = ''
        reviewSnapshots.value[kind] = {
          ...reviewSnapshots.value[kind],
          versionNo: record.versionNo,
          partial: record.partial,
        }
        markContentWritten()
        if (kind === 'prd') savedPrd = true
      } catch (error) {
        saveFailed = true
        if (error instanceof DocumentsNotFoundError) {
          saveError.value = error.message
          continue
        }
        if (error instanceof DocumentVersionConflictError) {
          conflicted.add(kind)
          saveError.value = error.message
          continue
        }
        pending.set(kind, content)
        saveError.value = error instanceof Error ? error.message : '保存文档失败'
      }
    }
    if (savedPrd) void reload()
    return pending.size === 0
  }

  /**
   * 立即保存（若有待保存的改动），并等待保存链彻底排空。
   * Returns: `true` = 队列清空且本轮没有失败；`false` = 至少一条没写成功（网络 / 版本冲突）。
   */
  async function flushPendingSave(): Promise<boolean> {
    await saver.flush()
    return pending.size === 0 && !saveFailed
  }

  /** 供测试与调试：是否有尚未落库的改动 */
  function hasPendingSave(): boolean {
    return saver.hasPending()
  }

  /** 清空工作副本并复位队列（「重新开始」/「删除方案」时用） */
  function clear(): void {
    pending.clear()
    saver.cancel({ clearDirty: true, bumpEpoch: true })
    conflicted.clear()
    saveFailed = false
    contents.value = emptyContents()
    runSummaries.value = emptySummaries()
    pendingItems.value = emptyPending()
    stale.value = emptyStale()
    derivedFrom.value = emptyDerived()
    reviewSnapshots.value = emptyReviewSnapshots()
    solutionId.value = null
    saveError.value = ''
    loadToken += 1
  }

  // ------------------------------------------------------------------
  // 派生
  // ------------------------------------------------------------------

  function contentOf(kind: DocumentKind): string {
    return contents.value[kind]
  }

  function runSummaryOf(kind: DocumentKind): RunSummary | null {
    return runSummaries.value[kind]
  }

  /** 某份文档的待确认清单（只读，由后端随正文落库） */
  function pendingItemsOf(kind: DocumentKind): PendingItem[] {
    return pendingItems.value[kind]
  }

  /** 某份文档是否基于旧版上游（后端算好，前端只读） */
  function staleOf(kind: DocumentKind): boolean {
    return stale.value[kind]
  }

  /** 某份文档的上游锚点（提示条用；没有则为 null） */
  function derivedFromOf(kind: DocumentKind): DerivedFrom | null {
    return derivedFrom.value[kind]
  }

  /** 某份文档当前版本的审核结论；`null` 表示这一版没审过（不等于通过） */
  function reviewOf(kind: DocumentKind): ReviewConclusion | null {
    return reviewSnapshots.value[kind].review
  }

  /** 这份文档当前版本上一次重审没跑成的时间；`null` = 没有失败记录 */
  function reviewFailedAtOf(kind: DocumentKind): string | null {
    return reviewSnapshots.value[kind].reviewFailedAt
  }

  /** 这份文档的当前版本号（0 = 后端没给，界面不显示） */
  function versionNoOf(kind: DocumentKind): number {
    return reviewSnapshots.value[kind].versionNo
  }

  /**
   * 这份正文是不是**可用但不完整**（票 #85）。
   *
   * 读的是当前版本那个落库标记（流式期间不会变）：失败收尾把半截正文升格成版本时，
   * `loadAll` 之后它为 true。界面据此提示「已生成的部分可以先用」，
   * 并把用户的落点带到审阅页——那里能下载、能修、能重生成。
   */
  function partialOf(kind: DocumentKind): boolean {
    return reviewSnapshots.value[kind].partial
  }

  const hasPrd = computed(() => contents.value.prd.trim() !== '')
  const hasApiDocs = computed(() => contents.value['api-docs'].trim() !== '')
  const hasPrompts = computed(() => contents.value.prompts.trim() !== '')

  /** 该方案下是否已有任何一份文档（决定「产物」相关入口是否出现） */
  const hasAny = computed(() => hasPrd.value || hasApiDocs.value || hasPrompts.value)

  return {
    // 状态
    contents,
    runSummaries,
    pendingItems,
    stale,
    derivedFrom,
    reviewSnapshots,
    solutionId,
    loading,
    saveError,
    contentWriteTick,
    hasPrd,
    hasApiDocs,
    hasPrompts,
    hasAny,
    // 动作
    loadAll,
    reload,
    attach,
    setLocal,
    save,
    markContentWritten,
    setReview,
    setReviewFailed,
    flushPendingSave,
    hasPendingSave,
    clear,
    // 派生
    contentOf,
    runSummaryOf,
    pendingItemsOf,
    staleOf,
    derivedFromOf,
    reviewOf,
    reviewFailedAtOf,
    versionNoOf,
    partialOf,
  }
})
