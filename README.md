# codex-acp-bridge

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)

让任意 **ACP 客户端**（Amazon Quick、Zed，或其他支持 Agent Client Protocol 的工具）
接上 **codex app-server**，从而使用任意自定义 provider / 自建模型 ——
例如 DeepSeek 官方 API，或其他标准 OpenAI 兼容接口。

只依赖 Python 3.9+ 标准库 + 一个可用的 `codex` 可执行文件。**单文件即可运行，无第三方包依赖。**

---

## 为什么需要它

官方 `codex-acp` 在初始化时会调用 app-server 的 `model/list`，
该接口只返回内置模型白名单。想在会话中切到自定义 provider，会直接报：

```json
{"code": -32602, "message": "Invalid params", "data": "session model is not supported"}
```

这是设计层面的限制，改配置无效。

但 `codex app-server` 协议本身完全支持自定义 provider 与工具调用：

```json
{
  "method": "thread/start",
  "params": {
    "cwd": "/your/project",
    "sandbox": "danger-full-access",
    "config": { "model": "your-model", "model_provider": "your-provider" }
  }
}
```

所以只需一层 **ACP ⇄ app-server** 的翻译桥即可。

```
ACP client  →  codex-acp-bridge  →  codex app-server  →  your model API
```

---

## 架构

```
┌──────────────────────┐
│   ACP client         │   stdin/stdout 上的 JSON-RPC
│  (Quick / Zed / …)   │
└──────────┬───────────┘
           │  ACP: session/new · session/prompt · session/cancel
           ▼
┌──────────────────────┐
│  codex_acp_bridge.py │   本仓库主文件
│                      │   翻译 ACP ⇄ app-server
└──────────┬───────────┘
           │  app-server JSON-RPC
           ▼
┌──────────────────────┐
│  codex app-server    │   仅作执行器：工具、沙箱、文件操作
└──────────┬───────────┘
           │  HTTP  /v1/responses   (wire_api = "responses")
           ▼
┌──────────────────────┐
│  model API           │   DeepSeek 官方 / 其他 OpenAI 兼容服务
└──────────────────────┘
```

### 关于协议转换

codex 的 `wire_api` **只接受 `"responses"`**（`chat` 已被上游废弃）：

```
$ codex exec "hi"
Error loading config.toml: `wire_api = "chat"` is no longer supported.
How to fix: set `wire_api = "responses"` in your provider config.
```

DeepSeek 官方 API 提供的是 **Chat Completions**（`/v1/chat/completions`），
与 Responses 协议形态不同，因此需要一个协议转换组件。

本仓库的示例使用开源组件
[`@classicicn/codex-transfer`](https://www.npmjs.com/package/@classicicn/codex-transfer)：

```bash
npm install -g @classicicn/codex-transfer
codex-transfer --config ./codex-transfer.config.json
```

如果服务商直接提供 `/v1/responses` 接口，则**不需要**转换组件，
把 `base_url` 直接指向服务商地址即可（见 `examples/codex.config.toml.example` 备选段）。

---

## 前置依赖

| 项 | 要求 | 检查命令 |
|---|---|---|
| Python | 3.9+ | `python --version` |
| Codex CLI | 任意近期版本 | `codex --version` |
| 协议转换组件（按需） | 仅当服务只提供 Chat Completions | `codex-transfer --help` |

安装 Codex CLI：

```bash
npm install -g @openai/codex
```

---

## 快速开始

### 1. 配置 provider

编辑 `~/.codex/config.toml`（Windows：`C:\Users\<you>\.codex\config.toml`）：

```toml
model = "deepseek-chat"
model_provider = "deepseek"

[model_providers.deepseek]
name = "DeepSeek"
base_url = "http://127.0.0.1:4444/v1"
wire_api = "responses"
env_key = "CODEX_TRANSFER_KEY"
```

> `base_url` 里的 `4444` 是协议转换组件自身的默认端口，可在其配置中修改。
> 若你的服务商直接提供 Responses API（注意：DeepSeek 官方 API 目前只提供
> Chat Completions，不属于此类），则可去掉转换组件这一步，改用：
> `base_url = "https://api.your-provider.com/v1"`

完整示例见 [`examples/codex.config.toml.example`](examples/codex.config.toml.example)。

### 2.（按需）启动协议转换组件

```bash
npm install -g @classicicn/codex-transfer
codex-transfer --config ./examples/codex-transfer.config.json.example
```

配置示例见 [`examples/codex-transfer.config.json.example`](examples/codex-transfer.config.json.example)。

### 3. 启动桥

```bash
# 最简
python codex_acp_bridge.py --provider deepseek --model deepseek-chat

# 显式指定 codex 路径
python codex_acp_bridge.py \
  --codex /usr/local/bin/codex \
  --provider deepseek \
  --model deepseek-chat
```

### 4. 在 ACP 客户端里注册

以 Amazon Quick 为例，编辑
`~/.quickwork/profiles/<profile>/acp_agents.json`
（Windows：`C:\Users\<you>\.quickwork\profiles\<profile>\acp_agents.json`）。

顶层结构是**对象**，键名为 `agents`，值为数组：

```json
{
  "agents": [
    {
      "id": "acp-codex-bridge",
      "name": "Codex (bridge)",
      "command": "python",
      "args": ["/path/to/codex_acp_bridge.py",
               "--provider", "deepseek",
               "--model", "deepseek-chat"],
      "env": {"CODEX_TRANSFER_KEY": "local-transfer-key"},
      "enabled": true,
      "working_dir": "/path/to/project"
    }
  ]
}
```

完整示例见 [`examples/acp_agents.json.example`](examples/acp_agents.json.example)。

> **关于 `env` 里的 `CODEX_TRANSFER_KEY`**：第 1 步的 provider 配置里写了
> `env_key = "CODEX_TRANSFER_KEY"`，codex 启动时会读取这个环境变量。
> 如果它为空或不存在，codex 会直接报 `Missing environment variable`。
> 因此这里必须提供一个**非空占位值**（或改在系统环境变量里设置）。
> 它的作用只是让 codex 通过本地转换组件的鉴权检查，真正的上游 API Key
> 填写在协议转换组件自身的配置文件中，两者不是一回事。

> **注意不要添加 `INITIAL_AGENT_MODE`**：部分第三方教程里出现的
> `{"INITIAL_AGENT_MODE": "read-only"}` 经核查在本桥、ACP 客户端与 codex
> 三者中均无对应实现，属于无效配置，请勿添加。写权限由桥的
> `--sandbox` 参数控制。

---

## 启动参数

所有参数都有对应的环境变量，便于容器化与 CI 使用。

| 参数 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|
| `--codex` | `CODEX_ACP_CODEX` | 自动查找 | codex 可执行文件路径 |
| `--provider` | `CODEX_ACP_PROVIDER` | **必填** | 必须存在于 `config.toml` 的 `[model_providers.<name>]` |
| `--model` | `CODEX_ACP_MODEL` | **必填** | 模型名 |
| `--effort` | `CODEX_ACP_EFFORT` | 空（不发送） | `none`/`low`/`medium`/`high`/`xhigh`/`ultra` |
| `--sandbox` | `CODEX_ACP_SANDBOX` | `danger-full-access` | `read-only`/`workspace-write`/`danger-full-access` |
| `--turn-timeout` | — | `0`（不限） | 单轮最长等待秒数 |
| `--panel-port` | — | `0`（关闭） | 指标面板端口，需同目录存在 `acp-metrics.py` |
| `--panel-host` | — | `127.0.0.1` | 面板监听地址 |

### `--effort` 的取舍

**默认不传（完全省略该字段）**，交由 codex 自身的 `config.toml` 决定。

原因：不同服务商对 `reasoning_effort` / `thinking` 字段的接受度差异很大，
部分服务收到未知字段会直接返回 400。留空最安全。

需要显式控制时再传：

```bash
python codex_acp_bridge.py --provider deepseek --model deepseek-chat --effort medium
```

### 转发 MCP server

桥本身不内置任何 MCP。需要额外 MCP 时用环境变量传 JSON 数组：

```bash
export CODEX_ACP_MCP_SERVERS='[{"name":"my-mcp","command":"python","args":["/path/to/server.py"]}]'
```

不设置则完全沿用 codex `config.toml` 中的全局 MCP 配置。

---

## 跨平台运行

```bash
# macOS / Linux
python3 codex_acp_bridge.py --provider deepseek --model deepseek-chat

# Windows (PowerShell)
python .\codex_acp_bridge.py --provider deepseek --model deepseek-chat

# Windows (cmd)
python codex_acp_bridge.py --provider deepseek --model deepseek-chat
```

`find_codex()` 查找顺序：

1. `PATH` 中的 `codex`（`shutil.which`，跨平台）
2. Windows：`WindowsApps` 下的 Codex 桌面端
3. Windows：npm 全局安装目录

Windows 上 npm 的 `codex` 是一个 `.CMD` shim，桥会自动解析到其背后真实的
`codex.exe`，避免参数转义问题。

---

## 端到端验证

### 方法一：直接喂 ACP 消息

```bash
# 终端 A：启动桥
python codex_acp_bridge.py --provider deepseek --model deepseek-chat

# 终端 B：逐行粘贴，每行一条 JSON
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1,"clientCapabilities":{}}}
{"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":"/tmp","mcpServers":[]}}
{"jsonrpc":"2.0","id":3,"method":"session/prompt","params":{"sessionId":"<上一步返回的 sessionId>","prompt":[{"type":"text","text":"say OK"}]}}
```

成功标志：

- `initialize` 返回 `protocolVersion` 与 `agentCapabilities`
- `session/new` 返回 `sessionId`
- `session/prompt` 返回 `{"stopReason":"end_turn","usage":{...}}`

### 方法二：查看日志

日志文件：`<系统临时目录>/codex-acp-bridge.log`

```
[15:27:34] starting bridge codex=/path/to/codex provider=deepseek model=deepseek-chat ...
[15:27:34] bridge v2 ready
[15:27:34] session/new <uuid> -> thread <id>
```

### 判断工具调用是否真的生效

**不要只看模型回复的文字。** 要看协议转换组件的日志中的 `tool call(s)` 计数：

```
[transfer] ✓ Stream completed: 0 chars text, 1 tool call(s) [exec_command], reasoning=0 chars
```

只有出现 `1 tool call(s)` 才说明工具真正被执行了。

---

## Known Limitations

| 限制 | 说明 |
|---|---|
| **子代理任务内容展示不完整** | `spawn_agent` 相关事件只带 agent id，不带完整任务描述。桥会尽力从 `collabAgentToolCall` 中提取标题，但不保证完整。**未修复。** |
| 单轮内工具串行 | codex 的设计如此，同一 turn 内无法并行调用多个工具 |
| 多会话并发开销 | 每个会话独立启动一个 `codex app-server` 子进程，资源占用随会话数线性增长 |
| 没有 `plan` 工具 | 该能力属于客户端/服务端特性，桥无法提供 |
| 无内置 web_search | 需要联网请自行接入 MCP（见 `CODEX_ACP_MCP_SERVERS`） |
| 图片输入依赖底层支持 | prompt 中的 image 会转成 `localImage`/`image`，但需要底层服务支持多模态 |
| 转换组件会压平推理档位 | 使用 `@classicicn/codex-transfer` 时，`low`/`medium`/`high`/`ultra` 均被映射为 `reasoning_effort="high"`（实测 0.4.1） |
| 临时目录限制 | codex 拒绝从系统临时目录创建 PATH helper 二进制，把 `CODEX_HOME` 指到临时目录会出现 WARNING（不影响运行） |

---

## 文件结构

```
codex-acp-bridge/
├── codex_acp_bridge.py                       # 主程序（单文件）
├── LICENSE
├── README.md
├── .gitignore
└── examples/
    ├── codex.config.toml.example             # codex 的 provider 配置
    ├── codex-transfer.config.json.example    # 协议转换组件配置
    ├── acp_agents.json.example               # ACP 客户端注册
    └── model-catalog.json.example            # 可选：模型目录
```

同目录若存在 `acp-metrics.py`，桥会自动加载其指标面板（需 `--panel-port` > 0）。
不存在则自动降级，**不影响任何核心功能**。

---

## License

[MIT](LICENSE) © 2026 codexiaoshagua
