"""從公開文章的主題實體產生有固定網址的標籤頁，與既有主題頁共用詞表。"""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import json
import re
import xml.etree.ElementTree as ET

from app.article_covers import cover_index
from scripts.article_entity_intro import introduction
from scripts.article_pagination import LABELS, PAGE_SIZE, navigation as page_navigation, route_for
from scripts.pantheon_locales import SITE_LOCALES
from scripts import article_internal_links as links
from scripts import article_link_terms as terms
from scripts import article_archive_names as names

ORIGIN = "https://www.mysticpantheon.com"
NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
STARS = "ziwei tianji taiyang wuqu tiantong lianzhen tianfu taiyin tanlang jumen tianxiang tianliang qisha pojun".split()
TAG_BOX = re.compile(r'(<div\b[^>]*\bdata-article-tags[^>]*>).*?(</div>)', re.S)


@lru_cache(maxsize=None)
def tag_vocabulary(locale):
    """既有標籤必須完整命中實體名稱，才補進對應的分類。"""
    result = defaultdict(dict)
    result["personality"].update({name.casefold(): "mbti:" + name for name in terms.MBTI_TYPES})
    for i, forms in enumerate(terms.cells(terms.SIGNS, locale)):
        for form in forms:
            result["astrology"][form.casefold()] = f"sign:{i}"
    for key in links.TERMS[locale]:
        if key.startswith("tarot:"):
            result["tarot"][links.entity_label(key, locale).casefold()] = key
    for i, forms in enumerate(terms.cells(terms.MAJORS, locale)):
        key = f"tarot:major-{i}"
        for form in (*forms, links.entity_label(key, locale)):
            result["tarot"][form.casefold()] = key
    for i in range(len(STARS)):
        result["fortune"][links.entity_label(f"star:{i}", locale).casefold()] = f"star:{i}"
    return result


def memberships(article):
    """一篇配對文章可進兩個標籤；泛論的正文不參與比對。"""
    found = {}
    keys = links.title_entities(article, links.TERMS[article.locale])
    vocabulary = tag_vocabulary(article.locale)[article.category]
    keys.extend(vocabulary[tag.casefold()] for tag in article.content["displayTags"]
                if tag.casefold() in vocabulary)
    tags = list(dict.fromkeys([*article.content["displayTags"], *article.content.get("tags", [])]))
    product = article.content.get("product", article.category)
    locale = article.locale
    if product == "tarot":
        for tag in tags:
            keys.extend(key for key in names.cards_in(tag, locale)
                        if not key.startswith("tarot:major-") or re.fullmatch(
                            r".*(?:牌|カード|카드| card| tarot)|ไพ่.*", tag, re.I))
    if product == "fortune":
        found.update(names.fortune_entities(locale, article.title, tags, article.content.get("section", "")))
    if product == "fortune" and locale == "en":
        # 文章摘要直接點題時，亦可辨認標題採用泛稱的主星文章。
        answer = article.content.get("answer", "")
        for i, forms in enumerate(terms.cells(terms.STARS, locale)):
            rx = re.compile(terms.alternation(forms, locale), re.I)
            if any(rx.fullmatch(re.sub(r"\s+star$", "", t, flags=re.I)) for t in tags
                   if t.casefold() not in {"ziwei", "zi wei", "sun", "harmony"}) or (
                    i not in {0, 2, 4} and rx.search(answer.partition(".")[0])
                    and sum(bool(rx.search(" ".join(s["paragraphs"]))) for s in article.content.get("bodySections", [])) >= 2):
                keys.append(f"star:{i}")
    for key in dict.fromkeys(keys):
        kind, value = key.split(":", 1)
        if kind == "mbti":
            parent, slug = "mbti", value.lower()
        elif kind == "sign":
            parent, slug = "astrology", terms.cells(terms.SIGNS, "en")[int(value)][0].lower()
        elif kind == "tarot":
            parent, slug = "tarot", "tarot-" + value
        elif kind == "star":
            if value == "12" and ("bazi-qisha" in found or "bazi-qisha-ge" in found):
                continue
            parent, slug = "ziwei", "ziwei-" + STARS[int(value)]
        else:
            continue
        found[slug] = (parent, links.entity_label(key, article.locale))

    return found


def chips(pairs):
    return "".join(f'<a class="ui-chip" href="{links.esc(url)}">{links.esc(label)}</a>' for url, label in pairs)


def link_article(article, tags):
    markup = article.file.read_text()
    payload = links.HYDRATION.search(markup)
    record = json.loads(payload[2])
    tag_links = record["content"]["displayTagLinks"]
    vocabulary = tag_vocabulary(article.locale)[article.category]
    destinations = {label: url for url, label in tags}
    linked = set()
    product = article.content.get("product", article.category)
    for tag in tag_links:
        label = tag["label"]
        key = vocabulary.get(label.casefold())
        canonical = links.entity_label(key, article.locale) if key else label
        url = destinations.get(canonical)
        if not url and product == "tarot":
            matches = [destinations.get(links.entity_label(k, article.locale))
                       for k in names.cards_in(label, article.locale)]
            urls = {match for match in matches if match}
            url = next(iter(urls)) if len(urls) == 1 and not tag.get("href") else None
        elif not url and product == "fortune":
            for slug, forms in names.fortune_names(article.locale).items():
                if names.normal(label).casefold() in {form.casefold() for form in forms}:
                    url = destinations.get(forms[0])
                    if url:
                        break
        if url:
            tag["href"] = url
            linked.add(url)
    destinations = {label: url for label, url in destinations.items() if url not in linked}
    tag_links.extend({"label": label, "href": url} for label, url in destinations.items())
    encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    markup = markup[:payload.start(2)] + encoded + markup[payload.end(2):]
    rows = "".join(chips([(tag["href"], tag["label"])]) if tag["href"] else
                   f'<span class="ui-chip">{links.esc(tag["label"])}</span>' for tag in tag_links)
    markup, count = TAG_BOX.subn(lambda m: m[1] + rows + m[2], markup, count=1)
    if not count:
        raise ValueError(f"缺少文章標籤區：{article.path}")
    if len(tags) == 1:
        url, label = tags[0]
        heading = terms.UI[article.locale]["entity"].format(x=label)
        markup = re.sub(r'<section class="article-hub-visible-links ui-panel article-entity-links"[^>]*>.*?</section>',
                        lambda _: f'<nav class="article-tag-list">{chips([(url, heading)])}</nav>', markup, flags=re.S)
    article.file.write_text(markup)


# 按閱讀目的導覽；無 JavaScript 時仍可沿章節錨點閱讀整份索引。
READING_UI = {
    "zh-Hant": ("文章索引", "全部文章", "搜尋文章標題", "沒有符合的文章", "清除篩選", "人格配對", "文章總覽"),
    "en": ("Article index", "All articles", "Search article titles", "No matching articles", "Clear filters", "Personality pairs", "Articles"),
    "ja": ("記事一覧", "すべての記事", "記事名で検索", "該当する記事はありません", "絞り込みを解除", "タイプの相性", "記事一覧"),
    "ko": ("글 목차", "모든 글", "제목 검색", "일치하는 글이 없습니다", "필터 초기화", "유형별 궁합", "글 모음"),
    "es": ("Índice", "Todos los artículos", "Buscar por título", "Sin resultados", "Borrar filtros", "Parejas de tipos", "Artículos"),
    "th": ("สารบัญบทความ", "บทความทั้งหมด", "ค้นหาชื่อบทความ", "ไม่พบบทความ", "ล้างตัวกรอง", "คู่บุคลิกภาพ", "บทความ"),
}


def reading_row(article):
    title = links.esc(article.title)
    first, mark, rest = re.split(r"([？?])", title, maxsplit=1) if re.search(r"[？?]", title) else (title, "", "")
    subtitle = f'<small>{rest.strip()}</small>' if rest.strip() else ""
    return f'<li><a href="{links.esc(article.path)}"><span>{first}{mark}{subtitle}</span></a></li>'


def reading_panel(title, items):
    rows = "".join(f'<a href="{links.esc(url)}">{links.esc(label)}</a>' for url, label in items)
    if not rows:
        return ""
    return f'<section class="article-related ui-panel archive-reading"><h2>{links.esc(title)}</h2>{rows}</section>'


def breadcrumb_data(items):
    """搜尋用階層與可見導覽使用同一組路徑。"""
    return {"@context": "https://schema.org", "@type": "BreadcrumbList",
            "itemListElement": [{"@type": "ListItem", "position": i, "name": name, "item": ORIGIN + path}
                                for i, (name, path) in enumerate(items, 1)]}


def render_pages(web, locale, path, parent, parent_title, label, articles, styles, navigation):
    esc = links.esc
    ui = terms.UI[locale]
    title = f"{label}文章總覽" if locale == "zh-Hant" else ui["entity"].format(x=label)
    count = ui["n"].format(n=len(articles))
    description = introduction(path.rsplit("/", 1)[-1], label, locale)
    canonical = ORIGIN + path
    data = {"@context": "https://schema.org", "@type": "CollectionPage", "name": title,
            "url": canonical, "description": description, "inLanguage": locale}
    index_label, all_label, search, empty, reset, pairs, collection = READING_UI[locale]
    ordered = sorted(articles, key=links.rank)
    # 優先選本標籤的定義文；其次採用本集合內已有封面的文章。
    covers = cover_index()
    lead = next((a for a in ordered if label.casefold() in
                 {term.casefold() for term in links.defined_terms(a.title, locale)}), None)
    lead = lead or next((a for a in ordered if a.path in covers), ordered[0])
    theme = {"mbti": "personality", "personality": "personality", "astrology": "astro",
             "tarot": "tarot"}.get(parent.rsplit("/", 1)[-1], "fortune")
    product_url = f"{links.prefix(locale)}/articles/{theme}"
    product_label = SITE_LOCALES[locale]["ui"][theme]
    data["breadcrumb"] = breadcrumb_data([("Pantheon", f"{links.prefix(locale)}/articles"),
                                          (product_label, product_url), (parent_title, parent), (label, path)])
    cover = covers.get(lead.path)
    artwork = (f'<img src="{esc(cover["src"])}" alt="{esc(cover["alt"])}" width="1280" height="720">'
               if cover else '<span class="archive-emblem" aria-hidden="true"></span>')
    buckets = defaultdict(list)
    for article in ordered:
        types = re.findall(r"[IE][NS][TF][JP]", article.title)
        if article is lead:
            section = ui["general"]
        elif theme == "personality" and len(types) >= 2:
            section = pairs
        else:
            section = next((tag["label"] for tag in article.content["displayTagLinks"]
                            if tag["href"].rsplit("/", 1)[-1] in links.GENERAL), ui["general"])
        buckets[section].append(article)
    total = (len(ordered) + PAGE_SIZE - 1) // PAGE_SIZE
    filters, sections, catalog = [], [], []
    offset = 0
    for idx, (group, items) in enumerate(buckets.items()):
        anchor = f"group-{idx}"
        first_page = offset // PAGE_SIZE + 1
        target = route_for(path, first_page) + "#" + anchor
        filters.append(f'<a href="{target}" data-filter="{anchor}"><span>{esc(group)}</span><small>{len(items)}</small></a>')
        rows = [reading_row(article) for article in items]
        sections.append((anchor, group, offset, rows))
        catalog.append([anchor, group, "".join(rows)])
        offset += len(rows)
    catalog_url = ""
    if total > 1:
        payload = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode()
        digest = sha256(payload).hexdigest()[:16]
        catalog_url = f"/static/archive-index/{digest}.json"
        target = web / catalog_url.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    messages = lead.content["uiMessages"]
    related = reading_panel(messages["related"], [(item["href"], item["label"])
                            for item in lead.content["relatedLinks"] if item.get("href")][:4])
    questions = "".join(f'<details><summary>{esc(item["question"])}</summary><p>{esc(item["answer"])}</p></details>'
                        for item in lead.content.get("faq", [])[:3])
    faq = (f'<section class="article-faq ui-panel archive-questions"><h2>{esc(messages["faq"])}</h2>'
           f'{questions}</section>') if questions else ""
    base_title = title
    for current in range(1, total + 1):
        start, end = (current - 1) * PAGE_SIZE, current * PAGE_SIZE
        listing = []
        for anchor, group, offset, rows in sections:
            batch = rows[max(0, start - offset):max(0, end - offset)]
            if batch:
                listing.append(f'<section id="{anchor}" class="archive-section"><h3>{esc(group)}</h3>'
                               f'<ul>{"".join(batch)}</ul></section>')
        pager = page_navigation(path, current, total, locale, "archive-index") if total > 1 else ""
        canonical = ORIGIN + route_for(path, current)
        page_label = LABELS[locale][2].format(n=current)
        title = base_title if current == 1 else f"{base_title} · {page_label}"
        data.update(name=title, url=canonical)
        yield current, f"""<!doctype html>
<html lang="{esc(locale)}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} | Pantheon</title><meta name="description" content="{esc(description)}">
<link rel="canonical" href="{canonical}"><meta property="og:url" content="{canonical}">
<meta property="og:title" content="{esc(title)}"><meta property="og:description" content="{esc(description)}">
{styles}<link rel="stylesheet" href="/static/article-archive.css?v=4"><script defer src="/static/article-archive.js?v=2"></script>
<script type="application/ld+json">{json.dumps(data, ensure_ascii=False)}</script></head>
<body class="article-screen archive-screen" data-product-theme="{theme}">
<header class="archive-top"><div><a class="archive-brand" href="{links.prefix(locale)}/articles"><img src="/static/pantheon-orb-alpha-poster.webp" width="36" height="36" alt="">Pantheon</a>{navigation}</div></header>
<main class="archive-shell"><div class="archive-trail"><a href="{links.prefix(locale)}/articles">Pantheon</a> / <a href="{product_url}">{esc(product_label)}</a> / <a href="{parent}">{esc(parent_title)}</a> / {esc(label)}</div>
<header class="archive-hero"><div class="archive-intro"><p class="archive-meta">{esc(parent_title)} <span>／</span> {esc(count)}</p>
<h1>{esc(label)}</h1><p class="archive-definition">{esc(description)}</p>
<a class="archive-lead" href="{esc(lead.path)}"><span>{esc(lead.title)}</span><b aria-hidden="true">↗</b></a></div>
<a class="archive-art" href="{esc(lead.path)}" aria-label="{esc(lead.title)}">{artwork}</a></header>
<div id="archive-index" class="archive-index" data-catalog="{catalog_url}"><aside class="archive-rail"><div class="archive-filter-panel"><h2>{esc(index_label)}</h2>
<nav class="archive-filters" aria-label="{esc(index_label)}"><a href="{path}#archive-index" data-filter="all" aria-current="true"><span>{esc(all_label)}</span><small>{len(articles)}</small></a>{"".join(filters)}</nav></div><div class="archive-support">{faq}{related}</div></aside>
<div class="archive-results"><label class="archive-search" hidden><span aria-hidden="true">⌕</span><input type="search" aria-label="{esc(search)}" placeholder="{esc(search)}"><output aria-live="polite"></output></label>
<div class="archive-list">{"".join(listing)}</div>{pager}<div class="archive-empty" hidden><p>{esc(empty)}</p><button type="button">{esc(reset)}</button></div></div></div></main></body></html>"""


VIEW_ALL = {"zh-Hant": "查看全部{x}文章", "en": "View all articles about {x}", "ja": "{x}の記事をすべて見る",
            "ko": "{x} 관련 글 전체 보기", "es": "Ver todos los artículos sobre {x}", "th": "ดูบทความเกี่ยวกับ{x}ทั้งหมด"}
OLD_GROUPS = re.compile(r'<div class="article-topic-groups">(.*?)</div>', re.S)


def type_directory(markup, locale, pairs, groups, parent):
    """類型摘要與完整清單使用同一份成員；保留舊錨點及沒有細標籤的文章。"""
    previous = OLD_GROUPS.search(markup)
    if previous is None:
        raise ValueError("主題頁缺少分類清單")
    ui = terms.UI[locale]
    old_ids = re.findall(r'<details [^>]*id="([^"]+)"', previous[1])
    old_titles = dict(re.findall(r'<details [^>]*id="([^"]+)"[^>]*><summary><h3>(.*?)</h3>', previous[1]))
    signs = [cell[0].lower() for cell in terms.cells(terms.SIGNS, "en")]
    buckets, covered, ids = defaultdict(list), set(), set()
    for path, label in pairs:
        slug = path.rsplit("/", 1)[-1]
        anchor, section = slug, ""
        if slug.upper() in terms.MBTI_TYPES:
            anchor = "mbti-" + slug
        elif slug in signs:
            anchor = f"sign-{signs.index(slug) + 1}"
        elif slug.startswith("tarot-"):
            section = slug.rsplit("-", 1)[0]
        elif slug.startswith("bazi-"):
            section = "bazi-patterns" if slug.endswith("-ge") else "bazi"
        elif slug.startswith("ziwei-"):
            if slug.startswith("ziwei-palace-"):
                section = "houses"
            elif slug.startswith("ziwei-pattern-"):
                section = "ziwei-patterns"
            else:
                section = "ziwei-stars"
        ordered = sorted(groups[path], key=links.rank)
        covered.update(a.path for a in ordered)
        size = links.esc(ui["n"].format(n=len(ordered)))
        more = links.esc(VIEW_ALL[locale].format(x=label))
        row = (f'<details class="article-topic-group archive-preview" id="{anchor}">'
               f'<summary><h3>{links.esc(label)}</h3><span>{size}</span></summary>'
               f'{links.link_list(ordered[:3])}<a class="archive-preview-all" href="{links.esc(path)}">'
               f'{more}<span aria-hidden="true"> →</span></a></details>')
        order = int(slug.rsplit("-", 1)[1]) if section.startswith("tarot-") else signs.index(slug) if slug in signs else label
        buckets[section].append((order, row))
        ids.add(anchor)
    parts = []
    # 命盤與紫微先列宮位，主星及其他內容接在同一份目錄後方。
    section_labels = fortune_sections(locale)
    sections = sorted(buckets, key=lambda key: list(section_labels).index(key)) if parent in {"ziwei", "fortune", "bazi"} else buckets
    for section in sections:
        rows = buckets[section]
        if section:
            heading = section_labels.get(section) or old_titles.get(section) or links.esc(links.group_label(section, locale, groups[pairs[0][0]][0]))
            parts.append(f'<h3 class="archive-preview-heading" id="{section}">{heading}</h3>')
            ids.add(section)
        parts.append('<div class="archive-preview-grid">' + "".join(row for _, row in sorted(rows)) + '</div>')
    remaining = dict(re.findall(r'<li><a href="([^"]+)">(.*?)</a></li>', previous[1], re.S))
    general = "".join(f'<li><a href="{href}">{label}</a></li>' for href, label in remaining.items() if href not in covered)
    anchors = "".join(f'<span id="{key}"></span>' for key in old_ids if key not in ids)
    if general:
        parts.append(f'{anchors}<h3 class="archive-preview-heading">{links.esc(ui["other"])}</h3>'
                     f'<ul class="article-link-list article-visible-link-list">{general}</ul>')
    else:
        parts.append(anchors)
    block = '<div class="archive-preview-directory" id="article-type-index">' + "".join(parts) + '</div>'
    markup = markup[:previous.start()] + block + markup[previous.end():]
    # 主題頁既有側欄由前端填入。尚無延伸閱讀時，以本頁實際收錄的文章補上。
    suggested = sorted(remaining.items(), key=lambda pair: pair[0] in covered)[:4]
    title = groups[pairs[0][0]][0].content["uiMessages"]["related"]
    fallback = reading_panel(title, [(links.html.unescape(url), links.html.unescape(name))
                                     for url, name in suggested])
    return re.sub(r'(<aside class="article-sidebar"[^>]*>)(.*?)(</aside>)',
                  lambda m: m[1] + m[2] + fallback + m[3], markup, count=1, flags=re.S)


def fortune_sections(locale):
    labels = {
        "zh-Hant": ("宮位", "主星", "紫微格局", "十神", "八字格局"),
        "en": ("Palaces", "Principal stars", "Zi Wei patterns", "Ten Gods", "BaZi patterns"),
        "ja": ("十二宮", "主星", "紫微斗数の格局", "通変星", "四柱推命の格局"),
        "ko": ("궁", "주성", "자미두수 격국", "십성", "사주 격국"),
        "es": ("Palacios", "Estrellas principales", "Patrones de Zi Wei", "Diez Dioses", "Patrones de BaZi"),
        "th": ("เรือนชะตา", "ดาวหลัก", "รูปแบบดวงจื่อเวย", "สิบเทพ", "โครงสร้างดวงปาจื้อ"),
    }
    return dict(zip(("houses", "ziwei-stars", "ziwei-patterns", "bazi", "bazi-patterns"), labels[locale], strict=True))


def method_glossary(locale, parent):
    """尚無同語文章時，用本地化詞表介紹分類；等文章收錄後由實際索引接手。"""
    labels = fortune_sections(locale)
    vocabulary = names.fortune_names(locale)
    if parent == "ziwei":
        samples = {"houses": [vocabulary["ziwei-palace-" + key][0] for key in ("life", "spouse", "career")],
                   "ziwei-stars": [links.entity_label(f"star:{i}", locale) for i in (0, 1, 2)]}
    else:
        samples = {key: [vocabulary["bazi-" + slug + suffix][0] for slug in ("zhengguan", "qisha", "zhengyin")]
                   for key, suffix in (("bazi", ""), ("bazi-patterns", "-ge"))}
    return "".join(f'<h3 class="archive-preview-heading" id="{key}">{links.esc(labels[key])}</h3>'
                   f'<ul>{"".join("<li>" + links.esc(name) + "</li>" for name in items)}</ul>'
                   for key, items in samples.items())


TOPIC_INDEX_TITLES = {
    "zh-Hant": ("文章索引", "宮位索引"), "en": ("Article index", "Palaces"),
    "ja": ("記事一覧", "宮位一覧"), "ko": ("글 목록", "궁 목록"),
    "es": ("Índice de artículos", "Palacios"), "th": ("ดัชนีบทความ", "เรือนชะตา"),
}
TOPIC_INTROS = {
    "bazi": {
        "zh-Hant": "八字用出生年、月、日、時排出四柱，以日干為日主。十神看其他天干與日主的關係，格局則看這些關係在整張命盤裡如何組合。",
        "en": "BaZi uses four pillars for the year, month, day and hour of birth. The Ten Gods describe relationships to the Day Master. Patterns describe how those relationships fit together.",
        "ja": "四柱推命は生まれた年・月・日・時の四柱を用います。通変星は日干との関係を、格局は命式全体に現れる組み合わせを表します。",
        "ko": "사주는 태어난 연·월·일·시의 네 기둥을 살핍니다. 십성은 일간과 다른 글자의 관계를, 격국은 이 관계가 모여 이루는 짜임을 가리킵니다.",
        "es": "BaZi organiza el año, mes, día y hora de nacimiento en cuatro pilares. Los Diez Dioses describen relaciones con el Maestro del Día. Los patrones muestran cómo se combinan esas relaciones en la carta.",
        "th": "ปาจื้อใช้ปี เดือน วัน และยามเกิดมาจัดเป็นสี่เสา สิบเทพบอกความสัมพันธ์กับดิถี ส่วนโครงสร้างดวงอธิบายว่าความสัมพันธ์เหล่านั้นประกอบกันอย่างไร",
    },
    "ziwei": {
        "zh-Hant": "紫微斗數用十二宮與星曜來讀命盤。可以先選生活議題對應的宮位，例如事業看官祿宮、伴侶關係看夫妻宮，再看落在宮裡的主星。",
        "en": "Zi Wei Dou Shu reads a chart through twelve palaces and their stars. Choose a palace for a life area, such as work or partnership, or explore a particular star.",
        "ja": "紫微斗数では十二宮と星の配置から命盤を読みます。仕事なら官禄宮、パートナーとの関係なら夫妻宮など、気になる宮や主星から選べます。",
        "ko": "자미두수는 열두 궁과 별의 배치를 함께 읽습니다. 일은 관록궁, 동반자 관계는 부처궁처럼 관심 있는 궁이나 주성부터 살펴보세요.",
        "es": "Zi Wei Dou Shu interpreta la carta a través de doce palacios y sus estrellas. Puedes empezar por un ámbito de la vida o por una estrella.",
        "th": "จื่อเวยโต่วซูอ่านผังดวงจากสิบสองเรือนและตำแหน่งดาว เลือกอ่านตามเรือนที่สนใจ เช่น การงานหรือคู่ครอง หรือเริ่มจากดาวหลักแต่ละดวง",
    },
    "fortune": {
        "zh-Hant": "命盤文章涵蓋紫微斗數與八字。紫微從宮位和星曜切入；八字從四柱、日主與十神的關係切入。",
        "en": "Explore two ways of reading a chart. Zi Wei Dou Shu examines palaces and stars, while BaZi looks at the Four Pillars and their relationship to the Day Master.",
        "ja": "紫微斗数では宮位と星を、四柱推命では四柱と日主の関係を手がかりに命盤を読みます。",
        "ko": "자미두수는 궁과 별의 배치를, 사주는 네 기둥과 일간의 관계를 바탕으로 명식을 읽습니다.",
        "es": "Zi Wei Dou Shu estudia los palacios y las estrellas. BaZi examina los Cuatro Pilares y su relación con el Maestro del Día.",
        "th": "จื่อเวยโต่วซูพิจารณาเรือนและตำแหน่งดาว ส่วนปาจื้ออ่านความสัมพันธ์ของสี่เสากับดิถี",
    },
}


def render_topic_index(markup, locale, parent, product):
    """主題介紹後直接呈現索引，沿用細標籤的介紹卡與原有側欄。"""
    esc = links.esc
    label = links.topic_name(markup, locale)
    if parent in ("ziwei", "bazi"):
        label = links.FORTUNE_METHODS[locale][0 if parent == "ziwei" else 1]
        if '<div class="article-topic-groups"></div>' in markup:
            markup = markup.replace('<div class="article-topic-groups"></div>', method_glossary(locale, parent), 1)
    hero = re.search(r'<header class="article-page-header[^"]*">.*?</header>', markup, re.S)
    description = re.search(r' data-section-description>(.*?)</p>', hero[0], re.S)[1]
    art = re.search(r'<aside class="article-theme-visual.*?</aside>', hero[0], re.S)[0]
    heading = re.search(r'(<section[^>]+data-article-body>)<h2>.*?</h2><p>(.*?)</p>', markup, re.S)
    count = re.search(r"\d[\d,]*", heading[2])[0]
    size = terms.UI[locale]["n"].format(n=count)
    base = links.prefix(locale)
    product_name = SITE_LOCALES[locale]["ui"][product] if product else ""
    meta = (f'<a href="{base}/articles/{product}">{esc(product_name)}</a> <span>／</span> ' if product else "") + esc(size)
    intro = esc(TOPIC_INTROS[parent][locale]) if parent in TOPIC_INTROS else description
    card = (f'<header class="archive-hero topic-hero"><div class="archive-intro">'
            f'<p class="archive-meta">{meta}</p><h1 data-article-title>{esc(label)}</h1>'
            f'<p class="archive-definition" data-section-description>{intro}</p></div>{art}</header>')
    title, palace_title = TOPIC_INDEX_TITLES[locale]
    first_palaces = '<h3 class="archive-preview-heading" id="houses">'
    if parent in {"ziwei", "fortune"} and first_palaces in markup:
        title = palace_title
        markup = re.sub(re.escape(first_palaces) + r'.*?</h3>', "", markup, count=1)
        index_title = f'<h2 class="topic-index-title" id="houses">{esc(title)}</h2>'
    else:
        index_title = f'<h2 class="topic-index-title">{esc(title)}</h2>'
    markup = markup.replace(heading[0], heading[1] + index_title, 1)
    markup = markup.replace(hero[0], card, 1)
    markup = re.sub(r'<section\b[^>]* data-answer-summary[^>]*>.*?</section>', "", markup, count=1, flags=re.S)
    return markup.replace("</head>", '<link rel="stylesheet" href="/static/article-archive.css?v=5"></head>', 1)


def build_archives(web: Path):
    parents = links.topic_pages(web)
    groups, parent_links = defaultdict(list), defaultdict(list)
    metadata = {}
    for article in links.load_articles(web):
        tags = []
        for slug, (parent, label) in memberships(article).items():
            locale = article.locale
            if (locale, parent) not in parents:
                parent = {"bazi": "fortune", "ziwei": "fortune", "mbti": "personality"}.get(parent, parent)
            if (locale, parent) not in parents:
                continue
            path = f"{links.prefix(locale)}/topics/{slug}"
            groups[path].append(article)
            metadata[path] = (locale, parent, label)
            tags.append((path, label))
        if tags:
            link_article(article, tags)

    tree = ET.parse(web / "sitemap.xml")
    indexed = {node.text for node in tree.findall(f"{{{NS}}}url/{{{NS}}}loc")}
    translations = defaultdict(dict)
    for path, (locale, _, _) in metadata.items():
        translations[path.rsplit("/", 1)[-1]][locale] = path
    for path, articles in sorted(groups.items()):
        locale, parent, label = metadata[path]
        parent_path = f"{links.prefix(locale)}/topics/{parent}"
        source = parents[locale, parent].read_text()
        styles = "\n".join(re.findall(r'<link\b[^>]*rel="stylesheet"[^>]*>', source))
        page = web / "seo" / path.strip("/") / "index.html"
        if page.exists() or ORIGIN + path in indexed:
            raise ValueError(f"標籤與既有網址重複：{path}")
        page.parent.mkdir(parents=True)
        navigation = re.search(r'<nav class="article-primary-nav[^"]*"[^>]*>.*?</nav>', source, re.S)
        documents = render_pages(web, locale, path, parent_path, links.topic_name(source, locale), label,
                                 articles, styles, navigation[0] if navigation else "")
        parent_links[locale, parent].append((path, label))
        versions = translations[path.rsplit("/", 1)[-1]]
        for current, document in documents:
            route = route_for(path, current)
            target = web / "seo" / route.strip("/") / "index.html"
            target.parent.mkdir(parents=True, exist_ok=True)
            url = ET.SubElement(tree.getroot(), f"{{{NS}}}url")
            ET.SubElement(url, f"{{{NS}}}loc").text = ORIGIN + route
            alternates = []
            for code, translated_path in versions.items():
                if (current - 1) * PAGE_SIZE >= len(groups[translated_path]):
                    continue
                href = ORIGIN + route_for(translated_path, current)
                attrs = {"rel": "alternate", "hreflang": SITE_LOCALES[code]["hreflang"], "href": href}
                ET.SubElement(url, "{http://www.w3.org/1999/xhtml}link", attrs)
                alternates.append(f'<link rel="alternate" hreflang="{attrs["hreflang"]}" href="{href}">')
            target.write_text(document.replace("</head>", "".join(alternates) + "</head>", 1))
    # 大分類的各類型也連到同一個專頁，不另建第二套網址。
    for (locale, parent), page in parents.items():
        sources = {"fortune": ("fortune", "ziwei", "bazi"),
                   "personality": ("personality", "mbti")}.get(parent, (parent,))
        pairs = [pair for source in sources for pair in parent_links.get((locale, source), ())]
        product = next((key for key, topics in links.PRODUCT_TOPICS.items() if parent in topics), None)
        document = page.read_text()
        # 主題同義詞留在描述資料；沒有可前往的標籤時一併拿掉容器。
        document = re.sub(r'<div\b[^>]*\bdata-article-tags[^>]*>\s*</div>', "", document, count=1)
        if not product:
            route = f"{links.prefix(locale)}/topics/{parent}"
            # 跨產品主題的末層麵包屑只標示位置。
            document = re.sub(r'<a href="' + re.escape(route) + r'" data-product-crumb aria-current="page">([^<]*)</a>',
                              r'<span data-product-crumb aria-current="page">\1</span>', document, count=1)
            page.write_text(render_topic_index(document, locale, parent, product))
            continue
        if pairs:
            document = type_directory(document, locale, pairs, groups, parent)
        base = links.prefix(locale)
        product_url = f"{base}/articles/{product}"
        product_label = SITE_LOCALES[locale]["ui"][product]
        crumb = f'<a href="{product_url}" data-product-crumb>{links.esc(product_label)}</a>'
        document = re.sub(r'<a href="[^"]+" data-product-crumb[^>]*>[^<]*</a>', lambda _: crumb, document, count=1)
        document = document.replace("data-title-separator hidden", "data-title-separator")
        title = links.topic_name(document, locale)
        if parent in ("ziwei", "bazi"):
            title = links.FORTUNE_METHODS[locale][0 if parent == "ziwei" else 1]
        latest = SITE_LOCALES[locale]["ui"]["latestArticles"]
        document = re.sub(r'(<span[^>]* data-title-crumb[^>]*>)[^<]*(</span>)',
                          lambda m: m[1] + links.esc(title) + m[2], document, count=1)
        trail = breadcrumb_data([("Pantheon", f"{base}/articles"), (latest, f"{base}/articles"), (product_label, product_url),
                                 (title, f"{base}/topics/{parent}")])
        document = re.sub(r'(<script[^>]*id="breadcrumb-jsonld"[^>]*>).*?(</script>)',
                          lambda m: m[1] + json.dumps(trail, ensure_ascii=False) + m[2], document, count=1, flags=re.S)
        document = document.replace("data-title-crumb hidden", "data-title-crumb")
        page.write_text(render_topic_index(document, locale, parent, product))
    # 分類頁原有的小標籤也走同一個正式網址。
    for page, locale, category in links.hub_pages(web):
        if not category or category == "fortune":
            continue
        # 精選具體類型，完整清單留給各主題頁；依同語資料排序，避免空連結。
        topics = links.PRODUCT_TOPICS.get(category, ())
        picks = sorted(((path, label) for path, (lang, owner, label) in metadata.items()
                        if lang == locale and owner in topics), key=lambda pair: (-len(groups[pair[0]]), pair[0]))
        if category != "personality" and category != "astro":
            picks = picks[:6]
        markup = page.read_text()
        section = re.search(r'<section class="article-topic-index".*?</nav></details></section>', markup, re.S)
        if section and picks:
            if category == "personality":
                picks.sort(key=lambda pair: pair[1].casefold())
            title = links.DIRECTORY_LABELS[locale][links.PRODUCT_INDEX_LABEL[category]]
            entries = []
            for path, label in picks:
                count = terms.UI[locale]["n"].format(n=len(groups[path]))
                entries.append(f'<a href="{links.esc(path)}"><strong>{links.esc(label)}</strong>'
                               f'<small>{links.esc(count)}</small></a>')
            extra = (f'<div class="directory-types"><h2><span class="directory-motif" aria-hidden="true"></span>'
                     f'{links.esc(title)}</h2><div class="directory-type-grid">{"".join(entries)}</div></div>')
            guide = '<div class="directory-guide">'
            replacement = section[0].replace(guide, extra + guide, 1)
            page.write_text(markup[:section.start()] + replacement + markup[section.end():])
    tree.write(web / "sitemap.xml", encoding="utf-8", xml_declaration=True)
    return len(groups)
