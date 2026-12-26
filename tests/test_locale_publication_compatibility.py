"""驗證自動發文換版後，Pages 仍使用單篇資料與集合頁 SSR。"""
import ast
from html import unescape
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlsplit

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_loading_breadcrumbs import (
    KO_ROUTE,
    ORIGIN,
    assert_collection_current_breadcrumb,
    assert_node_entry,
    read_route,
    script_json,
)


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "app/web"
NATIVE_KO = "/ko/articles/astrology/v2-zodiac-aries-work"
NATIVE_BATCH = "static/article-locale-auto-new-v1-20261217-007-01.js"
PRE_V2_MAIN = "c6bdf11c1bd56321736835aa373609aeb1d9c104"
CREATE_TOKEN = "agy-locale-compat-new"
REWRITE_TOKEN = "agy-locale-compat-rewrite"

ASSETS = (
    "article.html",
    "static/article-hydration-entry-v1.js",
    "static/article.js",
    "static/article-content-loader.js",
    "static/article-seo.js",
    "static/article-meta.js",
)
FIXTURE_NAMES = {"ARTICLE_CACHE_TOKEN", "DAILY_PUBLIC_ARTICLE_PATHS", "NATIVE_PUBLIC_ARTICLE_PATHS"}


def read_release_fixture(path):
    return {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in ast.parse(path.read_text()).body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in FIXTURE_NAMES
    }


def copy_publication_inputs(tmp_root, source_web):
    dest = tmp_root / "app/web"
    (dest / "static").mkdir(parents=True)
    for name in ASSETS:
        shutil.copyfile(source_web / name, dest / name)
    fixture = tmp_root / "tests/test_web.py"
    fixture.parent.mkdir()
    shutil.copyfile(ROOT / "tests/test_web.py", fixture)
    return dest, fixture


def advance_publication(tmp_root, token):
    if token == CREATE_TOKEN:
        pipeline._bump_article_cache_queries(tmp_root, token)
        return publisher._sync_web_test_release_fixture(
            tmp_root, cache_token=token, articles=[
                {"locale": "ko", "canonical_path": NATIVE_KO},
                {"locale": "ko", "product": "astrology", "urlSlug": "compat-new-ko"},
                {"product": "astrology", "urlSlug": "compat-new-zh"},
            ],
        )
    return publisher._sync_web_test_cache_token(tmp_root, cache_token=token)


def assert_release_queries(web, token, *, include_pages_entry=True):
    assert f'src="static/article.js?v={token}"' in (web / "article.html").read_text()
    assert f'"./article-meta.js?v={token}"' in (web / "static/article.js").read_text()
    meta = (web / "static/article-meta.js").read_text()
    for module in ("article-registry", "article-locales"):
        assert f'"./{module}.js?v={token}"' in meta
    if include_pages_entry:
        entry = (web / "static/article-hydration-entry-v1.js").read_text()
        assert f'"./article.js?v={token}"' in entry


def shared_module_refs(web):
    article = (web / "static/article.js").read_text()
    refs = [urlsplit(ref) for ref in re.findall(r'"(\./article-(?:content-loader|seo)\.js[^"\r\n]*)"', article)]
    assert {ref.path for ref in refs} == {"./article-content-loader.js", "./article-seo.js"}
    assert all(ref.query.startswith("v=") and len(ref.query) > 2 for ref in refs)
    return refs


@pytest.mark.filterwarnings("ignore:invalid escape sequence:SyntaxWarning")
def test_publisher_preserves_main_fixture_across_two_versions(tmp_path):
    web, fixture = copy_publication_inputs(tmp_path, WEB)
    initial = read_release_fixture(fixture)
    assert NATIVE_KO in initial["NATIVE_PUBLIC_ARTICLE_PATHS"]
    assert NATIVE_KO not in initial["DAILY_PUBLIC_ARTICLE_PATHS"]
    assert_release_queries(web, initial["ARTICLE_CACHE_TOKEN"], include_pages_entry=False)

    expected = {
        "NATIVE_PUBLIC_ARTICLE_PATHS": [
            *initial["NATIVE_PUBLIC_ARTICLE_PATHS"], "/ko/articles/astrology/compat-new-ko",
        ],
        "DAILY_PUBLIC_ARTICLE_PATHS": [
            *initial["DAILY_PUBLIC_ARTICLE_PATHS"], "/articles/astrology/compat-new-zh",
        ],
    }
    for token in (CREATE_TOKEN, REWRITE_TOKEN):
        assert advance_publication(tmp_path, token) == fixture
        assert read_release_fixture(fixture) == {**expected, "ARTICLE_CACHE_TOKEN": token}
        assert_release_queries(web, token)


def translated_route(site, locale):
    for page in sorted((site / "seo" / locale / "articles").glob("*/*/index.html")):
        if '"sourceKind":"translation"' in page.read_text():
            return "/" + page.parent.relative_to(site / "seo").as_posix()
    pytest.fail(f"Pages 缺少 {locale} 翻譯單篇")


@pytest.fixture(scope="module", params=[CREATE_TOKEN, REWRITE_TOKEN], ids=["new", "rewrite"])
def published_pages(request, tmp_path_factory):
    location = os.environ.get("PANTHEON_PAGES_SITE")
    if not location:
        pytest.skip("需指定實際 Pages 產物")
    site = Path(location)
    root = tmp_path_factory.mktemp("publication")
    web, _ = copy_publication_inputs(root, site)
    articles = {
        "zh-Hant": KO_ROUTE.removeprefix("/ko"),
        "en": translated_route(site, "en"),
        "ja": translated_route(site, "ja"),
        "ko": KO_ROUTE,
        "ko-native": NATIVE_KO,
    }
    for route in [*articles.values(), "/articles/astro", "/topics/astrology"]:
        page = Path("seo") / route.lstrip("/") / "index.html"
        (web / page).parent.mkdir(parents=True)
        shutil.copyfile(site / page, web / page)

    advance_publication(root, CREATE_TOKEN)
    if request.param == REWRITE_TOKEN:
        advance_publication(root, REWRITE_TOKEN)
    assert_release_queries(web, request.param)
    assert shared_module_refs(web) == shared_module_refs(site)
    return web, articles


@pytest.mark.parametrize("locale", ["zh-Hant", "en", "ja", "ko", "ko-native"])
def test_pages_hydrates_each_language_after_publication(published_pages, locale):
    web, articles = published_pages
    route = articles[locale]
    markup = read_route(web, route)
    sources = re.findall(r'<script type="module" src="([^"]+)" data-pages-prerender>', markup)
    assert len(sources) == 1
    entry = urlsplit(sources[0])
    assert entry.path == "/static/article-hydration-entry-v1.js"
    assert entry.query.startswith("v=") and len(entry.query) > 2

    envelope = json.loads(script_json(markup, "article-hydration"))
    assert envelope["path"] == route
    assert envelope["content"]["locale"] == ("ko" if locale == "ko-native" else locale)
    if locale in {"en", "ja", "ko", "ko-native"}:
        assert envelope["version"] == 2
        assert envelope["sourceKind"] == ("native" if locale == "ko-native" else "translation")
    assert_node_entry(web, route)


@pytest.mark.parametrize("mutation", ["missing", "invalidJson", "version", "canonicalPath", "sourceKind", "body"])
def test_pages_v2_fails_closed_after_publication(published_pages, mutation):
    web, _ = published_pages
    assert_node_entry(web, KO_ROUTE, mutation)


def test_pages_refuses_cached_v1_loader_after_publication(published_pages, tmp_path):
    web, _ = published_pages
    loader = tmp_path / "static/article-content-loader.js"
    loader.parent.mkdir()
    # 使用合併前 main 的真實 v1 loader，讓 Node 在模組連結時驗證版本守衛。
    loader.write_bytes(subprocess.check_output(
        ["git", "show", f"{PRE_V2_MAIN}:app/web/static/article-content-loader.js"], cwd=ROOT,
    ))
    assert_node_entry(web, KO_ROUTE, "oldLoader", tmp_path)


def test_korean_native_retains_published_body_and_breadcrumb(published_pages):
    web, _ = published_pages
    markup = read_route(web, NATIVE_KO)
    payload = json.loads(script_json(markup, "article-hydration"))["content"]
    schema = json.loads(script_json(markup, "article-jsonld"))
    batch = (WEB / NATIVE_BATCH).read_text()
    records = json.loads(batch.split(" = ", 1)[1].strip().removesuffix(";"))
    native = next(record for record in records if record["canonicalPath"] == NATIVE_KO)
    assert payload["sourcePath"] == payload["localeSourcePath"] == NATIVE_KO
    assert payload["canonicalUrl"] == schema["url"] == ORIGIN + NATIVE_KO
    assert schema["inLanguage"] == "ko"
    assert payload["title"] == schema["headline"] == native["title"]
    assert payload["bodySections"] == native["bodySections"]
    assert f'<link rel="canonical" href="{ORIGIN}{NATIVE_KO}"' in markup

    nav = re.search(r'<nav[^>]* data-breadcrumb>(.*?)</nav>', markup, re.S).group(1)
    anchors = re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', nav)
    title = re.search(r'data-title-crumb>([^<]+)</span>', nav).group(1)
    crumbs = json.loads(script_json(markup, "breadcrumb-jsonld"))["itemListElement"]
    assert [urlsplit(href).path for href, _ in anchors] == ["/ko/articles", "/ko/articles", "/ko/articles/astro"]
    assert [(unescape(label), ORIGIN + href if href.startswith("/") else href) for href, label in anchors] + [
        (unescape(title), ORIGIN + NATIVE_KO),
    ] == [(entry["name"], entry["item"]) for entry in crumbs]
    assert_node_entry(web, NATIVE_KO, origin="http://localhost:8080")


@pytest.mark.parametrize("route", ["/articles/astro", "/topics/astrology"], ids=["category", "topic"])
def test_chinese_collections_remain_ssr_after_publication(published_pages, route):
    web, _ = published_pages
    markup = read_route(web, route)
    assert json.loads(script_json(markup, "article-jsonld"))["@type"] == "CollectionPage"
    assert 'id="article-hydration"' not in markup
    assert_collection_current_breadcrumb(markup)
    slot = "data-article-body" if route.startswith("/topics/") else "data-hub-visible-links"
    cards = re.search(rf'<section[^>]+{slot}>(.*?)</section>', markup, re.S)
    assert cards and re.search(r'<a href="/articles/[^"]+">', cards[1])
    assert_node_entry(web, route)
