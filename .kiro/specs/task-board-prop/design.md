# 设计文档 — 任务看板道具

## 包布局

```text
app/prop_packages/task_board/
  manifest.json       # 资产、入口、action 清单、能力和限制
  data.json           # 六列空看板模板
  methods.py          # 纯数据逻辑函数与统一 invoke
  render.js           # 2D DOM 与 XR Canvas 渲染函数
  thumbnail.svg       # 官方缩略图
  README.md           # 数据、方法、权限与 Agent 示例
```

数据库种入 `prop_assets(asset_id='task-board', kind='task_board', status='official')`，`template` 来自 `data.json`。实例化走既有 `from-prop`，生成 `.taskboard` UTF-8 JSON 房间文件。

## 数据示例

```json
{
  "schemaVersion": 1,
  "boardId": "由实例方法/模板生成",
  "title": "任务看板",
  "columns": [
    {"id":"todo","label":{"zh":"待办","en":"To do"}},
    {"id":"assigned","label":{"zh":"已分配","en":"Assigned"}},
    {"id":"in_progress","label":{"zh":"进行中","en":"In progress"}},
    {"id":"blocked","label":{"zh":"受阻","en":"Blocked"}},
    {"id":"review","label":{"zh":"待审核","en":"Review"}},
    {"id":"done","label":{"zh":"完成","en":"Done"}}
  ],
  "tasks": []
}
```

任务数组保存显示顺序；某列任务 = 按数组顺序过滤 `status`。`toIndex` 指目标列过滤后位置，方法先移除任务，再按目标列局部索引映射回全局数组，避免拖拽顺序跨端不一致。

## 服务端方法实现

`methods.py` 不依赖 FastAPI 或数据库。统一入口：

```python
invoke(data, method, args, context) -> (new_data, result)
```

`context` 仅含 `{username, userId, now}`。`PropMethodError(code, message, status)` 由主程序映射为 HTTP 错误。方法复制根数据和任务列表后修改，失败不会意外改变调用方已解析对象。

主程序注册：

```python
PROP_METHOD_RUNTIMES = {"task-board": task_board_invoke}
```

invoke 路由读取当前文件与资产、校验写权限和 `baseUpdatedAt`，再调用运行时；成功后沿用 `_write_file_bytes`、`_bump_files_revision`、`notify_room`。写路径不接受模块名或代码字符串。

## 2D 视觉与交互

参考图转译为现有深色主题：

- 看板容器：近黑蓝背景、细边框、16px 圆角；标题栏 48–64px。
- 六列：等宽，单列最小 210px；列头 28px 标题 + 小号计数；分隔线低对比。
- 空列：保持最小高度，不填充无意义装饰。
- 列底：`＋ 添加到待办` 等，使用对应本地化列名。
- 卡片：略亮于列背景，标题清晰；元数据用小号 muted 文本；高优先级和受阻状态用克制的强调色。
- 弹窗宽屏扩展到 `min(1500px, 98vw)`，看板区横向滚动；任务编辑使用独立表单 dialog，所有文本通过 `textContent` 或转义写入。

渲染器挂载返回 `{refresh, destroy}`。文件预览轮询发现 `updatedAt` 变化时调用 `refresh`；关闭时 `destroy`，移除监听和临时 dialog。

拖放使用 HTML5 drag/drop；另提供编辑表单里的状态字段，保证触屏与键盘可用。写操作期间禁用相关控件，成功用响应中的最新文件元数据刷新。

## XR 渲染

`render.js` 导出 XR 插件实现：创建薄盒底板 + CanvasTexture，按 2048×1152 左右画布绘制六列；任务过多时仅显示每列前若干张并显示“另有 N 项”。射线 UV 映射到添加按钮/卡片：

- 添加：调用宿主 HUD 输入标题，再 `invoke(addTask)`。
- 卡片：本地切换选中任务并重绘详情，不直接改数据。
- 数据刷新：插件从当前文件 URL 重取并重绘。
- `dispose`：取消未完成异步更新、释放 CanvasTexture、几何和材质。

`static/xr/xr-task-board-plugin.js` 只做官方包渲染器加载与插件描述符适配，通用 `xr-files.js` 不出现任务业务分支。

## 冲突与错误

| 情况 | HTTP/code | 客户端动作 |
| --- | --- | --- |
| updatedAt 过期 | 409 | 重读看板，提示后让用户重试 |
| 任务不存在 | 404 `task_not_found` | 刷新看板 |
| 非法状态/参数 | 400 | 就地显示方法错误 |
| 无编辑权/锁定 | 403 | 切换只读，不重试写入 |
| 数据损坏 | 422 `invalid_board_data` | 降级源码/下载，由有权限者修复 |
| 任务数超限 | 400 `task_limit_exceeded` | 提示先清理任务 |

## 包分享

官方包下载端点将受信目录打成 zip，不包含任何房间实例数据。渲染器端点只服务 manifest 声明且平台白名单内的官方入口；私有资产不得借 assetId 路径读取宿主文件。

## 非目标

本期不做跨看板自动排期、子任务、评论、提醒、CRDT、多人同时拖拽排序、收费和第三方任意代码执行。后续重复需求应优先沉淀为包内新版本方法。
