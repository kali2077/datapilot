<template>
  <div class="chat-layout">
    <!-- 会话侧栏（可折叠） -->
    <div v-show="!sideCollapsed" class="chat-side">
      <div class="side-head">
        <el-button type="primary" icon="Plus" style="width: 100%" :loading="creating" @click="newSession">新建会话</el-button>
      </div>
      <div class="session-list" v-loading="sessLoading">
        <div
          v-for="s in sessions" :key="s.id" class="session-item"
          :class="{ active: currentId === s.id }" @click="selectSession(s.id)"
        >
          <el-icon><ChatDotRound /></el-icon>
          <span class="title">{{ s.title || `会话 #${s.id}` }}</span>
          <el-icon class="del" title="删除会话" @click.stop="removeSession(s)"><Delete /></el-icon>
        </div>
        <el-empty v-if="!sessions.length && !sessLoading" description="暂无会话" :image-size="70" />
      </div>
    </div>

    <!-- 消息区 -->
    <div class="chat-main">
      <div class="chat-topbar">
        <el-tooltip :content="sideCollapsed ? '展开会话列表' : '收起会话列表'" placement="bottom">
          <el-button text :icon="sideCollapsed ? 'Expand' : 'Fold'" aria-label="切换会话列表" @click="toggleSide" />
        </el-tooltip>
        <span class="chat-title">{{ currentTitle }}</span>
        <el-tag v-if="activeProvider" size="small" effect="plain" :type="providerTagType">
          {{ providerLabel(activeProvider) }}
        </el-tag>
        <span class="flex-1" />
        <span class="muted tiny topbar-hint">Enter 发送 · Shift+Enter 换行</span>
      </div>

      <div class="chat-messages-wrap">
        <div ref="msgBox" class="chat-messages" @scroll="onScroll">
          <div ref="msgInner" class="chat-messages-inner">
          <template v-if="currentId">
            <div v-if="!messages.length && !msgLoading" class="chat-empty">
              <el-icon :size="54" color="var(--dp-border)"><ChatLineSquare /></el-icon>
              <p class="chat-empty-title">输入问题开始问数</p>
              <p class="muted chat-empty-hint">
                例如「先查 orders 前 5 行，再统计 customers 行数」——多步问题会自动拆解为执行计划。
              </p>
            </div>

            <div v-for="m in messages" :key="m.id" class="chat-msg-row" :class="m.role">
              <template v-if="m.role === 'user'">
                <div class="chat-bubble-user">
                  <div v-if="m.attachments?.length" class="msg-atts">
                    <template v-for="a in m.attachments" :key="a.id">
                      <el-image v-if="a.type === 'image'" class="msg-att-img" :src="attUrl(a)"
                                :preview-src-list="[attUrl(a)]" preview-teleported hide-on-click-modal fit="cover" />
                      <a v-else class="msg-att-file" :href="attUrl(a)" target="_blank">
                        <el-icon><component :is="attIcon(a.type)" /></el-icon>{{ a.name }}
                      </a>
                    </template>
                  </div>{{ m.content }}
                </div>
              </template>
              <template v-else>
                <div class="chat-bubble-ai">
                  <div class="ai-card">
                    <template v-if="m.streaming">
                      <div v-if="showIntent(m.intent)" class="intent-row">
                        <el-tag size="small" effect="plain">{{ m.intent.primary_label }}</el-tag>
                        <el-tag size="small" type="info" effect="plain">
                          {{ m.intent.complexity === 'multi_step' ? '多步' : '单步' }}
                        </el-tag>
                        <el-tag v-if="m.intent.followup" size="small" type="success" effect="plain">延续上一轮</el-tag>
                        <el-tag v-if="m.intent.missing?.length" size="small" type="warning" effect="plain">
                          需补充：{{ missingLabel(m.intent.missing) }}
                        </el-tag>
                      </div>
                      <ChatPlan v-if="m.plan" :plan="m.plan" />
                      <div v-for="(s, i) in m.stages" :key="'st' + i" class="stream-stage" :class="s.state">
                        <el-icon v-if="s.state === 'running'" class="is-loading"><Loading /></el-icon>
                        <el-icon v-else-if="s.state === 'error'" class="stage-error-icon"><CircleClose /></el-icon>
                        <el-icon v-else><CircleCheck /></el-icon>
                        <span>{{ s.text }}</span>
                      </div>
                      <div v-if="m.content" class="ai-content stream-text">{{ m.content }}<span class="stream-cursor">▍</span></div>
                      <div v-else class="muted stream-text">思考中<span class="stream-cursor">…</span></div>
                    </template>
                    <template v-else>
                      <div v-if="showIntent(m.intent)" class="intent-row">
                        <el-tag size="small" effect="plain">{{ m.intent.primary_label }}</el-tag>
                        <el-tag size="small" type="info" effect="plain">
                          {{ m.intent.complexity === 'multi_step' ? '多步' : '单步' }}
                        </el-tag>
                        <el-tag v-if="m.intent.followup" size="small" type="success" effect="plain">延续上一轮</el-tag>
                        <el-tag v-if="m.intent.missing?.length" size="small" type="warning" effect="plain">
                          需补充：{{ missingLabel(m.intent.missing) }}
                        </el-tag>
                        <el-tooltip v-if="m.intent.confidence != null && m.intent.confidence < 0.6"
                                    content="识别置信度较低，可补充更明确的表名或操作" placement="top">
                          <el-icon class="intent-low"><QuestionFilled /></el-icon>
                        </el-tooltip>
                      </div>
                      <ChatPlan v-if="m.plan" :plan="m.plan" />
                      <el-alert
                        v-if="m.error" class="chat-error-alert" type="error" :closable="false" show-icon
                        :title="m.errorText || '执行过程中有步骤失败，详情见上方执行计划或回复'"
                      />
                      <el-collapse v-if="m.tool_trace?.length && !m.plan" class="trace-collapse">
                        <el-collapse-item :title="`执行过程（${m.tool_trace.length} 步工具调用）`">
                          <div v-for="(t, ti) in m.tool_trace" :key="ti" class="trace-item">
                            <el-tag size="small" effect="plain" class="mono">{{ t.name }}</el-tag>
                            <span class="muted tiny">{{ t.summary }}</span>
                          </div>
                        </el-collapse-item>
                      </el-collapse>
                      <div class="ai-content md" v-html="renderMd(m.content)" />
                      <ChatCard
                        v-if="showTopCard(m)" :msg="m"
                        @confirm="doConfirm(m)" @cancel="doCancel(m)"
                      />
                      <div class="ai-meta" v-if="m.provider || m.ts || m.content">
                        <el-tooltip content="复制回复" placement="top">
                          <el-icon class="copy-btn" @click="copyMsg(m)"><DocumentCopy /></el-icon>
                        </el-tooltip>
                        <el-tag v-if="providerLabel(m.provider)" size="small" type="info" effect="plain">
                          {{ providerLabel(m.provider) }}
                        </el-tag>
                        <span class="muted">{{ m.ts }}</span>
                      </div>
                    </template>
                  </div>
                </div>
              </template>
            </div>
          </template>
          <el-empty v-else description="选择或新建一个会话" />
          </div>
        </div>
        <el-button
          v-if="showJump" class="jump-bottom" round size="small" icon="ArrowDown"
          @click="jumpBottom"
        >回到底部</el-button>
      </div>

      <ChatInput ref="inputRef" :session-id="currentId" :sending="sending" :disabled="!currentId"
                 placeholder="输入问题，Enter 发送，Shift+Enter 换行"
                 hint="Enter 发送 · Shift+Enter 换行 · 多步问题自动拆解"
                 @send="onSend">
        <template #top>
          <PromptChips v-if="currentId && !messages.length" page="/chat" @pick="inputRef?.setText($event)" />
        </template>
      </ChatInput>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { DocumentCopy } from '@element-plus/icons-vue'
import MarkdownIt from 'markdown-it'
import http, { errMsg, nowTs, postSSE } from '../api'
import { copyText } from '../utils/clipboard'
import { useAuthStore } from '../store'
import ChatCard from '../components/ChatCard.vue'
import ChatInput from '../components/ChatInput.vue'
import ChatPlan from '../components/ChatPlan.vue'
import PromptChips from '../components/PromptChips.vue'
import {
  applyPlanStep, isPinnedToBottom, markPlanCancelled, markPlanConfirmed, markPlanFailed,
} from '../utils/chatPlan'

const route = useRoute()
const auth = useAuthStore()

// Markdown 渲染（默认转义内联 HTML，防 XSS）；AI 回复正文用，流式增量仍为纯文本
const md = new MarkdownIt({ breaks: true, linkify: true })
// 链接新窗口打开，避免把用户带离对话页
const _defaultLink = md.renderer.rules.link_open
  || ((tokens, idx, opts) => md.renderer.renderToken(tokens, idx, opts))
md.renderer.rules.link_open = (tokens, idx, opts) => {
  tokens[idx].attrSet('target', '_blank')
  tokens[idx].attrSet('rel', 'noopener noreferrer')
  return _defaultLink(tokens, idx, opts)
}
function renderMd(text) {
  return md.render(text || '')
}

const sessions = ref([])
const sessLoading = ref(false)
const creating = ref(false)
const currentId = ref(null)
const messages = ref([])
const msgLoading = ref(false)
const inputRef = ref(null)
const sending = ref(false)
const msgBox = ref(null)
const msgInner = ref(null)
const activeProvider = ref('')
const pinned = ref(true)
const showJump = ref(false)
const sideCollapsed = ref(readSideCollapsed())

let localSeq = -1
let streamCtrl = null
let loadSeq = 0
let resizeObs = null

const currentTitle = computed(() => {
  const s = sessions.value.find((x) => x.id === currentId.value)
  return s?.title || (currentId.value ? `会话 #${currentId.value}` : '问数对话')
})
const providerTagType = computed(() => (
  activeProvider.value && activeProvider.value !== 'rule-engine' ? 'success' : 'info'
))

function readSideCollapsed() {
  try {
    const saved = localStorage.getItem('dp_chat_side_collapsed')
    if (saved === '1') return true
    if (saved === '0') return false
  } catch { /* ignore */ }
  return typeof window !== 'undefined' && window.innerWidth <= 900
}

function toggleSide() {
  sideCollapsed.value = !sideCollapsed.value
  try { localStorage.setItem('dp_chat_side_collapsed', sideCollapsed.value ? '1' : '0') } catch { /* ignore */ }
}

// 附件 URL 带 token（img/label 无法携带 Authorization 头）
function attUrl(a) {
  return `${a.url}?token=${auth.token}`
}

function attIcon(t) {
  return { table: 'Grid', doc: 'Reading' }[t] || 'Document'
}

function providerLabel(p) {
  if (!p) return ''
  if (p.startsWith('openai-compat')) return '大模型'
  return { 'rule-engine': '离线规则引擎', confirm: '执行确认', llm: '大模型', agent: 'Agent' }[p] || p
}

const MISSING_LABELS = {
  table: '表名', source_table: '源表', target: '目标表', workflow: '工作流名',
  rule: '规则名', query: '可发布查询', job_name: '同步任务名', instance: '实例编号',
  node: '节点名', version: '回滚版本', nodes: '节点清单', workflow_spec: '改动说明',
}
function missingLabel(keys) {
  return (keys || []).map((k) => MISSING_LABELS[k] || k).join('、')
}

function showIntent(intent) {
  return !!intent && !!intent.primary && intent.primary !== 'unknown'
}

// 有计划且步骤已携带结果卡时，非确认类顶层卡不再重复渲染
function showTopCard(m) {
  if (!m.card || !m.card.type) return false
  if (m.plan && m.card.type !== 'confirm'
      && (m.plan.steps || []).some((s) => s.card)) return false
  return true
}

async function copyMsg(m) {
  const ok = await copyText(m.content || '')
  ok ? ElMessage.success('已复制') : ElMessage.error('复制失败，请手动选择文本')
}

function scrollToBottom() {
  nextTick(() => {
    requestAnimationFrame(() => {
      if (msgBox.value) msgBox.value.scrollTop = msgBox.value.scrollHeight
    })
  })
}

function onScroll() {
  pinned.value = isPinnedToBottom(msgBox.value)
  showJump.value = !pinned.value
}

function autoScroll(force = false) {
  if (!force && !pinned.value) return
  if (force) {
    pinned.value = true
    showJump.value = false
  }
  scrollToBottom()
}

function jumpBottom() {
  autoScroll(true)
  nextTick(() => {
    pinned.value = isPinnedToBottom(msgBox.value)
    showJump.value = !pinned.value
  })
}

// 多步计划完成后，若消息高于可视区，定位到消息顶部（意图 + 计划头），
// 而不是只看到尾部结果；用户此前已上翻离开底部时保持其位置。
function focusPlanMessage() {
  nextTick(() => {
    requestAnimationFrame(() => {
      const box = msgBox.value
      const rows = msgInner.value?.querySelectorAll('.chat-msg-row.assistant')
      const el = rows?.[rows.length - 1]
      if (!box || !el) return
      if (el.offsetHeight <= box.clientHeight - 24) {
        scrollToBottom()
        return
      }
      const top = el.getBoundingClientRect().top - box.getBoundingClientRect().top + box.scrollTop
      box.scrollTop = Math.max(0, top - 12)
      pinned.value = false
      showJump.value = true
    })
  })
}

function abortStream() {
  if (streamCtrl) {
    try { streamCtrl.abort() } catch { /* ignore */ }
    streamCtrl = null
  }
  sending.value = false
}

async function loadSessions() {
  sessLoading.value = true
  try {
    sessions.value = await http.get('/api/chat/sessions')
  } catch { /* ignore */ } finally {
    sessLoading.value = false
  }
}

async function newSession() {
  creating.value = true
  try {
    const res = await http.post('/api/chat/sessions')
    sessions.value.unshift({ id: res.id, title: res.title || '新对话' })
    selectSession(res.id)
  } catch (e) {
    ElMessage.error(errMsg(e))
  } finally {
    creating.value = false
  }
}

async function selectSession(id) {
  abortStream()
  currentId.value = id
  messages.value = []
  activeProvider.value = ''
  msgLoading.value = true
  pinned.value = true
  showJump.value = false
  const req = ++loadSeq
  try {
    const msgs = await http.get(`/api/chat/sessions/${id}/messages`)
    if (req !== loadSeq || currentId.value !== id) return
    messages.value = msgs
    const lastAi = [...msgs].reverse()
      .find((m) => m.role === 'assistant' && m.provider && m.provider !== 'confirm')
    activeProvider.value = lastAi?.provider || ''
    const last = msgs[msgs.length - 1]
    if (last?.role === 'assistant' && last.plan && last.plan.status !== 'waiting_confirm') {
      focusPlanMessage() // 恢复历史时直接看到意图与计划头
    } else {
      scrollToBottom()
    }
  } catch { /* ignore */ } finally {
    if (req === loadSeq) msgLoading.value = false
  }
}

async function removeSession(s) {
  try {
    await ElMessageBox.confirm(`删除会话「${s.title || `#${s.id}`}」及其全部消息？`, '确认', { type: 'warning' })
  } catch { return }
  try {
    await http.delete(`/api/chat/sessions/${s.id}`)
    ElMessage.success('已删除')
    if (currentId.value === s.id) {
      abortStream()
      currentId.value = null
      messages.value = []
    }
    loadSessions()
  } catch (e) {
    ElMessage.error(errMsg(e))
  }
}

async function onSend({ text, attachments = [] }) {
  if (sending.value || !currentId.value) return
  const sid = currentId.value
  // 发送即清空输入区，流式期间可以继续输入下一条（不覆盖用户草稿）
  inputRef.value?.clear()
  messages.value.push({ id: localSeq--, role: 'user', content: text, attachments })
  // 流式占位气泡：意图/计划/阶段提示 + 增量正文，完成后替换为落库的正式消息
  const streamMsg = reactive({
    id: localSeq--, role: 'assistant', streaming: true, content: '',
    stages: [], intent: null, plan: null,
  })
  messages.value.push(streamMsg)
  autoScroll(true)
  sending.value = true
  const ctrl = new AbortController()
  streamCtrl = ctrl

  const markPrevDone = () => {
    const last = [...streamMsg.stages].reverse().find((s) => s.state === 'running')
    if (last) last.state = 'done'
  }

  try {
    const done = await postSSE(`/api/chat/sessions/${sid}/send_stream`, {
      text, page: '/chat', attachments: attachments.map((a) => a.id),
    }, (ev) => {
      if (currentId.value !== sid) return
      if (ev.type === 'stage') {
        markPrevDone()
        streamMsg.stages.push({ text: ev.text, state: 'running' })
      } else if (ev.type === 'intent') {
        streamMsg.intent = ev.intent || null
        if (ev.provider) activeProvider.value = ev.provider
      } else if (ev.type === 'plan') {
        streamMsg.plan = ev.plan || null
      } else if (ev.type === 'plan_step') {
        streamMsg.plan = applyPlanStep(streamMsg.plan, ev)
      } else if (ev.type === 'delta') {
        streamMsg.content += ev.text
      } else if (ev.type === 'tool_begin') {
        // 有计划卡时步骤已展示过程，不再重复插入阶段行
        if (!streamMsg.plan) {
          markPrevDone()
          streamMsg.stages.push({ text: `执行工具 ${ev.name}…`, state: 'running', tool: ev.name })
        }
      } else if (ev.type === 'tool_end') {
        if (!streamMsg.plan) {
          const last = [...streamMsg.stages].reverse()
            .find((s) => s.state === 'running' && s.tool === ev.name)
          const state = ev.error ? 'error' : 'done'
          const text2 = `${ev.name}：${ev.summary || '完成'}`
          if (last) {
            last.state = state
            last.text = text2
          } else {
            streamMsg.stages.push({ text: text2, state })
          }
        }
      }
      autoScroll()
    }, 300000, ctrl.signal)
    if (currentId.value !== sid) return
    streamMsg.stages.forEach((s) => { if (s.state === 'running') s.state = 'done' })
    messages.value = messages.value.filter((m) => m !== streamMsg)
    messages.value.push({
      id: done.message_id ?? localSeq--,
      role: 'assistant',
      content: done.content || '',
      card: done.card || null,
      tool_trace: done.tool_trace || [],
      intent: done.intent || streamMsg.intent,
      plan: done.plan || streamMsg.plan,
      error: !!done.error,
      confirm_token: done.confirm_token || null,
      confirm_status: done.confirm_status || '',
      provider: done.provider || activeProvider.value,
      ts: nowTs(),
    })
    if (done.provider) activeProvider.value = done.provider
    const follow = pinned.value
    if (done.plan && done.plan.status !== 'waiting_confirm' && follow) {
      focusPlanMessage()
    } else {
      autoScroll()
    }
    loadSessions() // 标题可能已更新
  } catch (e) {
    if (e?.name === 'AbortError') return
    if (currentId.value !== sid) return
    streamMsg.stages.forEach((s) => { if (s.state === 'running') s.state = 'error' })
    messages.value = messages.value.filter((m) => m !== streamMsg)
    messages.value.push({
      id: localSeq--, role: 'assistant',
      content: `请求失败：${e.message || errMsg(e)}`,
      error: true, errorText: e.message || errMsg(e),
      intent: streamMsg.intent, plan: streamMsg.plan,
      provider: '', ts: nowTs(),
    })
    autoScroll()
  } finally {
    // 切换会话时 abortStream 已清空 streamCtrl；这里只结束本次请求自己的发送态
    if (streamCtrl === ctrl) {
      streamCtrl = null
      sending.value = false
    }
  }
}

async function doConfirm(m) {
  const sid = currentId.value
  m._acting = true
  try {
    const res = await http.post(`/api/chat/sessions/${sid}/confirm`, {
      message_id: m.id,
      token: m.confirm_token,
    })
    if (currentId.value !== sid) return
    const failed = res.ok === false
    m.confirm_status = failed ? 'expired' : 'confirmed'
    m.confirm_token = null
    if (failed) {
      m.plan = markPlanFailed(m.plan, res.summary || '执行失败')
      ElMessage.error(res.summary || '执行失败')
    } else {
      m.plan = markPlanConfirmed(m.plan, res.summary || '')
    }
    messages.value.push({
      id: res.message_id ?? localSeq--,
      role: 'assistant',
      content: res.summary || (failed ? '执行失败。' : '操作完成。'),
      card: res.card || null,
      provider: 'confirm',
      ts: nowTs(),
    })
    autoScroll()
  } catch (e) {
    // 400 = 服务端已把确认标记为失效（执行异常）、token 不再可用，避免按钮留在可重试态
    if (e?.response?.status === 400) {
      m.confirm_status = 'expired'
      m.confirm_token = null
      m.plan = markPlanFailed(m.plan, errMsg(e))
    }
    ElMessage.error(errMsg(e))
  } finally {
    m._acting = false
  }
}

async function doCancel(m) {
  const sid = currentId.value
  m._acting = true
  try {
    await http.post(`/api/chat/sessions/${sid}/cancel`, {
      message_id: m.id,
      token: m.confirm_token,
    })
    if (currentId.value !== sid) return
    m.confirm_status = 'expired'
    m.confirm_token = null
    m.plan = markPlanCancelled(m.plan)
    ElMessage.info('已取消该操作')
  } catch (e) {
    ElMessage.error(errMsg(e))
  } finally {
    m._acting = false
  }
}

onMounted(async () => {
  // 内容异步增高（表格/确认卡/图片晚渲染）时，若用户仍在底部则保持贴底
  if (typeof ResizeObserver !== 'undefined' && msgInner.value) {
    resizeObs = new ResizeObserver(() => {
      if (pinned.value) scrollToBottom()
    })
    resizeObs.observe(msgInner.value)
  }
  await loadSessions()
  if (sessions.value.length) {
    selectSession(sessions.value[0].id)
  } else {
    await newSession()
  }
  applyPrefill()
})

onBeforeUnmount(() => {
  abortStream()
  loadSeq += 1
  resizeObs?.disconnect()
  resizeObs = null
})

// 场景按钮（AI 建同步/AI 诊断…）经 openAi() 带 ?prefill= 跳入，预填输入框不自动发送
function applyPrefill() {
  const pre = route.query.prefill
  if (pre) {
    inputRef.value?.setText(String(pre))
  }
}

watch(() => route.query.prefill, () => applyPrefill())
</script>

<style scoped>
.flex-1 {
  flex: 1;
}
.chat-topbar {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 14px;
  border-bottom: 1px solid var(--dp-border-soft);
  background: var(--dp-surface);
}
.chat-title {
  font-weight: 600;
  font-size: 13px;
  color: var(--dp-text-1);
  max-width: 42%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.topbar-hint {
  white-space: nowrap;
}
.chat-messages-inner {
  max-width: 980px;
  margin: 0 auto;
}
.chat-empty {
  height: 100%;
  min-height: 240px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  text-align: center;
}
.chat-empty-title {
  margin: 4px 0 0;
  font-weight: 600;
  color: var(--dp-text-1);
}
.chat-empty-hint {
  max-width: 460px;
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
}
.intent-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.intent-low {
  color: var(--dp-warn, #e6a23c);
  cursor: help;
}
.chat-error-alert {
  margin-bottom: 8px;
}
.jump-bottom {
  position: absolute;
  left: 50%;
  bottom: 12px;
  transform: translateX(-50%);
  z-index: 5;
  box-shadow: var(--dp-shadow);
}
.trace-collapse {
  margin-bottom: 8px;
  border: none;
}
.trace-collapse :deep(.el-collapse-item__header) {
  height: 30px;
  font-size: 12px;
  color: var(--dp-text-2);
}
.trace-collapse :deep(.el-collapse-item__wrap) {
  border-bottom: none;
}
.trace-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 2px 0;
}
.ai-content.md :deep(p) {
  margin: 0 0 8px;
}
.ai-content.md :deep(pre) {
  background: var(--dp-bg-subtle);
  color: var(--dp-text-1);
  padding: 8px 10px;
  border-radius: 6px;
  overflow-x: auto;
  font-size: 12.5px;
}
.ai-content.md :deep(code) {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 12.5px;
}
.ai-content.md :deep(table) {
  border-collapse: collapse;
  margin: 6px 0;
}
.ai-content.md :deep(th),
.ai-content.md :deep(td) {
  border: 1px solid var(--dp-border, #e4e7ed);
  padding: 4px 8px;
  font-size: 12.5px;
}
</style>
