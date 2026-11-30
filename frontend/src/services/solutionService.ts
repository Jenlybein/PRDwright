/**
 * 方案接口 HTTP 适配器：列表 / 创建 / 读取 / 更新 / 删除 / 对话轮次。
 */

import axios from 'axios'

import { normalizeStatePayload } from '@/services/codec'
import { SolutionNotFoundError } from '@/services/errors'
import http, { extractBackendMessage } from '@/services/http'
import type {
  ChatMessage,
  ChatStage,
  SolutionDetail,
  SolutionSavePayload,
  SolutionSummary,
} from '@/types'

export { SolutionNotFoundError }

function toSummary(data: unknown): SolutionSummary {
  const raw = (data ?? {}) as Partial<SolutionSummary>
  return {
    id: typeof raw.id === 'number' ? raw.id : 0,
    title: typeof raw.title === 'string' ? raw.title : '',
    mode: typeof raw.mode === 'string' ? raw.mode : '',
    stage: typeof raw.stage === 'string' ? raw.stage : '',
    created_at: typeof raw.created_at === 'string' ? raw.created_at : '',
    updated_at: typeof raw.updated_at === 'string' ? raw.updated_at : '',
    content_updated_at:
      typeof raw.content_updated_at === 'string' ? raw.content_updated_at : '',
  }
}

/** 列出当前用户的方案摘要，最近更新在前。对应 `GET /api/solutions`。 */
export async function fetchSolutions(): Promise<SolutionSummary[]> {
  try {
    const { data } = await http.get<{ solutions: unknown[] }>('/api/solutions')
    const items = Array.isArray(data?.solutions) ? data.solutions : []
    return items.map(toSummary)
  } catch (error) {
    throw new Error(extractBackendMessage(error, '无法获取方案列表'))
  }
}

/** 读取方案详情（含快照状态）。404 抛 `SolutionNotFoundError`。对应 `GET /api/solutions/{id}`。 */
export async function fetchSolution(id: number): Promise<SolutionDetail> {
  try {
    const { data } = await http.get<SolutionDetail>(`/api/solutions/${id}`)
    return { ...toSummary(data), state: normalizeStatePayload(data?.state) }
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) {
      throw new SolutionNotFoundError()
    }
    throw new Error(extractBackendMessage(error, '无法读取该方案'))
  }
}

/** 创建方案。对应 `POST /api/solutions`。 */
export async function createSolution(payload: SolutionSavePayload): Promise<SolutionSummary> {
  try {
    const { data } = await http.post<SolutionSummary>('/api/solutions', payload)
    return toSummary(data)
  } catch (error) {
    throw new Error(extractBackendMessage(error, '创建方案失败'))
  }
}

/** 整份覆盖更新方案；404 返回 `null`。对应 `PUT /api/solutions/{id}`。 */
export async function updateSolution(
  id: number,
  payload: SolutionSavePayload,
): Promise<SolutionDetail | null> {
  try {
    const { data } = await http.put<SolutionDetail>(`/api/solutions/${id}`, payload)
    return { ...toSummary(data), state: normalizeStatePayload(data?.state) }
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) return null
    throw new Error(extractBackendMessage(error, '保存方案失败'))
  }
}

/** 删除方案；404 视为幂等成功。对应 `DELETE /api/solutions/{id}`。 */
export async function deleteSolution(id: number): Promise<void> {
  try {
    await http.delete(`/api/solutions/${id}`)
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) return
    throw new Error(extractBackendMessage(error, '删除方案失败'))
  }
}

/** 读取对话轮次（缺省取全部线程）。对应 `GET /api/solutions/{id}/turns`。 */
export async function fetchTurns(id: number, stage?: ChatStage): Promise<ChatMessage[]> {
  try {
    const { data } = await http.get<{ turns: unknown[] }>(`/api/solutions/${id}/turns`, {
      params: stage ? { stage } : {},
    })
    const items = Array.isArray(data?.turns) ? data.turns : []
    return items.map((item) => item as ChatMessage)
  } catch (error) {
    throw new Error(extractBackendMessage(error, '无法读取对话记录'))
  }
}

/** 清空某条对话线程。对应 `DELETE /api/solutions/{id}/turns?stage=…`。 */
export async function clearTurns(id: number, stage: ChatStage): Promise<void> {
  try {
    await http.delete(`/api/solutions/${id}/turns`, { params: { stage } })
  } catch (error) {
    throw new Error(extractBackendMessage(error, '无法清空对话记录'))
  }
}
