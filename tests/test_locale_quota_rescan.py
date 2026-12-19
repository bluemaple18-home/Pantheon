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


def test_idle_publisher_scans_each_locale_once_per_locked_phase(snapshot_repo,tmp_path,monkeypatch):
    """真idle tick：四線各重判可變quota，但固定registry在同一選取鎖內只載一次。"""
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
    # 選取與鎖外報表是兩個獨立phase；不可跨其生命週期共用權威snapshot。
    assert scans==Counter({locale:2 for locale in LOCALES})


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
