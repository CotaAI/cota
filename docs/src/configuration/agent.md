# agent.yml

`agent.yml` 定义 Bot 的业务行为。`Agent.load_from_path()` 先校验各配置段，再合并默认值。未知顶层字段或未知 dialogue 字段直接报错。

## 最小示例

```yaml
system:
  name: Support Bot
  description: 你是客服助手，依据已有资料回答，不编造查询结果。
dialogue:
  runtime: pi
  llm: default
  max_tokens: 2000
  max_iterations: 12
  prompt: |
    {{task_description}}
    用户偏好：{{user_context_text}}
    按需阅读可用 Skill。缺少必要信息时向用户追问。
tools:
  allow: [web_fetch]
  deny: []
```

模型 `default` 在 `endpoints.yml` 定义。配置允许工具不会替代真实服务权限；不配置 Skill 也可以进行纯对话。

## system 与 dialogue

| 字段 | 默认 / 约束 |
| --- | --- |
| `system.name` | 可选文本，Bot 名称 |
| `system.description` | 可选文本；缺省使用个人助理描述 |
| `system.version` | 可选版本标记，专业 Bot 被委派时写入 Trace |
| `dialogue.runtime` | `pi`；只支持 Pi |
| `dialogue.llm` | 省略时按 `llms` 的声明顺序使用第一个聊天模型，跳过两个图片端点。显式指定的名称必须存在且指向聊天模型 |
| `dialogue.mode` | `direct` 或 `group`，默认 `direct` |
| `dialogue.response` | `passive` 或 `proactive`，默认 `passive` |
| `dialogue.prompt` | 文本模板，省略时使用默认业务指引 |
| `dialogue.max_tokens` | 每次主模型请求上限，默认 500，正整数 |
| `dialogue.max_iterations` | Processor 创建 runtime 时默认 30，正整数 |
| `dialogue.run_timeout_seconds` | 整轮 Pi bridge 超时，默认 300，正有限数值 |
| `dialogue.compaction.trigger_tokens` | 工作上下文触发阈值，默认 64000；实际取它与 `context_window-reserve_tokens` 的较小值。整数且至少为 2，不修改供应商模型真实容量 |
| `dialogue.compaction.reserve_tokens` | 上下文预留 token；默认取主回复输出上限与 `min(16384, context_window/4)` 中较大者，必须覆盖主回复与摘要的输出预算且小于模型容量 |
| `dialogue.compaction.max_tokens` | 摘要独立输出预算，默认 `min(8192, reserve_tokens)`，正整数且不能超过 `reserve_tokens`；不受主回复默认 500 tokens 限制。按实际摘要模型的输出能力配置 |
| `dialogue.compaction.keep_recent_tokens` | Pi 切分时尽量保留的最近 token；默认 `min(12000, 实际触发阈值/2)` 向下取整，须小于实际触发阈值；安全切分需要时可减少保留量 |
| `dialogue.compaction.max_request_bytes` | 序列化工作上下文（含工具定义、图片 Base64 与待注入图片的估计体积）的字节预算，默认 32 MiB（33554432），正整数且不超过 64 MiB；超出时也复用 Pi 压缩 |
| `dialogue.compaction.max_images` | 有效模型上下文中的图片数量预算，默认 8，正整数 |
| `dialogue.compaction.max_image_bytes` | 有效上下文中的图片解码后总字节预算，默认 16 MiB（16777216），正整数；与 Base64 后的整体请求预算分别计算 |
| `dialogue.pi_node` | 可选 Node 路径或可执行文件名称 |

工作预算包含 system、工具声明、本次临时指导及工作历史。模型支持 1M token 不代表应每次携带接近 1M 的历史；例如可配置：

```yaml
dialogue:
  compaction:
    trigger_tokens: 64000
    keep_recent_tokens: 12000
    max_tokens: 8192
```

超过 token 或序列化字节预算时，运行适配层调用 Pi 的公共判断、切分和摘要组件。单条当前输入、工具批次或固定指导过大时会明确报错。原生主模型明确报告上下文溢出时，在剩余模型决策次数允许且非收尾阶段下，最多压缩并续接一次；不会重放已执行工具。Python custom/RAG 适配器仍沿用自身错误路径。

摘要预算作为摘要模型的输出限额交给 Pi，输入检查同时预留这部分输出空间；Pi 的摘要 prompt、合法切点和完整性检查保持原生行为。没有固定 2000-token 上限。即使提高预算，供应商仍可能截断输出；这种摘要不作为检查点提交，也不以同样参数无限重试。失败原因保存在原有 run_finished 和可选 Debug 诊断中。

`mode` 和 `response` 的行为需结合 [群聊](../deployment/group.md) 与 Application 使用。`use_proxy_user`、`max_proxy_step`、`proxy_prompt` 和顶层 `user_proxy.description` 仍被配置校验接受，但当前带输入标识的 Processor 路径明确拒绝启用 proxy 模拟，不作为可部署对话方案。

Token、整体序列化字节、图片数量和图片字节预算分别检查。图片 Base64 不当作文本 token，但会占用传输体积。任一预算超限都复用 Pi 摘要，并降低最近 token 保留目标，直到完整的最近工具调用/结果批次能放下。旧 Events 与图片不删除。单个最近批次仍过大时明确失败，需读取较小/较少图片，或在确认服务限制后调整预算；不会静默拆开同批次多图。32 MiB 是 Cota 的运行预算，不是供应商声明的请求上限。

压缩依据通用预算与消息顺序，不推断图片“已审阅”或“旧版本”。Pi 摘要读取文本证据，无法凭空补做视觉审校；需要时 Agent 重新读取对应资产。近期完整工具批次受到保护，但更早批次的图片可能移出模型上下文，多图比较应一次读取所需参考图与目标图。请求体引用/缓存与减少模型视觉上下文是不同问题。

## Prompt 变量

允许的变量是 `task_description`、`agent_description`、`user_context_text`、`session_summary`、`latest_user_query`、`compressed_history`、`history_messages`。写法为 `{{变量名}}`，未知变量报错。知识通过 `query_knowledge` 查询，不使用 `{{knowledge}}` 模板变量。

`task_description` 和 `agent_description` 来自 Bot 描述；用户记忆取自 DST 已记录状态。历史消息本身已进入模型上下文，模板中重复插入完整 history 会增加长度，通常不需要。

## deploy 与 environment

`deploy` 使用 `personal` 或 `service`，省略时为 `personal`。两者行为相同，均默认 machine 环境。不需要原生工具的 Bot 显式设 `environment: {type: none}`。对外提供服务时通过 sandbox 隔离执行。

省略 deploy 即使用默认配置，等价于：

```yaml
deploy: personal
environment:
  type: machine
  workspace: ./files
  timeout_seconds: 60
```

`workspace` 相对 Bot 目录解析，默认 `files`，首次执行才创建；SDK 直接 `Agent(deploy='personal')` 时相对创建 Agent 时的 cwd。`timeout_seconds` 默认 60，为正有限数值，限制单次 bash/powershell。工作目录是起始位置，不是沙箱。machine 使用部署账号的文件、进程与网络权限。不需要机器工具时可显式使用 `environment: {type: none}`。

对外提供服务时，通过 `cota/platform/sandbox.py` 的 Sandbox（DockerSandbox / GVisorSandbox）隔离每个会话的执行环境，而不是依赖框架层面的能力限制。

旧 `environment.type: host`、`deploy: local/host/remote` 不再支持。`deploy` 和实际执行环境记录到 run metadata，不增加对话 Event。详见 [工具与执行环境](../concepts/tool-adapters.md)。

`environment.shell` 可选 `auto`（默认）、`bash`、`powershell` 或 `both`。auto 提供可用 Shell；显式指定但不可用时在主 Agent 模型循环开始前报错。Pi 1.4.0 的 PowerShell 仅支持 Windows。grep/find 分别需要预装 rg/fd（或 fdfind），缺失时省略并记录原因，不在运行时下载。

`tools.allow/deny` 只控制业务扩展；八个 Pi 原生工具由环境与依赖可用性决定，不要把它们填写在这些列表中。

## tools、policy 与 knowledge

`tools.allow` / `deny` 是工具名称或分组名称列表。内置 `web_fetch` 使用 Pi 标准工具定义。内置 `send_message` 可交付触发消息所附的文件，或向渠道声明的目标发送消息。machine 环境还支持交付工作区文件。附件与旧 `send_files` 策略的兼容规则见[会话附件](../concepts/attachments.md#bot-交付)。`image_generate` 和 `image_understand` 在 endpoints 中配置了对应端点时自动可用，见 [图片工具](../concepts/tool-adapters.md#图片生成与图片理解工具)。`group:network` 只包含 web_fetch，`group:image` 包含 image_generate 和 image_understand，`group:all` 可用于一般工具；[定时任务](../components/scheduler.md) 需要单独在主 Bot 的 `allow` 中写入 `schedule`。省略 allow 表示允许当前启用的自定义工具；空 allow 不提供普通自定义工具。自动注册的内部检索工具不受 allow 白名单限制，但显式 deny（含 group:all）仍优先。Pi 原生工具与 Skill 资源读取由 environment 决定。

未知分组在加载配置时拒绝；具体名称在应用完成工具注册后的运行入口校验，未注册或拼错的工具会在调用模型前报错。应用可在注册结束后调用 `agent.get_tool_registry().validate()` 提前检查。业务 API 凭据、身份鉴权与幂等由外围适配器或工具服务负责，Cota 不新增凭据管理配置，见 [Tool 适配](../concepts/tool-adapters.md)。

Policy 不改变工具权限。`policy/POLICY.md` 定义名称、用途、top_k 和案例，加载 Bot 时自动建立索引并注册 `policy_guidance`。不再通过 `agent.yml` 配置训练方法、产物或逐次自动注入。业务案例格式见 [Policy 配置](policy.md)。

可选 `channels` 为部署默认值，推荐把平台凭证放在 endpoints。模型可用工具由当前配置与执行环境决定；群聊不加载成员个人记忆，详见 [Tool 适配](../concepts/tool-adapters.md)。

## 知识查询

在 Bot 的 `knowledge/KNOWLEDGE.md` 中配置只读 Markdown / TXT 资料源。配置后，主 Bot 可以调用 `query_knowledge(query)`。Pi 用独立上下文读笔记、搜关键词和追链接，主对话收到证据摘要。每次查询读取当前文件，保存笔记后无需重启或重建索引。

```markdown
---
name: video
description: 视频业务概念、实验配置及核验流程
root: /path/to/video-knowledge
include: [wiki]
---

涉及实验时，从 wiki/experiments/Video实验状态总览.md 开始，再沿链接查分桶目录和实验详情。
回答时核对资料日期，并区分本地快照与线上实时状态。
```

`root` 默认为 Bot 的 `knowledge/`，相对路径以 Bot 目录为基准。`include` 默认为整个知识源，可列出相对目录或单个笔记。正文给知识子 Agent 指定入口和核验顺序。示例只开放 `wiki/`；需要读取部分来源文件时，在 `include` 中显式列出。隐藏路径、符号链接和其他文件类型不可读。Bot 的 `tools.allow/deny` 控制 `query_knowledge` 是否可用，`environment.type: none` 也可以提供这一只读能力。

子 Agent 默认使用主 Bot 当前模型，每次查询最多 8 次模型决策、14 次资料工具调用和 45 秒。Debug 中通过父工具事件查看子过程，模型请求以 `subagent` 标记。评测对 Bot 内部资料使用案例副本，对外部目录读取配置指向的实时资料；比较版本时可把所需笔记固定到 Bot 内。

迁移现有知识库时，删除 `KNOWLEDGE.md` 中旧的 `top_k`、`embedding` 和重排配置，使用 `query_knowledge` 查询。Policy 的 BM25 和可选 Embedding 继续通过 `policy_guidance` 使用。

## 将专业 Bot 注册成工具

在主 Bot 下建立 `bots/` 目录。放入完整的专业 Bot 目录，或用 YAML 引用已有的 Bot：

```text
main-bot/
├── agent.yml
├── endpoints.yml
└── bots/
    ├── verify_order/
    │   ├── agent.yml
    │   ├── endpoints.yml
    │   └── skills/
    └── verify_video_experiment.yml
```

`verify_video_experiment.yml` 内容如下：

```yaml
path: ../../video-experiment
```

`path` 指向包含 `agent.yml` 与 `endpoints.yml` 的本地 Bot 目录。相对路径从引用文件所在的 `bots/` 目录解析。目录名或引用文件名（去掉 `.yml` / `.yaml`）即工具名，须以英文字母开头，可含字母、数字、下划线及连字符，最多 64 个字符。Cota 加载主 Bot 时自动注册这些工具，遵守主 Bot 的 `tools.allow/deny`。模型从专业 Bot 的 `system.description` 了解工具用途。专业 Bot 可在自己的 `system.version` 设置 Trace 版本，在 `dialogue.run_timeout_seconds` 设置委派时限。委派时限默认 90 秒，包含首次加载。

当前支持一级本地委派。专业 Bot 使用 `dialogue.mode: direct`，服务 Bot 所委派的专业 Bot 须配置 `environment: {type: none}`。

Pi 调用这个工具时提交一段完整的 `task`。Cota 为每次调用分配独立的 `session_id` 与 `run_id`，复用已加载的专业 Bot 配置和 Policy，并在独立 Pi worker 中运行。专业 Bot 使用自己的模型、Skill 和 Policy，输入仅包含明确交付给它的任务。执行结果中的 `status` 和简短 `reply` 返回主 Bot，由主 Bot 统一回复用户。主、子 Trace 写入主 Bot 的 Store。

开启 Debug 后，主页面左侧的「子 Bot Traces」按调用列出专业 Bot、父事件序号和对应的用户消息，最新调用在前。也可以在 Events 的 `tool_started` 或配对的 `tool_result` 行点击「打开子 Trace」。子页面展示该次调用自己的 Events、模型请求和 DST；点顶部「主 Trace」返回对应的委派事件，点「下载 Policy 草稿」导出可编辑的 YAML。代码中可调用主 Bot 的 `await agent.store.trace(child_session_id, child_run_id)` 查询。

如果主 Bot 配置了持久 SQL Store，也可按子会话 ID 在终端导出。编辑后用专业 Bot 的配置校验和生成 Policy 文件。

```sh
cota annotate export --config ./main-bot --session 'delegate:<session-id>' --output ./video-draft.yml
cota annotate import --config ./video-experiment --input ./video-draft.yml --output ./video-experiment/policy/reviewed.yml
```

评测复制主 Bot 时，内部专业 Bot 使用案例副本。显式配置的工作目录须位于被复制的 Bot 项目内，评测时会解析到副本中的对应位置。外部 Bot 目录继续使用原部署路径，适合显式绑定测试环境。需要独立评测专业能力时，可在专业 Bot 自己的目录运行 `cota eval`。

实现入口：`cota/config.py`、`cota/constant.py`、`cota/agent.py`、`cota/processor.py`。

相关文档：[Endpoints 配置](endpoints.md) · [Agent](../concepts/agent.md) · [执行流程](../concepts/execution-flow.md) · [Skill Policy](../concepts/skill-policy.md)
