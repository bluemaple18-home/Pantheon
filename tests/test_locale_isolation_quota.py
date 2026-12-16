"""配額來自原queue／ledger；使用真Git、真flock與原register／activate。"""
from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_matrix_snapshot import snapshot_repo

LOCALES = ("zh-TW", "en", "ja", "ko")
DAY = datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat()


def _published(queue: Path, state_root: Path, run_id: str, article_id: str, locale: str, day: str = DAY) -> None:
    """合成已發布metadata fixture，不冒稱執行了Writer、push或HTTP驗收。"""
    path = coordinator._state_path(run_id, queue)
    state = json.loads(path.read_text()) if path.exists() else {
        "run_id": run_id, "run_dir": str(queue.parent / "retained" / run_id),
        "identity_envelope": coordinator._build_identity_envelope("create", "new", [article_id]),
    }
    run_dir = Path(state["run_dir"])
    candidate = {"run_id": run_id, "mode": "create", "articles": [{"id": article_id}]}
    if locale != "zh-TW":candidate["articles"][0]["locale"] = locale
    pipeline.write_json(run_dir / "candidate.json", candidate)
    state.update(status="complete", lane="new", mode="create", result={"candidate": str(run_dir / "candidate.json")})
    pipeline.write_json(path, state)
    ledger = publisher._load_ledger(state_root)
    i = len(ledger["published_runs"]) + 1
    ledger["published_runs"].append({"run_id": run_id, "article_ids": [article_id],
        "published_at": f"{day}T12:00:00+08:00", "version": f"0.0.{i}", "commit_sha": f"{i:040x}",
        "translation_seed_status": "seeded", "translation_run_ids": []})
    if "create_input" in state:
        ledger["published_runs"][-1]["create_input"] = state["create_input"]
    pipeline.write_json(publisher._ledger_path(state_root), ledger)


def _prepare(root: Path, sha: str, tmp: Path, run_id: str, locale: str = "en", second: bool = False) -> Path:
    source = pipeline.build_locale_matrix_source(root, locale, sha)
    return pipeline.prepare_matrix_runs(root, run_id, output_root=tmp / "prepared", limit=1,
        max_articles_per_run=1, exact_run_id=run_id, matrix_source=source, inventory_snapshot=[], as_of_date=date.fromisoformat(DAY),
        exclude_ids={"TOPIC-FIRST"} if second else set())[0].parent


def _usage(root: Path, queue: Path, state: Path, total: int = 60, locales=LOCALES, day: str = DAY) -> dict:
    return publisher.locale_daily_quota_usage(root, queue, state, day, daily_total=total, enabled_locales=locales)


@pytest.mark.parametrize("total,locales,expected", [(60, LOCALES, 15), (40, LOCALES, 10),
    (60, LOCALES[:3], 20), (61, LOCALES, 15), (0, LOCALES, 0), (60, (), 0)])
def test_configurable_quota_keeps_global_published_counter(snapshot_repo, tmp_path, total, locales, expected):
    root, _ = snapshot_repo;queue, state = tmp_path / "queue", tmp_path / "state"
    _published(queue, state, "published-en", "OLD-EN", "en")
    _published(queue, state, "published-zh", "OLD-ZH", "zh-TW")
    before = publisher._continuous_daily_usage(queue, state, DAY)
    usage = _usage(root, queue, state, total, locales)
    assert usage["per_locale_limit"] == expected
    assert usage["global_published"] == before[0] == 2
    assert usage["published"]["en"] == usage["published"]["zh-TW"] == 1
    assert publisher._continuous_daily_usage(queue, state, DAY) == before


def test_pending_becomes_published_without_incrementing_occupied_twice(snapshot_repo, tmp_path, monkeypatch):
    root, sha = snapshot_repo;queue, state = tmp_path / "queue", tmp_path / "state"
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    for i in range(14):_published(queue, state, f"published-{i}", f"OLD-{i}", "en")
    run = _prepare(root, sha, tmp_path, "pending-en")
    coordinator.register_run(run, queue, publisher_state_root=state, daily_total=60, enabled_locales=LOCALES)
    before = _usage(root, queue, state)
    assert before["published"]["en"] == 14 and before["in_flight"]["en"] == ["TOPIC-FIRST"]
    journal = publisher.MutationJournal(root, publisher.run_git)
    with journal.state_scope(state, blocking=True):
        publisher.assert_locale_quota(journal, queue, state, [("en", "TOPIC-FIRST")],
            daily_total=60, enabled_locales=LOCALES, publishing=True, day=DAY)
        with pytest.raises((ValueError, publisher.PublishBlocked), match="quota|limit"):
            publisher.assert_locale_quota(journal, queue, state, [("en", "TOPIC-SECOND")],
                daily_total=60, enabled_locales=LOCALES, day=DAY)
        _published(queue, state, "pending-en", "TOPIC-FIRST", "en")
    after = _usage(root, queue, state)
    assert after["published"]["en"] == 15 and after["in_flight"]["en"] == []
    assert publisher._continuous_daily_usage(queue, state, DAY)[0] == before["global_published"] + 1
    assert before["published"]["en"] + len(before["in_flight"]["en"]) == after["published"]["en"]
    assert _usage(root, queue, state, day="2099-01-02")["global_published"] == 0
    assert len(publisher._load_ledger(state)["published_runs"]) == 15


def test_reserve_crash_then_activate_rechecks_same_lock(snapshot_repo, tmp_path, monkeypatch):
    root, sha = snapshot_repo;queue, state = tmp_path / "queue", tmp_path / "state"
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    staging = _prepare(root, sha, tmp_path / "staging", "interrupted", second=True)
    destination = tmp_path / "active/interrupted"
    destination.parent.mkdir()
    command = """import os,sys;from pathlib import Path;from scripts import agy_gemini_coordinator as c;c._reserve_run_identity('interrupted',Path(sys.argv[1]),Path(sys.argv[2]),'correlation','token');os._exit(72)"""
    child = subprocess.run([sys.executable, "-B", "-c", command, str(destination), str(queue)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
    assert child.returncode == 72 and not destination.exists()
    first = _prepare(root, sha, tmp_path, "first-owner")
    coordinator.register_run(first, queue, publisher_state_root=state, daily_total=4, enabled_locales=LOCALES)
    assert _usage(root, queue, state, 4)["in_flight"]["en"] == ["TOPIC-FIRST"]
    raw = (staging / "brief.json").read_bytes()
    with pytest.raises((ValueError, publisher.PublishBlocked), match="quota|limit"):
        coordinator._activate_run_reservation("interrupted", staging, destination, queue, "correlation", "token",
            publisher_state_root=state, daily_total=4, enabled_locales=LOCALES)
    assert not destination.exists() and (staging / "brief.json").read_bytes() == raw
    assert json.loads(coordinator._state_path("interrupted", queue).read_text())["status"] == "reserved"
    path = coordinator._state_path("first-owner", queue);old=json.loads(path.read_text());old["status"]="failed";pipeline.write_json(path,old)
    restored = coordinator._activate_run_reservation("interrupted", staging, destination, queue, "correlation", "token",
        publisher_state_root=state, daily_total=4, enabled_locales=LOCALES)
    assert restored["status"] == "active" and (destination / "brief.json").read_bytes() == raw


WORKER = r'''
import json,sys
from pathlib import Path
from scripts import agy_content_publisher as p,agy_gemini_coordinator as c,agy_seo_copy_pipeline as s
root,queue,state,run,ready,result=map(Path,sys.argv[1:7]);total=int(sys.argv[7]);locales=json.loads(sys.argv[8]);s.CREATE_INPUT_REPO_ROOT=root
ready.write_text('ready');sys.stdin.readline()
try:c.register_run(run,queue,publisher_state_root=state,daily_total=total,enabled_locales=locales);v={'status':'admitted'}
except (ValueError,p.PublishBlocked) as e:v={'status':'rejected','error':str(e)}
result.write_text(json.dumps(v))
'''


@pytest.mark.parametrize("total,locales,limit", [(60, LOCALES, 15), (40, LOCALES, 10), (60, LOCALES[:3], 20)])
def test_last_slot_is_single_owner_across_two_real_processes(snapshot_repo, tmp_path, total, locales, limit):
    root, sha = snapshot_repo;queue, state = tmp_path / "queue", tmp_path / "state"
    for i in range(limit-1):_published(queue, state, f"old-{i}", f"OLD-{i}", "en")
    runs=[_prepare(root, sha, tmp_path, f"concurrent-{i}", second=bool(i)) for i in range(2)]
    ready=[tmp_path/f"ready-{i}" for i in range(2)];results=[tmp_path/f"result-{i}.json" for i in range(2)];children=[]
    try:
        journal=publisher.MutationJournal(root,publisher.run_git)
        with journal.state_scope(state,blocking=True):
            for i,run in enumerate(runs):
                children.append(subprocess.Popen([sys.executable,"-B","-c",WORKER,str(root),str(queue),str(state),str(run),str(ready[i]),str(results[i]),str(total),json.dumps(locales)],
                    cwd=Path(__file__).resolve().parents[1],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True))
            deadline=time.monotonic()+15
            while not all(p.exists() for p in ready):
                assert time.monotonic()<deadline and all(c.poll() is None for c in children)
                time.sleep(0.01)
            for child in children:child.stdin.write('go\n');child.stdin.flush()
        for child in children:
            stdout,stderr=child.communicate(timeout=20);assert child.returncode==0,(stdout,stderr)
        observed=[json.loads(p.read_text()) for p in results]
        assert sorted(v['status'] for v in observed)==['admitted','rejected']
        rejected=next(v for v in observed if v['status']=='rejected');assert 'quota' in rejected['error'] or 'limit' in rejected['error']
        usage=_usage(root,queue,state,total,locales);assert usage['published']['en']+len(usage['in_flight']['en'])==limit
    finally:
        for child in children:
            if child.poll() is None:child.kill();child.wait()


def test_quota_cannot_be_checked_as_unlocked_admission(snapshot_repo, tmp_path):
    root,_=snapshot_repo;journal=publisher.MutationJournal(root,publisher.run_git)
    with pytest.raises((ValueError,publisher.PublishBlocked),match='lock|scope'):
        publisher.assert_locale_quota(journal,tmp_path/'queue',tmp_path/'state', [('en','TOPIC-FIRST')],
            daily_total=60,enabled_locales=LOCALES,day=DAY)


@pytest.mark.parametrize("total,locales", [(True, LOCALES), (-1, LOCALES), (1.5, LOCALES), (60, ("en", "en")), (60, ("fr",))])
def test_invalid_policy_does_not_create_quota_state(snapshot_repo, tmp_path, total, locales):
    root, _ = snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    with pytest.raises((ValueError,publisher.PublishBlocked)):
        _usage(root,queue,state,total,locales)
    assert not state.exists() and not queue.exists()


def test_lowered_limit_holds_extra_pending_but_other_locale_can_admit(snapshot_repo,tmp_path,monkeypatch):
    root,sha=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    for index in range(2):
        run=_prepare(root,sha,tmp_path,f'prior-policy-{index}',second=bool(index))
        coordinator.register_run(run,queue,publisher_state_root=state,daily_total=8,enabled_locales=LOCALES)
    journal=publisher.MutationJournal(root,publisher.run_git)
    with journal.state_scope(state,blocking=True):
        with pytest.raises(publisher.LocaleQuotaFull):
            publisher.assert_locale_quota(journal,queue,state,[('en','TOPIC-FIRST'),('en','TOPIC-SECOND')],
                daily_total=4,enabled_locales=LOCALES,publishing=True,day=DAY)
        publisher.assert_locale_quota(journal,queue,state,[('en','TOPIC-FIRST')],
            daily_total=4,enabled_locales=LOCALES,publishing=True,day=DAY)
        _published(queue,state,'prior-policy-0','TOPIC-FIRST','en')
        with pytest.raises(publisher.LocaleQuotaFull):
            publisher.assert_locale_quota(journal,queue,state,[('en','TOPIC-SECOND')],
                daily_total=4,enabled_locales=LOCALES,publishing=True,day=DAY)
    for locale in ['ja','ko','zh-TW']:
        other=_prepare(root,sha,tmp_path,f'other-{locale}',locale)
        coordinator.register_run(other,queue,publisher_state_root=state,daily_total=4,enabled_locales=LOCALES)
    usage=_usage(root,queue,state,4)
    assert usage['published']['en']==1 and usage['in_flight']['en']==['TOPIC-SECOND']
    assert usage['in_flight']['ja']==['TOPIC-FIRST']
    assert json.loads(coordinator._state_path('prior-policy-1',queue).read_text())['status']=='active'


def test_pending_crosses_midnight_without_resetting_history(snapshot_repo,tmp_path,monkeypatch):
    from datetime import timedelta, timezone
    root,sha=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    monkeypatch.setattr(pipeline,'CREATE_INPUT_REPO_ROOT',root)
    tomorrow=(date.fromisoformat(DAY)+timedelta(days=1)).isoformat()
    for i in range(14):_published(queue,state,f'yesterday-{i}',f'OLD-{i}','en')
    run=_prepare(root,sha,tmp_path,'cross-midnight')
    coordinator.register_run(run,queue,publisher_state_root=state,daily_total=60,enabled_locales=LOCALES)
    before=_usage(root,queue,state)
    after_day=_usage(root,queue,state,day=tomorrow)
    assert before['published']['en']==14 and after_day['published']['en']==0
    assert before['in_flight']['en']==after_day['in_flight']['en']==['TOPIC-FIRST']
    journal=publisher.MutationJournal(root,publisher.run_git)
    with journal.state_scope(state,blocking=True):
        publisher.assert_locale_quota(journal,queue,state,[('en','TOPIC-FIRST')],
            daily_total=60,enabled_locales=LOCALES,publishing=True,day=tomorrow)
        _published(queue,state,'cross-midnight','TOPIC-FIRST','en',tomorrow)
        ledger=publisher._load_ledger(state)
        # 同一瞬間以UTC保存，日量仍依Taipei午夜歸屬，不能按字串日期截斷。
        ledger['published_runs'][-1]['published_at']=datetime.fromisoformat(tomorrow+'T00:30:00+08:00').astimezone(timezone.utc).isoformat()
        pipeline.write_json(publisher._ledger_path(state),ledger)
    assert _usage(root,queue,state,day=tomorrow)['published']['en']==1
    assert _usage(root,queue,state,day=tomorrow)['in_flight']['en']==[]
    assert publisher._continuous_daily_usage(queue,state,DAY)[0]==14
    assert len(publisher._load_ledger(state)['published_runs'])==15


def test_unknown_active_identity_is_not_silently_treated_as_free_quota(snapshot_repo,tmp_path):
    root,_=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state'
    pipeline.write_json(coordinator._state_path('unknown-active',queue),
        {'run_id':'unknown-active','status':'active','run_dir':str(tmp_path/'unknown')})
    with pytest.raises(publisher.PublishBlocked,match='identity is unknown'):
        _usage(root,queue,state)


@pytest.mark.parametrize('mode,lane', [('translate_existing','i18n-new'), ('rewrite_existing_body','rewrite')])
@pytest.mark.parametrize('shape', ['incomplete','state_conflict','brief_conflict','binding_conflict','valid'])
def test_non_native_exclusion_requires_verified_registered_identity(snapshot_repo,tmp_path,mode,lane,shape):
    root,_=snapshot_repo;queue,state=tmp_path/'queue',tmp_path/'state';rid='verified-other-lane'
    run=tmp_path/'retained'/rid;run.mkdir(parents=True)
    article={'source_article_id':'OLD','locale':'en'} if mode=='translate_existing' else {'article_id':'OLD'}
    brief={'run_id':rid,'mode':mode,'lane':lane,'articles':[article]}
    envelope=coordinator._identity_envelope_from_brief(brief)
    record={'run_id':rid,'run_dir':str(run),'status':'active','mode':mode,'lane':lane,'identity_envelope':envelope}
    if shape=='incomplete':record['identity_envelope']={'mode':mode}
    if shape=='state_conflict':record.update(mode='create',lane='new')
    if shape=='binding_conflict':
        native=_prepare(root,snapshot_repo[1],tmp_path,'original-native')
        record['create_input']=pipeline.create_input_from_brief(json.loads((native/'brief.json').read_text()))
    if shape=='brief_conflict':brief={'run_id':rid,'mode':'create','lane':'new','articles':[{'target':{'id':'OLD'}}]}
    pipeline.write_json(run/'brief.json',brief)
    pipeline.write_json(coordinator._state_path(rid,queue),record)
    if shape=='valid':
        assert not any(_usage(root,queue,state)['in_flight'].values())
    else:
        with pytest.raises(publisher.PublishBlocked,match='identity is unknown'):_usage(root,queue,state)
