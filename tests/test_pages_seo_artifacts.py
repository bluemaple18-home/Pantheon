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
    listed = {href for page in SITE.glob("seo/**/topics/*/index.html")
              for href in re.findall(r'<li><a href="([^"]+)"', page.read_text(encoding="utf-8"))}
    unprocessed, unlisted = [], []
    for page in SITE.glob("seo/**/articles/*/*/index.html"):
        match = re.search(r'id="article-hydration">(.*?)</script>', page.read_text(encoding="utf-8"), re.S)
        if not match:
            continue
        content = json.loads(match.group(1))["content"]
        if "inlineLinks" not in content:
            unprocessed.append(content["canonicalPath"])
        if content["canonicalPath"] not in listed:
            unlisted.append(content["canonicalPath"])
    assert not unprocessed, unprocessed[:20]
    assert not unlisted, unlisted[:20]
