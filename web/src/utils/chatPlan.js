/** 计划卡纯函数：合并 plan_step 事件、统计进度、确认/取消回写、滚动判定。 */

export function planProgress(plan) {
  const steps = plan?.steps || []
  const p = {
    total: steps.length, done: 0, failed: 0, skipped: 0,
    pending: 0, running: 0, waiting_confirm: 0,
  }
  for (const s of steps) {
    const st = s.status
    if (st === 'success') p.done += 1
    else if (st === 'error') p.failed += 1
    else if (st === 'skipped') p.skipped += 1
    else if (st === 'running') p.running += 1
    else if (st === 'waiting_confirm') p.waiting_confirm += 1
    else p.pending += 1
  }
  return p
}

/** 按 step.id 合并事件；未知 id 追加（执行中追加的补充步骤）。 */
export function applyPlanStep(plan, event) {
  if (!plan || !event || !event.step) return plan
  const step = event.step
  const steps = [...(plan.steps || [])]
  const idx = steps.findIndex((s) => s.id === step.id)
  if (idx >= 0) steps[idx] = { ...steps[idx], ...step }
  else steps.push({ ...step })
  const next = {
    ...plan,
    steps,
    status: event.plan_status || plan.status,
  }
  next.progress = event.progress || planProgress(next)
  return next
}

function resolveWaiting(plan, status, summary) {
  if (!plan) return plan
  const steps = (plan.steps || []).map((s) => (
    s.status === 'waiting_confirm'
      ? { ...s, status, summary: summary || s.summary || '' }
      : s
  ))
  const next = { ...plan, steps }
  next.progress = planProgress(next)
  return next
}

export function markPlanConfirmed(plan, summary = '') {
  if (!plan) return plan
  const next = resolveWaiting(plan, 'success', summary)
  const hasError = next.steps.some((s) => s.status === 'error')
  return { ...next, status: hasError ? 'partial' : 'success' }
}

export function markPlanCancelled(plan) {
  if (!plan) return plan
  const next = resolveWaiting(plan, 'skipped', '用户已取消')
  return { ...next, status: 'cancelled' }
}

export function markPlanFailed(plan, summary = '') {
  if (!plan) return plan
  const steps = (plan.steps || []).map((s) => (
    s.status === 'waiting_confirm'
      ? { ...s, status: 'error', error: true, summary: summary || s.summary || '' }
      : s
  ))
  const next = { ...plan, steps }
  next.progress = planProgress(next)
  return { ...next, status: 'failed' }
}

export function isPinnedToBottom(el, threshold = 80) {
  if (!el) return true
  return el.scrollHeight - el.scrollTop - el.clientHeight <= threshold
}

export const PLAN_STATUS_META = {
  pending: { label: '待执行', type: 'info' },
  running: { label: '执行中', type: 'primary' },
  success: { label: '已完成', type: 'success' },
  partial: { label: '部分失败', type: 'warning' },
  failed: { label: '执行失败', type: 'danger' },
  skipped: { label: '已跳过', type: 'info' },
  waiting_confirm: { label: '等待确认', type: 'warning' },
  cancelled: { label: '已取消', type: 'info' },
}

export const STEP_STATUS_META = {
  pending: { label: '待执行', icon: 'Clock' },
  running: { label: '执行中', icon: 'Loading' },
  success: { label: '完成', icon: 'CircleCheck' },
  error: { label: '失败', icon: 'CircleClose' },
  skipped: { label: '已跳过', icon: 'Remove' },
  waiting_confirm: { label: '待确认', icon: 'Warning' },
}

export function planStatusMeta(status) {
  return PLAN_STATUS_META[status] || { label: status || '未知', type: 'info' }
}

export function stepStatusMeta(status) {
  return STEP_STATUS_META[status] || { label: status || '未知', icon: 'Clock' }
}
