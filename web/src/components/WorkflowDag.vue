<template>
  <div class="wfdag">
    <div v-if="layout.nodes.length" class="wfdag-toolbar">
      <span class="tiny muted">上游在上 · 下游在下</span>
      <div style="flex: 1" />
      <el-button-group>
        <el-button size="small" icon="Minus" :disabled="scale <= MIN_SCALE + 0.001" @click="zoom(-0.1)" />
        <el-button size="small" class="wfdag-pct" @click="fit(true)">{{ Math.round(scale * 100) }}%</el-button>
        <el-button size="small" icon="Plus" :disabled="scale >= MAX_SCALE - 0.001" @click="zoom(0.1)" />
      </el-button-group>
      <el-button size="small" icon="FullScreen" style="margin-left: 8px" @click="fit(true)">适应</el-button>
    </div>

    <div v-if="warnings.length" class="wfdag-warn">
      <el-icon><WarningFilled /></el-icon>
      <span>{{ warnings.join('；') }}</span>
    </div>

    <el-empty
      v-if="!layout.nodes.length" :description="emptyText" :image-size="64"
      :style="{ height: `${height}px` }"
    />
    <div v-else ref="viewport" class="wfdag-viewport" :style="{ height: `${height}px` }" @click="emit('select', null)">
      <svg
        :width="layout.width * scale" :height="layout.height * scale"
        :viewBox="`0 0 ${layout.width} ${layout.height}`" class="wfdag-svg"
        role="img" :aria-label="`DAG：${layout.nodes.length} 个节点`"
      >
        <defs>
          <marker
            v-for="m in MARKERS" :id="markerId(m.key)" :key="m.key"
            viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"
          >
            <path d="M 0 0 L 10 5 L 0 10 z" :style="{ fill: m.color }" />
          </marker>
        </defs>

        <!-- 连线 -->
        <g class="wfdag-edges">
          <path
            v-for="(e, i) in edgeViews" :key="`e${i}`" :d="e.d" fill="none"
            :style="{ stroke: e.color, strokeWidth: e.active ? 2.2 : 1.4, opacity: e.dim ? 0.35 : 1 }"
            :marker-end="`url(#${markerId(e.variant)})`"
          >
            <title>{{ e.tip }}</title>
          </path>
        </g>

        <!-- 节点 -->
        <g
          v-for="n in layout.nodes" :key="n.id" class="wfdag-node"
          :class="{ selected: isSelected(n), orphan: n.orphan }"
          role="button" tabindex="0"
          @click.stop="emit('select', n)"
          @keydown.enter.prevent.stop="emit('select', n)"
          @keydown.space.prevent.stop="emit('select', n)"
        >
          <title>{{ nodeTip(n) }}</title>
          <rect
            :x="n.x" :y="n.y" :width="layout.nodeW" :height="layout.nodeH" rx="10"
            stroke-width="2"
            :style="{
              fill: nodeFill(n),
              stroke: nodeStroke(n),
              strokeDasharray: n.orphan || n.unnamed ? '5 4' : undefined,
            }"
          />
          <!-- 类型徽标 -->
          <rect
            :x="n.x + 12" :y="n.y + 10" width="32" height="18" rx="5"
            :style="{ fill: n.type.soft }"
          />
          <text
            :x="n.x + 28" :y="n.y + 23" text-anchor="middle"
            :style="{ fill: n.type.color }" font-size="10" font-weight="700"
          >{{ n.type.label }}</text>
          <!-- 名称 -->
          <text
            :x="n.x + 52" :y="n.y + (compact ? 22 : 24)"
            :style="{ fill: n.unnamed ? 'var(--dp-text-3)' : 'var(--dp-text-1)' }"
            :font-size="compact ? 12 : 13" font-weight="600"
          >{{ n.label }}</text>
          <!-- 状态点 -->
          <circle
            v-if="isRuntime" :cx="n.x + layout.nodeW - 13" :cy="n.y + 19" r="4"
            :class="{ 'wfdag-pulse': n.status === 'running' }"
            :style="{ fill: n.statusInfo.color }"
          />
          <!-- 副标题：运行态状态/耗时，定义态依赖数 -->
          <text
            :x="n.x + 12" :y="n.y + (compact ? 42 : 46)"
            :style="{ fill: 'var(--dp-text-3)' }" :font-size="compact ? 10.5 : 11"
          >{{ subtitle(n) }}</text>
        </g>
      </svg>
    </div>

    <div class="wfdag-legend">
      <span v-for="t in TYPE_LEGEND" :key="t.key" class="wfdag-chip">
        <span class="wfdag-badge" :style="{ color: t.meta.color, background: t.meta.soft }">{{ t.meta.label }}</span>
        {{ t.label }}
      </span>
      <template v-if="isRuntime">
        <span class="wfdag-sep" />
        <span v-for="s in STATUS_LEGEND" :key="s" class="wfdag-chip">
          <span class="dp-dot" :style="{ background: statusMeta(s).color }" />
          {{ statusMeta(s).label }}
        </span>
        <span v-if="layout.nodes.some((n) => n.orphan)" class="wfdag-chip">
          <span class="dp-dot" style="background: var(--dp-idle)" />已移除定义
        </span>
      </template>
      <span v-if="layout.hasCycle" class="wfdag-chip" style="color: var(--dp-warn)">循环依赖（兜底布局）</span>
    </div>
  </div>
</template>

<script setup>
import { computed, getCurrentInstance, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { fmtDuration } from '../api'
import {
  fitText, layoutGraph, mergeRunState, normalizeNodes, statusMeta, typeMeta,
} from '../utils/workflowDag'

const props = defineProps({
  nodes: { type: Array, default: () => [] },
  /** NodeRun 列表；null 表示非运行态（不显示状态色） */
  runs: { type: Array, default: null },
  selected: { type: [String, Number], default: null },
  height: { type: Number, default: 300 },
  compact: { type: Boolean, default: false },
  emptyText: { type: String, default: '暂无节点' },
  /** upstream 引用先按节点 id 解析（编辑预览的 upstream 是前端 key） */
  resolveById: { type: Boolean, default: false },
  /** run 与节点 id 不匹配时是否按名字兜底（快照模式应关闭） */
  matchRunsByName: { type: Boolean, default: true },
})
const emit = defineEmits(['select'])

const MIN_SCALE = 0.4
const MAX_SCALE = 2
const uid = getCurrentInstance()?.uid ?? Math.floor(Math.random() * 1e6)
const MARKERS = [
  { key: 'idle', color: 'var(--dp-idle)' },
  { key: 'accent', color: 'var(--dp-accent)' },
  { key: 'danger', color: 'var(--dp-danger)' },
]
const TYPE_LEGEND = [
  { key: 'sql', label: 'SQL', meta: typeMeta('sql') },
  { key: 'python', label: 'Python', meta: typeMeta('python') },
  { key: 'datax', label: 'DataX', meta: typeMeta('datax') },
]
const STATUS_LEGEND = ['waiting', 'running', 'success', 'failed', 'skipped']

const isRuntime = computed(() => props.runs !== null)
const normalized = computed(() => normalizeNodes(props.nodes, { idFirst: props.resolveById }))
const merged = computed(() => mergeRunState(normalized.value.nodes, props.runs, {
  nameFallback: props.matchRunsByName,
}))
// 坐标由保存的布局决定（编辑器拖拽结果），缺失坐标的节点自动补位；
// 轮询只改变状态字段，节点位置保持稳定
const layout = computed(() => layoutGraph(merged.value.nodes, {
  compact: props.compact,
  usePositions: true,
}))
const selectedKey = computed(() => (props.selected === null || props.selected === undefined
  ? null : String(props.selected)))
const nodeById = computed(() => new Map(layout.value.nodes.map((n) => [n.id, n])))

const warnings = computed(() => {
  const out = []
  if (layout.value.hasCycle) out.push('检测到循环依赖，已按兜底顺序展示')
  if (normalized.value.unknownUpstreams.length) {
    out.push(`${normalized.value.unknownUpstreams.length} 条依赖引用无效（上游节点可能已改名或删除）`)
  }
  if (normalized.value.duplicateNames.length) {
    out.push(`存在同名节点：${normalized.value.duplicateNames.slice(0, 3).join('、')}，依赖按最后一个同名节点解析`)
  }
  return out
})

const edgeViews = computed(() => {
  const byId = nodeById.value
  return layout.value.edges.map((e) => {
    const target = byId.get(e.to)
    const source = byId.get(e.from)
    let variant = 'idle'
    if (isRuntime.value && target) {
      if (target.status === 'failed') variant = 'danger'
      else if (target.status === 'running') variant = 'accent'
    }
    const active = selectedKey.value !== null && (e.from === selectedKey.value || e.to === selectedKey.value)
    if (active) variant = 'accent'
    return {
      ...e,
      variant,
      active,
      dim: selectedKey.value !== null && !active,
      color: variant === 'accent' ? 'var(--dp-accent)'
        : variant === 'danger' ? 'var(--dp-danger)' : 'var(--dp-idle)',
      tip: `${source?.name || e.from} → ${target?.name || e.to}`,
    }
  })
})

function isSelected(n) {
  return selectedKey.value !== null && String(n.id) === selectedKey.value
}

function nodeFill(n) {
  if (n.orphan) return 'var(--dp-bg-subtle)'
  if (isRuntime.value) return n.statusInfo.soft
  if (isSelected(n)) return 'var(--dp-accent-soft)'
  if (n.unnamed) return 'var(--dp-bg-subtle)'
  return 'var(--dp-surface)'
}

function nodeStroke(n) {
  if (isSelected(n)) return 'var(--dp-accent)'
  if (n.orphan || n.unnamed) return 'var(--dp-idle)'
  if (isRuntime.value) return n.statusInfo.color
  return 'var(--dp-border)'
}

function subtitle(n) {
  if (n.orphan) return '已移除定义'
  if (n.unnamed) return '未命名，不会保存'
  if (isRuntime.value) {
    if (!n.run) return '等待执行'
    const dur = n.run.duration_ms
    return dur === null || dur === undefined ? n.statusInfo.label : `${n.statusInfo.label} · ${fmtDuration(dur)}`
  }
  return n.upstream.length ? `${n.upstream.length} 个上游` : '无依赖'
}

function nodeTip(n) {
  const lines = [n.name || '（未命名节点）']
  if (isRuntime.value) {
    lines.push(`状态：${n.statusInfo.label}`)
    if (n.run?.duration_ms !== null && n.run?.duration_ms !== undefined) {
      lines.push(`耗时：${fmtDuration(n.run.duration_ms)}`)
    }
    if (n.run?.rows_written !== null && n.run?.rows_written !== undefined && n.run.rows_written >= 0) {
      lines.push(`写入行数：${n.run.rows_written}`)
    }
    if (n.run?.attempt) lines.push(`尝试次数：${n.run.attempt}`)
    if (!n.run) lines.push('尚无节点运行记录')
  } else {
    lines.push(`类型：${n.node_type}`)
    const ups = n.upstream.map((id) => nodeById.value.get(id)?.name || `#${id}`)
    lines.push(ups.length ? `上游：${ups.join('、')}` : '无上游依赖')
  }
  if (n.orphan) lines.push('该节点已不在当前定义中')
  return lines.join('\n')
}

function markerId(variant) {
  return `wfdag-arrow-${uid}-${variant}`
}

/* ---------- 缩放 ---------- */
const viewport = ref(null)
const scale = ref(1)
const fitScale = ref(1)
let userZoomed = false
let resizeObs = null
let rafId = 0

function measure() {
  const el = viewport.value
  if (!el || !layout.value.width) return
  const availW = Math.max(0, el.clientWidth - 8)
  const availH = Math.max(0, el.clientHeight - 8)
  const wScale = availW / layout.value.width
  const hScale = availH / layout.value.height
  fitScale.value = Math.max(MIN_SCALE, Math.min(1, wScale, hScale))
}

function fit(manual = false) {
  if (manual) userZoomed = false
  measure()
  scale.value = fitScale.value
}

function zoom(delta) {
  userZoomed = true
  scale.value = Math.min(MAX_SCALE, Math.max(MIN_SCALE, Math.round((scale.value + delta) * 100) / 100))
}

function scheduleFit() {
  cancelAnimationFrame(rafId)
  rafId = requestAnimationFrame(async () => {
    await nextTick()
    measure()
    if (!userZoomed) scale.value = fitScale.value
  })
}

function observeViewport() {
  resizeObs?.disconnect()
  resizeObs = null
  if (!viewport.value) return
  resizeObs = new ResizeObserver(() => {
    measure()
    if (!userZoomed) scale.value = fitScale.value
  })
  resizeObs.observe(viewport.value)
  scheduleFit()
}

watch(() => `${layout.value.width}x${layout.value.height}`, () => scheduleFit())
watch(() => layout.value.nodes.length > 0, async () => {
  await nextTick()
  observeViewport()
})

onMounted(async () => {
  await nextTick()
  observeViewport()
})
onBeforeUnmount(() => {
  resizeObs?.disconnect()
  cancelAnimationFrame(rafId)
})
</script>

<style scoped>
.wfdag {
  border: 1px solid var(--dp-border);
  border-radius: 10px;
  background: var(--dp-bg-subtle);
  padding: 8px 10px 6px;
}
.wfdag-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.wfdag-pct {
  min-width: 58px;
  font-variant-numeric: tabular-nums;
}
.wfdag-viewport {
  overflow: auto;
  border-radius: 8px;
  background: var(--dp-surface);
  border: 1px solid var(--dp-border-soft);
}
.wfdag-svg {
  display: block;
  margin: 0 auto;
  transition: width 0.12s ease-out, height 0.12s ease-out;
}
.wfdag-node {
  cursor: pointer;
  outline: none;
}
.wfdag-node > rect:first-of-type {
  filter: drop-shadow(0 1px 2px rgba(16, 24, 40, 0.12));
}
.wfdag-node:hover > rect:first-of-type,
.wfdag-node:focus-visible > rect:first-of-type {
  filter: drop-shadow(0 2px 6px rgba(37, 99, 235, 0.22));
}
.wfdag-node text {
  pointer-events: none;
  user-select: none;
}
.wfdag-warn {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 6px;
  color: var(--dp-warn);
  font-size: 12px;
}
.wfdag-legend {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 12px;
  padding-top: 6px;
  font-size: 11.5px;
  color: var(--dp-text-3);
}
.wfdag-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.wfdag-badge {
  display: inline-block;
  min-width: 20px;
  padding: 1px 4px;
  border-radius: 4px;
  font-size: 9px;
  font-weight: 700;
  text-align: center;
}
.wfdag-sep {
  width: 1px;
  height: 12px;
  background: var(--dp-border);
}
.wfdag-pulse {
  animation: wfdag-breathe 1.2s ease-in-out infinite alternate;
}
@keyframes wfdag-breathe {
  from { opacity: 0.35; }
  to { opacity: 1; }
}
@media (prefers-reduced-motion: reduce) {
  .wfdag-pulse { animation: none; }
  .wfdag-svg { transition: none; }
}
</style>
