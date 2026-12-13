from __future__ import annotations

import json
import hashlib
from copy import deepcopy
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_matrix_snapshot import snapshot_repo, _commit, _paths, _write_sources


_NATIVE_WORKER = r'''
import json, os, sys, time
from pathlib import Path
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
repo, queue, state_root, run_dir, output, ready = map(Path, sys.argv[1:])
pipeline.CREATE_INPUT_REPO_ROOT = repo
ready.write_text(str(os.getpid()))
sys.stdin.readline()
try:
    state = coordinator.register_run(run_dir, queue, publisher_state_root=state_root)
    result = {"status": "registered", "run_id": state["run_id"]}
except ValueError as error:
    result = {"status": "rejected", "error": str(error)}
result.update(pid=os.getpid(), slot=["TOPIC-FIRST", "en"], finished=time.monotonic())
output.write_text(json.dumps(result))
'''


def test_two_real_processes_only_one_native_slot_owner(snapshot_repo: tuple[Path, str], tmp_path: Path) -> None:
    """真 process 與既有 Publisher 互斥檔；不同 run 不得各自取得同 slot。"""
    root, sha = snapshot_repo
    queue, state_root = tmp_path / "queue", tmp_path / "publisher-state"
    state_root.mkdir()
    source = pipeline.build_locale_matrix_source(root, "en", sha)
    paths = [pipeline.prepare_matrix_runs(
        root, name, output_root=tmp_path / "runs", limit=1, max_articles_per_run=1,
        matrix_source=source, inventory_snapshot=[], as_of_date=date(2026, 12, 13),
    )[0] for name in ("native-a", "native-b")]
    processes = []
    outputs = [tmp_path / f"process-{index}.json" for index in range(2)]
    ready = [tmp_path / f"process-{index}.ready" for index in range(2)]
    journal = publisher.MutationJournal(root, publisher.run_git)
    common_lock = publisher._repo_lock_path(root, publisher.run_git)
    state_lock = state_root / "publisher.lock"
    try:
        with journal.state_scope(state_root, blocking=True) as admitted:
            assert admitted
            for index, path in enumerate(paths):
                processes.append(subprocess.Popen(
                    [sys.executable, "-B", "-c", _NATIVE_WORKER, str(root), str(queue), str(state_root),
                     str(path.parent), str(outputs[index]), str(ready[index])],
                    cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ))
            deadline = time.monotonic() + 15
            while not all(path.exists() for path in ready):
                if time.monotonic() >= deadline or any(process.poll() is not None for process in processes):
                    pytest.fail("native process fixture 未就緒")
                time.sleep(0.01)
            for process in processes:
                process.stdin.write("start\n")
                process.stdin.flush()
        released = time.monotonic()
        for process in processes:
            stdout, stderr = process.communicate(timeout=20)
            assert process.returncode == 0, (stdout, stderr)
        results = [json.loads(path.read_text()) for path in outputs]
        owners = [json.loads(path.read_text()) for path in (queue / "runs").glob("*.json")]
        evidence = {
            "results": results, "owners": [owner["run_id"] for owner in owners],
            "mutexes": [{"path": str(path), "inode": path.stat().st_ino} for path in (common_lock, state_lock)],
            "parent_released": released,
        }
        (tmp_path / "race-result.json").write_text(json.dumps(evidence, indent=2))
        print(json.dumps(evidence))
        assert len({result["pid"] for result in results}) == 2
        assert all(result["status"] in {"registered", "rejected"} for result in results)
        assert any(result["status"] == "registered" for result in results)
        assert len(owners) == 1
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


@pytest.fixture
def owner_context(snapshot_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    root, sha = snapshot_repo
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    return {"root": root, "sha": sha, "queue": tmp_path / "queue", "state_root": tmp_path / "publisher-state", "tmp": tmp_path}


def _pending(context: dict, article_id: str, locale: str, *, source_run: str = "old-campaign-source") -> tuple[Path, dict]:
    run_id = multilingual.translation_run_id(source_run, article_id, locale)
    plan = {"plan_digest": "a" * 64, "campaign_version": "older-campaign", "runs": [{
        "lane": "i18n-new", "run_id": run_id, "work_id": "fixture-work", "article_id": article_id,
        "locale": locale, "depends_on": [source_run],
    }]}
    payload = coordinator._create_run_adapter_pending_payloads(plan)[run_id]
    path = coordinator._create_run_adapter_pending_path(context["queue"], run_id)
    pipeline.write_json(path, payload)
    return path, payload


def _register_native(context: dict, name: str = "native") -> tuple[Path, dict]:
    source = pipeline.build_locale_matrix_source(context["root"], "en", context["sha"])
    path = pipeline.prepare_matrix_runs(
        context["root"], name, output_root=context["tmp"] / "runs", limit=1,
        matrix_source=source, inventory_snapshot=[], as_of_date=date(2026, 12, 13),
    )[0]
    state = coordinator.register_run(path.parent, context["queue"], publisher_state_root=context["state_root"])
    return path, state


def _owners(context: dict, article_id: str = "TOPIC-FIRST", locale: str = "en") -> list:
    return publisher.locale_slot_owners(context["root"], context["queue"], context["state_root"], article_id, locale)


def test_existing_translation_pending_survives_later_approved_matrix_row(owner_context: dict) -> None:
    context = owner_context
    for name in _paths("en"):
        path = context["root"] / name
        draft = path.parent / "draft" / path.name
        draft.parent.mkdir(exist_ok=True)
        path.rename(draft)
    _commit(context["root"], "only draft before translation pending")
    pending_path, _ = _pending(context, "TOPIC-FIRST", "en")
    before = pending_path.read_bytes()
    _write_sources(context["root"], "en", "approved later")
    context["sha"] = _commit(context["root"], "approved row added after pending")
    with pytest.raises(ValueError, match="owner|reservation"):
        _register_native(context)
    assert pending_path.read_bytes() == before
    assert not list((context["queue"] / "runs").glob("*.json"))
    assert _owners(context, locale="ja") == []


def test_unrelated_malformed_pending_does_not_block_clear_other_locale(owner_context: dict) -> None:
    context = owner_context
    path, payload = _pending(context, "OTHER-CONCEPT", "ja")
    payload["payload_digest"] = "invalid"
    pipeline.write_json(path, payload)
    assert _owners(context) == []
    with pytest.raises(publisher.PublishBlocked, match="unknown"):
        _owners(context, "OTHER-CONCEPT", "ja")


def test_unreadable_state_scoped_by_existing_pending_metadata(owner_context: dict) -> None:
    context = owner_context
    _, payload = _pending(context, "OTHER-CONCEPT", "ja")
    path = coordinator._state_path(payload["run_id"], context["queue"])
    path.parent.mkdir(exist_ok=True)
    path.write_text("{invalid-json", encoding="utf-8")
    assert _owners(context) == []
    with pytest.raises(publisher.PublishBlocked, match="unknown"):
        _owners(context, "OTHER-CONCEPT", "ja")


@pytest.mark.parametrize("residual", [None, "stage", "outbox", "processing", "replacement", "seed"])
def test_terminal_native_releases_only_without_named_residual_work(owner_context: dict, residual: str | None) -> None:
    context = owner_context
    brief_path, state = _register_native(context)
    state = deepcopy(state)
    state["status"] = "failed"
    if residual == "stage":
        pipeline.write_json(brief_path.parent / "editorial-staging/current.json", {"run_id": state["run_id"], "status": "approved"})
    elif residual in {"outbox", "processing"}:
        from scripts.agy_gemini_outbox import create_external_request
        jobs = context["queue"] / "lanes" / "new"
        request = create_external_request(
            jobs, namespace=hashlib.sha256(state["run_id"].encode()).hexdigest()[:24], role="writer",
            model="gemini-3.5-flash-lite", prompt="fixture", response_schema={"type": "object"},
        )
        if residual == "processing":
            source = jobs / "outbox" / (request["job_id"] + ".json")
            target = jobs / "processing" / source.name
            target.parent.mkdir(exist_ok=True)
            source.rename(target)
    elif residual == "replacement":
        state["failed_external_job_replacement"] = {"status": "pending", "replacement_job_id": "named-next-job"}
    elif residual == "seed":
        _pending(context, "TOPIC-FIRST", "en", source_run="named-next-seed")
    pipeline.write_json(coordinator._state_path(state["run_id"], context["queue"]), state)
    owners = _owners(context)
    assert bool(owners) == (residual is not None)


def test_named_outbox_is_owner_even_without_materialized_run(owner_context: dict) -> None:
    from scripts.agy_gemini_outbox import create_external_request
    context = owner_context
    source_run = "published-source"
    run_id = multilingual.translation_run_id(source_run, "TOPIC-FIRST", "en")
    pipeline.write_json(context["state_root"] / "ledger.json", {"schema_version": 1, "published_runs": [{
        "run_id": source_run, "article_ids": ["TOPIC-FIRST"], "translation_seed_status": "seeded",
        "translation_run_ids": [run_id],
    }]})
    create_external_request(
        context["queue"] / "lanes" / "i18n-new", namespace=hashlib.sha256(run_id.encode()).hexdigest()[:24],
        role="writer", model="gemini-3.5-flash-lite", prompt="fixture", response_schema={"type": "object"},
    )
    assert _owners(context)
    assert _owners(context, locale="ja") == []


def test_clear_second_native_slot_continues_after_first_native_owner(owner_context: dict) -> None:
    context = owner_context
    _register_native(context, "first")
    source = pipeline.build_locale_matrix_source(context["root"], "en", context["sha"])
    path = pipeline.prepare_matrix_runs(
        context["root"], "second", output_root=context["tmp"] / "runs", limit=1, exclude_ids={"TOPIC-FIRST"},
        matrix_source=source, inventory_snapshot=[], as_of_date=date(2026, 12, 13),
    )[0]
    state = coordinator.register_run(path.parent, context["queue"], publisher_state_root=context["state_root"])
    assert state["identity_envelope"]["article_ids"] == ["TOPIC-SECOND"]
    assert len(list((context["queue"] / "runs").glob("*.json"))) == 2


def test_different_topic_cannot_reuse_native_url_from_older_inventory(owner_context: dict) -> None:
    context = owner_context
    first_path, _ = _register_native(context, "first")
    first_target = json.loads(first_path.read_text())["articles"][0]["target"]
    legacy, structured = (context["root"] / path for path in _paths("en"))
    legacy.write_text("", encoding="utf-8")
    payload = json.loads(structured.read_text())
    payload["rows"].reverse()
    structured.write_text(json.dumps(payload), encoding="utf-8")
    sha = _commit(context["root"], "second topic comes first in newer approved matrix")
    source = pipeline.build_locale_matrix_source(context["root"], "en", sha)
    path = pipeline.prepare_matrix_runs(
        context["root"], "collision", output_root=context["tmp"] / "runs", limit=1,
        matrix_source=source, inventory_snapshot=[], as_of_date=date(2026, 12, 13),
    )[0]
    brief = json.loads(path.read_text())
    assert brief["articles"][0]["target"]["id"] == "TOPIC-SECOND"
    assert brief["articles"][0]["target"]["serial"] == "astrology-0001"
    # Row-ID slug已使serial重用不等於URL重用；明示同URL後仍須被原guard拒絕。
    brief["articles"][0]["target"]["urlSlug"] = first_target["urlSlug"]
    assert publisher._article_path(brief["articles"][0]["target"]) == publisher._article_path(first_target)
    pipeline.write_json(path, brief)
    pipeline.validate_locale_matrix_brief(context["root"], brief)
    with pytest.raises(ValueError, match="already has an owner|URL reservation"):
        coordinator.register_run(path.parent, context["queue"], publisher_state_root=context["state_root"])
    assert len(list((context["queue"] / "runs").glob("*.json"))) == 1
