"""重型只讀盤點讓出真publisher鎖；准入仍核當前配額。"""
import json
import subprocess
import sys
from contextlib import nullcontext
from collections import Counter

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_seo_copy_pipeline as pipeline
from scripts import agy_gemini_coordinator as coordinator
from test_locale_isolation_quota import _published
from test_locale_matrix_snapshot import snapshot_repo, _commit
from test_locale_quota_rescan import _full_queue


def _other_writer_can_lock(root, state):
    program = """import fcntl,sys
from contextlib import ExitStack
with ExitStack() as stack:
 for name in sys.argv[1:]:
  stream=stack.enter_context(open(name,'a+'))
  try:fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
  except BlockingIOError:sys.exit(3)
"""
    result = subprocess.run([sys.executable, "-B", "-c", program,
        str(publisher._repo_lock_path(root, publisher.run_git)), str(state / "publisher.lock")],
        capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, "registry唯讀盤點仍占有publisher或repo鎖"



@pytest.mark.parametrize("rival_publishes", [False, True])
def test_seed_prepares_inventory_unlocked_but_rechecks_current_quota(
    snapshot_repo, tmp_path, monkeypatch, rival_publishes,
):
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(publisher, "_transaction_worktree_or_busy", lambda *a: nullcontext(root))
    original = pipeline._registry_inventory
    probes = Counter()
    frozen = {p: p.read_bytes() for p in (queue / "runs").glob("*.json")}
    injected = False
    def observed(repo, *, locale="zh-TW"):
        nonlocal injected
        _other_writer_can_lock(root, state)
        probes[locale] += 1
        if rival_publishes and not injected:
            injected = True
            journal = publisher.MutationJournal(root, publisher.run_git)
            with journal.state_scope(state, blocking=False) as admitted:
                assert admitted
                for i in range(15):
                    _published(queue, state, f"rival-{i}", f"OLD-EN-{i}", "en")
        return original(repo, locale=locale)
    monkeypatch.setattr(pipeline, "_registry_inventory", observed)
    result = coordinator.seed_new_matrix_runs(root, queue, tmp_path / "new-runs",
        locales=("zh-TW", "en", "ja", "ko"), min_active_runs=2, publisher_state_root=state)
    assert result["created"] == 0
    assert probes == Counter({locale: 1 for locale in ("zh-TW", "en", "ja", "ko")})
    assert {p: p.read_bytes() for p in frozen} == frozen
    if rival_publishes:
        assert next(i for i in result["locales"] if i["locale"] == "en")["status"] == "daily_limit"
    else:
        assert {i["status"] for i in result["locales"]} == {"active_floor_met"}


def test_seed_discards_preparation_if_origin_changes(snapshot_repo, tmp_path, monkeypatch):
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(publisher, "_transaction_worktree_or_busy", lambda *a: nullcontext(root))
    frozen = {p: p.read_bytes() for p in (queue / "runs").glob("*.json")}
    original = pipeline._registry_inventory
    def observed(repo, *, locale="zh-TW"):
        result = original(repo, locale=locale)
        if locale == "ko":
            (root / "changed.txt").write_text("新來源")
            _commit(root, "盤點後來源變更")
        return result
    monkeypatch.setattr(pipeline, "_registry_inventory", observed)
    result = coordinator.seed_new_matrix_runs(root, queue, tmp_path / "new-runs",
        locales=("zh-TW", "en", "ja", "ko"), publisher_state_root=state)
    assert result == {"status": "busy", "created": 0, "created_run_ids": []}
    assert {p: p.read_bytes() for p in frozen} == frozen


def test_strict_inventory_rejects_stale_source_and_missing_locale(snapshot_repo, tmp_path, monkeypatch):
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    commit = pipeline._locale_matrix_git(root, "rev-parse", "refs/remotes/origin/main^{commit}").strip()
    inventory = {locale: pipeline._registry_inventory(root, locale=locale) for locale in ("zh-TW", "en", "ja", "ko")}
    journal = publisher.MutationJournal(root, publisher.run_git)
    def usage():
        return publisher.locale_daily_quota_usage(root, queue, state,
            publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat(),
            daily_total=60, enabled_locales=("zh-TW", "en", "ja", "ko"),
            publisher_journal=journal, _inventory_by_locale=inventory, _inventory_commit=commit)
    with journal.state_scope(state):
        del inventory["en"]
        with pytest.raises(publisher.PublishBlocked, match="prepared"):
            usage()
        (root / "changed.txt").write_text("新來源")
        _commit(root, "來源變更")
        with pytest.raises(publisher.PublishBlocked, match="source"):
            usage()


def test_borrowed_journal_keeps_original_lock(snapshot_repo, tmp_path, monkeypatch):
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    original = pipeline._registry_inventory
    probes = []
    def observed(repo, *, locale="zh-TW"):
        with pytest.raises(AssertionError, match="publisher或repo鎖"):
            _other_writer_can_lock(root, state)
        probes.append(locale)
        return original(repo, locale=locale)
    monkeypatch.setattr(pipeline, "_registry_inventory", observed)
    journal = publisher.MutationJournal(root, publisher.run_git)
    with journal.state_scope(state):
        result = coordinator.seed_new_matrix_runs(root, queue, tmp_path / "new-runs",
            locales=("zh-TW", "en", "ja", "ko"), publisher_state_root=state,
            publisher_journal=journal)
        assert journal._scope_active and journal._locks
    assert result["created"] == 0 and probes

@pytest.mark.parametrize("needed", [False, True])
def test_preparation_errors_only_surface_when_consumed(snapshot_repo, tmp_path, monkeypatch, needed):
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(publisher, "_transaction_worktree_or_busy", lambda *a: nullcontext(root))
    if not needed:
        for path in (queue / "runs").glob("*.json"):
            if json.loads(path.read_text())["run_id"].startswith("ja-"):
                path.unlink()
        for i in range(15):
            _published(queue, state, f"published-ja-{i}", f"OLD-JA-{i}", "ja")
    original = pipeline._registry_inventory
    failure = subprocess.TimeoutExpired("合成Node盤點", 300)
    def inventory(repo, *, locale="zh-TW"):
        if locale == "ja":
            raise failure
        return original(repo, locale=locale)
    monkeypatch.setattr(pipeline, "_registry_inventory", inventory)
    def seed():
        return coordinator.seed_new_matrix_runs(root, queue, tmp_path / "new-runs",
            locales=("zh-TW", "en", "ja", "ko"), publisher_state_root=state)
    if needed:
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            seed()
        assert caught.value is failure
    else:
        result = seed()
        assert result["created"] == 0
        assert next(i for i in result["locales"] if i["locale"] == "ja")["status"] == "daily_limit"
        assert next(i for i in result["locales"] if i["locale"] == "en")["status"] == "active_floor_met"
