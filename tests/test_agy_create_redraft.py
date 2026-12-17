from __future__ import annotations

import hashlib
import importlib
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline


def write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def hashes(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def case(tmp_path, monkeypatch):
    """只建立微型矩陣與本機 registry；所有模型入口都不得呼叫。"""
    def forbidden(*args, **kwargs):
        pytest.fail("本機接單不得呼叫 provider 或推進正式 queue")

    monkeypatch.setattr(coordinator, "process_once", forbidden)
    monkeypatch.setattr(coordinator, "run_pipeline_tick", forbidden)
    repo, queue, runs = (tmp_path / name for name in ("repo", "queue", "runs"))
    repo.mkdir()
    # 舊文重做案例只使用自身微型 repo，不借用正式四語配額設定。
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", repo)
    write(repo / "package.json", {"type": "module"})
    static = repo / "app/web/static"
    write(static / "public.json", [])
    (static / "article-registry.js").write_text(
        "import {readFileSync} from 'node:fs';\n"
        "export function listArticleRecords(){return JSON.parse(readFileSync(new URL('./public.json',import.meta.url),'utf8'));}\n"
        "export function getArticlePath(a){return a.path;}\n", encoding="utf-8")
    legacy = repo / pipeline.MATRIX_PLAN
    legacy.parent.mkdir(parents=True)
    legacy.write_text("| 1 | ASTRO-TEST | 本輪觀察題 | 本輪專屬標題 | 比較具體情境 |\n", encoding="utf-8")
    write(repo / pipeline.MATRIX_V2_PLAN, {"schemaVersion": "content-matrix-v2.0", "total": 0, "rows": []})
    old = runs / "previous-run"
    write(old / "brief.json", {
        "schema_version": 1, "run_id": old.name, "mode": "create",
        "articles": [{"target": {"id": "ASTRO-TEST", "serial": "astrology-0001", "urlSlug": "astrology-0001"}}],
    })
    for name in ("candidate.json", "review.json", "approval.json", "quarantine.json", "attempt.json",
                 "run-evidence.json", "api-operation.json", "operations/writer.json"):
        write(old / name, {"歷史原件": name, "verdict": "APPROVE", "transport_attempts": 3})
    state = coordinator.register_run(old, queue)
    state["status"] = "failed"
    state["transport_attempts"] = 3
    state["failure_category"] = "PROVIDER_RATE_LIMIT"
    write(coordinator._state_path(old.name, queue), state)
    campaign = {
        "schema_version": 1, "campaign_id": "create-redraft-20261206",
        "catalog_sha256": "9" * 64, "ready_sha256": "7" * 64,
        "ready": [{"article_id": "ASTRO-TEST", "previous_run_id": old.name}], "held": [],
    }
    config = repo / "config/agy_create_redraft_20261206.json"
    write(config, campaign)
    return {"repo": repo, "queue": queue, "runs": runs, "old": old, "state": state,
            "campaign": campaign, "config": config, "public": static / "public.json"}


def seed(case, **kwargs):
    return coordinator.seed_new_matrix_runs(case["repo"], case["queue"], case["runs"], **kwargs)


def test_ordinary_sweep_retains_old_candidate(case):
    case["config"].unlink()
    before = hashes(case["old"])
    assert seed(case)["created"] == 0
    assert hashes(case["old"]) == before


@pytest.mark.parametrize("status", ["failed", "complete"])
def test_failed_and_approved_redraft(case, status):
    case["state"]["status"] = status
    old_state = coordinator._state_path(case["old"].name, case["queue"])
    write(old_state, case["state"])
    before, registry_bytes = hashes(case["old"]), old_state.read_bytes()
    result = seed(case)
    assert result["created"] == 1
    run = case["runs"] / result["created_run_ids"][0]
    assert [p.name for p in run.iterdir()] == ["brief.json"]
    brief = read(run / "brief.json")
    state = coordinator.read_run_state(run, case["queue"])
    assert brief["create_redraft"] == state["create_redraft"]
    assert brief["articles"][0]["matrix"]["title"] == "本輪專屬標題"
    assert brief["articles"][0]["policy"] == pipeline.compact_publication_policy()
    assert brief["articles"][0]["target"]["id"] == "ASTRO-TEST"
    public = json.dumps(pipeline.public_model_brief(brief), ensure_ascii=False)
    assert "create_redraft" not in public and "previous-run" not in public and "campaign" not in public
    assert hashes(case["old"]) == before and old_state.read_bytes() == registry_bytes


def test_campaign_pins_and_minimal_shape():
    from scripts import agy_create_redraft as redraft

    campaign = redraft.load_campaign(Path(__file__).resolve().parents[1])
    assert len(campaign["ready"]) == 968 and len(campaign["held"]) == 3
    assert campaign["catalog_sha256"] == "9d589003729730c1243686906f587f9aee19d5a8a31553fa220042981626b791"
    assert campaign["ready_sha256"] == "74586ee85bd76331d806527966f430c8ddd6a42693fd2ef38ab0b1f6c3eb3bf3"
    assert all(set(item) == {"article_id", "previous_run_id"}
               for key in ("ready", "held") for item in campaign[key])
    assert redraft.retired_run_ids(campaign) == {
        item["previous_run_id"] for key in ("ready", "held") for item in campaign[key]
    }


@pytest.mark.parametrize("defect", ["version", "bool", "extra", "missing", "hash", "array", "duplicate", "overlap", "runid", "item"])
def test_strict_campaign(case, defect):
    from scripts import agy_create_redraft as redraft

    campaign = case["campaign"]
    if defect == "version":
        campaign["schema_version"] = 2
    elif defect == "bool":
        campaign["schema_version"] = True
    elif defect == "extra":
        campaign["new_policy"] = True
    elif defect == "missing":
        del campaign["held"]
    elif defect == "hash":
        campaign["ready_sha256"] = "bad"
    elif defect == "array":
        campaign["ready"] = {}
    elif defect == "duplicate":
        campaign["ready"] *= 2
    elif defect == "overlap":
        campaign["held"] = list(campaign["ready"])
    elif defect == "runid":
        campaign["ready"][0]["previous_run_id"] = "../previous"
    elif defect == "item":
        campaign["ready"][0]["keyword"] = "不得帶入額外政策"
    write(case["config"], campaign)
    with pytest.raises(ValueError):
        redraft.load_campaign(case["repo"])


def test_absent_config_compatibility(case):
    from scripts import agy_create_redraft as redraft

    case["config"].unlink()
    assert redraft.load_campaign(case["repo"]) is None
    ordinary = read(case["old"] / "brief.json")
    assert redraft.validate_lineage(case["repo"], case["queue"], case["state"], ordinary) is None


def test_normal_candidates_keep_priority(case):
    with (case["repo"] / pipeline.MATRIX_PLAN).open("a", encoding="utf-8") as stream:
        stream.write("| 2 | ASTRO-FRESH | 原順序新題 | 普通新題 | 新情境 |\n")
    result = seed(case)
    run = case["runs"] / result["created_run_ids"][0]
    brief = read(run / "brief.json")
    assert result["created"] == 1 and run.name.startswith("auto-new-v1-")
    assert brief["articles"][0]["target"]["id"] == "ASTRO-FRESH"
    assert "create_redraft" not in brief


def test_prepare_error_never_falls_back(case, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("原 prepare 已阻擋")
    monkeypatch.setattr(pipeline, "prepare_matrix_runs", fail)
    with pytest.raises(ValueError, match="原 prepare 已阻擋"):
        seed(case)
    assert not list(case["runs"].glob("redraft*"))


@pytest.mark.parametrize("reason", ["held", "public-id", "public-equivalent"])
def test_held_and_public_are_excluded(case, reason):
    if reason == "held":
        case["campaign"]["held"] = case["campaign"].pop("ready")
        case["campaign"]["ready"] = []
        write(case["config"], case["campaign"])
    else:
        write(case["public"], [{"id": "ASTRO-TEST" if reason == "public-id" else "OTHER-PUBLIC",
                               "primaryKeyword": "本輪觀察題", "path": "/articles/astrology/astrology-0008"}])
    assert seed(case)["created"] == 0
    assert not list(case["runs"].glob("redraft*"))


@pytest.mark.parametrize("status", ["active", "failed", "complete"])
def test_other_registered_same_topic_is_not_selected(case, status):
    other = case["runs"] / "other-same-topic"
    brief = read(case["old"] / "brief.json")
    brief["run_id"] = other.name
    write(other / "brief.json", brief)
    state = coordinator.register_run(other, case["queue"])
    state["status"] = status
    write(coordinator._state_path(other.name, case["queue"]), state)
    before = hashes(case["queue"])
    assert seed(case)["created"] == 0
    assert hashes(case["queue"]) == before
    assert not list(case["runs"].glob("redraft*"))


@pytest.mark.parametrize("defect", ["envelope-hash", "wrong-topic", "brief-topic", "no-envelope", "blocked", "missing-brief"])
def test_invalid_previous_never_changes_original(case, defect):
    state = case["state"]
    if defect == "envelope-hash":
        state["identity_envelope"]["digest"] = "0" * 64
    elif defect == "wrong-topic":
        state["identity_envelope"] = coordinator._build_identity_envelope("create", "new", ["OTHER-TOPIC"])
    elif defect == "brief-topic":
        brief = read(case["old"] / "brief.json")
        brief["articles"][0]["target"]["id"] = "OTHER-TOPIC"
        write(case["old"] / "brief.json", brief)
    elif defect == "no-envelope":
        del state["identity_envelope"]
    elif defect == "blocked":
        state["status"] = "blocked"
    elif defect == "missing-brief":
        (case["old"] / "brief.json").unlink()
    path = coordinator._state_path(case["old"].name, case["queue"])
    write(path, state)
    before, raw = hashes(case["old"]), path.read_bytes()
    with pytest.raises(ValueError):
        seed(case)
    assert hashes(case["old"]) == before and path.read_bytes() == raw


def test_missing_old_brief_uses_real_original_terminal_receipt(case):
    from scripts import agy_create_redraft as redraft

    path = coordinator._state_path(case["old"].name, case["queue"])
    state = case["state"]
    state["status"] = "active"
    write(path, state)
    shutil.rmtree(case["old"])
    result = coordinator.terminalize_dangling_active_run(
        case["queue"], expected_run_id=state["run_id"], expected_run_dir=case["old"],
        expected_registry_digest=coordinator._canonical_json_file_sha256(state),
        reason="UNRECOVERABLE_RUN_DIR_MISSING", execute=True,
    )
    assert result["status"] == "terminalized"
    receipt = case["queue"] / result["receipt"]
    raw, receipt_raw = path.read_bytes(), receipt.read_bytes()
    created = seed(case)
    run = case["runs"] / created["created_run_ids"][0]
    brief = read(run / "brief.json")
    lineage = redraft.validate_lineage(case["repo"], case["queue"], coordinator.read_run_state(run, case["queue"]), brief)
    assert lineage["previous_state_sha256"] == hashlib.sha256(raw).hexdigest()
    assert path.read_bytes() == raw and receipt.read_bytes() == receipt_raw
    assert not case["old"].exists()
    assert brief["articles"][0]["target"]["serial"] == "astrology-0001"


@pytest.mark.parametrize("defect", [None, "missing_receipt", "state_drift", "wrong_error"])
def test_unrelated_closed_legacy_identity_is_read_without_backfill(case, defect):
    run_id = "unrelated-missing-history"
    missing = case["runs"] / run_id
    path = coordinator._state_path(run_id, case["queue"])
    state = {"schema_version": 1, "run_id": run_id, "run_dir": str(missing),
             "status": "active", "correlation_id": "old-correlation"}
    write(path, state)
    result = coordinator.terminalize_dangling_active_run(
        case["queue"], expected_run_id=run_id, expected_run_dir=missing,
        expected_registry_digest=coordinator._canonical_json_file_sha256(state),
        reason="UNRECOVERABLE_RUN_DIR_MISSING", execute=True,
    )
    receipt = case["queue"] / result["receipt"]
    if defect == "missing_receipt":
        receipt.unlink()
    elif defect in {"state_drift", "wrong_error"}:
        changed = read(path)
        changed["error_type" if defect == "wrong_error" else "updated_at"] = "不同原件"
        write(path, changed)
    raw = path.read_bytes()
    receipt_raw = receipt.read_bytes() if receipt.exists() else None
    if defect is not None:
        with pytest.raises(ValueError):
            seed(case)
    else:
        assert seed(case)["created"] == 1
    assert path.read_bytes() == raw
    assert (receipt.read_bytes() if receipt.exists() else None) == receipt_raw


@pytest.mark.parametrize("status", ["active", "failed", "complete"])
def test_once_only_and_reboot_identity(case, status):
    from scripts import agy_create_redraft as redraft

    expected = redraft.new_run_id(case["campaign"], "ASTRO-TEST")
    result = seed(case)
    assert result["created_run_ids"] == [expected]
    path = coordinator._state_path(expected, case["queue"])
    state = read(path)
    state["status"] = status
    write(path, state)
    importlib.reload(redraft)
    assert redraft.new_run_id(redraft.load_campaign(case["repo"]), "ASTRO-TEST") == expected
    before = hashes(case["runs"])
    assert seed(case)["created"] == 0
    assert hashes(case["runs"]) == before
    assert len(list((case["queue"] / "runs").glob("*.json"))) == 2


@pytest.mark.parametrize("defect", ["previous-hash", "previous-id", "campaign-hash", "state-lineage", "no-lineage", "run-id", "topic", "two-topics", "envelope", "no-config"])
def test_lineage_rejects_forgery(case, defect):
    from scripts import agy_create_redraft as redraft

    result = seed(case)
    run = case["runs"] / result["created_run_ids"][0]
    brief, state = read(run / "brief.json"), coordinator.read_run_state(run, case["queue"])
    if defect in {"previous-hash", "previous-id", "campaign-hash"}:
        key = {"previous-hash": "previous_state_sha256", "previous-id": "previous_run_id", "campaign-hash": "campaign_sha256"}[defect]
        state["create_redraft"][key] = brief["create_redraft"][key] = "0" * 64
    elif defect == "state-lineage":
        state["create_redraft"]["article_id"] = "OTHER-TOPIC"
    elif defect == "no-lineage":
        del state["create_redraft"]
        del brief["create_redraft"]
    elif defect == "run-id":
        brief["run_id"] = state["run_id"] = "unapproved-other-run"
    elif defect == "topic":
        brief["articles"][0]["target"]["id"] = "OTHER-TOPIC"
    elif defect == "two-topics":
        brief["articles"].append(brief["articles"][0])
    elif defect == "envelope":
        state["identity_envelope"] = coordinator._build_identity_envelope("create", "new", ["OTHER-TOPIC"])
    elif defect == "no-config":
        case["config"].unlink()
    with pytest.raises(ValueError):
        redraft.validate_lineage(case["repo"], case["queue"], state, brief)


def test_old_approved_campaign_topic_cannot_pass_as_ordinary(case):
    from scripts import agy_create_redraft as redraft

    with pytest.raises(ValueError):
        redraft.validate_lineage(case["repo"], case["queue"], case["state"], read(case["old"] / "brief.json"))


def test_active_target_collision_blocks_without_copying_old_target(case):
    other = case["runs"] / "other-active-topic"
    brief = read(case["old"] / "brief.json")
    brief["run_id"] = other.name
    brief["articles"][0]["target"]["id"] = "OTHER-TOPIC"
    write(other / "brief.json", brief)
    coordinator.register_run(other, case["queue"])
    with pytest.raises(ValueError, match="活動新稿路徑衝突"):
        seed(case)
    assert not list(case["runs"].glob("redraft*"))


@pytest.mark.parametrize("limits", [{"min_active_runs": 0}, {"max_new_runs": 0}, {"max_articles_per_run": 0}])
def test_original_limits_not_relaxed(case, limits):
    assert seed(case, **limits)["status"] == "disabled"
    assert not list(case["runs"].glob("redraft*"))


def test_active_floor_remains(case):
    state = case["state"]
    state["status"] = "active"
    write(coordinator._state_path(state["run_id"], case["queue"]), state)
    assert seed(case, min_active_runs=1)["status"] == "active_floor_met"


def test_activation_failure_cleans_only_owned_reservation(case, monkeypatch):
    original = coordinator._activate_run_reservation
    def fail(*args, **kwargs):
        raise ValueError("本機模擬啟用失敗")
    monkeypatch.setattr(coordinator, "_activate_run_reservation", fail)
    old_raw = coordinator._state_path(case["old"].name, case["queue"]).read_bytes()
    with pytest.raises(ValueError, match="本機模擬啟用失敗"):
        seed(case)
    assert not list(case["runs"].glob("redraft*"))
    assert not (case["runs"] / ".exact-run-staging").exists()
    assert len(list((case["queue"] / "runs").glob("*.json"))) == 1
    assert coordinator._state_path(case["old"].name, case["queue"]).read_bytes() == old_raw
    monkeypatch.setattr(coordinator, "_activate_run_reservation", original)
    assert seed(case)["created"] == 1


@pytest.mark.parametrize("drift", ["old-state", "other-topic-run"])
def test_activation_rechecks_late_registry_change(case, monkeypatch, drift):
    original = coordinator._activate_run_reservation
    def late_change(*args, **kwargs):
        if drift == "old-state":
            state = dict(case["state"], status="active")
            write(coordinator._state_path(state["run_id"], case["queue"]), state)
        else:
            other = case["runs"] / "late-other-run"
            brief = read(case["old"] / "brief.json")
            brief["run_id"] = other.name
            write(other / "brief.json", brief)
            coordinator.register_run(other, case["queue"])
        return original(*args, **kwargs)
    monkeypatch.setattr(coordinator, "_activate_run_reservation", late_change)
    with pytest.raises(ValueError):
        seed(case)
    assert not list(case["runs"].glob("redraft*"))


def test_concurrent_seed_uses_original_exclusive_reservation(case, monkeypatch):
    from scripts import agy_create_redraft as redraft

    original, barrier = coordinator._reserve_run_identity, Barrier(2)
    def racing_reserve(*args, **kwargs):
        barrier.wait(timeout=10)
        return original(*args, **kwargs)
    monkeypatch.setattr(coordinator, "_reserve_run_identity", racing_reserve)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(seed, case) for _ in range(2)]
        results, errors = [], []
        for future in futures:
            try:
                results.append(future.result())
            except ValueError as error:
                errors.append(str(error))
    assert len(results) == len(errors) == 1
    assert results[0]["created_run_ids"] == [redraft.new_run_id(case["campaign"], "ASTRO-TEST")]
    assert len(list(case["runs"].glob("redraft*"))) == 1
    assert len(list((case["queue"] / "runs").glob("*.json"))) == 2
    assert not (case["runs"] / ".exact-run-staging").exists()


def test_public_route_collision_fails_closed(case, monkeypatch):
    original = pipeline._matrix_targets
    write(case["public"], [{"id": "OTHER-PUBLIC", "primaryKeyword": "不同主題",
                           "path": "/articles/astrology/astrology-0001"}])
    def conflicting_targets(*args, **kwargs):
        targets = original(*args, **kwargs)
        targets["ASTRO-TEST"].update(serial="astrology-0001", urlSlug="astrology-0001")
        return targets
    monkeypatch.setattr(pipeline, "_matrix_targets", conflicting_targets)
    with pytest.raises(ValueError, match="公開路徑衝突"):
        seed(case)
    assert not list(case["runs"].glob("redraft*"))


def test_public_change_after_reservation_is_rechecked(case, monkeypatch):
    original = coordinator._reserve_run_identity
    def changed_after_reserve(*args, **kwargs):
        result = original(*args, **kwargs)
        write(case["public"], [{"id": "PUBLIC-EQUIVALENT", "primaryKeyword": "本輪觀察題",
                               "path": "/articles/astrology/astrology-0008"}])
        return result
    monkeypatch.setattr(coordinator, "_reserve_run_identity", changed_after_reserve)
    with pytest.raises(ValueError, match="已公開、等價"):
        seed(case)
    assert not list(case["runs"].glob("redraft*"))
    assert len(list((case["queue"] / "runs").glob("*.json"))) == 1


def test_forged_dangling_receipt_is_not_accepted(case):
    (case["old"] / "brief.json").unlink()
    state = case["state"]
    state["dangling_active_terminalization"] = {
        "before_digest": "0" * 64, "reason": "UNRECOVERABLE_RUN_DIR_MISSING",
        "receipt": "dangling-active-terminalizations/previous-run.json",
    }
    write(coordinator._state_path(state["run_id"], case["queue"]), state)
    write(case["queue"] / state["dangling_active_terminalization"]["receipt"], {"status": "terminalized"})
    with pytest.raises(ValueError):
        seed(case)


def test_successor_directory_without_registry_does_not_get_new_identity(case):
    from scripts import agy_create_redraft as redraft

    run = case["runs"] / redraft.new_run_id(case["campaign"], "ASTRO-TEST")
    write(run / "brief.json", {"保留": "不可改名繞過"})
    before = hashes(run)
    with pytest.raises(ValueError, match="缺 registry"):
        seed(case)
    assert hashes(run) == before
    assert len(list(case["runs"].glob("redraft*"))) == 1


def test_missing_identity_never_falls_through_exact_generic_seed(case):
    state = case["state"]
    state["identity_envelope"] = coordinator._build_identity_envelope("create", "new", ["OTHER-TOPIC"])
    write(coordinator._state_path(state["run_id"], case["queue"]), state)
    with pytest.raises(ValueError):
        seed(case, exact_run_id="not-authorized-redraft")
    assert not (case["runs"] / "not-authorized-redraft").exists()


@pytest.mark.parametrize("status", ["failed", "complete"])
def test_reserved_topic_does_not_block_next_campaign_topic(case, status):
    """已登記題保持封定；原自然sweep須接下一個不同題。"""
    other = case["runs"] / "other-same-topic"
    brief = read(case["old"] / "brief.json")
    brief["run_id"] = other.name
    write(other / "brief.json", brief)
    state = coordinator.register_run(other, case["queue"])
    state["status"] = status
    write(coordinator._state_path(other.name, case["queue"]), state)
    next_old = case["runs"] / "next-previous"
    brief["run_id"] = next_old.name
    brief["articles"][0]["target"]["id"] = "ASTRO-NEXT"
    write(next_old / "brief.json", brief)
    next_state = coordinator.register_run(next_old, case["queue"])
    next_state["status"] = "failed"
    write(coordinator._state_path(next_old.name, case["queue"]), next_state)
    matrix = case["repo"] / pipeline.MATRIX_PLAN
    matrix.write_text(matrix.read_text() + "| 2 | ASTRO-NEXT | 下一個不同觀察題 | 下一題專屬標題 | 下一題具體情境 |\n")
    case["campaign"]["ready"].append({"article_id": "ASTRO-NEXT", "previous_run_id": next_old.name})
    write(case["config"], case["campaign"])
    original = hashes(case["queue"])
    original_other = hashes(other)
    original_old = hashes(case["old"])
    result = seed(case)
    assert result["created"] == 1
    fresh = case["runs"] / result["created_run_ids"][0]
    assert read(fresh / "brief.json")["articles"][0]["target"]["id"] == "ASTRO-NEXT"
    after = hashes(case["queue"])
    assert all(after[name] == digest for name, digest in original.items())
    assert hashes(other) == original_other
    assert hashes(case["old"]) == original_old
