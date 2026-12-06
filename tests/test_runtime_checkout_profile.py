"""以微型真 Git 驗證換版打包、工作區繼承與隱藏漂移拒絕。"""
import hashlib
from pathlib import Path
import subprocess

import pytest

from scripts import agy_content_publisher as publisher


def git(root, *args):
    return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', '-C', str(root), *args], text=True).strip()


@pytest.fixture
def actor(tmp_path):
    root = tmp_path / 'actor'
    root.mkdir()
    paths = ['app/main.py', 'docs/keep.md', *publisher.RUNTIME_ARTIFACT_PATHS,
             'artifacts/old/junk.txt', 'artifacts/fortune_council/old/old.md']
    for name in paths:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name + '\n')
    git(root, 'init', '-q')
    git(root, 'add', '--', *paths)
    git(root, '-c', 'user.name=profile probe', '-c', 'user.email=profile@example.invalid', 'commit', '-qm', '固定打包測試')
    return root, paths


def test_profile_preserves_blobs_and_real_transaction_inheritance(actor, tmp_path):
    root, paths = actor
    original = {p: hashlib.sha256((root / p).read_bytes()).hexdigest() for p in paths}
    head = git(root, 'rev-parse', 'HEAD')
    publisher.configure_runtime_checkout(root)
    publisher.validate_runtime_checkout(root)
    assert git(root, 'status', '--porcelain') == ''
    assert not (root / 'artifacts/old/junk.txt').exists()
    assert (root / 'docs/keep.md').is_file()
    transaction = tmp_path / 'transaction'
    git(root, 'worktree', 'add', '--detach', str(transaction), head)
    publisher.validate_runtime_checkout(transaction)
    assert not (transaction / 'artifacts/old/junk.txt').exists()
    assert all((transaction / p).is_file() for p in publisher.RUNTIME_ARTIFACT_PATHS)
    git(root, 'worktree', 'remove', str(transaction))
    git(root, 'sparse-checkout', 'disable')
    publisher.validate_runtime_checkout(root)
    assert git(root, 'rev-parse', 'HEAD') == head
    assert {p: hashlib.sha256((root / p).read_bytes()).hexdigest() for p in paths} == original


@pytest.mark.parametrize('defect', ['materialized_skipped', 'assume_unchanged', 'missing_required', 'drift_required', 'extra_omission', 'pattern_drift'])
def test_profile_rejects_hidden_or_missing_input(actor, defect):
    root, _ = actor
    publisher.configure_runtime_checkout(root)
    required = publisher.RUNTIME_ARTIFACT_PATHS[0]
    if defect == 'materialized_skipped':
        path = root / 'artifacts/old/junk.txt'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('被 skip-worktree 藏住的不同內容\n')
        git(root, 'update-index', '--skip-worktree', 'artifacts/old/junk.txt')
    elif defect == 'assume_unchanged':
        git(root, 'update-index', '--assume-unchanged', 'app/main.py')
    elif defect == 'missing_required':
        (root / required).unlink()
    elif defect == 'drift_required':
        (root / required).write_text('漂移\n')
    elif defect == 'extra_omission':
        git(root, 'update-index', '--skip-worktree', 'docs/keep.md')
        (root / 'docs/keep.md').unlink()
    else:
        pattern = Path(git(root, 'rev-parse', '--git-path', 'info/sparse-checkout'))
        if not pattern.is_absolute():
            pattern = root / pattern
        pattern.write_text(pattern.read_text() + '/docs/\n')
    with pytest.raises(publisher.PublishBlocked):
        publisher.validate_runtime_checkout(root)


def test_full_checkout_hidden_index_remains_rejected(actor):
    root, _ = actor
    git(root, 'update-index', '--skip-worktree', 'app/main.py')
    with pytest.raises(publisher.PublishBlocked):
        publisher.validate_runtime_checkout(root)


def test_enabled_sparse_all_h_cannot_hide_next_checkout_drift(actor, tmp_path):
    root, _ = actor
    git(root, 'config', 'core.sparseCheckout', 'true')
    git(root, 'config', 'core.sparseCheckoutCone', 'false')
    pattern = Path(git(root, 'rev-parse', '--git-path', 'info/sparse-checkout'))
    if not pattern.is_absolute():
        pattern = root / pattern
    pattern.parent.mkdir(parents=True, exist_ok=True)
    pattern.write_text('/*\n!/artifacts/\n')
    assert all(row.startswith('H ') for row in git(root, 'ls-files', '-v').splitlines())
    assert git(root, 'status', '--porcelain') == ''
    transaction = tmp_path / 'next'
    git(root, 'worktree', 'add', '--detach', str(transaction), 'HEAD')
    assert all(not (transaction / p).exists() for p in publisher.RUNTIME_ARTIFACT_PATHS)
    with pytest.raises(publisher.PublishBlocked, match='patterns differ'):
        publisher.validate_runtime_checkout(root)


def test_configure_empty_index_is_not_materialized_ready(tmp_path):
    root = tmp_path / 'empty'
    root.mkdir()
    git(root, 'init', '-q')
    publisher.configure_runtime_checkout(root)
    with pytest.raises(publisher.PublishBlocked):
        publisher.validate_runtime_checkout(root)
