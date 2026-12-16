# CLI 命令参考

```bash
cota --version
cota --help
cota skill --help
cota init --help
cota check --help
cota run --help
cota shell --help
cota workbench --help
cota annotate --help
cota eval --help
```

## skill

`cota skill path` 输出当前安装版本的官方开发 Skill 路径。`cota skill install` 将它复制到 Codex 的 skills 目录。可传 `--dest .agents/skills` 指定父目录。遇到同名目录会停止，详见[安装与更新](../tutorial/bot-builder.md)。

## init

`cota init` 复制官方示例到 cota_projects/weather 和 cota_projects/picture-book，跳过已存在的 Bot。过滤 workspace、数据库、日志、.cota 等运行状态。

`cota init DIR [--template conversation|task|application] [--delegate NAME ...]` 创建一个新 Bot，要求目标目录不存在。默认 conversation。task 启用可操作宿主机的 machine。每个子 Bot 用单独的 `--delegate NAME`，名称以英文字母开头，仅允许英文字母、数字、下划线和连字符，最多 64 个字符。生成独立的配置和空白端点示例。

## check

`cota check [--config DIR] [--strict]` 默认检查当前目录。遇到结构错误时以非零状态退出。尚未填写的模型字段会产生警告，默认允许检查空模板，`--strict` 下有警告就会失败。

检查范围包括主要 YAML 配置、对话模型引用、Pi 可见 Skill 与 Policy 引用、验证集结构、知识库声明、应用 Python 语法和 setup 声明、子 Bot 和工具策略。存在 skills/ 时通过 Cota 自带的 Pi 发现目录。检查不会调用模型、执行应用或业务脚本、安装依赖或创建数据库。动态注册的工具、实际权限、依赖可用性、外部服务和交付效果仍需运行验证。

## shell / run

```bash
cota shell --config cota_projects/weather --debug
cota run --config cota_projects/weather --chat-app --host 127.0.0.1 --port 5005
```

| 参数 | run | shell | 含义 |
| --- | --- | --- | --- |
| --config | ✓ | ✓ | Bot 目录，默认 ./ |
| --workbench | ✓ | ✓ | 打开 Cota 工作台，不额外采集模型诊断 |
| --debug | ✓ | ✓ | 打开同一个工作台，同时采集完整模型诊断和事件日志 |
| --log | ✓ | ✓ | 日志级别，默认 INFO |
| --chat-app | ✓ | | 挂载 /chat/ 配套聊天应用 |
| --host / --port | ✓ | | 默认 0.0.0.0 / 5005 |
| --ssl-cert / --ssl-key | ✓ | | 必须配对提供的 TLS 证书和私钥 |
| --tunnel [类型] | ✓ | | 临时公网通道；默认 localhostrun，可选 cloudflared/ngrok，依赖相应命令 |

通道选择使用 agent.yml/endpoints.yml 的 channels，不使用旧 --channel 参数。
shell 仅支持 direct，输入 `/stop` 退出；没有 --session 参数。默认每次启动新会话；显式启用 [定时任务](../components/scheduler.md) 后复用本地个人会话，方便重启后继续管理任务。

输入 `/file "文件路径"` 添加待发送附件，支持绝对路径、`~` 和相对启动目录的路径。可以连续添加多个文件，再输入说明并回车发送；直接回车发送纯附件，`/clear` 清空待发送列表。每条最多8个文件，每个1字节至20 MiB。添加时复制文件，不触发模型，详见[会话附件](../concepts/attachments.md#cmdline-输入)。

Bot 停止后可以执行 `cota workbench --config ./my-bot`，也可加 `--session SESSION_ID` 打开指定会话。这条命令只读已有持久化 SQL Store，不启动 Bot。见 [Cota 工作台](debug.md)。

## annotate

直接编写 policies/name/steps 不需要数据库。也可以从真实对话整理：

```bash
cota annotate export --config ./my-bot --session SESSION_ID --output review.yml
# 编辑 review.yml：补充或纠正 thought、skills、result、reply
cota annotate import --config ./my-bot --input review.yml --output reviewed.yml
```

export 从持久 SQL Store 读取 user_utter/bot_utter，生成一份待编辑 Policy 草稿。可重复提供 `--run RUN_ID` 只导出选中的轮次。
import 只校验文件格式和预算并写入新文件，不读取或修改会话数据库；没有来源版本或 policy_annotation Event。
手写文件同样可以 import。输出路径必须不存在，命令不会覆盖已有文件。

审核后将结果放入含 POLICY.md 的 policy/，重新加载 Agent 重建索引。
Skill 名称应与 Pi 目录一致；annotate 不重新实现 Skill parser 或在发现阶段执行策略。
见 [对话式标注](../concepts/skill-policy.md)。

## eval

在含有 agent.yml、endpoints.yml 的 Bot 目录执行 `cota eval` 即可，不需要必填参数：

```bash
cota eval
# 也可以在其它目录显式选择 Bot 和结果目录
cota eval --config ./my-bot --output /tmp/eval-1
cota eval judge --run /tmp/eval-1 --config ./my-bot --output /tmp/eval-rejudged
cota eval compare /tmp/eval-1 /tmp/eval-2 --output /tmp/eval-comparison
```

默认运行 policy/eval 下所有验证文件，评委优先使用 llms.evaluator，未配置时使用 llms.default；模型选择统一由 endpoints.yml 管理，配置错误不会静默回退。逐条 reply-review 由 LLM 评判，生成统一 JSON、Markdown 报告及执行/评委 Trace。输出目录不得已存在；省略 eval 的 output 时写入 Bot 下的 `workspace/evaluations/<run_id>/`。重评不运行 Bot，compare 不调用模型。详见[Bot 对话评测](../development/evaluation.md)。

| eval 参数 | 默认值 / 含义 |
| --- | --- |
| `--config` | `./`，当前 Bot 目录 |
| `--cases` | Bot 的 `policy/eval/`，可指定文件或目录 |
| `--case` | 仅运行指定的 `文件相对路径::案例name`，可重复提供 |
| `--repeat` | 1，每次使用独立案例状态 |
| `--output` | 新的结果目录；judge 和 compare 必填 |
| `--timeout` | 每轮 Bot 执行300秒 |
| `--judge-timeout` | 每轮评判120秒，eval 和 eval judge 均支持 |
| `--debug` | 额外保存 Bot 模型请求诊断；仅用于执行评测，不启动网页 |
| `--log` | WARNING，不影响默认进度提示 |

进度写入 stderr 并立即刷新；等待中的 Bot/评判请求每15秒提示耗时。报告路径写入 stdout；脚本读取 results.json，无需解析终端文案。不开 debug 也保存执行事件、工具结果、逐项评分及评委请求/响应。

执行与重评的退出码：0 全部通过；1 有不符合、无法判断或执行/评判不完整；2 配置、文件或入口错误。compare 的0只表示对比文件生成成功，是否改进应读取 comparison.json。
