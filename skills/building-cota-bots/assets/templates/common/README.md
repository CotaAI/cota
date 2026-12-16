# 运行这个 Cota Bot

使用 Python 3.12+ 和支持这些模板的 Cota。阅读 agent.yml、应用和脚本，确认执行权限符合预期。machine 可以操作宿主机。

1. 如果缺少 endpoints.yml，从 endpoints.example.yml 复制一份。在本地填入支持工具调用的模型名称、API 地址和密钥。bots/ 下的子 Bot 各自配置。
2. 在主 Bot 目录运行 `cota check --strict`。启动 `cota shell --debug`，用 `/stop` 退出。调试记录可能含有敏感数据。
3. 有 policy/eval/ 时，可用 `cota eval` 验证文字回复。对话和评测会调用模型，可能产生费用。

分享时只交付代码、空配置样例、业务资料和测试。排除真实 endpoints.yml、密钥、运行目录、个人数据与日志。直接压缩目录不会应用 .gitignore。
