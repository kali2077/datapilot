/**
 * 工作流 DAG 纯函数：节点归一化、分层布局、运行状态合并。
 *
 * 设计约束：
 * - 布局只依赖拓扑（id/upstream/顺序），运行状态变化不重排，避免轮询时节点跳动。
 * - upstream 兼容后端当前 id 形态与历史节点名形态；无法解析的引用返回给组件提示。
 * - 无第三方依赖，可用 `node --test` 直接单测。
 */

export const DAG_SIZES = {
  normal: { w: 172, h: 64, gapX: 24, gapY: 56, pad: 16 },
  compact: { w: 148, h: 56, gapX: 20, gapY: 46, pad: 14 },
}

const TYPE_META = {
  sql: { label: 'SQL', color: 'var(--dp-accent)', soft: 'var(--dp-accent-soft)' },
  python: { label: 'PY', color: 'var(--dp-warn)', soft: 'var(--dp-warn-soft)' },
  datax: { label: 'DX', color: 'var(--dp-ok)', soft: 'var(--dp-ok-soft)' },
}

const STATUS_META = {
  success: { label: '成功', color: 'var(--dp-ok)', soft: 'var(--dp-ok-soft)' },
  failed: { label: '失败', color: 'var(--dp-danger)', soft: 'var(--dp-danger-soft)' },
  running: { label: '运行中', color: 'var(--dp-accent)', soft: 'var(--dp-accent-soft)' },
  waiting: { label: '等待', color: 'var(--dp-idle)', soft: 'var(--dp-bg-subtle)' },
  skipped: { label: '跳过', color: 'var(--dp-warn)', soft: 'var(--dp-warn-soft)' },
  canceled: { label: '取消', color: 'var(--dp-text-3)', soft: 'var(--dp-bg-subtle)' },
}

export function typeMeta(type) {
  return TYPE_META[type] || TYPE_META.sql
}

export function statusMeta(status) {
  return STATUS_META[status] || { label: status || '-', color: 'var(--dp-idle)', soft: 'var(--dp-bg-subtle)' }
}

/** 校验布局坐标：仅接受有限数值；非法返回 null。 */
export function normalizePosition(raw) {
  if (!raw || typeof raw !== 'object') return null
  const x = Number(raw.x)
  const y = Number(raw.y)
  if (!Number.isFinite(x) || !Number.isFinite(y)) return null
  return { x, y }
}

export function truncate(text, max = 16) {
  const s = String(text ?? '')
  return s.length > max ? `${s.slice(0, max - 1)}…` : s
}

/** 按估算显示宽度截断（CJK 按 1em、ASCII 按 0.56em），用于 SVG 节点标题。 */
export function fitText(text, maxPx, fontSize = 13) {
  const s = String(text ?? '')
  if (!s) return ''
  const charWidth = (ch) => (/[\u0000-ÿ]/.test(ch) ? fontSize * 0.56 : fontSize)
  let width = 0
  for (const ch of s) width += charWidth(ch)
  if (width <= maxPx) return s
  let out = ''
  width = 0
  for (const ch of s) {
    const cw = charWidth(ch)
    if (width + cw + fontSize > maxPx) break
    out += ch
    width += cw
  }
  return `${out || s[0]}…`
}

/**
 * 归一化节点与 upstream。
 * @param {Array} raw
 * @param {{idFirst?: boolean}} [opts] idFirst：字符串引用先按 id 解析（编辑预览的 upstream 就是 key）
 * @returns {{nodes: Array, unknownUpstreams: Array, duplicateNames: Array}}
 */
export function normalizeNodes(raw, opts = {}) {
  const list = Array.isArray(raw) ? raw : []
  const nodes = []
  const byId = new Map()
  const byName = new Map()
  const duplicateNames = new Set()

  list.forEach((n, i) => {
    if (!n || typeof n !== 'object') return
    const id = String(n.id ?? n.key ?? n.nodeId ?? n.name ?? `n${i}`)
    if (byId.has(id)) return
    const name = String(n.name ?? n.label ?? id)
    const node = {
      id,
      name,
      node_type: String(n.node_type ?? n.type ?? 'sql'),
      upstream: [],
      upstreamRaw: Array.isArray(n.upstream) ? n.upstream : [],
      order: i,
      orphan: !!n.orphan,
      unnamed: !!n.unnamed,
      position: normalizePosition(n.position
        ?? (n.x !== undefined && n.y !== undefined ? { x: n.x, y: n.y } : null)),
      run: n.run || null,
      status: n.status || (n.run ? n.run.status : 'waiting'),
    }
    nodes.push(node)
    byId.set(id, node)
    if (name) {
      // 同名 last-wins，与后端 name→id 归一化保持一致
      if (byName.has(name)) duplicateNames.add(name)
      byName.set(name, node)
    }
  })

  const unknownUpstreams = []
  for (const n of nodes) {
    const seen = new Set()
    for (const u of n.upstreamRaw) {
      const key = String(u)
      // 默认与后端 _normalize_upstream 一致：字符串引用先按名字解析，数字引用只当 id；
      // idFirst 用于编辑预览（upstream 已是前端节点 key，避免与用户节点名撞车）
      const target = opts.idFirst
        ? (byId.get(key) || byName.get(key))
        : typeof u === 'string' ? (byName.get(u) || byId.get(u)) : byId.get(key)
      if (!target) {
        unknownUpstreams.push({ node: n.name, upstream: key })
        continue
      }
      if (target.id === n.id || seen.has(target.id)) continue
      seen.add(target.id)
      n.upstream.push(target.id)
    }
    delete n.upstreamRaw
  }
  return { nodes, unknownUpstreams, duplicateNames: Array.from(duplicateNames) }
}

/**
 * 计算层级与边。orphan 节点（运行记录中已从定义删除的节点）放到最后一层。
 * @returns {{layers: Map<number, Array>, edges: Array, rank: Map<string, number>, hasCycle: boolean, maxRank: number}}
 */
export function buildGraph(nodes) {
  const byId = new Map(nodes.map((n) => [n.id, n]))
  const children = new Map(nodes.map((n) => [n.id, []]))
  const indeg = new Map(nodes.map((n) => [n.id, 0]))
  const edges = []

  for (const n of nodes) {
    for (const up of n.upstream) {
      if (!byId.has(up) || up === n.id) continue
      children.get(up).push(n.id)
      indeg.set(n.id, indeg.get(n.id) + 1)
      edges.push({ from: up, to: n.id })
    }
  }

  const indegLeft = new Map(indeg)
  const queue = nodes.filter((n) => indegLeft.get(n.id) === 0).map((n) => n.id)
  const topo = []
  while (queue.length) {
    const id = queue.shift()
    topo.push(id)
    for (const child of children.get(id)) {
      indegLeft.set(child, indegLeft.get(child) - 1)
      if (indegLeft.get(child) === 0) queue.push(child)
    }
  }
  const hasCycle = topo.length !== nodes.length
  const topoSet = new Set(topo)
  // 环兜底：剩余节点追加到末尾，保证仍能渲染
  for (const n of nodes) if (!topoSet.has(n.id)) topo.push(n.id)

  const rank = new Map(nodes.map((n) => [n.id, 0]))
  for (const id of topo) {
    const n = byId.get(id)
    const base = rank.get(id) || 0
    for (const up of n.upstream) {
      if (!byId.has(up)) continue
      rank.set(id, Math.max(base, (rank.get(up) || 0) + 1))
    }
  }

  const normalMax = Math.max(0, ...nodes.filter((n) => !n.orphan).map((n) => rank.get(n.id) || 0))
  for (const n of nodes) if (n.orphan) rank.set(n.id, normalMax + 1)

  const layers = new Map()
  for (const n of nodes) {
    const r = rank.get(n.id) || 0
    if (!layers.has(r)) layers.set(r, [])
    layers.get(r).push(n)
  }

  const layerKeys = Array.from(layers.keys()).sort((a, b) => a - b)
  const indexByLayer = new Map()
  for (const r of layerKeys) {
    const arr = layers.get(r)
    const prev = indexByLayer.get(r - 1)
    arr.sort((a, b) => {
      if (!prev) return a.order - b.order
      return barycenter(a, prev) - barycenter(b, prev) || a.order - b.order
    })
    indexByLayer.set(r, new Map(arr.map((n, i) => [n.id, i])))
  }

  return { layers, edges, rank, hasCycle, maxRank: layerKeys.length ? layerKeys[layerKeys.length - 1] : 0 }
}

function barycenter(node, prevIndex) {
  const positions = node.upstream
    .map((up) => prevIndex.get(up))
    .filter((v) => v !== undefined)
  if (!positions.length) return Number.MAX_SAFE_INTEGER
  return positions.reduce((a, b) => a + b, 0) / positions.length
}

/** 节点底部中心 → 目标顶部中心的三次贝塞尔路径。 */
export function edgePath(sx, sy, tx, ty) {
  if (ty >= sy) {
    const mid = sy + Math.max(18, (ty - sy) / 2)
    return `M ${sx} ${sy} C ${sx} ${mid}, ${tx} ${mid}, ${tx} ${ty}`
  }
  // 目标在上/侧向：先向下绕出，再从上方进入目标，避免与节点重叠
  const lift = Math.max(40, Math.abs(ty - sy) / 2)
  return `M ${sx} ${sy} C ${sx} ${sy + lift}, ${tx} ${ty - lift}, ${tx} ${ty}`
}

/**
 * 计算节点坐标与边路径。
 * @param {Array} nodes normalizeNodes().nodes
 * @param {{compact?: boolean, usePositions?: boolean}} [opts]
 *   usePositions：优先使用 node.position 保存的坐标；缺失坐标的节点
 *   （如历史实例中已删除定义的孤儿节点）补到已定位区域下方。
 */
export function layoutGraph(nodes, opts = {}) {
  const size = opts.compact ? DAG_SIZES.compact : DAG_SIZES.normal
  const { w, h, gapX, gapY, pad } = size
  if (!Array.isArray(nodes) || nodes.length === 0) {
    return { nodes: [], edges: [], width: 0, height: 0, nodeW: w, nodeH: h,
             hasCycle: false, maxRank: 0 }
  }
  const graph = buildGraph(nodes)
  const layerKeys = Array.from(graph.layers.keys()).sort((a, b) => a - b)
  const maxCount = Math.max(1, ...layerKeys.map((r) => graph.layers.get(r).length))
  const autoWidth = maxCount * (w + gapX) - gapX + pad * 2

  const pos = new Map()
  let y = pad
  for (const r of layerKeys) {
    const arr = graph.layers.get(r)
    const layerWidth = arr.length * (w + gapX) - gapX
    const startX = Math.max(pad, (autoWidth - layerWidth) / 2)
    arr.forEach((n, i) => {
      pos.set(n.id, { x: startX + i * (w + gapX), y, rank: r, index: i })
    })
    y += h + gapY
  }
  const autoHeight = Math.max(h + pad * 2, y - gapY + pad)

  // 保存坐标优先；未定位节点补到已定位区域下方（一屏最多 6 列）
  let hasSaved = false
  if (opts.usePositions) {
    const positioned = nodes.filter((n) => n.position && pos.has(n.id))
    const missing = nodes.filter((n) => !(n.position && pos.has(n.id)))
    if (positioned.length) {
      hasSaved = true
      let maxBottom = -Infinity
      for (const n of positioned) {
        const p = pos.get(n.id)
        p.x = Math.max(pad, n.position.x)
        p.y = Math.max(pad, n.position.y)
        maxBottom = Math.max(maxBottom, p.y + h)
      }
      if (missing.length) {
        const cols = Math.max(1, Math.min(6, missing.length))
        missing.forEach((n, i) => {
          const p = pos.get(n.id)
          p.x = pad + (i % cols) * (w + gapX)
          p.y = maxBottom + gapY + Math.floor(i / cols) * (h + gapY)
        })
      }
    }
  }

  let width = autoWidth
  let height = autoHeight
  if (hasSaved) {
    let maxRight = 0
    let maxBottom = 0
    for (const n of nodes) {
      const p = pos.get(n.id)
      if (!p) continue
      maxRight = Math.max(maxRight, p.x + w)
      maxBottom = Math.max(maxBottom, p.y + h)
    }
    width = Math.max(w + pad * 2, maxRight + pad)
    height = Math.max(h + pad * 2, maxBottom + pad)
  }

  const laidNodes = nodes.map((n) => {
    const p = pos.get(n.id) || { x: pad, y: pad, rank: 0, index: 0 }
    return {
      ...n,
      x: p.x,
      y: p.y,
      rank: p.rank,
      label: fitText(n.unnamed ? `未命名节点 ${n.order + 1}` : n.name,
                     opts.compact ? 74 : 98, opts.compact ? 12 : 13),
      type: typeMeta(n.node_type),
      statusInfo: statusMeta(n.status),
      centerX: p.x + w / 2,
    }
  })

  const byId = new Map(laidNodes.map((n) => [n.id, n]))
  const edges = graph.edges.map((e) => {
    const s = byId.get(e.from)
    const t = byId.get(e.to)
    if (!s || !t) return null
    return {
      from: e.from,
      to: e.to,
      d: edgePath(s.x + w / 2, s.y + h, t.x + w / 2, t.y),
    }
  }).filter(Boolean)

  return {
    nodes: laidNodes,
    edges,
    width,
    height,
    nodeW: w,
    nodeH: h,
    hasCycle: graph.hasCycle,
    maxRank: graph.maxRank,
  }
}

/**
 * 定义节点 + NodeRun 合并：缺失 run 的节点默认 waiting；定义中不存在的 run 作为 orphan。
 * @param {Array} nodes 定义节点（normalize 后）
 * @param {Array|null} runs NodeRun 列表；null/undefined 表示非运行态
 * @param {{nameFallback?: boolean}} [opts] nameFallback：id 不匹配时按节点名兜底
 *   （历史实例回退当前定义时有用；快照模式下应关闭，避免重名旧 run 误配新节点）
 */
export function mergeRunState(nodes, runs, opts = {}) {
  if (runs === null || runs === undefined) return { nodes, orphans: [] }
  const nameFallback = opts.nameFallback !== false
  const list = Array.isArray(runs) ? runs : []
  const byNodeId = new Map()
  const byName = new Map()
  for (const r of list) {
    if (r.node_id !== undefined && r.node_id !== null) byNodeId.set(String(r.node_id), r)
    if (nameFallback && r.name) byName.set(String(r.name), r)
  }
  const used = new Set()
  const merged = nodes.map((n) => {
    const run = byNodeId.get(n.id) || (nameFallback ? byName.get(n.name) : null) || null
    if (run) used.add(run)
    return { ...n, run, status: run ? run.status : 'waiting' }
  })
  const orphans = list.filter((r) => !used.has(r)).map((r) => ({
    id: `run:${r.id ?? r.node_id ?? r.name}`,
    name: r.name || `节点 ${r.node_id ?? '-'}`,
    node_type: r.node_type || 'sql',
    upstream: [],
    orphan: true,
    order: Number.MAX_SAFE_INTEGER,
    run: r,
    status: r.status || 'waiting',
  }))
  return { nodes: merged.concat(orphans), orphans }
}
