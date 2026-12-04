/**
 * 工作流可视化编辑器纯函数。
 *
 * 编辑器内部以稳定 key 标识节点（后端保存仍是整体替换、id 会变），
 * upstream 统一存 key，保存时再映射为 trim 后的节点名；改名不会破坏依赖。
 * 无第三方依赖，可用 `node --test` 直接单测。
 */
import { layoutGraph, normalizePosition } from './workflowDag.js'

/** 编辑画布节点尺寸（左上角坐标为 position）。 */
export const EDITOR_NODE = { w: 184, h: 68 }
export const GRID = 8
export const MIN_NODE_X = 24
export const MIN_NODE_Y = 24
export const MAX_CANVAS_COORD = 1_000_000
export const HISTORY_LIMIT = 50
export const MIN_SCALE = 0.4
export const MAX_SCALE = 2

const DEFAULT_CONFIG = {
  sql: () => ({ datasource_id: null, target_table: '', sql: '' }),
  python: () => ({ script: '' }),
  datax: () => ({ sync_job_id: null }),
}

function cloneConfig(raw) {
  if (!raw || typeof raw !== 'object') return {}
  try {
    return JSON.parse(JSON.stringify(raw))
  } catch {
    return { ...raw }
  }
}

function defaultConfig(type) {
  return (DEFAULT_CONFIG[type] || DEFAULT_CONFIG.sql)()
}

function nextKey(nodes) {
  const used = new Set(nodes.map((n) => n.key))
  let i = 1
  while (used.has(`n${i}`)) i += 1
  return `n${i}`
}

function dedupe(list) {
  return Array.from(new Set(list))
}

/**
 * 后端节点 → 编辑器节点。
 * upstream 兼容后端当前 id 形态与历史名字形态（与后端 _normalize_upstream 一致：
 * 字符串先按名字解析，数字只按 id；同名 last-wins）。
 * @returns {{nodes: Array, unknownUpstreams: Array, duplicateNames: Array}}
 */
export function toEditorNodes(raw) {
  const list = Array.isArray(raw) ? raw : []
  const nodes = []
  const byKey = new Map()
  const byName = new Map()
  const rawUpstreamByKey = new Map()
  const duplicateNames = new Set()

  list.forEach((n, i) => {
    if (!n || typeof n !== 'object') return
    let key = n.id !== undefined && n.id !== null ? `n${n.id}` : `k${i}`
    while (byKey.has(key)) key += '_'
    const name = String(n.name ?? '')
    const node = {
      key,
      name,
      node_type: String(n.node_type ?? 'sql'),
      config: cloneConfig(n.config),
      upstream: [],
      position: normalizePosition(n.position),
      check: null,
      plan: null,
      checking: false,
      explaining: false,
    }
    nodes.push(node)
    byKey.set(key, node)
    rawUpstreamByKey.set(key, Array.isArray(n.upstream) ? n.upstream : [])
    if (name.trim()) {
      if (byName.has(name)) duplicateNames.add(name)
      byName.set(name, node)
    }
  })

  const unknownUpstreams = []
  for (const node of nodes) {
    const seen = new Set()
    for (const up of rawUpstreamByKey.get(node.key) || []) {
      let target = null
      if (typeof up === 'number') {
        target = byKey.get(`n${up}`)
      } else if (typeof up === 'string') {
        // 与后端一致：字符串先按名字解析，纯数字再按 id 兜底
        target = byName.get(up)
          || (/^\d+$/.test(up) ? byKey.get(`n${up}`) : null)
      }
      if (!target) {
        unknownUpstreams.push({ node: node.name, upstream: String(up) })
        continue
      }
      if (target.key === node.key || seen.has(target.key)) continue
      seen.add(target.key)
      node.upstream.push(target.key)
    }
  }

  return { nodes, unknownUpstreams, duplicateNames: Array.from(duplicateNames) }
}

/** 编辑器节点 → 保存载荷：key 上游转换为节点名，坐标取整。 */
export function buildNodePayloads(nodes) {
  const list = Array.isArray(nodes) ? nodes : []
  const nameByKey = new Map(list.map((n) => [n.key, String(n.name ?? '').trim()]))
  return list.map((n) => {
    const upstream = []
    for (const key of n.upstream || []) {
      const name = nameByKey.get(key)
      if (name) upstream.push(name)
    }
    const payload = {
      name: nameByKey.get(n.key),
      node_type: n.node_type,
      config: cloneConfig(n.config),
      upstream: dedupe(upstream),
    }
    const pos = normalizePosition(n.position)
    if (pos) payload.position = { x: Math.round(pos.x), y: Math.round(pos.y) }
    return payload
  })
}

/** 生成不与现有节点重名的默认名称（base、base_2 ...）。 */
export function uniqueNodeName(nodes, base) {
  const names = new Set((nodes || []).map((n) => String(n.name ?? '').trim()))
  const root = String(base || 'node')
  if (!names.has(root)) return root
  let i = 2
  while (names.has(`${root}_${i}`)) i += 1
  return `${root}_${i}`
}

/**
 * 新增节点（不修改入参）。
 * @returns {{nodes: Array, node: object}}
 */
export function addEditorNode(nodes, type = 'sql', position = null) {
  const list = Array.isArray(nodes) ? nodes : []
  const node = {
    key: nextKey(list),
    name: uniqueNodeName(list, type),
    node_type: type,
    config: defaultConfig(type),
    upstream: [],
    position: position ? clampPosition(position) : { x: MIN_NODE_X, y: MIN_NODE_Y },
    check: null,
    plan: null,
    checking: false,
    explaining: false,
  }
  return { nodes: [...list, node], node }
}

/** 合并节点字段（name/config 等），返回新数组。 */
export function updateNode(nodes, key, patch) {
  return nodes.map((n) => (n.key === key ? { ...n, ...patch } : n))
}

/** 合并节点 config 子字段。 */
export function updateNodeConfig(nodes, key, patch) {
  return nodes.map((n) => (
    n.key === key ? { ...n, config: { ...n.config, ...patch } } : n
  ))
}

/** 更新节点坐标（非法值忽略）。 */
export function updatePosition(nodes, key, position) {
  const pos = normalizePosition(position)
  if (!pos) return nodes.slice()
  return nodes.map((n) => (n.key === key ? { ...n, position: pos } : n))
}

/**
 * 删除节点并级联清理其他节点的上游引用。
 * @returns {{nodes: Array, removed: object|null, downstream: Array}}
 */
export function removeNode(nodes, key) {
  const list = Array.isArray(nodes) ? nodes : []
  const removed = list.find((n) => n.key === key) || null
  const downstream = list.filter((n) => n.key !== key && (n.upstream || []).includes(key))
  const next = list
    .filter((n) => n.key !== key)
    .map((n) => (n.upstream || []).includes(key)
      ? { ...n, upstream: n.upstream.filter((k) => k !== key) }
      : n)
  return { nodes: next, removed, downstream }
}

/** 从 fromKey 出发沿下游方向可达的全部节点（不含起点本身）。 */
export function downstreamOf(nodes, key) {
  const byKey = new Map((nodes || []).map((n) => [n.key, n]))
  if (!byKey.has(key)) return []
  const children = new Map((nodes || []).map((n) => [n.key, []]))
  for (const n of nodes || []) {
    for (const up of n.upstream || []) {
      if (children.has(up)) children.get(up).push(n.key)
    }
  }
  const seen = new Set()
  const queue = [...(children.get(key) || [])]
  while (queue.length) {
    const cur = queue.shift()
    if (seen.has(cur)) continue
    seen.add(cur)
    queue.push(...(children.get(cur) || []))
  }
  seen.delete(key)
  return Array.from(seen)
}

/** 加入 from→to 依赖是否成环（from 已在 to 的下游则成环）。 */
export function wouldCreateCycle(nodes, fromKey, toKey) {
  if (!fromKey || !toKey || fromKey === toKey) return fromKey === toKey
  return downstreamOf(nodes, toKey).includes(fromKey)
}

/**
 * 添加依赖：from 为上游、to 为下游。
 * @returns {{ok: boolean, code: string, message: string, nodes: Array}}
 */
export function addDependency(nodes, fromKey, toKey) {
  const list = Array.isArray(nodes) ? nodes : []
  const byKey = new Map(list.map((n) => [n.key, n]))
  const fail = (code, message) => ({ ok: false, code, message, nodes: list })
  if (!byKey.has(fromKey) || !byKey.has(toKey)) return fail('missing', '节点不存在')
  if (fromKey === toKey) return fail('self', '不能依赖自身')
  const target = byKey.get(toKey)
  if ((target.upstream || []).includes(fromKey)) return fail('duplicate', '依赖已存在')
  if (wouldCreateCycle(list, fromKey, toKey)) return fail('cycle', '该依赖会形成循环')
  return {
    ok: true,
    code: '',
    message: '',
    nodes: list.map((n) => (n.key === toKey
      ? { ...n, upstream: [...(n.upstream || []), fromKey] }
      : n)),
  }
}

/** 删除 from→to 依赖。 */
export function removeDependency(nodes, fromKey, toKey) {
  return (nodes || []).map((n) => (n.key === toKey
    ? { ...n, upstream: (n.upstream || []).filter((k) => k !== fromKey) }
    : n))
}

/** 可作为 fromKey 下游的节点 key 列表（排除自身、已有边、会成环的目标）。 */
export function validTargets(nodes, fromKey) {
  const list = Array.isArray(nodes) ? nodes : []
  if (!list.some((n) => n.key === fromKey)) return []
  return list
    .filter((n) => (
      n.key !== fromKey
      && !(n.upstream || []).includes(fromKey)
      && !wouldCreateCycle(list, fromKey, n.key)
    ))
    .map((n) => n.key)
}

/** 节点是否处于环上（从该节点出发沿下游能回到自身）。 */
function isOnCycle(nodes, key) {
  const children = new Map((nodes || []).map((n) => [n.key, []]))
  for (const n of nodes || []) {
    for (const up of n.upstream || []) {
      if (children.has(up)) children.get(up).push(n.key)
    }
  }
  const seen = new Set()
  const queue = [...(children.get(key) || [])]
  while (queue.length) {
    const cur = queue.shift()
    if (cur === key) return true
    if (seen.has(cur)) continue
    seen.add(cur)
    queue.push(...(children.get(cur) || []))
  }
  return false
}

/**
 * 结构校验：空工作流、空名、重名、悬空上游、自依赖、环。
 * @returns {{errors: Array<{key: string|null, type: string, message: string}>}}
 */
export function validateEditor(nodes) {
  const list = Array.isArray(nodes) ? nodes : []
  const errors = []
  if (!list.length) {
    errors.push({ key: null, type: 'empty', message: '至少需要一个节点' })
    return { errors }
  }
  const keySet = new Set(list.map((n) => n.key))
  const nameCount = new Map()
  for (const n of list) {
    const name = String(n.name ?? '').trim()
    if (name) nameCount.set(name, (nameCount.get(name) || 0) + 1)
  }
  list.forEach((n, i) => {
    const name = String(n.name ?? '').trim()
    if (!name) {
      errors.push({ key: n.key, type: 'empty-name', message: `第 ${i + 1} 个节点名称为空` })
    } else if ((nameCount.get(name) || 0) > 1) {
      errors.push({ key: n.key, type: 'duplicate-name', message: `节点名称「${name}」重复` })
    }
    const ups = n.upstream || []
    if (ups.includes(n.key)) {
      errors.push({ key: n.key, type: 'self-dependency', message: `节点「${name || n.key}」依赖自身` })
    }
    const dangling = ups.filter((k) => !keySet.has(k))
    if (dangling.length) {
      errors.push({
        key: n.key,
        type: 'dangling',
        message: `节点「${name || n.key}」存在无效上游引用`,
      })
    }
    if (isOnCycle(list, n.key)) {
      errors.push({ key: n.key, type: 'cycle', message: `节点「${name || n.key}」位于循环依赖中` })
    }
  })
  return { errors }
}

/** 第一个可定位的错误节点 key。 */
export function firstErrorKey(errors) {
  const hit = (errors || []).find((e) => e.key)
  return hit ? hit.key : null
}

/** 为缺失坐标的节点补齐位置（有坐标的保留）；复用只读布局的补位逻辑。 */
export function mergeEditorPositions(nodes) {
  const list = Array.isArray(nodes) ? nodes : []
  if (!list.length) return []
  const laid = layoutGraph(list.map((n) => ({
    id: n.key,
    name: n.name,
    node_type: n.node_type,
    upstream: [...(n.upstream || [])],
    position: n.position,
  })), { usePositions: true })
  const byKey = new Map(laid.nodes.map((n) => [n.id, n]))
  return list.map((n) => {
    const p = byKey.get(n.key)
    return p ? { ...n, position: { x: p.x, y: p.y } } : n
  })
}

/** 自动整理：忽略现有坐标，按拓扑重新分层排布全部节点。 */
export function autoLayoutEditor(nodes) {
  const list = Array.isArray(nodes) ? nodes : []
  if (!list.length) return []
  const laid = layoutGraph(list.map((n) => ({
    id: n.key,
    name: n.name,
    node_type: n.node_type,
    upstream: [...(n.upstream || [])],
    position: null,
  })), {})
  const byKey = new Map(laid.nodes.map((n) => [n.id, n]))
  return list.map((n) => {
    const p = byKey.get(n.key)
    return p ? { ...n, position: { x: p.x, y: p.y } } : n
  })
}

/** 所有节点的包围盒；无节点返回 null。 */
export function boundsOf(nodes, nodeW = EDITOR_NODE.w, nodeH = EDITOR_NODE.h) {
  const list = (nodes || []).filter((n) => n.position)
  if (!list.length) return null
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  for (const n of list) {
    minX = Math.min(minX, n.position.x)
    minY = Math.min(minY, n.position.y)
    maxX = Math.max(maxX, n.position.x + nodeW)
    maxY = Math.max(maxY, n.position.y + nodeH)
  }
  return { minX, minY, maxX, maxY, width: maxX - minX, height: maxY - minY }
}

/** 网格吸附。 */
export function snapPosition(position, grid = GRID) {
  const pos = normalizePosition(position)
  if (!pos) return null
  return {
    x: Math.round(pos.x / grid) * grid,
    y: Math.round(pos.y / grid) * grid,
  }
}

/** 坐标边界约束（左上角不越界、绝对值封顶）。 */
export function clampPosition(position, opts = {}) {
  const pos = normalizePosition(position)
  if (!pos) return null
  const minX = opts.minX ?? MIN_NODE_X
  const minY = opts.minY ?? MIN_NODE_Y
  const max = opts.max ?? MAX_CANVAS_COORD
  return {
    x: Math.max(minX, Math.min(max, pos.x)),
    y: Math.max(minY, Math.min(max, pos.y)),
  }
}

export function positionsEqual(a, b) {
  const pa = normalizePosition(a)
  const pb = normalizePosition(b)
  if (!pa || !pb) return pa === pb
  return pa.x === pb.x && pa.y === pb.y
}

/* ---------------------------------------------------------------- 相机 */

/** 屏幕（client）坐标 → 世界坐标。rect 需为画布视口的 getBoundingClientRect()。 */
export function screenToWorld(clientX, clientY, rect, camera) {
  const scale = camera?.scale || 1
  return {
    x: (clientX - (rect?.left || 0) - (camera?.x || 0)) / scale,
    y: (clientY - (rect?.top || 0) - (camera?.y || 0)) / scale,
  }
}

/** 世界坐标 → 屏幕（client）坐标。 */
export function worldToScreen(worldX, worldY, rect, camera) {
  const scale = camera?.scale || 1
  return {
    x: worldX * scale + (camera?.x || 0) + (rect?.left || 0),
    y: worldY * scale + (camera?.y || 0) + (rect?.top || 0),
  }
}

/**
 * 以视口内 anchor（相对视口的 x/y）为锚缩放，保持锚点下世界坐标不动。
 * @returns {{x: number, y: number, scale: number}}
 */
export function zoomAt(camera, anchor, factor, opts = {}) {
  const minScale = opts.minScale ?? MIN_SCALE
  const maxScale = opts.maxScale ?? MAX_SCALE
  const cur = camera?.scale || 1
  const scale = Math.max(minScale, Math.min(maxScale, cur * factor))
  if (scale === cur) return { ...camera, scale }
  const wx = ((anchor?.x || 0) - (camera?.x || 0)) / cur
  const wy = ((anchor?.y || 0) - (camera?.y || 0)) / cur
  return {
    x: (anchor?.x || 0) - wx * scale,
    y: (anchor?.y || 0) - wy * scale,
    scale,
  }
}

/**
 * 适应画布：居中并封顶 100%，缩放下限 40%。
 * @param {{minX:number,minY:number,width:number,height:number}|null} bounds
 * @param {{width:number,height:number}} viewport
 */
export function fitCamera(bounds, viewport, opts = {}) {
  const pad = opts.pad ?? 48
  const maxScale = opts.maxScale ?? 1
  const minScale = opts.minScale ?? MIN_SCALE
  const vw = Math.max(1, viewport?.width || 1)
  const vh = Math.max(1, viewport?.height || 1)
  if (!bounds || !bounds.width || !bounds.height) {
    return { x: pad, y: pad, scale: 1 }
  }
  const raw = Math.min(
    (vw - pad * 2) / bounds.width,
    (vh - pad * 2) / bounds.height,
  )
  const scale = Math.max(minScale, Math.min(maxScale, raw))
  return {
    x: (vw - bounds.width * scale) / 2 - bounds.minX * scale,
    y: (vh - bounds.height * scale) / 2 - bounds.minY * scale,
    scale,
  }
}

/* ---------------------------------------------------------------- 历史栈 */

/** 记录一步历史（最多 limit 步），新操作清空 redo。 */
export function pushHistory(history, snapshot, limit = HISTORY_LIMIT) {
  const past = [...(history?.past || []), snapshot]
  return { past: past.slice(-limit), future: [] }
}

/** 撤销：返回新栈与目标快照；无历史返回 null。 */
export function undoHistory(history, current) {
  const past = history?.past || []
  if (!past.length) return null
  return {
    past: past.slice(0, -1),
    future: [current, ...(history?.future || [])],
    state: past[past.length - 1],
  }
}

/** 重做：返回新栈与目标快照；无 future 返回 null。 */
export function redoHistory(history, current) {
  const future = history?.future || []
  if (!future.length) return null
  return {
    past: [...(history?.past || []), current],
    future: future.slice(1),
    state: future[0],
  }
}

/** 深拷贝编辑器节点（用于历史快照）。 */
export function cloneNodes(nodes) {
  return (nodes || []).map((n) => ({
    ...n,
    config: cloneConfig(n.config),
    upstream: [...(n.upstream || [])],
    position: n.position ? { ...n.position } : null,
  }))
}

/** 脏检查签名：包含名称/类型/配置/上游/坐标（key 不参与，重建 key 不应算修改）。 */
export function editorSignature(nodes) {
  return JSON.stringify((nodes || []).map((n) => [
    String(n.name ?? ''),
    n.node_type,
    n.config || {},
    [...(n.upstream || [])].sort(),
    n.position ? [Math.round(n.position.x), Math.round(n.position.y)] : null,
  ]))
}
