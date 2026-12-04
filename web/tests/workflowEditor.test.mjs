import test from 'node:test'
import assert from 'node:assert/strict'

import {
  EDITOR_NODE,
  addDependency,
  addEditorNode,
  autoLayoutEditor,
  boundsOf,
  buildNodePayloads,
  clampPosition,
  cloneNodes,
  downstreamOf,
  editorSignature,
  fitCamera,
  mergeEditorPositions,
  removeDependency,
  removeNode,
  screenToWorld,
  snapPosition,
  toEditorNodes,
  uniqueNodeName,
  updateNode,
  updateNodeConfig,
  updatePosition,
  undoHistory,
  redoHistory,
  pushHistory,
  validTargets,
  validateEditor,
  worldToScreen,
  wouldCreateCycle,
  zoomAt,
} from '../src/utils/workflowEditor.js'

const node = (key, name, upstream = [], extra = {}) => ({
  key, name, node_type: 'sql', config: {}, upstream, position: null, ...extra,
})

// ---------------------------------------------------------------- 转换

test('编辑器转换：整数 id / 数字上游 → key，历史名字上游可解析', () => {
  const { nodes, unknownUpstreams, duplicateNames } = toEditorNodes([
    { id: 1, name: 'a', node_type: 'sql', config: { sql: 'select 1' }, upstream: [] },
    { id: 2, name: 'b', upstream: [1], position: { x: 120, y: 80 } },
    { id: 3, name: 'c', upstream: ['a', 'ghost', 2] },
  ])
  assert.deepEqual(nodes.map((n) => n.key), ['n1', 'n2', 'n3'])
  assert.deepEqual(nodes[1].upstream, ['n1'])
  assert.deepEqual(nodes[2].upstream, ['n1', 'n2'])
  assert.deepEqual(nodes[1].position, { x: 120, y: 80 })
  assert.equal(nodes[0].position, null)
  assert.equal(nodes[0].config.sql, 'select 1')
  assert.deepEqual(unknownUpstreams, [{ node: 'c', upstream: 'ghost' }])
  assert.deepEqual(duplicateNames, [])
})

test('编辑器转换：字符串上游与后端一致，先按名字解析', () => {
  const { nodes } = toEditorNodes([
    { id: 5, name: 'a' },
    { id: 6, name: '5' },
    { id: 7, name: 'x', upstream: ['5'] },
  ])
  assert.deepEqual(nodes[2].upstream, ['n6'])
})

test('编辑器转换：非法/自引用/重复上游被清洗，保持与后端一致', () => {
  const { nodes, unknownUpstreams } = toEditorNodes([
    { id: 1, name: 'a', upstream: [1, 1, {}, null, 'ghost'] },
  ])
  assert.deepEqual(nodes[0].upstream, [])
  // 自引用与重复项静默清洗；{} / null / ghost 作为无效引用上报
  assert.equal(unknownUpstreams.length, 3)
})

test('保存载荷：key → trim 后的节点名、坐标取整、无效上游过滤', () => {
  const payload = buildNodePayloads([
    node('n1', ' a ', [], { config: { sql: 's' }, position: { x: 12.6, y: 40.4 } }),
    node('n2', 'b', ['n1', 'ghost', 'n1']),
  ])
  assert.equal(payload[0].name, 'a')
  assert.deepEqual(payload[0].position, { x: 13, y: 40 })
  assert.equal(payload[0].config.sql, 's')
  assert.deepEqual(payload[1].upstream, ['a'])
  assert.equal('position' in payload[1], false)
  // 深拷贝：修改载荷不影响编辑器节点
  payload[0].config.sql = 'changed'
  assert.equal(payload[0].config.sql, 'changed')
})

// ---------------------------------------------------------------- 节点增删改

test('新增节点：默认名称按类型去重、配置初始化、key 不重复', () => {
  let nodes = []
  const a = addEditorNode(nodes, 'python', { x: 80, y: 40 })
  nodes = a.nodes
  assert.equal(a.node.name, 'python')
  assert.deepEqual(a.node.upstream, [])
  assert.deepEqual(a.node.config, { script: '' })
  assert.deepEqual(a.node.position, { x: 80, y: 40 })
  const b = addEditorNode(nodes, 'sql')
  nodes = b.nodes
  assert.equal(b.node.name, 'sql')
  assert.deepEqual(b.node.config, { datasource_id: null, target_table: '', sql: '' })
  const c = addEditorNode(nodes, 'sql')
  assert.equal(c.node.name, 'sql_2')
  assert.equal(new Set(c.nodes.map((n) => n.key)).size, 3)
  assert.equal(uniqueNodeName([node('x', 'sql')], 'sql'), 'sql_2')
})

test('更新节点/配置/坐标返回新数组且不改原对象', () => {
  const base = [node('n1', 'a', [], { config: { sql: 'x' } })]
  const renamed = updateNode(base, 'n1', { name: 'b' })
  assert.equal(renamed[0].name, 'b')
  assert.equal(base[0].name, 'a')
  const conf = updateNodeConfig(base, 'n1', { target_table: 't' })
  assert.deepEqual(conf[0].config, { sql: 'x', target_table: 't' })
  assert.deepEqual(base[0].config, { sql: 'x' })
  const pos = updatePosition(base, 'n1', { x: 10, y: 20 })
  assert.deepEqual(pos[0].position, { x: 10, y: 20 })
  assert.equal(base[0].position, null)
  assert.equal(updatePosition(base, 'n1', { x: 'bad', y: 1 })[0].position, null)
})

test('删除节点：级联清理上游引用并返回受影响下游', () => {
  const nodes = [
    node('n1', 'a'),
    node('n2', 'b', ['n1']),
    node('n3', 'c', ['n1', 'n2']),
    node('n4', 'd'),
  ]
  const out = removeNode(nodes, 'n1')
  assert.equal(out.removed.name, 'a')
  assert.deepEqual(out.downstream.map((n) => n.key), ['n2', 'n3'])
  assert.deepEqual(out.nodes.map((n) => n.key), ['n2', 'n3', 'n4'])
  assert.deepEqual(out.nodes[0].upstream, [])
  assert.deepEqual(out.nodes[1].upstream, ['n2'])
  assert.deepEqual(nodes[1].upstream, ['n1'])  // 原数组不变
})

// ---------------------------------------------------------------- 依赖

test('依赖：合法添加、自连/重复/缺失拦截', () => {
  const nodes = [node('n1', 'a'), node('n2', 'b')]
  const ok = addDependency(nodes, 'n1', 'n2')
  assert.equal(ok.ok, true)
  assert.deepEqual(ok.nodes[1].upstream, ['n1'])
  assert.equal(addDependency(ok.nodes, 'n1', 'n2').code, 'duplicate')
  assert.equal(addDependency(ok.nodes, 'n1', 'n1').code, 'self')
  assert.equal(addDependency(ok.nodes, 'n1', 'ghost').code, 'missing')
  assert.equal(addDependency(ok.nodes, 'ghost', 'n1').code, 'missing')
})

test('依赖：直接与间接成环都被拒绝', () => {
  const nodes = [node('n1', 'a'), node('n2', 'b', ['n1'])]
  assert.equal(wouldCreateCycle(nodes, 'n2', 'n1'), true)
  assert.equal(wouldCreateCycle(nodes, 'n1', 'n2'), false)
  assert.equal(addDependency(nodes, 'n2', 'n1').code, 'cycle')

  const chain = [
    node('n1', 'a'),
    node('n2', 'b', ['n1']),
    node('n3', 'c', ['n2']),
  ]
  assert.equal(wouldCreateCycle(chain, 'n3', 'n1'), true)
  assert.equal(wouldCreateCycle(chain, 'n1', 'n3'), false)
  assert.deepEqual(downstreamOf(chain, 'n1'), ['n2', 'n3'])
})

test('依赖：合法目标排除自身、已有边与成环目标', () => {
  const nodes = [
    node('n1', 'a'),
    node('n2', 'b', ['n1']),
    node('n3', 'c'),
  ]
  assert.deepEqual(validTargets(nodes, 'n1'), ['n3'])
  assert.deepEqual(validTargets(nodes, 'n2'), ['n3'])
  assert.deepEqual(validTargets(nodes, 'n3'), ['n1', 'n2'])
  assert.deepEqual(validTargets(nodes, 'ghost'), [])
})

test('删除依赖只清理目标节点的引用', () => {
  const nodes = [node('n1', 'a'), node('n2', 'b', ['n1']), node('n3', 'c', ['n1'])]
  const out = removeDependency(nodes, 'n1', 'n2')
  assert.deepEqual(out[1].upstream, [])
  assert.deepEqual(out[2].upstream, ['n1'])
})

// ---------------------------------------------------------------- 校验

test('校验：空工作流', () => {
  const { errors } = validateEditor([])
  assert.equal(errors.length, 1)
  assert.equal(errors[0].type, 'empty')
  assert.equal(errors[0].key, null)
})

test('校验：空名、重名、悬空、自依赖、环分别上报', () => {
  const nameErrors = validateEditor([
    node('n1', '  '),
    node('n2', 'b'),
    node('n3', ' b '),
  ]).errors
  assert.deepEqual(nameErrors.map((e) => e.type), ['empty-name', 'duplicate-name', 'duplicate-name'])
  assert.deepEqual(nameErrors.map((e) => e.key), ['n1', 'n2', 'n3'])

  const dangling = validateEditor([
    node('n1', 'a', ['ghost']),
  ]).errors
  assert.equal(dangling[0].type, 'dangling')

  const self = validateEditor([
    node('n1', 'a', ['n1']),
  ]).errors
  assert.ok(self.some((e) => e.type === 'self-dependency'))
  assert.ok(self.some((e) => e.type === 'cycle'))
})

test('校验：只标记环上节点，环外下游不误报', () => {
  const { errors } = validateEditor([
    node('n1', 'a', ['n2']),
    node('n2', 'b', ['n1']),
    node('n3', 'c', ['n1']),
  ])
  const cycleKeys = errors.filter((e) => e.type === 'cycle').map((e) => e.key)
  assert.deepEqual(cycleKeys.sort(), ['n1', 'n2'])
})

// ---------------------------------------------------------------- 坐标与布局

test('位置合并：有坐标保留，缺失坐标补到已定位区域下方', () => {
  const merged = mergeEditorPositions([
    node('n1', 'a', [], { position: { x: 100, y: 50 } }),
    node('n2', 'b', ['n1']),
  ])
  assert.deepEqual(merged[0].position, { x: 100, y: 50 })
  assert.ok(merged[1].position)
  assert.ok(merged[1].position.y >= 50 + EDITOR_NODE.h)
  assert.ok(merged[1].position.x >= 0)
})

test('位置合并：全部缺失坐标时按拓扑自动分层', () => {
  const merged = mergeEditorPositions([
    node('n1', 'a'),
    node('n2', 'b', ['n1']),
  ])
  assert.ok(merged[0].position)
  assert.ok(merged[1].position.y > merged[0].position.y)
})

test('自动整理：忽略现有坐标按拓扑重排', () => {
  const nodes = [
    node('n1', 'a', [], { position: { x: 900, y: 900 } }),
    node('n2', 'b', ['n1'], { position: { x: 900, y: 900 } }),
  ]
  const out = autoLayoutEditor(nodes)
  assert.notDeepEqual(out[0].position, { x: 900, y: 900 })
  assert.ok(out[1].position.y > out[0].position.y)
  assert.deepEqual(nodes[0].position, { x: 900, y: 900 })
  assert.deepEqual(autoLayoutEditor([]), [])
})

test('包围盒：覆盖所有节点与节点尺寸', () => {
  const b = boundsOf([
    node('n1', 'a', [], { position: { x: 100, y: 50 } }),
    node('n2', 'b', [], { position: { x: 300, y: 200 } }),
  ])
  assert.deepEqual(b, {
    minX: 100,
    minY: 50,
    maxX: 300 + EDITOR_NODE.w,
    maxY: 200 + EDITOR_NODE.h,
    width: 200 + EDITOR_NODE.w,
    height: 150 + EDITOR_NODE.h,
  })
  assert.equal(boundsOf([]), null)
})

test('网格吸附与边界约束', () => {
  assert.deepEqual(snapPosition({ x: 13, y: 21 }, 8), { x: 16, y: 24 })
  assert.deepEqual(snapPosition({ x: -5, y: 4 }, 8), { x: -8, y: 8 })
  assert.equal(snapPosition({ x: 'bad', y: 0 }), null)
  assert.deepEqual(clampPosition({ x: 3, y: 5 }), { x: 24, y: 24 })
  assert.deepEqual(clampPosition({ x: 2_000_000, y: 2_000_000 }), {
    x: 1_000_000, y: 1_000_000,
  })
})

// ---------------------------------------------------------------- 相机

test('坐标换算：屏幕/世界往返', () => {
  const rect = { left: 100, top: 50 }
  const camera = { x: 20, y: 30, scale: 2 }
  const world = screenToWorld(140, 90, rect, camera)
  assert.deepEqual(world, { x: 10, y: 5 })
  assert.deepEqual(worldToScreen(world.x, world.y, rect, camera), { x: 140, y: 90 })
})

test('缩放：锚点下的世界坐标保持不变，比例限制在 40%–200%', () => {
  const camera = { x: 20, y: 30, scale: 1 }
  const anchor = { x: 200, y: 100 }
  const before = screenToWorld(anchor.x, anchor.y, { left: 0, top: 0 }, camera)
  const zoomed = zoomAt(camera, anchor, 2)
  const after = screenToWorld(anchor.x, anchor.y, { left: 0, top: 0 }, zoomed)
  assert.equal(zoomed.scale, 2)
  assert.ok(Math.abs(before.x - after.x) < 1e-9)
  assert.ok(Math.abs(before.y - after.y) < 1e-9)
  assert.equal(zoomAt({ x: 0, y: 0, scale: 1.8 }, anchor, 10).scale, 2)
  assert.equal(zoomAt({ x: 0, y: 0, scale: 1 }, anchor, 0.01).scale, 0.4)
})

test('适应画布：居中、默认封顶 100%、极小时不低于 40%', () => {
  const cam = fitCamera(
    { minX: 100, minY: 50, width: 400, height: 300 },
    { width: 1000, height: 600 },
  )
  assert.deepEqual(cam, { x: 200, y: 100, scale: 1 })
  const tiny = fitCamera(
    { minX: 0, minY: 0, width: 2000, height: 2000 },
    { width: 200, height: 200 },
  )
  assert.equal(tiny.scale, 0.4)
  assert.deepEqual(fitCamera(null, { width: 800, height: 600 }), { x: 48, y: 48, scale: 1 })
})

// ---------------------------------------------------------------- 历史

test('历史：最多 50 步，新操作清空 redo', () => {
  let h = { past: [], future: [] }
  for (let i = 0; i < 55; i += 1) h = pushHistory(h, i, 50)
  assert.equal(h.past.length, 50)
  assert.equal(h.past[0], 5)
  assert.equal(h.past[49], 54)
  assert.deepEqual(h.future, [])
  const cleared = pushHistory({ past: ['a'], future: ['x'] }, 'b')
  assert.deepEqual(cleared.future, [])
})

test('历史：撤销/重做顺序正确，空栈返回 null', () => {
  const h = { past: ['a', 'b'], future: [] }
  const u = undoHistory(h, 'c')
  assert.equal(u.state, 'b')
  assert.deepEqual(u.past, ['a'])
  assert.deepEqual(u.future, ['c'])
  const r = redoHistory(u, 'b')
  assert.equal(r.state, 'c')
  assert.deepEqual(r.past, ['a', 'b'])
  assert.deepEqual(r.future, [])
  assert.equal(undoHistory({ past: [], future: [] }, 'x'), null)
  assert.equal(redoHistory({ past: [], future: [] }, 'x'), null)
})

test('历史快照：深拷贝配置/上游/坐标', () => {
  const original = [node('n1', 'a', ['n2'], {
    config: { sql: 'x' }, position: { x: 1, y: 2 },
  })]
  const copy = cloneNodes(original)
  copy[0].config.sql = 'changed'
  copy[0].upstream.push('n3')
  copy[0].position.x = 99
  assert.equal(original[0].config.sql, 'x')
  assert.deepEqual(original[0].upstream, ['n2'])
  assert.deepEqual(original[0].position, { x: 1, y: 2 })
})

test('脏检查签名：名称/上游/坐标变化会触发', () => {
  const a = [node('n1', 'a', ['n2']), node('n2', 'b')]
  assert.equal(editorSignature(a), editorSignature(cloneNodes(a)))
  assert.notEqual(editorSignature(a), editorSignature(updateNode(a, 'n1', { name: 'x' })))
  assert.notEqual(editorSignature(a), editorSignature(removeDependency(a, 'n2', 'n1')))
  const moved = updatePosition(a, 'n1', { x: 80, y: 32 })
  assert.notEqual(editorSignature(a), editorSignature(moved))
})
