---
name: building-cota-bots
description: 用 Cota 创建、改造、测试和交付可运行的 Bot。Use when building or maintaining a Cota Bot, including agent.yml, endpoints.yml, business Skills, Policy and eval cases, file or multimodal tasks, persistent apps with Context, and specialist Bots as tools. 适用于从自然语言需求生成 Cota 项目、给现有 Bot 增加应用能力或排查交付问题。
---

# Cota Bot Builder

交付一个可独立运行、可验证、可移交的 Bot 目录。先找出用户要完成的具体任务、谁能使用、结果到哪里、如何判断成功。已有项目先读 agent.yml、README 和相关业务文件，保留用户改动与本地凭据。只询问会影响权限、费用或业务正确性且无法从项目确认的事项。

## 选最小的起点

在目标 Python 3.12+ 环境运行 `cota init --help`、`cota check --help`。若 CLI 缺失或版本不匹配，先核对当前环境和 Cota 来源。使用支持这些命令的发行包或已准备好 Pi 的源码环境。用 `cota skill path` 查看当前版本的官方资源，优先使用与运行时配套的模板。不要盲目升级用户环境。

| 需求 | 新目录的创建命令 | 按需阅读 |
| --- | --- | --- |
| 问答、查询、客服、多轮澄清 | `cota init my-bot` | [对话、业务指导和验证集](references/conversation.md) |
| 可信个人环境制作文件、运行脚本、多模态长任务 | `cota init my-bot --template task` | [任务、文件和续做](references/task.md) |
| 常驻服务、设备、业务页面或实时状态 | `cota init my-bot --template application` | [应用和 Context](references/application.md) |
| 需要独立说明、Policy、模型和执行记录的专业工作 | 在以上命令后加 `--delegate review`，可重复 | [专业子 Bot](references/delegation.md) |

模板只决定初始文件。混合需求选一个起点，再按需组合。不要增加 bot_type 或改 Cota 源码。已有目录只做增量修改，可在临时目录生成参照项目。无参数 `cota init` 会复制完整业务示例。不要把这个开发 Skill 装到业务 Bot 的 skills/ 中。

## 实现

1. 写出正常、缺信息、取消或失败各一个验收场景。把模板的示范角色、案例、脚本和说明换成用户的真实任务，删掉用不到的内容。只改名字不算完成。
2. 在 agent.yml 写清职责、边界和简短的用户交互原则。自定义 dialogue.prompt 时保留 `{{task_description}}`。鲜活数据来自工具或应用。业务步骤放业务 Skill，场景判断放 Policy，可确定的运算、校验和副作用交给代码。
3. 明确 deploy 与 environment。多人服务优先 `deploy: service` 和 `environment: {type: none}`。machine 允许操作宿主机，workspace 只是工作目录。不要为方便测试擅自开放。Pi 原生工具由 environment 管理，扩展能力按实际用途加入 tools.allow。定时任务需单独允许 schedule。不要自建模型循环、会话存储或投递队列。
4. 模型、渠道凭据等留在各自的 endpoints.yml。只把空白样例交付给接收方。禁止把密钥抄入对话、示例、日志或 Git。不得将已有用户配置覆盖为空。
5. 按 [验收和交付](references/verification.md) 执行检查和测试。汇报完成的任务、可运行命令、验证证据、未测项与剩余配置。只在用户明确要求时发布或推送。
