import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { installBackend } from '@/services/backend'
import { createFakeBackend, type FakeBackendClient } from './support/fakeBackend'

let fake: FakeBackendClient
let restoreBackend: (() => void) | null = null

import { useDocumentsStore } from '../stores/documents'
import { useDocumentVersionsStore } from '../stores/documentVersions'
import type {
  DocumentKind,
  DocumentRecord,
  DocumentVersionDetail,
  DocumentVersionSummary,
} from '../types'

/**
 * 文档版本 store 测试。
 *
 * 这一层把「版本链」与「当前正文的工作副本」分开：`documents` 管正文与手改落库，
 * 本 store 管版本列表与两个写动作。几处约定一旦写错都是「不报错但结果不对」：
 *
 * 1. **写动作之后必须重新拉文档**——不拉的话编辑器里还是旧正文，用户以为「恢复没生效」；
 * 2. **写动作之前先把在途的手改冲掉**——否则 `loadAll` 会把未落库的旧草稿盖在恢复结果上；
 * 3. 加载带序号守卫：快速切换文档时先发的响应后到，不能覆盖后发的；
 * 4. 归属不另存一份，直接读 `documents.solutionId`。
 */

/** 造一条版本摘要 */
function summary(
  versionId: number,
  versionNo: number,
  isCurrent = false,
): DocumentVersionSummary {
  return {
    versionId,
    versionNo,
    source: 'prd',
    note: '',
    contentSha: 'sha',
    contentLength: 10,
    createdAt: '2026-10-16T00:00:00',
    isCurrent,
    // 部分完成标记（票 #85）：默认是完整版本
    partial: false,
  }
}

/** 造一份版本详情（摘要 + 正文） */
function detail(versionId: number, versionNo: number, content: string): DocumentVersionDetail {
  return {
    ...summary(versionId, versionNo, false),
    content,
    pendingItems: [],
    runSummary: null,
    reviewFailedAt: null,
    updatedAt: '2026-10-16T02:00:00',
  }
}

/** 造一条文档记录 */
function makeRecord(kind: DocumentKind, content: string): DocumentRecord {
  return {
    kind,
    content,
    runSummary: null,
    pendingItems: [],
    review: null,
    reviewFailedAt: null,
    updatedAt: '2026-10-16T00:00:00',
    stale: false,
    versionNo: 0,
    // 「这份正文可用但不完整」（票 #85）：默认完整
    partial: false,
    derivedFrom: null,
  }
}

function setup(solutionId: number | null = 1) {
  setActivePinia(createPinia())
  const documents = useDocumentsStore()
  const versions = useDocumentVersionsStore()
  fake.documents.list.mockResolvedValue([])
  if (solutionId !== null) documents.attach(solutionId)
  return { documents, versions }
}

beforeEach(() => {
  restoreBackend?.()
  fake = createFakeBackend()
  restoreBackend = installBackend(fake)
  vi.clearAllMocks()
})

describe('useDocumentVersionsStore 的读取', () => {
  it('load：把版本列表落到对应产物上', async () => {
    const { versions } = setup()
    fake.documents.fetchVersions.mockResolvedValue([summary(11, 2, true), summary(10, 1)])

    await versions.load('prd')

    expect(fake.documents.fetchVersions).toHaveBeenCalledWith(1, 'prd')
    expect(versions.versionsByKind.prd.map((v) => v.versionId)).toEqual([11, 10])
    expect(versions.loading).toBe(false)
    expect(versions.error).toBe('')
  })

  it('load：方案还没登记时不做任何请求', async () => {
    const { versions } = setup(null)

    await versions.load('prd')

    expect(fake.documents.fetchVersions).not.toHaveBeenCalled()
  })

  it('load：失败时记下原因并清空该产物的列表', async () => {
    const { versions } = setup()
    versions.versionsByKind.prd = [summary(11, 2)]
    fake.documents.fetchVersions.mockRejectedValue(new Error('无法读取版本历史'))

    await versions.load('prd')

    expect(versions.error).toBe('无法读取版本历史')
    expect(versions.versionsByKind.prd).toEqual([])
    expect(versions.loading).toBe(false)
  })

  it('load：先发的响应后到时被丢弃，不覆盖后发的结果', async () => {
    const { versions } = setup()
    let resolveFirst: (value: DocumentVersionSummary[]) => void = () => {}
    fake.documents.fetchVersions
      .mockImplementationOnce(
        () =>
          new Promise<DocumentVersionSummary[]>((resolve) => {
            resolveFirst = resolve
          }),
      )
      .mockResolvedValueOnce([summary(99, 9)])

    const first = versions.load('prd')
    const second = versions.load('prd')
    await second
    resolveFirst([summary(1, 1)])
    await first

    expect(versions.versionsByKind.prd.map((v) => v.versionId)).toEqual([99])
  })
})

describe('useDocumentVersionsStore 的写入', () => {
  it('checkpoint：写版本后重新拉文档与列表（否则界面还是旧正文）', async () => {
    const { versions } = setup()
    fake.documents.checkpoint.mockResolvedValue(makeRecord('prd', '# 存档'))
    fake.documents.fetchVersions.mockResolvedValue([summary(11, 2, true)])

    const ok = await versions.checkpoint('prd', '# 存档', '定稿')

    expect(ok).toBe(true)
    expect(fake.documents.checkpoint).toHaveBeenCalledWith(1, 'prd', '# 存档', '定稿')
    expect(fake.documents.list).toHaveBeenCalledWith(1) // reload
    expect(versions.versionsByKind.prd).toHaveLength(1)
    expect(versions.error).toBe('')
  })

  it('checkpoint：先把在途的手改冲掉，再写版本', async () => {
    const { documents, versions } = setup()
    fake.documents.save.mockResolvedValue(makeRecord('prd', '# 手改'))
    fake.documents.checkpoint.mockResolvedValue(makeRecord('prd', '# 手改'))
    fake.documents.fetchVersions.mockResolvedValue([])

    // 制造一次「尚未落库的手改」（防抖窗口内）
    documents.save('prd', '# 手改')

    await versions.checkpoint('prd', '# 手改')

    const saveOrder = fake.documents.save.mock.invocationCallOrder[0] ?? 0
    const checkpointOrder = fake.documents.checkpoint.mock.invocationCallOrder[0] ?? 0
    expect(saveOrder).toBeGreaterThan(0) // 手改确实发出去了
    expect(saveOrder).toBeLessThan(checkpointOrder)
  })

  it('restore：调用恢复接口并重新拉文档', async () => {
    const { versions } = setup()
    fake.documents.restore.mockResolvedValue(makeRecord('prd', '# 恢复'))
    fake.documents.fetchVersions.mockResolvedValue([summary(12, 3, true)])

    const ok = await versions.restore('prd', 10)

    expect(ok).toBe(true)
    expect(fake.documents.restore).toHaveBeenCalledWith(1, 'prd', 10)
    expect(fake.documents.list).toHaveBeenCalledWith(1)
  })

  it('写入失败时记下原因并返回 false，不刷新文档', async () => {
    const { versions } = setup()
    fake.documents.restore.mockRejectedValue(new Error('恢复版本失败'))

    const ok = await versions.restore('prd', 10)

    expect(ok).toBe(false)
    expect(versions.error).toBe('恢复版本失败')
    expect(fake.documents.list).not.toHaveBeenCalled()
  })

  it('手改没保存成功时不继续写版本，也不报成功（#81：保存失败不能显示成功）', async () => {
    const { documents, versions } = setup()
    fake.documents.save.mockRejectedValue(new Error('网络断了'))
    fake.documents.checkpoint.mockResolvedValue(makeRecord('prd', '# 手改'))

    // 防抖窗口里还有一笔没落库的手改
    documents.save('prd', '# 手改')

    const ok = await versions.checkpoint('prd', '# 手改')

    expect(ok).toBe(false)
    expect(fake.documents.checkpoint).not.toHaveBeenCalled()
    expect(versions.error).toBe('网络断了')
  })

  it('方案还没登记时直接返回 false，不发请求', async () => {
    const { versions } = setup(null)

    await expect(versions.checkpoint('prd', '# x')).resolves.toBe(false)
    await expect(versions.restore('prd', 1)).resolves.toBe(false)

    expect(fake.documents.checkpoint).not.toHaveBeenCalled()
    expect(fake.documents.restore).not.toHaveBeenCalled()
  })
})

describe('useDocumentVersionsStore 的复位', () => {
  it('clear：清空列表、加载态与错误', async () => {
    const { versions } = setup()
    fake.documents.fetchVersions.mockRejectedValue(new Error('读不到'))
    await versions.load('prd')
    expect(versions.error).toBe('读不到')

    versions.clear()

    expect(versions.versionsByKind).toEqual({ prd: [], 'api-docs': [], prompts: [] })
    expect(versions.error).toBe('')
    expect(versions.loading).toBe(false)
  })
})

describe('useDocumentVersionsStore 的预览', () => {
  it('preview：拉某一版的完整内容并落到 previewDetail', async () => {
    const { versions } = setup()
    fake.documents.fetchVersion.mockResolvedValue(detail(11, 2, '# 第二版正文'))

    await versions.preview('prd', 11)

    expect(fake.documents.fetchVersion).toHaveBeenCalledWith(1, 'prd', 11)
    expect(versions.previewDetail?.versionId).toBe(11)
    expect(versions.previewDetail?.content).toBe('# 第二版正文')
    expect(versions.previewError).toBe('')
    expect(versions.previewLoading).toBe(false)
  })

  it('preview：失败时记原因且不留半份详情', async () => {
    const { versions } = setup()
    fake.documents.fetchVersion.mockRejectedValue(new Error('版本不存在'))

    await versions.preview('prd', 99)

    expect(versions.previewError).toBe('版本不存在')
    expect(versions.previewDetail).toBeNull()
    expect(versions.previewLoading).toBe(false)
  })

  it('preview：先发的响应后到时被丢弃', async () => {
    const { versions } = setup()
    let resolveFirst: (value: DocumentVersionDetail) => void = () => {}
    fake.documents.fetchVersion
      .mockImplementationOnce(
        () =>
          new Promise<DocumentVersionDetail>((resolve) => {
            resolveFirst = resolve
          }),
      )
      .mockResolvedValueOnce(detail(12, 3, '# 第三版'))

    const first = versions.preview('prd', 11)
    const second = versions.preview('prd', 12)
    await second
    resolveFirst(detail(11, 2, '# 第二版'))
    await first

    expect(versions.previewDetail?.versionId).toBe(12)
  })

  it('clearPreview：回到列表态', async () => {
    const { versions } = setup()
    fake.documents.fetchVersion.mockResolvedValue(detail(11, 2, '# x'))
    await versions.preview('prd', 11)

    versions.clearPreview()

    expect(versions.previewDetail).toBeNull()
    expect(versions.previewError).toBe('')
    expect(versions.previewLoading).toBe(false)
  })

  it('load：重新拉列表时回到列表态（列表一变，预览的那一版就可能过期了）', async () => {
    const { versions } = setup()
    fake.documents.fetchVersion.mockResolvedValue(detail(11, 2, '# x'))
    fake.documents.fetchVersions.mockResolvedValue([summary(11, 2, true)])
    await versions.preview('prd', 11)
    expect(versions.previewDetail).not.toBeNull()

    await versions.load('prd')

    expect(versions.previewDetail).toBeNull()
  })
})

describe('useDocumentVersionsStore 的删除', () => {
  it('remove：删历史版本后重拉列表，但**不**重拉当前文档（正文没变）', async () => {
    const { versions } = setup()
    fake.documents.deleteVersion.mockResolvedValue(undefined)
    fake.documents.fetchVersions.mockResolvedValue([summary(12, 2, true)])

    const ok = await versions.remove('prd', 11)

    expect(ok).toBe(true)
    expect(fake.documents.deleteVersion).toHaveBeenCalledWith(1, 'prd', 11)
    expect(fake.documents.fetchVersions).toHaveBeenCalledWith(1, 'prd')
    expect(fake.documents.list).not.toHaveBeenCalled()
    expect(versions.error).toBe('')
  })

  it('remove：被拒（当前版本）时把后端说明记进 error', async () => {
    const { versions } = setup()
    fake.documents.deleteVersion.mockRejectedValue(
      new Error('当前版本不能删除。想换用别的版本，请点「恢复此版本」'),
    )

    const ok = await versions.remove('prd', 11)

    expect(ok).toBe(false)
    expect(versions.error).toContain('当前版本不能删除')
  })

  it('remove：方案还没登记时直接 false，不发请求', async () => {
    const { versions } = setup(null)

    await expect(versions.remove('prd', 11)).resolves.toBe(false)

    expect(fake.documents.deleteVersion).not.toHaveBeenCalled()
  })
})

afterEach(() => {
  restoreBackend?.()
  restoreBackend = null
})
