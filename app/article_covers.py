"""文章封面與分享中繼資料共用同一份網址對照。"""
import html
import json
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit


@lru_cache(maxsize=1)
def cover_index():
    path = Path(__file__).resolve().parents[1] / "config/article_covers.json"
    return json.loads(path.read_text(encoding="utf-8"))


def cover_image(canonical):
    url = urlsplit(canonical)
    cover = cover_index().get(url.path)
    if cover:
        return {
            "@type": "ImageObject",
            "url": f"{url.scheme}://{url.netloc}{cover['src']}",
            "width": 1280, "height": 720, "caption": cover["alt"],
        }


def render_cover(markup, canonical):
    image = cover_image(canonical)
    if not image:
        return markup
    address = html.escape(image["url"], quote=True)
    alt = html.escape(image["caption"], quote=True)
    src = html.escape(urlsplit(image["url"]).path, quote=True)
    for attr, key in (("property", "og:image"), ("name", "twitter:image")):
        start = f'<meta {attr}="{key}" content="'
        before, marker, after = markup.partition(start)
        if not marker:
            raise ValueError(f"文章模板缺少 {key}")
        markup = before + marker + address + '"' + after.split('"', 1)[1]
    tags = [
        '<link rel="stylesheet" href="/static/article-cover-v1.css" />',
        f'<meta property="og:image:alt" content="{alt}" />',
        '<meta property="og:image:type" content="image/webp" />',
        '<meta property="og:image:width" content="1280" />',
        '<meta property="og:image:height" content="720" />',
        f'<meta name="twitter:image:alt" content="{alt}" />',
    ]
    markup = markup.replace("</head>", "\n".join(tags) + "\n</head>", 1)
    header = '<header class="article-page-header article-theme-hero">'
    if header not in markup:
        raise ValueError("缺少文章頁首")
    poster = f'<img class="article-cover" src="{src}" alt="{alt}" width="1280" height="720" fetchpriority="high" />'
    return markup.replace(header, header.replace('hero"', 'hero has-article-cover"') + poster, 1)
