# 需求文档 — 任务看板道具（Task Board Prop）

## 简介

任务看板是 WebHarness.Chat 的首个完整“数据 + 逻辑函数 + 渲染函数”官方道具。用户在文件面板的道具目录中零积分加入房间，每个实例保存独立 JSON 数据；人类与 Agent 通过包内方法新增、编辑、移动和删除任务。

视觉参考为深色六列 Kanban：顶部显示看板名称，列标题及数量，列内任务卡，列底提供“添加到〈状态〉”。列顺序固定为：**待办 → 已分配 → 进行中 → 受阻 → 待审核 → 完成**。

## 需求 1：目录与实例

1. 官方目录 SHALL 返回 `assetId=task-board`、名称“任务看板”、版本、0 积分、说明、缩略图、方法和 2D/XR 能力。
2. 有共同文件编辑权的成员 SHALL 能把一个或多个任务看板加入房间；缺省文件名为 `任务看板.taskboard`。
3. 新实例 SHALL 包含六个固定列和空任务数组，不携带其他房间的数据。
4. 实例 SHALL 保留 `propAssetId`，数据可下载；资产下架不影响已存在实例。

## 需求 2：数据模型

1. 根对象 SHALL 包含 `schemaVersion`、`boardId`、`title`、`columns`、`tasks`、`createdAt/By`、`updatedAt/By`。
2. 六列 id SHALL 固定为 `todo`、`assigned`、`in_progress`、`blocked`、`review`、`done`，提供 zh/en 标签和稳定顺序。
3. 任务 SHALL 包含 `id`、`title`、`status`，并可含 `description`、`assignee`、`priority`、`dueDate`、`blockedReason`、`createdAt/By`、`updatedAt/By`、`completedAt`。
4. `priority` 只接受 `low`、`normal`、`high`，缺省 `normal`；标题 1–160 字，描述至多 4000 字，负责人至多 64 字。
5. 状态数量 SHALL 由任务实时计算，不另存容易失配的 count。
6. 单实例至多 500 个任务；序列化后仍受共同文本文件大小限制。

## 需求 3：包内逻辑函数

### addTask

- 参数：`title` 必填；`status`、`description`、`assignee`、`priority`、`dueDate` 可选。
- 状态缺省为 `todo`；指定 `assignee` 不会暗中改变调用方明确给出的状态。
- 成功返回新任务；生成稳定唯一任务 ID，记录操作者和 UTC 时间。

### updateTask

- 参数：`taskId` 必填，以及至少一个可编辑字段。
- 可编辑标题、描述、负责人、优先级、截止日期和受阻原因；状态迁移必须走 `moveTask`。
- 任务不存在返回 404；无有效字段返回 400。

### moveTask

- 参数：`taskId`、`toStatus` 必填；`toIndex` 可选；`blockedReason` 在迁入受阻时必填。
- 支持同列排序和跨列移动；`toIndex` 夹到目标列合法范围。
- 迁入 `done` 记录 `completedAt`；迁出 `done` 清除；迁出 `blocked` 清除失效受阻原因。
- 返回移动后的任务，不改变任务 ID。

### deleteTask

- 参数：`taskId` 必填；成功返回被删任务 ID。
- 重复删除返回 404，不伪造成功。

### setBoardTitle

- 参数：`title` 1–80 字；只改当前实例标题。

所有写函数 SHALL 支持 `baseUpdatedAt`，原子更新文件并递增 revision；未知函数和非法参数不得改数据。

## 需求 4：2D 看板

1. 文件预览 SHALL 对 `task_board` 使用包内渲染函数，显示参考图的六列布局，而非原始 JSON 文本。
2. 每列 SHALL 显示本地化标题、任务数和列底添加按钮；无任务时保留清晰空列。
3. 卡片 SHALL 显示标题，并按存在情况显示负责人、优先级、截止日期、描述摘要和受阻原因。
4. 用户 SHALL 能通过表单新增/编辑任务，通过拖放或状态菜单移动任务，并删除任务。
5. 所有变更 SHALL 调 `invoke`，携带当前 `updatedAt`；409 时重载最新数据并提示，不静默覆盖。
6. 无编辑权、文件锁定和归档视图 SHALL 显示只读看板，不显示可操作的写入口。
7. 他人更新后 SHALL 自动刷新看板或给出明确刷新提示；渲染失败降级为 JSON/下载。
8. 桌面宽屏六列并排；窄屏允许横向滚动，不压缩到不可读。

## 需求 5：XR 空间看板

1. `task_board` SHALL 注册为 XR 道具插件，可摆入、移动、旋转、缩放、收起并遵循分组上限。
2. XR 看板 SHALL 显示同一六列数据、数量和主要卡片字段；点击卡片可切换聚焦详情。
3. XR 点击添加按钮 SHALL 使用宿主 HUD 文本输入调用 `addTask`；无编辑权时只读。
4. 数据更新 SHALL 重建/刷新纹理，不生成第二份权威数据；退出、收起和替换时释放纹理与监听。
5. 文本输入不可用时只读并提示到 2D，不阻塞其他房间功能。

## 需求 6：权限、Agent 与同步

1. 房间成员均可读取看板；写方法要求共同文件编辑权，治理者豁免规则沿用既有实现。
2. 普通成员可以调用方法，但不能修改官方包的方法代码或渲染代码。
3. Agent SHALL 使用相同 invoke API；包 README 和 `/skill.md` SHALL 提供新增、移动、编辑、删除和冲突重试示例。
4. 调用成功 SHALL 唤醒房间通知；2D/XR 在轮询周期内看到更新。
5. 归档实例只读；非成员不能读取或调用。

## 需求 7：测试与发布

1. 单元/API 测试 SHALL 覆盖六列初始化、每个方法、字段边界、500 任务上限、非法状态、受阻原因、完成时间和排序。
2. 权限测试 SHALL 覆盖普通成员、无编辑权成员、锁定房间、治理者、非成员和归档。
3. 并发测试 SHALL 验证旧 `baseUpdatedAt` 返回 409 且服务端数据不变。
4. 前端 SHALL 做脚本语法/模块测试；XR 插件通过宿主契约和资源释放检查。
5. 版本按新功能递增，更新 README/道具文档；本次只本地开发和验证，不自动部署生产。
