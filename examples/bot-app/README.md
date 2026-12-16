# 运行状态 Bot

把这个目录复制到自己的工作目录，在 `endpoints.yml` 中配置支持工具调用的模型。需要使用包含应用入口功能的 Cota 版本。

在复制后的目录执行以下命令，可以直接使用本地 Cota 源码。

```bash
uv add --editable /path/to/cota
uv run cota shell --debug
```

问两次「应用已经运行多久了？」。在工作台中查看 `get_app_context` 的两次读取时间和运行秒数。退出再启动，计时从零开始。

如果使用已发布且包含该功能的 Cota，在此项目中用 `uv sync` 建立环境即可。分享时保留 `uv.lock` 并检查依赖来源，移除本地路径、凭据、数据库、虚拟环境与运行数据。
