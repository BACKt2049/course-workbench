"""Read-only port of the MIT-licensed wechat-cli workbench protocol.

See third_party/wechat-cli/LICENSE. Only operator-supplied plaintext snapshots
are supported. No background jobs, global message index or recall cache.
"""
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import heapq
import itertools
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from tempfile import TemporaryDirectory
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from .config import DATA_DIR
from .message_info import _links

try:
    import zstandard
except ImportError:
    zstandard = None

MAX_BYTES = 4 * 1024**2
MAGIC = b"\x28\xb5\x2f\xfd"
HIDDEN = {"brandsessionholder", "brandservicesessionholder", "notifymessage"}
SYSTEM = HIDDEN | set("newsapp weixin filehelper floatbottle medianote fmessage qmessage qqmail tmessage helper_entry".split())
MESSAGE = re.compile(r"(?:biz_)?message(?:_[0-9]{1,2})?\.db", re.I)


class SnapshotError(ValueError):
    def __init__(self, code="dir_not_found"):
        self.code = code
        super().__init__(code)


def _plain(path, *, directory=False):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)):
        raise SnapshotError()
    return info


def local_directory(value, *, allow_cache=False):
    raw = str(value or "").strip()
    path = Path(raw)
    if (not path.is_absolute() or raw.startswith(("\\", "//")) or "\0" in raw
            or ".." in path.parts or path == Path(path.anchor)):
        raise SnapshotError()
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            raise SnapshotError()
    try:
        for part in (*reversed(path.parents), path):
            _plain(part, directory=True)
        path = path.resolve(strict=True)
        home = DATA_DIR.resolve()
        cache = (home / "wechat-live").resolve()
        if (path.is_relative_to(home) or home.is_relative_to(path)) and not (
                allow_cache and path.is_relative_to(cache)):
            raise SnapshotError()
        return path
    except (OSError, RuntimeError) as exc:
        raise SnapshotError() from exc


def _signature(path):
    info = _plain(path)
    # A WAL reused in place on Windows can keep its size and cached mtime.
    # Include the WAL header salts or the main DB change counter, never a page body.
    with path.open("rb") as stream:
        header = stream.read(32)
    return info.st_ino, info.st_size, info.st_mtime_ns, header


def _wal(path):
    wal = path.with_name(path.name + "-wal")
    try:
        _plain(wal)
        return wal
    except FileNotFoundError:
        return None


@contextmanager
def snapshot_uri(path, *, base_only=False, allow_cache=False):
    # Even mode=ro can write a shared-memory index beside a WAL. SQLite must
    # never see the original sidecars. Reject a changing pair during copying.
    local_directory(path.parent, allow_cache=allow_cache)
    _plain(path)
    wal = _wal(path)
    with ExitStack() as stack:
        uri = path.as_uri() + "?mode=ro&immutable=1"
        if wal and not base_only:
            before = _signature(path), _signature(wal)
            folder = Path(stack.enter_context(TemporaryDirectory(prefix="by-sqlite-")))
            copy = folder / "snapshot.db"
            shutil.copyfile(path, copy)
            shutil.copyfile(wal, folder / "snapshot.db-wal")
            if before != (_signature(path), _signature(wal)):
                raise SnapshotError("snapshot_changed")
            uri = copy.as_uri() + "?mode=ro"
        yield uri


@contextmanager
def _open(path, *, base_only=False, allow_cache=False):
    with snapshot_uri(path, base_only=base_only, allow_cache=allow_cache) as uri, closing(sqlite3.connect(uri, uri=True)) as db:
        db.text_factory = lambda raw: raw if raw.startswith(MAGIC) else raw.decode("utf-8", "replace")
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("PRAGMA temp_store = MEMORY")
        db.row_factory = sqlite3.Row
        yield db


def _columns(db, table):
    # Table identifiers are fixed here or derived exclusively from a hex digest.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=? COLLATE NOCASE", (table,)).fetchone():
        return set()
    return {row[1].lower() for row in db.execute(f'PRAGMA table_info("{table}")')}


def _col(columns, *names, default="NULL"):
    return next((f'"{name}"' for name in names if name in columns), default)


def _digest(talker):
    return hashlib.md5(talker.encode(), usedforsecurity=False).hexdigest()


def _binary(value):
    if not isinstance(value, bytes) or len(value) > MAX_BYTES:
        return b""
    if not value.startswith(MAGIC):
        return value
    if zstandard is None:
        return b""
    try:
        # A frame with a declared content size can bypass decompress(max_output_size).
        if zstandard.get_frame_parameters(value).window_size > MAX_BYTES:
            return b""
        decoder = zstandard.ZstdDecompressor(max_window_size=MAX_BYTES)
        with decoder.stream_reader(value) as stream:
            data = stream.read(MAX_BYTES + 1)
        return data if len(data) <= MAX_BYTES else b""
    except zstandard.ZstdError:
        return b""


def _text(value):
    if isinstance(value, str):
        return value if len(value) <= MAX_BYTES else ""
    return _binary(value).decode("utf8", "replace")


def _varint(data, pos):
    result = 0
    for shift in range(0, 70, 7):
        byte = data[pos]
        pos += 1
        result |= (byte & 127) << shift
        if byte < 128:
            return result, pos
    raise ValueError("invalid varint")


def _fields(data):
    pos = 0
    try:
        while pos < len(data):
            tag, pos = _varint(data, pos)
            wire = tag & 7
            if tag < 8:
                return
            if wire == 2:
                length, pos = _varint(data, pos)
                end = pos + length
                if end > len(data):
                    return
                yield tag >> 3, data[pos:end]
                pos = end
            elif wire == 0:
                _, pos = _varint(data, pos)
            elif wire in (1, 5):
                pos += 8 if wire == 1 else 4
            else:
                return
    except (IndexError, ValueError):
        return


def _media_ids(data, depth=0):
    for _, field in _fields(data):
        if re.fullmatch(rb"[0-9a-fA-F]{32}", field):
            yield field.decode("ascii")
        elif depth < 8 and len(field) > 32:
            yield from _media_ids(field, depth + 1)


def _xml(text):
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        return ET.Element("invalid")
    try:
        return ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return ET.Element("invalid")


def _field(node, name):
    return (node.findtext(name) or "").strip()


def _forward(app, message):
    kinds = {"1": "text", "2": "image", "3": "voice", "4": "video", "5": "link", "8": "file", "17": "forward"}
    labels = dict(image="[图片]", video="[视频]", voice="[语音]", link="[链接]", file="[文件]", forward="[合并转发]")
    count = 0
    summaries = _field(app, "des").splitlines()

    def children(node, depth, wrappers=0):
        nonlocal count
        items = []
        for child in node:
            if child.tag in ("recordxml", "recorditem", "datalist", "recordinfo"):
                if depth > 6 or wrappers >= 12:
                    message["truncated"] = True
                    break
                inner = _xml(child.text.strip()) if (child.text or "").strip().startswith("<") else child
                items.extend(children(inner, depth, wrappers + 1))
            elif child.tag == "dataitem":
                if count >= 200 or depth > 6:
                    message["truncated"] = True
                    break
                count += 1
                kind = kinds.get(child.get("datatype"), "other")
                title = _field(child, "datatitle") or _field(child, "filename") or _field(child, "fileName")
                if kind == "link" and (_field(child, "datafmt") or _field(child, "filename")):
                    kind = "file"
                content = _field(child, "datadesc") or title
                if not content and depth == 1 and len(items) < len(summaries):
                    content = summaries[len(items)].split(":", 1)[-1].strip()
                item = dict(sender=_field(child, "sourcename"), time=_field(child, "sourcetime"),
                            kind=kind, content=content or labels.get(kind, "[消息]"))
                if kind == "file" and title:
                    item["fileName"] = title
                nested = children(child, depth + 1)
                if nested:
                    item["children"] = nested
                items.append(item)
        return items
    return children(app, 1)


def _article(node, account):
    url = _field(node, "url")
    if re.match("https?%3a", url, re.I):
        url = unquote(url)
    url = re.sub(r"^http://mp\.weixin\.qq\.com/", "https://mp.weixin.qq.com/", url.replace("&amp;", "&"))
    return dict(title=_field(node, "title"), url=url, description=_field(node, "des") or _field(node, "digest"),
                author=_field(node, "author") or _field(node, "sourcename") or _field(node, "fromusername") or account)


def _app(xml, msg):
    app = xml.find("appmsg")
    if app is None and (xml.tag == "appmsg" or xml.find("type") is not None):
        app = xml
    if app is None:
        return "[消息]"
    code = _field(app, "type")
    kind = int(code) if re.fullmatch("[0-9]{1,6}", code) else None
    msg["appType"] = kind
    title = _field(app, "title")
    reply = _field(app, "refermsg/svrid")
    if re.fullmatch("[1-9][0-9]{0,24}", reply):
        msg["replyId"] = reply
    if kind == 57:
        return title.split("\n▎回复 ", 1)[0]
    if kind == 6:
        size = _field(app, "appattach/totallen") or _field(app, "totallen")
        md5 = _field(app, "appattach/md5") or _field(app, "md5")
        msg["file"] = dict(name=title, size=int(size) if re.fullmatch("[0-9]{1,12}", size) else 0,
                           md5=md5 if re.fullmatch("[a-fA-F0-9]{32}", md5) else "")
        return "[文件] " + title
    if kind == 19:
        items = msg["forwardTree"] = _forward(app, msg)
        return f"[合并转发] {title} ({len(items)}条)"
    articles = app.findall("mmreader//item") or xml.findall("appmsg") or [app]
    account = _field(xml, "appinfo/title") or _field(app, "mmreader//name")
    msg["links"] = list(_links([_article(a, account) for a in articles[:10]]))
    if len(articles) > 10:
        msg["truncated"] = True
    if len(articles) > 1:
        return "\n".join(_field(a, "title") for a in articles[:10])
    desc = _field(app, "des")
    return (title + ("\n" + desc if len(desc) < 500 else "")).strip() or "[消息]"


def _stamp(value):
    try:
        raw = float(value)
    except (TypeError, ValueError):
        return None
    if raw > 1e11:
        raw /= 1000.0
    if raw <= 0:
        return None
    try:
        return datetime.fromtimestamp(raw, timezone.utc).astimezone()
    except (OSError, OverflowError, ValueError):
        return None


def _message(row, talker, account):
    kind = int(row["kind"] or 0) & 65535
    stamp = _stamp(row["stamp"]) or datetime.fromtimestamp(0, timezone.utc).astimezone()
    content = _text(row["body"])
    if not content and (kind in (1, 49) or not row["body"]):
        content = _text(row["compressed"])
    group = talker.endswith("@chatroom")
    own = row["status"] == 2
    sender = _text(row["sender"])
    if group:
        prefix = re.match(r"^([\w.@-]{1,59}):\r?\n", content)
        if prefix:
            sender = prefix[1]
            content = content[prefix.end():]
        elif not sender and re.fullmatch(r"wxid_[\w-]+", _text(row["source"])):
            sender = _text(row["source"])
    own = own or bool(account and sender == account)
    sender = sender or (account if own else "" if group else talker)
    msg = dict(seq=row["seq"], serverId=row["server"] or "", time=stamp.isoformat(), type=kind,
               talker=talker, isChatRoom=group, isSelf=own, senderId=sender, sender=sender)
    if kind == 1:
        urls = re.findall(r"""https?://[^\s<>"'，。；）]+""", content, re.I)
        msg["links"] = list(_links([dict(url=u) for u in urls[:10]]))
    elif kind == 47:
        content = "[表情]"
    elif kind in (3, 43, 34):
        packed = _binary(row["packed"]) or _binary(row["compressed"])
        if kind == 34:
            voice = next((_text(v) for k, field in _fields(packed) if k == 5 for n, v in _fields(field) if n == 2), "")
            length = re.search(r"""voicelength=["']([0-9]{1,9})["']""", content)
            msg["voice"] = dict(duration=(int(length[1]) + 500) // 1000 if length else None,
                                transcript=voice, transcriptSource="wechat" if voice else "")
            content = voice or "[语音]"
        else:
            image = kind == 3
            content = "[图片]" if image else "[视频]"
            media = msg["media"] = dict(kind="image" if image else "video")
            ids = list(itertools.islice(_media_ids(packed), 2))
            if ids:
                month = stamp.strftime("%Y-%m")
                media["mediaPath"] = (f"msg/attach/{_digest(talker)}/{month}/Img/{ids[0]}" if image
                                      else f"msg/video/{month}/{ids[-1]}")
    elif kind == 49:
        xml = _xml(content)
        if xml.tag == "invalid":
            # Older snapshots can store sibling appmsg elements or bare app fields.
            xml = _xml("<msg>" + content + "</msg>")
        content = _app(xml, msg)
    elif kind == 48:
        xml = _xml(content)
        loc = xml if xml.tag == "location" else xml.find(".//location")
        content = (loc.get("poiname") or loc.get("label") if loc is not None else "") or "[位置]"
    elif kind in (10000, 10002) and "<" in content:
        xml = _xml(content)
        content = (_field(xml, ".//replacemsg") or _field(xml, ".//content")
                   or (xml.text or "").strip() or ("[撤回消息]" if kind == 10002 else "[系统消息]"))
    msg["content"] = content
    return msg


def _contacts(path, users, *, allow_cache=False):
    names = {}
    if path and users:
        with _open(path, allow_cache=allow_cache) as db:
            cols = _columns(db, "contact")
            if "username" in cols:
                nickname = _col(cols, "nick_name", "nickname")
                remark, alias = _col(cols, "remark"), _col(cols, "alias")
                sql = f"SELECT username,{nickname},{remark},{alias} FROM contact WHERE username IN "
                for i in range(0, len(users), 500):
                    page = users[i:i+500]
                    for user, nick, note, other in db.execute(sql + "(" + ",".join("?" * len(page)) + ")", page):
                        names[user] = dict(nickname=_text(nick), remark=_text(note), alias=_text(other))
    return names


def _account(root, contact, configured, *, allow_cache=False):
    # Do not inspect any conversation (even outgoing rows) to guess an account.
    identities = set()
    if contact:
        with _open(contact, allow_cache=allow_cache) as db:
            cols = _columns(db, "contact")
            flag = _col(cols, "is_self", "isself")
            if flag != "NULL" and "username" in cols:
                identities.update(_text(row[0]) for row in db.execute(
                    f"SELECT DISTINCT username FROM contact WHERE {flag}=1 LIMIT 2"))
    parent = root.parent if root.name.lower() in ("db_storage", "decrypted") else root
    match = re.fullmatch(r"(wxid_[A-Za-z0-9_-]+?)(?:_[a-fA-F0-9]{4})?", parent.name)
    if match:
        identities.add(match[1])
    if configured:
        identities.add(configured)
    return identities.pop() if len(identities) == 1 else ""


def _rows(db, talker, reverse, start, end, count):
    table = "Msg_" + _digest(talker)
    cols = _columns(db, table)
    if not cols:
        return None
    if "create_time" not in cols or not cols.intersection(("message_content", "compress_content")):
        raise SnapshotError("db_not_decrypted")
    sender = _col(cols, "sender_id", "sender_username")
    if "real_sender_id" in cols and "user_name" in _columns(db, "Name2Id"):
        sender = '(SELECT user_name FROM Name2Id WHERE rowid=m.real_sender_id)'
    seq = _col(cols, "sort_seq", "local_id", default="m.rowid")
    server = _col(cols, "server_id", "msg_svr_id")
    # Compressed payloads may have SQLite storage class TEXT. Fetch the raw
    # bytes before sqlite3 tries to interpret them as UTF-8.
    query = f"""SELECT {seq} AS seq, create_time AS stamp, m.rowid AS tie,
        {_col(cols, 'local_type', 'type', default='1')} AS kind, CAST({server} AS TEXT) AS server,
        CAST({_col(cols, 'message_content')} AS BLOB) AS body, CAST({_col(cols, 'compress_content')} AS BLOB) AS compressed,
        {_col(cols, 'status')} AS status, CAST({_col(cols, 'source')} AS BLOB) AS source, {sender} AS sender,
        CAST({_col(cols, 'packed_info_data')} AS BLOB) AS packed FROM "{table}" m WHERE 1"""
    args = []
    for op, value in ((">=", start), ("<=", end)):
        if value is not None:
            query += f" AND create_time {op} ?"
            args.append(int(value))
    order = "DESC" if reverse else "ASC"
    return db.execute(query + f" ORDER BY seq {order},stamp {order},tie {order} LIMIT ?", (*args, count))


class NativeWeChatReader:
    def __init__(self, data_dir, *, self_wxid="", media_dir="", allow_cache=False):
        self.data_dir = local_directory(data_dir, allow_cache=allow_cache)
        self._allow_cache = allow_cache
        self.media_dir = local_directory(media_dir) if media_dir else None
        self.self_wxid = str(self_wxid or "").strip()
        self._bound_account = None
        self._page_version = None

    def _paths(self):
        root = local_directory(self.data_dir, allow_cache=self._allow_cache)
        if self.media_dir:
            local_directory(self.media_dir)
        for folder in (root, root / "contact", root / "session", root / "message"):
            try:
                _plain(folder, directory=True)
            except FileNotFoundError:
                continue
            for path in sorted(folder.iterdir()):
                name = path.name.lower()
                if name in ("session.db", "contact.db") or MESSAGE.fullmatch(name):
                    yield path

    def _scan(self):
        files = {}
        latest = 0
        for path in self._paths():
            name = path.name.lower()
            info = _plain(path)
            with path.open("rb") as stream:
                valid = stream.read(16) == b"SQLite format 3\x00"
            if not valid or info.st_size < 100 or name in files:
                raise SnapshotError("db_not_decrypted")
            # Probe the immutable base schema only. No shared index creation
            # or copying unselected message shards for status/directory reads.
            with _open(path, base_only=True, allow_cache=self._allow_cache) as db:
                db.execute("PRAGMA schema_version").fetchone()
            wal = _wal(path)
            latest = max(latest, info.st_mtime, _plain(wal).st_mtime if wal else 0)
            files[name] = path
        if not files:
            raise SnapshotError("db_not_decrypted")
        return files, datetime.fromtimestamp(latest, timezone.utc).astimezone().isoformat(timespec="microseconds")

    def _identity(self, files):
        account = _account(self.data_dir, files.get("contact.db"), self.self_wxid, allow_cache=self._allow_cache)
        if self._bound_account is None:
            self._bound_account = account
        return account if account == self._bound_account else ""

    @staticmethod
    def _version(paths):
        return tuple((path, _signature(path), _signature(wal) if (wal := _wal(path)) else None)
                     for path in paths)

    def get_status(self, timeout=5):
        files, latest = self._scan()
        account = self._identity(files)
        return dict(hasData=True, dbCount=len(files), workbenchVersion=5,
                    workbenchCapabilities={"richMedia": True}, selfWxid=account,
                    wechatDbSrcPath=str(self.media_dir or ""), readerMode="native", snapshotMtime=latest)

    def is_alive(self, timeout=1.5):
        try:
            self.get_status(timeout)
            return True
        except (OSError, ValueError, sqlite3.Error, OverflowError):
            return False

    def refresh(self, timeout=180):
        files, latest = self._scan()
        return dict(success=True, dbCount=len(files), snapshotMtime=latest)

    def list_sessions(self, *, keyword="", limit=150, offset=0):
        files, _ = self._scan()
        if "session.db" not in files:
            raise SnapshotError("db_not_decrypted")
        limit, offset = min(500, max(0, int(limit))), max(0, int(offset))
        with _open(files["session.db"], allow_cache=self._allow_cache) as db:
            cols = _columns(db, "SessionTable")
            if "username" in cols:
                stamp = _col(cols, "last_timestamp")
                sort = _col(cols, "sort_timestamp", "last_timestamp")
                unread = _col(cols, "unread_count")
                hidden = _col(cols, "is_hidden", default="0")
                sql = f"""SELECT username,{stamp},{unread} FROM SessionTable
                         WHERE COALESCE({hidden},0)=0 AND trim(username)!='' ORDER BY {sort} DESC, username"""
            elif {"strusrname", "ntime"} <= _columns(db, "Session"):
                sql = "SELECT strUsrName,nTime,0 FROM Session WHERE trim(strUsrName)!='' ORDER BY nTime DESC,strUsrName"
            else:
                raise SnapshotError("db_not_decrypted")
            with closing(db.execute(sql + " LIMIT ? OFFSET ?", (-1 if keyword else limit, 0 if keyword else offset))) as rows:
                result = []
                while batch := rows.fetchmany(500):
                    names = _contacts(files.get("contact.db"), [_text(r[0]) for r in batch if _text(r[0])], allow_cache=self._allow_cache)
                    for user, stamp, unread in batch:
                        user = _text(user)
                        if not user:
                            continue
                        official = user.startswith("gh_")
                        contact = names.get(user, dict(nickname="", remark="", alias=""))
                        hidden = user in HIDDEN or (official and "appmessage" in user)
                        if keyword:
                            if hidden or keyword.casefold() not in " ".join([user, *contact.values()]).casefold():
                                continue
                            if offset:
                                offset -= 1
                                continue
                        if len(result) >= limit:
                            return result
                        parsed = _stamp(stamp)
                        result.append(dict(username=user, **contact, isHidden=hidden, unreadCount=unread or 0,
                                           accountType="official" if official else "system" if user in SYSTEM else "normal",
                                           lastTime=parsed.isoformat() if parsed else ""))
                return result

    @contextmanager
    def _message_page(self, offset, reverse):
        files, _ = self._scan()
        version = self._version(files.values())
        account = self._identity(files)
        if not account:
            raise SnapshotError("account_unknown")
        paths = sorted((path for name, path in files.items() if MESSAGE.fullmatch(name)), reverse=reverse)
        if not paths:
            raise SnapshotError("db_not_decrypted")
        if offset and self._page_version is not None and self._page_version != version:
            raise SnapshotError("snapshot_changed")
        yield paths, files.get("contact.db"), account
        # A shard can arrive even during a short final page with no subsequent offset.
        if self._version(self._paths()) != version:
            raise SnapshotError("snapshot_changed")
        self._page_version = version

    def get_messages(self, talker_id, *, keyword="", limit=100, offset=0, reverse=True,
                     start_time=None, end_time=None):
        if not talker_id or limit <= 0:
            return []
        offset = max(0, int(offset))
        result = []
        with self._message_page(offset, reverse) as (paths, contact, account), ExitStack() as stack:
            streams = []
            for path in paths:
                db = stack.enter_context(_open(path, allow_cache=self._allow_cache))
                cursor = _rows(db, talker_id, reverse, start_time, end_time, -1 if keyword else limit + offset)
                if cursor is not None:
                    # A partially consumed shard can otherwise keep the WAL copy open on Windows.
                    streams.append(stack.enter_context(closing(cursor)))
            for row in heapq.merge(*streams, key=lambda r: (int(r["seq"] or 0), int(r["stamp"] or 0), int(r["tie"] or 0)), reverse=reverse):
                if not keyword and offset:
                    offset -= 1
                    continue
                message = _message(row, talker_id, account)
                if keyword and keyword.casefold() not in message["content"].casefold():
                    continue
                if offset:
                    offset -= 1
                    continue
                result.append(message)
                if len(result) == limit:
                    break
            names = _contacts(contact, list({m["senderId"] for m in result if m["senderId"]}), allow_cache=self._allow_cache)
        for msg in result:
            contact = names.get(msg["senderId"], {})
            msg["sender"] = contact.get("remark") or contact.get("nickname") or msg["senderId"]
        if reverse:
            result.reverse()
        return result
