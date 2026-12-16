"""正式配置真Native發文及原handoff中斷恢復；origin只在隔離tmp。"""
import json
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_integration_regressions import candidates, locale
from test_locale_matrix_native_vertical import native_vertical_repo
from test_locale_matrix_native_entry import _advance_fixture_main
from test_locale_formal_policy import snapshot_repo


@pytest.mark.parametrize('interrupt',[False,True])
def test_single_formal_configuration_reaches_real_publish_and_crash_recovery(candidates,monkeypatch,interrupt):
    root,queue,state,runs=candidates
    policy=root/'config/agy_content_locale_policy.json'
    pipeline.write_json(policy,{'enabled':True,'daily_total':40,'enabled_locales':['en','ja']})
    monkeypatch.delenv('PANTHEON_CONTENT_LOCALE_POLICY_FILE',raising=False)
    monkeypatch.setenv('PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT',str(state))
    _advance_fixture_main(root)
    origin=publisher.run_git(root,['remote','get-url','origin'],None).strip()
    assert Path(origin).is_absolute() and Path(origin).is_relative_to(root.parent)
    original_git=publisher.run_git;seen=[]
    # 原host HTTP smoke另有既有測試；本例只驗本機Git交接，不接觸公開站點。
    original_checked=publisher._run_checked
    def checked_command(repo,args,**kwargs):
        if args and args[-1]=='scripts/verify_host_canonical.py':return None
        return original_checked(repo,args,**kwargs)
    import inspect
    original_stage=publisher._stage_commit_tag_push
    assert 'checked_runner' in inspect.signature(original_stage).parameters
    def stage_with_isolated_http(*args,**kwargs):
        return original_stage(*args,**kwargs,checked_runner=checked_command)
    monkeypatch.setattr(publisher,'_stage_commit_tag_push',stage_with_isolated_http)
    def checked_git(repo,args,input_text=None):
        if args and args[0]=='push':
            control=json.loads(publisher._unresolved_push_path(state).read_text())
            assert control['publication_mode']=='independent_locales'
            seen.append(control['candidate_sha'])
        return original_git(repo,args,input_text)
    canonical=publisher._publication_records
    if interrupt:
        def fail_after_remote(*args,**kwargs):raise RuntimeError('isolated crash after successful local remote push')
        monkeypatch.setattr(publisher,'_publication_records',fail_after_remote)
        with pytest.raises(publisher.PushOutcomeUnknown,match='requires reconciliation') as failure:
            publisher.publish_continuous_tick(root,queue,state,push=True,run_tests=False,release_gate=False,git=checked_git)
        assert isinstance(failure.value.__cause__,RuntimeError) and 'isolated crash after successful local remote push' in str(failure.value.__cause__)
        control=json.loads(publisher._unresolved_push_path(state).read_text())
        assert control['publication_mode']=='independent_locales' and seen==[control['candidate_sha']]
        assert not publisher._load_ledger(state)['published_runs']
        monkeypatch.setattr(publisher,'_publication_records',canonical)
        def forbidden_config(*args,**kwargs):raise AssertionError('補帳不可拿目前配置重造歷史')
        with monkeypatch.context() as local:
            local.setattr(publisher,'resolve_locale_policy',forbidden_config)
            result=publisher._reconcile_unresolved_push(root,state,original_git,queue_root=queue)
            assert result['status']=='PUSH_OUTCOME_RECONCILED'
    else:
        def no_alert(*args,**kwargs):raise AssertionError('正常日量或成功不得寫operator事故')
        result=publisher.publish_continuous_tick(root,queue,state,push=True,run_tests=False,
            release_gate=False,git=checked_git,alert_sender=no_alert)
        assert result['status']=='PUBLISHED' and result['daily_articles']==1
    entries=publisher._load_ledger(state)['published_runs']
    assert len(entries)==1 and entries[0]['run_id']=='worker-en'
    assert entries[0]['translation_seed_status']=='not_required'
    assert entries[0]['publication_mode']=='independent_locales' and not entries[0]['translation_run_ids']
    assert not publisher._unresolved_push_path(state).exists()
    assert json.loads((Path(runs['en']['run_dir'])/'brief.json').read_text())['run_id']=='worker-en'
    # 舊／未配置補派路徑也不能再建立此篇翻譯；在原件不變下停用目前配置投影以驗歷史entry。
    with monkeypatch.context() as local:
        local.setattr(publisher,'resolve_locale_policy',lambda *a,**k:None)
        local.setattr(multilingual,'enqueue_article_translations',lambda *a,**k:pytest.fail('不應補派已免除的翻譯'))
        journal=publisher.MutationJournal(root,original_git)
        with journal.state_scope(state):
            assert publisher._seed_pending_translations(root,queue,state,publisher_journal=journal)==[]
    if not interrupt:
        before=publisher._ledger_path(state).read_bytes()
        cursor=(state/'continuous-publisher-attempt.json').read_bytes()
        dry=publisher.publish_continuous_tick(root,queue,state,dry_run=True,push=False,run_tests=False,release_gate=False)
        assert dry['status']=='dry-run'
        assert publisher._ledger_path(state).read_bytes()==before
        assert (state/'continuous-publisher-attempt.json').read_bytes()==cursor
        pipeline.write_json(policy,{'enabled':True,'daily_total':0,'enabled_locales':['en','ja']})
        full=publisher.publish_continuous_tick(root,queue,state,push=True,run_tests=False,release_gate=False,alert_sender=no_alert)
        assert full['status']=='daily_limit' and publisher._ledger_path(state).read_bytes()==before


def test_pending_translation_waiver_preserves_sent_work_and_is_not_faked_seeded(snapshot_repo,tmp_path,monkeypatch):
    root,_=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    file=root/'config/agy_content_locale_policy.json';file.parent.mkdir(exist_ok=True)
    pipeline.write_json(file,{'enabled':True,'daily_total':60,'enabled_locales':['en','ja','ko','zh-TW']})
    monkeypatch.delenv('PANTHEON_CONTENT_LOCALE_POLICY_FILE',raising=False)
    ledger=publisher._load_ledger(state)
    old={'run_id':'old-source','article_ids':['OLD'],'translation_seed_status':'pending',
         'translation_run_ids':['already-sent'],'translation_seed_errors':[{'error_type':'fixture_pending'}]}
    ledger['published_runs'].append(old);pipeline.write_json(publisher._ledger_path(state),ledger)
    payload=queue/'lanes/i18n-new/outbox/already-sent.json';pipeline.write_json(payload,{'fixture':'原已送工作原件'})
    before=payload.read_bytes()
    monkeypatch.setattr(multilingual,'enqueue_article_translations',lambda *a,**k:pytest.fail('不得建立新翻譯義務'))
    journal=publisher.MutationJournal(root,publisher.run_git)
    with journal.state_scope(state):
        assert publisher._seed_pending_translations(root,queue,state,publisher_journal=journal)==[]
    actual=publisher._load_ledger(state)['published_runs'][0]
    assert actual['translation_seed_status']=='not_required' and actual['translation_seed_previous_status']=='pending'
    assert actual['translation_seed_policy']=='independent_locales'
    assert actual['translation_run_ids']==old['translation_run_ids'] and actual['translation_seed_errors']==old['translation_seed_errors']
    assert payload.read_bytes()==before
    frozen=publisher._ledger_path(state).read_bytes()
    with journal.state_scope(state):assert publisher._seed_pending_translations(root,queue,state,publisher_journal=journal)==[]
    assert publisher._ledger_path(state).read_bytes()==frozen


def test_old_pinned_ready_run_yields_when_current_own_topic_is_held(candidates,monkeypatch):
    root,queue,state,runs=candidates
    policy=root/'config/agy_content_locale_policy.json'
    pipeline.write_json(policy,{'enabled':True,'daily_total':40,'enabled_locales':['en','ja']})
    monkeypatch.delenv('PANTHEON_CONTENT_LOCALE_POLICY_FILE',raising=False)
    matrix=root/'artifacts/fortune_council/content_seo_execution/evidence/locale_matrices/en/content-matrix-v2.json'
    obj=json.loads(matrix.read_text());obj['rows'][0]['legacyHoldArticleIds']=[pipeline._registry_inventory(root,locale='en')[0]['id']]
    pipeline.write_json(matrix,obj);_advance_fixture_main(root)
    frozen=coordinator._state_path('worker-en',queue).read_bytes()
    selected=publisher._select_continuous_run(root,queue,state,0,publisher.run_git)
    assert selected==('new','create','worker-ja')
    assert coordinator._state_path('worker-en',queue).read_bytes()==frozen
    assert not publisher._retry_path(state,'create','worker-en').exists()


def test_ready_native_other_locale_yields_existing_translation_drain(candidates,monkeypatch):
    root,queue,state,runs=candidates
    pipeline.write_json(root/'config/agy_content_locale_policy.json',
        {'enabled':True,'daily_total':40,'enabled_locales':['en','ja']})
    monkeypatch.delenv('PANTHEON_CONTENT_LOCALE_POLICY_FILE',raising=False)
    rid='auto-i18n-en-isolated-drain';run=queue.parent/'retained'/rid
    brief={'run_id':rid,'mode':'translate_existing','lane':'i18n-new',
        'articles':[{'source_article_id':'OLD','locale':'en'}]}
    pipeline.write_json(run/'brief.json',brief)
    path=coordinator._state_path(rid,queue)
    pipeline.write_json(path,{'run_id':rid,'run_dir':str(run),'status':'active',
        'mode':'translate_existing','lane':'i18n-new','locale':'en',
        'identity_envelope':coordinator._identity_envelope_from_brief(brief)})
    frozen=path.read_bytes()
    assert publisher._select_continuous_run(root,queue,state,0,publisher.run_git)==('new','create','worker-ja')
    assert path.read_bytes()==frozen
    assert not publisher._retry_path(state,'create','worker-en').exists()
