<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import {
  EventStream,
  postPrompt,
  postApproval,
  postCancel,
  fetchSession,
  fetchTrace,
  fetchAgents,
  fetchProjects,
  createProject,
  type StreamHandlers,
  type ProjectRow,
} from './api'
import { reduce, foldEvents, foldPlanMode, foldSubagents, type ConversationNode, type SubagentNode } from './reducer'
import { traceRows, filterRows } from './trace'

const nodes = ref<ConversationNode[]>([])
const input = ref('')
const status = ref<'idle' | 'running'>('idle')
const pendingApproval = ref<any | null>(null)
const planActive = ref(false)
const planNotice = ref('')
const planError = ref('')
const planFeedback = ref('')
const subagents = ref<SubagentNode[]>([])

// ---- 多智能体：A/B 选择 ----
const agents = ref<string[]>([])
const activeAgent = ref<string>('A')

// ---- 多项目 ----
const projects = ref<ProjectRow[]>([])
const activeProject = ref<string>('')
const showNewProject = ref(false)
const newProjectRoot = ref('')
const newProjectName = ref('')
const projectError = ref('')

/** 传给后端 API 的 agent 参数：有项目时是 profile（A/B，后端按 project 解析），否则是完整 session id。 */
function apiAgent(): string {
  return activeAgent.value || 'A'
}

/** 当前会话 id：有项目时为 <project>/<agent>，否则 <agent>（SSE 事件 session_id 用）。 */
function currentSessionId(): string {
  if (activeProject.value) return `${activeProject.value}/${activeAgent.value || 'A'}`
  return activeAgent.value || 'A'
}

// ---- 轨迹面板状态 ----
const events = ref<any[]>([])            // 原始会话事件（轨迹面板用）
const traceCollapsed = ref(false)
const traceTab = ref<'events' | 'context' | 'logs'>('events')
const filterType = ref('')
const filterText = ref('')
const expandedSeq = ref<number | null>(null)
const contextData = ref<{ messages: any[]; stats: any } | null>(null)
const contextLoading = ref(false)

const eventTypes = computed(() => {
  const seen: Record<string, true> = {}
  for (const e of events.value) seen[e.type] = true
  return Object.keys(seen).sort()
})
const rows = computed(() =>
  filterRows(traceRows(events.value), { type: filterType.value, text: filterText.value }),
)
function toggleExpand(seq: number) {
  expandedSeq.value = expandedSeq.value === seq ? null : seq
}
async function loadContext() {
  contextLoading.value = true
  try {
    contextData.value = await fetchTrace(apiAgent(), activeProject.value || undefined)
  } finally {
    contextLoading.value = false
  }
}
function switchTab(t: 'events' | 'context' | 'logs') {
  traceTab.value = t
  if (t === 'context') void loadContext()
}

let stream: EventStream | null = null
let streamingText = ref('')
let streamingActive = ref(false)

const handlers: StreamHandlers = {
  onSession(event: any) {
    // 多 agent / 多项目：只处理当前选中会话的事件
    if (event.session_id && event.session_id !== currentSessionId()) return
    // 轨迹面板：追加原始事件
    events.value = [...events.value, event]
    if (event.type === 'assistant/message') {
      // 落定的最终文本 → 替换临时流式节点
      streamingActive.value = false
      streamingText.value = ''
    }
    nodes.value = reduce(nodes.value, event)
    if (event.type === 'plan/mode') { planActive.value = event.data?.active === true; planNotice.value = '' }
    if (event.type === 'plan/notice') planNotice.value = String(event.data?.text ?? '')
    if (event.type === 'subagent/catalog' || event.type === 'subagent/start' || event.type === 'subagent/end') {
      subagents.value = foldSubagents(events.value)
    }
    if (event.type === 'turn/start') status.value = 'running'
    if (event.type === 'turn/end') status.value = 'idle'
  },
  onApproval(approval: any) {
    pendingApproval.value = approval
  },
  onChunk(chunk: any) {
    if (chunk.agent_id && chunk.agent_id !== currentSessionId()) return
    if (chunk.type === 'reasoning') return // 推理增量暂不显示在对话气泡
    streamingActive.value = true
    if (chunk.text) streamingText.value += chunk.text
  },
}

async function send() {
  const text = input.value.trim()
  if (!text) return
  input.value = ''
  const body: any = { text }
  if (activeProject.value) body.project = activeProject.value
  body.agent = activeAgent.value || undefined
  await postPromptBody(body)
}

async function postPromptBody(body: any) {
  await fetch('/api/prompt', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

async function answer(approval: any, outcome: string) {
  if (approval.review_kind === 'plan' && outcome === 'rejected' && planFeedback.value.trim()) {
    // 把用户反馈作为下一条用户消息提交；同时拒绝本次评审，模型会据此修订并重新提交
    await postPromptBody({ text: `用户反馈（继续修改方案）：${planFeedback.value.trim()}`, agent: activeAgent.value || undefined, project: activeProject.value || undefined })
  }
  const ok = await postApproval(approval.id, outcome)
  if (!ok) {
    planError.value = '审批已失效或不存在（可能已超时），请让模型重新提交方案评审。'
    return
  }
  pendingApproval.value = null
  planFeedback.value = ''
  planError.value = ''
}

async function exitPlanMode() {
  await postPromptBody({ text: '/plan off', agent: activeAgent.value || undefined, project: activeProject.value || undefined })
}

async function cancel() {
  await fetch('/api/cancel', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ agent: activeAgent.value || undefined, project: activeProject.value || undefined }),
  })
}

async function switchAgent() {
  // 切换 agent / 项目：关流 → 清状态 → 拉该会话 → 重连 SSE
  if (stream) stream.close()
  nodes.value = []
  events.value = []
  streamingActive.value = false
  streamingText.value = ''
  pendingApproval.value = null
  const initial = await fetchSession(apiAgent(), activeProject.value || undefined)
  events.value = initial
  nodes.value = foldEvents(initial)
  const plan = foldPlanMode(initial)
  planActive.value = plan.active
  planNotice.value = plan.lastNotice
  subagents.value = foldSubagents(initial)
  const lastSeq = initial.length ? initial[initial.length - 1].seq : 0
  stream = new EventStream(handlers)
  stream.connect(lastSeq)
}

function switchProject() {
  void switchAgent()
}

async function refreshProjects() {
  try {
    const rows = await fetchProjects()
    projects.value = rows
    if (rows.length && !rows.some(p => p.id === activeProject.value)) {
      activeProject.value = rows[0].id
    }
  } catch {
    projects.value = []
  }
}

async function submitNewProject() {
  projectError.value = ''
  const root = newProjectRoot.value.trim()
  if (!root) {
    projectError.value = 'root 必填'
    return
  }
  try {
    const p = await createProject(root, newProjectName.value.trim() || undefined)
    await refreshProjects()
    activeProject.value = p.id
    showNewProject.value = false
    newProjectRoot.value = ''
    newProjectName.value = ''
    await switchProject()
  } catch (e: any) {
    projectError.value = e?.message || '创建失败'
  }
}

onMounted(async () => {
  // 拉 agent 列表（A/B）；默认选 A
  try {
    const ids = await fetchAgents()
    if (ids.length) {
      agents.value = ids
      if (!ids.includes(activeAgent.value)) activeAgent.value = ids[0]
    }
  } catch {
    // 单 agent 环境（旧接口）→ 保持默认
  }
  await refreshProjects()
  // 刷新恢复：从 /api/session 拉全量事件 → 折叠 → 从最后 seq 开始 SSE
  const initial = await fetchSession(apiAgent(), activeProject.value || undefined)
  events.value = initial
  nodes.value = foldEvents(initial)
  const plan = foldPlanMode(initial)
  planActive.value = plan.active
  planNotice.value = plan.lastNotice
  subagents.value = foldSubagents(initial)
  const lastSeq = initial.length ? initial[initial.length - 1].seq : 0
  stream = new EventStream(handlers)
  stream.connect(lastSeq)
})

onUnmounted(() => {
  stream?.close()
})
</script>

<template>
  <div class="layout">
    <!-- 左：对话 -->
    <div class="app">
      <header>
        <h1>pyagent</h1>
        <span class="status" :class="status">{{ status }}</span>
        <select v-if="projects.length" v-model="activeProject" @change="switchProject" class="project-select">
          <option v-for="p in projects" :key="p.id" :value="p.id">{{ p.id }} · {{ p.name || p.id }}</option>
        </select>
        <button class="project-add" @click="showNewProject = !showNewProject">＋项目</button>
        <select v-if="agents.length > 1" v-model="activeAgent" @change="switchAgent" class="agent-select">
          <option v-for="a in agents" :key="a" :value="a">智能体 {{ a }}</option>
        </select>
        <button v-if="status === 'running'" @click="cancel">取消</button>
        <span v-if="planActive" class="plan-badge" :title="planNotice" @click="exitPlanMode">计划模式 ×</span>
        <span v-if="subagents.length" class="sub-badge" title="子智能体">子 {{ subagents.length }}</span>
        <button class="trace-toggle" @click="traceCollapsed = !traceCollapsed">
          轨迹 {{ traceCollapsed ? '▸' : '◂' }}
        </button>
      </header>

      <div v-if="showNewProject" class="project-form">
        <input v-model="newProjectRoot" placeholder="项目根目录（必填，如 D:/proj/a）" />
        <input v-model="newProjectName" placeholder="显示名（可选）" />
        <button @click="submitNewProject">创建</button>
        <button @click="showNewProject = false">取消</button>
      </div>
      <div v-if="projectError" class="plan-banner error">
        <span>{{ projectError }}</span>
        <button @click="projectError = ''">知道了</button>
      </div>

      <main class="conversation">
        <div v-for="n in nodes" :key="n.seq" class="node" :class="n.kind">
          <template v-if="n.kind === 'user'">
            <div class="bubble user">{{ n.text }}</div>
          </template>
          <template v-else-if="n.kind === 'assistant'">
            <div class="bubble assistant">{{ n.text }}</div>
          </template>
          <template v-else-if="n.kind === 'tool'">
            <div class="card tool" :class="{ error: n.isError }">
              <div class="tool-name">{{ n.name }}</div>
              <pre class="tool-args">{{ n.args }}</pre>
              <pre v-if="n.result" class="tool-result">{{ n.result }}</pre>
            </div>
          </template>
        </div>

        <div v-if="streamingActive" class="node assistant">
          <div class="bubble assistant streaming">{{ streamingText }}</div>
        </div>
      </main>

      <div v-if="planActive && !pendingApproval" class="plan-banner">
        <span>{{ planNotice || '计划模式已激活：请让模型调用 exit_plan_mode 提交方案评审，或输入 /plan off 退出。' }}</span>
        <button @click="planNotice = ''">知道了</button>
      </div>
      <div v-if="planError" class="plan-banner error">
        <span>{{ planError }}</span>
        <button @click="planError = ''">知道了</button>
      </div>

      <div v-if="pendingApproval" class="approval-modal">
        <div class="approval-box" :class="{ 'plan-review': pendingApproval.review_kind === 'plan' }">
          <template v-if="pendingApproval.review_kind === 'plan'">
            <h3>方案评审</h3>
            <pre class="plan-text">{{ pendingApproval.plan }}</pre>
            <input v-model="planFeedback" class="plan-feedback" placeholder="可选：填写修改意见后再点「继续修改」" />
            <div class="actions">
              <button @click="answer(pendingApproval, 'allowed-once')">批准并开始执行</button>
              <button @click="answer(pendingApproval, 'rejected')">继续修改</button>
            </div>
          </template>
          <template v-else>
            <h3>审批请求</h3>
            <p>{{ pendingApproval.subject }} — {{ pendingApproval.reason }}</p>
            <div class="actions">
              <button @click="answer(pendingApproval, 'allowed-once')">允许一次</button>
              <button @click="answer(pendingApproval, 'rejected')">拒绝</button>
            </div>
          </template>
          <div v-if="planError" class="plan-error">{{ planError }}</div>
        </div>
      </div>

      <div v-if="subagents.length" class="sub-panel">
        <div class="sub-title">子智能体</div>
        <div v-for="s in subagents" :key="s.id" class="sub-row">
          <span class="sub-id">{{ s.id }}</span>
          <span class="sub-status" :data-status="s.status">{{ s.status }}</span>
          <span class="sub-label">{{ s.label }}</span>
        </div>
      </div>

      <footer class="composer">
        <input
          v-model="input"
          :placeholder="planActive ? '计划模式：描述任务…（/plan off 退出）' : '输入消息…'"
          @keydown.enter="send"
        />
        <button @click="send">发送</button>
      </footer>
    </div>

    <!-- 右：运行轨迹面板（可折叠） -->
    <aside class="trace-panel" :class="{ collapsed: traceCollapsed }">
      <div v-if="!traceCollapsed" class="trace-inner">
        <div class="trace-head">
          <strong>运行轨迹</strong>
          <span class="trace-sub">{{ events.length }} 事件</span>
        </div>
        <div class="trace-tabs">
          <button :class="{ active: traceTab === 'events' }" @click="switchTab('events')">事件</button>
          <button :class="{ active: traceTab === 'context' }" @click="switchTab('context')">上下文</button>
          <button :class="{ active: traceTab === 'logs' }" @click="switchTab('logs')">日志</button>
        </div>

        <!-- tab: 事件 -->
        <div v-if="traceTab === 'events'" class="trace-body">
          <div class="trace-filters">
            <select v-model="filterType">
              <option value="">全部类型</option>
              <option v-for="t in eventTypes" :key="t" :value="t">{{ t }}</option>
            </select>
            <input v-model="filterText" placeholder="过滤文本…" />
          </div>
          <div v-for="r in rows" :key="r.seq" class="trace-row" @click="toggleExpand(r.seq)">
            <div class="trace-line">
              <span class="trace-seq">#{{ r.seq }}</span>
              <span class="trace-type" :data-type="r.type">{{ r.type }}</span>
              <span class="trace-summary">{{ r.summary }}</span>
            </div>
            <pre v-if="expandedSeq === r.seq" class="trace-json">{{
              JSON.stringify(events.find((e) => e.seq === r.seq), null, 2)
            }}</pre>
          </div>
          <div v-if="!rows.length" class="trace-empty">暂无事件</div>
        </div>

        <!-- tab: 上下文 -->
        <div v-else-if="traceTab === 'context'" class="trace-body">
          <button class="trace-btn" :disabled="contextLoading" @click="loadContext">
            {{ contextLoading ? '加载中…' : '刷新上下文' }}
          </button>
          <div v-if="contextData" class="context-stats">
            events: {{ contextData.stats?.events ?? 0 }} · messages: {{ contextData.messages.length }}
          </div>
          <div v-for="(m, i) in contextData?.messages || []" :key="i" class="ctx-msg">
            <div class="ctx-role">{{ m.role }}</div>
            <pre class="ctx-content">{{ JSON.stringify(m.content, null, 2) }}</pre>
          </div>
          <div v-if="contextData && !contextData.messages.length" class="trace-empty">空上下文</div>
        </div>

        <!-- tab: 日志 -->
        <div v-else class="trace-body">
          <p class="trace-hint">
            后端日志写在 <code>pyagent/pyagent.log</code>（控制台同步输出）。<br />
            终端里可 <code>tail -f pyagent.log</code> 或用编辑器打开。
          </p>
        </div>
      </div>
      <div v-else class="trace-collapsed-label" @click="traceCollapsed = false">轨迹</div>
    </aside>
  </div>
</template>

<style scoped>
.layout { display: flex; height: 100vh; font-family: system-ui, sans-serif; }
.app { flex: 1; min-width: 0; max-width: 820px; margin: 0 auto; padding: 0 12px; display: flex; flex-direction: column; }
header { display: flex; gap: 8px; align-items: center; padding: 8px 0; }
header h1 { font-size: 20px; margin: 0; }
.status.running { color: #b45309; }
.agent-select { font-size: 13px; padding: 2px 6px; }
.trace-toggle { margin-left: auto; }
.conversation { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; padding-bottom: 8px; }
.node.user .bubble { background: #dbeafe; align-self: flex-end; }
.node.assistant .bubble { background: #f3f4f6; }
.bubble { padding: 8px 12px; border-radius: 8px; white-space: pre-wrap; }
.card.tool { border: 1px solid #ddd; border-radius: 6px; padding: 6px 10px; }
.card.tool.error { border-color: #dc2626; }
.tool-name { font-weight: 600; }
pre { margin: 4px 0; padding: 4px; background: #fafafa; overflow-x: auto; }
.approval-modal { position: fixed; inset: 0; background: rgba(0,0,0,0.4); display: flex; align-items: center; justify-content: center; }
.approval-box { background: white; padding: 16px; border-radius: 8px; min-width: 320px; }
.approval-box.plan-review { max-width: 720px; width: 90vw; max-height: 80vh; display: flex; flex-direction: column; }
.plan-text { flex: 1; overflow: auto; white-space: pre-wrap; background: #fafafa; border: 1px solid #e5e7eb; padding: 8px; max-height: 50vh; }
.plan-feedback { width: 100%; box-sizing: border-box; margin: 8px 0; padding: 6px; }
.plan-badge { background: #2563eb; color: #fff; border-radius: 10px; padding: 2px 8px; font-size: 12px; cursor: pointer; user-select: none; }
.sub-badge { background: #0f766e; color: #fff; border-radius: 10px; padding: 2px 8px; font-size: 12px; user-select: none; }
.sub-panel { border: 1px solid #e5e7eb; border-radius: 6px; padding: 6px 10px; margin: 0 0 8px; background: #f9fafb; }
.sub-title { font-size: 12px; color: #6b7280; margin-bottom: 4px; }
.sub-row { display: flex; gap: 8px; align-items: baseline; font-size: 12px; }
.sub-id { font-family: monospace; color: #111827; }
.sub-status[data-status="running"] { color: #0f766e; }
.sub-status[data-status="inactive"] { color: #6b7280; }
.sub-label { color: #374151; }
.plan-banner { display: flex; align-items: center; gap: 8px; background: #eff6ff; border: 1px solid #bfdbfe; color: #1e40af; border-radius: 6px; padding: 6px 10px; font-size: 12px; margin: 0 0 8px; }
.plan-banner.error { background: #fef2f2; border-color: #fecaca; color: #b91c1c; }
.plan-banner button { margin-left: auto; font-size: 12px; }
.project-select { font-size: 13px; padding: 2px 6px; }
.project-add { font-size: 12px; padding: 2px 8px; }
.project-form { display: flex; gap: 6px; margin: 0 0 8px; }
.project-form input { flex: 1; font-size: 12px; padding: 4px 6px; }
.project-form button { font-size: 12px; }
.plan-error { color: #b91c1c; font-size: 12px; margin-top: 6px; }
.composer { display: flex; gap: 8px; padding: 8px 0; }
.composer input { flex: 1; padding: 8px; }

/* 轨迹面板 */
.trace-panel { border-left: 1px solid #e5e7eb; background: #fafafa; width: 420px; max-width: 45vw; display: flex; flex-direction: column; overflow: hidden; }
.trace-panel.collapsed { width: 28px; }
.trace-collapsed-label { writing-mode: vertical-rl; text-align: center; padding: 12px 0; cursor: pointer; color: #6b7280; font-size: 13px; user-select: none; }
.trace-inner { display: flex; flex-direction: column; height: 100%; }
.trace-head { display: flex; align-items: baseline; gap: 8px; padding: 8px 10px 4px; }
.trace-sub { color: #6b7280; font-size: 12px; }
.trace-tabs { display: flex; gap: 4px; padding: 0 10px 6px; border-bottom: 1px solid #e5e7eb; }
.trace-tabs button { border: 1px solid #ddd; background: #fff; padding: 2px 10px; font-size: 12px; cursor: pointer; border-radius: 4px; }
.trace-tabs button.active { background: #111827; color: #fff; border-color: #111827; }
.trace-body { flex: 1; overflow-y: auto; padding: 8px 10px; }
.trace-filters { display: flex; gap: 6px; margin-bottom: 6px; }
.trace-filters select, .trace-filters input { font-size: 12px; padding: 2px 6px; }
.trace-filters input { flex: 1; }
.trace-row { border-bottom: 1px solid #eee; padding: 3px 0; cursor: pointer; }
.trace-line { display: flex; gap: 6px; align-items: baseline; font-size: 12px; }
.trace-seq { color: #9ca3af; font-family: monospace; min-width: 30px; }
.trace-type { color: #6b21a8; font-family: monospace; font-size: 11px; }
.trace-type[data-type="tool/call"], .trace-type[data-type="tool/result"] { color: #0e7490; }
.trace-type[data-type="user/message"] { color: #0369a1; }
.trace-type[data-type="assistant/message"] { color: #15803d; }
.trace-type[data-type="turn/end"] { color: #b45309; }
.trace-summary { color: #374151; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.trace-json { font-size: 11px; max-height: 260px; overflow: auto; background: #fff; border: 1px solid #e5e7eb; }
.trace-empty { color: #9ca3af; font-size: 12px; padding: 12px 0; text-align: center; }
.trace-hint { font-size: 12px; color: #6b7280; line-height: 1.6; }
.trace-btn { font-size: 12px; padding: 2px 10px; cursor: pointer; margin-bottom: 6px; }
.context-stats { font-size: 11px; color: #6b7280; margin-bottom: 6px; }
.ctx-msg { margin-bottom: 8px; }
.ctx-role { font-size: 11px; font-weight: 600; color: #111827; background: #e5e7eb; display: inline-block; padding: 1px 6px; border-radius: 3px; margin-bottom: 2px; }
.ctx-content { font-size: 11px; white-space: pre-wrap; word-break: break-all; }
</style>
