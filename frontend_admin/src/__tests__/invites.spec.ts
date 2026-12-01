/**
 * 邀请码管理页用例：
 * 1. 输入小写字母时显式转为大写，确保所见即所提交；
 * 2. 弹窗提交失败时在弹窗内部以 role="alert" 展示错误，不被遮罩遮挡。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { enableAutoUnmount, mount } from '@vue/test-utils'

enableAutoUnmount(afterEach)

vi.mock('@/services/adminService', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/adminService')>()
  return {
    ...actual,
    fetchInvites: vi.fn(),
    createInvite: vi.fn(),
    deleteInvite: vi.fn(),
  }
})

import { createInvite, fetchInvites } from '@/services/adminService'
import { ApiError } from '@/services/errors'
import InvitesView from '@/views/InvitesView.vue'

const fetchMock = vi.mocked(fetchInvites)
const createMock = vi.mocked(createInvite)

beforeEach(() => {
  setActivePinia(createPinia())
  fetchMock.mockReset()
  createMock.mockReset()
})

describe('邀请码管理页', () => {
  it('输入邀请码自动转大写，并在弹窗内联显示提交错误', async () => {
    fetchMock.mockResolvedValue([])
    createMock.mockRejectedValue(new ApiError('邀请码已存在', 409))

    const wrapper = mount(InvitesView, { global: { plugins: [createPinia()] } })
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled())

    await wrapper.findAll('button').find((b) => b.text().includes('新建邀请码'))!.trigger('click')
    await wrapper.vm.$nextTick()

    const codeInput = wrapper.find('[role="dialog"] input[type="text"]')
    await codeInput.setValue('alpha2')
    expect((codeInput.element as HTMLInputElement).value).toBe('ALPHA2')

    await wrapper.find('[role="dialog"] form').trigger('submit')
    await vi.waitFor(() => {
      expect(createMock).toHaveBeenCalledWith(expect.objectContaining({ code: 'ALPHA2' }))
    })
    await wrapper.vm.$nextTick()
    expect(wrapper.find('[role="dialog"] [role="alert"]').text()).toContain('邀请码已存在')
  })
})
