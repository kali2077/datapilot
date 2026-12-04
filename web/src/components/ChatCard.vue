<template>
  <!-- 表格 + 图表 + SQL -->
  <div v-if="card.type === 'table'">
    <el-table :data="tableRows" size="small" border max-height="340" stripe>
      <el-table-column
        v-for="(c, i) in card.columns || []" :key="i" :label="String(c)" :prop="'c' + i"
        min-width="110" show-overflow-tooltip
      />
    </el-table>
    <div style="display: flex; align-items: center; gap: 8px; margin-top: 6px">
      <span class="muted">{{ (card.rows || []).length }} 行</span>
      <el-tag v-if="card.datasource" size="small" effect="plain" type="info">数据源: {{ card.datasource }}</el-tag>
      <span class="flex-1" />
      <el-button text size="small" icon="Download" @click="exportCsv">导出 CSV</el-button>
    </div>
    <div v-if="card.chart && (card.chart.y || []).length" style="margin-top: 12px">
      <div class="chart-toolbar">
        <el-radio-group v-model="chartType" size="small">
          <el-radio-button value="bar">柱状图</el-radio-button>
          <el-radio-button value="line">折线图</el-radio-button>
          <el-radio-button value="pie">饼图</el-radio-button>
        </el-radio-group>
        <el-button text size="small" icon="Picture" @click="exportPng">导出图片</el-button>
      </div>
      <DataChart ref="chartRef" :card="card" :type="chartType" />
    </div>
    <el-collapse v-if="card.sql" style="margin-top: 10px">
      <el-collapse-item title="查看 SQL" name="sql">
        <pre class="sql-pre">{{ card.sql }}</pre>
      </el-collapse-item>
    </el-collapse>
  </div>

  <!-- 表清单 -->
  <div v-else-if="card.type === 'tables'" class="tables-card">
    <div v-for="(t, i) in card.tables || []" :key="i" class="table-item">
      <el-icon color="var(--dp-accent)"><Grid /></el-icon>
      <span class="mono" style="font-weight: 600">{{ t.table }}</span>
      <span class="muted">{{ t.comment || '' }}</span>
      <el-tag v-if="t.rows !== undefined" size="small" type="info">{{ t.rows }} 行</el-tag>
    </div>
  </div>

  <!-- 表结构 -->
  <div v-else-if="card.type === 'schema'">
    <div class="muted" style="margin-bottom: 8px">
      表 <b class="mono">{{ card.table }}</b>
      <el-tag v-if="card.datasource" size="small" type="info" style="margin-left: 6px">{{ card.datasource }}</el-tag>
    </div>
    <el-table :data="card.columns || []" size="small" border max-height="320">
      <el-table-column prop="name" label="字段" min-width="120">
        <template #default="{ row }"><span class="mono">{{ row.name }}</span></template>
      </el-table-column>
      <el-table-column prop="type" label="类型" width="110">
        <template #default="{ row }"><span class="mono muted">{{ row.type }}</span></template>
      </el-table-column>
      <el-table-column prop="comment" label="注释" min-width="150" show-overflow-tooltip>
        <template #default="{ row }">{{ row.comment || '-' }}</template>
      </el-table-column>
    </el-table>
  </div>

  <!-- 工作流详情 -->
  <div v-else-if="card.type === 'workflow'" class="wf-detail-card">
    <div class="wf-detail-head">
      <span class="mono" style="font-weight: 600">{{ card.workflow?.name }}</span>
      <el-tag size="small" :type="card.workflow?.enabled ? 'success' : 'info'">
        {{ card.workflow?.enabled ? '启用' : '暂停' }}
      </el-tag>
      <el-tag size="small" effect="plain" type="info">{{ card.workflow?.job_type }}</el-tag>
      <span class="muted">#{{ card.workflow?.id }}</span>
    </div>
    <div class="muted wf-detail-meta">
      调度 {{ card.workflow?.schedule_cron || '手动' }}
      · {{ card.workflow?.node_count || 0 }} 节点
      · 上游 {{ (card.workflow?.depends_on || []).join('、') || '无' }}
    </div>
    <WorkflowNodeList :nodes="card.workflow?.nodes || []" />
  </div>

  <!-- 通用资源列表 -->
  <div v-else-if="card.type === 'list'" class="list-card">
    <div class="muted" style="margin-bottom: 6px">{{ card.title || '列表' }}</div>
    <div v-for="(item, i) in card.items || []" :key="i" class="list-item">
      <div class="list-item-main">
        <span style="font-weight: 600">{{ item.title }}</span>
        <el-tag v-for="(t, j) in item.tags || []" :key="j" size="small" effect="plain" :type="t.type">
          {{ t.text }}
        </el-tag>
      </div>
      <div v-if="item.desc" class="muted list-item-desc">{{ item.desc }}</div>
    </div>
  </div>

  <!-- 确认执行 -->
  <div v-else-if="card.type === 'confirm'" class="confirm-card">
    <div class="cc-head">
      <el-icon><InfoFilled /></el-icon>
      <span>{{ card.title || '请确认以下操作' }}</span>
    </div>
    <el-descriptions v-if="displayPairs.length" :column="1" size="small" border>
      <el-descriptions-item v-for="p in displayPairs" :key="p.k" :label="p.k">{{ p.v }}</el-descriptions-item>
    </el-descriptions>

    <template v-if="(card.changes || []).length">
      <div class="cc-sub">变更内容</div>
      <ul class="cc-changes">
        <li v-for="(c, i) in card.changes" :key="i">{{ c }}</li>
      </ul>
    </template>

    <template v-if="(card.nodes || []).length">
      <div class="cc-sub">节点（{{ card.nodes.length }}）</div>
      <WorkflowNodeList :nodes="card.nodes" />
    </template>

    <template v-if="card.trial">
      <div class="cc-sub">试跑统计（100 行）</div>
      <el-descriptions :column="4" size="small" border>
        <el-descriptions-item label="读取">{{ card.trial.stats?.read_rows ?? '-' }}</el-descriptions-item>
        <el-descriptions-item label="写入">{{ card.trial.stats?.written_rows ?? '-' }}</el-descriptions-item>
        <el-descriptions-item label="耗时">{{ card.trial.stats?.duration_ms ?? '-' }} ms</el-descriptions-item>
        <el-descriptions-item label="建表">{{ card.trial.stats?.auto_created ? '自动' : '已存在' }}</el-descriptions-item>
      </el-descriptions>
      <div v-if="(card.trial.rows || []).length" class="cc-sub">样例数据（前 5 行）</div>
      <el-table v-if="(card.trial.rows || []).length" :data="trialPreview" size="small" border max-height="180">
        <el-table-column
          v-for="(c, i) in card.trial.columns || []" :key="i" :label="String(c)" :prop="'c' + i"
          min-width="110" show-overflow-tooltip
        />
      </el-table>
    </template>

    <template v-if="(card.issues || []).length">
      <div class="cc-sub">校验问题</div>
      <el-alert
        v-for="(is, i) in card.issues" :key="i" :closable="false" show-icon style="margin-bottom: 6px"
        :type="is.level === 'error' ? 'error' : is.level === 'warning' ? 'warning' : 'info'"
        :title="is.message"
      />
    </template>
    <template v-if="card.ddl">
      <div class="cc-sub">建表 DDL</div>
      <pre class="sql-pre">{{ card.ddl }}</pre>
    </template>
    <template v-if="card.sql">
      <div class="cc-sub">SQL</div>
      <pre class="sql-pre">{{ card.sql }}</pre>
    </template>
    <template v-if="card.plan && card.plan.length">
      <div class="cc-sub">执行计划</div>
      <pre class="sql-pre">{{ card.plan.join('\n') }}</pre>
    </template>

    <div v-if="pending" class="cc-actions">
      <el-button type="primary" icon="CircleCheck" :loading="acting" @click="$emit('confirm')">确认执行</el-button>
      <el-button icon="CircleClose" :disabled="acting" @click="$emit('cancel')">取消</el-button>
    </div>
    <div v-else style="margin-top: 12px">
      <el-tag v-if="confirmStatus === 'confirmed'" type="success" effect="dark" size="small">已确认执行</el-tag>
      <el-tag v-else-if="confirmStatus === 'expired'" type="info" size="small">已取消 / 已过期</el-tag>
    </div>
  </div>

  <!-- 校验问题列表 -->
  <div v-else-if="card.type === 'issues'">
    <el-alert
      v-for="(is, i) in card.issues || []" :key="i" :closable="false" show-icon style="margin-bottom: 6px"
      :type="is.level === 'error' ? 'error' : is.level === 'warning' ? 'warning' : 'info'"
      :title="is.message"
    />
  </div>

  <!-- 链接 -->
  <div v-else-if="card.type === 'job_link'">
    <el-button type="primary" plain icon="SetUp" @click="$router.push('/workflows')">
      前往工作流{{ card.workflow_id ? ` #${card.workflow_id}` : '' }}
    </el-button>
  </div>
  <div v-else-if="card.type === 'instance_link'">
    <el-button type="primary" plain icon="Monitor" @click="$router.push('/ops')">
      查看运行实例{{ card.instance_id ? ` #${card.instance_id}` : '' }}
    </el-button>
  </div>
  <div v-else-if="card.type === 'api_link'">
    <el-button type="primary" plain icon="Link" @click="$router.push('/apis')">
      查看 API{{ card.code ? ` ${card.code}` : '' }}
    </el-button>
  </div>

  <!-- 纯文本卡片：内容已在气泡中，不额外渲染 -->
  <div v-else-if="card.type === 'text'" />

  <!-- 未知/兜底 -->
  <div v-else-if="card && Object.keys(card).length">
    <pre class="sql-pre">{{ JSON.stringify(card, null, 2) }}</pre>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import DataChart from './DataChart.vue'
import WorkflowNodeList from './WorkflowNodeList.vue'

const props = defineProps({
  msg: { type: Object, required: true },
})
defineEmits(['confirm', 'cancel'])

const card = computed(() => props.msg.card || {})

// 图型切换：默认跟随后端推断（_chart_hint 目前产 bar）；导出内容即卡片内已脱敏/已截断的数据
const chartType = ref('bar')
const chartRef = ref(null)

function exportCsv() {
  const cols = card.value.columns || []
  const rows = card.value.rows || []
  const esc = (v) => {
    const s = v === null || v === undefined ? '' : String(v)
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
  }
  const csv = [cols.map(esc).join(','), ...rows.map((r) => (r || []).map(esc).join(','))].join('\n')
  downloadBlob(new Blob(['\ufeff' + csv], { type: 'text/csv;charset=utf-8' }),
    `${safeName(card.value.datasource)}_result.csv`)
  ElMessage.success('已导出 CSV')
}

function exportPng() {
  const url = chartRef.value?.getDataURL()
  if (!url) {
    ElMessage.warning('图表尚未渲染')
    return
  }
  fetch(url).then((r) => r.blob()).then((b) => {
    downloadBlob(b, `${safeName(card.value.datasource)}_chart.png`)
    ElMessage.success('已导出图片')
  })
}

// 文件名清洗：数据源名可能含 / 空格等非法字符
function safeName(s) {
  return String(s || 'query').replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 40) || 'query'
}

function downloadBlob(blob, name) {
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = name
  a.click()
  setTimeout(() => URL.revokeObjectURL(a.href), 3000)
}

const tableRows = computed(() =>
  (card.value.rows || []).map((r) => Object.fromEntries((r || []).map((v, i) => [`c${i}`, v])))
)

const trialPreview = computed(() =>
  ((card.value.trial?.rows || []).slice(0, 5)).map((r) => Object.fromEntries((r || []).map((v, i) => [`c${i}`, v])))
)

const displayPairs = computed(() =>
  Object.entries(card.value.display || {}).map(([k, v]) => ({ k, v: String(v) }))
)

const pending = computed(() => props.msg.confirm_status === 'pending' && !!props.msg.confirm_token)
const confirmStatus = computed(() => props.msg.confirm_status)
const acting = computed(() => !!props.msg._acting)
</script>

<style scoped>
.flex-1 {
  flex: 1;
}
.chart-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.tables-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.table-item {
  display: flex;
  align-items: center;
  gap: 8px;
  border: 1px solid var(--dp-border);
  border-radius: 6px;
  padding: 7px 10px;
  background: var(--dp-bg-subtle);
}
.cc-changes {
  margin: 4px 0 10px;
  padding-left: 18px;
  font-size: 13px;
}
.cc-changes li {
  margin: 3px 0;
}
.wf-detail-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.wf-detail-meta {
  font-size: 12px;
  margin-top: 4px;
}
.list-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.list-item {
  border: 1px solid var(--dp-border);
  border-radius: 6px;
  padding: 7px 10px;
  background: var(--dp-bg-subtle);
}
.list-item-main {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.list-item-desc {
  font-size: 12px;
  margin-top: 3px;
}
</style>
