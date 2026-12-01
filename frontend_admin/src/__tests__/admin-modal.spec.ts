/**
 * 通用弹窗的用例。
 *
 * 这几个行为是「所有弹窗共用一套实现」的全部理由——写错任何一个，
 * 受害的是每一个用到它的页面，而且都不会报错：
 *
 * 1. **Esc 能关**：键盘用户不该被迫去点那个「关闭」。
 * 2. **点遮罩能关，点面板内部不能关**：后者会让「在输入框里点一下」变成取消。
 * 3. **打开时锁 body 滚动，关闭时解锁**：不锁的话滚轮会带着底下的页面走；
 *    不解锁的话整个后台再也滚不动（组件被路由切走时也必须解锁）。
 */

import { afterEach, describe, expect, it } from 'vitest'
import { enableAutoUnmount, mount } from '@vue/test-utils'

import AdminModal from '@/components/AdminModal.vue'

enableAutoUnmount(afterEach)

function mountModal(open = true, extraSlots: Record<string, string> = {}) {
  return mount(AdminModal, {
    props: { open, title: '删除账号' },
    slots: { default: '<p class="probe">正文</p>', ...extraSlots },
  })
}

afterEach(() => {
  document.body.style.overflow = ''
})

describe('AdminModal', () => {
  it('打开时渲染 dialog、aria-labelledby 关联 h2，关闭时不渲染', async () => {
    const wrapper = mountModal(false)
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)

    await wrapper.setProps({ open: true })
    const dialog = wrapper.find('[role="dialog"]')
    expect(dialog.exists()).toBe(true)
    expect(dialog.attributes('aria-modal')).toBe('true')
    const headingId = wrapper.find('h2').attributes('id')
    expect(headingId).toBeTruthy()
    expect(dialog.attributes('aria-labelledby')).toBe(headingId)
    expect(wrapper.text()).toContain('删除账号')
  })

  it('按 Esc 关闭', async () => {
    const wrapper = mountModal()
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    expect(wrapper.emitted('close')).toHaveLength(1)
  })

  it('点遮罩关闭，点面板内部不关闭', async () => {
    const wrapper = mountModal()

    await wrapper.find('.admin-modal-body').trigger('click')
    expect(wrapper.emitted('close')).toBeUndefined()

    await wrapper.find('[role="dialog"]').trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)
  })

  it('打开时锁住页面滚动，关闭后解锁', async () => {
    const wrapper = mountModal()
    expect(document.body.style.overflow).toBe('hidden')

    await wrapper.setProps({ open: false })
    expect(document.body.style.overflow).toBe('')
  })

  it('弹窗还在打开状态时被卸载，也要解锁（否则整页再也滚不动）', () => {
    const wrapper = mountModal()
    expect(document.body.style.overflow).toBe('hidden')

    wrapper.unmount()
    expect(document.body.style.overflow).toBe('')
  })

  it('双弹窗重叠开关时采用引用计数，全部关闭后才解锁滚动', async () => {
    const a = mountModal(true)
    const b = mountModal(true)
    expect(document.body.style.overflow).toBe('hidden')

    await b.setProps({ open: false })
    expect(document.body.style.overflow).toBe('hidden')

    await a.setProps({ open: false })
    expect(document.body.style.overflow).toBe('')
  })

  it('支持 Tab/Shift+Tab 焦点陷阱，且关闭后将焦点归还触发元素', async () => {
    const trigger = document.createElement('button')
    trigger.textContent = '打开'
    document.body.appendChild(trigger)
    trigger.focus()
    expect(document.activeElement).toBe(trigger)

    const wrapper = mount(AdminModal, {
      attachTo: document.body,
      props: { open: false, title: '编辑' },
      slots: {
        default: '<input id="modal-input" type="text" />',
        footer: '<button id="modal-save" type="button">保存</button>',
      },
    })

    await wrapper.setProps({ open: true })
    await wrapper.vm.$nextTick()

    const saveBtn = wrapper.find('#modal-save').element as HTMLElement
    const closeBtn = wrapper.find('header button').element as HTMLElement

    // 面板内处于最后一个可聚焦元素时按 Tab，应回绕到第一个（关闭按钮）
    saveBtn.focus()
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', cancelable: true }))
    expect(document.activeElement).toBe(closeBtn)

    // 处于第一个可聚焦元素时按 Shift+Tab，应回绕到最后一个（保存按钮）
    document.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, cancelable: true }),
    )
    expect(document.activeElement).toBe(saveBtn)

    // 关闭弹窗后焦点归还触发按钮
    await wrapper.setProps({ open: false })
    await wrapper.vm.$nextTick()
    expect(document.activeElement).toBe(trigger)

    trigger.remove()
  })
})
