<template>
  <div v-if="plan && (plan.steps || []).length" class="chat-plan">
    <div class="plan-head" @click="collapsed = !collapsed">
      <el-icon class="plan-head-icon"><List /></el-icon>
      <span class="plan-title">{{ plan.title || '执行计划' }}</span>
      <el-tag size="small" effect="plain" :type="statusMeta.type">{{ statusMeta.label }}</el-tag>
      <span class="plan-progress">{{ progress.done }}/{{ progress.total }}</span>
      <span class="flex-1" />
      <el-icon class="plan-caret" :class="{ open: !collapsed }"><ArrowDown /></el-icon>
    </div>

    <div v-if="(plan.warnings || []).length" class="plan-warnings">
      <div v-for="(w, i) in plan.warnings" :key="i">
        <el-icon><WarningFilled /></el-icon><span>{{ w }}</span>
      </div>
    </div>

    <div v-show="!collapsed" class="plan-steps">
      <div v-for="(s, i) in plan.steps" :key="s.id || i" class="plan-step" :class="s.status">
        <span class="step-no">{{ i + 1 }}</span>
        <el-icon class="step-icon" :class="{ 'is-loading': s.status === 'running' }">
          <component :is="stepStatusMeta(s.status).icon" />
        </el-icon>
        <div class="step-main">
          <div class="step-line">
            <span class="step-title" :title="s.title">{{ s.title }}</span>
            <el-tag v-if="s.tool" size="small" effect="plain" class="mono step-tool">{{ s.tool }}</el-tag>
            <el-tag v-if="s.status === 'waiting_confirm'" size="small" type="warning">待确认</el-tag>
            <span class="step-dur" v-if="s.duration_ms !== null && s.duration_ms !== undefined">
              {{ fmtDuration(s.duration_ms) }}
            </span>
          </div>
          <div v-if="s.summary" class="step-summary" :class="{ error: s.error }">{{ s.summary }}</div>
          <div v-if="s.card" class="step-card">
            <el-button text size="small" @click="toggle(i)">
              {{ openMap[i] ? '收起结果' : '查看结果' }}
            </el-button>
            <div v-show="openMap[i]" class="step-card-body">
              <ChatCard :msg="{ card: s.card, confirm_status: '' }" />
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { fmtDuration } from '../api'
import ChatCard from './ChatCard.vue'
import {
  planProgress, planStatusMeta, stepStatusMeta,
} from '../utils/chatPlan'

const props = defineProps({
  plan: { type: Object, default: null },
})

const collapsed = ref(false)
const openMap = ref({})

const progress = computed(() => props.plan?.progress || planProgress(props.plan))
const statusMeta = computed(() => planStatusMeta(props.plan?.status))

function toggle(i) {
  openMap.value = { ...openMap.value, [i]: !openMap.value[i] }
}
</script>

<style scoped>
.flex-1 {
  flex: 1;
}
.chat-plan {
  border: 1px solid var(--dp-border);
  border-radius: 10px;
  background: var(--dp-surface);
  margin: 0 0 10px;
  overflow: hidden;
}
.plan-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 12px;
  cursor: pointer;
  background: var(--dp-bg-subtle);
  user-select: none;
}
.plan-head-icon {
  color: var(--dp-accent);
}
.plan-title {
  font-weight: 600;
  font-size: 13px;
  color: var(--dp-text-1);
}
.plan-progress {
  font-size: 12px;
  color: var(--dp-text-3);
  font-variant-numeric: tabular-nums;
}
.plan-caret {
  color: var(--dp-text-3);
  transition: transform 0.15s;
}
.plan-caret.open {
  transform: rotate(180deg);
}
.plan-warnings {
  padding: 6px 12px;
  color: var(--dp-warn, #b88230);
  background: var(--dp-warn-soft, #fdf6ec);
  font-size: 12px;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.plan-warnings > div {
  display: flex;
  align-items: center;
  gap: 4px;
}
.plan-steps {
  padding: 8px 12px 10px;
}
.plan-step {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 6px 0;
  border-bottom: 1px dashed var(--dp-border-soft);
}
.plan-step:last-child {
  border-bottom: none;
}
.step-no {
  flex: none;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: var(--dp-bg-subtle);
  color: var(--dp-text-3);
  font-size: 11px;
  display: flex;
  align-items: center;
  justify-content: center;
  margin-top: 2px;
}
.step-icon {
  flex: none;
  margin-top: 1px;
  color: var(--dp-text-3);
}
.plan-step.success .step-icon {
  color: var(--dp-ok, #67c23a);
}
.plan-step.error .step-icon {
  color: var(--dp-danger);
}
.plan-step.running .step-icon {
  color: var(--dp-accent);
}
.plan-step.waiting_confirm .step-icon {
  color: var(--dp-warn, #e6a23c);
}
.step-main {
  flex: 1;
  min-width: 0;
}
.step-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.step-title {
  font-size: 13px;
  color: var(--dp-text-1);
}
.plan-step.skipped .step-title {
  color: var(--dp-text-3);
  text-decoration: line-through;
}
.step-tool {
  font-size: 11px;
}
.step-dur {
  margin-left: auto;
  font-size: 11px;
  color: var(--dp-text-3);
  font-variant-numeric: tabular-nums;
}
.step-summary {
  margin-top: 2px;
  font-size: 12px;
  color: var(--dp-text-2);
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
.step-summary.error {
  color: var(--dp-danger);
}
.step-card {
  margin-top: 4px;
}
.step-card-body {
  margin-top: 4px;
  max-width: 100%;
  overflow: auto;
}
</style>
