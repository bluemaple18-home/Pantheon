"""建站後處理：補站內連結與集結頁，只加連結，不改任何文章文字。

輸入是已產生好的靜態網站目錄；四種語言走同一套流程，差異只在詞表。
瀏覽器端會用頁面內的資料重畫文章，所以連結同時寫進畫面與資料兩處。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import html
import json
from pathlib import Path
import re
from typing import Any

try:
    from scripts import article_archive_names as names
    from scripts import article_link_terms as T
    from scripts.pantheon_locales import SITE_LOCALES
except ModuleNotFoundError:  # 直接以檔案路徑執行時
    from pantheon_locales import SITE_LOCALES
    import article_archive_names as names
    import article_link_terms as T  # type: ignore[no-redef]

MAX_INLINE = 4
GENERAL = ("love", "career", "wealth", "interpersonal", "life-direction")
MAX_RELATED = 5
MIN_INLINE = 2
STYLESHEET = "/static/article-topic-groups.css?v=5"
HYDRATION = re.compile(r'(<script type="application/json" id="article-hydration">)(.*?)(</script>)', re.S)
BODY = re.compile(r'(<section class="article-body"[^>]*data-article-body[^>]*>)(.*?)(</section>)', re.S)
RELATED = re.compile(r'(<section class="article-related[^>]*data-article-related[^>]*><h2>[^<]*</h2><ul[^>]*>)(.*?)(</ul></section>)', re.S)
HIDDEN = re.compile(r'\s*<section class="article-prerender-links"[^>]*data-prerender-internal-links>.*?</section>', re.S)
MISSING_DATE = re.compile(r'\s*<span data-article-date-missing>[^<]*</span>')
TOPIC_VISIBLE = re.compile(r'(<section class="article-hub-visible-links[^>]*data-topic-visible-links)(?: hidden)?>.*?</section>', re.S)
SUBTYPE = re.compile(r"(?<![A-Za-z-])([IE][NS][TF][JP])-([AO][HC])(?![A-Za-z-])")
@dataclass
class Article:
    path: str
    file: Path
    locale: str
    content: dict[str, Any]
    category: str
    number: int
    entities: list[str] = field(default_factory=list)
    entry_for: str = ""
    topics: list[str] = field(default_factory=list)
    inline: list[dict[str, Any]] = field(default_factory=list)

    @property
    def title(self) -> str:
        return self.content["title"]


def prefix(locale: str) -> str:
    return "" if locale == "zh-Hant" else f"/{locale}"


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def title_entities(article: Article, terms: dict[str, re.Pattern[str]]) -> list[str]:
    """從標題找出文章在談誰；依出現順序，去除重複。"""
    title, locale, found = article.title, article.locale, []
    if article.category == "personality" or re.search(r"MBTI|[IE][NS][TF][JP]", title):
        for match in SUBTYPE.finditer(title):
            found.append((match.start(), f"sub:{match[1]}-{match[2]}"))
            found.append((match.start() + 1, f"mbti:{match[1]}"))
        found += [(m.start(), key) for key, rx in terms.items() if key.startswith("mbti:") for m in rx.finditer(title)]
    if article.category == "tarot":
        found.extend((0, key) for key in names.cards_in(title, locale))
    if article.category == "astrology":
        found += [(m.start(), key) for key, rx in terms.items() if key.startswith("sign:") for m in rx.finditer(title)]
        if locale == "zh-Hant" and not found:
            for index, forms in enumerate(T.cells(T.SIGNS, locale)):
                short = "|".join(form[:-1] for form in forms)
                match = re.search(rf"(?:上升|月亮|金星|水星|火星|木星|土星|太陽)(?:{short})", title)
                if match:
                    found.append((match.start(), f"sign:{index}"))
        for index, forms in enumerate(T.cells(T.PLANETS, locale)):
            rx = T.alternation(forms, locale)
            if locale == "ja" and forms[0] == "月":
                rx = "月(?=星座)"
            if locale == "ko" and forms[0] == "달":
                rx = "달(?= 별자리)"
            match = re.search(rx, title)
            if match:
                found.append((match.start(), f"planet:{index}"))
    if article.category == "fortune":
        for index, forms in enumerate(T.cells(T.STARS, locale)):
            for match in re.finditer(T.alternation(forms, locale), title, re.I):
                if locale in ("zh-Hant", "ja") and title[match.end():match.end() + 2] in ("斗數", "斗数"):
                    continue
                if index == 12 and re.search(T.BAZI_HINT[locale], title):
                    continue  # 八字也有「七殺」，不是同一件事
                if index == 0 and re.match(r"\s*(?:dou|astrology)", title[match.end():], re.I):
                    continue
                if locale == "ko" and title[match.end():match.end() + 2] == "두수":
                    continue
                found.append((match.start(), f"star:{index}"))
    ordered = []
    for _, key in sorted(found):
        if key not in ordered:
            ordered.append(key)
    return ordered


def defined_terms(title: str, locale: str) -> list[str]:
    """標題若是「X 是什麼」這類介紹，回傳 X 的幾種寫法；情境文、配對文回傳空清單。"""
    for pattern in T.DEFINITION[locale]:
        match = re.search(pattern, title)
        if match:
            term = match["term"].strip(" 「」『』")
            forms = [term]
            for affix in T.AFFIX[locale]:
                forms += [re.sub(affix, "", form).strip(" 「」『』") for form in forms]
            return [form for form in dict.fromkeys(forms) if form]
    return []


def find_entries(articles: list[Article]) -> dict[tuple[str, str], Article]:
    """找出每個主題的入口文章。只看標題寫法，新發的介紹文章會自動成為入口。"""
    entries: dict[tuple[str, str], Article] = {}
    for article in sorted(articles, key=lambda a: (a.locale, a.number == 0, a.number, a.path)):
        for form in defined_terms(article.title, article.locale):
            key = next((k for k in article.entities if whole_term(form, k, article.locale)), "")
            if key:
                if (article.locale, key) not in entries:
                    entries[article.locale, key] = article
                    article.entry_for = key
                break
    return entries


def whole_term(form: str, key: str, locale: str) -> bool:
    """整個名詞恰好就是這個主題，沒有夾帶其他字。"""
    kind, _, value = key.partition(":")
    if kind == "sub":
        return form == value
    if kind == "tarot" and value.startswith("major"):
        forms = T.cells(T.MAJORS, locale)[int(value.split("-")[1])]
    elif kind in ("planet", "star"):
        forms = T.cells(T.PLANETS if kind == "planet" else T.STARS, locale)[int(value)]
    else:
        return bool(TERMS[locale][key].fullmatch(form))
    return bool(re.fullmatch("|".join(forms), form))


def find_glossary(articles: list[Article]) -> dict[str, list[tuple[re.Pattern[str], Article]]]:
    """由介紹文章的標題自動建立名詞表；同一名詞有多篇介紹時不猜，改由主題頁承接。"""
    claims: dict[tuple[str, str], list[Article]] = defaultdict(list)
    for article in articles:
        if article.entry_for and not article.entry_for.startswith("planet:"):
            continue
        if not article.entry_for and any(k.split(":")[0] in ("mbti", "tarot") for k in article.entities):
            continue  # 牌義、人格的情境文不是名詞介紹
        # 行星光是「月亮」兩字太泛，只用完整的「月亮星座」；其餘名詞也接受去掉類別字的寫法。
        for form in defined_terms(article.title, article.locale)[:1 if article.entry_for else None]:
            # 主題頁本身就叫這個名字時，由主題頁承接，不和單篇互搶。
            owned = any(re.fullmatch(words, form) for words in T.TOPIC_TERMS[article.locale].values())
            if len(form) >= 2 and not owned and not re.search(T.NOT_A_TERM[article.locale], form):
                claims[article.locale, form].append(article)
    glossary: dict[str, list[tuple[re.Pattern[str], Article]]] = defaultdict(list)
    for (locale, form), owners in sorted(claims.items(), key=lambda item: (-len(item[0][1]), item[0])):
        if len(owners) == 1:
            body = re.escape(form)
            pattern = re.compile(rf"\b{body}\b", re.I) if locale in T.WORD_LOCALES else re.compile(body)
            glossary[locale].append((pattern, owners[0]))
    return glossary


def group_of(article: Article) -> tuple[int, str]:
    """集結頁分組：排序值與代號，代號同時當頁內錨點。"""
    for key in article.entities:
        kind, _, value = key.partition(":")
        if kind == "mbti":
            return 100 + T.MBTI_TYPES.index(value), f"mbti-{value.lower()}"
        if kind == "sign":
            return 200 + int(value), f"sign-{int(value) + 1}"
        if kind == "tarot":
            suit = value.split("-")[0]
            return (300, "tarot-major") if suit == "major" else (301 + T.SUITS.index(suit), f"tarot-{suit}")
        if kind == "star":
            return 400, "ziwei-stars"
    if article.category == "fortune":
        if re.search(T.BAZI_HINT[article.locale], article.title):
            return 401, "bazi"
        if re.search(T.STAR_HINT[article.locale], article.title):
            return 400, "ziwei-stars"
        return 402, "houses"
    return 500, f"general-{article.category}"


def group_label(anchor: str, locale: str, sample: Article) -> str:
    ui, (kind, _, value) = T.UI[locale], anchor.partition("-")
    if kind == "mbti":
        return value.upper()
    if kind == "sign":
        return T.cells(T.SIGNS, locale)[int(value) - 1][0]
    if anchor == "tarot-major":
        return ui["major"]
    if kind == "tarot":
        return T.cells(T.SUIT_NAMES, locale)[T.SUITS.index(value)][0]
    if anchor == "ziwei-stars":
        return ui["stars"]
    if anchor in ("bazi", "houses"):
        return ui[anchor]
    label = sample.content.get("productThemeLabel") or sample.content.get("productCrumbLabel") or ""
    return f"{label}：{ui['general']}" if locale == "zh-Hant" else f"{label}: {ui['general']}"


def rank(article: Article) -> tuple[Any, ...]:
    """組內順序：入口文章、分支、單一主題、兩兩配對；同一配對排在一起。"""
    pair = len([k for k in article.entities if k.split(":")[0] in ("mbti", "sign")])
    sub = any(k.startswith("sub:") for k in article.entities)
    return (0 if article.entry_for and not sub else 1 if sub else 2 if pair < 2 else 3,
            [k for k in article.entities if k.split(":")[0] != "sub"], article.category, article.number, article.path)


def grouped(articles: list[Article]) -> list[tuple[str, list[Article]]]:
    groups: dict[tuple[int, str], list[Article]] = defaultdict(list)
    for article in articles:
        groups[group_of(article)].append(article)
    return [(anchor, sorted(items, key=rank)) for (_, anchor), items in sorted(groups.items(), key=lambda g: g[0])]


def choose_inline(article: Article, terms, entries, topic_groups, glossary, topic_names) -> list[dict[str, Any]]:
    """挑二到四個內文連結：同一去處、同一詞只連一次，且只連第一次出現的位置。"""
    locale, own = article.locale, article.path
    base = prefix(locale)
    wanted: list[tuple[int, re.Pattern[str], str]] = []  # 優先序、比對式、去處

    def entity_pattern(key: str, in_title: bool) -> re.Pattern[str] | None:
        kind, _, value = key.partition(":")
        if kind in ("mbti", "sign"):
            return terms[key]
        if kind == "sub":
            return re.compile(rf"(?<![A-Za-z-]){value}(?![A-Za-z-])")
        if kind == "tarot":
            if not value.startswith("major"):
                return terms[key]
            return re.compile(T.major_in_text(T.cells(T.MAJORS, locale)[int(value.split("-")[1])], locale))
        if kind == "star" and article.category == "fortune":
            forms = "|".join(T.cells(T.STARS, locale)[int(value)])
            template = "(?:{x})(?!斗)" if locale == "zh-Hant" and in_title else T.STAR_IN_TEXT[locale]
            return re.compile(template.replace("{x}", forms))
        return None

    for key in article.entities:
        pattern = entity_pattern(key, True)
        if not pattern:
            continue
        entry = entries.get((locale, key))
        if entry and entry.path != own:
            wanted.append((0, pattern, entry.path))
        elif not entry and not key.startswith("sub:"):
            stand_in = Article("", Path(), locale, {"title": ""}, article.category, 0, [key])
            anchor = group_of(stand_in)[1]
            topic = next((t for t in ("mbti", "tarot", "astrology", "ziwei") if anchor in topic_groups.get((locale, t), ())
                          and t in article.topics), "")
            if topic:
                wanted.append((0, pattern, f"{base}/topics/{topic}#{anchor}"))
    family = {"personality": ("mbti:",), "astrology": ("sign:",), "tarot": ("tarot:",), "fortune": ("star:",)}.get(article.category, ())
    for (entry_locale, key), entry in entries.items():
        if entry_locale != locale or key in article.entities or entry.path == own:
            continue
        if key.startswith("sub:"):
            if article.category == "personality":
                wanted.append((1, entity_pattern(key, False), entry.path))
        elif key.startswith(family) if family else False:
            pattern = entity_pattern(key, False)
            if pattern:
                wanted.append((1, pattern, entry.path))
    for pattern, entry in glossary.get(locale, ()):
        # 專業名詞只在同類文章連；綜合類文章（感情、工作等）可以連到各類入口。
        if entry.path != own and (entry.category == article.category or article.category in GENERAL):
            wanted.append((2, pattern, entry.path))
    for topic in article.topics:
        # 沒登記用詞的新主題，直接用主題頁自己的名稱。
        words = T.TOPIC_TERMS[locale].get(topic) or re.escape(topic_names[locale, topic])
        wanted.append((3 if topic in T.CORE_TOPICS else 4, re.compile(words), f"{base}/topics/{topic}"))

    paragraphs = [(s, p, text) for s, section in enumerate(article.content["bodySections"])
                  for p, text in enumerate(section["paragraphs"])]
    used: list[tuple[int, int, int, int]] = []
    chosen: list[dict[str, Any]] = []
    linked_text: set[str] = set()
    counts: dict[int, int] = defaultdict(int)
    destinations: set[str] = set()

    def place(pattern: re.Pattern[str], href: str) -> bool:
        for s, p, text in paragraphs:
            for match in pattern.finditer(text):
                a, b = match.span()
                if match[0] in linked_text:
                    return False
                if any((s, p) == (us, up) and a < ub and ua < b for us, up, ua, ub in used):
                    continue
                used.append((s, p, a, b))
                linked_text.add(match[0])
                destinations.add(href)
                chosen.append({"section": s, "paragraph": p, "start": len(text[:a].encode("utf-16-le")) // 2,
                               "text": match[0], "href": href})
                return True
        return False

    has_topic = any(priority == 3 for priority, _, _ in wanted)
    for priority, pattern, href in sorted(wanted, key=lambda item: item[0]):
        room = MAX_INLINE - (1 if has_topic and priority < 3 else 0)
        if priority == 4:
            room = MIN_INLINE
        if len(chosen) >= room or href in destinations or (priority in (1, 2) and counts[priority] >= 2):
            continue
        if priority == 3 and counts[3] >= (1 if len(chosen) >= MIN_INLINE + 1 else 2):
            continue
        if place(pattern, href):
            counts[priority] += 1
    return sorted(chosen, key=lambda link: (link["section"], link["paragraph"], link["start"]))


TERMS = {locale: T.compile_terms(locale) for locale in T.LOCALES}


def ring_neighbours(articles: list[Article]) -> dict[str, list[Article]]:
    """同組文章排成一圈，各自連到後面幾篇；保證每篇都有人連，也都連到相近文章。"""
    by_key: dict[Any, list[Article]] = defaultdict(list)
    for article in articles:
        if not article.entry_for:
            by_key[article.locale, group_of(article)[1]].append(article)
        else:
            by_key[article.locale, "entry", article.category, article.entry_for.split(":")[0]].append(article)
    merged: dict[Any, list[Article]] = defaultdict(list)
    for key, items in by_key.items():
        merged[key if len(items) >= 4 else (key[0], "small")] += items
    result = {}
    for items in merged.values():
        items.sort(key=lambda a: (a.category, rank(a)))
        for index, article in enumerate(items):
            result[article.path] = [items[(index + step) % len(items)] for step in range(1, min(len(items), 7))]
    return result


def raise_low_inbound(articles: list[Article], related: dict[str, list[dict[str, str]]], ring, minimum: int = 3) -> None:
    """還不到三篇連入的文章，由同圈最近的文章讓出一格；只讓出本來就有很多人連的那一格。"""
    inbound: dict[str, int] = defaultdict(int)
    for article in articles:
        for link in article.inline + related[article.path]:
            inbound[link["href"]] += 1
    before: dict[str, list[Article]] = defaultdict(list)
    for step in range(6):
        for article in articles:
            nearby = ring.get(article.path, [])
            if step < len(nearby):
                before[nearby[step].path].append(article)
    for article in articles:
        for donor in before[article.path]:
            if inbound[article.path] >= minimum:
                break
            links = related[donor.path]
            if any(link["href"] == article.path for link in links + donor.inline):
                continue
            spare = max(links, key=lambda link: inbound[link["href"]], default=None)
            if spare is None or inbound[spare["href"]] <= minimum:
                continue
            inbound[spare["href"]] -= 1
            inbound[article.path] += 1
            links[links.index(spare)] = {"label": article.title, "href": article.path, "kind": spare["kind"]}


def choose_related(article: Article, entries, ring, subtype_pool, by_path, general) -> list[dict[str, str]]:
    """延伸閱讀五篇：內文沒連到的入口、同型分支、相近文章，最後保留一篇原本的跨類推薦。"""
    original = article.content["relatedLinks"]
    kind = original[0]["kind"] if original else article.content.get("uiMessages", {}).get("related", "延伸閱讀")
    in_body = {link["href"] for link in article.inline}
    picked: list[Article] = []

    def add(candidate: Article | None) -> None:
        if candidate and candidate.path != article.path and candidate not in picked:
            picked.append(candidate)

    for key in article.entities[:3]:
        entry = entries.get((article.locale, key))
        if entry and entry.path not in in_body:
            add(entry)
    del picked[2:]
    types = [k[5:] for k in article.entities if k.startswith("mbti:")]
    subtypes = [s for t in types for s in subtype_pool.get((article.locale, t), [])]
    if subtypes:
        if article.entry_for:
            for sub in subtypes[:4]:
                add(sub)
        else:
            if len(picked) < 2:
                add(subtypes[article.number % len(subtypes)])
    # 跨類推薦只選談同一情境（感情、工作等）的綜合文，並依編號輪流，不集中在少數幾篇。
    shared = [a for a in general.get(article.locale, []) if a.path != article.path
              and set(a.topics) & set(article.topics) - set(T.CORE_TOPICS) - {"personality", "upright", "reversed"}]
    cross = shared if article.category not in GENERAL and len(shared) >= 5 else []
    keep = 1 if cross and len(picked) < MAX_RELATED else 0
    for neighbour in ring.get(article.path, []):
        if len(picked) >= MAX_RELATED - keep:
            break
        add(neighbour)
    if keep:
        add(cross[article.number % len(cross)])
    for link in original:
        if len(picked) >= MAX_RELATED:
            break
        add(by_path.get(link["href"]))
    return [{"label": item.title, "href": item.path, "kind": kind} for item in picked[:MAX_RELATED]]


def linked_paragraph(text: str, links: list[dict[str, Any]]) -> str:
    raw, output, cursor = text.encode("utf-16-le"), [], 0
    for link in links:
        start, size = link["start"] * 2, len(link["text"].encode("utf-16-le"))
        output.append(esc(raw[cursor:start].decode("utf-16-le")))
        output.append(f'<a class="article-inline-topic-link" href="{esc(link["href"])}">{esc(link["text"])}</a>')
        cursor = start + size
    output.append(esc(raw[cursor:].decode("utf-16-le")))
    return "".join(output)


def rewrite_body(markup: str, article: Article) -> str:
    """只替換有連結的段落；畫面文字與資料對不上時直接報錯，不猜。"""
    match = BODY.search(markup)
    if not match:
        raise ValueError(f"找不到文章內文：{article.path}")
    body, cursor, output = match[2], 0, []
    for s, section in enumerate(article.content["bodySections"]):
        for p, text in enumerate(section["paragraphs"]):
            found = re.compile(r"<p>(.*?)</p>", re.S).search(body, cursor)
            if not found or html.unescape(found[1]) != text:
                raise ValueError(f"內文與資料不一致：{article.path} 第 {s + 1} 節第 {p + 1} 段")
            links = [link for link in article.inline if (link["section"], link["paragraph"]) == (s, p)]
            output.append(body[cursor:found.start(1)])
            output.append(linked_paragraph(text, links) if links else found[1])
            cursor = found.end(1)
    output.append(body[cursor:])
    return markup[:match.start(2)] + "".join(output) + markup[match.end(2):]


def link_list(items: list[Article]) -> str:
    return ('<ul class="article-link-list article-visible-link-list">'
            + "".join(f'<li><a href="{esc(a.path)}">{esc(a.title)}</a></li>' for a in items) + "</ul>")


def group_block(anchor: str, label: str, items: list[Article], locale: str, is_open: bool) -> str:
    count = T.UI[locale]["n"].format(n=len(items))
    return (f'<details class="article-topic-group" id="{anchor}"{" open" if is_open else ""}>'
            f"<summary><h3>{esc(label)}</h3><span>{esc(count)}</span></summary>{link_list(items)}</details>")


def add_stylesheet(markup: str) -> str:
    return markup.replace("</head>", f'<link rel="stylesheet" href="{STYLESHEET}" /></head>', 1)


def load_articles(web: Path) -> list[Article]:
    articles = []
    for file in sorted((web / "seo").glob("**/articles/*/*/index.html")):
        match = HYDRATION.search(file.read_text(encoding="utf-8"))
        if not match:
            continue
        content = json.loads(match[2])["content"]
        path = content["canonicalPath"]
        category = re.search(r"/articles/([^/]+)/", path)[1]
        number = re.search(r"-(\d+)$", path)
        articles.append(Article(path, file, content["locale"], content, category, int(number[1]) if number else 0))
    return articles


def topic_pages(web: Path) -> dict[tuple[str, str], Path]:
    pages = {}
    for locale in T.LOCALES:
        root = web / "seo" / prefix(locale).strip("/") / "topics"
        for file in sorted(root.glob("*/index.html")):
            pages[locale, file.parent.name] = file
    return pages


def apply_internal_links(web: Path) -> dict[str, int]:
    """先在記憶體算完全部頁面，最後才寫檔；中途出錯不會留下改一半的網站。"""
    articles = load_articles(web)
    by_path = {article.path: article for article in articles}
    for article in articles:
        article.entities = title_entities(article, TERMS[article.locale])
    entries = find_entries(articles)
    glossary = find_glossary(articles)

    pages = topic_pages(web)
    members: dict[tuple[str, str], list[Article]] = {}
    markups = {key: file.read_text(encoding="utf-8") for key, file in pages.items()}
    for (locale, topic), markup in markups.items():
        if locale == "zh-Hant":
            # 中文主題頁原本只列前 24 篇，成員改以文章自己的主題標籤為準。
            items = [a for a in articles if a.locale == locale
                     and any(t.get("href") == f"/topics/{topic}" for t in a.content["displayTagLinks"])]
        else:
            body = BODY.search(markup)
            items = [by_path[href] for href in dict.fromkeys(re.findall(r'<li><a href="([^"]+)"', body[2] if body else ""))
                     if href in by_path]
        # 標籤漏貼、但分類或標題已經明確屬於這個主題的文章也要收進來。
        listed = {a.path for a in items}
        items += [a for a in articles if a.locale == locale and a.path not in listed
                  and (any(k.startswith("mbti:") for k in a.entities) if topic == "mbti"
                       else a.category == topic and topic in ("astrology", "tarot", "fortune", "personality"))]
        members[locale, topic] = items
        for article in items:
            article.topics.append(topic)
    names = {key: topic_name(markup, key[0]) for key, markup in markups.items()}
    groups = {key: grouped(items) for key, items in members.items()}
    anchors = {key: {anchor for anchor, _ in value} for key, value in groups.items()}

    subtype_pool: dict[tuple[str, str], list[Article]] = defaultdict(list)
    for (locale, key), entry in entries.items():
        if key.startswith("sub:"):
            subtype_pool[locale, key[4:8]].append(entry)
    ring = ring_neighbours(articles)
    outputs: dict[Path, str] = {}
    totals = {"articles": len(articles), "inline": 0, "related": 0, "topics": 0, "entries": 0, "hubs": 0, "skipped": 0}

    mentions: dict[tuple[str, str], list[Article]] = defaultdict(list)
    for article in articles:
        for key in article.entities:
            mentions[article.locale, key].append(article)

    suggestions = {}
    general: dict[str, list[Article]] = defaultdict(list)
    for article in articles:
        if article.category in GENERAL:
            general[article.locale].append(article)
    for article in articles:
        article.inline = choose_inline(article, TERMS[article.locale], entries, anchors, glossary, names)
        suggestions[article.path] = choose_related(article, entries, ring, subtype_pool, by_path, general)
    raise_low_inbound(articles, suggestions, ring)

    for article in articles:
        related = suggestions[article.path]
        markup = article.file.read_text(encoding="utf-8")
        try:
            markup = rewrite_body(markup, article)
        except ValueError as error:
            # 單篇對不上就保留那一篇原頁，不拖累其他文章，也不擋發文。
            print(f"站內連結略過單篇：{error}")
            totals["skipped"] += 1
            continue
        match = RELATED.search(markup)
        if match:
            rows = "".join(f'<li><a href="{esc(r["href"])}">{esc(r["label"])}</a></li>' for r in related)
            markup = markup[:match.start(2)] + rows + markup[match.end(2):]
            article.content["relatedLinks"] = related
            totals["related"] += len(related)
        article.content["inlineLinks"] = article.inline
        totals["inline"] += len(article.inline)
        match = HYDRATION.search(markup)
        payload = json.loads(match[2])
        payload["content"] = article.content
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
        markup = markup[:match.start(2)] + encoded + markup[match.end(2):]
        listing = [a for a in mentions[article.locale, article.entry_for] if a is not article] if article.entry_for else []
        if len(listing) >= 3 and not article.entry_for.startswith("sub:"):
            label = entity_label(article.entry_for, article.locale)
            heading = T.UI[article.locale]["entity"].format(x=label)
            section = (f'<section class="article-hub-visible-links ui-panel article-entity-links" aria-label="{esc(heading)}">'
                       f"<h2>{esc(heading)}</h2>{link_list(sorted(listing, key=rank))}</section>")
            markup = insert_before_article_end(markup, section)
            totals["entries"] += 1
        related_section = RELATED.search(markup)
        if related_section:
            # 所有正式文章的延伸閱讀收在文章末尾；保留同一個可供 hydration 使用的節點。
            markup = insert_before_article_end(markup[:related_section.start()] + markup[related_section.end():],
                                               related_section[0])
            faq_label = esc(article.content["uiMessages"]["faq"])
            markup = re.sub(r'(<aside class="article-sidebar" aria-label=")[^"]+(")',
                            lambda m: m[1] + faq_label + m[2], markup, count=1)
        outputs[article.file] = add_stylesheet(MISSING_DATE.sub("", HIDDEN.sub("", markup)))

    for key, file in pages.items():
        locale, _ = key
        markup, match = markups[key], BODY.search(markups[key])
        if not match or (not members[key] and key[1] not in ("ziwei", "bazi")):
            continue
        heading = re.search(r"<h2>.*?</h2>", match[2], re.S)
        blocks = "".join(group_block(anchor, group_label(anchor, locale, items[0]), items, locale, len(groups[key]) <= 3)
                         for anchor, items in groups[key])
        count = T.UI[locale]["count"].format(n=len(members[key]))
        body = f'{heading[0] if heading else ""}<p>{esc(count)}</p><div class="article-topic-groups">{blocks}</div>'
        markup = markup[:match.start(2)] + body + markup[match.end(2):]
        markup = TOPIC_VISIBLE.sub(r"\1 hidden></section>", markup)
        outputs[file] = add_stylesheet(HIDDEN.sub("", markup))
        totals["topics"] += 1

    for file, locale, category in hub_pages(web):
        markup = file.read_text(encoding="utf-8")
        section = hub_section(locale, category, members, groups, names)
        if category:
            markup = product_reading_order(markup, locale, category, section)
        else:
            anchor = '<section class="content-topic-panel" id="editorial-policy"'
            if section and markup.count(anchor) == 1:
                markup = markup.replace(anchor, section + anchor, 1)
        if section:
            markup = add_stylesheet(markup)
            totals["hubs"] += 1
        outputs[file] = HIDDEN.sub("", markup)

    for file, markup in outputs.items():
        file.write_text(markup, encoding="utf-8")
    return totals


def insert_before_article_end(markup: str, section: str) -> str:
    end = markup.rindex("</article>")
    return markup[:end] + section + markup[end:]


def entity_label(key: str, locale: str) -> str:
    kind, _, value = key.partition(":")
    if kind in ("mbti", "sub"):
        return value
    if kind == "sign":
        return T.cells(T.SIGNS, locale)[int(value)][0]
    if kind == "planet":
        return T.cells(T.PLANETS, locale)[int(value)][0]
    if kind == "star":
        name = T.cells(T.STARS, locale)[int(value)][0].replace(" ?", " ")
        return T.STAR_LABEL[locale].format(x=re.sub(r"\[(.).\]", r"\1", name))
    suit, number = value.rsplit("-", 1)
    if suit == "major":
        return T.MAJOR_LABEL[locale].format(x=T.cells(T.MAJORS, locale)[int(number)][0])
    suit_name = T.cells(T.SUIT_NAMES, locale)[T.SUITS.index(suit)][0]
    rank_name = T.cells(T.RANKS, locale)[int(number)][0]
    return T.MINOR_LABEL[locale].format(suit=suit_name, rank=rank_name)


def hub_pages(web: Path) -> list[tuple[Path, str, str]]:
    found = [(web / "articles.html", "zh-Hant", "")] if (web / "articles.html").exists() else []
    for locale in T.LOCALES:
        root = web / "seo" / prefix(locale).strip("/") / "articles"
        if (root / "index.html").exists():
            found.append((root / "index.html", locale, ""))
        found += [(file, locale, file.parent.name) for file in sorted(root.glob("*/index.html"))]
    return found


def topic_name(markup: str, locale: str) -> str:
    title = html.unescape(re.search(r"<h1[^>]*>(.*?)</h1>", markup, re.S)[1]).strip()
    return title.replace(" 相關文章", "").replace("相關文章", "") if locale == "zh-Hant" else title.split(":", 1)[-1].strip()


# 四個產品是主導覽；讀者情境可橫跨產品，但不能決定產品有哪些子類型。
PRODUCT_TOPICS = {"fortune": ("fortune", "ziwei", "bazi"), "personality": ("personality", "mbti"),
                  "tarot": ("tarot", "upright", "reversed"), "astro": ("astrology",)}


DIRECTORY_LABELS = {
    "zh-Hant": ("閱讀情境", "命格索引", "人格類型", "塔羅牌索引", "星座索引"),
    "en": ("Reading themes", "Destiny index", "Personality types", "Tarot card index", "Zodiac index"),
    "ja": ("関心テーマ", "命格一覧", "性格タイプ", "タロットカード一覧", "星座一覧"),
    "ko": ("관심 주제", "명격 목록", "성격 유형", "타로 카드 목록", "별자리 목록"),
    "es": ("Temas de lectura", "Índice de destinos", "Tipos de personalidad", "Índice de cartas", "Índice zodiacal"),
    "th": ("ประเด็นที่สนใจ", "ดัชนีชะตา", "ประเภทบุคลิกภาพ", "ดัชนีไพ่ทาโรต์", "ดัชนีราศี"),
}


PRODUCT_READING_LABELS = {
    "zh-Hant": ("最新文章", "全站閱讀情境", "找我的人格類型", "查看{index}", "{name}主題總覽"),
    "en": ("Latest articles", "Site-wide reading themes", "Find my personality type", "Browse: {index}", "{name} topic overview"),
    "ja": ("最新記事", "サイト全体のテーマ", "自分の性格タイプを探す", "{index}を見る", "{name}の総合ガイド"),
    "ko": ("최신 글", "사이트 전체 관심 주제", "내 성격 유형 찾기", "{index} 보기", "{name} 주제 모음"),
    "es": ("Artículos recientes", "Temas de todo el sitio", "Buscar mi tipo de personalidad", "Explorar: {index}", "Guía de {name}"),
    "th": ("บทความล่าสุด", "ประเด็นจากทั้งเว็บไซต์", "ค้นหาประเภทบุคลิกภาพของฉัน", "ดู{index}", "รวมเรื่อง{name}"),
}
FORTUNE_METHODS = {
    "zh-Hant": ("紫微斗數", "八字"), "en": ("Zi Wei Dou Shu", "BaZi"),
    "ja": ("紫微斗数", "四柱推命"), "ko": ("자미두수", "사주"),
    "es": ("Zi Wei Dou Shu", "BaZi"), "th": ("จื่อเวยโต่วซู", "ปาจื้อ"),
}

PRODUCT_INDEX_LABEL = {"fortune": 1, "personality": 2, "tarot": 3, "astro": 4}


def product_reading_order(markup, locale, category, directory):
    """產品識別、文章與索引各自使用獨立區塊，所有文章依原順序列出。"""
    latest = PRODUCT_READING_LABELS[locale][0]
    markup = re.sub(r'<div class="content-hero-actions ui-actions"[^>]*>.*?</div>', "", markup, count=1, flags=re.S)
    markup = re.sub(r'<nav class="content-hub-grid"[^>]*>.*?</nav>', "", markup, count=1, flags=re.S)
    aside = re.search(r'<aside class="content-topic-panel[^"]*"[^>]*>.*?</aside>', markup, re.S)
    if aside:
        markup = markup[:aside.start()] + markup[aside.end():]
    intro = re.search(r'<div class="content-hero">\s*<div class="content-hero-copy">.*?'
                      r'<span class="content-title-line">(.*?)</span>.*?</h2>\s*'
                      r'<p>(.*?)</p>\s*</div>\s*</div>', markup, re.S)
    if not intro:
        raise ValueError(f"缺少產品導讀：{locale}/{category}")
    subtitle, description = intro.groups()
    markup = markup[:intro.start()] + markup[intro.end():]
    markup = markup.replace('aria-labelledby="content-home-title"', 'aria-labelledby="product-name"', 1)
    if directory:
        rail = f'<aside class="product-reading-rail" aria-label="{esc(T.UI[locale]["topics"])}">{directory}</aside>'
        start = '<section class="article-entry-section"'
        end = r'(<!-- END GENERATED ARTICLE HUB CARDS -->\s*</div>\s*</section>)'
        if markup.count(start) != 1 or not re.search(end, markup):
            raise ValueError("產品閱讀區結構不完整")
        markup = markup.replace(start, '<div class="product-reading-layout">' + rail + start, 1)
        markup = re.sub(end, r'\1</div>', markup, count=1)
    if 'class="home-article-card"' not in markup:
        markup = re.sub(r'(<section class="article-entry-section")(?! hidden)', r'\1 hidden', markup, count=1)
    # 產品識別固定使用同一位引路人，文章標題仍連到對應的內頁。
    image = f"/static/product-guides/{category}.jpg"
    name = SITE_LOCALES[locale]["ui"][category]
    guide = {"zh-Hant": "{name}主題引路人", "en": "{name} guide", "ja": "{name}の案内役",
             "ko": "{name} 안내 캐릭터", "es": "Guía de {name}", "th": "ผู้นำทางสำหรับ{name}"}[locale]
    alt = esc(guide.format(name=name))
    portrait = f'<img class="product-guide-portrait" src="{image}" width="800" height="1000" alt="{alt}" fetchpriority="high">'
    masthead = (f'<header class="product-masthead" aria-labelledby="product-name">{portrait}'
                f'<div class="product-masthead-copy">')
    methods = ""
    if category == "fortune":
        names = FORTUNE_METHODS[locale]
        items = "".join(f'<a href="{prefix(locale)}/topics/{slug}">{esc(label)}<span aria-hidden="true"> ↗</span></a>'
                        for slug, label in zip(PRODUCT_TOPICS["fortune"][1:], names, strict=True))
        methods = f'<nav class="fortune-methods" aria-label="{esc(T.UI[locale]["topics"])}">{items}</nav>'
    markup = re.sub(r'(<nav class="articles-hub-breadcrumb[^"]*"[^>]*>.*?</nav>)',
                    lambda m: masthead + m[1] + f'<h1 id="product-name">{esc(name)}</h1>'
                    f'<p class="product-subtitle">{subtitle}</p><p class="product-introduction">{description}</p>{methods}</div></header>',
                    markup, count=1, flags=re.S)
    markup = re.sub(r'(<div class="topbar-title-copy">)\s*<p class="eyebrow">.*?</p>\s*<h1>.*?</h1>',
                    lambda m: m[1] + f'<a class="product-home-link" href="{prefix(locale)}/articles">Pantheon</a>',
                    markup, count=1, flags=re.S)
    for field, key in (("property", "og:image"), ("name", "twitter:image")):
        markup = re.sub(rf'(<meta {field}="{key}" content="https?://[^/"]+)/[^"]+(" */?>)',
                        lambda m: m[1] + image + m[2] + f'<meta {field}="{key}:alt" content="{alt}">', markup, count=1)
    markup = markup.replace('as="image" href="/static/pantheon-orb-alpha-poster.webp" type="image/webp"',
                            f'as="image" href="{image}" type="image/jpeg"', 1)
    return re.sub(r'<h2 id="latest-articles-title">.*?</h2>',
                  lambda _: f'<h2 id="latest-articles-title">{esc(latest)}</h2>', markup, count=1, flags=re.S)


def hub_section(locale, category, members, groups, names) -> str:
    """首頁從四產品進入；產品頁僅列所屬主題與有本站文章支撐的跨產品情境。"""
    base, ui = prefix(locale), T.UI[locale]
    hub = f"{base}/articles/{category}"
    topics = [(topic, items) for (item_locale, topic), items in members.items() if item_locale == locale and items
              and (not category or topic in PRODUCT_TOPICS.get(category, ())
                   or (topic in GENERAL and any(a.content.get("productHref") == hub for a in items)))]
    topics.sort(key=lambda item: (-len(item[1]), item[0]))
    if not topics:
        return ""
    counts = {topic: len(items) for topic, items in topics}
    families = [(topics[0], product, topics[1:]) for product, topics in PRODUCT_TOPICS.items()]
    tiles, used = [], set()
    def topic_link(topic, primary=False, destination=None):
        label = esc(names[locale, topic])
        if category and topic == PRODUCT_TOPICS[category][0]:
            label = esc(PRODUCT_READING_LABELS[locale][4].format(name=names[locale, topic]))
        count = esc(ui["n"].format(n=counts[topic]))
        css = "topic-tile-title" if primary else "topic-directory-link"
        href = destination or f"{base}/topics/{topic}"
        return (f'<a class="{css}" href="{href}"><span>{label}</span>'
                + (f'<small>{count}</small>' if not destination else "") + "</a>")

    if category:
        owned = PRODUCT_TOPICS[category]
        # 命盤的兩個體系已並列於介紹下；右欄保留總覽與閱讀情境。
        sidebar_topics = owned[:1] if category == "fortune" else owned
        main_links = "".join(topic_link(topic) for topic in sidebar_topics if topic in counts)
        shared_links = "".join(topic_link(topic) for topic, _ in topics if topic not in owned)
        related = (f'<div class="directory-context"><h2>{esc(PRODUCT_READING_LABELS[locale][1])}</h2><div class="directory-rows">{shared_links}</div></div>'
                   if shared_links else "")
        title = esc(ui["topics"])
        index = esc(DIRECTORY_LABELS[locale][PRODUCT_INDEX_LABEL[category]])
        summary = title if category == "fortune" else f"{index} · {title}"
        return (f'<section class="article-topic-index" id="topic-directory" aria-label="{title}">'
                f'<details class="product-index-disclosure"><summary>{summary}</summary>'
                f'<nav class="product-directory" aria-label="{title}"><div class="directory-guide">'
                f'<h2>{title}</h2><div class="directory-rows">{main_links}</div></div>{related}</nav></details></section>')

    for parent, theme, children in families:
        available = [topic for topic in (parent, *children) if topic in counts]
        if not available:
            continue
        first, *rest = available
        used.update(available)
        if category and category != theme:
            continue
        tiles.append(f'<div class="topic-directory-tile" data-product-theme="{theme}">'
                     '<span class="topic-motif" aria-hidden="true"></span>'
                     + topic_link(first, True, None if category else f"{base}/articles/{theme}") + "".join(topic_link(topic) for topic in rest) + "</div>")
    secondary = "".join(topic_link(topic) for topic, _ in topics if topic not in used)
    sections = '<div class="topic-directory-tiles">' + "".join(tiles) + "</div>" if tiles else ""
    if secondary:
        sections += f'<div class="topic-directory-list">{secondary}</div>'
    return (f'<section class="article-topic-index" id="topic-directory" aria-label="{esc(ui["topics"])}">'
            f'<h2>{esc(ui["topics"])}</h2><nav aria-label="{esc(ui["topics"])}">{sections}</nav></section>')
