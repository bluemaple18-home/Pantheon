"""固定上下版的原控制器契約；所有副作用只在本機暫存根。"""
from dataclasses import fields
from scripts import pantheon_content_runtime_promotion as promotion


def test_release_contract_is_part_of_original_request():
    names = {item.name for item in fields(promotion.PublisherGuardRequest)}
    assert {'preserve_inflight', 'runtime_restore'} <= names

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
        if argv[:2] in (['/bin/launchctl', 'enable'], ['/bin/launchctl', 'disable']):
            import subprocess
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
    for module in (runtime, promotion._pg_activation()):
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
          controlled_quiesce=True, preserve_inflight=True, push_source=False)
    host.old, host.old_path, host.old_actor = old, old_path, old_root
    host.new, host.new_path, host.actor, host.ready = target, target_path, actor, ready
    host.request = request
    return request, q


@pytest.mark.parametrize('interrupted', [False, True])
def test_original_target_only_quiesce_prepare_apply_recover(controller_case, monkeypatch, interrupted):
    host, unit = controller_case
    _, _, ns = add_run(host.root, 'inflight')
    job_path, job = add_job(host.root, ns)
    request, q = next_request(host, unit)
    plan = promotion.plan_publisher_guard(request, runner=host.runner)
    receipt = promotion.prepare_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    assert receipt['status'] == 'PREPARED'
    host.runner.remote = unit.TARGET  # 離線 remote 觀測切換；controller 不得送 push。
    original = preservation._rename_exclusive
    if interrupted:
        def crash(source, destination):
            original(source, destination)
            raise promotion.PromotionCrashStop('rename 後程序中斷')
        monkeypatch.setattr(preservation, '_rename_exclusive', crash)
        with pytest.raises(promotion.PromotionError, match='RESUME_REQUIRED'):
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
    assert not any(e['action'] == 'source-push' for e in final['events'])

@pytest.fixture
def historical_restore(tmp_path):
    """合成歷史 authority fixture；Git、manifest、barrier、ACK 與 actor HEAD 都為真檔案。"""
    import subprocess
    root = tmp_path.resolve()
    source = root / 'source'
    source.mkdir()
    def git(repo, *args):
        return subprocess.check_output(['/usr/bin/git', '-C', str(repo), *args], stderr=subprocess.PIPE, text=True).strip()
    def commit(repo, text):
        git(repo, 'add', '.')
        git(repo, '-c', 'user.name=Local Test', '-c', 'user.email=test@localhost', 'commit', '-qm', text)
        return git(repo, 'rev-parse', 'HEAD')
    git(source, 'init', '--template=', '--initial-branch=main')
    for directory in ('scripts', 'config', 'app', 'public', 'src'):
        (source / directory).mkdir()
        (source / directory / 'kept.txt').write_text('已驗舊版\n')
    verified = commit(source, '本機已驗 runtime 樹 fixture')
    actor = root / 'historical-actor'
    subprocess.run(['/usr/bin/git', 'clone', '--local', '--no-hardlinks', '--quiet', str(source), str(actor)], check=True)
    for name in ('queue', 'state', 'logs'):
        (root / name).mkdir()
    manifest = runtime.build_manifest(actor_root=actor, actor_head=verified, identity='historical', generation='historical',
                  queue_root=root / 'queue', publisher_state_root=root / 'state', log_root=root / 'logs',
                  python_executable=Path(__import__('sys').executable).resolve())
    manifest_path = root / 'historical.json'
    runtime.write_manifest(manifest_path, manifest)
    ready, barrier = root / 'historical-ready', root / 'state/historical.barrier'
    acks = [runtime.write_readiness_ack(ready, manifest, label) for label in runtime.SERVICE_LABELS]
    acks = [runtime._load_readiness_ack(ready / (label + '.json'), manifest, label) for label in runtime.SERVICE_LABELS]
    result = runtime.activate_barrier(barrier, ready, manifest)
    # 原控制器 receipt 的序列化契約；不把這份合成 fixture 稱為正式健康證據。
    plan = {'manifest': promotion._pg_activation().capture_file_identity(manifest_path),
            'manifest_digest': manifest['manifest_digest'], 'actor_root': str(actor),
            'request': {'target_sha': verified}, 'target_labels': list(runtime.SERVICE_LABELS),
            'barrier': str(barrier)}
    receipt_path = root / 'historical-receipt.json'
    write(receipt_path, {'status': 'HEALTHY', 'plan': plan, 'plan_digest': promotion._json_digest(plan),
          'events': [{'action': 'activate-barrier', 'outcome': 'READBACK', 'acknowledgements': acks,
                      'ack_files': {label: promotion._pg_activation().capture_file_identity(ready / (label + '.json'))
                                    for label in runtime.SERVICE_LABELS},
                      'result': {**result, 'barrier': str(barrier), 'acknowledgements': acks}}]})
    # 已驗 actor 合法發文前進；歷史 manifest 仍保留初始已驗 SHA。
    (actor / 'app/published-later.txt').write_text('之後已發布的文章\n')
    advanced = commit(actor, '歷史 actor 發文後 HEAD 前進')
    assert advanced != verified
    (source / 'scripts/kept.txt').write_text('待回復新版\n')
    commit(source, '新版 runtime')
    (source / 'app/new-publication.txt').write_text('新版已接受正文\n')
    before = commit(source, '新版已發布來源')
    git(source, 'restore', '--source', verified, '--worktree', 'scripts', 'config')
    target = commit(source, '從已發布來源恢復舊 runtime paths')
    binding = {'verified_runtime_sha': verified, 'paths': ['scripts', 'config'],
               'verified_manifest_path': str(manifest_path), 'verified_manifest_digest': manifest['manifest_digest'],
               'healthy_receipt_path': str(receipt_path), 'healthy_receipt_digest': promotion.file_sha256(receipt_path)}
    request = SimpleNamespace(source_repo=source, before_sha=before, target_sha=target, runtime_restore=binding)
    def commands(argv):
        # 測試保證不讀歷史 actor HEAD，也不呼叫 validate CLI。
        assert argv[0] == '/usr/bin/git' and str(actor) not in argv
        return subprocess.run(argv, text=True, capture_output=True, check=False)
    return SimpleNamespace(root=root, git=git, commit=commit, actor=actor, source=source, request=request,
                           commands=commands, receipt=receipt_path, manifest=manifest_path, verified=verified)


def test_restore_accepts_historical_healthy_actor_after_publication(original_health_restore):
    case = original_health_restore
    assert case.git(case.actor, 'rev-parse', 'HEAD') != case.verified
    result = promotion._pg_runtime_restore(case.request, case.commands)
    assert result['verified_runtime_sha'] == case.verified
    assert result['published_source_sha'] == case.request.before_sha
    assert result['descendant_sha'] == case.request.target_sha
    assert set(result['runtime_trees']) == {'scripts', 'config'}


@pytest.mark.parametrize('fault', ['receipt-bytes', 'receipt-not-healthy', 'manifest-digest', 'runtime-tree', 'published-body'])
def test_restore_rejects_drift_with_advanced_historical_actor(original_health_restore, fault):
    case = original_health_restore
    assert case.git(case.actor, 'rev-parse', 'HEAD') != case.verified
    if fault == 'receipt-bytes':
        case.receipt.write_bytes(case.receipt.read_bytes() + b'\n')
    elif fault == 'receipt-not-healthy':
        data = json.loads(case.receipt.read_bytes())
        data['status'] = 'POSTCHECK_PENDING'
        write(case.receipt, data)
        case.request.runtime_restore['healthy_receipt_digest'] = promotion.file_sha256(case.receipt)
    elif fault == 'manifest-digest':
        data = json.loads(case.manifest.read_bytes())
        data['generation'] = 'drift'
        write(case.manifest, data)
    else:
        folder = 'scripts' if fault == 'runtime-tree' else 'app'
        (case.source / folder / 'kept.txt').write_text('錯誤內容\n')
        case.request.target_sha = case.commit(case.source, '反例')
    with pytest.raises(promotion.PromotionError):
        promotion._pg_runtime_restore(case.request, case.commands)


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
    host.runner.remote = unit.TARGET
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


def test_repair2_minimal_healthy_assertion_is_not_verified(historical_restore):
    case = historical_restore
    with pytest.raises(promotion.PromotionError):
        promotion._pg_runtime_restore(case.request, case.commands)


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
    host.runner.remote = unit.TARGET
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
    monkeypatch.undo()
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


@pytest.mark.parametrize('choice', ['omitted', 'false'])
def test_repair2_controlled_target_only_requires_explicit_preservation(controller_case, choice):
    host, unit = controller_case
    _, _, ns = add_run(host.root, 'must-preserve')
    job, _ = add_job(host.root, ns)
    request, _ = next_request(host, unit)
    payload = promotion._pg_request_payload(request)
    if choice == 'omitted':
        payload.pop('preserve_inflight')
    else:
        payload['preserve_inflight'] = False
    changed = promotion._pg_promotion_request_payload(payload)
    with pytest.raises(promotion.PromotionError, match='target-only.*preserv'):
        promotion.plan_publisher_guard(changed, runner=host.runner)
    assert job.exists()


@pytest.fixture
def original_health_restore(historical_restore, monkeypatch):
    """沿原控制器真正產生 HEALTHY receipt；Git/launchd 仍用既有離線 adapter。"""
    import test_p1_07_pubguard_controller as unit
    case = historical_restore
    monkeypatch.setattr(unit, 'TARGET', case.verified)
    controller = controller_case.__wrapped__(monkeypatch)
    host, _unit = next(controller)
    case.manifest = host.new_path
    case.receipt = promotion._pg_receipt_path(host.request)
    case.request.runtime_restore.update(verified_manifest_path=str(case.manifest),
         verified_manifest_digest=host.new['manifest_digest'], healthy_receipt_path=str(case.receipt),
         healthy_receipt_digest=promotion.file_sha256(case.receipt))
    case.request.transaction_root = case.root / 'restore-tx'
    case.request.transaction_root.mkdir(mode=0o700)
    case.original_host = host
    try:
        yield case
    finally:
        try:
            next(controller)
        except StopIteration:
            pass


@pytest.mark.parametrize('fault', ['health-missing', 'pending', 'ex-open', 'permit-live', 'service-missing', 'service-running', 'service-no-exit', 'wrong-origin'])
def test_repair2_original_health_contract_rejects_incomplete_evidence(original_health_restore, fault):
    case = original_health_restore
    data = json.loads(case.receipt.read_bytes())
    if fault == 'health-missing': data.pop('health')
    elif fault == 'pending': data['health']['pending_services'] = {runtime.SERVICE_LABELS[0]: 'RUNNING_NATURAL_TICK'}
    elif fault == 'ex-open': data['ex_releases'][-1]['fd_closed'] = False
    elif fault == 'permit-live': data['permit_revoked'] = False
    elif fault == 'service-missing': data['health']['services'].pop(runtime.SERVICE_LABELS[-1])
    elif fault == 'service-running': data['health']['services'][runtime.SERVICE_LABELS[0]]['identity'].update(pids=[12345], states=['running'])
    elif fault == 'service-no-exit': data['health']['services'][runtime.SERVICE_LABELS[0]]['identity']['last_exit_codes'] = []
    else:
        copied = case.root / 'copied-health.json'
        write(copied, data)
        case.receipt = copied
        case.request.runtime_restore['healthy_receipt_path'] = str(copied)
    if fault != 'wrong-origin': write(case.receipt, data)
    case.request.runtime_restore['healthy_receipt_digest'] = promotion.file_sha256(case.receipt)
    with pytest.raises(promotion.PromotionError):
        promotion.validate_publisher_guard_health_evidence(case.request.runtime_restore)


def test_repair2_frozen_health_survives_original_public_recover(original_health_restore):
    case = original_health_restore
    proof = promotion._pg_runtime_restore(case.request, case.commands)
    for source, name in ((case.manifest, 'verified-runtime.manifest.original.json'),
                         (case.receipt, 'verified-runtime.healthy.original.json')):
        promotion._pg_activation().maintenance_atomic(case.request.transaction_root / name, source.read_bytes())
    before = promotion.file_sha256(case.receipt)
    host = case.original_host
    assert host.recover()['status'] == 'HEALTHY'
    assert promotion.file_sha256(case.receipt) != before
    assert promotion._pg_runtime_restore(case.request, case.commands, sealed=proof) == proof
    frozen = case.request.transaction_root / 'verified-runtime.healthy.original.json'
    frozen.write_bytes(frozen.read_bytes() + b'\n')
    with pytest.raises(promotion.PromotionError, match='digest mismatch'):
        promotion._pg_runtime_restore(case.request, case.commands, sealed=proof)


def test_repair2_prepare_freezes_health_and_apply_ignores_later_origin_updates(original_health_restore, monkeypatch):
    case = original_health_restore
    host = case.original_host
    import test_p1_07_pubguard_controller as unit
    old_request = host.request
    old_receipt = json.loads(case.receipt.read_bytes())
    binding = dict(case.request.runtime_restore)
    monkeypatch.setattr(unit, 'OLD', case.request.before_sha)
    monkeypatch.setattr(unit, 'TARGET', case.request.target_sha)
    request, _ = next_request(host, unit)
    request = replace(request, runtime_restore=binding)
    host.request = request
    original_git = promotion._pg_git
    def objects(commands, repo, *args):
        # 真 Git objects 驗 runtime/已發布正文；其餘 source/launchd 觀測沿既有 adapter。
        if repo == host.source and (args[0] == 'ls-tree' or args[:2] == ('cat-file', '-t')
                                   or (args[0] == 'rev-parse' and ':' in args[1])):
            return case.git(case.source, *args)
        return original_git(commands, repo, *args)
    monkeypatch.setattr(promotion, '_pg_git', objects)
    plan = promotion.plan_publisher_guard(request, runner=host.runner)
    promotion.prepare_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    copied = request.transaction_root / 'verified-runtime.healthy.original.json'
    assert promotion.file_sha256(copied) == binding['healthy_receipt_digest']
    assert (request.transaction_root / 'verified-runtime.manifest.original.json').read_bytes() == case.manifest.read_bytes()
    old_receipt['attempts'].append({'recovering': True, 'outcome': 'HEALTHY', 'at': promotion._utc_now()})
    promotion._pg_save(old_request, old_receipt)
    assert promotion.file_sha256(case.receipt) != binding['healthy_receipt_digest']
    host.runner.remote = request.target_sha
    result = promotion.apply_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)
    assert result['status'] == 'HEALTHY'
    mutations = len(host.runner.mutations())
    assert promotion.recover_publisher_guard(request, expected_plan_digest=plan['plan_digest'], runner=host.runner)['status'] == 'HEALTHY'
    assert len(host.runner.mutations()) == mutations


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
