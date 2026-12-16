# 应用和 Context

把长期业务对象放在 Bot 的 app/ 下，从 [app/main.py](../assets/templates/application/app/main.py) 的 `async def setup(app)` 接入。app 是 Cota 的 Application。用相对导入和 app.root，别依赖当前目录。无持续运行需求就不增加常驻进程。

## 两种输入

- 消息携带页面快照。Web 可使用 `await client.chat(text, messageId, {context: {item_id: selectedId}})`。SDK 用 `await app.submit(user_id=uid, session_id=sid, text=text, context={"item_id": selected_id})`。上限 8192 字节。页面状态只随本轮输入生效，不代表权限。重试保留相同 ID 和快照。
- 实时状态由应用注册只读 provider，模型按名称和描述选择 get_app_context。用 ctx.user_id 检查资源归属，再读取 ctx.input_context 中的对象。返回小型 JSON 结果，默认 5 秒、16384 字节。原始结果会被记录，排除口令和无关隐私。

按实际服务实现下列示意中的 Service。将示范时钟替换掉。

```python
from .service import Service

async def setup(app):
    service = Service(app.root)
    app.on_close(service.close)
    await service.start()

    async def status(ctx):
        return await service.status_for(ctx.user_id, ctx.input_context.get("item_id"))

    app.context.register("status", status, description="查看当前用户选中对象的最新状态")
```

注册清理回调后再启动资源，支持部分初始化和取消。关闭时逆序回收。启动后不能再注册 provider。默认只在单聊可见，仅对适宜共享的数据使用 shared=True，群聊和定时任务都可能读取。显式白名单保留 get_app_context。

## 常驻业务

持续采集、视频解码、推理和大量数据存储放在业务 worker 或独立服务。只把小型摘要、数据时间和可授权的引用提供给模型。不要每帧触发对话。周报由业务层汇总持久数据，按需允许 schedule，配置可恢复的 Store、时区和可靠投递渠道。定时会话独立，不能依赖用户上一轮的页面快照。多进程部署时避免重复占用同一设备。

通过 cota shell、cota run 或 Application.start() 验证 setup。测试错误用户、对象切换、离线、启动失败、关闭、重启。委派子 Bot 和 cota eval 不会启动这个入口，实时状态必须做 Application 集成测试。不要把 web 页面绑定到特定前端框架。
