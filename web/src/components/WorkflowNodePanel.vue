<template>
  <div class="wfnp">
    <!-- 连线属性 -->
    <template v-if="edge">
      <div class="wfnp-head">
        <span class="wfnp-title">依赖</span>
      </div>
      <div class="wfnp-body">
        <div class="wfnp-edge-box">
          <button type="button" class="wfnp-edge-node" @click="emit('select', edge.from)">
            {{ nameOf(edge.from) }}
          </button>
          <el-icon class="wfnp-arrow"><Right /></el-icon>
          <button type="button" class="wfnp-edge-node" @click="emit('select', edge.to)">
            {{ nameOf(edge.to) }}
          </button>
        </div>
        <p class="muted wfnp-tip">下游节点依赖上游节点成功后才会执行。</p>
        <el-button type="danger" plain icon="Delete" style="width: 100%" @click="emit('remove-edge')">
          删除依赖
        </el-button>
      </div>
    </template>

    <!-- 节点属性 -->
    <template v-else-if="node">
      <div class="wfnp-head">
        <span class="wfnp-title">节点属性</span>
        <el-tag size="small" effect="plain">{{ typeLabel(node.node_type) }}</el-tag>
      </div>
      <div class="wfnp-body">
        <div class="wfnp-field">
          <label>名称</label>
          <el-input
            :model-value="node.name" placeholder="节点名称（唯一）" maxlength="64"
            :class="{ 'is-invalid': nameErrors.length }"
            @input="(v) => emit('rename', v)"
          />
          <div v-if="nameErrors.length" class="wfnp-error">{{ nameErrors[0].message }}</div>
        </div>

        <div class="wfnp-field">
          <label>类型</label>
          <el-select
            :model-value="node.node_type" style="width: 100%"
            @change="(v) => emit('change-type', v)"
          >
            <el-option label="SQL" value="sql" />
            <el-option label="Python" value="python" />
            <el-option label="DataX 同步" value="datax" />
          </el-select>
        </div>

        <el-divider content-position="left">配置</el-divider>

        <!-- SQL -->
        <template v-if="node.node_type === 'sql'">
          <div class="wfnp-field">
            <label>数据源</label>
            <el-select
              :model-value="node.config.datasource_id" filterable placeholder="选择数据源"
              style="width: 100%"
              @update:model-value="(v) => emit('config', { datasource_id: v })"
            >
              <el-option v-for="d in dsList" :key="d.id" :label="`${d.name} (${d.type})`" :value="d.id" />
            </el-select>
          </div>
          <div class="wfnp-field">
            <label>目标表</label>
            <el-input
              :model-value="node.config.target_table" placeholder="dwd_orders"
              @input="(v) => emit('config', { target_table: v })"
            />
          </div>
          <div class="wfnp-field">
            <label>SQL</label>
            <el-input
              :model-value="node.config.sql" type="textarea" :rows="9" class="mono"
              placeholder="INSERT INTO 目标表 SELECT ... （ETL 语句）"
              @input="(v) => emit('config', { sql: v })"
            />
          </div>
          <div class="wfnp-actions">
            <el-button size="small" :loading="node.checking" @click="emit('check-sql')">校验</el-button>
            <el-button size="small" type="primary" plain :loading="node.explaining" @click="emit('explain-sql')">
              EXPLAIN
            </el-button>
          </div>
          <el-alert
            v-if="node.check" class="wfnp-alert" :closable="false" show-icon
            :type="node.check.etl_ok && node.check.readonly_ok === false ? 'warning' : node.check.etl_ok ? 'success' : 'error'"
            :title="`ETL 语法: ${node.check.etl_ok ? '通过' : '不通过'} ${node.check.etl_msg || ''}`"
            :description="node.check.readonly_ok === false ? `只读检查: ${node.check.readonly_msg || '失败'}` : ''"
          />
          <div v-if="node.check?.sources?.length" class="muted wfnp-sources">
            来源表: <span class="mono">{{ node.check.sources.join(', ') }}</span>
            <template v-if="node.check.target"> ｜ 目标: <span class="mono">{{ node.check.target }}</span></template>
          </div>
          <pre v-if="node.plan" class="sql-pre wfnp-plan">{{ node.plan.join('\n') }}</pre>
        </template>

        <!-- Python -->
        <template v-else-if="node.node_type === 'python'">
          <div class="wfnp-field">
            <label>脚本</label>
            <el-input
              :model-value="node.config.script" type="textarea" :rows="12" class="mono"
              placeholder="Python 脚本（stdout 会写入节点日志）"
              @input="(v) => emit('config', { script: v })"
            />
          </div>
        </template>

        <!-- DataX -->
        <template v-else>
          <div class="wfnp-field">
            <label>同步任务</label>
            <el-select
              :model-value="node.config.sync_job_id" filterable placeholder="选择集成任务"
              style="width: 100%"
              @update:model-value="(v) => emit('config', { sync_job_id: v })"
            >
              <el-option
                v-for="j in integJobs" :key="j.id"
                :label="`${j.name}（${j.source?.name || '?'} → ${j.target?.name || '?'}）`"
                :value="j.id"
              />
            </el-select>
          </div>
        </template>

        <el-divider content-position="left">依赖</el-divider>

        <div class="wfnp-field">
          <label>上游（{{ node.upstream.length }}）</label>
          <div v-if="node.upstream.length" class="wfnp-chips">
            <el-tag
              v-for="k in node.upstream" :key="k" size="small" closable
              :type="isCycleUpstream(k) ? 'danger' : 'info'"
              @close="emit('remove-upstream', k)"
            >{{ nameOf(k) }}</el-tag>
          </div>
          <span v-else class="muted wfnp-empty">无上游依赖</span>
          <el-select
            v-model="pick" size="small" placeholder="添加上游节点" clearable
            style="width: 100%; margin-top: 6px"
            @change="onPick"
          >
            <el-option
              v-for="m in upstreamCandidates" :key="m.key"
              :label="`${m.name || '未命名'} · ${typeLabel(m.node_type)}`" :value="m.key"
            />
          </el-select>
        </div>

        <div class="wfnp-field">
          <label>下游（{{ downstream.length }}）</label>
          <div v-if="downstream.length" class="wfnp-chips">
            <el-tag
              v-for="m in downstream" :key="m.key" size="small" class="wfnp-link"
              @click="emit('select', m.key)"
            >{{ m.name || '未命名' }}</el-tag>
          </div>
          <span v-else class="muted wfnp-empty">无下游节点</span>
        </div>

        <el-alert
          v-for="(e, i) in detailErrors" :key="i" :title="e.message" type="error"
          :closable="false" show-icon class="wfnp-alert"
        />

        <div class="wfnp-footer">
          <el-button type="danger" plain icon="Delete" @click="emit('remove')">删除节点</el-button>
        </div>
      </div>
    </template>

    <div v-else class="wfnp-placeholder">
      <el-icon :size="24"><Pointer /></el-icon>
      <p>点击画布中的节点或连线编辑属性</p>
    </div>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { addDependency } from '../utils/workflowEditor'
import { typeMeta } from '../utils/workflowDag'

const props = defineProps({
  node: { type: Object, default: null },
  edge: { type: Object, default: null },
  nodes: { type: Array, default: () => [] },
  dsList: { type: Array, default: () => [] },
  integJobs: { type: Array, default: () => [] },
  errors: { type: Array, default: () => [] },
})
const emit = defineEmits([
  'rename', 'change-type', 'config', 'remove',
  'add-upstream', 'remove-upstream', 'remove-edge',
  'check-sql', 'explain-sql', 'select',
])

const pick = ref('')

const byKey = computed(() => new Map((props.nodes || []).map((n) => [n.key, n])))

const downstream = computed(() => {
  if (!props.node) return []
  return props.nodes.filter((n) => n.key !== props.node.key
    && (n.upstream || []).includes(props.node.key))
})

const upstreamCandidates = computed(() => {
  if (!props.node) return []
  return props.nodes.filter((m) => m.key !== props.node.key
    && !(props.node.upstream || []).includes(m.key)
    && addDependency(props.nodes, m.key, props.node.key).ok)
})

const nodeErrors = computed(() => (props.errors || []).filter((e) => e.key === props.node?.key))
const nameErrors = computed(() => nodeErrors.value.filter(
  (e) => e.type === 'empty-name' || e.type === 'duplicate-name',
))
const detailErrors = computed(() => nodeErrors.value.filter(
  (e) => e.type !== 'empty-name' && e.type !== 'duplicate-name',
))

function nameOf(key) {
  return byKey.value.get(key)?.name || '已删除节点'
}

function typeLabel(type) {
  return type === 'python' ? 'Python' : type === 'datax' ? 'DataX' : typeMeta(type).label
}

const cycleKeys = computed(() => new Set(
  (props.errors || []).filter((e) => e.type === 'cycle').map((e) => e.key),
))

function isCycleUpstream(key) {
  return cycleKeys.value.has(key)
}

function onPick(key) {
  if (key) emit('add-upstream', key)
  pick.value = ''
}
</script>

<style scoped>
.wfnp {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-width: 0;
  background: var(--dp-surface);
}
.wfnp-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  border-bottom: 1px solid var(--dp-border-soft);
}
.wfnp-title {
  font-size: 13px;
  font-weight: 600;
}
.wfnp-body {
  flex: 1;
  overflow: auto;
  padding: 12px;
}
.wfnp-field {
  margin-bottom: 12px;
}
.wfnp-field > label {
  display: block;
  margin-bottom: 4px;
  color: var(--dp-text-2);
  font-size: 12px;
}
.wfnp-error {
  margin-top: 3px;
  color: var(--dp-danger);
  font-size: 11.5px;
}
.wfnp-field :deep(.el-input.is-invalid .el-input__wrapper),
.wfnp-field :deep(.el-textarea.is-invalid .el-textarea__inner) {
  box-shadow: 0 0 0 1px var(--dp-danger) inset;
}
.wfnp-actions {
  display: flex;
  gap: 8px;
  margin-bottom: 8px;
}
.wfnp-alert {
  margin-bottom: 8px;
}
.wfnp-sources {
  margin-bottom: 8px;
  font-size: 11.5px;
}
.wfnp-plan {
  max-height: 180px;
  margin-bottom: 8px;
  font-size: 11px;
}
.wfnp-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.wfnp-link {
  cursor: pointer;
}
.wfnp-empty {
  font-size: 12px;
}
.wfnp-footer {
  margin-top: 16px;
  padding-top: 12px;
  border-top: 1px solid var(--dp-border-soft);
}
.wfnp-placeholder {
  display: flex;
  flex: 1;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 20px;
  color: var(--dp-text-3);
  font-size: 12px;
  text-align: center;
}
.wfnp-edge-box {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.wfnp-edge-node {
  flex: 1;
  min-width: 0;
  padding: 7px 8px;
  border: 1px solid var(--dp-border);
  border-radius: 8px;
  background: var(--dp-bg-subtle);
  color: var(--dp-text-1);
  font-size: 12px;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.wfnp-edge-node:hover {
  border-color: var(--dp-accent);
}
.wfnp-arrow {
  color: var(--dp-text-3);
  flex: none;
}
.wfnp-tip {
  margin: 0 0 12px;
  font-size: 11.5px;
  line-height: 1.5;
}
</style>
