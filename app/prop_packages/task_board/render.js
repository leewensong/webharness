/* WebHarness official task-board prop renderer: 2D DOM + XR Canvas.
 * Data mutations always go through the package's server-side methods. */

const STATUS_LABELS = {
  todo: ["待办", "To do"], assigned: ["已分配", "Assigned"],
  in_progress: ["进行中", "In progress"], blocked: ["受阻", "Blocked"],
  review: ["待审核", "Review"], done: ["完成", "Done"],
};
const STATUS_ORDER = Object.keys(STATUS_LABELS);
const PRIORITY_LABELS = { low: ["低", "Low"], normal: ["普通", "Normal"], high: ["高", "High"] };

function ensureWebStyles() {
  if (document.getElementById("wh-task-board-style")) return;
  const style = document.createElement("style");
  style.id = "wh-task-board-style";
  style.textContent = `
    .preview-dlg.task-board-open { width:min(1500px,98vw); max-width:98vw; }
    .preview-dlg.task-board-open #pvBody { max-height:72vh; overflow:auto; }
    .wh-task-board { --tb-bg:#0e1218; --tb-col:#181d25; --tb-card:#222a35; color:#e7edf6;
      background:var(--tb-bg); border:1px solid #2b3441; border-radius:14px; min-height:420px; overflow:hidden; }
    .wh-task-board * { box-sizing:border-box; }
    .tb-toolbar { min-height:60px; padding:14px 18px; display:flex; align-items:center; gap:10px;
      background:#121924; border-bottom:1px solid #29313e; }
    .tb-title { margin:0; font-size:20px; font-weight:600; flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .tb-tool { border:1px solid #3a4657; background:#202b3a; color:#dbe6f5; border-radius:8px; padding:6px 10px; cursor:pointer; }
    .tb-tool:disabled,.tb-add:disabled { opacity:.45; cursor:not-allowed; }
    .tb-error { padding:8px 16px; color:#ffb4b4; background:#401f27; display:none; }
    .tb-error.show { display:block; }
    .tb-columns { display:grid; grid-template-columns:repeat(6,minmax(210px,1fr)); min-width:1300px; min-height:355px; }
    .tb-column { background:var(--tb-col); border-right:1px solid #303743; display:flex; flex-direction:column; min-height:355px; }
    .tb-column:last-child { border-right:0; }
    .tb-col-head { height:48px; padding:0 14px; display:flex; align-items:center; gap:9px; border-bottom:1px solid #343b47; }
    .tb-col-name { font-size:16px; font-weight:500; }
    .tb-count { color:#9ba9bc; font-size:13px; }
    .tb-list { padding:10px; display:flex; flex-direction:column; gap:9px; flex:1; min-height:190px; }
    .tb-list.tb-over { outline:2px solid #5d8def; outline-offset:-3px; }
    .tb-card { background:var(--tb-card); border:1px solid #344153; border-radius:9px; padding:11px 12px;
      cursor:pointer; box-shadow:0 2px 5px #0002; overflow:hidden; }
    .tb-card:hover { border-color:#6787b7; background:#283444; }
    .tb-card[draggable=true] { cursor:grab; }
    .tb-card.tb-dragging { opacity:.45; }
    .tb-card-title { font-size:14px; line-height:1.45; overflow-wrap:anywhere; }
    .tb-card-desc { margin-top:7px; color:#aebbd0; font-size:12px; line-height:1.45; max-height:51px; overflow:hidden; white-space:pre-wrap; overflow-wrap:anywhere; }
    .tb-meta { margin-top:9px; display:flex; flex-wrap:wrap; gap:5px; align-items:center; }
    .tb-chip { border-radius:999px; background:#344154; color:#c9d5e6; padding:2px 7px; font-size:11px; }
    .tb-chip.high { background:#65353c; color:#ffc3c9; }.tb-chip.blocked { background:#664728; color:#ffd3a1; }
    .tb-chip.est { background:#33415a; color:#bcd2f2; }
    .tb-chip.progress { background:#2c4a3b; color:#a9e6c3; }
    .tb-chip.progress.all { background:#3f5a2c; color:#d5f0a8; }
    .tb-tpl-box { border:1px solid #2f3b4b; border-radius:9px; padding:10px 11px; background:#131b25;
      display:flex; flex-direction:column; gap:8px; }
    .tb-tpl-row { display:flex; gap:6px; align-items:center; }
    .tb-tpl-row .tb-tool { white-space:nowrap; }
    .tb-tpl-row select { flex:1; min-width:0; border:1px solid #435168; border-radius:7px; background:#101823;
      color:#eef4fc; padding:7px 8px; font:inherit; font-size:13px; }
    .tb-tpl-name { border:1px solid #435168; border-radius:7px; background:#101823; color:#eef4fc;
      padding:7px 8px; font:inherit; font-size:12px; width:150px; }
    .tb-tpl-io { width:100%; min-height:66px; border:1px solid #435168; border-radius:7px; background:#0c131c;
      color:#c9d8ea; padding:7px 8px; font:12px/1.45 ui-monospace,monospace; resize:vertical; }
    .tb-tpl-hint { color:#8494aa; font-size:11px; }
    .tb-sub-box { border:1px solid #2f3b4b; border-radius:9px; padding:10px 11px; background:#131b25; }
    .tb-sub-head { display:flex; align-items:center; gap:8px; color:#b7c4d5; font-size:12px; margin-bottom:7px; }
    .tb-sub-head b { color:#dbe7f6; font-weight:600; }
    .tb-sub-list { display:flex; flex-direction:column; gap:4px; max-height:min(190px,22vh); overflow:auto; }
    .tb-sub-empty { color:#7f8da2; font-size:12px; padding:3px 0 6px; }
    .tb-sub-row { display:flex; align-items:center; gap:7px; padding:3px 4px; border-radius:6px; font-size:13px; }
    .tb-sub-row:hover { background:#1b2431; }
    .tb-sub-row input[type=checkbox] { width:14px; height:14px; accent-color:#5d8def; flex:none; }
    .tb-sub-text { flex:1; min-width:0; overflow-wrap:anywhere; }
    .tb-sub-text.done { color:#7f8da2; text-decoration:line-through; }
    .tb-sub-del { border:0; background:transparent; color:#8fa0b6; cursor:pointer; font-size:15px; line-height:1; padding:0 4px; }
    .tb-sub-del:hover { color:#ffadb5; }
    .tb-sub-add { display:flex; gap:6px; margin-top:7px; }
    .tb-sub-add input { flex:1; border:1px solid #435168; border-radius:7px; background:#101823; color:#eef4fc; padding:6px 8px; font:inherit; font-size:12px; }
    .tb-sub-add button { border:1px solid #3a4657; background:#202b3a; color:#dbe6f5; border-radius:7px; padding:5px 10px; cursor:pointer; font-size:12px; }
    .tb-add { margin:0 10px 12px; min-height:38px; border:0; border-radius:7px; background:transparent;
      color:#a9b8cc; text-align:left; padding:8px 10px; cursor:pointer; font-size:13px; }
    .tb-add:hover { background:#252e3a; color:#edf5ff; }
    .tb-readonly { margin-left:auto; color:#9eacc0; font-size:12px; }
    /* 表单加子任务区后比视口高了：对话框自己滚，别把「保存」截在屏幕外 */
    .tb-dialog { width:min(560px,94vw); max-height:88vh; overflow:auto; background:#18212d; color:#e7edf6;
      border:1px solid #3b4859; border-radius:14px; }
    .tb-form { display:grid; grid-template-columns:1fr 1fr; gap:11px 12px; }
    .tb-form label { display:flex; flex-direction:column; gap:5px; color:#b7c4d5; font-size:12px; }
    .tb-form .tb-wide { grid-column:1/-1; }
    .tb-form input,.tb-form select,.tb-form textarea { width:100%; border:1px solid #435168; border-radius:7px;
      background:#101823; color:#eef4fc; padding:8px 9px; font:inherit; }
    .tb-form textarea { min-height:90px; resize:vertical; }
    /* 对话框内容比视口高时，操作条贴在底部，别让人滚去找「保存」 */
    .tb-form-actions { grid-column:1/-1; display:flex; justify-content:flex-end; gap:8px; margin-top:4px;
      position:sticky; bottom:-14px; padding:10px 0 12px; background:linear-gradient(#18212d00,#18212d 35%); }
    .tb-danger { margin-right:auto; color:#ffadb5; border-color:#7b3f49; }
    @media (max-width:700px) { .tb-form { grid-template-columns:1fr; }.tb-form .tb-wide,.tb-form-actions { grid-column:1; } }
  `;
  document.head.appendChild(style);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function webText(key, lang) {
  const zh = lang !== "en";
  const dict = {
    editTitle: ["修改标题", "Edit title"], refresh: ["刷新", "Refresh"],
    readonly: ["只读", "Read only"], add: ["添加到", "Add to"],
    editTask: ["编辑任务", "Edit task"], newTask: ["新增任务", "New task"],
    title: ["标题", "Title"], status: ["状态", "Status"], assignee: ["负责人", "Assignee"],
    priority: ["优先级", "Priority"], dueDate: ["截止日期", "Due date"],
    description: ["描述", "Description"], blockedReason: ["受阻原因", "Blocked reason"],
    save: ["保存", "Save"], cancel: ["取消", "Cancel"], delete: ["删除", "Delete"],
    deleteConfirm: ["确定删除这个任务？", "Delete this task?"],
    reasonPrompt: ["请输入受阻原因", "Enter the blocked reason"],
    boardTitlePrompt: ["看板标题", "Board title"],
    columns: ["栏位", "Columns"],
    columnsHint: ["改列名 / 调整列顺序", "Rename or reorder columns"],
    estimate: ["工作量（点）", "Estimate (pts)"], estimateHint: ["0–99，0 表示未估", "0–99, 0 = unestimated"],
    subtasks: ["子任务", "Subtasks"], noSubtasks: ["还没有子任务", "No subtasks yet"],
    addSubtask: ["添加子任务", "Add subtask"], subtaskPlaceholder: ["子任务标题，回车添加", "Subtask title, press Enter"],
    progress: ["进度", "Progress"], pts: ["点", "pts"],
    templates: ["模板", "Templates"], saveTemplate: ["存为模板", "Save as template"],
    applyTemplate: ["套用", "Apply"], deleteTemplate: ["删除模板", "Delete template"],
    templateName: ["模板名（可空）", "Template name (optional)"],
    exportTemplate: ["导出", "Export"], importTemplate: ["导入", "Import"],
    importHint: ["把别的房间导出的 JSON 贴到这里", "Paste a template exported from another room"],
    noTemplates: ["还没有模板", "No templates yet"], templateApplied: ["已套用模板", "Template applied"],
    deleteTemplateConfirm: ["删除这个模板？", "Delete this template?"],
  };
  return (dict[key] || [key, key])[zh ? 0 : 1];
}

export function mountTaskBoard(container, options) {
  ensureWebStyles();
  let file = options.file;
  let data = options.data;
  let destroyed = false;
  let busy = false;
  let dialog = null;
  const lang = options.lang || "zh";
  const root = el("section", "wh-task-board");
  const toolbar = el("div", "tb-toolbar");
  const title = el("h3", "tb-title", data.title || file.name);
  const errorBox = el("div", "tb-error");
  const columns = el("div", "tb-columns");
  toolbar.appendChild(title);
  let editTitleBtn;
  if (options.canEdit) {
    editTitleBtn = el("button", "tb-tool", webText("editTitle", lang));
    editTitleBtn.type = "button";
    editTitleBtn.addEventListener("click", editBoardTitle);
    toolbar.appendChild(editTitleBtn);
  } else {
    toolbar.appendChild(el("span", "tb-readonly", webText("readonly", lang)));
  }
  if (options.canEdit) {
    const columnsBtn = el("button", "tb-tool", webText("columns", lang));
    columnsBtn.type = "button";
    columnsBtn.title = webText("columnsHint", lang);
    columnsBtn.addEventListener("click", openColumnsDialog);
    toolbar.appendChild(columnsBtn);
  }
  const refreshBtn = el("button", "tb-tool", webText("refresh", lang));
  refreshBtn.type = "button";
  refreshBtn.addEventListener("click", refresh);
  toolbar.appendChild(refreshBtn);
  root.append(toolbar, errorBox, columns);
  container.replaceChildren(root);

  function label(status) {
    const column = (data.columns || []).find((c) => c.id === status);
    return (column && column.label && column.label[lang]) || STATUS_LABELS[status][lang === "en" ? 1 : 0];
  }
  /* 列顺序随 data.columns（moveColumn 可调）；数据缺列时退回默认顺序，别把看板画空。 */
  function columnIds() {
    const ids = (data.columns || []).map((c) => c.id).filter((id) => STATUS_ORDER.includes(id));
    return ids.length === STATUS_ORDER.length ? ids : STATUS_ORDER.slice();
  }
  function showError(error) {
    const detail = error && error.detail;
    errorBox.textContent = (detail && (detail.message || detail.detail)) || (error && error.message) || String(error || "Error");
    errorBox.classList.toggle("show", !!error);
  }
  function setBusy(value) {
    busy = value;
    root.querySelectorAll("button").forEach((button) => { button.disabled = value; });
  }
  function render() {
    title.textContent = data.title || file.name;
    columns.replaceChildren();
    for (const status of columnIds()) {
      const tasks = data.tasks.filter((task) => task.status === status);
      const column = el("section", "tb-column");
      column.dataset.status = status;
      const head = el("header", "tb-col-head");
      head.append(el("span", "tb-col-name", label(status)), el("span", "tb-count", String(tasks.length)));
      const list = el("div", "tb-list");
      list.dataset.status = status;
      tasks.forEach((task) => list.appendChild(renderCard(task)));
      if (options.canEdit) {
        list.addEventListener("dragover", (event) => { event.preventDefault(); list.classList.add("tb-over"); });
        list.addEventListener("dragleave", () => list.classList.remove("tb-over"));
        list.addEventListener("drop", (event) => onDrop(event, list, status));
      }
      column.append(head, list);
      if (options.canEdit) {
        const add = el("button", "tb-add", `＋ ${webText("add", lang)}${label(status)}`);
        add.type = "button";
        add.addEventListener("click", () => openEditor(null, status));
        column.appendChild(add);
      }
      columns.appendChild(column);
    }
    setBusy(false);
  }
  function renderCard(task) {
    const card = el("article", "tb-card");
    card.dataset.taskId = task.id;
    card.draggable = !!options.canEdit;
    card.appendChild(el("div", "tb-card-title", task.title));
    if (task.description) card.appendChild(el("div", "tb-card-desc", task.description));
    const meta = el("div", "tb-meta");
    if (task.assignee) meta.appendChild(el("span", "tb-chip", `@${task.assignee}`));
    if (task.priority && task.priority !== "normal") {
      meta.appendChild(el("span", `tb-chip ${task.priority}`, (PRIORITY_LABELS[task.priority] || [task.priority])[lang === "en" ? 1 : 0]));
    }
    if (task.dueDate) meta.appendChild(el("span", "tb-chip", task.dueDate));
    if (task.status === "blocked" && task.blockedReason) meta.appendChild(el("span", "tb-chip blocked", task.blockedReason));
    const subs = task.subtasks || [];
    if (subs.length) {
      const done = subs.filter((sub) => sub.done).length;
      meta.appendChild(el("span", `tb-chip progress${done === subs.length ? " all" : ""}`,
        `${webText("progress", lang)} ${done}/${subs.length}`));
    }
    if (task.estimate) meta.appendChild(el("span", "tb-chip est", `${task.estimate} ${webText("pts", lang)}`));
    if (meta.childNodes.length) card.appendChild(meta);
    card.addEventListener("click", () => { if (!busy) openEditor(task, task.status); });
    card.addEventListener("dragstart", (event) => {
      event.dataTransfer.setData("text/plain", task.id);
      event.dataTransfer.effectAllowed = "move";
      card.classList.add("tb-dragging");
    });
    card.addEventListener("dragend", () => card.classList.remove("tb-dragging"));
    return card;
  }
  async function invoke(method, args) {
    if (busy || !options.canEdit) return null;
    setBusy(true);
    showError(null);
    try {
      const payload = await options.invoke(file.id, method, args, file.updatedAt);
      const currentFile = payload.file || payload;
      file = { ...file, updatedAt: currentFile.updatedAt, updatedBy: currentFile.updatedBy, size: currentFile.size };
      await refresh(false);
      return payload;
    } catch (error) {
      showError(error);
      try { await refresh(false); } catch (_) { /* keep the original method error visible */ }
      return null;
    } finally {
      if (!destroyed) setBusy(false);
    }
  }
  async function refresh(clearError = true) {
    if (destroyed) return;
    const next = await options.reload();
    if (destroyed || !next) return;
    file = next.file;
    data = next.data;
    render();
    if (clearError) showError(null);
  }
  async function editBoardTitle() {
    const next = window.prompt(webText("boardTitlePrompt", lang), data.title || "");
    if (next !== null && next.trim() && next.trim() !== data.title) await invoke("setBoardTitle", { title: next.trim() });
  }
  async function onDrop(event, list, toStatus) {
    event.preventDefault();
    list.classList.remove("tb-over");
    const taskId = event.dataTransfer.getData("text/plain");
    const task = data.tasks.find((item) => item.id === taskId);
    if (!task) return;
    const cards = [...list.querySelectorAll(".tb-card")];
    const target = event.target.closest && event.target.closest(".tb-card");
    let toIndex = target ? cards.indexOf(target) : cards.length;
    if (task.status === toStatus && toIndex >= 0) {
      const oldIndex = cards.findIndex((card) => card.dataset.taskId === taskId);
      if (oldIndex >= 0 && oldIndex < toIndex) toIndex -= 1;
    }
    let blockedReason = task.blockedReason || "";
    if (toStatus === "blocked" && !blockedReason) {
      blockedReason = window.prompt(webText("reasonPrompt", lang), "") || "";
      if (!blockedReason.trim()) return;
    }
    if (task.status === toStatus && toIndex === cards.findIndex((card) => card.dataset.taskId === taskId)) return;
    await invoke("moveTask", { taskId, toStatus, toIndex, blockedReason });
  }
  /* 栏位：改列名 + 上下移。status id 不动（任务状态机依赖它），只动 label 与 columns 顺序。 */
  /* 模板区：存当前列定义 / 套用 / 删除 / 导出粘到别的房间 / 从别的房间导入。
     模板只搬列名与列顺序，状态 id 固定，跨房间不会把状态机搞乱。 */
  function templatePanel() {
    const box = el("div", "tb-tpl-box tb-wide");
    box.appendChild(el("div", "tb-sub-head", webText("templates", lang)));
    const templates = () => data.templates || [];
    const row = el("div", "tb-tpl-row");
    const select = el("select");
    const applyBtn = el("button", "tb-tool", webText("applyTemplate", lang)); applyBtn.type = "button";
    const delBtn = el("button", "tb-tool", webText("deleteTemplate", lang)); delBtn.type = "button";
    row.append(select, applyBtn, delBtn);

    const saveRow = el("div", "tb-tpl-row");
    const nameInput = el("input", "tb-tpl-name");
    nameInput.placeholder = webText("templateName", lang); nameInput.maxLength = 40;
    const saveBtn = el("button", "tb-tool", webText("saveTemplate", lang)); saveBtn.type = "button";
    saveRow.append(nameInput, saveBtn);

    const ioRow = el("div", "tb-tpl-row");
    const exportBtn = el("button", "tb-tool", webText("exportTemplate", lang)); exportBtn.type = "button";
    const importBtn = el("button", "tb-tool", webText("importTemplate", lang)); importBtn.type = "button";
    ioRow.append(exportBtn, importBtn);
    const area = el("textarea", "tb-tpl-io");
    area.placeholder = webText("importHint", lang);
    area.style.display = "none";

    function fill() {
      select.replaceChildren();
      const list = templates();
      if (!list.length) {
        const option = el("option", "", webText("noTemplates", lang)); option.value = "";
        select.appendChild(option);
        applyBtn.disabled = delBtn.disabled = true;
        return;
      }
      applyBtn.disabled = delBtn.disabled = false;
      list.forEach((item) => {
        const option = el("option", "", item.name || item.id); option.value = item.id;
        select.appendChild(option);
      });
    }
    applyBtn.addEventListener("click", async () => {
      const templateId = select.value;
      if (!templateId) return;
      const result = await invoke("applyTemplate", { templateId });
      if (result && dialog) { dialog.close(); dialog.remove(); dialog = null; }
    });
    delBtn.addEventListener("click", async () => {
      const templateId = select.value;
      if (!templateId) return;
      if (!window.confirm(webText("deleteTemplateConfirm", lang))) return;
      await invoke("deleteTemplate", { templateId });
      fill();
    });
    saveBtn.addEventListener("click", async () => {
      const result = await invoke("saveTemplate", { name: nameInput.value.trim() });
      if (result) nameInput.value = "";
      fill();
    });
    exportBtn.addEventListener("click", async () => {
      const templateId = select.value;
      // invoke() 回来的是 {ok, result, file…}，真正的返回值在 result 里
      const payload = await invoke("exportTemplate", templateId ? { templateId } : {});
      const result = payload && (payload.result || payload);
      if (!result) return;
      area.style.display = "block";
      area.value = JSON.stringify({ name: result.name, columns: result.columns }, null, 1);
      area.select();
      if (navigator.clipboard) navigator.clipboard.writeText(area.value).catch(() => {});
    });
    importBtn.addEventListener("click", async () => {
      if (area.style.display === "none") { area.style.display = "block"; area.focus(); return; }
      let payload;
      try { payload = JSON.parse(area.value); } catch (_) { showError({ detail: { message: "JSON 解析失败" } }); return; }
      const result = await invoke("importTemplate", { name: payload.name || "", columns: payload.columns });
      if (result && dialog) { dialog.close(); dialog.remove(); dialog = null; }
    });
    box.append(row, saveRow, ioRow, area);
    fill();
    return box;
  }

  function openColumnsDialog() {
    if (dialog) dialog.remove();
    dialog = el("dialog", "tb-dialog");
    const form = el("form", "tb-form");
    form.appendChild(el("h3", "tb-wide", webText("columns", lang)));
    const box = el("div", "tb-wide");
    box.style.cssText = "display:flex;flex-direction:column;gap:8px";
    const inputs = new Map();
    for (const status of columnIds()) {
      const row = el("div");
      row.dataset.status = status;
      row.style.cssText = "display:flex;gap:8px;align-items:center";
      const input = el("input");
      input.value = label(status); input.maxLength = 16;
      input.style.cssText = "flex:1;border:1px solid #435168;border-radius:7px;background:#101823;color:#eef4fc;padding:8px 9px;font:inherit";
      const up = el("button", "tb-tool", "↑"); up.type = "button";
      const down = el("button", "tb-tool", "↓"); down.type = "button";
      up.addEventListener("click", () => { const prev = row.previousElementSibling; if (prev) box.insertBefore(row, prev); });
      down.addEventListener("click", () => { const next = row.nextElementSibling; if (next) box.insertBefore(next, row); });
      row.append(input, up, down);
      inputs.set(status, input);
      box.appendChild(row);
    }
    form.appendChild(box);
    form.appendChild(templatePanel());
    const actions = el("div", "tb-form-actions");
    const cancel = el("button", "tb-tool", webText("cancel", lang));
    cancel.type = "button";
    cancel.addEventListener("click", () => { dialog.close(); dialog.remove(); dialog = null; });
    const save = el("button", "tb-tool", webText("save", lang));
    save.type = "submit";
    actions.append(cancel, save);
    form.appendChild(actions);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const order = [...box.children].map((node) => node.dataset.status);
      const renamed = [];
      for (const [status, input] of inputs) {
        const next = input.value.trim();
        if (next && next !== label(status)) renamed.push([status, next]);
      }
      dialog.close(); dialog.remove(); dialog = null;
      for (const [status, next] of renamed) await invoke("setColumnLabel", { status, label: next, lang });
      for (let index = 0; index < order.length; index += 1) {
        if (columnIds()[index] !== order[index]) await invoke("moveColumn", { status: order[index], toIndex: index });
      }
    });
    dialog.appendChild(form);
    document.body.appendChild(dialog);
    dialog.addEventListener("cancel", () => { if (dialog) { dialog.remove(); dialog = null; } }, { once: true });
    dialog.showModal();
  }
  /* 子任务就地编辑：每个操作立即写库，再按最新 data 重画清单，避免对话框里状态过期。 */
  function subtaskBox(taskId) {
    const box = el("div", "tb-sub-box tb-wide");
    const head = el("div", "tb-sub-head");
    const list = el("div", "tb-sub-list");
    const adder = el("div", "tb-sub-add");
    const input = el("input");
    input.placeholder = webText("subtaskPlaceholder", lang);
    input.maxLength = 120;
    const addBtn = el("button", "", webText("addSubtask", lang));
    addBtn.type = "button";
    adder.append(input, addBtn);
    const live = () => data.tasks.find((item) => item.id === taskId) || null;
    function draw() {
      const task = live();
      list.replaceChildren();
      const subs = (task && task.subtasks) || [];
      const done = subs.filter((sub) => sub.done).length;
      head.replaceChildren(el("b", "", webText("subtasks", lang)), el("span", "tb-count", `${done}/${subs.length}`));
      if (!subs.length) { list.appendChild(el("div", "tb-sub-empty", webText("noSubtasks", lang))); return; }
      subs.forEach((sub) => {
        const row = el("div", "tb-sub-row");
        const check = el("input"); check.type = "checkbox"; check.checked = !!sub.done;
        check.addEventListener("change", async () => {
          const result = await invoke("toggleSubtask", { taskId, subtaskId: sub.id, done: check.checked });
          if (!result) check.checked = !check.checked;
          draw();
        });
        const text = el("span", `tb-sub-text${sub.done ? " done" : ""}`, sub.title);
        const remove = el("button", "tb-sub-del", "×");
        remove.type = "button"; remove.title = webText("delete", lang);
        remove.addEventListener("click", async () => { await invoke("deleteSubtask", { taskId, subtaskId: sub.id }); draw(); });
        row.append(check, text, remove);
        list.appendChild(row);
      });
    }
    async function add() {
      const title = input.value.trim();
      if (!title) return;
      input.value = "";
      const result = await invoke("addSubtask", { taskId, title });
      if (!result) input.value = title;
      draw();
    }
    addBtn.addEventListener("click", add);
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); add(); }
    });
    box.append(head, list, adder);
    draw();
    return box;
  }

  function openEditor(task, initialStatus) {
    if (dialog) dialog.remove();
    const isNew = !task;
    dialog = el("dialog", "tb-dialog");
    const form = el("form", "tb-form");
    const heading = el("h3", "tb-wide", webText(isNew ? "newTask" : "editTask", lang));
    form.appendChild(heading);
    const controls = {};
    function field(key, type, value, wide = false) {
      const lab = el("label", wide ? "tb-wide" : "", webText(key, lang));
      const input = type === "textarea" ? el("textarea") : el("input");
      if (type !== "textarea") input.type = type;
      input.value = value || "";
      input.name = key;
      input.disabled = !options.canEdit;
      lab.appendChild(input);
      form.appendChild(lab);
      controls[key] = input;
    }
    field("title", "text", task && task.title, true);
    controls.title.required = true;
    controls.title.maxLength = 160;
    const statusLabel = el("label", "", webText("status", lang));
    const status = el("select");
    columnIds().forEach((id) => {
      const option = el("option", "", label(id)); option.value = id; status.appendChild(option);
    });
    status.value = (task && task.status) || initialStatus;
    status.disabled = !options.canEdit;
    statusLabel.appendChild(status); form.appendChild(statusLabel); controls.status = status;
    const priorityLabel = el("label", "", webText("priority", lang));
    const priority = el("select");
    Object.entries(PRIORITY_LABELS).forEach(([id, labels]) => {
      const option = el("option", "", labels[lang === "en" ? 1 : 0]); option.value = id; priority.appendChild(option);
    });
    priority.value = (task && task.priority) || "normal";
    priority.disabled = !options.canEdit;
    priorityLabel.appendChild(priority); form.appendChild(priorityLabel); controls.priority = priority;
    field("assignee", "text", task && task.assignee);
    controls.assignee.maxLength = 64;
    field("dueDate", "date", task && task.dueDate);
    field("estimate", "number", task && task.estimate ? String(task.estimate) : "");
    controls.estimate.min = "0"; controls.estimate.max = "99"; controls.estimate.step = "1";
    controls.estimate.title = webText("estimateHint", lang);
    field("description", "textarea", task && task.description, true);
    controls.description.maxLength = 4000;
    field("blockedReason", "textarea", task && task.blockedReason, true);
    controls.blockedReason.maxLength = 1000;
    if (!isNew && options.canEdit) {
      form.appendChild(subtaskBox(task.id));
    }
    const actions = el("div", "tb-form-actions");
    if (!isNew && options.canEdit) {
      const del = el("button", "tb-tool tb-danger", webText("delete", lang));
      del.type = "button";
      del.addEventListener("click", async () => {
        if (!window.confirm(webText("deleteConfirm", lang))) return;
        dialog.close(); dialog.remove(); dialog = null;
        await invoke("deleteTask", { taskId: task.id });
      });
      actions.appendChild(del);
    }
    const cancel = el("button", "tb-tool", webText("cancel", lang));
    cancel.type = "button"; cancel.addEventListener("click", () => { dialog.close(); dialog.remove(); dialog = null; });
    const save = el("button", "tb-tool", webText("save", lang)); save.type = "submit";
    actions.appendChild(cancel);
    if (options.canEdit) actions.appendChild(save);
    form.appendChild(actions);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!options.canEdit) return;
      const values = Object.fromEntries(Object.entries(controls).map(([key, input]) => [key, input.value]));
      const oldStatus = task && task.status;
      const nextStatus = values.status;
      dialog.close(); dialog.remove(); dialog = null;
      const nextEstimate = Math.max(0, Math.min(99, Number(values.estimate || 0) || 0));
      if (isNew) {
        await invoke("addTask", { ...values, estimate: nextEstimate });
      } else {
        const patch = {
          taskId: task.id, title: values.title, description: values.description,
          assignee: values.assignee, priority: values.priority, dueDate: values.dueDate,
        };
        if (oldStatus === "blocked" && nextStatus === "blocked") patch.blockedReason = values.blockedReason;
        const updated = await invoke("updateTask", patch);
        if (updated && nextStatus !== oldStatus) {
          await invoke("moveTask", { taskId: task.id, toStatus: nextStatus, blockedReason: values.blockedReason });
        }
        if (updated && nextEstimate !== (task.estimate || 0)) {
          await invoke("setEstimate", { taskId: task.id, estimate: nextEstimate });
        }
      }
    });
    dialog.appendChild(form);
    document.body.appendChild(dialog);
    dialog.addEventListener("cancel", () => { if (dialog) { dialog.remove(); dialog = null; } }, { once: true });
    dialog.showModal();
    controls.title.focus();
  }
  render();
  return {
    async refresh() { await refresh(); },
    destroy() {
      destroyed = true;
      if (dialog) { dialog.close(); dialog.remove(); dialog = null; }
      root.remove();
    },
  };
}

export async function previewTaskBoard({ file, fetchText }) {
  const data = JSON.parse(await fetchText(file.contentUrl));
  const columns = (data.columns && data.columns.length === STATUS_ORDER.length ? data.columns : null);
  const order = columns ? columns.map((c) => c.id) : STATUS_ORDER;
  const labelOf = (id) => {
    const column = columns && columns.find((c) => c.id === id);
    return column && column.label ? `${column.label.zh} / ${column.label.en}` : `${STATUS_LABELS[id][0]} / ${STATUS_LABELS[id][1]}`;
  };
  return [`✅ ${data.title || file.name}`, "", ...order.map((id) => `${labelOf(id)}: ${data.tasks.filter((task) => task.status === id).length}`)];
}

/* XR entry point. THREE is supplied by the host so the package carries no duplicate engine. */
export async function createXRTaskBoard(ctx) {
  const THREE = ctx.THREE;
  const W = 2048, H = 1152, PW = 2.4, PH = 1.35;
  let disposed = false;
  let data = { title: ctx.file.name, tasks: [], columns: [] };
  let selected = null;
  let form = null;
  const object = new THREE.Group();
  const canvas = document.createElement("canvas"); canvas.width = W; canvas.height = H;
  const g = canvas.getContext("2d");
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  const back = new THREE.Mesh(new THREE.BoxGeometry(PW + .05, PH + .05, .07), new THREE.MeshStandardMaterial({ color: 0x111720, roughness: .82 }));
  const screen = new THREE.Mesh(new THREE.PlaneGeometry(PW, PH), new THREE.MeshBasicMaterial({ map: texture }));
  screen.position.z = .041;
  object.add(back, screen);
  const box = new THREE.Box3(new THREE.Vector3(-PW / 2, -PH / 2, -.04), new THREE.Vector3(PW / 2, PH / 2, .05));
  let hotspots = [];
  /* 列顺序跟着 data.columns：moveColumn / setColumnLabel 改完，3D 端这边 draw 就能反映。 */
  function columnIds() {
    const ids = (data.columns || []).map((c) => c.id).filter((id) => STATUS_ORDER.includes(id));
    return ids.length === STATUS_ORDER.length ? ids : STATUS_ORDER.slice();
  }
  function columnLabel(status) {
    const column = (data.columns || []).find((c) => c.id === status);
    return (column && column.label && column.label.zh) || STATUS_LABELS[status][0];
  }
  /* 3D 卡片拖拽：按下记起点，移动超过阈值才算「拖」，松手按落点列调 moveTask。
     阈值用画布像素而不是米，避免走近/退远时手感不一样。 */
  const DRAG_MIN_PX = 26;
  let dragState = null;
  /* 列内分页：一列最多画 5 张，第 6 张起原来只写一行「+ N more」且没有热点，
     用户既看不到也拖不动。现在改成可点的翻页（每页 5 张），页内卡片照常选中/拖拽。 */
  const PAGE_SIZE = 5;
  const colPage = new Map();   /* status → 起始下标 */
  function pageStart(status, total) {
    const raw = colPage.get(status) || 0;
    const start = Math.min(Math.floor(raw / PAGE_SIZE) * PAGE_SIZE, Math.max(0, (Math.ceil(total / PAGE_SIZE) - 1) * PAGE_SIZE));
    return Math.max(0, start);
  }

  function fitText(text, maxWidth, maxChars = 90) {
    const value = String(text || "").slice(0, maxChars);
    if (g.measureText(value).width <= maxWidth) return value;
    let out = value;
    while (out && g.measureText(out + "…").width > maxWidth) out = out.slice(0, -1);
    return out + "…";
  }
  function roundRect(x, y, w, h, r, fill) {
    g.fillStyle = fill; g.beginPath(); g.roundRect(x, y, w, h, r); g.fill();
  }
  function draw() {
    if (disposed) return;
    g.fillStyle = "#0e1218"; g.fillRect(0, 0, W, H);
    g.fillStyle = "#121924"; g.fillRect(0, 0, W, 100);
    g.fillStyle = "#edf3fb"; g.font = "600 38px sans-serif";
    g.fillText(fitText(data.title || ctx.file.name, 1350, 80), 38, 63);
    g.font = "24px sans-serif"; g.fillStyle = "#a7b5c8";
    g.fillText(`${data.tasks.length} tasks · ${ctx.canEdit && ctx.canEdit() ? "editable" : "read only"}`, 1570, 60);
    const gap = 12, margin = 24, top = 120, colW = (W - margin * 2 - gap * 5) / 6;
    hotspots = [];
    const dropTarget = dragState && dragState.moved >= DRAG_MIN_PX ? dragState.target : null;
    columnIds().forEach((status, columnIndex) => {
      const x = margin + columnIndex * (colW + gap);
      /* 拖拽中的落点列：底色提亮 + 边框，明确「松手会放到这里」 */
      roundRect(x, top, colW, H - top - 24, 12, dropTarget === status ? "#1d2c40" : "#181d25");
      if (dropTarget === status) {
        g.strokeStyle = "#6f9bff"; g.lineWidth = 4;
        g.beginPath(); g.roundRect(x + 2, top + 2, colW - 4, H - top - 28, 12); g.stroke();
      }
      g.fillStyle = "#e3ebf5"; g.font = "500 28px sans-serif";
      const tasks = data.tasks.filter((task) => task.status === status);
      g.fillText(columnLabel(status), x + 18, top + 45);
      g.fillStyle = "#94a3b8"; g.font = "23px sans-serif"; g.fillText(String(tasks.length), x + colW - 45, top + 44);
      let y = top + 70;
      const start = pageStart(status, tasks.length);
      tasks.slice(start, start + PAGE_SIZE).forEach((task) => {
        const cardH = selected === task.id ? 142 : 116;
        const dragging = dragState && dragState.taskId === task.id && dragState.moved >= DRAG_MIN_PX;
        roundRect(x + 12, y, colW - 24, cardH, 10, dragging ? "#2c3d57" : selected === task.id ? "#334a68" : "#222a35");
        if (dragging) {
          g.strokeStyle = "#8fb2ff"; g.lineWidth = 4;
          g.beginPath(); g.roundRect(x + 14, y + 2, colW - 28, cardH - 4, 10); g.stroke();
        }
        g.fillStyle = "#e4edf9"; g.font = "25px sans-serif";
        g.fillText(fitText(task.title, colW - 50, 160), x + 25, y + 36);
        g.fillStyle = "#aebdd1"; g.font = "20px sans-serif";
        const subs = task.subtasks || [];
        const subChip = subs.length ? `${subs.filter((sub) => sub.done).length}/${subs.length}` : "";
        const meta = [task.assignee && `@${task.assignee}`, task.dueDate, task.priority === "high" && "HIGH",
          subChip, task.estimate ? `${task.estimate}点` : ""].filter(Boolean).join(" · ");
        g.fillText(fitText(meta || task.description || "", colW - 50, 90), x + 25, y + 72);
        if (selected === task.id) g.fillText(fitText(task.blockedReason || task.description || "", colW - 50, 100), x + 25, y + 108);
        hotspots.push({ type: "task", taskId: task.id, x: x + 12, y, w: colW - 24, h: cardH });
        y += cardH + 12;
      });
      if (tasks.length > PAGE_SIZE) {
        /* 翻页条：左半「▲」上一页，右半「▼」下一页，中间显示「2–6 / 16」。
           三块都是热点，点哪块都吃掉这次点击，不会误进「选中整块看板」。 */
        /* 翻页条固定在列底（不随当页卡片数上下跳，手不用重新找一个位置） */
        const barY = H - 132, barH = 34, barW = colW - 24;
        roundRect(x + 12, barY, barW, barH, 8, "#1b2433");
        const prevOk = start > 0;
        const nextOk = start + PAGE_SIZE < tasks.length;
        g.font = "20px sans-serif"; g.textAlign = "center";
        g.fillStyle = prevOk ? "#9ec1ff" : "#41506a"; g.fillText("▲", x + 12 + 22, barY + 24);
        g.fillStyle = "#9aabc0";
        g.fillText(`${start + 1}–${Math.min(start + PAGE_SIZE, tasks.length)} / ${tasks.length}`, x + 12 + barW / 2, barY + 24);
        g.fillStyle = nextOk ? "#9ec1ff" : "#41506a"; g.fillText("▼", x + 12 + barW - 22, barY + 24);
        g.textAlign = "left";
        hotspots.push({ type: "page", status, dir: -1, enabled: prevOk, x: x + 12, y: barY, w: barW / 2, h: barH });
        hotspots.push({ type: "page", status, dir: 1, enabled: nextOk, x: x + 12 + barW / 2, y: barY, w: barW / 2, h: barH });
      }
      if (ctx.canEdit && ctx.canEdit()) {
        roundRect(x + 12, H - 88, colW - 24, 48, 8, "#242f3e");
        g.fillStyle = "#b8c7db"; g.font = "22px sans-serif";
        g.fillText(`＋ 添加到${columnLabel(status)}`, x + 25, H - 56);
        hotspots.push({ type: "add", status, x: x + 12, y: H - 88, w: colW - 24, h: 48 });
      }
    });
    texture.needsUpdate = true;
  }
  async function reload() {
    try {
      const next = JSON.parse(await ctx.fetchText(ctx.file.contentUrl));
      if (!disposed) { data = next; draw(); }
    } catch (error) {
      if (ctx.onStatus) ctx.onStatus("任务看板数据读取失败", "error");
    }
  }
  function invokeUrl() { return ctx.file.contentUrl.replace(/\/content(?:\?.*)?$/, "/invoke"); }
  /* 宿主给的 token 是「取 token 的函数」（xr-files 的 opts.token 可能是 getter），
     2D 端给的是字符串。直接拼 `${ctx.token}` 会得到 "function () {...}" → 请求 401。 */
  function authToken() { return String(typeof ctx.token === "function" ? (ctx.token() || "") : (ctx.token || "")); }
  async function invoke(method, args) {
    const response = await fetch(invokeUrl(), {
      method: "POST", headers: { Authorization: `Bearer ${authToken()}`, "Content-Type": "application/json" },
      body: JSON.stringify({ method, args, baseUpdatedAt: ctx.file.updatedAt }),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = payload.detail;
      throw new Error((detail && detail.message) || detail || `HTTP ${response.status}`);
    }
    const currentFile = payload.file || payload;
    ctx.file = { ...ctx.file, updatedAt: currentFile.updatedAt, updatedBy: currentFile.updatedBy };
    await reload();
  }
  function askText(placeholder, submitLabel) {
    if (!ctx.hud) return Promise.resolve(null);
    if (form) { form.remove(); form = null; }
    return new Promise((resolve) => {
      form = document.createElement("form");
      form.style.cssText = "position:absolute;left:50%;top:14%;transform:translateX(-50%);z-index:30;display:flex;gap:8px;padding:14px;background:#18212d;border:1px solid #59708f;border-radius:12px;pointer-events:auto";
      const input = document.createElement("input");
      input.maxLength = 160; input.required = true; input.placeholder = placeholder;
      input.style.cssText = "width:300px;padding:9px;background:#0e1520;color:#fff;border:1px solid #53657e;border-radius:7px";
      const save = document.createElement("button"); save.type = "submit"; save.textContent = submitLabel || "确定";
      const cancel = document.createElement("button"); cancel.type = "button"; cancel.textContent = "取消";
      form.append(input, save, cancel); ctx.hud.appendChild(form); input.focus();
      const done = (value) => { if (form) form.remove(); form = null; resolve(value); };
      form.addEventListener("submit", (event) => { event.preventDefault(); done(input.value.trim() || null); }, { once: true });
      cancel.addEventListener("click", () => done(null), { once: true });
    });
  }
  function askTitle(status) { return askText(`添加到${columnLabel(status)}`, "添加"); }
  function askReason() { return askText("受阻原因（必填）", "确定"); }
  /* 单击看板 = 选中整块（宿主随即进入移动/旋转/缩放），不抢点击；
     「＋ 添加到列」按钮单击即生效；卡片需要连点两下才展开详情。
     这样看板与 GLB 的手势一致：点选 → 调整条 → 拖动/旋转/缩放。 */
  let lastCardTap = { id: null, at: 0 };
  /* pick 必须是同步布尔：宿主按 `if (prop.pick(hit)) return true` 判断是否吞点击。
     这里若是 async，返回的 Promise 恒为真 → 整块看板每次都吞点击 → 永远进不了
     宿主的「点选 → 移动/旋转/缩放」流程，表现就是「看板摆上去以后人类改不了位置和大小」。
     所以同步判定是否消费；只有需要弹表单/写数据时才把异步部分丢出去（fire-and-forget，自行报错）。 */
  function spotAtUv(uv) {
    if (!uv) return null;
    const x = uv.x * W, y = (1 - uv.y) * H;
    return hotspots.find((item) => x >= item.x && x <= item.x + item.w && y >= item.y && y <= item.y + item.h) || null;
  }
  /* 落点列：按 x 落在哪一列定，落在缝里取最近的一列（拖到列头/列尾也算） */
  function columnAtUv(uv) {
    if (!uv) return null;
    const gap = 12, margin = 24, colW = (W - margin * 2 - gap * 5) / 6;
    const x = uv.x * W;
    const index = Math.round((x - margin - colW / 2) / (colW + gap));
    const order = columnIds();
    const clamped = Math.min(order.length - 1, Math.max(0, index));
    return order[clamped];
  }
  function activate(hit) {
    if (!hit || !hit.uv) return false;
    const spot = spotAtUv(hit.uv);
    if (!spot) return false;
    if (spot.type === "task") {
      const now = performance.now();
      const twice = lastCardTap.id === spot.taskId && now - lastCardTap.at < 500;
      lastCardTap = { id: spot.taskId, at: now };
      if (!twice) return false; /* 第一次点击留给宿主选中整块看板 */
      selected = selected === spot.taskId ? null : spot.taskId;
      draw();
      return true;
    }
    if (spot.type === "page") {
      if (!spot.enabled) return true;   /* 到头的方向只吃掉点击，不动作 */
      const total = data.tasks.filter((task) => task.status === spot.status).length;
      const cur = pageStart(spot.status, total);
      colPage.set(spot.status, Math.max(0, cur + spot.dir * PAGE_SIZE));
      draw();
      return true;
    }
    if (!ctx.canEdit || !ctx.canEdit()) return true;
    void addTaskTo(spot.status);
    return true;
  }
  async function addTaskTo(status) {
    const title = await askTitle(status);
    if (!title) return;
    try { await invoke("addTask", { title, status }); }
    catch (error) { if (ctx.onStatus) ctx.onStatus(error.message, "error"); }
  }

  /* ---------- 3D 卡片拖拽（宿主 drag 状态机 → pointerDown/Move/Up） ----------
     只在按到卡片本体时接管按下；按在列空白处不接管，留给宿主去移动/旋转整块看板。
     松手落在别的列 = moveTask(toStatus)；落回原列 = 什么都不做；没动过阈值 = 当成点击。 */
  function pointerDown(hit) {
    if (!hit || !hit.uv) return false;
    if (!ctx.canEdit || !ctx.canEdit()) return false;
    const spot = spotAtUv(hit.uv);
    if (!spot || spot.type !== "task") return false;
    const task = data.tasks.find((item) => item.id === spot.taskId);
    if (!task) return false;
    dragState = {
      taskId: task.id, from: task.status,
      uv0: { x: hit.uv.x, y: hit.uv.y }, cur: { x: hit.uv.x, y: hit.uv.y },
      moved: 0, target: task.status, requestSelect: false,
    };
    return dragState;
  }
  function pointerMove(hit, state) {
    if (!state) return;
    if (hit && hit.uv) state.cur = { x: hit.uv.x, y: hit.uv.y };
    const dx = (state.cur.x - state.uv0.x) * W;
    const dy = (state.cur.y - state.uv0.y) * H;
    state.moved = Math.hypot(dx, dy);
    state.target = (state.moved >= DRAG_MIN_PX && columnAtUv(state.cur)) || state.from;
    draw(); /* 落点列高亮 / 被拖卡片描边 */
  }
  function pointerUp(hit, state) {
    dragState = null;
    if (!state) return;
    if (state.moved < DRAG_MIN_PX) {
      /* 没拖动 = 单击卡片：连点两下展开详情；单击仍让宿主选中整块看板 */
      const spot = spotAtUv(state.uv0);
      if (spot && spot.type === "task") {
        const now = performance.now();
        const twice = lastCardTap.id === spot.taskId && now - lastCardTap.at < 500;
        lastCardTap = { id: spot.taskId, at: now };
        if (twice) { selected = selected === spot.taskId ? null : spot.taskId; draw(); return; }
      }
      state.requestSelect = true; /* 宿主看到这个标记就进摆放调整（选中整块） */
      return;
    }
    const to = state.target;
    draw();
    if (to && to !== state.from) void moveTaskTo(state.taskId, to);
  }
  async function moveTaskTo(taskId, toStatus) {
    const task = data.tasks.find((item) => item.id === taskId);
    if (!task || task.status === toStatus) return;
    let blockedReason = task.blockedReason || "";
    if (toStatus === "blocked" && !blockedReason) {
      blockedReason = await askReason();
      if (!blockedReason) { draw(); return; }
    }
    try {
      await invoke("moveTask", { taskId, toStatus, blockedReason });
      if (ctx.onStatus) ctx.onStatus(`已移到「${columnLabel(toStatus)}」`, "info");
    } catch (error) {
      if (ctx.onStatus) ctx.onStatus(error.message, "error");
      await reload(); /* 409 乐观锁/别人的改动：拉最新，别让画面停在旧数据 */
    }
  }
  await reload();
  return {
    object, box,
    pick: activate,
    pointerDown, pointerMove, pointerUp,
    tick: () => {},
    dispose() {
      disposed = true;
      if (form) { form.remove(); form = null; }
      texture.dispose();
      back.geometry.dispose(); back.material.dispose();
      screen.geometry.dispose(); screen.material.dispose();
    },
    debug: () => ({ tasks: data.tasks.length, selected, dragging: dragState && dragState.taskId }),
  };
}
