# Pi runtime

Cota 使用 Pi Agent Core 控制模型—工具循环，并复用 Pi coding-agent 的 Skill 发现、解析、目录格式化、token 估算与压缩组件，以及八个官方工具工厂（read/write/edit/bash/grep/find/ls/powershell）。Cota 没有接入 `AgentSession`，不会写 Pi 会话文件，也不会加载 coding-agent 的完整交互式工作环境。压缩切分和摘要由 Pi 公共 API 完成，Pi 在 Node 内直接调用主对话和摘要模型；Cota 提供配置、提交事件并恢复投影，详见 [执行流程](execution-flow.md)。

## 版本与运行环境

当前 `cota/runtime/pi/package.json` 固定以下依赖为 **1.4.0**：

- `@earendil-works/pi-agent-core`
- `@earendil-works/pi-ai`
- `@earendil-works/pi-coding-agent`

Node 要求为 **>= 22.19.0**。源码开发在准备好 Node 后执行：

```bash
python -m cota.runtime.pi_setup
```

运行时只定位和校验已有依赖，不在收到请求时下载或安装。平台 wheel 内置专用 Node 和 Pi 依赖；源码开发使用自行准备的 Node 和 npm 依赖。安装方式见 [部署指南](../deployment/guide.md)。

## 构建发布包

在仓库根目录使用 Python 3.12+ 执行：

```bash
uv pip install build
python scripts/bundle_runtime.py
COTA_RUNTIME_DIR="$PWD/.build/pi-runtime" python -m build
```

`build` 是构建前端；隔离构建环境会按 `pyproject.toml` 安装 Hatchling。bundle 脚本按 `scripts/node-runtime.json` 下载并校验固定 Node 发行包，用随包的 npm 安装锁定依赖，运行 staged worker 测试，然后输出 `.build/pi-runtime`。默认下载缓存为 `.build/downloads`。输出目录必须尚不存在；重复准备时使用 `--output` 指定新的目录，并让 `COTA_RUNTIME_DIR` 指向它。

`python -m build` 输出 sdist 和平台 wheel 到 `dist/`；仅需 wheel 时加 `--wheel`。构建钩子校验 runtime 的平台、版本和输入文件哈希，将它装入 `cota/runtime/_vendor`。构建阶段需要下载资源，但安装后运行不依赖系统 Node/npm，也不会在线补装 runtime。

当前发布 target 为 macOS arm64/x64 和 Linux arm64/x64，必须在对应平台原生构建，不能把一个平台的 bundle 用于另一个平台的 wheel。`.github/workflows/runtime-wheels.yml` 为这些 target 设置原生 runner，构建后在新 venv 安装 wheel、运行 `pip check`，再从源码目录外执行 `scripts/smoke_installed.py`。smoke 隐藏系统 Node/npm 并禁止运行时网络，验证内置 runtime、模板和离线执行。发布步骤见 [发布流程](https://github.com/CotaAI/cota/blob/main/docs/releases/README.md)。

## 如何跟踪一轮执行

1. `PiAgentRuntime` 检查上轮是否结束和输入是否重复。它先在 DST 中记录 `run_started` 并确定渠道发送能力，提交成功后再绑定定时任务和应用上下文工具，随后启动 Pi。群聊以触发本轮的消息确定发言人，即使本轮可见的历史中已有其他人发言。
2. `PiBridge` 管理 Node 进程和通信。`PiRequests.handle()` 处理 worker 发来的请求。排查某次调用时，可以直接在 `pi_requests.py` 中搜索请求名。
3. 收到 `prepare` 时，`TurnContext` 从 DST 生成工作消息，`TurnTools` 提供当前工具声明。收到 `compact` 时，`TurnContext` 校验消息范围，`PiRequests` 提交压缩事件后才返回更新的工作消息。
4. `PiAgentRuntime` 在正常结束时提交 `run_finished`。发生异常时，先结束流式预览和仍在进行的模型记录，再记录本轮失败或中断。如果保存已失败，本轮不会重试保存或发布未提交的回复。内存中的失败记录和 Store 上次成功提交的状态此时可能不同。

## Python 与 Node 的边界

`PiBridge` 为每轮启动 worker，通过 JSON-lines 交换带确认的请求和独立的流式通知。普通 `openai` 端点由 Pi 官方 provider 在 Node 内直接组装请求并读取 SSE；主对话和压缩摘要走同一模型通道。Cota 在 `prepareRequest` 提供已提交上下文、运行时信息与工具范围，通过 `onPayload` 观察实际请求，并接收完整模型输出和执行事实。Python 专用的 `custom`、`openai-rag` 端点继续使用其适配器传输，不伪装成流式接口，也不引入另一套 Agent 循环。

桥接独立处理顺序请求和有界的公开文字通知。慢速或断开的展示端不能阻塞执行确认；拥塞时允许舍弃预览片段，完整已提交回复仍为准。连接关闭、取消、超时或错误会结束本轮，通过 AbortSignal 让 Pi 清理模型连接和命令进程，再回收 worker。

桥接以 64 KiB 缓冲分段收发，独立限制每条 JSON 帧最多 128 MiB；不会把 asyncio 的行缓冲上限当作模型上下文容量。超长、截断或无效帧明确报错，不确认未完成的请求。模型工作上下文另受工作 token 阈值（默认 64000）、默认 32 MiB 序列化体积、8 张图片及16 MiB图片字节预算约束，复用 Pi 压缩后再继续请求。传输帧上限与工作上下文预算是不同边界。

| Pi | Cota |
| --- | --- |
| 原生模型调用、流式解析、模型—工具循环、顺序工具执行 | 模型配置、业务指导、执行授权与 Python 扩展能力 |
| Skill 目录与八个原生工具实现 | 执行环境、资源根目录、读取证据与授权 |
| 本轮暂态消息 | 事件投影、快照、历史恢复 |
| 调用 `prepareRequest`，组装当前工作上下文 | 从已提交 DST 生成请求投影与工具 schema |

每轮启动时，`ToolRegistry.for_execution()` 绑定用户并复制工具策略。`TurnTools` 在准备请求和执行工具时，取本轮初始策略与 Bot 当前策略共同允许的范围。举例来说，模型请求发出后撤销 `schedule`，即使模型已经看到该工具，调用也会被拦截。原先禁用的工具要到下一轮才能获得授权。Pi 原生工具的可用范围由执行环境决定。

工具以顺序模式执行。Pi 的 `beforeToolCall` 钩子让 Cota 在副作用前保存校验后的参数；checkpoint 失败不会获得确认。

Pi 1.4 区分可执行工具和供应商工具声明：`AgentContext.tools` 绑定执行器，provider 从 system 消息的 `toolsAdded` / `toolsRemoved` 解析模型可调用的能力。Cota 的 `prepareRequest` 使用 Pi 的 `createInitialSystemMessage` 和 `toToolDeclaration` 声明当前完整工具集合，避免只保留 prompt 文字却丢失实际 tools。工具声明按名称排序，每次请求都会重新核对可用范围。

## 稳定 system 与本次请求指导

基础 system 包含 Bot 固定指令、Skill 目录、工具使用指南和执行环境。Policy、用户记忆、知识检索结果、群聊触发信息不拼进基础 system。模板中的 `task_description` / `agent_description` 仍渲染 Bot 描述；其它运行时变量在 system 中保留稳定的引用提示，实际值放入 `runtimeContext`。原有 `agent.yml` 模板不需要改写。

用户记忆及模板动态值在本轮启动时准备。主 Bot 按需调用 `query_knowledge` 或 `policy_guidance`。知识查询在同一个 Node worker 内创建独立 Pi Agent，实时读取只读资料，返回证据摘要。Policy 在 Agent 加载时建立案例索引。

每次主模型请求的顺序为：

1. Pi Core 调用 `prepareRequest`。Node 经桥接请求 Cota 的 `prepare`，不反传完整历史。
2. Cota 返回 `systemPrompt`、`runtimeContext`、当前工具声明、图片资源目录及规范工作消息。原生 provider 和 Python 自定义适配器均使用这份消息投影；上一 run 的检索结果可在请求副本中用查询摘要替代，当前 run 的完整结果保留。
3. Node 投影需要的图片，在消息末尾临时追加一个 `role: custom`、`customType: cota.runtime_context` 的消息，内容用 `<runtime_context>` 包裹。执行预算只在警告/收尾时加入，不在普通请求中不断更新计数。
4. 使用 Pi 官方 `convertToLlm()` 将该 custom 消息转换成 `user` 文本块，并计入 token/字节预算。必要时复用 Pi 压缩真实工作上下文；临时指导不进入摘要或 `replaced_message_ids`，压缩提交后重新准备指导。
5. Pi Core 的 `transformContext` 返回本次投影，官方 `convertToLlm()` 转换后，由 Pi provider 组装实际请求、工具字段和流式连接。所有供应商使用相同的消息类型，没有按模型切换成 system/developer 的分支。
6. Pi 执行模型决定的工具。Knowledge / Policy 工具通过标准 `content/details/isError` 返回结果；`details.hits` 是本次实际返回数量，不从正文推断。Cota 保存完整工具结果与查询摘要，下一请求使用已提交证据。人工 thought 是案例指导，不冒充模型思考或业务事实。

```text
Agent.state / DST：真实用户消息 → Bot 决策 → 工具结果 → …
                                      ↓ 本次请求投影
LLM：稳定 system + 当前工具声明 + 工作历史 + 一条 runtime_context（user）
```

`display: false` 本身不是防持久化机制。这里依靠请求投影与 `agent.state.messages` 分离：临时消息仅由 `transformContext` 返回，不提交给 Agent 状态、DST、Store Events 或 Channel。它不会触发一个新用户回合。Debug 可以保存含该消息的实际请求；关闭 Debug 后不保证能还原完整请求。这里的 `user` 是 Pi custom 转换后的模型协议角色，不是 Cota 的 `user_utter` 事件。按需检索的结果则是真实 `tool_result`，完整保存在 Store，和临时运行时信息分开。

缓存优化还包括：Python 恢复与 Node 投影使用一致的历史图片引用、内容顺序与不可变版本路径；工具声明稳定排序；收尾保留工具声明，使用 `tool_choice: none` 并在执行前阻止工具副作用。检索、跨 run 摘要化和压缩都会合理改变工作历史，不承诺整个请求永久只追加。

这改善前缀稳定性，不承诺供应商的实际命中率。尾部指导变化会使它之后的前缀失效；图片从当前证据转为历史引用、压缩、模型/配置或权限变更仍会形成合理边界。第一版没有把过期指导留在历史中换取完全追加的请求。Debug 的 `cache` 指纹只检查同一 run 内 model/system/tools 的变化，不证明完整历史相同；`usage.cache_hit_ratio` 来自供应商用量，经 Pi 标准化，不是估算值。

模型回复同时包含公开文字和工具调用时，完整 assistant 消息仍归属于第一条 `tool_started`；另保存一条以 `llm_event_id` 指向它的 `bot_utter` 用于历史展示和投递。两者同次提交后才执行工具；这条公开发言不再生成第二份模型上下文。隐藏推理不属于公开文字。

原生请求单次默认总时限180秒、默认不自动重试；空行保活、SDK 退避以及请求观察钩子的等待不能延长该时限，详见 [endpoints.yml](../configuration/endpoints.md)。Node 的普通 prepare 请求不反传历史；Cota 返回自己的已提交工作投影，Node 以它准备下一次请求。图片由不可变资源引用代替，不携带历史 Base64；压缩提交后也使用这一投影恢复。Debug 模式额外传回一次实际供应商请求。工具首次产生的图片仍完整提交给 Cota，后续按需通过 `image_resource(id)` 加载，尚未引入通用二进制传输协议。

`text_delta` 只作为实时预览发送给支持它的 Channel；思考、工具参数等增量不作为用户回复。完整回复提交后以同一 request_id 替换预览，不新增逐 token Event。必要的 Pi 推理签名和续接内容保存在来源事件的可选 `llm.continuation` 中，用于恢复模型协议；普通聊天历史不展示它，普通无签名文本不会增加该字段。

## 图片证据与工作上下文

原始 `tool_result.content`、用户附件及 DST 恢复规则保持不变。Cota 在启动、prepare 和压缩恢复的传输边界，把图片替换成简短说明和 `{id, path, mimeType, size}` 引用。工具图片 ID 是返回字节的 SHA-256；用户图片使用会话附件的不可变文件 ID。目录包含已压缩历史中的图片，因此重启后仍可复查摘要引用的旧版本。群聊中尚未进入本轮的输入不进入该目录。

Pi 在请求模型前，仅加载最新用户输入中允许自动视觉输入的图片，以及上一条 assistant 之后尚待观察的工具图片批次；已有文字观察继续保留，历史像素不自动补回。加载前根据引用大小检查图片预算，相同内容不重复发送，Node 仅缓存最近少量资源。`auto: false` 的大图片或非视觉模型附件继续作为引用，由 Skill 选择合适工具处理。

`/bot/.cota/context-images/<会话作用域>/...` 是供 Pi 官方 `read` 工具使用的只读虚拟路径，并非磁盘文件。Cota 通过该工具工厂的 Operations 接口，从本会话原始证据加载精确字节；即使工作目录中的同名文件已被覆盖，读取资源路径仍返回旧版本。未知 ID、跨会话资源、完整性错误不会退回任意宿主机路径。资源引用只证明图片存在，不代表已审阅或通过验收。

Cota 负责证据、资源作用域和传输投影；Pi 继续负责模型—工具循环、原生读取与压缩算法。没有新增 Event、会话表或第二套压缩器。

## 工作上下文预算与恢复

模型容量保持供应商配置或 Pi 目录中的真实值；工作触发阈值独立配置。`compactionSettings` 默认使用 `min(64000, contextWindow-reserveTokens)`；近期保留量默认 `min(12000, triggerTokens/2)`。适配层向 Pi `shouldCompact` 传递对应的有效预算，不改 provider 的模型容量。`findCutPoint` 和 `compact` 继续负责合法切点与摘要。若期望保留量挡住安全切分，适配层只缩小保留目标并再次调用 Pi，不自行裁断工具配对。

连续压缩时，适配层从 `cotaCompaction` 消息中取出旧摘要，以 Pi 的 `previousSummary` 参数传入；只有上次保留的原始消息参加本次切分和增量总结。旧摘要不会再次冒充用户的新输入。保存替换范围时同时包含旧摘要及本次被压缩的原始前缀，保留安全切点之后的完整消息。Pi 负责更新历史摘要及需要的回合摘要；这能改善上下文衔接，但不保证摘要模型不会遗漏或误判事实，重要状态仍以 Events 和实际文件为准。

预算优先结合有效供应商 usage 与新增消息估算。`llm.image_projection` 保存产生该响应时的图片投影与模型标识指纹；恢复为 Pi 消息的 `cotaImageProjection`。对最新 usage 对应的历史前缀重新计算后，相同才沿用 usage。图片从像素转为引用、模型切换或压缩使旧测量失效；新投影取得真实响应后，usage 可再次使用。既有无指纹记录遇到省略图片时仍保守估算。指纹不扫描或保存整份文本/Base64，不是 prompt 缓存命中证明。

主模型的原生 provider 请求可使用 Pi `isContextOverflow` 识别显式溢出。第一次溢出不提交 Assistant 事实；剩余决策预算允许且非收尾时，适配层结束本次 Pi 调用，在下一次 Pi continuation 的 prepare 边界强制压缩一次。压缩先提交 Cota Store，再重新准备工作投影和模型请求。再次溢出、取消、摘要失败、存储失败或无安全切点时明确停止。已提交工具不重放，未知外部副作用不自动重试；普通网络错误、额度不足不走压缩恢复。Python custom/RAG 端点保留现有适配器的错误行为。

现有 `context_compaction` 额外保存 `reason`（threshold/bytes/overflow）和 `tokens_before`；后者为请求预算计数，不是精确供应商计费。Debug 的下一次请求展示压缩后的预算。请求准备中的超限不会绕过固定指令与当前图片批次限制。

摘要输出与主回复预算分开：`compaction.max_tokens` 默认取 `min(8192, reserve_tokens)`，不能超过预留空间。适配层将该输出限额绑定到摘要模型，并透传 Pi 的摘要调用选项（如取消信号、无缓存保留与 session 路由）到已有 provider；Python custom/RAG 摘要适配器接收相同输出预算。Cota 检查摘要输入加输出预算，Pi 继续生成摘要、选择安全切点并拒绝被截断的检查点。

## 执行错误与通信错误

IPC 继续使用现有 protocol=1 的 JSONL、顺序 RPC ID、持久化后 ACK 和独立流式预览。Node 的终止错误透传 `code`、`phase`、`error_type` 和可用的 `request_id`；Python 用 `PiExecutionError` 承接已成功传输的执行失败，用其子类 `PiModelError` 区分原生模型请求失败。`PiBridgeError` 只表示损坏帧、协议错误、连接/进程通信失败。stdout 提前关闭会立即进入停止清理，不等待仍存活进程的 stderr EOF。

原有 `run_finished` 保存这些少量标识，不新增 Event 或数据库表。例如摘要截断记录 `code=summary_truncated`、`phase=compaction`、`error_type=SummaryTruncated`。Pi 对 prepare 异常的内部消息转换不会覆盖适配层保留的原始错误；主模型错误仍可沿请求 ID 找到诊断。

压缩失败保留原上下文和已提交结果，不生成 context_compaction、不把残缺摘要当回复，不自动重跑工具。Processor 在持久化成功后给用户明确的停止提示；Store 检查点失败仍直接停止，不为了发送提示再次尝试提交。取消、模型请求、压缩和通信错误可分别定位，不改变 Pi 的执行循环。

## 本机执行中断后的续聊

Cota 使用本机会话执行锁排除同时运行；PiBridge 把锁描述符继承给 Node，保持 Pi 的模型、工具与取消流程不变。新运行在 `run_started.executor` 中记录主机和 Store 作用域指纹。新用户输入只有在取得同一作用域的锁、确认原运行归属之后，才补记原运行的 `run_finished(interrupted, ExecutorExited)`。正常查询不修改状态，恢复不会重放旧工具调用，也不会把未知结果写成失败或成功。

用户在同一会话发送“继续”会产生新的 user_utter 和 run_started，由 Pi 使用已提交结果与未知结果提示继续决策；Cota 不添加自动重试循环。此机制适用于 macOS/Linux 本机文件 SQLite，以及 MemoryStore 当前实例；远端 SQL、Windows、跨主机和旧的无归属运行保持拒绝自动接管。文件锁不确认外部服务或脱离 Pi 管理的进程是否停止；这些副作用仍需业务工具核实。详见 [DST 恢复边界](dst.md#恢复与不兼容处理)。

## Skill 资源边界

发现范围来自 `Agent.skill_paths`，默认仅为该 Bot 的 `skills/`。调用 Pi 的加载器时关闭默认全局目录，检查真实路径，拒绝越过资源根目录的符号链接。

`environment.type: none` 下，read 仅能读取已发现 Skill 目录的普通文件，以及本轮注册的会话图片资源；machine 下，同一个 read 还可读取宿主机业务文件，与其他可用原生工具使用同一个工作目录。machine 工作目录不构成沙箱。八个名称始终保留给 Pi；machine 环境即使没有 Skill，也会按依赖可用性提供工具。配置与边界见 [工具与执行环境](tool-adapters.md)。

`skills.mjs` 只负责发现与格式化目录；`tools.mjs` 使用官方 ToolDefinition 工厂构造工具，保留参数转换及 prompt guidelines。Cota 将这些 guidelines 与执行环境说明加入每次 prepare 的 system prompt，不引入完整 coding-agent system prompt。

成功读取的结果保存资源种类、所属 Skill、路径、内容哈希及必要的范围信息。这些字段描述“读到了什么”，不证明业务 SOP 已执行。`active_skill` 仅是最近成功阅读的 Skill 标签。

## 配置与排查

Cota 的 Pi 适配层按 `max_iterations` 跟踪决策预算；普通请求不注入持续变化的计数，剩余约20%时在请求尾部提示保存并收敛。预算至少10次时，默认在原有上限内预留最后两次仅文字的收尾请求：保留工具声明，通过 tool_choice 禁用调用并阻止工具副作用，不再加载历史图片字节。模型根据已保存结果说明完成与未完成项，不把尚未发送的附件说成已经交付。小于10次的预算不默认预留。

收尾使用 Pi 原有请求/回合钩子，未新增执行循环。完成收尾仍记录 `limited`；文字按普通 `bot_utter` 持久化并确认后，不再追加重复的通用上限提示。模型失败或未能生成有效收尾时才使用兜底提示；预算、网络和整轮超时仍可能先终止执行，不能保证所有故障下都有模型总结。Debug 请求的 preparation 记录执行预算；这些不是新的 Event 或业务任务状态。

收尾通过 Pi 官方 provider 的 `toolChoice: none`（HTTP 为 `tool_choice`）显式禁止工具调用，自定义适配器接收相同参数。非空文本加 `stop` 不足以证明回复有效：未作为代码示例引用的 DSML 协议文本会被拒绝，流式边界保留可能分片的标记前缀，避免先泄漏到页面或终端。原始响应完整留在 Debug，状态为 `rejected`、`error_type: ToolProtocolText`；不生成对应的 `bot_utter` 或工具执行事实。

在收尾阶段，Pi 的 `finishTurn` 可在剩余原预算内再请求一次纯文字总结，不重跑工具、不自行解释 DSML。再次异常或预算不足时，Cota 给出明确的停止提示；普通执行阶段出现此协议异常直接以 `failed` 结束。历史里已经保存的纯协议回复保持原始证据，但在发送给模型的工作上下文中省略；正常代码示例和真实结构化工具调用保持原行为。没有新增 Event、额外执行循环或无限自动重试。

`dialogue.runtime` 仅支持 `pi`，省略时也使用 Pi；`legacy` 已移除。`pi_node` 可指定 Node 可执行文件，`run_timeout_seconds` 限制整轮桥接时长。模型调用次数、上下文大小和回复 token 由 [Agent 配置](../configuration/agent.md) 控制。

运行记录查看 Cota Store / Trace；原始模型请求诊断属于单独的 debug 数据，不应把 Pi 目录当会话数据库。

实现入口：`cota/runtime/pi_bridge.py`、`cota/runtime/pi_runtime.py`、`cota/runtime/pi_requests.py`、`cota/runtime/pi_context.py`、`cota/runtime/pi_tools.py`、`cota/runtime/pi_images.py`、`cota/runtime/pi/engine.mjs`、`cota/runtime/pi/model.mjs`、`cota/runtime/pi_models.py`、`cota/runtime/pi/skills.mjs`、`cota/runtime/pi/tools.mjs`、`cota/runtime/pi_distribution.py`。

相关文档：[执行流程](execution-flow.md) · [DST](dst.md) · [Skills](../skills/overview.md) · [Tool 适配](tool-adapters.md)
