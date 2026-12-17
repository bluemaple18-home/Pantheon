"""沿原Coordinator驗語系分組與讓位，不執行外部模型。"""
from datetime import date
import json
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_matrix_snapshot import snapshot_repo, _commit

LOCALES = ("zh-TW", "en", "ja", "ko")


def _register(root, sha, tmp, queue, state, locale, suffix="first", second=False):
    source=pipeline.build_locale_matrix_source(root,locale,sha)
    run=f"isolated-{locale}-{suffix}"
    path=pipeline.prepare_matrix_runs(root,run,output_root=tmp/'runs',limit=1,exact_run_id=run,
        max_articles_per_run=1,matrix_source=source,inventory_snapshot=[],as_of_date=date(2026,12,15),
        exclude_ids={'TOPIC-FIRST'} if second else set())[0]
    return coordinator.register_run(path.parent,queue,publisher_state_root=state)


def test_new_lane_groups_all_locales_without_legacy_break_or_return(snapshot_repo,tmp_path,monkeypatch):
    root,sha=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    for locale in LOCALES:_register(root,sha,tmp_path,queue,state,locale)
    _register(root,sha,tmp_path,queue,state,'en','second',second=True)
    active=coordinator._active_states(queue)
    # 舊caller仍是一條new lane；顯式語系caller才逐語系推進，無新服務或cursor。
    assert len(coordinator._select_lane_states(active,set(),queue))==1
    selected=coordinator._select_lane_states(active,set(),queue,new_matrix_locales=LOCALES)
    assert [s['create_input']['source']['locale'] for s in selected]==list(LOCALES)
    assert sum(s['run_id']=='isolated-en-first' for s in selected)==1
    assert all(s['run_id']!='isolated-en-second' for s in selected)


def test_failed_locale_does_not_prevent_other_locale_cycle_progress(snapshot_repo,tmp_path,monkeypatch):
    root,_=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    # 原lane模式要求實際legacy cutoff；fixture提供足量空正文metadata，不降低產品閘門。
    items=[dict(id=f'LEGACY-{i}',slug=f'legacy-fixture-{i:04d}',path=f'/articles/tarot/legacy-fixture-{i:04d}',
                primaryKeyword=f'legacy fixture {i}',title=f'legacy fixture {i}')
           for i in range(publisher.LEGACY_ARTICLE_COUNT_CUTOFF)]
    (root/'app/web/static/article-registry.js').write_text(
        'const rows='+json.dumps(items)+'; export const listArticleRecords=()=>rows; export const getArticlePath=r=>r.path;')
    sha=_commit(root,'private legacy metadata fixture; no body or formal approval')
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    for locale in LOCALES:_register(root,sha,tmp_path,queue,state,locale)
    seen=[]
    def external_stage(run_dir,queue_root):
        brief=json.loads((run_dir/'brief.json').read_text());locale=brief['source']['locale'];seen.append(locale)
        if locale=='en':raise RuntimeError('isolated writer failure')
        return {'isolated_stage':'complete','locale':locale}
    result=coordinator.cycle_once(queue,repo_root=root,lane_mode=True,new_matrix_locales=LOCALES,tick=external_stage)
    assert seen==list(LOCALES)
    assert result['failed']==1 and result['complete']==3
    assert len(coordinator._active_states(queue))==0


def test_completed_first_locale_yields_next_seed_even_with_cycle_limit_one(snapshot_repo,tmp_path,monkeypatch):
    root,sha=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    journal=publisher.MutationJournal(root,publisher.run_git)
    first=coordinator.seed_new_matrix_runs(root,queue,tmp_path/'runs',locales=['en','ja'],
        publisher_state_root=state,publisher_journal=journal,min_active_runs=1,max_new_runs=1)
    assert first['created']==1
    rid=first['created_run_ids'][0];path=coordinator._state_path(rid,queue);old=json.loads(path.read_text())
    assert old['create_input']['source']['locale']=='en'
    old['status']='failed';pipeline.write_json(path,old)
    second=coordinator.seed_new_matrix_runs(root,queue,tmp_path/'runs',locales=['en','ja'],
        publisher_state_root=state,publisher_journal=journal,min_active_runs=1,max_new_runs=1)
    assert second['created']==1
    new=json.loads(coordinator._state_path(second['created_run_ids'][0],queue).read_text())
    assert new['create_input']['source']['locale']=='ja'


@pytest.mark.parametrize("locale,request_exists", [("en", False), ("ko", True)])
def test_quota_race_keeps_original_run_for_next_cycle(snapshot_repo, tmp_path, monkeypatch, locale, request_exists):
    """外層准入後的暫時阻擋，下一正常週期接回同一原請求。"""
    from scripts import agy_gemini_outbox as outbox
    from test_locale_formal_policy import _policy

    root, _ = snapshot_repo
    queue, state = tmp_path / "queue", tmp_path / "state"
    items = [dict(id=f"LEGACY-{i}", slug=f"legacy-{i:04d}", path=f"/articles/tarot/legacy-{i:04d}",
                  primaryKeyword=f"legacy fixture {i}", title=f"legacy fixture {i}")
             for i in range(publisher.LEGACY_ARTICLE_COUNT_CUTOFF)]
    (root / "app/web/static/article-registry.js").write_text(
        "const rows=" + json.dumps(items) + "; export const listArticleRecords=()=>rows; export const getArticlePath=r=>r.path;")
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    _policy(root, monkeypatch, 60, LOCALES, state)
    sha = _commit(root, "private cycle quota fixture; no provider")
    original = _register(root, sha, tmp_path, queue, state, locale)
    lane = queue / "lanes/new"
    if request_exists:
        assert coordinator._advance(queue, original, outbox.run_pipeline_tick, job_queue_root=lane) == "pending"
    before = json.loads(coordinator._state_path(original["run_id"], queue).read_text())
    brief = Path(before["run_dir"]) / "brief.json"
    brief_bytes = brief.read_bytes()
    attempts = Path(before["run_dir"]) / "attempts"
    attempt_before = {f.relative_to(attempts).as_posix(): f.read_bytes() for f in attempts.rglob("*.json")}
    original_dispatch = publisher.assert_locale_dispatch
    calls = 0

    def dispatch_with_one_race(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise publisher.LocaleQuotaFull("publisher busy; retain queued work")
        return original_dispatch(*args, **kwargs)

    monkeypatch.setattr(publisher, "assert_locale_dispatch", dispatch_with_one_race)
    options = dict(repo_root=root, publisher_state_root=state, new_matrix_run_root=tmp_path / "runs",
                   new_matrix_max_new_runs_per_cycle=0, tick=outbox.run_pipeline_tick,
                   process=lambda *args, **kwargs: {"status": "idle"})
    first = coordinator.cycle_once(queue, **options)
    after_wait = json.loads(coordinator._state_path(original["run_id"], queue).read_text())
    assert first["failed"] == 0
    assert after_wait["status"] == "active"
    assert after_wait.get("last_job_id") == before.get("last_job_id")
    assert {f.relative_to(attempts).as_posix(): f.read_bytes() for f in attempts.rglob("*.json")} == attempt_before
    second = coordinator.cycle_once(queue, **options)
    assert second["failed"] == 0
    resumed = json.loads(coordinator._state_path(original["run_id"], queue).read_text())
    assert resumed["status"] == "active"
    if request_exists:
        assert resumed["last_job_id"] == before["last_job_id"]
    else:
        assert before.get("last_job_id") is None and resumed["last_job_id"]
    requests = list((lane / "outbox").glob("*.json"))
    assert len(requests) == 1 and requests[0].stem == resumed["last_job_id"]
    assert brief.read_bytes() == brief_bytes
    coordinator.cycle_once(queue, **options)
    assert list((lane / "outbox").glob("*.json")) == requests


def test_unknown_authority_stays_failed_after_advance(snapshot_repo, tmp_path, monkeypatch):
    """未知原件不是暫時配額等待，不得由新分支復活。"""
    root, sha = snapshot_repo
    queue, state = tmp_path / "queue", tmp_path / "state"
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    original = _register(root, sha, tmp_path, queue, state, "en")

    def unknown_owner(*args):
        raise publisher.PublishBlocked("unknown native owner")

    assert coordinator._advance(queue, original, unknown_owner) == "failed"
    saved = json.loads(coordinator._state_path(original["run_id"], queue).read_text())
    assert saved["status"] == "failed" and saved["error_type"] == "PublishBlocked"
    assert not coordinator._active_states(queue)
