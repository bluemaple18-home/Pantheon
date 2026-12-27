"""新增語言時的完整性檢查：任何按語言分的設定漏掉一種語言就失敗，不必靠人記得要改哪些檔案。"""
from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

from scripts.pantheon_locales import MATRIX_LOCALES, NATIVE_LOCALES, SITE_LOCALES, TRANSLATION_LOCALES

ROOT = Path(__file__).resolve().parents[1]
MODULES = (
    "scripts.agy_seo_copy_pipeline",
    "scripts.agy_multilingual_pipeline",
    "scripts.agy_content_publisher",
    "scripts.agy_gemini_coordinator",
    "scripts.article_internal_links",
    "scripts.article_link_terms",
    "scripts.prerender_article_shells",
)
# 只給「中文翻譯」舊線用的設定；新語言一律原生寫作，不需要這些。
TRANSLATION_ONLY: set[str] = set()



@pytest.mark.parametrize("name", MODULES)
def test_every_per_locale_table_covers_every_native_locale(name: str) -> None:
    module = importlib.import_module(name)
    missing = {
        f"{name}.{key}": sorted(set(NATIVE_LOCALES) - set(value))
        for key, value in vars(module).items()
        if isinstance(value, dict) and set(TRANSLATION_LOCALES) <= set(value)
        and not set(NATIVE_LOCALES) <= set(value) and f"{name}.{key}" not in TRANSLATION_ONLY
    }
    assert missing == {}


@pytest.mark.parametrize("locale", NATIVE_LOCALES)
def test_site_text_has_the_same_fields_in_every_language(locale: str) -> None:
    def keys(value):
        return {key: keys(item) if isinstance(item, dict) else None for key, item in value.items()}

    def effective(code):
        # 首頁可以覆寫分類頁共用的句子，所以比對合併後真正生效的欄位。
        value = SITE_LOCALES[code]
        return keys({**{key: item for key, item in value.items() if key not in ("hubs", "home")}, "page": {**value["hubs"], **value["home"]}})

    assert effective(locale) == effective("en")


def test_publishing_policy_and_banks_cover_the_site_languages() -> None:
    policy = json.loads((ROOT / "config/agy_content_locale_policy.json").read_text())
    assert set(policy["enabled_locales"]) == set(MATRIX_LOCALES)
    banks = ROOT / "artifacts/fortune_council/content_seo_execution/evidence/locale_matrices"
    for locale in NATIVE_LOCALES:
        assert any((banks / locale).glob("*.json")), locale
