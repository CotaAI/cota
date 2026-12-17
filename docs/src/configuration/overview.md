# 配置总览

一个 Bot 文件夹同时保存可分享的业务定义和本次部署需要的资源设置。先建立最小配置，再按业务增加 Skill、工具和 Policy。

```text
my_bot/
├── agent.yml          # Bot 身份、对话、工具范围、Policy 策略
├── endpoints.yml      # 模型、存储、平台连接
├── skills/            # 可选：Skill 说明和引用资源
│   └── order/SKILL.md
├── policy/            # 可选：业务案例标注
│   └── POLICY.md
├── knowledge/         # 可选：只读知识源
│   └── KNOWLEDGE.md
├── bots/              # 可选：专业 Bot 或目录引用
└── workspace/         # 运行时工作目录
```

| 配置 | 负责什么 | 使用位置 |
| --- | --- | --- |
| `agent.yml` | deploy、system、dialogue、environment、tools、channels 等 | `Agent.load_from_path()` 校验并加载 |
| `endpoints.yml` | base_store、llms、embeddings、channels | Store / LLM / Policy 资源及部署入口 |
| `skills/**/SKILL.md` | 业务能力说明与资源目录 | Pi 发现，模型按需通过 `read` 阅读 |
| `policy/POLICY.md` 和同目录案例 | 检索说明与业务对话示例 | 加载时建立本地索引，模型按需调用 `policy_guidance` |
| `knowledge/KNOWLEDGE.md` | 只读资料范围与查询说明 | `query_knowledge` 子 Agent |
| `bots/` | 可委派的专业 Bot | 加载工具描述，首次委派时启动对应 Bot |

先运行 `cota check --config ./my_bot` 检查配置与本地资源。检查和实际加载共用一套解析规则，重复的 YAML 键会报错。检查通过后再启动 Bot，详见 [Agent 加载与生命周期](../concepts/agent.md)。

`Agent.load_from_path()` 会合并两个文件的 `channels`，将结果保存在 `agent.channel_config`。加载本身不会启动监听服务、Channel 或定时任务。`cota run` 使用合并结果，SDK 可以显式传给 Application 或服务器。

模型的 `key`、`apibase`、`model` 直接写实际字符串，不进行环境变量替换。分享 Bot 文件夹时用可填写的配置模板交付，部署凭证由接收者配置。

Bot 顶层字段采用明确校验，未知字段会报错。旧 DPL、Action、task.yml 编排、Skill 自动执行脚本和旧 Web transport 配置不能沿用。先按 [快速开始](../tutorial/quick_start.md) 跑通一个示例，再阅读需要的配置项。

配置解析见 `cota/bot_loader.py`、`cota/config.py` 和 `cota/endpoints.py`。

相关文档：[Agent 配置](agent.md) · [Endpoints 配置](endpoints.md) · [Policy 配置](policy.md) · [Skills](../skills/overview.md) · [分享 Bot](../deployment/sharing.md)
