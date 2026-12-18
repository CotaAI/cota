# 模块地图与职责

这份地图用于定位代码和判断新功能应该放在哪一层。源路径均相对仓库根目录。

| 模块 / 类 | 主要代码 | 职责与边界 |
| --- | --- | --- |
| CLI | `cota/__main__.py`、`cota/cli/` | `main.py` 注册和分发命令，`init.py`、`shell.py`、`run.py` 分别负责初始化、交互终端和服务启动 |
| BotDefinition | `cota/bot_loader.py`、`cota/config.py`、`cota/endpoints.py`、`cota/yaml_io.py` | 为离线检查和运行时统一解析配置、路径、权限和本地资源 |
| Bot 检查 | `cota/bot_check.py` | 在共享定义上检查 Skill 引用、评测数据、应用入口和子 Bot |
| Agent | `cota/agent.py` | 绑定模型、工具、Store 和用户记忆，管理运行资源的初始化与关闭 |
| Application | `cota/application.py` | 管理应用生命周期，校验输入，协调单聊、群聊和定时任务 |
| BotScheduler / ScheduledRuns | `cota/executor/scheduler/backend.py`、`application.py`、`tool.py` | 接收对话中的任务指令，持久化每次触发，通过 Application 提交独立会话并核对回执 |
| SchedulerService | `cota/executor/scheduler/service.py`、`store.py`、`timing.py` | 管理独立的 Python 回调和本地预检查，与 BotScheduler 共用 timing.py 的时间规则 |
| Submission / 会话查询 | `cota/app/submission.py`、`cota/conversation.py` | 等待单次提交的回执与回复，按事件序号分页查询公开消息 |
| 输入恢复与回复路由 | `cota/app/recovery.py`、`cota/app/routing.py` | 将已接收但未开始的单聊消息按序入队，按原始会话和渠道账号绑定回复目标 |
| InboundMessage / OutboundMessage | `cota/channels/events.py` | 渠道无关的输入身份、会话、消息 ID 与输出路由 |
| ChannelRunner / MessageBus | `cota/channels/runner.py`、`cota/channels/queue.py` | 接收渠道消息，限制并发和待处理总量，管理任务启停及输入登记的释放 |
| TurnQueue | `cota/channels/turns.py` | 维护各会话的执行顺序，优先调度明确请求，只允许移除仍在排队的后台任务 |
| GroupConversation / ParticipationJudge | `cota/group.py`、`participation.py` | 普通群消息记录、@ 响应、主动参与节流与过期判断 |
| Processor | `cota/processor.py` | 区分独立输入与已入库输入，为每轮执行准备对话上下文、保存方式和回复渠道 |
| PiAgentRuntime | `cota/runtime/pi_runtime.py`、`execution.py` | 管理单轮执行归属、启动、提交、回复通知与异常收尾 |
| PiBridge / PiRequests | `cota/runtime/pi_bridge.py`、`pi_requests.py` | PiBridge 管理进程、JSONL 通信和确认顺序，PiRequests 处理请求、模型观察和流式预览 |
| TurnContext | `cota/runtime/pi_context.py`、`pi_images.py` | 根据本轮输入生成提示词和工作消息，按需引用图片，校验 Pi 返回的压缩范围 |
| TurnTools | `cota/runtime/pi_tools.py` | 绑定当前输入的调度和发送能力，校验 Pi 工具清单，生成工具声明及执行前授权 |
| Pi worker | `cota/runtime/pi/` | 官方 Agent Core 循环；复用 coding-agent 的 Skill loader 与八个官方工具工厂 |
| DST | `cota/dst.py`、`cota/events/utils/context.py` | 通过 `apply_event()` 更新会话状态和工作上下文，为单轮执行创建隔离视图 |
| EventJournal / EventIndex | `cota/events/utils/history.py`、`references.py` | 在内存中追加不可变事件，维护前缀哈希，按事件、运行和工具调用定位事实并校验引用 |
| Event / Trace | `cota/events/`、`trace.py`、`runtime/pi_trace.py` | 稳定事实契约、来源关联与按 run 聚合；无独立 Action 层 |
| Store / Snapshot | `cota/store/base.py`、`memory.py`、`sql.py`、`models.py`、`snapshots.py` | 统一事件追加、历史查询和快照恢复。MemoryStore 与 SQLStore 分别实现存储，SQL 表定义集中在 models.py |
| 输入与执行持久化 | `cota/store/admission.py`、`cota/store/execution.py`、`cota/inputs.py`、`cota/run_metadata.py` | 输入去重与回执、执行归属检查、隔离执行合并、运行资源目录校验 |
| Policy | `cota/policy/` | 对话案例解析、BM25 索引、policy_guidance 工具与结构化检索结果 |
| Evaluation | `cota/evaluation/` | 独立执行对话验证、LLM Judge、进度、证据与报告、重评和版本对比；不向 Bot 注入评测要求，不自动优化 Bot |
| 标注文件接口 | `cota/annotation_files.py`、`annotation_cli.py` | 对话导出为编辑草稿，导入校验成 Policy；不写人工标注 Event |
| ExecutionEnvironment | `cota/executor/environment.py` | 可信 none/machine 环境绑定；不把 cwd 当作沙箱 |
| ToolPolicy / 扩展工具 | `cota/executor/tools/policy.py`、`extensions.py` | 解释允许和拒绝规则，检查扩展工具资源，生成群聊判断使用的能力摘要 |
| Tool / ToolRegistry | `cota/executor/tools/base.py`、`registry.py` | 注册应用工具，绑定单轮用户身份，检查注册实例与权限，管理工具进程 |
| MCP / 工具进程 | `cota/executor/mcp/`、`tool_process.py`、`tool_servers/` | 真实工具能力和独立依赖进程；负责连接与进程生命周期 |
| UserMemory | `cota/executor/user_memory.py` | 按 user_id 的跨会话偏好；不同于 Store 的会话事件 |
| LLM / Knowledge | `cota/llm/`、`knowledge/`、`retrieval/` | 模型适配与请求观察；只读知识源、query_knowledge 委派和 Policy 检索 |
| ChannelRegistry / ChannelManager | `cota/channels/registry.py`、`manager.py` | 加载内置渠道和插件，绑定应用上下文，管理启动、回滚与关闭 |
| OutboundRouter | `cota/channels/outbound.py` | 按渠道实例和目标会话分发 MessageBus 中的即时消息，限制排队数量和发送时间 |
| DeliveryDispatcher | `cota/channels/delivery.py`、`cota/store/delivery.py` | 对启用持久化投递的渠道，按目标顺序发送已提交的回复，记录结果并重试 |
| WebService / WebSocketTransport | `cota/channels/web/service.py`、`transport.py`、`connection.py`、`broadcast.py` | 接入应用授权和消息提交，管理连接与订阅，回放历史并按连接游标广播 |
| Server | `cota/server/app.py`、`http.py`、`lifecycle.py` | `create_app` 组装单个 Sanic 服务，统一处理请求限制、跨域、错误响应、健康检查和启停 |
| Web 与管理接口 | `cota/server/web.py`、`sessions.py` | Web 开启时挂载聊天、附件和 WebSocket 接口。管理读接口需显式授权，诊断数据还需单独授权 |
| 可选聊天应用 | `cota/webapp/` | 访客、会话列表、群成员与页面；独立应用数据库，不复制对话正文 |
| Debug | `cota/debug/`、`execution_logging.py` | 只读查看事件、Skill 目录、模型诊断、DST 与快照；不驱动执行 |

## 一条消息中的关系

```text
已验证 user_id + 已授权 session_id + 稳定 message_id
  → InboundMessage
  → Application / ChannelRunner（同会话顺序）
  → Processor
  → Store 恢复 DST → 追加 user_utter
  → 需要回复时启动 PiAgentRuntime
      → Pi 请求模型前：稳定 system + 已提交上下文投影 + 本次请求信息
      → 模型按需调用 policy_guidance / query_knowledge，结果按普通工具事实保存
      → 模型提出调用 → 保存 tool_started → 执行工具 → 保存 tool_result
      → Pi 使用实际结果继续请求模型
      → bot_utter → 保存 → 应用/Channel 投递
```

`session_id` 隔离对话，`user_id` 隔离个人记忆，`message_id` 去重输入。
群聊多个 user_id 共用一个 session_id；成员访问权由外围维护，群上下文不自动读取个人记忆。
完整细节见 [执行流程](execution-flow.md)、[应用契约](../deployment/application.md)。

## 新功能放在哪里

| 要增加的功能 | 放置位置 |
| --- | --- |
| 一个新的业务能力及 SOP | Bot 的 `skills/`，实际操作能力接入 Tool/MCP |
| 运营期望的业务判断和回复 | Bot 的 `policy/`；检索实现位于 PolicyIndex 与共享 retrieval 模块 |
| 平台消息格式、认证适配、回复 API | Channel；可复用应用协调放 Application |
| 会话列表、邀请、成员管理 | 外围应用或可选 Web app |
| 可重放的执行事实 | Event + DST 应用规则 + Store 合同测试 |
| 模型请求调试细节 | 独立 Debug 诊断，避免扩张核心 Event |
| 新的模型供应商 | LLM adapter，保持统一返回与 observation/close 契约 |
| 验证集、评分、评测进度与版本对比 | `cota/evaluation/`；进度是可选观察回调，不新增 DST Event |
| 自动生成优化候选与版本应用 | 后续 RSI；复用评测产物，不直接改写已保存事件或运行中的 Bot |

开发前阅读 [测试与验证](../development/testing.md)，尤其不要用旧 Action、Skill 激活/完成事件重新引入第二套业务执行循环。
