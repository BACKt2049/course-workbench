"""Synthetic patrol queue checks. No live WeChat reader or model is used."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge import extraction, hourly_todo_runner as runner, ingestion, providers
from bridge.storage import InboxStore


class PatrolQueueCounts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.status = {"selfWxid": "fixture"}
        self.account = providers.wechat_account(self.status)
        with self.store.service.transaction() as db:
            for account in (self.account, "other"):
                providers.configure(db, "wechat", {"account_key": account, "mode": "selected"}, 0)
            for name in ("active", "local", "paused", "unselected", "held", "other", "exhausted"):
                account = "other" if name == "other" else self.account
                sid = ingestion.register(db, "wechat", account, name, name)
                if name != "unselected":
                    db.execute("INSERT INTO selection VALUES(?,0,'private')", (sid,))
                ingestion.stage(db, sid, [dict(text=name, time="2026-12-20 11:01", seq=1)])
                if name == "active":
                    self.active = sid
                    db.execute("UPDATE source_events SET state='failed' WHERE source_id=?", (sid,))
                    ingestion.stage(db, sid, [dict(text="fresh", time="2026-12-20 11:02", seq=2)])
                elif name == "local":
                    ingestion.configure(db, sid, {"model": "local"}, 1)
                elif name == "paused":
                    ingestion.configure(db, sid, {"collection": "paused"}, 1)
                elif name == "held":
                    ingestion.hold(db, sid)
                elif name == "exhausted":
                    db.execute("UPDATE source_events SET state='failed',batch_id='old' WHERE source_id=?", (sid,))
                    db.execute(
                        """INSERT INTO extraction_runs(batch_id,source_id,input_hash,model,settings,state,
                           attempts,updated_at) VALUES('old',?,'','','{}','failed',?,'')""",
                        (sid, extraction.MAX_BATCH_ATTEMPTS),
                    )

    def pull(self, internal):
        report = {"account_key": self.account, "saved": 1}
        with patch.object(runner, "ensure_data_dirs"), patch.object(runner, "open_wechat_reader") as reader, \
                patch.object(ingestion, "fetch", return_value=(report, {"cursor": 1})):
            reader.return_value.get_status.return_value = self.status
            return runner.pull_new_messages_for_review(
                store=self.store, config=object(), do_refresh=False, internal_queue=internal,
                watermarks_path=self.root / "watermarks.json", pending_path=self.root / "pending.json",
            )

    def test_patrol_only_counts_authorized_work_without_loading_messages_or_tasks(self):
        with patch.object(ingestion, "queued", side_effect=AssertionError("loaded messages")), \
                patch.object(extraction, "model_tasks", side_effect=AssertionError("loaded tasks")):
            result = self.pull(True)
        self.assertEqual((result["sessions_with_new"], result["total_new_messages"]), (2, 3))
        self.assertEqual(result["saved"], 1)
        self.assertEqual(result["new_conversations"], [])
        self.assertEqual(result["existing_tasks"], [])
        self.assertEqual(json.loads((self.root / "pending.json").read_text()), {"cursor": 1})
        with self.store._connect() as db:
            state = db.execute("SELECT state FROM source_events WHERE batch_id='old'").fetchone()[0]
        self.assertEqual(state, "dead_letter")
        with patch.object(ingestion, "queued", wraps=ingestion.queued) as load:
            processed = extraction.run_queue(self.store, result, {"backend": "rules", "model": ""}, None, None)
        load.assert_called_once()
        self.assertEqual(processed["llm_errors"], [])
        self.assertEqual(processed["successful_sources"], 2)
        self.assertEqual(ingestion.queued_counts(self.store, account=self.account), (0, 0))

    def test_external_review_still_gets_payload_and_only_retries_have_internal_flag(self):
        task = dict(id=1, title="test", owner="", status="open", priority="normal", deadline="",
                    source_bundle_id="", source_title="", detail="x" * 200)
        with patch.object(extraction, "model_tasks", return_value=[task]) as model_tasks:
            result = self.pull(False)
        model_tasks.assert_called_once()
        self.assertEqual(model_tasks.call_args.args[1], self.active)
        self.assertEqual(result["existing_tasks"], [dict(task, detail="x" * 160)])
        self.assertEqual((result["sessions_with_new"], result["total_new_messages"]), (1, 2))
        messages = result["new_conversations"][0]["messages"]
        self.assertEqual([m["text"] for m in messages], ["active", "fresh"])
        self.assertFalse(any("_retry_failed" in m for m in messages))
        sessions = ingestion.queued(self.store, account=self.account, include_retry_state=True)
        messages = next(s["messages"] for s in sessions if s["source_id"] == self.active)
        self.assertIs(messages[0]["_retry_failed"], True)
        self.assertNotIn("_retry_failed", messages[1])
