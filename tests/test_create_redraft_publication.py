"""新稿發布須具新 namespace 的雙角色回件，舊批准不得混入。"""
from datetime import timedelta
import hashlib
import json
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_gemini_outbox as outbox
from scripts import agy_seo_copy_pipeline as pipeline
from tests.test_agy_create_redraft import case, read, seed, write
from tests.test_agy_content_publisher import make_publishable_article
from tests.test_agy_seo_copy_pipeline import make_external_create_article


def digest(value):
    return hashlib.sha256(pipeline.compact_json_bytes(value)).hexdigest()


@pytest.fixture
def completed(case):
    result = seed(case)
    run_id = result["created_run_ids"][0]
    run = case["runs"] / run_id
    brief = read(run / "brief.json")
    article = make_publishable_article("ASTRO-TEST")
    article["primaryKeyword"] = brief["articles"][0]["target"]["primaryKeyword"]
    external_writer = {"articles": [make_external_create_article(article)]}
    candidate = pipeline.hydrate_candidate(brief, external_writer, enforce_policy=False)
    article = candidate["articles"][0]
    review = {"schema_version": 1, "run_id": run_id, "articles": [{
        "article_id": article["id"], "candidate_sha256": pipeline.article_sha256(article),
        "verdict": "APPROVE", "hard_failure": False, "findings": [],
    }]}
    external_review = {"articles": [{"slot": "article-01", "verdict": "APPROVE", "hard_failure": False, "findings": []}]}
    attempt = run / "attempts/01"
    lane = case["queue"] / "lanes/new"
    client = outbox.OutboxGeminiClient(lane, namespace=hashlib.sha256(run_id.encode()).hexdigest()[:24])
    for role, raw, name in (("writer", external_writer, "external-candidate.json"),
                            ("reviewer", external_review, "external-review.json")):
        operation = attempt / f"{role}-operation.json"
        prompt = f"請處理本輪公開文章：{role}"
        schema = {"type": "object"}
        with pytest.raises(outbox.ExternalJobPending) as pending:
            pipeline._generate_with_receipt(client, role, prompt, schema, operation)
        request = read(lane / "outbox" / f"{pending.value.job_id}.json")
        write(lane / "inbox" / f"{request['job_id']}.json", {
            "schema_version": 1, "job_id": request["job_id"],
            "request_sha256": request["request_sha256"], "model": request["model"],
            "completed_at": publisher._now(), "result": raw,
        })
        assert pipeline._generate_with_receipt(client, role, prompt, schema, operation) == raw
        write(attempt / name, raw)
    evidence = {"run_id": run_id, "mode": "create", "attempts": 1,
                "candidate_sha256": digest(candidate), "review_sha256": digest(review)}
    for directory in (run, attempt):
        write(directory / "candidate.json", candidate)
        write(directory / "review.json", review)
    write(run / "run-evidence.json", evidence)
    state = coordinator.read_run_state(run, case["queue"])
    state.update(status="complete", result={"status": "complete", "run_id": run_id,
                                           "candidate": str(run / "candidate.json")})
    write(coordinator._state_path(run_id, case["queue"]), state)
    return {**case, "run": run, "attempt": attempt, "state": state, "candidate": candidate,
            "review": review, "evidence": evidence, "lane": lane}


def validate(value):
    publisher._validate_redraft_publication(value["repo"], value["queue"], value["state"],
                                            value["candidate"], value["review"])


def test_fresh_outbox_writer_and_reviewer_are_accepted(completed):
    validate(completed)
    for role in ("writer", "reviewer"):
        operation = read(completed["attempt"] / f"{role}-operation.json")
        assert operation["outbox"]["namespace"] == hashlib.sha256(completed["run"].name.encode()).hexdigest()[:24]


@pytest.mark.parametrize("defect", ["writer", "reviewer", "namespace", "candidate_hash", "review_hash", "response", "attempt", "old_state"])
def test_fresh_proof_cannot_be_replaced_by_old_artifacts(completed, defect):
    value = completed
    if defect in {"writer", "reviewer"}:
        (value["attempt"] / f"{defect}-operation.json").unlink()
    elif defect == "namespace":
        path = value["attempt"] / "writer-operation.json"
        operation = read(path)
        operation["outbox"]["namespace"] = "old-run-namespace"
        write(path, operation)
    elif defect in {"candidate_hash", "review_hash"}:
        evidence = value["evidence"]
        evidence["candidate_sha256" if defect == "candidate_hash" else "review_sha256"] = "a" * 64
        write(value["run"] / "run-evidence.json", evidence)
    elif defect == "response":
        operation = read(value["attempt"] / "reviewer-operation.json")
        path = value["lane"] / "inbox" / f"{operation['outbox']['job_id']}.json"
        response = read(path)
        response["request_sha256"] = "b" * 64
        write(path, response)
    elif defect == "attempt":
        candidate = read(value["attempt"] / "candidate.json")
        candidate["articles"][0]["title"] = "舊稿內容"
        write(value["attempt"] / "candidate.json", candidate)
    else:
        path = coordinator._state_path(value["old"].name, value["queue"])
        state = read(path)
        state["updated_at"] = "舊原件遭改動"
        write(path, state)
    with pytest.raises((publisher.PublishBlocked, OSError, ValueError)):
        validate(value)


def test_cross_day_never_silently_changes_reviewed_publication_date(completed):
    value = completed
    yesterday = (publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date() - timedelta(days=1)).isoformat()
    article = value["candidate"]["articles"][0]
    article.update(published=yesterday, updated=yesterday)
    article["publicationPolicy"].update(published=yesterday, modified=yesterday)
    value["review"]["articles"][0]["candidate_sha256"] = pipeline.article_sha256(article)
    for directory in (value["run"], value["attempt"]):
        write(directory / "candidate.json", value["candidate"])
        write(directory / "review.json", value["review"])
    write(value["run"] / "run-evidence.json", {**value["evidence"],
          "candidate_sha256": digest(value["candidate"]), "review_sha256": digest(value["review"])})
    with pytest.raises(publisher.PublishBlocked, match="first publication date"):
        validate(value)


@pytest.mark.parametrize("missing_brief", [True, False])
def test_controlled_topic_cannot_escape_as_an_unmarked_ordinary_run(completed, missing_brief):
    value = completed
    value["state"]["run_id"] = "ordinary-looking-run"
    value["state"].pop("create_redraft")
    if missing_brief:
        (value["run"] / "brief.json").unlink()
    else:
        brief = read(value["run"] / "brief.json")
        brief["run_id"] = "ordinary-looking-run"
        brief.pop("create_redraft")
        brief["articles"][0]["target"]["id"] = "UNRELATED-TOPIC"
        value["state"]["identity_envelope"] = coordinator._build_identity_envelope("create", "new", ["UNRELATED-TOPIC"])
        write(value["run"] / "brief.json", brief)
    with pytest.raises((publisher.PublishBlocked, ValueError)):
        validate(value)


def test_old_approved_run_is_skipped_before_any_candidate_or_corpus_read(case, monkeypatch):
    state_path = coordinator._state_path(case["old"].name, case["queue"])
    state = read(state_path)
    state["status"] = "complete"
    write(state_path, state)
    before = state_path.read_bytes()
    monkeypatch.setattr(publisher.pipeline, "load_publication_reference_corpus", lambda _: [])
    monkeypatch.setattr(publisher, "_load_completed_run", lambda _: pytest.fail("不應消費舊候選"))
    assert publisher.collect_ready_runs(case["queue"], case["runs"] / "publisher", repo_root=case["repo"]) == []
    assert state_path.read_bytes() == before
