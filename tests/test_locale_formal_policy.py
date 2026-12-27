"""同一正式配置接原seed／cycle／CLI／Runner；正常滿額不叫Writer。"""
import json
from pathlib import Path

import pytest

from scripts.pantheon_locales import MATRIX_LOCALES
from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_gemini_outbox as outbox
from scripts import agy_gemini_runner as runner
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_isolation_quota import _prepare, snapshot_repo
from test_locale_matrix_native_vertical import native_vertical_repo, _fixture_payload
from test_locale_matrix_native_entry import _advance_fixture_main

LOCALES = list(MATRIX_LOCALES)

@pytest.fixture
def locale():return 'en'

def _policy(root,monkeypatch,total=60,locales=LOCALES,state=None):
    p=root/'config/agy_content_locale_policy.json';p.parent.mkdir(exist_ok=True)
    pipeline.write_json(p,{'enabled':True,'daily_total':total,'enabled_locales':list(locales)})
    monkeypatch.setenv('PANTHEON_CONTENT_LOCALE_POLICY_FILE',str(p))
    if state is not None:monkeypatch.setenv('PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT',str(state))
    return p

def test_same_config_is_adjustable_and_missing_or_conflicting_source_rejected(snapshot_repo,tmp_path,monkeypatch):
    root,_=snapshot_repo
    file=_policy(root,monkeypatch,40)
    assert publisher.resolve_locale_policy(root)=={'daily_total':40,'enabled_locales':tuple(LOCALES)}
    pipeline.write_json(file,{'enabled':True,'daily_total':60,'enabled_locales':LOCALES[:3]})
    assert publisher.resolve_locale_policy(root)['enabled_locales']==tuple(LOCALES[:3])
    with pytest.raises(publisher.PublishBlocked):publisher.resolve_locale_policy(root,daily_total=40,enabled_locales=LOCALES)
    file.unlink()
    with pytest.raises(publisher.PublishBlocked):publisher.resolve_locale_policy(root)

def test_formal_register_cannot_bypass_zero_quota_by_omitting_new_keywords(snapshot_repo,tmp_path,monkeypatch):
    root,sha=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    staging=_prepare(root,sha,tmp_path,'formal-zero')
    _policy(root,monkeypatch,0,state=state)
    with pytest.raises(publisher.LocaleQuotaFull):coordinator.register_run(staging,queue,publisher_state_root=state)
    assert not coordinator._state_path('formal-zero',queue).exists()

def test_formal_seed_full_does_not_reserve_or_create_run(snapshot_repo,tmp_path,monkeypatch):
    root,_=snapshot_repo;queue,state,runs=tmp_path/'queue',tmp_path/'state',tmp_path/'runs'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    _policy(root,monkeypatch,0,state=state)
    journal=publisher.MutationJournal(root,publisher.run_git)
    result=coordinator.seed_new_matrix_runs(root,queue,runs,publisher_state_root=state,publisher_journal=journal)
    assert result['created']==0 and result['status']=='daily_limit'
    assert not list((queue/'runs').glob('*.json')) and not list(runs.glob('*/brief.json'))

def test_formal_cycle_full_never_dispatches_writer(native_vertical_repo,tmp_path,monkeypatch):
    root=native_vertical_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    _policy(root,monkeypatch,0,['en'],state);_advance_fixture_main(root)
    def forbidden(*args,**kwargs):raise AssertionError('滿額不得進Writer／provider')
    result=coordinator.cycle_once(queue,repo_root=root,publisher_state_root=state,
        new_matrix_run_root=tmp_path/'runs',tick=forbidden,process=forbidden)
    assert result['failed']==0 and result['new_matrix_sweep']['created']==0
    assert not list((queue/'runs').glob('*.json'))

@pytest.mark.parametrize("exact",[False,True])
def test_disabled_locale_existing_run_is_explicitly_held(native_vertical_repo,tmp_path,monkeypatch,exact):
    root=native_vertical_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    source=pipeline.build_locale_matrix_source(root,'en',publisher.run_git(root,['rev-parse','origin/main'],None).strip())
    brief=pipeline.prepare_matrix_runs(root,'old-enabled',output_root=tmp_path/'runs',limit=1,exact_run_id='old-enabled',
        matrix_source=source,inventory_snapshot=[],as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date())[0]
    original=coordinator.register_run(brief.parent,queue,publisher_state_root=state)
    before=coordinator._state_path(original['run_id'],queue).read_bytes()
    _policy(root,monkeypatch,60,[],state);_advance_fixture_main(root)
    def forbidden(*args,**kwargs):raise AssertionError('停用語系不可dispatch')
    result=coordinator.cycle_once(queue,repo_root=root,publisher_state_root=state,tick=forbidden,process=forbidden,
        exact_run_ids=["old-enabled"] if exact else None)
    if exact:assert result["new_matrix_sweep"] is None
    assert result['held_run_ids']==['old-enabled'] and result['failed']==0
    assert coordinator._state_path(original['run_id'],queue).read_bytes()==before

@pytest.mark.parametrize('disabled',[False,True])
def test_runner_full_or_disabled_yields_before_claim_and_provider(native_vertical_repo,tmp_path,monkeypatch,disabled):
    root=native_vertical_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setenv('PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT',str(state))
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    source=pipeline.build_locale_matrix_source(root,'en',publisher.run_git(root,['rev-parse','origin/main'],None).strip())
    brief=pipeline.prepare_matrix_runs(root,'pending-before-policy',output_root=tmp_path/'runs',limit=1,
        exact_run_id='pending-before-policy',matrix_source=source,inventory_snapshot=[],
        as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date())[0]
    registered=coordinator.register_run(brief.parent,queue,publisher_state_root=state)
    lane=queue/'lanes/new';assert coordinator._advance(queue,registered,outbox.run_pipeline_tick,job_queue_root=lane)=='pending'
    paths=list((lane/'outbox').glob('*.json'));before={p:p.read_bytes() for p in paths};assert len(paths)==1
    _policy(root,monkeypatch,60 if disabled else 0,['ja'] if disabled else ['en'],state)
    def forbidden(*args,**kwargs):raise AssertionError('滿額不應消耗provider')
    result=runner.process_once(lane,generate_json=forbidden,lane='new')
    assert result['status']=='daily_limit'
    assert {p:p.read_bytes() for p in paths}==before
    assert not list((lane/'processing').glob('*.json')) and not list((lane/'failed').glob('*.json'))
    _policy(root,monkeypatch,4,['en'],state)
    def allowed(role,model,prompt,schema):return _fixture_payload('en')
    assert runner.process_once(lane,generate_json=allowed,lane='new')['status']=='processed'


def test_versioned_single_file_enables_all_old_callers_without_environment_override(snapshot_repo,tmp_path,monkeypatch):
    root,sha=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    staging=_prepare(root,sha,tmp_path,'auto-policy-zero')
    file=root/'config/agy_content_locale_policy.json';file.parent.mkdir(exist_ok=True)
    pipeline.write_json(file,{'enabled':True,'daily_total':0,'enabled_locales':LOCALES})
    monkeypatch.delenv('PANTHEON_CONTENT_LOCALE_POLICY_FILE',raising=False)
    assert publisher.resolve_locale_policy(root)['daily_total']==0
    with pytest.raises(publisher.LocaleQuotaFull):coordinator.register_run(staging,queue,publisher_state_root=state)
    pipeline.write_json(file,{'enabled':False,'daily_total':0,'enabled_locales':LOCALES})
    assert publisher.resolve_locale_policy(root) is None
    assert coordinator.register_run(staging,queue,publisher_state_root=state)['status']=='active'


def test_empty_enabled_locales_stops_normally_without_operator_event(snapshot_repo,tmp_path,monkeypatch):
    root,_=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    _policy(root,monkeypatch,60,[],state)
    def forbidden(*args,**kwargs):raise AssertionError('停收不應發operator事件')
    result=publisher.publish_continuous_tick(root,queue,state,push=True,run_tests=False,release_gate=False,alert_sender=forbidden)
    assert result['status']=='daily_limit' and not publisher._unresolved_push_path(state).exists()


def test_configured_total_is_not_still_capped_by_legacy_300(snapshot_repo,tmp_path,monkeypatch):
    from test_locale_isolation_quota import _published
    root,_=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    file=root/'config/agy_content_locale_policy.json';file.parent.mkdir(exist_ok=True)
    pipeline.write_json(file,{'enabled':True,'daily_total':400,'enabled_locales':['en']})
    monkeypatch.delenv('PANTHEON_CONTENT_LOCALE_POLICY_FILE',raising=False)
    for index in range(300):_published(queue,state,f'prior-{index}',f'OLD-{index}','en')
    def forbidden(*args,**kwargs):raise AssertionError('不能沿舊300寫事故')
    result=publisher.publish_continuous_tick(root,queue,state,push=True,run_tests=False,release_gate=False,alert_sender=forbidden)
    assert result['status']=='idle' and result['daily_articles']==300 and result['per_locale_limit']==400


def test_existing_translation_drains_before_same_locale_native_without_new_queue(snapshot_repo,tmp_path,monkeypatch):
    """原queue／ledger的排空准入證據；不冒稱本例執行provider或Git發布。"""
    root,sha=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    _policy(root,monkeypatch,40,['en','ja'],state)
    rid='old-translation';run=tmp_path/'retained'/rid
    brief={'run_id':rid,'mode':'translate_existing','lane':'i18n-new',
           'articles':[{'source_article_id':'OLD','locale':'en'}]}
    envelope=coordinator._identity_envelope_from_brief(brief)
    record={'run_id':rid,'run_dir':str(run),'status':'active','mode':'translate_existing',
            'lane':'i18n-new','locale':'en','identity_envelope':envelope}
    pipeline.write_json(run/'brief.json',brief)
    path=coordinator._state_path(rid,queue);pipeline.write_json(path,record)
    frozen=path.read_bytes();publisher.assert_locale_dispatch(root,queue,state,record)
    def admission(slots,**kwargs):
        journal=publisher.MutationJournal(root,publisher.run_git)
        with journal.state_scope(state):
            return publisher.assert_locale_quota(journal,queue,state,slots,
                daily_total=40,enabled_locales=['en','ja'],**kwargs)
    with pytest.raises(publisher.LocaleQuotaFull,match='legacy_drain'):
        admission([('en','NATIVE')])
    assert not admission([('ja','OTHER')])['legacy_in_flight']['ja']
    usage=admission([('en','OLD')],publishing=True,existing_release=True)
    assert usage['legacy_in_flight']['en']==[rid] and path.read_bytes()==frozen
    record.update(status='complete',result={'candidate':str(run/'candidate.json')});pipeline.write_json(path,record)
    pipeline.write_json(run/'candidate.json',{'run_id':rid,'mode':'translate_existing',
        'articles':[{'article_id':'OLD:en','source_article_id':'OLD','locale':'en'}]})
    ledger=publisher._load_ledger(state)
    ledger['translation_published_runs'].append({'run_id':rid,'article_id':'OLD','locale':'en','lane':'i18n-new','version':'0.0.1','commit_sha':'a'*40,
        'published_at':publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).isoformat()})
    pipeline.write_json(publisher._ledger_path(state),ledger)
    # 舊工作從原ledger結清；沒有清queue／重派／新增reservation帳。
    assert admission([('en','NATIVE')])['published']['en']==1 and path.exists()
    usage=publisher.locale_daily_quota_usage(root,queue,state,
        publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat(),daily_total=40,enabled_locales=['en','ja'])
    assert usage['published']['en']==1 and not usage['legacy_in_flight']['en']
