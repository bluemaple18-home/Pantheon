"""已發布多語文章的初始 HTML、Pages 接線與讀者相容契約。"""
import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from main import app
from scripts import prerender_article_shells as prerenderer


class ArticleMarkup(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.canonicals = []
        self.alternates = {}
        self.paragraphs = []
        self.body = False
        self.in_paragraph = False
        self.paragraph = ""
        self.lang = None
        self.heading_tag = None
        self.title = ""
        self.h1 = ""
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"title", "h1"}:
            self.heading_tag = tag
        if tag == "html":
            self.lang = attrs.get("lang")
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonicals.append(attrs.get("href"))
        if tag == "link" and attrs.get("rel") == "alternate":
            key = attrs["hreflang"]
            assert key not in self.alternates, "hreflang 不應重複"
            self.alternates[key] = attrs["href"]
        if tag == "section" and "data-article-body" in attrs:
            self.body = True
        if tag == "p" and self.body:
            self.in_paragraph = True
            self.paragraph = ""

    def handle_endtag(self, tag):
        if tag == self.heading_tag:
            self.heading_tag = None
        if tag == "p" and self.in_paragraph:
            self.paragraphs.append(self.paragraph)
            self.in_paragraph = False
        if tag == "section" and self.body:
            self.body = False

    def handle_data(self, data):
        if self.heading_tag == "title":
            self.title += data
        if self.heading_tag == "h1":
            self.h1 += data
        if self.in_paragraph:
            self.paragraph += data


def assert_locale_markup(article, markup):
    parsed = ArticleMarkup(markup)
    assert parsed.canonicals == [article["canonical"]]
    assert parsed.lang == article["htmlLang"]
    assert parsed.title == article["pageTitle"]
    assert parsed.h1 == article["title"]
    assert "<title>最新文章 | Pantheon</title>" not in markup
    assert parsed.paragraphs == [text for section in article["bodySections"] for text in section["paragraphs"]]
    structured = json.loads(re.search(r'id="article-jsonld">(.*?)</script>', markup, re.S).group(1))
    assert structured["@type"] == "Article"
    assert structured["headline"] == article["title"]
    assert structured["inLanguage"] == article["inLanguage"]
    assert structured["url"] == structured["mainEntityOfPage"] == article["canonical"]
    assert structured["articleBody"] == "\n".join(parsed.paragraphs)
    expected = {link["hreflang"]: "https://www.mysticpantheon.com" + link["href"] for link in article["languageLinks"]}
    expected["x-default"] = "https://www.mysticpantheon.com" + article["sourcePath"]
    assert parsed.alternates == expected
    assert 'id="article-hydration"' not in markup, "中文輕量payload仍限中文，語系沿用已驗JS讀者"
    assert 'src="/static/article.js?v=' in markup
    assert 'src="/static/article-hydration-entry-v1.js"' not in markup


@pytest.mark.parametrize("locale", ["en", "ja", "ko"])
def test_published_locale_has_initial_article_html(locale):
    route = f"/{locale}/articles/astrology/astrology-0307"
    assert route in prerenderer.PRERENDER_ROUTES, "已發布語系仍只有通用JS shell"
    article = next(item for item in prerenderer.PRERENDER_LOCALE_ARTICLES if item["route"] == route)
    target = Path("app/web") / prerenderer.PRERENDER_ROUTES[route]
    markup = target.read_text(encoding="utf-8")
    assert_locale_markup(article, markup)
    response = TestClient(app).get(route)
    assert response.status_code == 200
    assert response.text == markup


def test_all_published_locale_artifacts_match_authoritative_reader_content():
    articles = prerenderer.PRERENDER_LOCALE_ARTICLES
    assert articles
    assert len({article["route"] for article in articles}) == len(articles)
    for article in articles:
        markup = (Path("app/web") / article["target"]).read_text(encoding="utf-8")
        assert_locale_markup(article, markup)


def test_locale_pages_rewrites_and_sitemap_survive_native_regeneration(tmp_path, monkeypatch):
    redirects = tmp_path / "_redirects"
    sitemap = tmp_path / "sitemap.xml"
    redirects.write_text(Path("app/web/_redirects").read_text(), encoding="utf-8")
    monkeypatch.setattr(prerenderer, "REDIRECTS_PATH", redirects)
    monkeypatch.setattr(prerenderer, "SITEMAP_PATH", sitemap)
    prerenderer.update_redirects()
    first = redirects.read_text()
    prerenderer.update_redirects()
    assert redirects.read_text() == first
    for locale, rule in zip(("en", "ja", "ko"), prerenderer.LOCALE_PRERENDER_REWRITES):
        assert first.count(rule) == 1
        assert f"/{locale}/articles/* /article 200" not in first
    prerenderer.update_sitemap()
    content = sitemap.read_text()
    for article in prerenderer.PRERENDER_LOCALE_ARTICLES:
        assert content.count(f"<loc>{article['canonical']}</loc>") == 1


@pytest.mark.parametrize("locale", ["en", "ja", "ko", "fr"])
def test_unpublished_locale_route_is_not_faked_as_an_article(locale):
    response = TestClient(app).get(f"/{locale}/articles/astrology/not-a-published-article")
    assert response.status_code == 404


def test_localized_raw_html_uses_only_known_publication_dates():
    originals = {record["id"]: record for record in prerenderer.registry_articles()}
    missing = 0
    for article in prerenderer.PRERENDER_LOCALE_ARTICLES:
        source = originals[article["sourceArticleId"]]
        markup = (Path("app/web") / article["target"]).read_text(encoding="utf-8")
        structured = json.loads(re.search(r'id="article-jsonld">(.*?)</script>', markup, re.S).group(1))
        for source_key, structured_key, meta_key in (
            ("published", "datePublished", "article:published_time"),
            ("updated", "dateModified", "article:modified_time"),
        ):
            if source[source_key]:
                assert structured[structured_key] == source[source_key]
            else:
                missing += 1
                assert structured_key not in structured, article["route"]
                assert f'property="{meta_key}"' not in markup, article["route"]
    assert missing, "本案例必須包含真正缺少原始日期的已發布翻譯"


def test_localized_sitemap_uses_only_known_updated_dates():
    import xml.etree.ElementTree as ET

    originals = {record["id"]: record for record in prerenderer.registry_articles()}
    namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    urls = {element.findtext("s:loc", namespaces=namespace): element
            for element in ET.parse("app/web/sitemap.xml").getroot()}
    for article in prerenderer.PRERENDER_LOCALE_ARTICLES:
        actual = urls[article["canonical"]].findtext("s:lastmod", namespaces=namespace)
        expected = originals[article["sourceArticleId"]]["updated"] or None
        assert actual == expected, article["route"]


def test_chinese_article_has_reciprocal_published_language_links():
    sources = {}
    for article in prerenderer.PRERENDER_LOCALE_ARTICLES:
        sources.setdefault(article["sourcePath"], article["languageLinks"])
    assert sources
    for source_path, links in sources.items():
        target = Path("app/web") / prerenderer.target_for_route(source_path)
        parsed = ArticleMarkup(target.read_text(encoding="utf-8"))
        expected = {link["hreflang"]: "https://www.mysticpantheon.com" + link["href"]
                    for link in links}
        expected["x-default"] = "https://www.mysticpantheon.com" + source_path
        assert parsed.alternates == expected, source_path
