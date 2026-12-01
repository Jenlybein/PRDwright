/**
 * 尊重系统「减少动态效果」偏好的平滑滚动辅助函数。
 *
 * CSS 的 `scroll-behavior: auto !important` 只管声明式滚动，拦不住 JS 里的
 * `window.scrollTo({ behavior: 'smooth' })` / `scrollIntoView({ behavior: 'smooth' })`。
 * 所有脚本触发的平滑滚动统一经此取行为值。
 */
export function smoothScrollBehavior(): ScrollBehavior {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return 'smooth'
  }
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'
}
