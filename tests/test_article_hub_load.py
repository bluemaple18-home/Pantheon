"""文章列表初始內容與輕量依賴契約。"""
from functools import lru_cache
from html.parser import HTMLParser
import html
import json
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient
from main import app

ROOT = Path(__file__).resolve().parents[1]


class Cards(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.cards = []
        self.field = None
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("class") == "home-article-card":
            self.cards.append({"path": attrs["href"], "product": attrs["data-product-theme"],
                               "themeGlyph": attrs["data-theme-glyph"]})
            self.field = ""
        elif self.field is not None:
            self.field = {"home-article-serial": "serial", "home-article-product": "productLabel",
                          "home-article-keyword": "primaryKeyword"}.get(attrs.get("class"),
                          {"strong": "title", "p": "description"}.get(tag, ""))

    def handle_data(self, data):
        if self.field:
            card = self.cards[-1]
            card[self.field] = card.get(self.field, "") + data

    def handle_endtag(self, tag):
        if tag == "a":
            self.field = None
        else:
            self.field = "" if self.field is not None else None


@lru_cache(maxsize=1)
def expected_cards():
    # 原前端的選取與欄位來源，獨立於新 projection。
    script = r'''
import {listArticleRecords, getArticlePath, getProductThemeRecord} from './app/web/static/article-registry.js';
import {pickLatestArticles} from './app/web/static/articles.js';
import {readFileSync} from 'node:fs';
const source = readFileSync('./app/web/static/articles.js', 'utf8');
const snippets = JSON.parse(source.split('const SEARCH_SNIPPETS = ')[1].split(';')[0].replace(/,\s*}/g, '}'));
console.log(JSON.stringify(pickLatestArticles(listArticleRecords()).map(a => ({
 path: getArticlePath(a), product: a.product, themeGlyph: getProductThemeRecord(a.product).glyph,
 serial: a.serial, productLabel: getProductThemeRecord(a.product).label,
 primaryKeyword: a.primaryKeyword, title: a.title, description: snippets[a.slug] || a.description,
}))));
'''
    return json.loads(subprocess.run(["node", "--input-type=module", "-e", script],
        cwd=ROOT, check=True, capture_output=True, text=True).stdout)


def test_initial_html_has_twelve_clickable_cards():
    response = TestClient(app).get("/articles")
    assert response.status_code == 200
    cards = Cards(response.text).cards
    assert len(cards) == 12
    assert all(re.fullmatch(r"/(?:en/|ja/|ko/)?articles/[^/]+/[^/]+", c["path"]) and c["title"] for c in cards)


@pytest.mark.parametrize("locale", ["en", "ja", "ko"])
def test_locale_articles_hub_has_twelve_cards_and_consistent_header(locale):
    response = TestClient(app).get(f"/{locale}/articles")
    assert response.status_code == 200
    markup = response.text
    cards = Cards(markup).cards
    assert len(cards) == 12
    assert all(c["path"].startswith(f"/{locale}/articles/") and c["title"] for c in cards)
    assert markup.index("article-language-switcher") < markup.index("topbar-title-lockup") < markup.index("topbar-actions")


def test_initial_cards_match_original_registry_selection():
    assert Cards(TestClient(app).get("/articles").text).cards == expected_cards()


def test_articles_static_graph_excludes_registry_and_bodies():
    pending = [ROOT / "app/web/static/articles.js"]
    seen = set()
    while pending:
        path = pending.pop().resolve()
        if path in seen:
            continue
        seen.add(path)
        source = path.read_text()
        for relative in re.findall(r'(?:\bfrom\s+|\bimport\s*)["\']([^"\']+)["\']', source):
            if relative.startswith("."):
                pending.append(path.parent / relative.split("?")[0])
    forbidden = [str(p.relative_to(ROOT)) for p in seen
                 if p.name in {"article-registry.js", "article-meta.js"}
                 or any(token in p.name for token in
                        ("article-bodies", "article-locales", "article-expansion-", "article-rewrite-"))]
    assert not forbidden, f"全站依賴 {len(forbidden)}: {forbidden[:3]}"
    assert len(seen) <= 4
    assert sum(p.stat().st_size for p in seen) < 100_000


@pytest.fixture(scope="module")
def generator():
    from scripts import prerender_article_shells
    return prerender_article_shells


@pytest.fixture
def isolated_hub(tmp_path, monkeypatch, generator):
    target = tmp_path / "articles.html"
    target.write_bytes((ROOT / "app/web/articles.html").read_bytes())
    (tmp_path / "404.html").write_bytes((ROOT / "app/web/404.html").read_bytes())
    monkeypatch.setattr(generator, "WEB_DIR", tmp_path)
    # 只走原入口尾段，不產生全站文章、redirect 或 sitemap。
    monkeypatch.setattr(generator, "PRERENDER_PAGES", [])
    monkeypatch.setattr(generator, "update_redirects", lambda: None)
    monkeypatch.setattr(generator, "update_sitemap", lambda: None)
    return target


def outside_cards(markup, generator):
    return re.sub(re.escape(generator.ARTICLE_HUB_CARDS_START) + r".*?" +
                  re.escape(generator.ARTICLE_HUB_CARDS_END), "", markup, flags=re.S)


@pytest.mark.parametrize("change", ["baseline", "new", "rewrite"])
def test_existing_batch_carries_only_selected_projection(generator, monkeypatch, isolated_hub, change):
    real_run = subprocess.run
    calls = []
    # 替換 Node 的輸入模組；真正執行原 registry_articles 腳本，量測 builder 次數。
    articles = [dict(id=f"a-{i}", slug="mbti-meaning" if i == 0 else f"slug-{i}",
                     product="personality", articleCategory="personality", serial=f"p-{i}",
                     title=f"標題 {i}", primaryKeyword="關鍵字", description="原摘要",
                     published="2026-01-01", updated=f"2026-02-{i+1:02d}") for i in range(15)]
    articles[0]["updated"] = "9999-12-31"
    if change == "new":
        articles.append({**articles[-1], "id": "new", "serial": "p-new", "updated": "9999-12-32"})
        expected_serials = ["p-new", "p-0", *[f"p-{i}" for i in range(14, 4, -1)]]
    elif change == "rewrite":
        articles[1]["updated"] = "9999-12-33"
        articles[1]["description"] = "改寫後摘要"
        expected_serials = ["p-1", "p-0", *[f"p-{i}" for i in range(14, 4, -1)]]
    else:
        expected_serials = ["p-0", *[f"p-{i}" for i in range(14, 3, -1)]]
    stub_registry = """
export const listArticleRecords = () => globalThis.__articles;
export const getArticlePath = a => '/articles/personality/' + a.serial;
export const getArticleSectionRecord = () => ({label: '人格', product: 'personality'});
export const getProductThemeRecord = () => ({label: '人格', glyph: '♊'});
"""
    stub_meta = """
export function createArticleContentBatch() {
 globalThis.__batches = (globalThis.__batches || 0) + 1;
 return () => { globalThis.__builds = (globalThis.__builds || 0) + 1;
 return {answer: '既有答案', bodySections: [{title: '原正文', paragraphs: ['只算一次']}], faq: []}; };
}
"""
    def run_batch(command, **kwargs):
        calls.append(command)
        script = command[-1]
        from urllib.parse import quote
        script = script.replace("'./app/web/static/article-registry.js'", "'data:text/javascript," + quote(stub_registry) + "'")
        script = script.replace("'./app/web/static/article-meta.js'", "'data:text/javascript," + quote(stub_meta) + "'")
        # 此測例原本只輸入originals；隔離真locale模組，避免fixture已發布native滲入。
        script = script.replace("'./app/web/static/article-locales.js'", "'data:text/javascript,export const listArticleLocaleRecords = () => [];'" )
        script = "globalThis.__articles = " + json.dumps(articles) + ";\n" + script
        script += "\nconsole.error(JSON.stringify({batches:globalThis.__batches, builds:globalThis.__builds}));"
        result = real_run([*command[:-1], script], **kwargs)
        assert json.loads(result.stderr) == {"batches": 1, "builds": len(articles)}
        return result
    monkeypatch.setattr(generator, "subprocess", SimpleNamespace(run=run_batch))
    records = generator.registry_articles()
    assert len(calls) == 1
    assert len(records) == len(articles)
    selected = [r["hubCard"] for r in records if "hubCard" in r]
    assert len(selected) == 12
    assert sorted(c["position"] for c in selected) == list(range(12))
    snippet = next(c for c in selected if c["serial"] == "p-0")
    assert snippet["description"] == "MBTI 用四組偏好組成 16 型人格，常用來理解自我、溝通和工作模式，但不能當心理診斷。"
    assert all(r["bodySections"][0]["paragraphs"] == ["只算一次"] for r in records)
    monkeypatch.setattr(generator, "registry_articles", lambda: records)
    carried = generator.build_prerender_articles()
    assert [r["hubCard"] for r in carried if "hubCard" in r] == selected
    monkeypatch.setattr(generator, "PRERENDER_ARTICLES", carried)
    generator.prerender()
    cards = Cards(isolated_hub.read_text()).cards
    assert [c["serial"] for c in cards] == expected_serials
    assert all(c["path"] == "/articles/personality/" + c["serial"] for c in cards)
    if change == "rewrite":
        assert cards[0]["description"] == "改寫後摘要"
    first = isolated_hub.read_bytes()
    generator.prerender()
    assert isolated_hub.read_bytes() == first


def test_prerender_updates_cards_preserves_seo_and_is_idempotent(generator, isolated_hub, monkeypatch):
    target = isolated_hub
    before = target.read_text()
    # 首頁與 404 頁的語言入口同樣由產生器維護；內容沒變就不重寫。
    missing = target.with_name("404.html")
    missing_before = missing.read_text()
    assert set(generator.prerender()) == {target, missing}
    assert missing.read_text() == missing_before
    first = target.read_text()
    assert Cards(first).cards == expected_cards()
    assert outside_cards(first, generator) == outside_cards(before, generator)
    stamp = target.stat().st_mtime_ns
    generator.prerender()
    assert target.read_text() == first
    assert target.stat().st_mtime_ns == stamp
    # 新發／更新的 producer 結果，原入口應直接刷新卡片。
    projection = [dict(a["hubCard"]) for a in generator.PRERENDER_ARTICLES if "hubCard" in a]
    projection.sort(key=lambda c: c["position"])
    projection[0].update(path="/articles/personality/new-article", serial="new-article", title="新發文章")
    projection[1]["description"] = "更新後摘要"
    monkeypatch.setattr(generator, "PRERENDER_ARTICLES", [{"hubCard": c} for c in reversed(projection)])
    generator.prerender()
    cards = Cards(target.read_text()).cards
    assert cards[0]["path"] == "/articles/personality/new-article"
    assert cards[0]["title"] == "新發文章"
    assert cards[1]["description"] == "更新後摘要"
    assert outside_cards(target.read_text(), generator) == outside_cards(before, generator)
    changed = target.read_bytes()
    generator.prerender()
    assert target.read_bytes() == changed


def test_all_card_fields_escape_injection_and_keep_backslashes(generator, isolated_hub, monkeypatch):
    injected = '\\1\\n <script>alert("x")</script> & \'屬性\' "資料"'
    card = {k: injected for k in ("path", "product", "themeGlyph", "serial", "productLabel",
                                  "primaryKeyword", "title", "description")}
    card["position"] = 0
    monkeypatch.setattr(generator, "PRERENDER_ARTICLES", [{"hubCard": card}])
    generator.prerender()
    markup = isolated_hub.read_text()
    block = markup.split(generator.ARTICLE_HUB_CARDS_START)[1].split(generator.ARTICLE_HUB_CARDS_END)[0]
    assert "<script>" not in block
    assert block.count(html.escape(injected, quote=True)) == 8
    assert Cards(markup).cards == [{k: v for k, v in card.items() if k != "position"}]


@pytest.mark.parametrize("markers", ["missing", "duplicated"])
def test_missing_or_duplicate_markers_fail_closed(generator, isolated_hub, markers):
    content = isolated_hub.read_text()
    if markers == "missing":
        content = content.replace(generator.ARTICLE_HUB_CARDS_START, "")
    else:
        content += generator.ARTICLE_HUB_CARDS_START + generator.ARTICLE_HUB_CARDS_END
    isolated_hub.write_text(content)
    with pytest.raises(ValueError, match="marker"):
        generator.prerender()
    assert isolated_hub.read_text() == content


def test_publisher_capture_attributes_article_hub(generator, isolated_hub, monkeypatch):
    from scripts import agy_content_publisher as publisher
    assert publisher._publisher_owned_path("app/web/articles.html")
    # 使用原 capture，只有外接 fixture HTML；不碰正式 state 或 Git。
    journal = publisher.MutationJournal(ROOT, lambda *args: "")
    relative = "app/web/articles.html"
    monkeypatch.setattr(journal, "_owned_files", lambda: {relative})
    monkeypatch.setattr(journal, "_read", lambda name: isolated_hub.read_bytes())
    journal.begin()
    projection = dict(next(a["hubCard"] for a in generator.PRERENDER_ARTICLES if "hubCard" in a))
    projection["title"] = "驗證 publisher capture"
    monkeypatch.setattr(generator, "PRERENDER_ARTICLES", [{"hubCard": projection}])
    journal.capture(generator.prerender)
    assert journal.pre_images[relative] != journal.expected_post_images[relative]
    assert journal.expected_post_images[relative] == isolated_hub.read_bytes()
    assert journal.image_metadata()[relative]["attributed"] is True


@pytest.mark.parametrize("initial_bump", [None, "prior-release-one", "prior-release-two"])
def test_hub_script_cache_buster_and_original_pipeline_bumps(tmp_path, initial_bump):
    from urllib.parse import parse_qs, urlsplit
    from scripts import agy_seo_copy_pipeline as pipeline
    source = (ROOT / "app/web/articles.html").read_text()
    pattern = r'(<script type="module" src=")(/static/articles\.js[^\"]+)(")'
    def query(markup):
        return parse_qs(urlsplit(html.unescape(re.search(pattern, markup).group(2))).query)
    web = tmp_path / "app/web"
    (web / "static").mkdir(parents=True)
    target = web / "articles.html"
    target.write_text(source)
    entry = web / "static/articles.js"
    entry.write_bytes((ROOT / "app/web/static/articles.js").read_bytes())
    if initial_bump:
        pipeline._bump_article_cache_queries(tmp_path, initial_bump)
        source = target.read_text()
    # 首次局部破快取與原 pipeline 後續換 v 都有效，拒絕舊入口原封未換版。
    assert query(source).get("v")
    assert query(source) != {"v": ["agy-i18n-0-3-1576"]}
    for token in ("hub-release-one", "hub-release-two"):
        changed = pipeline._bump_article_cache_queries(tmp_path, token)
        updated = target.read_text()
        assert target in changed
        assert query(updated)["v"] == [token]
        # 原正規式會以新token取代整段query；新token本身已避開舊cache。
        assert query(updated) == {"v": [token]}
        assert re.sub(pattern, r'\1SCRIPT\3', updated) == re.sub(pattern, r'\1SCRIPT\3', source)
        assert Cards(updated).cards == Cards(source).cards
        assert len(Cards(updated).cards) == 12
        assert "article-registry.js" not in entry.read_text()


def test_release_gate_carries_article_hub_checks(monkeypatch):
    from scripts import agy_content_publisher as publisher
    dispatched = []
    monkeypatch.setattr(publisher, "_run_checked", lambda root, args, **kwargs: dispatched.append(args))
    publisher._run_release_tests(ROOT)
    assert len(dispatched) == 2
    assert "tests/test_article_hub_load.py" in dispatched[-1]
