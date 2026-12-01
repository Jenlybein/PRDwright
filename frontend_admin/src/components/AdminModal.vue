<script lang="ts">
/**
 * 模块级引用计数与唯一标题序号：
 * - 多弹窗并存或重叠开关时，只有最后一个关闭才释放 `body` 滚动锁；
 * - 序号用于把 `aria-labelledby` 精确关联到弹窗 `<h2>`。
 */
let openModalCount = 0
let modalSeq = 0
</script>

<script setup lang="ts">
/**
 * 通用弹窗。管理端所有「点一下才需要看见」的内容都走它。
 *
 * 为什么不再就地展开
 * ------------------
 * 卡片内展开会把下面的内容整体推开：配置项一多、日志一长，整页高度会跳，
 * 滚动位置也跟着漂。而在表格里就地展开更糟——它会撑高整行，同一行的其它列
 * 被迫留出大片空白。弹窗把这些内容挪出文档流，卡片高度保持稳定。
 *
 * 实现上的硬点
 * ------------
 * 1. **不带 Teleport**：弹窗由各页挂在视图根上，祖先链里没有 transform / filter，
 *    `position: fixed` 因此仍然相对视口；表格外层的 `overflow-x-auto` 也不会裁剪它。
 * 2. **引用计数锁 body 滚动**：多弹窗重叠开关不抢锁，关闭/卸载时严格成对释放。
 * 3. **完整键盘无障碍**：Esc 关闭、Tab/Shift+Tab 焦点陷阱、关闭时归还焦点至触发元素。
 */
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

const props = withDefaults(
  defineProps<{
    open: boolean
    /** 弹窗标题（也用作无障碍名称） */
    title: string

    /** 宽度档位：sm 用于确认框，md 用于表单，lg 用于长内容 */
    size?: 'sm' | 'md' | 'lg'
    /** danger 会把标题与顶线染成危险色，用于删除这类不可逆操作 */
    tone?: 'default' | 'danger'
  }>(),
  { size: 'md', tone: 'default' },
)

const emit = defineEmits<{ close: [] }>()

const titleId = `admin-modal-title-${++modalSeq}`
const panelEl = ref<HTMLElement | null>(null)
let hasLock = false
let previousFocus: HTMLElement | null = null

/** 成对加减滚动锁引用计数：只动 body，不动 <html>，避免布局整体位移 */
function lockScroll(lock: boolean) {
  if (lock && !hasLock) {
    hasLock = true
    openModalCount += 1
    document.body.style.overflow = 'hidden'
  } else if (!lock && hasLock) {
    hasLock = false
    openModalCount = Math.max(0, openModalCount - 1)
    if (openModalCount === 0) {
      document.body.style.overflow = ''
    }
  }
}

function getFocusable(): HTMLElement[] {
  if (!panelEl.value) return []
  return Array.from(panelEl.value.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR))
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') {
    emit('close')
    return
  }
  if (event.key !== 'Tab' || !panelEl.value) return

  const focusable = getFocusable()
  if (focusable.length === 0) {
    event.preventDefault()
    panelEl.value.focus()
    return
  }

  const first = focusable[0]!
  const last = focusable[focusable.length - 1]!
  const active = document.activeElement as HTMLElement | null

  if (event.shiftKey) {
    if (active === first || active === panelEl.value || !panelEl.value.contains(active)) {
      event.preventDefault()
      last.focus()
    }
  } else if (active === last || !panelEl.value.contains(active)) {
    event.preventDefault()
    first.focus()
  }
}

function restoreFocus() {
  const target = previousFocus
  previousFocus = null
  if (target && document.contains(target) && typeof target.focus === 'function') {
    target.focus()
  }
}

watch(
  () => props.open,
  async (open, wasOpen) => {
    lockScroll(open)
    if (open) {
      previousFocus = document.activeElement as HTMLElement | null
      document.addEventListener('keydown', onKeydown)
      await nextTick()
      panelEl.value?.focus()
    } else {
      document.removeEventListener('keydown', onKeydown)
      if (wasOpen) {
        await nextTick()
        restoreFocus()
      }
    }
  },
  { immediate: true },
)

// 组件被路由切走时也要解锁，否则整页再也滚不动
onBeforeUnmount(() => {
  lockScroll(false)
  document.removeEventListener('keydown', onKeydown)
  previousFocus = null
})
</script>

<template>
  <div
    v-if="open"
    class="admin-modal"
    role="dialog"
    aria-modal="true"
    :aria-labelledby="titleId"
    @click.self="emit('close')"
  >
    <div
      ref="panelEl"
      class="admin-modal-panel"
      :class="[`admin-modal-${size}`, tone === 'danger' ? 'admin-modal-danger' : '']"
      tabindex="-1"
    >
      <header class="admin-modal-head">
        <div class="min-w-0">
          <h2 :id="titleId" class="admin-modal-title">{{ title }}</h2>
          <!-- 副标题放标识信息（用户名 / 任务号 / 时间），不占正文重量 -->
          <slot name="subtitle" />
        </div>
        <button type="button" class="brut-btn brut-btn-xs shrink-0" @click="emit('close')">
          关闭
        </button>
      </header>

      <div class="admin-modal-body">
        <slot />
      </div>

      <footer v-if="$slots.footer" class="admin-modal-foot">
        <slot name="footer" />
      </footer>
    </div>
  </div>
</template>
