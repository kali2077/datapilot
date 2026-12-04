<template>
  <div ref="rootEl" class="wfd" @focusin="onFocusIn" @focusout="onFocusOut">
    <!-- 结构校验错误条 -->
    <div v-if="errors.length" class="wfd-errors" role="alert">
      <el-icon class="wfd-errors-icon"><WarningFilled /></el-icon>
      <template v-for="(e, i) in errorChips.slice(0, 3)" :key="`${e.key}-${e.type}-${i}`">
        <button type="button" class="wfd-error-chip" @click="gotoError(e)">{{ e.message }}</button>
      </template>
      <span v-if="errorChips.length > 3" class="wfd-error-more">等 {{ errors.length }} 项</span>
      <div class="wfd-spacer" />
      <span class="muted">修复结构问题后才能保存</span>
    </div>

    <!-- 工具栏 -->
    <div class="wfd-toolbar">
      <el-button-group>
        <el-button size="small" icon="Plus" @click="addNode('sql')">SQL</el-button>
        <el-button size="small" icon="Plus" @click="addNode('python')">Python</el-button>
        <el-button size="small" icon="Plus" @click="addNode('datax')">DataX</el-button>
      </el-button-group>
      <el-button size="small" icon="MagicStick" :disabled="!nodes.length" @click="autoArrange">
        自动整理
      </el-button>
      <el-button-group>
        <el-button
          size="small" icon="RefreshLeft" :disabled="!history.past.length"
          title="撤销（Ctrl+Z）" @click="undo"
        />
        <el-button
          size="small" icon="RefreshRight" :disabled="!history.future.length"
          title="重做（Ctrl+Shift+Z / Ctrl+Y）" @click="redo"
        />
      </el-button-group>
      <div class="wfd-spacer" />
      <el-button-group>
        <el-button size="small" icon="Minus" title="缩小" @click="canvasRef?.zoomOut()" />
        <el-button size="small" class="wfd-zoom" title="重置为 100%" @click="canvasRef?.resetZoom()">
          {{ zoomPct }}%
        </el-button>
        <el-button size="small" icon="Plus" title="放大" @click="canvasRef?.zoomIn()" />
      </el-button-group>
      <el-button size="small" icon="FullScreen" title="适应画布" @click="canvasRef?.fit()">适应</el-button>
      <el-button
        size="small" :icon="fullscreen ? 'Close' : 'FullScreen'"
        @click="emit('toggle-fullscreen')"
      >{{ fullscreen ? '退出全屏' : '全屏' }}</el-button>
    </div>

    <!-- 画布 + 属性面板 -->
    <div class="wfd-main" :class="{ fullscreen }">
      <div class="wfd-canvas-wrap">
        <WorkflowCanvas
          ref="canvasRef" :nodes="nodes" :selected-key="selectedKey"
          :selected-edge="selectedEdge" :errors="errors"
          @select="onSelect" @select-edge="onSelectEdge"
          @node-drag-start="onDragStart" @node-move="onNodeMove"
          @connect="onConnect" @camera-change="onCameraChange"
        />
      </div>
      <div class="wfd-panel">
        <WorkflowNodePanel
          :node="selectedNode" :edge="selectedEdge" :nodes="nodes"
          :ds-list="dsList" :integ-jobs="integJobs" :errors="errors"
          @rename="renameNode" @change-type="changeType" @config="patchConfig"
          @remove="deleteSelectedNode" @add-upstream="addUpstream"
          @remove-upstream="removeUpstream" @remove-edge="deleteSelectedEdge"
          @check-sql="checkSql" @explain-sql="explainSql"
          @select="selectAndFocus"
        />
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import http, { errMsg } from '../api'
import WorkflowCanvas from './WorkflowCanvas.vue'
import WorkflowNodePanel from './WorkflowNodePanel.vue'
import {
  EDITOR_NODE, addDependency, addEditorNode, autoLayoutEditor, clampPosition,
  cloneNodes, editorSignature, firstErrorKey, positionsEqual, pushHistory,
  redoHistory, removeDependency, removeNode, snapPosition, undoHistory,
  updateNode, updateNodeConfig, updatePosition, validateEditor,
} from '../utils/workflowEditor'

const nodes = defineModel('nodes', { type: Array, default: () => [] })

defineProps({
  dsList: { type: Array, default: () => [] },
  integJobs: { type: Array, default: () => [] },
  fullscreen: { type: Boolean, default: false },
})
const emit = defineEmits(['toggle-fullscreen'])

const rootEl = ref(null)
const canvasRef = ref(null)
const selectedKey = ref(null)
const selectedEdge = ref(null)
const zoomScale = ref(1)
const history = ref({ past: [], future: [] })
let textSnapshot = null
let dragSnapshot = null

const errors = computed(() => validateEditor(nodes.value).errors)
// 同名节点会各报一条重复错误，错误条按文案去重，避免刷屏
const errorChips = computed(() => {
  const seen = new Set()
  return errors.value.filter((e) => {
    if (seen.has(e.message)) return false
    seen.add(e.message)
    return true
  })
})
const selectedNode = computed(() => (
  selectedKey.value ? nodes.value.find((n) => n.key === selectedKey.value) || null : null
))
const zoomPct = computed(() => Math.round(zoomScale.value * 100))

/* ---------------------------------------------------------------- 历史 */

// 文本输入按一次聚焦合并为一条历史；非文本操作（拖动/连线/增删/改类型）
// 发生前先冲刷未入栈的文本编辑，并把会话基线重定位到当前状态。否则画布
// pointerdown 的 preventDefault 会让输入框不失焦，之后 focusout 会把过期
// 快照压栈，导致撤销顺序错乱。
function flushTextSnapshot() {
  if (!textSnapshot) return
  if (editorSignature(textSnapshot) !== editorSignature(nodes.value)) {
    history.value = pushHistory(history.value, textSnapshot)
  }
  textSnapshot = cloneNodes(nodes.value)
}

function commit(next) {
  flushTextSnapshot()
  history.value = pushHistory(history.value, cloneNodes(nodes.value))
  nodes.value = next
  // 用 next 而不是 nodes.value：defineModel 的 prop 回写有延迟，同一 tick
  // 读回可能仍是旧数组，会把会话基线/选择清理定错
  if (textSnapshot) textSnapshot = cloneNodes(next)
  pruneSelection(next)
}

function pruneSelection(state = nodes.value) {
  if (selectedKey.value && !state.some((n) => n.key === selectedKey.value)) {
    selectedKey.value = null
  }
  if (selectedEdge.value) {
    const target = state.find((n) => n.key === selectedEdge.value.to)
    if (!target || !(target.upstream || []).includes(selectedEdge.value.from)) {
      selectedEdge.value = null
    }
  }
}

function undo() {
  // 拖动进行中撤销会让 dragSnapshot 与撤销后的状态错位，忽略本次操作
  if (dragSnapshot) return
  const res = undoHistory(history.value, cloneNodes(nodes.value))
  if (!res) return
  history.value = { past: res.past, future: res.future }
  nodes.value = res.state
  pruneSelection(res.state)
}

function redo() {
  if (dragSnapshot) return
  const res = redoHistory(history.value, cloneNodes(nodes.value))
  if (!res) return
  history.value = { past: res.past, future: res.future }
  nodes.value = res.state
  pruneSelection(res.state)
}

function isTextEditing(el) {
  if (!el || !el.closest) return false
  if (el.closest('.el-select')) return false
  return !!el.closest('input, textarea, [contenteditable="true"]')
}

function onFocusIn(e) {
  if (textSnapshot) return
  if (!isTextEditing(e.target)) return
  textSnapshot = cloneNodes(nodes.value)
}

function onFocusOut(e) {
  if (!textSnapshot) return
  const next = e.relatedTarget
  if (next && rootEl.value?.contains(next) && isTextEditing(next)) return
  flushTextSnapshot()
  textSnapshot = null
}

/* ---------------------------------------------------------------- 选择 */

function onSelect(key) {
  selectedKey.value = key || null
  selectedEdge.value = null
}

function onSelectEdge(edge) {
  selectedEdge.value = edge || null
  if (edge) selectedKey.value = null
}

function selectAndFocus(key) {
  selectedKey.value = key
  selectedEdge.value = null
  nextTick(() => canvasRef.value?.focusNode(key))
}

function gotoError(e) {
  if (!e.key) return
  selectAndFocus(e.key)
}

/* ---------------------------------------------------------------- 节点编辑 */

function freeSpot(base) {
  const gap = 16
  let pos = snapPosition(clampPosition(base))
  for (let i = 0; i < 50; i += 1) {
    const blockers = nodes.value.filter((n) => n.position
      && pos.x < n.position.x + EDITOR_NODE.w + gap
      && pos.x + EDITOR_NODE.w + gap > n.position.x
      && pos.y < n.position.y + EDITOR_NODE.h + gap
      && pos.y + EDITOR_NODE.h + gap > n.position.y)
    if (!blockers.length) break
    pos = snapPosition(clampPosition({
      x: Math.max(...blockers.map((n) => n.position.x + EDITOR_NODE.w + 24)),
      y: pos.y,
    }))
  }
  return pos
}

function addNode(type) {
  // 优先放在当前选中节点右侧，避免新节点与已有节点重叠；否则落在视口中心
  const base = selectedNode.value?.position
    ? { x: selectedNode.value.position.x + EDITOR_NODE.w + 32, y: selectedNode.value.position.y }
    : (() => {
        const center = canvasRef.value?.centerWorld() || { x: 160, y: 120 }
        return { x: center.x - EDITOR_NODE.w / 2, y: center.y - EDITOR_NODE.h / 2 }
      })()
  const res = addEditorNode(nodes.value, type, freeSpot(base))
  commit(res.nodes)
  selectedKey.value = res.node.key
  selectedEdge.value = null
  nextTick(() => canvasRef.value?.focusNode(res.node.key))
}

async function deleteSelectedNode() {
  if (!selectedKey.value) return
  const key = selectedKey.value
  const res = removeNode(nodes.value, key)
  if (!res.removed) return
  if (res.downstream.length) {
    const names = res.downstream.map((n) => n.name || '未命名').slice(0, 5).join('、')
    try {
      await ElMessageBox.confirm(
        `节点「${res.removed.name || '未命名'}」有 ${res.downstream.length} 个下游（${names}${res.downstream.length > 5 ? ' 等' : ''}），删除后这些依赖会被移除。`,
        '删除节点', { type: 'warning', confirmButtonText: '删除' },
      )
    } catch {
      return
    }
  }
  commit(res.nodes)
  selectedKey.value = null
  selectedEdge.value = null
}

function renameNode(value) {
  if (!selectedKey.value) return
  const next = updateNode(nodes.value, selectedKey.value, { name: value })
  if (!textSnapshot) history.value = pushHistory(history.value, cloneNodes(nodes.value))
  nodes.value = next
}

function patchConfig(patch) {
  if (!selectedKey.value) return
  const next = updateNodeConfig(nodes.value, selectedKey.value, patch)
  if (!textSnapshot) history.value = pushHistory(history.value, cloneNodes(nodes.value))
  nodes.value = next
}

function changeType(type) {
  if (!selectedKey.value) return
  commit(updateNode(nodes.value, selectedKey.value, { node_type: type }))
}

function addUpstream(key) {
  if (!selectedKey.value) return
  const res = addDependency(nodes.value, key, selectedKey.value)
  if (!res.ok) {
    ElMessage.warning(res.message)
    return
  }
  commit(res.nodes)
}

function removeUpstream(key) {
  if (!selectedKey.value) return
  commit(removeDependency(nodes.value, key, selectedKey.value))
}

function deleteSelectedEdge() {
  if (!selectedEdge.value) return
  commit(removeDependency(nodes.value, selectedEdge.value.from, selectedEdge.value.to))
  selectedEdge.value = null
}

/* ---------------------------------------------------------------- 画布手势 */

function onDragStart() {
  flushTextSnapshot()
  dragSnapshot = cloneNodes(nodes.value)
}

function onNodeMove({ key, position, commit: done }) {
  if (!done) {
    nodes.value = updatePosition(nodes.value, key, position)
    return
  }
  const before = dragSnapshot
  dragSnapshot = null
  const prev = before?.find((n) => n.key === key)
  const next = updatePosition(nodes.value, key, position)
  if (before && prev && !positionsEqual(prev.position, position)) {
    history.value = pushHistory(history.value, before)
  }
  nodes.value = next
  if (textSnapshot) textSnapshot = cloneNodes(next)
}

function onConnect({ from, to }) {
  const res = addDependency(nodes.value, from, to)
  if (!res.ok) {
    ElMessage.warning(res.message)
    return
  }
  commit(res.nodes)
  selectedKey.value = to
  selectedEdge.value = null
}

function onCameraChange(scale) {
  zoomScale.value = scale
}

/* ---------------------------------------------------------------- SQL 校验 */

async function checkSql() {
  const n = selectedNode.value
  if (!n) return
  if (!n.config.datasource_id || !n.config.sql?.trim()) {
    ElMessage.warning('请先选择数据源并填写 SQL')
    return
  }
  nodes.value = updateNode(nodes.value, n.key, { checking: true })
  try {
    const res = await http.post('/api/sched/dev/sql/validate', {
      datasource_id: n.config.datasource_id,
      sql: n.config.sql,
      target_table: n.config.target_table || '',
    })
    // 结果与 loading 状态一次写入：defineModel 的 prop 更新有延迟，
    // 同一 tick 再读 nodes.value 会拿到旧数组，分两次写会丢结果
    nodes.value = updateNode(nodes.value, n.key, { check: res, checking: false })
  } catch (e) {
    nodes.value = updateNode(nodes.value, n.key, { checking: false })
    ElMessage.error(errMsg(e))
  }
}

async function explainSql() {
  const n = selectedNode.value
  if (!n) return
  if (!n.config.datasource_id || !n.config.sql?.trim()) {
    ElMessage.warning('请先选择数据源并填写 SQL')
    return
  }
  nodes.value = updateNode(nodes.value, n.key, { explaining: true })
  try {
    const res = await http.post('/api/sched/dev/sql/explain', {
      datasource_id: n.config.datasource_id,
      sql: n.config.sql,
      target_table: n.config.target_table || '',
    })
    nodes.value = updateNode(nodes.value, n.key, { plan: res.plan || [], explaining: false })
  } catch (e) {
    nodes.value = updateNode(nodes.value, n.key, { explaining: false })
    ElMessage.error(errMsg(e))
  }
}

/* ---------------------------------------------------------------- 自动整理 */

function autoArrange() {
  if (!nodes.value.length) return
  commit(autoLayoutEditor(nodes.value))
  nextTick(() => canvasRef.value?.fit())
}

/* ---------------------------------------------------------------- 快捷键 */

function onKeydown(e) {
  const target = e.target
  const editing = !!target?.closest?.('input, textarea, select, [contenteditable="true"]')
  if (editing) return
  if (e.key === 'Escape') {
    // 取消进行中的连线/拖动/平移，并清除节点/边选择
    canvasRef.value?.cancelGesture?.()
    selectedKey.value = null
    selectedEdge.value = null
    return
  }
  if (dragSnapshot) return // 拖动中不处理其余快捷键（撤销/删除会与拖动快照交叉）
  const mod = e.metaKey || e.ctrlKey
  if (mod && e.key.toLowerCase() === 'z') {
    e.preventDefault()
    if (e.shiftKey) redo()
    else undo()
    return
  }
  if (mod && e.key.toLowerCase() === 'y') {
    e.preventDefault()
    redo()
    return
  }
  if (e.key === 'Delete' || e.key === 'Backspace') {
    if (selectedEdge.value) {
      e.preventDefault()
      deleteSelectedEdge()
    } else if (selectedKey.value) {
      e.preventDefault()
      deleteSelectedNode()
    }
    return
  }
  if (e.key === 'Escape') {
    selectedKey.value = null
    selectedEdge.value = null
  }
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown))

defineExpose({
  errors,
  focusFirstError: () => {
    const key = firstErrorKey(errors.value)
    if (key) selectAndFocus(key)
  },
})
</script>

<style scoped>
.wfd {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}
.wfd-spacer {
  flex: 1;
}
.wfd-errors {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 6px 10px;
  border: 1px solid color-mix(in srgb, var(--dp-danger) 35%, transparent);
  border-radius: 8px;
  background: var(--dp-danger-soft);
  color: var(--dp-danger);
  font-size: 12px;
}
.wfd-errors-icon {
  flex: none;
}
.wfd-error-chip {
  max-width: 260px;
  padding: 2px 8px;
  border: 1px solid color-mix(in srgb, var(--dp-danger) 30%, transparent);
  border-radius: 999px;
  background: var(--dp-surface);
  color: var(--dp-danger);
  font-size: 11.5px;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.wfd-error-chip:hover {
  border-color: var(--dp-danger);
}
.wfd-error-more {
  font-size: 11.5px;
}
.wfd-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.wfd-zoom {
  min-width: 58px;
  font-variant-numeric: tabular-nums;
}
.wfd-main {
  display: flex;
  height: 520px;
  min-height: 320px;
  overflow: hidden;
  border: 1px solid var(--dp-border);
  border-radius: 10px;
}
.wfd-main.fullscreen {
  height: calc(100vh - 260px);
}
.wfd-canvas-wrap {
  flex: 1;
  min-width: 0;
}
.wfd-panel {
  width: 320px;
  flex: none;
  border-left: 1px solid var(--dp-border);
  overflow: hidden;
}
@media (max-width: 860px) {
  .wfd-panel {
    width: 260px;
  }
}
</style>
