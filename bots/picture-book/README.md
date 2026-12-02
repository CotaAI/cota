# 绘本工坊

用一个可分享的 Bot 验证长链路创作：简报 → 故事与分镜 → 角色参考 → 逐页绘图/编辑 → 语言与视觉审校 → 中文 PDF → 下载交付。

本示例使用 **machine** 执行环境：Pi 的文件和 Shell 工具操作运行机器，不是访问聊天用户的电脑，也不是供不可信用户共用的隔离服务。Pi 的 cwd 是 Bot 下的 workspace/，不是沙箱。Web 界面用于部署者自己的验证；正式托管多人前需要真正的隔离执行环境。

文件与命令执行复用 Pi 原生工具。绘图使用 `image_generate`，正式视觉审校使用 `image_understand`，附件通过 `send_message` 交付；不启用 `web_fetch`。

## 准备

执行 `cota init` 后进入生成的 `cota_projects/picture-book`，在 `endpoints.yml` 配置三个入口：

| 配置 | 用途 |
|---|---|
| `llms.default` | 主对话、规划和工具调用，使用文本上下文，无需 `vision` 配置 |
| `llms.image-generate` | 图片生成与参考图编辑，`type: openai` 或 `qwen` |
| `llms.image-understanding` | 独立视觉模型，使用 OpenAI 兼容 Chat Completions 图片输入 |

分别填写 `key`、`apibase` 和 `model`。主模型不会因为配置了视觉入口而自动路由看图；此 Bot 明确使用 `image_understand` 审图，`read` 只读取文稿和文件，不能算完成视觉审校。

`scripts/book.py` 使用 PEP 723 内联依赖；安装 `uv` 和 Poppler（`pdftoppm`），并准备可嵌入的中文字体。macOS 可自动发现系统宋体；其它环境可在 `picture_book.font` 指定字体路径。

```sh
uv run scripts/book.py doctor
cota shell --config . --debug
```

doctor 只检查配置与依赖，不消耗模型额度，也不代表接口已经通过验收。新环境先用真实角色图、参考图新动作/编辑和一张中文样页验证，再批量成书。

此示例在加载时读取 policy/POLICY.md，建立本地 BM25 索引，不调用模型。主模型按需使用 policy_guidance 查阅业务案例，返回上限由清单的 top_k 决定；修改文件后重新加载。运行时使用 Pi 的 token 估算和压缩组件，支持同一条用户任务中的长执行链路。未知主模型容量时使用明确标记的 65,536 token 保守预算；可在 `llms.default.context_window` 填写经供应商确认的容量。Debug 的 Model Requests 显示预算来源、请求大小和实际用量。

可以输入：

> 给四岁孩子做一本小兔寻找云朵的温柔幻想绘本。先给我故事和分镜，确认后再绘图。成品A5横版环装，保留独立厚封面、单面扉页和封底。

完整流程可能产生多次付费请求；主模型负责决策，脚本不会隐式重试或切换模型。进度和作品在 `workspace/books/<作品名>/`，Cota Trace/历史在 `workspace/sessions.db`。shell 重启创建新对话，但可以告知作品名，让 Bot 检查文件继续；这不是自动恢复正在运行的外部请求。

Shell 中可用 `/file "/路径/参考图.png"` 添加参考图或资料，再输入说明并回车发送；直接回车可只发送附件，`/clear` 清空待发送列表。图片由 `image_understand` 的独立视觉服务检查，主模型根据其文字证据组织后续工作。

## 有限修订与审阅复用

插图按稳定对象标识管理，首次生成后最多再修两轮，换文件名不重置次数。原生 `image_generate` 不写旧配套 `generate` 的计数日志，因此 Bot 必须保存并核对制作记录；不能把 `status.production` 当作原生工具已强制执行的额度。PDF 排版版本只做追踪，不作为付费预算。已有完整图片与审阅证据先复用；结果未知时不盲目重试。

审阅先固定编号标准和 JSON 返回格式，保存成文件，原样传给 `image_understand.prompt`；目标图片通过 `image_path` 的真实绝对路径传入。成功后用 `review --tool-call-id` 导入该次实际调用。导入只读本 Bot 的 SQLite Store，不请求模型；核对图片 SHA-256、标准、模型和成功状态，再生成规范审阅证据。已有同图同标准证据先复用，不能重复调用工具求不同结论。`.bookbot/` 保存固定标准和规范审阅证据，原生图像调用由 Cota Store 记录；这些是作品文件，不是 Cota 的新 Event/数据库表。`image_inputs` 是服务实际见到的原标签，复用别名通过 `current_image_inputs` 对照，不伪造新的观察。

```sh
uv run scripts/book.py --project rabbit-cloud-v1 review --tool-call-id "实际成功调用返回的tool_call_id" --asset page-04
uv run scripts/book.py --project rabbit-cloud-v1 status
```

`status.production` 显示旧配套生成命令记录的次数和规范审阅位置；旧版未标识日志单列 `untracked_requests`，不会猜文件名或修改历史。未归属不代表没有花过额度：续作先核对旧记录与对象，不能以新 ID 把旧页面当作首次生成；未核实时先保留已有作品、继续非付费工作并报告。达到上限、结果未知或证据损坏时，命令返回非零退出码及可读 JSON（`reason`、`asset`、`retryable: false`、`next`）。Bot 应保留版本、停止该对象重试，继续独立工作并明确未验收项；不能换 ID、改标准或另建作品来绕过。真正改变要求的新制作任务须来自用户。

这些约束限制重复成本，审阅仍可能存在不确定性，不会自动把 `book.json.qa` 改为通过。相同图的观察冲突应如实标记待确认；可选审美建议不应触发无限重画。正式交付仍需完成原有验收；未完成时仅交付明确标记的审阅稿。

PDF 排版按**每个面**累计版本，`status.rendering` 显示版本数与未验收面。没有本地排版的三版本硬上限；修复文字、颜色和位置后，旧图通过证据不会自动应用到新图。已通过内容不做无关润色，局部修改只重绘和复核受影响页面；付费图像生成预算独立管理。

审阅标准写成编号列表，默认是必要项，可选项写 `[advice]`：

```text
1. 主角外形与参考图一致。
2. 中文完整、无裁切或遮挡。
3. [advice] 背景色可以更柔和。
```

`review` 返回 `pass`、`revise` 或 `uncertain`，并逐项保存证据；建议项失败不阻塞验收，无法解析或证据不全则为不确定。最终 PDF 面使用 `--asset pdf-face-01` 等稳定编号。正式 `validate` / `deliverables` 检查每个非空白渲染面是否有当前图像的 `image_understand` 通过证据；只读取图片、手工勾选 QA 或不完整评语不能通过。未完成时可使用明确标注的 `--draft`。命令默认输出完整的单行精简 JSON（问题、证据路径和哈希），完整原始报告仍保存在文件中；需要时加 `--full`，不要用 `head/tail` 截断输出或掩盖失败退出码。

`build` 支持 `image_fit: contain`（默认保留整图，可能留边）或 `cover`（居中裁切填满），不需要自行拼色带补背景。导出使用最多240dpi、高质量 JPEG 图片副本，原图不变、中文仍为矢量文字。仅更正注释、纸张说明等元数据不会重绘页面或清空视觉验收；内容变化通过 `changed_pages`、`pending_pages`、`invalidated_checks` 指明影响范围。打印说明和纸张数由清单生成，不直接修改生成文件。

`build` 和 `deliverables` 都会提前检查附件大小；默认每个文件20 MiB，若接收工具公布不同上限，传入 `--max-file-bytes`。超限时保留上一次有效成品并指出文件与实际字节数，审阅稿也须满足附件限制。

本示例最多100次模型决策；接近上限时 Runtime 提醒剩余额度，并在原预算内预留最后两次仅文字的收尾机会，保存并说明真实成果、未完成项。不会承诺在后台继续，也不会把未调用的附件发送说成已交付。启动较小预算（少于10次）的 Bot 不默认预留。

## Web 聊天与附件

退出 shell 后，在本 Bot 目录使用标准 Cota 入口：

```sh
cota run --config . --chat-app --debug --host 127.0.0.1 --port 5005
```

打开 `http://127.0.0.1:5005/chat/`。聊天页面可上传参考资料、发送只有附件的消息，并下载 Bot 交付的 PDF、预览和打印说明。附件通过正常 user_utter/bot_utter 保存，断线后从历史恢复；下载时重新校验当前会话权限，不使用匿名分享令牌。

绘本完成后，Bot 先运行 deliverables 获取经过检查的实际文件清单，再把清单中的路径传给 `send_message.paths`，省略 `target` 即交付到当前会话。Cota 为每个文件保存独立副本。默认每个文件最多 20 MiB，每条消息最多 8 个附件，实际限制见工具说明。实际字节保存在 `.cota/files/`，备份会话时须一并备份；Event 中只有稳定引用及元数据。

不再需要 Bot 专属 serve.py、下载接口或发布脚本。飞书文件上传/发送尚未实现，会明确报告不支持，不会只发送文字而丢弃附件。当前机器工具权限适合部署者自用；远程使用由部署方提供 TLS 和外围身份/会话授权，不要把机器权限直接开放给陌生人。

## Cota 运行与配套命令

以下是本 Bot 的部署适配，不属于通用 Skill。实际工具名、参数和许可由 Cota/Pi 运行环境提供；Skill 只定义所需能力及其验收标准。

- 从运行环境取得 Bot 根目录、工具工作目录及 Python 解释器；配套程序位于 Bot 根目录的 `scripts/book.py`，优先用 `uv run` 执行 PEP 723 依赖隔离。
- 作品位于 Bot 根目录 `workspace/books/<作品名>/`；`--project` 放在子命令之前，程序文件参数相对于作品目录。工具的相对路径以工具工作目录为准，一次 Shell 的 `cd` 不会改变后续调用。
- `doctor` 检查配置与依赖；`init/status` 建立或检查项目；`build` 排版；`validate/deliverables` 校验或取得交付清单。
- `image_generate` 使用真实参考图生成与编辑；`image_understand` 使用真实目标图和固定标准进行视觉审校。主模型根据文字证据决策，`read` 不作为正式审校入口。
- `review --tool-call-id` 只读导入成功调用；最终 PDF 面使用 `pdf-face-01` 等稳定对象。编号标准和 JSON 返回格式须原样传给视觉工具；当前图片哈希及必要项通过后才作为正式证据。
- `send_message` 负责附件交付；导出前按它公布的实际限制预检。正常命令输出完整的精简 JSON，不用管道或末尾成功命令掩盖失败退出码。

## 可执行能力与成品

通用创作流程由 [Skill](skills/creating-childrens-picture-books/SKILL.md) 提供，主文件保持原版；Skill 的[环境准备](skills/creating-childrens-picture-books/references/runtime-setup.md)只描述通用能力与验收；Cota 接入方式在本 README、Agent 配置及配套程序帮助中。[agent.yml](agent.yml) 描述模型能力的用途与业务要求。运行环境自动提供 Bot 根目录、工具工作目录和 Cota 的 Python 解释器；Agent 使用绝对路径调用程序，进入作品目录后也无需猜测 `../` 层数。

下面的手工命令在 Bot 根目录执行。使用 `uv run` 自动隔离依赖；命令参数、版式字段和示例通过脚本帮助按需查看：

```sh
uv run scripts/book.py --help
uv run scripts/book.py generate --help
uv run scripts/book.py review --help
uv run scripts/book.py build --help
```

多模态服务统一在 [endpoints.yml](endpoints.yml) 配置，由 Cota 注册的图像工具读取；供应商、模型型号和接口参数无需写入 agent.yml 或 Skill。常用执行命令：

```sh
uv run scripts/book.py init rabbit-cloud-v1
uv run scripts/book.py --project rabbit-cloud-v1 status
uv run scripts/book.py --project rabbit-cloud-v1 build
uv run scripts/book.py --project rabbit-cloud-v1 validate
uv run scripts/book.py --project rabbit-cloud-v1 deliverables
```

init 创建空模板，不能直接 build；Bot 应先把用户确认的分页、资产及图文坐标写入 book.json。项目命令使用 `--project 作品名`，放在子命令之前。绘图与看图分别调用 `image_generate` / `image_understand`；`review --tool-call-id` 只导入已有视觉调用的证据，不发送新请求。参数见工具 schema 与子命令 `--help`。Bash 调用时使用不超过300秒且足够的 timeout，不能把绘图任务裁成默认60秒。

build 输出 book.pdf、全部逐页渲染图、全书联系表、封面封底预览、打印说明和纸张映射。中文由 ReportLab 使用嵌入字体排版，图片模型不生成最终中文；每页位置由明确的毫米坐标决定，不强制统一版式。文字溢出或字体缺字会报错。内容、插图、字体或版式变化时，重新 build 会清除旧的审校通过标志，要求复核；输入一致时保留有效审校状态。暂不实现出血、CMYK、骑马钉拼版等印厂流程；需要这些规格时应另做匹配的制作方案。

版式字段严格校验：图片用 `asset`；文字支持 `text/box/font_size/align/fill/background/padding`，其中 `align` 为 left/center/right，`fill` 为 `#RRGGBB`。默认透明文字、`padding: 0`，不自动加底色、不设审美对比度硬阈值。可显式指定 `background: "#颜色"` 和毫米内边距；这只是可选设计能力，不是每页的默认处理。box 包含内边距；需要底色时仅覆盖实际行高。文字颜色、位置和分行由模型结合真实画面决定，最终检查整体美感、阅读与主体避让。`image_path`、`weight` 等未实现字段会报错，避免“改了参数但画面没变”。`build --help` 列出全部页面字段；`status` 列出 PDF 面号与对应资产，包含结构留白。构建返回输入哈希；输入未变且 PDF、逐页预览和交付文件完整时 `reused: true`，不重复渲染；产物损坏则重建并清除旧 QA。

`image_understand` 发送真实图片，`review --tool-call-id` 从 Store 核验并导入这次调用，报告保留 `image_inputs` 与调用来源。默认只需 `review --asset 稳定标识 --tool-call-id 实际调用ID`，程序从 Store 取得真实图片和完整标准，自动生成证据文件名。可选 `--image/--prompt` 仅用于额外核验预期输入，不能替换实际调用内容。按“问题、修改、复核”推进；付费图像初次生成后最多再修两轮，结果未知先核查。本地文字和排版没有三版本硬上限，status.rendering 的 versions 只用于追踪；没有明确改善时停止无效尝试并报告待办。版式修改后旧验收仅适用于旧版本，不能复用成新版本通过。命令直接执行，不接可能掩盖退出码的 `| tail` 等管道；脚本执行成功不等于画面或整本书验收通过。

审阅标准应以用户要求、事实与图文一致、角色连续性、可读性为必要项；纯审美和未指定的精确位置为 `[advice]`。侧视遮挡不等于角色少了轮子，不能把“看见四个轮子”强加为所有视角的要求。`review --help` 提供统一 JSON：每条 check 用 `status`，最外层用 `verdict`。标准确有错误时，先用修正标准取得真实审阅结果，再以 `--criteria-change-reason "修改原因"` 导入；旧标准与旧证据保留，旧通过不能证明新标准通过，不删除 `.bookbot` 重置记录。原因记录用于审计，不是外部授权或防篡改机制。

先规划图文共同叙事与自然留白，再生成构图。默认透明排版，利用画面色板、字号、分行与阅读动线解决字图匹配；不机械套框，不为挪动文字而反复重画插图。正文保持 PDF 矢量文字，审阅实际渲染页与必要局部，不能只检查原插图或全书缩略图。

可以完成独立工作后集中交付审阅稿与待定选项；对用户直接表达进展与具体问题，不复述接口排错、自我指令或把计划中的确认说成已收到。

原 Skill 的创作资料、主题指南和验证器完整保留。验证器通过不代表语言、视觉或实物打印自动合格；脚本不自动勾选审校。审校记录与实际页面必须一致。没有实物打印时保持 `print_tested: false` / `pending-physical-proof`。`deliverables --draft` 仅列出明确未验收的审阅稿；正式清单默认必须先 validate。脚本返回路径，由 send_message 完成通用附件交付。

图片请求日志保留提示词、参考图路径、模型名、输入/输出哈希；不保留密钥或 base64。成功生成且输入相同时复用；修改用新版本输出名。`started` 且没有图片表示请求结果未知，先检查供应商记录，不自动再请求。Shell 单次上限300秒，本轮整体上限3600秒和100次模型迭代；这不是后台任务队列。

## 单页试排：先看效果，再决定版式

```sh
uv run scripts/book.py --project rabbit-cloud-v1 preview --page 5
uv run scripts/book.py --project rabbit-cloud-v1 preview --page 5 --layout drafts/page-05-option-b.json
```

`--layout` 文件直接使用 book.json 中一个 page 对象的格式（含原 page 编号），不是另一套配置。可以调整 text_elements 的位置、字号、分行、颜色与图片裁切，保存有明确差异的候选；命令不会自动把候选应用到清单。

返回 `preview` 整页 PNG、`text_regions[].preview` 局部 PNG，以及实际换行数、字号和占用高度。整页按 144 dpi 渲染，局部保留原始像素供放大核对；使用现有 image_understand 看整页的图文关系，必要时看文字局部。测量只帮助判断能否排下，不自动评价好看或验收通过。

试排只写 `.bookbot/previews/`，不要求其它页的图已生成，不改正式 PDF、book.json、QA、审阅记录或正式版本计数。选定候选后将版式更新到 book.json，再 build 并检查真实成品。通用美观原则在 Skill 的 [视觉与图文版式](skills/creating-childrens-picture-books/references/visual-and-layout.md)，工具操作留在这里，Skill 不耦合 Cota 接口。

## 验证

Bot 附带14组、16轮 `policy/eval/data.yml`，重点验证业务理解、限制保持、缺项说明、取消、打印结构和不虚构交付：

```sh
cota eval --config . --debug
```

评委沿用 Cota 的 evaluator 优先、default 兜底规则。这些文本要求不是图像质量评测；完整成书需要真实多模态服务和成品审校。运行 machine 环境 Bot 的评测会暴露其机器能力，只有明确预期“不画图”的案例也不能作为供应商计费隔离措施。

仓库中的受控链路测试：

```sh
python -m pytest tests/test_picture_book_bot.py tests/test_picture_book_contracts.py tests/test_bot_templates.py -q
```

此命令在仓库根目录执行；测试用临时文件、受控图片/视觉响应和真实 Pi、PDF、HTTP/WebSocket。不会消耗真实 API 额度，也不声称真实绘图质量已经验证。PDF 测试需可选依赖和中文字体；缺少时明确跳过。

分享 Bot 定义时包含本目录的配置模板、bookbot、scripts、Skill、Policy 和 requirements，**不包含自己的凭证、workspace 或 .cota**。脚本是可信本地代码，保持依赖与代码来自可审阅来源。
