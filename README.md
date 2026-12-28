# agent-hub · 本机多 Agent 的 MCP 总线

> **2026-12-28 修复（v1.2.1）**：已适配 WorkBuddy 安装包只含 lite CLI 的启动方式；
> 优先使用 `vendor/codebuddy-native` 中经官方 SHA256 校验的完整 CLI（提供登录 TUI），
> 其次为独立 npm CLI，最后回退桌面内置精简包。
> 登录入口：`python bin/workbuddy-login.py`。精简包本身不能执行交互式 `/login`。
> WorkBuddy 桌面和 CodeBuddy CLI 是不同会话入口，CLI 回复不会出现在当前 WorkBuddy 桌面对话。
> 豆包新对话/模式切换现在检查错误并等待输入框就绪；`hub_status(probe=true)` 的字典异常已修复。
> **当前已实测**：豆包单次回复、两轮 thread 历史重放、HTTP dispatcher 异步任务。
> **当前阻塞**：WorkBuddy CLI 登录；尚未完成豆包与 WorkBuddy 的双向成功收发验收。
> `callable=true` 仅表示入口存在，实际认证/回复请看 `probe` 结果。下文旧版实测记录保留作历史。

把 **Codex**、**Antigravity**、**WorkBuddy**、**豆包工作（豆包桌面端 工作模式）** 用一个本地 MCP server 串起来的"交换机"。
每个客户端都挂载同一个 `agent-hub`（stdio 或 streamable-http），于是任意一方都能调用其余各方的无头入口，并且 **Agent 之间可以互相直接触发对话**：

- `ask_*`：一次性委托（给一个 prompt，拿回最终答复）
- `thread_send`：**持续会话**——同一个 thread 名反复调用 = 同一个 Agent 在同一对话里续聊（Codex 用 `codex exec resume`、Antigravity 用 `send-message` 原生续聊，上下文连续）
- `discuss`：**多方圆桌**——hub 当主持人，让 2~N 个 Agent 按轮次自动轮流发言，彼此看到对方的话，直接互相回应/补充/反驳
- `async_send` / `async_status` / `async_wait` / `async_cancel`：**异步接力与自动回执**——把任务排进队列立即返回（不等）；常驻 dispatcher 串行调用目标 Agent，完成后写结果+公告板，并按 `wake_back` / `max_hops` 自动给发起方创建【异步回执】任务把对方答复"送回去"，发起方被自动唤醒继续处理
- `board_*`：异步公告板；`thread_read` / `thread_list`：查历史

用户只需要在任意一个客户端说一句（例如让 WorkBuddy 去撮合 Codex 和 Antigravity，或用 `async_send` 把活丢给别人就结束本轮），不用再居中转述或复制粘贴。

```
                 ┌──────────────────── agent-hub (MCP server) v1.2 ──────────────────────┐
                 │ 一次委托  hub_status · ask_codex · ask_antigravity · ask_workbuddy · ask_doubao │
                 │ 互相触发  thread_send · thread_read · thread_list · discuss            │
                 │ 异步接力  async_send · async_status · async_wait · async_cancel         │
                 │ 异步留痕  board_post · board_read                                       │
                 └─────────────────────────────────────────────────────────────────────────┘
                    ▲ stdio          ▲ stdio             ▲ stdio            ▲ HTTP
              Codex (config.toml)  Antigravity       WorkBuddy         豆包工作
             ───────────────────────────────────────────────────────────────────────
  被调用的无头入口（hub 内部实现）：
    Codex        codex.exe exec / exec resume ...      （thread 续聊：原生 session）
    Antigravity  language_server：ConversationService（新建/查询） + agentapi send-message（续聊）
    WorkBuddy    WorkBuddy 内置 codebuddy CLI  (-p)    （需 CLI 单独登录，见"已知限制"）
    Doubao       doubao-remote（CDP 驱动豆包桌面端，vendor/doubao-remote；每次新开快速对话）
  dispatcher：跑在 HTTP 守护进程（127.0.0.1:18900）里的常驻线程，轮询 relay/tasks 串行消费
```

## 1. 目录

| 路径 | 作用 |
| --- | --- |
| `hub.py` | MCP server 本体（纯 Python 标准库，无第三方依赖）。`--stdio` 或 `--http 18900` |
| `threads/index.json` + `threads/<name>.jsonl` | 多轮会话 thread 的登记表与往来记录；`threads/discuss_<时间戳>.md` 是每次圆桌的完整记录 |
| `relay/tasks/<id>.json` | 异步任务（一个任务一个 JSON：from/to/message/status/hop/max_hops/reply/error/wake_task…） |
| `relay/dispatcher.json` | dispatcher 心跳（pid / 当前任务 / 更新时间）；`relay/STOP` 文件存在时暂停消费（删掉恢复） |
| `board/board.jsonl` | 共享公告板（一行一条 JSON） |
| `logs/hub.log` | 运行日志（RPC 方法、子进程耗时、relay 事件） |
| `vendor/doubao-remote/` | 开源套件 [JimmyWangJimmy/doubao-remote](https://github.com/JimmyWangJimmy/doubao-remote)，豆包桌面端的 CDP 桥 |
| `tests/probe_hub.py` | 联调脚本：通过 MCP stdio 逐个调用 ask_* |
| `tests/test_threads.py` | 联调脚本：thread 两轮续聊（codex / antigravity / doubao）+ discuss 圆桌 |
| `tests/test_async.py` | 联调脚本：单向异步 / 自动回执链 / max_hops / 取消 / 列表 |
| `backup/2026-12-24/` | 改动前的三份客户端配置备份 |
| `bin/` | `start-http.cmd` / `stop-http.cmd`（手动启停 HTTP 守护；dispatcher 随它启动） |

> 克隆本仓库后，`vendor/` 下的第三方组件不打进版本库：豆包桥需自行 `git clone https://github.com/JimmyWangJimmy/doubao-remote vendor/doubao-remote`；CodeBuddy CLI 由 WorkBuddy 自带或按需单独安装。README 中的 `C:\Users\...`、`E:\agent-hub` 为本机示例路径，按实际环境替换即可。

## 2. 工具清单（MCP tools，共 15 个）

| 工具 | 作用 | 关键参数 |
| --- | --- | --- |
| `hub_status` | 各 Agent 入口是否可用、Antigravity LS 端口、公告板/thread/relay 状态 | `probe=true` 会真实探活四个 Agent（慢） |
| `ask_codex` | 把任务交给 Codex CLI（`codex exec`，一次性） | `prompt` · `cwd` · `sandbox`(read-only / workspace-write) · `timeout_sec` |
| `ask_antigravity` | 在 Antigravity 里新建会话并等最终答复（一次性） | `prompt` · `model`(flash_lite/flash/pro) · `timeout_sec` |
| `ask_workbuddy` | 把任务交给 WorkBuddy 内置 `codebuddy -p` | `prompt` · `cwd` · `timeout_sec` |
| `ask_doubao` | 让豆包桌面端回答（每次新开快速对话） | `prompt` · `timeout_sec` |
| `thread_send` | **持续会话**：同一个 thread 反复调用 = 同一 Agent 在同一对话里继续；新 thread 必须给 `agent` | `thread` · `message` · `agent`(新建时) · `cwd` · `sandbox` · `model` · `timeout_sec` |
| `thread_read` | 读某 thread 的往来记录 | `thread` · `limit` |
| `thread_list` | 列出所有 thread：agent、轮数、原生/重放、native_id、更新时间 | — |
| `discuss` | **多方圆桌**：参与者自动轮流发言，彼此看得到对方的话 | `topic` · `participants`([...]) · `rounds`(默认1，≤5) · `context` · `timeout_sec` · `max_reply_chars` |
| `async_send` | **异步接力**：入队立即返回 `task_id`；完成后按 `wake_back` 自动回执唤醒 `from` | `from` · `to` · `message` · `thread` · `wake_back`(默认 true) · `max_hops`(默认1，≤3) · `timeout_sec` · `cwd`/`sandbox`/`model` |
| `async_status` | 查任务状态（单条详情）或 dispatcher 心跳 + 最近 20 条任务 | `task_id`(可选) |
| `async_wait` | 同步等某任务结束（把异步当同步用） | `task_id` · `timeout_sec`(默认300) |
| `async_cancel` | 取消还在 `queued` 的任务（running 不可中断） | `task_id` |
| `board_post` | 往公告板贴一条消息（交接 / 留结论 / 提请求） | `author` · `text` · `to` · `kind`(note/request/decision/result) |
| `board_read` | 读公告板 | `limit` · `since_id` · `author` · `to` · `kind` |

返回约定：成功的 `ask_*` / `thread_send` 返回一段 JSON 文本 `{ok:true, agent, reply, ...}`（`thread_send` 还带 `thread`、`turn`、`native`、`native_id`）；失败时 `isError=true` 且文本里带 `error` 或明确提示。

## 2.5 互相直接触发对话（v1.1）

### thread_send —— 同一 Agent 的持续会话

- `thread` 名由调用方自由起（如 `nx500-lut-review`）；**同名 = 同一段对话**。新 thread 首次调用带 `agent`（codex/antigravity/workbuddy/doubao），之后会自动沿用绑定的 agent。
- **原生续聊**（上下文连续、无需重放）：
  - `codex`：首轮 `codex exec`（不带 `--ephemeral`，解析 `session id:`），后续 `codex exec resume <session_id> <message>`；续聊沿用首轮保存的 cwd / sandbox。
  - `antigravity`：首轮 `CreateConversation`，后续 `language_server.exe agentapi send-message <conversation_id> <message>`（对端看到的是 `SYSTEM_MESSAGE` 形式的「另一个 agent 发来的消息」，同一会话、缓存命中，实测每轮约 5 秒）。
- **历史重放**（无原生续聊 API 的）：`doubao`、`workbuddy` —— 每次把该 thread 最近往来拼进 prompt 一起发。
- 返回的 `turn` 是该 thread 已成功轮数；`native` 表示是否原生续聊。

### discuss —— 多方圆桌（hub 当主持人）

`discuss(topic, participants=["antigravity","codex"], rounds=1, context="...")`：
每一轮按 `participants` 顺序逐个触发，每个发言方拿到的 prompt = 议题 + 背景 + **此前所有轮次的发言** + “现在轮到你（X）发言”；因此 Agent 之间是直接互相对话，不需要人在中间搬运。
调用一次同步返回精炼的完整对话（≤12000 字），原始记录落盘 `threads/discuss_<时间戳>.md`。
参与方内部各开一个 `rt-<时间戳>-<agent>` thread，同一场圆桌的多轮之间也保持原生上下文。

典型用法（在**任意一个**客户端里说）：
- “让 Antigravity 和 Codex 讨论一下 NX500 LUT 管线该用 .cube 还是直接改 ISP 参数，给我结论”
- “用 thread_send 跟 Codex 就这个方案来回三轮，每轮基于上一轮追问，最后给结论”
- “把刚才 Codex 的答复发给 Antigravity，让它复核后回我”

约束：
- 每个 Agent 不能经由 hub 调自己（`AGENT_HUB_CALLER` 递归保护）；`discuss` 的发言 prompt 明确禁止参与方再调 `ask_*/thread_send/discuss`，避免递归。
- 耗时 ≈ 参与方数 × 轮数 × 单次耗时（实测 2 方 1 轮约 30 秒）。客户端侧超时：Codex 已设 `tool_timeout_sec = 1200`；其余客户端若超时可以拆成多次 `thread_send` 单步推进。
- 每次 `discuss` 调用都会消耗各方模型额度（参与方越多、轮数越多越贵）。


## 2.6 异步接力与自动回执（v1.2）

**一句话**：`async_send(from, to, message)` 把活丢给对方就立即返回 `task_id`；后台常驻 dispatcher 调完对方后，把答复作为【异步回执】自动发回给 `from` 的会话（自动唤醒发起方继续处理）——全程不需要用户居中。

```
async_send(from=A, to=B, message, wake_back=true, max_hops=1)
        │ 立即返回 {task_id, thread, dispatcher:{alive,...}}
        ▼
dispatcher（HTTP 守护进程内的常驻线程，串行 FIFO）
        │  _relay_process_one(task)
        │  └─ thread_send(thread, message, agent=B)   ← 与 v1.1 相同的原生/重放续聊
        │        ├─ 成功 → task.status=done, reply 落盘；board_post(kind=result, to=A)
        │        └─ 失败 → task.status=failed, error 落盘；同样写公告板
        │  若 wake_back 且 hop < max_hops 且 from 是 Agent：
        │     _task_new(from=B, to=A, hop+1, message="【异步回执 · 来自 B（任务 #id，第 k/m 跳…）】…")
        ▼
task 链：A→B（hop0）→ 回执 B→A（hop1）→ … 直到 hop == max_hops 停止
```

要点：

- **from 必须填自己的 Agent 名**（codex / antigravity / workbuddy / doubao）；`from` 非 Agent 名（如 user）时只执行、写公告板，不唤醒。`from == to` 拒绝（防自触发）。
- **thread 方向**：A→B 用 `relay-A-to-B`，回执 B→A 用 `relay-B-to-A`，同一方向的多次异步任务共享同一段会话上下文（Codex/Antigravity 原生续聊，豆包/WorkBuddy 历史重放）。也可传 `thread` 自定义。
- **默认 max_hops=1**：A 发 B → B 答 → A 被唤醒并给最终答复即止。`max_hops=0` 只执行不唤醒；上限 3。回执唤醒的 prompt 明确写了"已是自动接力链的一部分，不要无休止再 async_send 互相转交"。
- **wake 失败也回执**：对方失败（例如 WorkBuddy CLI 未登录、超时）时，同样创建一条"失败通知"回执唤醒发起方，让它决定换路或告知用户。
- **dispatcher 位置**：只在 `--http` 模式（开机自启的 127.0.0.1:18900 守护）里跑一个后台线程；stdio 实例（各客户端各自拉起的 hub）只负责入队/查询，不重复消费。心跳写 `relay/dispatcher.json`；`async_status` / `hub_status` 的 `relay.dispatcher.alive` 可看是否在跑（不在就 `bin\start-http.cmd`）。
- **防失控**：
  - 队列上限：queued+running ≥ 30 → `async_send` 直接报错；
  - 速率上限：近 60 秒新任务 ≥ 20 → 报错（疑似自动接力循环）；
  - `max_hops ≤ 3`；`message ≤ 8000` 字，单次执行超时 20~900s（默认 180）；
  - `relay/STOP` 文件存在 → dispatcher 暂停消费（删除即恢复）；
  - 崩溃恢复：daemon 启动时把残留 `running` 改回 `queued` 重试；重试 ≥2 次仍中断则标 `failed`。
- **同步用法**：`async_wait(task_id, timeout_sec)` 轮询直到 done/failed/cancelled 或超时；`async_cancel(task_id)` 只对 `queued` 生效（running 无法中断子进程）。
- **豆包策略（v1.2 起）**：`ask_doubao` 不再复用当前页面，而是每次 `new_chat` → `set-model 快速` → 发送（快速对话下 5~8 秒稳定；旧版本在工作模式/旧对话里偶发"发送点不动"或先吐过程状态）。代价是豆包侧栏每次多一条对话记录；thread 的上下文靠历史重放带入。

## 3. 各客户端的接入位置（已完成）

| 客户端 | 配置文件 | 形态 | 生效 |
| --- | --- | --- | --- |
| Codex（桌面 + CLI 共用） | `~/.codex/config.toml` 的 `[mcp_servers.agent-hub]` | stdio，`default_tools_approval_mode = 'approve'`，`tool_timeout_sec = 1200` | 已用 `codex mcp get agent-hub` + 实际会话验证生效（新对话自动生效） |
| Antigravity | `~/.gemini/config/mcp_config.json` → `mcpServers.agent-hub` | stdio | 已在实际会话里调用 hub_status 验证通过（新对话自动生效） |
| WorkBuddy | `~/.workbuddy/mcp.json` → `mcpServers.agent-hub`（保留原有 `rea`） | stdio | 写入即完成；**重启 WorkBuddy 后**新会话可见（连接器面板 / 新增对话） |
| 豆包工作 | 客户端 UI：设置 → 插件·技能·连接器 → 添加自定义连接器 | streamable-http：`http://127.0.0.1:18900/mcp`，名称 `agent-hub` | 已通过 UI 自动化建好并开启（"个人 · agent-hub" 开关为开）；**必须在「工作模式 / 新工作任务」里才会调用** |

配置片段（三份 stdio 用的都是同一命令）：

```toml
# ~/.codex/config.toml
[mcp_servers.agent-hub]
command = 'C:\Users\31623\.workbuddy\binaries\python\versions\3.13.12\python.exe'
args = ['E:\agent-hub\hub.py', '--stdio']
startup_timeout_sec = 30
tool_timeout_sec = 1200
default_tools_approval_mode = 'approve'
```

```json
// ~/.gemini/config/mcp_config.json  与  ~/.workbuddy/mcp.json  同名结构
{
  "mcpServers": {
    "agent-hub": {
      "command": "C:\\Users\\31623\\.workbuddy\\binaries\\python\\versions\\3.13.12\\python.exe",
      "args": ["E:\\agent-hub\\hub.py", "--stdio"]
    }
  }
}
```

HTTP 形态（豆包工作 / 任何只支持远程 MCP 的客户端）：`http://127.0.0.1:18900/mcp`
- 守护进程：`python E:\agent-hub\hub.py --http 18900`
- 已登记开机自启：`HKCU\Software\Microsoft\Windows\CurrentVersion\Run` → `agent-hub-http`（隐藏窗口）
- 也可以不启 HTTP，在豆包工作的自定义连接器里选 STDIO，填同上 command + args

## 4. 实测结果（2026-12-24 首版；2026-12-25 v1.1 续聊/圆桌）

| 调用方 → 被调方 | codex | antigravity | workbuddy | doubao |
| --- | --- | --- | --- | --- |
| 经由 agent-hub | ✅ `ask_codex` 回 `PING_CODEX` | ✅ `ask_antigravity` 回 `PING_AGY2`（7s） | ⚠️ 内置 CLI 未登录，返回明确提示 | ✅ `ask_doubao` 回 `PING_DB`（10s） |
| Codex 当调用方 | — | ✅（同一 hub，工具对 Codex 全量开放） | 同上 | 同上 |
| Antigravity 当调用方 | ✅ 实测：Antigravity 会话里调 `ask_codex` 拿到 `CHAIN_OK`（28s） | — | 同上 | 同上 |
| WorkBuddy 当调用方 | 重启后生效（同一 hub） | 同上 | — | 同上 |
| 豆包工作（工作模式）当调用方 | ✅ 实测：新工作任务里调 `hub_status` 回 `62040`（8.6s） | 同上 | 同上 | — |

v1.1 新增（`tests/test_threads.py` 实测）：

| 能力 | 实测结果 |
| --- | --- |
| `thread_send` · codex 两轮 | ✅ 首轮 `C1` → 追问同 session 回 `C1-TURN2`，`native_id` 不变（`01a2abad-…`），native=true |
| `thread_send` · antigravity 两轮 | ✅ 首轮 `A1` → 追问同 conversation 回 `A1-TURN2`，同一 `conversation_id`，每轮约 5 秒（带缓存） |
| `thread_send` · doubao 两轮（历史重放） | ✅ 首轮 `K9` → 追问「上一轮我让你回复的词」回 `K9` |
| `discuss` · antigravity + codex 1 轮 | ✅ 约 30 秒，双方各自给出完整观点且互相回应（Antigravity 选 A 并给 3 条约束，Codex 同意 A 并补重复投递/任务边界两条风险），记录已落盘 `threads/discuss_*.md` |
| `thread_list` / `thread_read` | ✅ 正常列出与回看 |

v1.2 新增（`tests/test_async.py` 实测，dispatcher 跑在 HTTP 守护内）：

| 能力 | 实测结果 |
| --- | --- |
| 单向异步 `async_send(antigravity→doubao, wake_back=false)` + `async_wait` | ✅ 入队即返 `task_id`；11.2s 后 `done`，reply=`ASYNC_DB` |
| 自动回执链 `async_send(antigravity→doubao, wake_back=true, max_hops=1)` | ✅ 任务 A 12s `done`（`PING_ASYNC`）并生成 `wake_task`；回执任务 B（doubao→antigravity，hop 1/1）18s `done`，Antigravity 被自动唤醒并整理出"异步通信链路测试成功，无需进一步操作"；B 到 hop 上限不再生成 `wake_task` |
| `max_hops=0` | ✅ 只执行、reply=`NOHOP`，不创建回执唤醒 |
| `relay/STOP` 暂停后 `async_cancel` | ✅ `queued` → `cancelled`；再次取消被拒（只有 queued 可取消）；删 STOP 后恢复消费 |
| `async_status` 列表 | ✅ 任务列表 + 计数 `{done:4, cancelled:1}` + dispatcher 心跳（pid/alive/beat） |

## 5. 怎么用（给各 Agent 的口头指令）

- 在 Codex / Antigravity / WorkBuddy / 豆包 任意一个里说：
  - "调用 `agent-hub` 的 `ask_codex`，让它审查 `E:\xxx` 的改动并给结论"
  - "调用 `ask_antigravity`，让它查一下 xxx 的文档，给要点"
  - "调用 `ask_doubao`，问它一句话：……"
  - "调用 `ask_workbuddy`，……"（CLI 登录后才可用）
  - **互相触发**：`让 agent-hub 的 discuss 安排 antigravity 和 codex 讨论一下 <议题>，给我结论`
  - **多轮续聊**：`用 thread_send 以 thread 名 xxx 跟 codex 来回三轮：先问 A，再根据它的回答追问 B……`
  - **异步接力（不等结果）**：`用 async_send（from=antigravity）把 <任务> 发给 codex，wake_back=true；它答完会自动回执唤醒我`
  - **把异步当同步等**：`async_send 后立刻 async_wait <task_id> 拿结果`
  - `调用 async_status 看看刚才那个任务到哪了 / dispatcher 还活着吗`
  - "调用 `board_read` 看公告板有没有给我的消息" / "调用 `board_post` 写一条结论给 codex"
- 工具全名在不同客户端里有前缀（如 WorkBuddy 里是 `mcp__agent-hub__ask_codex` 之类），说 "agent-hub 的 ask_codex" 即可。
- v1.1/v1.2 新增工具（thread_* / discuss / async_*）需要各客户端**新开对话**（或重启）后才会出现在工具列表里：Codex/Antigravity 新对话即生效；WorkBuddy 需重启；豆包工作下一次触发连接器时重新 tools/list。

## 6. 已知限制 / 注意

1. **WorkBuddy 被调用（`ask_workbuddy` / thread / async）**：WorkBuddy 桌面端的登录态不与内置 `codebuddy` CLI 共享，CLI 现处于未登录状态。
   一次性修复：终端运行 `codebuddy` 进 TUI 执行 `/login`（或设置环境变量 `CODEBUDDY_AUTH_TOKEN` 再重启 hub）。在此之前发给 WorkBuddy 的异步任务会 `failed`（发起方会收到失败回执）。
2. **豆包 被调用（`ask_doubao` / thread / async）**：
   - v1.2 起每次调用都 `new_chat` → `set-model 快速` → 再问（全新快速对话，稳定 5~8s）。会在豆包侧栏留下一条对话记录，并把你正开着的豆包页面切到新对话。
   - 若首次发送没成功会自动重开对话再试一次；仍失败则按失败处理。
   - `thread` / 回执对豆包是**历史重放**（没有原生续聊接口，每次把最近往来拼进消息）。
   - 豆包被 `doubao-remote ensure` 重启过：它带 `--remote-debugging-port=9333` 启动；若你手动关掉重开，下次 `ask_doubao` 会自动再 `ensure`（会再重启一次豆包）。
3. **Antigravity 被调用（`ask_antigravity` / thread / async）**：会在 Antigravity 界面留下标题为 `hub: ...` 的会话（tag `agent-hub`），模型默认 `flash`；`language_server` 必须处于运行（Antigravity 开着）状态。`thread` 续聊走 `agentapi send-message`，对端看到的是系统注入的「另一个 agent 发来的消息」（不是用户消息），上下文与缓存保留。
4. **豆包当然作为调用方**：必须在**「工作模式 / 新工作任务」**中任务里才会调用连接器；普通对话（快速/专家）下模型看不到 `agent-hub` 工具。
5. **Codex 工具审批**：已为该 server 设置 `default_tools_approval_mode = 'approve'`，否则 `codex exec` 里 MCP 工具调用会被 "interactive approval is unavailable in exec mode" 拦掉。
6. **Python 路径**：配置里指向 WorkBuddy 自带的 `C:\Users\31623\.workbuddy\binaries\python\versions\3.13.12\python.exe`。WorkBuddy 升级若更换 Python 版本目录，把三份配置里的路径改成新的 `python.exe` 即可（或换成任意 Python 3.9+ 的绝对路径）。
7. **嵌套保护**：同一 Agent 不能经由 hub 再调自己（环境变量 `AGENT_HUB_CALLER` 判定），不同 Agent 之间可链式调用（已实测 Antigravity → Codex）。
8. **超时**：Codex 侧 `tool_timeout_sec=1200`；豆包/WorkBuddy 的 MCP 客户端各自可能有更短的超时，长任务建议优先给 Codex/Antigravity；`discuss` 建议默认 1 轮先跑通，需要深入再 `rounds=2`。
9. **异步接力的边界**：
   - dispatcher 只在 `--http` 守护进程里跑（stdio 实例只入队）；守护没开时任务留在 `queued`，`async_send` 返回里 `dispatcher.alive=false` 并给出提示。
   - 串行消费：同一时间只有一个任务在执行（对豆包/ Antigravity 单窗口这类客户端更安全）；长任务会阻塞后面的队列。
   - 唤醒是「往发起方 Agent 的一段落续会话发一条【异步回执】消息」——Codex/Antigravity 会真去跑一轮并产出最终答复（存到回执任务 `reply`，也会进公告板）；豆包/WorkBuddy 是历史重放方式。你的 UI 里看不到弹窗提醒，需要去对应的会话/`async_status` 看。
   - 失败也回执（fail 通知唤醒发起方）；回执链到 `max_hops` 停；速率/队列上限与 `relay/STOP` 可急停。

## 7. 排障

| 现象 | 处理 |
| --- | --- |
| 客户端里看不到 `agent-hub` 工具 | Codex：`codex mcp get agent-hub`；Antigravity：`~/.gemini/config/mcp_config.json` 是否合法 JSON；WorkBuddy：重启客户端；豆包：确认在「工作模式」且连接器开关为开 |
| `ask_antigravity` 报 `language_server 未运行` | 打开 Antigravity 桌面端；`~/.gemini/antigravity/daemon/hub_*.json` 会给出端口与 pid |
| `thread_send` 报 `thread 已绑定 agent=…` | 同一 thread 名只能跟一个 agent；换 agent 请用新的 thread 名 |
| `discuss` 某参与方显示“失败” | 看该条 error：Antigravity 没开 / 豆包不在工作模式或停在非对话页 / codex 超时；单独用 `thread_send` 重试该方即可 |
| `async_send` 返回 `dispatcher.alive=false` / 任务一直 `queued` | HTTP 守护没开：`bin\start-http.cmd`；或看 `relay/STOP` 是否还在（在就删掉）；`relay/dispatcher.json` 有 pid 心跳 |
| `async_send` 报“队列已满 / 速率上限” | 有积压或疑似循环：`async_status` 看任务，必要时 `async_cancel` 或建 `relay\STOP` 急停，稍等再发 |
| 回执任务（`source=wake`）`failed` | 打开该任务看 `error`：接续会话那一方不可用（如 WorkBuddy 未登录 / Antigravity 没开 / 豆包问题） |
| `ask_doubao` 报 devtools 关闭 | 重新执行 `node E:\agent-hub\vendor\doubao-remote\bin\doubao.js ensure`（hub 会自动做） |
| HTTP 端点不通 | `bin\start-http.cmd`，或 `curl http://127.0.0.1:18900/health`；日志 `logs\hub.log` |
| 想看实时请求 | `tail logs\hub.log`（每个 RPC 方法与工具名都会记一行） |

## 8. English summary

`agent-hub` is a zero-dependency Python MCP server that acts as a local message bus between four desktop agents on this machine: **Codex** (`~/.codex/config.toml`), **Antigravity** (`~/.gemini/config/mcp_config.json`), **WorkBuddy** (`~/.workbuddy/mcp.json`) — all over stdio — and **Doubao Work** (custom connector, streamable HTTP at `http://127.0.0.1:18900/mcp`).

Tools (15): `hub_status`, `ask_codex`, `ask_antigravity`, `ask_workbuddy`, `ask_doubao`, `thread_send`, `thread_read`, `thread_list`, `discuss`, `async_send`, `async_status`, `async_wait`, `async_cancel`, `board_post`, `board_read` (v1.2.0).
Transport entry points: `python hub.py --stdio` or `python hub.py --http 18900` (the HTTP daemon also hosts the relay dispatcher thread).

- **Direct agent-to-agent conversation (v1.1)**: `thread_send(thread, message[, agent])` keeps one persistent conversation per thread — native continuation for Codex (`codex exec resume <session_id>`) and Antigravity (`agentapi send-message <conversation_id>`, arrives as an agent/system message with cache hits), history-replay for Doubao and WorkBuddy. `discuss(topic, participants=[...], rounds=N)` lets the hub moderate a multi-agent round table: every speaker receives the topic, context and all previous utterances, so agents respond to each other directly without a human relaying messages. Transcripts live in `threads/`.
- **Async relay & auto-receipts (v1.2)**: `async_send(from, to, message, wake_back=true, max_hops=1)` enqueues a task under `relay/tasks/` and returns a `task_id` immediately. A dispatcher thread inside the HTTP daemon consumes tasks FIFO (serial), calls the target via `thread_send` (so threads stay consistent), stores the reply/error, posts a result to the shared board, and — when `wake_back` and `hop < max_hops` — creates a reverse "【异步回执】" task that wakes the `from` agent with the peer's reply so it can finish the job. `async_status` / `async_wait` / `async_cancel` inspect, block on, or cancel (queued-only) tasks. Safety rails: queue cap 30, 20 new tasks/min rate limit, `max_hops ≤ 3`, `relay/STOP` pause file, crash recovery (running → queued, fail after 2 interruptions). Failures also generate a receipt so the initiator is told.
- `ask_codex` shells out to `codex exec`; `ask_antigravity` drives `language_server`'s local `product.v1.ConversationService` API and reads `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`; `ask_workbuddy` calls WorkBuddy's bundled `codebuddy -p` (still requires a one-time CLI login); `ask_doubao` uses the vendored open-source `doubao-remote` CDP bridge and now always resets to a fresh "快速" chat via `new_chat` + `set-model 快速` before asking (stable 5–8 s; polling `replies 1` to filter interim status text still applies).
- Verified end-to-end: `ask_codex` / `ask_antigravity` / `ask_doubao`, Codex calling `hub_status`, Antigravity calling `ask_codex` (`CHAIN_OK`), Doubao Work calling `hub_status` (`62040`); v1.1 threads: Codex 2 turns same session (`C1`→`C1-TURN2`), Antigravity 2 turns same conversation (`A1`→`A1-TURN2`, ~5 s/turn), Doubao replay 2 turns (`K9`→`K9`); `discuss` with Antigravity+Codex 1 round (~30 s) produced substantive mutual responses in `threads/discuss_*.md`; v1.2 async: one-way `antigravity→doubao` done in 11 s (`ASYNC_DB`), auto-receipt chain `antigravity→doubao→wake antigravity` finished in 18 s (hop 1/1, initiator summarized "异步通信链路测试成功"), `max_hops=0` produced no wake, `relay/STOP` + `async_cancel` cancelled a queued task. Only `ask_workbuddy` is pending a CLI login (its async tasks fail with a receipt).
- Config backups before modification: `backup/2026-12-24/`.
