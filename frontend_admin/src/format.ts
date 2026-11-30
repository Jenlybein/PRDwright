/**
 * 管理端共用的展示格式化（时长与本地时间）。
 *
 * 为什么收成唯一一处：同一份时长和 UTC 时间戳会出现在概览、任务、用户、
 * 邀请码、操作记录、系统日志六张页里。各写各的格式化，一处截 UTC 字符串、
 * 一处转本地时间、一处只留日期，管理员对着两张表根本对不上号。
 */

/**
 * 秒数 → 人读的时长（`30s` / `2m 30s` / `1h 20m`）。
 *
 * 刻意**不显示秒的小数**：任务耗时是给人判断「慢不慢」的，小数位只会挤占列宽。
 */
export function formatDuration(seconds: number): string {
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`
  const hours = Math.floor(minutes / 60)
  return `${hours}h ${minutes % 60}m`
}

/**
 * 解析后端给的 UTC ISO 时间串。
 *
 * 业务表存的是**不带时区标记**的 UTC 串（如 `2026-10-23T09:41:08`），应用日志与
 * 部分过期时间带 `Z` 或 `+00:00`。若直接把无时区串交给 `new Date()`，浏览器会按
 * 本地时区解析，导致东八区整体差 8 小时；这里先识别是否已有时区后缀，没有就补 `Z`。
 */
function parseUtcInstant(value: string): Date | null {
  const trimmed = value.trim()
  if (!trimmed) return null
  const hasZone = /(?:[zZ]|[+-]\d{2}:?\d{2})$/.test(trimmed)
  const date = new Date(hasZone ? trimmed : `${trimmed}Z`)
  return Number.isNaN(date.getTime()) ? null : date
}

/**
 * UTC ISO 串 → 浏览器**本地时间**（默认精确到秒 `YYYY-MM-DD HH:mm:ss`）。
 *
 * 日志页传 `{ withMs: true }` 保留毫秒（`.SSS`），其余页面统一精确到秒。
 */
export function formatLocalTime(
  value: string | null | undefined,
  options: { withMs?: boolean; fallback?: string } = {},
): string {
  const { withMs = false, fallback = '—' } = options
  if (!value) return fallback
  const date = parseUtcInstant(value)
  if (!date) return value
  const pad = (n: number) => String(n).padStart(2, '0')
  const datePart = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
  const timePart = `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  if (!withMs) return `${datePart} ${timePart}`
  return `${datePart} ${timePart}.${String(date.getMilliseconds()).padStart(3, '0')}`
}
