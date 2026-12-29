/**
 * 轨迹面板的纯函数：事件 → 一行摘要；过滤。
 *
 * 设计：轨迹面板不是「对话视图」（那由 reducer.ts 折叠成气泡/卡片），
 * 而是**原始事件流水**。这里只做「把事件压成一行摘要」这种纯映射。
 */

export interface TraceRow {
  seq: number
  time: number
  type: string
  summary: string
}

function textOf(data: any): string {
  if (data == null) return ''
  if (typeof data === 'string') return data
  const msg = data.message !== undefined ? data.message : data
  const content = msg && msg.content !== undefined ? msg.content : data.content
  if (typeof content === 'string') return content
  if (!Array.isArray(content)) return ''
  return content
    .map((b: any) => (b && b.type === 'text' ? b.text ?? '' : ''))
    .filter((s: string) => s)
    .join('')
}

function clip(s: string, n = 60): string {
  if (!s) return ''
  const one = s.replace(/\s+/g, ' ').trim()
  return one.length > n ? one.slice(0, n) + '…' : one
}

/** 把一条 session 事件压成一行摘要（纯函数）。 */
export function summarizeEvent(ev: any): string {
  const t = ev && ev.type
  const d = (ev && ev.data) || {}
  switch (t) {
    case 'user/message':
      return `用户: ${clip(textOf(d))}`
    case 'assistant/message':
      return `助手: ${clip(textOf(d))}`
    case 'tool/call':
      return `工具调用 ${d.name || '?'}(${clip(String(d.arguments || ''), 60)})`
    case 'tool/result': {
      const err = d.is_error ? ' [错误]' : ''
      return `工具结果${err}: ${clip(textOf(d))}`
    }
    case 'assistant/attempt':
      return '尝试记录（assistant/attempt）'
    case 'turn/start':
      return '轮次开始'
    case 'turn/end': {
      const kind = (d.reason && d.reason.kind) || 'completed'
      return `轮次结束 (${kind})`
    }
    case 'step/start':
      return `步骤开始 (turn=${d.turn}, step=${d.step})`
    case 'step/end':
      return `步骤结束 (turn=${d.turn}, step=${d.step})`
    case 'system/message':
      return `系统提示 (${(textOf(d) || '').length} 字)`
    default:
      return String(t || '?')
  }
}

/** 事件数组 → 轨迹行数组（纯函数）。 */
export function traceRows(events: any[]): TraceRow[] {
  return events.map((ev) => ({
    seq: ev.seq,
    time: ev.time ?? 0,
    type: ev.type,
    summary: summarizeEvent(ev),
  }))
}

/** 按类型 / 文本过滤轨迹行（纯函数）。 */
export function filterRows(
  rows: TraceRow[],
  opts: { type?: string; text?: string },
): TraceRow[] {
  const type = (opts.type || '').trim()
  const text = (opts.text || '').trim().toLowerCase()
  return rows.filter((r) => {
    if (type && r.type !== type) return false
    if (text) {
      const hay = (r.type + ' ' + r.summary).toLowerCase()
      if (!hay.includes(text)) return false
    }
    return true
  })
}
