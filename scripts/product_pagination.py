"""在完整產品模板建好後，輸出具有固定網址的文章分頁。"""
import json
import re
import xml.etree.ElementTree as ET

from scripts.prerender_article_shells import (
    ARTICLE_HUB_CARDS_END, ARTICLE_HUB_CARDS_START, SITE_ORIGIN, WEB_DIR,
    _product_hub_cards_by_locale, _render_hub_cards_html,
)
from scripts.article_internal_links import hub_pages

from scripts.article_pagination import LABELS, PAGE_SIZE, navigation, route_for


def structured(markup, key, change):
    pattern = rf'(<script type="application/ld\+json" id="{key}-jsonld">)(.*?)(</script>)'
    def update(match):
        data = json.loads(match[2])
        change(data)
        payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
        return match[1] + payload + match[3]
    return re.sub(pattern, update, markup, count=1, flags=re.S)


def build():
    catalogs = _product_hub_cards_by_locale(full_catalog=True)
    sitemap = ET.parse(WEB_DIR / "sitemap.xml")
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    for path, locale, product in hub_pages(WEB_DIR):
        if not product:
            continue
        cards = catalogs[locale][product]
        total = (len(cards) + PAGE_SIZE - 1) // PAGE_SIZE
        if total < 2:
            continue
        base = "/" + path.parent.relative_to(WEB_DIR / "seo").as_posix()
        template = path.read_text()
        block = re.search(re.escape(ARTICLE_HUB_CARDS_START) + ".*?" + re.escape(ARTICLE_HUB_CARDS_END)
                          + r"\s*</div>", template, re.S)
        if not block or [c["path"] for c in cards[:PAGE_SIZE]] != re.findall(r'class="home-article-card" href="([^"]+)"', block[0]):
            raise ValueError(f"產品分頁與首頁清單不一致：{base}")
        for current in range(1, total + 1):
            batch = cards[(current - 1) * PAGE_SIZE:current * PAGE_SIZE]
            body = _render_hub_cards_html(batch) + "\n</div>" + navigation(base, current, total, locale)
            page = template[:block.start()] + body + template[block.end():]
            if current == 1:
                path.write_text(page)
                continue
            route = route_for(base, current)
            url = SITE_ORIGIN + route
            label = LABELS[locale][2].format(n=current)
            page = re.sub(r'<link rel="alternate" hreflang="[^"]+"[^>]*>', "", page)
            page = page.replace(f'rel="canonical" href="{SITE_ORIGIN}{base}"', f'rel="canonical" href="{url}"')
            page = page.replace(f'property="og:url" content="{SITE_ORIGIN}{base}"', f'property="og:url" content="{url}"')
            page = re.sub(r'(<title>|<meta (?:name="twitter:title"|property="og:title") content=")([^"<]+)',
                          lambda m: m[1] + m[2] + " · " + label, page)
            page = re.sub(r'(<h2 id="latest-articles-title">[^<]+)', lambda m: m[1] + " · " + label, page)
            def collection(data):
                data.update(url=url, name=data["name"] + " · " + label,
                            hasPart=[{"@type": "Article", "name": c["title"], "url": SITE_ORIGIN + c["path"]} for c in batch])
            def breadcrumbs(data):
                items = data["itemListElement"]
                items.append({"@type": "ListItem", "position": len(items) + 1, "name": label, "item": url})
            page = structured(structured(page, "article", collection), "breadcrumb", breadcrumbs)
            page = re.sub(r'(<nav class="articles-hub-breadcrumb[^>]+>.*?)</nav>',
                          lambda m: m[1] + f'<span aria-hidden="true">/</span><span aria-current="page">{label}</span></nav>',
                          page, count=1, flags=re.S)
            target = path.parent / "page" / str(current) / "index.html"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(page)
            entry = ET.SubElement(sitemap.getroot(), ns + "url")
            ET.SubElement(entry, ns + "loc").text = url
    sitemap.write(WEB_DIR / "sitemap.xml", encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    build()
