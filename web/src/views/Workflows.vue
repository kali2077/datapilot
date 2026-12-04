<template>
  <div>
    <div class="page-card">
      <div class="toolbar">
        <h3 class="page-title" style="margin: 0"><el-icon><SetUp /></el-icon>工作流开发</h3>
        <div class="spacer" />
        <el-button icon="Refresh" circle @click="load" />
        <el-button icon="ChatDotRound" @click="openAi('帮我创建一个 ETL 任务，例如：基于 ods_orders 做 dwd 订单明细，剔除测试账号，每天凌晨3点跑')">AI 建 ETL</el-button>
        <el-button type="primary" icon="Plus" @click="openCreate">新建工作流</el-button>
      </div>

      <el-table v-loading="loading" :data="list" stripe>
        <el-table-column prop="name" label="名称" min-width="180">
          <template #default="{ row }"><span style="font-weight: 600">{{ row.name }}</span></template>
        </el-table-column>
        <el-table-column label="类型" width="90">
          <template #default="{ row }">
            <el-tag :type="row.job_type === 'sync' ? 'primary' : 'warning'" size="small">{{ row.job_type }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="schedule_cron" label="Cron" width="130" class-name="mono">
          <template #default="{ row }">{{ row.schedule_cron || '手动' }}</template>
        </el-table-column>
        <el-table-column label="启用" width="90">
          <template #default="{ row }">
            <el-switch :model-value="row.enabled" @change="(v) => toggleEnabled(row, v)" />
          </template>
        </el-table-column>
        <el-table-column label="依赖" min-width="140">
          <template #default="{ row }">{{ depNames(row.depends_on) }}</template>
        </el-table-column>
        <el-table-column prop="next_fire" label="下次执行" width="170">
          <template #default="{ row }">
            <span :class="{ muted: true }">{{ row.next_fire || '未启用' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="330" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openDetail(row)">详情</el-button>
            <el-button link type="success" @click="trigger(row)">立即触发</el-button>
            <el-button link type="primary" @click="$router.push(`/ops?workflow_id=${row.id}`)">实例</el-button>
            <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
            <el-button link type="danger" @click="removeWf(row)">删除</el-button>
          </template>
        </el-table-column>
        <template #empty><el-empty description="暂无工作流" /></template>
      </el-table>
    </div>

    <!-- 新建/编辑 -->
    <el-dialog
      v-model="dlg.visible" :title="dlg.isEdit ? '编辑工作流' : '新建工作流'"
      width="min(1180px, 94vw)" top="4vh"
      :fullscreen="dlg.fullscreen"
      destroy-on-close :close-on-click-modal="false" :close-on-press-escape="false"
      :before-close="requestClose"
    >
      <el-form :model="form" label-width="90px">
        <el-row :gutter="14">
          <el-col :span="8">
            <el-form-item label="名称" required><el-input v-model="form.name" /></el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="Cron">
              <el-input v-model="form.schedule_cron" class="mono" placeholder="0 2 * * *（空=手动）" />
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="依赖">
              <el-select v-model="form.depends_on" multiple clearable placeholder="依赖的工作流" style="width: 100%">
                <el-option v-for="w in list.filter((x) => x.id !== dlg.id)" :key="w.id" :label="w.name" :value="w.id" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="描述">
          <el-input v-model="form.description" placeholder="工作流说明（可选）" />
        </el-form-item>
        <el-form-item v-if="!dlg.isEdit" label="启用">
          <el-switch v-model="form.enabled" />
        </el-form-item>

        <el-divider content-position="left">
          节点编排（拖动节点调整布局，拖底部端口连线；坐标随工作流保存）
        </el-divider>

        <WorkflowDesigner
          ref="designerRef" v-model:nodes="form.nodes"
          :ds-list="dsList" :integ-jobs="integJobs" :fullscreen="dlg.fullscreen"
          @toggle-fullscreen="dlg.fullscreen = !dlg.fullscreen"
        />
      </el-form>
      <template #footer>
        <div class="wf-dialog-footer">
          <span v-if="nodeErrors.length" class="wf-save-hint">
            <el-icon><WarningFilled /></el-icon>
            {{ nodeErrors[0].message }}（共 {{ nodeErrors.length }} 项结构问题）
          </span>
          <div class="spacer" />
          <el-button @click="requestClose(() => { dlg.visible = false })">取消</el-button>
          <el-button
            type="primary" :loading="saving"
            :title="nodeErrors.length ? '请先修复节点结构问题' : ''"
            @click="save"
          >{{ dlg.isEdit ? '保存' : '创建' }}</el-button>
        </div>
      </template>
    </el-dialog>

    <!-- 详情抽屉 -->
    <el-drawer
      v-model="detailDlg.visible" :title="`工作流：${detailDlg.info?.name || ''}`" size="640px"
      @closed="detailSelected = null"
    >
      <template v-if="detailDlg.info">
        <el-descriptions :column="2" size="small" border style="margin-bottom: 16px">
          <el-descriptions-item label="类型">{{ detailDlg.info.job_type }}</el-descriptions-item>
          <el-descriptions-item label="Cron">{{ detailDlg.info.schedule_cron || '手动' }}</el-descriptions-item>
          <el-descriptions-item label="启用">
            <el-tag :type="detailDlg.info.enabled ? 'success' : 'info'" size="small">{{ detailDlg.info.enabled ? '是' : '否' }}</el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="下次执行">{{ detailDlg.info.next_fire || '-' }}</el-descriptions-item>
          <el-descriptions-item label="依赖" :span="2">{{ depNames(detailDlg.info.depends_on) || '无' }}</el-descriptions-item>
          <el-descriptions-item label="描述" :span="2">{{ detailDlg.info.description || '-' }}</el-descriptions-item>
        </el-descriptions>

        <h4 style="margin: 4px 0 8px">节点依赖图</h4>
        <WorkflowDag
          :nodes="detailDlg.info.nodes || []" :selected="detailSelected" :height="300"
          empty-text="该工作流暂无节点" @select="onDetailSelect"
          style="margin-bottom: 16px"
        />

        <h4 style="margin: 4px 0 8px">节点列表（{{ detailDlg.info.nodes?.length || 0 }}）</h4>
        <el-table
          :data="detailDlg.info.nodes || []" size="small" border
          :row-class-name="detailRowClass" @row-click="onDetailRowClick"
        >
          <el-table-column type="expand">
            <template #default="{ row }">
              <div style="padding: 10px 14px">
                <pre v-if="row.config?.sql" class="sql-pre">{{ row.config.sql }}</pre>
                <pre v-else-if="row.config?.script" class="sql-pre">{{ row.config.script }}</pre>
                <div v-else class="muted">该节点无可展示脚本（DataX 节点请在数据集成页查看同步配置）</div>
              </div>
            </template>
          </el-table-column>
          <el-table-column prop="name" label="节点" min-width="130" />
          <el-table-column label="类型" width="80">
            <template #default="{ row }"><el-tag size="small" effect="plain">{{ row.node_type }}</el-tag></template>
          </el-table-column>
          <el-table-column label="配置摘要" min-width="180" show-overflow-tooltip>
            <template #default="{ row }">{{ configSummary(row) }}</template>
          </el-table-column>
          <el-table-column label="上游" min-width="120">
            <template #default="{ row }">{{ upstreamNames(row) || '-' }}</template>
          </el-table-column>
        </el-table>

        <div style="margin-top: 18px; display: flex; gap: 10px">
          <el-button type="success" icon="VideoPlay" @click="trigger(detailDlg.info)">立即触发</el-button>
          <el-button icon="List" @click="$router.push(`/ops?workflow_id=${detailDlg.info.id}`); detailDlg.visible = false">查看实例</el-button>
        </div>
      </template>
      <div v-else v-loading="true" style="height: 300px" />
    </el-drawer>

    <!-- SQL 校验问题（创建返回 problems） -->
    <el-dialog v-model="problemsDlg.visible" :title="problemsDlg.title" width="520px">
      <el-alert
        v-for="(p, i) in problemsDlg.list" :key="i" :title="p" type="warning" show-icon :closable="false"
        style="margin-bottom: 8px"
      />
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import http, { errMsg } from '../api'
import { openAi } from '../ai'
import WorkflowDag from '../components/WorkflowDag.vue'
import WorkflowDesigner from '../components/WorkflowDesigner.vue'
import {
  addEditorNode, buildNodePayloads, editorSignature, mergeEditorPositions,
  toEditorNodes, validateEditor,
} from '../utils/workflowEditor'

const list = ref([])
const dsList = ref([])
const integJobs = ref([])
const loading = ref(false)
const saving = ref(false)

const dlg = reactive({ visible: false, isEdit: false, id: null, fullscreen: false })
const form = reactive({
  name: '', description: '', schedule_cron: '', depends_on: [], enabled: true, nodes: [],
})
const designerRef = ref(null)
const nodeErrors = computed(() => validateEditor(form.nodes).errors)

const detailDlg = reactive({ visible: false, info: null })
const detailSelected = ref(null)
const problemsDlg = reactive({ visible: false, title: '', list: [] })

function onDetailSelect(node) {
  detailSelected.value = node ? node.id : null
}

function onDetailRowClick(row) {
  detailSelected.value = detailSelected.value !== null && String(detailSelected.value) === String(row.id)
    ? null : row.id
}

function detailRowClass({ row }) {
  return detailSelected.value !== null && String(detailSelected.value) === String(row.id)
    ? 'dag-row-active' : ''
}

// 编辑弹窗脏数据基线：打开时记录，关闭前对比
const dlgBaseline = ref('')

function signatureOf(state) {
  return JSON.stringify({
    name: state.name,
    description: state.description,
    schedule_cron: state.schedule_cron,
    depends_on: state.depends_on,
    enabled: state.enabled,
    nodes: editorSignature(state.nodes),
  })
}

function formSignature() {
  return signatureOf(form)
}

function snapshotForm() {
  dlgBaseline.value = formSignature()
}

async function requestClose(done) {
  if (saving.value) return
  if (formSignature() !== dlgBaseline.value) {
    try {
      await ElMessageBox.confirm('有未保存的修改，确定关闭？', '提示', { type: 'warning' })
    } catch {
      return
    }
  }
  done()
}

function depNames(ids) {
  if (!ids || !ids.length) return '无'
  return ids.map((id) => list.value.find((w) => w.id === id)?.name || `#${id}`).join('、')
}

async function load() {
  loading.value = true
  try {
    list.value = await http.get('/api/sched/workflows')
  } catch { /* ignore */ } finally {
    loading.value = false
  }
}

async function loadRefs() {
  try {
    dsList.value = await http.get('/api/datasources')
  } catch { /* ignore */ }
  try {
    integJobs.value = await http.get('/api/integ/jobs')
  } catch { /* ignore */ }
}

function openCreate() {
  editReq += 1
  dlg.isEdit = false
  dlg.id = null
  dlg.fullscreen = false
  const seed = addEditorNode([], 'sql')
  Object.assign(form, {
    name: '', description: '', schedule_cron: '', depends_on: [], enabled: true,
    nodes: mergeEditorPositions(seed.nodes),
  })
  snapshotForm()
  dlg.visible = true
}

let editReq = 0
async function openEdit(row) {
  const req = ++editReq
  dlg.isEdit = true
  dlg.id = row.id
  dlg.fullscreen = false
  Object.assign(form, {
    name: row.name,
    description: row.description || '',
    schedule_cron: row.schedule_cron || '',
    depends_on: [...(row.depends_on || [])],
    enabled: !!row.enabled,
    nodes: [],
  })
  snapshotForm()
  dlg.visible = true
  // 加载已保存节点：后端 upstream（id / 历史名字）→ 编辑器稳定 key；
  // 缺失坐标用自动布局补齐，有坐标的沿用（团队共享布局）
  try {
    const detail = await http.get(`/api/sched/workflows/${row.id}`)
    // 异步期间用户已关闭弹窗、关闭后重开同一工作流或切换到别的编辑目标，丢弃过期响应
    if (req !== editReq || dlg.id !== row.id || !dlg.visible) return
    const converted = toEditorNodes(detail.nodes || [])
    form.nodes = mergeEditorPositions(converted.nodes)
    if (converted.unknownUpstreams.length) {
      ElMessage.warning(
        `${converted.unknownUpstreams.length} 条上游引用无法解析（上游节点可能已删除），已在编辑器中忽略`,
      )
    }
    // 脏基线取「row 元数据 + 刚加载的节点」：加载期间用户若已在名称/描述里
    // 输入，直接 snapshotForm() 会把这些输入并入基线，关闭时就不会提示未保存
    dlgBaseline.value = signatureOf({
      name: row.name,
      description: row.description || '',
      schedule_cron: row.schedule_cron || '',
      depends_on: [...(row.depends_on || [])],
      enabled: !!row.enabled,
      nodes: form.nodes,
    })
  } catch {
    // 加载失败保留空节点列表（此时结构校验会阻止保存，避免覆盖已有节点）
    if (req === editReq && dlg.id === row.id && dlg.visible) {
      ElMessage.error('节点加载失败，请关闭弹窗后重试')
    }
  }
}

function buildWfPayload() {
  return {
    name: form.name.trim(),
    description: form.description,
    schedule_cron: form.schedule_cron.trim(),
    depends_on: form.depends_on,
    enabled: form.enabled,
    nodes: buildNodePayloads(form.nodes),
  }
}

async function save() {
  if (!form.name.trim()) {
    ElMessage.warning('请填写工作流名称')
    return
  }
  // 结构问题（空名/重名/循环/悬空）阻止保存，定位到第一个问题节点
  if (nodeErrors.value.length) {
    ElMessage.warning(`请先修复节点结构问题：${nodeErrors.value[0].message}`)
    designerRef.value?.focusFirstError()
    return
  }
  const payload = buildWfPayload()
  saving.value = true
  try {
    const res = dlg.isEdit
      ? await http.put(`/api/sched/workflows/${dlg.id}`, payload)
      : await http.post('/api/sched/workflows', payload)
    snapshotForm()
    dlg.visible = false
    if (res.problems && res.problems.length) {
      problemsDlg.title = dlg.isEdit
        ? '工作流已保存，但存在以下校验问题'
        : '工作流已创建，但存在以下校验问题'
      problemsDlg.list = res.problems
      problemsDlg.visible = true
    } else {
      ElMessage.success(dlg.isEdit ? '工作流已保存' : '工作流已创建')
    }
    load()
  } catch (e) {
    ElMessage.error(errMsg(e))
  } finally {
    saving.value = false
  }
}

async function toggleEnabled(row, v) {
  try {
    await http.put(`/api/sched/workflows/${row.id}`, { enabled: v })
    row.enabled = v
    ElMessage.success(v ? '已启用调度' : '已暂停调度')
  } catch (e) {
    ElMessage.error(errMsg(e))
  }
}

async function removeWf(row) {
  let force = false
  try {
    await ElMessageBox.confirm(
      `删除工作流「${row.name}」？${row.enabled ? '工作流启用中，' : ''}连同节点与血缘一并删除（已有实例需强制删除）。`,
      '删除确认', { type: 'warning', confirmButtonText: '删除' })
    if (row.enabled) force = true
  } catch { return }
  try {
    await http.delete(`/api/sched/workflows/${row.id}`, { params: force ? { force: 'true' } : {} })
    ElMessage.success('已删除')
    load()
  } catch (e) {
    // 启用中/有实例 → 后端 400 提示，此处自动带 force 重试一次
    if (row.enabled || /实例/.test(errMsg(e))) {
      try {
        await http.delete(`/api/sched/workflows/${row.id}`, { params: { force: 'true' } })
        ElMessage.success('已强制删除')
        load()
        return
      } catch (e2) {
        ElMessage.error(errMsg(e2))
        return
      }
    }
    ElMessage.error(errMsg(e))
  }
}

let detailReq = 0
async function openDetail(row) {
  const req = ++detailReq
  detailDlg.info = null
  detailSelected.value = null
  detailDlg.visible = true
  try {
    const info = await http.get(`/api/sched/workflows/${row.id}`)
    // 快速连续打开不同工作流时，丢弃过期响应
    if (req === detailReq && detailDlg.visible) detailDlg.info = info
  } catch { /* ignore */ }
}

function configSummary(node) {
  const c = node.config || {}
  if (node.node_type === 'sql') {
    return `数据源 #${c.datasource_id || '-'} → ${c.target_table || '-'} ｜ ${(c.sql || '').slice(0, 60)}`
  }
  if (node.node_type === 'python') return `script: ${(c.script || '').slice(0, 60) || '(空)'}`
  return `同步任务 #${c.sync_job_id || '-'}`
}

function upstreamNames(node) {
  if (!node.upstream || !node.upstream.length) return ''
  const nodes = detailDlg.info?.nodes || []
  return node.upstream
    .map((u) => nodes.find((n) => n.id === u || n.key === u)?.name || (typeof u === 'string' ? u : `#${u}`))
    .join('、')
}

async function trigger(row) {
  try {
    await ElMessageBox.confirm(`立即触发工作流「${row.name}」？`, '触发确认', { type: 'info' })
  } catch { return }
  try {
    const res = await http.post(`/api/sched/workflows/${row.id}/trigger`)
    ElMessage.success(`已触发，实例 #${res.instance_id}（${res.status}）`)
  } catch (e) {
    ElMessage.error(errMsg(e))
  }
}

onMounted(() => {
  load()
  loadRefs()
})
</script>

<style scoped>
:deep(.el-table__row.dag-row-active > td) {
  background: var(--dp-accent-soft) !important;
}
.wf-dialog-footer {
  display: flex;
  align-items: center;
  gap: 10px;
}
.wf-save-hint {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--dp-danger);
  font-size: 12px;
}
</style>
