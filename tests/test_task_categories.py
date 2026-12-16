import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge import category_ai, task_categories
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI


class TaskCategoryTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.store = InboxStore(self.root / "inbox.db")
        self.s = self.store.service
        self.api = TaskAPI(self.store, local=True)

    def tearDown(self):
        self._temp.cleanup()

    def add(self, name, parent="", color="#2267ab"):
        with self.s.transaction() as db:
            return task_categories.save_category(db, None, 0, {"name": name, "parent_id": parent, "color": color})

    def task(self, title):
        task, _ = self.s.create(title=title, source_title="测试群", source_platform="wechat")
        return task

    def settings(self):
        return {"backend": "openai_compatible", "model": "fake-model", "base_url": "http://example.invalid/v1", "api_key": "test"}

    def test_two_level_crud_counts_and_constraints(self):
        root = self.add("课程学习")
        child = self.add("高等数学", root["category_id"])
        with self.s.transaction() as db:
            with self.assertRaisesRegex(ValueError, "最多支持两级"):
                task_categories.save_category(db, None, 0, {"name": "第三级", "parent_id": child["category_id"]})
            with self.assertRaisesRegex(ValueError, "同名分类"):
                task_categories.save_category(db, None, 0, {"name": "高等数学", "parent_id": root["category_id"]})
            with self.assertRaisesRegex(ValueError, "最多支持两级"):
                task_categories.save_category(db, None, 0, {"name": "高数", "parent_id": child["category_id"]})
            with self.assertRaises(ValueError):
                task_categories.save_category(db, child["category_id"], child["revision"] + 1, {"name": "改名"})
            with self.assertRaises(ValueError):
                task_categories.save_category(db, child["category_id"], child["revision"], {"name": "x", "color": "red"})
        task = self.task("高数作业")
        with self.s.transaction() as db:
            task = self.s.change(task.id, "edit", {"category_id": child["category_id"]}, db=db)
        with self.store._connect() as db:
            rows = task_categories.list_categories(db)
            by_id = {row["category_id"]: row for row in rows}
            self.assertEqual(by_id[root["category_id"]]["subtree_open_count"], 1)
            self.assertEqual(by_id[child["category_id"]]["open_count"], 1)
            self.assertEqual(by_id[child["category_id"]]["level"], 2)
            with self.assertRaisesRegex(ValueError, "仍有 1 个二级分类、0 项任务"):
                task_categories.delete_category(db, root["category_id"], root["revision"])
            with self.assertRaisesRegex(ValueError, "仍有 0 个二级分类、1 项任务"):
                task_categories.delete_category(db, child["category_id"], child["revision"])
        # Moving a child between roots is allowed; a root with children cannot become a child.
        other = self.add("科研竞赛")
        with self.s.transaction() as db:
            moved = task_categories.save_category(db, child["category_id"], child["revision"], {"parent_id": other["category_id"]})
            self.assertEqual(moved["parent_id"], other["category_id"])
            with self.assertRaisesRegex(ValueError, "还有二级分类"):
                task_categories.save_category(db, other["category_id"], other["revision"], {"parent_id": root["category_id"]})
        unused = self.add("待删除")
        with self.s.transaction() as db:
            self.assertEqual(task_categories.delete_category(db, unused["category_id"], unused["revision"]), {"deleted": unused["category_id"]})

    def test_human_assignment_lock_suggestion_and_undo(self):
        root = self.add("课程学习")
        child = self.add("高等数学", root["category_id"])
        task = self.task("高数作业")
        changed = self.s.change(task.id, "edit", {"category_id": child["category_id"]})
        self.assertEqual(changed.category_source, "human")
        self.assertEqual(changed.category_needs_review, 0)
        self.assertEqual(changed.category_confidence, 1.0)
        with self.assertRaisesRegex(ValueError, "分类不存在"):
            self.s.change(task.id, "edit", {"category_id": "missing"})
        with self.store._connect() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task.id,)).fetchone()
            self.assertEqual(dict(row)["category_id"], child["category_id"])
        # AI must not overwrite a human classification.
        other = self.add("软件工程", root["category_id"])
        result = category_ai.classify_pending(
            self.store, settings=self.settings(),
            chat_fn=lambda *args, **kwargs: {"assignments": [{"task_uuid": task.task_uuid, "category_id": other["category_id"], "confidence": 0.99}]},
        )
        self.assertEqual(result["processed"], 0)
        self.assertEqual(self.s.get(task.id).category_id, child["category_id"])
        # Low confidence stays a suggestion until a human confirms it.
        another = self.task("拿不准的任务")
        result = category_ai.classify_pending(
            self.store, settings=self.settings(),
            chat_fn=lambda *args, **kwargs: {"assignments": [{"task_uuid": another.task_uuid, "category_id": other["category_id"], "confidence": 0.42}]},
        )
        self.assertEqual((result["assigned"], result["review"]), (0, 1))
        current = self.s.get(another.id)
        self.assertEqual(current.category_id, "")
        self.assertEqual(current.category_suggestion_id, other["category_id"])
        self.assertEqual(current.category_needs_review, 1)
        adopted = self.api.request(
            "POST", "/api/v1/tasks/" + another.task_uuid + "/category-suggestion",
            {"expected_revision": current.revision}, key="adopt-existing-suggestion",
        )
        confirmed = self.s.get(another.id)
        self.assertEqual(adopted["task"]["category_id"], other["category_id"])
        self.assertEqual(confirmed.category_source, "human")
        self.assertEqual(confirmed.category_suggestion_id, "")
        self.assertEqual(confirmed.category_needs_review, 0)
        # Undo restores the pre-edit category state.
        undone = self.s.change(another.id, "undo")
        self.assertEqual(undone.category_id, "")
        self.assertEqual(undone.category_source, "")
        self.assertEqual(undone.category_needs_review, 1)

    def test_ai_high_confidence_assigns_and_ignores_invalid_or_human(self):
        root = self.add("课程学习")
        child = self.add("高等数学", root["category_id"])
        ai_task = self.task("高数作业")
        human_task = self.task("人工任务")
        done_task = self.task("已完成")
        self.s.change(human_task.id, "edit", {"category_id": child["category_id"]})
        self.s.change(done_task.id, "complete")
        calls = []

        def fake(settings, system, user, **kwargs):
            calls.append(user)
            return {"assignments": [
                {"task_uuid": ai_task.task_uuid, "category_id": child["category_id"], "confidence": 0.91},
                {"task_uuid": human_task.task_uuid, "category_id": root["category_id"], "confidence": 0.99},
                {"task_uuid": done_task.task_uuid, "category_id": child["category_id"], "confidence": 0.99},
                {"task_uuid": "no-such-task", "category_id": child["category_id"], "confidence": 0.99},
                {"task_uuid": ai_task.task_uuid, "category_id": "not-a-category", "confidence": 0.5},
            ]}

        result = category_ai.classify_pending(self.store, settings=self.settings(), chat_fn=fake)
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["assigned"], 1)
        assigned = self.s.get(ai_task.id)
        self.assertEqual(assigned.category_id, child["category_id"])
        self.assertEqual(assigned.category_source, "ai")
        self.assertAlmostEqual(assigned.category_confidence, 0.91)
        self.assertEqual(self.s.get(human_task.id).category_source, "human")
        self.assertEqual(self.s.get(human_task.id).category_id, child["category_id"])
        self.assertEqual(self.s.get(done_task.id).category_id, "")
        self.assertEqual(len(calls), 1)
        self.assertIn("高数作业", calls[0])
        self.assertNotIn("人工任务", calls[0])

    def test_rules_backend_is_a_quiet_noop(self):
        root = self.add("课程学习")
        task = self.task("高数作业")
        result = category_ai.classify_pending(self.store, settings={"backend": "rules", "model": "local-rules"})
        self.assertEqual(result["processed"], 0)
        self.assertIn("没有可调用的 AI 模型", result["message"])
        self.assertEqual(self.s.get(task.id).category_id, "")
        self.assertEqual(self.api.request("GET", "/api/v1/categories")["categories"][0]["name"], root["name"])

    def test_api_categories_tasks_and_remote_boundary(self):
        root = self.add("课程学习")
        child = self.add("高等数学", root["category_id"])
        task = self.task("高数作业")
        response = self.api.request(
            "PATCH", "/api/v1/tasks/" + task.task_uuid,
            {"expected_revision": task.revision, "category_id": child["category_id"]}, key="category-api-1",
        )
        self.assertEqual(response["task"]["category_name"], "高等数学")
        self.assertEqual(response["task"]["category_parent_name"], "课程学习")
        self.assertEqual(response["task"]["category_source"], "human")
        rows = self.api.request("GET", "/api/v1/tasks")["tasks"]
        row = next(item for item in rows if item["task_uuid"] == task.task_uuid)
        self.assertEqual(row["category_parent_name"], "课程学习")
        listed = self.api.request("GET", "/api/v1/categories")["categories"]
        self.assertEqual(listed[0]["name"], "课程学习")
        created = self.api.request(
            "POST", "/api/v1/categories",
            {"expected_revision": 0, "name": "科研竞赛", "color": "#7356ad"}, key="category-api-2",
        )
        self.assertEqual(created["category"]["name"], "科研竞赛")
        remote = TaskAPI(self.store, local=False)
        with self.assertRaises(PermissionError):
            remote.request("GET", "/api/v1/categories")
        with self.assertRaises(PermissionError):
            remote.request("POST", "/api/v1/categories/classify", {})
        self.assertNotIn("category_name", remote.request("GET", "/api/v1/tasks")["tasks"][0])

    def test_classify_endpoint_uses_worker_config(self):
        root = self.add("课程学习")
        child = self.add("高等数学", root["category_id"])
        task = self.task("高数作业")
        cfg = {"backend": "ollama", "model": "fake-model", "ollama_url": "http://127.0.0.1:11434"}
        payload = {"assignments": [{"task_uuid": task.task_uuid, "category_id": child["category_id"], "confidence": 0.9}]}
        with patch("bridge.auto_todo_worker.read_worker_config", return_value=cfg), patch(
            "bridge.category_ai.chat_json_completion", return_value=payload,
        ):
            result = self.api.request("POST", "/api/v1/categories/classify", {})
        self.assertEqual(result["assigned"], 1)
        self.assertEqual(self.s.get(task.id).category_source, "ai")
        self.assertEqual(self.s.get(task.id).category_id, child["category_id"])

    def test_v3_upgrade_adds_category_columns_and_backup(self):
        task = self.task("升级前任务")
        path = self.store.db_path
        with self.store._connect() as db:
            db.execute("DROP TABLE task_categories")
            for field in ("category_id", "category_source", "category_confidence", "category_suggestion_id",
                          "category_needs_review", "category_suggestion_parent", "category_suggestion_child"):
                db.execute("ALTER TABLE tasks DROP COLUMN " + field)
            db.execute("DELETE FROM migrations WHERE version>=4")
            db.execute("PRAGMA user_version=3")
        upgraded = InboxStore(path)
        with upgraded._connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            fields = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
            self.assertTrue({"category_id", "category_source", "category_confidence", "category_suggestion_id",
                             "category_needs_review", "category_suggestion_parent",
                             "category_suggestion_child"} <= fields)
            self.assertTrue(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_categories'").fetchone())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task_categories").fetchone()[0], 0)
        self.assertEqual(upgraded.service.get(task.id).title, "升级前任务")
        self.assertTrue(list((self.root / "backups").glob("inbox-v3-*.db")))

    def test_v4_upgrade_adds_ai_suggestion_columns_without_duplicates(self):
        task = self.task("升级前任务")
        path = self.store.db_path
        with self.store._connect() as db:
            for field in ("category_suggestion_parent", "category_suggestion_child"):
                db.execute("ALTER TABLE tasks DROP COLUMN " + field)
            db.execute("DELETE FROM migrations WHERE version=5")
            db.execute("PRAGMA user_version=4")
        upgraded = InboxStore(path)
        with upgraded._connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            fields = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
            self.assertTrue({"category_suggestion_parent", "category_suggestion_child"} <= fields)
        self.assertEqual(upgraded.service.get(task.id).title, "升级前任务")
        self.assertTrue(list((self.root / "backups").glob("inbox-v4-*.db")))

    def test_ai_proposes_and_adopts_new_category_even_with_empty_tree(self):
        task = self.task("信号与系统第三章作业")
        calls = []

        def fake(*args, **kwargs):
            calls.append(args)
            return {"assignments": [{
                "task_uuid": task.task_uuid,
                "category_id": "",
                "new_category": {"parent": "课程学习", "child": "信号与系统"},
                "confidence": 0.82,
            }]}

        result = category_ai.classify_pending(self.store, settings=self.settings(), chat_fn=fake)
        self.assertEqual((result["assigned"], result["review"], result["proposed"]), (0, 1, 1))
        self.assertIn("新分类建议", result["message"])
        current = self.s.get(task.id)
        self.assertEqual(current.category_id, "")
        self.assertEqual(current.category_suggestion_id, "")
        self.assertEqual(current.category_suggestion_parent, "课程学习")
        self.assertEqual(current.category_suggestion_child, "信号与系统")
        self.assertEqual(current.category_needs_review, 1)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task_categories").fetchone()[0], 0)
        # Background passes skip already-suggested tasks; manual retry re-evaluates them.
        quiet = category_ai.classify_pending(
            self.store, settings=self.settings(), chat_fn=lambda *a, **k: self.fail("unexpected AI call")
        )
        self.assertEqual(quiet["processed"], 0)
        retried = category_ai.classify_pending(self.store, settings=self.settings(), chat_fn=fake, retry=True)
        self.assertEqual(retried["processed"], 1)
        current = self.s.get(task.id)
        adopted = self.api.request(
            "POST", "/api/v1/tasks/" + task.task_uuid + "/category-suggestion",
            {"expected_revision": current.revision}, key="adopt-new-suggestion",
        )
        self.assertEqual(adopted["task"]["category_parent_name"], "课程学习")
        self.assertEqual(adopted["task"]["category_name"], "信号与系统")
        self.assertEqual(adopted["task"]["category_source"], "human")
        after = self.s.get(task.id)
        self.assertEqual(after.category_suggestion_parent, "")
        self.assertEqual(after.category_suggestion_child, "")
        self.assertEqual(after.category_needs_review, 0)
        categories = self.api.request("GET", "/api/v1/categories")["categories"]
        self.assertEqual([row["name"] for row in categories if not row["parent_id"]], ["课程学习"])
        child_id = after.category_id
        # A second identical proposal reuses the existing path when adopted.
        second = self.task("信号与系统实验报告")
        category_ai.classify_pending(
            self.store, settings=self.settings(),
            chat_fn=lambda *a, **k: {"assignments": [{
                "task_uuid": second.task_uuid, "category_id": "",
                "new_category": {"parent": "课程学习", "child": "信号与系统"},
                "confidence": 0.80,
            }]},
        )
        proposed = self.s.get(second.id)
        self.assertEqual(proposed.category_suggestion_parent, "课程学习")
        self.api.request(
            "POST", "/api/v1/tasks/" + second.task_uuid + "/category-suggestion",
            {"expected_revision": proposed.revision}, key="adopt-same-suggestion",
        )
        self.assertEqual(self.s.get(second.id).category_id, child_id)
        categories = self.api.request("GET", "/api/v1/categories")["categories"]
        self.assertEqual(len(categories), 2)

    def test_ai_prompt_includes_source_message_context(self):
        from types import SimpleNamespace

        task, _ = self.s.create(
            title="第三章实验报告", source_title="信号与系统群", source_platform="wechat",
            source_bundle_id="bundle-synthetic",
        )
        captured = []

        def fake(settings, system, user, **kwargs):
            captured.append(user)
            return {"assignments": []}

        bundle = SimpleNamespace(messages=[
            SimpleNamespace(sender="老师", content="请完成第三章实验并提交报告"),
        ])
        with patch.object(self.store, "get_bundle", return_value=bundle):
            category_ai.classify_pending(self.store, settings=self.settings(), chat_fn=fake)
        self.assertIn("请完成第三章实验并提交报告", captured[0])
        self.assertIn("信号与系统群", captured[0])


if __name__ == "__main__":
    unittest.main()
