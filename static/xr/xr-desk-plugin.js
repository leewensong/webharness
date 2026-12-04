/* FXGDesk 首个 XR 道具插件。桌面/A2A/MSE 实现仍留在 xr-desk.js；
   这里只把它适配到通用插件契约，渲染底层不再出现 desk 专属分支。 */

import { createDesk, parseDeskConfig } from "./xr-desk.js";

function adaptDesk(desk) {
  return {
    object: desk.object,
    box: desk.box,
    pick(hit) {
      if (!hit || !hit.uv) return false;
      if (hit.part === "controls") { desk.pickControls(hit.uv); return true; }
      /* 安卓导航键 dock：命中即消费，别让点击漏到后面的屏幕 */
      if (hit.part === "navrail") { desk.pickNav(hit.uv); return true; }
      return hit.part === "screen" && desk.isControlling();
    },
    pointerDown(hit) {
      if (!hit || hit.part !== "screen" || !hit.uv || !desk.isControlling()) return false;
      return desk.pointerDown(hit.uv) ? { input: "screen" } : false;
    },
    pointerMove(hit) { if (hit && hit.part === "screen" && hit.uv) desk.pointerMove(hit.uv); },
    /* 抬起带命中就注入到该点；没有命中（拖出屏幕/取消）由 desk 退回最后一次指针位置，
       绝不能再默默用屏幕中心——那会让远端把按下和松开判成两个位置。 */
    pointerUp(hit) { desk.pointerUp(hit && hit.part === "screen" && hit.uv ? hit.uv : null); },
    hover(hit) {
      return !!(hit && hit.part === "screen" && hit.uv && desk.pointerMove(hit.uv));
    },
    wheel(hit, deltaY) {
      return !!(hit && hit.part === "screen" && hit.uv && desk.wheel(hit.uv, deltaY));
    },
    key: (event, down) => desk.key(event, down),
    isFocused: () => desk.isFocused(),
    escape() {
      if (!desk.isFocused()) return false;
      desk.key({ code: "Escape" }, true);
      return true;
    },
    tick: (dt) => desk.tick(dt),
    dispose: () => desk.dispose(),
    debug: () => ({
      status: desk.status(), state: desk.state(),
      controlling: desk.isControlling(), focused: desk.isFocused(),
      latency: desk.latency(),
      probe: typeof desk.probe === "function" ? desk.probe() : null,
    }),
  };
}

export const fxgDeskPropPlugin = Object.freeze({
  kind: "desk",
  icon: "🖥",
  async preview({ file, fetchText, t }) {
    try {
      const c = parseDeskConfig(await fetchText(file.contentUrl));
      return [
        `🖥  ${t("deskKindLabel")}`,
        "",
        `${t("deskPeer")}: ${c.peer}:${c.port}`,
        `${t("deskAccessCode")}: ${c.accessCode ? "••••••" : t("deskNoCode")}`,
        `${t("deskQuality")}: ${t("deskNativeQuality")} @ ${c.fps}fps`,
        ...(c.title ? ["", c.title] : []),
        "",
        t("deskPlaceHint"),
      ];
    } catch (error) {
      return [t("deskBadConfig")];
    }
  },
  async create(ctx) { return adaptDesk(await createDesk(ctx)); },
});
