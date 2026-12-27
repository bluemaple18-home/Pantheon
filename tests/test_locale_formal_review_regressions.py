"""原Reviewer正式接點反例；真queue／鎖／取件，不執行現場。"""
import hashlib
import json
from pathlib import Path

import pytest
from scripts.pantheon_locales import MATRIX_LOCALES
from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_gemini_outbox as outbox
from scripts import agy_gemini_runner as runner
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_integration_regressions import locale
from test_locale_matrix_native_vertical import native_vertical_repo,_fixture_payload
from test_locale_matrix_native_entry import _approve_locale_fixture,_advance_fixture_main
from test_locale_isolation_quota import _published
from test_locale_formal_policy import _policy
from tests.test_publisher_reconciliation import release,reconcile,restore_control


@pytest.fixture
def queued_pair(native_vertical_repo,tmp_path,monkeypatch):
    root=native_vertical_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setenv('PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT',str(state))
    _approve_locale_fixture(root,'ja');sha=_advance_fixture_main(root)
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    runs={}
    for lang in ['en','ja']:
        rid='first-en' if lang=='en' else 'second-ja'
        source=pipeline.build_locale_matrix_source(root,lang,sha)
        p=pipeline.prepare_matrix_runs(root,rid,output_root=tmp_path/'runs',limit=1,exact_run_id=rid,
            matrix_source=source,inventory_snapshot=[],as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date())[0]
        run=coordinator.register_run(p.parent,queue,publisher_state_root=state,daily_total=60,enabled_locales=list(MATRIX_LOCALES))
        assert coordinator._advance(queue,run,outbox.run_pipeline_tick,job_queue_root=queue/'lanes/new')=='pending'
        runs[lang]=run
    return root,queue,state,runs


def test_lowered_global_last_slot_is_one_shared_dispatch_owner(queued_pair,monkeypatch):
    root,queue,state,runs=queued_pair
    for i in range(3):_published(queue,state,'prior-ko-'+str(i),'OLD-'+str(i),'ko',day=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat())
    _policy(root,monkeypatch,4,['en','ja'],state);_advance_fixture_main(root)
    frozen={lang:coordinator._state_path(run['run_id'],queue).read_bytes() for lang,run in runs.items()}
    publisher.assert_locale_dispatch(root,queue,state,runs['en'])
    # 同一run的Reviewer沿原占位，不二次計量。
    publisher.assert_locale_dispatch(root,queue,state,runs['en'])
    with pytest.raises(publisher.LocaleQuotaFull):publisher.assert_locale_dispatch(root,queue,state,runs['ja'])
    assert all(coordinator._state_path(run['run_id'],queue).read_bytes()==frozen[lang] for lang,run in runs.items())


def test_same_lane_waiting_first_job_yields_without_claim_or_provider(queued_pair,monkeypatch):
    root,queue,state,runs=queued_pair;lane=queue/'lanes/new'
    first=runner._peek_next_model(lane)[1];path=lane/'outbox'/f'{first}.json';payload=json.loads(path.read_text())
    languages={hashlib.sha256(run['run_id'].encode()).hexdigest()[:24]:lang for lang,run in runs.items()}
    disabled=languages[payload['namespace']];enabled=next(lang for lang in runs if lang!=disabled)
    _policy(root,monkeypatch,4,[enabled],state);_advance_fixture_main(root)
    frozen=path.read_bytes();calls=[]
    def generate(role,model,prompt,schema):
        calls.append(role)
        assert pipeline.public_model_brief(json.loads((Path(runs[enabled]['run_dir'])/'brief.json').read_text()))['writingPolicy']['language'] in prompt
        return _fixture_payload(enabled)
    result=runner.process_once(lane,generate_json=generate,lane='new')
    assert result['status']=='processed' and calls==['writer']
    assert path.read_bytes()==frozen and not list((lane/'failed').glob('*.json'))
    assert runner.process_once(lane,generate_json=lambda *a:pytest.fail('停用語系不得送模'),lane='new')['status']=='daily_limit'
    assert path.read_bytes()==frozen


@pytest.mark.parametrize('status',['pending','seeded'])
def test_reconcile_preserves_control_if_existing_independent_seed_contract_conflicts(release,status):
    f=release;f['control']['publication_mode']='independent_locales';restore_control(f)
    assert reconcile(f)['status']=='PUSH_OUTCOME_RECONCILED'
    restore_control(f)
    ledger=publisher._load_ledger(f['state']);entry=ledger['rewrite_released_runs'][0]
    assert entry['translation_seed_status']=='not_required';entry['translation_seed_status']=status
    pipeline.write_json(publisher._ledger_path(f['state']),ledger)
    paths=[publisher._ledger_path(f['state']),publisher._unresolved_push_path(f['state']),f['evidence']]
    frozen={p:p.read_bytes() for p in paths}
    with pytest.raises(publisher.PublishBlocked):reconcile(f)
    assert {p:p.read_bytes() for p in paths}==frozen


def test_held_topic_does_not_take_global_last_dispatch_slot(queued_pair,monkeypatch):
    root,queue,state,runs=queued_pair
    for i in range(3):_published(queue,state,'prior-ko-'+str(i),'OLD-'+str(i),'ko',day=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat())
    _policy(root,monkeypatch,4,['en','ja'],state)
    bank=root/'artifacts/fortune_council/content_seo_execution/evidence/locale_matrices/en/content-matrix-v2.json'
    matrix=json.loads(bank.read_text())
    matrix['rows'][0]['legacyHoldArticleIds']=[pipeline._registry_inventory(root,locale='en')[0]['id']]
    pipeline.write_json(bank,matrix);_advance_fixture_main(root)
    frozen=coordinator._state_path(runs['en']['run_id'],queue).read_bytes()
    with pytest.raises(publisher.LocaleQuotaFull):publisher.assert_locale_dispatch(root,queue,state,runs['en'])
    publisher.assert_locale_dispatch(root,queue,state,runs['ja'])
    publisher.assert_locale_dispatch(root,queue,state,runs['ja'])
    assert coordinator._state_path(runs['en']['run_id'],queue).read_bytes()==frozen


def test_publisher_busy_yields_without_claim_or_provider(queued_pair,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    root,queue,state,runs=queued_pair;lane=queue/'lanes/new'
    _policy(root,monkeypatch,40,['en','ja'],state);_advance_fixture_main(root)
    paths=list((lane/'outbox').glob('*.json'));frozen={p:p.read_bytes() for p in paths}
    def forbidden(*args):raise AssertionError('Publisher忙碌不得呼叫provider')
    # 寫手改為有界等待：縮短等待上限，仍須證明等不到就讓路，而非無限排隊。
    monkeypatch.setattr(publisher,'STATE_LOCK_WAIT_SECONDS',0.5)
    journal=publisher.MutationJournal(root,publisher.run_git)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with journal.state_scope(state):
            future=pool.submit(runner.process_once,lane,generate_json=forbidden,lane='new')
            try:result=future.result(timeout=5)
            except TimeoutError:result={'status':'blocked_waiting_for_lock'}
        future.result(timeout=20)
    assert result['status']=='daily_limit'
    assert {p:p.read_bytes() for p in paths}==frozen
    assert not list((lane/'failed').glob('*.json'))


def test_capacity_stop_ends_round_without_trying_next_job(queued_pair,monkeypatch):
    """守門員要停線：第一筆就收工，不逐筆改試、不領件、不結案、不呼叫 provider。"""
    from scripts import pantheon_content_runtime_manifest as runtime
    root,queue,state,runs=queued_pair;lane=queue/'lanes/new'
    _policy(root,monkeypatch,40,['en','ja'],state);_advance_fixture_main(root)
    paths=list((lane/'outbox').glob('*.json'));frozen={p:p.read_bytes() for p in paths}
    assert len(paths)>1
    def forbidden(*args):raise AssertionError('停線時不得呼叫provider')
    tried=[]
    def stopping(*args,**kwargs):
        tried.append(1);raise runtime.RuntimeWorkBusy('守門員要停線')
    monkeypatch.setattr(publisher,'locale_dispatch_holds',stopping)
    result=runner.process_once(lane,generate_json=forbidden,lane='new')
    assert result['status']=='busy' and 'capacity stop pending' in result['reason'] and tried==[1]
    assert {p:p.read_bytes() for p in (lane/'outbox').glob('*.json')}==frozen
    assert not list((lane/'failed').glob('*.json')) and not list((lane/'processing').glob('*.json'))
    assert publisher._DISPATCH_MAY_WAIT.get() is False
