/**
 * 对话折叠器 —— 纯函数：事件序列 → 对话节点数组。
 *
 * 对应 dsh: ConversationNodeDefinition 的简化版（specs/11-web.md §6.1）。
 *
 * 三个要点：
 * 1. 纯函数：同样事件序列 → 同样节点数组 → 可重放/可测
 * 2. default 返回原数组：非表面事件（turn/start 等）不影响对话视图
 * 3. 倒序找 callId：工具结果合并回它的 call 卡片，而不是新起节点
 */

export type ConversationNode =
  | { kind: 'user'; seq: number; text: string }
  | { kind: 'assistant'; seq: number; text: string; streaming?: boolean }
  | {
      kind: 'tool'
      seq: number
      callId: string
      name: string
      args: string
      result?: string
      isError?: boolean
    }

export interface SessionEvent {
  type: string
  seq: number
  time?: number
  data: any
}

/** 从事件 data 提取文本（兼容多种消息形态） */
export function textOf(data: any): string {
  if (data == null) return ''
  if (typeof data === 'string') return data
  // user/message: data 就是 UserMessage 或 { message }
  const msg = data.message !== undefined ? data.message : data
  const content = msg && msg.content !== undefined ? msg.content : data.content
  return blocksText(content)
}

function blocksText(content: any): string {
  if (!content) return ''
  if (typeof content === 'string') return content
  if (!Array.isArray(content)) return ''
  return content
    .map((b: any) => (b && b.type === 'text' ? b.text ?? '' : ''))
    .filter((s: string) => s)
    .join('')
}

/**
 * 折叠一个事件到节点数组（纯函数，不修改输入）。
 */
export function reduce(nodes: ConversationNode[], event: SessionEvent): ConversationNode[] {
  switch (event.type) {
    case 'user/message':
      return [...nodes, { kind: 'user', seq: event.seq, text: textOf(event.data) }]

    case 'tool/call':
      return [
        ...nodes,
        {
          kind: 'tool',
          seq: event.seq,
          callId: event.data.call_id,
          name: event.data.name,
          args: event.data.arguments ?? '',
        },
      ]

    case 'tool/result': {
      let i = -1
      for (let k = nodes.length - 1; k >= 0; k--) {
        const n = nodes[k]
        if (n.kind === 'tool' && n.callId === event.data.call_id) {
          i = k
          break
        }
      }
      if (i < 0) return nodes
      const next = [...nodes]
      next[i] = {
        ...(next[i] as Extract<ConversationNode, { kind: 'tool' }>),
        result: textOf(event.data),
        isError: event.data.is_error ?? false,
      }
      return next
    }

    case 'assistant/message':
      return [...nodes, { kind: 'assistant', seq: event.seq, text: textOf(event.data.message) }]

    default:
      return nodes // 其它事件不产生节点
  }
}

/** 折叠整段事件序列（从空开始） */
export function foldEvents(events: SessionEvent[]): ConversationNode[] {
  let nodes: ConversationNode[] = []
  for (const e of events) nodes = reduce(nodes, e)
  return nodes
}

/** 计划模式状态（从会话事件折叠；纯函数，刷新/重连可恢复）。 */
export interface PlanModeState {
  active: boolean
  pending: boolean
  lastNotice: string
}

/** 从事件序列折叠计划模式状态（最后一条 plan/mode 生效；pending 仅来自运行中 `/plan` 提示）。 */
export function foldPlanMode(events: SessionEvent[]): PlanModeState {
  let active = false
  let lastNotice = ''
  for (const e of events) {
    if (e.type === 'plan/mode') {
      active = e.data?.active === true
    } else if (e.type === 'plan/notice') {
      lastNotice = String(e.data?.text ?? '')
    }
  }
  return { active, pending: false, lastNotice }
}

/** 子代理行（从父级会话的 subagent/catalog 与 subagent/start|end 折叠）。 */
export interface SubagentNode {
  id: string
  label: string
  mode: string
  status: 'running' | 'inactive'
  stopReason?: string
}

/** 从事件序列折叠子代理行（父级 catalog + 生命周期事件；不读子会话）。 */
export function foldSubagents(events: SessionEvent[]): SubagentNode[] {
  const rows = new Map<string, SubagentNode>()
  for (const e of events) {
    if (e.type === 'subagent/catalog') {
      const id = String(e.data?.child_id ?? '')
      if (!id) continue
      rows.set(id, {
        id,
        label: String(e.data?.label ?? ''),
        mode: String(e.data?.mode ?? 'continuable'),
        status: 'inactive',
      })
    } else if (e.type === 'subagent/start') {
      const id = String(e.data?.child_id ?? '')
      if (!id) continue
      const prev = rows.get(id)
      rows.set(id, {
        id,
        label: prev?.label ?? '',
        mode: prev?.mode ?? 'continuable',
        status: 'running',
      })
    } else if (e.type === 'subagent/end') {
      const id = String(e.data?.child_id ?? '')
      if (!id) continue
      const prev = rows.get(id)
      rows.set(id, {
        id,
        label: prev?.label ?? '',
        mode: prev?.mode ?? 'continuable',
        status: 'inactive',
        stopReason: String(e.data?.stop_reason ?? ''),
      })
    }
  }
  return [...rows.values()]
}
