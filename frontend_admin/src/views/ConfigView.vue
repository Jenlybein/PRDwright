<script setup lang="ts">
/**
 * 系统配置页壳：按 `?sec=` 分区在「模型配置」与「参数分组」两个子面板间切换。
 *
 * 票 #106 拆分了原 1077 行单体视图：
 * - `ConfigProvidersPanel` 负责模型供应商增删改查、切换与连通性测试；
 * - `ConfigGroupsPanel` 负责热配置参数草稿、危险项确认与三步生效复核；
 * - 本壳仅管分区路由、初始加载、共享顶部提示横幅与静默刷新配置指纹。
 */
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'

import PageHeader from '@/components/PageHeader.vue'
import ConfigGroupsPanel from '@/components/config/ConfigGroupsPanel.vue'
import ConfigProvidersPanel from '@/components/config/ConfigProvidersPanel.vue'
import { sectionOf } from '@/nav'
import {
  fetchConfig,
  fetchProviders,
  messageOf,
  type ConfigGroup,
  type ProviderList,
  type SystemConfig,
} from '@/services/adminService'

const config = ref<SystemConfig | null>(null)
const providerList = ref<ProviderList | null>(null)
const loading = ref(true)
const error = ref('')
const notice = ref('')

const route = useRoute()

const section = computed(() => sectionOf(String(route?.query?.sec ?? '')))
const shownGroups = computed<ConfigGroup[]>(() =>
  (config.value?.groups ?? []).filter((g) => section.value.groups.includes(g.key)),
)
const showProviders = computed(() => section.value.providers)

async function load(preserveBanners = false) {
  if (!preserveBanners) {
    loading.value = true
    error.value = ''
  }
  try {
    const [cfg, list] = await Promise.all([fetchConfig(), fetchProviders()])
    config.value = cfg
    providerList.value = list
  } catch (err) {
    if (!preserveBanners) error.value = messageOf(err)
  } finally {
    if (!preserveBanners) loading.value = false
  }
}

/** 供应商变更后静默同步顶部指纹与缺密钥提醒，绝不清空操作刚写下的 warning / notice。 */
async function refreshConfigSilently() {
  try {
    config.value = await fetchConfig()
  } catch {
    // 顶部横幅已展示本次操作结果，静默同步失败不覆盖主反馈
  }
}

function sayOk(text: string) {
  notice.value = text
  error.value = ''
}

function sayFail(message: string) {
  error.value = message
  notice.value = ''
}

onMounted(() => void load())
</script>

<template>
  <div class="space-y-5">
    <PageHeader :title="section.label">
      <template #actions>
        <span v-if="config" class="brut-tag brut-tag-slab">REV {{ config.revision }}</span>
      </template>
      <template #desc>
        <p>
          {{ section.help || '改完保存后，下一次生成生效；正在跑的任务不受影响。' }}
        </p>
      </template>
    </PageHeader>

    <p v-if="error" class="brut-note brut-note-fail">{{ error }}</p>
    <p v-if="notice" class="brut-note brut-note-ok">{{ notice }}</p>

    <div v-if="loading" class="brut-card px-4 py-8 text-sm text-subtle">加载中…</div>

    <template v-else-if="config">
      <p v-if="config.missing_key" class="brut-note brut-note-warn">⚠ {{ config.missing_key }}</p>

      <ConfigProvidersPanel
        v-if="showProviders"
        :provider-list="providerList"
        @update:provider-list="providerList = $event"
        @refresh-config="refreshConfigSilently"
        @ok="sayOk"
        @fail="sayFail"
      />

      <ConfigGroupsPanel
        v-if="shownGroups.length"
        :config="config"
        :groups="shownGroups"
        @update:config="config = $event"
        @reload="void load(true)"
        @ok="sayOk"
        @fail="sayFail"
      />

      <p
        v-if="!shownGroups.length && !showProviders"
        class="brut-card px-4 py-6 text-sm text-subtle"
      >
        「{{ section.label }}」暂时没有可调的配置项。
      </p>
    </template>
  </div>
</template>
