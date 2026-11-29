"""Pure data methods for the official task-board prop.

This module is reviewed and explicitly registered by the server. User input is never
used as an import path. All methods return a new board object and leave the input intact.
"""

from __future__ import annotations

import copy
import datetime as _datetime
import re
import uuid

STATUS_IDS = ("todo", "assigned", "in_progress", "blocked", "review", "done")
KIND = "task_board"
PRIORITIES = ("low", "normal", "high")
MAX_TASKS = 500
MAX_COLUMN_LABEL = 16
MAX_TEMPLATES = 10
MAX_TEMPLATE_NAME = 40
DEFAULT_LABELS = {
    "todo": ("待办", "To do"), "assigned": ("已分配", "Assigned"),
    "in_progress": ("进行中", "In progress"), "blocked": ("受阻", "Blocked"),
    "review": ("待审核", "Review"), "done": ("完成", "Done"),
}
MAX_SUBTASKS = 50
MAX_SUBTASK_TITLE = 120
MAX_ESTIMATE = 99


class PropMethodError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _fail(code: str, message: str, status: int = 400):
    raise PropMethodError(code, message, status)


def _validate_board(data):
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        _fail("invalid_board_data", "看板数据损坏：缺少 tasks 数组", 422)
    columns = data.get("columns")
    column_ids = [c.get("id") for c in columns if isinstance(c, dict)] if isinstance(columns, list) else []
    # 只要求六列各出现一次：顺序可由 moveColumn 调整，不锁死初始排列
    if sorted(column_ids) != sorted(STATUS_IDS) or len(column_ids) != len(STATUS_IDS):
        _fail("invalid_board_data", "看板数据损坏：六列定义不完整", 422)
    for column in columns:
        label = column.get("label")
        if not isinstance(label, dict) or not isinstance(label.get("zh"), str) or not isinstance(label.get("en"), str):
            _fail("invalid_board_data", "看板数据损坏：列名缺失", 422)
    templates = data.get("templates")
    if templates is not None:
        if not isinstance(templates, list) or len(templates) > MAX_TEMPLATES:
            _fail("invalid_board_data", "看板数据损坏：模板列表无效", 422)
        for item in templates:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("name"), str):
                _fail("invalid_board_data", "看板数据损坏：模板无效", 422)
            try:
                _columns_from_payload(item.get("columns"))
            except PropMethodError:
                _fail("invalid_board_data", "看板数据损坏：模板列定义无效", 422)
    ids = set()
    for task in data["tasks"]:
        if not isinstance(task, dict) or not isinstance(task.get("id"), str) or task.get("status") not in STATUS_IDS:
            _fail("invalid_board_data", "看板数据损坏：任务 id/status 无效", 422)
        if task["id"] in ids:
            _fail("invalid_board_data", "看板数据损坏：任务 id 重复", 422)
        ids.add(task["id"])
        subtasks = task.get("subtasks")
        if subtasks is not None:
            if not isinstance(subtasks, list) or len(subtasks) > MAX_SUBTASKS:
                _fail("invalid_board_data", "看板数据损坏：子任务列表无效", 422)
            for subtask in subtasks:
                if not isinstance(subtask, dict) or not isinstance(subtask.get("id"), str) or not isinstance(subtask.get("title"), str):
                    _fail("invalid_board_data", "看板数据损坏：子任务无效", 422)
        estimate = task.get("estimate")
        if estimate is not None and (isinstance(estimate, bool) or not isinstance(estimate, int) or not 0 <= estimate <= MAX_ESTIMATE):
            _fail("invalid_board_data", "看板数据损坏：工作量无效", 422)


def create_instance(template, context):
    """Create isolated room data from a package template or a saved fork.

    The fork keeps its saved tasks (they are the starting content); every instance still
    gets a fresh board id and provenance timestamps, so rooms never share identity.
    """
    data = copy.deepcopy(template)
    data["boardId"] = "b_" + uuid.uuid4().hex[:16]
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        tasks = []
    data["tasks"] = [copy.deepcopy(task) for task in tasks[:MAX_TASKS] if isinstance(task, dict)]
    for task in data["tasks"]:
        task.setdefault("priority", "normal")
        task.setdefault("blockedReason", "")
        task.setdefault("description", "")
        task.setdefault("assignee", "")
        task.setdefault("dueDate", "")
        task.setdefault("subtasks", [])
        task.setdefault("estimate", 0)
    data.setdefault("templates", [])
    data["createdAt"] = data["updatedAt"] = context["now"]
    data["createdBy"] = data["updatedBy"] = context["username"]
    _validate_board(data)
    return data


def _args(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        _fail("invalid_arguments", "args 必须是对象")
    return value


def _string(args, key, *, required=False, allow_empty=False, max_chars, default=None):
    if key not in args:
        if required:
            _fail("missing_argument", f"缺少参数 {key}")
        return default
    value = args[key]
    if not isinstance(value, str):
        _fail("invalid_argument", f"{key} 必须是字符串")
    value = value.strip()
    if not value and not allow_empty:
        _fail("invalid_argument", f"{key} 不能为空")
    if len(value) > max_chars:
        _fail("argument_too_long", f"{key} 最多 {max_chars} 字")
    return value


def _status(value, default="todo"):
    status = default if value is None else value
    if status not in STATUS_IDS:
        _fail("invalid_status", "未知任务状态；可用：" + ", ".join(STATUS_IDS))
    return status


def _priority(value, default="normal"):
    priority = default if value is None else value
    if priority not in PRIORITIES:
        _fail("invalid_priority", "priority 只接受 low / normal / high")
    return priority


def _estimate(value):
    if value in (None, ""):
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        _fail("invalid_argument", "estimate 必须是整数点数")
    if value < 0 or value > MAX_ESTIMATE:
        _fail("invalid_argument", f"estimate 必须在 0–{MAX_ESTIMATE}")
    return value


def _due_date(value):
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        _fail("invalid_due_date", "dueDate 必须是 YYYY-MM-DD")
    try:
        _datetime.date.fromisoformat(value)
    except ValueError:
        _fail("invalid_due_date", "dueDate 不是有效日期")
    return value


def _find(board, task_id):
    for index, task in enumerate(board["tasks"]):
        if task["id"] == task_id:
            return index, task
    _fail("task_not_found", "任务不存在或已被删除", 404)


def _touch(board, task, context):
    task["updatedAt"] = context["now"]
    task["updatedBy"] = context["username"]
    board["updatedAt"] = context["now"]
    board["updatedBy"] = context["username"]


def _add(board, args, context):
    if len(board["tasks"]) >= MAX_TASKS:
        _fail("task_limit_exceeded", f"每个看板最多 {MAX_TASKS} 个任务")
    title = _string(args, "title", required=True, max_chars=160)
    status = _status(args.get("status"))
    assignee = _string(args, "assignee", allow_empty=True, max_chars=64, default="")
    priority = _priority(args.get("priority"))
    description = _string(args, "description", allow_empty=True, max_chars=4000, default="")
    due_date = _due_date(args.get("dueDate"))
    blocked_reason = _string(args, "blockedReason", allow_empty=True, max_chars=1000, default="")
    estimate = _estimate(args.get("estimate"))
    if status == "blocked" and not blocked_reason:
        _fail("blocked_reason_required", "添加到受阻列时必须填写 blockedReason")
    task = {
        "id": "t_" + uuid.uuid4().hex[:16],
        "title": title,
        "status": status,
        "description": description,
        "assignee": assignee,
        "priority": priority,
        "dueDate": due_date,
        "blockedReason": blocked_reason if status == "blocked" else "",
        "subtasks": [],
        "estimate": estimate,
        "createdAt": context["now"],
        "createdBy": context["username"],
        "updatedAt": context["now"],
        "updatedBy": context["username"],
        "completedAt": context["now"] if status == "done" else None,
    }
    board["tasks"].append(task)
    _touch(board, task, context)
    return {"task": copy.deepcopy(task)}


def _update(board, args, context):
    task_id = _string(args, "taskId", required=True, max_chars=64)
    _, task = _find(board, task_id)
    changed = False
    if "title" in args:
        task["title"] = _string(args, "title", required=True, max_chars=160)
        changed = True
    if "description" in args:
        task["description"] = _string(args, "description", allow_empty=True, max_chars=4000)
        changed = True
    if "assignee" in args:
        task["assignee"] = _string(args, "assignee", allow_empty=True, max_chars=64)
        changed = True
    if "priority" in args:
        task["priority"] = _priority(args.get("priority"))
        changed = True
    if "dueDate" in args:
        task["dueDate"] = _due_date(args.get("dueDate"))
        changed = True
    if "blockedReason" in args:
        if task["status"] != "blocked":
            _fail("task_not_blocked", "只有受阻任务可以设置 blockedReason")
        reason = _string(args, "blockedReason", required=True, max_chars=1000)
        task["blockedReason"] = reason
        changed = True
    if not changed:
        _fail("no_changes", "没有可更新的任务字段；状态迁移请调用 moveTask")
    _touch(board, task, context)
    return {"task": copy.deepcopy(task)}


def _move(board, args, context):
    task_id = _string(args, "taskId", required=True, max_chars=64)
    to_status = _status(args.get("toStatus"), default=None)
    old_index, task = _find(board, task_id)
    old_status = task["status"]
    reason = _string(args, "blockedReason", allow_empty=True, max_chars=1000, default="")
    if to_status == "blocked" and not (reason or task.get("blockedReason")):
        _fail("blocked_reason_required", "迁入受阻列时必须填写 blockedReason")
    to_index = args.get("toIndex")
    if to_index is not None and (isinstance(to_index, bool) or not isinstance(to_index, int)):
        _fail("invalid_argument", "toIndex 必须是整数")

    board["tasks"].pop(old_index)
    task["status"] = to_status
    if to_status == "blocked":
        task["blockedReason"] = reason or task.get("blockedReason") or ""
    elif old_status == "blocked":
        task["blockedReason"] = ""
    if to_status == "done" and old_status != "done":
        task["completedAt"] = context["now"]
    elif to_status != "done":
        task["completedAt"] = None

    target_global = [i for i, item in enumerate(board["tasks"]) if item["status"] == to_status]
    if to_index is None:
        insert_at = target_global[-1] + 1 if target_global else len(board["tasks"])
    else:
        local_index = max(0, min(int(to_index), len(target_global)))
        insert_at = target_global[local_index] if local_index < len(target_global) else (
            target_global[-1] + 1 if target_global else len(board["tasks"])
        )
    board["tasks"].insert(insert_at, task)
    _touch(board, task, context)
    return {"task": copy.deepcopy(task)}


def _delete(board, args, context):
    task_id = _string(args, "taskId", required=True, max_chars=64)
    index, task = _find(board, task_id)
    board["tasks"].pop(index)
    board["updatedAt"] = context["now"]
    board["updatedBy"] = context["username"]
    return {"deletedTaskId": task["id"]}


def _columns_from_payload(columns):
    """把外部模板规整为合法六列：id 各出现一次、列名截断到上限、缺语言回退默认。"""
    if not isinstance(columns, list) or len(columns) != len(STATUS_IDS):
        _fail("invalid_template", f"模板必须正好 {len(STATUS_IDS)} 列")
    seen = set()
    out = []
    for item in columns:
        if not isinstance(item, dict):
            _fail("invalid_template", "模板的每一列必须是对象")
        status = item.get("id")
        if status not in STATUS_IDS:
            _fail("invalid_template", "模板列 id 只能是 " + ", ".join(STATUS_IDS))
        if status in seen:
            _fail("invalid_template", "模板列 id 不能重复")
        seen.add(status)
        label = item.get("label")
        if isinstance(label, str):
            label = {"zh": label}
        if not isinstance(label, dict):
            label = {}
        zh_default, en_default = DEFAULT_LABELS[status]
        zh = label.get("zh") if isinstance(label.get("zh"), str) and label.get("zh").strip() else zh_default
        en = label.get("en") if isinstance(label.get("en"), str) and label.get("en").strip() else en_default
        out.append({"id": status, "label": {"zh": zh.strip()[:MAX_COLUMN_LABEL], "en": en.strip()[:MAX_COLUMN_LABEL]}})
    return out


def _template_find(board, template_id):
    for index, item in enumerate(board.get("templates") or []):
        if item.get("id") == template_id:
            return index, item
    _fail("template_not_found", "模板不存在或已被删除", 404)


def _save_template(board, args, context):
    """把当前列名与列顺序存成模板；模板只含列展示信息，不含任务。"""
    templates = board.setdefault("templates", [])
    if len(templates) >= MAX_TEMPLATES:
        _fail("template_limit_exceeded", f"看板最多保存 {MAX_TEMPLATES} 个模板")
    name = _string(args, "name", allow_empty=True, max_chars=MAX_TEMPLATE_NAME, default="")
    name = name or context["now"]
    template = {
        "id": "tp_" + uuid.uuid4().hex[:10],
        "name": name,
        "columns": copy.deepcopy(board["columns"]),
        "createdAt": context["now"],
        "createdBy": context["username"],
    }
    templates.append(template)
    board["updatedAt"] = context["now"]
    board["updatedBy"] = context["username"]
    return {"template": copy.deepcopy(template)}


def _apply_template(board, args, context):
    template_id = _string(args, "templateId", required=True, max_chars=64)
    _, template = _template_find(board, template_id)
    board["columns"] = _columns_from_payload(template.get("columns"))
    board["updatedAt"] = context["now"]
    board["updatedBy"] = context["username"]
    return {"columns": copy.deepcopy(board["columns"]), "templateId": template_id}


def _delete_template(board, args, context):
    template_id = _string(args, "templateId", required=True, max_chars=64)
    index, template = _template_find(board, template_id)
    board["templates"].pop(index)
    board["updatedAt"] = context["now"]
    board["updatedBy"] = context["username"]
    return {"deletedTemplateId": template["id"]}


def _export_template(board, args, context):
    """导出可直接贴到另一个房间的 JSON；不带 templateId 就导出当前列定义。"""
    template_id = args.get("templateId")
    if template_id:
        _, template = _template_find(board, _string(args, "templateId", max_chars=64))
        name = template.get("name") or ""
        columns = copy.deepcopy(template.get("columns"))
    else:
        name = board.get("title") or ""
        columns = copy.deepcopy(board["columns"])
    return {"name": name, "columns": _columns_from_payload(columns), "exportedAt": context["now"]}


def _import_template(board, args, context):
    """接收导出 JSON：先规整、存进模板库，再直接套用到本板（跨房间复用就靠这一步）。"""
    columns = _columns_from_payload(args.get("columns"))
    templates = board.setdefault("templates", [])
    name = _string(args, "name", allow_empty=True, max_chars=MAX_TEMPLATE_NAME, default="")
    name = name or "导入的模板"
    stored = None
    if len(templates) < MAX_TEMPLATES:
        stored = {
            "id": "tp_" + uuid.uuid4().hex[:10],
            "name": name,
            "columns": copy.deepcopy(columns),
            "createdAt": context["now"],
            "createdBy": context["username"],
        }
        templates.append(stored)
    board["columns"] = columns
    board["updatedAt"] = context["now"]
    board["updatedBy"] = context["username"]
    return {"columns": copy.deepcopy(board["columns"]), "template": copy.deepcopy(stored)}


def _set_column_label(board, args, context):
    """改列名：status id 不动（任务状态机依赖它），只改显示标签。"""
    status = _status(args.get("status"), default=None)
    label = _string(args, "label", required=True, max_chars=MAX_COLUMN_LABEL)
    lang = args.get("lang", "zh")
    if lang not in ("zh", "en"):
        _fail("invalid_argument", "lang 只接受 zh / en")
    column = next(item for item in board["columns"] if item["id"] == status)
    column["label"][lang] = label
    board["updatedAt"] = context["now"]
    board["updatedBy"] = context["username"]
    return {"column": copy.deepcopy(column)}


def _move_column(board, args, context):
    """重排列：把某一列挪到 toIndex（0 起）。任务数据不动。"""
    status = _status(args.get("status"), default=None)
    to_index = args.get("toIndex")
    if isinstance(to_index, bool) or not isinstance(to_index, int):
        _fail("invalid_argument", "toIndex 必须是整数")
    if to_index < 0 or to_index >= len(STATUS_IDS):
        _fail("invalid_argument", f"toIndex 必须在 0–{len(STATUS_IDS) - 1}")
    order = [item["id"] for item in board["columns"]]
    order.remove(status)
    order.insert(to_index, status)
    by_id = {item["id"]: item for item in board["columns"]}
    board["columns"] = [by_id[column_id] for column_id in order]
    board["updatedAt"] = context["now"]
    board["updatedBy"] = context["username"]
    return {"columns": copy.deepcopy(board["columns"])}


def _subtask_find(task, subtask_id):
    for index, subtask in enumerate(task.get("subtasks") or []):
        if subtask.get("id") == subtask_id:
            return index, subtask
    _fail("subtask_not_found", "子任务不存在或已被删除", 404)


def _add_subtask(board, args, context):
    task_id = _string(args, "taskId", required=True, max_chars=64)
    _, task = _find(board, task_id)
    subtasks = task.setdefault("subtasks", [])
    if len(subtasks) >= MAX_SUBTASKS:
        _fail("subtask_limit_exceeded", f"每个任务最多 {MAX_SUBTASKS} 个子任务")
    title = _string(args, "title", required=True, max_chars=MAX_SUBTASK_TITLE)
    subtask = {
        "id": "s_" + uuid.uuid4().hex[:12],
        "title": title,
        "done": False,
        "createdAt": context["now"],
        "doneAt": None,
    }
    subtasks.append(subtask)
    _touch(board, task, context)
    return {"subtask": copy.deepcopy(subtask)}


def _toggle_subtask(board, args, context):
    task_id = _string(args, "taskId", required=True, max_chars=64)
    subtask_id = _string(args, "subtaskId", required=True, max_chars=64)
    _, task = _find(board, task_id)
    _, subtask = _subtask_find(task, subtask_id)
    done = args.get("done")
    if done is not None and not isinstance(done, bool):
        _fail("invalid_argument", "done 必须是布尔值")
    subtask["done"] = bool(done) if done is not None else not subtask.get("done")
    subtask["doneAt"] = context["now"] if subtask["done"] else None
    _touch(board, task, context)
    return {"subtask": copy.deepcopy(subtask)}


def _update_subtask(board, args, context):
    task_id = _string(args, "taskId", required=True, max_chars=64)
    subtask_id = _string(args, "subtaskId", required=True, max_chars=64)
    _, task = _find(board, task_id)
    _, subtask = _subtask_find(task, subtask_id)
    subtask["title"] = _string(args, "title", required=True, max_chars=MAX_SUBTASK_TITLE)
    _touch(board, task, context)
    return {"subtask": copy.deepcopy(subtask)}


def _delete_subtask(board, args, context):
    task_id = _string(args, "taskId", required=True, max_chars=64)
    subtask_id = _string(args, "subtaskId", required=True, max_chars=64)
    _, task = _find(board, task_id)
    index, subtask = _subtask_find(task, subtask_id)
    task["subtasks"].pop(index)
    _touch(board, task, context)
    return {"deletedSubtaskId": subtask["id"]}


def _set_estimate(board, args, context):
    task_id = _string(args, "taskId", required=True, max_chars=64)
    _, task = _find(board, task_id)
    task["estimate"] = _estimate(args.get("estimate"))
    _touch(board, task, context)
    return {"task": copy.deepcopy(task)}


def _set_title(board, args, context):
    board["title"] = _string(args, "title", required=True, max_chars=80)
    board["updatedAt"] = context["now"]
    board["updatedBy"] = context["username"]
    return {"title": board["title"]}


METHODS = {
    "addTask": _add,
    "updateTask": _update,
    "moveTask": _move,
    "deleteTask": _delete,
    "setBoardTitle": _set_title,
    "setColumnLabel": _set_column_label,
    "moveColumn": _move_column,
    "addSubtask": _add_subtask,
    "toggleSubtask": _toggle_subtask,
    "updateSubtask": _update_subtask,
    "deleteSubtask": _delete_subtask,
    "setEstimate": _set_estimate,
    "saveTemplate": _save_template,
    "applyTemplate": _apply_template,
    "deleteTemplate": _delete_template,
    "exportTemplate": _export_template,
    "importTemplate": _import_template,
}


def invoke(data, method, args, context):
    _validate_board(data)
    handler = METHODS.get(method)
    if handler is None:
        _fail("unknown_prop_method", "未知任务看板方法", 404)
    board = copy.deepcopy(data)
    result = handler(board, _args(args), context)
    _validate_board(board)
    return board, result
