# 设计文档 — UGC 道具系统

## 架构总览

```text
可信官方包 / 个人资产版本                  房间实例                         客户端
manifest + README + data                  room_files                     2D renderer
methods + renderer + schema       ─────▶  prop_asset_id + data  ─────▶   XR prop plugin
        │                                    │                            受限 invoke bridge
        ▼                                    ▼                                 │
prop_assets / 未来 asset_versions      POST .../{fileId}/invoke ◀──────────────┘
                                             │
                                    受审方法注册表 → 校验 → 新数据
```

三条边界：

1. **资产定义与房间数据分离**：代码和初始数据属于资产版本，任务等业务状态属于房间实例。
2. **方法与渲染分离**：逻辑函数产生新数据；2D/XR 渲染函数只展示数据并经统一接口调用方法。
3. **可信服务端方法与隔离第三方代码分离**：MVP 只执行仓库内受审方法；未来第三方逻辑应采用声明式动作或独立沙箱，不把用户 Python 直接 import 到 API 进程。

## 包格式 v2

```text
manifest.json          # packageFormat=webharness.prop/2, runtime, entries, actions, limits
README.md              # 人类与 Agent 说明书
data.json              # 初始实例数据
methods.py             # 受审服务端方法（MVP 官方包）
render.js              # 2D/XR 渲染函数
thumbnail.svg          # 官方静态缩略图；用户包沿用安全缩略图规则
schema.json            # 可选，数据校验
LICENSE                # 可选/发布时必需
```

`manifest.json` 的核心形状：

```json
{
  "packageFormat": "webharness.prop/2",
  "name": "任务看板",
  "version": "1.0.0",
  "kind": "task_board",
  "runtime": "trusted-methods-v1",
  "entries": {"data": "data.json", "methods": "methods.py", "renderer": "render.js", "docs": "README.md"},
  "actions": [
    {"name": "addTask", "access": "write", "description": "新增任务"},
    {"name": "moveTask", "access": "write", "description": "移动任务"}
  ],
  "capabilities": {"web": true, "xr": true},
  "pricePoints": 0
}
```

`room_files.prop_asset_id` 继续作为实例来源。后续应增加 `prop_asset_version_id` 和 `forked_from_*`，不能只靠可变化的资产行推断历史版本。

## 通用方法调用

```http
POST /api/rooms/{room}/files/{fileId}/invoke
Authorization: Bearer <token>
Content-Type: application/json

{"method":"addTask","args":{"title":"联调看板","status":"todo"},"baseUpdatedAt":"..."}
```

处理顺序：

1. 房间成员与实例存在性检查；只读/写方法分流。
2. 写方法执行 `_check_file_edit_allowed`，归档由既有房间检查拒绝。
3. 校验 `propAssetId` 与文件 kind，防止把方法套到任意 JSON 文件。
4. 在受控注册表中找资产运行时；不接受请求中的模块名、文件路径或代码。
5. 读取并解析实例数据；校验 `baseUpdatedAt`。
6. 调用纯函数 `invoke(data, method, args, context)`，返回 `(newData, result)`。
7. 序列化、大小检查、原子写文件、更新 `updated_at/by`、revision+1、提交后 `notify_room`。
8. 返回 `{...filePayload, method, result}`。

可信注册表显式映射 `task-board → app.prop_packages.task_board.methods.invoke`。新增官方道具只注册包，不向调用方暴露动态导入能力。

## 权限矩阵

| 操作 | 普通成员 | 房间治理者 | 个人资产作者 | 平台发布者 |
| --- | --- | --- | --- | --- |
| 读取房内实例 | 是（成员） | 是 | 仍须房间成员 | 仍须房间成员 |
| 调用写方法 | 有文件编辑权时 | 是 | 仍按房间权限 | 仍按房间权限 |
| 直接改实例数据 | 有文件编辑权时 | 是 | 仍按房间权限 | 仍按房间权限 |
| 改官方全局代码 | 否 | 否 | 否 | 经发布流程 |
| 改房间派生代码 | 否 | 是 | 仅当同时为治理者 | 不自动获得 |
| 改个人库代码 | 否 | 否 | 是 | 不自动获得 |
| 提交审核 | 对自己的资产 | 对可拥有的派生资产 | 是 | 审核/发布 |

## 渲染宿主

MVP 官方渲染器由受信端点下发，与平台同源。2D 只接收：`file`、`data`、`canEdit`、`invoke`、`refresh` 和文案工具；XR 复用 `xr-prop-host` 的 `create/preview/pick/.../dispose` 契约。

未来第三方渲染器必须改为 sandboxed iframe/worker + 消息桥：

- 不直接传 Bearer token；宿主代发固定实例的 invoke/read 请求。
- 限制网络、DOM、存储、消息大小、帧率和资源释放。
- 渲染器申请的能力在 manifest 中声明，实例化时可见。
- 未受审渲染器永远降级，不进入可信主页面执行。

## 保存、收藏和上架的数据模型（下一阶段）

建议新增：

- `prop_asset_versions`：不可变包版本、内容路径、SHA-256、审核状态、来源版本。
- `prop_forks`：来源资产/版本、派生资产、来源实例、操作者、时间。
- `prop_bookmarks`：`owner_id + asset_id + pinned_version_id`，唯一约束实现官方收藏标记。
- `prop_review_submissions`：版本、提交者、状态、自动扫描、人工结论和理由。

现有 `library_resources/resource_listings` 与 `prop_assets` 不应继续各自扩张。应先做资产类型适配层，再统一版本、审核、商店和授权，避免双写不一致。

## MVP 范围与明确暂缓

本次实现：官方任务看板完整包、官方目录价格字段、通用 invoke、可信方法注册、2D/XR 渲染器、包下载和测试。

暂缓：任意第三方服务端代码、房间派生代码编辑器、另存为我的道具、官方收藏、道具审核上架 UI、收费。上述能力在 tasks.md 保留，不用占位接口伪装完成。
