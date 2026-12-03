/**
 * 查询工作区草稿（localStorage，按用户隔离）。
 *
 * 只保存"查询定义"：数据源、SQL、行数上限、结果/表结构标签定义、当前标签。
 * 绝不保存结果行、表结构详情等运行时数据（容量 + 敏感数据考虑）。
 */
import { ElMessage } from 'element-plus'

export const WORKSPACE_VERSION = 1

export function workspaceKey(userId) {
  return `dp_query_workspace:v${WORKSPACE_VERSION}:${userId}`
}

export function useQueryWorkspace(userId) {
  const key = workspaceKey(userId)
  let timer = null
  let disabled = false
  let warned = false

  function onQuotaError(e) {
    disabled = true
    if (!warned) {
      warned = true
      ElMessage.warning('浏览器本地存储空间不足，查询工作区自动保存已暂停')
    }
    console.warn('[query-workspace] save failed', e)
  }

  function load() {
    if (!userId) return null
    try {
      const raw = localStorage.getItem(key)
      if (!raw) return null
      const data = JSON.parse(raw)
      if (!data || data.v !== WORKSPACE_VERSION || data.ownerUserId !== userId) return null
      return data
    } catch {
      return null
    }
  }

  function write(payload) {
    if (!userId || disabled) return
    try {
      localStorage.setItem(key, JSON.stringify({
        v: WORKSPACE_VERSION,
        ownerUserId: userId,
        savedAt: Date.now(),
        ...payload,
      }))
    } catch (e) {
      onQuotaError(e)
    }
  }

  /** 防抖保存（500ms） */
  function save(payload) {
    if (!userId || disabled) return
    if (timer) clearTimeout(timer)
    timer = setTimeout(() => {
      timer = null
      write(payload)
    }, 500)
  }

  /** 立即写入（页面隐藏/卸载前） */
  function flush(payload) {
    if (timer) {
      clearTimeout(timer)
      timer = null
    }
    if (payload) write(payload)
  }

  function clear() {
    if (timer) {
      clearTimeout(timer)
      timer = null
    }
    try {
      localStorage.removeItem(key)
    } catch { /* ignore */ }
  }

  return { key, load, save, flush, clear }
}
