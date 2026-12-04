import test from 'node:test'
import assert from 'node:assert/strict'

import {
  DAG_SIZES,
  normalizeNodes,
  normalizePosition,
  buildGraph,
  layoutGraph,
  edgePath,
  mergeRunState,
  truncate,
  fitText,
} from '../src/utils/workflowDag.js'

const n = (id, name, upstream = [], extra = {}) => ({ id, name, node_type: 'sql', upstream, ...extra })

// ---------------------------------------------------------------- normalize

test('归一化：id / 数字 / 字符串 / 历史 name 上游都能解析', () => {
  const { nodes, unknownUpstreams, duplicateNames } = normalizeNodes([
    n(1, 'a'),
    n(2, 'b', [1]),
    n('3', 'c', ['2']),
    n(4, 'd', ['a']),
  ])
  assert.equal(nodes.length, 4)
  assert.deepEqual(nodes[0].upstream, [])
  assert.deepEqual(nodes[1].upstream, ['1'])
  assert.deepEqual(nodes[2].upstream, ['2'])
  assert.deepEqual(nodes[3].upstream, ['1'])
  assert.equal(unknownUpstreams.length, 0)
  assert.deepEqual(duplicateNames, [])
})

test('归一化：未知上游、自依赖、重复上游被清洗并上报', () => {
  const { nodes, unknownUpstreams } = normalizeNodes([
    n(1, 'a', [1, 99, 'ghost', 1]),
  ])
  assert.deepEqual(nodes[0].upstream, [])
  assert.deepEqual(unknownUpstreams, [
    { node: 'a', upstream: '99' },
    { node: 'a', upstream: 'ghost' },
  ])
})

test('归一化：同名节点 last-wins 并上报重复', () => {
  const { nodes, duplicateNames } = normalizeNodes([
    n(1, 'same'),
    n(2, 'same'),
    n(3, 'down', ['same']),
  ])
  assert.deepEqual(duplicateNames, ['same'])
  assert.deepEqual(nodes[2].upstream, ['2'])
})

test('归一化：字符串引用优先名字、数字引用按 id（与后端一致）', () => {
  const { nodes } = normalizeNodes([
    n(1, 'a'),
    n(2, '1'),
    n(3, 'x', [1]),
    n(4, 'y', ['1']),
  ])
  assert.deepEqual(nodes[2].upstream, ['1'])  // 数字 1 → id=1 的节点
  assert.deepEqual(nodes[3].upstream, ['2'])  // 名字 "1" → id=2 的节点
})

test('归一化：idFirst 时字符串引用按 id 解析（编辑预览 key 不与节点名混淆）', () => {
  const raw = [
    n('k1', 'k2'),
    n('k2', 'z'),
    n('k3', 'c', ['k2']),
  ]
  assert.deepEqual(normalizeNodes(raw).nodes[2].upstream, ['k1'])
  assert.deepEqual(normalizeNodes(raw, { idFirst: true }).nodes[2].upstream, ['k2'])
})

test('归一化：缺失 name 用 id，unnamed 保留标记', () => {
  const { nodes } = normalizeNodes([{ id: 7, node_type: 'python', unnamed: true }])
  assert.equal(nodes[0].name, '7')
  assert.equal(nodes[0].unnamed, true)
})

// ---------------------------------------------------------------- buildGraph

test('分层：链式 a→b→c', () => {
  const { nodes } = normalizeNodes([n(1, 'a'), n(2, 'b', [1]), n(3, 'c', [2])])
  const g = buildGraph(nodes)
  assert.equal(g.hasCycle, false)
  assert.equal(g.rank.get('1'), 0)
  assert.equal(g.rank.get('2'), 1)
  assert.equal(g.rank.get('3'), 2)
  assert.equal(g.edges.length, 2)
  assert.equal(g.maxRank, 2)
})

test('分层：菱形 a→b/a→c, b+c→d', () => {
  const { nodes } = normalizeNodes([
    n(1, 'a'), n(2, 'b', [1]), n(3, 'c', [1]), n(4, 'd', [2, 3]),
  ])
  const g = buildGraph(nodes)
  assert.deepEqual([...g.layers.get(1).map((x) => x.name)], ['b', 'c'])
  assert.equal(g.layers.get(2)[0].name, 'd')
  assert.equal(g.edges.length, 4)
})

test('分层：多根按输入顺序排在首层，多汇在末层', () => {
  const { nodes } = normalizeNodes([
    n(1, 'r1'), n(2, 'r2'), n(3, 'm', [1, 2]), n(4, 'end', [3]),
  ])
  const g = buildGraph(nodes)
  assert.deepEqual(g.layers.get(0).map((x) => x.name), ['r1', 'r2'])
  assert.deepEqual(g.layers.get(2).map((x) => x.name), ['end'])
})

test('分层：单节点与空输入', () => {
  const empty = buildGraph([])
  assert.equal(empty.maxRank, 0)
  assert.equal(empty.edges.length, 0)

  const { nodes } = normalizeNodes([n(1, 'only')])
  const g = buildGraph(nodes)
  assert.equal(g.layers.get(0).length, 1)
  assert.equal(g.hasCycle, false)
})

test('分层：环不挂死，所有节点仍可布局', () => {
  const { nodes } = normalizeNodes([
    n(1, 'a', [2]), n(2, 'b', [1]),
    n(3, 'after', [2]),
  ])
  const g = buildGraph(nodes)
  assert.equal(g.hasCycle, true)
  assert.equal(g.layers.size >= 1, true)
  assert.equal([...g.layers.values()].flat().length, 3)
})

// ---------------------------------------------------------------- layoutGraph

test('布局：节点坐标、画布尺寸、边路径齐全', () => {
  const { nodes } = normalizeNodes([
    n(1, 'a'), n(2, 'b', [1]), n(3, 'c', [1]), n(4, 'd', [2, 3]),
  ])
  const out = layoutGraph(nodes)
  assert.equal(out.nodes.length, 4)
  assert.equal(out.edges.length, 4)
  const { w, h, pad } = DAG_SIZES.normal
  assert.equal(out.nodeW, w)
  assert.equal(out.nodeH, h)
  // 最大层 2 个节点
  assert.equal(out.width, 2 * (w + DAG_SIZES.normal.gapX) - DAG_SIZES.normal.gapX + pad * 2)
  // 三层
  assert.equal(out.height, h * 3 + DAG_SIZES.normal.gapY * 2 + pad * 2)
  const a = out.nodes.find((x) => x.name === 'a')
  const b = out.nodes.find((x) => x.name === 'b')
  assert.equal(a.y, pad)
  assert.equal(b.y, pad + h + DAG_SIZES.normal.gapY)
  assert.equal(a.rank, 0)
  assert.equal(b.rank, 1)
  for (const e of out.edges) {
    assert.match(e.d, /^M .* C /)
  }
})

test('布局：孤立节点放末层且不连边', () => {
  const { nodes } = normalizeNodes([n(1, 'a'), n(2, 'ghost', [], { orphan: true })])
  const out = layoutGraph(nodes)
  const ghost = out.nodes.find((x) => x.name === 'ghost')
  const a = out.nodes.find((x) => x.name === 'a')
  assert.ok(ghost.y > a.y)
  assert.equal(out.edges.length, 0)
})

test('布局：空节点返回零尺寸', () => {
  const out = layoutGraph([])
  assert.equal(out.width, 0)
  assert.equal(out.height, 0)
  assert.deepEqual(out.nodes, [])
})

test('布局：紧凑模式尺寸更小但结构与普通模式一致', () => {
  const { nodes } = normalizeNodes([n(1, 'a'), n(2, 'b', [1])])
  const normal = layoutGraph(nodes)
  const compact = layoutGraph(nodes, { compact: true })
  assert.equal(compact.nodeW, DAG_SIZES.compact.w)
  assert.ok(compact.width < normal.width)
  assert.ok(compact.height < normal.height)
  assert.deepEqual(compact.nodes.map((x) => x.rank), normal.nodes.map((x) => x.rank))
})

// ---------------------------------------------------------------- saved positions

test('坐标：normalizePosition 只接受有限数值', () => {
  assert.deepEqual(normalizePosition({ x: 12, y: -3 }), { x: 12, y: -3 })
  assert.deepEqual(normalizePosition({ x: '12.5', y: '0' }), { x: 12.5, y: 0 })
  assert.equal(normalizePosition(null), null)
  assert.equal(normalizePosition({ x: 'a', y: 1 }), null)
  assert.equal(normalizePosition({ x: NaN, y: 1 }), null)
  assert.equal(normalizePosition({ x: Infinity, y: 1 }), null)
  assert.equal(normalizePosition({ x: 1 }), null)
})

test('坐标：normalizeNodes 保留合法 position、忽略非法值', () => {
  const { nodes } = normalizeNodes([
    n(1, 'a', [], { position: { x: 120, y: 80 } }),
    n(2, 'b', [], { position: { x: 'oops', y: 3 } }),
  ])
  assert.deepEqual(nodes[0].position, { x: 120, y: 80 })
  assert.equal(nodes[1].position, null)
})

test('布局 usePositions：保存坐标覆盖自动坐标并按范围计算画布尺寸', () => {
  const { nodes } = normalizeNodes([
    n(1, 'a', [], { position: { x: 300, y: 40 } }),
    n(2, 'b', [1], { position: { x: 300, y: 260 } }),
  ])
  const out = layoutGraph(nodes, { usePositions: true })
  const { w, h, pad } = DAG_SIZES.normal
  const a = out.nodes.find((x) => x.name === 'a')
  const b = out.nodes.find((x) => x.name === 'b')
  assert.deepEqual({ x: a.x, y: a.y }, { x: 300, y: 40 })
  assert.deepEqual({ x: b.x, y: b.y }, { x: 300, y: 260 })
  assert.equal(out.width, 300 + w + pad)
  assert.equal(out.height, 260 + h + pad)
  // 未开启 usePositions 时仍用自动布局
  const auto = layoutGraph(nodes)
  assert.notEqual(auto.nodes.find((x) => x.name === 'a').x, 300)
})

test('布局 usePositions：部分节点无坐标时补位到已定位区域下方且不重叠', () => {
  const { nodes } = normalizeNodes([
    n(1, 'a', [], { position: { x: 60, y: 32 } }),
    n(2, 'b', [1], { position: { x: 260, y: 32 } }),
    n(3, 'lost', []),
    n(4, 'lost2', []),
  ])
  const out = layoutGraph(nodes, { usePositions: true })
  const { w, h, gapY, pad } = DAG_SIZES.normal
  const lost = out.nodes.find((x) => x.name === 'lost')
  const lost2 = out.nodes.find((x) => x.name === 'lost2')
  assert.equal(lost.y, 32 + h + gapY)
  assert.equal(lost.x, pad)
  assert.equal(lost2.x, pad + w + DAG_SIZES.normal.gapX)
  assert.equal(lost2.y, lost.y)
  assert.ok(out.height >= lost.y + h + pad)
})

test('布局 usePositions：坐标小于内边距时被钳制', () => {
  const { nodes } = normalizeNodes([n(1, 'a', [], { position: { x: -50, y: 0 } })])
  const out = layoutGraph(nodes, { usePositions: true })
  assert.equal(out.nodes[0].x, DAG_SIZES.normal.pad)
  assert.equal(out.nodes[0].y, DAG_SIZES.normal.pad)
})

test('布局 usePositions：无任何坐标时退回自动布局尺寸', () => {
  const { nodes } = normalizeNodes([n(1, 'a'), n(2, 'b', [1])])
  const auto = layoutGraph(nodes)
  const withOpt = layoutGraph(nodes, { usePositions: true })
  assert.equal(withOpt.width, auto.width)
  assert.equal(withOpt.height, auto.height)
})

test('边路径：目标在上方时使用绕行曲线且仍以 M/C 开头结尾', () => {
  const down = edgePath(100, 60, 100, 200)
  assert.match(down, /^M 100 60 C /)
  assert.ok(down.endsWith('100 200'))
  const up = edgePath(100, 300, 100, 40)
  assert.match(up, /^M 100 300 C /)
  assert.ok(up.endsWith('100 40'))
  const out = layoutGraph(normalizeNodes([
    n(1, 'a', [2], { position: { x: 10, y: 10 } }),
    n(2, 'b', [1], { position: { x: 10, y: 400 } }),
  ]).nodes, { usePositions: true })
  assert.equal(out.edges.length, 2)
  for (const e of out.edges) {
    assert.ok(e.d.startsWith('M '))
    assert.ok(e.d.includes(' C '))
  }
})

// ---------------------------------------------------------------- mergeRunState

test('运行态：缺失 run 补 waiting，按 node_id 匹配', () => {
  const { nodes } = normalizeNodes([n(1, 'a'), n(2, 'b', [1])])
  const { nodes: merged, orphans } = mergeRunState(nodes, [
    { id: 10, node_id: 1, name: 'a', status: 'success' },
  ])
  assert.equal(orphans.length, 0)
  assert.equal(merged[0].status, 'success')
  assert.equal(merged[1].status, 'waiting')
  assert.equal(merged[1].run, null)
})

test('运行态：定义中已不存在的 run 作为 orphan 追加', () => {
  const { nodes } = normalizeNodes([n(1, 'a')])
  const { nodes: merged, orphans } = mergeRunState(nodes, [
    { id: 10, node_id: 1, name: 'a', status: 'success' },
    { id: 11, node_id: 99, name: 'removed', status: 'failed' },
  ])
  assert.equal(orphans.length, 1)
  assert.equal(merged.length, 2)
  const ghost = merged.find((x) => x.name === 'removed')
  assert.equal(ghost.orphan, true)
  assert.equal(ghost.status, 'failed')
  const out = layoutGraph(merged)
  assert.equal(out.nodes.find((x) => x.name === 'removed').rank, 1)
})

test('运行态：快照模式关闭名字兜底，避免重名旧 run 误配新节点', () => {
  const { nodes } = normalizeNodes([n(10, 'y')])
  const runs = [{ id: 1, node_id: 2, name: 'y', status: 'success' }]
  const strict = mergeRunState(nodes, runs, { nameFallback: false })
  assert.equal(strict.nodes[0].status, 'waiting')
  assert.equal(strict.orphans.length, 1)
  const loose = mergeRunState(nodes, runs)
  assert.equal(loose.nodes[0].status, 'success')
  assert.equal(loose.orphans.length, 0)
})

test('运行态：runs 为 null 表示定义态，不改变节点', () => {
  const { nodes } = normalizeNodes([n(1, 'a')])
  const out = mergeRunState(nodes, null)
  assert.equal(out.nodes, nodes)
  assert.equal(out.orphans.length, 0)
})

test('运行态：空 runs 数组保留全部节点为 waiting', () => {
  const { nodes } = normalizeNodes([n(1, 'a'), n(2, 'b')])
  const out = mergeRunState(nodes, [])
  assert.deepEqual(out.nodes.map((x) => x.status), ['waiting', 'waiting'])
})

// ---------------------------------------------------------------- misc

test('truncate 按长度截断并补省略号', () => {
  assert.equal(truncate('short'), 'short')
  assert.equal(truncate('abcdefghijklmnopq', 8), 'abcdefg…')
  assert.equal(truncate(null), '')
})

test('fitText 按显示宽度截断：中文比英文占位更宽', () => {
  assert.equal(fitText('abc', 100, 13), 'abc')
  const cjk = fitText('这是一个非常长的节点名称', 60, 13)
  const ascii = fitText('averylongenglishnodename', 60, 13)
  assert.ok(cjk.endsWith('…') && ascii.endsWith('…'))
  assert.ok([...ascii].length > [...cjk].length)
  assert.equal(fitText('', 60), '')
})
