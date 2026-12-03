<template>
  <div v-loading="tab.status === 'running'" class="result-panel">
    <!-- 数据源已删除：仅保留 SQL 定义 -->
    <template v-if="tab.stale">
      <el-alert
        type="warning" :closable="false" show-icon
        title="原数据源已删除，该结果无法重新执行（SQL 仍可载入编辑器）"
      />
      <div class="panel-actions">
        <el-button size="small" :icon="EditPen" @click="emit('use-sql')">载入编辑器</el-button>
        <el-button size="small" :icon="DocumentCopy" @click="emit('copy-sql')">复制 SQL</el-button>
      </div>
      <el-collapse v-if="tab.sql" class="sql-collapse">
        <el-collapse-item title="查询 SQL" name="sql">
          <pre class="sql-pre">{{ tab.sql }}</pre>
        </el-collapse-item>
      </el-collapse>
    </template>

    <!-- 尚无结果：恢复占位 / 执行中 / 失败重试 -->
    <template v-else-if="!tab.result">
      <el-alert
        v-if="tab.status === 'error'" type="error" :closable="false" show-icon
        :title="tab.error || '查询执行失败'"
      />
      <el-empty
        v-else-if="tab.status === 'idle'" :image-size="70"
        description="该结果未持久化，点击「重新执行」恢复数据"
      >
        <el-button type="primary" :icon="VideoPlay" @click="emit('rerun')">重新执行</el-button>
        <el-button :icon="EditPen" @click="emit('use-sql')">载入编辑器</el-button>
      </el-empty>
      <el-empty v-else :image-size="70" description="正在执行查询…" />
      <div v-if="tab.status === 'error'" class="panel-actions">
        <el-button type="primary" :icon="RefreshRight" @click="emit('rerun')">重试</el-button>
        <el-button :icon="EditPen" @click="emit('use-sql')">载入编辑器</el-button>
        <el-button :icon="DocumentCopy" @click="emit('copy-sql')">复制 SQL</el-button>
      </div>
      <el-collapse v-if="tab.sql" class="sql-collapse">
        <el-collapse-item title="查询 SQL" name="sql">
          <pre class="sql-pre">{{ tab.sql }}</pre>
        </el-collapse-item>
      </el-collapse>
    </template>

    <!-- 有结果 -->
    <template v-else>
      <div class="toolbar result-toolbar">
        <span class="status-cell"><span class="dp-dot ok" />成功</span>
        <span class="muted">{{ tab.result.row_count }} 行 · {{ tab.result.cost_ms }} ms</span>
        <el-tag v-if="tab.result.truncated" type="warning" size="small">已达上限，结果截断</el-tag>
        <span class="muted tiny">数据源: {{ tab.dsName || tab.result.datasource }}</span>
        <div class="spacer" />
        <el-button size="small" :icon="RefreshRight" @click="emit('rerun')">重新执行</el-button>
        <el-button size="small" :icon="EditPen" @click="emit('use-sql')">载入编辑器</el-button>
        <el-button size="small" :icon="DocumentCopy" @click="emit('copy-sql')">复制 SQL</el-button>
        <el-button size="small" :icon="Download" :disabled="!tab.result.rows.length"
                   @click="emit('export-csv')">导出 CSV</el-button>
      </div>

      <el-collapse v-if="tab.result.sql || tab.sql" class="sql-collapse">
        <el-collapse-item title="实际执行的 SQL" name="sql">
          <pre class="sql-pre">{{ tab.result.sql || tab.sql }}</pre>
        </el-collapse-item>
      </el-collapse>

      <el-table :data="pagedRows" stripe highlight-current-row max-height="480" size="small">
        <el-table-column
          v-for="(c, i) in tab.result.columns" :key="c" :prop="String(i)" :label="c"
          min-width="120" show-overflow-tooltip
        >
          <template #default="{ row }">{{ row[i] === null ? 'NULL' : row[i] }}</template>
        </el-table-column>
        <template #empty><el-empty description="查询结果为空" /></template>
      </el-table>
      <div v-if="tab.result.rows.length > pageSize" class="pager">
        <el-pagination
          :current-page="tab.page" :page-size="pageSize" :total="tab.result.rows.length"
          layout="total, prev, pager, next" background
          @current-change="(n) => emit('update:page', n)"
        />
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import {
  VideoPlay, EditPen, DocumentCopy, Download, RefreshRight,
} from '@element-plus/icons-vue'

const props = defineProps({
  tab: { type: Object, required: true },
  pageSize: { type: Number, default: 100 },
})
const emit = defineEmits(['rerun', 'use-sql', 'copy-sql', 'export-csv', 'update:page'])

const pagedRows = computed(() => {
  const r = props.tab.result
  if (!r) return []
  const page = Math.max(1, props.tab.page || 1)
  const start = (page - 1) * props.pageSize
  return r.rows.slice(start, start + props.pageSize)
})
</script>

<style scoped>
.result-panel {
  min-height: 220px;
}
.result-toolbar {
  flex-wrap: wrap;
  gap: 6px;
}
.status-cell {
  display: inline-flex;
  align-items: center;
  font-size: 12.5px;
  color: var(--dp-text-2);
}
.sql-collapse {
  margin-bottom: 8px;
}
.panel-actions {
  display: flex;
  gap: 8px;
  margin-top: 10px;
  justify-content: center;
}
.pager {
  display: flex;
  justify-content: flex-end;
  margin-top: 10px;
}
</style>
