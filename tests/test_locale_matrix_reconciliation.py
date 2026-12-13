from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_seo_copy_pipeline as pipeline
from test_agy_content_publisher import make_publishable_article
from test_locale_matrix_registration import registered_pair
from test_locale_matrix_snapshot import snapshot_repo, _commit, _git


@pytest.fixture
def retained_release(registered_pair: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """用真 Git commit 的 candidate 與 retained 首次 state 驗補帳，不模擬 push。"""
    item = registered_pair
    root, run_dir, queue = item["root"], item["run_dir"], item["queue"]
    state_root = tmp_path / "publisher-state"
    article = make_publishable_article("TOPIC-FIRST")
    article = json.loads(json.dumps(article, ensure_ascii=False).replace(
        "測試關鍵字", item["a"]["articles"][0]["target"]["primaryKeyword"],
    ))
    article.update(item["a"]["articles"][0]["target"])
    article["publicationPolicy"].update({
        "canonical": "https://www.mysticpantheon.com" + publisher._article_path(article),
        "published": article["published"], "modified": article["updated"],
    })
    candidate = {"schema_version": 1, "run_id": item["a"]["run_id"], "mode": "create", "articles": [article]}
    candidate = json.loads(pipeline.compact_json_bytes(candidate))
    article = candidate["articles"][0]
    review = {"schema_version": 1, "run_id": candidate["run_id"], "articles": [{
        "article_id": article["id"], "candidate_sha256": pipeline.article_sha256(article),
        "verdict": "APPROVE", "hard_failure": False, "findings": [],
    }]}
    pipeline.write_json(run_dir / "candidate.json", candidate)
    pipeline.write_json(run_dir / "review.json", review)
    state = deepcopy(item["state"])
    state.update(status="complete", result={"candidate": str(run_dir / "candidate.json")})
    path = queue / "runs" / (pipeline.hashlib.sha256(candidate["run_id"].encode()).hexdigest()[:24] + ".json")
    pipeline.write_json(path, state)
    assert publisher._load_completed_run(path)[1] == candidate
    slug, identifier = pipeline._safe_identifier(candidate["run_id"])
    name = f"app/web/static/article-expansion-agy-{slug}.js"
    records = [{key: value for key, value in article.items() if key != "bodySections"}]
    bodies = {article["slug"]: article["bodySections"]}
    module = (
        "// AGY 核准文章批次；由 scripts/agy_seo_copy_pipeline.py 產生。\n\n"
        f"export const AGY_{identifier}_ARTICLE_RECORDS = {json.dumps(records, ensure_ascii=False, indent=2)};\n\n"
        f"export const AGY_{identifier}_ARTICLE_BODY_LIBRARY = {json.dumps(bodies, ensure_ascii=False, indent=2)};\n"
    )
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(module, encoding="utf-8")
    version = "0.0.2"
    evidence_path = state_root / "evidence" / f"publish-{version}" / "publish-evidence.json"
    (root / "package.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    (root / "pyproject.toml").write_text(f'version = "{version}"\n', encoding="utf-8")
    (root / "CHANGELOG.md").write_text(
        f"## [{version}] - 2026-12-13\n\n`v{version}`\nrun_id：{candidate['run_id']}。\n"
        f"- 證據：`{evidence_path.parent}`\n公開文章總數：1\n", encoding="utf-8",
    )
    release_sha = _commit(root, "committed approved candidate fixture")
    # 只隔離 registry render；上方 module bytes、review hash 與真 Git parent 仍由產品驗證。
    monkeypatch.setattr(pipeline, "_existing_rewrite_inventory", lambda _root: {article["id"]: {
        "record": records[0], "currentBody": article["bodySections"], "canonicalPath": publisher._article_path(article),
    }})
    control = {"phase": "create", "candidate_sha": release_sha, "version": version,
               "run_ids": [candidate["run_id"]], "publish_evidence": str(evidence_path)}
    return {**item, "state_path": path, "state": state, "state_root": state_root, "control": control}


def _records(item: dict):
    return publisher._reconciliation_records(
        item["root"], item["state_root"], item["queue"], item["control"],
        lambda root, args, _input=None: _git(root, *args),
    )


def test_reconciliation_keeps_original_input_pin_after_matrix_advance(retained_release: dict) -> None:
    item = retained_release
    entries, evidence = _records(item)
    assert entries[0]["create_input"] == item["state"]["create_input"]
    assert evidence["create_inputs"] == {item["a"]["run_id"]: item["state"]["create_input"]}
    assert evidence["create_inputs"][item["a"]["run_id"]]["source"] == item["a"]["source"]
    assert item["a"]["source"] != item["b"]["source"]


@pytest.mark.parametrize("missing", ["pin", "brief", "replaced_brief"])
def test_reconciliation_blocks_unprovable_new_input_without_fabricating_history(retained_release: dict, missing: str) -> None:
    item = retained_release
    if missing == "pin":
        state = deepcopy(item["state"])
        state.pop("create_input")
        pipeline.write_json(item["state_path"], state)
    elif missing == "brief":
        (item["run_dir"] / "brief.json").unlink()
    else:
        pipeline.write_json(item["run_dir"] / "brief.json", item["b"])
    with pytest.raises(publisher.PublishBlocked, match="create input"):
        _records(item)
    assert not (item["state_root"] / "ledger.json").exists()


def _recover(item: dict) -> dict:
    control = {"schema_version": 1, **item["control"]}
    pipeline.write_json(publisher._unresolved_push_path(item["state_root"]), control)
    sha = control["candidate_sha"]
    def git(root, args, _input=None):
        if args[0] in {"fetch", "update-ref"}:
            return ""
        if args[0] == "rev-parse" and (args[1] == "origin/main" or args[1].startswith("refs/agy-publisher-reconcile/")):
            return sha
        if args[0] == "ls-remote":
            return f"{sha}\trefs/tags/v{control['version']}\n"
        assert args[0] not in {"commit", "push"}
        return _git(root, *args)
    return publisher._reconcile_unresolved_push_locked(item["root"], item["state_root"], git, queue_root=item["queue"])


def test_postpush_recovery_writes_same_pin_to_ledger_and_evidence(retained_release: dict) -> None:
    item = retained_release
    before = item["state_path"].read_bytes()
    assert _recover(item)["status"] == "PUSH_OUTCOME_RECONCILED"
    ledger = publisher._load_ledger(item["state_root"])
    evidence = json.loads(Path(item["control"]["publish_evidence"]).read_text())
    assert ledger["published_runs"][0]["create_input"] == item["state"]["create_input"]
    assert evidence["create_inputs"] == {item["a"]["run_id"]: item["state"]["create_input"]}
    assert item["state_path"].read_bytes() == before
    assert not publisher._unresolved_push_path(item["state_root"]).exists()


@pytest.mark.parametrize("conflict", ["ledger", "evidence"])
def test_postpush_recovery_refuses_existing_record_that_lost_pin(retained_release: dict, conflict: str) -> None:
    item = retained_release
    entries, evidence = _records(item)
    if conflict == "ledger":
        ledger = publisher._load_ledger(item["state_root"])
        entries[0].pop("create_input")
        ledger["published_runs"] = entries
        target = publisher._ledger_path(item["state_root"])
        pipeline.write_json(target, ledger)
    else:
        evidence.pop("create_inputs")
        target = Path(item["control"]["publish_evidence"])
        pipeline.write_json(target, evidence)
    before = target.read_bytes()
    with pytest.raises(publisher.PublishBlocked, match="create input"):
        _recover(item)
    assert target.read_bytes() == before
    assert publisher._unresolved_push_path(item["state_root"]).exists()


def test_legacy_reconciliation_never_fabricates_new_input_pin(retained_release: dict) -> None:
    item = retained_release
    state = deepcopy(item["state"])
    state.pop("create_input")
    brief = deepcopy(item["a"])
    brief["source"] = {"type": "matrix", "paths": [pipeline.MATRIX_PLAN.as_posix(), pipeline.MATRIX_V2_PLAN.as_posix()]}
    pipeline.write_json(item["state_path"], state)
    pipeline.write_json(item["run_dir"] / "brief.json", brief)
    entries, evidence = _records(item)
    assert "create_input" not in entries[0]
    assert "create_inputs" not in evidence
