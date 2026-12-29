# 模块 11：Web 服务与 UI（server + web）

- 目录：`src/server/` + `web/`
- 服务：`ctx.webServer`
- dsh 对应：`packages/host/webserver/`、`packages/api/gateway/`、`packages/client/`（大幅简化）

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| HTTP 路由与静态资源 | 业务逻辑（内核管） |
| SSE 推送会话事件 | 事件内容（session 管） |
| 审批请求的浏览器往返 | 审批决策（approval 管） |
| 前端状态折叠成对话视图 | 模型上下文 |

一句话：**把内核的事件流暴露给浏览器，并把用户的动作送回内核。**

---

## 2. 最核心的设计决定：浏览器收到的是原始事件

**常规做法**：后端算好"UI 状态"（消息列表、工具卡片），前端只渲染。

**dsh-lite 做法**：后端推送**原始会话事件**，前端自己折叠成视图。

```
后端：session.append('tool/call', ...) → emit('session/event')
        │
        ▼
SSE：data: {"type":"tool/call","seq":42,...}
        │
        ▼
前端：ConversationReducer.accept(event) → nodes[]
        │
        ▼
React 渲染
```

### 2.1 为什么这样做

| 收益 | 说明 |
|---|---|
| **模型与用户同源** | 两者从同一份事件推导，不可能不一致 |
| **重连天然正确** | 按 `seq` 补齐缺失事件即可 |
| **可回放** | 把事件序列存下来，前端能重建任意时刻的界面 |
| **前端无业务逻辑** | 只做"事件 → 视图"的纯折叠 |

### 2.2 代价

前端要理解事件语义。但因为只做**折叠**（不是推导业务规则），复杂度可控。

---

## 3. 后端结构

```
src/server/
├── index.ts        服务注册 + 启动
├── http.ts         HTTP 路由（Node 内置 http，不引框架）
├── sse.ts          SSE 订阅与心跳
├── routes/
│   ├── prompt.ts   POST /api/prompt
│   ├── session.ts  GET /api/session/:id
│   ├── events.ts   GET /api/events（SSE）
│   └── approval.ts POST /api/approval/:id
└── static.ts       静态资源（web/dist）
```

### 3.1 为什么用 Node 内置 http 而不是 Fastify

本项目的目标是**理解机制**。引入框架会多一层"魔法"，掩盖请求响应本身。Node 的 `http.createServer` 只有几百行就能支撑 SSE + JSON，且完全透明。

**这是有意的选择**，不是偷懒。

### 3.2 服务契约

```ts
// 对应 dsh: packages/host/webserver
export class WebServerService extends Service {
  constructor(ctx: Context, config: WebServerConfig) { super(ctx, 'webServer') }

  /** 注册路由；返回 disposer（注册即 effect） */
  route(method: 'GET' | 'POST', path: string, handler: RouteHandler): Disposable {
    return this.ctx.effect(() => {
      this.routes.push({ method, path, handler })
      return () => { this.routes = this.routes.filter(r => r !== handler) }
    }, `route(${method} ${path})`)
  }

  async start(): Promise<{ url: string }> {
    this.server = http.createServer((req, res) => this.dispatch(req, res))
    await new Promise<void>(resolve => this.server!.listen(this.config.port, this.config.host, resolve))
    return { url: `http://${this.config.host}:${this.config.port}` }
  }
}
```

---

## 4. API 设计

### 4.1 端点

| 方法 | 路径 | 用途 |
|---|---|---|
| `POST` | `/api/prompt` | 发送用户消息 |
| `GET` | `/api/events` | SSE：会话事件流 |
| `GET` | `/api/session` | 拉取当前会话全量事件（重连补全） |
| `POST` | `/api/approval/:id` | 回答审批请求 |
| `POST` | `/api/cancel` | 取消当前轮次 |
| `GET` | `/` | 静态页面 |

### 4.2 `POST /api/prompt`

```json
{ "text": "帮我看一下 package.json" }
```

```ts
handler: async (req, res) => {
  const { text } = await readJson(req)
  const agent = ctx.agents.get(config.agentId)!
  agent.followup(userMessage(text))
  res.writeHead(202).end()      // 返回"已入队"，不等模型回答
}
```

**关键：返回 202 而不是等完整个回答。** 回答通过 SSE 推送。为什么：

- 一次回答可能几分钟；
- 用户可能中途取消；
- 流式体验需要立即响应。

### 4.3 `GET /api/events`（SSE）

```ts
handler: async (req, res) => {
  res.writeHead(200, {
    'content-type': 'text/event-stream',
    'cache-control': 'no-cache',
    connection: 'keep-alive',
  })

  // 1. 先发基线：从 since 之后的所有事件
  const since = Number(new URL(req.url!, 'http://x').searchParams.get('since') ?? 0)
  for (const event of session.log.filter(e => e.seq > since)) {
    writeSse(res, 'event', event)
  }

  // 2. 再订阅增量
  const dispose = ctx.effect(() => {
    const listener = (s: Session, e: SessionEvent) => writeSse(res, 'event', e)
    ctx.on('session/event', listener)
    return () => ctx.off('session/event', listener)
  }, 'sse-subscribe')

  // 3. 心跳：穿透空闲的中间设备
  const heartbeat = setInterval(() => res.write(': ping\n\n'), 15_000)

  req.on('close', () => {
    clearInterval(heartbeat)
    void dispose()
  })
}
```

### 4.4 为什么用 `since` 参数做补全

```
前端重连：GET /api/events?since=42
  → 补发 seq > 42 的所有事件
  → 然后继续增量
```

**按 seq 补齐，不靠"整窗替换"**。因为事件是持久且有序的，只要外部记住已收到的 seq，补全就是确定的。

**这也是"日志是唯一真源"的直接收益**：重连不需要做状态同步协议。

---

## 5. 审批往返

审批是唯一需要**从后端主动推送到前端并等待回答**的流程。

```
工具 → ctx.approval.request()
        │
        ▼
  approval/request waterfall
        │
        ▼
  server 注册的应答者：
    1. 生成 approvalId，存入 pending Map
    2. 通过 SSE 推 { type: 'approval', id, subject, reason }
    3. 返回一个 Promise，挂在 pending 上
        │
        ▼
  前端弹窗 → POST /api/approval/:id { outcome: 'allowed-once' }
        │
        ▼
  server 解析 pending：resolve('allowed-once')
        │
        ▼
  服务返回 allowed-once → 工具执行
```

```ts
// server 侧应答者
ctx.on('approval/request', (req) => {
  const id = randomUUID()
  return new Promise<ApprovalOutcome>(resolve => {
    this.pending.set(id, resolve)
    this.broadcast({ type: 'approval', id, subject: req.subject, reason: req.reason })
    // 超时 → unavailable（fail-closed）
    setTimeout(() => {
      if (this.pending.delete(id)) resolve('unavailable')
    }, 5 * 60_000)
  })
})
```

**超时必须是 `unavailable`，不能是 `allowed-once`。** 这是最容易做错的地方：超时默认放行等于"没人管时自动同意"。

---

## 6. 前端结构

```
web/
├── index.html
├── vite.config.ts        Vite 8
├── src/
│   ├── main.tsx
│   ├── App.tsx
│   ├── api/
│   │   ├── sse.ts        EventSource 封装（含 since 重连）
│   │   └── http.ts
│   ├── model/
│   │   ├── reducer.ts    事件 → 对话节点（纯函数）
│   │   └── types.ts
│   └── ui/
│       ├── Conversation.tsx
│       ├── MessageNode.tsx
│       ├── ToolCard.tsx
│       ├── ApprovalDialog.tsx
│       └── StatusBar.tsx
└── package.json
```

### 6.1 折叠器：纯函数

```ts
// 对应 dsh: ConversationNodeDefinition 的简化版
export type ConversationNode =
  | { kind: 'user'; seq: number; text: string }
  | { kind: 'assistant'; seq: number; text: string; streaming?: boolean }
  | { kind: 'tool'; seq: number; callId: string; name: string; args: string; result?: string; isError?: boolean }

export function reduce(nodes: ConversationNode[], event: SessionEvent): ConversationNode[] {
  switch (event.type) {
    case 'user/message':
      return [...nodes, { kind: 'user', seq: event.seq, text: textOf(event.data) }]
    case 'tool/call':
      return [...nodes, {
        kind: 'tool', seq: event.seq,
        callId: event.data.callId, name: event.data.name, args: event.data.arguments,
      }]
    case 'tool/result': {
      const i = nodes.findLastIndex(n => n.kind === 'tool' && n.callId === event.data.callId)
      if (i < 0) return nodes
      const next = [...nodes]
      next[i] = { ...(next[i] as ToolNode), result: textOf(event.data), isError: event.data.isError }
      return next
    }
    case 'assistant/message':
      return [...nodes, { kind: 'assistant', seq: event.seq, text: textOf(event.data.message) }]
    default:
      return nodes      // 其它事件不产生节点
  }
}
```

**三个要点**：

1. **纯函数**：同样的事件序列必然得到同样的节点数组 → 可重放。
2. **`default` 返回原数组**：非表面事件（turn/start 等）不影响对话视图。
3. **`findLastIndex` 匹配 callId**：工具结果要合并回它的 call 卡片，而不是新起一个节点。

### 6.2 流式：两条路

```ts
// 用事件驱动的 useReducer
const [state, dispatch] = useReducer(
  (s, action) => action.type === 'event' ? reduce(s, action.event) : s,
  [] as ConversationNode[],
)
```

流式增量来自 `assistant/live-chunk`（server 把 `agent/assistant-stream` 转成带 `streaming: true` 的临时节点），落定后再被 `assistant/message` 替换。

**注意**：流式 chunk 是**瞬时**的，不持久。所以：

- 实时看到打字效果 → 靠 `live-chunk`；
- 刷新页面后 → 靠 `assistant/message` 里内嵌的 stream。

两者能对上，是因为 `assistant/message` 内嵌了完整流记录（对应 dsh 的设计）。

---

## 7. 时序

```mermaid
sequenceDiagram
  participant Browser
  participant Server
  participant Agent
  participant Session
  participant Approval

  Browser->>Server: GET /api/events?since=0
  Server->>Browser: SSE + 历史事件

  Browser->>Server: POST /api/prompt
  Server->>Agent: followup(msg)
  Server-->>Browser: 202

  Agent->>Session: append('user/message')
  Session->>Server: session/event
  Server->>Browser: SSE: user/message

  Agent->>Session: append('tool/call')
  Session->>Server: session/event
  Server->>Browser: SSE: tool/call（渲染工具卡片）

  Agent->>Approval: request()
  Approval->>Server: approval/request
  Server->>Browser: SSE: approval（弹窗）
  Browser->>Server: POST /api/approval/:id
  Server-->>Approval: 'allowed-once'
  Approval-->>Agent: allowed-once

  Agent->>Session: append('tool/result')
  Session->>Server: session/event
  Server->>Browser: SSE: tool/result（卡片更新）

  Agent->>Session: append('assistant/message')
  Session->>Server: session/event
  Server->>Browser: SSE: assistant/message（最终文本）
```

---

## 8. 安全：本实现的刻意收窄

**dsh 有完整的认证栅栏**（token → Cookie、Host/Origin 校验、`sec-fetch-site`）。本实现**简化为单机本地**：

| 方面 | 本实现 | 为什么可以简化 |
|---|---|---|
| 监听地址 | 强制 `127.0.0.1`，**拒绝 0.0.0.0** | 不暴露到网络 |
| 认证 | 启动时生成一次性 token，写入 Cookie | 防止同机其它网页 CSRF |
| Host 校验 | 必须为 `127.0.0.1` 或 `localhost` | 防 DNS rebinding |
| CORS | 不启用 | 不需要跨域 |

```ts
// 启动前校验
if (config.host !== '127.0.0.1' && config.host !== 'localhost') {
  throw new Error('dsh-lite only serves on loopback; refusing to bind ' + config.host)
}
```

**这条检查必须有**。dsh 也是"通配地址在 load 时直接拒绝"。

---

## 9. 错误处理

| 情形 | 行为 |
|---|---|
| SSE 客户端断开 | `req.on('close')` 中撤销订阅 |
| 前端 post 时 agent 正在跑 | 入队到 next-turn，返回 202 |
| 审批超时 | `unavailable` → 拒绝 |
| 路由未知 | 404 JSON |
| 请求体超大 | 413，限制 1MB |

---

## 10. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| Typert 类型图生成 RPC | 手写 6 个端点 |
| WebSocket 多路复用（`/api/remote.mux`） | SSE 单向 + POST 双向 |
| 57 个客户端插件、模块表 | 单一 React 应用 |
| Slots / keyed renderer | 直接组件 |
| 会话投影（`ctx.sessionProjections`） | 前端自己折叠 |
| 多会话管理 | 单会话 |
| 流式 chunk 二进制帧 | JSON |
| 完整认证栅栏 | 本地回环 + 一次性 token |

---

## 11. 验收标准

1. **对话闭环**：浏览器输入 → 看到用户消息、助手回答。
2. **工具卡片**：模型调用工具 → 出现卡片 → 结果显示在同一卡片。
3. **流式**：回答逐字出现，而非等完整后一次性出现。
4. **审批**：危险命令 → 弹窗 → 允许后执行；拒绝后工具返回被拒。
5. **重连补全**：断开 SSE 再连（带 `since`）→ 不丢事件、不重复渲染。
6. **刷新恢复**：刷新页面 → 从 `/api/session` 重建完整对话。
7. **回环限制**：`host=0.0.0.0` 启动 → **拒绝启动**。
8. **折叠器纯性**：同一事件序列两次 `reduce` → 结果深相等。

**第 5 与第 8 条是架构验证的关键**：它们证明"事件流 + 纯折叠"确实能替代状态同步协议。

---

## 12. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `ctx.webServer` | `packages/host/webserver/src/` |
| 回环限制 | `packages/bundle/web-app/cordis.patch.yml`（port/host 配置） |
| 认证栅栏 | `packages/client/connection/src/browser-auth.ts` |
| 事件推送 | `packages/api/session-controller/` |
| 前端折叠 | `packages/client/ui-conversation/` |
| 对话节点定义 | `ConversationNodeDefinition` |
| SSE（HMR） | `packages/client/hmr` |
