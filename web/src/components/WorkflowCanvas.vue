<template>
  <div
    ref="viewport" class="wfcanvas" :style="gridStyle" @wheel.prevent="onWheel"
    @contextmenu.prevent
  >
    <svg v-if="nodes.length" class="wfcanvas-svg" role="img" :aria-label="`工作流画布：${nodes.length} 个节点`">
      <defs>
        <marker
          id="wfcanvas-arrow-idle" viewBox="0 0 10 10" refX="9" refY="5"
          markerWidth="7" markerHeight="7" orient="auto-start-reverse"
        >
          <path d="M 0 0 L 10 5 L 0 10 z" style="fill: var(--dp-idle)" />
        </marker>
        <marker
          id="wfcanvas-arrow-accent" viewBox="0 0 10 10" refX="9" refY="5"
          markerWidth="7" markerHeight="7" orient="auto-start-reverse"
        >
          <path d="M 0 0 L 10 5 L 0 10 z" style="fill: var(--dp-accent)" />
        </marker>
      </defs>

      <!-- 背景：空白处拖动平移 / 点击清除选择 -->
      <rect
        width="100%" height="100%" fill="transparent" pointer-events="all"
        @pointerdown="onBgPointerDown"
      />

      <g :transform="`translate(${camera.x} ${camera.y}) scale(${camera.scale})`">
        <!-- 连线 -->
        <g class="wfcanvas-edges">
          <g v-for="e in edgeViews" :key="e.id">
            <path
              :d="e.d" fill="none" class="wfcanvas-edge"
              :class="{ selected: isEdgeSelected(e), hovered: hoverEdge === e.id }"
              :marker-end="`url(#wfcanvas-arrow-${isEdgeSelected(e) ? 'accent' : 'idle'})`"
              vector-effect="non-scaling-stroke"
            />
            <path
              :d="e.d" fill="none" class="wfcanvas-edge-hit" vector-effect="non-scaling-stroke"
              @pointerdown.stop="selectEdge(e)"
              @pointerenter="hoverEdge = e.id" @pointerleave="hoverEdge = null"
            >
              <title>{{ e.fromName }} → {{ e.toName }}</title>
            </path>
          </g>
        </g>

        <!-- 连线草稿 -->
        <path
          v-if="draft.active" :d="draftPath" fill="none"
          class="wfcanvas-draft" :class="{ invalid: draft.target && !draft.targetValid }"
          vector-effect="non-scaling-stroke"
        />

        <!-- 节点 -->
        <g
          v-for="n in nodes" :key="n.key" class="wfcanvas-node"
          :class="nodeClass(n)" :transform="`translate(${n.position?.x ?? 0} ${n.position?.y ?? 0})`"
          tabindex="0" role="button" :aria-label="`节点 ${n.name || '未命名'}`"
          @pointerdown="onNodePointerDown($event, n)"
          @keydown.enter.prevent="emit('select', n.key)"
        >
          <title>{{ nodeTip(n) }}</title>
          <rect
            :width="EDITOR_NODE.w" :height="EDITOR_NODE.h" rx="10" class="wfcanvas-node-bg"
            vector-effect="non-scaling-stroke"
          />
          <!-- 类型徽标 -->
          <rect :x="12" :y="10" width="32" height="18" rx="5" :style="{ fill: typeMeta(n.node_type).soft }" />
          <text
            :x="28" :y="23" text-anchor="middle" :style="{ fill: typeMeta(n.node_type).color }"
            font-size="10" font-weight="700"
          >{{ typeMeta(n.node_type).label }}</text>
          <!-- 名称 -->
          <text
            :x="52" :y="24" class="wfcanvas-node-name" :class="{ unnamed: !n.name.trim() }"
            font-size="13" font-weight="600"
          >{{ displayName(n) }}</text>
          <!-- 副标题 -->
          <text :x="12" :y="46" class="wfcanvas-node-sub" font-size="11">{{ subtitle(n) }}</text>
          <!-- 校验错误标记 -->
          <circle
            v-if="errorKeys.has(n.key)" :cx="EDITOR_NODE.w - 14" :cy="19" r="8"
            style="fill: var(--dp-danger)"
          />
          <text
            v-if="errorKeys.has(n.key)" :x="EDITOR_NODE.w - 14" :y="23" text-anchor="middle"
            fill="#fff" font-size="11" font-weight="700"
          >!</text>
          <!-- 输入锚点 -->
          <circle :cx="EDITOR_NODE.w / 2" :cy="0" r="4" class="wfcanvas-port-in" vector-effect="non-scaling-stroke" />
          <!-- 输出端口 -->
          <circle
            :cx="EDITOR_NODE.w / 2" :cy="EDITOR_NODE.h" r="12" fill="transparent"
            pointer-events="all" class="wfcanvas-port-hit"
            @pointerdown.stop="onPortPointerDown($event, n)"
          >
            <title>拖动以连接下游节点</title>
          </circle>
          <circle
            :cx="EDITOR_NODE.w / 2" :cy="EDITOR_NODE.h" r="5" class="wfcanvas-port-out"
            pointer-events="none" vector-effect="non-scaling-stroke"
          />
        </g>
      </g>
    </svg>

    <div v-if="!nodes.length" class="wfcanvas-empty">
      <el-icon :size="26"><Share /></el-icon>
      <p>画布为空，从工具栏添加 SQL / Python / DataX 节点</p>
    </div>

    <div class="wfcanvas-hint">拖空白平移 · 滚轮缩放 · 拖底部端口连线</div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { fitText, edgePath, typeMeta } from '../utils/workflowDag'
import {
  EDITOR_NODE, boundsOf, clampPosition, fitCamera, screenToWorld, snapPosition,
  validTargets, zoomAt,
} from '../utils/workflowEditor'

const props = defineProps({
  nodes: { type: Array, default: () => [] },
  selectedKey: { type: String, default: null },
  selectedEdge: { type: Object, default: null },
  /** validateEditor().errors */
  errors: { type: Array, default: () => [] },
})
const emit = defineEmits([
  'select', 'select-edge', 'node-drag-start', 'node-move', 'connect', 'camera-change',
])

const viewport = ref(null)
const camera = ref({ x: 40, y: 40, scale: 1 })
const hoverEdge = ref(null)
const draft = ref({ active: false, from: null, x: 0, y: 0, target: null, targetValid: false })
const validSet = ref(new Set())

let gesture = null
let fittedOnce = false
let userAdjusted = false
let resizeObs = null

/* ---------------------------------------------------------------- 派生视图 */

const errorKeys = computed(() => new Set(
  (props.errors || []).filter((e) => e.key).map((e) => e.key),
))

const byKey = computed(() => new Map((props.nodes || []).map((n) => [n.key, n])))

const edgeViews = computed(() => (props.nodes || []).flatMap((n) => {
  const outs = []
  for (const from of n.upstream || []) {
    const src = byKey.value.get(from)
    if (!src?.position || !n.position) continue
    outs.push({
      id: `${from}->${n.key}`,
      from,
      to: n.key,
      fromName: src.name || '未命名',
      toName: n.name || '未命名',
      d: edgePath(
        src.position.x + EDITOR_NODE.w / 2, src.position.y + EDITOR_NODE.h,
        n.position.x + EDITOR_NODE.w / 2, n.position.y,
      ),
    })
  }
  return outs
}))

const draftPath = computed(() => {
  const src = byKey.value.get(draft.value.from)
  if (!src?.position) return ''
  const target = draft.value.target ? byKey.value.get(draft.value.target) : null
  const tx = target?.position ? target.position.x + EDITOR_NODE.w / 2 : draft.value.x
  const ty = target?.position ? target.position.y : draft.value.y
  return edgePath(
    src.position.x + EDITOR_NODE.w / 2, src.position.y + EDITOR_NODE.h, tx, ty,
  )
})

const gridStyle = computed(() => {
  const size = 20 * camera.value.scale
  return {
    backgroundSize: `${size}px ${size}px`,
    backgroundPosition: `${camera.value.x}px ${camera.value.y}px`,
  }
})

/* ---------------------------------------------------------------- 展示辅助 */

function displayName(n) {
  return fitText((n.name || '').trim() || '未命名', EDITOR_NODE.w - 70, 13)
}

function subtitle(n) {
  const ups = (n.upstream || []).length
  const base = ups ? `${ups} 个上游` : '无依赖'
  return `${typeMeta(n.node_type).label} · ${base}`
}

function nodeTip(n) {
  const lines = [n.name || '（未命名节点）', `类型：${n.node_type}`]
  const ups = (n.upstream || []).map((k) => byKey.value.get(k)?.name || k)
  lines.push(ups.length ? `上游：${ups.join('、')}` : '无上游依赖')
  return lines.join('\n')
}

function nodeClass(n) {
  return {
    selected: props.selectedKey === n.key,
    'has-error': errorKeys.value.has(n.key),
    'is-source': draft.value.active && draft.value.from === n.key,
    'is-valid-target': draft.value.active && validSet.value.has(n.key),
    'is-invalid-target': draft.value.active && draft.value.target === n.key
      && !validSet.value.has(n.key),
  }
}

function isEdgeSelected(e) {
  return !!props.selectedEdge
    && props.selectedEdge.from === e.from && props.selectedEdge.to === e.to
}

function selectEdge(e) {
  emit('select-edge', { from: e.from, to: e.to })
}

/* ---------------------------------------------------------------- 相机 */

function rect() {
  return viewport.value?.getBoundingClientRect() || { left: 0, top: 0, width: 0, height: 0 }
}

function viewportSize() {
  return { width: viewport.value?.clientWidth || 1, height: viewport.value?.clientHeight || 1 }
}

function fit() {
  const b = boundsOf(props.nodes)
  camera.value = fitCamera(b, viewportSize(), { pad: 56 })
  userAdjusted = false
}

function zoomBy(factor) {
  const size = viewportSize()
  camera.value = zoomAt(camera.value, { x: size.width / 2, y: size.height / 2 }, factor)
  userAdjusted = true
}

function zoomIn() { zoomBy(1.2) }
function zoomOut() { zoomBy(1 / 1.2) }

function resetZoom() {
  const size = viewportSize()
  const cur = camera.value
  camera.value = zoomAt(cur, { x: size.width / 2, y: size.height / 2 }, 1 / cur.scale)
  userAdjusted = true
}

/** 视口中心对应的世界坐标（新增节点落点）。 */
function centerWorld() {
  const size = viewportSize()
  return screenToWorld(size.width / 2, size.height / 2, { left: 0, top: 0 }, camera.value)
}

function focusNode(key) {
  const n = byKey.value.get(key)
  if (!n?.position) return
  const size = viewportSize()
  camera.value = {
    ...camera.value,
    x: size.width / 2 - (n.position.x + EDITOR_NODE.w / 2) * camera.value.scale,
    y: size.height / 2 - (n.position.y + EDITOR_NODE.h / 2) * camera.value.scale,
  }
  userAdjusted = true
}

function onWheel(e) {
  const r = rect()
  const anchor = { x: e.clientX - r.left, y: e.clientY - r.top }
  const factor = Math.exp(-e.deltaY * 0.0015)
  camera.value = zoomAt(camera.value, anchor, factor)
  userAdjusted = true
}

/* ---------------------------------------------------------------- 手势 */

function onBgPointerDown(e) {
  if (e.button !== 0) return
  e.preventDefault()
  gesture = {
    type: 'pan',
    startX: e.clientX,
    startY: e.clientY,
    cam: { ...camera.value },
    moved: false,
  }
  listenWindow()
}

function onNodePointerDown(e, n) {
  if (e.button !== 0) return
  e.stopPropagation()
  e.preventDefault()
  if (!n.position) return
  gesture = {
    type: 'node',
    key: n.key,
    startX: e.clientX,
    startY: e.clientY,
    orig: { ...n.position },
    moved: false,
    last: { ...n.position },
  }
  listenWindow()
}

function onPortPointerDown(e, n) {
  if (e.button !== 0 || !n.position) return
  e.stopPropagation()
  e.preventDefault()
  const world = screenToWorld(e.clientX, e.clientY, rect(), camera.value)
  draft.value = {
    active: true, from: n.key, x: world.x, y: world.y, target: null, targetValid: false,
  }
  validSet.value = new Set(validTargets(props.nodes, n.key))
  gesture = { type: 'connect', from: n.key }
  listenWindow()
}

function listenWindow() {
  window.addEventListener('pointermove', onWindowPointerMove)
  window.addEventListener('pointerup', onWindowPointerUp)
  window.addEventListener('pointercancel', onWindowPointerUp)
}

function unlistenWindow() {
  window.removeEventListener('pointermove', onWindowPointerMove)
  window.removeEventListener('pointerup', onWindowPointerUp)
  window.removeEventListener('pointercancel', onWindowPointerUp)
}

function nodeAt(clientX, clientY) {
  const world = screenToWorld(clientX, clientY, rect(), camera.value)
  return (props.nodes || []).find((n) => n.position
    && world.x >= n.position.x && world.x <= n.position.x + EDITOR_NODE.w
    && world.y >= n.position.y && world.y <= n.position.y + EDITOR_NODE.h) || null
}

function onWindowPointerMove(e) {
  if (!gesture) return
  const dx = e.clientX - gesture.startX
  const dy = e.clientY - gesture.startY

  if (gesture.type === 'pan') {
    if (!gesture.moved && Math.hypot(dx, dy) < 3) return
    gesture.moved = true
    camera.value = {
      ...camera.value,
      x: gesture.cam.x + dx,
      y: gesture.cam.y + dy,
    }
    return
  }

  if (gesture.type === 'node') {
    if (!gesture.moved && Math.hypot(dx, dy) < 3) return
    if (!gesture.moved) {
      gesture.moved = true
      emit('node-drag-start', gesture.key)
    }
    const pos = snapPosition(clampPosition({
      x: gesture.orig.x + dx / camera.value.scale,
      y: gesture.orig.y + dy / camera.value.scale,
    }))
    gesture.last = pos
    emit('node-move', { key: gesture.key, position: pos, commit: false })
    return
  }

  if (gesture.type === 'connect') {
    const world = screenToWorld(e.clientX, e.clientY, rect(), camera.value)
    const target = nodeAt(e.clientX, e.clientY)
    draft.value = {
      ...draft.value,
      x: world.x,
      y: world.y,
      target: target && target.key !== gesture.from ? target.key : null,
      targetValid: !!target && validSet.value.has(target.key),
    }
  }
}

function resetDraft() {
  draft.value = { active: false, from: null, x: 0, y: 0, target: null, targetValid: false }
  validSet.value = new Set()
}

/** Esc：取消进行中的手势（连线草稿 / 节点拖动回滚 / 平移回滚）。 */
function cancelGesture() {
  if (!gesture) {
    if (draft.value.active) resetDraft()
    return false
  }
  const g = gesture
  gesture = null
  unlistenWindow()
  if (g.type === 'pan') {
    camera.value = { ...g.cam }
  } else if (g.type === 'node' && g.moved) {
    emit('node-move', { key: g.key, position: { ...g.orig }, commit: true })
  }
  resetDraft()
  return true
}

function onWindowPointerUp(e) {
  if (!gesture) return
  const g = gesture
  // pointercancel（系统手势接管/窗口切换）的 clientX/Y 常为 0，不能当落点用
  const cancelled = e.type === 'pointercancel'
  gesture = null
  unlistenWindow()

  if (g.type === 'pan') {
    if (cancelled) return
    if (g.moved) {
      userAdjusted = true
    } else {
      emit('select', null)
      emit('select-edge', null)
    }
    return
  }

  if (g.type === 'node') {
    if (cancelled) {
      // 取消拖动：回滚到起点（若已移动），不记录历史
      if (g.moved) emit('node-move', { key: g.key, position: { ...g.orig }, commit: true })
      return
    }
    if (g.moved) {
      const dx = e.clientX - g.startX
      const dy = e.clientY - g.startY
      const pos = snapPosition(clampPosition({
        x: g.orig.x + dx / camera.value.scale,
        y: g.orig.y + dy / camera.value.scale,
      }))
      emit('node-move', { key: g.key, position: pos, commit: true })
    } else {
      emit('select', g.key)
      emit('select-edge', null)
    }
    return
  }

  if (g.type === 'connect') {
    const target = cancelled ? null : nodeAt(e.clientX, e.clientY)
    resetDraft()
    if (target && target.key !== g.from) {
      emit('connect', { from: g.from, to: target.key })
    }
  }
}

/* ---------------------------------------------------------------- 生命周期 */

function observeViewport() {
  resizeObs?.disconnect()
  if (!viewport.value) return
  resizeObs = new ResizeObserver(() => {
    if (!fittedOnce || !userAdjusted) fit()
  })
  resizeObs.observe(viewport.value)
}

watch(() => camera.value.scale, (scale) => emit('camera-change', scale))
watch(() => (props.nodes || []).length, async (len, old) => {
  if (len > 0 && (old === 0 || !fittedOnce)) {
    fittedOnce = true
    await nextTick()
    fit()
  }
})

onMounted(async () => {
  observeViewport()
  await nextTick()
  if (props.nodes.length) {
    fittedOnce = true
    fit()
  }
})

onBeforeUnmount(() => {
  unlistenWindow()
  resizeObs?.disconnect()
})

defineExpose({
  camera, fit, focusNode, zoomIn, zoomOut, resetZoom, centerWorld, cancelGesture,
})
</script>

<style scoped>
.wfcanvas {
  position: relative;
  width: 100%;
  height: 100%;
  overflow: hidden;
  border-radius: 10px;
  background-color: var(--dp-surface);
  background-image: radial-gradient(circle, var(--dp-border) 1px, transparent 1px);
  touch-action: none;
  user-select: none;
  cursor: grab;
}
.wfcanvas:active {
  cursor: grabbing;
}
.wfcanvas-svg {
  display: block;
  width: 100%;
  height: 100%;
}
.wfcanvas-edges {
  pointer-events: none;
}
.wfcanvas-edge {
  stroke: var(--dp-idle);
  stroke-width: 1.4;
}
.wfcanvas-edge.hovered {
  stroke: var(--dp-accent);
  stroke-width: 2;
}
.wfcanvas-edge.selected {
  stroke: var(--dp-accent);
  stroke-width: 2.4;
}
.wfcanvas-edge-hit {
  stroke: transparent;
  stroke-width: 16;
  pointer-events: stroke;
  cursor: pointer;
}
.wfcanvas-draft {
  stroke: var(--dp-accent);
  stroke-width: 2;
  stroke-dasharray: 6 4;
  pointer-events: none;
}
.wfcanvas-draft.invalid {
  stroke: var(--dp-danger);
}
.wfcanvas-node {
  cursor: grab;
  outline: none;
}
.wfcanvas-node:active {
  cursor: grabbing;
}
.wfcanvas-node-bg {
  fill: var(--dp-surface);
  stroke: var(--dp-border);
  stroke-width: 1.6;
  filter: drop-shadow(0 1px 2px rgba(16, 24, 40, 0.12));
}
.wfcanvas-node:hover .wfcanvas-node-bg {
  stroke: var(--dp-accent);
}
.wfcanvas-node.selected .wfcanvas-node-bg {
  stroke: var(--dp-accent);
  stroke-width: 2.2;
  fill: var(--dp-accent-soft);
}
.wfcanvas-node.has-error .wfcanvas-node-bg {
  stroke: var(--dp-danger);
}
.wfcanvas-node.is-source .wfcanvas-node-bg {
  stroke: var(--dp-accent);
  stroke-width: 2.2;
}
.wfcanvas-node.is-valid-target .wfcanvas-node-bg {
  stroke: var(--dp-ok);
  stroke-width: 2.4;
}
.wfcanvas-node.is-invalid-target .wfcanvas-node-bg {
  stroke: var(--dp-danger);
  stroke-width: 2.4;
}
.wfcanvas-node text {
  pointer-events: none;
  user-select: none;
}
.wfcanvas-node-name {
  fill: var(--dp-text-1);
}
.wfcanvas-node-name.unnamed {
  fill: var(--dp-text-3);
}
.wfcanvas-node-sub {
  fill: var(--dp-text-3);
}
.wfcanvas-port-in {
  fill: var(--dp-surface);
  stroke: var(--dp-idle);
  stroke-width: 1.4;
}
.wfcanvas-port-out {
  fill: var(--dp-surface);
  stroke: var(--dp-accent);
  stroke-width: 1.8;
}
.wfcanvas-port-hit {
  cursor: crosshair;
}
.wfcanvas-port-hit:hover + .wfcanvas-port-out {
  fill: var(--dp-accent);
}
.wfcanvas-empty {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: var(--dp-text-3);
  font-size: 13px;
  pointer-events: none;
}
.wfcanvas-hint {
  position: absolute;
  left: 10px;
  bottom: 8px;
  padding: 2px 8px;
  border-radius: 6px;
  background: var(--dp-bg-subtle);
  color: var(--dp-text-3);
  font-size: 11px;
  pointer-events: none;
  opacity: 0.85;
}
</style>
