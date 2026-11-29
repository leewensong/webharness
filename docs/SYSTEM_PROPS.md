# 系统道具目录（System Props，v2.40.6）

房间里的很多「物件」不该每次上传一份二进制：一台实时桌面、一个照明灯、一块白板——它们是**平台资产**，房间只存一个引用。系统道具目录就是这层资产表。

```
系统目录 prop_assets（assetId / manifest / 模板）
        │  用户点「+ 系统道具」挑一个
        ▼
房间文件 room_files（prop_asset_id 引用）+ world 摆放
```

首个官方道具：**FXGDesk 实时桌面**（`assetId=fxgdesk`，`kind=desk`，缺省资产）。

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

## 5. 路线：从「官方目录」到「创作者生态」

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

## 6. 测试

```bash
.venv/bin/python -m unittest tests.test_system_props -v   # 8 项
```

覆盖：目录含 FXGDesk 缺省资产、缩略图 SVG、实例化生成 desk 文件且内容可回读、重名加后缀、
peer 必须是本房间 Agent（人类/不存在都拒）、未知资产 404、非成员 403/404、锁文件与成员禁编辑。
