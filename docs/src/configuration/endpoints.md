# endpoints.yml

`endpoints.yml` 描述模型服务、存储和部署连接。Bot 加载时先校验配置，再打开 Store 和用户记忆。聊天和向量服务的客户端按需创建。检查配置可运行 `cota check --config ./my_bot`，检查不会发送模型请求。

## 可用的最小配置

```yaml
base_store:
  type: sql
  dialect: sqlite
  db: workspace/sessions.db
  snapshot_interval: 100
llms:
  default:
    type: openai
    key: replace-with-provider-key
    apibase: https://api.example.com/v1
    model: replace-with-tool-capable-model
channels:
  web:
    enabled: true
    transport: websocket
```

示例模型地址和凭证是占位值，必须改为实际模型服务。`key`、`apibase`、`model` 必须是非空文本；`${API_KEY}` 等环境变量引用会被拒绝。无需配置 `COTA_API_KEY`，它也不是 Web 会话认证方式。

## base_store

`Store.create()` 默认使用内存后端。需要重启后保留会话时显式选择 SQL，并给出 dialect：

| 字段 | 作用 |
| --- | --- |
| `type` | `memory` 或 `sql`；省略时为 memory |
| `snapshot_interval` | 快照事件间隔，须为正整数，默认 100 |
| `dialect` | SQLAlchemy dialect；建议 SQLite 使用 `sqlite` |
| `db` | SQLite 文件路径、`:memory:` 或服务器数据库名 |
| `host` / `port` | 服务器数据库地址 |
| `username` / `password` | 服务器数据库凭证 |
| `login_db` | 仅供 SQLStore 初始化目标数据库时使用 |
| `query` | Store 和用户记忆共用的 SQLAlchemy 连接参数 |

Bot 的 Store 和用户记忆使用同一组 SQL 连接参数，各自管理连接池。SQLite 相对路径以 Bot 目录为基准，省略 `db` 时使用 `cota.db`。工作台和标注命令按同样规则查找已有数据库。单独调用 `Store.create()` 时，相对路径仍以当前工作目录为基准。

`type: sql` 省略 `dialect` 时使用 `mysql+pymysql`，默认数据库名为 `mysql`。建议始终显式填写 `dialect` 和 `db`。升级前如曾省略这些字段，请核对原有用户记忆的位置，修改配置不会自动迁移已有数据。

服务器数据库示例：

```yaml
base_store:
  type: sql
  dialect: mysql+pymysql
  host: 127.0.0.1
  port: 3306
  db: cota
  username: cota_user
  password: replace-with-database-password
```

以上存储片段需要与模型配置合并。部署方负责准备数据库权限和连接环境。

## llms

`llms` 按名称配置模型。建议用 `agent.yml` 的 `dialogue.llm` 明确指定主模型。省略时选择第一个聊天模型，跳过图片端点。使用 SDK 仅加载资源时可以省略 `llms`，此时不能发起对话。

| `type` | 支持字段 |
| --- | --- |
| `openai`（默认） | `key`、`apibase`、`model`、可选 `thinking`、`reasoning_effort`、`timeout_seconds`、`max_retries` |
| `openai-responses` | `key`、`apibase`、`model`、可选 `reasoning_effort`、`timeout_seconds`、`max_retries` |
| `anthropic` | `key`、`apibase`、`model`、可选 `timeout_seconds`、`max_retries` |
| `openai-rag` | `key`、`apibase`、`model`、`knowledge_id`、可选 `rag_prompt`、`thinking`、`timeout_seconds`、`max_retries` |
| `custom` | `key`、完整 HTTP URL `apibase`、`model`；支持本地 `timeout_seconds`，其余业务配置传入 JSON 请求体 |

使用 `anthropic` 需要在 Bot 的 Python 环境中单独安装 `anthropic` 包。OpenAI 类型的 `apibase` 填 API 基础地址，custom 类型直接 POST 到该 URL。custom 服务应返回 `content` 和可选的 OpenAI 风格 `tool_calls`。`openai-rag` 依赖服务商支持 retrieval 扩展。不是所有看起来兼容 OpenAI 的服务都支持工具调用或该扩展。

`openai` 使用 `/chat/completions`。`openai-responses` 使用 `/responses`，适合需要在 Responses API 上调用工具的模型，例如 `gpt-6.2-sol` 和 `gpt-6.2-astra`。两种类型的 `apibase` 都填写 API 基础地址。为 GPT-6.2 配置 `reasoning_effort: low` 可以限制推理开销。其他模型请按端点支持的值配置。

`max_tokens` 等每轮对话设置放在 `agent.yml` 的 `dialogue` 中。主对话和压缩摘要使用 `openai` 或 `openai-responses` 端点时，由 Node 中的 Pi provider 发起流式请求。Policy、评测等辅助调用走相应的 Python 模型接口，custom/openai-rag 使用各自的 Python 适配器。

### 请求时限与重试

`llms.<name>.timeout_seconds` 默认 **180 秒**，为单次逻辑模型调用的总时限，包含请求准备、网络等待、完整响应读取，以及 SDK 的重试和退避。持续返回空行保活也不能延长总时限。它与 `agent.yml` 的整轮 `dialogue.run_timeout_seconds` 独立，先达到的限制生效；超时明确失败，不自动重跑工具或整个任务。

`openai`、`openai-responses`、`openai-rag` 的 `max_retries` 默认 **0**，不沿用 SDK 隐式重试；可显式配置 0–5 次，由官方 SDK 决定可重试的连接错误和 HTTP 状态。重试仍受同一个总时限约束，可能产生额外模型调用成本。custom 不提供自动重试，只接受 `max_retries: 0`。这些本地控制字段与 `vision`、`context_window` 均不发送到 custom 请求体。

```yaml
llms:
  default:
    type: openai
    key: replace-with-provider-key
    apibase: https://api.example.com/v1
    model: replace-with-tool-capable-model
    timeout_seconds: 180
    max_retries: 0
```

普通日志记录请求标识、HTTP 尝试、状态和完整响应返回时间；Debug 的 Model Requests 另保存 `transport` 详情。Pi 原生流式请求记录 `first_text_ms`，表示第一个公开文字片段到达，未输出文字时为 null。响应头到达不能当作首 token；完整结果返回时间也不是纯模型推理时间。Python 辅助或专用适配器的非流式调用不伪造首 token 指标。详见 [Debug](../deployment/debug.md)。

`llms.<name>.context_window` 可填写供应商确认的上下文 token 容量（大于1的整数，并须大于 `dialogue.max_tokens`）。该字段只供 Pi 预算与压缩使用，不发送给供应商；未填写时先查 Pi 内置模型目录，未知型号使用标记为 fallback 的65,536 token保守运行预算，不代表供应商实际容量。供应商返回的 usage 在普通模式也用于后续预算，不依赖 Debug。`dialogue.compaction` 可调整预留和最近保留预算，详见 [agent.yml](agent.md)。

`vision: true` 是可选的 Cota 模型能力声明，默认 false。启用后，上传的小图片可作为真实视觉输入传给该对话模型；该字段不作为供应商请求参数发送。纯文本主模型可保持 false，使用 Skill 的专门视觉服务，详见 [附件与模型理解](../concepts/attachments.md)。

### 图片端点

`llms` 下可配置 `image-generate` 和 `image-understanding` 两个特殊端点，为对应的 Pi 扩展工具提供 API 凭证。它们不创建 LLM 对象，不参与对话模型选择，配置格式与普通模型一致：

```yaml
llms:
  default:
    type: openai
    key: your-model-key
    apibase: https://api.example.com/v1
    model: your-model
  image-generate:
    type: qwen
    key: your-image-key
    apibase: https://dashscope.aliyuncs.com/compatible-mode/v1
    model: wanx2.1-t2i-turbo
  image-understanding:
    type: openai
    key: your-vision-key
    apibase: https://api.example.com/v1
    model: your-vision-model
```

`type` 用于区分图片生成 API 协议：`openai`（默认）使用标准 OpenAI 图片接口，`qwen` 适用于通义万相、字节 Seed 等在 `/images/generations` 中通过 `image` 字段传递参考图的供应商。图片理解统一使用 chat completions 格式，`type` 不影响其行为。`key`、`apibase`、`model` 均为必填非空文本，缺失时工具不加载。

可选字段 `size`、`quality`、`response_format` 作为图片生成的默认参数传入 API 请求。主模型已具备生图或视觉理解能力时无需配置对应端点。工具可用性同时受 `tools.allow/deny` 控制，详见 [图片工具](../concepts/tool-adapters.md#图片生成与图片理解工具)。

### 评测模型

`cota eval` 和 `cota eval judge` 自动优先选择 `llms.evaluator`；未定义 evaluator 时使用 `llms.default`。不需要命令行指定评委。被测 Bot 仍使用 agent.yml 中的 `dialogue.llm`，评委配置不会替换 Bot 的对话模型。

需要独立评委时，在已有 llms 映射下添加：

```yaml
llms:
  default:
    type: openai
    key: replace-with-bot-provider-key
    apibase: https://api.example.com/v1
    model: replace-with-tool-capable-model
  evaluator:
    type: openai
    key: replace-with-judge-provider-key
    apibase: https://api.example.com/v1
    model: replace-with-judge-model
```

不使用独立评委就不添加 evaluator，不要保留空配置。已配置的 evaluator 不完整时报告配置错误，调用失败时记录评判错误，不静默切换 default。评委需支持文本与 JSON 对象输出，不执行 Bot 的工具循环。详见[Bot 对话评测](../development/evaluation.md)。

## embeddings

需要向量检索的 Policy 可以引用命名 embedding 资源：

```yaml
embeddings:
  policy_vectors:
    type: openai
    key: replace-with-provider-key
    apibase: https://api.example.com/v1
    model: replace-with-embedding-model
    dimensions: 1024
```

向量服务使用 OpenAI 兼容接口。`dimensions` 可省略，需要指定维度时请填写模型支持的正整数。Policy 可以复用缓存的文档向量，缓存键包含服务地址、模型、维度和语料内容。策略引用见 [Policy 配置](policy.md)。

## channels

加载时先读取 `agent.yml` 的 Channel 默认值，再用 `endpoints.yml` 覆盖同名 Channel 的同名字段。嵌套字段整体替换。合并结果保存在 `agent.channel_config`，可能包含平台凭证，请勿写入日志。

`cota run` 直接使用合并结果。`cota shell` 使用终端渠道。SDK 若要启用配置中的渠道，显式传入 `Application(agent, channels=agent.channel_config)` 或 `create_app(agent, channel_config=agent.channel_config)`。

内置类型包括 `web`、`feishu`、`cmdline`；其他平台可安装独立 Channel 插件。映射键是实例名，`type` 指定实现，省略时使用实例名；也可使用互斥的 `factory: "module:callable"`。`enabled` 必须是布尔值，缺省为 false；安装插件不会自动启用它。类型只在已启用实例创建时加载，未安装的已启用类型会报错。实例名与类型名为最多 64 字符的小写标识符，可使用数字及 `_` / `-` 分隔，从字母开始。内置 Web 保留 `web` 实例名，不能别名或覆盖。

外部插件配置示例（需先在运行 Cota 的 Python 环境安装相应包）：

```yaml
channels:
  office_im:
    enabled: true
    type: example_im
    app_id: app-one
    webhook_secret: replace-with-random-secret
    api_base: https://gateway.example/v1
    api_token: replace-with-api-token
```

该示例是通用可信网关协议，非真实平台的原生实现；完整安装、验签和可靠投递契约见 [Channel 插件开发](../development/channel-plugins.md)。插件 HTTP 回调位于 `/channels/{实例名}`，无需启用 Web Channel。

Web 主要字段如下：

| 字段 | 含义 |
| --- | --- |
| `enabled` | 是否启用 |
| `transport` | `websocket`；`auto` 也解析到 WebSocket |
| `cors_origins` | 明确的 http(s) origin 列表，不含路径和通配符 |
| `access_factory` | 自定义访问控制工厂，详见应用 API |
| `concurrency` / `max_pending` | 应用执行并发与输入队列容量，默认 8 / 256 |

Web 不接受旧 `host`、`port`；监听地址由 `cota run --host ... --port ...` 设置。未提供 channel 配置时 run 默认启用 Web；显式提供配置时必须至少启用一个 channel。Web 使用 HTTP API + WebSocket；没有 SSE/Socket.IO 回退。

飞书配置片段：

```yaml
channels:
  feishu:
    enabled: true
    app_id: replace-with-feishu-app-id
    app_secret: replace-with-feishu-app-secret
    allow_from: [ou_replace_with_allowed_user]
```

飞书需安装可选依赖。`allow_from: []` 的权限语义为拒绝所有人，`["*"]` 允许全部用户，其他列表只允许指定用户。标准 ChannelManager 启动时还会拒绝已启用飞书的缺省或空列表，因此实际接入需填写允许用户。群聊的 dialogue mode 和身份校验见 [飞书部署](../deployment/feishu.md)。内置 [Web app](../deployment/chat-app.md) 是可选界面，不是启动 Bot 服务的必需项。

配置加载与服务启动见 `cota/bot_loader.py`、`cota/endpoints.py`、`cota/agent.py`、`cota/llm/factory.py`、`cota/cli/run.py`、`cota/server/app.py`、`cota/server/web.py`。Store 类型由 `cota/store/base.py` 中的 `Store.create()` 选择，SQL 连接与表结构检查见 `cota/store/sql.py`。

相关文档：[配置总览](overview.md) · [Agent 配置](agent.md) · [用户记忆](../components/user_memory.md) · [应用 API](../deployment/api.md)
