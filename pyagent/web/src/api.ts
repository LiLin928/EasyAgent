/**
 * 前端 SSE + HTTP 封装。
 *
 * 核心约定（specs/11-web.md §6.2）：
 * - 监听 'session' 事件（原始会话事件）→ 交给 reducer 折叠
 * - 监听 'approval' 事件 → 弹窗
 * - 监听 'assistant-chunk' 事件 → 流式文本增量
 * - 断线重连带 since=<lastSeq> 补齐；seq <= lastSeq 去重
 */

export interface StreamHandlers {
  onSession: (event: any) => void
  onApproval: (approval: any) => void
  onChunk: (chunk: any) => void
}

export class EventStream {
  private source: EventSource | null = null
  private lastSeq = 0
  private closed = false
  private handlers: StreamHandlers
  private onReconnect: () => void
  private reconnectTimer: any = null

  constructor(handlers: StreamHandlers, onReconnect?: () => void) {
    this.handlers = handlers
    this.onReconnect = onReconnect ?? (() => {})
  }

  get lastSeqSeen(): number {
    return this.lastSeq
  }

  connect(since: number = 0): void {
    this.closed = false
    this.lastSeq = since
    this.open()
  }

  private open(): void {
    if (this.closed) return
    this.source = new EventSource(`/api/events?since=${this.lastSeq}`)

    this.source.addEventListener('session', (e: MessageEvent) => {
      const ev = JSON.parse(e.data)
      if (ev.seq <= this.lastSeq) return // 去重
      this.lastSeq = ev.seq
      this.handlers.onSession(ev)
    })

    this.source.addEventListener('approval', (e: MessageEvent) => {
      this.handlers.onApproval(JSON.parse(e.data))
    })

    this.source.addEventListener('assistant-chunk', (e: MessageEvent) => {
      this.handlers.onChunk(JSON.parse(e.data))
    })

    this.source.onerror = () => {
      this.source?.close()
      this.source = null
      if (!this.closed) {
        this.reconnectTimer = setTimeout(() => this.open(), 1000)
      }
    }

    this.source.onopen = () => {
      this.onReconnect()
    }
  }

  close(): void {
    this.closed = true
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer)
    this.source?.close()
    this.source = null
  }
}

export async function postPrompt(text: string, agent?: string, project?: string): Promise<void> {
  await fetch('/api/prompt', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, ...(agent ? { agent } : {}), ...(project ? { project } : {}) }),
  })
}

export async function postApproval(id: string, outcome: string): Promise<boolean> {
  const res = await fetch(`/api/approval/${encodeURIComponent(id)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ outcome }),
  })
  const data = await res.json().catch(() => ({}))
  return data?.ok === true
}

export async function postCancel(agent?: string): Promise<void> {
  await fetch('/api/cancel', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(agent ? { agent } : {}),
  })
}

export async function fetchSession(agent?: string, project?: string): Promise<any[]> {
  const params = new URLSearchParams()
  if (agent) params.set('agent', agent)
  if (project) params.set('project', project)
  const qs = params.toString()
  const url = qs ? `/api/session?${qs}` : '/api/session'
  const res = await fetch(url)
  const data = await res.json()
  return data.events ?? []
}

export async function fetchTrace(agent?: string, project?: string): Promise<{ messages: any[]; stats: any }> {
  const params = new URLSearchParams()
  if (agent) params.set('agent', agent)
  if (project) params.set('project', project)
  const qs = params.toString()
  const url = qs ? `/api/trace?${qs}` : '/api/trace'
  const res = await fetch(url)
  return await res.json()
}

export async function fetchAgents(): Promise<string[]> {
  const res = await fetch('/api/agents')
  const data = await res.json()
  return (data.agents ?? []).map((a: any) => a.id)
}

export interface SubagentRow {
  id: string
  label?: string
  mode?: string
  status?: string
}

export async function fetchSubagents(agent?: string): Promise<SubagentRow[]> {
  const url = agent ? `/api/subagents?agent=${encodeURIComponent(agent)}` : '/api/subagents'
  const res = await fetch(url)
  const data = await res.json()
  return data.subagents ?? []
}

export interface ProjectRow {
  id: string
  root: string
  name?: string
}

export async function fetchProjects(): Promise<ProjectRow[]> {
  const res = await fetch('/api/projects')
  const data = await res.json()
  return data.projects ?? []
}

export async function createProject(root: string, name?: string): Promise<ProjectRow> {
  const res = await fetch('/api/projects', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(name ? { root, name } : { root }),
  })
  return await res.json()
}
