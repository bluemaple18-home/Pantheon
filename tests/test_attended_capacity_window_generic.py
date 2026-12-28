"""有人在場視窗只參數化事故編號，原資格與封緘仍逐項拒絕。"""
import hashlib
import json
import os
import time
from copy import deepcopy
import pytest
from scripts import pantheon_content_runtime_manifest as runtime

INCIDENT = "capacity-ff9cfaa8650168b57669"

@pytest.fixture
def eligible(tmp_path):
    queue, state = tmp_path / "queue", tmp_path / "state"
    queue.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    receipt = {"status":"OPERATOR_REQUIRED","reasons":[],"growth_streak":0,"high_growth_streak":0,
        "recovery_incident":{"incident_id":INCIDENT,"status":"OPERATOR_REQUIRED",
        "recovery_failure":"restart_measurement_outside_reserve",
        "authorization_blocker":"partial_recovery_rollback_unknown",
        "automatic_recovery_authorized":False,"rollback_action_receipt":None,
        "rollback":{"status":"ROLLBACK_UNKNOWN","reason":"runtime_shutdown_lease_unavailable","services":{}}}}
    path=queue/"capacity-guard-state.json"
    def seal(value=receipt, duration=7200, incident=INCIDENT):
        path.write_text(json.dumps(value,sort_keys=True))
        path.chmod(0o600)
        st=path.stat(); start=int(time.time())-1
        return f"{st.st_dev}:{st.st_ino}:{hashlib.sha256(path.read_bytes()).hexdigest()}:{start}:{start+duration}:{incident}"
    return queue,state,receipt,path,seal

def test_current_incident_gets_bounded_window_without_rewriting_receipt(eligible):
    queue,state,receipt,path,seal=eligible
    window=seal();before=path.read_bytes()
    with runtime.hold_attended_capacity_window(window,state):
        result=runtime.validate_attended_capacity_window(window,queue,state)
        assert result["incident_id"] == INCIDENT
    assert path.read_bytes() == before
    with pytest.raises(runtime.RuntimeWorkBusy):
        runtime.validate_attended_capacity_window(window,queue,state)

@pytest.mark.parametrize("field,value", [
    ("status","PASS"),("reasons",["disk_low"]),("growth_streak",1),("high_growth_streak",1),
    ("incident_id","capacity-00000000000000000000"),("incident_status","RECOVERED"),
    ("recovery_failure","other"),("authorization_blocker","other"),
    ("automatic_recovery_authorized",True),("rollback_action_receipt",{}),
    ("rollback",{"status":"ROLLBACK_COMPLETE"}),
])
def test_every_original_qualification_still_rejects(eligible,field,value):
    queue,state,receipt,path,seal=eligible
    changed=deepcopy(receipt)
    if field in {"status","reasons","growth_streak","high_growth_streak"}:
        changed[field]=value
    else:
        changed["recovery_incident"]["status" if field=="incident_status" else field]=value
    window=seal(changed)
    with runtime.hold_attended_capacity_window(window,state):
        with pytest.raises(runtime.RuntimeWorkBusy,match="not eligible"):
            runtime.validate_attended_capacity_window(window,queue,state)

def test_receipt_change_push_ambiguity_and_expiry_fail_closed(eligible,monkeypatch):
    queue,state,receipt,path,seal=eligible
    window=seal()
    with runtime.hold_attended_capacity_window(window,state):
        (state/"push-outcome-unresolved.json").write_text("{}")
        with pytest.raises(runtime.RuntimeWorkBusy):
            runtime.validate_attended_capacity_window(window,queue,state)
        (state/"push-outcome-unresolved.json").unlink()
        expires=runtime._attended_window_fields(window)[4]
        monkeypatch.setattr(runtime.time,"time",lambda:expires)
        with pytest.raises(runtime.RuntimeWorkBusy,match="closed"):
            runtime.validate_attended_capacity_window(window,queue,state)


def test_changed_receipt_bytes_fail_closed(eligible):
    queue,state,receipt,path,seal=eligible
    window=seal()
    with runtime.hold_attended_capacity_window(window,state):
        path.write_text(json.dumps(receipt)+" ")
        with pytest.raises(runtime.RuntimeWorkBusy,match="bytes changed"):
            runtime.validate_attended_capacity_window(window,queue,state)

def test_window_longer_than_two_hours_is_rejected(eligible):
    queue,state,receipt,path,seal=eligible
    with pytest.raises(runtime.RuntimeManifestError):
        runtime._attended_window_fields(seal(duration=7201))


def test_legacy_token_cannot_claim_current_incident(eligible):
    queue,state,receipt,path,seal=eligible
    window=seal().rsplit(":",1)[0]
    with runtime.hold_attended_capacity_window(window,state):
        with pytest.raises(runtime.RuntimeWorkBusy,match="not eligible"):
            runtime.validate_attended_capacity_window(window,queue,state)

@pytest.mark.parametrize("suffix", ["capacity-FF9CFAA8650168B57669", "capacity-"+"a"*19,
    "capacity-"+"a"*21,"other-"+"a"*20,"capacity-"+"a"*20+":", "capacity-"+"a"*20+":extra"])
def test_malformed_incident_suffix_fails_closed(eligible,suffix):
    queue,state,receipt,path,seal=eligible
    with pytest.raises(runtime.RuntimeManifestError):
        runtime._attended_window_fields(seal(incident=suffix))

@pytest.mark.parametrize("label", runtime.SERVICE_LABELS[:-1])
def test_formal_work_entry_uses_bound_current_incident(eligible,monkeypatch,label):
    queue,state,receipt,path,seal=eligible
    window=seal()
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME","1")
    monkeypatch.setenv("PANTHEON_RUNTIME_SERVICE_LABEL",label)
    monkeypatch.setattr(runtime,"_configured_attended_capacity_manifest",lambda:{
        "attended_capacity_window":window,"queue_root":str(queue),"publisher_state_root":str(state)})
    with runtime.hold_attended_capacity_window(window,state):
        with runtime.runtime_work_lease(state):
            pass
    with pytest.raises(runtime.RuntimeWorkBusy):
        with runtime.runtime_work_lease(state):
            pytest.fail("持有者關閉後不可繼續領稿")
