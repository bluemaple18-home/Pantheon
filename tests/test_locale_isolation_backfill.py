"""用既有舊翻譯及原重建器驗證metadata回填，不讀寫現場。"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

import pytest

from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_content_publisher as publisher
from scripts import agy_seo_copy_pipeline as pipeline

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/locale_legacy_coverage_20261215.json"


def _hash(value: object) -> str:
    return hashlib.sha256(pipeline.compact_json_bytes(value)).hexdigest()


def _render_hashes(root: Path) -> dict[str, str]:
    """原locale renderer一次重建全量舊正文；僅回傳雜湊，正文不落證據檔。"""
    script = """
import {createHash} from 'node:crypto';
import {listArticleLocaleRecords,localizedArticlePath} from './app/web/static/article-locales.js';
import {createArticleContentBatch} from './app/web/static/article-meta.js';
const build=createArticleContentBatch();const result={};
for(const r of listArticleLocaleRecords().filter(r=>r.origin!=='native')){
 const path=localizedArticlePath(r.sourcePath,r.locale);
 const c=build(path,'https://www.mysticpantheon.com');
 if(!c||!Array.isArray(c.bodySections)||!c.bodySections.length)throw Error('legacy body missing');
 result[r.locale+'|'+r.articleId+'|'+r.runId]=createHash('sha256').update(JSON.stringify({
  path,title:c.title,description:c.description,answer:c.answer,faq:c.faq,bodySections:c.bodySections
 })).digest('hex');
}
console.log(JSON.stringify(result));
"""
    return json.loads(subprocess.run(["node", "--input-type=module", "-e", script],
        cwd=root, check=True, capture_output=True, text=True).stdout)


def _apply(root: Path, assignments: list[dict], before: dict) -> list[str]:
    """只在私有fixture以原locale序列化接點回填，不寫manifest或配第二份ID。"""
    changed = []
    for item in assignments:
        slug, _ = pipeline._safe_identifier(item["run_id"])
        path = root / "app/web/static" / f"article-locale-{slug}.js"
        raw = path.read_text()
        match = re.fullmatch(r".*?export const [A-Z0-9_]+ = (\[.*\]);\s*", raw, re.S)
        assert match is not None
        records = json.loads(match[1])
        found = [i for i, r in enumerate(records) if
                 (r["articleId"], r["locale"], r["runId"]) ==
                 (item["article_id"], item["locale"], item["run_id"])]
        assert len(found) == 1
        key = (item["locale"], item["article_id"], item["run_id"])
        records[found[0]] = multilingual.bind_locale_topic_ref(records[found[0]], item["row_id"],
            expected_record_sha256=_hash(before[key]))
        rendered = multilingual._locale_module_text(item["run_id"], records)
        if rendered != raw:
            path.write_text(rendered)
            changed.append(str(path.relative_to(root)))
    return changed


def test_topic_ref_survives_real_legacy_backfill_and_rebuild(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """814筆回填、102筆保留；真Git、真Node、原source digest及原render均不stub。"""
    fixture = json.loads(FIXTURE.read_text())
    actor = tmp_path / "legacy-actor"
    subprocess.run(["git", "clone", "--shared", "--no-hardlinks", "-q", str(ROOT), str(actor)],
        check=True, capture_output=True, text=True, env={**__import__('os').environ, 'GIT_LFS_SKIP_SMUDGE':'1'})
    subprocess.run(["git", "checkout", "--detach", "066f74d2e1460a9ecb4224790edcca503547a6fe"], cwd=actor, check=True, capture_output=True)
    base_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=actor, text=True).strip()
    records = multilingual._locale_inventory(actor)
    before = {(r["locale"], r["articleId"], r["runId"]): deepcopy(r) for r in records}
    assert len(fixture["assignments"]) == 814 and len(fixture["unresolved"]) == 102
    manifest = actor / "app/web/static/article-locales.js"
    manifest_before = manifest.read_bytes()
    rendered_before = _render_hashes(actor)
    sample_ids = fixture["source_policy_samples"]
    # 部分歷史原文原本就缺新版政策；保留前後相同拒絕，不放寬來源契約。
    with pytest.raises(ValueError, match="source publication policy fields are strict"):
        multilingual.load_source_article(actor, fixture["legacy_missing_policy_sample"])
    sources_before = {id: multilingual.source_sha256(multilingual.load_source_article(actor, id)) for id in sample_ids}
    changed = _apply(actor, fixture["assignments"], before)
    assert len(changed) == 814
    assert _apply(actor, fixture["assignments"], before) == []
    after = {(r["locale"], r["articleId"], r["runId"]): r for r in multilingual._locale_inventory(actor)}
    assigned = {(a["locale"], a["article_id"], a["run_id"]): a for a in fixture["assignments"]}
    for key, old in before.items():
        actual = deepcopy(after[key])
        if key in assigned:
            assert actual.pop("topicRef") == {"locale": key[0], "rowId": assigned[key]["row_id"]}
        assert _hash(actual) == _hash(old)
    assert manifest.read_bytes() == manifest_before
    assert _render_hashes(actor) == rendered_before
    assert len(rendered_before) == 916
    assert {id: multilingual.source_sha256(multilingual.load_source_article(actor, id)) for id in sample_ids} == sources_before
    with pytest.raises(ValueError, match="source publication policy fields are strict"):
        multilingual.load_source_article(actor, fixture["legacy_missing_policy_sample"])
    # 回填另成私有Git版本，原reconciliation的committed view仍重建原來源，不讀新HEAD冒充舊件。
    subprocess.run(["git", "-c", "user.name=Isolation fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-am", "private topic metadata fixture"], cwd=actor, check=True, capture_output=True)
    private_temp=tmp_path/"reconcile-temp";private_temp.mkdir()
    with monkeypatch.context() as local:
        local.setattr(tempfile, "tempdir", str(private_temp))
        with publisher._committed_article_view(actor, base_commit, publisher.run_git) as original_view:
            old={(r["locale"],r["articleId"],r["runId"]):_hash(r) for r in multilingual._locale_inventory(original_view)}
            assert old=={key:_hash(record) for key,record in before.items()}
    # 語系題庫改成本地關鍵字後，仍須由明確關聯跳過舊文，不能靠中文子字串湊命中。
    inventory = {locale: pipeline._registry_inventory(actor, locale=locale) for locale in ("en", "ja", "ko")}
    for a in fixture["assignments"]:
        row = {"id": a["row_id"], "primaryKeyword": f"isolated-localized-intent-{a['locale']}-{a['row_id']}"}
        assert pipeline._row_is_present(row, inventory[a["locale"]])


def test_explicit_other_topic_does_not_fall_back_to_keyword() -> None:
    row = {"id": "TOPIC-A", "primaryKeyword": "same keyword"}
    record = {"id": "PERMANENT-ARTICLE", "locale": "en", "title": "same keyword",
              "topicRef": {"locale": "en", "rowId": "TOPIC-B"}}
    assert pipeline._row_is_present(row, [record]) is False


def test_topic_binding_rejects_drift_and_cross_locale() -> None:
    record = {"articleId": "LEGACY-1", "locale": "en", "runId": "legacy-run", "sourcePath": "/articles/test/legacy"}
    expected = _hash(record)
    bound = multilingual.bind_locale_topic_ref(record, "TOPIC-A", expected_record_sha256=expected)
    assert record.get("topicRef") is None
    assert multilingual.bind_locale_topic_ref(bound, "TOPIC-A", expected_record_sha256=expected) == bound
    with pytest.raises(ValueError):
        multilingual.bind_locale_topic_ref(bound, "TOPIC-B", expected_record_sha256=expected)
    with pytest.raises(ValueError):
        multilingual.bind_locale_topic_ref({**record, "sourcePath": "/changed"}, "TOPIC-A", expected_record_sha256=expected)
    with pytest.raises((ValueError, pipeline.CandidateValidationError)):
        pipeline._row_is_present({"id": "TOPIC-A", "primaryKeyword": "different"},
            [{"id": "LEGACY-1", "locale": "en", "topicRef": {"locale": "ja", "rowId": "TOPIC-A"}}])
