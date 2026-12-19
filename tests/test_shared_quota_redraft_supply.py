"""共享配額啟用後，原核定 ready 清單仍須由正式 seed 補稿。"""
import json
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_content_publisher as publisher
from scripts import agy_seo_copy_pipeline as pipeline
from tests.test_agy_create_redraft import case, hashes, read, write
from tests.test_locale_matrix_snapshot import _git, _commit


def _shared_case(case,monkeypatch,total=15):
    repo,queue,runs=case['repo'],case['queue'],case['runs']
    retained=case['old'].with_name('retained-previous-run')
    case['old'].rename(retained)
    path=coordinator._state_path(case['old'].name,queue);state=read(path);state['status']='active'
    coordinator.atomic_write_json(path,state)
    result=coordinator.terminalize_dangling_active_run(queue,expected_run_id=state['run_id'],
        expected_run_dir=case['old'],expected_registry_digest=coordinator._canonical_json_file_sha256(state),
        reason='UNRECOVERABLE_RUN_DIR_MISSING',execute=True)
    receipt=queue/result['receipt']
    assert read(path)['status']=='failed'
    frozen={p:p.read_bytes() for p in (path,receipt)}
    static=repo/'app/web/static'
    (static/'article-locales.js').write_text("export const listArticleLocaleRecords=()=>[]; export const localizedArticlePath=(p,l)=>'/' + l + p;\n")
    config=repo/'config/agy_content_locale_policy.json'
    write(config,{'enabled':True,'daily_total':total,'enabled_locales':['zh-TW']})
    monkeypatch.setenv('PANTHEON_CONTENT_LOCALE_POLICY_FILE',str(config))
    _git(repo,'init','-q','-b','main');_commit(repo,'固定私有核定供稿與共享政策')
    state_root=repo.parent/'publisher-state'
    return repo,queue,runs,state_root,retained,frozen


def test_shared_quota_sweep_replenishes_approved_redraft(case,monkeypatch):
    repo,queue,runs,state_root,retained,frozen=_shared_case(case,monkeypatch)
    old_artifacts=hashes(retained)
    result=coordinator.seed_new_matrix_runs(repo,queue,runs,locales=['zh-TW'],
        min_active_runs=1,max_new_runs=1,publisher_state_root=state_root,
        publisher_journal=publisher.MutationJournal(repo,publisher.run_git))
    assert result['created']==1, result
    run=runs/result['created_run_ids'][0];state=coordinator.read_run_state(run,queue);brief=read(run/'brief.json')
    assert state['create_input']==pipeline.create_input_from_brief(brief)
    assert state['create_input']['source']['locale']=='zh-TW'
    assert state['create_redraft']['previous_run_id']==case['old'].name
    assert hashes(retained)==old_artifacts and all(p.read_bytes()==raw for p,raw in frozen.items())


def test_redraft_preselection_reads_registry_once(case,monkeypatch):
    from scripts import agy_create_redraft as cr
    repo,queue,runs,state_root,retained,frozen=_shared_case(case,monkeypatch)
    first=coordinator.seed_new_matrix_runs(repo,queue,runs,locales=['zh-TW'],
        min_active_runs=1,publisher_state_root=state_root,
        publisher_journal=publisher.MutationJournal(repo,publisher.run_git))
    assert first['created']==1
    calls=[];original=cr._registry
    def observed(*args,**kwargs):calls.append(args[0]);return original(*args,**kwargs)
    monkeypatch.setattr(cr,'_registry',observed)
    assert cr._next_brief(repo,queue,runs,cr.load_campaign(repo)) is None
    assert len(calls)==1


import pytest


@pytest.mark.parametrize('locale', ['zh-TW', 'en', 'ja', 'ko'])
def test_redraft_topic_ownership_is_per_locale(case, locale):
    """同語系占用照擋；外語概念 ID 不得封住中文核准清單。"""
    from scripts import agy_create_redraft as cr
    other = case['runs'] / ('other-' + locale)
    brief = read(case['old'] / 'brief.json')
    brief['run_id'] = other.name
    write(other / 'brief.json', brief)
    state = coordinator.register_run(other, case['queue'])
    state['status'] = 'failed'
    state['create_input'] = {'source': {'locale': locale}}
    write(coordinator._state_path(other.name, case['queue']), state)
    result = cr._next_brief(case['repo'], case['queue'], case['runs'], cr.load_campaign(case['repo']))
    assert (result is not None) == (locale != 'zh-TW')


def test_locale_policy_redraft_stops_at_its_daily_limit(case, monkeypatch):
    repo, queue, runs, state_root, retained, frozen = _shared_case(case, monkeypatch, total=1)
    args = dict(locales=['zh-TW'], min_active_runs=2, max_new_runs=1,
                publisher_state_root=state_root,
                publisher_journal=publisher.MutationJournal(repo, publisher.run_git))
    assert coordinator.seed_new_matrix_runs(repo, queue, runs, **args)['created'] == 1
    before = hashes(queue)
    result = coordinator.seed_new_matrix_runs(repo, queue, runs, **args)
    assert result['created'] == 0 and result['locales'][0]['status'] == 'daily_limit'
    assert hashes(queue) == before
