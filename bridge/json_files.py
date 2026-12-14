"""Read local settings without silently replacing damaged files."""

import json
from uuid import uuid4


def read_object(path):
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} 必须是 JSON 对象，已保留原文件")
    return value


def write_json(path, data, *, settings=False, newline=True):
    if settings:
        read_object(path)  # Save can be called without a preceding load.
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        text = json.dumps(data, ensure_ascii=False, indent=2)
        tmp.write_text(text + ("\n" if newline else ""), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path
