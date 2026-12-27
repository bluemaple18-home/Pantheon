// 隔離模組 fixture：不寫生成頁、不啟動正式 publisher。
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import assert from "node:assert/strict";
import { pathToFileURL, fileURLToPath } from "node:url";
const root = path.resolve(process.argv[2]);
const origin = "https://www.mysticpantheon.com";
const pair = ["/articles/personality/personality-0049", "/articles/tarot/tarot-0106"];
const clean = (value) => JSON.parse(JSON.stringify(value));
const context = vm.createContext({ console, URL, fixtureRecords: null });
const cache = new Map();
function get(url) {
  if (cache.has(url)) return cache.get(url);
  const filename = fileURLToPath(url);
  assert(filename.startsWith(root + path.sep));
  let source = fs.readFileSync(filename, "utf8");
  if (filename.endsWith("/article-registry.js")) {
    source = source.replace("return ARTICLE_REGISTRY.map(resolveArticleRecord);", "return globalThis.fixtureRecords || ARTICLE_REGISTRY.map(resolveArticleRecord);");
  }
  if (filename.endsWith("/article-meta.js")) source += `
export const fixtureRecords = () => listArticleRecords();
export const fixtureView = (p, o) => resolveArticleView(p, o).metadata;
export const fixtureNav = buildArticleNavigationLinks;
export const fixtureRecommendations = buildArticleRecommendationLinks;
export const fixtureTopics = getArticleTopicSlugs;
export const fixtureTerms = getArticleSearchTerms;
export const fixtureScore = scoreRelatedArticle;
export const fixtureCandidates = getRecommendedArticleCandidates;
export function forbidBody() {
  buildArticleContent = buildBodySections = buildArticleBody = buildArticleFaq = buildAnswer = () => { throw Error("second body pass"); };
}
`;
  const mod = new vm.SourceTextModule(source, { identifier: url, context });
  cache.set(url, mod);
  return mod;
}
async function module(name) {
  const mod = get(pathToFileURL(path.join(root, "app/web/static", name)).href);
  if (mod.status === "unlinked") await mod.link((specifier, parent) => get(new URL(specifier, parent.identifier).href));
  if (mod.status === "linked") await mod.evaluate();
  return mod.namespace;
}
const started = performance.now();
const api = await module("article-meta.js");
const initMs = performance.now() - started;
const routes = [...pair, ...["en", "ja", "ko"].map((l) => `/${l}${pair[1]}`), "/en" + pair[0], "/articles/personality", "/topics/mbti", "/article"];
const expected = Object.fromEntries(routes.map((p) => [p, clean(api.buildArticleContent(p, origin, { author: "Pantheon 編輯部" }))]));
if (process.argv[3]) assert.deepEqual(expected, JSON.parse(fs.readFileSync(process.argv[3], "utf8")), "fresh HEAD oracle");
const loader = await module("article-content-loader.js");
const seo = await module("article-seo.js");
const datePath = "/articles/personality/personality-0002";
const dateClient = clean(api.buildArticleContent(datePath, origin, { author: "Pantheon 編輯部" }));
const dateSeo = clean(seo.buildArticleJsonLd(dateClient, origin));
const allRecords = api.fixtureRecords();
const byPath = new Map(allRecords.map((a) => [`/articles/${a.articleCategory || a.product}/${a.urlSlug || a.slug}`, a]));
// 同一份來源新增 locale 後，新批次及 legacy builder 必須讀到新內容。
const localeModule = [...cache.values()].find((mod) => fileURLToPath(mod.identifier).endsWith("/article-locales.js")).namespace;
const translated = { articleId: byPath.get(pair[0]).id, locale: "en", sourcePath: pair[0],
  title: "Fresh translation", description: "New release", answer: "Fresh answer",
  bodySections: [{ heading: "New", paragraphs: ["Fresh translation body"] }], faq: [] };
context.fixtureRecords = [byPath.get(pair[0])];
const beforeLocale = clean(api.buildArticleHydrationMetadataIndex(origin)[pair[0]].languageLinks);
localeModule.ARTICLE_LOCALE_REGISTRY.push(translated);
const afterLocale = clean(api.buildArticleHydrationMetadataIndex(origin)[pair[0]].languageLinks);
assert.equal(afterLocale.length, beforeLocale.length + 1);
assert(afterLocale.some((link) => link.href === "/en" + pair[0]));
assert.equal(api.buildArticleContent("/en" + pair[0], origin).answer, translated.answer);
localeModule.ARTICLE_LOCALE_REGISTRY.pop();
// 原推薦同分序與 0/1/many 鄰居；context 只改取資料成本。
for (const records of [[], [allRecords[0]], allRecords.slice(0, 8)]) {
  context.fixtureRecords = records;
  const expectations = Object.fromEntries(records.map((a) => {
    const p = `/articles/${a.articleCategory || a.product}/${a.urlSlug || a.slug}`;
    return [p, clean(api.fixtureView(p, origin))];
  }));
  assert.deepEqual(clean(api.buildArticleHydrationMetadataIndex(origin)), expectations);
}
const ties = [2, 10, 1].map((serial) => ({ ...allRecords[0], serial: String(serial), urlSlug: `fixture-${serial}`, id: `fixture-${serial}` }));
context.fixtureRecords = ties;
const tiedContext = { records: ties, compare: new Intl.Collator("en", { numeric: true }).compare,
  terms: new Map(ties.map((a) => [a, new Set(api.fixtureTerms(a))])),
  topics: new Map(ties.map((a) => [a, new Set(api.fixtureTopics(a))])) };
assert.equal(api.fixtureScore(ties[0], ties[1]), api.fixtureScore(ties[0], ties[2]));
assert.deepEqual(clean(api.fixtureRecommendations(ties[0], tiedContext)), clean(api.fixtureRecommendations(ties[0])));
assert.deepEqual(clean(api.fixtureCandidates(ties[0], tiedContext)).map(({ article }) => article.serial), ["1", "10"]);
for (const candidate of ties.slice(1)) {
  const sharedTopics = [...tiedContext.topics.get(ties[0])].filter((v) => tiedContext.topics.get(candidate).has(v)).length;
  const sharedTerms = [...tiedContext.terms.get(ties[0])].filter((v) => tiedContext.terms.get(candidate).has(v)).length;
  const expectedScore = sharedTopics * 8 + sharedTerms * 2 + 4 + 3 + (ties[0].intent ? 3 : 0) + 2;
  assert.equal(api.fixtureScore(ties[0], candidate, tiedContext), expectedScore);
  assert.equal(api.fixtureScore(ties[0], candidate), expectedScore);
}
context.fixtureRecords = null;
api.forbidBody();
const batchStart = performance.now();
const index = clean(api.buildArticleHydrationMetadataIndex(origin, { author: "Pantheon 編輯部" }));
const batchMs = performance.now() - batchStart;
assert.equal(Object.keys(index).length, allRecords.length);
let fallbackCalls = 0;
const legacy = (pathname) => { fallbackCalls++; return expected[pathname]; };
const envelope = (pathname, content) => JSON.stringify({ version: 1, path: pathname, content });
const emptyBodies = [[], [{ heading: "", paragraphs: [] }], [{ heading: "標題", paragraphs: ["", " \t\n"] }]];
assert.equal(index[datePath].published, dateClient.published);
assert.equal(index[datePath].updated, dateClient.updated);
for (const [pathname, metadata] of Object.entries(index)) {
  const content = { ...metadata, answer: "既有摘要", bodySections: [{ heading: "既有正文", paragraphs: ["既有段落"] }], faq: [] };
  assert(await loader.loadArticleContent({ pathname, origin, payload: envelope(pathname, content), legacy }), pathname);
}
for (const pathname of pair) {
  const { answer, bodySections, faq, ...metadata } = expected[pathname];
  assert.equal(Object.keys(metadata).length, 42);
  assert.deepEqual(index[pathname], metadata);
  const content = { ...index[pathname], answer, bodySections, faq };
  const payload = envelope(pathname, content);
  const got = await loader.loadArticleContent({ pathname, origin, payload, legacy });
  assert.deepEqual(clean(got), expected[pathname]);
  const trailing = await loader.loadArticleContent({ pathname: pathname + "/", origin, payload, legacy });
  assert(trailing, "尾斜線仍應讀本篇 payload");
  assert.deepEqual(clean(trailing), expected[pathname], "尾斜線仍應讀本篇 payload");

  for (const fn of ["buildBreadcrumbJsonLd", "buildArticleJsonLd", "buildFaqJsonLd"]) {
    assert.deepEqual(clean(seo[fn](got, origin)), clean(seo[fn](expected[pathname], origin)));
  }
  const preview = await loader.loadArticleContent({ pathname, origin: "http://localhost:8080", payload, legacy });
  assert.equal(preview.canonicalUrl, `http://localhost:8080${pathname}`);
  for (const bad of [...emptyBodies.map((bodySections) => envelope(pathname, { ...content, bodySections })), "{", "null", envelope("/wrong", content), envelope(pathname, { ...content, navigationLinks: [null] }), envelope(pathname, { ...content, bodySections: [{}] }), envelope(pathname, { ...content, canonicalPath: pair[1 - pair.indexOf(pathname)] }), envelope(pathname, { ...content, keywords: null }), envelope(pathname, { ...content, uiMessages: [] })]) {
    assert.equal(await loader.loadArticleContent({ pathname, origin, payload: bad, legacy }), null);
  }
}
// 新入口若遺失payload，不得走舊registry改寫本篇SSR；舊頁仍保留legacy。
for (const pathname of pair) {
  const before = fallbackCalls;
  assert.equal(await loader.loadArticleContent({ pathname, origin, requirePayload: true, legacy }), null,
    "新入口缺payload必須保留SSR");
  assert.equal(fallbackCalls, before, "新入口缺payload不可呼叫legacy");
}
assert.equal(fallbackCalls, 0, "完整或損壞的中文 payload 均不可載入全站");
for (const pathname of routes) {
  assert.deepEqual(await loader.loadArticleContent({ pathname, origin, legacy }), expected[pathname]);
  if (!pair.includes(pathname)) {
    assert.deepEqual(await loader.loadArticleContent({ pathname, origin, payload: envelope(pair[0], expected[pair[0]]), legacy }), expected[pathname]);
  }
}
// 執行原入口、Chrome renderer 與 SEO；最小 DOM 只記錄可見資料。
class Element {
  constructor(tag = "div") { this.tag = tag; this.children = []; this.textContent = ""; this.dataset = {}; this.style = {}; this.classList = { add() {} }; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  insertBefore(item) { this.children.push(item); }
  setAttribute(key, value) { this[key] = value; }
  getAttribute(key) { return this[key] ?? null; }
}
async function render(content, payload, pathname = content?.canonicalPath || pair[0], hydrationEntry = false, cover = null) {
  const nodes = new Map();
  const redirects = [];
  const document = { body: new Element("body"), head: new Element("head"), documentElement: new Element("html"),
    querySelector(selector) {
      if (selector === "img.article-cover") return cover;
      if (selector === "#article-hydration") return payload === undefined ? null : { textContent: payload };
      if (!nodes.has(selector)) {
        const node = new Element();
        if (selector === "[data-article-body]") node.children = [{ text: "SSR body preserved" }];
        nodes.set(selector, node);
      }
      return nodes.get(selector);
    }, querySelectorAll: (selector) => hydrationEntry && selector === 'script[type="module"][src]'
      ? [{ src: origin + "/static/article-hydration-entry-v1.js" }] : [],
    createElement: (tag) => new Element(tag), createTextNode: (text) => ({ text }) };
  const ctx = vm.createContext({ document, URL, window: { location: { pathname, origin, replace: (destination) => redirects.push(destination) }, matchMedia: () => ({ matches: false }) } });
  const modules = new Map(); let dynamics = 0;
  function linked(url) {
    if (modules.has(url)) return modules.get(url);
    const raw = fs.readFileSync(fileURLToPath(url), "utf8");
    const mod = new vm.SourceTextModule(raw, { identifier: url, context: ctx, importModuleDynamically: async () => {
      dynamics++;
      const stub = new vm.SyntheticModule(["buildArticleContent"], function () { this.setExport("buildArticleContent", () => content); }, { context: ctx });
      await stub.link(() => {}); await stub.evaluate(); return stub;
    } }); modules.set(url, mod); return mod;
  }
  const entry = linked(pathToFileURL(path.join(root, "app/web/static/article.js")).href);
  await entry.link((s, m) => linked(new URL(s, m.identifier).href)); await entry.evaluate();
  assert(![...modules.keys()].some((u) => /article-(meta|registry|locales)\.js/.test(u)));
  return { result: clean({ nodes: [...nodes], head: document.head }), dynamics, modules: modules.size, redirects };
}
for (const pathname of pair) {
  const content = expected[pathname];
  const baseline = await render(content);
  const hydrated = await render(content, envelope(pathname, content));
  const articleImage = (page) => JSON.parse(page.result.nodes.find(([selector]) => selector === "#article-jsonld")[1].textContent).image;
  assert.equal(articleImage(hydrated), origin + "/static/pantheon-orb-alpha-poster.webp");
  const cover = Object.assign(new Element("img"), {
    src: "/static/article-covers/example.webp", width: "1280", height: "720", alt: "文章封面",
  });
  const covered = await render(content, envelope(pathname, content), pathname, false, cover);
  assert.deepEqual(articleImage(covered), {
    "@type": "ImageObject", url: origin + cover.src, width: 1280, height: 720, caption: cover.alt,
  });
  assert.equal(baseline.dynamics, 1); assert.equal(hydrated.dynamics, 0);
  assert.equal(hydrated.modules, 3);
  assert.deepEqual(hydrated.result, baseline.result, "原 Chrome/nav/tag/FAQ/SEO/hreflang 不變");
  for (const bad of ["{", "null", ...emptyBodies.map((bodySections) => envelope(pathname, { ...content, bodySections }))]) {
    const invalid = await render(content, bad);
    assert.equal(invalid.dynamics, 0);
    assert.deepEqual(invalid.redirects, []);
    assert.deepEqual(invalid.result.nodes.find(([selector]) => selector === "[data-article-body]")[1].children,
      [{ text: "SSR body preserved" }]);
    assert(invalid.result.nodes.every(([, node]) => node.textContent === ""));
  }
}
// 實際執行 entry 的 window.location.replace 與 null guard，不只驗 loader 返回物件。
const redirected = await render({ redirectTo: pair[0] }, undefined, "/articles/personality/legacy-slug");
assert.equal(redirected.dynamics, 1);
assert.deepEqual(redirected.redirects, [pair[0]]);
assert.deepEqual(redirected.result.nodes.find(([selector]) => selector === "[data-article-body]")[1].children,
  [{ text: "SSR body preserved" }]);
const absent = await render(null);
assert.equal(absent.dynamics, 1);
assert.deepEqual(absent.redirects, []);
assert.deepEqual(absent.result.nodes.find(([selector]) => selector === "[data-article-body]")[1].children,
  [{ text: "SSR body preserved" }]);
assert(absent.result.nodes.every(([, node]) => node.textContent === ""));
const missingNewPayload = await render(expected[pair[0]], undefined, pair[0], true);
assert.equal(missingNewPayload.dynamics, 0, "新入口缺payload不可載入舊builder");
assert.deepEqual(missingNewPayload.result.nodes.find(([selector]) => selector === "[data-article-body]")[1].children,
  [{ text: "SSR body preserved" }]);

console.log(JSON.stringify({ pair: pair.map((route) => ({ route, metadataFields: 42, parity: true })), fallbackRoutes: routes.length,
  entryLoad: true, entryRedirect: true, relatedLinksParity: true, recommendationOrder: true, recommendationScores: true,
  emptyBodyPreservesSSR: true, nullPreservesSSR: true,
  dateCase: { path: datePath, metadata: index[datePath],
    clientDates: { published: dateClient.published, updated: dateClient.updated },
    seoDates: { datePublished: dateSeo.datePublished, dateModified: dateSeo.dateModified } },
  bodyBuildersForbidden: true, staticModules: 3, initMs, batchMs, records: Object.keys(index).length,
  metadataBytes: Buffer.byteLength(JSON.stringify(index)), rssBytes: process.memoryUsage().rss }));

// 舊模組可能由 CDN 回傳 200。入口須在連結時拒絕它，阻止舊 top-level 改寫。
{
  const frame = vm.createContext({ ranLegacy: false });
  const guarded = new vm.SourceTextModule(
    fs.readFileSync(path.join(root, "app/web/static/article-hydration-entry-v1.js"), "utf8"),
    { context: frame },
  );
  const previous = new vm.SourceTextModule("ranLegacy = true;", { context: frame });
  await assert.rejects(guarded.link(() => previous), /does not provide an export.*articleHydrationV1/);
  assert.equal(frame.ranLegacy, false);
  assert.equal(previous.status, "linked");
}
