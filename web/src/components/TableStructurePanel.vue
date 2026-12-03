<template>
  <div v-loading="tab.detailLoading" class="structure-panel">
    <template v-if="tab.detail">
      <div class="struct-head">
        <div class="struct-title">
          <span class="mono struct-name">{{ qualified }}</span>
          <el-tag size="small" effect="plain" :type="tab.detail.type === 'view' ? 'success' : 'info'">
            {{ tab.detail.type === 'view' ? '视图' : '表' }}
          </el-tag>
          <el-tag size="small" effect="plain" :type="tab.detail.source === 'live' ? 'success' : 'warning'">
            {{ tab.detail.source === 'live' ? '实时结构' : '元数据' }}
          </el-tag>
          <span v-if="tab.detail.row_count >= 0" class="muted tiny">{{ tab.detail.row_count }} 行</span>
          <span v-if="tab.dsName" class="muted tiny">{{ tab.dsName }}</span>
          <span v-if="tab.detail.comment" class="muted ellipsis">{{ tab.detail.comment }}</span>
        </div>
        <div class="spacer" />
        <el-button size="small" :icon="Refresh" @click="emit('refresh')">刷新</el-button>
        <el-button size="small" :icon="Document" @click="emit('insert-select')">生成 SELECT</el-button>
        <el-button size="small" type="primary" :icon="VideoPlay" @click="emit('preview')">查前 100 行</el-button>
      </div>

      <div v-if="tab.error || tab.detail.error" class="degrade-tip">
        <el-tag size="small" type="warning" effect="plain">
          {{ tab.error ? '刷新失败' : '实时结构读取失败' }}
        </el-tag>
        <span class="muted tiny" :title="tab.error || tab.detail.error">{{ tab.error || tab.detail.error }}</span>
      </div>

      <el-table
        :data="tab.detail.columns" size="small" stripe max-height="320" class="struct-table"
        @row-dblclick="(row) => emit('insert-column', row.name)"
      >
        <el-table-column prop="name" label="字段" min-width="160" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="mono col-name">{{ row.name }}</span>
            <el-tag v-if="row.is_pk" class="pk-tag" size="small" type="warning" effect="plain">PK</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="type" label="类型" min-width="140" show-overflow-tooltip />
        <el-table-column label="可空" width="70">
          <template #default="{ row }">
            {{ row.nullable === null || row.nullable === undefined ? '-' : (row.nullable ? '是' : '否') }}
          </template>
        </el-table-column>
        <el-table-column label="默认值" min-width="110" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="mono tiny">{{ row.default === null || row.default === undefined ? '-' : row.default }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="comment" label="注释" min-width="180" show-overflow-tooltip />
        <template #empty><el-empty description="未读取到字段信息" /></template>
      </el-table>
      <div class="struct-hint muted tiny">双击字段名可插入编辑器</div>

      <el-collapse
        v-if="tab.detail.indexes.length || tab.detail.foreign_keys.length || tab.detail.ddl"
        class="struct-collapse"
      >
        <el-collapse-item
          v-if="tab.detail.indexes.length || tab.detail.foreign_keys.length"
          :title="`索引 / 外键（${tab.detail.indexes.length + tab.detail.foreign_keys.length}）`"
          name="idx"
        >
          <div v-if="tab.detail.indexes.length" class="sub-title">索引</div>
          <el-table v-if="tab.detail.indexes.length" :data="tab.detail.indexes" size="small" stripe>
            <el-table-column prop="name" label="名称" min-width="160" show-overflow-tooltip />
            <el-table-column label="字段" min-width="180">
              <template #default="{ row }"><span class="mono tiny">{{ (row.columns || []).join(', ') }}</span></template>
            </el-table-column>
            <el-table-column label="唯一" width="70">
              <template #default="{ row }">{{ row.unique ? '是' : '否' }}</template>
            </el-table-column>
          </el-table>
          <div v-if="tab.detail.foreign_keys.length" class="sub-title">外键</div>
          <el-table v-if="tab.detail.foreign_keys.length" :data="tab.detail.foreign_keys" size="small" stripe>
            <el-table-column prop="name" label="名称" min-width="140" show-overflow-tooltip />
            <el-table-column label="字段" min-width="120">
              <template #default="{ row }"><span class="mono tiny">{{ (row.columns || []).join(', ') }}</span></template>
            </el-table-column>
            <el-table-column label="引用" min-width="180">
              <template #default="{ row }">
                <span class="mono tiny">{{ row.referred_table }}({{ (row.referred_columns || []).join(', ') }})</span>
              </template>
            </el-table-column>
          </el-table>
        </el-collapse-item>
        <el-collapse-item v-if="tab.detail.ddl" name="ddl">
          <template #title>
            <span>DDL</span>
            <el-tag v-if="tab.detail.ddl_source === 'generated'" size="small" effect="plain" type="info" style="margin-left: 8px">
              由结构生成
            </el-tag>
          </template>
          <div class="ddl-actions">
            <el-button size="small" :icon="DocumentCopy" @click="emit('copy-text', tab.detail.ddl)">复制</el-button>
            <el-button size="small" :icon="EditPen" @click="emit('use-ddl', tab.detail.ddl)">插入编辑器</el-button>
          </div>
          <pre class="sql-pre ddl-pre">{{ tab.detail.ddl }}</pre>
        </el-collapse-item>
      </el-collapse>
    </template>

    <template v-else-if="tab.error">
      <el-alert type="error" :closable="false" show-icon :title="tab.error" />
      <div class="panel-actions">
        <el-button size="small" :icon="Refresh" @click="emit('refresh')">重试</el-button>
        <el-button size="small" :icon="DocumentCopy" @click="emit('copy-text', tab.qualified || tab.table)">复制表名</el-button>
      </div>
    </template>

    <el-empty v-else :image-size="70" description="点击刷新读取表结构">
      <el-button :icon="Refresh" @click="emit('refresh')">刷新</el-button>
    </el-empty>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import {
  Refresh, Document, VideoPlay, DocumentCopy, EditPen,
} from '@element-plus/icons-vue'

const props = defineProps({
  tab: { type: Object, required: true },
})
const emit = defineEmits([
  'refresh', 'insert-select', 'preview', 'insert-column', 'copy-text', 'use-ddl',
])

const qualified = computed(() => {
  const d = props.tab.detail
  if (d?.qualified) return d.qualified
  if (props.tab.qualified) return props.tab.qualified
  return props.tab.schema ? `${props.tab.schema}.${props.tab.table}` : (props.tab.table || '')
})
</script>

<style scoped>
.structure-panel {
  min-height: 220px;
}
.struct-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.struct-title {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  max-width: 70%;
}
.struct-name {
  font-weight: 600;
  font-size: 13px;
  color: var(--dp-text-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.struct-title .ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.struct-hint {
  margin-top: 6px;
}
.struct-collapse {
  margin-top: 10px;
}
.sub-title {
  font-weight: 600;
  font-size: 12.5px;
  margin: 8px 0 6px;
  color: var(--dp-text-2);
}
.ddl-actions {
  display: flex;
  gap: 8px;
  margin-bottom: 8px;
}
.ddl-pre {
  max-height: 280px;
  overflow: auto;
}
.col-name {
  font-weight: 500;
}
.pk-tag {
  margin-left: 4px;
}
.degrade-tip {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 8px;
}
.panel-actions {
  display: flex;
  gap: 8px;
  margin-top: 10px;
  justify-content: center;
}
</style>
