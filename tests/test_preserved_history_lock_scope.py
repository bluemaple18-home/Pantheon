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
    # 內容讀過一次後，放鎖前與下一把鎖只證明檔案未變動，不再重讀。
    with journal.state_scope(state):
        verify(preserved)
    assert len(reads) == 1
    # 沒有原生租約就不沿用，仍逐次完整讀內容。
    token = runtime._WORK_LEASE.set(None)
    try:
        preservation._reserved_registry(preserved[1], preserved[2], {}, historical=True)
    finally:
        runtime._WORK_LEASE.reset(token)
    assert len(reads) == 2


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
    with pytest.raises(promotion.PromotionError, match='preserved historical object changed after verification'):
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


def _forge_content(payload):
    before = payload.stat()
    payload.write_bytes(b'X' * before.st_size)
    os.utime(payload, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (payload.stat().st_size, payload.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def _replace_file(payload):
    twin = payload.with_name('twin')
    twin.write_bytes(payload.read_bytes())
    os.replace(twin, payload)


def _symlink_ancestor(payload):
    run = payload.parent
    moved = run.with_name('moved')
    run.rename(moved)
    run.symlink_to(moved)


DRIFTS = {
    '同大小且還原修改時間': _forge_content,
    '同內容換檔案': _replace_file,
    '新增檔案': lambda payload: payload.with_name('extra.txt').write_text('多出來的檔'),
    '刪除檔案': lambda payload: payload.unlink(),
    '祖先換成捷徑': _symlink_ancestor,
    '改權限': lambda payload: payload.chmod(0o600 if payload.stat().st_mode & 0o777 != 0o600 else 0o644),
}


@pytest.mark.parametrize('drift', DRIFTS.values(), ids=DRIFTS.keys())
@pytest.mark.parametrize('when', ['鎖外讀完到取鎖之間', '兩把鎖之間'])
def test_verified_history_rejects_any_later_drift(preserved, drift, when):
    queue, *_, journal, state = preserved
    if when == '兩把鎖之間':
        with journal.state_scope(state):
            verify(preserved)
    else:
        preservation.prepare_history(queue, state, lambda: None)
        assert preservation._verified_history()
    drift(preserved[3])
    with journal.state_scope(state):
        with pytest.raises(ValueError, match='closed run history authority is unknown'):
            verify(preserved)


@pytest.mark.parametrize('drift', DRIFTS.values(), ids=DRIFTS.keys())
def test_drift_inside_lock_still_blocks_release(preserved, drift):
    *_, journal, state = preserved
    with pytest.raises((promotion.PromotionError, OSError)):
        with journal.state_scope(state):
            verify(preserved)
            drift(preserved[3])
    assert journal._locks is None


def test_receipt_drift_between_locks_is_not_reused(preserved):
    *_, receipt, journal, state = preserved
    with journal.state_scope(state):
        verify(preserved)
    saved = activation.load_action_receipt(receipt)
    saved['plan']['state_root'] = '/tampered'
    activation._write_private_json(receipt, saved)
    with journal.state_scope(state):
        with pytest.raises(ValueError, match='preserved registry plan drift'):
            verify(preserved)


def test_harmless_metadata_change_falls_back_to_content(preserved):
    """只動時間、內容與權限都沒變：重讀內容後照常放行，不可誤擋發文。"""
    *_, journal, state = preserved
    with journal.state_scope(state):
        verify(preserved)
    os.utime(preserved[3])
    with journal.state_scope(state):
        verify(preserved)


@pytest.fixture
def prepared(preserved, monkeypatch):
    monkeypatch.setattr(publisher, '_STATE_LOCK_WAIT_SPENT', 0.0)
    monkeypatch.setattr(runtime, '_assert_capacity_stop_not_pending', lambda: None)
    original, calls = preservation.prepare_history, []
    def observed(*args):
        calls.append(preserved[-2]._locks is not None)
        return original(*args)
    monkeypatch.setattr(preservation, 'prepare_history', observed)
    return preserved, calls


def test_prepared_scope_reads_before_lock_and_yields_when_busy(prepared, monkeypatch):
    preserved, calls = prepared
    queue, *_, journal, state = preserved
    monkeypatch.setattr(publisher, 'STATE_LOCK_WAIT_SECONDS', 0.0)
    with publisher.prepared_state_scope(journal, queue, state) as admitted:
        assert admitted and calls == [False]
        rival = publisher.MutationJournal(journal.repo_root, journal.git)
        with publisher.prepared_state_scope(rival, queue, state) as second:
            assert not second
        verify(preserved)
    assert journal._locks is None and journal._scope_active is False


def test_immediate_yield_skips_reading_when_busy(prepared):
    preserved, calls = prepared
    queue, *_, journal, state = preserved
    with journal.state_scope(state) as admitted:
        assert admitted
        rival = publisher.MutationJournal(journal.repo_root, journal.git)
        with publisher.prepared_state_scope(rival, queue, state, blocking=False) as second:
            assert not second
    assert calls == []  # 鎖忙時不得先花十幾秒讀歷史保全
    with publisher.prepared_state_scope(journal, queue, state, blocking=False) as admitted:
        assert admitted and calls == [False]


def test_reading_and_waiting_share_one_process_budget(prepared, monkeypatch):
    """讀歷史與等鎖合計受限，且整個行程共用；用完只試一次，不逐件再等。"""
    preserved, _ = prepared
    queue, *_, journal, state = preserved
    clock = [100.0]
    monkeypatch.setattr(publisher.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(publisher.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    observed = preservation.prepare_history
    def slow(*args):
        clock[0] += 14
        return observed(*args)
    monkeypatch.setattr(preservation, 'prepare_history', slow)
    with journal.state_scope(state) as admitted:
        assert admitted
        rival = publisher.MutationJournal(journal.repo_root, journal.git)
        for _ in range(2):
            with publisher.prepared_state_scope(rival, queue, state) as second:
                assert not second
            monkeypatch.setattr(preservation, 'prepare_history', observed)
    assert clock[0] - 100 <= publisher.STATE_LOCK_WAIT_SECONDS


@pytest.mark.parametrize('may_wait', [False, True])
def test_capacity_stop_is_not_reported_as_busy(prepared, monkeypatch, may_wait):
    """停線須上拋；寫手單筆入口轉為保留原件，絕不讓 runner 把稿件結案。"""
    preserved, _ = prepared
    queue, *_, journal, state = preserved
    def stopping():
        raise runtime.RuntimeWorkBusy('守門員要停線')
    monkeypatch.setattr(runtime, '_assert_capacity_stop_not_pending', stopping)
    blocking = None if may_wait else False
    with pytest.raises(runtime.RuntimeWorkBusy):
        with publisher.prepared_state_scope(journal, queue, state, blocking=blocking):
            raise AssertionError('停線時不得取得准入')
    assert journal._locks is None and journal._scope_active is False
    monkeypatch.setattr(publisher, 'resolve_locale_policy', lambda *_: {'daily_total': 1, 'enabled_locales': ('ko',)})
    token = publisher._DISPATCH_MAY_WAIT.set(may_wait)
    try:
        with pytest.raises(publisher.CapacityStopHold, match='capacity stop pending'):
            publisher.assert_locale_dispatch(journal.repo_root, queue, state, {'run_id': 'any'}, publisher_journal=journal)
    finally:
        publisher._DISPATCH_MAY_WAIT.reset(token)


def test_history_is_prepared_once_per_process_and_checks_stop(preserved, monkeypatch):
    queue, *_, state = preserved
    checks = []
    preservation.prepare_history(queue, state, lambda: checks.append(1))
    assert checks == [1] and preservation._VERIFIED_HISTORY['prepared']
    monkeypatch.setattr(preservation, '_reserved_registry', lambda *a, **k: pytest.fail('同行程不得重讀'))
    preservation.prepare_history(queue, state, lambda: checks.append(1))
    assert checks == [1, 1]  # 已讀過仍要查停線，否則派稿檢查會漏掉中途落盤的停線


@pytest.mark.parametrize('stage', ['補稿', '派稿檢查', '推進稿件'])
def test_coordinator_ends_cycle_on_capacity_stop(tmp_path, monkeypatch, stage):
    """守門員要停線時整輪收工，不再推進其他 lane 或呼叫 runner。"""
    policy = {'daily_total': 1, 'enabled_locales': ('ko',)}
    monkeypatch.setattr(publisher, 'resolve_locale_policy', lambda *a, **k: policy)
    monkeypatch.setattr(coordinator, '_validate_formal_runtime', lambda *a, **k: None)
    monkeypatch.setattr(coordinator, 'seed_new_matrix_runs', lambda *a, **k: {'status': 'idle'})
    monkeypatch.setattr(publisher, 'legacy_article_ids', lambda *a: set())
    def stopping(*args, **kwargs):
        raise runtime.RuntimeWorkBusy('守門員要停線')
    if stage == '補稿':
        monkeypatch.setattr(coordinator, 'seed_new_matrix_runs', stopping)
    else:
        monkeypatch.setattr(publisher, 'locale_dispatch_holds', stopping)
    def forbidden(*args, **kwargs):
        raise AssertionError('停線後不得繼續推進')
    if stage == '推進稿件':
        def held(*args, **kwargs):
            raise publisher.CapacityStopHold('capacity stop pending')
        run = {'run_id': 'any', 'run_dir': str(tmp_path / 'run'), 'status': 'active'}
        monkeypatch.setattr(publisher, 'locale_dispatch_holds', lambda *a, **k: {})
        monkeypatch.setattr(coordinator, '_active_states', lambda *a: [dict(run)])
        monkeypatch.setattr(coordinator, '_active_run_integrity_block', lambda *a, **k: None)
        monkeypatch.setattr(coordinator, '_migrate_pending_jobs', lambda *a: None)
        monkeypatch.setattr(coordinator, 'seed_failed_translation_replacements', lambda *a, **k: None)
        monkeypatch.setattr(coordinator, '_brief', lambda *a: {'articles': []})
        monkeypatch.setattr(coordinator, '_lane_for_state', lambda *a: 'new')
        monkeypatch.setattr(coordinator, '_select_lane_states', lambda states, *a, **k: states)
        monkeypatch.setattr(coordinator, '_write_state', forbidden)
        policy['enabled_locales'] = ('ko', 'zh-TW')
        tick = held
    else:
        monkeypatch.setattr(coordinator, '_advance', forbidden)
        monkeypatch.setattr(coordinator, '_select_lane_states', forbidden)
        tick = forbidden
    result = coordinator.cycle_once(tmp_path / 'queue', tick=tick, process=forbidden, repo_root=tmp_path,
                                    publisher_state_root=tmp_path / 'state')
    assert result['status'] == 'busy' and result['reason'] == 'capacity stop pending'
    # coordinator.lock 已釋放，下一輪可直接進入。
    with (tmp_path / 'queue/coordinator.lock').open('a+') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)



@pytest.fixture
def moved_history(preserved, monkeypatch):
    """模擬只搬走舊保全目錄，佇列與原始收據本身不改寫。"""
    import hashlib
    import json
    import shutil

    _, _, row, payload, receipt, *_ = preserved
    root = receipt.parent / 'preserved-inflight'
    backup = root.rename(receipt.parent / 'backup')
    shutil.copytree(backup, root)
    mapping = {}
    for old in backup.rglob('*'):
        mapping[str(old.stat().st_ino)] = (root / old.relative_to(backup)).stat().st_ino
    proof = receipt.with_name('v1583e-restore-20261227.json')
    data = {'receipt_sha256': hashlib.sha256(receipt.read_bytes()).hexdigest(),
            'receipt_inode': receipt.stat().st_ino, 'inodes': mapping}
    proof.write_text(json.dumps(data, sort_keys=True, separators=(',', ':')))
    proof.chmod(0o600)
    monkeypatch.setattr(preservation, '_RESTORED_RECEIPT', receipt, raising=False)
    monkeypatch.setattr(preservation, '_RESTORATION_SHA256',
                        hashlib.sha256(proof.read_bytes()).hexdigest(), raising=False)
    return preserved, proof


def test_verified_historical_copy_preserves_pinned_proof(moved_history):
    case, proof = moved_history
    _, path, row, *_ = case
    with pytest.raises(promotion.PromotionError):
        preservation._reserved_registry(path, row, historical=False)
    assert preservation._reserved_registry(path, row, historical=True) == row['identity_envelope']
    proof.write_text('{}')
    with pytest.raises(promotion.PromotionError):
        preservation._reserved_registry(path, row, historical=True)


@pytest.mark.parametrize('change', ['proof', 'proof_link', 'receipt', 'content', 'mode', 'copy', 'registry'])
def test_restoration_rejects_later_changes(moved_history, change):
    case, proof = moved_history
    _, path, row, payload, receipt, *_ = case
    preservation._reserved_registry(path, row, historical=True)
    if change == 'proof':
        proof.write_text('{}')
    elif change == 'proof_link':
        target = proof.rename(proof.with_suffix('.moved'))
        proof.symlink_to(target)
    elif change == 'receipt':
        receipt.write_bytes(receipt.read_bytes() + b' ')
    elif change == 'content':
        payload.write_text('已變更')
    elif change == 'mode':
        payload.chmod((payload.stat().st_mode & 0o777) ^ 0o100)
    else:
        target = payload if change == 'copy' else path
        other = target.with_suffix('.copy')
        other.write_bytes(target.read_bytes())
        other.chmod(target.stat().st_mode & 0o777)
        other.replace(target)
    with pytest.raises((promotion.PromotionError, activation.RuntimeActivationError)):
        preservation._reserved_registry(path, row, historical=True)


@pytest.mark.parametrize('with_old_proof', [False, True])
def test_second_cross_volume_copy_verifies_full_history(preserved, monkeypatch, with_old_proof):
    """重播跨碟後再次複製；舊證明 inode 不再代表內容，但原證明位元仍封緘。"""
    import hashlib
    import json
    import shutil
    _, path, row, payload, receipt, *_ = preserved
    if with_old_proof:
        mapping = {}
        entries = activation.load_action_receipt(receipt)['plan']['inflight_preservation']['entries']
        def collect(item):
            mapping[str(item['inode'])] = item['inode']
            for child in item.get('children', {}).values():
                collect(child)
        for entry in entries:
            collect(entry['identity'])
        proof = receipt.with_name('v1583e-restore-20261227.json')
        activation._write_private_json(proof, {'receipt_sha256': hashlib.sha256(receipt.read_bytes()).hexdigest(),
            'receipt_inode': receipt.stat().st_ino, 'inodes': mapping})
        monkeypatch.setattr(preservation, '_RESTORED_RECEIPT', receipt)
        monkeypatch.setattr(preservation, '_RESTORATION_SHA256', hashlib.sha256(proof.read_bytes()).hexdigest())
        clone = receipt.with_suffix('.copy')
        shutil.copy2(receipt, clone)
        clone.replace(receipt)
    root = payload.parent.parent
    backup = root.rename(root.with_name('external-original'))
    shutil.copytree(backup, root)
    with pytest.raises(promotion.PromotionError):
        preservation._reserved_registry(path, row, historical=False)
    assert preservation._reserved_registry(path, row, historical=True) == row['identity_envelope']
    _replace_file(payload)
    with pytest.raises(promotion.PromotionError, match='changed after verification'):
        preservation._reserved_registry(path, row, historical=True)


@pytest.mark.parametrize('drift', ['content', 'mode', 'extra', 'missing', 'symlink', 'hardlink'])
def test_initial_copy_does_not_relax_archived_content(preserved, drift):
    import shutil
    _, path, row, payload, *_ = preserved
    run = payload.parent
    backup = run.rename(run.with_name('external-run'))
    shutil.copytree(backup, run)
    if drift == 'content':
        payload.write_text('改壞舊稿')
    elif drift == 'mode':
        payload.chmod(payload.stat().st_mode ^ 0o100)
    elif drift == 'extra':
        payload.with_name('extra').write_text('多檔')
    elif drift == 'missing':
        payload.unlink()
    elif drift == 'symlink':
        payload.unlink()
        payload.symlink_to(backup / payload.name)
    else:
        payload.unlink()
        os.link(backup / payload.name, payload)
    with pytest.raises(promotion.PromotionError):
        preservation._reserved_registry(path, row, historical=True)


@pytest.mark.parametrize("target", ["receipt", "proof"])
@pytest.mark.parametrize("inside_scope", [False, True])
def test_same_bytes_receipt_and_proof_cannot_rebind_after_verification(moved_history, target, inside_scope):
    import shutil
    from contextlib import nullcontext
    case, proof = moved_history
    _, path, row, _, receipt, journal, state = case
    replace = receipt if target == "receipt" else proof
    scope = journal.state_scope(state) if inside_scope else nullcontext()
    with pytest.raises((promotion.PromotionError, ValueError)):
        with scope:
            verify(case)
            twin = replace.with_suffix(".copy")
            shutil.copy2(replace, twin)
            twin.replace(replace)
            verify(case)


@pytest.mark.parametrize("change", ["copy", "content", "delete", "symlink"])
@pytest.mark.parametrize("exit_check", [False, True])
def test_shared_receipt_view_rechecks_actual_restoration_proof(moved_history, change, exit_check):
    import shutil
    case, proof = moved_history
    _, path, row, *_ = case
    views={}
    preservation._reserved_registry(path, row, views, historical=True)
    if change == "copy":
        twin=proof.with_suffix(".copy")
        shutil.copy2(proof,twin)
        twin.replace(proof)
    elif change == "content":proof.write_text("{}")
    elif change == "delete":proof.unlink()
    else:
        moved=proof.rename(proof.with_suffix(".original"))
        proof.symlink_to(moved)
    with pytest.raises((promotion.PromotionError, ValueError)):
        if exit_check:
            coordinator._assert_closed_history_unchanged({"receipts":views})
        else:
            preservation._reserved_registry(path,row,views,historical=True)


def test_restoration_proof_requires_nonnull_stable_fingerprint(moved_history,monkeypatch):
    case, proof=moved_history
    actual=preservation._fingerprint
    monkeypatch.setattr(preservation,"_fingerprint",lambda path:None if path==proof else actual(path))
    with pytest.raises(promotion.PromotionError):
        preservation._reserved_registry(case[1],case[2],{},historical=True)


@pytest.mark.parametrize("warm", ["prepare", "query"])
@pytest.mark.parametrize("change", ["copy", "content", "delete", "symlink"])
def test_warm_history_query_exit_keeps_restoration_authority(moved_history,warm,change):
    import shutil
    case,proof=moved_history
    queue,path,row,*_=case
    if warm=="prepare":preservation.prepare_history(queue,case[-1],lambda:None)
    else:preservation._reserved_registry(path,row,{},historical=True)
    views={}
    preservation._reserved_registry(path,row,views,historical=True)
    if change=="copy":
        twin=proof.with_suffix(".copy");shutil.copy2(proof,twin);twin.replace(proof)
    elif change=="content":proof.write_text("{}")
    elif change=="delete":proof.unlink()
    else:
        original=proof.rename(proof.with_suffix(".original"));proof.symlink_to(original)
    with pytest.raises(ValueError):coordinator._assert_closed_history_unchanged({"receipts":views})


@pytest.mark.parametrize("provided_views", [False,True])
@pytest.mark.parametrize("warm", [False,True])
@pytest.mark.parametrize("change", ["copy","content","delete","symlink"])
def test_scope_proof_reuse_rechecks_actual_restoration(moved_history,provided_views,warm,change):
    import shutil
    case,proof=moved_history
    queue,path,row,_,_,journal,state=case
    if warm:preservation.prepare_history(queue,state,lambda:None)
    rejected=False
    with pytest.raises(promotion.PromotionError):
        with journal.state_scope(state):
            verify(case)
            if change=="copy":
                twin=proof.with_suffix(".copy");shutil.copy2(proof,twin);twin.replace(proof)
            elif change=="content":proof.write_text("{}")
            elif change=="delete":proof.unlink()
            else:
                original=proof.rename(proof.with_suffix(".original"));proof.symlink_to(original)
            context=preservation.history_proof_context(journal.repo_root,queue,state)
            try:preservation._reserved_registry(path,row,{} if provided_views else None,historical=True,proof_context=context)
            except promotion.PromotionError:
                rejected=True
                raise
    assert rejected,"proof快路徑應即時拒絕，不能等下一次查詢才發現"
