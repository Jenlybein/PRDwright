/**
 * 方案 store：把会话状态持久化到后端，并维护左侧列表与活动方案会话的原子生命周期（票 #110）。
 *
 * ## 单飞与防抖
 *
 * 复用 `utils/singleFlightSaver.ts`（与 `stores/documents.ts` 同一实现）：
 * 连续输入 1.5s 防抖合并、任一时刻至多一次保存请求在途、在途改动自动补存。
 *
 * ## 活动方案切换原子顺序
 *
 * `openSolution` / `startNew` / `remove`（当前方案）共用同一套清理序：
 * 1. `flushAll()`（冲盘方案快照与文档手改；删除当前方案不冲盘）；
 * 2. 退订本地在途运行态（`detachActiveRun`）；
 * 3. `sessionEpoch` 自增（令所有在途回调、摘要回填与慢加载自动作废）；
 * 4. 清空版本抽屉与已登记的会话切走钩子（闸门①临时态、运行视图压制位、对话临时态）；
 * 5. 回填新方案快照、对话轮次与文档工作副本（每次 `await` 后校验 `sessionEpoch`）。
 */

import { defineStore } from 'pinia'
import { computed, nextTick, ref, watch } from 'vue'

import { backend } from '@/services/backend'
import { fromStatePayload, toStatePayload } from '@/services/codec'
import { SolutionNotFoundError } from '@/services/errors'
import { useDocumentsStore } from '@/stores/documents'
import { useDocumentVersionsStore } from '@/stores/documentVersions'
import { useRunsStore } from '@/stores/runs'
import { useWorkflowStore } from '@/stores/workflow'
import type { ChatStage, EntryMode, SolutionSavePayload, SolutionSummary } from '@/types'
import { createSingleFlightSaver } from '@/utils/singleFlightSaver'
import {
  entryModeForDisplay,
  entrySpecForDisplay,
  normalizeSessionSnapshot,
} from '@/utils/workflow'

/** 防抖时长：既能挡住连续输入，又不会让用户觉得「怎么还没存上」 */
export const SAVE_DEBOUNCE_MS = 1500

/** 阶段 → 中文名：列表里显示「进行到哪一步」 */
const STAGE_LABELS: Record<string, string> = {
  entry: '未开始',
  form: '填写需求',
  chatting: 'AI 对话',
  'summary-diff': '确认摘要',
  'generating-prd': '生成 PRD',
  'review-prd': '已出 PRD',
  'generating-api-docs': '生成接口文档',
  'review-api-docs': '已出接口文档',
  'generating-prompts': '生成提示词',
  'review-prompts': '已出提示词',
  'prd-quick': '描述需求',
  'prompt-debug': '粘贴 PRD',
  'prd-and-api-paste': '粘贴 PRD 与接口文档',
  done: '已完成',
}

/** 取当前本地日期，`MM-DD HH:mm` 形式，用于默认标题 */
function nowLabel(): string {
  const d = new Date()
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export const useSolutionsStore = defineStore('solutions', () => {
  const workflow = useWorkflowStore()
  const documents = useDocumentsStore()
  const versions = useDocumentVersionsStore()
  const runs = useRunsStore()

  /** 左侧列表（只含摘要，不含快照正文） */
  const items = ref<SolutionSummary[]>([])

  /** 当前打开的方案 id；`null` 表示「新建中」，尚无 id */
  const currentId = ref<number | null>(null)

  /**
   * 会话代次：每次「整份会话被换掉」自增（打开别的方案 / 开新方案 / 删掉当前方案）。
   * 供所有异步回调、摘要回填与慢加载判定「我还是不是当初那个会话」。
   */
  const sessionEpoch = ref(0)

  /** 列表是否已加载过 */
  const loaded = ref(false)

  /** 保存 / 加载状态 */
  const saving = ref(false)
  const loading = ref(false)
  /** 最近一次保存 / 加载失败的原因；成功或新一轮操作时清空 */
  const saveError = ref('')

  /** 会话切走时的联动清理监听器（由 pipeline / AppV2 登记，原子清闸门① / 压制位 / 对话临时态） */
  const sessionSwitchListeners = new Set<() => void>()

  function onSessionSwitch(listener: () => void): () => void {
    sessionSwitchListeners.add(listener)
    return () => {
      sessionSwitchListeners.delete(listener)
    }
  }

  function notifySessionSwitch(): void {
    versions.clear()
    for (const listener of sessionSwitchListeners) {
      listener()
    }
  }

  /** 防抖 + 单飞保存器（与 `stores/documents.ts` 共用 `utils/singleFlightSaver.ts`） */
  const saver = createSingleFlightSaver({
    debounceMs: SAVE_DEBOUNCE_MS,
    run: saveNow,
    onSavingChange: (active) => {
      saving.value = active
    },
  })

  /** `openSolution` 请求序号：快速连切 A → B 时让后到先发的 A 响应自动作废 */
  let openToken = 0

  const hasContent = computed(() => workflow.hasContent)
  const isPersisted = computed(() => currentId.value !== null)

  /** 计算标题：优先产品名，其次所贴 PRD 的一级标题，最后带时间默认名 */
  function computeTitle(): string {
    const fromSummary = workflow.summary?.product_name?.trim()
    if (fromSummary) return fromSummary

    const fromQuick = workflow.quickInput.productName.trim()
    if (fromQuick) return fromQuick

    const heading = workflow.debugPrdText.match(/^#\s+(.+)$/m)
    if (heading?.[1]?.trim()) return heading[1].trim()

    const pastedHeading = workflow.pastePairInput.prd.match(/^#\s+(.+)$/m)
    if (pastedHeading?.[1]?.trim()) return pastedHeading[1].trim()

    return `未命名方案 · ${nowLabel()}`
  }

  let lastSavedContentTick = workflow.contentTick
  let lastSavedDocWriteTick = documents.contentWriteTick

  function buildPayload(): SolutionSavePayload {
    return {
      title: computeTitle(),
      mode: workflow.entryMode ?? '',
      stage: workflow.progressStage,
      state: toStatePayload(workflow.snapshot()),
      content_changed:
        workflow.contentTick !== lastSavedContentTick ||
        documents.contentWriteTick !== lastSavedDocWriteTick,
    }
  }

  async function saveNow(): Promise<boolean> {
    if (!hasContent.value) return true

    const payload = buildPayload()
    const contentTickAtSend = workflow.contentTick
    const docWriteTickAtSend = documents.contentWriteTick

    try {
      if (currentId.value === null) {
        // 孤儿方案最后一道闸：无入口模式说明会话已作废
        if (workflow.entryMode === null) return true
        const created = await backend().solutions.create(payload)
        currentId.value = created.id
        mergeIntoList(created, true)
        documents.attach(created.id)
      } else {
        const targetId = currentId.value
        const updated = await backend().solutions.update(targetId, payload)
        if (updated === null) {
          currentId.value = null
          removeFromList(targetId)
          saveError.value = '该方案已被删除，后续内容将另存为新方案'
          return true
        }
        if (currentId.value !== targetId) return true
        mergeIntoList(updated)
        documents.attach(targetId)
      }
      saveError.value = ''
      lastSavedContentTick = contentTickAtSend
      lastSavedDocWriteTick = docWriteTickAtSend
      return true
    } catch (error) {
      saveError.value = error instanceof Error ? error.message : '保存失败'
      return false
    }
  }

  // ------------------------------------------------------------------
  // 列表维护
  // ------------------------------------------------------------------

  function mergeIntoList(summary: SolutionSummary, toTop = false): void {
    const index = items.value.findIndex((item) => item.id === summary.id)
    if (index < 0) {
      items.value.unshift(summary)
      return
    }
    if (!toTop) {
      items.value.splice(index, 1, summary)
      return
    }
    items.value.splice(index, 1)
    items.value.unshift(summary)
  }

  function removeFromList(id: number): void {
    items.value = items.value.filter((item) => item.id !== id)
  }

  async function loadList(): Promise<void> {
    loading.value = true
    try {
      items.value = await backend().solutions.list()
      loaded.value = true
    } catch (error) {
      saveError.value = error instanceof Error ? error.message : '无法获取方案列表'
    } finally {
      loading.value = false
    }
  }

  // ------------------------------------------------------------------
  // 对外动作
  // ------------------------------------------------------------------

  function detachActiveRun(): void {
    // runs.detach() 原子中止全部连接 + 停计时器 + 清游标 + 清压制位 + 重置预览
    runs.detach()
  }

  async function refreshTurns(): Promise<void> {
    const id = currentId.value
    if (id === null) return
    const epoch = sessionEpoch.value
    try {
      const turns = await backend().solutions.fetchTurns(id)
      if (sessionEpoch.value !== epoch) return
      workflow.setTurns(turns)
    } catch {
      // 拉取失败不清空既有镜像
    }
  }

  async function clearChatThread(stage: ChatStage): Promise<void> {
    const id = currentId.value
    workflow.dropChatThread(stage)
    if (id === null) return
    try {
      await backend().solutions.clearTurns(id, stage)
    } catch {
      await refreshTurns()
    }
  }

  /**
   * 同时冲盘方案快照与文档手改两条保存队列（切换方案 / 离开页面唯一冲盘入口）。
   */
  async function flushAll(): Promise<void> {
    await flushPendingSave()
    await documents.flushPendingSave()
  }

  /**
   * 打开一份已有方案：按原子序冲盘 → 拉详情 → 退订/升代次/清临时态 → 回填快照/轮次/文档。
   */
  async function openSolution(id: number): Promise<boolean> {
    await flushAll()
    saver.clearTimer()
    const token = ++openToken
    loading.value = true
    saveError.value = ''
    try {
      const detail = await backend().solutions.get(id)
      if (token !== openToken) return false

      const parsed = normalizeSessionSnapshot(fromStatePayload(detail.state))
      if (!parsed) return false

      detachActiveRun()
      sessionEpoch.value += 1
      const epoch = sessionEpoch.value
      notifySessionSwitch()

      currentId.value = detail.id
      workflow.applySnapshot(parsed.session, parsed.downgrade, detail.id)

      const turns = await backend().solutions.fetchTurns(detail.id)
      if (sessionEpoch.value !== epoch) return false
      workflow.setTurns(turns)

      await documents.loadAll(detail.id)
      if (sessionEpoch.value !== epoch) return false
      return true
    } catch (error) {
      if (token !== openToken) return false
      if (error instanceof SolutionNotFoundError) {
        currentId.value = null
        saveError.value = error.message
        return false
      }
      saveError.value = error instanceof Error ? error.message : '无法读取该方案'
      return false
    } finally {
      if (token === openToken) loading.value = false
    }
  }

  /** 开一份新方案：冲盘 → 退订 → 升代次 → 清临时态 → 重置会话 */
  async function startNew(): Promise<void> {
    await flushAll()
    openToken += 1
    saver.cancel({ clearDirty: true })
    detachActiveRun()
    sessionEpoch.value += 1
    notifySessionSwitch()
    currentId.value = null
    saveError.value = ''
    workflow.reset()
  }

  /** 删除一份方案；若删的正是当前打开的，则原子回到新建态 */
  async function remove(id: number): Promise<void> {
    try {
      await backend().solutions.delete(id)
      removeFromList(id)
      if (currentId.value === id) {
        openToken += 1
        saver.cancel({ clearDirty: true })
        detachActiveRun()
        sessionEpoch.value += 1
        notifySessionSwitch()
        currentId.value = null
        workflow.reset()
      }
    } catch (error) {
      saveError.value = error instanceof Error ? error.message : '删除方案失败'
    }
  }

  /** 立即保存方案快照并等待保存链排空 */
  async function flushPendingSave(): Promise<void> {
    await nextTick()
    await saver.flush()
  }

  function hasPendingSave(): boolean {
    return saver.hasPending()
  }

  // ------------------------------------------------------------------
  // 自动保存：订阅 workflow 与 documents 的变更计数
  // ------------------------------------------------------------------

  let lastSeenRestoreTick = workflow.restoreTick

  watch(
    [
      () => workflow.changeTick,
      () => workflow.contentTick,
      () => documents.contentWriteTick,
    ],
    () => {
      if (workflow.restoreTick !== lastSeenRestoreTick) {
        lastSeenRestoreTick = workflow.restoreTick
        lastSavedContentTick = workflow.contentTick
        lastSavedDocWriteTick = documents.contentWriteTick
        saver.cancel({ clearDirty: true })
        return
      }

      if (!hasContent.value && currentId.value === null) return

      saver.markDirty()
    },
  )

  /**
   * 侧边栏阶段即时同步：推进阶段（如文档刚生成完毕进入审阅页）后不等 1.5s 防抖保存回包，
   * 先在内存更新当前方案在列表中的 `stage`，随后 `saveNow()` 仍以服务端返回为准落盘对齐。
   * 切方案加载期间（`loading` 为真）与新建态（`currentId === null`）跳过，避免串写。
   */
  watch(
    () => workflow.progressStage,
    (stage) => {
      const id = currentId.value
      if (id === null || loading.value) return
      const index = items.value.findIndex((item) => item.id === id)
      if (index < 0) return
      const existing = items.value[index]
      if (!existing || existing.stage === stage) return
      items.value.splice(index, 1, { ...existing, stage })
    },
  )

  function modeLabel(mode: string): string {
    const display = entryModeForDisplay(mode === '' ? null : (mode as EntryMode))
    return entrySpecForDisplay(display).copy.modeLabel
  }

  function stageLabel(stage: string): string {
    return STAGE_LABELS[stage] ?? '进行中'
  }

  return {
    // 状态
    items,
    currentId,
    sessionEpoch,
    loaded,
    loading,
    saving,
    saveError,
    hasContent,
    refreshTurns,
    clearChatThread,
    isPersisted,
    // 动作
    loadList,
    openSolution,
    startNew,
    remove,
    flushPendingSave,
    flushAll,
    hasPendingSave,
    onSessionSwitch,
    // 展示辅助
    modeLabel,
    stageLabel,
  }
})
