# agent-hub · 本机多 Agent 的 MCP 总线

把 **Codex**、**Antigravity**、**WorkBuddy**、**豆包工作** 接到同一个本地 MCP server，让 Agent 之间直接委托任务、续聊、开圆桌和异步接力，不需要人工复制粘贴。

- 纯 Python 标准库，Python 3.9+，无第三方依赖。
- 支持 stdio 和 streamable-http（`http://127.0.0.1:18900/mcp`）两种接入。
- 豆包通过 CDP 桥 [doubao-remote](https://github.com/JimmyWangJimmy/doubao-remote) 驱动，需自行放到 `vendor/doubao-remote`；WorkBuddy 需单独完成 CLI 登录。

## 工具（15 个）

| 工具 | 作用 |
| --- | --- |
| `hub_status` | 各入口、dispatcher、公告板/thread/relay 状态；`probe=true` 真实探活 |
| `ask_codex` / `ask_antigravity` / `ask_workbuddy` / `ask_doubao` | 一次性委托，返回最终答复 |
| `thread_send` | 同名 thread 持续会话；新 thread 需指定 `agent` |
| `thread_read` / `thread_list` | 查看对话记录和 thread 列表 |
| `discuss` | 多方圆桌，hub 主持，参与者按轮次看到彼此发言 |
| `async_send` / `async_status` / `async_wait` / `async_cancel` | 异步任务队列、等待与取消 |
| `board_post` / `board_read` | 共享公告板留言 |

## 协作机制

- **持续会话**：`thread_send(thread, message)` 同名即同一段对话。Codex 用 `codex exec resume`、Antigravity 用 `agentapi send-message` 原生续聊；豆包和 WorkBuddy 采用历史重放。
- **圆桌讨论**：`discuss(topic, participants, rounds)` 自动按顺序触发各方，每轮 prompt 包含议题和此前全部发言，记录落盘 `threads/discuss_*.md`。
- **异步接力**：`async_send(from, to, message)` 入队即返回；HTTP 守护内的 dispatcher 串行执行，完成后按 `wake_back` / `max_hops` 自动生成回执任务唤醒发起方。护栏：`max_hops ≤ 3`、队列上限 30、每分钟 20 任务限流、`relay/STOP` 文件急停、重启后残留 `running` 自动恢复。
- **公告板**：异步留结论、请求和交接信息。

## 接入配置

以下为本机示例路径，换机器时替换 Python 和仓库路径即可。

Codex（`~/.codex/config.toml`）：

```toml
[mcp_servers.agent-hub]
command = 'C:\Users\31623\.workbuddy\binaries\python\versions\3.13.12\python.exe'
args = ['E:\agent-hub\hub.py', '--stdio']
startup_timeout_sec = 30
tool_timeout_sec = 1200
default_tools_approval_mode = 'approve'
```

Antigravity（`~/.gemini/config/mcp_config.json`）和 WorkBuddy（`~/.workbuddy/mcp.json`）：

```json
{
  "mcpServers": {
    "agent-hub": {
      "command": "C:\\Users\\31623\\.workbuddy\\binaries\\python\\versions\\3.13.12\\python.exe",
      "args": ["E:\\agent-hub\\hub.py", "--stdio"]
    }
  }
}
```

豆包工作：在 **设置 → 插件·技能·连接器** 中添加自定义连接器，类型 streamable-http，地址 `http://127.0.0.1:18900/mcp`；仅在「工作模式 / 新工作任务」中可调用。

HTTP 守护（dispatcher 随它启动）：

```bat
bin\start-http.cmd
bin\stop-http.cmd
```

或手动运行 `python hub.py --http 18900`，健康检查：<http://127.0.0.1:18900/health>。

新增工具后需新开会话；WorkBuddy 需重启客户端。

## 使用示例

在任意已接入的 Agent 中直接说：

- “调用 agent-hub 的 `ask_codex`，审查这个目录的改动并给结论。”
- “用 `thread_send` 以 thread 名 `xxx` 跟 Codex 来回三轮，每轮基于上一轮追问。”
- “用 `discuss` 安排 Antigravity 和 Codex 讨论这个方案，给我结论。”
- “用 `async_send` 把任务发给 Codex，`wake_back=true`，完成后自动回执。”
- “`async_status` 看任务进度，`board_read` 看公告板留言。”

## 目录

| 路径 | 作用 |
| --- | --- |
| `hub.py` | MCP server 本体（`--stdio` / `--http PORT`） |
| `threads/` | thread 索引、对话记录和圆桌记录（运行时生成） |
| `relay/tasks/`、`relay/dispatcher.json` | 异步任务与 dispatcher 心跳（运行时生成） |
| `board/board.jsonl` | 公告板（运行时生成） |
| `logs/hub.log` | 运行日志（运行时生成） |
| `bin/` | HTTP 守护启停脚本、WorkBuddy 登录入口 |
| `tests/` | 离线回归和真机联调脚本 |
| `vendor/` | 第三方组件，不随仓库分发 |

## 已知限制

1. **WorkBuddy 被调用前需登录 CLI**：桌面端登录态不共享，运行 `python bin/workbuddy-login.py` 完成授权；未登录时任务失败并回执。
2. **豆包**：每次调用都会新开「快速」对话并切换当前页面；thread 靠历史重放；需保持豆包桌面端可被 CDP 驱动。
3. **Antigravity**：需保持桌面端和 language server 运行；hub 创建的会话标题以 `hub:` 开头。
4. **豆包作为调用方**时必须处于工作模式，普通对话看不到 MCP 工具。
5. 同一 Agent 不能经 hub 调用自己；`discuss` 中的参与方也被禁止再调 hub 工具，防止递归。
6. dispatcher 只在 HTTP 守护中运行，任务串行执行；守护未启动时任务停留在 `queued`。
7. Codex 侧已设置 `tool_timeout_sec=1200`；其他客户端超时可能更短，长任务建议拆步或优先交给 Codex/Antigravity。

## 排障

| 现象 | 处理 |
| --- | --- |
| 客户端看不到工具 | 检查配置 JSON/TOML；Codex 用 `codex mcp get agent-hub`；WorkBuddy 重启；豆包确认工作模式和连接器开关 |
| `ask_antigravity` 报 language server 未运行 | 打开 Antigravity；端口信息在 `~/.gemini/antigravity/daemon/hub_*.json` |
| `thread_send` 报 thread 已绑定其他 agent | 换一个新的 thread 名 |
| 异步任务一直 `queued` | 运行 `bin\start-http.cmd`；确认 `relay/STOP` 不存在；看 `relay/dispatcher.json` 心跳 |
| 豆包报 devtools 关闭 | 重新执行 `node vendor/doubao-remote/bin/doubao.js ensure` |
| 查看实时日志 | `logs/hub.log` |

## 测试

```bat
python -m unittest discover -s tests -p "test_adapters.py"
```

`test_threads.py`、`test_async.py` 是真机联调脚本，会实际调用各 Agent 并消耗模型额度。
