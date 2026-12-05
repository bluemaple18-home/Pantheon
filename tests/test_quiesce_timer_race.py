"""原完整quiesce與真本地EX：只讓既有離線launchctl fixture出現晚到與終態。"""
import copy,json,time
from pathlib import Path
import pytest
from test_retired_actor_preservation import case,_repair3_quiesce,promotion,runtime


@pytest.mark.parametrize('phase',['first-ex','after-disable'])
@pytest.mark.parametrize('busy_reads',[1,3])
def test_late_timer_naturally_exits_before_original_bootout(case,monkeypatch,phase,busy_reads):
    original=promotion._pg_observe
    seen={'busy':0,'started':False,'last_busy':False}
    target=next(k for k in runtime.SERVICE_LABELS if k.endswith('gemini-new'))
    def observed(request,commands,labels):
        rows=copy.deepcopy(original(request,commands,labels))
        in_ex=runtime._SHUTDOWN_LEASE.get() is not None
        disabled=any(e.get('action')=='quiesce-disable' and e.get('label')==target for e in (commands.receipt or {}).get('events',[]))
        matching=in_ex and target in labels and ((phase=='first-ex' and len(labels)==7) or (phase=='after-disable' and disabled and len(labels)==1))
        if matching and seen['busy']<busy_reads:
            seen['busy']+=1;seen['started']=True;seen['last_busy']=True
            rows[target]['identity'].update(states=['running'],pids=[91001])
        elif target in rows:
            seen['last_busy']=False
        if seen['started'] and target in rows and rows[target]['identity'] is not None:
            rows[target]['identity']['runs']=[rows[target]['identity']['runs'][0]+1]
        return rows
    stop=promotion._pg_q_stop
    def checked_stop(request,receipt,commands,label,**kwargs):
        result=stop(request,receipt,commands,label,**kwargs)
        if label==target:assert seen['last_busy'] is False
        return result
    monkeypatch.setattr(promotion,'_pg_observe',observed)
    monkeypatch.setattr(promotion,'_pg_q_stop',checked_stop)
    _,receipt=_repair3_quiesce(case)
    assert seen['busy']==busy_reads and receipt['status']=='QUIESCED'
    controls=[e for e in receipt['events'] if e['action'] in ('quiesce-disable','quiesce-bootout')]
    assert len(controls)==14 and all(e['outcome']=='READBACK' for e in controls)
    for label in runtime.SERVICE_LABELS:
        assert [(e['action'],e['phase']) for e in controls if e['label']==label]==[('quiesce-disable','ex'),('quiesce-bootout','ex')]


@pytest.mark.parametrize('fault',['persistent','unknown','absent'])
def test_unresolved_parent_refuses_and_original_cancel_restores(case,monkeypatch,fault):
    original=promotion._pg_observe
    def observed(request,commands,labels):
        rows=copy.deepcopy(original(request,commands,labels))
        if runtime._SHUTDOWN_LEASE.get() is not None and len(labels)==7:
            row=rows[runtime.SERVICE_LABELS[0]]
            if fault=='unknown':row['identity']['states']=[]
            elif fault=='absent':row['topology']='ABSENT'
            else:
                row['identity'].update(states=['running'],pids=[91001]);commands.deadline=time.monotonic()-1
        return rows
    monkeypatch.setattr(promotion,'_pg_observe',observed)
    with pytest.raises(promotion.PromotionError):_repair3_quiesce(case)
    receipt=json.loads((case['scratch']/'quiesce-transaction/publisher-guard-receipt.json').read_text())
    assert receipt['status']=='CANCELLED'
    assert not any(e['action']=='quiesce-bootout' for e in receipt['events'])


def test_wait_does_not_accept_an_unheld_ex(case):
    from types import SimpleNamespace
    receipt={'quiesce':{'authority':{'files':{'shutdown_lease':{'path':str(Path(case['manifest']['publisher_state_root'])/'runtime-work.lock')}}}}}
    with pytest.raises(Exception,match='shutdown lease|shutdown exclusion|held'):
        promotion._pg_q_wait_idle(None,receipt,SimpleNamespace(deadline=time.monotonic()+1),runtime.SERVICE_LABELS)


def test_idle_snapshot_after_deadline_cannot_extend_ex(case,monkeypatch):
    original=promotion._pg_observe
    def observed(request,commands,labels):
        rows=original(request,commands,labels)
        if runtime._SHUTDOWN_LEASE.get() is not None:commands.deadline=time.monotonic()-1
        return rows
    monkeypatch.setattr(promotion,'_pg_observe',observed)
    with pytest.raises(promotion.PromotionError,match='wait timeout'):_repair3_quiesce(case)
    receipt=json.loads((case['scratch']/'quiesce-transaction/publisher-guard-receipt.json').read_text())
    assert receipt['status']=='CANCELLED'
    assert not any(e['action']=='quiesce-bootout' for e in receipt['events'])
