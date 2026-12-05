"""6dad 錯用 MACL profile 後，以同筆原件保全接續；全為微型 fixture。"""
import copy
import hashlib
import os
from pathlib import Path

import pytest
from test_retired_actor_preservation import (
    case, readonly_source, _plan, _run, _reseal, _write,
    activation, promotion,
)


KIND = 'sixdad-profile-recovery-v1'


def _snapshot(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        s = os.fstat(fd)
        return {'path': str(path), 'device': s.st_dev, 'inode': s.st_ino,
                'mode': s.st_mode, 'uid': s.st_uid, 'gid': s.st_gid,
                'mtime_ns': s.st_mtime_ns, 'ctime_ns': s.st_ctime_ns,
                'flags': s.st_flags, 'names': sorted(os.listdir(fd)),
                'xattrs_hex': promotion._rp_raw_directory_attrs(fd)}
    finally:
        os.close(fd)


def _seed(c):
    """真原生無 MACL 的空副本，刻意綁入錯的 MACL profile。"""
    target = c['tx'] / 'retired-verify'
    c['binding']['restore_root_creation'] = {
        'kind': 'restore-root-macl-initialization-v1',
        'root': str(c['root']), 'transaction_root': str(c['tx']),
        'restore_root': str(target), 'xattrs_hex': {'com.apple.macl': '00' * 72},
    }
    _reseal(c)
    plan = _plan(c)
    with pytest.raises(promotion.PromotionError, match='native initialization attributes or namespace drift'):
        _run(c, plan)
    failed = activation.load_action_receipt(c['tx'] / 'publisher-guard-receipt.json')
    assert failed['status'] == 'ARCHIVED' and failed['removed_count'] == 0
    snapshot = _snapshot(target)
    assert snapshot['names'] == [] and set(snapshot['xattrs_hex']) <= {'com.apple.provenance'}
    assert failed['verification']['pending_directory']['native_initialization']['state'] == 'INTENT'
    old_binding = c['scratch'] / 'failed-profile-binding.json'
    _write(old_binding, copy.deepcopy(c['binding']))
    old_go = dict(c['binding']['approval'])
    original = c['scratch'] / 'failed-profile-receipt.json'
    _write(original, failed)
    snap = c['scratch'] / 'failed-profile-directory.json'
    _write(snap, snapshot)
    stack = c['scratch'] / 'failed-profile-stack.txt'
    stack.write_bytes(b'synthetic native initialization attributes or namespace drift\n')
    stack.chmod(0o600)
    def desc(path):
        return {'path': str(path), 'sha256': promotion.file_sha256(path)}
    c['binding'].pop('restore_root_creation')
    c['go'].pop('restore_root_creation', None)
    target_fields = {k: c['binding'].get(k) for k in (
        'source_head', 'source_files', 'metadata_policy', 'restore_root_creation')}
    authority = {'kind': KIND, 'predecessor_binding': desc(old_binding),
                 'predecessor_go': old_go, 'failed_receipt': desc(original),
                 'failed_directory': desc(snap), 'failure_stack': desc(stack),
                 'retained_leaf': 'retired-verify.unowned-' + desc(original)['sha256'][:20],
                 'target': target_fields}
    c['binding']['creation_recovery'] = authority
    c['go_path'] = c['scratch'] / 'ordinary-successor-go.json'
    c['binding']['approval'] = {'path': str(c['go_path']), 'sha256': ''}
    c['go']['creation_recovery_operations'] = ['retain-failed-pending-root', 'one-sixdad-generic-successor']
    _reseal(c)
    return plan, failed, snapshot, original


def test_sixdad_generic_successor_preserves_original_plan_and_pending_birth(case, readonly_source):
    c = case
    plan, failed, snapshot, original = _seed(c)
    saved = original.read_bytes()
    result = _run(c, plan, recovering=True)
    assert result['status'] == 'COMPLETE' and result['ex_release_reacquired']
    assert result['plan'] == failed['plan'] and result['plan_digest'] == failed['plan_digest']
    assert result['archive_sha256'] == failed['archive_sha256']
    assert hashlib.sha256(Path(result['archive']).read_bytes()).hexdigest() == failed['archive_sha256']
    assert original.read_bytes() == saved and not c['root'].exists()
    kept = c['tx'] / c['binding']['creation_recovery']['retained_leaf']
    assert kept.stat().st_ino == snapshot['inode'] and list(kept.iterdir()) == []
    record = result['executor_creation_recovery']
    assert record['kind'] == KIND and record['to']['restore_root_creation'] is None
    event = next(e for e in result['events'] if e['action'] == 'retired-retain-failed-initialization')
    assert event['outcome'] == 'READBACK' and event['verification_retained']
    assert event['verification_before'] == failed['verification']
    assert event['verification_before']['pending_directory']['native_initialization']['state'] == 'INTENT'
    assert 'executor_native_initialization' not in result
    assert _run(c, plan, recovering=True)['status'] == 'COMPLETE'


@pytest.mark.parametrize('point', ['before-intent', 'after-intent', 'after-rename',
                                 'after-readback', 'after-verification-retained'])
def test_sixdad_retention_interruption_same_successor_recovers(case, readonly_source, monkeypatch, point):
    c = case
    plan, failed, snapshot, original = _seed(c)
    saved = original.read_bytes()
    fired = []
    action = 'retired-retain-failed-initialization'
    def crash():
        fired.append(point)
        raise promotion.PromotionCrashStop('合成保全中斷 ' + point)
    with monkeypatch.context() as patch:
        if point in ('before-intent', 'after-intent'):
            method = promotion._pg_event
            def interrupted(request, receipt, event_action, **facts):
                if event_action == action and not fired and point == 'before-intent':
                    crash()
                value = method(request, receipt, event_action, **facts)
                if event_action == action and not fired:
                    crash()
                return value
            patch.setattr(promotion, '_pg_event', interrupted)
        elif point == 'after-rename':
            method = promotion._rp_creation_snapshot
            def interrupted(path, *args, **kwargs):
                if Path(path).name == c['binding']['creation_recovery']['retained_leaf'] and not fired:
                    crash()
                return method(path, *args, **kwargs)
            patch.setattr(promotion, '_rp_creation_snapshot', interrupted)
        elif point == 'after-readback':
            method = promotion._pg_finish
            def interrupted(request, receipt, event, **facts):
                value = method(request, receipt, event, **facts)
                if event['action'] == action and not fired:
                    crash()
                return value
            patch.setattr(promotion, '_pg_finish', interrupted)
        else:
            method = promotion._pg_save
            def interrupted(request, receipt):
                value = method(request, receipt)
                if not fired and any(e.get('action') == action and e.get('verification_retained')
                                     for e in receipt.get('events', [])):
                    crash()
                return value
            patch.setattr(promotion, '_pg_save', interrupted)
        with pytest.raises(promotion.PromotionCrashStop):
            _run(c, plan, recovering=True)
    assert fired and original.read_bytes() == saved
    result = _run(c, plan, recovering=True)
    assert result['status'] == 'COMPLETE' and result['plan'] == failed['plan']
    assert sum(e['action'] == action for e in result['events']) == 1
    assert (c['tx'] / c['binding']['creation_recovery']['retained_leaf']).stat().st_ino == snapshot['inode']


@pytest.mark.parametrize('fault', ['profile-returned', 'snapshot-macl', 'target', 'scope',
                                 'fs-helper', 'failed-started-purge', 'failed-complete-birth',
                                 'missing-scope', 'extra-key'])
def test_sixdad_bad_authority_refuses_before_retention(case, readonly_source, fault):
    c = case
    plan, failed, snapshot, original = _seed(c)
    authority = c['binding']['creation_recovery']
    if fault == 'profile-returned':
        c['binding']['restore_root_creation'] = copy.deepcopy(failed['plan']['binding']['restore_root_creation'])
    elif fault == 'snapshot-macl':
        path = Path(authority['failed_directory']['path'])
        snapshot['xattrs_hex']['com.apple.macl'] = '00' * 72
        authority['failed_directory']['sha256'] = _write(path, snapshot)
    elif fault == 'target':
        authority['target']['source_head'] = '1' * 40
    elif fault == 'scope':
        authority['retained_leaf'] = 'foreign-retained'
    elif fault == 'fs-helper':
        c['binding']['source_files']['scripts/pantheon_runtime_fs_authority.py'] = '1' * 64
    elif fault.startswith('failed-'):
        if fault == 'failed-started-purge':
            failed['remove_event'] = {'outcome': 'INTENT'}
        else:
            failed['verification']['pending_directory']['native_initialization']['state'] = 'COMPLETE'
        authority['failed_receipt']['sha256'] = _write(original, failed)
        authority['retained_leaf'] = 'retired-verify.unowned-' + authority['failed_receipt']['sha256'][:20]
    elif fault == 'missing-scope':
        c['go']['creation_recovery_operations'] = []
    else:
        authority['unknown_control'] = True
    _reseal(c)
    live = (c['tx'] / 'publisher-guard-receipt.json').read_bytes()
    with pytest.raises((activation.RuntimeActivationError, promotion.PromotionError)):
        _run(c, plan, recovering=True)
    assert (c['tx'] / 'publisher-guard-receipt.json').read_bytes() == live
    assert (c['tx'] / 'retired-verify').stat().st_ino == snapshot['inode']
    assert not (c['tx'] / authority['retained_leaf']).exists()


@pytest.mark.parametrize('kind', ['edc-creation-recovery-v1', 'edc-native-initialization-recovery-v1'])
def test_edc_recovery_kind_cannot_adopt_sixdad_shape(case, readonly_source, kind):
    c = case
    plan, _, snapshot, _ = _seed(c)
    c['binding']['creation_recovery']['kind'] = kind
    _reseal(c)
    with pytest.raises(activation.RuntimeActivationError):
        _run(c, plan, recovering=True)
    assert (c['tx'] / 'retired-verify').stat().st_ino == snapshot['inode']


def test_sixdad_material_validation_cannot_authorize_custody(case, readonly_source):
    c = case
    _, failed, snapshot, _ = _seed(c)
    unsigned = activation.load_action_receipt(c['bp'])
    unsigned['approval'] = {'path': str(c['scratch'] / 'NOT-ISSUED'), 'sha256': '0' * 64}
    info, _ = activation._retired_sixdad_profile_authority(unsigned, material_only=True)
    assert info['authorization_checked'] is False
    request = promotion._RetiredControllerRequest(c['tx'], Path(c['binding']['manifest_path']))
    with pytest.raises(promotion.PromotionError, match='material-only proof'):
        promotion._rp_creation_custody(unsigned, failed, request, lambda: None, execute=True, _info=info)
    assert (c['tx'] / 'retired-verify').stat().st_ino == snapshot['inode']


@pytest.mark.parametrize('point', ['retained', 'first-file'])
def test_sixdad_expiry_preserves_recoverable_prefix(case, readonly_source, monkeypatch, point):
    c = case
    plan, failed, _, original = _seed(c)
    saved = original.read_bytes()
    fired = []
    deadline = c['binding']['window']['expires'] + 1
    with monkeypatch.context() as patch:
        def expire():
            fired.append(point)
            patch.setattr(activation.time, 'time', lambda: deadline)
        if point == 'retained':
            method = promotion._pg_finish
            def interrupted(request, receipt, event, **facts):
                value = method(request, receipt, event, **facts)
                if event['action'] == 'retired-retain-failed-initialization' and not fired:
                    expire()
                return value
            patch.setattr(promotion, '_pg_finish', interrupted)
        else:
            method = promotion._rp_restore_leaf
            def interrupted(tf, member, root, name, entry, **kwargs):
                value = method(tf, member, root, name, entry, **kwargs)
                if entry['metadata']['kind'] == 'file' and not fired:
                    expire()
                return value
            patch.setattr(promotion, '_rp_restore_leaf', interrupted)
        with pytest.raises((activation.RuntimeActivationError, promotion.PromotionError)):
            _run(c, plan, recovering=True)
    live = activation.load_action_receipt(c['tx'] / 'publisher-guard-receipt.json')
    assert fired and live['status'] == 'ARCHIVED' and live['removed_count'] == 0
    assert c['root'].exists() and not Path(live['claim']).exists()
    assert original.read_bytes() == saved
    assert _run(c, plan, recovering=True)['status'] == 'COMPLETE'


def test_sixdad_purge_prefix_recovers_after_original_name_is_gone(case, readonly_source):
    c = case
    plan, failed, _, _ = _seed(c)
    with pytest.raises(promotion.PromotionCrashStop):
        _run(c, plan, recovering=True, failure_injection='purge')
    partial = activation.load_action_receipt(c['tx'] / 'publisher-guard-receipt.json')
    assert partial['status'] == 'PURGING' and partial['removed_count'] == 0
    assert not c['root'].exists() and Path(partial['claim']).exists()
    assert partial['plan'] == failed['plan']
    result = _run(c, plan, recovering=True)
    assert result['status'] == 'COMPLETE' and not Path(result['claim']).exists()
