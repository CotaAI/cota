# Bot 应用入口与 Context

如果 Bot 需要一直维护业务对象，或要理解用户正在查看的页面，可以使用下面两个互相独立的接口。纯配置 Bot 不需要增加文件。

| 需要回答的问题 | 接入方式 | 取值时机 |
| --- | --- | --- |
| 用户说的「这个摄像头」是哪个 | 提交消息时附带 `context` | 发送消息时固定 |
| 摄像头此刻是否在线 | 在 `setup` 中注册 Provider | Pi 调用 `get_app_context` 时查询 |

## 启动自己的应用

在 Bot 的 `agent.yml` 旁新建 `app/main.py`。只需要定义一个 `async def setup(app)`。下面的示例把业务代码留在自己的 `app/camera.py` 中。

```python
from cota import Application
from cota.app import ContextRequest
from .camera import CameraService


async def setup(app: Application):
    camera = CameraService(app.root)
    app.on_close(camera.close)
    await camera.start()

    async def status(ctx: ContextRequest):
        selected = ctx.input_context.get("camera_id")
        return await camera.status_for_user(ctx.user_id, selected)

    app.context.register("cameras", status, description="查看当前用户可访问的摄像头及在线状态")
```

`CameraService` 由业务应用实现。可先运行仓库中的 `examples/bot-app`，它直接读取应用运行时长，无需摄像头或其他服务。

- `app` 是实际的 `Application`。通过 Bot 目录加载时，`app.root` 是该目录的绝对路径。未设置 `agent.config_path` 的纯 SDK 实例不会扫描当前工作目录。
- `cota run`、`cota shell` 和 `Application.start()` 使用同一入口。Cota 初始化 Agent 后调用一次 `setup`，完成后启动 Channel，再接收消息、执行定时任务和恢复待处理输入。不要在 `setup` 中调用 `app.start()`、`app.close()` 或提交对话。
- 各实例使用独立包名加载 `app/main.py`。使用相对导入，其他文件不会被递归发现。一个 Agent 同时由一个 Application 持有。不同服务进程仍会各自启动应用，独占设备需要由业务服务协调。
- 在开始初始化资源前注册 `app.on_close(callback)`，让回调能处理部分启动。退出或启动失败时按注册逆序释放，随后清理 Agent。回调可为快速同步函数或异步函数，异步清理默认每项等待 5 秒，异常会写日志并继续清理。保持回调可取消，避免同步阻塞事件循环。
- 业务服务自行管理后台任务、线程和独立进程。等服务就绪后从 `setup` 返回，持续推理和视频解码放到后台，退出时由对应回调停止并回收。
- 单独加载 Agent、训练、评测、历史查看和委派子 Bot 不自动运行入口。评测和子 Bot 不能使用这个入口注册的实时数据。调试 Shell 仍会启动真实应用。

## 随消息提交页面状态

```python
submission = await app.submit(
    user_id=authenticated_user_id,
    session_id=authorized_session_id,
    text="它在线吗？",
    context={"page": "playback", "camera_id": "living-room"},
)
```

Web 的 HTTP 消息请求体和 WebSocket 的 `send` 帧接受同一个 `context` 字段。浏览器客户端可用第三个参数提交。

```javascript
await client.chat("它在线吗？", messageId, {
  context: {page: "playback", camera_id: selectedCameraId}
});
```

只提交理解这条消息所需的少量信息。页面变化本身不会触发模型。输入快照是最多 8192 字节的 JSON 对象，保存在 `user_utter.payload.context` 中，参与输入去重。重试时复用原始快照和消息 ID。同一 ID 对应不同内容会产生冲突。

本轮每次模型请求通过 Pi 的临时 `runtime_context.input_context` 读取触发输入的快照。页面信息不会追加成一条对话，也不会自动沿用到下一轮。普通聊天历史不返回快照，完整事件、模型请求和浏览器待发缓存中可能留有这些数据。不要放入凭据或无关隐私。

## 按需读取实时状态

`app.context.register(name, provider, description=..., shared=False)` 在启动前或 `setup` 期间注册。名称唯一，描述写明适用场景。启动完成后不再添加 Provider。模型先看到可用名称和描述，按需调用 `get_app_context(name)`。若已配置 `tools.allow`，请将 `get_app_context` 加入允许列表。`tools.deny` 可禁用读取工具，随消息提交的页面数据独立生效。

Provider 是接受一个参数的只读异步函数。Cota 从触发事件绑定 `ctx.user_id`、`ctx.session_id`、`ctx.channel`、`ctx.run_id`、`ctx.scope` 和只读的 `ctx.input_context`。不要信任页面提供的身份或权限。业务代码必须在每次读取时检查当前用户是否能访问目标对象。

默认只在单聊中提供。仅对允许共享的数据显式设置 `shared=True`，它还会在群聊与定时任务中可用。三种执行范围分别为 `direct`、`group`、`scheduled`。定时任务使用独立会话，可能投递到共享目的地。请勿把单聊私有信息开放给共享范围。

每次调用都会读取当前值。返回 JSON 数据，默认上限 16384 字节，协作式超时 5 秒。结果包含 `observed_at` 和 `data`。失败时模型只收到简短错误。原始结果保存在 `tool_result` 中，可通过工作台的 Events 查看。后续轮次的模型请求只保留读取提示，实时状态需要重新查询。

## 依赖与交付

每个独立 Bot 可以提供自己的 `pyproject.toml` 和 `uv.lock`。项目包含 `pyproject.toml` 时由项目管理依赖，CLI 跳过旧的 `requirements.txt` 自动安装。接收方在 Bot 目录运行 `uv sync --locked` 和 `uv run cota run`。同进程依赖必须兼容，无法兼容的组件可以独立运行，再从应用代码连接。

**只运行可信 Bot。** `app/main.py` 和导入的 Python 代码拥有服务进程权限。uv 隔离依赖环境，`environment.type: none` 限制 Pi 原生工具，两者均无法限制 Python 应用权限。分享前审查入口和依赖，移除私有数据。
