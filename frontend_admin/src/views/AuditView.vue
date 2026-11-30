<script setup lang="ts">
/**
 * 审计记录：管理员做过的每一件事。
 *
 * 这个页面的价值在**出事后**才体现出来——「这个账号是谁建的」「那条邀请码是谁发的」
 * 「昨天那次删除是谁点的」。所以它显示的是**不可篡改的既成事实**：
 *
 * 1. **操作者名字是冗余保存的**。账号被删之后这条记录仍在，且仍显示当时的名字。
 *    如果这里改成「实时查用户表」，删号一执行，这条记录就变成空白——
 *    而「谁删的」恰恰是最该被记住的那条。
 * 2. **密码不写进来**。审计表是给人翻的，不是保险箱；后端在记的时候就已经
 *    只记「已重置」而不记新密码。
 */
import { onMounted, ref } from 'vue'

import PageHeader from '@/components/PageHeader.vue'
import { formatLocalTime } from '@/format'

import { fetchAudit, messageOf, type AdminAudit } from '@/services/adminService'

const items = ref<AdminAudit[]>([])
const loading = ref(true)
const error = ref('')

/** 动作码 → 人话（与后端 admin_service / admin_config_service 全部 20 个审计动作一一对应） */
const ACTION_LABELS: Record<string, string> = {
  'user.create': '新建账号',
  'user.active': '启停账号',
  'user.admin': '管理员身份变更',
  'user.password': '重置密码',
  'user.delete': '删除账号',
  'user.quota': '修改用户额度',
  'user.revoke_sessions': '强制下线',
  'user.export': '导出用户数据',
  'invite.create': '新建邀请码',
  'invite.delete': '删除邀请码',
  'job.cancel': '取消任务',
  'job.cancel_stuck': '批量清理卡死任务',
  'config.update': '修改系统配置',
  'config.reset': '恢复默认配置',
  'provider.create': '新增模型配置',
  'provider.update': '编辑模型配置',
  'provider.delete': '删除模型配置',
  'provider.activate': '切换使用中模型',
  'provider.reveal_key': '查看模型密钥',
  'provider.test': '测试模型连通性',
}

const DESTRUCTIVE_ACTIONS = new Set([
  'user.delete',
  'invite.delete',
  'provider.delete',
  'user.revoke_sessions',
  'job.cancel',
  'job.cancel_stuck',
  'config.reset',
  'provider.reveal_key',
])

function actionText(action: string): string {
  return ACTION_LABELS[action] ?? action
}

/** 高危/不可逆或涉密动作用红标签；其余用中性标签 */
function isDestructive(action: string): boolean {
  return DESTRUCTIVE_ACTIONS.has(action)
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    items.value = await fetchAudit()
  } catch (err) {
    error.value = messageOf(err)
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="space-y-5">
    <PageHeader title="操作记录">
      <template #actions>
        <span class="brut-tag brut-tag-slab">{{ items.length }} 条</span>
      </template>
      <template #desc>
        <p>管理员写操作全部留痕；账号删除后记录与操作者名字仍保留。</p>
      </template>
    </PageHeader>

    <p v-if="error" class="brut-note brut-note-fail">{{ error }}</p>

    <section class="brut-card-lg overflow-hidden">
      <div v-if="loading" class="px-4 py-8 text-sm text-subtle">加载中…</div>

      <div v-else class="overflow-x-auto">
        <table class="brut-table min-w-[680px]">
          <thead>
            <tr>
              <th class="w-52">时间</th>
              <th>操作者</th>
              <th>动作</th>
              <th>对象</th>
              <th>说明</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in items" :key="item.id">
              <td class="tnum text-xs">{{ formatLocalTime(item.ts) }}</td>
              <td class="font-bold text-ink">{{ item.actor_name }}</td>
              <td>
                <span
                  class="brut-tag"
                  :class="isDestructive(item.action) ? 'brut-tag-danger' : 'brut-tag-slab'"
                >
                  {{ actionText(item.action) }}
                </span>
              </td>
              <td class="font-mono text-xs">{{ item.target || '—' }}</td>
              <td class="text-xs">{{ item.detail || '—' }}</td>
            </tr>
            <tr v-if="!items.length">
              <td colspan="5" class="px-4 py-10 text-center text-sm text-subtle">
                还没有任何操作记录
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>
