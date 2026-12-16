# 对话、业务指导和验证集

先查看 [对话模板](../assets/templates/conversation/agent.yml)。用一句话说明可帮助谁完成什么，给出入口示例。闲聊可以直接回复。遇到关键信息缺失，询问后结束这轮，等用户补充。用户改口时更新实际条件，取消时停止旧任务。

## 分工

- 一项可复用的业务流程放到 `skills/<name>/SKILL.md`。参照 [业务 Skill](../assets/templates/conversation/skills/clarify/SKILL.md.in)，生成文件去掉 .in。名称使用小写英文、数字和单连字符，和目录一致。description 说明何时用。正文只写输入、数据来源、关键判断、失败处理和交付要求。将长资料放在相邻目录按需读取。
- 查询外部数据先确认服务、字段、时效、错误语义和授权。公开网页可按需要开放 web_fetch。自有应用的只读实时信息可由 Context 返回，写入或有副作用的操作由经过鉴权的业务能力完成。先看实际工具 schema，再写调用说明。
- 固定文档可放 knowledge/。在 knowledge/KNOWLEDGE.md 写 YAML 前言 name、description，按需加 root（相对 Bot）和 include（相对资料根的路径列表），正文说明从哪里开始查。开放 query_knowledge。只纳入允许 Bot 读取的资料，确认外部路径在接收环境同样可用。
- 场景容易误判时维护 [policy/POLICY.md](../assets/templates/conversation/policy/POLICY.md)。前言写 name 和 description，用二级标题区分案例。Skills 引用实际可见名称，Thought 写一句可复用的业务原则，Result 是假设条件，Reply 是示例。避免照抄案例中的数字。运行时自动建索引，通过 policy_guidance 按需查阅。
- 用 [policy/eval/data.yml](../assets/templates/conversation/policy/eval/data.yml) 写独立测试。user 和 bot 交替，每个 bot 只写 reply-review 列表，每条只判断一个可观察要求。避免把同一案例直接复制成验证集。增加上下文修正、拒绝虚构和无结果的测试。

例如查询类助手可以用“帮我查一下”“就这周五，换到另一个城市”“先不用了”检查追问、条件保留和取消。实际工具的返回、来源与失败分支还要单独验证。
