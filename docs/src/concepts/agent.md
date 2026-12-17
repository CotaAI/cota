# Agent：一个 Bot 的配置与资源

Agent 把 Bot 的名称、模型、Skill 目录、Policy、ToolRegistry、知识服务和 Store 组合起来。开发者可以用同一套结构定义个人助理、客服或群助手，再选择命令行、Web 或飞书入口。

## 加载一个 Bot

```python
import asyncio
from cota.agent import Agent
from cota.message import Message

async def main():
    agent = Agent.load_from_path("./my_bot")
    try:
        await agent.async_setup()
        processor = agent.create_processor()
        await processor.handle_message(Message(
            text="你好", sender_id="alice", receiver="bot",
            session_id="alice-demo", message_id="hello-001",
        ))
        print(processor.dst.latest_bot_text())
    finally:
        await agent.cleanup()

asyncio.run(main())
```

此示例会调用配置的模型。`receiver="bot"` 用于触发执行；仅记录输入时可以不指定接收者。服务接入使用 [Application](../deployment/application.md)，由它统一管理输入、执行和关闭。

## 加载与检查

```text
agent.yml + endpoints.yml + 本地资源
  → BotDefinition.load()   校验配置、解析路径与权限、加载 Policy 和知识源定义
      ├─ cota check        检查 Skill 引用、评测文件、应用入口和子 Bot
      └─ Agent.load_from_path()
           → 绑定工具和模型配置，打开存储，创建 workspace/
           → async_setup()  按需加载或计算 Policy 向量
```

两条路径共用配置解析和工具注册规则。运行 `cota check --config ./my_bot` 时，Pi 可以在本地发现 Skill。检查不会启动应用、创建数据库或请求模型。模板中留空的模型字段会产生警告，添加 `--strict` 可让警告导致检查失败。

加载时，Agent 将相对路径绑定到 Bot 目录。它只保存 Skill 目录，具体发现和读取由 Pi 负责。文件配置的聊天和向量客户端在首次使用时创建，因此检查通过不能证明服务可连接或凭证有效。

`Agent.deploy` 表达 personal（自己使用，包括个人云服务器）或 service（提供给他人），默认 personal。`Agent.environment` 是解析后的执行绑定：默认 machine，工作目录为 Bot 下的 `files/`；不需要原生工具时显式设 `environment.type: none`。环境绑定不替代应用身份认证，详见 [Agent 配置](../configuration/agent.md)。

## 职责分工

| 对象 | 负责什么 |
| --- | --- |
| Agent | 持有运行配置、模型适配器、工具与存储资源 |
| Processor | 接收输入、加载 DST、记录事件、创建本轮 runtime |
| Pi Agent Core | 控制模型调用与工具调用的唯一循环 |
| Cota runtime | 构建请求上下文，适配模型和工具，提交执行事件 |
| DST / Store | 推导会话状态、持久化事实、恢复上下文 |
| Application / Channel | 管理并发、身份、会话访问和消息收发 |

Skill 是模型按需阅读的业务资源。读取 Skill 不会创建另一个 Agent，也不会自动执行其中步骤。Tool 是可执行能力；`tools.allow/deny` 控制业务扩展，执行环境控制 Pi 原生工具范围；Policy 提供业务指导，不能绕过工具权限。

## 生命周期

同一 Agent 可以创建多个 Processor；每轮工具通过 `for_execution()` 绑定独立用户视图，底层客户端仍由 Agent 共享管理。不要直接修改共享工具上的用户身份来承载并发请求。

直接使用 SDK 时，在 `try` 中调用 `await agent.async_setup()`，在 `finally` 中调用 `await agent.cleanup()`。初始化成功后重复调用会复用结果，关闭后需要重新加载 Agent。通过 Application 运行时，由 Application 完成初始化与关闭。

Agent 依次清理工具和子 Bot、已使用的模型客户端、自己打开的数据库连接池。使用 `Agent.load_from_path(path, store=existing_store)` 时，调用方负责关闭传入的 Store。委派给子 Bot 时，子 Bot 复用父 Bot 的 Store 并持有独立会话，不另外打开用户记忆库。

代码入口见 `cota/bot_loader.py`、`cota/bot_check.py`、`cota/agent.py` 和 `cota/application.py`。

相关文档：[配置总览](../configuration/overview.md) · [执行流程](execution-flow.md) · [Pi runtime](pi-runtime.md) · [Tool 适配](tool-adapters.md)
