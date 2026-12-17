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
if (!mutation) assert.equal(modules.size, envelope ? 4 : 0);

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
        assert [unescape(value) for value in re.findall(r"<p>(.*?)</p>", body, re.S)] == [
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
        assert [(unescape(label), href) for href, label in anchors] + [(unescape(title), ORIGIN + pathname)] == [
            (entry["name"], entry["item"]) for entry in crumbs
        ]
        assert [urlsplit(href).path for href, _ in anchors] == ["/articles", "/articles", "/articles/astro"]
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
        heading = re.search(r'<section[^>]+data-article-body><h2>(.*?)</h2>', markup).group(1)
        assert heading != "文章內容"
        cards = re.search(r'<section[^>]+data-(?:hub|topic)-visible-links>(.*?)</section>', markup, re.S).group(1)
        assert len(re.findall(r'<a href="/articles/[^"]+">', cards)) >= 1
        if page in hubs:
            assert 'data-article-cta><h2>從哪篇開始？</h2>' in markup
        else:
            assert len(re.findall(r'<section[^>]+data-article-body>.*?<ul class="article-link-list">', markup, re.S)) == 1
    index = (pages_site / "articles.html").read_text()
    assert re.findall(r'<script type="module" src="(/static/[^?]+)', index) == ["/static/articles.js"]
    assert 'href="/articles/fortune' in index
