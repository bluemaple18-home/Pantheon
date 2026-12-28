"""本次事故交接保留原件、程序血緣與容量停損的回歸。"""
import ast
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace
import pytest
from scripts import pantheon_capacity_stop_handoff as cap
from test_restart_reserve_handoff import completed_rollback, rollback_unknown_handoff, write, sample, transaction


def test_real_policy_admits_current_incident():
    assert cap._policy("capacity-ff9cfaa8650168b57669").incident == "capacity-ff9cfaa8650168b57669"


@pytest.fixture
def current_case(completed_rollback, monkeypatch):
    c = rollback_unknown_handoff.__wrapped__(completed_rollback, monkeypatch,
        SimpleNamespace(param=cap.FF9_PROOF.incident))
    monkeypatch.setattr(cap, 'FF9_PROOF', c.proof)
    return c


def test_current_incident_is_supported_and_preserves_original(current_case):
    c = current_case
    before = c.state.read_bytes()
    assert cap._policy(c.incident['incident_id']) == c.proof
    assert cap.inspect(c.manifest, require_capacity=False)['closed'] is False
    assert c.state.read_bytes() == before
    assert c.incident['attempts_started'] == c.incident['max_attempts'] == 1
    assert c.incident['automatic_recovery_authorized'] is False
    assert c.incident['rollback']['status'] == 'ROLLBACK_UNKNOWN'


@pytest.mark.parametrize('fault', ['incident_id', 'attempts_started', 'automatic_recovery_authorized', 'original_file'])
def test_current_case_rejects_changed_authority(current_case, fault):
    c = current_case
    if fault == 'original_file':
        Path(c.incident['resume_action_receipt']['path']).write_text('{}')
    else:
        snapshot = json.loads(c.state.read_bytes())
        snapshot['recovery_incident'][fault] = {'incident_id':'capacity-foreign',
            'attempts_started':0, 'automatic_recovery_authorized':True}[fault]
        write(c.state, snapshot)
    before = c.state.read_bytes()
    with pytest.raises(cap.Preserve):
        cap.inspect(c.manifest, require_capacity=False)
    assert c.state.read_bytes() == before


@pytest.fixture
def native_original(tmp_path, monkeypatch):
    p = tmp_path/'original.json'
    identity = write(p, {'original':True})
    monkeypatch.setattr(cap, 'FF9_DEVICE', identity['device'])
    monkeypatch.setattr(cap, 'FF9_FROM_DEVICE', identity['device']-1)
    native = {'device':identity['device'], 'volume_uuid':cap.FF9_VOLUME_UUID,
              'boot_uuid':cap.FF9_BOOT_UUID}
    monkeypatch.setattr(cap.activation, 'retired_postboot_volume_identity', lambda p: dict(native))
    monkeypatch.setattr(cap.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=0,
        stderr='', stdout=f'{{ sec = {cap.FF9_PROOF.boot_epoch}, usec = 0 }}'))
    return p, identity, native


@pytest.mark.parametrize('fault', [None, 'device', 'inode', 'size', 'mtime_ns', 'sha256', 'boot_uuid', 'volume_uuid', 'replacement'])
def test_postboot_mapping_preserves_every_other_identity(native_original, fault):
    p, identity, native = native_original
    sealed = {**identity, 'device':cap.FF9_FROM_DEVICE}
    before = p.read_bytes()
    if fault in {'boot_uuid','volume_uuid'}:
        native[fault] = 'wrong'
    elif fault == 'replacement':
        replacement = p.with_name('replacement'); replacement.write_bytes(before)
        replacement.chmod(0o600); replacement.replace(p)
    elif fault:
        sealed[fault] = '0'*64 if fault == 'sha256' else sealed[fault]+1
    if fault is None:
        assert cap._ff9_seal(sealed) == identity
    else:
        with pytest.raises(cap.Preserve): cap._ff9_seal(sealed)
    assert p.read_bytes() == before


@pytest.mark.parametrize('fault', ['capacity', 'rss', 'service_swap', 'missing_service_swap'])
def test_current_case_restart_budget_never_reopens_on_unknown_or_overflow(current_case, tmp_path, monkeypatch, fault):
    c = current_case
    request, receipt = transaction(c, tmp_path)
    observed = sample()
    monkeypatch.setattr(cap.guard, '_snapshot', lambda *a, **k: deepcopy(observed))
    cap.record_restart_sample(request, receipt, c.manifest, 'before-bootstrap')
    if fault == 'capacity': observed['bytes'] += cap.guard.RECOVERY_PROJECTED_RESTART_BYTES+1
    elif fault == 'rss': observed['rss_bytes'] += cap.guard.RECOVERY_RSS_GROWTH_LIMIT_BYTES+1
    elif fault == 'service_swap': observed['service_swap_used_bytes'] += cap.guard.RECOVERY_SWAP_GROWTH_LIMIT_BYTES+1
    else: observed['service_swap_available'] = False
    before = c.state.read_bytes()
    with pytest.raises(cap.Preserve):
        cap.record_restart_sample(request, receipt, c.manifest, 'after-bootstrap:'+cap.runtime.SERVICE_LABELS[0])
    assert c.state.read_bytes() == before


def test_missing_previous_boot_proof_is_rejected():
    with pytest.raises(cap.Preserve, match='不可省略'):
        cap._epoch_event_evidence({'events':[]}, [{'observation':{}}], {},
            {'incident_id':cap.FF9_PROOF.incident}, cap.FF9_PROOF.boot_epoch)


def test_real_window_qualification_functions_unchanged():
    import subprocess
    root = Path(cap.__file__).resolve().parents[1]
    base = subprocess.run(['git','-C',str(root),'show','HEAD:scripts/pantheon_content_runtime_manifest.py'],
        capture_output=True, text=True, check=True).stdout
    names = {'_attended_window_fields','validate_attended_capacity_window','hold_attended_capacity_window'}
    def qualified(source):
        return {n.name:ast.dump(n, include_attributes=False) for n in ast.parse(source).body
                if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names}
    assert qualified(base) == qualified(Path(cap.runtime.__file__).read_text())
    assert len(qualified(base)) == 3


@pytest.mark.parametrize('missing', ['authority', 'manifest', 'transaction'])
def test_guard_parking_requires_exact_native_transaction(tmp_path, monkeypatch, missing):
    p=tmp_path/'formal-manifest.json'; manifest={'manifest_digest':'a'*64};write(p,manifest)
    plan={'request':{'transaction_root':str(tmp_path),'capacity_stop_handoff':True},
        'manifest':cap.activation.capture_file_identity(p),'manifest_digest':manifest['manifest_digest'],
        'guard_stop_authority':{'incident_id':cap.FF9_PROOF.incident}}
    if missing=='authority':plan['guard_stop_authority']['incident_id']='capacity-foreign'
    elif missing=='manifest':plan['manifest']['inode']+=1
    else:plan['request']['transaction_root']=str(tmp_path/'foreign')
    receipt=tmp_path/'publisher-guard-receipt.json';write(receipt,{'plan':plan,'plan_digest':cap.digest(plan)})
    with pytest.raises(cap.Preserve):cap.terminal_guard_pending(p,manifest,receipt_path=receipt)
