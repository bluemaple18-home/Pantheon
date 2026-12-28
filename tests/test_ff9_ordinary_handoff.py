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


def test_native_window_pair_requires_same_closed_incident(monkeypatch):
    from scripts import pantheon_content_runtime_promotion as promotion
    request=SimpleNamespace(capacity_stop_handoff=True, controlled_quiesce=True, attended_capacity_window=None)
    old={'manifest_digest':'a'*64,'attended_capacity_window':'原關閉窗口'}
    observed={'closed':False,'authority':{'incident_id':cap.FF9_PROOF.incident}}
    seen=[]
    monkeypatch.setattr(cap,'inspect',lambda value,**kw:seen.append(value) or observed)
    promotion._pg_window_pair(request,old,{})
    assert seen == [old]
    for fault in ('new_window','foreign','closed','uncontrolled'):
        observed.update(closed=fault=='closed', authority={'incident_id':'capacity-foreign' if fault=='foreign' else cap.FF9_PROOF.incident})
        request.controlled_quiesce=fault!='uncontrolled'
        with pytest.raises(promotion.PromotionError):
            promotion._pg_window_pair(request,old,{'attended_capacity_window':'不准另開'} if fault=='new_window' else {})


def test_guard_resolves_native_receipt_from_release_request_not_shared_barrier(tmp_path, monkeypatch):
    import types
    rt=cap.runtime
    release=tmp_path/'release';stage=release/'staged';stage.mkdir(parents=True)
    manifest_path=stage/'formal-manifest.json';write(manifest_path,{'queue_root':str(tmp_path/'queue')})
    transaction=tmp_path/'transactions'/'this';transaction.mkdir(parents=True)
    state=tmp_path/'state';state.mkdir()
    request_path=release/'request-promotion.json'
    write(request_path,{'capacity_stop_handoff':True,'transaction_root':str(transaction)})
    receipt_path=transaction/'publisher-guard-receipt.json'
    write(receipt_path,{'plan':{'guard_stop_authority':{'incident_id':rt.FF9_CAPACITY_INCIDENT}}})
    observed=[]
    monkeypatch.setattr(cap,'terminal_guard_pending',lambda path,manifest,**kwargs:observed.append(kwargs['receipt_path']) or True)
    node=next(n for n in ast.walk(ast.parse(Path(rt.__file__).read_text())) if isinstance(n,ast.FunctionDef) and n.name=='park_attended_guard')
    namespace=dict(vars(rt));namespace.update(args=SimpleNamespace(service_label=rt.SERVICE_LABELS[-1],
        manifest=manifest_path,barrier=state/'four-lane-activation.barrier'),state_root=state)
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(Path(rt.__file__)),'exec'),namespace)
    assert namespace['park_attended_guard']({'queue_root':str(tmp_path/'queue')}) is True
    assert observed == [receipt_path] and receipt_path.parent != state
    write(request_path,{'capacity_stop_handoff':False,'transaction_root':str(transaction)})
    assert namespace['park_attended_guard']({}) is False


@pytest.mark.parametrize('finalizer_fault',[None,'over_budget','missing_baseline','foreign_plan'])
def test_ff9_real_finalizer_and_real_normal_admission_share_one_proof(current_case,tmp_path,monkeypatch,finalizer_fault):
    import time
    from test_restart_reserve_handoff import test_completed_rollback_finalizer_and_real_runtime_reader_share_one_proof as chain
    from scripts import pantheon_content_runtime_promotion as promotion
    c=current_case
    c.proof=SimpleNamespace(**vars(c.proof),completed_rollback=False,terminal_window=False,
        reader=cap.guard._file_sha256(Path(cap.runtime.__file__)))
    c.proof.mode='NATIVE_PROMOTION_FF9_POSTBOOT_OWNER';c.proof.result='ATTENDED_FF9_ORDINARY_HANDOFF'
    monkeypatch.setattr(cap,'FF9_PROOF',c.proof)
    resume_path=Path(c.incident['resume_action_receipt']['path'])
    resume=json.loads(resume_path.read_bytes());journal=Path(resume['process_journal_path'])
    lineage=json.loads(journal.read_bytes())
    lineage.update(status='OBSERVED',sampled_at=cap.BOOT+200,active=[123],groups=[123],
        processes={'123':{'birth':[cap.BOOT+150,0],'ppid':1,'pgid':123}})
    write(journal,lineage)
    c.proof.resume_journal=cap.guard._file_sha256(journal)
    c.proof.original=cap.original_digest(c.incident)
    source=cap.activation.capture_file_identity(journal)
    monkeypatch.setattr(cap,'FF9_DEVICE',source['device'])
    monkeypatch.setattr(cap,'_ff9_seal',lambda record:cap.activation.capture_file_identity(Path(record['path'])))
    def witness():
        expected={k:lineage[k] for k in ('processes','groups','seen_labels','active','resample_required')}
        return {'epoch':{'device':source['device'],'volume_uuid':cap.FF9_VOLUME_UUID,'boot_uuid':cap.FF9_BOOT_UUID,
                         'boot_epoch':c.proof.boot_epoch},'resume':cap.activation.capture_file_identity(resume_path),
            'source':source,'source_sampled_at':lineage['sampled_at'],'cohort_sha256':cap.digest(expected),
            'previous_active':lineage['active'],'process_count':1,'previous_processes':lineage['processes'],
            'groups':lineage['groups'],'seen_labels':lineage['seen_labels'],'live':False,'current_pid_intersection':[]}
    def boundary():
        observed={'status':'OBSERVED','active':[],'resample_required':False,'processes':{},'groups':[],
                  'seen_labels':list(cap.runtime.SERVICE_LABELS[:-1]),'sampled_at':time.time()}
        return {**observed,'observation':observed,'previous_boot_lineage':witness()}
    original_setattr=monkeypatch.setattr
    def setattr_with_lineage(target,name,value,*args,**kwargs):
        if target is cap and name=='_processes':value=lambda *a,**k:boundary()
        return original_setattr(target,name,value,*args,**kwargs)
    original_save=promotion._pg_save
    def save(request,receipt):
        if not any(e['action']=='capacity-previous-boot-observed' for e in receipt['events']):
            observed=boundary()
            receipt['events'].insert(0,{'action':'capacity-previous-boot-observed','outcome':'READBACK',
                'boot_epoch':c.proof.boot_epoch,'process_boundary':observed,'proof_digest':cap.digest(observed)})
        return original_save(request,receipt)
    monkeypatch.setattr(promotion,'_pg_save',save)
    proxy=SimpleNamespace(setattr=setattr_with_lineage,setenv=monkeypatch.setenv,delenv=monkeypatch.delenv)
    chain(c,tmp_path,proxy,finalizer_fault,separate_manifest=True)


def test_current_bare_pass_without_formal_proof_stays_closed(tmp_path,monkeypatch):
    write(tmp_path/'capacity-guard-state.json',{'status':'PASS','recovery_incident':{
        'incident_id':cap.runtime.FF9_CAPACITY_INCIDENT,'status':'RECOVERED'}})
    monkeypatch.setenv('PANTHEON_FORMAL_RUNTIME','1')
    monkeypatch.setenv('PANTHEON_RUNTIME_SERVICE_LABEL',cap.runtime.SERVICE_LABELS[0])
    monkeypatch.setenv('PANTHEON_RUNTIME_QUEUE_ROOT',str(tmp_path))
    monkeypatch.delenv('PANTHEON_RUNTIME_MANIFEST',raising=False)
    with pytest.raises(cap.runtime.RuntimeWorkBusy):cap.runtime._assert_capacity_stop_not_pending()
