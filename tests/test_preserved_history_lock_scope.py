"""歷史保全重用只限原 publisher 鎖；資料漂移與新工作仍須拒絕。"""
from copy import deepcopy
from contextvars import copy_context
import fcntl
import os
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import pantheon_content_release_preservation as preservation
from scripts import pantheon_content_runtime_promotion as promotion
from scripts import pantheon_runtime_activation as activation
from scripts import pantheon_content_runtime_manifest as runtime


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
    plan = {'state_root': str(tmp_path / 'state'),
            'inflight_preservation': {'queue_root': str(queue), 'entries': [entry, artifact]}}
    activation._write_private_json(receipt, {'plan': plan, 'plan_digest': promotion._json_digest(plan),
        'events': [{'action': 'preserve-inflight', 'source': str(path), 'outcome': 'READBACK',
                    'registry_reserved': True, 'reservation_identity': preservation.stamp(path)}]})
    monkeypatch.setattr(publisher, '_repo_lock_path', lambda *_: tmp_path / 'repo.lock')
    journal = publisher.MutationJournal(tmp_path, publisher.run_git)
    state = tmp_path / 'state'
    state.mkdir()
    with runtime.runtime_work_lease(state):
        yield queue, path, row, payload, receipt, journal, state


def verify(case):
    queue, path, row, *_ = case
    context = {"proof_context": preservation.history_proof_context(case[-2].repo_root, queue, case[-1])}
    assert coordinator._verified_closed_run_history(queue, path, row, context)
    coordinator._assert_closed_history_unchanged(context)


def test_repeated_queries_reuse_only_same_real_lock(preserved, monkeypatch):
    *_, journal, state = preserved
    payload = preserved[3]
    read_bytes, read = Path.read_bytes, os.read
    payload_stat = payload.stat()
    reads = []
    def observed_path(path):
        if path == payload:
            reads.append(path)
        return read_bytes(path)
    def observed_fd(fd, size):
        block = read(fd, size)
        info = os.fstat(fd)
        if block and (info.st_dev, info.st_ino) == (payload_stat.st_dev, payload_stat.st_ino):
            reads.append(payload)
        return block
    monkeypatch.setattr(Path, 'read_bytes', observed_path)
    monkeypatch.setattr(os, 'read', observed_fd)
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
    with pytest.raises(promotion.PromotionError, match='preserved run artifact drift') as caught:
        with journal.state_scope(state):
            verify(preserved)
            preserved[3].write_text('被改動的舊稿')
            if error_exit:
                raise RuntimeError('模擬原工作退出失敗')
    if error_exit:
        assert isinstance(caught.value.__cause__, RuntimeError)
        assert str(caught.value.__cause__) == "模擬原工作退出失敗"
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


def test_copied_context_cannot_reuse_after_unlock(preserved):
    *_, journal, state = preserved
    with journal.state_scope(state):
        verify(preserved)
        copied = copy_context()
    preserved[3].write_text('原鎖釋放後舊稿被改動')
    with pytest.raises(ValueError, match='preserved run artifact drift'):
        copied.run(verify, preserved)


def test_exit_verification_holds_both_original_flocks(preserved, monkeypatch):
    *_, journal, state = preserved
    original = preservation._reserved_registry
    calls = []
    def observed(*args, **kwargs):
        for path in (journal.repo_root / 'repo.lock', state / 'publisher.lock'):
            with path.open('a+') as competitor:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(competitor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(preservation, '_reserved_registry', observed)
    with journal.state_scope(state):
        verify(preserved)
    assert len(calls) == 2


def test_scope_mismatch_falls_back_to_complete_proof(preserved):
    *_, journal, state = preserved
    with pytest.raises(promotion.PromotionError, match='preserved run artifact drift'):
        with journal.state_scope(state):
            verify(preserved)
            journal._state_root = state.parent / 'other-state'
            preserved[3].write_text('其他 state 不得借用舊 proof')
            verify(preserved)


def test_receipt_drift_is_rejected_during_next_query(preserved):
    *_, journal, state = preserved
    with pytest.raises(promotion.PromotionError, match='preserved receipt changed'):
        with journal.state_scope(state):
            verify(preserved)
            preserved[4].write_bytes(preserved[4].read_bytes() + b' ')
            with pytest.raises(ValueError, match='closed run history evidence changed'):
                verify(preserved)


def test_shared_receipt_cannot_replace_first_identity(preserved):
    queue, path, row, _, receipt, journal, state = preserved
    second = deepcopy(row)
    second['run_id'] = 'second-closed-scope-test'
    second_path = coordinator._state_path(second['run_id'], queue)
    original = Path(row['runtime_preservation']['original_registry']).with_name('registry-second.json')
    activation._write_private_json(original, {'run_id': second['run_id'], 'status': 'active'})
    second['runtime_preservation'].update(original_registry=str(original), original_registry_sha256=preservation.stamp(original)['sha256'])
    activation._write_private_json(second_path, second)
    saved = activation.load_action_receipt(receipt)
    saved['plan']['inflight_preservation']['entries'].extend([
        {'source': str(second_path), 'destination': str(original), 'owner': second['run_id'],
         'identity': preservation.stamp(original), 'reservation': second},
        {'source': 'second-run', 'destination': second['run_dir'], 'owner': second['run_id'],
         'identity': preservation.stamp(Path(second['run_dir']))}])
    saved['plan_digest'] = promotion._json_digest(saved['plan'])
    saved['events'].append({'action': 'preserve-inflight', 'source': str(second_path), 'outcome': 'READBACK',
                           'registry_reserved': True, 'reservation_identity': preservation.stamp(second_path)})
    activation._write_private_json(receipt, saved)
    other = (queue, second_path, second, preserved[3], receipt, journal, state)
    with pytest.raises(promotion.PromotionError, match='preserved receipt changed'):
        with journal.state_scope(state):
            verify(preserved)
            # plan 完全不變；只替換原 receipt inode，不可更新首次 proof 的基準。
            activation.maintenance_atomic(receipt, receipt.read_bytes())
            with pytest.raises(ValueError, match='preserved receipt changed'):
                verify(other)


def test_unrelated_query_roots_cannot_borrow_proof(preserved):
    queue, path, row, payload, _, journal, state = preserved
    with pytest.raises(promotion.PromotionError, match='preserved run artifact drift'):
        with journal.state_scope(state):
            verify(preserved)
            payload.write_text('異源查詢不可借用舊證明')
            assert preservation.history_proof_context(journal.repo_root / 'other', queue, state) is None
            assert preservation.history_proof_context(journal.repo_root, queue, state / 'other') is None
            context = {'proof_context': preservation.history_proof_context(journal.repo_root / 'other', queue, state)}
            with pytest.raises(ValueError, match='preserved run artifact drift'):
                coordinator._verified_closed_run_history(queue, path, row, context)


def test_missing_shared_lease_disables_reuse(preserved):
    *_, journal, state = preserved
    token = runtime._WORK_LEASE.set(None)
    try:
        with journal.state_scope(state):
            assert preservation.history_proof_context(journal.repo_root, preserved[0], state) is None
    finally:
        runtime._WORK_LEASE.reset(token)


def test_late_shared_lease_cannot_enable_existing_scope(preserved):
    *_, journal, state = preserved
    token = runtime._WORK_LEASE.set(None)
    try:
        with journal.state_scope(state):
            runtime._WORK_LEASE.reset(token)
            token = None
            with runtime.runtime_work_lease(state):
                assert preservation.history_proof_context(journal.repo_root, preserved[0], state) is None
    finally:
        if token is not None:
            runtime._WORK_LEASE.reset(token)


def test_scope_keeps_real_shared_lease_until_unlock(preserved):
    *_, journal, state = preserved
    outer = runtime._WORK_LEASE.get()
    with journal.state_scope(state):
        verify(preserved)
        assert runtime._WORK_LEASE.get() != outer
        # 注入外層 SH 中斷；內層獨立 fd 仍不許 EX 修改原件。
        fcntl.flock(outer, fcntl.LOCK_UN)
        try:
            with (state / 'runtime-work.lock').open('r+') as competitor:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(competitor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            fcntl.flock(outer, fcntl.LOCK_SH | fcntl.LOCK_NB)


def test_exit_receipt_swap_cannot_replace_first_identity(preserved, monkeypatch):
    *_, journal, state = preserved
    original = preservation._reserved_registry
    calls = []
    def swapped(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            activation.maintenance_atomic(preserved[4], preserved[4].read_bytes())
        return original(*args, **kwargs)
    monkeypatch.setattr(preservation, '_reserved_registry', swapped)
    with pytest.raises(promotion.PromotionError, match='preserved receipt changed during scope recheck'):
        with journal.state_scope(state):
            verify(preserved)
    assert journal._locks is None


def test_scope_entry_failure_releases_both_flocks(preserved, monkeypatch):
    from contextlib import contextmanager
    *_, journal, state = preserved
    @contextmanager
    def refused(*args):
        raise RuntimeError('模擬 proof scope 進入失敗')
        yield
    monkeypatch.setattr(preservation, 'historical_proof_scope', refused)
    with pytest.raises(RuntimeError, match='模擬 proof scope'):
        with journal.state_scope(state):
            pass
    assert journal._locks is None
    for path in (journal.repo_root / 'repo.lock', state / 'publisher.lock'):
        with path.open('a+') as competitor:
            fcntl.flock(competitor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_unlocked_inherited_descriptor_never_enables_proof(preserved, monkeypatch):
    *_, journal, state = preserved
    with (state / 'runtime-work.lock').open('r+') as inherited:
        token = runtime._WORK_LEASE.set(None)
        monkeypatch.setenv('PANTHEON_RUNTIME_WORK_LEASE_FD', str(inherited.fileno()))
        monkeypatch.setenv('PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT', str(state))
        try:
            with journal.state_scope(state):
                assert preservation.history_proof_context(journal.repo_root, preserved[0], state) is None
        finally:
            runtime._WORK_LEASE.reset(token)
