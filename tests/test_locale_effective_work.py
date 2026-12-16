"""三入口共用原封定／保全權威，不把歷史原件當現行工作。"""
from pathlib import Path
import hashlib
import json
import pytest
from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_matrix_snapshot import snapshot_repo


@pytest.mark.parametrize("with_envelope", [False, True])
def test_existing_terminal_proof_releases_all_three_entry_points(snapshot_repo, tmp_path, with_envelope):
    root, _ = snapshot_repo
    queue, state_root = tmp_path / "queue", tmp_path / "publisher-state"
    run_id = "terminal-with-envelope" if with_envelope else "terminal-without-envelope"
    missing = tmp_path / "missing" / run_id
    before = {"schema_version": 1, "run_id": run_id, "run_dir": str(missing),
              "status": "active", "correlation_id": run_id + "-correlation"}
    if with_envelope:
        before.update(mode="create", lane="new", identity_envelope=coordinator._build_identity_envelope("create", "new", ["TOPIC-FIRST"]))
    path = coordinator._state_path(run_id, queue)
    coordinator.atomic_write_json(path, before)
    digest = coordinator._canonical_json_file_sha256(before)
    result = coordinator.terminalize_dangling_active_run(queue, expected_run_id=run_id,
        expected_run_dir=missing, expected_registry_digest=digest,
        reason="UNRECOVERABLE_RUN_DIR_MISSING", execute=True)
    receipt = queue / result["receipt"]
    proof = coordinator.read_dangling_active_terminalization(queue, expected_run_id=run_id,
        expected_run_dir=missing, expected_registry_digest=digest,
        reason="UNRECOVERABLE_RUN_DIR_MISSING")
    assert proof["status"] == "already_terminalized"
    frozen = {p: p.read_bytes() for p in (path, receipt)}
    def observe(call):
        try:
            return {"ok": True, "value": call()}
        except (ValueError, OSError) as error:
            return {"ok": False, "error_type": type(error).__name__, "error": str(error)}
    observed = {
        "proof": proof,
        "selection": observe(lambda: sorted(coordinator._registered_article_ids_by_mode(queue, "create", locale="zh-TW"))),
        "slot": observe(lambda: publisher.locale_slot_owners(root, queue, state_root, "TOPIC-FIRST", "zh-TW")),
        "quota": observe(lambda: publisher.locale_daily_quota_usage(root, queue, state_root, "2026-12-16", daily_total=60,
            enabled_locales=("zh-TW", "en", "ja", "ko"))),
        "source": "22a8d674a1be0a32b451f12d99703107e903d82c",
        "fixture": "原terminalize建立；未複製正式queue，未stub三個待驗入口",
    }
    observed["facts_unchanged"] = all(p.read_bytes() == raw for p, raw in frozen.items())
    assert observed["facts_unchanged"]
    failures = []
    if observed["selection"] != {"ok": True, "value": []}: failures.append("selection")
    if observed["slot"] != {"ok": True, "value": []}: failures.append("slot")
    q = observed["quota"]
    if not q["ok"] or q["value"]["eligible_run_ids"] or q["value"]["owned_in_flight"]["zh-TW"]: failures.append("quota")
    assert not failures, f"合法終止證明未被共同接受：{failures}; {observed}"

def test_original_preservation_receipt_is_history_for_all_three_entries(snapshot_repo, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import pantheon_content_release_preservation as preservation
    from scripts import pantheon_content_runtime_manifest as runtime
    from test_topic_release_controller import sealed
    from test_locale_isolation_quota import _prepare
    root, sha = snapshot_repo
    queue, state_root = tmp_path / "queue", tmp_path / "publisher-state"
    state_root.mkdir(exist_ok=True)
    (state_root / "runtime-work.lock").touch(mode=0o600)
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    rid = "preserved-native-history"
    run_dir = _prepare(root, sha, tmp_path, rid, locale="en")
    state = coordinator.register_run(run_dir, queue, publisher_state_root=state_root)
    pipeline.write_json(run_dir / "attempts/history.json", {"run_id": rid, "kind": "隔離歷史原件"})
    tx = tmp_path / "transaction"; tx.mkdir(mode=0o700)
    request = SimpleNamespace(source_repo=root, transaction_root=tx)
    manifest = {"queue_root": str(queue), "publisher_state_root": str(state_root),
                "actor_root": str(tmp_path / "actor"), "log_root": str(tmp_path / "logs")}
    receipt = sealed(request, manifest)
    with runtime.runtime_shutdown_lease(state_root):
        preservation.preserve(request, receipt, manifest)
    path = coordinator._state_path(rid, queue)
    state = json.loads(path.read_bytes())
    assert state["error_type"] == "RuntimeCutoverPreserved"
    assert preservation._reserved_registry(path, state) == state["identity_envelope"]
    frozen = path.read_bytes()
    def observe(call):
        try: return {"ok": True, "value": call()}
        except (ValueError, OSError) as error: return {"ok": False, "error_type": type(error).__name__, "error": str(error)}
    observed = {"proof": "原preserve及_reserved_registry完成READBACK與原件驗證",
        "selection": observe(lambda: sorted(coordinator._registered_article_ids_by_mode(queue, "create", locale="en"))),
        "slot": observe(lambda: publisher.locale_slot_owners(root, queue, state_root, "TOPIC-FIRST", "en")),
        "quota": observe(lambda: publisher.locale_daily_quota_usage(root, queue, state_root, "2026-12-16", daily_total=60,
            enabled_locales=("zh-TW", "en", "ja", "ko"))),
        "registry_unchanged":path.read_bytes()==frozen,
        "fixture":"原register → 原preserve → 原保全reader → 三個待驗入口，無stub、無正式資料副本"}
    assert observed["registry_unchanged"]
    failures = []
    if observed["selection"] != {"ok":True,"value":[]}:failures.append("selection")
    if observed["slot"] != {"ok":True,"value":[]}:failures.append("slot")
    if not observed["quota"]["ok"] or observed["quota"]["value"]["owned_in_flight"]["en"]:failures.append("quota")
    assert not failures, f"原保全歷史仍被投影為現行工作：{failures}"


@pytest.mark.parametrize("kind", ["terminal", "preserved"])
@pytest.mark.parametrize("defect", ["none", "missing_proof", "state_drift", "proof_drift", "artifact_drift", "approved", "outbox", "processing", "orphan_approved", "orphan_outbox", "orphan_processing", "known_outbox"])
def test_closed_history_never_hides_unknown_authority_or_current_work(snapshot_repo, tmp_path, monkeypatch, kind, defect):
    from types import SimpleNamespace
    from scripts import pantheon_content_release_preservation as preservation
    from scripts import pantheon_content_runtime_manifest as runtime
    from test_topic_release_controller import sealed
    from test_locale_isolation_quota import _prepare
    root, sha = snapshot_repo
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    rid = "closed-history-case"
    path = coordinator._state_path(rid, queue)
    if kind == "terminal":
        run = tmp_path / "missing"
        row = {"run_id": rid, "run_dir": str(run), "status": "active", "mode": "create", "lane": "new",
               "identity_envelope": coordinator._build_identity_envelope("create", "new", ["TOPIC-FIRST"])}
        pipeline.write_json(path, row)
        digest = coordinator._canonical_json_file_sha256(row)
        result = coordinator.terminalize_dangling_active_run(queue, expected_run_id=rid,
            expected_run_dir=run, expected_registry_digest=digest, reason="UNRECOVERABLE_RUN_DIR_MISSING", execute=True)
        receipt = queue / result["receipt"]
    else:
        run = _prepare(root, sha, tmp_path, rid, locale="en")
        coordinator.register_run(run, queue, publisher_state_root=state_root)
        pipeline.write_json(run / "attempts/retained.json", {"run_id": rid})
        (state_root / "runtime-work.lock").touch(mode=0o600)
        tx = tmp_path / "tx"; tx.mkdir(mode=0o700)
        request = SimpleNamespace(source_repo=root, transaction_root=tx)
        manifest = {"queue_root": str(queue), "publisher_state_root": str(state_root),
                    "actor_root": str(tmp_path / "actor"), "log_root": str(tmp_path / "logs")}
        receipt_data = sealed(request, manifest)
        with runtime.runtime_shutdown_lease(state_root):
            preservation.preserve(request, receipt_data, manifest)
        receipt = tx / "publisher-guard-receipt.json"
    row = json.loads(path.read_text())
    locale = "zh-TW" if kind == "terminal" else "en"
    if defect == "missing_proof": receipt.unlink()
    elif defect == "state_drift":
        row["correlation_id"] = "changed"; pipeline.write_json(path, row)
    elif defect == "proof_drift": pipeline.write_json(receipt, {"schema_version": 1})
    elif defect == "artifact_drift":
        target = Path(row["run_dir"]) / "attempts/retained.json"
        pipeline.write_json(target, {"changed": True})
    elif defect in {"approved", "outbox", "processing", "orphan_approved", "orphan_outbox", "orphan_processing"}:
        pipeline.write_json(queue / "lanes/new" / defect.removeprefix("orphan_") / "live.json",
            {"namespace": hashlib.sha256(("unregistered-owner" if defect.startswith("orphan_") else rid).encode()).hexdigest()[:24]})
    if defect == "known_outbox":
        other = "known-current-owner"
        other_locale = "en" if locale == "zh-TW" else "ja"
        other_run = _prepare(root, sha, tmp_path, other, locale=other_locale)
        coordinator.register_run(other_run, queue, publisher_state_root=state_root)
        pipeline.write_json(queue / "lanes/new/outbox/live.json",
            {"namespace": hashlib.sha256(other.encode()).hexdigest()[:24]})
    frozen = {p: p.read_bytes() for p in queue.rglob("*") if p.is_file()}
    calls = [lambda: coordinator._registered_article_ids_by_mode(queue, "create", locale=locale),
             lambda: publisher.locale_slot_owners(root, queue, state_root, "TOPIC-FIRST", locale),
             lambda: publisher.locale_daily_quota_usage(root, queue, state_root, "2026-12-16", daily_total=60,
                 enabled_locales=("zh-TW", "en", "ja", "ko"))]
    for call in calls:
        if defect in {"none", "known_outbox"}:
            result = call()
            if isinstance(result, dict): assert result["owned_in_flight"][locale] == []
            else: assert not result
        else:
            with pytest.raises((ValueError, publisher.PublishBlocked), match="history|proof|directory|no known metadata identity"):
                call()
    assert all(p.read_bytes() == raw for p, raw in frozen.items())


@pytest.mark.parametrize("field", ["last_job_id", "failed_external_job_replacement"])
def test_terminal_run_proof_does_not_close_unresolved_external_authority(snapshot_repo, tmp_path, field):
    root, _ = snapshot_repo
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    rid, missing = "terminal-with-unresolved-job", tmp_path / "missing"
    row = {"run_id": rid, "run_dir": str(missing), "status": "active", "mode": "create", "lane": "new",
           "identity_envelope": coordinator._build_identity_envelope("create", "new", ["TOPIC-FIRST"]),
           field: "original-job" if field == "last_job_id" else {"replacement_job_id": "original-replacement"}}
    path = coordinator._state_path(rid, queue)
    pipeline.write_json(path, row)
    digest = coordinator._canonical_json_file_sha256(row)
    coordinator.terminalize_dangling_active_run(queue, expected_run_id=rid, expected_run_dir=missing,
        expected_registry_digest=digest, reason="UNRECOVERABLE_RUN_DIR_MISSING", execute=True)
    assert coordinator.read_dangling_active_terminalization(queue, expected_run_id=rid, expected_run_dir=missing,
        expected_registry_digest=digest, reason="UNRECOVERABLE_RUN_DIR_MISSING")["status"] == "already_terminalized"
    frozen = path.read_bytes()
    calls = [lambda: coordinator._registered_article_ids_by_mode(queue, "create", locale="zh-TW"),
             lambda: publisher.locale_slot_owners(root, queue, state_root, "TOPIC-FIRST", "zh-TW"),
             lambda: publisher.locale_daily_quota_usage(root, queue, state_root, "2026-12-16", daily_total=60,
                 enabled_locales=("zh-TW", "en", "ja", "ko"))]
    for call in calls:
        with pytest.raises((ValueError, publisher.PublishBlocked), match="unresolved external job"):
            call()
    assert path.read_bytes() == frozen


from test_locale_matrix_ownership import owner_context, _pending
from test_locale_matrix_closed_history import _closed_history


@pytest.mark.parametrize("authority", ["pending", "published_ledger"])
def test_unmaterialized_named_owner_and_closed_history_share_original_facts(owner_context, authority):
    from scripts.agy_gemini_outbox import create_external_request
    from scripts import agy_multilingual_pipeline as multilingual
    from test_locale_isolation_quota import _published
    c = owner_context
    _closed_history(c["queue"], "unrelated-closed-history")
    source = "published-source"
    if authority == "pending":
        pending, payload = _pending(c, "TOPIC-FIRST", "en", source_run=source)
        rid = payload["run_id"]
    else:
        _published(c["queue"], c["state_root"], source, "TOPIC-FIRST", "zh-TW")
        ledger = publisher._load_ledger(c["state_root"])
        rid = multilingual.translation_run_id(source, "TOPIC-FIRST", "en")
        ledger["published_runs"][0]["translation_run_ids"] = [rid]
        pipeline.write_json(publisher._ledger_path(c["state_root"]), ledger)
    create_external_request(c["queue"] / "lanes/i18n-new", namespace=hashlib.sha256(rid.encode()).hexdigest()[:24],
        role="writer", model="gemini-3.5-flash-lite", prompt="隔離fixture", response_schema={"type":"object"})
    frozen = {p:p.read_bytes() for p in c["queue"].rglob("*") if p.is_file()}
    # A查不相干題；原已發布中文來源仍須保持占位，不把它錯當A已釋放。
    assert publisher.locale_slot_owners(c["root"],c["queue"],c["state_root"],"UNRELATED-TOPIC","zh-TW") == []
    assert publisher.locale_slot_owners(c["root"],c["queue"],c["state_root"],"TOPIC-FIRST","en")
    selected = coordinator._registered_article_ids_by_mode(c["queue"],"create",locale="zh-TW",publisher_state_root=c["state_root"])
    assert selected == ({"TOPIC-FIRST"} if authority == "published_ledger" else set())
    if authority == "published_ledger":
        assert publisher.locale_slot_owners(c["root"],c["queue"],c["state_root"],"TOPIC-FIRST","zh-TW")
    usage = publisher.locale_daily_quota_usage(c["root"],c["queue"],c["state_root"],"2026-12-16",daily_total=60,
        enabled_locales=("zh-TW","en","ja","ko"))
    assert usage["owned_in_flight"]["en"] == []
    assert all(p.read_bytes()==raw for p,raw in frozen.items())
    if authority == "pending": pending.unlink()
    else:
        ledger["published_runs"][0]["translation_run_ids"] = []
        pipeline.write_json(publisher._ledger_path(c["state_root"]), ledger)
    calls = [lambda: publisher.locale_slot_owners(c["root"],c["queue"],c["state_root"],"UNRELATED-TOPIC","zh-TW"),
             lambda: coordinator._registered_article_ids_by_mode(c["queue"],"create",locale="zh-TW",publisher_state_root=c["state_root"]),
             lambda: publisher.locale_daily_quota_usage(c["root"],c["queue"],c["state_root"],"2026-12-16",daily_total=60,
                 enabled_locales=("zh-TW","en","ja","ko"))]
    for call in calls:
        with pytest.raises((ValueError,publisher.PublishBlocked),match="history|identity"):
            call()


def test_noncanonical_registry_filename_cannot_authorize_current_work(snapshot_repo,tmp_path,monkeypatch):
    from test_locale_isolation_quota import _prepare
    root,sha=snapshot_repo
    queue,state=tmp_path/"queue",tmp_path/"state"
    monkeypatch.setattr(pipeline,"CREATE_INPUT_REPO_ROOT",root)
    _closed_history(queue,"closed-before-misnamed-owner")
    run=_prepare(root,sha,tmp_path,"misnamed-owner",locale="en")
    coordinator.register_run(run,queue,publisher_state_root=state)
    coordinator._state_path("misnamed-owner",queue).rename(queue/"runs/not-canonical.json")
    pipeline.write_json(queue/"lanes/new/outbox/live.json",{"namespace":hashlib.sha256(b"misnamed-owner").hexdigest()[:24]})
    calls=[lambda: coordinator._registered_article_ids_by_mode(queue,"create",locale="en",publisher_state_root=state),
           lambda: publisher.locale_slot_owners(root,queue,state,"TOPIC-FIRST","en"),
           lambda: publisher.locale_daily_quota_usage(root,queue,state,"2026-12-16",daily_total=60,
                enabled_locales=("zh-TW","en","ja","ko"))]
    for call in calls:
        with pytest.raises((ValueError,publisher.PublishBlocked),match="history"):
            call()
