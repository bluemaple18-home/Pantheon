"""以 Pages 產物和 Node 執行實際入口，偵測全站文章模組回流。"""
from html import unescape
import json
import os
import re
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

import pytest


ORIGIN = "https://www.mysticpantheon.com"
NODE_ENTRY = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
const { site, pathname, ssr, mutation, previousSite, origin } = JSON.parse(fs.readFileSync(0, "utf8"));
const html = fs.readFileSync(site + "/seo" + pathname + "/index.html", "utf8");
const scripts = [...html.matchAll(/<script type="module" src="([^"]+)"([^>]*)><\/script>/g)];
let payload = html.match(/id="article-hydration">(.*?)<\/script>/s)?.[1];
const envelope = payload ? JSON.parse(payload) : null;
if (mutation === "missing") {
  payload = undefined;
} else if (mutation === "invalidJson") {
  payload = "{";
} else if (mutation && mutation !== "oldLoader") {
  const bad = structuredClone(envelope);
  const { content } = bad;
  switch (mutation) {
    case "version": bad.version = 1; break;
    case "envelopePath": bad.path += "-wrong"; break;
    case "canonicalPath": content.canonicalPath += "-wrong"; break;
    case "canonicalUrl": content.canonicalUrl = "https://invalid.example" + pathname; break;
    case "locale": content.locale = "ja"; break;
    case "htmlLang": content.htmlLang = "ja"; break;
    case "sourcePath": content.sourcePath = content.localeSourcePath = pathname; break;
    case "sourceKind": bad.sourceKind = "native"; break;
    case "digest": content.localeSourceSha256 = "invalid"; break;
    case "alternates": content.languageLinks[0].href = pathname; break;
    case "slug": content.slug += "-wrong"; break;
    case "redirect": content.redirectTo = "/articles"; break;
    case "body": content.bodySections = [{ heading: "x", paragraphs: [" "] }]; break;
  }
  payload = JSON.stringify(bad);
}

class Element {
  constructor(tag = "div") {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.text = "";
  }
  set textContent(text) { this.text = text; this.children = []; }
  get textContent() { return this.text + this.children.map((node) => node.textContent).join(""); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.text = ""; this.children = nodes; }
  setAttribute(name, value) { this[name] = value; }
}

const nodes = new Map(Object.entries(ssr).map(([selector, text]) => {
  const node = new Element();
  node.textContent = text;
  return [selector, node];
}));
const hubs = [new Element("a"), new Element("a")];
const document = {
  body: new Element("body"),
  documentElement: new Element("html"),
  querySelector(selector) {
    if (selector === "#article-hydration") return payload === undefined ? null : { textContent: payload };
    if (!nodes.has(selector)) nodes.set(selector, new Element());
    return nodes.get(selector);
  },
  querySelectorAll(selector) {
    if (selector === 'script[type="module"][src]') {
      return scripts.map(([, src, attributes]) => ({ src, hasAttribute: (name) => attributes.includes(name) }));
    }
    if (selector === "[data-breadcrumb] > a") return hubs;
    return [];
  },
  createElement: (tag) => new Element(tag),
  createTextNode: (textContent) => ({ textContent }),
};
const productTheme = html.match(/<body[^>]*data-product-theme="([^"]+)"/)?.[1];
if (productTheme) document.body.dataset.productTheme = productTheme;
const frame = vm.createContext({
  URL, document,
  window: { location: { pathname, origin }, matchMedia: () => ({ matches: false }) },
});
const modules = new Map();
function getModule(specifier, parent = origin) {
  const url = new URL(specifier, parent);
  assert.doesNotMatch(url.pathname, /\/article-(meta|expansion|rewrite)[.-]/, `全站文章模組：${url.pathname}`);
  if (!modules.has(url.href)) {
    const root = mutation === "oldLoader" && url.pathname.endsWith("/article-content-loader.js") ? previousSite : site;
    modules.set(url.href, new vm.SourceTextModule(fs.readFileSync(root + url.pathname, "utf8"), {
      context: frame,
      identifier: url.href,
      importModuleDynamically: async (name, referrer) => {
        const module = getModule(name, referrer.identifier);
        await module.link(link);
        await module.evaluate();
        return module;
      },
    }));
  }
  return modules.get(url.href);
}
const link = (name, referrer) => getModule(name, referrer.identifier);
for (const [, src] of scripts) {
  const module = getModule(src);
  if (mutation === "oldLoader") {
    await assert.rejects(module.link(link), /articleHydrationPayloadRequiredV2/);
    continue;
  }
  await module.link(link);
  await module.evaluate();
  if (mutation) {
    assert.equal(module.namespace.articleHydrationV1, null);
    for (const [selector, text] of Object.entries(ssr)) assert.equal(nodes.get(selector).textContent, text);
  } else if (envelope) {
    const content = module.namespace.articleHydrationV1;
    assert.equal(content?.locale, envelope.content.locale, "實際入口應接受 Pages 單篇資料");
    assert.equal(content.sourcePath, envelope.content.sourcePath);
    assert.equal(content.canonicalUrl, envelope.content.canonicalUrl);
    assert.equal(nodes.get("link[rel='canonical']").href, envelope.content.canonicalUrl);
    assert.equal(document.documentElement.lang, envelope.content.htmlLang);
    const body = nodes.get("[data-article-body]");
    assert.deepEqual(body.children.flatMap((block) => block.children.filter((node) => node.tag === "p")
      .map((node) => node.textContent)), envelope.content.bodySections.flatMap((section) => section.paragraphs));
    const faq = nodes.get("[data-article-faq]");
    assert.deepEqual(faq.children.filter((node) => node.tag === "details")
      .map((node) => node.children.map((part) => part.textContent)),
      envelope.content.faq.map(({ question, answer }) => [question, answer]));
    for (const selector of ["#article-jsonld", "#faq-jsonld", "#breadcrumb-jsonld"]) {
      assert.deepEqual(JSON.parse(nodes.get(selector).textContent), JSON.parse(ssr[selector]), selector);
    }
    if (content.locale === "ko") {
      const crumbs = JSON.parse(ssr["#breadcrumb-jsonld"]).itemListElement;
      const anchors = [...hubs, nodes.get("[data-product-crumb]")];
      assert.deepEqual(anchors.map((node) => [node.textContent, new URL(node.href, origin).href]),
        crumbs.slice(0, -1).map(({ name, item }) => [name, item]));
      assert.equal(nodes.get("[data-title-crumb]").textContent, crumbs.at(-1).name);
    }
  }
}
if (!mutation && html.includes("articles-hub-screen")) {
  assert.deepEqual([...modules.keys()].map(key => new URL(key).pathname).sort(),
    ["/static/articles.js", "/static/pantheon-logo.js", "/static/pantheon-motion-visual.js"]);
} else if (!mutation) assert.equal(modules.size, envelope ? 4 : 0);

"""


@pytest.fixture
def pages_site():
    location = os.environ.get("PANTHEON_PAGES_SITE")
    if not location:
        pytest.skip("需指定實際 Pages 產物")
    return Path(location)


KO_ROUTE = "/ko/articles/astrology/astrology-0063"


def read_route(site, pathname):
    return (site / "seo" / pathname.strip("/") / "index.html").read_text()


def script_json(markup, name):
    return re.search(rf'id="{name}">(.*?)</script>', markup, re.S).group(1)


def assert_node_entry(site, pathname, mutation=None, previous_site=None, origin=ORIGIN):
    markup = read_route(site, pathname)
    ssr = {
        f"#{name}": script_json(markup, name)
        for name in ("article-jsonld", "breadcrumb-jsonld")
    }
    article_schema = json.loads(ssr["#article-jsonld"])
    if article_schema["@type"] == "Article":
        ssr["#faq-jsonld"] = script_json(markup, "faq-jsonld")
    body = re.search(r'<section[^>]*data-article-body>(.*?)</section>', markup, re.S).group(1)
    ssr["[data-article-body]"] = body
    if 'id="article-hydration"' in markup:
        payload = json.loads(script_json(markup, "article-hydration"))["content"]
        # 段落內可有建站時補上的站內連結；去掉連結標籤後，文字仍須逐字相同。
        assert [unescape(re.sub(r'<a class="article-inline-topic-link" href="/[^"]*">|</a>', "", value))
                for value in re.findall(r"<p>(.*?)</p>", body, re.S)] == [
            paragraph for section in payload["bodySections"] for paragraph in section["paragraphs"]
        ]
        faq_schema = json.loads(ssr["#faq-jsonld"])
        assert article_schema["articleBody"] == "\n".join(
            paragraph for section in payload["bodySections"] for paragraph in section["paragraphs"]
        )
        assert article_schema["author"]["@id"] and article_schema["author"]["url"]
        for key, field in (("datePublished", "published"), ("dateModified", "updated")):
            assert article_schema.get(key) == (payload[field] or None)
        assert [(entry["name"], entry["acceptedAnswer"]["text"]) for entry in faq_schema["mainEntity"]] == [
            (entry["question"], entry["answer"]) for entry in payload["faq"]
        ]
    result = subprocess.run(
        ["node", "--experimental-vm-modules", "--input-type=module", "-e", NODE_ENTRY],
        input=json.dumps({"site": str(site), "pathname": pathname, "ssr": ssr, "mutation": mutation,
                          "previousSite": str(previous_site) if previous_site else None, "origin": origin}),
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("pathname", [KO_ROUTE, "/articles/fortune"])
def test_pages_entry_avoids_full_site_article_imports(pages_site, pathname):
    assert_node_entry(pages_site, pathname)


def test_other_article_entries_use_page_payload(pages_site):
    for locale in ("en", "ja"):
        folders = sorted((pages_site / "seo" / locale / "articles").glob("*/*/index.html"))
        candidate = next(folder for folder in folders if 'sourceKind":"translation"' in folder.read_text())
        assert_node_entry(pages_site, "/" + str(candidate.relative_to(pages_site / "seo").parent))
    assert_node_entry(pages_site, "/en/articles/astrology/v2-zodiac-aries-work")
    assert_node_entry(pages_site, "/ko/articles/astrology/astrology-0890")
    assert_node_entry(pages_site, KO_ROUTE.removeprefix("/ko"))


@pytest.mark.parametrize("mutation", [
    "missing", "invalidJson", "version", "envelopePath", "canonicalPath", "canonicalUrl",
    "locale", "htmlLang", "sourcePath", "sourceKind", "digest", "alternates", "slug", "redirect", "body",
])
def test_local_payload_fails_closed(pages_site, mutation):
    assert_node_entry(pages_site, KO_ROUTE, mutation)


def test_old_cached_loader_cannot_execute_entry(pages_site):
    location = os.environ.get("PANTHEON_PAGES_BASELINE_SITE")
    if not location:
        pytest.skip("需指定舊 Pages 產物驗證混版")
    assert_node_entry(pages_site, KO_ROUTE, "oldLoader", Path(location))


def test_preview_retains_public_canonical_and_breadcrumb_origin(pages_site):
    assert_node_entry(pages_site, KO_ROUTE, origin="http://localhost:8080")
    assert_node_entry(pages_site, KO_ROUTE.removeprefix("/ko"), origin="http://localhost:8080")


def test_korean_initial_breadcrumb_matches_links_and_rewrite_targets(pages_site):
    for pathname in [KO_ROUTE, "/ko/articles/astrology/astrology-0890"]:
        markup = read_route(pages_site, pathname)
        nav = re.search(r'<nav[^>]* data-breadcrumb>(.*?)</nav>', markup, re.S).group(1)
        anchors = re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', nav)
        title = re.search(r'data-title-crumb>([^<]+)</span>', nav).group(1)
        crumbs = json.loads(script_json(markup, "breadcrumb-jsonld"))["itemListElement"]
        assert [(unescape(label), ORIGIN + href if href.startswith("/") else href) for href, label in anchors] + [(unescape(title), ORIGIN + pathname)] == [
            (entry["name"], entry["item"]) for entry in crumbs
        ]
        assert [urlsplit(href).path for href, _ in anchors] == ["/ko/articles", "/ko/articles", "/ko/articles/astro"]
        assert (pages_site / "articles.html").is_file()
        assert (pages_site / "seo/articles/astro/index.html").is_file()
        assert "/articles/* /seo/articles/:splat/ 200" in (pages_site / "_redirects").read_text()
        assert f'<link rel="canonical" href="{ORIGIN}{pathname}"' in markup


def collection_pages(pages_site):
    topics = sorted((pages_site / "seo/topics").glob("*/index.html"))
    hubs = [pages_site / "seo/articles" / product / "index.html" for product in ("astro", "fortune", "personality", "tarot")]
    assert len(topics) == 14
    return topics, hubs


def test_collection_jsonld_is_valid_and_faq_matches_visible_content(pages_site):
    topics, hubs = collection_pages(pages_site)
    invalid = []
    schemas = {}
    for page in [*topics, *hubs]:
        documents = {}
        for attributes, body in re.findall(r"<script\b([^>]*)>(.*?)</script>", page.read_text(), re.I | re.S):
            if not re.search(r"""\s+type\s*=\s*(['"])application/ld\+json\1""", attributes, re.I):
                continue
            id_match = re.search(r"""\s+id\s*=\s*(['"])(.*?)\1""", attributes, re.I)
            name = id_match.group(2) if id_match else None
            try:
                document = json.loads(body)
            except json.JSONDecodeError as error:
                invalid.append(f"{page.relative_to(pages_site)} {name}: {error}")
                continue
            if name:
                assert name not in documents, (page, name)
                documents[name] = document
        schemas[page] = documents
    assert not invalid, "\n".join(invalid)

    for page, documents in schemas.items():
        assert documents["site-entity-jsonld"]["@graph"], page
        assert documents["article-jsonld"]["@type"] == "CollectionPage", page
        assert documents["breadcrumb-jsonld"]["@type"] == "BreadcrumbList", page
        if page in topics:
            assert "faq-jsonld" not in documents, page
            assert 'id="faq-jsonld"' not in page.read_text(), page
        else:
            faq = documents["faq-jsonld"]
            assert faq["@type"] == "FAQPage", page
            section = re.search(r"<section[^>]*data-article-faq>(.*?)</section>", page.read_text(), re.S).group(1)
            visible = [(unescape(question), unescape(answer)) for question, answer in
                       re.findall(r"<summary>(.*?)</summary><p>(.*?)</p>", section, re.S)]
            assert visible, page
            assert [(item["name"], item["acceptedAnswer"]["text"]) for item in faq["mainEntity"]] == visible, page


def test_collections_preserve_cards_body_and_public_hub(pages_site):
    topics, hubs = collection_pages(pages_site)
    for page in [*topics, *hubs]:
        markup = page.read_text()
        pathname = "/" + str(page.relative_to(pages_site / "seo").parent)
        assert_node_entry(pages_site, pathname)
        assert json.loads(script_json(markup, "article-jsonld"))["@type"] == "CollectionPage"
        body = re.search(r'<section[^>]+data-article-body>(.*?)</section>', markup, re.S).group(1)
        heading = re.search(r'<h2[^>]*>(.*?)</h2>', body).group(1)
        assert heading and heading != "文章內容"
        if page in hubs:
            # 分類頁採首頁卡片版型，逐張核對連結與清單資料。
            cards = re.findall(r'<a class="home-article-card" href="(/articles/[^"]+)"', body)
            parts = json.loads(script_json(markup, "article-jsonld"))["hasPart"]
            assert len(cards) == len(set(cards)) == 12
            assert [ORIGIN + path for path in cards] == [part["url"] for part in parts]
            assert 'class="content-hero-actions ui-actions"' in markup
        else:
            assert re.search(r'<a href="/articles/[^"]+">', body)
            # 一個正文區塊可依主題分成多份文章清單。
            assert len(re.findall(r'<section[^>]+data-article-body>', markup)) == 1
            assert re.search(r'<ul class="article-link-list[^"]*">', body)
    index = (pages_site / "articles.html").read_text()
    assert re.findall(r'<script type="module" src="(/static/[^?]+)', index) == ["/static/articles.js"]
    assert 'href="/articles/fortune' in index

def visible_collection_breadcrumbs(markup):
    nav = re.search(r'<nav[^>]* data-breadcrumb>(.*?)</nav>', markup, re.S).group(1)
    visible = []
    for attrs, label in re.findall(r"<(?:a|span)\b([^>]*)>([^<]*)</(?:a|span)>", nav):
        if re.search(r"\shidden(?:[\s=]|$)", attrs) or label == "/":
            continue
        href = re.search(r'\bhref="([^"]+)"', attrs)
        visible.append((unescape(label), unescape(href[1]) if href else None))
    return visible


def assert_collection_current_breadcrumb(markup):
    visible = visible_collection_breadcrumbs(markup)
    crumbs = json.loads(script_json(markup, "breadcrumb-jsonld"))["itemListElement"]
    assert visible[:2] == [(entry["name"], urlsplit(entry["item"]).path) for entry in crumbs[:2]]
    assert visible[-1][0] == crumbs[-1]["name"]
    if href := visible[-1][1]:
        assert href == urlsplit(crumbs[-1]["item"]).path
    return visible


def reader_projection(script, data):
    baseline = Path(__file__).resolve().parents[1] / "app/web"
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, str(baseline.resolve())],
        input=json.dumps(data), capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("kind", ["hub", "topic"])
def test_collections_render_visible_current_breadcrumb_without_javascript(pages_site, kind):
    topics, hubs = collection_pages(pages_site)
    pages = {
        "/" + page.parent.relative_to(pages_site / "seo").as_posix(): page
        for page in (hubs if kind == "hub" else topics)
    }
    reader = reader_projection("""
import fs from 'node:fs';
import { pathToFileURL } from 'node:url';
const { createArticleContentBatch } = await import(pathToFileURL(process.argv[1] + '/static/article-meta.js'));
const build = createArticleContentBatch();
const { routes, origin } = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(Object.fromEntries(routes.map(route => {
  const { title, productCrumbLabel, productHref, slug, sectionDescription, productTheme,
    productThemeLabel, productThemeGlyph, productThemeDescription, displayTagLinks } = build(route, origin);
  return [route, { title, productCrumbLabel, productHref, slug, sectionDescription, productTheme,
    productThemeLabel, productThemeGlyph, productThemeDescription, displayTagLinks }];
}))));
""", {"routes": list(pages), "origin": ORIGIN})
    for route, page in pages.items():
        markup = page.read_text()
        content = reader[route]
        visible = assert_collection_current_breadcrumb(markup)
        if kind == "hub":
            product = route.rsplit("/", 1)[1]
            assert f'<body class="destiny-screen articles-hub-screen" data-product-theme="{product}">' in markup
            assert visible[2:] == [(content["title"], route)]
            assert f'<h1>{content["title"]}</h1>' in markup
            assert f'<h2 id="latest-articles-title">{content["title"]}</h2>' in markup
            continue
        if content["slug"]:
            assert visible[2:] == [(content["productCrumbLabel"], content["productHref"]), (content["title"], None)], route
        else:
            assert visible[2:] == [(content["title"], content["productHref"])], route
        assert f'data-product-theme="{content["productTheme"]}"' in markup, route
        for marker, field in (
            ("article-title", "title"),
            ("article-product", "productCrumbLabel"),
            ("section-description", "sectionDescription"),
            ("product-theme-label", "productThemeLabel"),
            ("product-theme-glyph", "productThemeGlyph"),
            ("product-theme-description", "productThemeDescription"),
        ):
            actual = re.search(rf' data-{marker}>([^<]*)<', markup).group(1)
            assert unescape(actual) == content[field], (route, marker)
        tags = re.search(r' data-article-tags>(.*?)</div>', markup, re.S).group(1)
        actual = [
            {"label": unescape(label), "href": unescape(href)}
            for href, label in re.findall(r'<(?:a|span) class="ui-chip"(?: href="([^"]+)")?>([^<]*)</(?:a|span)>', tags)
        ]
        assert actual == content["displayTagLinks"], route


def has_pages_target(site, path):
    def file_exists(target):
        file = site / target.lstrip("/")
        return file.is_file() or (file / "index.html").is_file() or file.with_suffix(".html").is_file()

    for line in (site / "_redirects").read_text().splitlines():
        parts = line.split()
        if len(parts) != 3 or line.startswith("#"):
            continue
        source, target, _ = parts
        if source == path:
            return file_exists(target)
        if source.endswith("/*") and path.startswith(source[:-1]):
            return file_exists(target.replace(":splat", path[len(source) - 1:]))
    return file_exists(path)


@pytest.mark.parametrize("locale", ["zh-Hant", "en", "ja"])
def test_non_korean_article_breadcrumbs_keep_public_ancestor_semantics(pages_site, locale):
    zh_route = "/articles/astrology/astrology-0002"
    route = zh_route if locale == "zh-Hant" else f"/{locale}{zh_route}"
    markup = read_route(pages_site, route)
    contents = [
        json.loads(script_json(read_route(pages_site, path), "article-hydration"))["content"]
        for path in (zh_route, route)
    ]
    shared, reader = reader_projection("""
import fs from 'node:fs';
import { pathToFileURL } from 'node:url';
const { buildBreadcrumbJsonLd } = await import(pathToFileURL(process.argv[1] + '/static/article-seo.js'));
const { contents, origin } = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(contents.map(content => buildBreadcrumbJsonLd(content, origin))));
""", {"contents": contents, "origin": ORIGIN})
    zh_crumbs, reader_crumbs = shared["itemListElement"], reader["itemListElement"]
    schema = json.loads(script_json(markup, "breadcrumb-jsonld"))
    if locale == "zh-Hant":
        # 中文既有三層schema維持；外語改為完整同語系四層。
        assert schema == {
            "@context": reader["@context"], "@type": reader["@type"],
            "itemListElement": [*zh_crumbs[:2], {**reader_crumbs[-1], "position": 3}],
        }
    else:
        assert schema == reader
        assert len(reader_crumbs) == 4
        assert all(urlsplit(entry["item"]).path.startswith(f"/{locale}/") for entry in reader_crumbs)
    assert reader_crumbs[0]["name"] == zh_crumbs[0]["name"]
    assert reader_crumbs[-1]["item"] == ORIGIN + route
    for entry in [*schema["itemListElement"], *reader_crumbs[2:-1]]:
        target = urlsplit(entry["item"])
        assert f"{target.scheme}://{target.netloc}" == ORIGIN
        assert has_pages_target(pages_site, target.path), entry
