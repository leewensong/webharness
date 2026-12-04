/* 桌面屏形几何（v2.48.0）：纯数值模块，直接 import 就能测。 */
import test from "node:test";
import assert from "node:assert/strict";
import { DESK_SHAPES, deskMetrics, deskNavMetrics } from "../static/xr/xr-desk-shape.js";

test("五种屏形的宽高比与屏幕尺寸（含 Android 576×1280）", () => {
  for (const [shape, ratio] of Object.entries(DESK_SHAPES)) {
    const m = deskMetrics(shape);
    assert.equal(m.shape, shape);
    assert.ok(Math.abs(m.SW / m.SH - ratio) < 0.01, `${shape} 宽高比应≈${ratio.toFixed(2)}`);
  }
  assert.equal(deskMetrics("desktop").SW, 0.94);
  assert.ok(deskMetrics("phone").SH > deskMetrics("phone").SW, "手机是竖屏");
  assert.ok(deskMetrics("tablet").SW > deskMetrics("tablet").SH, "平板是横屏");
  const android = deskMetrics("android");
  assert.ok(Math.abs(android.ratio - 0.45) < 1e-9, "Android 取 576/1280 = 0.45");
  assert.ok(android.SH > android.SW, "Android 是竖屏");
  assert.notEqual(android.SH, deskMetrics("phone").SH, "android 与 phone 不是同一块屏");
});

test("边框与控制条随屏宽等比缩，整体外框把屏幕和控制条包住", () => {
  for (const shape of Object.keys(DESK_SHAPES)) {
    const m = deskMetrics(shape);
    const ratio = m.SW / 0.94;                       // 相对桌面显示器
    assert.ok(Math.abs(m.BEZEL - 0.03008 * ratio) < 1e-4, `${shape} 边框应等比`);
    assert.ok(Math.abs(m.CH - 0.0752 * ratio) < 1e-4, `${shape} 控制条应等比`);
    assert.ok(m.FH > m.SH + m.CH, "外框要比 屏幕+控制条 更高（含上下边框）");
    assert.ok(m.SCREEN_Y > 0 && m.CTRL_Y < 0, "屏幕在上、控制条在下");
    assert.ok(m.CTRL_PX_H >= 60, "控制条位图高度要够画字");
  }
});

test("未知形状回退 desktop，aspect 覆盖比例并做夹取", () => {
  assert.equal(deskMetrics("watch").shape, "desktop");
  assert.equal(deskMetrics(undefined).shape, "desktop");
  const tall = deskMetrics("phone", 0.5);
  assert.ok(Math.abs(tall.SW / tall.SH - 0.5) < 0.005, "aspect 0.5 应覆盖 9/19.5");
  assert.equal(deskMetrics("phone", 9).ratio, 4);      // 夹到上限
  assert.equal(deskMetrics("phone", 0.1).ratio, 0.25); // 夹到下限
  assert.equal(deskMetrics("phone", -1).shape, "phone"); // 非法 aspect 不改变形状
});

test("安卓导航 dock 落在机身右侧：不压屏幕、不越出机身高度", () => {
  for (const shape of ["android", "phone", "tablet"]) {
    const m = deskMetrics(shape);
    const nav = deskNavMetrics(m);
    assert.ok(nav.NAV_X - nav.NAV_W / 2 >= m.FW / 2, `${shape} 导航条左沿不能压到机身/屏幕`);
    assert.ok(nav.NAV_Y + nav.NAV_H / 2 <= m.FH / 2, `${shape} 导航条不能高出机身上沿`);
    assert.ok(nav.NAV_Y - nav.NAV_H / 2 >= -m.FH / 2, `${shape} 导航条不能低过机身下沿`);
    assert.ok(nav.NAV_W > m.SW * 0.1 && nav.NAV_W < m.SW * 0.3, `${shape} 导航条宽度应在屏宽 10–30%`);
  }
  const a = deskMetrics("android");
  const navA = deskNavMetrics(a);
  assert.ok(navA.NAV_H > a.SH * 0.45, "六个键要够高，别挤成一条");
});
