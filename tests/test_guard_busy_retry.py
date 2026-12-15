"""以真Git與flock核對原交易准入及語系重寫備援；不呼叫provider。"""
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_create_redraft as redraft
from scripts import agy_seo_copy_pipeline as pipeline
from test_agy_create_redraft import case, hashes, read, write


def git(root, *args):
    return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false',
                           '-c', 'user.name=隔離驗證', '-c', 'user.email=fixture@example.invalid', *args],
                          cwd=root, check=True, capture_output=True, text=True, timeout=30).stdout.strip()


@pytest.fixture
def actor(case, tmp_path):
    root = case['repo']
    source = Path(__file__).resolve().parents[1]
    for rel in publisher.TRANSACTION_RUNTIME_PATHS:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            shutil.copyfile(source / rel, target)
    git(root, 'init', '-q', '-b', 'main')
    git(root, 'add', '.')
    git(root, 'commit', '-qm', '隔離原接點')
    origin = tmp_path / 'origin.git'
    git(tmp_path, 'init', '-q', '--bare', str(origin))
    git(root, 'remote', 'add', 'origin', str(origin))
    git(root, 'push', '-q', '-u', 'origin', 'main')
    return root


def test_publisher_main_yields_on_real_lifecycle_contention(actor, tmp_path, monkeypatch, capsys):
    state = tmp_path / 'publisher-state'
    monkeypatch.setattr(sys, 'argv', ['publisher', '--repo-root', str(actor), '--queue-root', str(tmp_path/'queue'),
                                    '--state-root', str(state), '--dry-run'])
    with (actor/'.git/agy-content-publisher.lifecycle.lock').open('a+') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert publisher.main() == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'busy'
    assert not list(state.glob('transaction-*'))


def test_coordinator_yields_on_real_lifecycle_contention(actor, case, tmp_path):
    with (actor/'.git/agy-content-publisher.lifecycle.lock').open('a+') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = coordinator.seed_new_matrix_runs(actor, case['queue'], case['runs'], locales=['zh-TW'],
                                                  publisher_state_root=tmp_path/'publisher-state')
    assert result['status'] == 'busy' and result['created'] == 0
    assert len(list((case['queue']/'runs').glob('*.json'))) == 1


@pytest.mark.parametrize('previous_status', ['failed', 'complete'])
def test_locale_exhaustion_reuses_original_redraft(actor, case, tmp_path, previous_status):
    old_state = coordinator._state_path(case['old'].name, case['queue'])
    case['state']['status'] = previous_status
    write(old_state, case['state'])
    before = hashes(case['old']), old_state.read_bytes()
    result = coordinator.seed_new_matrix_runs(actor, case['queue'], case['runs'], locales=['zh-TW'],
                                              publisher_state_root=tmp_path/'publisher-state', max_new_runs=1)
    expected = redraft.new_run_id(case['campaign'], 'ASTRO-TEST')
    assert result['created_run_ids'] == [expected]
    assert read(case['runs']/expected/'brief.json')['create_redraft']['previous_run_id'] == case['old'].name
    assert (hashes(case['old']), old_state.read_bytes()) == before
    again = coordinator.seed_new_matrix_runs(actor, case['queue'], case['runs'], locales=['zh-TW'],
                                             publisher_state_root=tmp_path/'publisher-state', min_active_runs=1)
    assert again['created'] == 0
    assert len(list((case['queue']/'runs').glob('*.json'))) == 2
    assert not list((tmp_path/'publisher-state').glob('transaction-*'))


@pytest.mark.parametrize('excluded', ['held', 'no_ready'])
def test_locale_fallback_does_not_reopen_unapproved_old_work(actor, case, tmp_path, excluded):
    if excluded == 'held':
        case['campaign']['held'] = case['campaign']['ready']
        case['campaign']['ready'] = []
        write(case['config'], case['campaign'])
    else:
        case['campaign']['ready'] = []
        write(case['config'], case['campaign'])
    git(actor, 'add', '.')
    git(actor, 'commit', '-qm', '隔離未核准邊界')
    git(actor, 'push', '-q', 'origin', 'main')
    before = hashes(case['queue']), hashes(case['old'])
    result = coordinator.seed_new_matrix_runs(actor, case['queue'], case['runs'], locales=['zh-TW'],
                                              publisher_state_root=tmp_path/'publisher-state')
    assert result['created'] == 0
    assert (hashes(case['queue']), hashes(case['old'])) == before


def test_second_admission_contention_cleans_only_owned_staging(actor, tmp_path, monkeypatch):
    original = publisher._transaction_lifecycle_lock
    acquisitions = 0

    @contextmanager
    def collide(*args, **kwargs):
        nonlocal acquisitions
        acquisitions += 1
        held = None
        if acquisitions == 2:
            held = (actor/'.git/agy-content-publisher.lifecycle.lock').open('a+')
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with original(*args, **kwargs):
                yield
        finally:
            if held is not None:
                held.close()

    state = tmp_path/'publisher-state'
    monkeypatch.setattr(publisher, '_transaction_lifecycle_lock', collide)
    with publisher._transaction_worktree_or_busy(actor, state) as view:
        assert view is None
    assert acquisitions == 3
    assert not list(state.glob('transaction-*'))
    assert len(git(actor, 'worktree', 'list', '--porcelain').split('worktree ')) == 2


@pytest.mark.parametrize('error', [publisher.PublishBlocked('真實發布阻斷'), RuntimeError('payload失敗'),
                                  publisher.TransactionLifecycleBusy('payload內錯誤不得讓位')])
def test_payload_errors_are_not_busy(actor, tmp_path, error):
    state = tmp_path/'publisher-state'
    with pytest.raises(type(error), match=str(error)):
        with publisher._transaction_worktree_or_busy(actor, state) as view:
            assert view is not None
            raise error
    assert not list(state.glob('transaction-*'))


def test_git_failure_is_not_busy(actor, tmp_path):
    git(actor, 'remote', 'set-url', 'origin', str(tmp_path/'missing-origin.git'))
    with pytest.raises(subprocess.CalledProcessError):
        with publisher._transaction_worktree_or_busy(actor, tmp_path/'publisher-state'):
            pytest.fail('Git失敗不能得到busy或進入payload')


@pytest.mark.parametrize('successor_status', ['failed', 'complete'])
def test_existing_redraft_identity_is_not_reopened(actor, case, tmp_path, successor_status):
    args = dict(locales=['zh-TW'], publisher_state_root=tmp_path/'publisher-state')
    first = coordinator.seed_new_matrix_runs(actor, case['queue'], case['runs'], **args)
    path = coordinator._state_path(first['created_run_ids'][0], case['queue'])
    successor = read(path)
    successor['status'] = successor_status
    write(path, successor)
    before = hashes(case['queue']), hashes(case['runs'])
    again = coordinator.seed_new_matrix_runs(actor, case['queue'], case['runs'], **args)
    assert again['created'] == 0
    assert (hashes(case['queue']), hashes(case['runs'])) == before


def test_locale_redraft_borrows_existing_transaction_and_journal(actor, case, tmp_path):
    state = tmp_path/'publisher-state'
    with publisher._isolated_transaction_worktree(actor, state) as view:
        journal = publisher.MutationJournal(view, publisher.run_git)
        with journal.state_scope(state) as admitted:
            assert admitted
            result = coordinator.seed_new_matrix_runs(actor, case['queue'], case['runs'], locales=['zh-TW'],
                                                      publisher_state_root=state, publisher_journal=journal)
    assert result['created_run_ids'] == [redraft.new_run_id(case['campaign'], 'ASTRO-TEST')]
    assert not list(state.glob('transaction-*'))


def test_admission_interrupt_preserves_failure_and_cleans_owned_worktree(actor, tmp_path, monkeypatch):
    state = tmp_path/'publisher-state'

    def interrupted(*args):
        raise KeyboardInterrupt('隔離驗證中斷')

    monkeypatch.setattr(publisher, '_assert_transaction_runtime_matches', interrupted)
    with pytest.raises(KeyboardInterrupt):
        with publisher._transaction_worktree_or_busy(actor, state):
            pytest.fail('進入payload前中斷不得變成busy成功')
    assert not list(state.glob('transaction-*'))
    assert len(git(actor, 'worktree', 'list', '--porcelain').split('worktree ')) == 2
