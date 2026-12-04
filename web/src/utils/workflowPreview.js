// 工作流节点预览的展示映射（与后端 workflow_authoring.preview_nodes 字段对齐）
export const NODE_TYPE_MAP = {
  sql: { label: 'SQL', tag: 'primary' },
  datax: { label: 'DataX', tag: 'success' },
  python: { label: 'Python', tag: 'warning' },
}

export function nodeTypeMeta(type) {
  return NODE_TYPE_MAP[type] || { label: type || '未知', tag: 'info' }
}

export function nodeOriginMeta(node) {
  const origin = (node && node.sql_origin) || ''
  if (origin === 'user') return { label: '用户提供', tag: 'success' }
  if (origin === 'ai') return { label: 'AI 生成', tag: 'warning' }
  return { label: '', tag: 'info' }
}

export function nodeSubtitle(node) {
  if (!node) return ''
  if (node.node_type === 'sql') {
    return [node.datasource, node.target_table].filter(Boolean).join('.')
  }
  if (node.node_type === 'datax') {
    return node.sync_job ? `任务：${node.sync_job}` : ''
  }
  return ''
}

export function nodeContent(node) {
  if (!node) return ''
  return node.sql || node.script || ''
}
