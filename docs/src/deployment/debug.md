# Cota 工作台

在同一个工作台里看对话、追踪 Bot 的执行、把真实回复整理成 Policy 草稿。**普通运行就有对话和 Trace；`--debug` 决定是否额外采集完整模型请求等诊断信息。** 打开工作台不会启动诊断采集，也不能补录过去的 prompt。

## 打开工作台

```bash
cota workbench --config ./my-bot           # 单独查看已有数据库，不启动 Bot
cota shell --config ./my-bot --workbench   # 边聊边看，定位当前 Shell 会话
cota run --config ./my-bot --workbench     # 与服务一起启动本地工作台
```

打开终端打印的本地地址；默认只监听回环地址，链接中的随机 token 是访问凭证。独立命令也可加 `--session SESSION_ID` 指定首次打开的会话，用 Ctrl+C 关闭。它只连接 Bot 的现有持久化 SQL Store，不创建表、加载模型或启动 Channel。MemoryStore 和 SQLite 内存库要在运行它们的进程中用 `--workbench` 打开。Shell 或服务退出时，随它启动的工作台也会关闭。

需要排查模型实际收到了什么时，把 Shell 或服务命令中的 `--workbench` 换成 `--debug`：仍然是同一个页面，另外会采集模型请求、响应和执行日志。工作台启动失败不会中断 Bot。

## 从对话到 Policy

1. 打开工作台默认进入 **Events**。展开左侧“当前会话”，按最近活动时间查看会话；每项显示首条用户消息的开头（仅有附件时显示文件名）、时间及简短 ID。可加载更早的会话，悬停查看完整 ID。切到 **Dialogue** 可读最近 50 条对话，并向前翻阅。
2. 点击一条 Bot 回复的“查看本轮 Trace”，Events 只显示该运行的事实。点事件看具体工具调用或结果；若委派了子 Bot，可从侧栏或委派事件打开子 Trace，沿“主 Trace”回到委派位置。
3. 在对话里勾选一轮或多轮（最多 30 轮），点击“导出所选”；也可以导出整段对话。所选轮次使用运行记录引用的用户输入，即便群聊中间插入了其他消息，也不会误配。导出只写用户发言、Bot 回复和附件名，不把观察到的工具调用当作正确示范。YAML 首行注释记录来源会话、事件边界及所选运行，不进入 Policy 内容。
4. 编辑下载的 YAML，补充正确的业务判断、Skill 和话术，再按[对话式标注](../concepts/skill-policy.md)校验和应用。下载不修改原对话，也不会让草稿自动生效。

工作台没有单独的数据库，静态页面随 Python 包分发，不需要额外的前端构建或服务。自建运营页面可以直接使用[管理 API](api.md#管理与回放-api)；普通聊天用户不会获得这些权限。

## 工作台视图

| Tab | 看什么 |
| --- | --- |
| Events | Store 中已保存的真实事件序列；详情展示完整 JSON |
| Dialogue | 查看原话、定位本轮 Trace、导出整段或所选轮次的 Policy 草稿 |
| Skills & Tools | 本轮初始 Skill 与工具清单、来源、可用状态、缺失原因和执行环境，可切换历史运行；目录不是 Skill 已执行的证明 |
| Model Requests | 最近请求的状态、purpose、完整 request/response，包括没有产生 Bot/工具事件的失败请求 |
| DST | Store 恢复的状态、当前内存状态、物理快照；按需读取，不写回 |

Events 的序号属于完整事实流。聊天历史只展示 user_utter/bot_utter，因而可跳号。
快照是某个事件位置的恢复缓存，不是把另一个窗口的“最新 DST”强制同步到数据库。
运行中 live 比 stored 更新是可能的，应结合 revision、last_sequence 和当前提交边界判断。
`discovery.tools` 只在 Debug 中保存，复用已有运行元数据，不增加 Event。该清单表示每轮开始时的状态；权限随后发生变化时，以 Model Requests 中具体请求的 tools 为准。普通模式仍保留原生工具环境元数据并在日志输出初始可用性。

## 查看模型真正收到的内容

在 Model Requests 中打开一次调用，查看 `request`：内置模型适配器记录实际提交给 SDK/HTTP 的参数，包括 messages、tools 和模型设置。
第三方适配器没有接入 provider_request 时，只能保留其适配器输入，不能据此宣称是精确供应商请求。

事件详情会按来源找到诊断，在返回 JSON 的顶层加入 `debug`：

| 字段 | 含义 |
| --- | --- |
| debug.request | 最终请求 prompt、工具声明及参数 |
| debug.response | Cota 适配后的模型响应 |
| debug.provider_response | Pi 原生调用为组装完成的 Pi 消息；Python 适配器为供应商响应，若提供 |
| debug.preparation | Policy 的选择、thought、预算省略和准备诊断 |
| debug.request_size | 按 system/user/assistant/tool 分类的实际字符数、runtime_context 与业务指导大小、system 内 Skill 目录大小、工具定义字符数、图片数量和内联字节数 |
| debug.transport | OpenAI 适配器的总时限、最大重试次数和各 HTTP 尝试：number、started_ms、headers_ms、status_code、status；完整响应返回时记录 response_ready_ms；Pi 原生流另记录首个公开文字的 first_text_ms |
| debug.preparation.context_budget | Pi token 估算、实际 usage 推导预算、模型容量及来源、工作阈值 trigger_tokens、近期保留目标 keep_recent_tokens、预留 token；serialized_bytes / max_request_bytes 展示序列化预算，images / max_images 和 image_bytes / max_image_bytes 展示图片预算；估算不等同供应商计费 |
| debug.usage | 供应商经 Pi 标准化的输入、缓存读取、输出 token；cache_hit_ratio 为缓存读取量/总输入量，推理等字段以接口实际提供为准 |
| debug.cache | Pi 原生主请求的 model/system/tools 小型指纹及同一 run 内的变化项；不扫描或证明完整历史前缀，首请求 changes 为空 |

Model Requests 列表显示运行中请求的等待时长，详情显示本次耗时、实际用量和上下文构成，选中该页时自动刷新。等待模型期间没有新的执行事件是正常情况，不额外添加心跳 Event。查看较早的请求时仍可手动刷新或返回列表。

`transport` 时间均从该次 Cota 模型调用开始计时。响应头可能先于空行保活到达，`headers_ms` 不是首 token 延迟；`response_ready_ms` 是适配器收到完整模型响应的时间。Pi 原生流式请求的 `first_text_ms` 是首个公开文字增量的时间，并不包含此前可能已产生的推理 token；Python 非流式请求不伪造该指标。这些时间不能单独区分供应商排队与上传/网络耗时。模型请求诊断日志记录标识、尝试和状态，不通过异常堆栈复制供应商错误响应体；需要详情时查看 Debug 记录。外围应用自行记录异常时也应遵循自己的敏感信息处理规则。

模型最终回复与同批次工具调用沿 llm_event_id 找到来源请求。没有诊断就不显示 debug。
这是**只读聚合**：底层诊断独立保存于 SQL `model_debug` / `model_debug_bodies` 表或 MemoryStore 映射，没有把大请求复制进每条 Event，也不参与 DST 恢复。

## 普通模式和 Debug 模式

| 内容 | 普通模式 | Debug |
| --- | --- | --- |
| 用户/Bot 发言、工具调用与结果 | 保存 | 保存 |
| 运行边界、压缩、Skill 阅读资源标记 | 保存 | 保存 |
| 模型输出来源、实际 Policy 案例指纹、供应商提供的 token 计数 | 在 Bot/工具来源事件中保存 | 同左 |
| 完整请求、供应商响应、Policy 详细选择诊断 | 不保证保存 | 独立诊断保存 |
| 已提交事件完整 JSON 日志 | 不开启该详细文件输出 | workspace/debug/execution.log |

不同调用由 purpose 区分：dialogue、policy、knowledge、compaction、policy_embedding、participation 等。
没有独立 model_response/model_error/skill_read Event；主要结果在 bot_utter/tool_started/tool_result 中，失败请求在诊断和日志中。
`tool_result.payload.resource` 标记 Skill 阅读；`run_metadata` 保存发现的目录，而不是 skills_loaded Event。

核心事件保存失败必须停止继续执行；日志或可选诊断写入失败只记录警告，不改变业务结果。
关闭 debug 后不能追溯还原从未采集的完整 prompt，也不能从供应商接口取得模型未公开的隐藏思维链。
请求中可能包含用户内容和业务资料；工作台是管理入口，不是可分享给终端用户的 Bot 链接。

状态及事件契约见 [DST](../concepts/dst.md)，排查步骤见 [故障排除](troubleshooting.md)。

Web 与 Shell 的流式片段是临时展示，不会在 Events 中逐条出现。完整公开文字仍保存为 bot_utter；同一响应包含工具调用时，公开发言关联首个 tool_started，模型上下文只投影一次。包含 Pi 续接签名的响应可在来源事件中保留 llm.continuation，用于恢复协议，不会出现在公共聊天历史里。

页面侧栏同时显示当前执行阶段及等待时长：准备下一请求、等待主模型、Pi 上下文压缩、等待具体工具，以及完成、达到限制、失败或中断。它通过少量事件头和请求头推导，不恢复完整 DST，不读取大请求正文，不产生心跳 Event。这里显示的是最后观察到的执行阶段，不能代替执行者存活检测或跨进程所有权判断。

`max_iterations` 限制的是 Pi 的模型决策轮数，不是 Event 数量；同一响应的多个工具调用会产生多条事实。达到限制保留 `limited` 状态，并提示在本会话继续。运行总超时及原生模型请求超时保留失败状态与已提交事实，给用户明确的超时提示；不会自动重放可能已经产生外部副作用的工具。具体模型请求的时限和原因见对应请求诊断。

SQL 中请求正文、准备详情及响应正文独立保存，状态更新只修改小记录。页面和 SDK 读取到的 JSON 结构不变。这样在多图长任务中查看等待状态，不会反复重写整个 prompt。

在 Model Requests 详情的实际 request.messages 末尾，可以查看本次 runtime_context。它是请求投影，协议角色为 user；不是新增用户发言，不出现在 Events、DST 或 Channel 聊天记录中。前一请求的临时指导不会累积到下一请求。基础 system 和工具指纹不变并不保证供应商缓存命中；还需结合 usage、图片投影及压缩边界判断。

Pi 会标准化不同供应商的 usage。若接口没有报告缓存细分，标准化字段可能为 0；不能仅凭这一数值认定服务端完全没有缓存。

压缩时查看 purpose=compaction 的模型请求和侧栏 Compacting context；提交完成后 Events 中出现 context_compaction，包含 reason（threshold/bytes/overflow）和 tokens_before。下一次主请求的 context_budget 展示压缩后预算；不要把工作阈值误认作模型硬容量。原生溢出恢复时，前一主请求可显示 failed / ContextOverflowError，随后是 compaction 和新的 dialogue 请求；这不代表整个 run 已失败，最终以 run_finished 为准。

摘要 HTTP 请求成功不代表摘要可用。原生摘要返回 `finish_reason=length` 时，Model Requests 标记 rejected / SummaryTruncated，完整 request/response、200 状态和实际输出 token 仍保留；原有 run_finished 记录 `code=summary_truncated`、`phase=compaction` 和请求 ID。不会生成 context_compaction，也不会把摘要正文投递给用户。该错误属于执行失败，不再显示为 PiBridgeError。检查摘要的 `request.max_tokens`（或供应商对应字段），并根据模型能力调整 `dialogue.compaction.max_tokens` 与 reserve_tokens。
