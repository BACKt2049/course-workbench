"""User-managed two-level task categories and task assignment helpers."""

from __future__ import annotations

from datetime import datetime
import re
import sqlite3
from uuid import uuid4

_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def now() -> str:
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def uid() -> str:
    return str(uuid4())


def _conflict():
    from .task_service import Conflict
    return Conflict()


def clean_name(value) -> str:
    if not isinstance(value, str):
        raise ValueError("分类名称须为文本")
    name = value.strip()
    if not name:
        raise ValueError("请输入分类名称")
    if len(name) > 40:
        raise ValueError("分类名称不超过 40 字")
    if _CONTROL_RE.search(name):
        raise ValueError("分类名称不能包含控制字符")
    return name


def clean_color(value) -> str:
    color = str(value or "#165794").strip()
    if not _COLOR_RE.fullmatch(color):
        raise ValueError("分类颜色须为 #RRGGBB 格式")
    return color


def clean_position(value) -> int:
    if value in (None, ""):
        return 0
    if type(value) is not int or not 0 <= value <= 100000:
        raise ValueError("分类排序参数无效")
    return value


def _row(db, category_id):
    row = db.execute("SELECT * FROM task_categories WHERE category_id=?", (str(category_id),)).fetchone()
    return dict(row) if row else None


def get_category(db, category_id) -> dict | None:
    return _row(db, category_id)


def validate_category_id(db, category_id) -> str:
    cid = str(category_id or "").strip()
    if not cid:
        return ""
    if not _row(db, cid):
        raise ValueError("分类不存在，请刷新后重新选择")
    return cid


def category_changes(category_id: str) -> dict:
    """Fields that mark a user-confirmed classification."""
    cid = str(category_id or "")
    return {
        "category_id": cid,
        "category_source": "human" if cid else "",
        "category_confidence": 1.0 if cid else 0.0,
        "category_suggestion_id": "",
        "category_needs_review": 0,
        "category_suggestion_parent": "",
        "category_suggestion_child": "",
    }


_PALETTE = ("#2267ab", "#137665", "#7356ad", "#b66119", "#ad4050", "#53677b", "#2d6da3")


def suggested_name(value) -> str:
    """Normalize a model-proposed category name without allowing path separators."""
    text = re.sub(r"[\\/|]+", " ", str(value or "").strip())
    text = " ".join(text.split())
    if not text:
        return ""
    return clean_name(text)


def ensure_category_path(db, parent_name, child_name="") -> str:
    """Find or create a max-two-level category path for a human-adopted AI suggestion."""
    parent_name = suggested_name(parent_name)
    child_name = suggested_name(child_name)
    if not parent_name:
        raise ValueError("AI 建议的分类名称为空")
    parent = db.execute(
        "SELECT * FROM task_categories WHERE parent_id='' AND name=? COLLATE NOCASE", (parent_name,)
    ).fetchone()
    if parent is None:
        color = _PALETTE[sum(ord(ch) for ch in parent_name) % len(_PALETTE)]
        parent = save_category(db, None, 0, {"name": parent_name, "parent_id": "", "color": color})
        parent = db.execute("SELECT * FROM task_categories WHERE category_id=?", (parent["category_id"],)).fetchone()
    if not child_name:
        return parent["category_id"]
    child = db.execute(
        "SELECT * FROM task_categories WHERE parent_id=? AND name=? COLLATE NOCASE",
        (parent["category_id"], child_name),
    ).fetchone()
    if child is None:
        color = _PALETTE[sum(ord(ch) for ch in child_name) % len(_PALETTE)]
        child = save_category(
            db, None, 0,
            {"name": child_name, "parent_id": parent["category_id"], "color": color},
        )
        child = db.execute("SELECT * FROM task_categories WHERE category_id=?", (child["category_id"],)).fetchone()
    return child["category_id"]


def adopt_suggestion(service, db, task, expected=None, actor="user"):
    """Apply an AI suggestion as a human decision, creating proposed categories if needed."""
    category_id = str(task.category_suggestion_id or "")
    if category_id:
        if not _row(db, category_id):
            raise ValueError("AI 建议的现有分类已不存在，请重新让 AI 分类")
    elif task.category_suggestion_parent:
        category_id = ensure_category_path(db, task.category_suggestion_parent, task.category_suggestion_child)
    else:
        raise ValueError("这条任务没有可采用的分类建议")
    return service.change(
        task.id,
        "edit",
        {"category_id": category_id},
        expected=task.revision if expected is None else expected,
        db=db,
        actor=actor,
    )


def _counts(db) -> tuple[dict[str, int], dict[str, int]]:
    direct: dict[str, int] = {}
    opened: dict[str, int] = {}
    for row in db.execute(
        """SELECT category_id, COUNT(*) AS total,
                  SUM(CASE WHEN status NOT IN ('done', 'cancelled') THEN 1 ELSE 0 END) AS open
           FROM tasks WHERE category_id!='' AND decision!='ignored'
           GROUP BY category_id"""
    ):
        direct[row["category_id"]] = int(row["total"] or 0)
        opened[row["category_id"]] = int(row["open"] or 0)
    return direct, opened


def list_categories(db) -> list[dict]:
    """Return flat categories in stable tree order, with direct and subtree counts."""
    rows = [dict(row) for row in db.execute("SELECT * FROM task_categories")]
    direct, opened = _counts(db)
    by_parent: dict[str, list[dict]] = {}
    for row in rows:
        by_parent.setdefault(row["parent_id"], []).append(row)
    for group in by_parent.values():
        group.sort(key=lambda item: (int(item.get("position") or 0), item["name"].casefold(), item["category_id"]))
    roots = by_parent.get("", [])
    ordered: list[dict] = []
    for root in roots:
        root["task_count"] = direct.get(root["category_id"], 0)
        root["open_count"] = opened.get(root["category_id"], 0)
        root["level"] = 1
        children = by_parent.get(root["category_id"], [])
        child_open = 0
        for child in children:
            child["task_count"] = direct.get(child["category_id"], 0)
            child["open_count"] = opened.get(child["category_id"], 0)
            child["level"] = 2
            child["parent_name"] = root["name"]
            child_open += child["open_count"]
        root["subtree_open_count"] = root["open_count"] + child_open
        ordered.append(root)
        ordered.extend(children)
    # Defensive fallback for rows whose parent was lost outside the app.
    seen = {row["category_id"] for row in ordered}
    for row in rows:
        if row["category_id"] not in seen:
            row["task_count"] = direct.get(row["category_id"], 0)
            row["open_count"] = opened.get(row["category_id"], 0)
            row["subtree_open_count"] = row["open_count"]
            row["level"] = 2 if row.get("parent_id") else 1
            ordered.append(row)
    return ordered


def save_category(db, category_id, revision, fields):
    """Create or update a category. revision is the expected category revision."""
    if not isinstance(fields, dict):
        raise ValueError("分类参数无效")
    allowed = {"name", "parent_id", "color", "position"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError("不支持该分类字段")
    existing = _row(db, category_id) if category_id else None
    if category_id and not existing:
        raise ValueError("分类不存在")
    current_revision = int(existing["revision"]) if existing else 0
    if revision != current_revision:
        raise _conflict()
    values = dict(existing or {})
    values.update(fields)
    name = clean_name(values.get("name"))
    parent_id = str(values.get("parent_id") or "").strip()
    color = clean_color(values.get("color"))
    position = clean_position(values.get("position"))
    if parent_id:
        if existing and parent_id == existing["category_id"]:
            raise ValueError("分类不能成为自己的二级分类")
        parent = _row(db, parent_id)
        if not parent:
            raise ValueError("上级分类不存在")
        if parent["parent_id"]:
            raise ValueError("最多支持两级分类，不能在二级分类下继续添加")
        if existing and db.execute(
            "SELECT 1 FROM task_categories WHERE parent_id=? LIMIT 1", (existing["category_id"],)
        ).fetchone():
            raise ValueError("该一级分类下还有二级分类，不能改到其他分类下")
    duplicate = db.execute(
        """SELECT 1 FROM task_categories
           WHERE parent_id=? AND name=? COLLATE NOCASE AND category_id!=? LIMIT 1""",
        (parent_id, name, category_id or ""),
    ).fetchone()
    if duplicate:
        raise ValueError("同一级下已有同名分类")
    stamp = now()
    try:
        if existing:
            result = db.execute(
                """UPDATE task_categories SET parent_id=?,name=?,color=?,position=?,
                          revision=revision+1,updated_at=? WHERE category_id=? AND revision=?""",
                (parent_id, name, color, position, stamp, category_id, current_revision),
            )
            if not result.rowcount:
                raise _conflict()
            saved_id = category_id
        else:
            saved_id = uid()
            db.execute(
                """INSERT INTO task_categories
                   (category_id,parent_id,name,color,position,revision,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (saved_id, parent_id, name, color, position, 1, stamp, stamp),
            )
    except sqlite3.IntegrityError as exc:
        raise ValueError("同一级下已有同名分类") from exc
    return get_category(db, saved_id)


def delete_category(db, category_id, revision) -> dict:
    existing = _row(db, category_id)
    if not existing:
        raise ValueError("分类不存在")
    if revision != int(existing["revision"]):
        raise _conflict()
    children = int(db.execute(
        "SELECT COUNT(*) FROM task_categories WHERE parent_id=?", (category_id,)
    ).fetchone()[0])
    task_count = int(db.execute(
        "SELECT COUNT(*) FROM tasks WHERE category_id=?", (category_id,)
    ).fetchone()[0])
    if children or task_count:
        raise ValueError(
            f"无法删除「{existing['name']}」：仍有 {children} 个二级分类、{task_count} 项任务引用，请先移动或清理后再删除"
        )
    db.execute("DELETE FROM task_categories WHERE category_id=? AND revision=?", (category_id, revision))
    return {"deleted": category_id}


def category_index(db) -> dict[str, dict]:
    return {row["category_id"]: dict(row) for row in db.execute("SELECT * FROM task_categories")}


def attach_task_categories(db, rows) -> None:
    """Augment local task rows with resolved category path fields in place."""
    if not any(str(row.get("category_id") or "") for row in rows):
        # Keep the common no-category list path at its previous query count.
        return
    cats = category_index(db)
    for row in rows:
        cid = str(row.get("category_id") or "")
        cat = cats.get(cid)
        if not cat:
            row["category_name"] = ""
            row["category_color"] = ""
            row["category_parent_id"] = ""
            row["category_parent_name"] = ""
            continue
        parent = cats.get(cat.get("parent_id") or "")
        row["category_name"] = cat["name"]
        row["category_color"] = cat["color"]
        row["category_parent_id"] = parent["category_id"] if parent else ""
        row["category_parent_name"] = parent["name"] if parent else ""


def category_tree_prompt(db) -> list[dict]:
    """Compact tree for the auxiliary AI classifier; names only, no chat data."""
    rows = list_categories(db)
    roots = [row for row in rows if not row.get("parent_id")]
    return [
        {
            "category_id": root["category_id"],
            "name": root["name"],
            "children": [
                {"category_id": child["category_id"], "name": child["name"]}
                for child in rows
                if child.get("parent_id") == root["category_id"]
            ],
        }
        for root in roots
    ]


def leaf_category_ids(db) -> list[str]:
    rows = list_categories(db)
    roots = {row["category_id"] for row in rows if not row.get("parent_id")}
    has_children = {row["parent_id"] for row in rows if row.get("parent_id")}
    return [row["category_id"] for row in rows if row["category_id"] in roots and row["category_id"] not in has_children] + [
        row["category_id"] for row in rows if row["category_id"] not in roots
    ]
