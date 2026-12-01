<script setup lang="ts">
/**
 * 参数分组面板：草稿管理、危险项二次确认、三步生效校验与恢复默认。
 *
 * 票 #106 拆分自 `ConfigView.vue`：独立管理热配置参数组，保存后执行三层复核
 * （指纹变化、响应回读、独立 `fetchConfig()` 复核）防止「显示已保存、实际未生效」。
 */
import { ref } from 'vue'

import AdminModal from '@/components/AdminModal.vue'
import {
  fetchConfig,
  messageOf,
  resetConfig,
  toResult,
  updateConfig,
  type ConfigGroup,
  type ConfigItem,
  type SystemConfig,
} from '@/services/adminService'

const props = defineProps<{
  config: SystemConfig
  groups: ConfigGroup[]
}>()

const emit = defineEmits<{
  'update:config': [cfg: SystemConfig]
  reload: []
  ok: [text: string]
  fail: [message: string]
}>()

const drafts = ref<Record<string, Record<string, unknown>>>({})
const savingGroup = ref('')
const restoring = ref(false)
/** 取消危险项确认时自增，强迫原生 checkbox/input DOM 回弹到真实草稿值 */
const resetTick = ref(0)
const pendingChange = ref<{ key: string; label: string; value: unknown; group: string } | null>(
  null,
)
const pendingRestore = ref<ConfigGroup | null>(null)

function draftOf(group: ConfigGroup, item: ConfigItem): unknown {
  const bag = drafts.value[group.key]
  return bag && item.key in bag ? bag[item.key] : item.value
}

function dirtyOf(group: ConfigGroup): boolean {
  return Object.keys(drafts.value[group.key] ?? {}).length > 0
}

function setDraft(group: ConfigGroup, item: ConfigItem, value: unknown, confirmed = false) {
  if (item.danger && !confirmed) {
    pendingChange.value = { key: item.key, label: item.label, value, group: group.key }
    return
  }
  drafts.value[group.key] = { ...(drafts.value[group.key] ?? {}), [item.key]: value }
}

function confirmPendingChange() {
  const pending = pendingChange.value
  if (!pending) return
  const group = props.groups.find((g) => g.key === pending.group)
  const item = group?.items.find((i) => i.key === pending.key)
  if (group && item) setDraft(group, item, pending.value, true)
  pendingChange.value = null
}

function cancelPendingChange() {
  pendingChange.value = null
  resetTick.value += 1
}

function discardGroup(group: ConfigGroup) {
  drafts.value[group.key] = {}
}

function sourceText(item: ConfigItem): string {
  return item.source === 'db' ? '后台覆盖' : '默认'
}

async function verifyApplied(
  patch: Record<string, unknown>,
  saved: SystemConfig,
  beforeRevision: string,
  resetDraft: () => void,
): Promise<string | null> {
  emit('update:config', saved)
  resetDraft()

  if (saved.revision === beforeRevision) {
    return '已保存但配置指纹没有变化：可能连到了另一个数据库，或后端没有真正写库。'
  }

  const flat = (cfg: SystemConfig) => cfg.groups.flatMap((g) => g.items)
  for (const [key, want] of Object.entries(patch)) {
    const got = flat(saved).find((i) => i.key === key)?.value
    if (got !== want) {
      return `已保存但 ${key} 回读不一致：提交 ${String(want)}，实际 ${String(got)}`
    }
  }

  try {
    const again = await fetchConfig()
    emit('update:config', again)
    for (const [key, want] of Object.entries(patch)) {
      const got = flat(again).find((i) => i.key === key)?.value
      if (got !== want) {
        return `复核失败：${key} 仍是 ${String(got)}，可能写到了别的库或另一个进程。`
      }
    }
  } catch (err) {
    return `已保存，但复核请求失败：${messageOf(err)}`
  }
  return null
}

async function saveGroup(group: ConfigGroup) {
  const patch = drafts.value[group.key] ?? {}
  if (!Object.keys(patch).length) return
  if (savingGroup.value) return

  savingGroup.value = group.key
  const beforeRevision = props.config.revision

  let saved: SystemConfig
  try {
    saved = await updateConfig(patch)
  } catch (err) {
    const message = messageOf(err)
    savingGroup.value = ''
    emit('reload')
    emit('fail', message)
    return
  }

  const problem = await verifyApplied(patch, saved, beforeRevision, () => {
    drafts.value[group.key] = {}
  })
  savingGroup.value = ''

  if (problem) {
    emit('reload')
    emit('fail', problem)
    return
  }
  emit('ok', `${group.label}已生效（下一次生成起使用新值）`)
}

async function confirmRestoreGroup() {
  const group = pendingRestore.value
  if (!group || restoring.value) return
  restoring.value = true
  const keys = group.items.map((i) => i.key)
  const result = await toResult(async () => {
    const next = await resetConfig(keys)
    emit('update:config', next)
    drafts.value[group.key] = {}
  })
  restoring.value = false
  pendingRestore.value = null
  if (result.ok) emit('ok', `${group.label}已恢复默认`)
  else emit('fail', result.message)
}
</script>

<template>
  <section v-for="group in groups" :key="group.key" class="brut-card-lg">
    <header
      class="flex flex-wrap items-start justify-between gap-3 border-b border-line px-4 py-3"
    >
      <div class="min-w-0">
        <div class="flex flex-wrap items-center gap-2">
          <h2 class="text-base font-extrabold tracking-tight text-ink">{{ group.label }}</h2>
          <span v-if="dirtyOf(group)" class="brut-tag brut-tag-warn">有未保存改动</span>
        </div>
        <p class="mt-0.5 text-xs text-subtle">{{ group.help }}</p>
      </div>

      <div class="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          class="brut-btn brut-btn-xs"
          :disabled="!dirtyOf(group)"
          @click="discardGroup(group)"
        >
          撤销改动
        </button>
        <button type="button" class="brut-btn brut-btn-xs" @click="pendingRestore = group">
          恢复默认
        </button>
        <button
          type="button"
          class="brut-btn brut-btn-xs brut-btn-primary"
          :disabled="!dirtyOf(group) || savingGroup === group.key"
          @click="saveGroup(group)"
        >
          {{ savingGroup === group.key ? '保存中…' : '保存' }}
        </button>
      </div>
    </header>

    <div>
      <div
        v-for="item in group.items"
        :key="`${item.key}-${resetTick}`"
        class="grid grid-cols-1 gap-2 border-b border-line px-4 py-3 last:border-b-0 sm:grid-cols-[minmax(0,0.85fr)_minmax(0,1.3fr)]"
      >
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="text-sm font-bold text-ink">{{ item.label }}</span>
            <span v-if="item.danger" class="brut-tag brut-tag-warn">危险</span>
          </div>
          <p class="mt-1 text-xs leading-relaxed text-subtle">{{ item.help }}</p>
        </div>

        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2 sm:justify-end">
            <label
              v-if="item.type === 'bool'"
              class="flex items-center gap-2 border border-brut bg-field px-2.5 py-1.5 text-sm font-bold text-ink"
            >
              <input
                type="checkbox"
                class="brut-check"
                :checked="Boolean(draftOf(group, item))"
                @change="setDraft(group, item, ($event.target as HTMLInputElement).checked)"
              />
              {{ draftOf(group, item) ? '开启' : '关闭' }}
            </label>

            <select
              v-else-if="item.type === 'enum'"
              class="brut-field w-auto"
              :value="String(draftOf(group, item))"
              @change="setDraft(group, item, ($event.target as HTMLSelectElement).value)"
            >
              <option v-for="opt in item.options ?? []" :key="opt" :value="opt">
                {{ opt }}
              </option>
            </select>

            <input
              v-else-if="item.type === 'number'"
              type="number"
              class="brut-field w-32"
              :value="draftOf(group, item)"
              :min="item.min ?? undefined"
              :max="item.max ?? undefined"
              @change="setDraft(group, item, Number(($event.target as HTMLInputElement).value))"
            />

            <input
              v-else
              type="text"
              class="brut-field font-mono max-w-[22rem]"
              :value="String(draftOf(group, item) ?? '')"
              @change="setDraft(group, item, ($event.target as HTMLInputElement).value)"
            />

            <span class="brut-tag brut-tag-slab">{{ sourceText(item) }}</span>
            <span class="text-[11px] text-subtle">
              <template v-if="item.min !== null || item.max !== null">
                范围 {{ item.min ?? '−∞' }} ~ {{ item.max ?? '+∞' }}
              </template>
              <template v-if="item.min_exclusive !== null">
                需大于 {{ item.min_exclusive }}
              </template>
            </span>
          </div>
        </div>
      </div>
    </div>
  </section>

  <!-- 危险项确认弹窗 -->
  <AdminModal
    :open="Boolean(pendingChange)"
    :title="`确认修改「${pendingChange?.label ?? ''}」`"
    size="sm"
    tone="danger"
    @close="cancelPendingChange"
  >
    <p v-if="pendingChange" class="text-sm font-bold text-ink">
      确定把「{{ pendingChange.label }}」改成 <b>{{ String(pendingChange.value) }}</b>？
    </p>
    <p class="mt-2 text-xs text-subtle">确认后会写入草稿，点击本组「保存」后下一次生成生效。</p>
    <template #footer>
      <button type="button" class="brut-btn brut-btn-danger" @click="confirmPendingChange">
        确认修改
      </button>
      <button type="button" class="brut-btn" @click="cancelPendingChange">取消</button>
    </template>
  </AdminModal>

  <!-- 恢复默认二次确认弹窗 -->
  <AdminModal
    :open="Boolean(pendingRestore)"
    :title="`恢复「${pendingRestore?.label ?? ''}」为默认值`"
    size="sm"
    tone="danger"
    @close="pendingRestore = null"
  >
    <p v-if="pendingRestore" class="text-sm text-body">
      将清除「<strong class="text-ink">{{ pendingRestore.label }}</strong>」下全部后台覆盖值，回退到默认配置，下一次生成生效。
    </p>
    <template #footer>
      <button
        type="button"
        class="brut-btn brut-btn-danger"
        :disabled="restoring"
        @click="confirmRestoreGroup"
      >
        {{ restoring ? '恢复中…' : '确认恢复默认' }}
      </button>
      <button type="button" class="brut-btn" @click="pendingRestore = null">取消</button>
    </template>
  </AdminModal>
</template>
