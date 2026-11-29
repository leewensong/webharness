/* Thin official-package adapter. Task-board business/rendering code stays in the prop package. */
import * as THREE from "three";

const loadRenderer = () => import("/api/system-props/task-board/renderer");

export const taskBoardPropPlugin = Object.freeze({
  kind: "task_board",
  icon: "✅",
  async preview(ctx) {
    const renderer = await loadRenderer();
    return renderer.previewTaskBoard(ctx);
  },
  async create(ctx) {
    const renderer = await loadRenderer();
    return renderer.createXRTaskBoard({ ...ctx, THREE });
  },
});
