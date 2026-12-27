"""用原Outbox/Runner產生真候選，驗Publisher限語系選取與失敗讓位。"""
from datetime import datetime as RealDatetime, timedelta
import json
from pathlib import Path

import pytest

from scripts.pantheon_locales import MATRIX_LOCALES
from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_gemini_outbox as outbox
from scripts import agy_gemini_runner as runner
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_isolation_quota import _published
from test_locale_matrix_native_entry import _approve_locale_fixture, _advance_fixture_main
from test_locale_matrix_native_vertical import ROW_ID, _fixture_payload, native_vertical_repo

LOCALES = MATRIX_LOCALES


def _complete(queue, state, payload):
    roles=[]
    def external(role,model,prompt,schema):
        roles.append(role)
        return payload if role=='writer' else {'articles':[{'slot':'article-01','verdict':'APPROVE',
            'findings':[],'non_blocking_observations':[]}]}
    for _ in range(3):
        status=coordinator._advance(queue,state,outbox.run_pipeline_tick,job_queue_root=queue/'lanes/new')
        if status=='complete':break
        assert status=='pending'
        assert runner.process_once(queue/'lanes/new',generate_json=external,lane='new')['status']=='processed'
    assert status=='complete' and roles==['writer','reviewer']


@pytest.mark.parametrize('locale',['en'])
def test_original_collector_yields_failed_and_full_locale_without_new_cursor(
    native_vertical_repo: Path,tmp_path: Path,monkeypatch: pytest.MonkeyPatch,locale: str,
):
    actor=native_vertical_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    _approve_locale_fixture(actor,'ja');sha=_advance_fixture_main(actor)
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',actor)
    registered={}
    for lang in ['en','ja']:
        source=pipeline.build_locale_matrix_source(actor,lang,sha)
        path=pipeline.prepare_matrix_runs(actor,f'select-{lang}',output_root=tmp_path/'runs',limit=1,
            exact_run_id=f'select-{lang}',matrix_source=source,inventory_snapshot=[],
            as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date())[0]
        registered[lang]=coordinator.register_run(path.parent,queue,publisher_state_root=state,
            daily_total=60,enabled_locales=LOCALES)
        _complete(queue,registered[lang],_fixture_payload(lang))
    def select():
        return publisher._select_continuous_run(actor,queue,state,0,publisher.run_git,
            daily_total=60,enabled_locales=LOCALES)
    assert select()==('new','create','select-en')
    publisher._record_retry_failure(state,'create',['select-en'],RuntimeError('isolated publish failure'),tmp_path/'failure.json')
    later=RealDatetime.fromisoformat(json.loads(publisher._retry_path(state,'create','select-en').read_text())['next_eligible_at'])+timedelta(seconds=1)
    class Later(RealDatetime):
        @classmethod
        def now(cls,tz=None):return later.astimezone(tz) if tz is not None else later
    monkeypatch.setattr(publisher,'datetime',Later)
    assert publisher._retry_eligible(state,'create','select-en')
    assert select()==('new','create','select-ja'), '已恢復retry資格的失敗語系仍須讓位'
    publisher._record_retry_failure(state,'create',['select-ja'],RuntimeError('isolated second failure'),tmp_path/'failure-ja.json')
    later=RealDatetime.fromisoformat(json.loads(publisher._retry_path(state,'create','select-ja').read_text())['next_eligible_at'])+timedelta(seconds=1)
    day=later.date().isoformat()
    for i in range(15):_published(queue,state,f'old-en-{i}',f'PUBLISHED-{i}','en',day)
    ledger=publisher._load_ledger(state)
    for row in ledger['published_runs']:row['published_at']=f'{day}T00:00:00+08:00'
    pipeline.write_json(publisher._ledger_path(state),ledger)
    assert select()==('new','create','select-ja'), 'EN已滿不能搶在JA之前，亦不得讓整站停機'
    assert publisher._select_continuous_run(actor,queue,state,0,publisher.run_git,
        daily_total=0,enabled_locales=LOCALES) is None
    cursor=json.loads((state/'continuous-publisher-attempt.json').read_text())
    assert set(cursor)=={'last_attempted_lane','attempted_at'}
    assert not (queue/'translation-pending-dependencies').exists()
    assert registered['en']['identity_envelope']['article_ids']==registered['ja']['identity_envelope']['article_ids']==[ROW_ID]


@pytest.mark.parametrize('locale',['en'])
@pytest.mark.parametrize('failure',['local_temporary','shared_ledger','unknown_error'])
def test_collector_local_read_failure_yields_but_shared_or_unknown_fault_still_blocks(
    native_vertical_repo,tmp_path,monkeypatch,failure,locale,
):
    import errno
    actor=native_vertical_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    _approve_locale_fixture(actor,'ja');sha=_advance_fixture_main(actor)
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',actor)
    registered={}
    for lang in ['en','ja']:
        source=pipeline.build_locale_matrix_source(actor,lang,sha)
        path=pipeline.prepare_matrix_runs(actor,f'collect-{lang}',output_root=tmp_path/'runs',limit=1,
            exact_run_id=f'collect-{lang}',matrix_source=source,inventory_snapshot=[],
            as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date())[0]
        registered[lang]=coordinator.register_run(path.parent,queue,publisher_state_root=state,
            daily_total=60,enabled_locales=LOCALES)
        _complete(queue,registered[lang],_fixture_payload(lang))
    original=publisher.collect_ready_runs;seen=[]
    def faulty(*args,**kwargs):
        ids=tuple(kwargs['exact_run_ids']);seen.append(ids)
        if 'collect-en' in ids:
            if failure=='unknown_error':raise RuntimeError('unknown push or global fault')
            file=(Path(registered['en']['run_dir'])/'candidate.json' if failure=='local_temporary'
                  else publisher._ledger_path(state))
            raise OSError(errno.EAGAIN,'isolated temporary read failure',str(file))
        return original(*args,**kwargs)
    monkeypatch.setattr(publisher,'collect_ready_runs',faulty)
    def select():return publisher._select_continuous_run(actor,queue,state,0,publisher.run_git,
        daily_total=60,enabled_locales=LOCALES)
    if failure=='local_temporary':
        assert select()==('new','create','collect-ja')
        assert select()==('new','create','collect-ja')
        retry=json.loads(publisher._retry_path(state,'create','collect-en').read_text())
        assert retry['attempts']==1 and retry['eligibility']=='deferred'
        assert seen==[('collect-en',),('collect-ja',),('collect-ja',)]
        saved=json.loads((state/'continuous-publisher-attempt.json').read_text())
        assert set(saved)=={'last_attempted_lane','attempted_at'}
    else:
        with pytest.raises((OSError,RuntimeError)):select()
        assert seen==[('collect-en',)] and not publisher._retry_path(state,'create','collect-en').exists()
    assert all(json.loads(coordinator._state_path(rid,queue).read_text())['status']=='complete' for rid in ['collect-en','collect-ja'])
