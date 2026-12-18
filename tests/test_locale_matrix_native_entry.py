from __future__ import annotations

import json
import threading
from contextlib import nullcontext
from pathlib import Path

import pytest

from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_content_publisher as publisher
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_matrix_native_vertical import native_vertical_repo, _git, ROW_ID


@pytest.mark.parametrize("formal_policy", [False, True])
@pytest.mark.parametrize("locale", ["en", "ja", "ko"])
def test_normal_seed_uses_locale_matrix_and_does_not_reseed_active_locale(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str, formal_policy: bool,
) -> None:
    """正常seed入口消費真Git approved fixture；不執行provider或重做垂直鏈。"""
    actor = native_vertical_repo
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", actor)
    policy = actor / "config/agy_content_locale_policy.json"
    policy.parent.mkdir(exist_ok=True)
    policy.write_text(json.dumps({"enabled": formal_policy, "daily_total": 60, "enabled_locales": [locale]}))
    monkeypatch.setenv("PANTHEON_CONTENT_LOCALE_POLICY_FILE", str(policy))
    _advance_fixture_main(actor)
    commit = _git(actor, "rev-parse", "origin/main")
    source = pipeline.build_locale_matrix_source(actor, locale, commit)
    assert [row["id"] for row in pipeline.load_pinned_locale_matrix_rows(actor, source)] == [ROW_ID]
    queue, runs, state_root = tmp_path / "queue", tmp_path / "runs", tmp_path / "publisher-state"
    result = coordinator.seed_new_matrix_runs(
        actor, queue, runs, locales=[locale], publisher_state_root=state_root,
        min_active_runs=1, max_new_runs=1,
    )
    assert result["created"] == 1
    states = list((queue / "runs").glob("*.json"))
    assert len(states) == 1
    state = json.loads(states[0].read_text())
    brief = json.loads((Path(state["run_dir"]) / "brief.json").read_text())
    assert state["create_input"]["source"] == source
    assert brief["source"] == source and brief["mode"] == "create"
    assert brief["articles"][0]["matrix"]["id"] == ROW_ID
    before = {path: path.read_bytes() for path in (states[0], Path(state["run_dir"]) / "brief.json")}
    source_reads, quota_source_reads, scans = [], [], []
    original_source = pipeline.build_locale_matrix_source
    original_usage = publisher.locale_daily_quota_usage
    original_inventory = pipeline._registry_inventory
    in_quota = False

    def observe_source(*args, **kwargs):
        source_reads.append(True)
        return original_source(*args, **kwargs)

    def observe_usage(*args, **kwargs):
        nonlocal in_quota
        before_count = len(source_reads)
        in_quota = True
        try:
            usage = original_usage(*args, **kwargs)
        finally:
            in_quota = False
        quota_source_reads.append(len(source_reads) - before_count)
        return usage

    def forbidden_scan(*args, **kwargs):
        # 配額身分／題目可用性驗證仍走原入口；僅禁止額滿後新增的取題掃描。
        if in_quota:
            return original_inventory(*args, **kwargs)
        scans.append(True)
        raise AssertionError("滿佇列不得掃描 registry")

    monkeypatch.setattr(pipeline, "build_locale_matrix_source", observe_source)
    monkeypatch.setattr(publisher, "locale_daily_quota_usage", observe_usage)
    monkeypatch.setattr(pipeline, "_registry_inventory", forbidden_scan)
    again = coordinator.seed_new_matrix_runs(
        actor, queue, runs, locales=[locale], publisher_state_root=state_root,
        min_active_runs=1, max_new_runs=1,
    )
    assert scans == []
    assert len(source_reads) == sum(quota_source_reads)
    assert again["locales"][0]["status"] == "active_floor_met"
    assert again["created"] == 0
    assert len(list((queue / "runs").glob("*.json"))) == 1
    assert {path: path.read_bytes() for path in before} == before
    # 指名 run 的入口仍須驗證來源，不受自動補件的 active floor 阻擋。
    with pytest.raises(AssertionError, match="滿佇列不得掃描 registry"):
        coordinator.seed_new_matrix_runs(
            actor, queue, runs, locales=[locale], publisher_state_root=state_root,
            min_active_runs=1, max_new_runs=1, exact_run_id="exact-floor-probe",
        )


def _advance_fixture_main(actor: Path) -> str:
    """只前進私有Git與本機bare origin，不對外push。"""
    _git(actor, "add", ".")
    _git(actor, "commit", "-qm", "LM05 normal entry metadata fixture")
    commit = _git(actor, "rev-parse", "HEAD")
    origin = Path(_git(actor, "remote", "get-url", "origin"))
    _git(origin, "fetch", str(actor), "main:main")
    _git(actor, "fetch", "origin", "main")
    return commit


def _approve_locale_fixture(actor: Path, locale: str) -> None:
    from test_locale_matrix_native_vertical import MATRIX_ROOT, _fixture_payload, _remove_fixture_topic
    _remove_fixture_topic(actor, locale)
    row = json.loads((actor / MATRIX_ROOT / "content-matrix-v2.json").read_text())["rows"][0]
    article = _fixture_payload(locale)["articles"][0]
    row.update(primaryKeyword=article["primaryKeyword"], title=article["title"], intent=article["description"])
    row.pop("legacyArticleIds", None)
    row.pop("legacyHoldArticleIds", None)
    directory = actor / MATRIX_ROOT.with_name(locale)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cluster_plan.md").write_text(
        f'| P1 | {ROW_ID} | {row["primaryKeyword"]} | {row["title"]} | informational |\n', encoding="utf-8")
    (directory / "content-matrix-v2.json").write_text(
        json.dumps({"schemaVersion": "content-matrix-v2.0", "total": 1, "rows": [row]}), encoding="utf-8")


@pytest.mark.parametrize("locale", ["en"])
@pytest.mark.parametrize("max_new_runs", [1, 2])
def test_locale_list_keeps_same_row_ids_and_active_quota_separate(
    native_vertical_repo: Path, tmp_path: Path, locale: str, max_new_runs: int,
) -> None:
    actor = native_vertical_repo
    _approve_locale_fixture(actor, "ja")
    _advance_fixture_main(actor)
    queue, runs, state = tmp_path / "queue", tmp_path / "runs", tmp_path / "publisher-state"
    results = [coordinator.seed_new_matrix_runs(actor, queue, runs, locales=["en", "ja"],
               publisher_state_root=state, min_active_runs=1, max_new_runs=max_new_runs) for _ in range(3)]
    assert [result["created"] for result in results] == ([1, 1, 0] if max_new_runs == 1 else [2, 0, 0])
    states = [json.loads(path.read_text()) for path in (queue / "runs").glob("*.json")]
    assert {item["create_input"]["source"]["locale"] for item in states} == {"en", "ja"}
    assert {tuple(item["identity_envelope"]["article_ids"]) for item in states} == {(ROW_ID,)}


@pytest.mark.parametrize("locale", ["en"])
def test_missing_approved_locale_reports_itself_and_ready_locale_continues(
    native_vertical_repo: Path, tmp_path: Path, locale: str,
) -> None:
    result = coordinator.seed_new_matrix_runs(
        native_vertical_repo, tmp_path / "queue", tmp_path / "runs", locales=["ja", "en"],
        publisher_state_root=tmp_path / "publisher-state", min_active_runs=1,
    )
    assert result["created"] == 1
    assert result["locales"][0]["locale"] == "ja"
    assert result["locales"][0]["status"] == "unavailable" and result["locales"][0]["error"]
    assert result["locales"][1]["locale"] == "en" and result["locales"][1]["created"] == 1


@pytest.mark.parametrize("locale", ["en"])
def test_normal_entry_uses_latest_main_metadata_and_explicit_native_serial(
    native_vertical_repo: Path, tmp_path: Path, locale: str,
) -> None:
    from scripts import agy_multilingual_pipeline as multilingual
    from test_locale_matrix_native_vertical import MATRIX_ROOT
    actor = native_vertical_repo
    old = _git(actor, "rev-parse", "HEAD")
    matrix_path = actor / MATRIX_ROOT / "content-matrix-v2.json"
    payload = json.loads(matrix_path.read_text())
    next_row = {**payload["rows"][0], "id": "LM05-ENTRY-NEXT", "primaryKeyword": "Aries collaboration checklist",
                "title": "Aries collaboration checklist for work"}
    payload["rows"].append(next_row)
    payload["total"] = 2
    matrix_path.write_text(json.dumps(payload), encoding="utf-8")
    multilingual._write_locale_records(actor, "existing-native-fixture", [{
        "runId": "existing-native-fixture", "articleId": ROW_ID, "origin": "native", "locale": "en",
        "canonicalPath": "/en/articles/astrology/entry-published", "serial": "astrology-9000",
        "slug": "entry-published", "title": "Published fixture metadata", "primaryKeyword": "Aries career",
    }])
    latest = _advance_fixture_main(actor)
    _git(actor, "checkout", "--detach", old)
    queue = tmp_path / "queue"
    result = coordinator.seed_new_matrix_runs(actor, queue, tmp_path / "runs", locales=["en"],
               publisher_state_root=tmp_path / "publisher-state", min_active_runs=1)
    assert result["created"] == 1
    state = json.loads(next((queue / "runs").glob("*.json")).read_text())
    brief = json.loads((Path(state["run_dir"]) / "brief.json").read_text())
    assert state["create_input"]["source"]["commit_sha"] == latest
    assert brief["articles"][0]["target"]["id"] == "LM05-ENTRY-NEXT"
    assert brief["articles"][0]["target"]["serial"] == "astrology-9001"
    assert _git(actor, "rev-parse", "HEAD") == old


@pytest.mark.parametrize("locale", ["en"])
def test_exact_entry_borrows_original_view_journal_before_activation(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str,
) -> None:
    from scripts import agy_content_publisher as publisher
    state_root = tmp_path / "publisher-state"
    with publisher._isolated_transaction_worktree(native_vertical_repo, state_root) as view:
        journal = publisher.MutationJournal(view, publisher.run_git)
        with journal.state_scope(state_root) as admitted:
            assert admitted
            held = journal._locks
            def no_extra_view(*args, **kwargs):
                pytest.fail("borrowed entry must not open a second view")
            monkeypatch.setattr(publisher, "_isolated_transaction_worktree", no_extra_view)
            result = coordinator.seed_new_matrix_runs(view, tmp_path / "queue", tmp_path / "runs", locales=["en"],
                exact_run_id="native-entry-exact", publisher_journal=journal)
            assert result["created_run_ids"] == ["native-entry-exact"]
            assert journal._scope_active and journal._locks is held
            state = json.loads(coordinator._state_path("native-entry-exact", tmp_path / "queue").read_text())
            assert state["status"] == "active" and state["create_input"]["source"]["locale"] == "en"


@pytest.mark.parametrize("locale", ["en"])
def test_prepare_matrix_cli_selects_locale_with_stable_output_root(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, locale: str,
) -> None:
    import sys
    monkeypatch.setattr(sys, "argv", ["agy_seo_copy_pipeline.py", "--repo-root", str(native_vertical_repo),
        "prepare-matrix", "--locale", "en", "--publisher-state-root", str(tmp_path / "publisher-state"),
        "--exact-run-id", "cli-en-entry", "--limit", "1"])
    capsys.readouterr()
    assert pipeline.main() == 0
    result = json.loads(capsys.readouterr().out)
    run = Path(result["runs"][0])
    assert run.is_dir() and run.is_relative_to(native_vertical_repo)
    brief = json.loads((run / "brief.json").read_text())
    assert brief["run_id"] == "cli-en-entry" and brief["source"]["locale"] == "en"


@pytest.mark.parametrize("locale", ["en"])
def test_cycle_sweep_forwards_locale_and_emits_existing_writer_request(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str,
) -> None:
    from scripts import agy_gemini_outbox as outbox
    actor = native_vertical_repo
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", actor)
    queue = tmp_path / "queue"
    import sys
    monkeypatch.setattr(sys, "argv", ["agy_gemini_coordinator.py", "--repo-root", str(actor),
        "--queue-root", str(queue), "--publisher-state-root", str(tmp_path / "publisher-state"),
        "--new-matrix-sweep", "--new-matrix-locales", "en", "cycle"])
    args = coordinator.parse_args()
    assert args.new_matrix_locales == ["en"]
    def no_provider_process(*args, **kwargs):
        return {"status": "idle"}
    result = coordinator.cycle_once(
        queue, repo_root=actor, new_matrix_sweep=args.new_matrix_sweep, new_matrix_locales=args.new_matrix_locales,
        new_matrix_run_root=tmp_path / "runs", publisher_state_root=tmp_path / "publisher-state",
        new_matrix_min_active_runs=1, new_only=True, lane_mode=True,
        tick=outbox.run_pipeline_tick, process=no_provider_process,
    )
    assert result["new_matrix_sweep"]["created"] == 1
    requests = list((queue / "lanes/new/outbox").glob("*.json"))
    assert len(requests) == 1
    request = json.loads(requests[0].read_text())
    assert request["role"] == "writer" and '"language": "English"' in request["prompt"]
    state = json.loads(next((queue / "runs").glob("*.json")).read_text())
    assert state["create_input"]["source"]["locale"] == "en"


@pytest.mark.parametrize("locale", ["en"])
def test_default_chinese_seed_keeps_its_quota_after_native(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str,
) -> None:
    """M2原反例：只隔離無關campaign，真取題／metadata／helper預設均保留。"""
    actor = native_vertical_repo
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", actor)
    monkeypatch.setattr(coordinator.create_redraft, "load_campaign", lambda _: None)
    baseline = coordinator.seed_new_matrix_runs(actor, tmp_path / "baseline-queue", tmp_path / "baseline-runs", min_active_runs=1)
    queue, runs = tmp_path / "mixed-queue", tmp_path / "mixed-runs"
    native = coordinator.seed_new_matrix_runs(actor, queue, runs, locales=["en"],
        publisher_state_root=tmp_path / "publisher-state", min_active_runs=1)
    after = coordinator.seed_new_matrix_runs(actor, queue, runs, min_active_runs=1)
    print(json.dumps({"baseline": baseline, "native": native, "default_chinese": after, "provider_used": False}))
    assert baseline["created"] == native["created"] == after["created"] == 1
    assert coordinator._active_count_by_mode(queue, "create") == 2
    assert coordinator._active_count_by_mode(queue, "create", locale="en") == 1
    assert coordinator._active_count_by_mode(queue, "create", locale="zh-TW") == 1
    assert coordinator.seed_new_matrix_runs(actor, queue, runs, min_active_runs=1)["created"] == 0


def test_locale_seed_yields_to_publisher_and_retries_after_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """原真 flock 忙時取題不排隊；不改queue，下一輪仍沿原入口。"""
    actor, queue, state = tmp_path / "actor", tmp_path / "queue", tmp_path / "state"
    actor.mkdir(); queue.mkdir()
    _git(actor, "init", "-q")
    monkeypatch.setattr(publisher, "_isolated_transaction_worktree", lambda *a, **k: nullcontext(actor))
    monkeypatch.setattr(coordinator, "_validate_formal_runtime", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_locale_matrix_git", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(pipeline, "build_locale_matrix_source", lambda root, locale, commit: {"locale": locale})
    monkeypatch.setattr(pipeline, "_registry_inventory", lambda *a, **k: [])
    monkeypatch.setattr(pipeline, "load_pinned_locale_matrix_rows", lambda *a, **k: [])
    monkeypatch.setattr(coordinator, "_active_count_by_mode", lambda *a, **k: 0)
    monkeypatch.setattr(coordinator, "_registered_article_ids_by_mode", lambda *a, **k: set())
    finished = threading.Event()
    results, errors = [], []
    def seed():
        try:
            results.append(coordinator.seed_new_matrix_runs(actor, queue, tmp_path / "runs",
                locales=["zh-TW", "en"], publisher_state_root=state))
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()
    with publisher.MutationJournal(actor, publisher.run_git).state_scope(state) as admitted:
        assert admitted
        worker = threading.Thread(target=seed, daemon=True)
        worker.start()
        yielded_while_publisher_held_lock = finished.wait(1)
        assert not list(queue.iterdir())
    worker.join(5)
    assert not worker.is_alive() and not errors, errors
    assert yielded_while_publisher_held_lock, "取題不可排隊到Publisher釋鎖才返回"
    assert results == [{"status": "busy", "created": 0, "created_run_ids": []}]
    assert not list(queue.iterdir())
    seed()
    assert not errors and results[-1]["status"] == "idle"
    assert [item["status"] for item in results[-1]["locales"]] == ["backlog_empty", "backlog_empty"]
