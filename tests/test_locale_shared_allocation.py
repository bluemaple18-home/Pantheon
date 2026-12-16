"""挑文與送模共用原分配結果；真登記、寫審與鎖，不替換配額判斷。"""
import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_integration_regressions import locale
from test_locale_matrix_native_vertical import native_vertical_repo, _fixture_payload
from test_locale_matrix_native_entry import _approve_locale_fixture, _advance_fixture_main
from test_locale_isolation_publisher_selection import _complete
from test_locale_isolation_quota import _published
from test_locale_formal_policy import _policy


@pytest.mark.parametrize('first_locale', ['en', 'ja'])
def test_selector_and_dispatch_share_global_last_slot(native_vertical_repo, tmp_path, monkeypatch, first_locale):
    root = native_vertical_repo
    queue, state = tmp_path / 'queue', tmp_path / 'state'
    monkeypatch.setattr(pipeline, 'CREATE_INPUT_REPO_ROOT', root)
    _approve_locale_fixture(root, 'ja')
    sha = _advance_fixture_main(root)
    second_locale = 'ja' if first_locale == 'en' else 'en'
    runs = {}
    for lang, rid in [(first_locale, 'first-' + first_locale), (second_locale, 'second-' + second_locale)]:
        source = pipeline.build_locale_matrix_source(root, lang, sha)
        path = pipeline.prepare_matrix_runs(root, rid, output_root=tmp_path / 'runs', limit=1, exact_run_id=rid,
            matrix_source=source, inventory_snapshot=[],
            as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date())[0]
        runs[lang] = coordinator.register_run(path.parent, queue, publisher_state_root=state,
            daily_total=60, enabled_locales=['en', 'ja'])
        _complete(queue, runs[lang], _fixture_payload(lang))
    today = publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat()
    for i in range(2):
        _published(queue, state, 'prior-ko-' + str(i), 'OLD-KO-' + str(i), 'ko', day=today)
    # 已發metadata使公平排序偏好後登記語系；不是該語系取得最後一格的證據。
    _published(queue, state, 'prior-first', 'OLD-FIRST', first_locale, day=today)
    _policy(root, monkeypatch, 4, ['en', 'ja'], state)
    _advance_fixture_main(root)
    frozen = {p: p.read_bytes() for p in (queue / 'runs').glob('*.json')}
    publisher.assert_locale_dispatch(root, queue, state, runs[first_locale])
    with pytest.raises(publisher.LocaleQuotaFull):
        publisher.assert_locale_dispatch(root, queue, state, runs[second_locale])
    for _ in range(2):
        selected = publisher._select_continuous_run(root, queue, state, 0, publisher.run_git, record_attempt=False)
        assert selected == ('new', 'create', runs[first_locale]['run_id'])
        publisher.assert_locale_dispatch(root, queue, state, runs[first_locale])
    assert all(p.read_bytes() == body for p, body in frozen.items())
    assert not (state / 'continuous-publisher-attempt.json').exists()
