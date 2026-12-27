"""真實配額／journal 入口：掃描次數不隨在途 run 與語系迴圈相乘。"""
from collections import Counter
import json
from time import perf_counter

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_isolation_quota import _prepare, _usage, LOCALES
from test_locale_matrix_snapshot import snapshot_repo, _commit, _paths


def _full_queue(snapshot_repo, tmp_path, monkeypatch):
    root, sha = snapshot_repo
    queue, state = tmp_path / "queue", tmp_path / "state"
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    for locale in LOCALES:
        for second in (False, True):
            rid = f"{locale}-{int(second)}"
            run = _prepare(root, sha, tmp_path, rid, locale, second)
            coordinator.register_run(run, queue, publisher_state_root=state)
    config = root / "config/agy_content_locale_policy.json"
    pipeline.write_json(config, {"enabled": True, "daily_total": 60, "enabled_locales": list(LOCALES)})
    monkeypatch.setenv("PANTHEON_CONTENT_LOCALE_POLICY_FILE", str(config))
    _commit(root, "啟用 fixture 四語政策")
    return root, queue, state


def _measure_seed(seed, root, queue, state, tmp_path, monkeypatch):
    scans = Counter()
    inventory = pipeline._registry_inventory
    def observed(repo, *, locale="zh-TW"):
        scans[locale] += 1
        return inventory(repo, locale=locale)
    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_registry_inventory", observed)
        start = perf_counter()
        result = seed(root, queue, tmp_path / "new-runs", locales=LOCALES,
            min_active_runs=2, publisher_state_root=state,
            publisher_journal=publisher.MutationJournal(root, publisher.run_git))
        elapsed = perf_counter() - start
    assert result["created"] == 0
    assert {item["status"] for item in result["locales"]} == {"active_floor_met"}
    return scans, elapsed


def test_full_queue_scans_each_locale_once_per_locked_sweep(snapshot_repo, tmp_path, monkeypatch):
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    frozen = {p: p.read_bytes() for p in (queue / "runs").glob("*.json")}
    for _ in range(2):
        scans, elapsed = _measure_seed(coordinator.seed_new_matrix_runs,
            root, queue, state, tmp_path, monkeypatch)
        print(json.dumps({"scans": dict(scans), "elapsed_seconds": elapsed}))
        assert scans == Counter({locale: 1 for locale in LOCALES})
        assert {p: p.read_bytes() for p in frozen} == frozen


def test_quota_reloads_current_matrix_and_registry_between_calls(snapshot_repo, tmp_path, monkeypatch):
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    baseline = _usage(root, queue, state)
    assert {"en-0", "en-1"} <= set(baseline["eligible_run_ids"])
    bank = root / _paths("en")[1]
    original = bank.read_bytes()
    matrix = json.loads(original)
    matrix["rows"] = matrix["rows"][1:]
    matrix["total"] = 1
    pipeline.write_json(bank, matrix)
    # 同 ID 的 legacy 列也須移除；舊 pin 仍在 Git，可驗首次綁定。
    plan = root / _paths("en")[0]
    plan_original = plan.read_bytes()
    plan.write_text("")
    _commit(root, "現行題庫移除第一題")
    changed = _usage(root, queue, state)
    assert "en-0" not in changed["eligible_run_ids"] and "en-1" in changed["eligible_run_ids"]
    assert "TOPIC-FIRST" in changed["owned_in_flight"]["en"]
    bank.write_bytes(original)
    plan.write_bytes(plan_original)
    _commit(root, "恢復現行題庫")
    assert "en-0" in _usage(root, queue, state)["eligible_run_ids"]
    localized = root / "app/web/static/article-locales.js"
    localized.write_text("export const listArticleLocaleRecords = () => " + json.dumps([{
        "articleId": "NEW-NATIVE", "locale": "en", "origin": "native", "title": "已發布題目",
        "canonicalPath": "/en/astro/native-topic", "topicRef": {"locale": "en", "rowId": "TOPIC-FIRST"}
    }]) + "; export const localizedArticlePath = (p,l) => '/' + l + p;")
    _commit(root, "registry 宣告第一題已存在")
    changed = _usage(root, queue, state)
    assert "en-0" not in changed["eligible_run_ids"] and "en-1" in changed["eligible_run_ids"]
    assert changed["owned_in_flight"] == baseline["owned_in_flight"]


def test_cycle_admission_scans_each_locale_once_per_locked_phase(snapshot_repo,tmp_path,monkeypatch):
    """完整cycle原入口：seed與送模准入各有自己的鎖定快照，不隨active run重掃。"""
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    frozen={p:p.read_bytes() for p in (queue/'runs').glob('*.json')}
    from contextlib import nullcontext
    # fixture沒有實體remote；固定真Git view排除fetch/worktree成本，quota與journal仍跑原碼。
    monkeypatch.setattr(publisher,'_transaction_worktree_or_busy',lambda repo,control:nullcontext(repo))
    # 此fixture只有八筆獨立新文、沒有353篇legacy基線；排除無關legacy列表，准入原路不改。
    monkeypatch.setattr(publisher,'legacy_article_ids',lambda repo:set())
    scans=Counter();inventory=pipeline._registry_inventory
    def observed(repo,*,locale='zh-TW'):
        scans[locale]+=1
        return inventory(repo,locale=locale)
    monkeypatch.setattr(pipeline,'_registry_inventory',observed)
    # 只攔截准入完成後的payload選取；真實seed、quota、state/journal與所有run檢查均保留。
    monkeypatch.setattr(coordinator,'_select_lane_states',lambda *a,**k:[])
    def no_provider(*a,**k):raise AssertionError('研究fixture不得呼叫provider')
    start=perf_counter()
    result=coordinator.cycle_once(queue,repo_root=root,publisher_state_root=state,
        new_matrix_run_root=tmp_path/'new-runs',new_matrix_min_active_runs=2,tick=no_provider,process=no_provider)
    print(json.dumps({'scans':dict(scans),'elapsed_seconds':perf_counter()-start,'held':result.get('held_run_ids')}))
    assert result['failed']==0 and result['held_run_ids']==[]
    assert {p:p.read_bytes() for p in frozen}==frozen
    assert scans==Counter({locale:2 for locale in LOCALES})


def test_idle_publisher_scans_only_outside_selection_lock(snapshot_repo,tmp_path,monkeypatch):
    """真 idle tick：無完成稿先放鎖，鎖外仍重新驗完整配額與 registry。"""
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    frozen={p:p.read_bytes() for p in (queue/'runs').glob('*.json')}
    scans=Counter();inventory=pipeline._registry_inventory
    def observed(repo,*,locale='zh-TW'):
        scans[locale]+=1;return inventory(repo,locale=locale)
    monkeypatch.setattr(pipeline,'_registry_inventory',observed)
    def no_alert(*a,**k):raise AssertionError('fixture不得發送外部告警')
    result=publisher.publish_continuous_tick(root,queue,state,push=True,run_tests=False,release_gate=False,alert_sender=no_alert)
    print(json.dumps({'idle_tick_scans':dict(scans),'status':result['status']}))
    assert result['status']=='idle' and {p:p.read_bytes() for p in frozen}==frozen
    # 沒有可選完成稿，不在選取鎖內做配額投影；報表保留完整新鮮度驗證。
    assert scans==Counter({locale:1 for locale in LOCALES})


def test_shared_inventory_cannot_escape_original_lock(snapshot_repo,tmp_path,monkeypatch):
    import pytest
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    journal=publisher.MutationJournal(root,publisher.run_git);cache={}
    def usage():return publisher.locale_daily_quota_usage(root,queue,state,publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat(),daily_total=60,enabled_locales=LOCALES,publisher_journal=journal,_inventory_by_locale=cache)
    with pytest.raises(publisher.PublishBlocked,match='lock scope'):usage()
    with journal.state_scope(state):assert 'en-0' in usage()['eligible_run_ids']
    with pytest.raises(publisher.PublishBlocked,match='lock scope'):usage()


def test_dispatch_batch_reloads_quota_at_day_change(snapshot_repo,tmp_path,monkeypatch):
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    states=[json.loads(p.read_text()) for p in sorted((queue/'runs').glob('*.json'))]
    real=publisher.datetime;moments=iter([real(2026,12,18,23,59,59),real(2026,12,19,0,0,1)])
    class Clock(real):
        @classmethod
        def now(cls,tz=None):return next(moments,real(2026,12,19,0,0,1))
    days=[]
    def usage(repo,q,control,day,**policy):
        days.append(day)
        return {'day':day,'legacy_in_flight':{locale:[] for locale in LOCALES},'eligible_run_ids':[s['run_id'] for s in states],'dispatch_run_ids':[s['run_id'] for s in states]}
    monkeypatch.setattr(publisher,'datetime',Clock);monkeypatch.setattr(publisher,'locale_daily_quota_usage',usage)
    assert publisher.locale_dispatch_holds(root,queue,state,states)=={}
    assert days==['2026-12-18','2026-12-19']


def test_dispatch_batch_keeps_fresh_policy_between_calls(snapshot_repo,tmp_path,monkeypatch):
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    states=[json.loads(p.read_text()) for p in sorted((queue/'runs').glob('*.json'))]
    assert publisher.locale_dispatch_holds(root,queue,state,states)=={}
    policy=root/'config/agy_content_locale_policy.json';d=json.loads(policy.read_text());d['daily_total']=0;pipeline.write_json(policy,d)
    holds=publisher.locale_dispatch_holds(root,queue,state,states)
    assert set(holds)=={s['run_id'] for s in states} and all('daily_limit' in x for x in holds.values())


def test_idle_quota_is_validated_without_holding_publisher_lock(snapshot_repo,tmp_path,monkeypatch):
    """無完成稿時仍驗完整 quota，但不能用該報表長占發文鎖。"""
    import fcntl
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    seen=[]; original=publisher.locale_daily_quota_usage
    def observed(*args,**kwargs):
        with (state/'publisher.lock').open('a+') as stream:
            try:
                fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:seen.append(True)
            else:
                seen.append(False);fcntl.flock(stream.fileno(),fcntl.LOCK_UN)
        return original(*args,**kwargs)
    monkeypatch.setattr(publisher,'locale_daily_quota_usage',observed)
    result=publisher.publish_continuous_tick(root,queue,state,push=True,run_tests=False,release_gate=False)
    assert result['status']=='idle'
    assert seen==[False]


def test_idle_still_rejects_invalid_closed_history(snapshot_repo,tmp_path,monkeypatch):
    import pytest
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    file=next((queue/'runs').glob('*.json')); row=json.loads(file.read_text())
    row.update(status='failed',error_type='RuntimeCutoverPreserved')
    pipeline.write_json(file,row)
    with pytest.raises(publisher.PublishBlocked,match='closed history'):
        publisher.publish_continuous_tick(root,queue,state,push=True,run_tests=False,release_gate=False)


def test_completed_quarantine_reopen_still_reaches_full_admission(snapshot_repo,tmp_path,monkeypatch):
    import pytest
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    file=next((queue/'runs').glob('*.json')); row=json.loads(file.read_text());row['status']='complete';pipeline.write_json(file,row)
    ledger=publisher._load_ledger(state)
    ledger['quarantined_runs'].append({'run_id':row['run_id'],'reason':'review rejected'})
    pipeline.write_json(state/'ledger.json',ledger)
    def quota(*args,**kwargs):raise RuntimeError('full quota reached')
    monkeypatch.setattr(publisher,'locale_daily_quota_usage',quota)
    assert publisher._select_continuous_run(root,queue,state,0,publisher.run_git) is None
    ledger['quarantined_runs']=[];pipeline.write_json(state/'ledger.json',ledger)
    with pytest.raises(RuntimeError,match='full quota reached'):
        publisher._select_continuous_run(root,queue,state,0,publisher.run_git)


def test_empty_backlogs_share_quota_until_a_real_mutation(snapshot_repo,tmp_path,monkeypatch):
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    frozen={p:p.read_bytes() for p in (queue/'runs').glob('*.json')}
    inventory=pipeline._registry_inventory
    def occupied(repo,*,locale='zh-TW'):
        records=inventory(repo,locale=locale)
        return records+[{'id':f'{locale}-{suffix}','locale':locale,
            'topicRef':{'locale':locale,'rowId':f'TOPIC-{suffix}'}}
            for suffix in ('FIRST','SECOND')]
    monkeypatch.setattr(pipeline,'_registry_inventory',occupied)
    history_reads=[];verify=coordinator._verified_closed_run_history
    def observed_history(*args,**kwargs):
        history_reads.append(args[1]);return verify(*args,**kwargs)
    monkeypatch.setattr(coordinator,'_verified_closed_run_history',observed_history)
    calls=[];original=publisher.locale_daily_quota_usage
    def quota(*args,**kwargs):calls.append(args[3]);return original(*args,**kwargs)
    monkeypatch.setattr(publisher,'locale_daily_quota_usage',quota)
    for _ in range(2):
        calls.clear();history_reads.clear()
        publisher_state=publisher.MutationJournal(root,publisher.run_git)
        result=coordinator.seed_new_matrix_runs(root,queue,tmp_path/'new-runs',locales=LOCALES,
            min_active_runs=3,publisher_state_root=state,publisher_journal=publisher_state)
        assert result['created']==0 and {i['status'] for i in result['locales']}=={'backlog_empty'}
        assert {p:p.read_bytes() for p in frozen}==frozen
        assert len(calls)==1
        # 一次 quota 與一次所有語系共讀 registry，不能逐語系重驗同批歷史。
        assert len(history_reads)==len(frozen)*2


def test_registry_grouping_preserves_locale_ownership_and_reloads(snapshot_repo,tmp_path,monkeypatch):
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    expected={locale:{'TOPIC-FIRST','TOPIC-SECOND'} for locale in LOCALES}
    assert coordinator._registered_article_ids_by_locale(queue,'create',publisher_state_root=state)==expected
    for locale in LOCALES:
        assert coordinator._registered_article_ids_by_mode(queue,'create',locale=locale,publisher_state_root=state)==expected[locale]
    assert coordinator._registered_article_ids_by_mode(queue,'create',publisher_state_root=state)==set().union(*expected.values())
    registry=[p for p in (queue/'runs').glob('*.json') if json.loads(p.read_text())['run_id']=='en-1']
    assert len(registry)==1
    registry[0].unlink()
    expected['en'].remove('TOPIC-SECOND')
    assert coordinator._registered_article_ids_by_locale(queue,'create',publisher_state_root=state)==expected


def test_single_completed_lane_skips_empty_lane_quota(snapshot_repo,tmp_path,monkeypatch):
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    file=next((queue/'runs').glob('*.json')); row=json.loads(file.read_text());row['status']='complete';pipeline.write_json(file,row)
    calls=[];original=publisher.locale_daily_quota_usage
    def quota(*args,**kwargs):calls.append(args[3]);return original(*args,**kwargs)
    monkeypatch.setattr(publisher,'locale_daily_quota_usage',quota)
    # 僅留可能完成稿上界；尚未有可發布正文，原 collector 結果保留為空。
    monkeypatch.setattr(publisher,'_quota_ready_new_runs',lambda *a,**k:[])
    assert publisher._select_continuous_run(root,queue,state,1,publisher.run_git,record_attempt=False) is None
    assert len(calls)==1


def test_completed_unknown_lane_still_reaches_full_validation(snapshot_repo,tmp_path,monkeypatch):
    import pytest
    root,queue,state=_full_queue(snapshot_repo,tmp_path,monkeypatch)
    file=next((queue/'runs').glob('*.json'));row=json.loads(file.read_text())
    row.update(status='complete',lane='unknown');pipeline.write_json(file,row)
    with pytest.raises(publisher.PublishBlocked,match='locale quota pending identity'):
        publisher._select_continuous_run(root,queue,state,0,publisher.run_git,record_attempt=False)


def _set_run(queue, run_id, **fields):
    path = coordinator._state_path(run_id, queue)
    row = json.loads(path.read_text())
    row.update(fields)
    pipeline.write_json(path, row)


def test_rejected_or_failed_runs_never_occupy_daily_quota(snapshot_repo, tmp_path, monkeypatch):
    """名額只算已上線與在途；退稿、失敗只留紀錄，重開後才重新占位。"""
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    before = _usage(root, queue, state)
    assert {l: len(ids) for l, ids in before["in_flight"].items() if ids} == dict.fromkeys(LOCALES, 2)
    _set_run(queue, "en-0", status="complete")
    assert len(_usage(root, queue, state)["in_flight"]["en"]) == 2  # 寫完待發仍占位
    ledger = publisher._load_ledger(state)
    ledger["quarantined_runs"].append({"run_id": "en-0", "reason": "review rejected"})
    pipeline.write_json(state / "ledger.json", ledger)
    _set_run(queue, "ko-0", status="failed", last_job_id="job")
    after = _usage(root, queue, state)
    assert {l: len(ids) for l, ids in after["in_flight"].items() if ids} == {**dict.fromkeys(LOCALES, 2), "en": 1, "ko": 1}
    assert not {"en-0", "ko-0"} & set(after["eligible_run_ids"])
    # 題目所有權不變，讓出名額不會造成重複取題。
    assert after["owned_in_flight"] == before["owned_in_flight"]
    _set_run(queue, "ko-0", status="active")
    assert len(_usage(root, queue, state)["in_flight"]["ko"]) == 2


def _formal(monkeypatch, root, state):
    monkeypatch.setattr(publisher, "_DAILY_TOTAL_OVERRIDES", {})
    for key, value in {"PANTHEON_FORMAL_RUNTIME": "1", "PANTHEON_RUNTIME_ACTOR_ROOT": str(root),
            "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": str(state)}.items():
        monkeypatch.setenv(key, value)


def test_daily_total_override_applies_next_process_only(snapshot_repo, tmp_path, monkeypatch):
    import pytest
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    file = state / publisher.DAILY_TOTAL_OVERRIDE_NAME
    pipeline.write_json(file, {"daily_total": 80})
    total = lambda: publisher.resolve_locale_policy(root)["daily_total"]
    assert total() == 60  # 非正式環境不受影響
    _formal(monkeypatch, root, state)
    assert total() == 80
    pipeline.write_json(file, {"daily_total": 40})
    assert total() == 80  # 同一輪固定
    publisher._DAILY_TOTAL_OVERRIDES.clear()
    assert total() == 40
    for bad in ({"daily_total": "40"}, {"daily_total": 301}, {"daily_total": True}, {}, {"daily_total": 4, "x": 1}):
        pipeline.write_json(file, bad)
        publisher._DAILY_TOTAL_OVERRIDES.clear()
        with pytest.raises(publisher.PublishBlocked):
            total()
    file.unlink()
    publisher._DAILY_TOTAL_OVERRIDES.clear()
    assert total() == 60


def test_daily_total_override_is_shared_with_transaction_view(snapshot_repo, tmp_path, monkeypatch):
    """補稿與發布在隔離工作區內重驗總數，須與正式目錄讀到同一個調整值。"""
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    monkeypatch.delenv("PANTHEON_CONTENT_LOCALE_POLICY_FILE")
    _formal(monkeypatch, root, state)
    pipeline.write_json(state / publisher.DAILY_TOTAL_OVERRIDE_NAME, {"daily_total": 80})
    policy = publisher.resolve_locale_policy(root)
    assert policy["daily_total"] == 80
    # 與 _transaction_worktree 相同的對應：工作區設定檔仍是 60，但歸屬正式目錄。
    view = tmp_path / "view"
    pipeline.write_json(view / publisher.LOCALE_POLICY_PATH, json.loads((root / publisher.LOCALE_POLICY_PATH).read_text()))
    token = publisher._TRANSACTION_RUNTIME_AUTHORITY.set((root.resolve(), view.resolve()))
    try:
        assert publisher.resolve_locale_policy(view.resolve(), **policy) == policy
    finally:
        publisher._TRANSACTION_RUNTIME_AUTHORITY.reset(token)


def test_set_daily_article_total_command(tmp_path, monkeypatch, capsys):
    import plistlib
    import pytest
    from scripts import set_daily_article_total as command
    actor, state = tmp_path / "actor", tmp_path / "state"
    state.mkdir()
    pipeline.write_json(actor / publisher.LOCALE_POLICY_PATH,
        {"enabled": True, "daily_total": 60, "enabled_locales": list(LOCALES)})
    plist = tmp_path / "service.plist"
    plist.write_bytes(plistlib.dumps({"EnvironmentVariables": {"PANTHEON_RUNTIME_ACTOR_ROOT": str(actor),
        "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": str(state)}}))
    monkeypatch.setattr(command, "PLIST", plist)
    assert command.main([]) == 0 and "60" in capsys.readouterr().out
    assert command.main(["80"]) == 0 and "60 → 80" in capsys.readouterr().out
    assert json.loads((state / publisher.DAILY_TOTAL_OVERRIDE_NAME).read_text()) == {"daily_total": 80}
    for bad in ("62", "304", "-4"):
        with pytest.raises(SystemExit):
            command.main([bad])
    assert [p.name for p in state.iterdir()] == [publisher.DAILY_TOTAL_OVERRIDE_NAME]
