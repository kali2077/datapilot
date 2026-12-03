<template>
  <div class="query-layout">
    <!-- ============ 左侧：数据源 / 对象树 / 已保存 / 历史 ============ -->
    <div class="page-card side-panel">
      <div class="side-section">
        <div class="side-title">数据源</div>
        <el-select v-model="dsId" placeholder="选择数据源" filterable style="width: 100%" @change="onDsChange">
          <el-option v-for="d in datasources" :key="d.id" :label="`${d.name} (${d.type})`" :value="d.id" />
        </el-select>
      </div>

      <el-tabs v-model="sideTab" class="side-tabs">
        <!-- 对象树：库 → 表/视图 → 字段 -->
        <el-tab-pane label="对象" name="objects">
          <el-input v-model="searchText" size="small" clearable placeholder="搜索表 / 字段" :prefix-icon="Search" />
          <div v-if="schemaError" class="degrade-tip">
            <el-tag size="small" type="warning" effect="plain">已降级元数据</el-tag>
            <span class="muted tiny" :title="schemaError">实时结构读取失败，展示已采集元数据</span>
          </div>
          <div v-loading="treeLoading" class="tree-wrap">
            <el-tree
              v-if="dsId"
              ref="treeRef"
              :key="treeKey"
              node-key="id"
              lazy
              :load="loadNode"
              :props="treeProps"
              :filter-node-method="filterNode"
              :expand-on-click-node="false"
              highlight-current
              @node-click="onNodeClick"
              @node-contextmenu="onNodeContextMenu"
            >
              <template #default="{ data }">
                <span class="tree-node" :title="nodeTitle(data)" @dblclick.stop="onNodeDblClick(data)">
                  <el-icon v-if="data.nodeType === 'schema'" class="n-icon schema-icon"><Coin /></el-icon>
                  <el-icon v-else-if="data.nodeType === 'table'" class="n-icon table-icon">
                    <component :is="data.table?.type === 'view' ? 'View' : 'Grid'" />
                  </el-icon>
                  <el-icon v-else class="n-icon col-icon">
                    <Key v-if="data.column?.is_pk" /><Tickets v-else />
                  </el-icon>
                  <span class="tree-label" :class="{ mono: data.nodeType !== 'schema' }">{{ data.label }}</span>
                  <span v-if="data.nodeType === 'table' && data.comment" class="tree-comment">{{ data.comment }}</span>
                  <span v-if="data.nodeType === 'column'" class="tree-type">{{ data.column?.type }}</span>
                  <el-tag v-if="data.column?.is_pk" class="pk-tag" size="small" type="warning" effect="plain">PK</el-tag>
                </span>
              </template>
            </el-tree>
            <el-empty v-else :image-size="60" description="请选择数据源" />
          </div>
          <div class="side-tip muted tiny">单击看结构 · 双击插入 · 右键更多</div>
        </el-tab-pane>

        <!-- 已保存查询 -->
        <el-tab-pane name="saved">
          <template #label>
            <span>收藏</span>
          </template>
          <div class="pane-head">
            <span class="muted tiny">{{ saved.length }} 条</span>
            <el-button link type="primary" size="small" :icon="Plus" @click="openSave">保存当前</el-button>
          </div>
          <div v-if="saved.length" class="table-list tall-list">
            <div v-for="s in saved" :key="s.id" class="table-item" @click="applySaved(s)">
              <el-icon><Star /></el-icon>
              <span class="ellipsis" :title="`${s.name} · ${dsNameOf(s.datasource_id)}`">{{ s.name }}</span>
              <el-button link type="success" size="small" :icon="VideoPlay" title="直接运行"
                         @click.stop="runSaved(s)" />
              <el-button link type="primary" size="small" :icon="EditPen" title="编辑收藏"
                         @click.stop="editSaved(s)" />
              <el-button link type="danger" size="small" :icon="Delete" title="删除"
                         @click.stop="removeSaved(s)" />
            </div>
          </div>
          <el-empty v-else :image-size="60" description="暂无保存查询" />
        </el-tab-pane>

        <!-- 查询历史 -->
        <el-tab-pane label="历史" name="history">
          <div class="pane-head">
            <span class="muted tiny">最近 {{ history.length }} 条</span>
            <el-button link type="danger" size="small" :icon="Delete" @click="clearHistory">清空</el-button>
          </div>
          <div v-if="history.length" class="table-list tall-list">
            <div v-for="h in history" :key="h.id" class="table-item" @click="applyHistory(h)">
              <el-icon :color="h.status === 'ok' ? 'var(--dp-ok)' : 'var(--dp-danger)'"><Stopwatch /></el-icon>
              <span class="ellipsis mono tiny">{{ h.sql }}</span>
              <span class="muted tiny">{{ h.row_count }}行</span>
            </div>
          </div>
          <el-empty v-else :image-size="60" description="暂无查询历史" />
        </el-tab-pane>
      </el-tabs>
    </div>

    <!-- ============ 右侧：编辑器 + 多结果/结构标签 ============ -->
    <div class="main-col">
      <div class="page-card">
        <div class="toolbar" style="margin-bottom: 8px">
          <span class="page-title" style="font-size: 16px">数据查询</span>
          <span class="muted tiny">只读 SELECT · 自动加 LIMIT · Ctrl/Cmd + Enter 执行</span>
          <div class="spacer" />
          <el-button size="small" :icon="MagicStick" @click="openAssist">AI 助写</el-button>
          <el-select v-model="rowLimit" style="width: 110px" size="small">
            <el-option v-for="n in [100, 500, 1000]" :key="n" :label="`上限 ${n} 行`" :value="n" />
          </el-select>
          <el-button type="primary" :icon="VideoPlay" :loading="runLoading" :disabled="!dsId || !sql.trim()" @click="run">
            运行查询
          </el-button>
        </div>
        <SqlEditor ref="editorRef" v-model="sql" :schema="schemaTables" @run="run" />
      </div>

      <div class="page-card result-card">
        <el-tabs
          v-if="tabs.length"
          v-model="activeTabId"
          type="card"
          class="right-tabs aux-tabs"
          @tab-remove="onTabRemove"
        >
          <el-tab-pane v-for="t in tabs" :key="t.id" :name="t.id" :closable="true" lazy>
            <template #label>
              <span class="aux-tab-label" :title="tabTooltip(t)">
                <el-icon class="aux-tab-icon">
                  <component :is="t.kind === 'structure' ? Grid : Document" />
                </el-icon>
                <span class="aux-tab-text">{{ t.kind === 'structure' ? `表 · ${t.title}` : t.title }}</span>
                <el-icon v-if="t.kind === 'result' && t.status === 'running'" class="is-loading aux-tab-loading">
                  <Loading />
                </el-icon>
                <el-tag v-if="t.stale" size="small" type="warning" effect="plain">失效</el-tag>
              </span>
            </template>

            <QueryResultPanel
              v-if="t.kind === 'result'"
              :tab="t"
              :page-size="100"
              @rerun="rerunTab(t)"
              @use-sql="loadTabSql(t)"
              @copy-sql="copyTabSql(t)"
              @export-csv="exportResultCsv(t)"
              @update:page="(n) => { t.page = n }"
            />
            <TableStructurePanel
              v-else
              :tab="t"
              @refresh="fetchStructure(t, true)"
              @insert-select="insertSelect(t.detail?.qualified || t.qualified)"
              @preview="previewStructure(t)"
              @insert-column="insertColumn"
              @copy-text="copyText"
              @use-ddl="setSql"
            />
          </el-tab-pane>
        </el-tabs>
        <el-empty v-else description="运行查询或从对象树打开表结构（工作区会自动保存）" />
      </div>
    </div>

    <!-- 对象树右键菜单 -->
    <div v-if="ctx.visible" class="ctx-menu" :style="{ left: ctx.x + 'px', top: ctx.y + 'px' }" @click.stop>
      <div class="ctx-item" @click="ctxPreview"><el-icon><VideoPlay /></el-icon>查询前 100 行</div>
      <div class="ctx-item" @click="ctxSelect"><el-icon><Document /></el-icon>生成 SELECT</div>
      <div class="ctx-item" @click="ctxCount"><el-icon><Odometer /></el-icon>生成 COUNT 统计</div>
      <div class="ctx-divider" />
      <div class="ctx-item" @click="ctxStructure"><el-icon><Grid /></el-icon>查看表结构</div>
      <div class="ctx-item" @click="ctxCopyName"><el-icon><DocumentCopy /></el-icon>复制限定表名</div>
    </div>

    <!-- 保存/更新收藏对话框 -->
    <el-dialog v-model="saveVisible" :title="saveDialogTitle" width="440px">
      <el-form label-width="80px">
        <el-form-item label="名称">
          <el-input v-model="saveName" placeholder="例如：每日订单量" maxlength="60" />
        </el-form-item>
        <el-form-item label="数据源">
          <span class="mono tiny">{{ dsNameOf(dsId) || '-' }}</span>
        </el-form-item>
        <el-form-item label="SQL">
          <pre class="sql-pre" style="max-height: 120px; overflow: auto; width: 100%">{{ sql || '(空)' }}</pre>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="saveVisible = false">取消</el-button>
        <el-button v-if="editingSavedId" @click="saveAsNew">另存为新收藏</el-button>
        <el-button type="primary" :disabled="!saveName.trim() || !sql.trim() || !dsId" @click="doSave">
          {{ editingSavedId ? '更新收藏' : '保存' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- AI 助写对话框：只生成不执行（HITL） -->
    <el-dialog v-model="assistVisible" title="AI 助写 —— 自然语言转 SQL" width="520px">
      <el-input
        v-model="assistText" type="textarea" :rows="3" maxlength="500"
        placeholder="用自然语言描述，例如：查每天订单量 Top10 / 统计近 7 天销售额"
        @keydown.ctrl.enter.prevent="doAssist"
      />
      <div v-if="assistError" class="muted tiny" style="color: var(--dp-danger); margin-top: 8px">{{ assistError }}</div>
      <div v-if="assistSql" class="assist-result">
        <div class="muted tiny" style="margin-bottom: 6px">
          生成结果（{{ assistProvider }}）—— 已填入编辑器，<b>请人工确认后再执行</b>
        </div>
        <pre class="sql-pre" style="max-height: 160px; overflow: auto">{{ assistSql }}</pre>
      </div>
      <template #footer>
        <el-button @click="assistVisible = false">关闭</el-button>
        <el-button type="primary" :loading="assisting" :disabled="!assistText.trim() || !dsId" @click="doAssist">
          生成 SQL
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import {
  nextTick, onBeforeUnmount, onMounted, reactive, ref, computed, watch,
} from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Search, Plus, Star, VideoPlay, Delete, Stopwatch, MagicStick, DocumentCopy,
  Document, EditPen, Odometer, Grid, Coin, Key, Tickets, Loading,
} from '@element-plus/icons-vue'
import http, { errMsg } from '../api'
import { useAuthStore } from '../store'
import SqlEditor from '../components/SqlEditor.vue'
import QueryResultPanel from '../components/QueryResultPanel.vue'
import TableStructurePanel from '../components/TableStructurePanel.vue'
import { useQueryWorkspace } from '../composables/useQueryWorkspace'

const MAX_TABS = 20
const MAX_CONCURRENT_RUNS = 3
const SQL_MAX_CHARS = 200000

const auth = useAuthStore()
const workspace = useQueryWorkspace(auth.user?.id || 0)
// 工作区落盘开关：数据源列表加载成功并恢复完标签后才置 true，
// 否则加载失败时会把已有的有效草稿覆盖成空标签
let wsReady = false
let reqSeq = 0

// ---------------- 数据源 / 元数据 ----------------
const datasources = ref([])
const dsId = ref(null)
const saved = ref([])
const history = ref([])

// ---------------- 编辑器 ----------------
const editorRef = ref(null)
const sql = ref('')
const rowLimit = ref(500)
const runLoading = ref(false)

// ---------------- 混合结果/结构标签 ----------------
const tabs = ref([])
const activeTabId = ref('')
const counters = reactive({ result: 0 })
const runningCount = ref(0)

// ---------------- 对象树 ----------------
const sideTab = ref('objects')
const treeRef = ref(null)
const treeKey = ref(0)
const treeLoading = ref(false)
const searchText = ref('')
const defaultSchema = ref('')
const schemaError = ref('')
const treeProps = { label: 'label', children: 'children', isLeaf: 'leaf' }
const ctx = ref({ visible: false, x: 0, y: 0, data: null })

// ---------------- 收藏 / AI 助写 ----------------
const saveVisible = ref(false)
const saveName = ref('')
const editingSavedId = ref(0)
const schemaTables = ref([])
const assistVisible = ref(false)
const assistText = ref('')
const assistSql = ref('')
const assistProvider = ref('')
const assistError = ref('')
const assisting = ref(false)

const saveDialogTitle = computed(() => (editingSavedId.value ? '更新收藏' : '保存查询'))

// ================= 数据源 / 元数据 =================

async function loadDatasources() {
  datasources.value = await http.get('/api/datasources')
}

function dsNameOf(id) {
  return datasources.value.find((d) => d.id === id)?.name || ''
}

async function loadMeta() {
  schemaTables.value = []
  if (!dsId.value) return
  try {
    const s = await http.get(`/api/meta/schema/${dsId.value}`)
    schemaTables.value = s.tables || []
  } catch (e) { /* 补全数据缺失不阻塞查询 */ }
}

function onDsChange() {
  resetTree()
  loadMeta()
}

function switchDatasource(id) {
  if (!id || dsId.value === id) return
  dsId.value = id
  resetTree()
  loadMeta()
}

function resetTree() {
  searchText.value = ''
  treeKey.value++
}

// ================= 对象树（懒加载） =================

function tableNode(schema, t) {
  return {
    id: `t:${schema}.${t.name}`, label: t.name, nodeType: 'table',
    schema, table: t, comment: t.comment || '', leaf: false,
  }
}

async function loadNode(node, resolve) {
  if (!dsId.value) return resolve([])

  // 根：库/模式列表
  if (node.level === 0) {
    try {
      const r = await http.get(`/api/query/schemas/${dsId.value}`)
      defaultSchema.value = r.default || ''
      schemaError.value = r.error || ''
      const nodes = (r.schemas || []).map((s) => ({
        id: `s:${s.name}`, label: s.name, nodeType: 'schema',
        schema: s.name, isDefault: s.is_default, leaf: false,
      }))
      resolve(nodes)
      nextTick(() => {
        treeRef.value?.store?.nodesMap?.[`s:${defaultSchema.value}`]?.expand?.()
      })
    } catch (e) {
      schemaError.value = errMsg(e)
      resolve([])
    }
    return
  }

  // 库 → 表/视图
  if (node.data?.nodeType === 'schema') {
    treeLoading.value = true
    try {
      const r = await http.get(`/api/query/objects/${dsId.value}`, {
        params: { schema: node.data.schema },
      })
      node.data.source = r.source
      node.data.error = r.error
      if (r.source === 'metadata' && r.error && !schemaError.value) schemaError.value = r.error
      resolve((r.tables || []).map((t) => tableNode(node.data.schema, t)))
    } catch (e) {
      resolve([])
    } finally {
      treeLoading.value = false
    }
    return
  }

  // 表 → 字段
  if (node.data?.nodeType === 'table') {
    try {
      const r = await http.get(`/api/query/table/${dsId.value}`, {
        params: { schema: node.data.schema, table: node.data.label },
      })
      resolve((r.columns || []).map((c) => ({
        id: `c:${node.data.id}.${c.name}`, label: c.name, nodeType: 'column',
        column: c, leaf: true,
      })))
    } catch (e) {
      resolve([])
    }
    return
  }

  resolve([])
}

function nodeTitle(data) {
  if (data.nodeType === 'schema') return `库 / 模式：${data.schema}`
  if (data.nodeType === 'table') return data.comment ? `${data.label} · ${data.comment}` : data.label
  return `${data.column?.name || data.label} · ${data.column?.type || ''}${data.column?.comment ? ' · ' + data.column.comment : ''}`
}

function onNodeClick(data, node) {
  if (data.nodeType === 'schema') {
    // 必须走 expand()/collapse()，直接改 expanded 不会触发懒加载
    if (node.expanded) node.collapse()
    else node.expand()
    return
  }
  if (data.nodeType === 'table') openTableDetail(data)
}

function onNodeDblClick(data) {
  if (data.nodeType === 'table') insertSelect(qname(data.table))
  else if (data.nodeType === 'column') insertColumn(data.column?.name)
}

function filterNode(value, data) {
  if (!value) return true
  const kw = String(value).toLowerCase()
  if (data.nodeType === 'schema') return true
  const hay = data.nodeType === 'table'
    ? `${data.label} ${data.comment || ''}`
    : `${data.label} ${data.column?.type || ''} ${data.column?.comment || ''}`
  return hay.toLowerCase().includes(kw)
}

watch(searchText, (v) => {
  treeRef.value?.filter(v)
  if (v) {
    nextTick(() => {
      treeRef.value?.store?.root?.childNodes?.forEach((n) => n.expand?.())
    })
  }
})

// ================= 结果标签 =================

function createResultTab({ dsId: tabDsId, dsName, sql: sqlText, limit }) {
  if (tabs.value.length >= MAX_TABS) {
    ElMessage.warning(`最多保留 ${MAX_TABS} 个标签，请先关闭一些`)
    return null
  }
  const no = ++counters.result
  const tab = {
    id: `r-${no}`,
    kind: 'result',
    title: `结果 ${no}`,
    no,
    dsId: Number(tabDsId) || 0,
    dsName: dsName || dsNameOf(tabDsId) || '',
    sql: String(sqlText || '').slice(0, SQL_MAX_CHARS),
    limit: [100, 500, 1000].includes(limit) ? limit : 500,
    status: 'idle', error: '', result: null, page: 1, reqId: 0, stale: false,
  }
  tabs.value.push(tab)
  activeTabId.value = tab.id
  return tab
}

async function executeResultTab(tab) {
  if (!tab || tab.stale) return
  if (!tab.dsId || !datasources.value.some((d) => d.id === tab.dsId)) {
    tab.stale = true
    ElMessage.warning('该标签的数据源已不存在')
    return
  }
  if (runningCount.value >= MAX_CONCURRENT_RUNS) {
    tab.status = 'error'
    tab.error = `同时最多执行 ${MAX_CONCURRENT_RUNS} 个查询，请稍后重试`
    ElMessage.warning(tab.error)
    return
  }
  const reqId = ++reqSeq
  tab.reqId = reqId
  tab.status = 'running'
  tab.error = ''
  tab.result = null
  tab.page = 1
  runningCount.value++
  try {
    const r = await http.post('/api/query/run', {
      datasource_id: tab.dsId, sql: tab.sql, limit: tab.limit,
    })
    const cur = tabs.value.find((t) => t.id === tab.id)
    if (!cur || cur.reqId !== reqId) return
    cur.result = r
    cur.status = 'ok'
  } catch (e) {
    const cur = tabs.value.find((t) => t.id === tab.id)
    if (!cur || cur.reqId !== reqId) return
    cur.status = 'error'
    cur.error = errMsg(e)
  } finally {
    runningCount.value = Math.max(0, runningCount.value - 1)
    loadHistory().catch(() => { /* 历史刷新失败不影响查询结果 */ })
  }
}

function runSqlInNewTab(sqlText, tabDsId, limit = 100) {
  const tab = createResultTab({
    dsId: tabDsId, dsName: dsNameOf(tabDsId), sql: sqlText, limit,
  })
  if (tab) executeResultTab(tab)
  return tab
}

async function run() {
  if (!dsId.value || !sql.value.trim() || runLoading.value) return
  const tab = createResultTab({
    dsId: dsId.value, dsName: dsNameOf(dsId.value), sql: sql.value, limit: rowLimit.value,
  })
  if (!tab) return
  runLoading.value = true
  try {
    await executeResultTab(tab)
  } finally {
    runLoading.value = false
  }
}

function rerunTab(tab) {
  if (tab.stale) {
    ElMessage.warning('原数据源已删除，请先载入编辑器修改数据源')
    return
  }
  executeResultTab(tab)
}

function loadTabSql(tab) {
  if (!tab) return
  if (tab.dsId && tab.dsId !== dsId.value) {
    if (datasources.value.some((d) => d.id === tab.dsId)) switchDatasource(tab.dsId)
    else ElMessage.warning('该标签的数据源已不存在，仅载入 SQL')
  }
  setSql(tab.sql || '')
  nextTick(() => editorRef.value?.focus())
  ElMessage.success('SQL 已载入编辑器')
}

function copyTabSql(tab) {
  copyText(tab?.sql || tab?.result?.sql || '')
}

function exportResultCsv(tab) {
  const r = tab?.result
  if (!r) return
  const esc = (v) => {
    let s = v === null || v === undefined ? '' : String(v)
    // 防 Excel 公式注入（纯数字如 -5 不处理，避免破坏数值；\t/\r 开头同样可能被解释为公式）
    if (/^[=+\-@\t\r]/.test(s) && Number.isNaN(Number(s))) s = `'${s}`
    return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
  }
  const lines = [r.columns.map(esc).join(',')]
  for (const row of r.rows) lines.push(row.map(esc).join(','))
  const blob = new Blob(['﻿' + lines.join('\n')], { type: 'text/csv;charset=utf-8' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = `query_result_${tab.no || tab.id}_${Date.now()}.csv`
  a.click()
  URL.revokeObjectURL(a.href)
}

function onTabRemove(id) {
  const key = String(id)
  const i = tabs.value.findIndex((t) => t.id === key)
  if (i < 0) return
  tabs.value.splice(i, 1)
  if (activeTabId.value === key) {
    activeTabId.value = tabs.value[i]?.id || tabs.value[i - 1]?.id || ''
  }
}

function tabTooltip(t) {
  if (t.kind === 'structure') {
    return `${t.qualified || t.title}${t.dsName ? ' · ' + t.dsName : ''}`
  }
  const s = String(t.sql || '').replace(/\s+/g, ' ').trim()
  return `${t.dsName || ''}${t.dsName ? ' · ' : ''}${s.slice(0, 160)}${s.length > 160 ? '…' : ''}`
}

// ================= 表结构标签 =================

function openTableDetail(data, refresh = false) {
  if (!data || data.nodeType !== 'table') return
  const schema = data.schema || defaultSchema.value || ''
  const table = data.label
  const id = `s:${dsId.value}:${schema}:${table}`
  let tab = tabs.value.find((t) => t.id === id)
  if (tab) {
    activeTabId.value = tab.id
    if (refresh || (!tab.detail && !tab.detailLoading)) fetchStructure(tab, refresh)
    return
  }
  if (tabs.value.length >= MAX_TABS) {
    ElMessage.warning(`最多保留 ${MAX_TABS} 个标签，请先关闭一些`)
    return
  }
  tab = {
    id, kind: 'structure', title: table,
    dsId: dsId.value, dsName: dsNameOf(dsId.value), schema, table,
    qualified: data.table?.qualified || (schema ? `${schema}.${table}` : table),
    detail: null, detailLoading: false, error: '', detailReqId: 0, stale: false,
  }
  tabs.value.push(tab)
  activeTabId.value = tab.id
  fetchStructure(tab)
}

async function fetchStructure(tab, refresh = false) {
  if (!tab || tab.stale || !tab.dsId) return
  const reqId = ++tab.detailReqId
  tab.detailLoading = true
  tab.error = ''
  try {
    const r = await http.get(`/api/query/table/${tab.dsId}`, {
      params: { schema: tab.schema, table: tab.table, refresh },
    })
    const cur = tabs.value.find((t) => t.id === tab.id)
    if (!cur || cur.detailReqId !== reqId) return
    cur.detail = r
    cur.qualified = r.qualified || cur.qualified
    if (cur.dsId === dsId.value) mergeSchemaFromDetail(r)
  } catch (e) {
    const cur = tabs.value.find((t) => t.id === tab.id)
    if (!cur || cur.detailReqId !== reqId) return
    cur.error = errMsg(e)
  } finally {
    const cur = tabs.value.find((t) => t.id === tab.id)
    if (cur && cur.detailReqId === reqId) cur.detailLoading = false
  }
}

function previewStructure(tab) {
  if (!tab) return
  const q = tab.detail?.qualified || tab.qualified
    || (tab.schema ? `${tab.schema}.${tab.table}` : tab.table)
  runSqlInNewTab(`SELECT * FROM ${q} LIMIT 100`, tab.dsId, 100)
}

/** 浏览过的表补进编辑器补全（表名 + 字段 + 注释） */
function mergeSchemaFromDetail(d) {
  if (!d?.table) return
  // 只把默认库/模式的结构补进当前数据源的编辑器补全，避免跨 schema 同名表互相覆盖
  if (d.schema && defaultSchema.value && d.schema !== defaultSchema.value) return
  const t = {
    name: d.table,
    comment: d.comment || '',
    columns: (d.columns || []).map((c) => ({ name: c.name, type: c.type, comment: c.comment || '' })),
  }
  const i = schemaTables.value.findIndex((x) => x.name === d.table)
  if (i >= 0) schemaTables.value.splice(i, 1, t)
  else schemaTables.value.push(t)
}

// ================= 右键菜单 =================

function onNodeContextMenu(event, data) {
  if (data?.nodeType !== 'table') return
  ctx.value = { visible: true, x: event.clientX, y: event.clientY, data }
}

function closeCtx() { ctx.value.visible = false }

function qname(t) {
  return t?.qualified || (t?.schema ? `${t.schema}.${t.name}` : (t?.name || ''))
}

function ctxPreview() {
  const d = ctx.value.data
  if (d) runSqlInNewTab(`SELECT * FROM ${qname(d.table)} LIMIT 100`, dsId.value, 100)
  closeCtx()
}

function ctxSelect() {
  const d = ctx.value.data
  if (d) insertSelect(qname(d.table))
  closeCtx()
}

function ctxCount() {
  const d = ctx.value.data
  if (d) setSql(`SELECT COUNT(*) AS row_count FROM ${qname(d.table)}`)
  closeCtx()
}

function ctxStructure() {
  const d = ctx.value.data
  if (d) openTableDetail(d)
  closeCtx()
}

function ctxCopyName() {
  const d = ctx.value.data
  if (d) copyText(qname(d.table))
  closeCtx()
}

// ================= 编辑器操作 =================

function setSql(text) {
  sql.value = String(text || '')
  nextTick(() => editorRef.value?.focus())
}

function insertColumn(name) {
  if (!name) return
  if (editorRef.value?.insertText) editorRef.value.insertText(name)
  else sql.value = (sql.value ? sql.value + ' ' : '') + name
}

function insertSelect(tableName) {
  const q = typeof tableName === 'string' ? tableName : qname(tableName)
  if (!q) return
  const stmt = `SELECT * FROM ${q} LIMIT 20`
  sql.value = sql.value.trim()
    ? `${sql.value.replace(/\s+$/, '')}\n${stmt}`
    : stmt
  nextTick(() => editorRef.value?.focus())
}

async function copyText(text) {
  if (!text) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      // 非安全上下文（http/内嵌 webview）无 Clipboard API，降级到 execCommand
      const ta = document.createElement('textarea')
      ta.value = text
      ta.setAttribute('readonly', '')
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      const ok = document.execCommand('copy')
      document.body.removeChild(ta)
      if (!ok) throw new Error('execCommand copy failed')
    }
    ElMessage.success('已复制')
  } catch (e) {
    ElMessage.error('复制失败，请手动选择文本复制')
  }
}

// ================= 收藏 / 历史 =================

async function loadSaved() {
  saved.value = await http.get('/api/query/saved')
}

async function loadHistory() {
  history.value = await http.get('/api/query/history', { params: { limit: 30 } })
}

function applySaved(s) {
  if (!s.datasource_id || !datasources.value.some((d) => d.id === s.datasource_id)) {
    // 数据源已删除也要把 SQL 载入编辑器，用户可改数据源后另存/更新
    ElMessage.warning('该收藏的数据源已不存在，仅载入 SQL')
  } else if (s.datasource_id !== dsId.value) {
    switchDatasource(s.datasource_id)
  }
  setSql(s.sql)
}

async function runSaved(s) {
  const usable = s.datasource_id && datasources.value.some((d) => d.id === s.datasource_id)
  applySaved(s)
  if (!usable) return
  await nextTick()
  run()
}

async function editSaved(s) {
  // 即使原数据源已删除也打开编辑框：载入 SQL 后用户可重新指定数据源再更新
  applySaved(s)
  editingSavedId.value = s.id
  saveName.value = s.name
  saveVisible.value = true
}

function applyHistory(h) {
  if (h.datasource_id && !datasources.value.some((d) => d.id === h.datasource_id)) {
    ElMessage.warning('该历史记录的数据源已不存在，仅载入 SQL')
  } else if (h.datasource_id && h.datasource_id !== dsId.value) {
    switchDatasource(h.datasource_id)
  }
  setSql(h.sql)
}

async function removeSaved(s) {
  await http.delete(`/api/query/saved/${s.id}`)
  ElMessage.success('已删除')
  if (editingSavedId.value === s.id) editingSavedId.value = 0
  loadSaved().catch(() => { /* 拦截器已提示 */ })
}

async function clearHistory() {
  await ElMessageBox.confirm('确定清空全部查询历史？', '提示', { type: 'warning' })
  await http.delete('/api/query/history')
  loadHistory().catch(() => { /* 拦截器已提示 */ })
}

function openSave() {
  if (!sql.value.trim()) { ElMessage.warning('请先输入 SQL'); return }
  editingSavedId.value = 0
  saveName.value = ''
  saveVisible.value = true
}

async function doSave() {
  if (!saveName.value.trim() || !sql.value.trim()) return
  if (!dsId.value) { ElMessage.warning('请先选择数据源'); return }
  try {
    if (editingSavedId.value) {
      await http.put(`/api/query/saved/${editingSavedId.value}`, {
        name: saveName.value.trim(), datasource_id: dsId.value, sql: sql.value,
      })
      ElMessage.success('收藏已更新')
    } else {
      const r = await http.post('/api/query/saved', {
        name: saveName.value.trim(), datasource_id: dsId.value, sql: sql.value,
      })
      editingSavedId.value = r.id || 0
      ElMessage.success('已保存到收藏')
    }
    saveVisible.value = false
    loadSaved().catch(() => { /* 拦截器已提示 */ })
  } catch (e) { /* 拦截器已提示 */ }
}

async function saveAsNew() {
  editingSavedId.value = 0
  if (saveName.value && !saveName.value.endsWith(' 副本')) saveName.value += ' 副本'
  await doSave()
}

// ================= AI 助写 =================

function openAssist() {
  assistError.value = ''
  assistSql.value = ''
  assistText.value = ''
  assistVisible.value = true
}

async function doAssist() {
  if (!dsId.value || !assistText.value.trim() || assisting.value) return
  assisting.value = true
  assistError.value = ''
  assistSql.value = ''
  try {
    const r = await http.post('/api/query/assist', {
      datasource_id: dsId.value, text: assistText.value,
    })
    assistSql.value = r.sql
    assistProvider.value = r.provider === 'rule-engine' ? '规则引擎' : r.provider
    sql.value = r.sql
    ElMessage.success('SQL 已填入编辑器，请确认后执行')
  } catch (e) {
    assistError.value = errMsg(e)
  } finally {
    assisting.value = false
  }
}

// ================= 工作区持久化 =================

function normalizeTitle(v, fallback) {
  const s = String(v ?? '').replace(/[\u0000-\u001f\u007f]/g, ' ').trim().slice(0, 80)
  return s || fallback
}

function defOf(t) {
  if (t.kind === 'result') {
    return {
      kind: 'result', id: t.id, no: t.no, title: t.title,
      datasourceId: t.dsId, datasourceName: t.dsName, sql: t.sql, limit: t.limit,
    }
  }
  return {
    kind: 'structure', id: t.id, title: t.title,
    datasourceId: t.dsId, datasourceName: t.dsName,
    schema: t.schema, table: t.table, qualified: t.qualified,
  }
}

const persistSnapshot = computed(() => ({
  editor: { datasourceId: dsId.value, sql: sql.value, rowLimit: rowLimit.value },
  tabs: tabs.value.map(defOf),
  activeTabId: activeTabId.value,
  counters: { ...counters },
  sideTab: sideTab.value,
}))

watch(persistSnapshot, (p) => {
  if (!wsReady) return
  workspace.save(p)
}, { deep: true })

function flushWorkspace() {
  if (!wsReady) return
  workspace.flush(persistSnapshot.value)
}

function makeResultFromDef(def, stale) {
  const no = Number(def.no) || 0
  const tabDs = Number(def.datasourceId) || 0
  return {
    id: String(def.id),
    kind: 'result',
    title: normalizeTitle(def.title, no ? `结果 ${no}` : '查询结果'),
    no,
    dsId: tabDs,
    dsName: (dsNameOf(tabDs) || String(def.datasourceName || '')).slice(0, 128),
    sql: typeof def.sql === 'string' ? def.sql.slice(0, SQL_MAX_CHARS) : '',
    limit: [100, 500, 1000].includes(def.limit) ? def.limit : 500,
    status: 'idle', error: '', result: null, page: 1, reqId: 0, stale: !!stale,
  }
}

function makeStructureFromDef(def) {
  const schema = String(def.schema || '')
  const table = String(def.table || '')
  const tabDs = Number(def.datasourceId) || 0
  return {
    id: String(def.id),
    kind: 'structure',
    title: normalizeTitle(def.title, table || '表结构'),
    dsId: tabDs,
    dsName: (dsNameOf(tabDs) || String(def.datasourceName || '')).slice(0, 128),
    schema, table,
    qualified: String(def.qualified || (schema ? `${schema}.${table}` : table)),
    detail: null, detailLoading: false, error: '', detailReqId: 0, stale: false,
  }
}

function applyWorkspace(p) {
  const dsIds = new Set(datasources.value.map((d) => d.id))
  const editor = p.editor && typeof p.editor === 'object' ? p.editor : {}
  const editorDs = Number(editor.datasourceId) || 0

  if (editorDs && dsIds.has(editorDs)) dsId.value = editorDs
  else if (datasources.value.length) dsId.value = datasources.value[0].id
  if (editorDs && !dsIds.has(editorDs) && String(editor.sql || '').trim()) {
    ElMessage.warning('原数据源不存在，已保留 SQL 草稿')
  }

  sql.value = typeof editor.sql === 'string' ? editor.sql.slice(0, SQL_MAX_CHARS) : ''
  rowLimit.value = [100, 500, 1000].includes(editor.rowLimit) ? editor.rowLimit : 500
  sideTab.value = ['objects', 'saved', 'history'].includes(p.sideTab) ? p.sideTab : 'objects'

  const seen = new Set()
  const restored = []
  for (const def of (Array.isArray(p.tabs) ? p.tabs : [])) {
    if (!def || typeof def !== 'object') continue
    if (def.kind !== 'result' && def.kind !== 'structure') continue
    if (!def.id || seen.has(def.id)) continue
    seen.add(def.id)
    const tabDs = Number(def.datasourceId) || 0
    if (def.kind === 'result') {
      restored.push(makeResultFromDef(def, !dsIds.has(tabDs)))
    } else {
      if (!tabDs || !dsIds.has(tabDs) || !def.table) continue // 结构标签无数据源/表则无恢复价值
      restored.push(makeStructureFromDef(def))
    }
    if (restored.length >= MAX_TABS) break
  }

  tabs.value = restored
  counters.result = Math.max(
    Number(p.counters?.result) || 0,
    ...restored.filter((t) => t.kind === 'result').map((t) => t.no || 0),
    0,
  )
  const active = restored.find((t) => t.id === p.activeTabId)
  activeTabId.value = active?.id || restored[0]?.id || ''

  resetTree()
  loadMeta()
  restored.filter((t) => t.kind === 'structure').forEach((t) => fetchStructure(t))
}

// ================= 生命周期 =================

onMounted(async () => {
  window.addEventListener('click', closeCtx)
  window.addEventListener('beforeunload', flushWorkspace)
  let payload = null
  try { payload = workspace.load() } catch (e) { /* 忽略损坏草稿 */ }

  let dsLoaded = true
  try {
    await loadDatasources()
  } catch (e) {
    dsLoaded = false
  }

  if (!dsLoaded) {
    // 数据源列表失败时无法校验标签归属：只恢复编辑器内容，不重建标签，
    // 同时保持 wsReady=false，避免把 localStorage 里的有效工作区覆盖掉
    const editor = payload?.editor && typeof payload.editor === 'object' ? payload.editor : {}
    sql.value = typeof editor.sql === 'string' ? editor.sql.slice(0, SQL_MAX_CHARS) : ''
    rowLimit.value = [100, 500, 1000].includes(editor.rowLimit) ? editor.rowLimit : 500
    if (payload) ElMessage.warning('数据源列表加载失败，已恢复 SQL 草稿但未恢复标签；刷新后可重试')
  } else {
    if (payload) applyWorkspace(payload)
    else if (datasources.value.length) {
      dsId.value = datasources.value[0].id
      resetTree()
      loadMeta()
    }
    wsReady = true
  }

  loadSaved().catch(() => { /* 拦截器已提示 */ })
  loadHistory().catch(() => { /* 拦截器已提示 */ })
})

onBeforeUnmount(() => {
  window.removeEventListener('click', closeCtx)
  window.removeEventListener('beforeunload', flushWorkspace)
  flushWorkspace()
})
</script>

<style scoped>
.query-layout {
  display: flex;
  gap: 12px;
  align-items: flex-start;
}
.side-panel {
  width: 292px;
  flex-shrink: 0;
}
.side-section + .side-section {
  margin-top: 16px;
}
.side-title {
  font-weight: 600;
  font-size: 13px;
  margin-bottom: 8px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.side-tabs {
  margin-top: 12px;
}
.side-tabs :deep(.el-tabs__header) {
  margin-bottom: 8px;
}
.side-tabs :deep(.el-tabs__item) {
  padding: 0 12px;
  font-size: 13px;
}
.side-tabs :deep(.el-tabs__content) {
  overflow: visible;
}
.tree-wrap {
  margin-top: 8px;
  max-height: calc(100vh - 330px);
  min-height: 220px;
  overflow: auto;
  border: 1px solid var(--dp-border-soft);
  border-radius: 8px;
  padding: 4px;
  background: var(--dp-bg-subtle);
}
.tree-wrap :deep(.el-tree) {
  background: transparent;
  --el-tree-node-hover-bg-color: var(--dp-accent-soft);
}
.tree-node {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  width: 100%;
  font-size: 12.5px;
}
.tree-label {
  flex-shrink: 0;
  max-width: 130px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tree-comment {
  flex: 1;
  min-width: 0;
  color: var(--dp-text-3);
  font-size: 11px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tree-type {
  flex-shrink: 0;
  max-width: 92px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--dp-text-3);
  font-size: 11px;
  font-family: var(--dp-mono);
}
.n-icon {
  flex-shrink: 0;
  font-size: 14px;
}
.schema-icon { color: var(--dp-accent); }
.table-icon { color: #7c3aed; }
.col-icon { color: var(--dp-text-3); }
.pk-tag {
  margin-left: 4px;
  flex-shrink: 0;
}
.side-tip {
  margin-top: 6px;
  text-align: center;
}
.degrade-tip {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
}
.pane-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}
.table-list {
  max-height: 200px;
  overflow: auto;
}
.tall-list {
  max-height: calc(100vh - 330px);
}
.assist-result {
  margin-top: 10px;
  padding: 10px;
  background: var(--dp-bg-subtle);
  border: 1px solid var(--dp-border-soft);
  border-radius: 8px;
}
.table-item {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 6px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 12px;
}
.table-item:hover {
  background: var(--dp-accent-soft);
}
.table-item .ellipsis {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.main-col {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.result-card {
  min-height: 280px;
}
.right-tabs :deep(.el-tabs__header) {
  margin-bottom: 10px;
}
.aux-tab-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 230px;
}
.aux-tab-text {
  max-width: 150px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.aux-tab-icon {
  font-size: 13px;
}
.aux-tab-loading {
  font-size: 12px;
}
.ctx-menu {
  position: fixed;
  z-index: 3000;
  min-width: 170px;
  padding: 4px;
  background: var(--dp-surface);
  border: 1px solid var(--dp-border);
  border-radius: 8px;
  box-shadow: var(--dp-shadow-pop);
}
.ctx-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  font-size: 12.5px;
  color: var(--dp-text-2);
  border-radius: 6px;
  cursor: pointer;
}
.ctx-item:hover {
  background: var(--dp-accent-soft);
  color: var(--dp-accent);
}
.ctx-divider {
  height: 1px;
  background: var(--dp-border-soft);
  margin: 4px 2px;
}
</style>
