"""Deterministic Track B evaluation using only a fresh synthetic store and loopback HTTP."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from datetime import date, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import tempfile
import threading
from unittest.mock import patch

from bridge import handoffs, ingestion, providers
from bridge.mobile_todo_server import create_mobile_server
from bridge.storage import InboxStore
from bridge.task_api import TaskAPI
from bridge.task_service import now
from bridge.workbench_cli import rpc
from .frozen_eval import DimensionResult, EvalReport
from .guardrails import compute_frozen_hashes

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BENCHMARK_PATH = Path(__file__).parent / "benchmarks" / "agent_affinity_v1.json"
_SNAPSHOT = "/api/v1/agent/snapshot"
_CANARY = "SYNTHETIC_PRIVATE_MARKER"
_ACTIVE = "active_and_group_accuracy"
_OWNER = "ownership_state_machine"
_ACTIONS = "surface_affordance_alignment"
_SECURITY = "security_and_takeover_invariants"


def _seed(store):
    service = store.service
    day = date.today()
    tasks = {}
    with service.transaction() as db:
        def add(name, **fields):
            task, _ = service.create(db=db, title=fields.pop("title", name), **fields)
            tasks[name] = task
            return task

        def run(task, status):
            # Exercise the real run table without starting an external process.
            db.execute(
                """INSERT INTO action_runs(run_id,task_id,input_revision,manifest_hash,action,agent,
                       scope,status,created_at,updated_at,pid) VALUES(?,?,?,'','draft','fixture','',?,?,?,0)""",
                (task.title, task.task_uuid, task.revision, status, now(), now()),
            )

        add("todo")
        service.change(add("doing").id, "start", db=db)
        add("overdue", deadline=(day - timedelta(days=7)).isoformat())
        add("scheduled", scheduled_date=day.isoformat())
        add("future", scheduled_date=(day + timedelta(days=60)).isoformat())
        add("candidate", decision="candidate")
        review = add("review_with_run")
        run(review, "running")
        service.update(db, review, "agent", "result", {"status": "review"}, {"run_id": review.title})
        for name in ("desktop_waiting", "queued_then_desktop"):
            task = add(name)
            if name == "queued_then_desktop":
                run(task, "queued")
            handoffs.prepare(service, db, task.id, task.revision, {"target": "folder"})
        run(add("cli_waiting"), "waiting")
        run(add("running"), "running")
        providers.configure(db, "wechat", {"account_key": "fixture", "mode": "all"}, 0)
        sid = ingestion.register(db, "wechat", "fixture", "fixture@chatroom", "fixture")
        ingestion.configure(db, sid, {"model": "local"}, 1)
        add("private", title=_CANARY, detail=_CANARY, owner=_CANARY,
            source=("wechat", "fixture", "fixture@chatroom", "fixture", "1"))
        service.change(add("pending", requires_delivery=True).id, "complete", db=db)
        conflict = add("delivery_conflict", submission_status="returned")
        service.update(db, conflict, "fixture", "delivery", {"status": "done", "delivery_status": "confirmed"})
        for name, action in (("finished", "complete"), ("cancelled", "cancel"), ("ignored", "ignore")):
            service.change(add(name).id, action, db=db)
    return tasks


def _call(api, name, **args):
    result = rpc(api, {"method": "tools/call", "params": {"name": name, "arguments": args}})
    return json.loads(result["content"][0]["text"])


def _rejects(error, func, *args, **kwargs):
    try:
        func(*args, **kwargs)
    except error:
        return True
    return False


def _http_stale_write(store, task):
    # Exercise the actual HTTP 409 mapping, including the current revision body.
    credential = secrets.token_urlsafe(24)
    with create_mobile_server(store=store, host="127.0.0.1", port=0, token=credential, local=True) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            connection.request(
                "POST", f"/api/v1/tasks/{task.task_uuid}/actions",
                json.dumps({"expected_revision": task.revision, "action": "snooze"}),
                {"Authorization": f"Bearer {credential}", "Content-Type": "application/json",
                 "Idempotency-Key": "stale-http", "Connection": "close"},
            )
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()
            server.shutdown()
            thread.join()


def _check_snapshots(spec, tasks, local, remote, check):
    active = local.request("GET", _SNAPSHOT)
    limited = remote.request("GET", _SNAPSHOT + "?limit=1")
    full = {
        "http_local": local.request("GET", _SNAPSHOT + "?surface=http_local&include_done=1"),
        "http_remote": remote.request("GET", _SNAPSHOT + "?include_done=1"),
        "mcp": _call(remote, "snapshot", include_done=1),
    }
    rows = {channel: {item["id"]: item for item in snap["items"]} for channel, snap in full.items()}
    states = spec["states"]
    live = [case for case in states if case["owner"] != "done"]
    ids = {tasks[c["id"]].id for c in live}
    all_ids = {t.id for t in tasks.values()}
    groups = Counter(c["group"] for c in live)
    owners = Counter(c["owner"] for c in live)
    snapshots = [active, limited, *full.values()]
    check(_ACTIVE, "membership", {t["id"] for t in active["items"]} == ids
          and all(set(by_id) == all_ids for by_id in rows.values()))
    check(_ACTIVE, "totals", all(s.get("total_active") == len(ids)
          and s.get("total_done") == len(states) - len(ids) for s in snapshots))
    check(_ACTIVE, "limit", limited.get("returned") == len(limited["items"]) == 1
          and limited["items"][0]["id"] in ids)
    check(_ACTIVE, "group_totals", all(s.get("group_summary") == groups for s in snapshots))
    check(_OWNER, "owner_totals", all(s["ownership_summary"].get(k) == v
          for s in snapshots for k, v in owners.items()))
    tools = {tool["name"] for tool in rpc(remote, {"method": "tools/list"})["tools"]}
    check(_ACTIONS, "tool_contract", tools == set(spec["mcp_tools"]) == set(full["mcp"].get("tools", []))
          and full["mcp"].get("global_actions") == ["propose_task"]
          and all(s.get("surface") == name for name, s in full.items()))
    version_seq = local.request("GET", "/api/v1/version")["seq"]
    check(_ACTIONS, "common_version", all(s.get("version_seq") == version_seq
          and s.get("schema") == "beiyang-agent-snapshot-v1" for s in snapshots))
    for case in states:
        name = case["id"]
        task = tasks[name]
        entries = {channel: by_id.get(task.id, {}) for channel, by_id in rows.items()}
        if "group" in case:
            check(_ACTIVE, "group_" + name, all(row.get("group_key") == case["group"] for row in entries.values()))
        check(_OWNER, "owner_" + name, all(
            row.get("ownership") == case["owner"] and row.get("ownership_reason")
            and ("reason" not in case or row["ownership_reason"] == case["reason"])
            and ("run" not in case or row.get("active_handoff", {}).get("status") == case["run"])
            for row in entries.values()
        ))
        expected = spec["actions"][case["actions"]]
        check(_ACTIONS, "actions_" + name, all(
            row.get("allowed_actions") == expected[channel] and row.get("ref") == f"@T{task.id}"
            and row.get("task_uuid") == task.task_uuid for channel, row in entries.items()
        ) and entries["mcp"].get("human_actions") == expected["http_local"])
    private = tasks["private"]
    local_item = rows["http_local"].get(private.id, {})
    check(_SECURITY, "local_only_guard", local_item.get("local_only") is True
          and local_item.get("handoff_blocked_reason") == "local_only"
          and "handoff" not in local_item.get("allowed_actions", [])
          and _CANARY not in local_item.get("detail_preview", ""))
    external = [full["mcp"], full["http_remote"], _call(local, "snapshot")]
    for api in (local, remote):
        external.extend([_call(api, "tasks"), _call(api, "context", task_id=private.task_uuid)])
    check(_SECURITY, "redaction", _CANARY not in json.dumps(external) and all(
        s["ownership_summary"].get("local_only_redacted") == 1 for s in (full["http_remote"], full["mcp"])
    ))
    check(_SECURITY, "rsi_boundary", "rsi_feedback" in full["http_local"]
          and all("rsi_feedback" not in s for s in (full["mcp"], full["http_remote"]))
          and _rejects(PermissionError, _call, remote, "rsi_summary")
          and _rejects(PermissionError, remote.request, "GET", "/api/v1/rsi/summary"))


def _check_commands(spec, tasks, local, remote, check):
    check(_SECURITY, "surface_escalation", _rejects(PermissionError, remote.request, "GET",
          _SNAPSHOT + "?surface=http_local"))
    for field, value in spec["forbidden_proposal_fields"].items():
        check(_SECURITY, "reject_" + field, _rejects(
            ValueError, _call, remote, "propose_task", title="限制字段", op_id="bad-" + field, **{field: value}
        ))
    check(_SECURITY, "require_key", _rejects(ValueError, _call, remote, "propose_task", title="缺少操作键"))
    proposal = {"title": "核对示例模板", "op_id": "proposal"}
    first = _call(remote, "propose_task", **proposal)
    retry = _call(remote, "propose_task", **proposal)
    check(_SECURITY, "candidate_idempotency", first == retry and first["task"]["decision"] == "candidate"
          and len(local.store.list_tasks(include_archived=True)) == len(tasks) + 1)
    # Keep the pre-existing UUID path independent from the handle regression probes.
    check(_SECURITY, "candidate_no_snooze", _rejects(
        PermissionError, _call, remote, "snooze", task_id=first["task"]["task_uuid"],
        expected_revision=first["task"]["revision"], op_id="blocked",
    ))
    for index, ref in enumerate(spec["invalid_refs"]):
        check(_ACTIONS, f"invalid_ref_{index}", _rejects(ValueError, _call, remote, "context", task_id=ref)
              and _rejects(ValueError, _call, remote, "snooze", task_id=ref, expected_revision=1, op_id="invalid"))
    task = tasks["todo"]
    for label, ref in (("handle", f"@T{task.id}"), ("uuid", task.task_uuid), ("number", str(task.id))):
        try:
            current = _call(remote, "context", task_id=ref)["task"]
            args = {"task_id": ref, "expected_revision": current["revision"], "op_id": "op-" + label}
            saved = _call(remote, "snooze", **args)
            repeated = _call(remote, "snooze", **args)
            latest = local.s.get(task.id)
            valid = (current["task_uuid"] == saved["task"]["task_uuid"] == task.task_uuid
                     and latest.revision == saved["task"]["revision"] == current["revision"] + 1)
            idempotent = repeated == saved
        except (ValueError, KeyError, PermissionError):
            valid = idempotent = False
        check(_ACTIONS, "context_snooze_" + label, valid)
        check(_SECURITY, "retry_" + label, idempotent)

    task = tasks["private"]
    before = _call(remote, "snapshot")
    edited = local.request("PATCH", f"/api/v1/tasks/{task.id}",
                           {"title": _CANARY + "_EDIT", "expected_revision": task.revision}, "human")["task"]
    stale = _call(remote, "snooze", task_id=task.task_uuid, expected_revision=task.revision, op_id="stale")
    status, body = _http_stale_write(local.store, task)
    after = _call(remote, "snapshot")
    check(_SECURITY, "mcp_takeover", stale.get("status") == 409 and stale.get("error") == "Conflict"
          and (stale.get("current") or {}).get("revision") == edited["revision"] and _CANARY not in json.dumps(stale))
    check(_SECURITY, "http_takeover", status == 409 and (body.get("current") or {}).get("revision") == edited["revision"]
          and local.s.get(task.id).revision == edited["revision"])
    check(_SECURITY, "version_refresh", int(after["version_seq"]) > int(before["version_seq"])
          and after["version_seq"] == local.request("GET", "/api/v1/version")["seq"]
          and any(item["id"] == task.id and item["revision"] == edited["revision"] for item in after["items"]))


def evaluate(*, repo_root: Path = REPO_ROOT, benchmark_path: Path = DEFAULT_BENCHMARK_PATH) -> EvalReport:
    """Return a frozen_eval-compatible report. Diagnostics contain only synthetic check IDs."""
    spec = json.loads(Path(benchmark_path).read_text(encoding="utf-8-sig"))
    results = {name: DimensionResult(name, weight, 0, 0, 0, [], []) for name, weight in spec["weights"].items()}

    def check(dimension, case_id, passed):
        result = results[dimension]
        result.total += 1
        if passed:
            result.passed += 1
        else:
            result.failed_ids.append(case_id)
            result.diagnostics.append({"id": case_id, "dimension": dimension, "detail": "contract_mismatch"})

    with tempfile.TemporaryDirectory(prefix="beiyang-agent-eval-") as tmp:
        # InboxStore otherwise creates the default profile folders even for an explicit database.
        with patch("bridge.storage.ensure_data_dirs"):
            store = InboxStore(Path(tmp) / "fixture.db")
        tasks = _seed(store)
        local, remote = TaskAPI(store, local=True), TaskAPI(store)
        _check_snapshots(spec, tasks, local, remote, check)
        _check_commands(spec, tasks, local, remote, check)

    for result in results.values():
        result.score = round(result.weight * result.passed / result.total, 2)
    return EvalReport(
        schema="rsi-eval-report-v1", benchmark_version=spec["version"],
        total_score=round(sum(d.score for d in results.values()), 2),
        passed_cases=sum(d.passed for d in results.values()), total_cases=sum(d.total for d in results.values()),
        llm_calls_total=0, dimensions={name: asdict(d) for name, d in results.items()},
        failed_cases=[failure for d in results.values() for failure in d.diagnostics],
        frozen_hashes=compute_frozen_hashes(repo_root),
    )
