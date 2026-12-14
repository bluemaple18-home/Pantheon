"""固定上下版的原控制器契約；所有副作用只在本機暫存根。"""
from dataclasses import fields
from scripts import pantheon_content_runtime_promotion as promotion


def test_release_contract_is_part_of_original_request():
    names = {item.name for item in fields(promotion.PublisherGuardRequest)}
    assert not {'preserve_inflight', 'runtime_restore'} & names

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import plistlib
from types import SimpleNamespace

import pytest

from scripts import pantheon_content_release_preservation as preservation
from scripts import pantheon_content_runtime_manifest as runtime
from scripts import agy_gemini_outbox as outbox


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    path.chmod(0o600)


def add_run(root, name, *, status='active', legacy=False):
    run = root / 'artifacts' / name
    brief = {'schema_version': 1, 'run_id': name, 'mode': 'create',
             'articles': [{'target': {'id': name.upper()}}]}
    write(run / 'brief.json', brief)
    row = {'run_id': name, 'run_dir': str(run), 'status': status, 'lane': 'new'}
    if not legacy:
        row['identity_envelope'] = promotion._run_identity_from_brief(brief)
    namespace = hashlib.sha256(name.encode()).hexdigest()[:24]
    path = root / 'queue/runs' / (namespace + '.json')
    write(path, row)
    return path, run, namespace


def add_job(root, namespace, *, processing=False):
    lane = root / 'queue/lanes/new'
    request = outbox.create_external_request(lane, namespace=namespace, role='writer', model='gemini-3.5-flash',
                                            prompt='本機在途樣本', response_schema={'type': 'object'}, transport_attempt=1)
    path = lane / 'outbox' / (request['job_id'] + '.json')
    if processing:
        target = lane / 'processing' / path.name
        target.parent.mkdir(exist_ok=True)
        path.rename(target)
        path = target
    return path, request


@pytest.fixture
def data_case(tmp_path):
    root = tmp_path.resolve()
    for name in ('queue', 'state', 'source', 'actor', 'logs'):
        (root / name).mkdir()
    (root / 'state/runtime-work.lock').touch(mode=0o600)
    tx = root / 'tx'
    tx.mkdir(mode=0o700)
    request = SimpleNamespace(source_repo=root / 'source', transaction_root=tx)
    manifest = {'queue_root': str(root / 'queue'), 'publisher_state_root': str(root / 'state'),
                'actor_root': str(root / 'actor'), 'log_root': str(root / 'logs')}
    return root, request, manifest


def sealed(request, manifest):
    plan = preservation.inventory(request, manifest)
    receipt = {'plan': {'inflight_preservation': plan}, 'events': []}
    receipt['plan_digest'] = promotion._json_digest(receipt['plan'])
    promotion._pg_save(request, receipt)
    return receipt


def test_published_namespace_residue_and_all_inflight_phases(data_case):
    root, request, manifest = data_case
    rows = [add_run(root, 'pending'), add_run(root, 'processing'),
            add_run(root, 'approved', status='complete'), add_run(root, 'published', status='complete'),
            add_run(root, 'legacy-failed', status='failed', legacy=True)]
    jobs = [add_job(root, row[2], processing=index == 1) for index, row in enumerate(rows)]
    write(root / 'state/ledger.json', {'schema_version': 1,
          'published_runs': [{'run_id': 'published', 'article_ids': ['PUBLISHED']}]})
    ledger = (root / 'state/ledger.json').read_bytes()
    receipt = sealed(request, manifest)
    assert receipt['plan']['inflight_preservation']['scope'] == 'all-registered-runs-and-owned-executable-requests'
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    assert all(not path.exists() for path, _ in jobs)
    assert json.loads(rows[0][0].read_bytes())['status'] == 'failed'
    assert json.loads(rows[2][0].read_bytes())['status'] == 'failed'
    assert rows[3][0].exists() and rows[3][1].exists()
    assert (root / 'state/ledger.json').read_bytes() == ledger
    assert receipt['inflight_preserved'] is True
    preservation.verify(request, receipt)
    assert {e['owner'] for e in receipt['events']} == {r for r in ('pending', 'processing', 'approved', 'published', 'legacy-failed')}


@pytest.mark.parametrize('fault', ['before-rename', 'after-rename', 'readback-save'])
def test_real_fs_crash_reentry_reads_same_intent(data_case, monkeypatch, fault):
    root, request, manifest = data_case
    _, _, namespace = add_run(root, 'pending')
    add_job(root, namespace)
    receipt = sealed(request, manifest)
    rename, finish = preservation._rename_exclusive, promotion._pg_finish
    triggered = []
    def interrupted(source, target):
        if not triggered:
            triggered.append(True)
            if fault == 'after-rename':
                rename(source, target)
            if fault != 'readback-save':
                raise promotion.PromotionCrashStop(fault)
        return rename(source, target)
    def finish_interrupted(*args, **kwargs):
        if fault == 'readback-save' and not triggered:
            triggered.append(True)
            raise promotion.PromotionCrashStop(fault)
        return finish(*args, **kwargs)
    if fault != 'readback-save':
        monkeypatch.setattr(preservation, '_rename_exclusive', interrupted)
    monkeypatch.setattr(promotion, '_pg_finish', finish_interrupted)
    with runtime.runtime_shutdown_lease(root / 'state'):
        with pytest.raises(promotion.PromotionCrashStop):
            preservation.preserve(request, receipt, manifest)
    monkeypatch.setattr(preservation, '_rename_exclusive', rename)
    monkeypatch.setattr(promotion, '_pg_finish', finish)
    # 重新載入 durable receipt，不沿用上次記憶體物件。
    receipt = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    assert all(e['outcome'] == 'READBACK' for e in receipt['events'])
    assert len(receipt['events']) == len(receipt['plan']['inflight_preservation']['entries'])


@pytest.mark.parametrize('fault', ['both', 'neither', 'drift', 'source-returned'])
def test_ambiguous_move_never_overwrites_original(data_case, monkeypatch, fault):
    root, request, manifest = data_case
    add_run(root, 'pending')
    receipt = sealed(request, manifest)
    entry = receipt['plan']['inflight_preservation']['entries'][0]
    rename = preservation._rename_exclusive
    def stop(source, destination):
        rename(source, destination)
        raise promotion.PromotionCrashStop('rename gap')
    monkeypatch.setattr(preservation, '_rename_exclusive', stop)
    with runtime.runtime_shutdown_lease(root / 'state'):
        with pytest.raises(promotion.PromotionCrashStop):
            preservation.preserve(request, receipt, manifest)
    source, target = Path(entry['source']), Path(entry['destination'])
    if fault == 'both':
        if target.is_dir(): source.mkdir()
        else: source.write_bytes(b'foreign')
    elif fault == 'neither':
        target.rename(root / 'retained-original')
    elif fault == 'drift':
        if target.is_dir(): (target / 'brief.json').write_bytes(b'drift')
        else: target.write_bytes(b'drift')
    else:
        target.rename(source)
        receipt['events'][0]['outcome'] = 'READBACK'
        promotion._pg_save(request, receipt)
    monkeypatch.setattr(preservation, '_rename_exclusive', rename)
    receipt = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    with runtime.runtime_shutdown_lease(root / 'state'):
        with pytest.raises(promotion.PromotionError):
            preservation.preserve(request, receipt, manifest)


def test_unknown_namespace_and_late_executable_fail_closed(data_case):
    root, request, manifest = data_case
    add_job(root, 'unknown')
    with pytest.raises(promotion.PromotionError, match='owner UNKNOWN'):
        sealed(request, manifest)
    assert list((root / 'queue/lanes/new/outbox').iterdir())


def test_late_response_remains_unselected_after_preservation(data_case):
    root, request, manifest = data_case
    _, _, namespace = add_run(root, 'pending')
    path, job = add_job(root, namespace)
    receipt = sealed(request, manifest)
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    late = root / 'queue/lanes/new/inbox' / path.name
    write(late, {'job_id': job['job_id'], 'request_sha256': job['request_sha256'], 'result': {}})
    preservation.verify(request, receipt)
    assert late.exists() and all(json.loads(p.read_bytes())['status'] == 'failed'
                                 for p in (root / 'queue/runs').iterdir())
    assert not path.exists()


def test_unheld_ex_refuses_any_move(data_case):
    root, request, manifest = data_case
    registry, _, _ = add_run(root, 'pending')
    receipt = sealed(request, manifest)
    with pytest.raises(Exception, match='shutdown|held|lease'):
        preservation.preserve(request, receipt, manifest)
    assert registry.exists() and not receipt['events']

@pytest.fixture
def controller_case(monkeypatch):
    """真原控制器、receipt、EX；Git/launchd/程序表為既有離線 adapter。"""
    import test_p1_07_pubguard_controller as unit
    monkeypatch.setattr(unit, 'controller', promotion)
    native = unit.LaunchdUnitRunner.__call__
    def quiesce_controls(self, argv, *, timeout):
        import subprocess
        tag = self.case.request.release_tag
        if tag is not None:
            output = None
            if Path(argv[0]).name == 'git':
                operation = argv[argv.index('-C') + 2:]
                while operation[:1] == ['-c']:
                    operation = operation[2:]
                ref = 'refs/tags/' + tag
                if operation == ['show', unit.TARGET + ':package.json']:
                    output = json.dumps({'version': tag[1:]})
                elif operation == ['rev-parse', 'refs/heads/main^{commit}']:
                    output = unit.TARGET
                elif operation == ['cat-file', '-t', ref]:
                    output = 'tag'
                elif operation == ['rev-parse', ref + '^{commit}']:
                    output = unit.TARGET
                elif operation == ['rev-parse', ref]:
                    output = 'a' * 40
                elif operation[0] == 'ls-remote' and ref in operation:
                    output = ('' if self.remote == unit.OLD else
                              f"{'a' * 40}\t{ref}\n{unit.TARGET}\t{ref}^{{}}\n")
            elif len(argv) > 2 and Path(argv[2]).name == 'check_release_record.py':
                output = json.dumps({'status': 'PASS', 'version': tag[1:]})
            if output is not None:
                self.commands.append(list(argv))
                return subprocess.CompletedProcess(argv, 0, output, '')
        if argv[:2] in (['/bin/launchctl', 'enable'], ['/bin/launchctl', 'disable']):
            self.commands.append(list(argv))
            label = argv[2].split('/')[-1]
            assert label in runtime.SERVICE_LABELS
            if argv[1] == 'disable':
                runtime.assert_runtime_shutdown_lease(self.case.state)
                self.disabled.add(label)
            else:
                self.disabled.discard(label)
            return subprocess.CompletedProcess(argv, 0, '', '')
        return native(self, argv, timeout=timeout)
    monkeypatch.setattr(unit.LaunchdUnitRunner, '__call__', quiesce_controls)
    host = unit.PublisherGuardControllerUnit()
    host.setUp()
    try:
        host._mixed_previous_full_target_fixture()
        host.prepare()
        assert host.apply()['status'] == 'HEALTHY'
        yield host, unit
    finally:
        host.doCleanups()


def next_request(host, unit):
    old, old_path = host.new, host.new_path
    old_root = host.actor
    actor = host.root / 'next-actor'
    (actor / '.git').mkdir(parents=True)
    (actor / 'scripts').mkdir()
    (actor / 'config').mkdir()
    (actor / 'config/agy_gemini_model_routes.v1.json').write_bytes(
        (old_root / 'config/agy_gemini_model_routes.v1.json').read_bytes())
    for module in (runtime, promotion._pg_activation(), promotion._pg_capacity_stop(), promotion._pg_capacity_stop().guard):
        (actor / 'scripts' / Path(module.__file__).name).write_bytes(Path(module.__file__).read_bytes())
    target = runtime.build_manifest(actor_root=actor, identity='next-runtime', generation='next-runtime',
              actor_head=unit.TARGET, queue_root=host.queue, publisher_state_root=host.state,
              log_root=host.log, python_executable=Path(old['python_executable']))
    target_path = host.root / 'next-manifest.json'
    runtime.write_manifest(target_path, target)
    ready = host.root / 'next-readiness'
    stage = host.root / 'next-stage'
    stage.mkdir()
    mapping = {old['actor_root']: str(actor), str(old_path): str(target_path),
               str(host.ready): str(ready),
               str(host.state / ('four-lane-activation-' + old['generation'] + '.barrier')):
               str(host.state / ('four-lane-activation-' + target['generation'] + '.barrier'))}
    for key in ('manifest_digest', 'runtime_digest', 'runtime_identity_digest', 'identity', 'generation', 'actor_head'):
        mapping[old[key]] = target[key]
    def relocate(value):
        if isinstance(value, dict): return {k: relocate(v) for k, v in value.items()}
        if isinstance(value, list): return [relocate(v) for v in value]
        if isinstance(value, str):
            if value in mapping and value != 'new': return mapping[value]
            for prefix in sorted(mapping, key=len, reverse=True):
                if prefix.startswith('/') and value.startswith(prefix + '/'):
                    return mapping[prefix] + value[len(prefix):]
        return value
    plists = []
    for label in runtime.SERVICE_LABELS:
        payload = relocate(plistlib.loads((host.launch / (label + '.plist')).read_bytes()))
        payload['EnvironmentVariables']['PANTHEON_RUNTIME_GENERATION'] = target['generation']
        p = stage / (label + '.plist')
        host.write_private(p, plistlib.dumps(payload))
        plists.append(p)
    q = promotion.PublisherGuardQuiesceRequest(source_repo=host.source,
          expected_remote=host.request.expected_remote, old_manifest_path=old_path,
          launch_agents_dir=host.launch, transaction_root=host.root / 'next-tx',
          capacity_receipt_path=host.capacity_path, capacity_receipt_digest=promotion.file_sha256(host.capacity_path),
          wait_timeout_seconds=5, command_timeout_seconds=1)
    host.runner.remote = unit.OLD
    qreceipt = promotion.quiesce_publisher_guard(q, runner=host.runner)
    assert qreceipt['status'] == 'QUIESCED'
    request = promotion.PublisherGuardRequest(source_repo=host.source,
          expected_remote=q.expected_remote, remote_ref='refs/heads/main', before_sha=unit.OLD, target_sha=unit.TARGET,
          old_manifest_path=old_path, new_manifest_path=target_path, staged_plists=tuple(plists),
          launch_agents_dir=host.launch, transaction_root=q.transaction_root,
          capacity_receipt_path=host.capacity_path, capacity_receipt_digest=q.capacity_receipt_digest,
          lock_budget_seconds=10, command_timeout_seconds=1, health_timeout_seconds=2,
          controlled_quiesce=True, push_source=True, release_tag="v0.0.9")
    host.old, host.old_path, host.old_actor = old, old_path, old_root
    host.new, host.new_path, host.actor, host.ready = target, target_path, actor, ready
    host.request = request
    return request, q


@pytest.mark.parametrize('interrupted', [False, True])
@pytest.mark.parametrize('push_behavior', ['accepted', 'error_accepted', 'timeout_accepted'])
def test_original_release_quiesce_prepare_apply_recover(controller_case, monkeypatch, interrupted, push_behavior):
    host, unit = controller_case
    _, _, ns = add_run(host.root, 'inflight')
    job_path, job = add_job(host.root, ns)
    request, q = next_request(host, unit)
    host.runner.push_behavior = push_behavior
    plan = promotion.plan_publisher_guard(request, runner=host.runner)
    receipt = promotion.prepare_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    assert receipt['status'] == 'PREPARED'
    original = preservation._rename_exclusive
    if interrupted:
        def crash(source, destination):
            original(source, destination)
            raise promotion.PromotionCrashStop('rename 後程序中斷')
        monkeypatch.setattr(preservation, '_rename_exclusive', crash)
        with pytest.raises(promotion.PromotionError, match='中斷'):
            promotion.apply_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
        assert all(not host.runner.loaded[label] for label in runtime.SERVICE_LABELS)
        monkeypatch.setattr(preservation, '_rename_exclusive', original)
        receipt = promotion.recover_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    else:
        receipt = promotion.apply_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    assert receipt['status'] == 'HEALTHY' and receipt['inflight_preserved']
    assert not job_path.exists()
    write(host.queue / 'lanes/new/inbox' / job_path.name,
          {'job_id': job['job_id'], 'request_sha256': job['request_sha256'], 'result': {}})
    control_count = len(host.runner.mutations())
    final = promotion.recover_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    assert final['status'] == 'HEALTHY' and len(host.runner.mutations()) == control_count
    assert len([e for e in final['events'] if e['action'] == 'source-push']) == 1
    assert host.runner.push_under_ex == [True]


def test_controlled_release_has_no_target_only_branch(controller_case):
    host, unit = controller_case
    request, _ = next_request(host, unit)
    mutations = len(host.runner.mutations())
    with pytest.raises(promotion.PromotionError, match='explicit release push'):
        promotion.plan_publisher_guard(replace(request, push_source=False, release_tag=None), runner=host.runner)
    assert len(host.runner.mutations()) == mutations and host.runner.push_under_ex == []







def test_two_process_reentry_after_hard_exit(data_case):
    import subprocess
    import sys
    root, request, manifest = data_case
    add_run(root, 'process-reentry')
    sealed(request, manifest)
    manifest_path = root / 'manifest-for-worker.json'
    write(manifest_path, manifest)
    script = r'''
import json,os,sys
from pathlib import Path
from types import SimpleNamespace
from scripts import pantheon_content_runtime_promotion as c
from scripts import pantheon_content_release_preservation as p
manifest_path=Path(sys.argv[1]); manifest=json.loads(manifest_path.read_bytes())
request=SimpleNamespace(transaction_root=manifest_path.parent/'tx',source_repo=manifest_path.parent/'source',old_manifest_path=manifest_path)
receipt=c._pg_activation().load_action_receipt(c._pg_receipt_path(request))
original=p._rename_exclusive
if sys.argv[2]=='crash':
    def interrupted(source,destination):
        original(source,destination)
        os._exit(79)
    p._rename_exclusive=interrupted
with c._pg_controller_lock(request), c.runtime_manifest.runtime_shutdown_lease(Path(manifest['publisher_state_root'])):
    p.preserve(request,receipt,manifest)
'''
    first = subprocess.run([sys.executable, '-B', '-c', script, str(manifest_path), 'crash'], capture_output=True, text=True)
    assert first.returncode == 79, first.stderr
    second = subprocess.run([sys.executable, '-B', '-c', script, str(manifest_path), 'recover'], capture_output=True, text=True)
    assert second.returncode == 0, second.stderr
    receipt = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    assert receipt['inflight_preserved'] and all(e['outcome'] == 'READBACK' for e in receipt['events'])
    assert len(receipt['events']) == len(receipt['plan']['inflight_preservation']['entries'])
    evidence = os.environ.get('TOPIC_RELEASE_EVIDENCE')
    if evidence:
        write(Path(evidence) / 'two-process-reentry-receipt.json', receipt)


def test_preservation_keeps_natural_new_matrix_prefix_reserved(data_case):
    from scripts import agy_gemini_coordinator as coordinator
    root, request, manifest = data_case
    prefix = coordinator._next_new_matrix_run_prefix(root / 'artifacts', root / 'queue')
    registry, _, _ = add_run(root, prefix + '-01')
    before = coordinator._next_new_matrix_run_prefix(root / 'artifacts', root / 'queue')
    receipt = sealed(request, manifest)
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    assert coordinator._next_new_matrix_run_prefix(root / 'artifacts', root / 'queue') == before
    row = json.loads(registry.read_bytes())
    assert row['status'] == 'failed' and row['run_id'] == prefix + '-01'
    assert not coordinator._active_states(root / 'queue')


def test_unresolved_publication_refuses_inventory_and_preservation(data_case):
    root, request, manifest = data_case
    registry, run_dir, _ = add_run(root, 'publication-pending')
    receipt = sealed(request, manifest)
    marker = root / 'state/push-outcome-unresolved.json'
    original = b'{"status":"UNKNOWN","owner":"publisher"}\n'
    marker.write_bytes(original)
    with pytest.raises(promotion.PromotionError, match='PUBLICATION_RECOVERY_REQUIRED'):
        preservation.inventory(request, manifest)
    with runtime.runtime_shutdown_lease(root / 'state'):
        with pytest.raises(promotion.PromotionError, match='PUBLICATION_RECOVERY_REQUIRED'):
            preservation.preserve(request, receipt, manifest)
    assert registry.exists() and run_dir.exists() and receipt['events'] == []
    assert marker.read_bytes() == original


@pytest.mark.parametrize('phase', ['before-stage', 'after-stage', 'before-exchange', 'after-exchange', 'readback-save'])
def test_registry_exchange_hard_exit_never_releases_run_id(data_case, phase):
    import subprocess
    import sys
    from scripts import agy_gemini_coordinator as coordinator
    root, request, manifest = data_case
    prefix = coordinator._next_new_matrix_run_prefix(root / 'artifacts', root / 'queue')
    registry, run_dir, _ = add_run(root, prefix + '-01')
    original_registry = registry.read_bytes()
    original_brief = (run_dir / 'brief.json').read_bytes()
    expected_prefix = coordinator._next_new_matrix_run_prefix(root / 'artifacts', root / 'queue')
    receipt = sealed(request, manifest)
    entry = next(item for item in receipt['plan']['inflight_preservation']['entries'] if 'reservation' in item)
    manifest_path = root / 'manifest-for-worker.json'
    write(manifest_path, manifest)
    script = r'''
import json,os,sys
from pathlib import Path
from types import SimpleNamespace
from scripts import pantheon_content_runtime_promotion as c
from scripts import pantheon_content_release_preservation as p
manifest_path=Path(sys.argv[1]); manifest=json.loads(manifest_path.read_bytes()); phase=sys.argv[2]
request=SimpleNamespace(transaction_root=manifest_path.parent/'tx',source_repo=manifest_path.parent/'source',old_manifest_path=manifest_path)
receipt=c._pg_activation().load_action_receipt(c._pg_receipt_path(request))
if phase!='recover':
    original_event=c._pg_event
    def event(*args,**kwargs):
        result=original_event(*args,**kwargs)
        if phase=='before-stage' and 'reservation' in result: os._exit(79)
        return result
    c._pg_event=event
    original_write=c._pg_activation()._write_private_json
    def write(path,payload,*args,**kwargs):
        if phase=='readback-save' and path==c._pg_receipt_path(request) and any(
                e.get('registry_reserved') and e.get('outcome')=='READBACK' for e in payload.get('events',[])):
            os._exit(79)
        result=original_write(path,payload,*args,**kwargs)
        if phase=='after-stage' and isinstance(payload,dict) and payload.get('runtime_preservation'):
            os._exit(79)
        return result
    c._pg_activation()._write_private_json=write
    original_exchange=p._exchange
    def exchange(source,destination):
        if phase=='before-exchange':os._exit(79)
        result=original_exchange(source,destination)
        if phase=='after-exchange':os._exit(79)
        return result
    p._exchange=exchange
with c._pg_controller_lock(request),c.runtime_manifest.runtime_shutdown_lease(Path(manifest['publisher_state_root'])):
    p.preserve(request,receipt,manifest)
'''
    first = subprocess.run([sys.executable, '-B', '-c', script, str(manifest_path), phase], text=True, capture_output=True)
    assert first.returncode == 79, first.stderr
    # 即使硬退出後尚未 recover，registry 路徑與自然 prefix 身分仍存在。
    assert registry.exists()
    assert coordinator._next_new_matrix_run_prefix(root / 'artifacts', root / 'queue') == expected_prefix
    second = subprocess.run([sys.executable, '-B', '-c', script, str(manifest_path), 'recover'], text=True, capture_output=True)
    assert second.returncode == 0, second.stderr
    finished = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    assert json.loads(registry.read_bytes())['status'] == 'failed'
    assert Path(entry['destination']).read_bytes() == original_registry
    artifact = Path(json.loads(registry.read_bytes())['run_dir'])
    assert (artifact / 'brief.json').read_bytes() == original_brief
    assert preservation.stamp(Path(entry['destination'])) == entry['identity']
    assert all(event['outcome'] == 'READBACK' for event in finished['events'])
    assert len(finished['events']) == len(finished['plan']['inflight_preservation']['entries'])
    evidence = os.environ.get('TOPIC_RELEASE_EVIDENCE')
    if evidence:
        write(Path(evidence) / ('registry-exchange-' + phase + '.json'), finished)


def test_reserved_same_id_and_late_response_cannot_reactivate(data_case):
    from scripts import agy_gemini_coordinator as coordinator
    from scripts import agy_content_publisher as publisher
    root, request, manifest = data_case
    prefix = coordinator._next_new_matrix_run_prefix(root / 'artifacts', root / 'queue')
    registry, run_dir, namespace = add_run(root, prefix + '-01', status='complete')
    brief = (run_dir / 'brief.json').read_bytes()
    job_path, job = add_job(root, namespace)
    receipt = sealed(request, manifest)
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    reserved_bytes = registry.read_bytes()
    row = json.loads(reserved_bytes)
    assert not coordinator._active_states(root / 'queue')
    assert publisher.collect_ready_runs(root / 'queue', root / 'state') == []
    # 重建舊 pathname 也不能以同 ID 再登記；指向封存目錄時只得到原 failed 記錄。
    run_dir.mkdir()
    (run_dir / 'brief.json').write_bytes(brief)
    with pytest.raises(ValueError, match='identity collision'):
        coordinator.register_run(run_dir, root / 'queue')
    archived_registration = coordinator.register_run(Path(row['run_dir']), root / 'queue')
    assert archived_registration['status'] == 'failed' and registry.read_bytes() == reserved_bytes
    late = root / 'queue/lanes/new/inbox' / job_path.name
    write(late, {'schema_version': 1, 'job_id': job['job_id'], 'request_sha256': job['request_sha256'],
                 'model': job['model'], 'completed_at': '2026-12-07T00:00:00+00:00', 'result': {'old': True}})
    next_prefix = coordinator._next_new_matrix_run_prefix(root / 'artifacts', root / 'queue')
    assert next_prefix != prefix
    _, _, next_namespace = add_run(root, next_prefix + '-01')
    _, next_job = add_job(root, next_namespace)
    assert next_job['job_id'] != job['job_id']
    with pytest.raises(outbox.ExternalJobPending):
        outbox.consume_external_response(root / 'queue/lanes/new', next_job)
    assert late.exists() and registry.read_bytes() == reserved_bytes


def test_next_transaction_recognizes_reservation_but_refuses_old_executable_job(data_case):
    root, request, manifest = data_case
    _, _, namespace = add_run(root, 'preserved-id')
    receipt = sealed(request, manifest)
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    next_tx = root / 'next-tx'
    next_tx.mkdir(mode=0o700)
    following = SimpleNamespace(source_repo=request.source_repo, transaction_root=next_tx)
    inventory = preservation.inventory(following, manifest)
    assert inventory['entries'] == []
    assert inventory['runs'][0]['identity_source'] == 'same_receipt_preservation'
    add_job(root, namespace)
    with pytest.raises(promotion.PromotionError, match='owner UNKNOWN'):
        preservation.inventory(following, manifest)


def test_publication_marker_readback_blocks_admission_and_later_verify(data_case, monkeypatch):
    root, request, manifest = data_case
    add_run(root, 'marker-readback')
    receipt = sealed(request, manifest)
    marker = root / 'state/push-outcome-unresolved.json'
    original = b'{"status":"UNKNOWN","original":"owner"}\n'
    native = promotion._pg_finish
    def finish(*args, **kwargs):
        result = native(*args, **kwargs)
        marker.write_bytes(original)
        return result
    monkeypatch.setattr(promotion, '_pg_finish', finish)
    with runtime.runtime_shutdown_lease(root / 'state'):
        with pytest.raises(promotion.PromotionError, match='PUBLICATION_RECOVERY_REQUIRED'):
            preservation.preserve(request, receipt, manifest)
    assert receipt.get('inflight_preserved') is not True and marker.read_bytes() == original
    with pytest.raises(promotion.PromotionError, match='PUBLICATION_RECOVERY_REQUIRED'):
        preservation.verify(request, receipt)
    assert marker.read_bytes() == original


@pytest.mark.parametrize('phase', ['before-apply', 'published-recover'])
def test_original_controller_unresolved_publication_cannot_report_healthy(controller_case, phase):
    host, unit = controller_case
    registry, artifact, _ = add_run(host.root, 'original-publication-owner')
    request, _ = next_request(host, unit)
    plan = promotion.plan_publisher_guard(request, runner=host.runner)
    promotion.prepare_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    if phase == 'published-recover':
        assert promotion.apply_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)['status'] == 'HEALTHY'
    marker = host.state / 'push-outcome-unresolved.json'
    original = b'{"status":"UNKNOWN","owner":"original-publisher"}\n'
    marker.write_bytes(original)
    function = promotion.apply_publisher_guard if phase == 'before-apply' else promotion.recover_publisher_guard
    with pytest.raises(promotion.PromotionError, match='PUBLICATION_RECOVERY_REQUIRED'):
        function(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    receipt = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    assert receipt['status'] != 'HEALTHY' and marker.read_bytes() == original
    if phase == 'before-apply':
        assert registry.exists() and artifact.exists()
        assert not any(event['action'] == 'preserve-inflight' for event in receipt['events'])
    else:
        preservation.stamp(Path(json.loads(registry.read_bytes())['run_dir']))




def test_repair2_published_ledger_article_mismatch_refuses_before_intent(data_case):
    root, request, manifest = data_case
    registry, artifact, namespace = add_run(root, 'published', status='complete')
    add_job(root, namespace)
    write(root / 'state/ledger.json', {'schema_version': 1,
          'published_runs': [{'run_id': 'published', 'article_ids': ['OTHER']}]})
    with pytest.raises(promotion.PromotionError, match='ledger identity mismatch'):
        preservation.inventory(request, manifest)
    assert registry.exists() and artifact.exists()
    assert not promotion._pg_receipt_path(request).exists()


@pytest.mark.parametrize('phase', ['during-remote', 'after-remote'])
def test_repair2_post_ex_publication_marker_refuses_healthy_then_readback_only(controller_case, monkeypatch, phase):
    host, unit = controller_case
    add_run(host.root, 'post-ex-owner')
    request, _ = next_request(host, unit)
    plan = promotion.plan_publisher_guard(request, runner=host.runner)
    promotion.prepare_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    marker = host.state / 'push-outcome-unresolved.json'
    payload = b'{"status":"UNKNOWN","owner":"publisher-after-ex"}\n'
    if phase == 'during-remote':
        native_observe, native_remote = promotion._pg_observe, promotion._pg_remote
        observed = []
        def observe(request, commands, labels):
            rows = native_observe(request, commands, labels)
            if runtime._SHUTDOWN_LEASE.get() is None and (commands.receipt or {}).get('inflight_preserved'):
                observed.append(True)
            return rows
        def remote(*args, **kwargs):
            result = native_remote(*args, **kwargs)
            if observed:
                marker.write_bytes(payload)
            return result
        monkeypatch.setattr(promotion, '_pg_observe', observe)
        monkeypatch.setattr(promotion, '_pg_remote', remote)
    else:
        native = promotion._pg_published_remote
        def published(*args, **kwargs):
            result = native(*args, **kwargs)
            marker.write_bytes(payload)
            return result
        monkeypatch.setattr(promotion, '_pg_published_remote', published)
    with pytest.raises(promotion.PromotionError):
        promotion.apply_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    assert marker.read_bytes() == payload
    receipt = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    assert receipt['status'] != 'HEALTHY'
    controls = len(host.runner.mutations())
    if phase == 'during-remote':
        monkeypatch.setattr(promotion, '_pg_observe', native_observe)
        monkeypatch.setattr(promotion, '_pg_remote', native_remote)
    else:
        monkeypatch.setattr(promotion, '_pg_published_remote', native)
    # 測試模擬原 Publisher 完成對帳後合法移除自己的 marker，產品不執行此動作。
    marker.unlink()
    result = promotion.recover_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    assert result['status'] == 'HEALTHY' and len(host.runner.mutations()) == controls


def test_repair2_valid_terminalized_history_with_missing_artifact_is_retained(data_case):
    from test_pantheon_content_runtime_promotion import _write_dangling_active_terminalization
    from scripts import agy_gemini_coordinator as coordinator
    root, request, manifest = data_case
    owner = SimpleNamespace(queue_root=root / 'queue')
    (owner.queue_root / 'runs').mkdir()
    run_id = 'legal-terminalized-history'
    state_path, original_receipt = _write_dangling_active_terminalization(owner, run_id=run_id,
                          run_dir=root / 'retired-missing' / run_id)
    registry = coordinator._state_path(run_id, owner.queue_root)
    state_path.rename(registry)
    before = registry.read_bytes(), original_receipt.read_bytes()
    result = preservation.inventory(request, manifest)
    assert result['entries'] == []
    assert result['runs'][0]['identity_source'] == 'terminalization_receipt'
    assert result['runs'][0]['lifecycle'] == 'terminal_abandoned'
    assert (registry.read_bytes(), original_receipt.read_bytes()) == before












def test_repair2_superseded_ledger_is_terminal_without_published_classification(data_case):
    root, request, manifest = data_case
    registry, artifact, ns = add_run(root, 'superseded', status='complete')
    job, _ = add_job(root, ns)
    write(root / 'state/ledger.json', {'schema_version': 1,
          'superseded_runs': [{'run_id': 'superseded', 'article_ids': ['SUPERSEDED']}]})
    receipt = sealed(request, manifest)
    owner = receipt['plan']['inflight_preservation']['runs'][0]
    assert owner['lifecycle'] == 'superseded_create' and owner['published'] is False
    before = registry.read_bytes(), (root / 'state/ledger.json').read_bytes()
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    assert registry.exists() and artifact.exists() and not job.exists()
    assert (registry.read_bytes(), (root / 'state/ledger.json').read_bytes()) == before
    assert receipt['plan']['inflight_preservation']['runs'][0]['lifecycle'] == 'superseded_create'


def test_repair2_ledger_mode_mismatch_is_not_inferred_from_compatible_lane(data_case):
    root, request, manifest = data_case
    add_run(root, 'published', status='complete')
    write(root / 'state/ledger.json', {'schema_version': 1,
          'translation_published_runs': [{'run_id': 'published', 'article_id': 'PUBLISHED'}]})
    with pytest.raises(promotion.PromotionError, match='ledger identity mismatch'):
        preservation.inventory(request, manifest)


@pytest.mark.parametrize('fault', ['bad-digest', 'active-missing', 'old-executable'])
def test_repair2_missing_artifact_history_refuses_invalid_or_executable_residue(data_case, fault):
    from test_pantheon_content_runtime_promotion import _write_dangling_active_terminalization
    from scripts import agy_gemini_coordinator as coordinator
    root, request, manifest = data_case
    owner = SimpleNamespace(queue_root=root / 'queue')
    (owner.queue_root / 'runs').mkdir()
    run_id = 'closed-history'
    state, proof = _write_dangling_active_terminalization(owner, run_id=run_id,
              run_dir=root / 'missing' / run_id, receipt_patch={'after_digest': '0' * 64} if fault == 'bad-digest' else None)
    registry = coordinator._state_path(run_id, owner.queue_root)
    state.rename(registry)
    if fault == 'active-missing':
        data = json.loads(registry.read_bytes()); data['status'] = 'active'; write(registry, data)
    if fault == 'old-executable': add_job(root, hashlib.sha256(run_id.encode()).hexdigest()[:24])
    before = registry.read_bytes(), proof.read_bytes()
    with pytest.raises(promotion.PromotionError):
        preservation.inventory(request, manifest)
    assert (registry.read_bytes(), proof.read_bytes()) == before


def test_repair2_failed_missing_artifact_with_original_identity_envelope_is_retained(data_case):
    from scripts import agy_gemini_coordinator as coordinator
    root, request, manifest = data_case
    registry, artifact, _ = add_run(root, 'failed-identity', status='failed')
    (artifact / 'brief.json').unlink(); artifact.rmdir()
    before = registry.read_bytes()
    plan = preservation.inventory(request, manifest)
    assert plan['entries'] == [] and plan['runs'][0]['lifecycle'] == 'terminal_failed_tombstone'
    assert registry.read_bytes() == before
    assert not coordinator._active_states(root / 'queue')


@pytest.mark.parametrize('operation', ['apply', 'recover'])
def test_matching_target_without_this_receipt_push_cannot_preserve(controller_case, operation):
    host, unit = controller_case
    registry, artifact, _ = add_run(host.root, 'unowned-target')
    before = registry.read_bytes()
    request, _ = next_request(host, unit)
    plan = promotion.plan_publisher_guard(request, runner=host.runner)
    promotion.prepare_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    host.runner.remote = unit.TARGET
    actions = len(host.runner.mutations())
    with pytest.raises(promotion.PromotionError, match='owned atomic push'):
        getattr(promotion, operation + '_publisher_guard')(
            request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    receipt = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    assert not any(e['action'] in {'source-push', 'preserve-inflight', 'archive-closed-capacity',
                                  'retire-closed-capacity', 'install-plist', 'bootstrap'}
                   for e in receipt['events'])
    assert registry.read_bytes() == before and artifact.exists()
    assert len(host.runner.mutations()) == actions


@pytest.mark.parametrize('terminal', [True, False])
@pytest.mark.parametrize('readback', ['intent', 'unknown'])
def test_owned_source_readback_gap_recovers_without_resending(controller_case, monkeypatch, terminal, readback):
    host, unit = controller_case
    registry, artifact, _ = add_run(host.root, 'source-readback-gap')
    before = registry.read_bytes()
    request, _ = next_request(host, unit)
    plan = promotion.plan_publisher_guard(request, runner=host.runner)
    promotion.prepare_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    finish = promotion._pg_finish
    remote = promotion._pg_remote
    failed_query = []
    def remote_once(req, commands, **kwargs):
        observed = remote(req, commands, **kwargs)
        if readback == 'unknown' and observed['status'] == 'TARGET' and not failed_query:
            failed_query.append(True)
            return {'status': 'UNKNOWN', 'error': '首次遠端查詢失敗'}
        return observed
    monkeypatch.setattr(promotion, '_pg_remote', remote_once)
    def stop_source(req, receipt, event, **details):
        if event['action'] == 'source-push' and readback == 'intent':
            raise promotion.PromotionCrashStop('推送完成後讀回落盤前中斷')
        return finish(req, receipt, event, **details)
    monkeypatch.setattr(promotion, '_pg_finish', stop_source)
    with pytest.raises(promotion.PromotionError, match='中斷|source push remote'):
        promotion.apply_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    monkeypatch.setattr(promotion, '_pg_finish', finish)
    receipt = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    push = next(e for e in receipt['events'] if e['action'] == 'source-push')
    assert push['outcome'] == ('INTENT' if readback == 'intent' else 'READBACK')
    assert host.runner.remote == unit.TARGET
    if readback == 'unknown':
        assert push['remote']['status'] == 'UNKNOWN'
    if not terminal:
        command = next(e for e in receipt['events'] if e['action'] == 'command'
                       and e.get('argv') == promotion._pg_release_push_arguments(request))
        command.update(child_terminal=False, group_terminal=False, pgid=None)
        promotion._pg_save(request, receipt)
        with pytest.raises(promotion.PromotionError, match='UNKNOWN'):
            promotion.recover_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
        assert registry.read_bytes() == before and artifact.exists()
    else:
        receipt = promotion.recover_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
        assert receipt['status'] == 'HEALTHY' and receipt['inflight_preserved']
        recovered = next(e for e in receipt['events'] if e['action'] == 'source-push')
        assert recovered['outcome'] == 'READBACK' and recovered['remote']['status'] == 'TARGET'
        if readback == 'unknown':
            assert recovered['remote_revalidation_before']['status'] == 'UNKNOWN'
    assert host.runner.push_under_ex == [True]


@pytest.mark.parametrize('entry', ['manual', 'automatic'])
@pytest.mark.parametrize('state', ['valid', 'advanced', 'missing', 'replaced'])
def test_preplan_closed_history_remains_bound_during_cancel(controller_case, monkeypatch, entry, state):
    from scripts import pantheon_capacity_stop_handoff as cap
    host, unit = controller_case
    path = host.queue / 'capacity-guard-state.json'
    write(path, {'status': 'PASS', 'recovery_incident': {
        'incident_id': runtime.ATTENDED_CAPACITY_INCIDENT, 'status': 'RECOVERED'}})
    original = path.read_bytes()
    # 此處只代接已驗歷史封印；檔案有無、quiesce 權威與取消控制走原程式。
    authority = {'incident_id': runtime.ATTENDED_CAPACITY_INCIDENT,
                 'original_digest': 'a' * 64, 'queue_state': str(path)}
    monkeypatch.setattr(promotion, '_pg_capacity_stop_observation',
                        lambda *a, **kw: {'closed': True, 'authority': authority})
    monkeypatch.setattr(cap, '_sync_closed', lambda *a: None)
    _, request = next_request(host, unit)
    receipt = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    assert 'plan' not in receipt
    held = path.with_suffix('.held')
    if state == 'advanced':
        write(path, {**json.loads(original), 'sampled_epoch': 1234567890})
    elif state != 'valid':
        path.rename(held)
        if state == 'replaced':
            write(path, {'status': 'PASS'})
    restores = lambda: [args for args in host.runner.commands
                        if len(args) > 1 and args[1] in {'enable', 'bootstrap'}]
    before = restores()
    def cancel():
        if entry == 'manual':
            return promotion.cancel_quiesce_publisher_guard(request, runner=host.runner)
        return promotion._pg_q_resume_error(request, receipt, host.runner,
                                            promotion.PromotionError('expected plan digest mismatch'))
    if state in {'valid', 'advanced'}:
        cancel()
        final = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
        assert final['status'] == 'CANCELLED' and len(restores()) == len(before) + 14
    else:
        with pytest.raises(promotion.PromotionError, match='RESUME_REQUIRED'):
            cancel()
        assert restores() == before and held.read_bytes() == original
        assert all(not host.runner.loaded[label] for label in runtime.SERVICE_LABELS)


def test_preservation_receipt_write_amplification_is_bounded(data_case, monkeypatch):
    """真完整收據寫入須依耐久階段收斂，不能每件複寫整個清單。"""
    root, request, manifest = data_case
    for index in range(16):
        add_run(root, f'bounded-{index:03d}')
    receipt = sealed(request, manifest)
    target = promotion._pg_receipt_path(request)
    original = promotion._pg_activation()._write_private_json
    writes = []
    def counted(path, payload, **kwargs):
        result = original(path, payload, **kwargs)
        if path == target:
            writes.append(path.stat().st_size)
        return result
    monkeypatch.setattr(promotion._pg_activation(), '_write_private_json', counted)
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    assert receipt['inflight_preserved'] is True
    assert len(writes) <= 8, (len(writes), sum(writes))
    loaded = promotion._pg_activation().load_action_receipt(target)
    assert all(e['outcome'] == 'READBACK' for e in loaded['events'])
    assert preservation.inventory(request, manifest)['entries'] == []


@pytest.mark.parametrize('phase', ['intents', 'images', 'identity', 'rename', 'exchange', 'readback'])
def test_preservation_batch_disk_reentry_keeps_originals(data_case, monkeypatch, phase):
    """每個耐久邊界中斷後，只由磁碟收據與兩端原件恢復。"""
    root, request, manifest = data_case
    for index in range(2):
        add_run(root, f'crash-{index}')
    receipt = sealed(request, manifest)
    originals = {entry['destination']: Path(entry['source']).read_bytes()
                 for entry in receipt['plan']['inflight_preservation']['entries']
                 if entry['identity']['kind'] == 'file'}
    save, write_json = promotion._pg_save, promotion._pg_activation()._write_private_json
    rename, exchange = preservation._rename_exclusive, preservation._exchange
    fired = []
    def stop():
        if not fired:
            fired.append(True)
            raise promotion.PromotionError('batch interruption')
    def saving(req, current):
        save(req, current)
        events = [e for e in current['events'] if e['action'] == 'preserve-inflight']
        if not events:
            return
        if phase == 'intents' and all(e['outcome'] == 'INTENT' for e in events):
            stop()
        if phase == 'identity' and all('reservation_identity' in e for e in events if 'reservation' in e):
            stop()
        if phase == 'readback' and all(e['outcome'] == 'READBACK' for e in events):
            stop()
    def writing(path, payload, **kwargs):
        write_json(path, payload, **kwargs)
        if phase == 'images' and path.parent.name == 'preserved-inflight':
            stop()
    def renaming(source, destination):
        rename(source, destination)
        if phase == 'rename':
            stop()
    def exchanging(source, destination):
        exchange(source, destination)
        if phase == 'exchange':
            stop()
    monkeypatch.setattr(promotion, '_pg_save', saving)
    monkeypatch.setattr(promotion._pg_activation(), '_write_private_json', writing)
    monkeypatch.setattr(preservation, '_rename_exclusive', renaming)
    monkeypatch.setattr(preservation, '_exchange', exchanging)
    with runtime.runtime_shutdown_lease(root / 'state'):
        with pytest.raises(promotion.PromotionError, match='batch interruption'):
            preservation.preserve(request, receipt, manifest)
    assert fired
    monkeypatch.setattr(promotion, '_pg_save', save)
    monkeypatch.setattr(promotion._pg_activation(), '_write_private_json', write_json)
    monkeypatch.setattr(preservation, '_rename_exclusive', rename)
    monkeypatch.setattr(preservation, '_exchange', exchange)
    reloaded = promotion._pg_activation().load_action_receipt(promotion._pg_receipt_path(request))
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, reloaded, manifest)
    assert reloaded['inflight_preserved'] is True
    assert len({e['source'] for e in reloaded['events']}) == len(reloaded['events'])
    for destination, original in originals.items():
        assert Path(destination).read_bytes() == original
    preservation.verify(request, reloaded)
    assert preservation.inventory(request, manifest)['entries'] == []


def test_preservation_batch_rejects_unowned_matching_after_image(data_case):
    root, request, manifest = data_case
    add_run(root, 'foreign-after-image')
    receipt = sealed(request, manifest)
    entry = next(e for e in receipt['plan']['inflight_preservation']['entries'] if 'reservation' in e)
    destination = Path(entry['destination'])
    destination.parent.mkdir(mode=0o700)
    promotion._pg_activation()._write_private_json(destination, entry['reservation'])
    original = Path(entry['source']).read_bytes()
    with runtime.runtime_shutdown_lease(root / 'state'):
        with pytest.raises(promotion.PromotionError, match='unowned'):
            preservation.preserve(request, receipt, manifest)
    assert Path(entry['source']).read_bytes() == original
    assert receipt['events'] == []


def test_inventory_rejects_replaced_cached_preservation_receipt(data_case, monkeypatch):
    root, request, manifest = data_case
    for index in range(2):
        add_run(root, f'read-{index}')
    receipt = sealed(request, manifest)
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    original = preservation._reserved_registry
    changed = []
    def replacing(path, row, views=None, **kwargs):
        result = original(path, row, views, **kwargs)
        if not changed:
            changed.append(True)
            target = promotion._pg_receipt_path(request)
            promotion._pg_activation()._write_private_json(target, receipt)
        return result
    monkeypatch.setattr(preservation, '_reserved_registry', replacing)
    with pytest.raises(promotion.PromotionError, match='receipt drift'):
        preservation.inventory(request, manifest)


def test_verify_rejects_replaced_cached_preservation_receipt(data_case, monkeypatch):
    root, request, manifest = data_case
    for index in range(2):
        add_run(root, f'verify-{index}')
    receipt = sealed(request, manifest)
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    original = preservation._reserved_registry
    changed = []
    def replacing(path, row, views=None, **kwargs):
        result = original(path, row, views, **kwargs)
        if not changed:
            changed.append(True)
            promotion._pg_activation()._write_private_json(promotion._pg_receipt_path(request), receipt)
        return result
    monkeypatch.setattr(preservation, '_reserved_registry', replacing)
    with pytest.raises(promotion.PromotionError, match='receipt drift'):
        preservation.verify(request, receipt)


@pytest.mark.parametrize('budget', [900, 901])
def test_owner_recovery_window_uses_existing_controller_and_keeps_a_deadline(controller_case, budget):
    """沿原交易放寬復機窗口；上限外仍拒絕，不新增另一套入口。"""
    from dataclasses import replace
    host, unit = controller_case
    request, _ = next_request(host, unit)
    request = replace(request, lock_budget_seconds=budget, command_timeout_seconds=120)
    host.request = request
    for path in request.staged_plists:
        payload = plistlib.loads(path.read_bytes())
        args = payload['ProgramArguments']
        args[args.index('--timeout') + 1] = '1200'
        host.write_private(path, plistlib.dumps(payload))
    if budget > 900:
        with pytest.raises(promotion.PromotionError, match='900s'):
            promotion.plan_publisher_guard(request, runner=host.runner)
        return
    plan = promotion.plan_publisher_guard(request, runner=host.runner)
    promotion.prepare_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    result = promotion.apply_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    assert result['status'] == 'HEALTHY'
    assert all(host.runner.loaded.values())


# 歷史收據的掛載編號可跨開機變動；當前交易完整身分仍精確封印。
def _historical_device_fixture(data_case):
    root, request, manifest = data_case
    registry, run, _ = add_run(root, 'historical-device')
    write(run / 'nested/detail.json', {'body': '保留原正文'})
    receipt = sealed(request, manifest)
    with runtime.runtime_shutdown_lease(root / 'state'):
        preservation.preserve(request, receipt, manifest)
    def previous_mount(value):
        if isinstance(value, dict):
            if 'kind' in value and 'device' in value:
                value['device'] += 1000
            for child in value.values():
                previous_mount(child)
        elif isinstance(value, list):
            for child in value:
                previous_mount(child)
    previous_mount(receipt)
    receipt['plan_digest'] = promotion._json_digest(receipt['plan'])
    promotion._pg_save(request, receipt)
    row = json.loads(registry.read_bytes())
    return registry, row, receipt


def _historical_reinventory(request, manifest):
    next_request = SimpleNamespace(source_repo=request.source_repo,
                                   transaction_root=request.transaction_root.with_name('next-tx'))
    return preservation.inventory(next_request, manifest)


def test_historical_device_reinventory_retains_original_bytes(data_case):
    root, request, manifest = data_case
    registry, row, _ = _historical_device_fixture(data_case)
    paths = (registry, Path(row['runtime_preservation']['original_registry']),
             Path(row['run_dir']), promotion._pg_receipt_path(request))
    before = {str(path): preservation.stamp(path) for path in paths}
    inventory = _historical_reinventory(request, manifest)
    assert inventory['entries'] == []
    assert inventory['runs'][0]['identity_source'] == 'same_receipt_preservation'
    assert {str(path): preservation.stamp(path) for path in paths} == before
    assert all(item['identity']['device'] == root.stat().st_dev for item in inventory['retained'])


@pytest.mark.parametrize('field', ['inode', 'mode', 'sha256', 'kind', 'missing-device', 'invalid-device'])
def test_historical_device_keeps_other_registry_identity_strict(data_case, field):
    _, request, manifest = data_case
    registry, row, receipt = _historical_device_fixture(data_case)
    event = next(e for e in receipt['events'] if e['source'] == str(registry))
    identity = event['reservation_identity']
    if field == 'inode':
        identity[field] += 1
    elif field == 'mode':
        identity[field] ^= 0o040
    elif field == 'sha256':
        identity[field] = '0' * 64
    elif field == 'kind':
        identity[field] = 'directory'
    elif field == 'missing-device':
        del identity['device']
    else:
        identity['device'] = 'previous-mount'
    promotion._pg_save(request, receipt)
    original = registry.read_bytes()
    with pytest.raises(promotion.PromotionError, match='readback drift'):
        _historical_reinventory(request, manifest)
    assert registry.read_bytes() == original


@pytest.mark.parametrize('change', ['sha256', 'child-name'])
def test_historical_device_keeps_nested_artifact_strict(data_case, change):
    _, request, manifest = data_case
    registry, row, receipt = _historical_device_fixture(data_case)
    entry = next(e for e in receipt['plan']['inflight_preservation']['entries']
                 if e['destination'] == row['run_dir'])
    children = entry['identity']['children']['nested']['children']
    if change == 'sha256':
        children['detail.json']['sha256'] = '0' * 64
    else:
        children['different.json'] = children.pop('detail.json')
    receipt['plan_digest'] = promotion._json_digest(receipt['plan'])
    promotion._pg_save(request, receipt)
    original = registry.read_bytes()
    with pytest.raises(promotion.PromotionError, match='artifact drift'):
        _historical_reinventory(request, manifest)
    assert registry.read_bytes() == original


@pytest.mark.parametrize('phase', ['before', 'after', 'after-source'])
def test_current_transaction_device_stays_strict(data_case, monkeypatch, phase):
    root, request, manifest = data_case
    registry, _, _ = add_run(root, 'current-device')
    receipt = sealed(request, manifest)
    if phase != 'before':
        with runtime.runtime_shutdown_lease(root / 'state'):
            preservation.preserve(request, receipt, manifest)
    selected = Path(receipt['plan']['inflight_preservation']['entries'][0][
        'source' if phase in ('before', 'after-source') else 'destination'])
    real_stamp = preservation.stamp
    def changed_mount(path):
        value = real_stamp(path)
        return {**value, 'device': value['device'] + 1000} if Path(path) == selected else value
    monkeypatch.setattr(preservation, 'stamp', changed_mount)
    with pytest.raises(promotion.PromotionError):
        if phase == 'before':
            with runtime.runtime_shutdown_lease(root / 'state'):
                preservation.preserve(request, receipt, manifest)
        else:
            preservation.verify(request, receipt)
