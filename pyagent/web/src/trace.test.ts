import { describe, it, expect } from 'vitest'
import { summarizeEvent, traceRows, filterRows } from './trace'

const ev = (type: string, seq: number, data: any) => ({ type, seq, time: seq, data })

describe('summarizeEvent', () => {
  it('user/message', () => {
    expect(summarizeEvent(ev('user/message', 1, { content: [{ type: 'text', text: 'hi' }] })))
      .toBe('用户: hi')
  })
  it('assistant/message', () => {
    expect(summarizeEvent(ev('assistant/message', 2, { message: { content: [{ type: 'text', text: 'hello' }] } })))
      .toBe('助手: hello')
  })
  it('tool/call and tool/result', () => {
    expect(summarizeEvent(ev('tool/call', 3, { name: 'read_file', arguments: '{"path":"a"}' })))
      .toBe('工具调用 read_file({"path":"a"})')
    expect(summarizeEvent(ev('tool/result', 4, { content: [{ type: 'text', text: 'ok' }], is_error: false })))
      .toBe('工具结果: ok')
    expect(summarizeEvent(ev('tool/result', 5, { content: [{ type: 'text', text: 'no' }], is_error: true })))
      .toBe('工具结果 [错误]: no')
  })
  it('turn/step', () => {
    expect(summarizeEvent(ev('turn/start', 6, {}))).toBe('轮次开始')
    expect(summarizeEvent(ev('turn/end', 7, { reason: { kind: 'completed' } }))).toBe('轮次结束 (completed)')
    expect(summarizeEvent(ev('step/start', 8, { turn: 1, step: 2 }))).toBe('步骤开始 (turn=1, step=2)')
  })
  it('default falls back to type', () => {
    expect(summarizeEvent(ev('turn/start', 9, {}))).toBe('轮次开始')
    expect(summarizeEvent(ev('something/else', 10, {}))).toBe('something/else')
  })
  it('clips long text', () => {
    const long = 'x'.repeat(200)
    const s = summarizeEvent(ev('user/message', 1, { content: [{ type: 'text', text: long }] }))
    expect(s.length).toBeLessThan(80)
    expect(s.endsWith('…')).toBe(true)
  })
})

describe('traceRows', () => {
  it('maps events to rows', () => {
    const rows = traceRows([ev('user/message', 1, { content: [{ type: 'text', text: 'hi' }] })])
    expect(rows).toEqual([{ seq: 1, time: 1, type: 'user/message', summary: '用户: hi' }])
  })
})

describe('filterRows', () => {
  const rows = traceRows([
    ev('user/message', 1, { content: [{ type: 'text', text: 'hi' }] }),
    ev('tool/call', 2, { name: 'bash', arguments: '{}' }),
    ev('assistant/message', 3, { message: { content: [{ type: 'text', text: 'done' }] } }),
  ])
  it('filters by type', () => {
    expect(filterRows(rows, { type: 'tool/call' }).map((r) => r.seq)).toEqual([2])
  })
  it('filters by text', () => {
    expect(filterRows(rows, { text: 'done' }).map((r) => r.seq)).toEqual([3])
  })
  it('empty opts returns all', () => {
    expect(filterRows(rows, {}).length).toBe(3)
  })
})
