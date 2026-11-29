# 系统道具目录（System Props，v2.40.6 → v2.41.0）

房间里的很多「物件」不该每次上传一份二进制：一台实时桌面、一个照明灯、一块白板——它们是**平台资产**，房间只存一个引用。系统道具目录就是这层资产表。

```
系统目录 prop_assets（assetId / manifest / 模板）
        │  用户点「+ 系统道具」挑一个
        ▼
房间文件 room_files（prop_asset_id 引用）+ world 摆放
```

首个官方道具：**FXGDesk 实时桌面**（`assetId=fxgdesk`，`kind=desk`，缺省资产）。

v2.41 起支持**用户自建 3D 道具**：上传一个 `.prop` 包 → 进入「我的」→ 加进房间成为普通 3D 文件。

## 方法型道具与 UGC 边界（v2.42）

**任务看板**（`assetId=task-board`）是首个包含数据、受审逻辑函数与 2D/XR 渲染函数的官方方法型道具。包位于 `app/prop_packages/task_board/`：`manifest.json`、说明书、`data.json`、`methods.py`、`render.js` 和缩略图。加入房间时，初始数据复制为独立的 `.taskboard` 共同文件；房间之间不共享任务状态。

统一方法入口：

```http
POST /api/rooms/{room}/files/{fileId}/invoke
Authorization: Bearer <token>
Content-Type: application/json

{"method":"addTask","args":{"title":"联调看板","status":"todo"},"baseUpdatedAt":"<最新 updatedAt>"}
```

服务端根据实例的 `propAssetId` 查受审运行时注册表，再执行包内方法；客户端不能指定模块路径或提交服务端代码。写方法沿用共同文件编辑权、文件锁和归档只读，成功原子落盘并递增 revision，旧 `baseUpdatedAt` 返回 409。普通成员能调用方法，不代表能修改官方代码。

官方目录新增 `pricePoints`（当前全部为 0）、`actions`、`capabilities`、`rendererUrl`、`packageUrl`。源包下载只含官方包，不含任何房间实例数据。

任务看板方法：`addTask` / `updateTask` / `moveTask` / `deleteTask` / `setBoardTitle`；六列为 `todo/assigned/in_progress/blocked/review/done`。完整参数与 Agent 示例见官方包 `README.md`，产品需求见 `.kiro/specs/task-board-prop/`。

## 版本、派生与收藏（v2.42）

- **不可变版本**：`prop_asset_versions` 每行固化 manifest + 模板的 `package_sha256`，同一资产同内容只写一次；房间文件在 `room_files.prop_asset_version_id` 记录入房时的确切版本，所以「换版本全体生效」可追溯到具体版本。
- **另存为我的道具**：`POST /api/rooms/{room}/files/{fileId}/save-as-prop`，body `{name?, description?}`。只保存**数据模板**（含当前已有任务）与 `runtimeAssetId` 引用，不复制、也不能修改官方代码；资产记录 `sourceAssetId` / `sourceVersionId` / 来源房间与文件。返回体带 `forkedFrom`。派生资产只对作者可见（`status=private`），实例化时仍然是独立 `.taskboard` 共同文件。
- **官方收藏**：`GET/POST /api/prop-bookmarks`、`DELETE /api/prop-bookmarks/{assetId}`。收藏行只记 `assetId + versionId + pinned`，不复制包；`GET /api/system-props` 额外返回 `bookmarks` 分组，卡片 `bookmarked` 标记。
- 目录字段新增：`versionId`、`runtimeAssetId`、`sourceAssetId`、`sourceVersionId`、`bookmarked`、`canFork`。

**尚未完成**：任意第三方服务端代码执行、个人版本提交审核上架、派生资产（数据模板）的跨用户上架与授权。现有用户 `.prop` 上传仍是静态模型包，不应把它误认为完整 UGC 运行时。完整权限、派生、收藏和审核路线见 `.kiro/specs/ugc-prop-system/`。

## 1. 目录长什么样

```bash
curl -sS "$URL/api/system-props" -H "Authorization: Bearer $TOKEN"
```

```json
{"official":[{"assetId":"fxgdesk","publisher":"official","name":"FXGDesk 实时桌面",
  "version":"1.0.0","kind":"desk","description":"…",
  "thumbnailUrl":"/api/system-props/fxgdesk/thumbnail",
  "manifest":{"assetId":"fxgdesk","name":"FXGDesk","version":"1.0.0","kind":"prop",
              "bounds_m":[1.8,1.2,0.9],"pivot":"bottom-center",
              "textureSlots":[{"name":"screen","aspect":"16:9","dynamic":true,
                               "resolution":[1920,1080]}],
              "minClient":"2.40.6"},
  "isDefault":true,"minClient":"2.40.6","editable":false}],
 "mine":[]}
```

| 字段 | 说明 |
| --- | --- |
| `assetId` | 稳定资产身份（不用房间文件 id，文件会被重传/复用 id） |
| `kind` | 生成的房间文件 kind（当前只有 `desk`） |
| `manifest.textureSlots` | 客户端据此知道「哪个面是屏幕」；`dynamic=true` 表示要接实时纹理 |
| `manifest.bounds_m` / `pivot` | 摆放尺寸与轴心（1 单位 = 1 米，pivot 在底部中心） |
| `minClient` | 低于此版本客户端只渲染缩略图，不崩 |
| `editable` | `false` = 官方资产，普通成员只能引用不能改 |

缩略图是内联 SVG：`GET /api/system-props/{assetId}/thumbnail`（公开可读，不含任何房间数据）。

## 2. 实例化到房间

```bash
curl -sS -X POST "$URL/api/rooms/106/files/from-prop" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"assetId":"fxgdesk","peer":"Agent005","port":8050,"accessCode":"123456","title":"云沙箱"}'
```

返回与普通文件上传相同的 `{roomName, revision, file:{…}}`，多一个 `propAssetId`。

| 参数 | 说明 |
| --- | --- |
| `peer` | **必填**，必须是本房间的 Agent 成员（拼错会被 400 挡住，而不是摆进 3D 后只看到 peer_offline） |
| `port` | 1–65535，缺省取模板 8050 |
| `accessCode` | 对端要求人类授权时填；空 = 免授权模式 |
| `title` | 待机画面标题，≤40 字 |
| `name` | 可选，缺省「云桌面.fxgdesk」；重名自动加「 2」「 3」 |

生成的 `.fxgdesk` 内容就是 `{"peer","port","accessCode","fps","title"}`，随后按普通文件流程摆入 3D（`PUT .../files/{id}/placement`）。权限与上传同源：成员 `canEditFiles`、房间未锁文件；治理者恒放行。

## 3. 前端入口

文件面板「＋」区多了 **🧩 系统道具**：

1. 打开卡片网格（官方 / 我的 两个页签）；
2. 点 FXGDesk → 填对端 Agent（下拉里是本房间 Agent 成员）、端口、访问码、标题；
3. 「添加到房间」→ 文件列表出现一张卡片，点「摆入房间」进 3D。

官方目录为空时显示空态；「我的」页签为后续「用户自建道具 + 提交评审」预留。

## 4. 数据库

`prop_assets`：`asset_id`(unique) / `publisher` / `name` / `version` / `kind` / `description` /
`thumbnail_svg` / `manifest`(JSON) / `template`(JSON) / `file_name` / `is_default` / `status` /
`owner_id` / `min_client`。

- 官方行 `owner_id IS NULL`，随版本刷新（`_seed_builtin_props` 只更新官方行，用户行不动）。
- `room_files.prop_asset_id` 记录实例来自哪个资产；文件内容仍是**模板生成的一份快照**（`.fxgdesk` 只有 100 字节，复制成本可忽略）。将来上大模型资产时改存引用、内容走 `/api/system-props/{assetId}/content`，房间文件不再复制二进制。

## 5. 我的道具（v2.41.0）

### 5.1 包格式

一个 `.prop`（zip）最多 24 个条目、解压后 ≤8MB、整包 ≤4MB：

| 文件 | 必需 | 限制 |
| --- | --- | --- |
| `manifest.json` | 是 | `name` ≤40 字、`version` 必须 `x.y.z`、`kind` 只收 `model`、`bounds_m` 三边 ≤3 m、`pivot` 只收 `bottom-center` |
| `model.glb` | 是 | ≤600KB，glTF 2.0，自包含（buffer/image 不允许 `uri`） |
| `thumbnail.png|jpg` | 否 | ≤200KB、≤1024px；没有则服务端生成占位图 |
| `thumbnail.svg` | 否 | **不读不存**：SVG 可含脚本且会公开下发，安全来自「不下发」。包照常收下，缩略图用占位图，响应 `warnings` 里说明 |
| `preview.gif` / `LICENSE` 等 | 否 | 白名单外，不读不存 |

包里白名单内的重名（两个 `model.glb`、png+jpg 两张缩略图）直接拒：不同 unzip 实现取哪一份不一样，会出现「校验的和渲染的不是同一份」。

可直接拿 `samples/道具示例-灯笼.prop` 试跑：外层目录即 zip 根，上传后应看到「草稿」卡片。
重新生成：`python3 samples/make_example_prop.py --glb-out /tmp/x.glb`，缩略图用真实渲染（`--thumbnail`）。

服务端自动闸门（`_glb_prop_metrics`，v2.41.2 起**真实读 BIN chunk 的顶点、索引、贴图字节**，不信 accessor 自报的 min/max）：

- 三角面 ≤12,000、顶点总数 ≤40,000（非三角图元直接拒：TRIANGLE_STRIP/FAN/LINES 需先转成独立三角面）；
- 材质 ≤4、贴图 ≤4，单张贴图真实宽高 ≤1024px（显存按像素算，纯色 4096² 的包只有几十 KB 也会被拒）；
- 包围盒按真实顶点算，任一边 ≤3 m；节点上的 scale/rotation 必须烘进顶点后再导出；
- POSITION 必须 float32；拒绝 Draco、`KHR_mesh_quantization`、`KHR_texture_basisu`、`KHR_texture_transform` 与 morph targets；
- 顶点含 NaN/Inf、索引越界、bufferView 超出 BIN chunk 都拒；
- 任何外部 URI 直接拒——避免「上传时看着没事，别人打开时去外网拉资源」。

`manifest.bounds_m` 只做入库检查与留档；`manifest.serverMetrics` 是服务端实算的 `{triangles, vertices, materials, images, boundsM, min, max}`。
**两者都不参与摆放缩放**：客户端首次摆入时按加载后的真实几何（three `Box3`）归一化到约 1 m。

### 5.2 接口

```bash
# 上传（multipart，字段名 file）
curl -sS -X POST "$URL/api/props" -H "Authorization: Bearer $TOKEN" -F "file=@灯笼.prop"
# → {assetId:"u_ab12…", status:"draft", thumbnailUrl:"/api/props/u_…/thumbnail", modelUrl:"/api/props/u_…/model", size:…}

curl -sS "$URL/api/props/u_…/thumbnail"            # 公开（随机 id，不可枚举）
curl -sS "$URL/api/props/u_…/model" -H "Authorization: Bearer $TOKEN"   # 仅作者
curl -sS -X DELETE "$URL/api/props/u_…" -H "Authorization: Bearer $TOKEN"
```

配额：每人 ≤20 个、总字节 ≤8MB。`manifest.serverMetrics` 会记录服务端实算的
`{triangles, materials, images, boundsM}`，将来评审直接看这份数。

删除是**软下架**（`status='removed'`）：目录里不再出现、不能再新建实例；
已经加进房间的文件是复制过去的副本，继续可读、可摆放。

### 5.3 加进房间

`POST /api/rooms/{room}/files/from-prop` 现在按 `kind` 分流：

| kind | 房间文件 | 说明 |
| --- | --- | --- |
| `desk` | `.fxgdesk` 模板 JSON | 需要 `peer` 且必须是本房间 Agent |
| `model` | `.glb` 二进制副本 | 文件名取 `manifest name`.glb，重名加「 2」；之后按普通模型摆放（`model` 组上限 20） |

自建道具只有作者能实例化；官方道具所有房间成员都能用（受房间 `canEditFiles` 与锁限制）。

### 5.4 前端

文件面板 →「🧩 系统道具」→「我的」页签：

- 「上传 .prop」选包，服务端返回后立刻出现在网格（草稿徽标 + 大小）；
- 点卡片 → 只填「加入房间」，不需要对端 Agent（模型道具与 CUA 无关）；
- 卡片上的「删除」是软下架，二次确认。

## 6. 路线：从「官方目录」到「创作者生态」

已与 005/007 对齐的三层结构（尚未实现，先把接口留好）：

| 层 | 谁能用 | 状态 |
| --- | --- | --- |
| 私有道具 | 只有作者 | `prop_assets.owner_id` + `status='draft'` |
| 已提交 | 进审核队列，不进目录 | `status='review'` |
| 系统道具 | 全员可选 | `status='official'` |

评审闸门（自动先行，人工只看观感）：glTF-Validator 0 error、三角面 ≤12k、单文件 ≤600 KB、
贴图 ≤1024²、包围盒 ≤3 m、pivot 底部中心、**无脚本无外链**、无 NaN/退化三角。
下架只打 `status='deprecated'`：已放置的实例继续可用，只是不能新增——避免用户房间一夜清空。

包格式（`.prop` zip）：`manifest.json + model.glb + thumbnail.png + preview.gif + LICENSE`。
FXGDesk 的 manifest 就是官方参考实现。

## 7. 测试

```bash
.venv/bin/python -m unittest tests.test_system_props -v   # 8 项
```

`tests/test_system_props.py` 覆盖官方目录与 desk 实例化；`tests/test_user_props.py` 覆盖上传、
闸门拒绝（缺件/外链/面数/包围盒/材质/版本/kind）、配额、缩略图与模型权限、模型进房间与删除后实例仍可用。
