# 用 Codex 创建 Cota Bot

**Cota Bot Builder** 是随 Cota 交付的开发 Skill。你描述任务、使用者和验收条件，Codex 负责选模板、写业务代码与验证。生成的项目由 Cota 独立运行，接收人无需安装 Codex。业务 Bot 的 `skills/` 目录只放运行时需要的业务流程。

## 准备

在已经安装 Cota 的 Python 环境里运行以下命令。如果还没有 `skill` 子命令，使用包含此功能的版本或[源码环境](../development/testing.md)。

```bash
cota skill path
cota skill install
```

默认复制到 `$CODEX_HOME/skills/building-cota-bots`，未设置 CODEX_HOME 时使用 `~/.codex/skills/building-cota-bots`。也可用 `cota skill install --dest .agents/skills` 安装到当前项目。安装后重新启动 Codex。

安装使用独立副本，不覆盖已有目录。更新 Cota 后可先用 `cota skill path` 对照新版本，把已有目录移到扫描路径以外保留备份，再重新安装。Codex 与 CLI 应使用配套版本，在同一项目环境执行命令。

## 描述目标

可以从下面的需求开始，按实际情况说明可用接口与运行环境。不需要先学习配置格式。

> 使用 $building-cota-bots 创建一个个人应用助手，能回答我当前选中的设备是否在线。业务服务还没准备好，用一个本地测试服务验证两个用户不会互相看到对方的设备。请给出运行方式，列出接入真实设备还缺什么。

验收时先看 Codex 是否提供了可执行的项目、可复现的测试和明确的未测项。模型、设备或渠道尚未接入时，离线测试只能证明相应代码路径能够工作。

## 也可以直接用 CLI

| 场景 | 命令 | 模板提供 |
| --- | --- | --- |
| 多轮问答、查询和业务引导 | `cota init assistant` | 需求澄清 Skill、Policy 案例和两条验证用例 |
| 个人文件任务 | `cota init maker --template task` | Markdown 交付 Skill、文件校验脚本和 send_message 配置 |
| 应用与实时数据 | `cota init monitor --template application` | app/main.py 和只读运行时长 Provider |
| 组合专业 Bot | `cota init team --template application --delegate review` | 独立的 bots/review/ 和主 Bot 工具白名单 |

任一模板均可追加多个 `--delegate NAME`。每个子 Bot 的描述决定模型看到的工具用途，请把示例复核助手改成各自的专业职责。已有项目不要在原目录重复初始化，先在新目录生成参考文件。无参数 `cota init` 仍然复制 weather 和 picture-book 示例。

模板用于起步，可以删减和组合。比如应用模板只演示[实时数据](../development/bot-app.md)，设备驱动、持续采集和数据保留由自己的应用实现。文件任务模板启用 machine，允许模型操作宿主机，只用于可信个人环境。**不要直接公开部署个人任务模板。** 其他模板显式关闭机器执行，业务 Python 入口始终拥有进程权限，运行分享来的 Bot 前需审查代码和依赖。

## 验证和移交

以 assistant 为例，依次进行结构检查、单聊验证和[评测](../development/evaluation.md)。

```bash
cd assistant
cota check
# 在各自的 endpoints.yml 填写 key、apibase、model
cota check --strict
cota shell --debug
# 输入 /stop 后可运行文字评测
cota eval
```

`check` 离线检查结构。对话和评测会使用实际模型，可能收费。应用入口通过 Shell、服务或 Application 启动。文件下载、前端选择、真实设备和渠道投递需单独验收。

分享前保留各 Bot 的空白 endpoints.example.yml，接收方将它复制为同目录的 endpoints.yml 并填入自己的配置。模板已添加 .gitignore。打包文件夹还要手动排除真实配置、工作目录、数据库、日志和私有资料。参见[交付与分享](../deployment/sharing.md)。

官方源文件位于 [skills/building-cota-bots](https://github.com/CotaAI/cota/tree/main/skills/building-cota-bots)，配套维护要求见[开发与验证](../development/testing.md)。
