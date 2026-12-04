/* 屏幕形状 → 3D 桌面的几何（纯数值，不依赖 three，便于单测）。
   手机竖屏 9:19.5 的画面套进 16:9 的显示器框会被拉扁，所以按 shape 算一套尺寸。 */

/* 屏幕形状：不同设备的屏宽高比。Android 版要把云端手机屏摆进 3D，16:9 的显示器形状
   套 9:19.5 的画面会被拉成胖子，所以按 shape 重建几何。
   android 取 Pixel 3D 的实际输出帧 576×1280（=0.45），与 phone 的 9:19.5(0.4615) 区分开：
   CUA 的 Android 端按 576×1280 编码，屏形差 2.5% 就会在四边留黑边或裁画面。 */
export const DESK_SHAPES = { desktop: 16 / 9, laptop: 16 / 10, tablet: 4 / 3, phone: 9 / 19.5, android: 576 / 1280 };
const SHAPE_WIDTH = { desktop: 0.94, laptop: 0.94, tablet: 0.72, phone: 0.34, android: 0.36 };

/* 尺寸（米）：按 shape 算一套几何。屏幕宽固定（手机更窄），高按宽高比推，
   边框与控制条都按屏宽等比缩 —— 手机那块看起来才像手机，而不是缩小的显示器。 */
export function deskMetrics(shape, aspect) {
  const name = DESK_SHAPES[shape] ? shape : "desktop";
  const ratio = Number(aspect) > 0 ? Math.min(4, Math.max(0.25, Number(aspect))) : DESK_SHAPES[name];
  const SW = SHAPE_WIDTH[name];
  const SH = +(SW / ratio).toFixed(5);
  const BEZEL = +(SW * 0.032).toFixed(5);
  const CH = +(SW * 0.08).toFixed(5);
  const FH = +(SH + BEZEL * 2 + CH).toFixed(5);
  const FW = +(SW + BEZEL * 2).toFixed(5);
  const CTRL_PX_W = 1024;
  return {
    shape: name, ratio, SW, SH, BEZEL, CH, FH, FW,
    FD: 0.045,
    SCREEN_Y: +(FH / 2 - BEZEL - SH / 2).toFixed(5),
    CTRL_Y: -(FH / 2 - BEZEL - CH / 2),
    NECK_W: +(SW * 0.085).toFixed(5), NECK_H: +(SW * 0.17).toFixed(5),
    BASE_H: 0.02, BASE_D: +(SW * 0.234).toFixed(5), BASE_W: +(SW * 0.425).toFixed(5),
    CTRL_PX_W, CTRL_PX_H: Math.round(CTRL_PX_W * CH / SW),
  };
}

/* 安卓导航键 dock（v2.51.0）：贴在机身右侧的一条竖排按钮位
   （电源/音量±/返回/主屏/任务）。宽度取屏宽的 20%，高度取屏高的 54%，
   水平位置 = 机身右沿 + 一点缝 + 半个板宽，所以它永远不进屏幕区域。
   位置单独抽出来是为了能直接单测「不压屏、不出机身」这两条硬约束。 */
export function deskNavMetrics(m) {
  const NAV_W = +(m.SW * 0.2).toFixed(5);
  const NAV_H = +(m.SH * 0.52).toFixed(5);
  return {
    NAV_W, NAV_H,
    NAV_X: +(m.FW / 2 + m.SW * 0.022 + NAV_W / 2).toFixed(5),
    NAV_Y: +(m.SH * 0.06).toFixed(5),
  };
}
