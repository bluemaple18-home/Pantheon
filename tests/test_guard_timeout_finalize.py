"""原 Guard 訊號窗口回歸；只使用私有收據與真本機唯讀子程序。"""
import json
import os
import signal
from types import SimpleNamespace

import pytest

from scripts import pantheon_content_runtime_promotion as controller


@pytest.mark.parametrize("phase", ["intent", "pid"])
def test_alarm_during_spawn_seal_is_recoverable(tmp_path, monkeypatch, phase):
    """重現正式 SIGALRM 接點，不得留下無 PID 的 INTENT 永久阻擋收尾。"""
    txn = tmp_path / 'transaction'
    txn.mkdir(mode=0o700)
    request = SimpleNamespace(transaction_root=txn, command_timeout_seconds=1, release_tag=None)
    receipt = {'status': 'QUIESCING', 'events': []}
    save = controller._pg_save
    fired = False

    def interrupt_after_save(request, current):
        nonlocal fired
        save(request, current)
        if not fired and (('pid' in current['events'][-1]) == (phase == 'pid')):
            fired = True
            os.kill(os.getpid(), signal.SIGALRM)

    monkeypatch.setattr(controller, '_pg_save', interrupt_after_save)
    with controller._pg_watchdog(2), pytest.raises(controller.PromotionError, match='SIGALRM'):
        controller._PublisherGuardCommands(request, receipt)(['/bin/sleep', '3'])
    persisted = json.loads((txn / 'publisher-guard-receipt.json').read_text())
    event = persisted['events'][0]
    if phase == 'intent':
        assert event['outcome'] == 'NOT_SPAWNED'
        assert event['spawn_attempted'] is False
        assert event['child_terminal'] is event['group_terminal'] is False
        assert 'pid' not in event and 'pgid' not in event
    else:
        assert event.get('pgid')
        assert event['child_terminal'] is event['group_terminal'] is True
    controller._pg_resume_commands(request, persisted)


@pytest.fixture
def legacy_case(tmp_path, monkeypatch):
    """純合成原權威；所有檔案均位於可丟棄 fixture。"""
    import copy
    txn = tmp_path / 'transaction'
    txn.mkdir(mode=0o700)
    manifest = tmp_path / 'old.json'
    manifest.write_text(json.dumps({'manifest_digest': 'a' * 64}))
    manifest.chmod(0o600)
    original = tmp_path / 'original-controller.py'
    original.write_text('# 原封定測試來源\n')
    original.chmod(0o600)
    current = tmp_path / 'fixed-controller.py'
    current.write_text('# 修復測試來源\n')
    current.chmod(0o600)
    request = controller.PublisherGuardQuiesceRequest(
        tmp_path, 'fixture', manifest, tmp_path, txn, manifest, 'a' * 64)
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    lease = state / 'runtime-work.lock'
    lease.touch(mode=0o600)
    recorded = controller._pg_activation().capture_file_identity(original, require_private=False)
    authority = {'request': controller._pg_request_payload(request), 'injected_runner': False,
                 'files': {'controller': recorded, 'helpers': {'sealed': 'unchanged'},
                           'shutdown_lease': {'path': str(lease)}},
                 'original_disabled': [], 'original_services': {label: {'topology': 'LOADED'}
                    for label in controller.runtime_manifest.SERVICE_LABELS}}
    event = {'action': 'command', 'argv': ['/bin/launchctl', 'print',
             f'gui/{os.getuid()}/{controller.runtime_manifest.SERVICE_LABELS[0]}'],
             'outcome': 'INTENT', 'child_terminal': False, 'group_terminal': False}
    receipt = {'status': 'RESUME_REQUIRED', 'quiesce': {'authority': authority,
               'authority_digest': controller._json_digest(authority)}, 'events': [event],
               'errors': [{'phase': 'quiesce', 'ex_acquired': False,
                           'error': 'controller interrupted: SIGALRM'}]}
    # 原收據的未結事件後可以已有成功觀測；不能靠最後一個事件猜測。
    receipt['events'].append(dict(event, outcome='READBACK', pid=123456,
                                  pgid=123456, child_terminal=True, group_terminal=True))
    monkeypatch.setattr(controller, '_PG_TIMEOUT_CANCEL_AUTHORITY', controller._json_digest(authority))
    monkeypatch.setattr(controller, '_PG_TIMEOUT_CANCEL_CONTROLLER', recorded['sha256'])
    facts = copy.deepcopy(authority['files'])
    facts['controller'] = controller._pg_activation().capture_file_identity(current, require_private=False)
    monkeypatch.setattr(controller, '_pg_q_files', lambda *a, **k: ({'publisher_state_root': str(state)}, facts))
    return SimpleNamespace(request=request, receipt=receipt, event=event, original=original,
                           commands=SimpleNamespace(runner=None), facts=facts)


def test_cancel_reader_keeps_original_intent_and_authority(legacy_case):
    import copy
    c = legacy_case
    before = copy.deepcopy(c.receipt['quiesce'])
    controller._pg_q_authority(c.request, c.receipt, c.commands, restoring=True, require_capacity=False,
                               allow_legacy_readonly_cancel_reader=True)
    pending = controller._pg_legacy_readonly_cancel_event(c.request, c.receipt, c.commands)
    assert pending is c.event
    controller._pg_resume_commands(c.request, c.receipt, legacy_readonly_cancel=pending)
    assert c.receipt['quiesce'] == before
    assert c.event['outcome'] == 'INTENT'
    assert c.event['child_terminal'] is c.event['group_terminal'] is False
    assert c.event['readonly_cancel_disposition']['terminal_proven'] is False


@pytest.mark.parametrize('fault', ['bootout', 'wrong_uid', 'pid', 'unknown', 'event_error',
    'plan', 'proof', 'lease', 'ex', 'control_event', 'other_unsettled', 'no_quiesce_error',
    'wrong_digest', 'injected'])
def test_legacy_cancel_rejects_unproved_or_control_work(legacy_case, fault):
    c = legacy_case
    if fault == 'bootout': c.event['argv'][1] = 'bootout'
    elif fault == 'wrong_uid': c.event['argv'][2] = 'gui/0/foreign'
    elif fault == 'pid': c.event['pid'] = 123456
    elif fault == 'unknown': c.event['outcome'] = 'UNKNOWN'
    elif fault == 'event_error': c.event['error'] = 'unknown'
    elif fault == 'plan': c.receipt['plan'] = {}
    elif fault == 'proof': c.receipt['quiesce']['proof'] = {}
    elif fault == 'lease': c.receipt['lease'] = {}
    elif fault == 'ex': c.receipt['errors'][0]['ex_acquired'] = True
    elif fault == 'control_event': c.receipt['events'].append({'action': 'quiesce-disable'})
    elif fault == 'other_unsettled': c.receipt['events'].append(dict(c.event))
    elif fault == 'no_quiesce_error': c.receipt['errors'] = []
    elif fault == 'wrong_digest': c.receipt['quiesce']['authority_digest'] = '0' * 64
    elif fault == 'injected': c.commands.runner = lambda *a: None
    assert controller._pg_legacy_readonly_cancel_event(c.request, c.receipt, c.commands) is None
    with pytest.raises(controller.PromotionError, match='unbound command lineage'):
        controller._pg_resume_commands(c.request, c.receipt)


def test_second_signal_is_not_deferred():
    with pytest.raises(controller.PromotionError, match='SIGALRM'):
        with controller._pg_watchdog(2), controller._pg_command_spawn_window() as state:
            os.kill(os.getpid(), signal.SIGALRM)
            assert state['pending'] == signal.SIGALRM
            os.kill(os.getpid(), signal.SIGALRM)
            pytest.fail('第二次訊號不得繼續執行')


@pytest.mark.parametrize('fault', ['ordinary', 'forward', 'helper', 'original_changed'])
def test_cancel_reader_rejects_other_authority_drift(legacy_case, fault):
    c = legacy_case
    if fault == 'helper': c.facts['helpers']['sealed'] = 'changed'
    if fault == 'original_changed': c.original.write_text('# 漂移\n')
    with pytest.raises(controller.PromotionError, match='authority drift'):
        controller._pg_q_authority(c.request, c.receipt, c.commands,
            restoring=fault != 'forward', require_capacity=False,
            allow_legacy_readonly_cancel_reader=fault != 'ordinary')


def test_original_cancel_reaches_cancelled_without_control_operations(legacy_case, monkeypatch):
    import copy
    c = legacy_case
    original_authority = copy.deepcopy(c.receipt['quiesce'])
    observed = copy.deepcopy(original_authority['authority']['original_services'])
    monkeypatch.setattr(controller, '_pg_q_origin', lambda *args: None)
    monkeypatch.setattr(controller, '_pg_observe', lambda *args: copy.deepcopy(observed))
    monkeypatch.setattr(controller._pg_activation(), 'read_disabled_service_labels', lambda *a, **k: set())
    # commands 不可呼叫；如果誤走 enable/bootstrap/control，本測試立即失敗。
    result = controller._pg_cancel_quiesce_locked(c.request, c.receipt, c.commands)
    assert result['status'] == 'CANCELLED'
    assert result['quiesce'] == original_authority
    assert result['events'][0]['outcome'] == 'INTENT'
    assert not result['events'][0]['readonly_cancel_disposition']['terminal_proven']
    assert all(e['action'] == 'command' for e in result['events'])


def test_spawn_window_preserves_child_signal_mask():
    import subprocess
    import sys
    before = sorted(map(int, signal.pthread_sigmask(signal.SIG_BLOCK, set())))
    code = 'import json,signal;print(json.dumps(sorted(map(int,signal.pthread_sigmask(signal.SIG_BLOCK,set())))))'
    with controller._pg_watchdog(2), controller._pg_command_spawn_window():
        inherited = json.loads(subprocess.check_output([sys.executable, '-B', '-c', code], text=True))
    assert inherited == before


@pytest.mark.parametrize('kind', ['NOT_SPAWNED', 'UNKNOWN'])
def test_cancel_retry_keeps_original_intent_with_safe_readonly_followup(legacy_case, monkeypatch, kind):
    c = legacy_case
    extra = dict(c.event, outcome=kind, error='PromotionError: controller interrupted: SIGALRM')
    if kind == 'NOT_SPAWNED':
        extra['spawn_attempted'] = False
    else:
        extra.update(pid=1234567, pgid=1234567, child_terminal=True)
        def absent(pgid, sig):
            assert (pgid, sig) == (1234567, 0)
            raise ProcessLookupError
        monkeypatch.setattr(controller.os, 'killpg', absent)
    c.receipt['events'].append(extra)
    original_authority = json.dumps(c.receipt['quiesce'], sort_keys=True)
    observed = c.receipt['quiesce']['authority']['original_services']
    monkeypatch.setattr(controller, '_pg_q_origin', lambda *args: None)
    monkeypatch.setattr(controller, '_pg_observe', lambda *args: observed)
    monkeypatch.setattr(controller._pg_activation(), 'read_disabled_service_labels', lambda *a, **k: set())
    assert controller._pg_cancel_quiesce_locked(c.request, c.receipt, c.commands)['status'] == 'CANCELLED'
    assert c.event['outcome'] == 'INTENT'
    assert c.event['child_terminal'] is c.event['group_terminal'] is False
    assert json.dumps(c.receipt['quiesce'], sort_keys=True) == original_authority
    if kind == 'UNKNOWN': assert extra['terminal_revalidation']['group_absent'] is True


def test_cancel_retry_still_rejects_live_known_group(legacy_case, monkeypatch):
    c = legacy_case
    c.receipt['events'].append(dict(c.event, outcome='UNKNOWN', pid=1234567, pgid=1234567,
                                    child_terminal=False, error='interrupted'))
    pending = controller._pg_legacy_readonly_cancel_event(c.request, c.receipt, c.commands)
    assert pending is c.event
    monkeypatch.setattr(controller.os, 'killpg', lambda pgid, sig: None)
    with pytest.raises(controller.PromotionError, match='prior child group lineage UNKNOWN'):
        controller._pg_resume_commands(c.request, c.receipt, legacy_readonly_cancel=pending)
