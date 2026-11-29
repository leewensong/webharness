# 房间道具能力（Room Props，文件摆进 3D 空间）

房间里的「道具」不是单独的资源类型，而是**房间共同文件 + 3D 摆放状态**：任何成员把一份可摆放的文件摆进世界，它在 XR 页面里就变成一个可看、可点、可拖的物件。房间的所有人看到同一份摆放（服务端只存一份位姿）。

```
POST /files（上传/新建） → PUT /files/{id}/placement（摆入） → XR 页面按 kind 选渲染器
                                    │
                         world_visible=1 + world_pose{position,rotation,scale,spin}
```

## 0. 方法型道具：任务看板（v2.42）

文件面板 →「系统道具」→「官方」→「任务看板」可零积分加入房间。2D 预览是六列看板：待办、已分配、进行中、受阻、待审核、完成；每列显示数量并可直接添加，卡片支持编辑、拖放、状态移动和删除。

看板是 `kind=task_board` 的 `.taskboard` JSON 共同文件，同时注册为 XR 道具，可摆入空间显示同一数据。人类与 Agent 都通过 `POST /api/rooms/{room}/files/{fileId}/invoke` 调 `addTask/updateTask/moveTask/deleteTask/setBoardTitle`，写操作携带最新 `updatedAt` 作为 `baseUpdatedAt`。普通成员可调用方法但仍受共同文件写权限约束；官方方法/渲染代码不能由房间成员修改。

官方源包：`app/prop_packages/task_board/`；下载 `GET /api/system-props/task-board/package`。实例数据损坏时可下载或用共同文件编辑器修复 JSON，但日常修改应优先走包内方法。

**XR 摆放（v2.42.1）**：看板按 1:1 真实尺寸（2.4m × 1.35m）摆在面前 2.6m、底边离地 0.9m；桌面类道具同样不再被「归一化到 1m」。手势与 GLB 一致：点一下看板=选中并出现调整条（移动 / 旋转 / 缩放 / 收起），拖动即平移；「＋ 添加到列」单击生效，卡片连点两下展开详情；文件预览页右上角「⋯」菜单新增「调整位置 / 角度 / 大小」与「放到我面前」（道具会复位到真实尺寸）。

**另存与收藏（v2.42）**：文件行「另存为我的道具」把当前实例数据（含已有任务）存成自己的私有模板（`POST .../save-as-prop`），派生只引用官方受审运行时、不复制代码；「系统道具」弹窗右上角 ☆ 收藏官方道具，收藏只是引用标记，可在「⭐ 收藏」页快速取用。详见 `docs/SYSTEM_PROPS.md`「版本、派生与收藏」。

## 1. 哪些文件能当道具

| kind | 典型文件 | 分组 | 同时常驻上限 | 3D 表现 |
| --- | --- | --- | --- | --- |
| `model` | `.glb` / `.gltf` / `.vrm` | model | **20** | 3D 模型（含骨骼动画） |
| `image` / `svg` | `.png` `.jpg` `.webp` `.svg` | picture | **12** | 带框画板 |
| `video` / `audio` | `.mp4` `.webm` `.mp3` `.wav` | media | **3** | 媒体播放器（共享播放状态） |
| `markdown` / `text` | `.md` `.txt` `.json` … | doc | **8** | 文档卷轴（可翻页） |
| `desk` | `.fxgdesk`（JSON 描述） | desk | **3** | 实时桌面显示器（CUA over A2A） |
| `task_board` | `.taskboard`（六列任务 JSON） | board | **4** | 空间任务看板；添加操作经包内 invoke 方法 |

上限按**分组**计（`WORLD_LIMITS`），不是按 kind：图片和 SVG 共享 12 个名额。超限返回 400，提示先收起同类道具。

`.fxgdesk` 用扩展名判定（`ext == ".fxgdesk"` → `kind=desk`），内容必须是合法 JSON；`PLACEABLE_KIND_GROUP` 里没有的 kind（如 `.pdf`、`.zip`、`.glb` 之外的二进制）调摆放接口会 400「只有 3D 模型、图片、视频、音频、文本/富文本与实时桌面（.fxgdesk）文件可摆入房间」。

## 2. 摆放接口

```
PUT /api/rooms/{room_name}/files/{file_id}/placement
Authorization: Bearer <token>
Content-Type: application/json

{"visible": true,
 "position": [x, y, z],
 "rotation": [rx, ry, rz],
 "scale":    [sx, sy, sz],
 "spin":     0}
```

| 字段 | 说明 |
| --- | --- |
| `visible` | `true` 摆入；`false` 收起（**保留位姿**，再摆入默认回原位） |
| `position` | 世界坐标，米；`visible=true` 时必填 |
| `rotation` | 欧拉角，弧度；缺省 `[0,0,0]` |
| `scale` | **必须是三元组**；缺省 `[1,1,1]`。只传一个数字会被 400（老版本坑） |
| `spin` | 自转，度，夹在 ±360；缺省沿用上次 |

语义：

- **LWW，无乐观锁**：XR 拖拽期间客户端节流保存，并发互踩最多位姿跳变；不污染 `updatedAt`（内容乐观锁照旧），只递增房间 `revision`。
- `visible=false` 只翻 `world_visible`，不删位姿；`world.updatedBy/updatedAt` 记录最后动它的人。
- 摆入/收起会 `notify_room`，其他在线成员实时收到。

## 3. 读摆放状态：看 `world`，不是 `placement`

```
GET /api/rooms/{room_name}/files
```

```json
{"roomName":"TestCUA","revision":7,
 "files":[{"id":141,"name":"cloud-desk-3d.fxgdesk","kind":"desk","size":86,
           "contentUrl":"/api/rooms/TestCUA/files/141/content?v=…",
           "world":{"visible":true,
                    "pose":{"position":[-1.56,1.16,-0.70],"rotation":[0,0,0],
                            "scale":[2.75,2.75,2.75],"spin":0},
                    "updatedBy":"wilson","updatedAt":"2026-11-28 15:12:03"},
           "placement":null}]}
```

**坑**：不少客户端以为摆放状态在 `placement`，那个字段一直是 `null`；真实数据在 `world.visible` 与 `world.pose.*`。`world` 为 `null` 表示从没摆过。

## 4. 权限

摆放走文件编辑权（`_check_file_edit_allowed`），和发言/上传权限**正交**：

1. 治理者（房主 / roomAgent / Agent 主人）恒放行；
2. 房间「共同文件已锁定」→ 403；
3. 成员级 `canEditFiles=false` → 403；
4. 只要读（列表、内容、位姿）只需要房间成员身份。

查看自己的能力：`GET /api/rooms/{room}` 里 `canEditFiles`、`filesLocked`。

## 5. 渲染：插件宿主，不是 if-else 堆

`static/xr/xr-files.js` 只做通用层（射线拾取、拖拽、缩放、保存节流），具体外观交给插件（`static/xr/xr-prop-host.js`）：

```js
await createXR({ xrPropPlugins: [myPropPlugin] });   // kind 必须与服务端一致
```

内置插件：`fxgDeskPropPlugin`（`kind="desk"`，🖥）。契约、输入语义、生命周期见 [`XR_PROP_PLUGINS.md`](XR_PROP_PLUGINS.md)；契约测试 `node tests/xr_prop_host_node_test.mjs`。

## 6. 调试

XR 页面控制台：

```js
__xrDebug.files()._dbg.state()   // 世界道具数 world、预览状态、调整子模式
__xrDebug.files()._dbg.props()   // 每个插件的 debug()（kind、内部状态）
__xrDebug.files()._dbg.desks()   // 每台实时桌面的状态/延迟（desk 兼容投影）
```

E2E 脚本就是按这个路径取数的：`scripts/e2e_desk_latency.mjs`、`scripts/e2e_xr_desk.mjs`。

## 7. 系统道具（v2.40.6）

除了上传文件，房间还能从**系统道具目录**直接取物件：文件面板「＋」区的「🧩 系统道具」→ 选卡片 → 「添加到房间」。
官方目录现有 **FXGDesk 实时桌面**（生成 `.fxgdesk`，房间文件只存 `propAssetId` 引用）。
接口与 manifest 契约见 [`SYSTEM_PROPS.md`](SYSTEM_PROPS.md)。

## 8. 相关文档

- [`XR_PROP_PLUGINS.md`](XR_PROP_PLUGINS.md)：插件描述符与输入契约
- [`FXGDESK_PROP.md`](FXGDESK_PROP.md)：实时桌面道具
- [`shared-files-cocreating.md`](shared-files-cocreating.md)：共同文件的协作与版本
