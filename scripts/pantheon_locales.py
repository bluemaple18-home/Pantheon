"""全站語言清單與文字：唯一來源是 app/web/static/site-locales.js，網站與 Python 共讀同一份。"""
from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any


SITE_LOCALES_PATH = Path(__file__).resolve().parents[1] / "app/web/static/site-locales.js"
_PREFIX = "export const SITE_LOCALES = "


def load_site_locales(path: Path = SITE_LOCALES_PATH) -> dict[str, dict[str, Any]]:
    """讀取等號後的純 JSON；格式不符直接報錯，不猜測。"""
    text = path.read_text(encoding="utf-8")
    _, separator, payload = text.partition(_PREFIX)
    if not separator:
        raise ValueError("site locale file is missing its export")
    value = json.loads(payload.strip().removesuffix(";"))
    if not isinstance(value, dict) or not value or "zh-Hant" not in value:
        raise ValueError("site locale file must define zh-Hant")
    return value


SITE_LOCALES = load_site_locales()
DEFAULT_SITE_LOCALE = "zh-Hant"
SITE_LOCALE_CODES = tuple(SITE_LOCALES)
# 各語言自己寫、自己審的語系；中文題庫另有代號 zh-TW。
NATIVE_LOCALES = tuple(code for code in SITE_LOCALES if code != DEFAULT_SITE_LOCALE)
MATRIX_LOCALES = ("zh-TW", *NATIVE_LOCALES)
# 舊的「中文翻譯」線只涵蓋這三語；之後新增的語言一律原生寫作，不進翻譯。
TRANSLATION_LOCALES = ("en", "ja", "ko")

_GLOBE = ('<svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true"><path d="M10 2.500a7.500 7.500 0 1 0 0 15a7.500 7.500 0 0 0 0-15zM2.500 10h15M10 2.500'
          'c2.600 2.300 3.500 4.800 3.500 7.500s-.9 5.200-3.500 7.500c-2.600-2.300-3.500-4.800-3.500-7.500s.9-5.200 3.500-7.500z" '
          'fill="none" stroke="currentColor" stroke-width="1.200"/></svg>')


def language_menu_html(current: str, links: dict[str, str], *, label: str, unavailable: str) -> str:
    """全站共用的語言選單；本頁沒有該語言版本時，改連到那個語言的文章首頁並註明。"""
    items = []
    for code, value in SITE_LOCALES.items():
        name = value["label"]
        if code == current:
            items.append(f'<span class="is-current" aria-current="page" lang="{code}" data-locale="{code}">{name}</span>')
        elif code in links:
            items.append(f'<a href="{html.escape(links[code], quote=True)}" hreflang="{code}" lang="{code}" data-locale="{code}">{name}</a>')
        else:
            items.append(f'<a class="is-fallback" href="{value["prefix"]}/articles" title="{html.escape(unavailable, quote=True)}" '
                         f'hreflang="{code}" lang="{code}" data-locale="{code}">{name}</a>')
    return (f'<div class="article-language-switcher" role="group" aria-label="{html.escape(label, quote=True)}" data-language-switcher>'
            f'<details class="language-menu"><summary>{_GLOBE}<span lang="{current}">{SITE_LOCALES[current]["label"]}</span></summary>'
            f'<span class="language-menu-list">{"".join(items)}</span></details></div>')
