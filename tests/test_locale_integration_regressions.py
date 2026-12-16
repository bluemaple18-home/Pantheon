"""驗證語系預覽與配額例外沿用原流程。"""
import errno
from pathlib import Path
import json

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_isolation_publisher_selection import _complete, LOCALES
from test_locale_isolation_quota import _prepare, snapshot_repo
from test_locale_matrix_native_entry import _approve_locale_fixture, _advance_fixture_main
from test_locale_matrix_native_vertical import _fixture_payload, native_vertical_repo


@pytest.fixture
def locale():
    return "en"


@pytest.fixture
def candidates(native_vertical_repo, tmp_path, monkeypatch):
    root = native_vertical_repo
    queue, state = tmp_path / "queue", tmp_path / "state"
    _approve_locale_fixture(root, "ja")
    sha = _advance_fixture_main(root)
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    runs = {}
    for locale in ("en", "ja"):
        run_id = f"worker-{locale}"
        source = pipeline.build_locale_matrix_source(root, locale, sha)
        path = pipeline.prepare_matrix_runs(
            root, run_id, output_root=tmp_path / "runs", limit=1,
            exact_run_id=run_id, matrix_source=source, inventory_snapshot=[],
            as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date(),
        )[0]
        runs[locale] = coordinator.register_run(
            path.parent, queue, publisher_state_root=state,
            daily_total=60, enabled_locales=LOCALES,
        )
        _complete(queue, runs[locale], _fixture_payload(locale))
    return root, queue, state, runs


@pytest.mark.parametrize("mode", ["preview", "tick", "shared", "unknown"])
def test_collector_failure_contract(candidates, monkeypatch, mode):
    root, queue, state, runs = candidates
    original = publisher.collect_ready_runs
    seen = []

    def faulty(*args, **kwargs):
        ids = tuple(kwargs["exact_run_ids"])
        seen.append(ids)
        if "worker-en" in ids:
            if mode == "unknown":
                raise RuntimeError("unknown collector failure")
            path = (publisher._ledger_path(state) if mode == "shared"
                    else Path(runs["en"]["run_dir"]) / "candidate.json")
            raise OSError(errno.EAGAIN, "temporary read failure", str(path))
        return original(*args, **kwargs)

    monkeypatch.setattr(publisher, "collect_ready_runs", faulty)

    def select(record=True):
        return publisher._select_continuous_run(
            root, queue, state, 0, publisher.run_git, record_attempt=record,
            daily_total=60, enabled_locales=LOCALES,
        )

    retry = publisher._retry_path(state, "create", "worker-en")
    cursor = state / "continuous-publisher-attempt.json"
    if mode in ("shared", "unknown"):
        with pytest.raises(OSError if mode == "shared" else RuntimeError):
            select()
        assert seen == [("worker-en",)] and not retry.exists()
    elif mode == "preview":
        pipeline.write_json(cursor, {
            "last_attempted_lane": "new",
            "attempted_at": publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).isoformat(),
        })
        before = cursor.read_bytes()
        assert select(False) == ("new", "create", "worker-ja")
        assert cursor.read_bytes() == before and not retry.exists()
        monkeypatch.setattr(publisher, "collect_ready_runs", original)
        assert select() == ("new", "create", "worker-en")
    else:
        assert select() == ("new", "create", "worker-ja")
        assert select() == ("new", "create", "worker-ja")
        assert json.loads(retry.read_text())["attempts"] == 1
        assert set(json.loads(cursor.read_text())) == {"last_attempted_lane", "attempted_at"}
    for run_id in ("worker-en", "worker-ja"):
        assert json.loads(coordinator._state_path(run_id, queue).read_text())["status"] == "complete"


def test_quota_full_preserves_type_and_reservation(snapshot_repo, tmp_path, monkeypatch):
    root, sha = snapshot_repo
    queue, state = tmp_path / "queue", tmp_path / "state"
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    staging = _prepare(root, sha, tmp_path, "quota-worker")
    brief = (staging / "brief.json").read_bytes()
    with pytest.raises(publisher.LocaleQuotaFull) as direct:
        coordinator.register_run(staging, queue, publisher_state_root=state,
                                 daily_total=0, enabled_locales=LOCALES)
    assert type(direct.value) is publisher.LocaleQuotaFull
    destination = tmp_path / "active" / "quota-worker"
    path = coordinator._reserve_run_identity("quota-worker", destination, queue, "correlation", "token")
    reserved = path.read_bytes()
    with pytest.raises(publisher.LocaleQuotaFull) as activation:
        coordinator._activate_run_reservation(
            "quota-worker", staging, destination, queue, "correlation", "token",
            publisher_state_root=state, daily_total=0, enabled_locales=LOCALES,
        )
    assert type(activation.value) is publisher.LocaleQuotaFull
    assert path.read_bytes() == reserved
    assert (staging / "brief.json").read_bytes() == brief and not destination.exists()
    assert json.loads(path.read_text())["status"] == "reserved"
    assert not publisher._retry_path(state, "create", "quota-worker").exists()
