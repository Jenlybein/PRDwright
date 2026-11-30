import { describe, expect, it } from 'vitest'

import { formatDuration, formatLocalTime } from '@/format'

describe('管理端通用格式化（format.ts）', () => {
  it('formatLocalTime 同时兼容无时区 UTC 与带 Z 的 UTC，并转换成本地时间', () => {
    const iso = '2026-10-23T09:41:08'
    const expected = new Date(`${iso}Z`)
    const pad = (n: number) => String(n).padStart(2, '0')
    const want =
      `${expected.getFullYear()}-${pad(expected.getMonth() + 1)}-${pad(expected.getDate())} ` +
      `${pad(expected.getHours())}:${pad(expected.getMinutes())}:${pad(expected.getSeconds())}`

    expect(formatLocalTime(iso)).toBe(want)
    expect(formatLocalTime(`${iso}Z`)).toBe(want)
    expect(formatLocalTime(`${iso}.042Z`, { withMs: true })).toBe(`${want}.042`)
  })

  it('空值走 fallback，默认返回破折号', () => {
    expect(formatLocalTime('')).toBe('—')
    expect(formatLocalTime(null, { fallback: '长期有效' })).toBe('长期有效')
  })

  it('formatDuration 按秒/分/时可读展示', () => {
    expect(formatDuration(45)).toBe('45s')
    expect(formatDuration(150)).toBe('2m 30s')
    expect(formatDuration(4800)).toBe('1h 20m')
  })
})
