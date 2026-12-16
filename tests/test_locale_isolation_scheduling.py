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
