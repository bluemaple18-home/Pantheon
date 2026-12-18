"""重判後驗原配額投影：保留所有權、只計可寫在途，不再分點補判。"""
import copy
import json
from pathlib import Path

import pytest
from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_gemini_outbox as outbox
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_integration_regressions import locale
from test_locale_matrix_native_vertical import native_vertical_repo,_fixture_payload,ROW_ID
from test_locale_matrix_native_entry import _approve_locale_fixture,_advance_fixture_main
from test_locale_isolation_publisher_selection import _complete
from test_locale_isolation_quota import _published
from test_locale_formal_policy import _policy

B_ID='V2-ZODIAC-ARIES-PLANNING'


def _replace_keyword(value):
    if isinstance(value,str):return value.replace('Aries career','Aries planning reflection')
    if isinstance(value,list):return [_replace_keyword(x) for x in value]
    if isinstance(value,dict):return {k:_replace_keyword(v) for k,v in value.items()}
    return value


@pytest.mark.parametrize('alpha_status',['complete','active'])
@pytest.mark.parametrize('held',[True,False])
def test_normal_seed_uses_same_eligible_quota_before_first_registration(native_vertical_repo,tmp_path,monkeypatch,alpha_status,held):
    root=native_vertical_repo;queue,state,runs=tmp_path/'queue',tmp_path/'state',tmp_path/'runs'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    _approve_locale_fixture(root,'ja')
    bank=root/'artifacts/fortune_council/content_seo_execution/evidence/locale_matrices/en/content-matrix-v2.json'
    matrix=json.loads(bank.read_text());beta=copy.deepcopy(matrix['rows'][0])
    beta.update(id=B_ID,primaryKeyword='Aries planning reflection',title='Aries planning reflection at work',
        intent='Use practical work notes to reflect on planning and follow-up without predicting career outcomes.')
    beta.pop('legacyArticleIds',None);beta.pop('legacyHoldArticleIds',None)
    matrix['rows'].append(beta);matrix['total']=2;pipeline.write_json(bank,matrix)
    plan=bank.with_name('cluster_plan.md');plan.write_text(plan.read_text()+f'| P1 | {B_ID} | Aries planning reflection | Aries planning reflection at work | informational |\n')
    # 登記前鎖定本 fixture 的政策，避免沿用專案目前啟用的四語配置。
    _policy(root,monkeypatch,2,['en','ja'],state)
    sha=_advance_fixture_main(root);source=pipeline.build_locale_matrix_source(root,'en',sha)
    path=pipeline.prepare_matrix_runs(root,'retained-alpha',output_root=runs,limit=1,exact_run_id='retained-alpha',
        matrix_source=source,inventory_snapshot=[],as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date())[0]
    alpha=coordinator.register_run(path.parent,queue,publisher_state_root=state,daily_total=2,enabled_locales=['en','ja'])
    if alpha_status=='complete':_complete(queue,alpha,_fixture_payload('en'))
    _published(queue,state,'prior-ja','OLD-JA','ja',day=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat())
    if held:
        matrix['rows'][0]['legacyHoldArticleIds']=[pipeline._registry_inventory(root,locale='en')[0]['id']]
        pipeline.write_json(bank,matrix)
    if held:_advance_fixture_main(root)
    assert pipeline.locale_topic_available(root,'en',{B_ID})
    alpha_path=coordinator._state_path(alpha['run_id'],queue);frozen=alpha_path.read_bytes()
    def seed():
        journal=publisher.MutationJournal(root,publisher.run_git)
        with journal.state_scope(state) as admitted:
            assert admitted
            return coordinator.seed_new_matrix_runs(root,queue,runs,locales=['en','ja'],publisher_state_root=state,
                publisher_journal=journal,min_active_runs=1,max_new_runs=1,max_articles_per_run=1)
    result=seed()
    if not held:
        assert result['created']==0 and alpha_path.read_bytes()==frozen
        return
    assert result['created']==1
    rid=result['created_run_ids'][0];beta_state=publisher._read_json(coordinator._state_path(rid,queue))
    brief=publisher._read_json(Path(beta_state['run_dir'])/'brief.json')
    assert [a['target']['id'] for a in brief['articles']]==[B_ID]
    # 同一投影也須在lane limit之前排除A，讓尚未送模的B進原Writer outbox。
    summary=coordinator.cycle_once(queue,repo_root=root,publisher_state_root=state,new_matrix_max_new_runs_per_cycle=0,
        process=lambda *a,**k:{'status':'idle'})
    if alpha_status=='active':assert alpha['run_id'] in summary['held_run_ids']
    assert alpha_path.read_bytes()==frozen
    pending=[publisher._read_json(p) for p in (queue/'lanes/new/outbox').glob('*.json')]
    assert len(pending)==1 and pending[0]['role']=='writer'
    payload=_replace_keyword(_fixture_payload('en'))
    payload['articles'][0]['description']='Use Aries planning reflection to compare work notes, discuss choices, and plan a practical follow-up. This cultural prompt cannot predict a career outcome.'
    _complete(queue,publisher._read_json(coordinator._state_path(rid,queue)),payload)
    assert publisher._read_json(coordinator._state_path(rid,queue))['status']=='complete'
    assert seed()['created']==0 and alpha_path.read_bytes()==frozen
    usage=publisher.locale_daily_quota_usage(root,queue,state,publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat(),daily_total=2,enabled_locales=['en','ja'])
    assert usage['in_flight']['en']==[B_ID] and usage['global_published']==1


def test_released_predecessor_cannot_borrow_successor_same_article_slot(native_vertical_repo,tmp_path,monkeypatch):
    root=native_vertical_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    _approve_locale_fixture(root,'ja')
    bank=root/'artifacts/fortune_council/content_seo_execution/evidence/locale_matrices/en/content-matrix-v2.json'
    matrix=json.loads(bank.read_text());beta=copy.deepcopy(matrix['rows'][0])
    beta.update(id=B_ID,primaryKeyword='Aries planning reflection',title='Aries planning reflection at work',
        intent='Use practical work notes to reflect on planning and follow-up without predicting career outcomes.')
    matrix['rows'].append(beta);matrix['total']=2;pipeline.write_json(bank,matrix)
    plan=bank.with_name('cluster_plan.md');plan.write_text(plan.read_text()+f'| P1 | {B_ID} | Aries planning reflection | Aries planning reflection at work | informational |\n')
    _policy(root,monkeypatch,60,['en','ja'],state)
    sha=_advance_fixture_main(root);source=pipeline.build_locale_matrix_source(root,'en',sha)
    def register(rid,second=False):
        path=pipeline.prepare_matrix_runs(root,rid,output_root=tmp_path/'runs',limit=1,exact_run_id=rid,
            matrix_source=source,inventory_snapshot=[],exclude_ids={ROW_ID} if second else set(),
            as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date())[0]
        return coordinator.register_run(path.parent,queue,publisher_state_root=state,daily_total=60,enabled_locales=['en','ja'])
    old=register('a-predecessor')
    # 與原reserve/activate回歸相同的合法歷史fixture：登記後尚未送件即failed，無殘留。
    old['status']='failed';old_path=coordinator._state_path(old['run_id'],queue);pipeline.write_json(old_path,old)
    frozen=old_path.read_bytes()
    successor=register('b-successor');other=register('c-other',second=True)
    assert successor['identity_envelope']['article_ids']==old['identity_envelope']['article_ids']
    _published(queue,state,'prior-ja','OLD-JA','ja',day=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat())
    _policy(root,monkeypatch,2,['en','ja'],state);_advance_fixture_main(root)
    publisher.assert_locale_dispatch(root,queue,state,successor)
    publisher.assert_locale_dispatch(root,queue,state,successor)
    with pytest.raises(publisher.LocaleQuotaFull):publisher.assert_locale_dispatch(root,queue,state,old)
    with pytest.raises(publisher.LocaleQuotaFull):publisher.assert_locale_dispatch(root,queue,state,other)
    _complete(queue,successor,_fixture_payload('en'))
    assert publisher._read_json(coordinator._state_path(successor['run_id'],queue))['status']=='complete'
    assert old_path.read_bytes()==frozen
