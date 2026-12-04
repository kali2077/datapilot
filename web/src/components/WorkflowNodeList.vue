<template>
  <div class="wf-node-list">
    <div v-for="(n, i) in nodes || []" :key="i" class="wf-node">
      <div class="wf-node-head">
        <span class="wf-node-index">{{ i + 1 }}</span>
        <span class="mono wf-node-name">{{ n.name }}</span>
        <el-tag size="small" effect="plain" :type="typeMeta(n.node_type).tag">
          {{ typeMeta(n.node_type).label }}
        </el-tag>
        <el-tag v-if="n.incomplete" size="small" type="warning">待补全</el-tag>
        <el-tag v-if="originMeta(n).label" size="small" effect="plain" :type="originMeta(n).tag">
          {{ originMeta(n).label }}
        </el-tag>
        <span class="muted wf-node-sub">{{ subtitle(n) }}</span>
      </div>
      <div v-if="(n.upstream || []).length" class="wf-node-up muted">
        上游：{{ n.upstream.join(' → ') }}
      </div>
      <el-collapse v-if="n.sql || n.script" class="wf-node-sql">
        <el-collapse-item :name="'c' + i">
          <template #title>
            <span class="muted">
              查看 {{ n.node_type === 'python' ? '脚本' : 'SQL' }}（{{ n.content_chars || contentLen(n) }} 字符）
              <span v-if="n.content_truncated">· 已截断</span>
            </span>
          </template>
          <pre class="sql-pre">{{ n.sql || n.script }}</pre>
          <div v-if="n.content_truncated" class="muted" style="margin-top: 4px">
            内容较长，此处仅展示前 {{ (n.sql || n.script || '').length }} 字符；完整内容以确认后落库为准。
          </div>
        </el-collapse-item>
      </el-collapse>
    </div>
  </div>
</template>

<script setup>
import { nodeContent, nodeOriginMeta, nodeSubtitle, nodeTypeMeta } from '../utils/workflowPreview'

defineProps({
  nodes: { type: Array, default: () => [] },
})

const typeMeta = nodeTypeMeta
const originMeta = nodeOriginMeta
const subtitle = nodeSubtitle

function contentLen(n) {
  return nodeContent(n).length
}
</script>

<style scoped>
.wf-node-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 8px;
}
.wf-node {
  border: 1px solid var(--dp-border);
  border-radius: 8px;
  padding: 8px 10px;
  background: var(--dp-bg-subtle);
}
.wf-node-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.wf-node-index {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: var(--dp-accent);
  color: #fff;
  font-size: 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
}
.wf-node-name {
  font-weight: 600;
}
.wf-node-sub {
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}
.wf-node-up {
  font-size: 12px;
  margin-top: 4px;
}
.wf-node-sql {
  margin-top: 4px;
  --el-collapse-header-height: 30px;
}
</style>
