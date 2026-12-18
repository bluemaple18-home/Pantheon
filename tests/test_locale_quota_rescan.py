"""真實配額／journal 入口：掃描次數不隨在途 run 與語系迴圈相乘。"""
from collections import Counter
import json
from time import perf_counter

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_isolation_quota import _prepare, _usage, LOCALES
from test_locale_matrix_snapshot import snapshot_repo, _commit, _paths


def _full_queue(snapshot_repo, tmp_path, monkeypatch):
    root, sha = snapshot_repo
    queue, state = tmp_path / "queue", tmp_path / "state"
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    for locale in LOCALES:
        for second in (False, True):
            rid = f"{locale}-{int(second)}"
            run = _prepare(root, sha, tmp_path, rid, locale, second)
            coordinator.register_run(run, queue, publisher_state_root=state)
    config = root / "config/agy_content_locale_policy.json"
    pipeline.write_json(config, {"enabled": True, "daily_total": 60, "enabled_locales": list(LOCALES)})
    monkeypatch.setenv("PANTHEON_CONTENT_LOCALE_POLICY_FILE", str(config))
    _commit(root, "啟用 fixture 四語政策")
    return root, queue, state


def _measure_seed(seed, root, queue, state, tmp_path, monkeypatch):
    scans = Counter()
    inventory = pipeline._registry_inventory
    def observed(repo, *, locale="zh-TW"):
        scans[locale] += 1
        return inventory(repo, locale=locale)
    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_registry_inventory", observed)
        start = perf_counter()
        result = seed(root, queue, tmp_path / "new-runs", locales=LOCALES,
            min_active_runs=2, publisher_state_root=state,
            publisher_journal=publisher.MutationJournal(root, publisher.run_git))
        elapsed = perf_counter() - start
    assert result["created"] == 0
    assert {item["status"] for item in result["locales"]} == {"active_floor_met"}
    return scans, elapsed


def test_full_queue_scans_each_locale_once_per_locked_sweep(snapshot_repo, tmp_path, monkeypatch):
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    frozen = {p: p.read_bytes() for p in (queue / "runs").glob("*.json")}
    for _ in range(2):
        scans, elapsed = _measure_seed(coordinator.seed_new_matrix_runs,
            root, queue, state, tmp_path, monkeypatch)
        print(json.dumps({"scans": dict(scans), "elapsed_seconds": elapsed}))
        assert scans == Counter({locale: 1 for locale in LOCALES})
        assert {p: p.read_bytes() for p in frozen} == frozen


def test_quota_reloads_current_matrix_and_registry_between_calls(snapshot_repo, tmp_path, monkeypatch):
    root, queue, state = _full_queue(snapshot_repo, tmp_path, monkeypatch)
    baseline = _usage(root, queue, state)
    assert {"en-0", "en-1"} <= set(baseline["eligible_run_ids"])
    bank = root / _paths("en")[1]
    original = bank.read_bytes()
    matrix = json.loads(original)
    matrix["rows"] = matrix["rows"][1:]
    matrix["total"] = 1
    pipeline.write_json(bank, matrix)
    # 同 ID 的 legacy 列也須移除；舊 pin 仍在 Git，可驗首次綁定。
    plan = root / _paths("en")[0]
    plan_original = plan.read_bytes()
    plan.write_text("")
    _commit(root, "現行題庫移除第一題")
    changed = _usage(root, queue, state)
    assert "en-0" not in changed["eligible_run_ids"] and "en-1" in changed["eligible_run_ids"]
    assert "TOPIC-FIRST" in changed["owned_in_flight"]["en"]
    bank.write_bytes(original)
    plan.write_bytes(plan_original)
    _commit(root, "恢復現行題庫")
    assert "en-0" in _usage(root, queue, state)["eligible_run_ids"]
    localized = root / "app/web/static/article-locales.js"
    localized.write_text("export const listArticleLocaleRecords = () => " + json.dumps([{
        "articleId": "NEW-NATIVE", "locale": "en", "origin": "native", "title": "已發布題目",
        "canonicalPath": "/en/astro/native-topic", "topicRef": {"locale": "en", "rowId": "TOPIC-FIRST"}
    }]) + "; export const localizedArticlePath = (p,l) => '/' + l + p;")
    _commit(root, "registry 宣告第一題已存在")
    changed = _usage(root, queue, state)
    assert "en-0" not in changed["eligible_run_ids"] and "en-1" in changed["eligible_run_ids"]
    assert changed["owned_in_flight"] == baseline["owned_in_flight"]
