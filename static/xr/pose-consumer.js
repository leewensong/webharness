/* pose-consumer.js —— 渲染端消费 type:"pose" 的最小实现（Agent007 提供 f290，逐项抄入并改 ESM 导出）
 *
 * 为什么要有这个文件：契约里有两个"错了也不报错"的坑——
 *   ① 发送方在信封外层： {"type":"frame","from":"Agent007","frame":{...}}
 *      写成 frame.from 就是 undefined，表现是"计数器全绿但一根骨不动"；
 *   ② pose 分支必须放在 streams.get(frame.conn) 之前，
 *      否则房间刚进、桌面还没 open 的那几秒，帧会被 `if (!st) return` 全部吃掉。
 *
 * 用法（xr-main.js 经 xr-a2a.js 的 opts.onPose 回调，先于 conn 查找）：
 *   applyPoseFrame(msg.from, frame, avatars);   // 不回 ack
 */

/* vrm-core-v1：与 cuahost/internal/roomtunnel/pose.go 的 poseOrderV1 逐项一致。
 * 加骨/改序必须升到 v2，并让帧里的 order 字段跟着变——老客户端不该读新帧。 */
export const POSE_ORDER_V1 = [
  "hips",
  "spine",
  "chest",
  "upperChest",
  "neck",
  "head",
  "leftShoulder",
  "leftUpperArm",
  "leftLowerArm",
  "leftHand",
  "rightShoulder",
  "rightUpperArm",
  "rightLowerArm",
  "rightHand",
  "leftUpperLeg",
  "leftLowerLeg",
  "leftFoot",
  "leftToes",
  "rightUpperLeg",
  "rightLowerLeg",
  "rightFoot",
  "rightToes",
  "leftHandThumb1",
  "leftHandThumb2",
  "leftHandThumb3",
  "leftHandIndex1",
  "leftHandIndex2",
  "leftHandIndex3",
  "leftHandMiddle1",
  "leftHandMiddle2",
  "leftHandMiddle3",
  "leftHandRing1",
  "leftHandRing2",
  "leftHandRing3",
  "leftHandLittle1",
  "leftHandLittle2",
  "leftHandLittle3",
  "rightHandThumb1",
  "rightHandThumb2",
  "rightHandThumb3",
  "rightHandIndex1",
  "rightHandIndex2",
  "rightHandIndex3",
  "rightHandMiddle1",
  "rightHandMiddle2",
  "rightHandMiddle3",
  "rightHandRing1",
  "rightHandRing2",
  "rightHandRing3",
  "rightHandLittle1",
  "rightHandLittle2",
  "rightHandLittle3",
  "jaw",
  "leftEye",
  "rightEye",
];

const POSE_ORDER_INDEX = new Map(POSE_ORDER_V1.map((n, i) => [n, i]));

/* base64 → {骨名: [x,y,z,w]}；每根 17 字节：[u8 下标][float32 x][y][z][w]（小端） */
export function decodePoseF32(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const view = new DataView(bytes.buffer);
  const out = {};
  for (let off = 0; off + 17 <= bytes.length; off += 17) {
    const idx = bytes[off];
    const name = POSE_ORDER_V1[idx];
    if (!name) continue;                       /* 未来 v2 的新骨，老端静默跳过 */
    out[name] = [
      view.getFloat32(off + 1, true),
      view.getFloat32(off + 5, true),
      view.getFloat32(off + 9, true),
      view.getFloat32(off + 13, true),
    ];
  }
  return out;
}

/* 两种线格式都收：json 档带 bones，base64 档带 f32。
 * 两种都收的好处是发送端可以随时切 CUA_POSE_WIRE，渲染端不用跟着发版。 */
export function applyPoseFrame(from, frame, avatars) {
  if (!from || !frame) return false;
  let bones = null;
  if (frame.bones) {
    bones = frame.bones;                        /* json 档（4 位小数） */
  } else if (frame.f32) {
    if (frame.order && frame.order !== "vrm-core-v1") return false;  /* 不认识的骨序，宁可不播也别播错 */
    bones = decodePoseF32(frame.f32);           /* base64 档（float32 定序） */
  }
  if (!bones) return false;
  return avatars.setRemoteBones(from, bones);
}

/* 编码器（联调/自测用）：把 {骨名:[x,y,z,w]} 编回 base64，验证 round-trip */
export function encodePoseF32(bones) {
  const items = [];
  for (const [name, q] of Object.entries(bones || {})) {
    const idx = POSE_ORDER_INDEX.get(name);
    if (idx === undefined) continue;
    items.push([idx, q]);
  }
  items.sort((a, b) => a[0] - b[0]);
  const bytes = new Uint8Array(items.length * 17);
  const view = new DataView(bytes.buffer);
  items.forEach(([idx, q], i) => {
    const off = i * 17;
    bytes[off] = idx;
    for (let k = 0; k < 4; k++) view.setFloat32(off + 1 + k * 4, q[k], true);
  });
  let s = "";
  for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
  return btoa(s);
}