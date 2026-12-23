import { reactive } from 'vue'

export type ToastTone = 'success' | 'danger' | 'info'

export interface ToastItem {
  id: number
  text: string
  tone: ToastTone
}

/** 全局轻提示队列，由壳层的 ToastHost 统一渲染。 */
export const toastState = reactive<{ items: ToastItem[] }>({ items: [] })

let nextId = 1
const TOAST_DURATION = 3200

export function dismissToast(id: number): void {
  const index = toastState.items.findIndex((item) => item.id === id)
  if (index >= 0) toastState.items.splice(index, 1)
}

export function pushToast(text: string, tone: ToastTone = 'success'): void {
  const item: ToastItem = { id: nextId++, text, tone }
  toastState.items.push(item)
  setTimeout(() => dismissToast(item.id), TOAST_DURATION)
}

/** 页面内调用：成功/失败在顶部短暂出现，替代各页 notice / error 段落。 */
export function useToast() {
  return {
    push: pushToast,
    success: (text: string) => pushToast(text, 'success'),
    error: (text: string) => pushToast(text, 'danger'),
  }
}
