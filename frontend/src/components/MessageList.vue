<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'

import ClarificationAskList, { type AnswerPayload } from '@/components/ClarificationAskList.vue'
import { renderMarkdown } from '@/utils/markdown'
import type { ChatMessage, ClarificationAnswerItem } from '@/types'

/**
 * 聊天消息列表。
 *
 * 只负责展示：过滤 system 消息、区分左右布局、渲染 AI 回复的 Markdown，
 * 并把滚动条保持在底部。消息的增删与流式追加全部由父组件驱动。
 *
 * 助手消息若带结构化选择题（`asks`），在 Markdown 之后接一组可点选项卡；卡片的**选择
 * 状态留在卡片自己身上**，本组件只负责判断「这组还该不该可点」并把答案往上传。
 *
 * **用户消息分两叉**：带 `answers` 的是「点选项卡选出来的」——渲染成一张轻回执卡
 * （题干摘要 + 选中项），因为 `content` 里那段拼出来的文本是给后端的，不该再原样
 * 念给用户听；不带 `answers` 的就是普通消息，照旧渲染成气泡。
 */
const props = defineProps<{
  /** 完整消息列表；role 为 system 的消息不会渲染 */
  messages: ChatMessage[]
}>()

const emit = defineEmits<{
  /**
   * 用户在选项卡上提交了回答。
   *
   * 原样透传选项卡的载荷（展示文本 + 可选的结构化作答），本组件不拆也不改——
   * 拆了就得在这里重新拼，中间多一处口径分叉。
   */
  answer: [payload: AnswerPayload]
}>()

/** 滚动容器，自动滚动到底部时使用 */
const scrollRef = ref<HTMLElement | null>(null)

/** 是否跟随到底部：用户主动上翻查看历史时置为 false，避免被新内容强行拽回底部 */
const stickToBottom = ref(true)

/** 贴近底部的判定阈值（px），留出一点余量以容忍滚动惯性 */
const NEAR_BOTTOM_THRESHOLD = 80

/**
 * 作答回执的读屏文案。
 *
 * 与界面同口径：题干 + 选中的「标号 + 标题」。**必须**和界面上的字一致——
 * 这里若只读标号，读屏用户回看历史时遇到的正是视力用户刚反馈过的那个问题
 * （「A」是什么，早就想不起来了）。
 */
function answersLabel(answers: ClarificationAnswerItem[]): string {
  const numbered = answers.length > 1
  return answers
    .map((item, index) => {
      const picked = item.labels
        .map((label, i) => `${label} ${item.texts?.[i] ?? ''}`.trim())
        .join('、')
      const head = item.question ? `「${item.question}」` : ''
      const line = `${head}你选了 ${picked}`
      return numbered ? `第 ${index + 1} 题 ${line}` : line
    })
    .join('；')
}

/** 过滤掉系统消息后的可见消息 */
const visibleMessages = computed(() =>
  props.messages.filter((message) => message.role !== 'system'),
)

/** 思考中的轮换提示语：长时间等待首字时给用户可感知的进度反馈，避免干等静止文案 */
const THINKING_PHRASES = [
 '正在理解你的需求要点…',
 '正在梳理产品结构与边界…',
 '正在组织文档内容…',
 '正在撰写详细回复…',
]

/** 当前展示的思考提示语 */
const thinkingPhrase = ref(THINKING_PHRASES[0] ?? '')

/** 思考提示语的当前下标 */
const thinkingIndex = ref(0)

/** 是否存在「正在思考、尚未收到任何内容」的助手消息 */
const isThinking = computed(() =>
  visibleMessages.value.some(
    (message) => message.role === 'assistant' && message.streaming && !message.content.trim(),
  ),
)

/** 思考提示语的轮换定时器 */
let thinkingTimer: number | undefined

/** 启动提示语轮换（已运行时直接重置到首条） */
function startThinkingCycle(): void {
  thinkingIndex.value = 0
  thinkingPhrase.value = THINKING_PHRASES[thinkingIndex.value] ?? ''
  if (thinkingTimer !== undefined) return
  thinkingTimer = window.setInterval(() => {
    thinkingIndex.value = (thinkingIndex.value + 1) % THINKING_PHRASES.length
    thinkingPhrase.value = THINKING_PHRASES[thinkingIndex.value] ?? ''
  }, 2200)
}

/** 停止轮换并清理定时器 */
function stopThinkingCycle(): void {
  if (thinkingTimer !== undefined) {
    window.clearInterval(thinkingTimer)
    thinkingTimer = undefined
  }
}

// 进入思考态（开始等待首字）时启动轮换，收到首字或流结束时停止
watch(
  isThinking,
  (active) => {
    if (active) startThinkingCycle()
    else stopThinkingCycle()
  },
  { immediate: true },
)

function isNearBottom(): boolean {
  const el = scrollRef.value
  if (!el) return true
  return el.scrollHeight - el.scrollTop - el.clientHeight <= NEAR_BOTTOM_THRESHOLD
}

function scrollToBottom(): void {
  const el = scrollRef.value
  if (!el) return
  el.scrollTop = el.scrollHeight
}

/** 用户滚动时更新「是否贴底」，据此决定后续是否自动跟随 */
function handleScroll(): void {
  stickToBottom.value = isNearBottom()
}

// 消息变化时滚动到底部：flush: 'post' 保证 DOM 已更新，高度才是最新的
watch(
  () => props.messages,
  () => {
    if (!stickToBottom.value) return
    void nextTick(scrollToBottom)
  },
  { deep: true, flush: 'post' },
)

onMounted(() => {
  stickToBottom.value = true
  void nextTick(scrollToBottom)
})

/** 暴露给父组件：切换到对话阶段时可直接把历史消息定位到底部 */
defineExpose({ scrollToBottom })
</script>

<template>
  <div
    ref="scrollRef"
    class="flex-1 overflow-y-auto px-4 py-6 sm:px-6"
    @scroll="handleScroll"
  >
    <!-- 空状态 -->
    <div
      v-if="!visibleMessages.length"
      class="flex h-full items-center justify-center text-sm text-subtle"
    >
      暂无消息，输入内容开始对话
    </div>

    <div v-else class="mx-auto flex max-w-3xl flex-col gap-5">
      <div
        v-for="(message, index) in visibleMessages"
        :key="index"
        class="flex gap-3"
        :class="message.role === 'user' ? 'flex-row-reverse' : 'flex-row'"
      >
        <!-- 头像：实色，不用渐变——两个纯装饰色块会让整屏显得像模板生成 -->
        <div
          class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-semibold"
          :class="
            message.role === 'user'
              ? 'bg-primary-800 text-white'
              : 'bg-surface-2 text-muted ring-1 ring-line'
          "
        >
          {{ message.role === 'user' ? '我' : 'AI' }}
        </div>

        <!-- 气泡 -->
        <div class="min-w-0 max-w-[78%]">
          <!--
            选项卡的作答回执：刻意**不是**一条气泡。

            `content` 里那段拼出来的文本（「1. 题干 / 答：A. xxx」）既要发给后端，
            读起来又啰嗦、还像模型在说话。带 `answers` 的消息改用一张**轻回执卡**：
            题干压到两行 + 一行「你选了 A. 标题」。

            题干与选中项标题都留着——只留标号时，回看历史的人（尤其是隔一会儿
            换个标签页回来的自己）根本想不起「A」指的是什么；而卡片一作答就整块
            消失，这些信息再没有第二个地方可看。

            压缩靠 `line-clamp-2` 而不是截断字符串：短题干一个字都不丢，长题干
            自动省略，也不用在前端猜「多少字算短」。
          -->
          <div
            v-if="message.answers?.length"
            class="flex w-full flex-col items-end gap-1.5"
            :aria-label="answersLabel(message.answers)"
          >
            <div
              v-for="(item, itemIndex) in message.answers"
              :key="item.ask_id"
              class="max-w-full rounded-xl bg-surface-2 px-3 py-2 text-right ring-1 ring-line"
            >
              <p v-if="item.question" class="line-clamp-2 text-xs leading-relaxed text-muted">
                <span v-if="message.answers.length > 1" class="text-subtle">
                  第 {{ itemIndex + 1 }} 题 ·
                </span>
                {{ item.question }}
              </p>
              <p class="mt-1 flex flex-wrap items-center justify-end gap-x-2 gap-y-1">
                <span class="text-xs text-subtle">你选了</span>
                <span
                  v-for="(label, labelIndex) in item.labels"
                  :key="label"
                  class="flex items-center gap-1"
                >
                  <span
                    class="flex h-5 min-w-5 items-center justify-center rounded-full bg-surface px-1.5 text-xs font-semibold text-body ring-1 ring-line"
                  >
                    {{ label }}
                  </span>
                  <span v-if="item.texts?.[labelIndex]" class="text-xs text-body">
                    {{ item.texts[labelIndex] }}
                  </span>
                </span>
              </p>
            </div>
          </div>

          <div
            v-else-if="message.role === 'user'"
            class="rounded-2xl rounded-tr-sm bg-primary-500 px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap break-words text-white shadow-sm"
          >
            {{ message.content }}
            <span v-if="message.streaming" class="animate-pulse opacity-80">▍</span>
          </div>

          <!-- AI 消息：尚未收到任何内容时显示「思考中」动画，收到内容后走 Markdown 渲染 -->
          <template v-else-if="message.role === 'assistant'">
            <!-- 思考中：跳动圆点 + 轮换提示语，缓解首字等待期的空洞感 -->
            <div
              v-if="message.streaming && !message.content.trim()"
              class="flex items-center gap-3 rounded-2xl rounded-tl-sm bg-surface px-4 py-3.5 shadow-sm ring-1 ring-line"
            >
              <span class="flex items-end gap-1" aria-hidden="true">
                <span
                  class="thinking-dot h-2 w-2 animate-[thinking-dot_1.4s_ease-in-out_infinite] rounded-full bg-subtle"
                  style="animation-delay: -0.32s"
                ></span>
                <span
                  class="thinking-dot h-2 w-2 animate-[thinking-dot_1.4s_ease-in-out_infinite] rounded-full bg-subtle"
                  style="animation-delay: -0.16s"
                ></span>
                <span
                  class="thinking-dot h-2 w-2 animate-[thinking-dot_1.4s_ease-in-out_infinite] rounded-full bg-subtle"
                ></span>
              </span>
              <span class="text-sm text-subtle">{{ thinkingPhrase }}</span>
            </div>

            <!-- 已有内容：Markdown 渲染 + 流式光标。
                 只提问的一轮（正文为空、只有结构化选择题）不画气泡，否则题目上方
                 会挂一个空气泡——服务端现在会如实落这一轮，前端必须跟得上。 -->
            <div
              v-else-if="message.content.trim()"
              class="prose prose-sm prose-stone doc-reveal max-w-none rounded-2xl rounded-tl-sm bg-surface px-4 py-3 shadow-sm ring-1 ring-line dark:prose-invert"
            >
              <!-- eslint-disable-next-line vue/no-v-html -- 内容经 markdown-it 渲染且已关闭原始 HTML -->
              <div v-html="renderMarkdown(message.content)" />
              <span
                v-if="message.streaming"
                class="inline-block h-4 w-1.5 animate-pulse rounded-sm bg-primary-500 align-text-bottom"
              />
            </div>

            <!--
              结构化选择题：只有**最后一条消息**可交互。

              判据不是「最后一条 assistant 消息」——用户一作答，推入的就是 user 消息，
              那条 assistant 仍是「最后一条 assistant」，卡片会一直能点（同一个问题能被
              重复回答）。用「最后一条消息」还顺带解决了流式期间的可点性：流式气泡挂在
              末尾，于是提问那条自动退成只读。
            -->
            <ClarificationAskList
              v-if="message.asks?.length"
              :asks="message.asks"
              :interactive="index === visibleMessages.length - 1"
              @answer="emit('answer', $event)"
            />
          </template>
        </div>
      </div>
    </div>
  </div>
</template>
