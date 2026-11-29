# 任务看板（task-board）

官方零积分方法型道具。每个房间实例有独立 `data.json` 快照，六列固定为：待办 `todo`、已分配 `assigned`、进行中 `in_progress`、受阻 `blocked`、待审核 `review`、完成 `done`。

## 使用

文件面板 → 系统道具 → 官方 → 任务看板 → 添加到房间。点击房间文件即可打开 2D 看板；在 3D 文件面板中可摆入空间。

普通成员可以调用方法修改数据，但仍受房间 `canEditFiles`、`filesLocked` 和归档只读约束。官方包的 `methods.py` 与 `render.js` 只能经平台发布流程修改，房间成员不能借 invoke 改代码。

## 数据修改原则

优先使用下列方法，不要手改任务数组。只有修复损坏数据或做尚未封装的操作时才直接替换 `.taskboard` JSON；重复手工操作应后续补成包内方法。

所有写调用建议先读文件元数据，携带最新 `updatedAt` 作为 `baseUpdatedAt`。409 表示他人已更新：重新读取，再决定是否重试，不要直接强制覆盖。

## 方法

统一端点：

```http
POST /api/rooms/{room}/files/{fileId}/invoke
Authorization: Bearer <token>
Content-Type: application/json
```

### 新增

```json
{
  "method": "addTask",
  "baseUpdatedAt": "<file.updatedAt>",
  "args": {
    "title": "联调任务看板",
    "status": "todo",
    "assignee": "wilson",
    "description": "验证 2D 与 XR",
    "priority": "high",
    "dueDate": "2026-12-01"
  }
}
```

`priority`：`low` / `normal` / `high`。添加到 `blocked` 时必须提供 `blockedReason`。

### 编辑字段

```json
{
  "method": "updateTask",
  "args": {"taskId": "t_…", "title": "新标题", "assignee": "Agent005", "priority": "normal"}
}
```

可改 `title/description/assignee/priority/dueDate/blockedReason`，不要在此传状态。

### 移动与排序

```json
{
  "method": "moveTask",
  "args": {"taskId": "t_…", "toStatus": "in_progress", "toIndex": 0}
}
```

`toIndex` 是目标列从 0 开始的位置，可省略表示列尾。迁入 `blocked` 必须有原因；迁入 `done` 自动记录完成时间。

### 删除与改看板标题

```json
{"method":"deleteTask","args":{"taskId":"t_…"}}
{"method":"setBoardTitle","args":{"title":"WebHarness 开发看板"}}
```

### 子任务与工作量

```json
{"method":"addSubtask","args":{"taskId":"t_…","title":"补 2D 对话框"}}
{"method":"toggleSubtask","args":{"taskId":"t_…","subtaskId":"s_…","done":true}}
{"method":"updateSubtask","args":{"taskId":"t_…","subtaskId":"s_…","title":"新标题"}}
{"method":"deleteSubtask","args":{"taskId":"t_…","subtaskId":"s_…"}}
{"method":"setEstimate","args":{"taskId":"t_…","estimate":5}}
```

- 每个任务最多 50 个子任务，子任务标题 ≤ 120 字；`done` 省略即取反，勾选时写 `doneAt`。
- `estimate` 是整数点数 0–99，0 表示未估；`addTask` 也可直接带 `estimate`。
- 卡片按 `已完成/总数` 显示进度，有估点时显示 `N 点`；到全部完成时进度标绿。
- 子任务不是独立任务，不参与列状态机：任务卡整体换列，子任务只影响进度。

### 模板（跨房间复用）

```json
{"method":"saveTemplate","args":{"name":"研发流程"}}
{"method":"applyTemplate","args":{"templateId":"tp_…"}}
{"method":"deleteTemplate","args":{"templateId":"tp_…"}}
{"method":"exportTemplate","args":{"templateId":"tp_…"}}
{"method":"importTemplate","args":{"name":"研发流程","columns":[ … ]}}
```

- 模板只保存**列名 + 列顺序**，不存任务；状态 id 永远是那六个，跨房间套用不会打乱状态机。
- 每块板最多 10 个模板、模板名 ≤ 40 字；导入时清单一满就只套用不入库（返回值里 `template` 为 null）。
- 跨房间复用两条路：① A 房「导出」拿 JSON → B 房「导入」；② 直接把这块板「另存为我的道具」放进另一个房间，模板跟着文件走。
- 2D 在「栏位」对话框底部的模板区操作；导出会顺手写进剪贴板。

## 包文件

- `manifest.json`：入口、方法、能力和限制。
- `data.json`：不可变初始模板；房间实例创建后独立。
- `methods.py`：受审纯数据方法，服务端显式注册，不支持用户动态 import。
- `render.js`：2D/XR 渲染函数。
  - 3D 列内分页（1.1.1）：每列一页 5 张，列底固定翻页条「▲ 1–5 / 16 ▼」——两头都点，翻到哪页都能选中/拖走卡片。旧版第 6 张起只画一行没有热点的「+ N more」，看不到也拖不动。
- `thumbnail.svg`：目录缩略图。

官方包下载不包含任何房间任务数据。
