/**
 * 文档接口 HTTP 适配器：读取 / 手改 / 导出 / 版本链。
 *
 * `toBackendKind` 与 `parsePendingItems` 统一由 `services/codec.ts` 提供，
 * 错误类统一由 `services/errors.ts` 提供（本模块再导出保持兼容）。
 */

import axios from 'axios'

import { parsePendingItems, toBackendKind } from '@/services/codec'
import { DocumentsNotFoundError, DocumentVersionConflictError } from '@/services/errors'
import http, { extractBackendMessage } from '@/services/http'
import { parseReview } from '@/utils/review'
import { fromBackendKind, parseRunSummary } from '@/utils/workflow'
import type {
  DocumentKind,
  DocumentRecord,
  DocumentVersionDetail,
  DocumentVersionSummary,
  RunSummary,
} from '@/types'

export { DocumentsNotFoundError, DocumentVersionConflictError, fromBackendKind }

function toDerivedFrom(raw: unknown): DocumentRecord['derivedFrom'] {
  if (typeof raw !== 'object' || raw === null) return null
  const result: Record<string, { versionNo: number; contentSha: string }> = {}
  for (const [kind, value] of Object.entries(raw as Record<string, unknown>)) {
    if (typeof value !== 'object' || value === null) continue
    const item = value as Record<string, unknown>
    result[kind] = {
      versionNo: typeof item.version_no === 'number' ? item.version_no : 0,
      contentSha: typeof item.content_sha === 'string' ? item.content_sha : '',
    }
  }
  return Object.keys(result).length > 0 ? result : null
}

function toRecord(data: unknown): DocumentRecord | null {
  if (typeof data !== 'object' || data === null) return null
  const raw = data as Record<string, unknown>
  const kind = fromBackendKind(raw.kind)
  if (kind === null) return null
  const summary: RunSummary | null = parseRunSummary(raw.last_run_summary)
  return {
    kind,
    content: typeof raw.content === 'string' ? raw.content : '',
    runSummary: summary,
    pendingItems: parsePendingItems(raw.pending_items),
    review: parseReview(raw.review),
    reviewFailedAt: typeof raw.review_failed_at === 'string' ? raw.review_failed_at : null,
    versionNo: typeof raw.version_no === 'number' ? raw.version_no : 0,
    partial: raw.partial === true,
    updatedAt: typeof raw.updated_at === 'string' ? raw.updated_at : '',
    stale: raw.stale === true,
    derivedFrom: toDerivedFrom(raw.derived_from),
  }
}

/** 读取某方案下的全部文档。对应 `GET /api/solutions/{id}/documents`。 */
export async function fetchDocuments(solutionId: number): Promise<DocumentRecord[]> {
  try {
    const { data } = await http.get<{ documents?: unknown[] }>(
      `/api/solutions/${solutionId}/documents`,
    )
    const items = Array.isArray(data?.documents) ? data.documents : []
    return items.map(toRecord).filter((item): item is DocumentRecord => item !== null)
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) {
      throw new DocumentsNotFoundError()
    }
    throw new Error(extractBackendMessage(error, '无法读取文档'))
  }
}

/** 导出交付包 ZIP。对应 `GET /api/solutions/{id}/export`。 */
export async function fetchDeliveryZip(solutionId: number): Promise<Blob> {
  try {
    const response = await http.get(`/api/solutions/${solutionId}/export`, {
      responseType: 'blob',
    })
    return response.data as Blob
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) {
      throw new DocumentsNotFoundError()
    }
    throw new Error(extractBackendMessage(error, '导出交付包失败'))
  }
}

/** 保存用户编辑后的正文（可选带版本锁）。对应 `PUT /api/solutions/{id}/documents/{kind}`。 */
export async function saveDocument(
  solutionId: number,
  kind: DocumentKind,
  content: string,
  expectedVersionNo?: number,
): Promise<DocumentRecord> {
  try {
    const payload: { content: string; expected_version_no?: number } = { content }
    if (expectedVersionNo !== undefined) payload.expected_version_no = expectedVersionNo
    const { data } = await http.put(
      `/api/solutions/${solutionId}/documents/${toBackendKind(kind)}`,
      payload,
    )
    const record = toRecord(data)
    if (record === null) throw new Error('保存文档失败')
    return record
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) {
      throw new DocumentsNotFoundError()
    }
    if (axios.isAxiosError(error) && error.response?.status === 409) {
      throw new DocumentVersionConflictError(
        extractBackendMessage(error, '正文已被更新，请刷新后重试'),
      )
    }
    throw new Error(extractBackendMessage(error, '保存文档失败'))
  }
}

// ---------------------------------------------------------------------------
// 版本链
// ---------------------------------------------------------------------------

function toVersionSummary(data: unknown): DocumentVersionSummary | null {
  if (typeof data !== 'object' || data === null) return null
  const raw = data as Record<string, unknown>
  if (typeof raw.version_id !== 'number') return null
  return {
    versionId: raw.version_id,
    versionNo: typeof raw.version_no === 'number' ? raw.version_no : 0,
    source: typeof raw.source === 'string' ? raw.source : '',
    note: typeof raw.note === 'string' ? raw.note : '',
    contentSha: typeof raw.content_sha === 'string' ? raw.content_sha : '',
    contentLength: typeof raw.content_length === 'number' ? raw.content_length : 0,
    createdAt: typeof raw.created_at === 'string' ? raw.created_at : '',
    isCurrent: raw.is_current === true,
    partial: raw.partial === true,
  }
}

function toVersionDetail(data: unknown): DocumentVersionDetail | null {
  if (typeof data !== 'object' || data === null) return null
  const raw = data as Record<string, unknown>
  if (typeof raw.version_id !== 'number') return null
  return {
    versionId: raw.version_id,
    versionNo: typeof raw.version_no === 'number' ? raw.version_no : 0,
    content: typeof raw.content === 'string' ? raw.content : '',
    pendingItems: parsePendingItems(raw.pending_items),
    runSummary: parseRunSummary(raw.last_run_summary),
    reviewFailedAt: typeof raw.review_failed_at === 'string' ? raw.review_failed_at : null,
    source: typeof raw.source === 'string' ? raw.source : '',
    note: typeof raw.note === 'string' ? raw.note : '',
    partial: raw.partial === true,
    createdAt: typeof raw.created_at === 'string' ? raw.created_at : '',
    updatedAt: typeof raw.updated_at === 'string' ? raw.updated_at : '',
    isCurrent: raw.is_current === true,
  }
}

/** 读取版本列表。对应 `GET /api/solutions/{id}/documents/{kind}/versions`。 */
export async function fetchVersions(
  solutionId: number,
  kind: DocumentKind,
): Promise<DocumentVersionSummary[]> {
  try {
    const { data } = await http.get<{ versions?: unknown[] }>(
      `/api/solutions/${solutionId}/documents/${toBackendKind(kind)}/versions`,
    )
    const items = Array.isArray(data?.versions) ? data.versions : []
    return items
      .map(toVersionSummary)
      .filter((item): item is DocumentVersionSummary => item !== null)
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) {
      throw new DocumentsNotFoundError()
    }
    throw new Error(extractBackendMessage(error, '无法读取版本历史'))
  }
}

/** 读取单条版本详情。对应 `GET /api/solutions/{id}/documents/{kind}/versions/{version_id}`。 */
export async function fetchVersion(
  solutionId: number,
  kind: DocumentKind,
  versionId: number,
): Promise<DocumentVersionDetail> {
  try {
    const { data } = await http.get(
      `/api/solutions/${solutionId}/documents/${toBackendKind(kind)}/versions/${versionId}`,
    )
    const detail = toVersionDetail(data)
    if (detail === null) throw new Error('版本内容不可用')
    return detail
  } catch (error) {
    throw new Error(extractBackendMessage(error, '无法读取该版本'))
  }
}

/** 存为新版本。对应 `POST /api/solutions/{id}/documents/{kind}/checkpoint`。 */
export async function checkpointDocument(
  solutionId: number,
  kind: DocumentKind,
  content: string,
  note = '',
): Promise<DocumentRecord> {
  try {
    const { data } = await http.post(
      `/api/solutions/${solutionId}/documents/${toBackendKind(kind)}/checkpoint`,
      { content, note },
    )
    const record = toRecord(data)
    if (record === null) throw new Error('保存为新版本失败')
    return record
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) {
      throw new DocumentsNotFoundError()
    }
    throw new Error(extractBackendMessage(error, '保存为新版本失败'))
  }
}

/** 恢复历史版本。对应 `POST /api/solutions/{id}/documents/{kind}/restore`。 */
export async function restoreVersion(
  solutionId: number,
  kind: DocumentKind,
  versionId: number,
): Promise<DocumentRecord> {
  try {
    const { data } = await http.post(
      `/api/solutions/${solutionId}/documents/${toBackendKind(kind)}/restore`,
      { version_id: versionId },
    )
    const record = toRecord(data)
    if (record === null) throw new Error('恢复版本失败')
    return record
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 404) {
      throw new DocumentsNotFoundError()
    }
    throw new Error(extractBackendMessage(error, '恢复版本失败'))
  }
}

/** 删除历史版本。对应 `DELETE /api/solutions/{id}/documents/{kind}/versions/{version_id}`。 */
export async function deleteVersion(
  solutionId: number,
  kind: DocumentKind,
  versionId: number,
): Promise<void> {
  try {
    await http.delete(
      `/api/solutions/${solutionId}/documents/${toBackendKind(kind)}/versions/${versionId}`,
    )
  } catch (error) {
    throw new Error(extractBackendMessage(error, '删除版本失败'))
  }
}
