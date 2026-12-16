# 专业 Bot 作为工具

仅在专业工作需要独立配置、Policy、评测或执行记录时拆分。通用查资料先考虑 query_knowledge，简单可复用流程先考虑业务 Skill。

- 新建时可用 `cota init team --template application --delegate review --delegate summarize`。把每个 [子 Bot 模板](../assets/templates/specialist/agent.yml) 的示范职责改为实际分工，特别是 system.description，它会进入父 Bot 的工具列表。避免多个相同描述。
- 已有项目可新增完整的 bots/review/，或写 bots/review.yml，内容仅为 `path: ../../review-bot`，相对引用文件解析。分享时优先内嵌完整目录。名称就是工具名，避免重复和保留名称。主 Bot 有白名单时加入 review。
- 子 Bot 使用自己的 agent.yml、endpoints.yml 和可选业务资料。保持 direct，不开启代理用户、二次委派或依赖 app/main.py。主 Bot 为 service 时子 Bot 必须显式设置 environment.type 为 none。共享进程中的依赖一起锁定。
- 父 Bot 调用时用 task 明确目标、必要事实、对象标识、时间范围、约束和返回要求。子 Bot 看不到完整父对话，追问时由父 Bot 解出“刚才那个”的对象，不得转交密钥或无关历史。
- 子 Bot 把结果返回父 Bot，由父 Bot 面向用户统一应答和交付。父 Bot 检查失败、超时和不完整状态。委派调用有独立 session_id、run_id，记录保存在父 Store。用工作台从父工具调用进入子记录，验证关联和入参，确认只产生一份用户回复。
