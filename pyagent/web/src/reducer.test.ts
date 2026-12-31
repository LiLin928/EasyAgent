import { describe, it, expect } from 'vitest'
import { reduce, foldEvents, foldPlanMode, foldSubagents, textOf, type ConversationNode } from './reducer'

function ev(type: string, seq: number, data: any) {
  return { type, seq, time: 0, data }
}

describe('reducer', () => {
  it('folds user + assistant messages', () => {
    const events = [
      ev('user/message', 1, { content: [{ type: 'text', text: 'hi' }] }),
      ev('assistant/message', 2, {
        message: { role: 'assistant', content: [{ type: 'text', text: 'hello' }] },
      }),
    ]
    const nodes = foldEvents(events)
    expect(nodes).toHaveLength(2)
    expect(nodes[0]).toMatchObject({ kind: 'user', text: 'hi' })
    expect(nodes[1]).toMatchObject({ kind: 'assistant', text: 'hello' })
  })

  it('tool result merges into its tool card', () => {
    const events = [
      ev('tool/call', 1, { call_id: 'c1', name: 'bash', arguments: '{"cmd":"ls"}' }),
      ev('tool/result', 2, { call_id: 'c1', content: [{ type: 'text', text: 'out' }], is_error: false }),
    ]
    const nodes = foldEvents(events)
    expect(nodes).toHaveLength(1)
    expect(nodes[0]).toMatchObject({ kind: 'tool', name: 'bash', result: 'out', isError: false })
  })

  it('non-surface events do not create nodes', () => {
    let nodes: ConversationNode[] = []
    nodes = reduce(nodes, ev('turn/start', 1, { turn: 1 }))
    nodes = reduce(nodes, ev('step/start', 2, { turn: 1, step: 1 }))
    nodes = reduce(nodes, ev('turn/end', 3, { turn: 1, reason: { kind: 'completed' } }))
    expect(nodes).toHaveLength(0)
  })

  it('is pure: same sequence → deep equal results (purity)', () => {
    const events = [
      ev('user/message', 1, { content: [{ type: 'text', text: 'a' }] }),
      ev('tool/call', 2, { call_id: 'x', name: 'read_file', arguments: '{}' }),
      ev('tool/result', 3, { call_id: 'x', content: [{ type: 'text', text: 'content' }], is_error: false }),
      ev('assistant/message', 4, { message: { content: [{ type: 'text', text: 'done' }] } }),
    ]
    const a = foldEvents(events)
    const b = foldEvents(events)
    expect(a).toEqual(b)
    // 且不修改输入
    expect(events).toHaveLength(4)
  })

  it('reduce does not mutate input array', () => {
    const base = [{ kind: 'user', seq: 1, text: 'x' }] as ConversationNode[]
    const snapshot = JSON.parse(JSON.stringify(base))
    const next = reduce(base, ev('user/message', 2, { content: [{ type: 'text', text: 'y' }] }))
    expect(base).toEqual(snapshot)
    expect(next).toHaveLength(2)
  })
})

describe('textOf', () => {
  it('handles UserMessage content array', () => {
    expect(textOf({ content: [{ type: 'text', text: 'a' }, { type: 'text', text: 'b' }] })).toBe('ab')
  })
})

describe('foldPlanMode', () => {
  it('defaults to inactive without plan/mode events', () => {
    expect(foldPlanMode([ev('user/message', 1, {})])).toEqual({ active: false, pending: false, lastNotice: '' })
  })

  it('folds plan/mode and plan/notice events (last wins)', () => {
    const events = [
      ev('plan/mode', 1, { active: true }),
      ev('plan/notice', 2, { kind: 'info', text: '已进入计划模式' }),
      ev('plan/mode', 3, { active: false }),
      ev('plan/mode', 4, { active: true }),
    ]
    expect(foldPlanMode(events)).toEqual({ active: true, pending: false, lastNotice: '已进入计划模式' })
  })

  it('plan events do not create conversation nodes', () => {
    const nodes = foldEvents([ev('plan/mode', 1, { active: true }), ev('plan/notice', 2, { text: 'x' })])
    expect(nodes).toHaveLength(0)
  })
})

describe('foldSubagents', () => {
  it('folds catalog + lifecycle into rows', () => {
    const events = [
      ev('subagent/catalog', 1, { child_id: 'c1', label: 'worker', mode: 'continuable' }),
      ev('subagent/start', 2, { child_id: 'c1' }),
      ev('subagent/catalog', 3, { child_id: 'c2', label: 'other', mode: 'continuable' }),
      ev('subagent/end', 4, { child_id: 'c1', stop_reason: 'completed' }),
    ]
    const rows = foldSubagents(events)
    expect(rows.map(r => r.id)).toEqual(['c1', 'c2'])
    expect(rows[0]).toMatchObject({ id: 'c1', label: 'worker', status: 'inactive', stopReason: 'completed' })
    expect(rows[1]).toMatchObject({ id: 'c2', label: 'other', status: 'inactive' })
  })

  it('marks running status between start and end', () => {
    const rows = foldSubagents([
      ev('subagent/catalog', 1, { child_id: 'c1', label: 'w' }),
      ev('subagent/start', 2, { child_id: 'c1' }),
    ])
    expect(rows[0].status).toBe('running')
  })
})
