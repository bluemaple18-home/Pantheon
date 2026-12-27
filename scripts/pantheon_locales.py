"""全站語言清單與文字：唯一來源是 app/web/static/site-locales.js，網站與 Python 共讀同一份。"""
from __future__ import annotations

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
