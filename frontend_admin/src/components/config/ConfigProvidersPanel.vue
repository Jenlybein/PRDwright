<script setup lang="ts">
/**
 * 模型配置面板：列表、新增、编辑、启停、切换使用中、查看密钥与连通性测试。
 *
 * 票 #106 拆分自 `ConfigView.vue` 并修复现网缺陷：
 * 供应商变更动作（新增 / 编辑 / 切换 / 删除）一律直接采用接口返回的 `ProviderList`
 * 更新列表，并只触发只读 `refresh-config` 刷新顶部指纹与缺密钥提示——不再调用全量
 * `load()` 把 `activateProvider` 返回的 `warning` 当场清空。
 */
import { computed, onBeforeUnmount, ref } from 'vue'

import AdminModal from '@/components/AdminModal.vue'
import {
  activateProvider,
  createProvider,
  deleteProvider,
  revealProviderKey,
  testProvider,
  toResult,
  updateProvider,
  type Provider,
  type ProviderList,
} from '@/services/adminService'

const props = defineProps<{
  providerList: ProviderList | null
}>()

const emit = defineEmits<{
  'update:providerList': [list: ProviderList]
  'refresh-config': []
  ok: [text: string]
  fail: [message: string]
}>()

const providers = computed<Provider[]>(() => props.providerList?.providers ?? [])
const presets = computed(() => props.providerList?.presets ?? [])

const creating = ref(false)
/** 待确认的供应商操作（激活 / 删除） */
const pendingProvider = ref<{ action: 'activate' | 'delete'; provider: Provider } | null>(null)

const showCreate = ref(false)
const form = ref({
  presetKey: '',
  name: '',
  protocol: 'openai_compatible',
  base_url: '',
  api_key: '',
  default_model: '',
  max_tokens: 4096,
  context_window: 0,
})

const editing = ref<Provider | null>(null)
const savingEdit = ref(false)
const editForm = ref({
  name: '',
  base_url: '',
  api_key: '',
  clear_key: false,
  default_model: '',
  max_tokens: 4096,
  context_window: 0,
  max_output: 0,
  thinking_enabled: false,
})

const testResults = ref<Record<string, { ok: boolean; detail: string }>>({})
const revealedKeys = ref<Record<string, string>>({})
const testingId = ref('')

const toast = ref<{ text: string } | null>(null)
let toastTimer: ReturnType<typeof setTimeout> | null = null

function showToast(text: string) {
  toast.value = { text }
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => {
    toast.value = null
  }, 4000)
}

onBeforeUnmount(() => {
  if (toastTimer) clearTimeout(toastTimer)
})

function onPickPreset(event: Event) {
  const presetKey = (event.target as HTMLSelectElement).value
  if (!presetKey) {
    form.value.presetKey = ''
    return
  }

  const preset = presets.value.find((p) => p.key === presetKey)
  if (!preset) return

  const previousName = presets.value.find((p) => p.key === form.value.presetKey)?.name ?? ''
  const keepName = form.value.name.trim() && form.value.name !== previousName

  form.value = {
    presetKey,
    name: keepName ? form.value.name : preset.name,
    protocol: preset.protocol,
    base_url: preset.base_url,
    api_key: form.value.api_key,
    default_model: preset.default_model,
    max_tokens: form.value.max_tokens,
    context_window: form.value.context_window,
  }
}

function resetCreateForm() {
  form.value = {
    presetKey: '',
    name: '',
    protocol: 'openai_compatible',
    base_url: '',
    api_key: '',
    default_model: '',
    max_tokens: 4096,
    context_window: 0,
  }
}

function openCreate() {
  resetCreateForm()
  showCreate.value = true
}

function closeCreate() {
  showCreate.value = false
  resetCreateForm()
}

async function onCreate() {
  if (creating.value) return
  if (!form.value.presetKey) {
    emit('fail', '请先选供应商——协议和地址都由它决定')
    return
  }
  if (!form.value.name.trim()) {
    emit('fail', '请先填配置名——列表里就靠它认出这是哪一条')
    return
  }
  creating.value = true
  const payload = {
    name: form.value.name.trim(),
    protocol: form.value.protocol,
    base_url: form.value.base_url,
    ...(form.value.api_key ? { api_key: form.value.api_key } : {}),
    default_model: form.value.default_model,
    max_tokens: Number(form.value.max_tokens) || 4096,
    context_window: Number(form.value.context_window) || 0,
  }
  const result = await toResult(() => createProvider(payload))
  creating.value = false

  if (!result.ok) {
    emit('fail', result.message)
    return
  }
  const created = result.value
  emit('update:providerList', created)
  emit('refresh-config')
  resetCreateForm()
  showCreate.value = false
  emit('ok', created.warning || '配置已添加。填入密钥后点「测试连接」验证')
}

function openEdit(provider: Provider) {
  editing.value = provider
  editForm.value = {
    name: provider.name,
    base_url: provider.base_url,
    api_key: '',
    clear_key: false,
    default_model: provider.default_model,
    max_tokens: provider.max_tokens,
    context_window: provider.context_window,
    max_output: provider.max_output,
    thinking_enabled: provider.thinking_enabled,
  }
}

function cancelEdit() {
  editing.value = null
}

async function onSaveEdit() {
  const target = editing.value
  if (!target || savingEdit.value) return
  if (!editForm.value.name.trim()) {
    emit('fail', '配置名不能为空')
    return
  }

  savingEdit.value = true
  const result = await toResult(() =>
    updateProvider(target.id, {
      name: editForm.value.name.trim(),
      base_url: editForm.value.base_url,
      ...(editForm.value.api_key ? { api_key: editForm.value.api_key } : {}),
      ...(editForm.value.clear_key ? { clear_key: true } : {}),
      default_model: editForm.value.default_model,
      max_tokens: Number(editForm.value.max_tokens) || 4096,
      context_window: Number(editForm.value.context_window) || 0,
      max_output: Number(editForm.value.max_output) || 0,
      thinking_enabled: editForm.value.thinking_enabled,
    }),
  )
  savingEdit.value = false

  if (!result.ok) {
    emit('fail', result.message)
    return
  }
  emit('update:providerList', result.value)
  emit('refresh-config')
  editing.value = null
  emit('ok', `「${target.name}」已更新（下一次生成生效）`)
}

async function revealKey(provider: Provider) {
  const result = await toResult(async () => {
    const data = await revealProviderKey(provider.id)
    revealedKeys.value = { ...revealedKeys.value, [provider.id]: data.api_key }
  })
  if (!result.ok) emit('fail', result.message)
}

async function toggleEnabled(provider: Provider) {
  const result = await toResult(() => updateProvider(provider.id, { enabled: !provider.enabled }))
  if (result.ok) {
    emit('update:providerList', result.value)
    emit('refresh-config')
    emit('ok', provider.enabled ? '已停用' : '已启用')
  } else {
    emit('fail', result.message)
  }
}

async function confirmProviderAction() {
  const pending = pendingProvider.value
  if (!pending) return
  pendingProvider.value = null

  if (pending.action === 'activate') {
    const result = await toResult(() => activateProvider(pending.provider.id))
    if (!result.ok) {
      emit('fail', result.message)
      return
    }
    const list = result.value
    emit('update:providerList', list)
    emit('refresh-config')
    if (list.warning) emit('fail', list.warning)
    else emit('ok', `已切换到「${pending.provider.name}」，下一次生成生效`)
    return
  }

  const result = await toResult(() => deleteProvider(pending.provider.id))
  if (!result.ok) {
    emit('fail', result.message)
    return
  }
  emit('update:providerList', result.value)
  emit('refresh-config')
  emit('ok', `已删除「${pending.provider.name}」`)
}

async function onTest(provider: Provider) {
  if (testingId.value) return
  testingId.value = provider.id
  const result = await toResult(async () => {
    const outcome = await testProvider(provider.id)
    testResults.value = { ...testResults.value, [provider.id]: outcome }
  })
  testingId.value = ''
  if (!result.ok) emit('fail', result.message)
  else {
    const outcome = testResults.value[provider.id]
    if (outcome?.ok) showToast(`「${provider.name}」${outcome.detail || '连通正常'}`)
    else emit('fail', `「${provider.name}」连接失败：${outcome?.detail ?? ''}`)
  }
}

function providerState(p: Provider): { text: string; cls: string } {
  if (p.active) return { text: '使用中', cls: 'brut-tag-sky' }
  if (!p.enabled) return { text: '已停用', cls: 'brut-tag-slab' }
  return { text: '待命', cls: 'brut-tag-ok' }
}
</script>

<template>
  <!-- 测试连接的悬浮提示（成功）：固定右上角，不挤占列表行，4 秒自动收起。 -->
  <div
    v-if="toast"
    class="brut-card fixed right-4 top-4 z-[60] max-w-sm px-4 py-3 text-sm font-extrabold text-success-fg"
    role="status"
    aria-live="polite"
  >
    ✓ {{ toast.text }}
  </div>

  <section class="brut-card-lg">
    <header class="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-3">
      <div>
        <h2 class="mt-1 text-base font-extrabold tracking-tight text-ink">模型配置</h2>
      </div>
      <div class="flex flex-wrap items-center justify-end gap-2">
        <button type="button" class="brut-btn brut-btn-xs brut-btn-primary" @click="openCreate">
          + 新增配置
        </button>
      </div>
    </header>

    <div v-if="!providers.length" class="px-4 py-6">
      <p class="text-sm font-extrabold tracking-tight text-ink">还没有任何模型配置</p>
    </div>

    <ul v-else class="divide-y divide-brut">
      <li
        v-for="p in providers"
        :key="p.id"
        class="grid grid-cols-1 items-start gap-2 px-4 py-3 lg:grid-cols-[6.5rem_minmax(0,1fr)_auto]"
      >
        <div class="flex items-center gap-1.5">
          <span
            class="inline-block h-2.5 w-2.5 shrink-0 rounded-full border border-brut"
            :class="p.active ? 'bg-sky' : 'bg-card'"
          />
          <span class="brut-tag" :class="providerState(p).cls">
            {{ providerState(p).text }}
          </span>
        </div>

        <div class="min-w-0">
          <div class="flex flex-wrap items-baseline gap-1.5">
            <span class="text-sm font-extrabold tracking-tight text-ink">{{ p.name }}</span>
            <span class="text-subtle">·</span>
            <span class="font-mono text-xs text-muted">{{ p.default_model || '未填模型' }}</span>
          </div>

          <p class="mt-1 flex flex-wrap items-center gap-x-2 text-[11px] text-subtle">
            <span>{{ p.protocol_label }}</span>
            <span>｜</span>
            <span>密钥</span>
            <span v-if="p.key_present" class="font-bold text-success-fg">✓ 已配置</span>
            <span v-else class="font-bold text-danger-fg">⚠ 未配置</span>
            <button
              v-if="p.key_present"
              type="button"
              class="brut-btn brut-btn-xs"
              @click="revealKey(p)"
            >
              查看密钥
            </button>
            <span>｜</span>
            <span>输出上限 {{ p.max_tokens }}</span>
          </p>

          <p
            v-if="revealedKeys[p.id]"
            class="mt-1 break-all border-l-4 border-brut pl-2 font-mono text-[11px]"
          >
            密钥：{{ revealedKeys[p.id] }}
          </p>

          <p
            v-if="testResults[p.id] && !testResults[p.id]!.ok"
            class="mt-1 border-l-4 border-danger-line pl-2 text-[11px] font-bold text-danger-fg"
          >
            连接失败 · {{ testResults[p.id]!.detail }}
          </p>
        </div>

        <div class="flex flex-wrap items-center gap-1.5 lg:justify-end">
          <button
            v-if="!p.active"
            type="button"
            class="brut-btn brut-btn-xs"
            :disabled="!p.enabled"
            @click="pendingProvider = { action: 'activate', provider: p }"
          >
            设为使用中
          </button>
          <button type="button" class="brut-btn brut-btn-xs" @click="openEdit(p)">编辑</button>
          <button
            type="button"
            class="brut-btn brut-btn-xs"
            :disabled="testingId === p.id"
            @click="onTest(p)"
          >
            {{ testingId === p.id ? '测试中…' : '测试连接' }}
          </button>
          <button type="button" class="brut-btn brut-btn-xs" @click="toggleEnabled(p)">
            {{ p.enabled ? '停用' : '启用' }}
          </button>
          <button
            type="button"
            class="brut-btn brut-btn-xs border-danger-line text-danger-fg"
            @click="pendingProvider = { action: 'delete', provider: p }"
          >
            删除
          </button>
        </div>
      </li>
    </ul>

    <!-- 编辑弹窗 -->
    <AdminModal
      :open="Boolean(editing)"
      :title="`编辑「${editing?.name ?? ''}」`"
      size="lg"
      @close="cancelEdit"
    >
      <template #subtitle>
        <span v-if="editing" class="mt-1 inline-flex">
          <span class="brut-tag">{{ editing.protocol_label }}</span>
        </span>
      </template>

      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <label class="block">
          <span class="brut-label">配置名（必填）</span>
          <input v-model="editForm.name" type="text" class="brut-field" />
        </label>

        <label class="block sm:col-span-2">
          <span class="brut-label">接口地址</span>
          <input v-model="editForm.base_url" type="text" class="brut-field font-mono" />
        </label>

        <label class="block sm:col-span-2">
          <span class="brut-label">API 密钥（留空=保持不变）</span>
          <input
            v-model="editForm.api_key"
            type="password"
            placeholder="填入新密钥才会覆盖"
            autocomplete="new-password"
            class="brut-field font-mono"
          />
        </label>

        <label class="flex items-center gap-2">
          <input v-model="editForm.clear_key" type="checkbox" class="brut-check" />
          <span class="brut-label">清空密钥</span>
        </label>
        <label class="block">
          <span class="brut-label">默认模型</span>
          <input v-model="editForm.default_model" type="text" class="brut-field font-mono" />
        </label>

        <label class="block">
          <span class="brut-label">输出上限</span>
          <input v-model.number="editForm.max_tokens" type="number" class="brut-field" />
        </label>

        <label class="block">
          <span class="brut-label">上下文窗口（0=用内置默认）</span>
          <input v-model.number="editForm.context_window" type="number" class="brut-field" />
        </label>

        <label class="block">
          <span class="brut-label">预留输出（0=用内置默认）</span>
          <input v-model.number="editForm.max_output" type="number" class="brut-field" />
        </label>

        <label class="block">
          <span class="brut-label">思考模式</span>
          <select v-model="editForm.thinking_enabled" class="brut-field">
            <option :value="false">关闭</option>
            <option :value="true">开启</option>
          </select>
        </label>
      </div>

      <p class="mt-2 text-xs text-subtle">换供应商请新建一条配置。</p>

      <template #footer>
        <button
          type="button"
          class="brut-btn brut-btn-primary"
          :disabled="savingEdit"
          @click="onSaveEdit"
        >
          {{ savingEdit ? '保存中…' : '保存修改' }}
        </button>
        <button type="button" class="brut-btn" @click="cancelEdit">取消</button>
      </template>
    </AdminModal>

    <!-- 新增配置弹窗 -->
    <AdminModal :open="showCreate" title="新增配置" size="lg" @close="closeCreate">
      <p class="text-xs text-subtle">选好供应商后，协议与地址随之确定。</p>

      <div class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <label class="block">
          <span class="brut-label">供应商</span>
          <select class="brut-field" :value="form.presetKey" @change="onPickPreset">
            <option value="">请选择供应商…</option>
            <option v-for="preset in presets" :key="preset.key" :value="preset.key">
              {{ preset.name }}
            </option>
          </select>
        </label>

        <label class="block">
          <span class="brut-label">配置名（必填，可重名）</span>
          <input
            v-model="form.name"
            type="text"
            placeholder="如 方舟-生产"
            class="brut-field"
          />
        </label>

        <label class="block">
          <span class="brut-label">默认模型</span>
          <input
            v-model="form.default_model"
            type="text"
            placeholder="deepseek-chat"
            class="brut-field font-mono"
          />
        </label>

        <label class="block sm:col-span-2">
          <span class="brut-label">接口地址（OpenAI 兼容类通常要带 /v1）</span>
          <input
            v-model="form.base_url"
            type="text"
            placeholder="https://api.deepseek.com/v1"
            class="brut-field font-mono"
          />
        </label>

        <label class="block sm:col-span-2">
          <span class="brut-label">API 密钥（加密入库；本地服务可填 not-needed）</span>
          <input
            v-model="form.api_key"
            type="password"
            placeholder="留空=稍后再配"
            autocomplete="new-password"
            class="brut-field font-mono"
          />
        </label>

        <label class="block">
          <span class="brut-label">输出上限</span>
          <input v-model.number="form.max_tokens" type="number" class="brut-field" />
        </label>

        <label class="block">
          <span class="brut-label">上下文窗口（0=用内置默认）</span>
          <input v-model.number="form.context_window" type="number" class="brut-field" />
        </label>
      </div>

      <p class="mt-2 text-xs text-subtle">上下文窗口不填按 32k 估算。</p>

      <template #footer>
        <button
          type="button"
          class="brut-btn brut-btn-primary"
          :disabled="creating"
          @click="onCreate"
        >
          {{ creating ? '添加中…' : '添加配置' }}
        </button>
        <button type="button" class="brut-btn" @click="closeCreate">取消</button>
      </template>
    </AdminModal>
  </section>

  <!-- 供应商操作确认 -->
  <section v-if="pendingProvider" class="brut-note brut-note-fail">
    <template v-if="pendingProvider.action === 'activate'">
      <p class="text-sm font-bold">
        切换到「{{ pendingProvider.provider.name }}」？下一次生成起所有模型调用都会走这家。
      </p>
      <p v-if="!pendingProvider.provider.key_present" class="mt-1 text-xs">
        注意：这条配置还没有密钥，切过去后生成会直接报错。
      </p>
    </template>
    <p v-else class="text-sm font-bold">
      确定删除「{{ pendingProvider.provider.name }}」？该配置将被移除。
    </p>
    <div class="mt-3 flex items-center gap-2">
      <button type="button" class="brut-btn brut-btn-danger" @click="confirmProviderAction">
        {{ pendingProvider.action === 'activate' ? '确认切换' : '确认删除' }}
      </button>
      <button type="button" class="brut-btn" @click="pendingProvider = null">取消</button>
    </div>
  </section>
</template>
