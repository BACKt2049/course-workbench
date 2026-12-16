"""One-time pairing codes and revocable mobile sessions. Persist only hashes."""

import secrets
import time
import hashlib
from .task_service import uid, now


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def issue(db, kind):
    code = secrets.token_urlsafe(9 if kind == "pair" else 32)
    seconds = 300 if kind == "pair" else 30 * 86400
    db.execute("DELETE FROM devices WHERE expires<=?", (int(time.time()),))
    db.execute(
        "INSERT INTO devices VALUES(?,?,?,?,?)",
        (uid(), fingerprint(code), int(time.time()) + seconds, kind, now()),
    )
    return code


def authenticate(service, token, master):
    with service.transaction() as db:
        if not master:
            consumed = db.execute(
                "DELETE FROM devices WHERE token_hash=? AND kind='pair' AND expires>?",
                (fingerprint(token), int(time.time())),
            )
            if not consumed.rowcount:
                return None
        return issue(db, "session")


def valid(store, token):
    with store._connect() as db:
        return bool(
            db.execute(
                "SELECT 1 FROM devices WHERE kind='session' AND token_hash=? AND expires>?",
                (fingerprint(token), int(time.time())),
            ).fetchone()
        )
