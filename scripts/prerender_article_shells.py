import argparse
from collections import Counter
import hashlib
import html
from pathlib import Path
import json
import re
import subprocess
import sys
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from main import ARTICLE_PUBLISHED_DATE, ARTICLE_UPDATED_DATE, SITE_ORIGIN, article_updated_date, render_article_shell_from_meta  # noqa: E402
from scripts import pantheon_content_runtime_manifest as formal_runtime
from scripts import agy_seo_copy_pipeline as pipeline  # noqa: E402
from scripts.agy_seo_copy_pipeline import citability_description  # noqa: E402


WEB_DIR = Path("app/web")
REDIRECTS_PATH = WEB_DIR / "_redirects"
SITEMAP_PATH = WEB_DIR / "sitemap.xml"
ARTICLE_PRERENDER_REWRITE = "/articles/* /seo/articles/:splat/ 200"
TOPIC_PRERENDER_REWRITE = "/topics/* /seo/topics/:splat/ 200"
PRODUCT_HUBS = {
    "fortune": {
        "title": "命盤文章",
        "description": "Pantheon 命盤文章主頁，整理命盤是什麼、八字、紫微斗數、事業、財富與人生方向主題，公開文章只提供通用知識與閱讀順序。",
    },
    "personality": {
        "title": "人格文章",
        "description": "Pantheon 人格文章主頁，整理 MBTI、16 型人格、人際互動與自我理解主題，協助讀者分清偏好、情境與使用限制。",
    },
    "tarot": {
        "title": "塔羅文章",
        "description": "Pantheon 塔羅文章主頁，整理塔羅牌意思、正位逆位、感情、工作與人生方向問題，先看牌義再回到具體情境。",
    },
    "astro": {
        "title": "星座文章",
        "description": "Pantheon 星座文章主頁，整理星盤、上升星座、月亮星座、金星星座與感情需求，避免把單一星座當成完整結論。",
    },
}


def registry_articles() -> list[dict[str, Any]]:
    script = """
import { listArticleRecords, getArticlePath, getArticleSectionRecord, getProductThemeRecord } from './app/web/static/article-registry.js';
import { createArticleContentBatch } from './app/web/static/article-meta.js';
import { listArticleLocaleRecords } from './app/web/static/article-locales.js';
import { projectArticleHubCards } from './app/web/static/articles.js';
const buildArticleContent = createArticleContentBatch();
const articles = listArticleRecords();
const nativeArticles = listArticleLocaleRecords().filter(r => r.origin === 'native');
const hubCards = new Map(projectArticleHubCards(articles, {
  getArticlePath,
  getProductThemeRecord,
})
  .map((card) => [card.path, card]));
const records = articles.map((article) => {
  const path = getArticlePath(article);
  const content = buildArticleContent(path, 'https://www.mysticpantheon.com', {
    author: 'Pantheon 編輯部',
    updated: article.updated || '',
  });
  return {
    ...(hubCards.has(path) ? { hubCard: hubCards.get(path) } : {}),
    id: article.id || '',
    path,
    legacyPaths: [...new Set([
      `/articles/${article.articleCategory || article.product}/${article.slug}`,
      `/articles/${article.product}/${article.slug}`,
    ])],
    serial: article.serial || '',
    urlSlug: article.urlSlug || '',
    primaryKeyword: article.primaryKeyword || '',
    title: article.title || '',
    description: article.description || '',
    answer: content.answer || article.answer || '',
    faq: content.faq || article.faq || [],
    bodySections: content.bodySections || [],
    publicationPolicy: article.publicationPolicy || null,
    productLabel: getArticleSectionRecord(article.section)?.label || article.articleCategory || article.product || '文章',
    productHub: getArticleSectionRecord(article.section)?.product || article.product || article.articleCategory || 'fortune',
    articleCategory: article.articleCategory || article.product || '',
    contentType: 'Article',
    published: article.published || '',
    updated: article.updated || '',
  };
});
// 獨立新文仍以locale table為權威，只在發布彙整投影為prerender page。
for (const record of nativeArticles) {
  const content = buildArticleContent(record.canonicalPath, 'https://www.mysticpantheon.com');
  records.push({
    ...(hubCards.has(record.canonicalPath) ? { hubCard: hubCards.get(record.canonicalPath) } : {}),
    ...record, id: record.articleId, path: record.canonicalPath, legacyPaths: [],
    answer: content.answer, faq: content.faq, bodySections: content.bodySections,
    productLabel: content.productLabel, productHub: record.product,
    htmlLang: content.htmlLang, inLanguage: content.inLanguage, ogLocale: content.ogLocale,
    articleCategory: record.serial.slice(0, record.serial.lastIndexOf('-')), contentType: 'Article',
  });
}
console.log(JSON.stringify(records));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        **formal_runtime.runtime_work_child_transport(),
    )
    return json.loads(result.stdout)


def registry_topics() -> list[dict]:
    script = """
import { listTopicRecords, listArticlesForTopic, getArticlePath } from './app/web/static/article-registry.js';
const records = listTopicRecords().map((topic) => ({
  route: topic.href,
  title: `${topic.label} 相關文章`,
  label: topic.label,
  slug: topic.slug,
  articleCount: topic.articleCount,
  articles: listArticlesForTopic(topic.slug).map((article) => ({
    path: getArticlePath(article),
    title: article.title || '',
  })),
}));
console.log(JSON.stringify(records));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        **formal_runtime.runtime_work_child_transport(),
    )
    return json.loads(result.stdout)


def target_for_route(route: str) -> str:
    return f"seo/{route.strip('/')}/index.html"


def article_category(route: str) -> str:
    parts = route.strip("/").split("/")
    return parts[1] if len(parts) >= 2 else ""


def add_unique_link(links: list[dict[str, str]], href: str, label: str, current_route: str) -> None:
    if not href or href == current_route:
        return
    if any(link["href"] == href for link in links):
        return
    links.append({"href": href, "label": label})


def build_internal_links(article: dict[str, str], articles: list[dict[str, str]]) -> list[dict[str, str]]:
    route_locale = article["route"].strip("/").split("/")[0]
    locale = route_locale if route_locale in {"en", "ja", "ko"} else "zh-Hant"
    def same_locale(item):
        first = item["route"].strip("/").split("/")[0]
        return (first if first in {"en", "ja", "ko"} else "zh-Hant") == locale
    articles = [item for item in articles if same_locale(item)]
    if locale != "zh-Hant":
        prefix = f"/{locale}/articles"
        hub = article.get("product_hub") or "astro"
        links = [{"href": f"{prefix}/{hub}", "label": article["product_label"]}]
        links.extend({"href": item["route"], "label": item["title"]} for item in articles
                     if item["route"] != article["route"])
        latest = {"en": "Latest Articles", "ja": "最新記事", "ko": "최신 글"}[locale]
        return [*links[:8], {"href": prefix, "label": latest}]
    route = article["route"]
    category = article_category(route)
    product_hub = article.get("product_hub") or category
    links: list[dict[str, str]] = []
    add_unique_link(links, f"/articles/{product_hub}", f"{article['product_label']}文章", route)

    same_category = [item for item in articles if article_category(item["route"]) == category]
    current_index = next((index for index, item in enumerate(same_category) if item["route"] == route), -1)
    if current_index > 0:
        previous_article = same_category[current_index - 1]
        add_unique_link(links, previous_article["route"], f"上一篇：{previous_article['title']}", route)
    if 0 <= current_index < len(same_category) - 1:
        next_article = same_category[current_index + 1]
        add_unique_link(links, next_article["route"], f"下一篇：{next_article['title']}", route)

    for related in same_category:
        add_unique_link(links, related["route"], related["title"], route)
        if len([link for link in links if article_category(link["href"]) == category]) >= min(5, max(len(same_category) - 1, 0)):
            break

    same_product = [item for item in articles if item.get("product_hub") == product_hub]
    for related in same_product:
        add_unique_link(links, related["route"], related["title"], route)
        if len(links) >= 8:
            break

    add_unique_link(links, "/articles", "最新文章", route)
    return links[:8]


def build_hub_internal_links(hub_route: str, product: str, articles: list[dict[str, str]]) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    add_unique_link(links, "/articles", "最新文章", hub_route)
    for hub_product, hub in PRODUCT_HUBS.items():
        if hub_product != product:
            add_unique_link(links, f"/articles/{hub_product}", hub["title"], hub_route)

    product_articles = [article for article in articles if article.get("product_hub") == product]
    for article in [*product_articles[:4], *product_articles[-2:]]:
        add_unique_link(links, article["route"], article["title"], hub_route)
        if len(links) >= 10:
            break
    return links[:10]


def build_topic_internal_links(topic: dict) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    add_unique_link(links, "/articles", "最新文章", topic["route"])
    for article in topic["articles"][:12]:
        add_unique_link(links, article["path"], article["title"], topic["route"])
    return links[:12]


def build_hub_visible_links(product: str, articles: list[dict[str, str]]) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    product_articles = [article for article in articles if article.get("product_hub") == product]
    groups: dict[str, list[dict[str, str]]] = {}
    for article in product_articles:
        groups.setdefault(article_category(article["route"]), []).append(article)
    quota = max(1, 12 // max(len(groups), 1))
    selected: list[dict[str, str]] = []
    for items in groups.values():
        head_count = (quota + 1) // 2
        tail_items = items[-(quota // 2):] if quota // 2 else []
        for article in [*items[:head_count], *tail_items]:
            if article not in selected:
                selected.append(article)
    for article in product_articles:
        if article not in selected and len(selected) < 12:
            selected.append(article)
    for article in selected[:12]:
        add_unique_link(links, article["route"], article["title"], f"/articles/{product}")
    return [{**link, "kind": "分類文章"} for link in links]


def build_topic_visible_links(topic: dict) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    for article in topic["articles"][:12]:
        add_unique_link(links, article["path"], article["title"], topic["route"])
    return [{**link, "kind": "相關文章"} for link in links]


def build_prerender_articles() -> list[dict[str, Any]]:
    articles = []
    for record in registry_articles():
        route = record["path"]
        native = record.get("origin") == "native"
        description = record["description"] if native else citability_description(record["description"])
        articles.append(
            {
                **({"hubCard": record["hubCard"]} if "hubCard" in record else {}),
                **({"locale": record["locale"], "origin": "native", "htmlLang": record["htmlLang"],
                    "inLanguage": record["inLanguage"], "ogLocale": record["ogLocale"]} if native else {}),
                "route": route,
                "legacy_routes": [legacy for legacy in record["legacyPaths"] if legacy != route],
                "target": target_for_route(route),
                "title": record["title"],
                "page_title": f"{record['title']} | Pantheon",
                "description": description,
                "canonical": f"{SITE_ORIGIN}{route}",
                "path": route,
                "product": record["articleCategory"] if native else route.split("/")[2],
                "product_label": record["productLabel"],
                "product_hub": record["productHub"],
                "content_type": record["contentType"],
                "id": record["id"],
                "serial": record["serial"],
                "urlSlug": record["urlSlug"],
                "primaryKeyword": record["primaryKeyword"],
                "answer": record["answer"],
                "faq": record["faq"],
                "bodySections": record["bodySections"],
                "publicationPolicy": record["publicationPolicy"],
                "published": record["published"],
                "updated": record["updated"],
            }
        )
    for article in articles:
        article["internal_links"] = build_internal_links(article, articles)
    return articles


def build_prerender_hubs(articles: list[dict[str, str]]) -> list[dict[str, str]]:
    articles = [article for article in articles if article.get("locale", "zh-Hant") == "zh-Hant"]
    hubs = []
    for product, hub in PRODUCT_HUBS.items():
        route = f"/articles/{product}"
        hubs.append(
            {
                "route": route,
                "target": target_for_route(route),
                "title": hub["title"],
                "page_title": f"{hub['title']} | Pantheon",
                "description": citability_description(hub["description"]),
                "canonical": f"{SITE_ORIGIN}{route}",
                "path": route,
                "product": product,
                "product_label": hub["title"].removesuffix("文章"),
                "product_hub": product,
                "content_type": "CollectionPage",
                "internal_links": build_hub_internal_links(route, product, articles),
                "visible_links_type": "product",
                "visible_links_title": "分類文章",
                "visible_links": build_hub_visible_links(product, articles),
            }
        )
    return hubs


def build_prerender_topics() -> list[dict[str, str]]:
    topics = []
    for topic in registry_topics():
        route = topic["route"]
        description = (
            f"整理 Pantheon 中提到 {topic['label']} 的公開文章，收錄 {topic['articleCount']} 篇可延伸閱讀，"
            "方便讀者直接找到相關內容與使用限制。"
        )
        topics.append(
            {
                "route": route,
                "target": target_for_route(route),
                "title": topic["title"],
                "page_title": f"{topic['title']} | Pantheon",
                "description": citability_description(description),
                "canonical": f"{SITE_ORIGIN}{route}",
                "path": route,
                "product": "topics",
                "product_label": "主題",
                "product_hub": "topics",
                "content_type": "CollectionPage",
                "internal_links": build_topic_internal_links(topic),
                "visible_links_type": "topic",
                "visible_links_title": "相關文章",
                "visible_links": build_topic_visible_links(topic),
            }
        )
    return topics


PRERENDER_ARTICLES = build_prerender_articles()
PRERENDER_HUBS = build_prerender_hubs(PRERENDER_ARTICLES)
PRERENDER_TOPICS = build_prerender_topics()
PRERENDER_PAGES = [*PRERENDER_HUBS, *PRERENDER_TOPICS, *PRERENDER_ARTICLES]
PRERENDER_ROUTES = {page["route"]: page["target"] for page in PRERENDER_PAGES}
LEGACY_REDIRECTS_START = "# BEGIN GENERATED LEGACY ARTICLE REDIRECTS"
LEGACY_REDIRECTS_END = "# END GENERATED LEGACY ARTICLE REDIRECTS"
HISTORICAL_LEGACY_ROUTES = {
    "/articles/astro/ascendant-sign-meaning",
    "/articles/astro/birth-chart-astrology",
    "/articles/astro/moon-sign-meaning",
    "/articles/fortune/bazi-meaning",
    "/articles/fortune/birth-chart-meaning",
    "/articles/fortune/career-fortune",
    "/articles/fortune/life-direction",
    "/articles/fortune/ming-gong-meaning",
    "/articles/fortune/spouse-palace-meaning",
    "/articles/fortune/wealth-fortune",
    "/articles/fortune/wealth-palace-meaning",
    "/articles/fortune/ziwei-doushu-meaning",
    "/articles/personality/16-personalities",
    "/articles/personality/enfp-meaning",
    "/articles/personality/infj-meaning",
    "/articles/personality/infp-meaning",
    "/articles/personality/intj-meaning",
    "/articles/personality/mbti-accuracy",
    "/articles/personality/mbti-meaning",
    "/articles/personality/mbti-test",
    "/articles/personality/relationships-stuck",
    "/articles/tarot/death-card-meaning",
    "/articles/tarot/fool-card-meaning",
    "/articles/tarot/love-tarot-questions",
    "/articles/tarot/lovers-card-meaning",
    "/articles/tarot/magician-card-meaning",
    "/articles/tarot/tarot-card-meanings",
    "/articles/tarot/tower-card-meaning",
    "/articles/tarot/upright-reversed",
    "/articles/tarot/world-card-meaning",
}
LEGACY_REDIRECTS = {
    legacy_route: article["route"]
    for article in PRERENDER_ARTICLES
    for legacy_route in article["legacy_routes"]
    if legacy_route in HISTORICAL_LEGACY_ROUTES
}


def update_redirects() -> None:
    lines = REDIRECTS_PATH.read_text(encoding="utf-8").splitlines()
    without_legacy_block: list[str] = []
    in_legacy_block = False
    for line in lines:
        if line == LEGACY_REDIRECTS_START:
            in_legacy_block = True
            continue
        if line == LEGACY_REDIRECTS_END:
            in_legacy_block = False
            continue
        if not in_legacy_block:
            without_legacy_block.append(line)

    generated_legacy_redirects = [f"{source} {target} 301" for source, target in LEGACY_REDIRECTS.items()]
    # 只替已生成的native頁加靜態exact規則；舊翻譯仍沿原fallback。
    native_routes = {str(article["route"]) for article in PRERENDER_ARTICLES if article.get("origin") == "native"}
    filtered = [
        line
        for line in without_legacy_block
        if not (
            (line.startswith("/articles/") and " /seo/articles/" in line)
            or (line.startswith("/topics/") and " /seo/topics/" in line)
            or line in {ARTICLE_PRERENDER_REWRITE, TOPIC_PRERENDER_REWRITE}
            or (line.split(maxsplit=1)[0] in native_routes if line.strip() else False)
        )
    ]
    native_insert_at = next((index for index, line in enumerate(filtered)
                             if any(line.startswith(f"/{locale}/articles/* ") for locale in ("en", "ja", "ko"))),
                            filtered.index("/articles /articles 200"))
    filtered[native_insert_at:native_insert_at] = [f"{route} /seo{route}/ 200" for route in sorted(native_routes)]
    insert_at = filtered.index("/articles /articles 200")
    generated = [
        LEGACY_REDIRECTS_START,
        *generated_legacy_redirects,
        LEGACY_REDIRECTS_END,
        # Cloudflare Pages 最多只接受 100 條 dynamic redirects。逐篇 200 rewrite
        # 會讓後段文章落入 noindex fallback；兩條 splat 規則可涵蓋全部預渲染頁。
        ARTICLE_PRERENDER_REWRITE,
        TOPIC_PRERENDER_REWRITE,
    ]
    next_lines = filtered[:insert_at] + generated + filtered[insert_at:]
    REDIRECTS_PATH.write_text("\n".join(next_lines) + "\n", encoding="utf-8")


def update_sitemap() -> None:
    routes = [
        "/articles",
        *(page["route"] for page in PRERENDER_HUBS),
        *(page["route"] for page in PRERENDER_ARTICLES),
        *(page["route"] for page in PRERENDER_TOPICS),
    ]
    unique_routes = list(dict.fromkeys(routes))
    article_lastmods = {article["route"]: article["updated"] for article in PRERENDER_ARTICLES}
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for route in unique_routes:
        lines.extend(["  <url>", f"    <loc>{SITE_ORIGIN}{route}</loc>"])
        if lastmod := article_lastmods.get(route):
            lines.append(f"    <lastmod>{lastmod}</lastmod>")
        lines.append("  </url>")
    for locale_hub in (
        "/en/articles", "/ja/articles", "/ko/articles",
        *(f"/{loc}/articles/{prod}" for loc in ("en", "ja", "ko") for prod in ("fortune", "personality", "tarot", "astro")),
    ):
        if locale_hub not in unique_routes:
            lines.extend(["  <url>", f"    <loc>{SITE_ORIGIN}{locale_hub}</loc>", "  </url>"])
    lines.append("</urlset>")
    SITEMAP_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _json_script(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


def _replace_section(markup: str, data_attribute: str, replacement: str) -> str:
    pattern = rf'<section\b[^>]*\b{re.escape(data_attribute)}\b[^>]*>.*?</section>'
    updated, count = re.subn(pattern, lambda _: replacement, markup, count=1, flags=re.S)
    if count != 1:
        raise ValueError(f"prerender section marker missing: {data_attribute}")
    return updated


def render_article_specific_shell(article: dict[str, Any]) -> str:
    """把 answer、正文與文章專屬 FAQ 放進 initial HTML，不依賴 hydration。"""
    markup = render_article_shell_from_meta(article).body.decode("utf-8")
    policy = pipeline.load_article_publication_policy()
    identity = policy["identity"]
    author_name = html.escape(identity["author_name"], quote=False)
    author_url = html.escape(identity["author_url"], quote=True)
    author_id = identity["author_id"]
    markup = re.sub(
        r'<span data-article-author>.*?</span>',
        f'<span data-article-author><a href="{author_url}">{author_name}</a></span>',
        markup,
        count=1,
        flags=re.S,
    )

    answer_markup = (
        '<section class="article-answer-summary ui-panel" aria-label="重點答案" data-answer-summary>'
        "<h2>重點答案</h2>"
        f'<p data-answer-text>{html.escape(str(article["answer"]), quote=False)}</p>'
        "</section>"
    )
    markup = _replace_section(markup, "data-answer-summary", answer_markup)
    body_rows = []
    for section in article["bodySections"]:
        body_rows.append(f"<h2>{html.escape(str(section['heading']), quote=False)}</h2>")
        body_rows.extend(
            f"<p>{html.escape(str(paragraph), quote=False)}</p>"
            for paragraph in section["paragraphs"]
        )
    body_markup = (
        '<section class="article-body" aria-label="文章內容" data-article-body>'
        f"{''.join(body_rows)}"
        "</section>"
    )
    markup = _replace_section(markup, "data-article-body", body_markup)
    faq_rows = [
        "<details>"
        f"<summary>{html.escape(str(item['question']), quote=False)}</summary>"
        f"<p>{html.escape(str(item['answer']), quote=False)}</p>"
        "</details>"
        for item in article["faq"]
    ]
    faq_markup = (
        '<section class="article-faq ui-panel" aria-label="常見問題" data-article-faq>'
        "<h2>常見問題</h2>"
        f"{''.join(faq_rows)}"
        "</section>"
    )
    markup = _replace_section(markup, "data-article-faq", faq_markup)

    main_jsonld: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": article["title"],
        "description": article["description"],
        "inLanguage": article.get("inLanguage", "zh-Hant-TW"),
        "url": article["canonical"],
        "mainEntityOfPage": article["canonical"],
        "image": f"{SITE_ORIGIN}/static/pantheon-orb-alpha-poster.webp",
        "author": {
            "@type": "Organization",
            "name": identity["author_name"],
            "url": identity["author_url"],
            "@id": author_id,
        },
        "publisher": {"@id": f"{SITE_ORIGIN}/#organization"},
        "isPartOf": {"@id": f"{SITE_ORIGIN}/#website"},
        "articleSection": article["product_label"],
        "articleBody": "\n".join(
            str(paragraph)
            for section in article["bodySections"]
            for paragraph in section["paragraphs"]
        ),
    }
    if article.get("published"):
        main_jsonld["datePublished"] = article["published"]
    if article.get("updated"):
        main_jsonld["dateModified"] = article["updated"]
    faq_jsonld = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": item["question"],
                "acceptedAnswer": {"@type": "Answer", "text": item["answer"]},
            }
            for item in article["faq"]
        ],
    }
    markup = re.sub(
        r'(<script type="application/ld\+json" id="article-jsonld">).*?(</script>)',
        lambda match: f"{match.group(1)}{_json_script(main_jsonld)}{match.group(2)}",
        markup,
        count=1,
        flags=re.S,
    )
    markup = re.sub(
        r'(<script type="application/ld\+json" id="faq-jsonld">).*?(</script>)',
        lambda match: f"{match.group(1)}{_json_script(faq_jsonld)}{match.group(2)}",
        markup,
        count=1,
        flags=re.S,
    )
    if article.get("published"):
        markup = re.sub(
            r'(<meta property="article:published_time" content=")[^"]*(" />)',
            lambda match: f"{match.group(1)}{html.escape(str(article['published']), quote=True)}{match.group(2)}",
            markup,
            count=1,
        )
    else:
        markup = re.sub(
            r'\s*<meta property="article:published_time"[^>]*>',
            "",
            markup,
            count=1,
        )
    if not article.get("updated"):
        markup = re.sub(
            r"<span><span data-article-updated-label>[^<]*</span><time\b[^>]*data-article-updated[^>]*>.*?</time></span>",
            '<span data-article-date-missing>更新日期待真實資料補齊</span>',
            markup,
            count=1,
            flags=re.S,
        )
        markup = re.sub(
            r'\s*<meta property="article:modified_time"[^>]*>',
            "",
            markup,
            count=1,
        )
    return markup


def prerender_artifact_findings(
    article: dict[str, Any],
    markup: str,
    *,
    mode: str | None = None,
    reference_articles: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    policy_mode = mode
    if policy_mode is None:
        change_type = (
            article.get("publicationPolicy") or {}
        ).get("changeType")
        policy_mode = (
            "rewrite_existing_body"
            if change_type == "substantive_rewrite"
            else "create"
        )
    if policy_mode not in {"create", "rewrite_existing_body"}:
        raise ValueError(f"unsupported prerender policy mode: {policy_mode}")
    findings = pipeline.article_publication_policy_findings(
        article,
        mode=policy_mode,
        reference_articles=reference_articles,
    )
    article_id = str(article["id"])

    def add(code: str, message: str) -> None:
        findings.append(pipeline._policy_finding(article_id, code, message))

    if "這篇文章會先回答核心問題" in markup or "最新文章會把命盤" in markup:
        add("initial_html_complete", "initial HTML 仍含通用 placeholder")
    if html.escape(str(article["answer"]), quote=False) not in markup:
        add("initial_html_complete", "answer 未出現在 initial HTML")
    for section in article["bodySections"]:
        for paragraph in section["paragraphs"]:
            if html.escape(str(paragraph), quote=False) not in markup:
                add("initial_html_complete", "重要正文未完整出現在 initial HTML")
                break
    article_match = re.search(
        r'<script type="application/ld\+json" id="article-jsonld">(.*?)</script>',
        markup,
        flags=re.S,
    )
    faq_match = re.search(
        r'<script type="application/ld\+json" id="faq-jsonld">(.*?)</script>',
        markup,
        flags=re.S,
    )
    if not article_match or not faq_match:
        add("structured_visible_match", "Article/FAQ JSON-LD 缺失")
        return findings
    try:
        article_jsonld = json.loads(article_match.group(1))
        faq_jsonld = json.loads(faq_match.group(1))
    except json.JSONDecodeError:
        add("structured_visible_match", "Article/FAQ JSON-LD 不是有效 JSON")
        return findings
    if article_jsonld.get("url") != article["canonical"] or article_jsonld.get("mainEntityOfPage") != article["canonical"]:
        add("canonical_jsonld_consistency", "Article JSON-LD URL 與 canonical 不一致")
    expected_author = pipeline.load_article_publication_policy()["identity"]
    author = article_jsonld.get("author") or {}
    if (
        author.get("name") != expected_author["author_name"]
        or author.get("url") != expected_author["author_url"]
        or author.get("@id") != expected_author["author_id"]
        or expected_author["author_name"] not in markup
    ):
        add("author_visible_jsonld_match", "可見署名與 Article JSON-LD author identity 不一致")
    actual_faq = [
        {
            "question": item.get("name"),
            "answer": (item.get("acceptedAnswer") or {}).get("text"),
        }
        for item in faq_jsonld.get("mainEntity") or []
    ]
    expected_faq = [
        {"question": item["question"], "answer": item["answer"]}
        for item in article["faq"]
    ]
    if actual_faq != expected_faq:
        add("faq_visible_jsonld_match", "FAQ JSON-LD 數量或內容與文章 FAQ 不一致")
    for item in expected_faq:
        if (
            html.escape(str(item["question"]), quote=False) not in markup
            or html.escape(str(item["answer"]), quote=False) not in markup
        ):
            add("faq_visible_jsonld_match", "FAQ JSON-LD 內容未全部顯示於 initial HTML")
            break
    if not article.get("published") and "datePublished" in article_jsonld:
        add("truthful_dates", "缺 published 資料時不得輸出 fallback datePublished")
    if not article.get("updated") and "dateModified" in article_jsonld:
        add("truthful_dates", "缺 updated 資料時不得輸出 fallback dateModified")
    return findings


def build_policy_v2_audit(articles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    inventory = PRERENDER_ARTICLES if articles is None else articles
    ids = [(str(article.get("locale") or "zh-TW"), str(article["id"])) for article in inventory]
    routes = [str(article["route"]) for article in inventory]
    id_counts = Counter(ids)
    route_counts = Counter(routes)
    sitemap_text = SITEMAP_PATH.read_text(encoding="utf-8") if SITEMAP_PATH.is_file() else ""
    migration: list[dict[str, Any]] = []
    failure_counts: dict[str, int] = {}
    artifact_hashes: list[str | None] = []
    compliant = 0
    canonical_routes = set(routes)
    for inventory_index, article in enumerate(inventory):
        article_id = str(article["id"])
        artifact_path = WEB_DIR / str(article["target"])
        artifact_exists = artifact_path.is_file()
        markup = artifact_path.read_text(encoding="utf-8") if artifact_exists else ""
        artifact_hashes.append(
            hashlib.sha256(markup.encode("utf-8")).hexdigest()
            if artifact_exists
            else None
        )
        findings = pipeline.required_policy_findings(
            prerender_artifact_findings(
                article,
                markup,
                reference_articles=inventory,
            )
        )
        if not artifact_exists:
            findings.append(
                pipeline._policy_finding(
                    article_id,
                    "initial_html_artifact_missing",
                    f"initial HTML artifact 缺檔：{article['target']}",
                )
            )
        if id_counts[(str(article.get("locale") or "zh-TW"), article_id)] > 1:
            findings.append(
                pipeline._policy_finding(
                    article_id,
                    "unique_identity",
                    f"article id 在同語系 inventory 重複 {id_counts[(str(article.get('locale') or 'zh-TW'), article_id)]} 次",
                )
            )
        route = str(article["route"])
        if route_counts[route] > 1:
            findings.append(
                pipeline._policy_finding(
                    article_id,
                    "canonical_consistency",
                    f"article route 在 inventory 重複 {route_counts[route]} 次",
                )
            )
        if f"<loc>{article['canonical']}</loc>" not in sitemap_text:
            findings.append(
                pipeline._policy_finding(
                    str(article["id"]),
                    "canonical_sitemap_consistency",
                    "canonical 未出現在 sitemap",
                )
            )
        sitemap_entry = re.search(
            rf"<url>\s*<loc>{re.escape(str(article['canonical']))}</loc>(.*?)</url>",
            sitemap_text,
            flags=re.S,
        )
        sitemap_lastmod = (
            re.search(r"<lastmod>([^<]+)</lastmod>", sitemap_entry.group(1))
            if sitemap_entry
            else None
        )
        if not article.get("updated") and sitemap_lastmod:
            findings.append(
                pipeline._policy_finding(
                    str(article["id"]),
                    "truthful_dates",
                    "缺真實 updated 的舊文 sitemap 不得保留 fallback lastmod",
                )
            )
        if (
            article.get("updated")
            and sitemap_lastmod
            and sitemap_lastmod.group(1) != str(article["updated"])
        ):
            findings.append(
                pipeline._policy_finding(
                    str(article["id"]),
                    "canonical_sitemap_consistency",
                    "sitemap lastmod 與文章 updated 不一致",
                )
            )
        for link in article.get("internal_links") or []:
            href = str(link.get("href") or "")
            if href.startswith("/articles/") and href.count("/") >= 3 and href not in canonical_routes:
                findings.append(
                    pipeline._policy_finding(
                        str(article["id"]),
                        "canonical_internal_link_consistency",
                        f"站內連結不是已知 canonical route：{href}",
                    )
                )
                break
        if findings:
            codes = sorted({str(finding["code"]) for finding in findings})
            migration.append(
                {
                    "inventory_index": inventory_index,
                    "article_id": article["id"],
                    "route": article["route"],
                    "failure_codes": codes,
                }
            )
            for code in codes:
                failure_counts[code] = failure_counts.get(code, 0) + 1
        else:
            compliant += 1
    input_hash = hashlib.sha256(
        pipeline.compact_json_bytes(
            {
                "policy": pipeline.load_article_publication_policy(),
                "sitemap_sha256": hashlib.sha256(
                    sitemap_text.encode("utf-8")
                ).hexdigest(),
                "inventory": [
                    {
                        "inventory_index": index,
                        "id": article["id"],
                        "route": article["route"],
                        "published": article["published"],
                        "updated": article["updated"],
                        "publicationPolicy": article["publicationPolicy"],
                        "bodySections": article["bodySections"],
                        "artifact_sha256": artifact_hashes[index],
                    }
                    for index, article in enumerate(inventory)
                ],
            }
        )
    ).hexdigest()
    return {
        "policy_version": pipeline.publication_policy_version(),
        "validator_result": "PASS" if not migration else "MIGRATION_REQUIRED",
        "audit_mode": "read_only",
        "article_count": len(inventory),
        "compliant_count": compliant,
        "migration_count": len(migration),
        "failure_code_counts": dict(sorted(failure_counts.items())),
        "input_hash": input_hash,
        "migration_queue": migration,
        "measured_not_locally_proven": pipeline.load_article_publication_policy()["measured"],
    }


def prerender(
    *,
    required_article_modes: dict[str, str] | None = None,
    required_article_ids: set[str] | None = None,
) -> list[Path]:
    modes = dict(required_article_modes or {})
    for article_id in required_article_ids or set():
        modes.setdefault(article_id, "create")
    required_ids = set(modes)
    seen_required_ids: set[str] = set()
    written: list[Path] = []
    for page in PRERENDER_PAGES:
        target = page["target"]
        output_path = WEB_DIR / target
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if page["content_type"] == "Article":
            markup = render_article_specific_shell(page)
            # 新caller用完整route；舊ID只指原中文頁，不把模式套到同ID外語頁。
            key = (str(page["route"]) if str(page["route"]) in required_ids else
                   str(page["id"]) if page.get("locale", "zh-TW") == "zh-TW" and str(page["id"]) in required_ids else None)
            if key is not None:
                seen_required_ids.add(key)
                findings = pipeline.required_policy_findings(
                    prerender_artifact_findings(
                        page,
                        markup,
                        mode=modes[key],
                    )
                )
                if findings:
                    codes = ",".join(sorted({str(finding["code"]) for finding in findings}))
                    raise ValueError(f"policy v2 prerender acceptance blocked {page['id']}: {codes}")
        else:
            markup = render_article_shell_from_meta(page).body.decode("utf-8")
        output_path.write_text(markup, encoding="utf-8")
        written.append(output_path)
    missing_ids = sorted(required_ids - seen_required_ids)
    if missing_ids:
        raise ValueError(
            "policy v2 prerender acceptance missing required article ids: "
            + ",".join(missing_ids)
        )
    update_redirects()
    update_sitemap()
    written.append(update_articles_hub_cards())
    if PRERENDER_PAGES:
        written.extend(update_locale_articles_hubs())
        written.extend(update_product_articles_hubs())
    return written


ARTICLE_HUB_CARDS_START = "<!-- BEGIN GENERATED ARTICLE HUB CARDS -->"
ARTICLE_HUB_CARDS_END = "<!-- END GENERATED ARTICLE HUB CARDS -->"


def update_articles_hub_cards() -> Path:
    cards = sorted(
        (article["hubCard"] for article in PRERENDER_ARTICLES
         if "hubCard" in article and article.get("locale", "zh-Hant") == "zh-Hant"),
        key=lambda card: card["position"],
    )
    rendered = []
    for card in cards:
        escaped = {key: html.escape(str(value), quote=True) for key, value in card.items()}
        rendered.append(
            f'<a class="home-article-card" href="{escaped["path"]}" '
            f'data-product-theme="{escaped["product"]}" data-theme-glyph="{escaped["themeGlyph"]}">'
            '<div class="home-article-meta">'
            f'<span class="home-article-serial">{escaped["serial"]}</span>'
            f'<span class="home-article-product">{escaped["productLabel"]}</span>'
            f'<span class="home-article-keyword">{escaped["primaryKeyword"]}</span>'
            f'</div><strong>{escaped["title"]}</strong><p>{escaped["description"]}</p></a>'
        )
    path = WEB_DIR / "articles.html"
    original = path.read_text(encoding="utf-8")
    pattern = re.escape(ARTICLE_HUB_CARDS_START) + r".*?" + re.escape(ARTICLE_HUB_CARDS_END)
    replacement = ARTICLE_HUB_CARDS_START + "\n" + "\n".join(rendered) + "\n" + ARTICLE_HUB_CARDS_END
    updated, count = re.subn(pattern, lambda _: replacement, original, flags=re.S)
    if count != 1:
        raise ValueError("article hub cards marker missing or duplicated")
    if updated != original:
        path.write_text(updated, encoding="utf-8")
    return path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--required-article-id", action="append", default=[])
    parser.add_argument("--required-article-mode", action="append", default=[])
    parser.add_argument("--policy-failure-output", type=Path)
    parser.add_argument("--audit-output", type=Path)
    parser.add_argument("--audit-only", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.audit_output:
        audit = build_policy_v2_audit()
        args.audit_output.parent.mkdir(parents=True, exist_ok=True)
        args.audit_output.write_text(
            json.dumps(audit, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if args.audit_only:
            print(args.audit_output)
            return
    required_modes = {
        str(article_id): "create"
        for article_id in args.required_article_id
    }
    for value in args.required_article_mode:
        article_id, separator, mode = str(value).partition("=")
        if (
            not separator
            or not article_id
            or mode not in {"create", "rewrite_existing_body"}
        ):
            raise ValueError(
                "--required-article-mode must use "
                "ARTICLE_ID_OR_ROUTE=create|rewrite_existing_body"
            )
        required_modes[article_id] = mode
    try:
        for output_path in prerender(required_article_modes=required_modes):
            print(output_path)
    except ValueError as error:
        match = re.search(
            r"policy v2 prerender acceptance blocked ([^:]+): ([a-z0-9_,]+)",
            str(error),
        )
        missing_match = re.search(
            r"policy v2 prerender acceptance missing required article ids: (.+)",
            str(error),
        )
        if args.policy_failure_output and (match or missing_match):
            article_ids = (
                [match.group(1)]
                if match
                else [
                    article_id
                    for article_id in missing_match.group(1).split(",")
                    if article_id
                ]
            )
            failure_codes = (
                sorted(set(match.group(2).split(",")))
                if match
                else ["initial_html_artifact_missing"]
            )
            pipeline.write_json(
                args.policy_failure_output,
                {
                    "policy_version": pipeline.publication_policy_version(),
                    "validator_result": "FAIL",
                    "article_ids": article_ids,
                    "failure_codes": failure_codes,
                },
            )
        raise


def _locale_hub_cards_by_locale() -> dict[str, list[dict[str, Any]]]:
    """依各語系獨立挑選最新 12 篇本地化文章卡片。"""
    script = """
import { listArticleRecords, getArticlePath, getProductThemeRecord } from './app/web/static/article-registry.js';
import { createArticleContentBatch } from './app/web/static/article-meta.js';
import { listArticleLocaleRecords, localizedArticlePath } from './app/web/static/article-locales.js';
import { projectArticleHubCards } from './app/web/static/articles.js';
const zhById = new Map(listArticleRecords().map((item) => [item.id, item]));
const localeRecords = listArticleLocaleRecords();
const buildContent = createArticleContentBatch();
const productLabels = {
  en: { fortune: 'Fortune', personality: 'Personality', tarot: 'Tarot', astro: 'Astrology' },
  ja: { fortune: '命盤', personality: '性格', tarot: 'タロット', astro: '星座' },
  ko: { fortune: '사주', personality: '성격', tarot: '타로', astro: '별자리' },
};
const out = {};
for (const locale of ['en', 'ja', 'ko']) {
  const pool = localeRecords
    .filter((record) => record.locale === locale)
    .map((record) => {
      const base = zhById.get(record.articleId) || {};
      const path = record.canonicalPath || localizedArticlePath(record.sourcePath || getArticlePath(base), locale);
      return {
        ...base,
        ...record,
        path,
        product: record.product || base.product || 'fortune',
        serial: record.serial || base.serial || '',
        primaryKeyword: record.primaryKeyword || '',
        title: record.title || '',
        description: record.description || '',
        updated: record.updated || base.updated || '',
        published: record.published || base.published || '',
      };
    });
  out[locale] = projectArticleHubCards(pool, {
    getArticlePath: (record) => record.path,
    getProductThemeRecord,
  }).map((card) => {
    const built = buildContent(card.path, 'https://www.mysticpantheon.com');
    const localizedProductLabel = productLabels[locale][card.product] || card.productLabel;
    return {
      ...card,
      title: built.title || card.title,
      description: built.description || card.description,
      primaryKeyword: built.primaryKeyword || card.primaryKeyword || localizedProductLabel,
      productLabel: localizedProductLabel,
    };
  });
}
console.log(JSON.stringify(out));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        **formal_runtime.runtime_work_child_transport(),
    )
    return json.loads(result.stdout)


def _render_hub_cards_html(cards: list[dict[str, Any]]) -> str:
    rendered = []
    for card in cards:
        escaped = {key: html.escape(str(value), quote=True) for key, value in card.items()}
        rendered.append(
            f'<a class="home-article-card" href="{escaped["path"]}" '
            f'data-product-theme="{escaped["product"]}" data-theme-glyph="{escaped["themeGlyph"]}">'
            '<div class="home-article-meta">'
            f'<span class="home-article-serial">{escaped["serial"]}</span>'
            f'<span class="home-article-product">{escaped["productLabel"]}</span>'
            f'<span class="home-article-keyword">{escaped["primaryKeyword"]}</span>'
            f'</div><strong>{escaped["title"]}</strong><p>{escaped["description"]}</p></a>'
        )
    return ARTICLE_HUB_CARDS_START + "\n" + "\n".join(rendered) + "\n" + ARTICLE_HUB_CARDS_END


def update_locale_articles_hubs() -> list[Path]:
    """為 en/ja/ko 產生各自的最新文章首頁，維持與中文首頁一致的版面與 12 張卡片。"""
    locale_meta = {
        "en": {
            "title": "Latest Articles | Pantheon",
            "heading": "Latest Articles",
            "eyebrow": "Latest",
            "description": "Explore Pantheon's latest articles on MBTI personality, tarot meanings, fortune charts, and astrology.",
            "og_locale": "en_US",
            "lang_aria": "Language",
            "nav_aria": "Main sections",
            "breadcrumb_aria": "Breadcrumb",
            "topics": {"fortune": "Fortune", "personality": "Personality", "tarot": "Tarot", "astro": "Astrology"},
            "hero_eyebrow": "Popular Questions",
            "hero_line1": "Stuck on love, work, or relationships?",
            "hero_line2": "Start from your actual question",
            "hero_desc": "When you are weighing a relationship, career move, or interpersonal tension, start with a concrete question. MBTI, tarot, and birth charts are placed back into real-life context.",
            "hero_actions_aria": "Article topics",
            "aside_aria": "Quick article shortcuts",
            "visual_aria": "Five colored rune ribbons orbiting a golden core",
            "aside_heading": "Where to start",
            "aside_nav_aria": "Popular article shortcuts",
            "aside_note": "Each guide separates real-life clues from what cannot be concluded directly, without treating labels as answers.",
            "hub_aria": "Article topic hubs",
            "hub_descs": {
                "fortune": "Organizing work, wealth, and security when things feel stuck",
                "personality": "Exhausting dynamics, communication friction, and self-doubt",
                "tarot": "Mixed signals, reconciliation, waiting, and next steps",
                "astro": "Emotional security, affection styles, and relationship needs",
            },
            "trust_kicker": "Editorial & Trust Info",
            "trust_title": "About Pantheon Articles",
            "author_line": "Author: Pantheon Editorial. Published: ",
            "updated_sep": "; Last updated: ",
            "policy_line": "Editorial Policy: Every article outlines verifiable situational clues, limits of use, and what cannot be concluded directly; public articles do not guarantee relationship, career, financial, or life outcomes.",
            "trust_nav_aria": "Pantheon trust links",
            "about_link": "About Pantheon",
            "policy_link": "Editorial Policy",
            "contact_link": "Contact Pantheon",
            "schema_link": "Schema.org Article Reference",
        },
        "ja": {
            "title": "最新記事 | Pantheon",
            "heading": "最新記事",
            "eyebrow": "Latest",
            "description": "Pantheon の最新記事一覧。MBTI・性格診断、タロット、命盤、星座占いのテーマを分かりやすく整理しています。",
            "og_locale": "ja_JP",
            "lang_aria": "言語",
            "nav_aria": "主要ページ",
            "breadcrumb_aria": "パンくずリスト",
            "topics": {"fortune": "命盤", "personality": "性格", "tarot": "タロット", "astro": "星座"},
            "hero_eyebrow": "よくある悩み",
            "hero_line1": "恋愛・仕事・人間関係で行き詰まったら",
            "hero_line2": "まずは目の前の悩みから整理する",
            "hero_desc": "恋愛の迷い、転職の判断、人間関係のすれ違いを具体的な状況から紐解きます。MBTI やタロット、命盤も現実の文脈に結びつけて分かりやすく解説します。",
            "hero_actions_aria": "記事テーマ",
            "aside_aria": "記事ショートカット",
            "visual_aria": "黄金の核を囲んでゆっくり回転する5色のルーンリボン",
            "aside_heading": "まず読むなら",
            "aside_nav_aria": "人気記事ショートカット",
            "aside_note": "各記事では確認できる現実の手がかりと、直接結論づけられない限界を整理し、用語を答えにしません。",
            "hub_aria": "記事テーマ入口",
            "hub_descs": {
                "fortune": "仕事・お金・安心感が揺らぐときの整理法",
                "personality": "付き合いの疲れ、すれ違い、自己疑念の読み解き",
                "tarot": "曖昧な関係、復縁、待ち時間、次の一歩",
                "astro": "心の安心感、好意の示し方、関係で求めるもの",
            },
            "trust_kicker": "コンテンツ信頼情報",
            "trust_title": "Pantheon 記事について",
            "author_line": "著者：Pantheon 編集部。公開日：",
            "updated_sep": "／最終更新：",
            "policy_line": "編集方針：すべての記事で確認できる状況の手がかり、利用上の限界、直接断定できない点を明記しています。公開記事は恋愛・仕事・金運・人生の結果を保証しません。",
            "trust_nav_aria": "Pantheon 信頼情報リンク",
            "about_link": "Pantheon について",
            "policy_link": "編集方針",
            "contact_link": "お問い合わせ",
            "schema_link": "Schema.org Article リファレンス",
        },
        "ko": {
            "title": "최신 글 | Pantheon",
            "heading": "최신 글",
            "eyebrow": "Latest",
            "description": "Pantheon의 최신 글 모음입니다. MBTI 성격, 타로 카드, 사주 명반, 별자리 주제를 쉽게 정리했습니다.",
            "og_locale": "ko_KR",
            "lang_aria": "언어",
            "nav_aria": "주요 페이지",
            "breadcrumb_aria": "탐색 경로",
            "topics": {"fortune": "사주", "personality": "성격", "tarot": "타로", "astro": "별자리"},
            "hero_eyebrow": "자주 묻는 고민",
            "hero_line1": "연애·일·대인관계가 막힐 때",
            "hero_line2": "지금 내 질문부터 시작하세요",
            "hero_desc": "연애를 어떻게 해야 할지, 이직을 고민해야 할지, 관계가 왜 막히는지 실제 고민에서 출발해 글을 찾아보세요. MBTI, 타로, 명반도 현실 맥락 속에서 알기 쉽게 설명합니다.",
            "hero_actions_aria": "글 주제",
            "aside_aria": "주제 바로가기",
            "visual_aria": "황금빛 중심을 감싸며 천천히 회전하는 다섯 빛깔 룬 리본",
            "aside_heading": "먼저 볼 질문",
            "aside_nav_aria": "인기 글 바로가기",
            "aside_note": "각 글은 확인할 수 있는 현실 단서와 성급히 단정할 수 없는 한계를 먼저 구분하며, 도구 용어를 곧바로 답으로 삼지 않습니다.",
            "hub_aria": "글 주제 입구",
            "hub_descs": {
                "fortune": "일·재물·안정감이 흔들릴 때 정리하는 법",
                "personality": "지치는 관계, 소통 막힘, 자기 의심 다루기",
                "tarot": "애매한 관계, 재회, 기다림과 다음 선택",
                "astro": "정서적 안정감, 호감 표현 방식과 관계 욕구",
            },
            "trust_kicker": "콘텐츠 신뢰 정보",
            "trust_title": "Pantheon 글 안내",
            "author_line": "작성: Pantheon 편집부. 발행일: ",
            "updated_sep": " · 최종 수정: ",
            "policy_line": "편집 원칙: 모든 글은 확인 가능한 상황 단서, 활용 한계, 직접 단정할 수 없는 지점을 먼저 설명합니다. 공개 글은 연애·직장·재물·인생 결과를 보장하지 않습니다.",
            "trust_nav_aria": "Pantheon 신뢰 링크",
            "about_link": "Pantheon 소개",
            "policy_link": "편집 원칙",
            "contact_link": "문의하기",
            "schema_link": "Schema.org Article 참고",
        },
    }
    locale_labels = [("zh-Hant", "繁體中文", "/articles"), ("en", "English", "/en/articles"),
                     ("ja", "日本語", "/ja/articles"), ("ko", "한국어", "/ko/articles")]
    template = (WEB_DIR / "articles.html").read_text(encoding="utf-8")
    cards_by_locale = _locale_hub_cards_by_locale()
    pattern = re.escape(ARTICLE_HUB_CARDS_START) + r".*?" + re.escape(ARTICLE_HUB_CARDS_END)
    written: list[Path] = []
    for locale, meta in locale_meta.items():
        switcher_parts = []
        for code, label, href in locale_labels:
            if code == locale:
                switcher_parts.append(
                    f'<span class="is-current" aria-current="page" lang="{code}" data-locale="{code}">{label}</span>'
                )
            else:
                switcher_parts.append(
                    f'<a href="{href}" hreflang="{code}" lang="{code}" data-locale="{code}">{label}</a>'
                )
        switcher_html = (
            f'<div class="article-language-switcher" role="group" aria-label="{html.escape(meta["lang_aria"], quote=True)}" data-language-switcher>'
            + "".join(switcher_parts)
            + "</div>"
        )
        nav_html = (
            f'<nav class="topbar-actions ui-actions" aria-label="{html.escape(meta["nav_aria"], quote=True)}">\n'
            + "\n".join(
                f'          <a class="secondary-link ui-button ui-button-secondary" href="/{locale}/articles/{key}">{html.escape(label)}</a>'
                for key, label in meta["topics"].items()
            )
            + "\n        </nav>"
        )
        collection_ld = json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "CollectionPage",
                "name": meta["heading"],
                "description": meta["description"],
                "inLanguage": locale,
                "url": f"{SITE_ORIGIN}/{locale}/articles",
            },
            ensure_ascii=False,
        )
        page = template
        page = page.replace('<html lang="zh-Hant">', f'<html lang="{locale}">', 1)
        page = re.sub(r"<title>.*?</title>", f'<title>{html.escape(meta["title"])}</title>', page, count=1, flags=re.S)
        page = re.sub(
            r'<meta name="description" content="[^"]*" />',
            f'<meta name="description" content="{html.escape(meta["description"], quote=True)}" />',
            page,
            count=1,
        )
        page = re.sub(
            r'<meta property="og:title" content="[^"]*" />',
            f'<meta property="og:title" content="{html.escape(meta["title"], quote=True)}" />',
            page,
            count=1,
        )
        page = re.sub(
            r'<meta property="og:description" content="[^"]*" />',
            f'<meta property="og:description" content="{html.escape(meta["description"], quote=True)}" />',
            page,
            count=1,
        )
        page = page.replace(
            f'<meta property="og:url" content="{SITE_ORIGIN}/articles" />',
            f'<meta property="og:url" content="{SITE_ORIGIN}/{locale}/articles" />',
            1,
        )
        page = page.replace('<meta property="og:locale" content="zh_TW" />', f'<meta property="og:locale" content="{meta["og_locale"]}" />', 1)
        page = re.sub(
            r'<meta name="twitter:title" content="[^"]*" />',
            f'<meta name="twitter:title" content="{html.escape(meta["title"], quote=True)}" />',
            page,
            count=1,
        )
        page = re.sub(
            r'<meta name="twitter:description" content="[^"]*" />',
            f'<meta name="twitter:description" content="{html.escape(meta["description"], quote=True)}" />',
            page,
            count=1,
        )
        page = page.replace(
            f'<link rel="canonical" href="{SITE_ORIGIN}/articles" />',
            f'<link rel="canonical" href="{SITE_ORIGIN}/{locale}/articles" />',
            1,
        )
        page = page.replace("</head>", f'  <script type="application/ld+json" id="article-jsonld">{collection_ld}</script>\n</head>', 1)
        page = re.sub(
            r'<div class="article-language-switcher"[^>]*data-language-switcher>.*?</div>',
            lambda _: switcher_html,
            page,
            count=1,
            flags=re.S,
        )
        page = page.replace("<h1>最新文章</h1>", f'<h1>{html.escape(meta["heading"])}</h1>', 1)
        page = re.sub(
            r'<nav class="topbar-actions ui-actions"[^>]*>.*?</nav>',
            lambda _: nav_html,
            page,
            count=1,
            flags=re.S,
        )
        page = page.replace(
            '<nav class="articles-hub-breadcrumb ui-breadcrumb" aria-label="麵包屑">\n        <a href="/articles">Pantheon</a>\n        <span aria-hidden="true">/</span>\n        <a href="/articles">最新文章</a>\n      </nav>',
            f'<nav class="articles-hub-breadcrumb ui-breadcrumb" aria-label="{html.escape(meta["breadcrumb_aria"], quote=True)}">\n        <a href="/{locale}/articles">Pantheon</a>\n        <span aria-hidden="true">/</span>\n        <a href="/{locale}/articles">{html.escape(meta["heading"])}</a>\n      </nav>',
            1,
        )
        page = page.replace(
            '<h2 id="latest-articles-title">最新文章</h2>',
            f'<h2 id="latest-articles-title">{html.escape(meta["heading"])}</h2>',
            1,
        )
        page = page.replace(
            '<section class="article-entry-section" aria-labelledby="latest-articles-title">',
            '<section class="article-entry-section" aria-labelledby="latest-articles-title" data-article-body>',
            1,
        )
        for key, label in meta["topics"].items():
            page = page.replace(f'href="/articles/{key}"', f'href="/{locale}/articles/{key}"')
        locale_cards = cards_by_locale[locale]
        hero_cards = locale_cards[:3]
        aside_cards = locale_cards[3:7]
        hero_actions_html = (
            f'<div class="content-hero-actions ui-actions" aria-label="{html.escape(meta["hero_actions_aria"], quote=True)}">\n'
            + "\n".join(
                f'              <a class="ui-button {"ui-button-primary" if idx == 0 else "ui-button-secondary"}" href="{html.escape(c["path"], quote=True)}">{html.escape(c["primaryKeyword"] or c["title"])}</a>'
                for idx, c in enumerate(hero_cards)
            )
            + "\n            </div>"
        )
        page = re.sub(
            r'<div class="content-hero-copy">.*?</div>\s*</div>',
            lambda _: (
                '<div class="content-hero-copy">\n'
                f'            <p class="eyebrow">{html.escape(meta["hero_eyebrow"])}</p>\n'
                '            <h2 id="content-home-title">\n'
                f'              <span class="content-title-line">{html.escape(meta["hero_line1"])}</span>\n'
                f'              <span class="content-title-line">{html.escape(meta["hero_line2"])}</span>\n'
                '            </h2>\n'
                f'            <p>{html.escape(meta["hero_desc"])}</p>\n'
                f'            {hero_actions_html}\n'
                '          </div>'
            ),
            page,
            count=1,
            flags=re.S,
        )
        aside_links_html = "\n".join(
            f'              <a href="{html.escape(c["path"], quote=True)}">{html.escape(c["primaryKeyword"] or c["title"])}</a>'
            for c in aside_cards
        )
        page = page.replace(
            '<aside class="content-topic-panel" aria-label="文章主題捷徑">',
            f'<aside class="content-topic-panel" aria-label="{html.escape(meta["aside_aria"], quote=True)}">',
            1,
        )
        page = page.replace(
            'aria-label="五條彩色符文緞帶圍繞金色核心緩慢旋轉"',
            f'aria-label="{html.escape(meta["visual_aria"], quote=True)}"',
            1,
        )
        page = page.replace('<span>先看哪個問題</span>', f'<span>{html.escape(meta["aside_heading"])}</span>', 1)
        page = re.sub(
            r'<nav aria-label="熱門文章主題">.*?</nav>',
            lambda _: f'<nav aria-label="{html.escape(meta["aside_nav_aria"], quote=True)}">\n{aside_links_html}\n            </nav>',
            page,
            count=1,
            flags=re.S,
        )
        page = page.replace(
            '<p>每篇先整理困擾、可檢查的線索與不能直接下結論的地方，不把工具名詞當成答案。</p>',
            f'<p>{html.escape(meta["aside_note"])}</p>',
            1,
        )
        hub_glyphs = {"fortune": "命", "personality": "64", "tarot": "XVII", "astro": "星"}
        hub_grid_html = (
            f'<nav class="content-hub-grid" aria-label="{html.escape(meta["hub_aria"], quote=True)}">\n'
            + "\n".join(
                f'          <a href="/{locale}/articles/{key}" data-product-theme="{key}">\n'
                f'            <em aria-hidden="true">{hub_glyphs[key]}</em>\n'
                f'            <span>{html.escape(meta["topics"][key])}</span>\n'
                f'            <strong>{html.escape(meta["hub_descs"][key])}</strong>\n'
                f'          </a>'
                for key in ("fortune", "personality", "tarot", "astro")
            )
            + "\n        </nav>"
        )
        page = re.sub(
            r'<nav class="content-hub-grid"[^>]*>.*?</nav>',
            lambda _: hub_grid_html,
            page,
            count=1,
            flags=re.S,
        )
        page = re.sub(
            r'<section class="content-topic-panel" id="editorial-policy"[^>]*>.*?</section>',
            lambda _: (
                '<section class="content-topic-panel" id="editorial-policy" aria-labelledby="editorial-policy-title">\n'
                f'          <span id="about-pantheon">{html.escape(meta["trust_kicker"])}</span>\n'
                f'          <h2 id="editorial-policy-title">{html.escape(meta["trust_title"])}</h2>\n'
                '          <p>\n'
                f'            {html.escape(meta["author_line"])}\n'
                '            <time datetime="2026-07-10" data-articles-published>2026-07-10</time>'
                f'{html.escape(meta["updated_sep"])}\n'
                '            <time datetime="2026-12-14" data-articles-updated>2026-12-14</time>.\n'
                '          </p>\n'
                f'          <p>{html.escape(meta["policy_line"])}</p>\n'
                f'          <nav aria-label="{html.escape(meta["trust_nav_aria"], quote=True)}">\n'
                f'            <a href="#about-pantheon">{html.escape(meta["about_link"])}</a>\n'
                f'            <a href="#editorial-policy">{html.escape(meta["policy_link"])}</a>\n'
                f'            <a href="mailto:hello@mysticpantheon.com">{html.escape(meta["contact_link"])}</a>\n'
                f'            <a href="https://schema.org/Article" rel="noopener noreferrer">{html.escape(meta["schema_link"])}</a>\n'
                '          </nav>\n'
                '        </section>'
            ),
            page,
            count=1,
            flags=re.S,
        )
        cards_block = _render_hub_cards_html(locale_cards)
        page = re.sub(pattern, lambda _: cards_block, page, count=1, flags=re.S)
        target = WEB_DIR / "seo" / locale / "articles" / "index.html"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_text(encoding="utf-8") != page:
            target.write_text(page, encoding="utf-8")
        written.append(target)
    return written


def _product_hub_cards_by_locale() -> dict[str, dict[str, list[dict[str, Any]]]]:
    """依 (locale, product) 各自挑選最新 12 篇本地化文章卡片。"""
    script = """
import { listArticleRecords, getArticlePath, getArticleSectionRecord, getProductThemeRecord } from './app/web/static/article-registry.js';
import { createArticleContentBatch } from './app/web/static/article-meta.js';
import { listArticleLocaleRecords, localizedArticlePath } from './app/web/static/article-locales.js';
import { projectArticleHubCards } from './app/web/static/articles.js';
const zhRecords = listArticleRecords();
const zhById = new Map(zhRecords.map((item) => [item.id, item]));
const localeRecords = listArticleLocaleRecords();
const buildContent = createArticleContentBatch();
const products = ['fortune', 'personality', 'tarot', 'astro'];
const productLabels = {
  'zh-Hant': { fortune: '命盤', personality: '人格', tarot: '塔羅', astro: '星座' },
  en: { fortune: 'Fortune', personality: 'Personality', tarot: 'Tarot', astro: 'Astrology' },
  ja: { fortune: '命盤', personality: '性格', tarot: 'タロット', astro: '星座' },
  ko: { fortune: '사주', personality: '성격', tarot: '타로', astro: '별자리' },
};
const out = { 'zh-Hant': {}, en: {}, ja: {}, ko: {} };
for (const product of products) {
  const zhPool = zhRecords.filter((item) => (getArticleSectionRecord(item.section)?.product || item.product) === product);
  out['zh-Hant'][product] = projectArticleHubCards(zhPool, {
    getArticlePath,
    getProductThemeRecord,
  }).map((card) => ({
    ...card,
    productLabel: productLabels['zh-Hant'][product] || card.productLabel,
  }));
  for (const locale of ['en', 'ja', 'ko']) {
    const pool = localeRecords
      .filter((record) => {
        const base = zhById.get(record.articleId) || {};
        const recProduct = record.product || getArticleSectionRecord(base.section)?.product || base.product;
        return record.locale === locale && recProduct === product;
      })
      .map((record) => {
        const base = zhById.get(record.articleId) || {};
        const path = record.canonicalPath || localizedArticlePath(record.sourcePath || getArticlePath(base), locale);
        return {
          ...base,
          ...record,
          path,
          product,
          serial: record.serial || base.serial || '',
          primaryKeyword: record.primaryKeyword || '',
          title: record.title || '',
          description: record.description || '',
          updated: record.updated || base.updated || '',
          published: record.published || base.published || '',
        };
      });
    out[locale][product] = projectArticleHubCards(pool, {
      getArticlePath: (record) => record.path,
      getProductThemeRecord,
    }).map((card) => {
      const built = buildContent(card.path, 'https://www.mysticpantheon.com');
      const localizedProductLabel = productLabels[locale][product] || card.productLabel;
      return {
        ...card,
        title: built.title || card.title,
        description: built.description || card.description,
        primaryKeyword: built.primaryKeyword || card.primaryKeyword || localizedProductLabel,
        productLabel: localizedProductLabel,
      };
    });
  }
}
console.log(JSON.stringify(out));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        **formal_runtime.runtime_work_child_transport(),
    )
    return json.loads(result.stdout)


def update_product_articles_hubs() -> list[Path]:
    """為四語 × 四產品（共 16 頁）產出與最新文章頁一致的深色 12 卡版面。"""
    product_meta = {
        "zh-Hant": {
            "home_label": "最新文章",
            "lang_aria": "語言",
            "nav_aria": "主要頁面",
            "breadcrumb_aria": "麵包屑",
            "hero_eyebrow": "分類精選",
            "hero_actions_aria": "精選文章",
            "aside_aria": "分類文章捷徑",
            "visual_aria": "五條彩色符文緞帶圍繞金色核心緩慢旋轉",
            "aside_heading": "先看哪一篇",
            "aside_nav_aria": "本分類熱門文章",
            "aside_note": "每篇先整理困擾、可檢查的線索與不能直接下結論的地方，不把工具名詞當成答案。",
            "hub_aria": "文章主題入口",
            "trust_kicker": "內容信任資訊",
            "trust_title": "關於 Pantheon 文章",
            "author_line": "作者：Pantheon 編輯部。發布日期：",
            "updated_sep": "；最後更新：",
            "policy_line": "編輯政策：每篇文章先說明可檢查的情境線索、使用限制與不能直接下結論的地方；公開文章不保證感情、工作、財富或人生結果。",
            "trust_nav_aria": "Pantheon 信任入口",
            "about_link": "關於 Pantheon",
            "policy_link": "編輯政策",
            "contact_link": "聯絡 Pantheon",
            "schema_link": "Schema.org Article 參考",
            "og_locale": "zh_TW",
            "topics": {"fortune": "命盤", "personality": "人格", "tarot": "塔羅", "astro": "星座"},
            "hub_descs": {
                "fortune": "工作、財富與安全感卡住時怎麼整理",
                "personality": "相處很累、溝通不順與自我懷疑",
                "tarot": "曖昧、復合、等待與下一步怎麼辦",
                "astro": "情緒安全感、喜歡方式與關係需求",
            },
            "products": {
                "fortune": {"heading": "命盤文章", "line1": "命盤、八字與紫微怎麼看", "line2": "把工作、財富與人生階段放回現實整理", "desc": PRODUCT_HUBS["fortune"]["description"]},
                "personality": {"heading": "人格文章", "line1": "MBTI 與 16 型人格怎麼用", "line2": "先看相處摩擦、溝通差異與界線", "desc": PRODUCT_HUBS["personality"]["description"]},
                "tarot": {"heading": "塔羅文章", "line1": "塔羅牌義與正逆位怎麼讀", "line2": "先分清情緒、資源與下一步選擇", "desc": PRODUCT_HUBS["tarot"]["description"]},
                "astro": {"heading": "星座文章", "line1": "星盤、上升、月亮與金星", "line2": "看懂情緒安全感與關係需求", "desc": PRODUCT_HUBS["astro"]["description"]},
            },
        },
        "en": {
            "home_label": "Latest Articles",
            "lang_aria": "Language",
            "nav_aria": "Main sections",
            "breadcrumb_aria": "Breadcrumb",
            "hero_eyebrow": "Category Highlights",
            "hero_actions_aria": "Featured articles",
            "aside_aria": "Category shortcuts",
            "visual_aria": "Five colored rune ribbons orbiting a golden core",
            "aside_heading": "Where to start",
            "aside_nav_aria": "Popular articles in this category",
            "aside_note": "Each guide separates real-life clues from what cannot be concluded directly, without treating labels as answers.",
            "hub_aria": "Article topic hubs",
            "trust_kicker": "Editorial & Trust Info",
            "trust_title": "About Pantheon Articles",
            "author_line": "Author: Pantheon Editorial. Published: ",
            "updated_sep": "; Last updated: ",
            "policy_line": "Editorial Policy: Every article outlines verifiable situational clues, limits of use, and what cannot be concluded directly; public articles do not guarantee relationship, career, financial, or life outcomes.",
            "trust_nav_aria": "Pantheon trust links",
            "about_link": "About Pantheon",
            "policy_link": "Editorial Policy",
            "contact_link": "Contact Pantheon",
            "schema_link": "Schema.org Article Reference",
            "og_locale": "en_US",
            "topics": {"fortune": "Fortune", "personality": "Personality", "tarot": "Tarot", "astro": "Astrology"},
            "hub_descs": {
                "fortune": "Organizing work, wealth, and security when things feel stuck",
                "personality": "Exhausting dynamics, communication friction, and self-doubt",
                "tarot": "Mixed signals, reconciliation, waiting, and next steps",
                "astro": "Emotional security, affection styles, and relationship needs",
            },
            "products": {
                "fortune": {"heading": "Fortune Articles", "line1": "Birth Charts, Bazi & Ziwei", "line2": "Organize career, wealth, and life stages with grounded context", "desc": "Explore Pantheon Fortune articles on birth charts, Bazi, Ziwei, career, wealth, and life direction."},
                "personality": {"heading": "Personality Articles", "line1": "MBTI & 16 Personalities", "line2": "Understand communication friction, dynamics, and boundaries", "desc": "Explore Pantheon Personality articles on MBTI, 16 types, interpersonal dynamics, and self-understanding."},
                "tarot": {"heading": "Tarot Articles", "line1": "Tarot Meanings & Reversals", "line2": "Separate emotions, resources, and practical next steps", "desc": "Explore Pantheon Tarot articles on card meanings, upright/reversed interpretations, love, and work."},
                "astro": {"heading": "Astrology Articles", "line1": "Natal Charts, Moon & Venus", "line2": "Read emotional security and relationship needs clearly", "desc": "Explore Pantheon Astrology articles on natal charts, rising signs, moon signs, and relationship patterns."},
            },
        },
        "ja": {
            "home_label": "最新記事",
            "lang_aria": "言語",
            "nav_aria": "主要ページ",
            "breadcrumb_aria": "パンくずリスト",
            "hero_eyebrow": "カテゴリー特集",
            "hero_actions_aria": "注目記事",
            "aside_aria": "カテゴリーショートカット",
            "visual_aria": "黄金の核を囲んでゆっくり回転する5色のルーンリボン",
            "aside_heading": "まず読むなら",
            "aside_nav_aria": "このカテゴリーの人気記事",
            "aside_note": "各記事では確認できる現実の手がかりと、直接結論づけられない限界を整理し、用語を答えにしません。",
            "hub_aria": "記事テーマ入口",
            "trust_kicker": "コンテンツ信頼情報",
            "trust_title": "Pantheon 記事について",
            "author_line": "著者：Pantheon 編集部。公開日：",
            "updated_sep": "／最終更新：",
            "policy_line": "編集方針：すべての記事で確認できる状況の手がかり、利用上の限界、直接断定できない点を明記しています。公開記事は恋愛・仕事・金運・人生の結果を保証しません。",
            "trust_nav_aria": "Pantheon 信頼情報リンク",
            "about_link": "Pantheon について",
            "policy_link": "編集方針",
            "contact_link": "お問い合わせ",
            "schema_link": "Schema.org Article リファレンス",
            "og_locale": "ja_JP",
            "topics": {"fortune": "命盤", "personality": "性格", "tarot": "タロット", "astro": "星座"},
            "hub_descs": {
                "fortune": "仕事・お金・安心感が揺らぐときの整理法",
                "personality": "付き合いの疲れ、すれ違い、自己疑念の読み解き",
                "tarot": "曖昧な関係、復縁、待ち時間、次の一歩",
                "astro": "心の安心感、好意の示し方、関係で求めるもの",
            },
            "products": {
                "fortune": {"heading": "命盤記事", "line1": "命盤・八字・紫微斗数の読み方", "line2": "仕事・財運・人生の転機を現実の文脈で整理", "desc": "Pantheon の命盤記事一覧。八字、紫微斗数、仕事、財運、人生の方向性を分かりやすく解説します。"},
                "personality": {"heading": "性格記事", "line1": "MBTI・16タイプ性格診断の活用", "line2": "人間関係の疲れや伝え方のすれ違いを紐解く", "desc": "Pantheon の性格記事一覧。MBTI、16タイプ、対人関係、自己理解を現実の場面から整理します。"},
                "tarot": {"heading": "タロット記事", "line1": "タロットの意味と正位置・逆位置", "line2": "感情や資源、次の一歩を落ち着いて見極める", "desc": "Pantheon のタロット記事一覧。カードの意味、正位置・逆位置、恋愛や仕事の問いを整理します。"},
                "astro": {"heading": "星座記事", "line1": "ホロスコープ・月星座・金星星座", "line2": "心の安心感と関係で求めるものを読み解く", "desc": "Pantheon の星座記事一覧。アセンダント、月星座、金星星座、恋愛傾向を分かりやすく解説します。"},
            },
        },
        "ko": {
            "home_label": "최신 글",
            "lang_aria": "언어",
            "nav_aria": "주요 페이지",
            "breadcrumb_aria": "탐색 경로",
            "hero_eyebrow": "카테고리 엄선",
            "hero_actions_aria": "추천 글",
            "aside_aria": "카테고리 바로가기",
            "visual_aria": "황금빛 중심을 감싸며 천천히 회전하는 다섯 빛깔 룬 리본",
            "aside_heading": "먼저 볼 글",
            "aside_nav_aria": "이 카테고리의 인기 글",
            "aside_note": "각 글은 확인할 수 있는 현실 단서와 성급히 단정할 수 없는 한계를 먼저 구분하며, 도구 용어를 곧바로 답으로 삼지 않습니다.",
            "hub_aria": "글 주제 입구",
            "trust_kicker": "콘텐츠 신뢰 정보",
            "trust_title": "Pantheon 글 안내",
            "author_line": "작성: Pantheon 편집부. 발행일: ",
            "updated_sep": " · 최종 수정: ",
            "policy_line": "편집 원칙: 모든 글은 확인 가능한 상황 단서, 활용 한계, 직접 단정할 수 없는 지점을 먼저 설명합니다. 공개 글은 연애·직장·재물·인생 결과를 보장하지 않습니다.",
            "trust_nav_aria": "Pantheon 신뢰 링크",
            "about_link": "Pantheon 소개",
            "policy_link": "편집 원칙",
            "contact_link": "문의하기",
            "schema_link": "Schema.org Article 참고",
            "og_locale": "ko_KR",
            "topics": {"fortune": "사주", "personality": "성격", "tarot": "타로", "astro": "별자리"},
            "hub_descs": {
                "fortune": "일·재물·안정감이 흔들릴 때 정리하는 법",
                "personality": "지치는 관계, 소통 막힘, 자기 의심 다루기",
                "tarot": "애매한 관계, 재회, 기다림과 다음 선택",
                "astro": "정서적 안정감, 호감 표현 방식과 관계 욕구",
            },
            "products": {
                "fortune": {"heading": "사주 글", "line1": "명반·사주·자미두수 읽는 법", "line2": "일·재물·인생의 흐름을 현실 맥락에서 정리", "desc": "Pantheon 사주 글 모음입니다. 명반, 사주, 자미두수, 커리어와 재물 주제를 쉽게 정리했습니다."},
                "personality": {"heading": "성격 글", "line1": "MBTI와 16가지 성격 유형 활용", "line2": "관계의 피로감과 소통 차이를 먼저 점검", "desc": "Pantheon 성격 글 모음입니다. MBTI, 16유형, 대인관계와 자기 이해를 현실 맥락으로 다룹니다."},
                "tarot": {"heading": "타로 글", "line1": "타로 카드 의미와 정·역방향", "line2": "감정·자원·다음 선택지를 차분히 구분", "desc": "Pantheon 타로 글 모음입니다. 카드 의미, 정방향·역방향, 연애와 직장 질문을 정리했습니다."},
                "astro": {"heading": "별자리 글", "line1": "출생 차트·달·금성 별자리", "line2": "정서적 안정감과 관계 욕구 이해하기", "desc": "Pantheon 별자리 글 모음입니다. 상승궁, 달 별자리, 금성 별자리와 관계 패턴을 다룹니다."},
            },
        },
    }
    zh_hub_by_product = {hub["product"]: hub for hub in PRERENDER_HUBS}
    template = (WEB_DIR / "articles.html").read_text(encoding="utf-8")
    cards_by_locale = _product_hub_cards_by_locale()
    pattern = re.escape(ARTICLE_HUB_CARDS_START) + r".*?" + re.escape(ARTICLE_HUB_CARDS_END)
    locale_names = [("zh-Hant", "繁體中文"), ("en", "English"), ("ja", "日本語"), ("ko", "한국어")]
    hub_glyphs = {"fortune": "命", "personality": "64", "tarot": "XVII", "astro": "星"}
    written: list[Path] = []
    for locale, meta in product_meta.items():
        prefix = "" if locale == "zh-Hant" else f"/{locale}"
        for product in ("fortune", "personality", "tarot", "astro"):
            pmeta = meta["products"][product]
            route = f"{prefix}/articles/{product}"
            page_title = f'{pmeta["heading"]} | Pantheon'
            switcher_parts = []
            for code, label in locale_names:
                lprefix = "" if code == "zh-Hant" else f"/{code}"
                if code == locale:
                    switcher_parts.append(f'<span class="is-current" aria-current="page" lang="{code}" data-locale="{code}">{label}</span>')
                else:
                    switcher_parts.append(f'<a href="{lprefix}/articles/{product}" hreflang="{code}" lang="{code}" data-locale="{code}">{label}</a>')
            switcher_html = (
                f'<div class="article-language-switcher" role="group" aria-label="{html.escape(meta["lang_aria"], quote=True)}" data-language-switcher>'
                + "".join(switcher_parts)
                + "</div>"
            )
            nav_html = (
                f'<nav class="topbar-actions ui-actions" aria-label="{html.escape(meta["nav_aria"], quote=True)}">\n'
                + "\n".join(
                    f'          <a class="secondary-link ui-button ui-button-secondary" href="{prefix}/articles/{key}">{html.escape(label)}</a>'
                    for key, label in meta["topics"].items()
                )
                + "\n        </nav>"
            )
            cards = cards_by_locale[locale][product]
            has_part = [{"@type": "Article", "name": c["title"], "url": f'{SITE_ORIGIN}{c["path"]}'} for c in cards]
            collection_ld = json.dumps(
                {
                    "@context": "https://schema.org",
                    "@type": "CollectionPage",
                    "name": pmeta["heading"],
                    "description": pmeta["desc"],
                    "inLanguage": locale,
                    "url": f"{SITE_ORIGIN}{route}",
                    "hasPart": has_part,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            page = template
            page = page.replace('<html lang="zh-Hant">', f'<html lang="{locale}">', 1)
            page = re.sub(r"<title>.*?</title>", f"<title>{html.escape(page_title)}</title>", page, count=1, flags=re.S)
            page = re.sub(r'<meta name="description" content="[^"]*" />', f'<meta name="description" content="{html.escape(pmeta["desc"], quote=True)}" />', page, count=1)
            page = re.sub(r'<meta property="og:title" content="[^"]*" />', f'<meta property="og:title" content="{html.escape(page_title, quote=True)}" />', page, count=1)
            page = re.sub(r'<meta property="og:description" content="[^"]*" />', f'<meta property="og:description" content="{html.escape(pmeta["desc"], quote=True)}" />', page, count=1)
            page = page.replace(f'<meta property="og:url" content="{SITE_ORIGIN}/articles" />', f'<meta property="og:url" content="{SITE_ORIGIN}{route}" />', 1)
            page = page.replace('<meta property="og:locale" content="zh_TW" />', f'<meta property="og:locale" content="{meta["og_locale"]}" />', 1)
            page = re.sub(r'<meta name="twitter:title" content="[^"]*" />', f'<meta name="twitter:title" content="{html.escape(page_title, quote=True)}" />', page, count=1)
            page = re.sub(r'<meta name="twitter:description" content="[^"]*" />', f'<meta name="twitter:description" content="{html.escape(pmeta["desc"], quote=True)}" />', page, count=1)
            page = page.replace(f'<link rel="canonical" href="{SITE_ORIGIN}/articles" />', f'<link rel="canonical" href="{SITE_ORIGIN}{route}" />', 1)
            for code in ("zh-Hant", "en", "ja", "ko"):
                lprefix = "" if code == "zh-Hant" else f"/{code}"
                page = page.replace(f'href="{SITE_ORIGIN}{lprefix}/articles"', f'href="{SITE_ORIGIN}{lprefix}/articles/{product}"')
            page = page.replace("</head>", f'  <script type="application/ld+json" id="article-jsonld">{collection_ld}</script>\n</head>', 1)
            page = re.sub(r'<div class="article-language-switcher"[^>]*data-language-switcher>.*?</div>', lambda _: switcher_html, page, count=1, flags=re.S)
            page = page.replace("<h1>最新文章</h1>", f'<h1>{html.escape(pmeta["heading"])}</h1>', 1)
            page = re.sub(r'<nav class="topbar-actions ui-actions"[^>]*>.*?</nav>', lambda _: nav_html, page, count=1, flags=re.S)
            page = page.replace(
                '<nav class="articles-hub-breadcrumb ui-breadcrumb" aria-label="麵包屑">\n        <a href="/articles">Pantheon</a>\n        <span aria-hidden="true">/</span>\n        <a href="/articles">最新文章</a>\n      </nav>',
                f'<nav class="articles-hub-breadcrumb ui-breadcrumb" aria-label="{html.escape(meta["breadcrumb_aria"], quote=True)}">\n'
                f'        <a href="{prefix}/articles">Pantheon</a>\n'
                '        <span aria-hidden="true">/</span>\n'
                f'        <a href="{prefix}/articles">{html.escape(meta["home_label"])}</a>\n'
                '        <span aria-hidden="true">/</span>\n'
                f'        <a href="{route}">{html.escape(pmeta["heading"])}</a>\n'
                '      </nav>',
                1,
            )
            hero_actions_html = (
                f'<div class="content-hero-actions ui-actions" aria-label="{html.escape(meta["hero_actions_aria"], quote=True)}">\n'
                + "\n".join(
                    f'              <a class="ui-button {"ui-button-primary" if idx == 0 else "ui-button-secondary"}" href="{html.escape(c["path"], quote=True)}">{html.escape(c["primaryKeyword"] or c["title"])}</a>'
                    for idx, c in enumerate(cards[:3])
                )
                + "\n            </div>"
            )
            page = re.sub(
                r'<div class="content-hero-copy">.*?</div>\s*</div>',
                lambda _: (
                    '<div class="content-hero-copy">\n'
                    f'            <p class="eyebrow">{html.escape(meta["hero_eyebrow"])}</p>\n'
                    '            <h2 id="content-home-title">\n'
                    f'              <span class="content-title-line">{html.escape(pmeta["line1"])}</span>\n'
                    f'              <span class="content-title-line">{html.escape(pmeta["line2"])}</span>\n'
                    '            </h2>\n'
                    f'            <p>{html.escape(pmeta["desc"])}</p>\n'
                    f'            {hero_actions_html}\n'
                    '          </div>'
                ),
                page,
                count=1,
                flags=re.S,
            )
            aside_links_html = "\n".join(
                f'              <a href="{html.escape(c["path"], quote=True)}">{html.escape(c["primaryKeyword"] or c["title"])}</a>'
                for c in cards[3:7]
            )
            page = page.replace('<aside class="content-topic-panel" aria-label="文章主題捷徑">', f'<aside class="content-topic-panel" aria-label="{html.escape(meta["aside_aria"], quote=True)}">', 1)
            page = page.replace('aria-label="五條彩色符文緞帶圍繞金色核心緩慢旋轉"', f'aria-label="{html.escape(meta["visual_aria"], quote=True)}"', 1)
            page = page.replace('<span>先看哪個問題</span>', f'<span>{html.escape(meta["aside_heading"])}</span>', 1)
            page = re.sub(r'<nav aria-label="熱門文章主題">.*?</nav>', lambda _: f'<nav aria-label="{html.escape(meta["aside_nav_aria"], quote=True)}">\n{aside_links_html}\n            </nav>', page, count=1, flags=re.S)
            page = page.replace('<p>每篇先整理困擾、可檢查的線索與不能直接下結論的地方，不把工具名詞當成答案。</p>', f'<p>{html.escape(meta["aside_note"])}</p>', 1)
            page = page.replace('<h2 id="latest-articles-title">最新文章</h2>', f'<h2 id="latest-articles-title">{html.escape(pmeta["heading"])}</h2>', 1)
            page = page.replace('<section class="article-entry-section" aria-labelledby="latest-articles-title">', '<section class="article-entry-section" aria-labelledby="latest-articles-title" data-article-body>', 1)
            hub_grid_html = (
                f'<nav class="content-hub-grid" aria-label="{html.escape(meta["hub_aria"], quote=True)}">\n'
                + "\n".join(
                    f'          <a href="{prefix}/articles/{key}" data-product-theme="{key}">\n'
                    f'            <em aria-hidden="true">{hub_glyphs[key]}</em>\n'
                    f'            <span>{html.escape(meta["topics"][key])}</span>\n'
                    f'            <strong>{html.escape(meta["hub_descs"][key])}</strong>\n'
                    f'          </a>'
                    for key in ("fortune", "personality", "tarot", "astro")
                )
                + "\n        </nav>"
            )
            page = re.sub(r'<nav class="content-hub-grid"[^>]*>.*?</nav>', lambda _: hub_grid_html, page, count=1, flags=re.S)
            internal_links_html = ""
            if locale == "zh-Hant" and product in zh_hub_by_product:
                all_seo_links = list({
                    item["href"]: item["label"]
                    for item in [*zh_hub_by_product[product]["internal_links"], *zh_hub_by_product[product]["visible_links"]]
                }.items())
                links_li = "".join(
                    f'<li><a href="{html.escape(href, quote=True)}">{html.escape(label)}</a></li>'
                    for href, label in all_seo_links
                )
                internal_links_html = f'\n        <section class="article-prerender-links" aria-label="文章內鏈" hidden data-prerender-internal-links><ul>{links_li}</ul></section>'
            page = re.sub(
                r'<section class="content-topic-panel" id="editorial-policy"[^>]*>.*?</section>',
                lambda _: (
                    '<section class="content-topic-panel" id="editorial-policy" aria-labelledby="editorial-policy-title">\n'
                    f'          <span id="about-pantheon">{html.escape(meta["trust_kicker"])}</span>\n'
                    f'          <h2 id="editorial-policy-title">{html.escape(meta["trust_title"])}</h2>\n'
                    '          <p>\n'
                    f'            {html.escape(meta["author_line"])}\n'
                    '            <time datetime="2026-07-10" data-articles-published>2026-07-10</time>'
                    f'{html.escape(meta["updated_sep"])}\n'
                    '            <time datetime="2026-12-14" data-articles-updated>2026-12-14</time>.\n'
                    '          </p>\n'
                    f'          <p>{html.escape(meta["policy_line"])}</p>\n'
                    f'          <nav aria-label="{html.escape(meta["trust_nav_aria"], quote=True)}">\n'
                    f'            <a href="#about-pantheon">{html.escape(meta["about_link"])}</a>\n'
                    f'            <a href="#editorial-policy">{html.escape(meta["policy_link"])}</a>\n'
                    f'            <a href="mailto:hello@mysticpantheon.com">{html.escape(meta["contact_link"])}</a>\n'
                    f'            <a href="https://schema.org/Article" rel="noopener noreferrer">{html.escape(meta["schema_link"])}</a>\n'
                    '          </nav>\n'
                    '        </section>'
                    + internal_links_html
                ),
                page,
                count=1,
                flags=re.S,
            )
            cards_block = _render_hub_cards_html(cards)
            page = re.sub(pattern, lambda _: cards_block, page, count=1, flags=re.S)
            target = WEB_DIR / "seo" / (f"{locale}/articles/{product}/index.html" if locale != "zh-Hant" else f"articles/{product}/index.html")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists() or target.read_text(encoding="utf-8") != page:
                target.write_text(page, encoding="utf-8")
            written.append(target)
    return written


if __name__ == "__main__":
    main()
