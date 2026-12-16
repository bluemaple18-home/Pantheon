"""原題庫列保存舊文完成與待核，保全跨版本原module身分。"""
import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_isolation_backfill import _render_hashes

ROOT=Path(__file__).resolve().parents[1]
BASE='b762e7b1f'


def _rows(locale):
    p=ROOT/'artifacts/fortune_council/content_seo_execution/evidence/locale_matrices'/locale/'draft/content-matrix-v2.json'
    legacy=pipeline._matrix_rows(p.with_name('cluster_plan.md').read_text())
    structured=pipeline._structured_matrix_payload_rows(json.loads(p.read_text()))
    return list({r['id']:r for r in [*legacy,*structured]}.values())


def test_all_legacy_coverage_is_in_own_matrix_without_changing_original_records(tmp_path):
    actor=tmp_path/'original'
    subprocess.run(['git','clone','--shared','--no-hardlinks','-q',str(ROOT),str(actor)],check=True,capture_output=True)
    subprocess.run(['git','checkout','--detach',BASE],cwd=actor,check=True,capture_output=True)
    assert multilingual._locale_inventory(actor)==multilingual._locale_inventory(ROOT)
    assert _render_hashes(ROOT)==_render_hashes(actor)
    assert len(_render_hashes(ROOT))==916
    assert (ROOT/'app/web/static/article-locales.js').read_bytes()==(actor/'app/web/static/article-locales.js').read_bytes()
    fixture=json.loads((ROOT/'tests/fixtures/locale_legacy_coverage_20261215.json').read_text())
    assert len(fixture['assignments'])==814 and len(fixture['unresolved'])==102
    for locale in ['en','ja','ko']:
        rows={r['id']:r for r in _rows(locale)}
        inv=pipeline._registry_inventory(ROOT,locale=locale)
        held=pipeline.locale_topic_exclusions(locale,inv,rows=list(rows.values()))
        for a in fixture['assignments']:
            if a['locale']!=locale:continue
            row=rows[a['row_id']]
            assert a['article_id'] in row['legacyArticleIds']
            assert pipeline._row_is_present({**row,'primaryKeyword':'independent localized intent'},inv)
        expected={r for a in fixture['unresolved'] if a['locale']==locale for r in a['candidate_row_ids']}
        assert held==expected
        for a in fixture['unresolved']:
            if a['locale']!=locale:continue
            for row in a['candidate_row_ids']:assert a['article_id'] in rows[row]['legacyHoldArticleIds']
    assert sum(bool(a['candidate_row_ids']) for a in fixture['unresolved'])==23
    assert sum(a['outside_fixed_matrix'] for a in fixture['unresolved'])==79


def test_held_is_distinct_from_done_and_locale_scoped():
    en=[{'id':'OLD','locale':'en','title':'unrelated','primaryKeyword':'unrelated'}]
    ja=[{'id':'OTHER','locale':'ja','title':'unrelated','primaryKeyword':'unrelated'}]
    row={'id':'TOPIC-A','primaryKeyword':'new intent','legacyHoldArticleIds':['OLD']}
    assert pipeline.locale_topic_exclusions('en',en,rows=[row])=={'TOPIC-A'}
    assert not pipeline._row_is_present(row,en)
    assert pipeline.locale_topic_exclusions('ja',ja,rows=[{'id':'TOPIC-A'}])==set()
    with pytest.raises(pipeline.CandidateValidationError):pipeline.locale_topic_exclusions('ja',en,rows=[row])
    with pytest.raises(pipeline.CandidateValidationError):pipeline._row_is_present({**row,'legacyArticleIds':['MISSING']},en)


def test_published_modules_keep_exact_staged_replacement_bytes():
    paths=subprocess.check_output(['git','ls-tree','-r','--name-only',BASE,'--','app/web/static'],cwd=ROOT,text=True).splitlines()
    for name in paths:
        if not Path(name).name.startswith('article-locale-'):continue
        old=subprocess.check_output(['git','show',BASE+':'+name],cwd=ROOT)
        assert (ROOT/name).read_bytes()==old, '不可破壞既有stage的module_before_sha256：'+name


def test_binding_preserves_original_nested_faq_key_order():
    old={'articleId':'OLD','locale':'en','runId':'legacy','faq':[{'question':'fixture question','answer':'fixture answer'}]}
    h=hashlib.sha256(pipeline.compact_json_bytes(old)).hexdigest()
    actual=multilingual.bind_locale_topic_ref(old,'TOPIC',expected_record_sha256=h)
    assert json.dumps(actual['faq'])==json.dumps(old['faq'])
