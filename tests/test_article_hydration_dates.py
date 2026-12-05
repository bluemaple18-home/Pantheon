"""缺真實日期的文章不可從視圖預設值重新取得發布日期。"""

import ast
import html
import json
from pathlib import Path
import re

import pytest

import main
from scripts import agy_seo_copy_pipeline as pipeline


def article_meta(published="", updated=""):
    path = "/articles/personality/personality-0002"
    return {
        "path": path, "canonical": main.SITE_ORIGIN + path,
        "content_type": "Article", "title": "日期權威測試",
        "page_title": "日期權威測試 | Pantheon", "description": "日期權威測試",
        "product_label": "人格", "product": "personality",
        "product_hub": "/articles/personality", "published": published, "updated": updated,
        "answer": "缺資料維持缺資料。",
        "bodySections": [{"heading": "正文", "paragraphs": ["不以視圖預設日期代替真實資料。"]}],
        "faq": [{"question": "沒有日期怎麼辦？", "answer": "保留缺資料狀態。"}],
    }


@pytest.mark.parametrize("missing", ["", "   ", None])
def test_payload_missing_dates_never_inherits_real_legacy_view_fallback(missing):
    meta = article_meta(missing, missing)
    index = main._article_hydration_metadata_index(main.WEB_DIR.parent.parent.resolve())
    original = json.dumps(index[meta["path"]], ensure_ascii=False, sort_keys=True)
    content = json.loads(main._article_hydration_payload(meta))["content"]
    assert content["published"] == ""
    assert content["updated"] == ""
    assert json.dumps(index[meta["path"]], ensure_ascii=False, sort_keys=True) == original


def test_payload_preserves_article_dates_over_legacy_view_dates():
    content = json.loads(main._article_hydration_payload(article_meta("2026-12-01", "2026-12-02")))["content"]
    assert content["published"] == "2026-12-01"
    assert content["updated"] == "2026-12-02"


def test_initial_html_and_hydration_share_missing_date_authority():
    # 沿既有 AST 測試接縫取得真 renderer，避免 import 時重讀全站正文。
    path = Path(__file__).resolve().parents[1] / "scripts/prerender_article_shells.py"
    tree = ast.parse(path.read_text())
    names = {"_json_script", "_replace_section", "render_article_specific_shell"}
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in nodes} == names
    namespace = {
        "Any": object, "html": html, "json": json, "re": re, "pipeline": pipeline,
        "SITE_ORIGIN": main.SITE_ORIGIN,
        "render_article_shell_from_meta": main.render_article_shell_from_meta,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)
    markup = namespace["render_article_specific_shell"](article_meta())
    schema = json.loads(re.search(r'id="article-jsonld">(.*?)</script>', markup, re.S).group(1))
    payload = json.loads(re.search(r'id="article-hydration">(.*?)</script>', markup, re.S).group(1))
    assert "datePublished" not in schema and "dateModified" not in schema
    assert "更新日期待真實資料補齊" in markup
    assert payload["content"]["published"] == payload["content"]["updated"] == ""
    assert "2026-07-10" not in markup
