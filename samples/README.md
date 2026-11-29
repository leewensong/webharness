# 道具示例包

`道具示例-灯笼.prop`：自建道具示例（manifest.json + 144 面旋转体灯笼 model.glb + 真实渲染的 PNG 缩略图 + LICENSE）。
灯笼高 0.6 m、底心为枢轴；`bounds_m`、accessor min/max 与真实顶点三处一致（由脚本算出，不手写）。

用法：WebHarness 文件面板 →「🧩 系统道具」→「我的」→「上传 .prop」→ 选这个包 → 卡片出现后点「加入房间」
→ 进 3D，在 3D 的文件面板里对生成的 `.glb` 点「摆入」。
注意 `.prop` 是安装包不是实例：直接当普通文件上传/拖进房间会得到一个不可摆放的下载文件。

重新生成：`python3 samples/make_example_prop.py --glb-out /tmp/lantern.glb`，再用渲染图打包：
`python3 samples/make_example_prop.py --thumbnail /tmp/lantern.png --out samples/道具示例-灯笼.prop`。
限制：`model.glb` ≤600KB、≤12k 面、包围盒 ≤3m，详见 `docs/SYSTEM_PROPS.md`。
