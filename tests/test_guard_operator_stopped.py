"""原 Guard 已停服接續：隔離 launchd 替身、真本地 lease，不觸及正式服務。"""
from dataclasses import replace
from pathlib import Path
import copy
import fcntl
import json
import os
import subprocess
import pytest
import test_p1_07_pubguard_controller as t

p = t.controller
m = t.manifest


@pytest.fixture
def case():
    c = t.PublisherGuardControllerUnit()
    c.setUp()
    c._mixed_previous_full_target_fixture(current_full=True)
    for module in (p._pg_capacity_stop(), p._pg_capacity_stop().guard):
        (c.actor / 'scripts' / Path(module.__file__).name).write_bytes(Path(module.__file__).read_bytes())
    c.runner.loaded = {label: False for label in m.SERVICE_LABELS}
    c.runner.disabled = set(m.SERVICE_LABELS)
    try:
        yield c
    finally:
        c.doCleanups()


def qrequest(c, **kw):
    return p.PublisherGuardQuiesceRequest(
        source_repo=c.source, expected_remote=c.request.expected_remote,
        old_manifest_path=c.old_path, launch_agents_dir=c.launch,
        transaction_root=c.request.transaction_root, capacity_receipt_path=c.capacity_path,
        capacity_receipt_digest=p.file_sha256(c.capacity_path), admission_mode=kw.get('mode', 'operator_stopped'),
        wait_timeout_seconds=30, command_timeout_seconds=1)


def release_runner(c):
    def run(argv, *, timeout):
        operation = argv[argv.index('-C') + 2:] if argv[0] == '/usr/bin/git' else []
        output = None
        if operation == ['show', t.TARGET + ':package.json']: output = json.dumps({'version': '0.0.9'})
        if operation == ['rev-parse', 'refs/heads/main^{commit}']: output = t.TARGET
        if operation == ['cat-file', '-t', 'refs/tags/v0.0.9']: output = 'tag'
        if operation in (['rev-parse', 'refs/tags/v0.0.9^{commit}'], ['rev-parse', 'refs/tags/v0.0.9']):
            output = t.TARGET if operation[1].endswith('^{commit}') else 'a' * 40
        if operation[:1] == ['ls-remote'] and 'refs/tags/v0.0.9' in operation:
            output = ('a' * 40 + ' refs/tags/v0.0.9\n' + t.TARGET + ' refs/tags/v0.0.9^{}\n') if c.runner.remote == t.TARGET else ''
        if len(argv) > 2 and Path(argv[2]).name == 'check_release_record.py':
            output = json.dumps({'status': 'PASS', 'version': '0.0.9'})
        if output is not None: return subprocess.CompletedProcess(argv, 0, output, '')
        return c.runner(argv, timeout=timeout)
    return run


def test_stopped_entry_real_ex_proof_plan_prepare_and_cancel_keep_stopped(case, monkeypatch):
    c = case
    originals = {f: f.read_bytes() for f in c.launch.iterdir()}
    monkeypatch.setattr(p, '_pg_q_idle', lambda *a: pytest.fail('已停服不得等自然idle'))
    q = qrequest(c)
    receipt = p.quiesce_publisher_guard(q, runner=c.runner)
    assert receipt['status'] == 'QUIESCED'
    assert receipt['quiesce']['proof']['owned_events'] == []
    assert receipt['quiesce']['proof']['ex_released'] is True
    fd = os.open(c.state / 'runtime-work.lock', os.O_RDWR)
    try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally: os.close(fd)
    req = replace(c.request, controlled_quiesce=True, push_source=True, release_tag='v0.0.9')
    runner = release_runner(c)
    planned = p.plan_publisher_guard(req, runner=runner)
    prepared = p.prepare_publisher_guard(req, expected_plan_digest=planned['plan_digest'], runner=runner)
    assert prepared['status'] == 'PREPARED'
    cancelled = p.cancel_quiesce_publisher_guard(q, runner=c.runner)
    assert cancelled['status'] == 'CANCELLED'
    assert all(not v for v in c.runner.loaded.values()) and c.runner.disabled == set(m.SERVICE_LABELS)
    assert originals == {f: f.read_bytes() for f in originals}
    assert not c.runner.mutations() and not c.barrier.exists()


@pytest.mark.parametrize('bad', ['loaded', 'unknown', 'enabled', 'passive'])
def test_stopped_entry_rejects_mixed_or_wrong_mode_before_receipt(case, monkeypatch, bad):
    c = case
    if bad == 'loaded': c.runner.loaded[m.SERVICE_LABELS[0]] = True
    if bad == 'enabled': c.runner.disabled.remove(m.SERVICE_LABELS[0])
    if bad == 'unknown':
        old = p._pg_observe
        def unknown(*a, **kw):
            result = old(*a, **kw)
            result[m.SERVICE_LABELS[0]]['topology'] = 'UNKNOWN'
            return result
        monkeypatch.setattr(p, '_pg_observe', unknown)
    with pytest.raises(p.PromotionError):
        p.quiesce_publisher_guard(qrequest(c, mode='passive' if bad == 'passive' else 'operator_stopped'), runner=c.runner)
    assert not c.request.transaction_root.exists() and not c.runner.mutations()


def test_stopped_entry_busy_real_shared_lease_fails_without_starting_old(case, monkeypatch):
    c = case
    lease = m.runtime_shutdown_lease
    from contextlib import contextmanager
    @contextmanager
    def bounded(state, **kw):
        with lease(state, timeout_seconds=0): yield
    monkeypatch.setattr(m, 'runtime_shutdown_lease', bounded)
    fd = os.open(c.state / 'runtime-work.lock', os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with pytest.raises(p.PromotionError, match='shutdown deadline'):
            p.quiesce_publisher_guard(qrequest(c), runner=c.runner)
    finally: os.close(fd)
    assert c.receipt()['status'] == 'CANCELLED' and not c.runner.mutations()


@pytest.mark.parametrize('fault', ['descendant', 'authority', 'capacity'])
def test_stopped_entry_rejects_unresolved_boundaries(case, monkeypatch, fault):
    c = case
    if fault == 'descendant':
        monkeypatch.setattr(p, '_pg_q_no_processes', lambda *a: (_ for _ in ()).throw(p.PromotionError('active descendant')))
    elif fault == 'authority':
        old = p._pg_q_files
        def drift(*a, **kw):
            result, facts = old(*a, **kw)
            facts = copy.deepcopy(facts)
            if m._SHUTDOWN_LEASE.get() is not None: facts['controller']['sha256'] = 'f' * 64
            return result, facts
        monkeypatch.setattr(p, '_pg_q_files', drift)
    else:
        c.capacity_path.write_text('{}')
    with pytest.raises(p.PromotionError): p.quiesce_publisher_guard(qrequest(c), runner=c.runner)
    assert not c.runner.mutations() and all(not x for x in c.runner.loaded.values())


@pytest.mark.parametrize('tamper', ['ex', 'boundary', 'control', 'mode'])
def test_stopped_proof_rejects_incomplete_or_fabricated_control(case, tamper):
    c = case
    p.quiesce_publisher_guard(qrequest(c), runner=c.runner)
    receipt = c.receipt()
    if tamper == 'ex': receipt['events'] = [e for e in receipt['events'] if e['action'] != 'quiesce-acquire-ex']
    if tamper == 'boundary': receipt['events'] = [e for e in receipt['events'] if e['action'] != 'quiesce-process-boundary']
    if tamper == 'control': receipt['events'].append({'action': 'quiesce-enable'})
    if tamper == 'mode':
        receipt['quiesce']['proof']['admission_mode'] = 'passive'
        receipt['quiesce']['proof_digest'] = p._json_digest(receipt['quiesce']['proof'])
    p._pg_save(qrequest(c), receipt)
    with pytest.raises(p.PromotionError):
        p.plan_publisher_guard(replace(c.request, controlled_quiesce=True, push_source=True, release_tag='v0.0.9'), runner=release_runner(c))
    assert not c.runner.mutations()


def test_stopped_full_original_forward_releases_seven_and_real_barrier(case):
    c = case
    p.quiesce_publisher_guard(qrequest(c), runner=c.runner)
    req = replace(c.request, controlled_quiesce=True, push_source=True, release_tag='v0.0.9', lock_budget_seconds=60)
    runner = release_runner(c)
    planned = p.plan_publisher_guard(req, runner=runner)
    p.prepare_publisher_guard(req, expected_plan_digest=planned['plan_digest'], runner=runner)
    result = p.apply_publisher_guard(req, expected_plan_digest=planned['plan_digest'], runner=runner)
    assert result['status'] == 'HEALTHY'
    assert c.runner.disabled == set() and all(c.runner.loaded.values())
    assert m.validate_barrier(c.barrier, c.new)['status'] == 'PASS'
    assert len(c.runner.push_under_ex) == 1 and c.runner.push_under_ex == [True]
    assert all(not held for held in c.runner.health_under_ex)
    # 發布後只做原同收據讀回，不重啟／重送。
    mutations = list(c.runner.mutations())
    p.recover_publisher_guard(req, expected_plan_digest=planned['plan_digest'], runner=runner)
    assert c.runner.mutations() == mutations


def test_stopped_cancel_does_not_clear_publication_unknown(case):
    c = case
    q = qrequest(c)
    p.quiesce_publisher_guard(q, runner=c.runner)
    marker = c.state / 'push-outcome-unresolved.json'
    marker.write_text('{"original":"preserve"}')
    original = marker.read_bytes()
    with pytest.raises(p.PromotionError, match='same-receipt recovery'):
        p.cancel_quiesce_publisher_guard(q, runner=c.runner)
    assert marker.read_bytes() == original and not c.runner.mutations()
    assert c.receipt()['status'] == 'RESUME_REQUIRED'


def test_stopped_apply_partial_install_recovers_original_receipt_without_repush(case, monkeypatch):
    c = case
    p.quiesce_publisher_guard(qrequest(c), runner=c.runner)
    req = replace(c.request, controlled_quiesce=True, push_source=True, release_tag='v0.0.9', lock_budget_seconds=60)
    runner = release_runner(c)
    planned = p.plan_publisher_guard(req, runner=runner)
    p.prepare_publisher_guard(req, expected_plan_digest=planned['plan_digest'], runner=runner)
    original = p._pg_enable_target
    hit = []
    def fail(*args):
        if not hit:
            hit.append(True)
            raise p.PromotionError('isolated partial target installation')
        return original(*args)
    monkeypatch.setattr(p, '_pg_enable_target', fail)
    with pytest.raises(p.PromotionError, match='isolated partial'):
        p.apply_publisher_guard(req, expected_plan_digest=planned['plan_digest'], runner=runner)
    assert not c.barrier.exists() and len(c.runner.push_under_ex) == 1
    result = p.recover_publisher_guard(req, expected_plan_digest=planned['plan_digest'], runner=runner)
    assert result['status'] == 'HEALTHY' and len(c.runner.push_under_ex) == 1
    assert c.runner.disabled == set() and all(c.runner.loaded.values())


def test_stopped_rejected_source_push_cancels_without_restart_or_retry(case):
    c = case
    p.quiesce_publisher_guard(qrequest(c), runner=c.runner)
    req = replace(c.request, controlled_quiesce=True, push_source=True, release_tag='v0.0.9', lock_budget_seconds=60)
    runner = release_runner(c)
    planned = p.plan_publisher_guard(req, runner=runner)
    p.prepare_publisher_guard(req, expected_plan_digest=planned['plan_digest'], runner=runner)
    c.runner.push_behavior = 'rejected'
    with pytest.raises(p.PromotionError, match='source push remote OLD/UNKNOWN'):
        p.apply_publisher_guard(req, expected_plan_digest=planned['plan_digest'], runner=runner)
    assert c.receipt()['status'] == 'CANCELLED'
    assert not c.receipt()['touched_labels']
    assert all(not v for v in c.runner.loaded.values()) and c.runner.disabled == set(m.SERVICE_LABELS)
    assert len(c.runner.push_under_ex) == 1 and not c.runner.mutations()
    assert not c.barrier.exists()
