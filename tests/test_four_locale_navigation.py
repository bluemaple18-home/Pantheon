"""各語系集合、真翻譯切換與同語系導覽的公開行為契約。"""
import json
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from scripts import agy_seo_copy_pipeline as pipeline
from scripts.pantheon_locales import NATIVE_LOCALES, SITE_LOCALE_CODES
from test_locale_loading_breadcrumbs import pages_site, read_route, script_json, visible_collection_breadcrumbs


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://www.mysticpantheon.com"
LOCALES = SITE_LOCALE_CODES
NATIVE_PATTERN = "|".join(NATIVE_LOCALES)
PRODUCTS = ("", "/fortune", "/personality", "/tarot", "/astro")


@pytest.fixture(scope="module")
def views():
    script = """
import {createArticleContentBatch} from './app/web/static/article-meta.js';
import {listArticleRecords, getArticlePath} from './app/web/static/article-registry.js';
import {listArticleLocaleRecords, getArticleLocaleRecord} from './app/web/static/article-locales.js';
import {SITE_LOCALES} from './app/web/static/site-locales.js';
const build = createArticleContentBatch();
const locales = Object.keys(SITE_LOCALES);
const collections = locales.flatMap(locale => ['', '/fortune', '/personality', '/tarot', '/astro']
  .map(category => build((locale === 'zh-Hant' ? '' : '/' + locale) + '/articles' + category, 'https://www.mysticpantheon.com')));
const articles = ['en', 'ja', 'ko'].map(locale => build('/' + locale + '/articles/astrology/astrology-0248', 'https://www.mysticpantheon.com'));
const native = listArticleLocaleRecords().filter(record => record.origin === 'native')
  .map(record => build(record.canonicalPath, 'https://www.mysticpantheon.com'));
const missing = locales.slice(1).map(locale => {
  const article = listArticleRecords().find(article => !getArticleLocaleRecord(article.id, locale));
  return {locale, source: getArticlePath(article), result: build('/'+locale+getArticlePath(article), 'https://www.mysticpantheon.com')};
});
const published = [...listArticleRecords().map(getArticlePath), ...listArticleLocaleRecords().map(record => record.canonicalPath)];
console.log(JSON.stringify({collections, articles, native, missing, published}));
"""
    return json.loads(pipeline._run_registry_node_script(ROOT, script).stdout)


def test_every_locale_collections_have_real_content_and_own_locale(views):
    assert len(views["collections"]) == 5 * len(LOCALES)
    for content in views["collections"]:
        assert content["contentType"] == "CollectionPage"
        assert "redirectTo" not in content
        locale = content["locale"]
        prefix = "" if locale == "zh-Hant" else f"/{locale}"
        assert content["canonicalUrl"] == ORIGIN + content["canonicalPath"]
        links = [link for section in content["bodySections"] for link in section.get("links", [])]
        links += (content.get("hubVisibleLinks") or {}).get("links", [])
        # 剛開站的語言允許還沒有文章的分類暫時沒有連結；有文章的分類一定要列出來。
        if any(path.startswith(content["canonicalPath"] + "/") for path in views["published"] if path):
            assert links, content["canonicalPath"]
        for link in links:
            assert link["href"].startswith(prefix + "/articles/"), link
            if locale == "zh-Hant":
                assert not re.match(rf"^/({NATIVE_PATTERN})/", link["href"])
        assert {link["locale"] for link in content["languageLinks"]} == set(LOCALES)


def test_translated_and_native_article_navigation_stays_in_locale(views):
    for content in views["articles"] + views["native"]:
        prefix = "/" + content["locale"]
        assert content["productHref"].startswith(prefix + "/articles/")
        assert content["articlesHubPath"] == prefix + "/articles"
        assert content["relatedLinks"], content["canonicalPath"]
        for link in content["navigationLinks"] + content["relatedLinks"] + content["displayTagLinks"]:
            if link["href"]:
                assert link["href"].startswith(prefix + "/"), link
        assert content["cta"] is None


def test_missing_translation_stays_in_requested_language(views):
    for case in views["missing"]:
        assert case["result"]["redirectTo"].startswith("/" + case["locale"] + "/articles")
        assert "bodySections" not in case["result"]


def test_translation_switch_preserves_article_and_native_has_no_fake_source(views):
    for content in views["articles"]:
        for link in content["languageLinks"]:
            prefix = "" if link["locale"] == "zh-Hant" else "/" + link["locale"]
            assert link["href"] == prefix + content["sourcePath"]
    assert views["native"]
    for content in views["native"]:
        assert content["languageLinks"] == []


class ContentLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.links = []

    def handle_starttag(self, tag, pairs):
        attrs = dict(pairs)
        if tag == "a" and not any("data-language-switcher" in item for _, item in self.stack):
            self.links.append(attrs.get("href", ""))
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                self.stack = self.stack[:index]
                return


@pytest.mark.parametrize("locale", NATIVE_LOCALES)
@pytest.mark.parametrize("category", PRODUCTS)
def test_pages_collections_are_indexable_ssr_with_every_language_control(pages_site, locale, category):
    path = f"/{locale}/articles{category}"
    markup = read_route(pages_site, path)
    assert f'<html lang="{locale}">' in markup
    assert f'<link rel="canonical" href="{ORIGIN}{path}"' in markup
    # 還沒有任何文章的分類頁先不給搜尋引擎收錄，有文章後自動解除。
    filled = not category or 'class="home-article-card"' in markup
    assert ("noindex" in markup) is not filled
    assert 'http-equiv="refresh"' not in markup
    assert 'data-language-switcher' in markup
    assert set(re.findall(r'data-locale="([^"]+)"', markup)) == set(LOCALES)
    targets = {candidate: href for href, candidate in re.findall(r'<a\b[^>]*href="([^"]+)"[^>]*data-locale="([^"]+)"', markup)}
    source_path = path[len(locale) + 1:]
    for candidate in LOCALES:
        if candidate != locale:
            prefix = "" if candidate == "zh-Hant" else "/" + candidate
            assert targets[candidate] == prefix + source_path

    assert 'article-hydration-entry-v1.js' not in markup
    assert re.search(r'<section[^>]*data-article-body>.*?<a href=', markup, re.S)
    schema = json.loads(script_json(markup, "article-jsonld"))
    assert schema["@type"] == "CollectionPage"
    assert schema.get("inLanguage") == locale
    assert schema["url"] == ORIGIN + path
    documents = [json.loads(body) for body in re.findall(
        r'<script type="application/ld\+json"[^>]*>(.*?)</script>', markup, re.S)]
    assert [d for d in documents if d.get("@type") == "CollectionPage"] == [schema]
    assert not any(d.get("@type") == "FAQPage" for d in documents)
    crumbs = json.loads(script_json(markup, "breadcrumb-jsonld"))
    assert [d for d in documents if d.get("@type") == "BreadcrumbList"] == [crumbs]
    visible = visible_collection_breadcrumbs(markup)
    assert visible[-1] == (schema["name"], path)
    assert [url for _, url in visible] == [f"/{locale}/articles"] * 2 + ([path] if category else [])
    assert crumbs["itemListElement"] == [
        {"@type": "ListItem", "position": pos, "name": name, "item": ORIGIN + href}
        for pos, (name, href) in enumerate(visible, 1)
    ]


def test_all_foreign_pages_have_no_source_language_content_links(pages_site):
    count = 0
    failures = []
    for locale in NATIVE_LOCALES:
        for page in (pages_site / "seo" / locale).rglob("index.html"):
            markup = page.read_text()
            parser = ContentLinks()
            parser.feed(markup)
            for href in parser.links:
                parts = urlsplit(href)
                if parts.netloc and parts.netloc != "www.mysticpantheon.com":
                    continue
                path = parts.path
                if re.match(rf"^/(?:(?:{NATIVE_PATTERN})/)?(?:articles|topics)(?:/|$)", path):
                    if not path.startswith(f"/{locale}/"):
                        failures.append((str(page.relative_to(pages_site)), href))
                    elif not (pages_site / "seo" / path.strip("/") / "index.html").is_file():
                        failures.append((str(page.relative_to(pages_site)), "missing target: " + href))
            count += 1
    assert count > 15
    assert not failures, failures[:20]


def test_root_language_switch_keeps_the_chinese_destination():
    from main import render_locale_chrome
    html = '<div class="article-language-switcher" data-language-switcher></div><a href="/articles">Pantheon</a>'
    content = {"locale": "ko", "canonicalUrl": ORIGIN + "/ko/articles", "articlesHubPath": "/ko/articles",
               "uiMessages": {}, "languageLinks": [{"locale": "zh-Hant", "href": "/articles", "label": "繁體中文"}]}
    rendered = render_locale_chrome(html, content)
    assert re.search(r'<a href="/articles"[^>]*data-locale="zh-Hant"', rendered)
    assert '<a href="/ko/articles">Pantheon</a>' in rendered


def test_untranslated_footer_does_not_silently_switch_language():
    from main import render_locale_chrome
    markup = '<a href="/articles#about-pantheon">關於</a><a href="/articles#editorial-policy">編輯政策</a>'
    content = {"locale": "en", "canonicalUrl": ORIGIN + "/en/articles", "articlesHubPath": "/en/articles",
               "uiMessages": {"about": "About", "editorialPolicy": "Editorial policy"}, "languageLinks": []}
    rendered = render_locale_chrome(markup, content)
    assert '<a ' not in rendered
    assert rendered.count('aria-disabled="true"') == 2
    assert 'About</span>' in rendered and 'Editorial policy</span>' in rendered


def test_chinese_topic_switch_preserves_existing_content_and_real_targets():
    script = """
import {createArticleContentBatch} from './app/web/static/article-meta.js';
import {SITE_LOCALES} from './app/web/static/site-locales.js';
const build = createArticleContentBatch();
console.log(JSON.stringify(Object.keys(SITE_LOCALES).map(locale => build((locale === 'zh-Hant' ? '' : '/'+locale)+'/topics/astrology', 'https://www.mysticpantheon.com'))));
"""
    topics = json.loads(pipeline._run_registry_node_script(ROOT, script).stdout)
    assert topics[0]['hubVisibleLinks']['type'] == 'topic'
    assert len(topics[0]['bodySections'][0]['links']) == 24
    for content in topics:
        assert content['sourcePath'] == '/topics/astrology'
        # 該語言還沒有這個主題的文章時，不列出空的主題頁。
        assert {link['locale'] for link in content['languageLinks']} == {'zh-Hant', *(
            page['locale'] for page in topics if page['bodySections'][0].get('links'))}
        for link in content['languageLinks']:
            prefix = '' if link['locale'] == 'zh-Hant' else '/' + link['locale']
            assert link['href'] == prefix + '/topics/astrology'
    assert '占星術' in topics[2]['title'] and '점성술' in topics[3]['title']
