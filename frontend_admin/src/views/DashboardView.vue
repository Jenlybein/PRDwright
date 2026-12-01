<script setup lang="ts">
/**
 * 概览页：总量数字 + 按日趋势 + 用户排行。
 *
 * 这一页回答两个不同的问题
 * ------------------------
 * - **卡片**回答「一共多少」：从开天辟地到此刻的累计。
 * - **趋势图**回答「在变好还是变坏」：每天多少、失败率涨没涨。
 *
 * 只有卡片时，你知道一共跑了 10 万次，但看不出「昨天突然掉了」——
 * 而后者才是需要立刻知道的事。
 *
 * 三个刻意的取舍
 * --------------
 * 1. **时区偏移由浏览器传**。后端存 UTC，按 UTC 分组会让东八区的「昨晚」出现在
 *    「今天」那一格。服务端不猜客户端时区（猜错会整体错位，且错得很隐蔽）。
 * 2. **失败率的分母是「已收尾」任务**，且排除主动取消 / 被顶替——它们同样是
 *    `failed` 状态，但成因不是「模型坏了」。这个口径在后端算，前端只显示。
 * 3. **空数据不画空图**。全员为 0 时给一句明确文案：一张什么都没有的图
 *    看起来像「页面坏了」，而不是「这段时间确实没人用」。
 *
 * 四个数字（票 #89）
 * -----------------
 * 总量卡片回答「一共多少」，四个数字回答「此刻有没有在恶化」——排队数、
 * 成功率、平均耗时、卡死数各带一句口径说明。**四个数都由后端查询直接给出**，
 * 这一页只做展示与格式换算：前端手里的是一页列表，由它加总会漏掉翻页之外的行，
 * 成功率这类口径写两遍也必然漂移。卡死数可点，点进去是任务监控页的「卡死」标签
 * （只含卡死任务，筛选同样在服务端做）。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import PageHeader from '@/components/PageHeader.vue'
import { formatDuration } from '@/format'
import {
  fetchDailyStats,
  fetchStats,
  fetchTopUsers,
  messageOf,
  type AdminDailyStat,
  type AdminStats,
  type AdminTopUser,
} from '@/services/adminService'

const stats = ref<AdminStats | null>(null)
const daily = ref<AdminDailyStat[]>([])
/** 区间汇总由后端给：失败率若在前端再算一遍，就成了同一口径的两套实现 */
const rangeSummary = ref<AdminDailyStat | null>(null)
const topUsers = ref<AdminTopUser[]>([])
const loading = ref(true)
const error = ref('')

/** 趋势的天数窗口 */
const days = ref(7)
/** 当前看的指标：生成数 / Token / 失败率 */
const metric = ref<'tasks' | 'tokens' | 'failure'>('tasks')
/** 当前悬停 / 聚焦预览的日期 */
const hoveredDay = ref<string | null>(null)
/** 当前点击固定（锁定）的日期；悬停其他柱体时临时预览，移开后回显固定日 */
const pinnedDay = ref<string | null>(null)
/** 当前展示明细的日期：悬停/聚焦优先，其次显示点击固定的日期 */
const activeDay = computed(() => hoveredDay.value ?? pinnedDay.value)

function togglePinnedDay(day: string): void {
  pinnedDay.value = pinnedDay.value === day ? null : day
}

watch([days, metric], () => {
  hoveredDay.value = null
  pinnedDay.value = null
})

const METRICS = [
  { key: 'tasks' as const, label: '生成数' },
  { key: 'tokens' as const, label: 'Token' },
  { key: 'failure' as const, label: '失败率' },
]

const DAY_OPTIONS = [7, 14, 30]

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [platform, dailyRows, ranking] = await Promise.all([
      fetchStats(),
      fetchDailyStats(days.value),
      fetchTopUsers(10),
    ])
    stats.value = platform
    daily.value = dailyRows.items
    rangeSummary.value = dailyRows.summary
    topUsers.value = ranking
  } catch (err) {
    error.value = messageOf(err)
  } finally {
    loading.value = false
  }
}

/**
 * 只换天数时**只重拉趋势**：卡片与排行与天数无关，一起拉等于白白多发两个请求，
 * 而用户连点「7 天 / 30 天」时会把这个浪费放大好几倍。
 */
watch(days, async () => {
  try {
    const rows = await fetchDailyStats(days.value)
    daily.value = rows.items
    rangeSummary.value = rows.summary
  } catch (err) {
    error.value = messageOf(err)
  }
})

/** 数字卡片。总数与成功数放在一起，成功率才不用心算 */
const cards = [
  { key: 'user_count' as const, label: '注册用户', hint: '含已停用' },
  { key: 'admin_count' as const, label: '管理员', hint: '可进后台' },
  { key: 'task_count' as const, label: '生成任务', hint: '含失败' },
  { key: 'succeeded_count' as const, label: '已定稿', hint: '任务成功收尾' },
  { key: 'prompt_tokens' as const, label: '输入 Token', hint: '累计' },
  { key: 'completion_tokens' as const, label: '输出 Token', hint: '累计' },
]

const router = useRouter()

/**
 * 成功率：后端给的是 0-1 的比率（口径已在后端定死），这里只做百分比换算。
 *
 * `null` 显示「—」而不是 0.0%：它表示「还没有任何已收尾任务」，
 * 0% 会被读成「全都失败了」——这是两个完全不同的结论。
 */
const successRateText = computed(() => {
  const rate = stats.value?.success_rate
  return rate === null || rate === undefined ? '—' : `${(rate * 100).toFixed(1)}%`
})

/** 平均耗时：后端给秒数（只在已收尾任务上算），这里换算成人读时长 */
const avgDurationText = computed(() => {
  const seconds = stats.value?.avg_duration_seconds
  return seconds === null || seconds === undefined ? '—' : formatDuration(seconds)
})

/** KV 缓存命中率：累计缓存命中输入 Token / 累计输入 Token；尚无输入 Token 时显示「—」 */
const cacheHitRateText = computed(() => {
  const prompt = stats.value?.prompt_tokens ?? 0
  const cached = stats.value?.cached_input_tokens ?? 0
  if (prompt <= 0) return '—'
  return `${((cached / prompt) * 100).toFixed(1)}%`
})

/**
 * 卡死数可点：跳到任务监控页的「卡死」标签。
 *
 * `stuck=1` 是**服务端筛选**的开关（与概览页的卡死数同一个 SQL 判据），
 * 不是把任务列表拉回来再在前端过滤：列表有分页上限，前端过滤会少掉翻页之外的行。
 */
function openStuckJobs() {
  void router.push({ name: 'jobs', query: { stuck: '1' } })
}

/** 这段时间内一条业务数据都没有——用于决定显示空态而不是空图 */
const isEmpty = computed(() =>
  daily.value.every((row) => row.task_count === 0 && row.prompt_tokens === 0),
)

/** 柱状图的一根柱 */
interface Bar {
  day: string
  /** 横轴标签，30 天时只显示一部分，否则会挤成一团 */
  label: string
  /** 柱身总高百分比 0-100 */
  height: number
  /** 柱内分段（自下而上渲染）：用来表达「其中多少是失败」 */
  segments: { cls: string; height: number }[]
  /** 柱顶/悬停的说明 */
  caption: string
  /** 失败率这类可能没有值的指标，用空柱表示 */
  empty: boolean
}

/** 横轴标签策略：7 天全显；14 天步长 2；30 天步长 6 且强制保留首尾（含今天），避免末尾重叠 */
function axisLabel(index: number, total: number, day: string): string {
  if (total <= 7) return day.slice(5)
  const last = total - 1
  if (index === 0 || index === last) return day.slice(5)
  if (total <= 14) {
    if (index === last - 1) return ''
    return index % 2 === 0 ? day.slice(5) : ''
  }
  if (last - index <= 2) return ''
  return index % 6 === 0 ? day.slice(5) : ''
}

/** 轻量紧凑数字（Y 轴刻度用，避免 1,234,567 撑爆左轴） */
function formatAxisNumber(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1).replace(/\.0$/, '')}M`
  if (n >= 10_000) return `${Math.round(n / 1000)}k`
  if (n >= 1_000) return `${(n / 1000).toFixed(1).replace(/\.0$/, '')}k`
  return String(Math.round(n))
}

/** Y 轴三档刻度（顶 / 中 / 底）：让柱体高度具备绝对量级参照 */
const yAxisTicks = computed<[string, string, string]>(() => {
  const rows = daily.value
  if (metric.value === 'failure') {
    return ['100%', '50%', '0%']
  }
  if (metric.value === 'tokens') {
    const max = Math.max(1, ...rows.map((r) => r.prompt_tokens + r.completion_tokens))
    return [formatAxisNumber(max), formatAxisNumber(max / 2), '0']
  }
  const max = Math.max(1, ...rows.map((r) => r.task_count))
  return [formatAxisNumber(max), formatAxisNumber(max / 2), '0']
})

/** 当前指标下每根柱的画法 */
const bars = computed<Bar[]>(() => {
  const rows = daily.value
  const totalRows = rows.length

  if (metric.value === 'tasks') {
    const max = Math.max(1, ...rows.map((r) => r.task_count))
    return rows.map((row, index) => {
      const other = Math.max(0, row.task_count - row.succeeded_count - row.failed_count)
      const total = row.task_count
      return {
        day: row.day,
        label: axisLabel(index, totalRows, row.day),
        height: (total / max) * 100,
        // 顺序即渲染顺序（自上而下）：失败置顶、成功垫底。
        // 成功在底、失败在上，是柱状图的默认读法——「坏的那部分长在最上面」一眼可见。
        segments: total
          ? [
              { cls: 'bg-danger', height: (row.failed_count / total) * 100 },
              // 已取消 / 被取代各有自己的颜色：两者不能并成一个「未收尾」
              { cls: 'bg-subtle', height: (row.cancelled_count / total) * 100 },
              { cls: 'bg-line', height: (row.superseded_count / total) * 100 },
              {
                cls: 'bg-muted',
                height: ((other - row.cancelled_count - row.superseded_count) / total) * 100,
              },
              { cls: 'bg-sky', height: (row.succeeded_count / total) * 100 },
            ].filter((seg) => seg.height > 0)
          : [],
        caption: `${row.day}：${total} 个（成功 ${row.succeeded_count}、失败 ${row.failed_count}、已取消 ${row.cancelled_count}、被取代 ${row.superseded_count}）`,
        empty: total === 0,
      }
    })
  }

  if (metric.value === 'tokens') {
    const totals = rows.map((r) => r.prompt_tokens + r.completion_tokens)
    const max = Math.max(1, ...totals)
    return rows.map((row, index) => {
      const total = row.prompt_tokens + row.completion_tokens
      return {
        day: row.day,
        label: axisLabel(index, totalRows, row.day),
        height: (total / max) * 100,
        segments: total ? [{ cls: 'bg-sky', height: 100 }] : [],
        caption: `${row.day}：${total.toLocaleString()} Token`,
        empty: total === 0,
      }
    })
  }

  // 失败率：柱子高度即百分比（0-100 固定刻度，不按最大值缩放）
  return rows.map((row, index) => {
    const rate = row.failure_rate
    return {
      day: row.day,
      label: axisLabel(index, totalRows, row.day),
      height: rate === null ? 0 : rate * 100,
      segments: rate === null ? [] : [{ cls: 'bg-danger', height: 100 }],
      caption:
        rate === null
          ? `${row.day}：没有任务`
          : `${row.day}：${(rate * 100).toFixed(1)}% 失败（${row.failed_count} / ${row.succeeded_count + row.failed_count}）`,
      empty: rate === null,
    }
  })
})

/** 图表右上角即时明细文案（悬停 / 聚焦 / 点击任意柱体更新） */
const activeCaption = computed(() => {
  if (!activeDay.value) return ''
  return bars.value.find((b) => b.day === activeDay.value)?.caption ?? ''
})

/** 区间汇总：直接读后端给的那份，前端不再自己加总 */
const summary = computed(() => {
  const row = rangeSummary.value
  return {
    tasks: row?.task_count ?? 0,
    failed: row?.failed_count ?? 0,
    cancelled: row?.cancelled_count ?? 0,
    superseded: row?.superseded_count ?? 0,
    tokens: (row?.prompt_tokens ?? 0) + (row?.completion_tokens ?? 0),
    // 后端已按「已收尾」为分母算好；null 表示这段区间没有已收尾任务
    rate: row?.failure_rate === null || row?.failure_rate === undefined
      ? null
      : row.failure_rate * 100,
  }
})

/** 排行表里「总 Token」列 */
function totalTokens(row: AdminTopUser): number {
  return row.prompt_tokens + row.completion_tokens
}

function seq(index: number): string {
  return String(index + 1).padStart(2, '0')
}

onMounted(load)
</script>

<template>
  <div class="space-y-5">
    <!-- 页头 -->
    <PageHeader title="平台概览">
      <template #actions>
        <span class="brut-tag brut-tag-sky">累计口径</span>
        <button type="button" class="brut-btn brut-btn-xs" @click="load()">刷新</button>
      </template>

      <template #desc>
        <div class="page-head-desc-grid">
          <p>Token 统计包含失败任务——重试才是最烧钱的部分。</p>
          <p>失败率不含主动取消与被新任务顶替的那些。</p>
        </div>
      </template>
    </PageHeader>

    <p v-if="error" class="brut-note brut-note-fail">{{ error }}</p>

    <div v-else-if="loading" class="brut-card px-4 py-6 text-sm text-subtle">加载中…</div>

    <template v-else>
      <!-- 总量条：紧凑单排 6 格（去掉无语义彩条与装饰编号，把趋势图拉回首屏） -->
      <section v-if="stats" class="brut-card-lg overflow-hidden">
        <div class="grid grid-cols-2 gap-px bg-line sm:grid-cols-3 xl:grid-cols-6">
          <div v-for="card in cards" :key="card.key" class="bg-card px-4 py-3">
            <p class="kicker">{{ card.label }}</p>
            <p class="tnum mt-1.5 text-2xl font-black leading-none text-ink">
              {{ stats[card.key].toLocaleString() }}
            </p>
            <p class="mt-1 text-xs text-subtle">{{ card.hint }}</p>
          </div>
        </div>
      </section>

      <!--
        运行健康度（5 项核心指标）：每个数各带一句口径说明——同一个数字在不同的
        分母下含义完全不同，不写清楚就会被读成「系统很脆弱」或「任务都很慢」。
      -->
      <section v-if="stats" class="brut-card-lg">
        <header
          class="flex flex-wrap items-end justify-between gap-2 border-b border-line px-4 py-3"
        >
          <div>
            <h2 class="text-base font-extrabold tracking-tight text-ink">运行健康度</h2>
          </div>
          <p class="max-w-lg text-xs text-subtle">
            用来提前发现排队积压、失败率上升或任务卡死。5 项指标均由服务端实时聚合，这里只展示、不推算。
          </p>
        </header>

        <div class="grid grid-cols-1 gap-px bg-line sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5">
          <!-- 排队数：当前快照 -->
          <div data-metric="queue" class="bg-card px-4 py-3">
            <p class="kicker">排队数</p>
            <p class="tnum mt-1 text-xl font-black text-ink">
              {{ stats.queue_count.toLocaleString() }}
            </p>
            <p class="mt-1 text-xs text-subtle">
              排队中，含等待退避到期。
            </p>
          </div>

          <!-- 成功率：分母只含已定稿 + 真失败 -->
          <div data-metric="success" class="bg-card px-4 py-3">
            <p class="kicker">成功率</p>
            <p class="tnum mt-1 text-xl font-black text-ink">{{ successRateText }}</p>
            <p class="mt-1 text-xs text-subtle">
              已定稿 /（已定稿 + 真失败），排除被取代与已取消。
            </p>
          </div>

          <!-- 平均耗时：同一批已收尾任务 -->
          <div data-metric="duration" class="bg-card px-4 py-3">
            <p class="kicker">平均耗时</p>
            <p class="tnum mt-1 text-xl font-black text-ink">{{ avgDurationText }}</p>
            <p class="mt-1 text-xs text-subtle">
              已收尾任务从创建到收尾的平均时长，含重试与退避。
            </p>
          </div>

          <!-- 缓存命中率：全管线共享前缀命中收益 -->
          <div data-metric="cache-hit" class="bg-card px-4 py-3">
            <p class="kicker">缓存命中率</p>
            <p class="tnum mt-1 text-xl font-black text-ink">{{ cacheHitRateText }}</p>
            <p class="mt-1 text-xs text-subtle">
              累计命中 {{ (stats.cached_input_tokens ?? 0).toLocaleString() }} / 累计输入（含启用前历史）。
            </p>
          </div>

          <!-- 卡死数：可点，点进去是只含卡死任务的任务列表 -->
          <button
            type="button"
            data-metric="stuck"
            class="bg-card px-4 py-3 text-left transition-colors hover:bg-field sm:col-span-2 lg:col-span-2 xl:col-span-1"
            @click="openStuckJobs"
          >
            <p class="kicker flex items-center justify-between gap-2">
              <span>卡死数</span>
              <span class="text-xs font-bold text-ink underline">查看列表 →</span>
            </p>
            <p
              class="tnum mt-1 text-xl font-black"
              :class="stats.stuck_count > 0 ? 'text-danger-fg' : 'text-ink'"
            >
              {{ stats.stuck_count.toLocaleString() }}
            </p>
            <p class="mt-1 text-xs text-subtle">
              执行中且<b>租约已过期</b>，或停更超过
              <b>{{ stats.stuck_threshold_minutes }} 分钟</b>——由服务端判定，点进去看列表。
            </p>
          </button>
        </div>
      </section>

      <!-- 趋势 -->
      <section class="brut-card-lg">
        <header
          class="flex flex-wrap items-center justify-between gap-3 border-b border-line px-4 py-3"
        >
          <div>
            <h2 class="mt-1 text-base font-extrabold tracking-tight text-ink">按日趋势</h2>
          </div>

          <div class="flex flex-wrap items-center gap-2">
            <!-- 指标切换 -->
            <div class="brut-seg">
              <button
                v-for="item in METRICS"
                :key="item.key"
                type="button"
                :aria-pressed="metric === item.key"
                @click="metric = item.key"
              >
                {{ item.label }}
              </button>
            </div>

            <!-- 天数切换 -->
            <div class="brut-seg">
              <button
                v-for="option in DAY_OPTIONS"
                :key="option"
                type="button"
                :aria-pressed="days === option"
                @click="days = option"
              >
                {{ option }} 天
              </button>
            </div>
          </div>
        </header>

        <!-- 空数据：给文案，不画一张什么都没有的图 -->
        <div v-if="isEmpty" class="px-4 py-14 text-center">
          <p class="text-sm font-bold text-ink">这段时间还没有生成记录</p>
          <p class="mt-1 text-xs text-subtle">等有人开始用，这里会出现每天的趋势。</p>
        </div>

        <template v-else>
          <!-- 汇总：图看趋势，这一排看总量 -->
          <div class="grid grid-cols-2 gap-px border-b-2 border-line bg-line sm:grid-cols-6">
            <div class="bg-card px-4 py-3">
              <p class="kicker">生成</p>
              <p class="tnum mt-1 text-xl font-black text-ink">
                {{ summary.tasks.toLocaleString() }}
              </p>
            </div>
            <div class="bg-card px-4 py-3">
              <p class="kicker">失败</p>
              <p class="tnum mt-1 text-xl font-black text-ink">
                {{ summary.failed.toLocaleString() }}
              </p>
            </div>
            <div class="bg-card px-4 py-3">
              <p class="kicker">已取消</p>
              <p class="tnum mt-1 text-xl font-black text-ink">
                {{ summary.cancelled.toLocaleString() }}
              </p>
            </div>
            <div class="bg-card px-4 py-3">
              <p class="kicker">被取代</p>
              <p class="tnum mt-1 text-xl font-black text-ink">
                {{ summary.superseded.toLocaleString() }}
              </p>
            </div>
            <div class="bg-card px-4 py-3">
              <p class="kicker">失败率</p>
              <p class="tnum mt-1 text-xl font-black text-ink">
                {{ summary.rate === null ? '—' : summary.rate.toFixed(1) + '%' }}
              </p>
            </div>
            <div class="bg-card px-4 py-3">
              <p class="kicker">Token</p>
              <p class="tnum mt-1 text-xl font-black text-ink">
                {{ summary.tokens.toLocaleString() }}
              </p>
            </div>
          </div>

          <!-- 柱状图：带 Y 轴三档参考线 + 可聚焦柱体按钮 + 顶部即时读数条 -->
          <div class="px-4 pt-3">
            <div class="mb-2 flex min-h-5 items-center justify-between gap-2">
              <span class="text-xs text-subtle">
                {{ metric === 'failure' ? '日失败率（0–100%）' : metric === 'tokens' ? '日消耗 Token' : '日生成任务数' }}
              </span>
              <span
                data-testid="trend-readout"
                class="tnum text-xs font-medium"
                :class="activeCaption ? 'text-ink' : 'text-subtle'"
                aria-live="polite"
              >
                {{ activeCaption || '悬停、聚焦或点击任意柱体查看当日明细' }}
              </span>
            </div>

            <div class="flex gap-2">
              <!-- Y 轴刻度（max / 50% / 0） -->
              <div
                data-testid="trend-y-axis"
                class="tnum flex h-48 w-10 shrink-0 flex-col justify-between text-right text-[11px] leading-none text-subtle"
                aria-hidden="true"
              >
                <span>{{ yAxisTicks[0] }}</span>
                <span>{{ yAxisTicks[1] }}</span>
                <span>{{ yAxisTicks[2] }}</span>
              </div>

              <div class="min-w-0 flex-1">
                <div class="relative h-48 border-b border-line">
                  <!-- 背景轻量虚线刻度 -->
                  <div
                    class="pointer-events-none absolute inset-0 flex flex-col justify-between"
                    aria-hidden="true"
                  >
                    <div class="border-t border-dashed border-line/70"></div>
                    <div class="border-t border-dashed border-line/70"></div>
                    <div></div>
                  </div>

                  <div
                    class="relative flex h-full items-end"
                    :class="days > 14 ? 'gap-px' : 'gap-1.5'"
                  >
                    <button
                      v-for="bar in bars"
                      :key="bar.day"
                      type="button"
                      class="group flex h-full flex-1 flex-col justify-end bg-transparent p-0 text-left focus-visible:outline-2 focus-visible:outline-sky-deep"
                      :class="activeDay === bar.day ? 'opacity-100' : 'opacity-95 hover:opacity-100'"
                      :title="bar.caption"
                      :aria-label="bar.caption"
                      :aria-pressed="pinnedDay === bar.day"
                      @mouseenter="hoveredDay = bar.day"
                      @mouseleave="hoveredDay = null"
                      @focus="hoveredDay = bar.day"
                      @blur="hoveredDay = null"
                      @click="togglePinnedDay(bar.day)"
                    >
                      <span
                        v-if="!bar.empty"
                        class="flex w-full flex-col justify-end border border-b-0 border-brut"
                        :class="
                          pinnedDay === bar.day
                            ? 'ring-2 ring-sky-deep'
                            : activeDay === bar.day
                              ? 'ring-1 ring-sky-deep'
                              : ''
                        "
                        :style="{ height: Math.max(bar.height, 1.5) + '%' }"
                      >
                        <!-- 分段自上而下（见 `bars` 里的顺序说明）：失败在顶、成功垫底 -->
                        <span
                          v-for="(seg, index) in bar.segments"
                          :key="index"
                          :class="seg.cls"
                          :style="{ height: seg.height + '%' }"
                        ></span>
                      </span>
                      <!-- 空柱：画一条 2px 的浅色底，表示「这天有格子但值是 0 / 无」 -->
                      <span v-else class="block w-full bg-line" style="height: 2px"></span>
                    </button>
                  </div>
                </div>

                <!-- 横轴 -->
                <div class="mt-1.5 flex" :class="days > 14 ? 'gap-px' : 'gap-1.5'">
                  <div
                    v-for="bar in bars"
                    :key="bar.day"
                    class="flex-1 whitespace-nowrap text-center font-mono text-[11px] text-subtle"
                  >
                    {{ bar.label }}
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- 图例：随当前指标联动，避免切到 Token / 失败率后仍展示 5 色任务图例 -->
          <div data-testid="trend-legend" class="flex flex-wrap items-center gap-4 px-4 py-3">
            <template v-if="metric === 'tasks'">
              <span class="flex items-center gap-1.5 text-xs text-muted">
                <span class="h-2.5 w-2.5 border border-brut bg-sky"></span>成功
              </span>
              <span class="flex items-center gap-1.5 text-xs text-muted">
                <span class="h-2.5 w-2.5 border border-brut bg-danger"></span>失败
              </span>
              <span class="flex items-center gap-1.5 text-xs text-muted">
                <span class="h-2.5 w-2.5 border border-brut bg-subtle"></span>已取消
              </span>
              <span class="flex items-center gap-1.5 text-xs text-muted">
                <span class="h-2.5 w-2.5 border border-brut bg-line"></span>被取代
              </span>
              <span class="flex items-center gap-1.5 text-xs text-muted">
                <span class="h-2.5 w-2.5 border border-brut bg-muted"></span>在途
              </span>
            </template>
            <template v-else-if="metric === 'tokens'">
              <span class="flex items-center gap-1.5 text-xs text-muted">
                <span class="h-2.5 w-2.5 border border-brut bg-sky"></span>总 Token（输入 + 输出）
              </span>
            </template>
            <template v-else>
              <span class="flex items-center gap-1.5 text-xs text-muted">
                <span class="h-2.5 w-2.5 border border-brut bg-danger"></span>日失败率
              </span>
              <span class="text-xs text-subtle">
                分母仅统计已定稿与真失败（不含已取消、被取代、在途）
              </span>
            </template>
          </div>
        </template>
      </section>

      <!-- 用户排行 -->
      <section class="brut-card-lg">
        <header class="flex flex-wrap items-end justify-between gap-2 border-b border-line px-4 py-3">
          <div>
            <h2 class="mt-1 text-base font-extrabold tracking-tight text-ink">用户用量排行</h2>
          </div>
          <p class="max-w-md text-xs text-subtle">
            只列生成过任务的账号。
          </p>
        </header>

        <div class="overflow-x-auto">
          <table class="brut-table min-w-[560px]">
            <thead>
              <tr>
                <th class="w-12">#</th>
                <th>用户</th>
                <th class="col-num">任务数</th>
                <th class="col-num">总 Token</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, index) in topUsers" :key="row.id">
                <td class="tnum text-xs text-subtle">{{ seq(index) }}</td>
                <td class="font-bold text-ink">{{ row.username }}</td>
                <td class="tnum col-num">{{ row.task_count.toLocaleString() }}</td>
                <td class="tnum col-num">{{ totalTokens(row).toLocaleString() }}</td>
                <td>
                  <span
                    class="brut-tag"
                    :class="row.is_active ? 'brut-tag-ok' : 'brut-tag-danger'"
                  >
                    {{ row.is_active ? '正常' : '已停用' }}
                  </span>
                </td>
              </tr>
              <tr v-if="!topUsers.length">
                <td colspan="5" class="px-4 py-10 text-center text-sm text-subtle">
                  还没有任何用户生成过任务。
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </div>
</template>
