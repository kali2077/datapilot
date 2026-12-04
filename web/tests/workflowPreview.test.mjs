import test from 'node:test'
import assert from 'node:assert/strict'

import {
  nodeContent,
  nodeOriginMeta,
  nodeSubtitle,
  nodeTypeMeta,
} from '../src/utils/workflowPreview.js'

test('nodeTypeMeta maps known and unknown types', () => {
  assert.deepEqual(nodeTypeMeta('sql'), { label: 'SQL', tag: 'primary' })
  assert.deepEqual(nodeTypeMeta('datax'), { label: 'DataX', tag: 'success' })
  assert.deepEqual(nodeTypeMeta('python'), { label: 'Python', tag: 'warning' })
  assert.deepEqual(nodeTypeMeta(''), { label: '未知', tag: 'info' })
  assert.deepEqual(nodeTypeMeta('other'), { label: 'other', tag: 'info' })
})

test('nodeOriginMeta labels user/ai/unset', () => {
  assert.equal(nodeOriginMeta({ sql_origin: 'user' }).label, '用户提供')
  assert.equal(nodeOriginMeta({ sql_origin: 'ai' }).label, 'AI 生成')
  assert.equal(nodeOriginMeta({}).label, '')
  assert.equal(nodeOriginMeta(null).label, '')
})

test('nodeSubtitle prioritizes datasource.target / sync job', () => {
  assert.equal(
    nodeSubtitle({ node_type: 'sql', datasource: 'demo', target_table: 'dwd' }),
    'demo.dwd',
  )
  assert.equal(nodeSubtitle({ node_type: 'sql', datasource: 'demo' }), 'demo')
  assert.equal(nodeSubtitle({ node_type: 'datax', sync_job: 'sync_x' }), '任务：sync_x')
  assert.equal(nodeSubtitle({ node_type: 'datax' }), '')
  assert.equal(nodeSubtitle({ node_type: 'python' }), '')
})

test('nodeContent reads sql or script safely', () => {
  assert.equal(nodeContent({ sql: 'SELECT 1' }), 'SELECT 1')
  assert.equal(nodeContent({ script: 'print(1)' }), 'print(1)')
  assert.equal(nodeContent({}), '')
  assert.equal(nodeContent(null), '')
})
