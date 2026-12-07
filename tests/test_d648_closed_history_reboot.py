"""已結案事故跨再次開機：原件驗讀與現役准入分開。"""
import copy
import json
import os
import tempfile
from types import SimpleNamespace
from pathlib import Path

import pytest
from scripts import pantheon_capacity_stop_handoff as cap
from scripts import pantheon_content_runtime_manifest as runtime
from test_d648_postboot_handoff import postboot_terminal
from test_d648_terminal_handoff import terminal_case as original_terminal_case


@pytest.fixture
def terminal_case(tmp_path, monkeypatch):
    persistent = os.environ.get('PANTHEON_ACCEPTANCE_CASE_ROOT')
    root = Path(tempfile.mkdtemp(prefix='second-boot-', dir=persistent)).resolve() if persistent else tmp_path
    return original_terminal_case.__wrapped__(root, monkeypatch)


@pytest.fixture
def second_boot(postboot_terminal, monkeypatch):
    c, _ = postboot_terminal
    assert cap.finalize(*c.args)
    observed = cap.activation.capture_file_identity(c.path)
    old_device = observed['device'] + 100
    monkeypatch.setattr(cap, 'D648_POSTBOOT_DEVICE', old_device)
    monkeypatch.setattr(cap, 'D648_POSTBOOT_BOOT_EPOCH', 1)
    native = {'device': observed['device'], 'volume_uuid': cap.D648_POSTBOOT_VOLUME_UUID,
              'boot_uuid': '00000000-0000-4000-8000-000000000001'}
    monkeypatch.setattr(cap.activation, 'retired_postboot_volume_identity', lambda path: dict(native))
    # 只改fixture記錄的前次device；磁碟上的inode、內容、mode仍由真讀回驗證。
    def historical(value):
        if isinstance(value, dict):
            result = {key: historical(item) for key, item in value.items()}
            if (cap.activation.valid_file_identity_record(value) or set(value) == {'device', 'inode'}) \
                    and value['device'] == observed['device']:
                result['device'] = old_device
            return result
        if isinstance(value, list):
            return [historical(item) for item in value]
        return value
    state = historical(json.loads(c.path.read_bytes()))
    state.update(schema_version=2, reasons=[], telemetry_gaps=[])
    receipt = historical(copy.deepcopy(c.receipt))
    proof = state['recovery_incident']['attended_recovery']
    plan = proof['handoff']['plan']
    plan_digest = cap.digest(plan)
    proof['handoff']['plan_digest'] = plan_digest
    receipt['plan'] = copy.deepcopy(plan)
    receipt['plan_digest'] = plan_digest
    for event in receipt['events']:
        if event['action'] == 'd648-current-commit':
            event['proof_digest'] = cap.digest(proof)
    c.receipt = receipt
    cap.guard._write_state(c.path, state)
    cap.guard._write_state(c.args[0].transaction_root / 'publisher-guard-receipt.json', receipt)
    return c, native


def test_closed_history_survives_another_boot_and_keeps_live_admission_strict(second_boot):
    c, _ = second_boot
    saved = c.path.read_bytes()
    result = cap.inspect(c.args[2], allow_closed=True, require_capacity=False)
    assert result['closed'] is True
    assert c.path.read_bytes() == saved
    with pytest.raises(cap.Preserve):
        cap._d648_live_device(cap.activation.capture_file_identity(c.path))


@pytest.mark.parametrize('field', ['volume_uuid', 'boot_uuid', 'device'])
def test_second_boot_rejects_unknown_native_identity(second_boot, field):
    c, native = second_boot
    native[field] = -1 if field == 'device' else 'unknown'
    with pytest.raises(cap.Preserve):
        cap.inspect(c.args[2], allow_closed=True, require_capacity=False)


def test_second_boot_rejects_changed_manifest_bytes(second_boot):
    c, _ = second_boot
    manifest = Path(c.receipt['plan']['manifest']['path'])
    manifest.write_text(manifest.read_text() + ' ')
    with pytest.raises(cap.Preserve):
        cap.inspect(c.args[2], allow_closed=True, require_capacity=False)


@pytest.mark.parametrize('interruption', [None, 'archive', 'replace'])
def test_original_retirement_reentry_and_next_natural_writer(second_boot, monkeypatch, interruption):
    from scripts import pantheon_content_release_preservation as preservation
    from scripts import pantheon_content_runtime_promotion as promotion
    from scripts import agy_gemini_coordinator as coordinator
    c, _ = second_boot
    original = c.path.read_bytes()
    event = promotion._pg_event(c.args[0], c.receipt, 'finalize-capacity-stop-handoff')
    promotion._pg_finish(c.args[0], c.receipt, event, closed=True)
    next_tx = c.path.parent.parent / 'next-transaction'
    next_tx.mkdir(mode=0o700)
    request = SimpleNamespace(transaction_root=next_tx, controlled_quiesce=True,
                              capacity_stop_handoff=False, attended_capacity_window=None,
                              old_manifest_path=c.args[0].new_manifest_path)
    old = c.args[2]
    with runtime.runtime_shutdown_lease(c.state, timeout_seconds=1):
        plan = preservation.closed_history_plan(request, old)
        receipt = {'plan': {'closed_capacity_history': plan}, 'events': []}
        receipt['plan_digest'] = cap.digest(receipt['plan'])
        promotion._pg_save(request, receipt)
        if interruption:
            with monkeypatch.context() as fault:
                if interruption == 'archive':
                    finish = promotion._pg_finish
                    def fail_archive(request, receipt, event, **details):
                        if event['action'] == 'archive-closed-capacity':
                            raise OSError('封存後中斷')
                        return finish(request, receipt, event, **details)
                    fault.setattr(promotion, '_pg_finish', fail_archive)
                else:
                    atomic = cap.activation.maintenance_atomic
                    def fail_replace(path, payload):
                        atomic(path, payload)
                        raise OSError('退場替換後中斷')
                    fault.setattr(cap.activation, 'maintenance_atomic', fail_replace)
                with pytest.raises(OSError):
                    preservation.retire_closed_history(request, receipt, old)
        result = preservation.retire_closed_history(request, receipt, old)
        assert result['status'] == 'AFTER'
        assert Path(plan['archive']).read_bytes() == original
        assert preservation.retire_closed_history(request, receipt, old)['status'] == 'AFTER'
    assert json.loads(c.path.read_bytes()).get('recovery_incident') is None
    runtime._assert_capacity_stop_not_pending()
    with runtime.runtime_work_lease(c.state):
        pass
    # 用真矩陣、原sweep與原outbox tick；只讓provider processor保持idle，不呼叫模型。
    monkeypatch.setenv('PANTHEON_FORMAL_RUNTIME', '0')
    queue = c.path.parent
    repo = Path(cap.__file__).resolve().parents[1]
    campaign = copy.deepcopy(coordinator.create_redraft.load_campaign(repo))
    backlog = coordinator.pipeline.build_matrix_backlog(repo)
    ids = {row['id'] for row in backlog}
    item = next(row for row in campaign['ready'] if row['article_id'] in ids)
    # 前任終態是資料前件；下一輪仍由真sweep自行選題、建立brief並登記。
    previous = coordinator.pipeline.prepare_matrix_runs(
        repo, item['previous_run_id'], output_root=queue.parent / 'previous-runs', limit=1,
        exclude_ids=ids - {item['article_id']}, exact_run_id=item['previous_run_id'])
    state = coordinator.register_run(previous[0].parent, queue)
    state['status'] = 'failed'
    coordinator._write_state(queue, state)
    campaign['held'].extend(row for row in campaign['ready'] if row != item)
    campaign['ready'] = [item]
    import hashlib
    campaign['ready_sha256'] = hashlib.sha256(json.dumps(campaign['ready'], ensure_ascii=False,
                                                         sort_keys=True).encode()).hexdigest()
    monkeypatch.setattr(coordinator.create_redraft, 'load_campaign', lambda root: campaign)
    summary = coordinator.cycle_once(queue, process=lambda root: {'status': 'idle'}, repo_root=repo,
                                     new_matrix_sweep=True, new_matrix_run_root=queue.parent / 'private-runs',
                                     new_matrix_min_active_runs=1, new_matrix_max_new_runs_per_cycle=1)
    assert summary['new_matrix_sweep']['created'] == 1
    assert summary['active'] == 1
    requests = list(queue.rglob('outbox/*.json'))
    writers = [path for path in requests if json.loads(path.read_text()).get('role') == 'writer']
    assert len(writers) == 1
    (next_tx / 'next-cycle.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2) + '\n')


@pytest.mark.parametrize('changed', [False, True])
def test_second_boot_reader_matches_its_committed_source(second_boot, monkeypatch, changed):
    import subprocess
    c, _ = second_boot
    operator = c.path.parent.parent / 'operator-source'
    (operator / 'scripts').mkdir(parents=True)
    helper = operator / 'scripts/pantheon_capacity_stop_handoff.py'
    helper.write_bytes(Path(cap.__file__).read_bytes())
    subprocess.run(['git', 'init', '-q', str(operator)], check=True)
    subprocess.run(['git', '-C', str(operator), 'add', 'scripts/pantheon_capacity_stop_handoff.py'], check=True)
    subprocess.run(['git', '-C', str(operator), '-c', 'user.name=隔離測試', '-c',
                    'user.email=fixture@example.invalid', 'commit', '-qm', '固定operator原件'], check=True)
    monkeypatch.setattr(cap, '__file__', str(helper))
    if changed:
        helper.write_text(helper.read_text() + '\n# 未提交的operator漂移\n')
        with pytest.raises(cap.Preserve, match='執行中helper'):
            cap.inspect(c.args[2], allow_closed=True, require_capacity=False)
    else:
        assert cap.inspect(c.args[2], allow_closed=True, require_capacity=False)['closed'] is True
