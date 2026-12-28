"""沿已驗SEO契約比較固定內容的Cloudflare建置原件；不是正式站點驗收。"""
import json
import re
from html.parser import HTMLParser
from pathlib import Path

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
        self.og_locale = None
        self.heading_tag = None
        self.title = ""
        self.h1 = ""
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"title", "h1"}:
            self.heading_tag = tag
        if tag == "meta" and attrs.get("property") == "og:locale":
            self.og_locale = attrs.get("content")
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
    assert parsed.og_locale == article["ogLocale"]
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
    payload = json.loads(re.search(r'id="article-hydration">(.*?)</script>', markup, re.S).group(1))
    assert payload["version"] == 2
    assert payload["path"] == article["path"]
    assert payload["sourceKind"] == "translation"
    content = payload["content"]
    for field in ("locale", "canonicalPath", "sourcePath", "localeSourcePath", "localeSourceSha256",
                  "bodySections", "faq", "navigationLinks", "languageLinks", "published", "updated"):
        assert content[field] == article[field], (article["path"], field)
    # 延伸閱讀由建站後處理重排：只能指向同語言、確實存在的其他文章，且畫面與資料一致。
    related = [link["href"] for link in content["relatedLinks"]]
    assert related and len(related) == len(set(related)) and article["path"] not in related
    prefix = "/" + article["path"].split("/")[1] + "/articles/"
    assert all(href.startswith(prefix) and (SITE / "seo" / href.strip("/") / "index.html").is_file() for href in related)
    section = re.search(r"data-article-related>(.*?)</section>", markup, re.S).group(1)
    assert re.findall(r'href="([^"]+)"', section) == related
    assert re.findall(r'<script type="module" src="([^"]+)" data-pages-prerender>', markup) == [
        "/static/article-hydration-entry-v1.js?v=four-locale-navigation-20261217-1",
    ]



import os
import subprocess
import xml.etree.ElementTree as ET
import pytest

ROOT = Path(__file__).resolve().parents[1]
if not os.environ.get("PANTHEON_PAGES_SITE"):
    pytest.skip("產物驗收須明示 PANTHEON_PAGES_SITE；不以略過當作產物通過", allow_module_level=True)
SITE = Path(os.environ["PANTHEON_PAGES_SITE"])
BASE = ROOT / "app/web"
reader = subprocess.run(
    ["node", "--input-type=module", "-"], cwd=ROOT, check=True,
    input=(ROOT / "tests/pages_reader_expectations.mjs").read_text(),
    capture_output=True, text=True, timeout=60,
)
EXPECTED = {"locales": json.loads(reader.stdout)}
for article in EXPECTED["locales"]:
    article["canonical"] = article["canonicalUrl"]


def test_all_published_locales_have_initial_html():
    assert EXPECTED["locales"]
    assert {a["locale"] for a in EXPECTED["locales"]} == {"en", "ja", "ko"}
    for article in EXPECTED["locales"]:
        path = SITE / "seo" / article["path"].strip("/") / "index.html"
        assert path.is_file(), f"缺語系原始HTML：{article['path']}"
        markup = path.read_text()
        assert_locale_markup(article, markup)
        structured = json.loads(re.search(r'id="article-jsonld">(.*?)</script>', markup, re.S).group(1))
        for source_field, json_field in [("published", "datePublished"), ("updated", "dateModified")]:
            assert structured.get(json_field) == (article[source_field] or None)
        if not article["published"]:
            assert 'property="article:published_time"' not in markup
        if not article["updated"]:
            assert 'property="article:modified_time"' not in markup


def test_chinese_reader_body_and_identity_unchanged():
    paths = sorted((BASE / "seo/articles").glob("*/*/index.html"))
    assert paths
    for original in paths:
        path = SITE / original.relative_to(BASE)
        assert path.is_file()
        before, after = ArticleMarkup(original.read_text()), ArticleMarkup(path.read_text())
        assert (after.lang, after.title, after.h1, after.canonicals, after.paragraphs) == (before.lang, before.title, before.h1, before.canonicals, before.paragraphs), str(path)


def test_publisher_runtime_and_main_source_unchanged():
    from scripts import agy_content_publisher as publisher
    for filename in [*publisher.TRANSACTION_RUNTIME_PATHS, "main.py"]:
        committed = subprocess.check_output(["git", "show", f"HEAD:{filename}"], cwd=ROOT)
        assert (ROOT / filename).read_bytes() == committed, filename


def test_output_contains_only_public_website():
    assert (SITE / "index.html").is_file()
    for name in [".git", ".work", ".env", "scripts", "config", "main.py", "uv.lock", "source.tar"]:
        assert not (SITE / name).exists(), name
    redirects = (SITE / "_redirects").read_text()
    for locale in ["en", "ja", "ko"]:
        assert f"/{locale}/articles/* /seo/{locale}/articles/:splat/ 200" in redirects


def test_locale_sitemap_and_chinese_alternates():
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    tree = ET.parse(SITE / "sitemap.xml")
    entries = {entry.findtext("s:loc", namespaces=ns): entry
               for entry in tree.findall("s:url", ns)}
    assert len(entries) == len(tree.findall("s:url", ns)), "sitemap URL 不重複"
    for article in EXPECTED["locales"]:
        entry = entries[article["canonical"]]
        assert entry.findtext("s:lastmod", namespaces=ns) == (article["updated"] or None)
        chinese = SITE / "seo" / article["sourcePath"].strip("/") / "index.html"
        links = {link["hreflang"]: "https://www.mysticpantheon.com" + link["href"]
                 for link in article["languageLinks"]}
        links["x-default"] = "https://www.mysticpantheon.com" + article["sourcePath"]
        assert ArticleMarkup(chinese.read_text()).alternates == links



def test_llms_txt_has_structured_links():
    """重要頁需為 H2 下的具名連結，避免裸網址被官方 parser 忽略。"""
    text = (SITE / "llms.txt").read_text()
    assert re.search(r"(?m)^# Pantheon$", text)
    assert re.search(r"(?m)^> \S", text), "缺網站摘要"
    sections = re.split(r"(?m)^## .+$", text)
    links = re.findall(r"(?m)^- \[([^\]]+)\]\((https://[^)]+)\)", "\n".join(sections[1:]))
    assert len(links) >= 7
    urls = [url for _, url in links]
    assert len(set(urls)) == len(urls), "重要頁不重複"
    assert "https://www.mysticpantheon.com/topics/life-direction" in urls
    assert "https://www.mysticpantheon.com/articles/life-direction" not in urls
    for guidance in ["Content scope:", "Citation guidance:", "Cite the canonical article URL."]:
        assert guidance in sections[0], "內容範圍與引用規則保留於頂部資訊"


def test_missing_agent_resources_use_scoped_404():
    """只限 well-known 的缺席資源；不能將不存在的能力宣告成成功。"""
    markup = (SITE / ".well-known/404.html").read_text()
    assert 'lang="zh-Hant"' in markup
    assert '<meta name="robots" content="noindex,follow"' in markup
    assert "找不到這個資源" in markup
    assert 'href="/articles"' in markup
    assert not re.search(r"(?is)<script\b|http-equiv\s*=|window\.location|location\.(?:href|replace|assign)", markup)
    for name in ["ard.json", "ai-catalog.json"]:
        assert not (SITE / ".well-known" / name).exists(), "未提供的 manifest 不建立空殼"


def test_native_published_body_survives_pages_projection():
    """原生文章已有獨立路由；Pages譯文投影不得遺失或改寫其公開正文。"""
    native = subprocess.run(
        ["node", "--input-type=module", "-"], cwd=ROOT, check=True,
        input=("import {listArticleLocaleRecords} from './app/web/static/article-locales.js';"
               "console.log(JSON.stringify(listArticleLocaleRecords().filter(r=>r.origin==='native')"
               ".map(r=>({path:r.canonicalPath,locale:r.locale}))));"),
        capture_output=True, text=True, timeout=60,
    )
    records = json.loads(native.stdout)
    assert records, "本輪已發布原生文章不可缺席"
    for record in records:
        relative = Path("seo") / record["path"].strip("/") / "index.html"
        before = ArticleMarkup((BASE / relative).read_text())
        after = ArticleMarkup((SITE / relative).read_text())
        assert before.paragraphs and after.paragraphs == before.paragraphs
        assert (after.lang, after.title, after.h1, after.canonicals) == (
            record["locale"], before.title, before.h1, before.canonicals,
        )
        assert after.canonicals == ["https://www.mysticpantheon.com" + record["path"]]


def _pages_target(path):
    """依 _redirects 先後順序推算網址會落到哪個檔案；找不到檔案回傳 None。"""
    def existing(target):
        base = SITE / target.lstrip("/")
        candidates = [base, base / "index.html"]
        if not target.endswith("/"):
            candidates.append(base.with_name(base.name + ".html"))
        return next((file for file in candidates if file.is_file()), None)

    for line in (SITE / "_redirects").read_text().splitlines():
        parts = line.split()
        if len(parts) != 3 or line.startswith("#"):
            continue
        source, target, status = parts
        if source == path:
            return (int(status), target) if status != "200" else existing(target)
        if source.endswith("/*") and path.startswith(source[:-1]):
            return existing(target.replace(":splat", path[len(source) - 1:]))
    return existing(path)


def test_unknown_urls_use_real_404_without_hiding_public_pages():
    """有 404.html 時 Pages 不再以首頁冒充；正式網址必須全部有實體頁面。"""
    markup = (SITE / "404.html").read_text()
    assert '<meta name="robots" content="noindex,follow"' in markup
    assert not re.search(r"(?is)<script\b|http-equiv\s*=|rel=\"canonical\"", markup)
    for hub in ["/articles", "/en/articles", "/ja/articles", "/ko/articles"]:
        assert f'href="{hub}"' in markup
        assert isinstance(_pages_target(hub), Path)
    for path in ["/nope", "/articles/tarot/nope", "/en/articles/tarot/nope", "/static/nope.js"]:
        assert _pages_target(path) is None, path

    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    origin = "https://www.mysticpantheon.com"
    locations = [node.text for node in ET.parse(SITE / "sitemap.xml").findall("s:url/s:loc", ns)]
    missing = [url for url in locations if not isinstance(_pages_target(url.removeprefix(origin)), Path)]
    assert locations and missing == []


def test_home_and_bare_entry_urls_redirect_permanently_to_hubs():
    assert _pages_target("/") == (301, "/articles")
    for path in ["/articles/", "/topics", "/topics/"]:
        assert _pages_target(path) == (301, "/articles"), path
    for locale in ["en", "ja", "ko"]:
        for path in [f"/{locale}", f"/{locale}/"]:
            assert _pages_target(path) == (301, f"/{locale}/articles"), path


def redirect_rules():
    rows = [line.split() for line in (SITE / "_redirects").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")]
    return [(source, target, status) for source, target, status in rows]


def served(path, rules):
    """依 _redirects 順序推算網址最後有沒有實體檔；轉址只跟一次。"""
    for source, target, status in rules:
        if source == path or (source.endswith("*") and path.startswith(source[:-1])):
            target = target.replace(":splat", path[len(source) - 1:]) if source.endswith("*") else target
            if status.startswith("3"):
                return served(target, [rule for rule in rules if rule[0] != source])
            path = target
            break
    file = SITE / path.strip("/")
    for candidate in (file, file / "index.html", file.with_name(file.name + ".html")):
        if candidate.is_file():
            return candidate
    return None


def test_all_internal_links_and_anchors_exist():
    """全站站內連結與頁內錨點都要有實體；新文章、新主題一併納入，不列名單。"""
    rules, targets, anchors, missing = redirect_rules(), {}, {}, []
    for page in SITE.rglob("*.html"):
        for href in set(re.findall(r'<a\b[^>]*\bhref="(/[^"/][^"]*|/)"', page.read_text(encoding="utf-8"))):
            path, _, anchor = href.split("?")[0].partition("#")
            if path not in targets:
                targets[path] = served(path, rules)
            file = targets[path]
            if file is None:
                missing.append((href, str(page.relative_to(SITE))))
            elif anchor:
                if file not in anchors:
                    anchors[file] = set(re.findall(r'\bid="([^"]+)"', file.read_text(encoding="utf-8")))
                if anchor not in anchors[file]:
                    missing.append((href, str(page.relative_to(SITE))))
    assert not missing, missing[:20]


def test_every_article_is_linked_and_listed():
    """每篇都要套到站內連結處理，並且至少被一個集結頁列出。"""
    listed = {href for page in SITE.glob("seo/**/topics/**/index.html")
              for href in re.findall(r'<li><a href="([^"]+)"', page.read_text(encoding="utf-8"))}
    unprocessed, unlisted = [], []
    for page in SITE.glob("seo/**/articles/*/*/index.html"):
        markup = page.read_text(encoding="utf-8")
        match = re.search(r'id="article-hydration">(.*?)</script>', markup, re.S)
        if not match:
            continue
        content = json.loads(match.group(1))["content"]
        article_end = markup.split("</article>", 1)[0]
        panel = re.search(r'<section class="article-related[^>]*data-article-related[^>]*>.*?</section>', article_end, re.S)
        assert panel and not article_end[panel.end():].strip() and markup.count(" data-article-related") == 1, page
        if "inlineLinks" not in content:
            unprocessed.append(content["canonicalPath"])
        if content["canonicalPath"] not in listed:
            unlisted.append(content["canonicalPath"])
    assert not unprocessed, unprocessed[:20]
    assert not unlisted, unlisted[:20]


def test_topic_type_previews_link_to_their_full_archives():
    """同頁每個類型僅有一個入口，篇數與預覽均取自其完整總覽。"""
    for parent, example in (("mbti", "enfp"), ("astrology", "gemini"),
                            ("tarot", "tarot-swords-9"), ("fortune", "bazi-qisha")):
        markup = (SITE / "seo/topics" / parent / "index.html").read_text()
        blocks = re.findall(r'<details class="article-topic-group archive-preview".*?</details>', markup, re.S)
        destinations = set()
        for block in blocks:
            href = re.search(r'class="archive-preview-all" href="([^"]+)"', block)[1]
            assert href not in destinations
            assert markup.count(f'href="{href}"') == 1
            destinations.add(href)
            folder = SITE / "seo" / href.strip("/")
            members = {url for file in [folder / "index.html", *folder.glob("page/*/index.html")]
                       for url in re.findall(r'<li><a href="([^"]+)"', file.read_text())}
            preview = re.findall(r'<li><a href="([^"]+)"', block)
            assert len(preview) == len(set(preview)) == min(3, len(members))
            assert members.issuperset(preview)
            assert f"<span>{len(members)} 篇</span>" in block
        assert f"/topics/{example}" in destinations


def test_product_identity_is_separate_from_articles_and_directory():
    """共用問題及推薦區不得反覆佔據產品頁；引路人只屬於產品標題。"""
    for page in SITE.glob("seo/**/articles/*/index.html"):
        if page.parent.name not in {"personality", "astro", "tarot", "fortune"}:
            continue
        markup = page.read_text()
        portrait = f"/static/product-guides/{page.parent.name}.jpg"
        masthead = re.search(r'<header class="product-masthead".*?</header>', markup, re.S)
        assert masthead and f'src="{portrait}"' in masthead[0] and '<h1 id="product-name">' in masthead[0], page
        assert markup.count('<h1') == markup.count(f'src="{portrait}"') == 1
        assert (SITE / portrait.lstrip("/")).is_file()
        assert f'property="og:image" content="https://www.mysticpantheon.com{portrait}"' in markup
        assert 'data-article-faq' not in markup and 'id="faq-jsonld"' not in markup
        assert 'class="content-hub-grid"' not in markup and 'id="product-rail-title"' not in markup
        assert 'class="product-introduction"' in masthead[0] and 'id="content-home-title"' not in markup
        assert masthead.end() < markup.index('id="latest-articles-title"')
        latest = re.findall(r'<a class="home-article-card" href="([^"]+)"', markup)
        assert len(latest) == len(set(latest)), page
        if 'id="topic-directory"' in markup:
            rail = re.search(r'<aside class="product-reading-rail".*?</aside>', markup, re.S)
            assert rail and '<details class="product-index-disclosure">' in rail[0], page
            assert 'id="topic-directory"' in rail[0] and not re.search(r'href="(?:/[^/"]+)?/articles/', rail[0])


def test_product_pagination_lists_every_article_once():
    """以公開文章的 canonical 清單核對所有產品的雙向分頁。"""
    expected = {}
    for article in SITE.glob("seo/**/articles/*/*/index.html"):
        hydrated = re.search(r'id="article-hydration">(.*?)</script>', article.read_text(), re.S)
        if hydrated:
            data = json.loads(hydrated[1])["content"]
            expected.setdefault(data["productHref"], set()).add(data["canonicalPath"])
    indexed = {e.text for e in ET.parse(SITE / "sitemap.xml").findall(".//{*}loc")}
    for hub, urls in expected.items():
        seen = []
        for i in range((len(urls) + 11) // 12):
            route = hub if i == 0 else f"{hub}/page/{i + 1}"
            doc = (SITE / "seo" / route.strip("/") / "index.html").read_text()
            rows = re.findall(r'class="home-article-card" href="([^"]+)"', doc)
            seen.extend(rows)
            assert len(rows) == min(12, len(urls) - i * 12)
            canonical = ArticleMarkup(doc).canonicals
            assert canonical == [f"https://www.mysticpantheon.com{route}"] and canonical[0] in indexed
            nav = re.search(r'<nav class="product-pagination"[^>]*>(.*?)</nav>', doc)
            assert bool(nav) == (len(urls) > 12)
            if nav:
                assert ('rel="prev"' in nav[1]) == (i > 0)
                assert ('rel="next"' in nav[1]) == (len(seen) < len(urls))
        assert len(seen) == len(set(seen)) and set(seen) == urls, hub

def test_tag_pagination_and_search_share_every_member():
    """逐一循下一頁核對完整搜尋索引，並檢查各語系網站地圖。"""
    from xml.etree import ElementTree as ET
    maps = {p.stem: {node.text for node in ET.parse(p).findall(".//{*}url/{*}loc")}
            for p in SITE.glob("sitemap-*.xml")}
    verified = set()
    for root in SITE.glob("seo/**/topics/*/index.html"):
        doc = root.read_text()
        catalog = re.search(r'data-catalog="([^"]*)"', doc)
        if not catalog:
            continue
        count = int(re.search(r'data-filter="all".*?<small>([0-9]+)</small>', doc)[1])
        origin = "https://www.mysticpantheon.com"
        base = "/" + root.parent.relative_to(SITE / "seo").as_posix()
        locale = re.search(r'<html lang="([^"]+)"', doc)[1]
        routes, members = [], []
        route = base
        while route:
            assert route not in routes
            routes.append(route)
            doc = (SITE / "seo" / route.strip("/") / "index.html").read_text()
            assert f'rel="canonical" href="{origin}{route}"' in doc
            assert origin + route in maps["sitemap-" + locale]
            assert 'data-family-scene="tag"' in doc
            batch = re.findall(r'<li><a href="([^"]+)"', doc)
            assert len(batch) == min(12, count - len(members))
            members.extend(batch)
            prev = re.search(r'<a rel="prev" href="([^"#]+)#archive-index"', doc)
            assert (prev[1] if prev else None) == (routes[-2] if len(routes) > 1 else None)
            following = re.search(r'<a rel="next" href="([^"#]+)#archive-index"', doc)
            route = following[1] if following else None
        assert len(set(members)) == len(members) == count
        if count > 12:
            groups = json.loads((SITE / catalog[1].strip("/")).read_text())
            assert members == [url for _, _, rows in groups for url in re.findall(r'<li><a href="([^"]+)"', rows)]
            verified.add(base)
    assert "/topics/enfp" in verified


def test_localized_entity_archives_and_introductions():
    """同一實體的不同名稱能從文章連回標籤頁，誤判的一般詞不納入。"""
    cases = [
        ("/articles/fortune/fortune-0009", "ziwei-palace-career"),
        ("/en/articles/fortune/fortune-0011", "ziwei-palace-children"),
        ("/en/articles/fortune/fortune-0071", "ziwei-tianji"),
        ("/ja/articles/tarot/tarot-0078", "tarot-pentacles-10"),
        ("/ja/articles/tarot/tarot-2235", "tarot-cups-2"),
        ("/ko/articles/tarot/tarot-3122", "tarot-major-3"),
        ("/ko/articles/fortune/fortune-0121", "ziwei-qisha"),
    ]
    for article, slug in cases:
        archive = article.partition("/articles/")[0] + "/topics/" + slug
        page = (SITE / "seo" / archive.lstrip("/") / "index.html").read_text()
        assert f'<li><a href="{article}"' in page
        markup = (SITE / "seo" / article.lstrip("/") / "index.html").read_text()
        data = json.loads(re.search(r'id="article-hydration">(.*?)</script>', markup, re.S)[1])
        assert any(tag["href"] == archive for tag in data["content"]["displayTagLinks"])
    star = SITE / "seo/ko/topics/tarot-major-17/index.html"
    if star.exists():
        for suffix in ("0001", "1954", "3122"):
            assert f'<li><a href="/ko/articles/tarot/tarot-{suffix}"' not in star.read_text()
    for page in SITE.glob("seo/**/topics/**/index.html"):
        markup = page.read_text()
        if 'class="archive-index"' not in markup:
            continue
        intro = re.search(r'<p class="archive-definition">([^<]+)</p>', markup)[1]
        assert f'name="description" content="{intro}"' in markup
        assert "<small>" not in re.search(r"<h1>.*?</h1>", markup, re.S)[0]
    assert "在壓力下做決定" in (SITE / "seo/topics/ziwei-qisha/index.html").read_text()


def test_single_article_parent_is_its_localized_product_archive():
    """逐篇核對固定父層、同語系可點連結及搜尋引擎看到的上一層。"""
    from html import unescape
    from urllib.parse import urlsplit

    langs, products = set(), set()
    for page in SITE.glob("seo/**/articles/*/*/index.html"):
        markup = page.read_text()
        match = re.search(r'id="article-hydration">(.*?)</script>', markup, re.S)
        if not match:
            continue
        content = json.loads(match[1])["content"]
        prefix = "" if content["locale"] == "zh-Hant" else "/" + content["locale"]
        parent = prefix + "/articles/" + content["product"]
        assert (SITE / "seo" / parent.strip("/") / "index.html").is_file()
        nav = re.search(r'<nav[^>]* data-breadcrumb>(.*?)</nav>', markup, re.S)[1]
        link = re.search(r'<a href="([^"]+)" data-product-crumb>([^<]+)</a>', nav)
        assert link and link[1] == parent, page
        assert 'data-title-crumb hidden' not in nav and 'data-title-crumb>' in nav
        assert unescape(link[2]) == content["productCrumbLabel"]
        trail = json.loads(re.search(r'id="breadcrumb-jsonld">(.*?)</script>', markup, re.S)[1])["itemListElement"]
        assert trail[-2]["item"] == "https://www.mysticpantheon.com" + parent
        assert urlsplit(trail[-1]["item"]).path == content["canonicalPath"]
        langs.add(content["locale"])
        products.add(content["product"])
    assert langs == {"zh-Hant", "en", "ja", "ko", "es", "th"}
    assert products == {"fortune", "astro", "tarot", "personality"}


def test_topic_navigation_leads_to_content():
    """所有語系的主題與標籤頁都不得連回原頁；檢查宮位索引的兩層閱讀入口。"""
    from urllib.parse import urljoin, urlsplit
    from html import unescape

    for page in SITE.glob("seo/**/topics/**/index.html"):
        route = "/" + page.parent.relative_to(SITE / "seo").as_posix()
        markup = page.read_text()
        canonical = "https://www.mysticpantheon.com" + route
        for href in re.findall(r'<a\b[^>]*\bhref="([^"]*)"', markup):
            url = urlsplit(urljoin(canonical, unescape(href)))
            same_page = url.netloc == "www.mysticpantheon.com" and url.path.rstrip("/") == route
            assert not (same_page and not url.fragment and not url.query), (route, href)
    doc = (SITE / "seo/topics/ziwei/index.html").read_text()
    assert "data-article-tags" not in doc
    for slug in ("life", "spouse", "wealth"):
        target = "/topics/ziwei-palace-" + slug
        row = re.search(r'<details\b[^>]*id="ziwei-palace-' + slug + r'"[^>]*>(.*?)</details>', doc, re.S)[1]
        preview = re.findall(r'<li><a href="([^"]+)"', row)
        assert 1 <= len(preview) <= 3 and f'class="archive-preview-all" href="{target}"' in row
        archive = (SITE / "seo" / target.lstrip("/") / "index.html").read_text()
        assert all(f'<li><a href="{href}"' in archive for href in preview)


def test_topic_intro_leads_directly_to_the_index():
    """主題頁沿用細標籤介紹卡，介紹後是分類與文章；原有深連結仍可用。"""
    from collections import Counter

    locales = Counter()
    for page in SITE.glob("seo/**/topics/*/index.html"):
        markup = page.read_text()
        if 'data-family-scene="topic"' not in markup:
            continue
        locales[re.search(r'<html lang="([^"]+)"', markup)[1]] += 1
        assert "data-answer-summary" not in markup and "data-directory-jump" not in markup
        assert 'class="archive-hero topic-hero"' in markup and 'class="archive-definition"' in markup
        assert re.search(r'</header>\s*<div[^>]*data-article-main-column>\s*'
                         r'<section[^>]*data-article-body><h2 class="topic-index-title"', markup)
        assert "data-article-sidebar" in markup
        if 'id="ziwei-palace-life"' in markup and page.parent.name in {"ziwei", "fortune"}:
            first = re.search(r'<details class="article-topic-group archive-preview" id="([^"]+)"', markup)[1]
            assert first.startswith("ziwei-palace-") and 'id="houses"' in markup
    assert set(locales) == {"zh-Hant", "en", "ja", "ko", "es", "th"}


def test_fortune_home_links_to_both_methods_in_every_locale():
    """六語產品首頁各有兩個同層入口，分類歸到對應方法。"""
    for prefix in ("", "en/", "ja/", "ko/", "es/", "th/"):
        root = SITE / "seo" / prefix
        home = (root / "articles/fortune/index.html").read_text()
        nav = re.search(r'<nav class="fortune-methods".*?</nav>', home, re.S)
        assert nav and 'class="directory-types"' not in home
        routes = [f"/{prefix}topics/{slug}" for slug in ("ziwei", "bazi")]
        assert re.findall(r'href="([^"]+)"', nav[0]) == routes
        for route, expected, foreign in zip(routes, ("houses", "bazi"), ("bazi-patterns", "ziwei-stars"), strict=True):
            page = (SITE / "seo" / route.lstrip("/") / "index.html").read_text()
            assert f'<link rel="canonical" href="https://www.mysticpantheon.com{route}"' in page
            assert f'id="{expected}"' in page and f'id="{foreign}"' not in page
