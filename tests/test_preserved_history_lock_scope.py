"""歷史保全重用只限原 publisher 鎖；資料漂移與新工作仍須拒絕。"""
from copy import deepcopy
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import pantheon_content_release_preservation as preservation
from scripts import pantheon_content_runtime_promotion as promotion
from scripts import pantheon_runtime_activation as activation


@pytest.fixture
def preserved(tmp_path, monkeypatch):
    queue = tmp_path / 'queue'
    root = tmp_path / 'transaction'
    destination = root / 'preserved-inflight'
    destination.mkdir(parents=True)
    run_id = 'closed-scope-test'
    path = coordinator._state_path(run_id, queue)
    run = destination / 'run'
    run.mkdir()
    payload = run / 'body.txt'
    payload.write_text('原核准稿')
    original = destination / 'registry.json'
    activation._write_private_json(original, {'run_id': run_id, 'status': 'active'})
    receipt = root / 'publisher-guard-receipt.json'
    row = {'run_id': run_id, 'status': 'failed', 'run_dir': str(run),
           'mode': 'create', 'lane': 'new',
           'identity_envelope': coordinator._build_identity_envelope('create', 'new', ['SCOPE-TOPIC']),
           'error_type': 'RuntimeCutoverPreserved',
           'runtime_preservation': {'receipt': str(receipt), 'original_registry': str(original),
                                   'original_registry_sha256': preservation.stamp(original)['sha256']}}
    activation._write_private_json(path, row)
    entry = {'source': str(path), 'destination': str(original), 'owner': run_id,
             'identity': preservation.stamp(original), 'reservation': row}
    artifact = {'source': 'original-run', 'destination': str(run), 'owner': run_id,
                'identity': preservation.stamp(run)}
    plan = {'inflight_preservation': {'entries': [entry, artifact]}}
    activation._write_private_json(receipt, {'plan': plan, 'plan_digest': promotion._json_digest(plan),
        'events': [{'action': 'preserve-inflight', 'source': str(path), 'outcome': 'READBACK',
                    'registry_reserved': True, 'reservation_identity': preservation.stamp(path)}]})
    monkeypatch.setattr(publisher, '_repo_lock_path', lambda *_: tmp_path / 'repo.lock')
    journal = publisher.MutationJournal(tmp_path, publisher.run_git)
    return queue, path, row, payload, receipt, journal, tmp_path / 'state'


def verify(case):
    queue, path, row, *_ = case
    context = {}
    assert coordinator._verified_closed_run_history(queue, path, row, context)
    coordinator._assert_closed_history_unchanged(context)


def test_repeated_queries_reuse_only_same_real_lock(preserved, monkeypatch):
    *_, journal, state = preserved
    payload = preserved[3]
    stamp = preservation.stamp
    reads = []
    def observed(path):
        if Path(path) == payload:
            reads.append(path)
        return stamp(path)
    monkeypatch.setattr(preservation, 'stamp', observed)
    with journal.state_scope(state):
        verify(preserved)
        with journal.state_scope(state):
            verify(preserved)
        verify(preserved)
        assert len(reads) == 1
    assert len(reads) == 2
    with journal.state_scope(state):
        verify(preserved)
        assert len(reads) == 3
    assert len(reads) == 4


@pytest.mark.parametrize('error_exit', [False, True])
def test_scope_exit_rechecks_body_and_releases_lock(preserved, error_exit):
    *_, journal, state = preserved
    with pytest.raises(promotion.PromotionError, match='preserved run artifact drift'):
        with journal.state_scope(state):
            verify(preserved)
            preserved[3].write_text('被改動的舊稿')
            if error_exit:
                raise RuntimeError('模擬原工作退出失敗')
    assert journal._locks is None and journal._scope_active is False
    second = publisher.MutationJournal(journal.repo_root, journal.git)
    with second.state_scope(state, blocking=False) as admitted:
        assert admitted


def test_new_work_is_not_cached_by_historical_proof(preserved):
    *_, journal, state = preserved
    with journal.state_scope(state):
        verify(preserved)
        namespace = preserved[1].stem
        activation._write_private_json(preserved[0] / 'outbox' / 'late.json', {'namespace': namespace})
        with pytest.raises(ValueError, match='current executable work'):
            verify(preserved)


def test_prepare_invalidates_scope_before_reacquiring_writer(preserved):
    *_, journal, state = preserved
    with journal.state_scope(state):
        verify(preserved)
        journal.isolated = True
        journal.prepare()
        preserved[3].write_text('解鎖期間被改動')
        with pytest.raises(promotion.PromotionError, match='preserved run artifact drift'):
            journal._acquire_state(blocking=True)
            preservation._reserved_registry(preserved[1], deepcopy(preserved[2]), {}, historical=True)


@pytest.mark.parametrize('target, message', [
    ('receipt', 'preserved receipt changed'),
    ('registry', 'preserved registry changed'),
    ('original', 'preserved registry readback drift'),
])
def test_scope_rejects_preserved_authority_drift(preserved, target, message):
    *_, journal, state = preserved
    path = {'receipt': preserved[4], 'registry': preserved[1],
            'original': Path(preserved[2]['runtime_preservation']['original_registry'])}[target]
    with pytest.raises(promotion.PromotionError, match=message):
        with journal.state_scope(state):
            verify(preserved)
            path.write_bytes(path.read_bytes() + b' ')
    assert journal._locks is None
