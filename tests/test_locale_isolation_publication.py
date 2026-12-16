"""同一可調配置沿真native寫審／Publisher閉環，不替換身分、鎖或發文閘門。"""
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from test_locale_matrix_native_vertical import (
    native_vertical_repo,
    test_native_create_writer_reviewer_publisher_and_locale_render as run_native_vertical,
)


@pytest.mark.parametrize("locale", ["en", "ja"])
def test_configured_quota_reaches_original_publication_and_readback(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str,
) -> None:
    # 薄caller注入同一配置；原register／Publisher、真Node／Git／靜態重建全部照跑。
    policy = {"daily_total": 40, "enabled_locales": ("zh-TW", "en", "ja", "ko")}
    original_register = coordinator.register_run
    original_publish = publisher.publish_ready_runs
    observed = []

    def configured_register(*args, **kwargs):
        result = original_register(*args, **kwargs, **policy)
        observed.append(("registered", result["run_id"]))
        return result

    def configured_publish(root, queue, state_root, **kwargs):
        day = publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat()
        before = publisher.locale_daily_quota_usage(root, queue, state_root, day, **policy)
        assert before["per_locale_limit"] == 10 and len(before["in_flight"][locale]) == 1
        head = publisher.run_git(root, ["rev-parse", "HEAD"], None)
        blocked = original_publish(root, queue, state_root, **kwargs,
            daily_total=0, enabled_locales=policy["enabled_locales"])
        assert blocked["status"] == "daily_limit" and blocked["published"] == 0
        assert publisher.run_git(root, ["rev-parse", "HEAD"], None) == head
        assert not (state_root / "retry").exists()
        result = original_publish(root, queue, state_root, **kwargs, **policy)
        after = publisher.locale_daily_quota_usage(root, queue, state_root, day, **policy)
        assert result["status"] == "PUBLISHED"
        assert after["global_published"] == before["global_published"] + 1
        assert after["published"][locale] == 1 and after["in_flight"][locale] == []
        observed.append(("published", result["run_ids"][0]))
        return result

    monkeypatch.setattr(coordinator, "register_run", configured_register)
    monkeypatch.setattr(publisher, "publish_ready_runs", configured_publish)
    run_native_vertical(native_vertical_repo, tmp_path, monkeypatch, locale)
    assert observed[0][0] == "registered" and observed[-1][0] == "published"
    assert observed[0][1] == observed[-1][1]
