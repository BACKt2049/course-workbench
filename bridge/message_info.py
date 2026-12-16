"""Minimal, local-only message metadata. Never follow a path supplied in chat."""

import hashlib
import json
from pathlib import Path
import re
import shutil
from datetime import datetime
from urllib.parse import urlsplit

from .task_service import TaskService, uid
from .task_workspace import inside, file_hash

MAX_FILE = 128 * 1024**2
MEDIA_KEYS = {
    "image": re.compile(r"msg/attach/[a-fA-F0-9]{32}/\d{4}-(?:0[1-9]|1[012])/Img/[a-fA-F0-9]{32}"),
    "video": re.compile(r"msg/video/\d{4}-(?:0[1-9]|1[012])/[a-fA-F0-9]{32}"),
}


def _links(items):
    for item in items[:10] if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f]", url):
            continue
        try:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
                continue
            _ = parts.port  # Also reject invalid or out-of-range ports.
        except ValueError:
            continue
        yield {k: item[k] if isinstance(item.get(k), str) else "" for k in ("title", "url", "description", "author")}


def _rich(data, msg, allow, reply):
    app = msg.get("appType")
    data.update(schema_version=2, appType=app if type(app) is int else None, media=None,
                voice=None, links=[], forwardTree=[], truncated=msg.get("truncated") is True)
    if app == 57 or (reply and not app and msg.get("type") not in (3, 34, 43)):
        return
    data["links"] = list(_links(msg.get("links")))
    voice = msg.get("voice")
    if msg.get("type") == 34 and not voice:
        text = str(msg.get("content") or msg.get("text") or "").strip()
        voice = dict(transcript=text, transcriptSource="wechat") if text and text != "[语音]" else {}
    if isinstance(voice, dict):
        duration = voice.get("duration")
        data["voice"] = dict(
            duration=duration if type(duration) in (int, float) and 0 <= duration <= 86400 else None,
            transcript=voice["transcript"] if isinstance(voice.get("transcript"), str) else "",
            transcriptSource=voice.get("transcriptSource") if isinstance(voice.get("transcriptSource"), str) else "",
        )
    media = msg.get("media")
    media = media if isinstance(media, dict) else {}
    kind = {3: "image", 43: "video"}.get(msg.get("type")) or media.get("kind")
    if not kind:
        kind = {"[图片]": "image", "[视频]": "video"}.get(msg.get("content") or msg.get("text"))
    if allow and kind in ("image", "video"):
        key = media.get("mediaPath")
        item = data["media"] = dict(kind=kind, status="not_local", reason="未取得可核验的本地原件")
        if isinstance(key, str) and MEDIA_KEYS[kind].fullmatch(key):
            item["mediaPath"] = key
        elif key:
            item.update(status="invalid_meta", reason="媒体键无效")

    if not msg.get("forwardTree"):
        return
    remaining = 200

    def tree(items, depth):
        nonlocal remaining
        result = []
        for item in items if isinstance(items, list) else ():
            if depth > 6 or remaining == 0:
                data["truncated"] = True
                break
            if not isinstance(item, dict):
                continue
            remaining -= 1
            node = {k: item[k] for k in ("sender", "time", "kind", "content", "fileName")
                    if isinstance(item.get(k), str) and (allow or k != "fileName")}
            if item.get("children"):
                node["children"] = tree(item["children"], depth + 1)
            result.append(node)
        return result

    data["forwardTree"] = tree(msg.get("forwardTree"), 1)


def identifier(value):
    if type(value) not in (str, int):
        return ""
    value = str(value).strip()
    return value if re.fullmatch(r"[1-9][0-9]{0,24}", value) else ""


def describe(msg, allow, *, wechat=True):
    server = identifier(msg.get("serverId") or msg.get("server_id") or msg.get("msgSvrId"))
    reply = identifier(
        msg.get("replyId")
        or msg.get("reply_id")
        or msg.get("referSvrId")
        or (msg.get("referSeq") if isinstance(msg.get("referSeq"), str) else None)
    )
    data = {
        "seq": str(msg.get("seq") or ""),
        "sender_id": str(msg.get("senderId") or msg.get("sender_id") or ""),
        "explicit_self": msg.get("isSelf", msg.get("is_self")) in (True, 1),
    }
    if wechat:
        _rich(data, msg, allow, reply)
    files = msg.get("attachments") or [msg.get("file")]
    data["files"] = []
    if allow and msg.get("appType") != 57 and isinstance(files, list):
        for f in files[:20]:
            if not isinstance(f, dict):
                continue
            name = str(f.get("name") or f.get("filename") or "")
            if (
                not name
                or len(name) > 255
                or name != Path(name).name
                or re.search(r'[\\/:*?"<>|\x00-\x1f]', name)
                or name in (".", "..")
            ):
                continue
            size = str(f.get("size") or "")
            md5 = str(f.get("md5") or "").lower()
            file = dict(name=name, size=int(size) if re.fullmatch(r"\d{1,12}", size) else 0,
                        md5=md5 if re.fullmatch("[a-f0-9]{32}", md5) else "")
            if file["size"] > MAX_FILE:
                file.update(status="too_large", reason="文件超过 128 MiB")
            elif not file["md5"] or not file["size"]:
                file.update(status="invalid_meta", reason="文件名、大小或校验值无效")
            else:
                file.update(status="not_local", reason="未找到本地原件")
            data["files"].append(file)
    return server, reply, data


def file_checksums(path):
    # The source uses MD5 for file identity. Our own material store uses SHA-256.
    legacy = hashlib.md5(usedforsecurity=False)
    content = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            legacy.update(chunk)
            content.update(chunk)
    return legacy.hexdigest(), content.hexdigest()


def _media_path(base, item, month, talker):
    """Only opens an exact original under the trusted account root. Never decrypt or guess a thumbnail."""
    key = item["mediaPath"]
    image = item["kind"] == "image"
    owner = hashlib.md5(talker.encode(), usedforsecurity=False).hexdigest()
    prefix = f"msg/attach/{owner}/{month}/Img/" if image else f"msg/video/{month}/"
    if not key.startswith(prefix) or not MEDIA_KEYS[item["kind"]].fullmatch(key):
        item.update(status="invalid_meta", reason="会话或月份不符")
        return
    suffixes = (".dat", ".png", ".jpg", ".webp") if image else (".mp4", ".dat", "")
    paths = [p for ext in suffixes if (p := inside(base, key + ext)).is_file()]
    if len(paths) != 1:
        if paths:
            item.update(status="ambiguous", reason="存在多个媒体原件")
        return
    path = paths[0]
    if path.stat().st_size > MAX_FILE:
        item.update(status="too_large", reason="媒体超过 128 MiB")
        return
    with path.open("rb") as stream:
        header = stream.read(12)
    ext = ""
    if image:
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            ext = ".png"
        elif header.startswith(b"\xff\xd8\xff"):
            ext = ".jpg"
        elif header.startswith(b"RIFF") and header[8:] == b"WEBP":
            ext = ".webp"
    elif header[4:8] == b"ftyp":
        ext = ".mp4"
    if not ext:
        item.update(status="not_local", reason="本地媒体为加密或不支持的格式")
        return
    item.update(name=("图片" if image else "视频") + ext, md5=key.split("/")[-1].lower(),
                size=path.stat().st_size)
    return path


def materials(data):
    media = data.get("media")
    return data.get("files", []) + ([media] if media and media.get("mediaPath") else [])


def cache_files(db, data, storage, stamp, talker=""):
    """Only an exact, unambiguous file in this account's message month with matching metadata."""
    if not storage or not materials(data):
        return
    base = Path(storage)
    if not base.is_absolute():
        return
    if base.name.lower() == "db_storage":
        base = base.parent
    elif isinstance(storage, Path):
        # Only the native reader supplies a validated account root. HTTP paths
        # are strings and still require the historical db_storage contract.
        from .wechat_sqlite_reader import local_directory
        base = local_directory(storage)
    else:
        return
    root = Path(db.execute("PRAGMA database_list").fetchone()[2]).parent
    for f in materials(data):
        if "mediaPath" not in f and (not f["md5"] or not 0 < f["size"] <= MAX_FILE):
            continue
        f.update(status="not_local", reason="未找到本地原件")
        try:
            month = datetime.fromisoformat(stamp).strftime("%Y-%m")
            if "mediaPath" in f:
                path = _media_path(base, f, month, talker)
                if not path:
                    continue
            else:
                folder = inside(base, Path("msg") / "file" / month)
                path = inside(folder, f["name"])
            if not path.is_file():
                continue
            if path.stat().st_size != f["size"]:
                f.update(status="invalid_meta", reason="本地大小不符")
                continue
            if "mediaPath" not in f and any(
                p != path
                and re.sub(r"\s*[\(（]\d+[\)）]$", "", p.stem) == path.stem
                and p.suffix == path.suffix
                for p in folder.iterdir()
            ):
                f.update(status="ambiguous", reason="同月有多个同名副本")
                continue
            identity, checksum = file_checksums(path)
            if identity != f["md5"]:
                f.update(status="invalid_meta", reason="本地校验值不符")
                continue
            target = inside(root, "materials/" + checksum)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(uid())
                try:
                    shutil.copyfile(path, tmp)
                    if file_checksums(tmp) != (identity, checksum):
                        f.update(status="ambiguous", reason="复制时原件变化")
                        continue
                    tmp.replace(target)
                finally:
                    tmp.unlink(missing_ok=True)
            if file_hash(target) == checksum:
                f.update(digest=checksum, status="ready", reason="")
            else:
                f.update(status="invalid_meta", reason="材料缓存校验失败")
        except (ValueError, OSError):
            f.update(status="not_local", reason="无法安全读取本地原件")


def same_author(left, right):
    if left.get("is_self") or right.get("is_self"):
        return bool(left.get("is_self") and right.get("is_self"))
    sender = left.get("sender_id", "")
    return bool(isinstance(sender, str) and sender.strip() and sender == right.get("sender_id"))


def _nearby_file(db, tid, row, payload):
    from .task_prompt import STRONG_SIGNAL_RE

    author = dict(is_self=row["is_self"], sender_id=row["sender_id"] or "")
    if not same_author(author, dict(payload, is_self=row["file_self"])):
        return False
    if db.execute("SELECT 1 FROM evidence WHERE event_id=? AND task_id!=?", (row["file_id"], tid)).fetchone():
        return False
    # Order equal timestamps by insertion order, including files sent before the instructions.
    first, last = sorted(((row["start"], row["mrow"]), (row["end"], row["arow"])))
    for other in db.execute(
        """SELECT body,is_self,json_extract(i.payload,'$.sender_id') sender_id
           FROM source_events x LEFT JOIN message_info i USING(event_id)
           WHERE source_id=? AND (julianday(sent_at),x.rowid) > (?,?)
             AND (julianday(sent_at),x.rowid) < (?,?) AND state!='held'""",
        (row["source_id"], *first, *last),
    ):
        if not same_author(author, dict(other)) and STRONG_SIGNAL_RE.search(other["body"]):
            return False
    return True


def link_files(db, tid):
    added = 0
    for row in db.execute(
        """SELECT f.payload,m.source_id,m.is_self,a.is_self file_self,a.event_id file_id,
            json_extract(i.payload,'$.sender_id') sender_id,
            julianday(m.sent_at) start,julianday(a.sent_at) end,m.rowid mrow,a.rowid arow,
            (a.event_id=m.event_id OR (i.reply_id!='' AND i.reply_id=f.server_id
                 AND (SELECT count(*) FROM message_info b JOIN source_events c USING(event_id)
                      WHERE c.source_id=m.source_id AND b.server_id=i.reply_id)=1)
                 OR (m.is_self=0 AND a.is_self=0 AND i.server_id!='' AND f.reply_id=i.server_id
                     AND json_extract(i.payload,'$.sender_id')!=''
                     AND json_extract(i.payload,'$.sender_id')=json_extract(f.payload,'$.sender_id'))) exact
            FROM evidence e JOIN source_events m USING(event_id)
            JOIN message_info i USING(event_id) JOIN sources s USING(source_id)
            JOIN tasks t ON t.task_uuid=e.task_id
            JOIN source_events a ON a.source_id=m.source_id
            JOIN message_info f ON f.event_id=a.event_id
            WHERE e.task_id=? AND a.state!='held' AND m.state!='held'
            AND coalesce(json_extract(s.policy,'$.attachments'),1)
            AND (exact OR (t.decision='accepted' AND t.status IN ('todo','doing')
                 AND f.reply_id='' AND (json_array_length(f.payload,'$.files')>0
                      OR json_extract(f.payload,'$.media.digest') IS NOT NULL)
                 AND round((julianday(a.sent_at)-julianday(m.sent_at))*86400,3) BETWEEN -60 AND 180))""",
        (tid,),
    ):
        payload = json.loads(row["payload"])
        if not row["exact"] and not _nearby_file(db, tid, row, payload):
            continue
        for f in materials(payload):
            if f.get("digest"):
                added += db.execute(
                    "INSERT OR IGNORE INTO attachments VALUES(?,?,?)", (tid, f["name"], f["digest"])
                ).rowcount
    return added


def reconcile_files(db, sid, messages):
    """Handle verified files that arrived in a later page or processing batch."""
    affected = set()
    for msg in messages:
        if not any(f.get("digest") for f in materials(msg)):
            continue
        rows = db.execute(
            """SELECT DISTINCT e.task_id FROM evidence e JOIN source_events m USING(event_id)
            JOIN message_info i USING(event_id) JOIN source_events a ON a.event_id=? AND a.source_id=m.source_id
            WHERE m.source_id=? AND (m.event_id=? OR (i.server_id!='' AND i.server_id=?)
                OR (i.reply_id!='' AND i.reply_id=?)
                OR round((julianday(a.sent_at)-julianday(m.sent_at))*86400,3) BETWEEN -60 AND 180)""",
            (msg.get("event_id"), sid, msg.get("event_id"), msg.get("reply_id"), msg.get("server_id")),
        )
        affected.update(row[0] for row in rows)
    for tid in affected:
        added = link_files(db, tid)
        if added:
            TaskService.update(db, TaskService.get_in(db, tid), "system", "link-files", {}, {"count": added})
