"""舊終止收據保留job指標時，須沿原broker完成回件判讀。"""
from pathlib import Path
import hashlib
import json
import pytest
from scripts import agy_gemini_coordinator as c
from scripts import agy_content_publisher as p
from scripts import agy_gemini_outbox as broker
import test_agy_gemini_outbox as original_broker
from test_locale_matrix_snapshot import snapshot_repo


@pytest.mark.parametrize("shape,defect", [(s, d) for s in ("lane", "replacement")
    for d in (None, "foreign", "response", "missing", "current", "request_type")] + [("replacement", "decision")])
def test_original_terminal_and_broker_history_share_three_entries(snapshot_repo, tmp_path, shape, defect):
    repo, _ = snapshot_repo
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    rid = "original-terminal-broker-history"
    namespace = hashlib.sha256((rid if defect != "foreign" else "foreign-owner").encode()).hexdigest()[:24]
    root = queue / "lanes/new" if shape == "lane" else queue
    source = broker.build_external_request(namespace=namespace, role="writer", model="gemini-3.5-flash",
        prompt="公開歷史工作", response_schema=original_broker.SCHEMA)
    request = source
    correlation = "8ca37c8df03cbb06b4b65ac0912d485b"
    row = {"run_id": rid, "run_dir": str(tmp_path / "missing"), "status": "active", "correlation_id": correlation}
    if shape == "replacement":
        authority = hashlib.sha256(b"original authority").hexdigest()
        request = broker.build_external_replacement_request(source, authority_digest=authority)
        c.atomic_write_json(root / "archive" / (source["job_id"] + ".json"), source)
        c.atomic_write_json(root / "failed" / (source["job_id"] + ".json"),
            original_broker._failure_receipt(source, error_type="GeminiCliFailure", error_code="CLI_NONZERO"))
        decision = {"schema_version": 1, "status": "replacement_created", "action": "replace_failed_external_job",
            "run_id": rid, "lane": "new", "correlation_id": correlation, "namespace": namespace,
            "source_job_id": source["job_id"], "replacement_job_id": request["job_id"],
            "request_sha256": source["request_sha256"], "model": source["model"], "role": source["role"],
            "source_transport_attempt": 0, "authority_digest": authority,
            "replacement_lineage_id": request["replacement"]["lineage_id"], "request_file_sha256": "a" * 64,
            "created_at": "2026-08-25T12:05:00+08:00", "from": "archive+failed", "to": "outbox"}
        decision_path = broker.failed_external_replacement_decision_path(root, source["job_id"])
        c.atomic_write_json(decision_path, decision)
        row["failed_external_job_replacement"] = {key: decision[key] for key in (
            "source_job_id", "replacement_job_id", "request_sha256", "namespace", "lane", "correlation_id",
            "authority_digest", "replacement_lineage_id")}
        row["failed_external_job_replacement"]["decision"] = str(decision_path.relative_to(queue))
    row["last_job_id"] = request["job_id"]
    archive = root / "archive" / (request["job_id"] + ".json")
    inbox = root / "inbox" / (request["job_id"] + ".json")
    c.atomic_write_json(archive, request)
    reply = {"schema_version": 1, "job_id": request["job_id"], "request_sha256": request["request_sha256"],
        "model": request["model"], "completed_at": "2026-08-25T12:06:00+08:00", "result": {"ok": True}}
    c.atomic_write_json(inbox, reply)
    registry = c._state_path(rid, queue)
    c.atomic_write_json(registry, row)
    digest = c._canonical_json_file_sha256(row)
    fact = c.terminalize_dangling_active_run(queue, expected_run_id=rid,
        expected_run_dir=Path(row["run_dir"]), expected_registry_digest=digest,
        reason="UNRECOVERABLE_RUN_DIR_MISSING", execute=True)
    assert c.read_dangling_active_terminalization(queue, expected_run_id=rid,
        expected_run_dir=Path(row["run_dir"]), expected_registry_digest=digest,
        reason="UNRECOVERABLE_RUN_DIR_MISSING")["status"] == "already_terminalized"
    if defect == "response":
        reply["request_sha256"] = "f" * 64
        c.atomic_write_json(inbox, reply)
    elif defect == "missing": inbox.unlink()
    elif defect == "current": c.atomic_write_json(root / "outbox" / archive.name, request)
    elif defect == "request_type": c.atomic_write_json(archive, [])
    elif defect == "decision":
        decision["authority_digest"] = "f" * 64
        c.atomic_write_json(decision_path, decision)
    frozen = {file: file.read_bytes() for file in queue.rglob("*.json")}
    calls = [lambda: c._registered_article_ids_by_mode(queue, "create", locale="zh-TW"),
        lambda: p.locale_slot_owners(repo, queue, state_root, "TOPIC-FIRST", "zh-TW"),
        lambda: p.locale_daily_quota_usage(repo, queue, state_root, "2026-12-16", daily_total=60,
            enabled_locales=("zh-TW", "en", "ja", "ko"))]
    for call in calls:
        if defect is not None:
            with pytest.raises((ValueError, p.PublishBlocked)):
                call()
        else:
            result = call()
            if isinstance(result, dict): assert not result["eligible_run_ids"] and not result["owned_in_flight"]["zh-TW"]
            else: assert not result
    assert all(file.read_bytes() == raw for file, raw in frozen.items())
