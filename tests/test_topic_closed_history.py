"""原控制器歷史結案退場的完整原件、故障重入與未知狀態回歸。"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_d648_terminal_handoff import terminal_case
from scripts import pantheon_capacity_stop_handoff as cap
from scripts import pantheon_content_runtime_manifest as runtime
from scripts import pantheon_content_runtime_promotion as promotion
from scripts import pantheon_content_release_preservation as preservation


@pytest.fixture
def history(terminal_case, monkeypatch):
    old = terminal_case
    initial = json.loads(old.path.read_bytes())
    cap.guard._write_state(old.path, {**initial, 'schema_version': 2, 'reasons': [], 'telemetry_gaps': []})
    event = promotion._pg_event(old.args[0], old.receipt, 'finalize-capacity-stop-handoff')
    with cap.terminal_writer(old.path):
        assert cap.finalize(*old.args)
    promotion._pg_finish(old.args[0], old.receipt, event, closed=True)
    root = old.path.parent.parent / 'ordinary-transaction'
    root.mkdir(mode=0o700)
    request = SimpleNamespace(transaction_root=root, old_manifest_path=old.args[0].new_manifest_path,
        new_manifest_path=root / 'next.json', controlled_quiesce=True, preserve_inflight=True,
        capacity_stop_handoff=False, attended_capacity_window=None)
    native = {'device': old.path.stat().st_dev, 'volume_uuid': 'local-volume', 'boot_uuid': 'local-boot'}
    monkeypatch.setattr(cap.activation, 'retired_postboot_volume_identity', lambda path: dict(native))
    before = old.path.read_bytes()
    plan = preservation.closed_history_plan(request, old.args[2])
    receipt = {'plan': {'closed_capacity_history': plan, 'barrier': str(root / 'not-published.barrier')},
               'events': [], 'status': 'PREPARED'}
    promotion._pg_save(request, receipt)
    return SimpleNamespace(old=old, request=request, receipt=receipt, before=before, plan=plan,
                           archive=Path(plan['archive']), image=Path(plan['after_image']), native=native)


def retire(case):
    with runtime.runtime_shutdown_lease(case.old.state, timeout_seconds=1):
        return preservation.retire_closed_history(case.request, case.receipt, case.old.args[2])


def test_closed_history_plan_is_readonly_and_same_generation_proof(history):
    case = history
    assert case.old.path.read_bytes() == case.before
    assert not case.archive.exists() and not case.image.exists()
    assert preservation.closed_history_plan(case.request, case.old.args[2], case.receipt) == case.plan
    successor = {**case.old.args[2], 'generation': 'unproven-next'}
    with pytest.raises(Exception, match='已結案收據不屬本次換版'):
        promotion._pg_guard_clear(successor)
    assert case.old.path.read_bytes() == case.before


def test_closed_history_requires_real_ex(history):
    with pytest.raises(Exception):
        preservation.retire_closed_history(history.request, history.receipt, history.old.args[2])
    assert history.old.path.read_bytes() == history.before and not history.archive.exists()


def test_closed_history_retirement_and_same_receipt_readback(history):
    case = history
    assert retire(case)['status'] == 'AFTER'
    assert case.archive.read_bytes() == case.before
    assert case.old.path.read_bytes() == case.image.read_bytes()
    current = json.loads(case.old.path.read_bytes())
    assert current['status'] == 'PASS' and 'recovery_incident' not in current
    assert promotion._pg_guard_clear({**case.old.args[2], 'generation': 'successor'})['status'] == 'PASS'
    identities = [cap.activation.capture_file_identity(path) for path in (case.archive, case.image, case.old.path)]
    assert retire(case)['status'] == 'AFTER'
    assert identities == [cap.activation.capture_file_identity(path) for path in (case.archive, case.image, case.old.path)]


@pytest.mark.parametrize('phase', ['archive-before', 'archive-after', 'image-before', 'image-after',
                                  'current-before', 'current-after', 'readback-before'])
def test_closed_history_faults_recover_same_receipt(history, monkeypatch, phase):
    case = history
    real_create, real_atomic, real_finish = preservation._history_create, cap.activation.maintenance_atomic, promotion._pg_finish
    def create(path, raw):
        name = 'archive' if path == case.archive else 'image'
        if phase == name + '-before':
            raise OSError('injected-before')
        value = real_create(path, raw)
        if phase == name + '-after':
            raise OSError('injected-after')
        return value
    def atomic(path, raw):
        if path == case.old.path and phase == 'current-before':
            raise OSError('injected-current-before')
        real_atomic(path, raw)
        if path == case.old.path and phase == 'current-after':
            raise OSError('injected-current-after')
    def finish(request, receipt, event, **details):
        if event['action'] == 'retire-closed-capacity' and phase == 'readback-before':
            raise OSError('injected-readback')
        return real_finish(request, receipt, event, **details)
    monkeypatch.setattr(preservation, '_history_create', create)
    monkeypatch.setattr(cap.activation, 'maintenance_atomic', atomic)
    monkeypatch.setattr(promotion, '_pg_finish', finish)
    with pytest.raises(OSError, match='injected'):
        retire(case)
    monkeypatch.setattr(preservation, '_history_create', real_create)
    monkeypatch.setattr(cap.activation, 'maintenance_atomic', real_atomic)
    monkeypatch.setattr(promotion, '_pg_finish', real_finish)
    case.receipt = cap.activation.load_action_receipt(case.request.transaction_root / 'publisher-guard-receipt.json')
    assert retire(case)['status'] == 'AFTER'
    assert case.archive.read_bytes() == case.before
    assert len([row for row in case.receipt['events'] if row['action'] == 'retire-closed-capacity']) == 1


@pytest.mark.parametrize('operand', ['current', 'archive', 'image'])
def test_closed_history_unknown_preserved_without_resume(history, monkeypatch, operand):
    case = history
    retire(case)
    path = {'current': case.old.path, 'archive': case.archive, 'image': case.image}[operand]
    cap.guard._write_state(path, {'status': 'UNKNOWN', 'evidence': operand})
    original = path.read_bytes()
    with pytest.raises(Exception):
        retire(case)
    assert path.read_bytes() == original
    assert case.archive.read_bytes() == (original if operand == 'archive' else case.before)


def test_closed_history_native_identity_drift_rejected(history):
    history.native['boot_uuid'] = 'another-boot'
    with pytest.raises(Exception, match='native volume/boot'):
        retire(history)
    assert not history.archive.exists() and history.old.path.read_bytes() == history.before


@pytest.mark.parametrize('fault', ['open', 'terminal-readback', 'wrong-generation'])
def test_closed_history_incomplete_authority_is_not_ordinary(history, fault):
    case = history
    if fault == 'terminal-readback':
        original = cap.activation.load_action_receipt(Path(case.plan['terminal_receipt']['path']))
        original['events'] = [row for row in original['events'] if row['action'] != 'finalize-capacity-stop-handoff']
        cap.guard._write_state(Path(case.plan['terminal_receipt']['path']), original)
    elif fault == 'open':
        current = json.loads(case.old.path.read_bytes())
        current['recovery_incident']['status'] = 'OPERATOR_REQUIRED'
        cap.guard._write_state(case.old.path, current)
    else:
        case.old.args[2]['generation'] = 'not-installed'
    before = case.old.path.read_bytes()
    with pytest.raises(Exception):
        preservation.closed_history_plan(case.request, case.old.args[2])
    assert case.old.path.read_bytes() == before and not case.archive.exists()


def test_closed_history_cancel_requires_forward_recovery(history):
    case = history
    retire(case)
    with pytest.raises(promotion.PromotionError, match='same-receipt recover'):
        promotion._pg_cancel_quiesce_locked(case.request, case.receipt, None)


def test_closed_history_healthy_guard_can_advance_only_after_owned_barrier(history, monkeypatch):
    import time
    case = history
    retire(case)
    current = json.loads(case.old.path.read_bytes())
    current['sampled_epoch'] = time.time()
    cap.guard._write_state(case.old.path, current)
    with pytest.raises(promotion.PromotionError):
        preservation.verify_closed_history(case.request, case.receipt)
    monkeypatch.setattr(promotion, '_pg_handoff_published', lambda receipt: True)
    observed = []
    monkeypatch.setattr(promotion, '_pg_capacity_stop_barrier', lambda receipt, manifest: observed.append(manifest))
    cap.guard._write_state(case.request.new_manifest_path, case.old.args[2])
    assert preservation.verify_closed_history(case.request, case.receipt)['status'] == 'ADVANCED'
    assert observed == [case.old.args[2]]
    assert case.archive.read_bytes() == case.before


def test_closed_history_after_replace_recovers_in_another_process(history, monkeypatch):
    """原子提交後未存READBACK，由另一Python程序取得真EX並延續同收據。"""
    import os
    import subprocess
    import sys
    case = history
    atomic = cap.activation.maintenance_atomic
    def interrupted(path, raw):
        atomic(path, raw)
        if path == case.old.path:
            raise OSError('after-replace-process-interruption')
    monkeypatch.setattr(cap.activation, 'maintenance_atomic', interrupted)
    with pytest.raises(OSError, match='process-interruption'):
        retire(case)
    monkeypatch.setattr(cap.activation, 'maintenance_atomic', atomic)
    program = '''
import json, sys
from pathlib import Path
from types import SimpleNamespace
from scripts import pantheon_content_runtime_promotion as c
from scripts import pantheon_content_release_preservation as p
from scripts import pantheon_content_runtime_manifest as r
root = Path(sys.argv[1])
receipt = c._pg_activation().load_action_receipt(root / 'publisher-guard-receipt.json')
plan = receipt['plan']['closed_capacity_history']
q = SimpleNamespace(transaction_root=root, old_manifest_path=Path(plan['old_manifest']['path']))
old = c._pg_activation().load_action_receipt(q.old_manifest_path)
c._pg_activation().retired_postboot_volume_identity = lambda path: plan['native']
with r.runtime_shutdown_lease(Path(old['publisher_state_root']), timeout_seconds=1):
    assert p.retire_closed_history(q, receipt, old)['status'] == 'AFTER'
print(json.dumps({'pid': __import__('os').getpid(), 'status': 'READBACK'}))
'''
    result = subprocess.run([sys.executable, '-B', '-c', program, str(case.request.transaction_root)],
                            cwd=Path(promotion.__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=15,
                            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['pid'] != os.getpid()
    case.receipt = cap.activation.load_action_receipt(case.request.transaction_root / 'publisher-guard-receipt.json')
    assert preservation.verify_closed_history(case.request, case.receipt)['status'] == 'AFTER'
    assert case.archive.read_bytes() == case.before
