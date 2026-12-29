# 模块 11：Web 服务与 UI（server + web）

- 目录：`pyagent/server/` + `pyagent/web/`
- 服务：`ctx.web_server`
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

**pyagent 做法**：后端推送**原始会话事件**，前端自己折叠成视图。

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
浏览器渲染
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
pyagent/server/
├── __init__.py
├── fastapi_app.py    FastAPI 应用 + 路由注册
├── sse.py            SSE 订阅与心跳
├── routes/
│   ├── prompt.py     POST /api/prompt
│   ├── session.py    GET /api/session
│   ├── events.py     GET /api/events（SSE）
│   └── approval.py   POST /api/approval/{id}
└── static.py         静态资源（web/ 目录）
```

### 3.1 为什么用 FastAPI

- 环境已装 `fastapi 0.141` + `uvicorn 0.51`；
- SSE 用 `StreamingResponse` 即可，不引入额外依赖；
- 但**关键约定**：业务逻辑不在路由里，路由只是把 HTTP 翻译成 `ctx.*` 调用。

```python
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

def create_app(ctx: Context) -> FastAPI:
    app = FastAPI()

    @app.post("/api/prompt")
    async def prompt(req: PromptBody) -> dict:
        agent = ctx.agents.get(ctx.config.agent_id)
        agent.followup(user_message(req.text))
        return {"status": "queued"}           # 202 语义

    @app.get("/api/events")
    async def events(request: Request, since: int = 0):
        return StreamingResponse(sse_stream(ctx, since, request),
                                 media_type="text/event-stream")
    return app
```

### 3.2 服务契约

```python
# 对应 dsh: packages/host/webserver
class WebServerService(Service):
    def __init__(self, ctx: Context, config: "WebServerConfig") -> None:
        super().__init__(ctx, "web_server")
        self._routes: list[RouteDef] = []

    def route(self, method: str, path: str, handler: RouteHandler) -> Disposable:
        """注册路由；返回 disposer（注册即 effect）"""
        def execute():
            entry = RouteDef(method, path, handler)
            self._routes.append(entry)
            return lambda: self._routes.remove(entry)
        return self.ctx.effect(execute, f"route({method} {path})")

    async def start(self) -> str:
        self._app = create_app(self.ctx)
        server = uvicorn.Server(uvicorn.Config(self._app, host=self.config.host,
                                               port=self.config.port, log_level="info"))
        self._server = asyncio.create_task(server.serve())
        return f"http://{self.config.host}:{self.config.port}"
```

---

## 4. API 设计

### 4.1 端点

| 方法 | 路径 | 用途 |
|---|---|---|
| `POST` | `/api/prompt` | 发送用户消息（body 可带 `agent`） |
| `GET` | `/api/events?since=` | SSE：会话事件流（payload 带 `session_id`） |
| `GET` | `/api/session?agent=` | 拉取目标会话全量事件（重连补全） |
| `GET` | `/api/agents` | 列出已注册 agent（多智能体下拉用） |
| `GET` | `/api/trace?agent=` | 目标 agent 的上下文快照（`derive_messages`） |
| `POST` | `/api/approval/{id}` | 回答审批请求 |
| `POST` | `/api/cancel` | 取消目标轮次（body 可带 `agent`） |
| `GET` | `/` | 静态页面 |

### 4.1.1 多智能体（A / B，M10.5）

`--web` 启动时按 `agent_profiles.PROFILES` 建 A（文档）与 B（编码）两个 agent：
各自 `meta["cwd"]`、可见工具（A 无 bash）、scoped 系统提示（`PromptSection(scope=agent)`）。
互不干扰的实现要点：

- SSE 是全局总线：`session` 事件带 `session_id`、`assistant-chunk` / `approval` 带 `agent_id`；
  前端只处理当前选中 agent 的事件（按 id 过滤）
- `WebRuntime.agent(id=None)` / `session(id=None)` / `trace(id=None)` / `agent_ids()`：按 id 取目标
- 前端 `activeAgent` 下拉切换：`stream.close()` → 清状态 → 重新拉 `/api/session?agent=` → 重连 SSE
- 审批弹窗显示 `来自 {agent_id}`；`ApprovalRequest.agent_id` 由 pipeline 从 `run_ctx.agent.id` 取

### 4.2 `POST /api/prompt`

```json
{ "text": "帮我看一下 package.json" }
```

```python
async def prompt(req: PromptBody) -> dict:
    agent = ctx.agents.get(ctx.config.agent_id)
    agent.followup(user_message(req.text))
    return {"status": "queued"}
```

**关键：立即返回，而不是等完整回答。** 回答通过 SSE 推送。为什么：

- 一次回答可能几分钟；
- 用户可能中途取消；
- 流式体验需要立即响应。

### 4.3 `GET /api/events`（SSE）

```python
async def sse_stream(ctx: Context, since: int, request: Request):
    queue: asyncio.Queue[SessionEvent] = asyncio.Queue()

    # 1. 先发基线：从 since 之后的所有事件
    session = ctx.sessions.current
    for event in session.log:
        if event.seq > since:
            yield format_sse(event)

    # 2. 再订阅增量
    dispose = ctx.on("session/event", lambda s, e: queue.put_nowait(e))
    try:
        while not await request.is_disconnected():
            try:
                event = await asyncio.wait_for(queue.get(), timeout=15)
                yield format_sse(event)
            except asyncio.TimeoutError:
                yield ": ping\n\n"      # 心跳：穿透空闲中间设备
    finally:
        dispose()

def format_sse(event: SessionEvent) -> str:
    import json
    payload = json.dumps(event_to_dict(event), ensure_ascii=False)
    return f"event: session\ndata: {payload}\n\n"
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
    1. 生成 approvalId，存入 pending dict
    2. 通过 SSE 推 { type: 'approval', id, subject, reason }
    3. 返回一个 asyncio.Future，挂在 pending 上
        │
        ▼
  前端弹窗 → POST /api/approval/{id} { outcome: 'allowed-once' }
        │
        ▼
  server 解析 pending：future.set_result('allowed-once')
        │
        ▼
  服务返回 allowed-once → 工具执行
```

```python
# server 侧应答者
pending: dict[str, asyncio.Future[ApprovalOutcome]] = {}

async def on_approval_request(req: ApprovalRequest, next):
    fut: asyncio.Future[ApprovalOutcome] = asyncio.get_running_loop().create_future()
    pending[str(req.id)] = fut
    broadcast({"type": "approval", "id": str(req.id),
               "subject": req.subject, "reason": req.reason})
    try:
        return await asyncio.wait_for(fut, timeout=5 * 60)
    except asyncio.TimeoutError:
        return "unavailable"           # 超时必须是 unavailable，不能是 allowed-once
    finally:
        pending.pop(str(req.id), None)

@app.post("/api/approval/{approval_id}")
async def answer_approval(approval_id: str, body: ApprovalBody) -> dict:
    fut = pending.get(approval_id)
    if fut and not fut.done():
        fut.set_result(body.outcome)
    return {"ok": True}
```

**超时必须是 `unavailable`，不能是 `allowed-once`。** 这是最容易做错的地方：超时默认放行等于"没人管时自动同意"。

---

## 6. 前端结构

```
pyagent/web/
├── index.html
├── style.css
└── app.js          （原生 JS，无构建步骤）
```

### 6.1 折叠器：纯函数（JS）

```js
// 对应 dsh: ConversationNodeDefinition 的简化版
// 纯函数：同样事件序列 → 同样节点数组
function reduce(nodes, event) {
  switch (event.type) {
    case 'user/message':
      return [...nodes, { kind: 'user', seq: event.seq, text: textOf(event.data) }];
    case 'tool/call':
      return [...nodes, {
        kind: 'tool', seq: event.seq,
        callId: event.data.call_id, name: event.data.name, args: event.data.arguments,
      }];
    case 'tool/result': {
      let i = -1;
      for (let k = nodes.length - 1; k >= 0; k--) {
        if (nodes[k].kind === 'tool' && nodes[k].callId === event.data.call_id) { i = k; break; }
      }
      if (i < 0) return nodes;
      const next = [...nodes];
      next[i] = { ...next[i], result: textOf(event.data), isError: event.data.is_error };
      return next;
    }
    case 'assistant/message':
      return [...nodes, { kind: 'assistant', seq: event.seq, text: textOf(event.data.message) }];
    default:
      return nodes;       // 其它事件不产生节点
  }
}
```

**三个要点**：

1. **纯函数**：同样的事件序列必然得到同样的节点数组 → 可重放。
2. **`default` 返回原数组**：非表面事件（turn/start 等）不影响对话视图。
3. **倒序找 `callId`**：工具结果要合并回它的 call 卡片，而不是新起一个节点。

### 6.2 SSE 订阅与重连

```js
let lastSeq = 0;
let source;

function connect() {
  source = new EventSource(`/api/events?since=${lastSeq}`);
  source.addEventListener('session', (e) => {
    const event = JSON.parse(e.data);
    if (event.seq <= lastSeq) return;    // 去重
    lastSeq = event.seq;
    nodes = reduce(nodes, event);
    render(nodes);
    if (event.type === 'approval' || event.type === 'approval/request') showApproval(event);
  });
  source.onerror = () => {
    source.close();
    setTimeout(connect, 1000);            // 退避重连
  };
}
```

**关键**：重连时带 `since=lastSeq`，只补新事件；`seq <= lastSeq` 的事件去重。因为**事件持久且有序**，补全就是确定的。

### 6.3 流式：两条路

```js
// 用事件驱动的 reduce
source.addEventListener('assistant-chunk', (e) => {
  const chunk = JSON.parse(e.data);
  appendStreamingText(nodes, chunk.text);   // 临时节点，streaming: true
});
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
  Browser->>Server: POST /api/approval/{id}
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

```python
# 启动前校验
if config.host not in ("127.0.0.1", "localhost"):
    raise ValueError(f"pyagent only serves on loopback; refusing to bind {config.host}")
```

**这条检查必须有**。dsh 也是"通配地址在 load 时直接拒绝"。

---

## 9. 错误处理

| 情形 | 行为 |
|---|---|
| SSE 客户端断开 | `request.is_disconnected()` 成立 → 结束流、撤销订阅 |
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
| 57 个客户端插件、模块表 | 单一静态页面 |
| Slots / keyed renderer | 直接 DOM 渲染 |
| 会话投影（`ctx.sessionProjections`） | 前端 JS 自己折叠 |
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
