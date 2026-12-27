"""Reviewer反例：實際Pages輸出邊界、正文保真與缺譯舊網址。"""
import ast
import copy
import html
import json
from html.parser import HTMLParser
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.responses import HTMLResponse
from scripts import agy_seo_copy_pipeline as pipeline
from scripts.pantheon_locales import NATIVE_LOCALES, SITE_LOCALES, language_menu_html
from test_locale_loading_breadcrumbs import pages_site, read_route, script_json, assert_node_entry

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://www.mysticpantheon.com"


class HtmlNodes(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.times = []

    def handle_starttag(self, tag, pairs):
        attrs = dict(pairs)
        if tag == "script":
            self.scripts.append(attrs)
        if tag == "time":
            self.times.append(attrs)


def test_embedded_json_does_not_end_its_script():
    from main import json_script
    name = '</script><script id="injected">x</script>編號：A'
    encoded = json_script({"name": name})
    document = '<script type="application/ld+json" id="safe">' + encoded + '</script>'
    parser = HtmlNodes()
    parser.feed(document)
    assert [s.get("id") for s in parser.scripts] == ["safe"]
    assert json.loads(encoded)["name"] == name


@pytest.fixture
def pages_renderer(tmp_path):
    # 與正式build相同：複製base、套同版patch，再執行真正renderer函式；不載入生成器全域inventory。
    for name in ("main.py", "scripts/prerender_article_shells.py"):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    subprocess.run(["git", "apply", str(ROOT / "config/pages_seo_build.patch")], cwd=tmp_path, check=True, capture_output=True)
    ns = {"SITE_LOCALES": SITE_LOCALES, "NATIVE_LOCALES": NATIVE_LOCALES, "language_menu_html": language_menu_html,
          "Any": Any, "html": html, "json": json, "re": re, "Path": Path, "urlsplit": urlsplit,
          "WEB_DIR": ROOT / "app/web", "SITE_ORIGIN": ORIGIN, "HTMLResponse": HTMLResponse,
          "ARTICLE_PUBLISHED_DATE": "2026-01-01", "ARTICLE_UPDATED_DATE": "2026-01-02", "pipeline": pipeline}
    names = {
        "main.py": {"json_script", "replace_meta_content", "build_raw_jsonld", "build_prerender_internal_links", "build_prerender_visible_links", "_article_hydration_payload", "render_locale_chrome", "render_article_shell_from_meta"},
        "scripts/prerender_article_shells.py": {"_json_script", "_replace_section", "build_prerender_link_list", "render_prerender_content", "render_article_specific_shell"},
    }
    for path, required in names.items():
        tree = ast.parse((tmp_path / path).read_text())
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in required]
        assert {n.name for n in nodes} == required
        exec(compile(ast.Module(body=nodes, type_ignores=[]), path, "exec"), ns)
    return ns


@pytest.mark.parametrize("missing_date", [False, True])
def test_actual_pages_output_preserves_special_title_body_faq_and_dates(pages_site, pages_renderer, tmp_path, missing_date):
    route = "/ja/articles/astrology/astrology-0248"
    original = read_route(pages_site, route)
    content = copy.deepcopy(json.loads(script_json(original, "article-hydration"))["content"])
    literal = r'作者：引用原文；更新：引用原文；編號：A1；重點答案；\u0061；\1'
    title = '</script><script id="injected">x</script>' + literal
    content.update(title=title, pageTitle=title + " | Pantheon", answer=literal,
                   bodySections=[{"heading": "重點答案", "paragraphs": [literal]}],
                   faq=[{"question": literal, "answer": literal}], updated="" if missing_date else "2026-12-17")
    breadcrumb = json.loads(script_json(original, "breadcrumb-jsonld"))
    breadcrumb["itemListElement"][-1]["name"] = title
    article = {**content, "path": route, "route": route, "canonical": content["canonicalUrl"], "page_title": content["pageTitle"],
               "content_type": "Article", "id": "boundary-fixture", "product_label": content["productLabel"], "product_hub": "astro",
               "internal_links": [], "pages_source_kind": "translation", "pages_hydration_content": content, "pages_breadcrumb": breadcrumb}
    markup = pages_renderer["render_article_specific_shell"](article)
    artifact = tmp_path / "pages-boundary.html"
    artifact.write_text(markup)
    parser = HtmlNodes()
    parser.feed(artifact.read_text())
    assert "injected" not in [s.get("id") for s in parser.scripts]
    assert json.loads(script_json(markup, "breadcrumb-jsonld"))["itemListElement"][-1]["name"] == title
    after = json.loads(script_json(markup, "article-hydration"))["content"]
    for field in ("title", "answer", "bodySections", "faq", "updated"):
        assert after[field] == content[field]
    schema = json.loads(script_json(markup, "article-jsonld"))
    assert schema["headline"] == title and literal in schema["articleBody"]
    assert json.loads(script_json(markup, "faq-jsonld"))["mainEntity"][0]["name"] == literal
    assert f'<p>{html.escape(literal, quote=False)}</p>' in markup
    assert '<h2>重點答案</h2>' in re.search(r'data-article-body>(.*?)</section>', markup, re.S)[1]
    assert f'<span data-article-author-label>{content["uiMessages"]["author"]}</span>' in markup
    assert content["uiMessages"]["footerNote"] in markup
    # 用實際四個Pages模組驗hydration後正文/FAQ；不複製整站或安裝瀏覽器。
    hydration_site = tmp_path / "hydration"
    target = hydration_site / "seo" / route.strip("/") / "index.html"
    target.parent.mkdir(parents=True)
    target.write_text(markup)
    (hydration_site / "static").mkdir()
    for module in ("article-hydration-entry-v1.js", "article.js", "article-content-loader.js", "article-seo.js"):
        shutil.copyfile(pages_site / "static" / module, hydration_site / "static" / module)
    assert_node_entry(hydration_site, route, origin="http://localhost:8080")
    if missing_date:
        assert not parser.times
        assert "更新日未設定" in markup and "dateModified" not in schema
    else:
        assert parser.times == [{"datetime": "2026-12-17", "data-article-updated": None}]
        assert schema["dateModified"] == "2026-12-17"


def test_chinese_chrome_fallback_keeps_chinese_labels():
    from main import render_locale_chrome
    markup = '<div data-language-switcher></div><a class="ui-button ui-button-secondary" href="/articles">熱門文章</a>'
    result = render_locale_chrome(markup, {"locale": "zh-Hant", "languageLinks": []})
    assert 'aria-label="語言"' in result
    assert '>熱門文章</a>' in result


def test_legacy_urls_check_translation_before_redirecting():
    script = """
import {createArticleContentBatch} from './app/web/static/article-meta.js';
import {listArticleRecords, getArticleRecord, getArticlePath} from './app/web/static/article-registry.js';
import {getArticleLocaleRecord} from './app/web/static/article-locales.js';
const locales = ['en','ja','ko'];
const article = listArticleRecords().find(a => a.slug !== a.urlSlug && getArticleRecord(a.product, a.slug)?.id === a.id
  && locales.some(l => getArticleLocaleRecord(a.id,l)) && locales.some(l => !getArticleLocaleRecord(a.id,l)));
if (!article) throw new Error('Missing mixed-translation legacy fixture');
const translated = locales.find(l => getArticleLocaleRecord(article.id,l));
const missing = locales.find(l => !getArticleLocaleRecord(article.id,l));
const legacy = '/articles/'+article.product+'/'+article.slug;
const canonical = getArticlePath(article);
const build = createArticleContentBatch();
console.log(JSON.stringify({canonical, translated, missing, hub: '/articles/'+article.product,
  zh:build(legacy,'https://www.mysticpantheon.com'),
  available:build('/'+translated+legacy,'https://www.mysticpantheon.com'),
  unavailable:build('/'+missing+legacy,'https://www.mysticpantheon.com')}));
"""
    result = json.loads(pipeline._run_registry_node_script(ROOT, script).stdout)
    assert result["zh"] == {"redirectTo": result["canonical"]}
    assert result["available"] == {"redirectTo": "/" + result["translated"] + result["canonical"]}
    assert result["unavailable"] == {"redirectTo": "/" + result["missing"] + result["hub"]}
