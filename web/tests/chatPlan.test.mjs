import test from 'node:test'
import assert from 'node:assert/strict'

import {
  applyPlanStep, isPinnedToBottom, markPlanCancelled, markPlanConfirmed, markPlanFailed,
  planProgress, planStatusMeta, stepStatusMeta,
} from '../src/utils/chatPlan.js'

function plan() {
  return {
    version: 1,
    source: 'rule',
    status: 'running',
    steps: [
      { id: 's1', title: '查 A', status: 'success' },
      { id: 's2', title: '查 B', status: 'running' },
    ],
  }
}

test('applyPlanStep 按 id 替换并采用事件进度', () => {
  const p = plan()
  const next = applyPlanStep(p, {
    step: { id: 's2', status: 'success', summary: 'ok' },
    plan_status: 'success',
    progress: { total: 2, done: 2, failed: 0, skipped: 0 },
  })
  assert.equal(next.steps[1].status, 'success')
  assert.equal(next.steps[1].summary, 'ok')
  assert.equal(next.status, 'success')
  assert.equal(next.progress.done, 2)
  // 原对象不被修改
  assert.equal(p.steps[1].status, 'running')
})

test('applyPlanStep 未知 id 追加（补充步骤）', () => {
  const next = applyPlanStep(plan(), {
    step: { id: 's3', title: '补充', status: 'running' },
    plan_status: 'running',
  })
  assert.equal(next.steps.length, 3)
  assert.equal(next.steps[2].id, 's3')
  assert.equal(next.progress.total, 3)
})

test('applyPlanStep 空 plan/事件安全', () => {
  assert.equal(applyPlanStep(null, { step: {} }), null)
  const p = plan()
  assert.equal(applyPlanStep(p, null), p)
})

test('planProgress 统计', () => {
  const p = {
    steps: [
      { status: 'success' }, { status: 'error' }, { status: 'skipped' },
      { status: 'waiting_confirm' }, { status: 'pending' }, { status: 'running' },
    ],
  }
  assert.deepEqual(planProgress(p), {
    total: 6, done: 1, failed: 1, skipped: 1,
    pending: 1, running: 1, waiting_confirm: 1,
  })
  assert.equal(planProgress(null).total, 0)
})

test('confirm/cancel 回写 waiting_confirm', () => {
  const p = { status: 'waiting_confirm', steps: [
    { id: 's1', status: 'success' },
    { id: 's2', status: 'waiting_confirm', summary: '请确认' },
  ] }
  const ok = markPlanConfirmed(p, '已上线')
  assert.equal(ok.status, 'success')
  assert.equal(ok.steps[1].status, 'success')
  assert.equal(ok.steps[1].summary, '已上线')
  assert.equal(ok.progress.done, 2)

  const cancel = markPlanCancelled(p)
  assert.equal(cancel.status, 'cancelled')
  assert.equal(cancel.steps[1].status, 'skipped')
  assert.equal(cancel.steps[1].summary, '用户已取消')

  const failed = markPlanFailed(p, '发布失败: Airflow 不可达')
  assert.equal(failed.status, 'failed')
  assert.equal(failed.steps[1].status, 'error')
  assert.equal(failed.steps[1].error, true)
  assert.equal(failed.steps[1].summary, '发布失败: Airflow 不可达')
  assert.equal(failed.progress.failed, 1)
  // 原对象不被修改
  assert.equal(p.steps[1].status, 'waiting_confirm')

  // 其他只读步骤失败过，确认成功也只能是 partial
  const withError = { status: 'waiting_confirm', steps: [
    { id: 's1', status: 'error' },
    { id: 's2', status: 'waiting_confirm' },
  ] }
  assert.equal(markPlanConfirmed(withError, '已上线').status, 'partial')
})

test('isPinnedToBottom 阈值边界', () => {
  assert.equal(isPinnedToBottom(null), true)
  assert.equal(isPinnedToBottom({ scrollHeight: 1000, scrollTop: 700, clientHeight: 220 }), true)
  assert.equal(isPinnedToBottom({ scrollHeight: 1000, scrollTop: 0, clientHeight: 220 }), false)
})

test('状态映射', () => {
  assert.equal(planStatusMeta('waiting_confirm').label, '等待确认')
  assert.equal(planStatusMeta('unknown').label, 'unknown')
  assert.equal(stepStatusMeta('running').icon, 'Loading')
  assert.equal(stepStatusMeta('error').label, '失败')
})
