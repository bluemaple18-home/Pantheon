"""驗建站後處理的站內連結：文字不變、連結有效、四語共用同一套規則。"""
from html import unescape
import json
from pathlib import Path
import re
import subprocess

import pytest

from scripts import article_internal_links as links
from scripts import article_link_terms as terms
from scripts.pantheon_locales import NATIVE_LOCALES

ROOT = Path(__file__).resolve().parents[1]
TYPES = terms.MBTI_TYPES


def make_article(web, path, title, paragraphs, *, locale="zh-Hant", tags=(), related=(), dated=True):
    content = {"title": title, "locale": locale, "canonicalPath": path, "productThemeLabel": "人格",
               "uiMessages": {"related": "延伸閱讀", "faq": "常見問題"},
               "bodySections": [{"heading": "段落", "paragraphs": list(paragraphs)}],
               "displayTagLinks": [{"label": t, "href": f"/topics/{t}"} for t in tags],
               "relatedLinks": [{"label": "舊", "href": h, "kind": "延伸閱讀"} for h in related]}
    payload = json.dumps({"version": 1, "path": path, "content": content}, ensure_ascii=False).replace("<", "\\u003c")
    body = "<h2>段落</h2>" + "".join(f"<p>{links.esc(p)}</p>" for p in paragraphs)
    meta = "" if dated else "<span data-article-date-missing>更新日期待真實資料補齊</span>"
    file = web / "seo" / path.lstrip("/") / "index.html"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        f"<html><head></head><body><article><p>{meta}</p>"
        f'<section class="article-body" aria-label="文" data-article-body>{body}</section>'
        '<section class="article-related ui-panel" data-article-related><h2>延伸閱讀</h2><ul class="x"><li><a href="/old">舊</a></li></ul></section>'
        '<section class="article-prerender-links" aria-label="文章內鏈" hidden data-prerender-internal-links><nav><a href="/x">x</a></nav></section>'
        f'</article><script type="application/json" id="article-hydration">{payload}</script></body></html>', encoding="utf-8")
    return file


def make_topic(web, locale, topic, hrefs):
    base = links.prefix(locale)
    file = web / "seo" / base.strip("/") / "topics" / topic / "index.html"
    file.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f'<li><a href="{h}">t</a><span>x</span></li>' for h in hrefs)
    file.write_text(f'<html><head></head><body><article><h1>{topic}</h1>'
                    f'<section class="article-body" data-article-body><h2>{topic}</h2><p>目前收錄 24 篇文章。</p><ul>{rows}</ul></section>'
                    '<section class="article-hub-visible-links ui-panel" aria-label="相關文章" data-topic-visible-links><h2>相關文章</h2></section>'
                    "</article></body></html>", encoding="utf-8")
    return file


@pytest.fixture
def web(tmp_path):
    base = "/articles/personality/personality-"
    for number, kind in ((5, "INTJ"), (6, "INFP"), (7, "INFJ")):
        make_article(tmp_path, f"{base}{number:04}", f"{kind} 是什麼？", [f"{kind} 常被問到。"], tags=("mbti",))
    make_article(tmp_path, f"{base}0032", "INFJ-OC 是什麼？", ["INFJ-OC 屬於 INFJ。INFJ 有 MBTI 背景 <b>&。"], tags=("mbti",), dated=False)
    for number in range(100, 130):
        make_article(tmp_path, f"{base}{number:04}", f"INFJ和INTJ配對第{number}篇", ["😀 INFJ和INTJ在MBTI裡不同，INFJ再出現一次。"], tags=("mbti",))
    make_topic(tmp_path, "zh-Hant", "mbti", [f"{base}0005"])
    for locale, title, text in (("en", "INFJ and INTJ at work", "INFJ and INTJ differ in MBTI terms."),
                                ("ja", "INFJとINTJの相性", "INFJとINTJはMBTIで違います。"),
                                ("ko", "INFJ와 INTJ 궁합", "INFJ와 INTJ는 MBTI에서 다릅니다."),
                                ("es", "INFJ y INTJ en el trabajo", "INFJ y INTJ difieren según el MBTI."),
                                ("th", "INFJ กับ INTJ ในที่ทำงาน", "INFJ กับ INTJ ต่างกันในมุมของ MBTI")):
        paths = [f"/{locale}/articles/personality/personality-{n}" for n in range(4000, 4006)]
        for path in paths:
            make_article(tmp_path, path, title, [text], locale=locale)
        make_topic(tmp_path, locale, "mbti", paths)
    return tmp_path


def read(web, path):
    markup = (web / "seo" / path.lstrip("/") / "index.html").read_text(encoding="utf-8")
    return markup, json.loads(links.HYDRATION.search(markup)[2])["content"]


def test_內文連結不改任何文字且畫面與資料一致(web):
    before = {a.path: a.content["bodySections"] for a in links.load_articles(web)}
    links.apply_internal_links(web)
    for path, sections in before.items():
        markup, content = read(web, path)
        assert content["bodySections"] == sections
        shown = re.findall(r"<p>(.*?)</p>", links.BODY.search(markup)[2], re.S)
        assert [unescape(re.sub(r"</?a[^>]*>", "", p)) for p in shown] == [p for s in sections for p in s["paragraphs"]]
        in_page = re.findall(r'class="article-inline-topic-link" href="([^"]+)">([^<]+)<', markup)
        assert in_page == [(link["href"], link["text"]) for link in content["inlineLinks"]]
        assert len(in_page) <= links.MAX_INLINE
        assert len({href for href, _ in in_page}) == len(in_page) == len({text for _, text in in_page})
        for link in content["inlineLinks"]:
            raw = content["bodySections"][link["section"]]["paragraphs"][link["paragraph"]].encode("utf-16-le")
            assert raw[link["start"] * 2:].decode("utf-16-le").startswith(link["text"])
        assert path not in [href for href, _ in in_page]


def test_配對文章連到兩個入口文章與主題頁(web):
    links.apply_internal_links(web)
    _, content = read(web, "/articles/personality/personality-0100")
    assert [(l["text"], l["href"]) for l in content["inlineLinks"]] == [
        ("INFJ", "/articles/personality/personality-0007"), ("INTJ", "/articles/personality/personality-0005"), ("MBTI", "/topics/mbti")]
    _, sub = read(web, "/articles/personality/personality-0032")
    assert sub["inlineLinks"][0] == {"section": 0, "paragraph": 0, "start": 11, "text": "INFJ", "href": "/articles/personality/personality-0007"}


@pytest.mark.parametrize("locale", NATIVE_LOCALES)
def test_其他語言沒有入口文章時連到同語言主題頁的分組(web, locale):
    links.apply_internal_links(web)
    _, content = read(web, f"/{locale}/articles/personality/personality-4000")
    assert [(l["text"], l["href"]) for l in content["inlineLinks"]] == [
        ("INFJ", f"/{locale}/topics/mbti#mbti-infj"), ("MBTI", f"/{locale}/topics/mbti")]
    topic = (web / f"seo/{locale}/topics/mbti/index.html").read_text(encoding="utf-8")
    assert 'id="mbti-infj"' in topic


def test_主題頁列出全部文章並分組(web):
    links.apply_internal_links(web)
    topic = (web / "seo/topics/mbti/index.html").read_text(encoding="utf-8")
    listed = re.findall(r'<li><a href="([^"]+)"', topic)
    assert len(listed) == len(set(listed)) == 34
    assert "目前收錄 34 篇文章" in topic and "目前收錄 24 篇" not in topic
    assert [h for h in re.findall(r"<h3>([^<]+)", topic)] == ["INTJ", "INFJ", "INFP"]
    assert "data-topic-visible-links hidden></section>" in topic


def test_入口文章列出該主題全部文章_隱藏區塊與待補齊字樣移除(web):
    links.apply_internal_links(web)
    entry, _ = read(web, "/articles/personality/personality-0007")
    section = entry.split("article-entity-links", 1)[1].split("</section>", 1)[0]
    assert section.count("<li>") == 31
    markup, _ = read(web, "/articles/personality/personality-0032")
    assert "待真實資料補齊" not in markup and "data-prerender-internal-links" not in markup


def test_延伸閱讀沒有重複與自己且每篇都有人連(web):
    links.apply_internal_links(web)
    inbound = {}
    for article in links.load_articles(web):
        hrefs = [r["href"] for r in article.content["relatedLinks"]]
        assert 3 <= len(hrefs) == len(set(hrefs)) <= links.MAX_RELATED and article.path not in hrefs
        assert all(set(r) == {"label", "href", "kind"} for r in article.content["relatedLinks"])
        for href in hrefs + [l["href"] for l in article.content["inlineLinks"]]:
            inbound[href] = inbound.get(href, 0) + 1
    assert all(inbound.get(a.path, 0) >= 3 for a in links.load_articles(web))


def test_單篇對不上只略過那一篇(web):
    target = web / "seo/articles/personality/personality-0129/index.html"
    target.write_text(target.read_text(encoding="utf-8").replace("<p>😀 INFJ", "<p>改過 INFJ"), encoding="utf-8")
    before = target.read_bytes()
    totals = links.apply_internal_links(web)
    assert totals["skipped"] == 1 and target.read_bytes() == before
    assert "article-inline-topic-link" in read(web, "/articles/personality/personality-0128")[0]


@pytest.mark.parametrize("locale,title,text", [
    ("zh-Hant", "ESTP-OH 是什麼？新介紹", "ESTP-OH 的內文。"), ("en", "What Is INFJ? A new guide", "INFJ guide."),
    ("ja", "INFJとは？新しい解説", "INFJの解説。"), ("ko", "INFJ란 무엇인가? 새 안내", "INFJ 안내.")])
def test_新發的介紹文章不必登記就自動成為入口(web, locale, title, text):
    path = f"{links.prefix(locale)}/articles/personality/personality-9999"
    make_article(web, path, title, [text], locale=locale, tags=("mbti",))
    if locale == "zh-Hant":
        make_article(web, "/articles/personality/personality-9998", "ESTP和ESTP-OH怎麼相處", ["ESTP-OH 比較外放。"], tags=("mbti",))
    links.apply_internal_links(web)
    reader = "/articles/personality/personality-9998" if locale == "zh-Hant" else f"/{locale}/articles/personality/personality-4000"
    assert path in [link["href"] for link in read(web, reader)[1]["inlineLinks"]]


def test_新名詞由介紹文章標題自動建立(web):
    make_article(web, "/articles/fortune/fortune-9001", "空亡是什麼？八字新名詞", ["空亡的內文。"])
    make_article(web, "/articles/fortune/fortune-9002", "八字流日怎麼安排", ["看流日時會碰到空亡。"])
    links.apply_internal_links(web)
    assert [(l["text"], l["href"]) for l in read(web, "/articles/fortune/fortune-9002")[1]["inlineLinks"]] == [
        ("空亡", "/articles/fortune/fortune-9001")]


def test_程式沒有寫死文章編號():
    for name in ("article_internal_links.py", "article_link_terms.py"):
        source = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert not re.search(r"(?:personality|astrology|tarot|fortune|love|career)-\d{4}", source)
        assert not re.search(r"\.number\s*[<>]=?|[<>]=?\s*article\.number", source)


@pytest.mark.parametrize("locale,category,title,expected", [
    ("zh-Hant", "tarot", "塔羅聖杯九在金錢中代表什麼", "tarot:cups-8"), ("zh-Hant", "tarot", "太陽牌意思", "tarot:major-19"),
    ("en", "tarot", "What Does the Ace of Swords Mean", "tarot:swords-0"), ("en", "tarot", "High Priestess Meaning", "tarot:major-2"),
    ("ja", "tarot", "タロットのソードの10の意味", "tarot:swords-9"), ("ja", "tarot", "ワンドのキングの意味", "tarot:wands-13"),
    ("ko", "tarot", "타로 컵 6번 금전운", "tarot:cups-5"), ("ko", "tarot", "에이스 오브 컵이 연애", "tarot:cups-0"),
    ("zh-Hant", "astrology", "月亮牡羊星座是什麼", "sign:0"), ("ja", "astrology", "ふたご座と確認質問", "sign:2"),
    ("ko", "astrology", "물병자리 업무", "sign:10"), ("en", "astrology", "Virgo at work", "sign:5"),
    ("zh-Hant", "fortune", "紫微斗數七殺在感情中的表現", "star:12"), ("ko", "fortune", "자미두수 천기성이 금전", "star:1"),
])
def test_標題辨識(locale, category, title, expected):
    article = links.Article("/x", Path(), locale, {"title": title}, category, 1)
    assert expected in links.title_entities(article, links.TERMS[locale])


def test_八字七殺不當成紫微七殺():
    article = links.Article("/x", Path(), "zh-Hant", {"title": "八字十神七殺在人際中的表現"}, "fortune", 1)
    assert links.title_entities(article, terms.compile_terms("zh-Hant")) == []
    assert links.group_of(article)[1] == "bazi"


def test_瀏覽器端依位置還原連結且拒絕站外網址():
    source = (ROOT / "app/web/static/article.js").read_text(encoding="utf-8")
    start = source.index("function appendPlannedLinks"); end = source.index("function buildInlineTopicState")
    script = """
const document = { createTextNode: (t) => t, createElement: () => ({}) };
%s
const run = (text, links) => { const out = []; appendPlannedLinks({ append: (x) => out.push(typeof x === "string" ? x : [x.href, x.textContent]) }, text, links); return out; };
console.log(JSON.stringify([
  run("😀 INFJ好", [{ start: 3, text: "INFJ", href: "/a" }]),
  run("INFJ", [{ start: 0, text: "INFJ", href: "//evil.example" }]),
  run("INFJ", [{ start: 1, text: "INFJ", href: "/a" }]),
]));""" % source[start:end]
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == [["😀 ", ["/a", "INFJ"], "好"], ["INFJ"], ["INFJ"]]


@pytest.mark.parametrize("locale,card,card_key,palace", [
    ("zh-Hant", "錢幣侍者", "tarot:pentacles-10", "事業宮"),
    ("en", "page of pentacles", "tarot:pentacles-10", "Career Palace"),
    ("ja", "金貨のペイジ", "tarot:pentacles-10", "官禄宮"),
    ("ko", "펜타클 시종", "tarot:pentacles-10", "관록궁"),
    ("es", "Sota de Oros", "tarot:pentacles-10", "Palacio de la Carrera"),
    ("th", "ไพ่ Page of Pentacles", "tarot:pentacles-10", "เรือนการงาน"),
])
def test_六語系原始標籤可獨立提供分類(locale, card, card_key, palace):
    from scripts.article_tag_archives import memberships
    for family, label, expected in (("tarot", card, card_key.replace(":", "-")),
                                    ("fortune", palace, "ziwei-palace-career")):
        content = {"title": "…", "displayTags": [], "tags": [label], "product": family}
        article = links.Article("/x", Path(), locale, content, family, 1)
        assert set(memberships(article)) == {expected}
