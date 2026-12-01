<script setup lang="ts">
/**
 * 任务监控（v4.5 T5-1）：看现场 + 能干预。
 *
 * 三条交互纪律：
 * 1. **「卡死」由后端判定**。前端只负责把它画红——浏览器与服务器时钟有偏差，
 *    自己算会让「列表说卡死」与「点取消时说还在跑」互相矛盾。判据与概览页的
 *    卡死数同源（执行中且：租约已过期 或 停更超过阈值）。
 * 2. **取消要二次确认**。它是不可逆的：文档任务不会保留半截正文。
 * 3. **`cancelled=false` 不是错误**。它表示任务在点击前刚好结束，
 *    页面要说清「不用取消了」，而不是弹一个红色失败。
 *
 * 「卡死」标签（票 #89）：概览页的卡死数点进来就落在这里。筛选由**后端**做
 * （`?stuck=true`，与卡死数同一个 SQL 判据），前端不拿一页列表再自己过滤——
 * 那样会漏掉翻页之外的卡死任务，点进来的列表也就不是「只含卡死任务」。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'

import AdminModal from '@/components/AdminModal.vue'
import PageHeader from '@/components/PageHeader.vue'
import { formatDuration, formatLocalTime } from '@/format'

import {
  cancelJob,
  cancelStuckJobs,
  fetchJobs,
  messageOf,
  toResult,
  type AdminJob,
} from '@/services/adminService'

type TabKey = 'active' | 'failed' | 'stuck' | 'all'

const TABS: { key: TabKey; label: string }[] = [
  { key: 'active', label: '在飞任务' },
  { key: 'failed', label: '最近失败' },
  // 从概览页的「卡死数」点进来时落在这一页：只含卡死任务，筛选在服务端做
  { key: 'stuck', label: '卡死' },
  { key: 'all', label: '全部' },
]

const KIND_LABELS: Record<string, string> = {
  prd: 'PRD',
  api_docs: 'API 文档',
  prompts: '提示词',
  optimize: '优化',
  clarify: '澄清改写',
  auto_clarify: 'AI 自行澄清',
  review: '重新审核',
  review_fix: '按结论修复',
  chat: '对话',
}

const KIND_OPTIONS = [
  { value: '', label: '全部类型' },
  { value: 'prd', label: 'PRD' },
  { value: 'api_docs', label: 'API 文档' },
  { value: 'prompts', label: '提示词' },
  { value: 'optimize', label: '优化' },
  { value: 'clarify', label: '澄清改写' },
  { value: 'auto_clarify', label: 'AI 自行澄清' },
  { value: 'review', label: '重新审核' },
  { value: 'review_fix', label: '按结论修复' },
  { value: 'chat', label: '对话' },
]

/**
 * 标签页的初始落点：概览页点「卡死数」时会带 `?stuck=1` 进来。
 *
 * 用真 router 的 query，而不是另开一个页面：概览与任务监控是同一份数据的两屏，
 * 「点进去看列表」只是换一个筛选条件。页面内切标签**不改 URL**（沿用既有行为），
 * 但若外部再次导航到 `?stuck=1`，下面的 watch 会把标签切回「卡死」。
 */
const route = useRoute()

/** 落点判定只写一处：query 带 `stuck=1` 就是「卡死」标签，否则默认「在飞」 */
function tabFromQuery(query: Record<string, unknown> | undefined): TabKey {
  return query?.stuck === '1' ? 'stuck' : 'active'
}

const tab = ref<TabKey>(tabFromQuery(route?.query))
const username = ref('')
const kind = ref('')

const jobs = ref<AdminJob[]>([])
const total = ref(0)
const loading = ref(true)
const error = ref('')
const notice = ref('')

/** 正在查看详情的任务。详情走弹窗，不再往表格里插一行 */
const openedJob = ref<AdminJob | null>(null)
/** 待确认取消的任务；用面板而不是 confirm()，后者没法说明后果 */
const pendingCancel = ref<AdminJob | null>(null)
const cancelling = ref(false)
const bulkCancelling = ref(false)

/** 自动刷新默认关：打开页面先拿一份快照，需要时再开「每 10 秒刷新」 */
const autoRefresh = ref(false)
let timer: ReturnType<typeof setInterval> | null = null

const stuckCount = computed(() => jobs.value.filter((job) => job.is_stuck).length)

const filtered = computed(() => Boolean(username.value.trim() || kind.value))

const emptyText = computed(() => {
  if (filtered.value) return '没有符合筛选条件的任务'
  if (tab.value === 'active') return '当前没有在途任务（排队中 / 执行中 / 取消中）'
  if (tab.value === 'failed') return '最近没有失败任务'
  if (tab.value === 'stuck') return '当前没有卡死任务（执行中且租约过期 / 停更超阈值的任务）'
  return '还没有任何任务'
})

async function load(silent = false) {
  if (!silent) loading.value = true
  error.value = ''
  try {
    const page = await fetchJobs({
      // 七态（票 #84）：在途是三个值，后端接受逗号分隔；「卡死」走独立布尔参数 stuck=true，不把 'stuck' 当状态传。
      status:
        tab.value === 'all' || tab.value === 'stuck'
          ? ''
          : tab.value === 'active'
            ? 'pending,running,cancelling'
            : tab.value,
      username: username.value.trim(),
      kind: kind.value,
      // 卡死标签只向后端要卡死任务（服务端判据），与其他标签共用同一个列表接口
      stuck: tab.value === 'stuck',
      limit: 100,
    })
    jobs.value = page.items
    total.value = page.total
  } catch (err) {
    error.value = messageOf(err)
  } finally {
    if (!silent) loading.value = false
  }
}

onMounted(load)
onUnmounted(stopTimer)

/** 外部再次导航到 `?stuck=1` 时切回「卡死」标签（页面内切标签不改 URL） */
watch(
  () => route?.query?.stuck,
  (value) => {
    if (value === '1') selectTab('stuck')
  },
)

function selectTab(next: TabKey) {
  if (tab.value === next) return
  tab.value = next
  openedJob.value = null
  pendingCancel.value = null
  load()
}

function applyFilters() {
  openedJob.value = null
  load()
}

function resetFilters() {
  username.value = ''
  kind.value = ''
  openedJob.value = null
  load()
}

function onAutoRefreshChange(event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  autoRefresh.value = checked
  stopTimer()
  if (checked) timer = setInterval(() => void load(true), 10_000)
}

function stopTimer() {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

async function onConfirmCancel() {
  const job = pendingCancel.value
  if (!job || cancelling.value) return

  cancelling.value = true
  const result = await toResult(() => cancelJob(job.id))
  cancelling.value = false
  pendingCancel.value = null

  if (!result.ok) {
    sayFail(result.message)
    return
  }
  if (result.value.cancelled) sayOk(`已取消任务 #${job.id}（${job.owner_name}）`)
  else sayOk(`任务 #${job.id} 已经结束了，无需取消`)
  await load(true)
}

const confirmCancelStuck = ref(false)

async function onConfirmCancelStuck() {
  if (bulkCancelling.value) return
  bulkCancelling.value = true
  const result = await toResult(() => cancelStuckJobs())
  bulkCancelling.value = false
  confirmCancelStuck.value = false

  if (!result.ok) {
    sayFail(result.message)
    return
  }
  sayOk(
    result.value.cancelled
      ? `已取消 ${result.value.cancelled} 个卡死任务`
      : '当前没有卡死任务',
  )
  await load(true)
}

function sayOk(text: string) {
  notice.value = text
  error.value = ''
}

/** 显示一条**已经取好**的错误文案（不要再套 `messageOf`，见 UsersView 的同名说明） */
function sayFail(text: string) {
  error.value = text
  notice.value = ''
}

// 耗时与时间读数均走 `@/format`（见 `formatDuration` / `formatLocalTime`）——
// 同一个后台里同一份数据不该出现多种读法。

/**
 * 任务七态的文案（票 #84，与后端 `status` 一一对应）。
 *
 * 这里**只按状态**取文案：被取代与已取消是两个值、两个词，绝不合并成「失败」。
 * 错误码只解释失败原因，不参与状态判断——这正是 #84 要拆掉的旧口径。
 */
const STATUS_LABELS: Record<string, string> = {
  pending: '排队中',
  running: '运行中',
  cancelling: '取消中',
  succeeded: '已定稿',
  failed: '失败',
  superseded: '被取代',
  cancelled: '已取消',
}

function statusLabel(job: AdminJob): string {
  if (job.status === 'running' && job.is_stuck) {
    return `已卡死 ${job.stuck_minutes} 分钟`
  }
  return STATUS_LABELS[job.status] ?? job.status
}

function statusClass(job: AdminJob): string {
  if (job.status === 'running') return job.is_stuck ? 'text-danger-fg' : 'text-success-fg'
  if (job.status === 'pending' || job.status === 'cancelling') return 'text-subtle'
  if (job.status === 'failed') return 'text-danger-fg'
  if (job.status === 'cancelled' || job.status === 'superseded') return 'text-subtle'
  return 'text-muted'
}

/** 状态小方块。方块比字符「●」更容易和这套硬边视觉对齐 */
function dotClass(job: AdminJob): string {
  if (job.status === 'running') return job.is_stuck ? 'bg-danger' : 'bg-[var(--ui-sky)]'
  if (job.status === 'failed') return 'bg-danger'
  if (job.status === 'succeeded') return 'bg-muted'
  return 'bg-line'
}

function kindLabel(value: string): string {
  return KIND_LABELS[value] ?? value
}

function totalTokens(job: AdminJob): string {
  return (job.prompt_tokens + job.completion_tokens).toLocaleString()
}
</script>

<template>
  <div class="space-y-5">
    <!-- 页头 + 全局动作 -->
    <PageHeader title="任务监控">
      <template #actions>
        <button type="button" class="brut-btn brut-btn-xs" @click="load()">刷新</button>
        <label
          class="flex items-center gap-1.5 border border-brut bg-field px-2 py-1 text-xs font-bold text-ink"
        >
          <input
            type="checkbox"
            class="brut-check"
            :checked="autoRefresh"
            @change="onAutoRefreshChange"
          />
          自动刷新（10 秒）
        </label>
        <!-- 「在飞」与「卡死」两页都显示：前者是预防性清理，后者是概览页点进来的
             现场。失败页不显示——那里没有 running 数据，按钮会一直是（0），
             反而让人以为「没有卡死任务」，而真正该清理的可能在别处。 -->
        <button
          v-if="tab === 'active' || tab === 'stuck'"
          type="button"
          class="brut-btn brut-btn-xs"
          :class="stuckCount > 0 ? 'brut-btn-danger' : ''"
          :disabled="bulkCancelling || stuckCount === 0"
          @click="confirmCancelStuck = true"
        >
          {{ bulkCancelling ? '清理中…' : `取消全部卡死（${stuckCount}）` }}
        </button>
      </template>

      <template #desc>
        <p>卡死 = 执行中，且租约已过期或进度长时间未更新。取消在下一个可中断点生效。</p>
      </template>
    </PageHeader>

    <p v-if="notice" class="brut-note brut-note-ok">{{ notice }}</p>
    <p v-if="error" class="brut-note brut-note-fail">{{ error }}</p>

    <!-- 筛选 + 标签页 -->
    <section class="brut-card">
      <form class="flex flex-wrap items-end gap-3 px-4 py-3" @submit.prevent="applyFilters">
        <label class="block w-40">
          <span class="brut-label">用户名</span>
          <input v-model="username" type="text" class="brut-field" placeholder="模糊匹配" />
        </label>
        <label class="block w-36">
          <span class="brut-label">类型</span>
          <select v-model="kind" class="brut-field">
            <option v-for="option in KIND_OPTIONS" :key="option.value" :value="option.value">
              {{ option.label }}
            </option>
          </select>
        </label>
        <button type="submit" class="brut-btn brut-btn-primary">查询</button>
        <button type="button" class="brut-btn" @click="resetFilters">重置</button>

        <span class="ml-auto self-center font-mono text-xs text-subtle">共 {{ total }} 条</span>
      </form>

      <div class="flex flex-wrap items-center gap-2 border-t border-line px-4 py-2.5">
        <div class="brut-seg">
          <button
            v-for="item in TABS"
            :key="item.key"
            type="button"
            :aria-pressed="tab === item.key"
            @click="selectTab(item.key)"
          >
            {{ item.label }}
          </button>
        </div>
        <span v-if="stuckCount > 0" class="brut-tag brut-tag-danger">
          {{ stuckCount }} 个卡死
        </span>
      </div>
    </section>

    <!-- 列表 -->
    <section class="brut-card-lg overflow-hidden">
      <div v-if="loading" class="px-4 py-8 text-sm text-subtle">加载中…</div>

      <div v-else class="overflow-x-auto">
        <table class="brut-table min-w-[860px]">
          <thead>
            <tr>
              <th>状态</th>
              <th>用户</th>
              <th>类型</th>
              <th>阶段</th>
              <th class="col-num">耗时</th>
              <th class="col-num">Token</th>
              <th>最后更新</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="job in jobs" :key="job.id" :class="job.is_stuck ? 'bg-danger-surface' : ''">
              <td>
                <span class="flex items-center gap-1.5">
                  <span class="inline-block h-2.5 w-2.5 border border-brut" :class="dotClass(job)"></span>
                  <span class="text-xs font-bold" :class="statusClass(job)">
                    {{ statusLabel(job) }}
                  </span>
                </span>
              </td>
              <td class="font-bold text-ink">{{ job.owner_name }}</td>
              <td>
                <span class="brut-tag brut-tag-slab">{{ kindLabel(job.kind) }}</span>
              </td>
              <td class="font-mono text-xs">{{ job.phase || '—' }}</td>
              <td class="tnum col-num">{{ formatDuration(job.duration_seconds) }}</td>
              <td class="tnum col-num">
                {{ totalTokens(job) }}
                <span v-if="job.cached_input_tokens > 0" class="block text-[11px] text-subtle">
                  缓存 {{ job.cached_input_tokens.toLocaleString() }}
                </span>
              </td>
              <td class="tnum text-xs">{{ formatLocalTime(job.updated_at) }}</td>
              <td>
                <div class="flex flex-wrap items-center gap-1.5">
                  <!-- 详情进弹窗：就地插一行会把整张表的列宽重新算一遍，
                       8 列里被撑开的那一列会把其它行也带歪 -->
                  <button type="button" class="brut-btn brut-btn-xs" @click="openedJob = job">
                    详情
                  </button>
                  <button
                    v-if="job.status === 'pending' || job.status === 'running'"
                    type="button"
                    class="brut-btn brut-btn-xs border-danger-line text-danger-fg"
                    @click="pendingCancel = job"
                  >
                    取消
                  </button>
                  <button
                    v-else-if="job.status === 'cancelling'"
                    type="button"
                    class="brut-btn brut-btn-xs"
                    disabled
                  >
                    取消中…
                  </button>
                </div>
              </td>
            </tr>

            <tr v-if="!jobs.length">
              <td colspan="8" class="px-4 py-10 text-center text-sm text-subtle">
                {{ emptyText }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 详情：错误原因 / 时间线 / Token 明细 -->
    <AdminModal
      :open="Boolean(openedJob)"
      :title="`任务 #${openedJob?.id ?? ''}`"
      size="md"
      @close="openedJob = null"
    >
      <template #subtitle>
        <p v-if="openedJob" class="mt-1 text-xs text-subtle">
          {{ openedJob.owner_name }} · {{ kindLabel(openedJob.kind) }} ·
          {{ statusLabel(openedJob) }} · {{ openedJob.phase || '无阶段' }}
        </p>
      </template>

      <dl v-if="openedJob" class="grid gap-x-6 gap-y-2 sm:grid-cols-2">
        <div class="flex gap-2">
          <dt class="kicker w-20 shrink-0 pt-0.5">创建时间</dt>
          <dd class="tnum text-xs text-ink">{{ formatLocalTime(openedJob.created_at) }}</dd>
        </div>
        <div class="flex gap-2">
          <dt class="kicker w-20 shrink-0 pt-0.5">最后更新</dt>
          <dd class="tnum text-xs text-ink">{{ formatLocalTime(openedJob.updated_at) }}</dd>
        </div>
        <div class="flex gap-2">
          <dt class="kicker w-20 shrink-0 pt-0.5">输入 Token</dt>
          <dd class="tnum text-xs text-ink">{{ openedJob.prompt_tokens.toLocaleString() }}</dd>
        </div>
        <div class="flex gap-2">
          <dt class="kicker w-20 shrink-0 pt-0.5">缓存命中</dt>
          <dd class="tnum text-xs text-ink">
            {{ (openedJob.cached_input_tokens ?? 0).toLocaleString() }}
          </dd>
        </div>
        <div class="flex gap-2">
          <dt class="kicker w-20 shrink-0 pt-0.5">输出 Token</dt>
          <dd class="tnum text-xs text-ink">
            {{ openedJob.completion_tokens.toLocaleString() }}
          </dd>
        </div>
        <div class="flex gap-2">
          <dt class="kicker w-20 shrink-0 pt-0.5">错误码</dt>
          <dd class="tnum text-xs text-ink">{{ openedJob.error_code || '—' }}</dd>
        </div>
        <div class="flex gap-2">
          <dt class="kicker w-20 shrink-0 pt-0.5">耗时</dt>
          <dd class="tnum text-xs text-ink">{{ formatDuration(openedJob.duration_seconds) }}</dd>
        </div>
      </dl>

      <div v-if="openedJob?.error_message" class="mt-3">
        <p class="kicker">错误说明</p>
        <p class="mt-1 border-l-4 border-danger-line pl-2 text-xs break-all text-danger-fg">
          {{ openedJob.error_message }}
        </p>
      </div>

      <p v-if="openedJob?.is_stuck" class="brut-note brut-note-warn mt-3">
        已停更 {{ openedJob.stuck_minutes }} 分钟，判定为卡死。
      </p>
    </AdminModal>

    <!-- 取消确认。用弹窗而不是 confirm()：要说明「文档任务不保留半截正文」这个后果 -->
    <AdminModal
      :open="Boolean(pendingCancel)"
      :title="`取消任务 #${pendingCancel?.id ?? ''}`"
      size="sm"
      tone="danger"
      @close="pendingCancel = null"
    >
      <template #subtitle>
        <p v-if="pendingCancel" class="mt-1 text-xs text-subtle">
          {{ pendingCancel.owner_name }} · {{ kindLabel(pendingCancel.kind) }}
        </p>
      </template>

      <p class="text-sm text-body">
        任务在下一个可中断点停下；已生成的部分内容会留在任务记录里，不会写入文档新版本。
      </p>

      <template #footer>
        <button
          type="button"
          class="brut-btn brut-btn-danger"
          :disabled="cancelling"
          @click="onConfirmCancel"
        >
          {{ cancelling ? '取消中…' : '确认取消' }}
        </button>
        <button type="button" class="brut-btn" @click="pendingCancel = null">返回</button>
      </template>
    </AdminModal>

    <!-- 批量清理卡死任务二次确认 -->
    <AdminModal
      :open="confirmCancelStuck"
      :title="`取消全部卡死任务（${stuckCount}）`"
      size="sm"
      tone="danger"
      @close="confirmCancelStuck = false"
    >
      <p class="text-sm text-body">
        将批量取消服务端当前判定的全部卡死任务；已生成的部分内容留在任务记录里，不会写入文档新版本。
      </p>

      <template #footer>
        <button
          type="button"
          class="brut-btn brut-btn-danger"
          :disabled="bulkCancelling"
          @click="onConfirmCancelStuck"
        >
          {{ bulkCancelling ? '清理中…' : '确认清理' }}
        </button>
        <button type="button" class="brut-btn" @click="confirmCancelStuck = false">取消</button>
      </template>
    </AdminModal>
  </div>
</template>
