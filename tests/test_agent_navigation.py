"""End-to-end navigation and recovery against disposable workbench tasks."""

import io
import json
import unittest
from http.client import HTTPConnection
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

import run
from bridge import __version__, agent_protocol, handoffs, personal, rsi_feedback
from bridge.task_api import TaskAPI
from bridge.task_service import Conflict
from bridge.workbench_cli import rpc, serve_mcp
from rsi.ui_probe import _serve
from tests import test_recent_queue


def call(name, **arguments):
    return {"method": "tools/call", "params": {"name": name, "arguments": arguments}}


class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_recent_queue.RecentQueue()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.service = self.store.service
        self.api = TaskAPI(self.store)

    def wire(self, *requests):
        lines = "".join(json.dumps(dict(req, id=i, jsonrpc="2.0")) + "\n" for i, req in enumerate(requests))
        with patch("sys.stdin", io.StringIO(lines)), patch("sys.stdout", io.StringIO()) as out:
            serve_mcp(self.store)
        replies = list(map(json.loads, out.getvalue().splitlines()))
        self.assertEqual([r["id"] for r in replies], list(range(len(requests))))
        return replies

    def tool(self, name, **args):
        return json.loads(rpc(self.api, call(name, **args))["content"][0]["text"])

    def read(self, **args):
        result = rpc(self.api, call("snapshot", **args))
        page = json.loads(result["content"][0]["text"])
        self.assertFalse(result.get("isError"), page)
        http = self.api.request("GET", "/api/v1/agent/snapshot?" + urlencode(dict(args, surface="mcp")))
        self.assertEqual(page, http)
        return page

    def test_walk_past_100_and_filter_before_limit(self):
        with self.service.transaction() as db:
            for i in range(121):
                self.service.create(db=db, title=f"fixture {i}", decision="candidate" if i < 2 else "accepted")
        first = self.read(limit=100)
        self.assertEqual(first["returned"], 100)
        self.assertTrue(first["next_cursor"])
        second = self.read(limit=100, cursor=first["next_cursor"])
        self.assertEqual(second["returned"], 21)
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(len({t["ref"] for t in first["items"] + second["items"]}), 121)
        reviews = self.read(ownership="human_review", limit=1)
        self.assertEqual(reviews["matched"], 2)
        self.assertEqual(reviews["ownership_summary"], first["ownership_summary"])
        last = self.read(ownership="human_review", limit=1, cursor=reviews["next_cursor"])
        self.assertIsNone(last["next_cursor"])
        self.assertEqual({p["items"][0]["title"] for p in (reviews, last)}, {"fixture 0", "fixture 1"})
        for page in (reviews, last):
            self.assertFalse(page["items"][0]["allowed_actions"])
        self.assertEqual(self.read(ownership="human_delivery")["items"], [])

    def test_discovery_and_errors_through_stdio(self):
        hello, listing, *errors = self.wire(
            {"method": "initialize"}, {"method": "tools/list"}, {"method": "missing"},
            call("unknown_CANARY"), call("context", task_id="@T999"), call("rsi_summary"),
            call("snapshot", ownership="CANARY"), call("propose_task", title="draft", CANARY=True, op_id="x"),
            call("tasks", surface="http_local"), call("context", task_id=None),
        )
        self.assertEqual(hello["result"]["serverInfo"]["version"], __version__)
        self.assertIn("snapshot", hello["result"]["instructions"])
        manifest = self.api.request("GET", "/api/v1/agent/manifest?surface=mcp")
        self.assertNotIn("rsi_summary", str(manifest))
        tools = {tool["name"]: tool for tool in listing["result"]["tools"]}
        self.assertEqual(tools["snapshot"]["inputSchema"]["properties"], manifest["snapshot_parameters"])
        for name, tool in tools.items():
            self.assertEqual(tool["annotations"]["readOnlyHint"], name not in ("propose_task", "snooze"))
        self.assertNotIn("CANARY", str(errors))
        self.assertEqual([e["error"]["code"] for e in errors],
                         [-32601, -32602, -32004, -32003, -32602, -32602, -32602, -32602])
        for e in errors:
            self.assertFalse(e["error"]["data"]["recovery"]["can_retry"])
        with patch("sys.stdin", io.StringIO('CANARY\n[]\n{"method":"notifications/initialized"}\n')), \
                patch("sys.stdout", io.StringIO()) as out:
            serve_mcp(self.store)
        self.assertEqual([json.loads(s)["error"]["code"] for s in out.getvalue().splitlines()], [-32700, -32600])
        self.assertNotIn("CANARY", out.getvalue())

    def test_compact_scope_and_invalid_filters(self):
        task, _ = self.service.create(title="长" * 160)
        self.service.create(title="other", decision="candidate")
        page = self.read(view="compact", group_key="undated", ownership="human")
        self.assertEqual((page["matched"], page["returned"], page["total_active"]), (1, 1, 2))
        row = page["items"][0]
        self.assertEqual(row["ref"], f"@T{task.id}")
        self.assertLessEqual(len(row["title"]), 80)
        self.assertNotIn("detail_preview", row)
        self.assertEqual(self.tool("context", task_id=row["ref"])["task"]["title"], task.title)
        for bad in (dict(ownership="done"), dict(ownership="admin"), dict(group_key="unknown"),
                    dict(cursor=True), dict(limit=False), dict(view=None), dict(cursor="1." + "f" * 300),
                    dict(view="compact&surface=http_local"), dict(ownership="done", group_key="today", include_done=1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.tool("snapshot", **bad)
        for query in ("owership=human", "ownership=human&ownership=done", "workbench=1&view=compact"):
            with self.assertRaises(ValueError):
                self.api.request("GET", "/api/v1/agent/snapshot?" + query)
        self.service.change(task.id, "complete")
        done = self.read(ownership="done", include_done=1)
        self.assertEqual(done["items"][0]["next_step"]["actor"], "none")

    def test_cursor_invalidated_by_scope_policy_handoff_or_edit(self):
        sid = self.fixture.source("fixture")
        a, _ = self.service.create(title="CANARY", source=("wechat", "test", "fixture@chatroom", "f", "1"))
        b, _ = self.service.create(title="B")
        first = self.read(limit=1)

        def stale(page, **extra):
            args = dict(limit=1, cursor=page["next_cursor"], **extra)
            result = self.tool("snapshot", **args)
            self.assertEqual((result["status"], result["error_code"]), (409, "stale_cursor"))
            self.assertNotIn("CANARY", str(result))
            self.assertEqual(result["recovery"]["next_tool"], "snapshot")
            with self.assertRaises(agent_protocol.SnapshotChanged):
                self.api.request("GET", "/api/v1/agent/snapshot?surface=mcp&" + urlencode(args))

        stale(first, view="compact")
        stale(first, ownership="human")
        stale(first, include_done=1)
        with self.service.transaction() as db:
            db.execute("UPDATE sources SET policy=? WHERE source_id=?", ('{"model":"local"}', sid))
        changed = self.read(limit=1)
        self.assertEqual(changed["version_seq"], first["version_seq"])
        stale(first)
        with self.service.transaction() as db:
            handoffs.prepare(self.service, db, b.id, b.revision, {"target": "folder"})
        waiting = self.read(limit=1)
        stale(changed)
        with self.service.transaction() as db:
            db.execute("UPDATE action_runs SET status='running'")
        running = self.read(limit=1)
        self.assertEqual(waiting["version_seq"], running["version_seq"])
        stale(waiting)
        self.service.change(a.id, "edit", {"title": "CANARY_EDIT"})
        stale(running)

    def test_http_context_and_cursor_conflict_over_loopback(self):
        self.fixture.source("private", model="local")
        task, _ = self.service.create(title="CANARY", source=("wechat", "test", "private@chatroom", "f", "1"))
        self.service.create(title="public")
        path = f"/api/v1/agent/tasks/@T{task.id}"

        def get(route, *, method="GET", payload=None, **headers):
            conn = HTTPConnection("127.0.0.1", urlsplit(origin).port, timeout=5)
            try:
                conn.request(method, route, json.dumps(payload) if payload else None, headers={
                    "Authorization": "Bearer " + token, "Content-Type": "application/json", **headers,
                })
                reply = conn.getresponse()
                return reply.status, json.loads(reply.read())
            finally:
                conn.close()

        with _serve(self.store, local=True) as (origin, token):
            self.assertEqual(get(path, Origin="null")[0], 403)
            self.assertEqual(get(path)[1]["task"]["title"], "CANARY")
            self.assertNotIn("CANARY", str(get(path + "?surface=mcp")))
        with _serve(self.store, local=False) as (origin, token):
            self.assertEqual(get(path + "?surface=http_local")[0], 403)
            self.assertNotIn("CANARY", str(get(path)))
            route = "/api/v1/agent/snapshot?limit=1"
            cursor = get(route)[1]["next_cursor"]
            self.service.create(title="changed")
            status, error = get(route + "&cursor=" + cursor)
            self.assertEqual((status, error["error_code"]), (409, "stale_cursor"))
            self.assertNotIn("CANARY", str(error))
            status, error = get(f"/api/v1/tasks/@T{task.id}", method="PATCH",
                                payload={"title": "new", "expected_revision": 999}, **{"Idempotency-Key": "old"})
            self.assertEqual((status, error["error_code"]), (409, "revision_conflict"))
            self.assertNotIn("CANARY", str(error))
            route = "/api/v1/agent/proposals"
            for title, expected in (("first", 200), ("different", 409)):
                status, result = get(route, method="POST", payload={"title": title, "expected_revision": 0},
                                     **{"Idempotency-Key": "same-key"})
                self.assertEqual(status, expected)
            self.assertEqual(result["error_code"], "idempotency_conflict")
            self.assertFalse(result["recovery"]["can_retry"])

    def test_context_matches_snapshot_and_actions_follow_human_takeover(self):
        task, _ = self.service.create(title="work")
        ref = f"@T{task.id}"
        ctx = self.tool("context", task_id=ref)
        path = "/api/v1/agent/tasks/" + ref
        self.assertEqual(self.api.request("GET", path + "?surface=mcp"), ctx)
        with self.assertRaises(PermissionError):
            self.api.request("GET", path + "?surface=http_local")
        snap = self.read()
        self.assertEqual(ctx["version_seq"], snap["version_seq"])
        for k, value in snap["items"][0].items():
            self.assertEqual(value, ctx["task"][k], k)
        self.assertEqual(ctx["task"], self.tool("tasks")["tasks"][0])
        route = "/api/v1/tasks/" + ref
        self.assertEqual(self.api.request("GET", route)["task"]["id"], task.id)
        edited = self.api.request("PATCH", route, {"title": "updated", "expected_revision": task.revision}, "edit")
        self.api.request("POST", route + "/actions",
                         {"action": "complete", "expected_revision": edited["task"]["revision"]}, "complete")
        err = self.tool("snooze", task_id=ref, expected_revision=task.revision, op_id="old")
        self.assertEqual(err["conflict_kind"], "revision_conflict")
        self.assertFalse(err["recovery"]["can_retry"])
        self.assertEqual(err["current"]["allowed_actions"], [])
        self.assertEqual(err["current"]["next_step"]["action"], "stop")
        for suffix in ("@T0", "@T-1", "@T１"):
            with self.assertRaises(ValueError):
                self.api.request("GET", "/api/v1/tasks/" + suffix)

    def test_replay_conflicts_never_suggest_repeating_a_write(self):
        task, _ = self.service.create(title="work")
        for name, args, changed in (
            ("propose_task", dict(title="draft", op_id="proposal"), dict(title="other")),
            ("snooze", dict(task_id=task.id, expected_revision=1, op_id="snooze"), dict(expected_revision=2)),
        ):
            first = self.tool(name, **args)
            self.assertEqual(first, self.tool(name, **args))
            err = self.tool(name, **dict(args, **changed))
            self.assertEqual((err["conflict_kind"], err["current"]), ("idempotency_conflict", None))
            self.assertFalse(err["recovery"]["can_retry"])
        self.assertEqual(self.service.get(task.id).revision, task.revision + 1)
        self.assertEqual(self.read()["total_active"], 2)

    def test_link_then_split_inherits_privacy_across_all_reads_and_handoff(self):
        self.fixture.source("private", model="local")
        a, _ = self.service.create(title="CANARY_A", source=("wechat", "test", "private@chatroom", "f", "1"))
        b, _ = self.service.create(title="CANARY_B")
        self.service.change(a.id, "link", dict(other=b.id, other_revision=b.revision))
        self.service.change(b.id, "split", dict(title="CANARY_C", deadline="CANARY_DUE"))
        c = next(t for t in self.store.list_tasks() if t.title == "CANARY_C")
        with self.store._connect() as db:
            self.assertTrue(rsi_feedback.task_source_is_local_only(db, c.task_uuid))
        local = TaskAPI(self.store, local=True)
        self.assertTrue(local.request("GET", f"/api/v1/tasks/@T{c.id}/handoffs")["local_only"])
        self.assertEqual(self.read()["ownership_summary"]["local_only_redacted"], 3)
        self.assertNotIn("CANARY", str(self.tool("tasks")))
        self.assertNotIn("CANARY", str(self.api.request("GET", "/api/v1/tasks")))
        for task in (a, b, c):
            ref = f"@T{task.id}"
            ctx = self.tool("context", task_id=ref)
            self.assertTrue(ctx["task"]["local_only"])
            self.assertNotIn("handoff", ctx["task"]["human_actions"])
            for result in (ctx, self.api.request("GET", "/api/v1/tasks/" + ref),
                           self.api.request("GET", "/api/v1/agent/tasks/" + ref),
                           self.tool("snooze", task_id=ref, expected_revision=999, op_id="stale")):
                self.assertNotIn("CANARY", str(result))
        with self.assertRaises(Conflict) as stale:
            self.api.request("PATCH", f"/api/v1/tasks/@T{c.id}", {"title": "x", "expected_revision": 999}, "edit")
        self.assertNotIn("CANARY", str(stale.exception.current))
        with self.assertRaises(PermissionError), self.service.transaction() as db:
            handoffs.prepare(self.service, db, c.id, c.revision, {"target": "codex_desktop"})
        with patch("bridge.workbench_cli.InboxStore", return_value=self.store), patch("sys.stdout", io.StringIO()) as buf:
            rc = run.main(["--task-api", "PATCH", f"/api/v1/tasks/@T{c.id}", "--op-id", "cli-stale",
                           "--body", '{"expected_revision":999,"title":"x"}'])
            self.assertEqual(rc, 2)
            self.assertNotIn("CANARY", buf.getvalue())

    def test_exam_review_inherits_privacy_and_cannot_be_handed_off(self):
        self.fixture.source("exam", model="local")
        exam, _ = self.service.create(kind="exam", title="CANARY_EXAM",
                                      source=("wechat", "test", "exam@chatroom", "f", "1"))
        with self.service.transaction() as db:
            personal.change(self.service, db, exam, "exam-review", {})
            ref = db.execute("SELECT review FROM exam_reviews WHERE exam=?", (exam.task_uuid,)).fetchone()[0]
            task = self.service.get(ref, db)
        self.assertIn("CANARY_EXAM", task.title)
        for payload in (self.read(), self.tool("context", task_id=ref), self.api.request("GET", "/api/v1/tasks")):
            self.assertNotIn("CANARY", str(payload))
        with self.assertRaises(PermissionError), self.service.transaction() as db:
            handoffs.prepare(self.service, db, ref, task.revision, {"target": "codex_desktop"})

    def test_inherited_handoff_restrictions_and_malformed_policies(self):
        sid = self.fixture.source("guarded", attachments=False)
        a, _ = self.service.create(title="root", source=("wechat", "test", "guarded@chatroom", "f", "1"))
        b, _ = self.service.create(title="linked")
        self.service.change(a.id, "link", dict(other=b.id, other_revision=b.revision))
        self.service.change(b.id, "split", {"title": "child"})
        child = next(t for t in self.store.list_tasks() if t.title == "child")
        local = TaskAPI(self.store, local=True)
        route = f"/api/v1/tasks/@T{child.id}"
        self.assertFalse(local.request("GET", route + "/handoffs")["allow_files"])
        self.assertFalse(self.tool("context", task_id=child.id)["task"]["local_only"])
        for raw in ('{"collection":"paused"}', '[]', '{', '{"model":"unknown"}'):
            with self.service.transaction() as db:
                db.execute("UPDATE sources SET policy=? WHERE source_id=?", (raw, sid))
            self.assertTrue(local.request("GET", route + "/handoffs")["unavailable"])
            self.assertEqual(local.request("GET", route + "/context"), {"context": []})
            with self.assertRaises(PermissionError), self.service.transaction() as db:
                handoffs.prepare(self.service, db, child.id, child.revision, {"target": "folder"})

    def test_explicit_context_rechecks_policy_before_reading_message(self):
        self.fixture.stage(self.fixture.sid, self.fixture.msg(1, "source"), self.fixture.msg(2, "context"))
        task, _ = self.service.create(title="check selection")
        with self.service.transaction() as db:
            source, selected = [row[0] for row in db.execute("SELECT event_id FROM source_events ORDER BY rowid")]
            db.execute("INSERT INTO evidence VALUES (?,?,?)", (task.task_uuid, source, "fixture"))
        body = {"target": "folder", "context": [selected]}
        local = TaskAPI(self.store, local=True)
        route = f"/api/v1/tasks/@T{task.id}/context"
        self.assertEqual([item["event_id"] for item in local.request("GET", route)["context"]], [selected])
        with self.service.transaction() as db:
            self.assertEqual(handoffs.prepare(self.service, db, task.id, task.revision, body)["status"], "waiting")
        for policy in ("{", "[]", '{"retain_days":0}', '{"model":"local"}'):
            with self.service.transaction() as db:
                db.execute("UPDATE sources SET policy=? WHERE source_id=?", (policy, self.fixture.sid))
            self.assertEqual(local.request("GET", route)["context"], [])
            with self.assertRaises(PermissionError), self.service.transaction() as db:
                handoffs.prepare(self.service, db, task.id, task.revision, body)

    def test_cli_exit_codes(self):
        task, _ = self.service.create(title="cli")
        ref = f"@T{task.id}"
        for expected, code, args in (
            (0, None, ["GET", f"/api/v1/agent/tasks/{ref}?surface=mcp"]),
            (1, "invalid_json", ["POST", "/api/v1/agent/proposals", "--body", "CANARY"]),
            (2, "revision_conflict", ["PATCH", f"/api/v1/tasks/{ref}", "--op-id", "stale",
                                      "--body", '{"expected_revision":999,"title":"x"}']),
        ):
            with patch("bridge.workbench_cli.InboxStore", return_value=self.store), patch("sys.stdout", io.StringIO()) as buf:
                self.assertEqual(run.main(["--task-api", *args]), expected)
                payload = json.loads(buf.getvalue())
            self.assertEqual(payload.get("error_code"), code)
            self.assertNotIn("CANARY", str(payload))
