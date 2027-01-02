import ast
from functools import lru_cache
import html
import shutil
from types import SimpleNamespace
from typing import Any
from fastapi.testclient import TestClient
import json
from pathlib import Path
import re
import subprocess
import xml.etree.ElementTree as ET

import pytest

from scripts import agy_seo_copy_pipeline as pipeline
from main import (
    ARTICLE_CONTENT_REFRESH_DATE,
    ARTICLE_PUBLISHED_DATE,
    ARTICLE_TAROT_COMPLETION_DATE,
    ARTICLE_UPDATED_DATE,
    ARTICLES_HUB_UPDATED_DATE,
    EXPANSION_50_PATHS,
    EXPANSION_50C_PATHS,
    EXPANSION_50D_PATHS,
    RAW_ARTICLE_META,
    TAROT_COMPLETION_PATHS,
    TAROT_CARD_FACE_REFRESH_PATHS,
    UPDATED_ARTICLE_PATHS,
    app,
    article_updated_date,
)
from scripts.competitor_seo_tool import endpoint_label
from scripts.pantheon_locales import NATIVE_LOCALES, SITE_LOCALES, language_menu_html
from scripts.prerender_article_shells import (
    ARTICLE_PRERENDER_REWRITE,
    LEGACY_REDIRECTS,
    PRERENDER_ARTICLES,
    PRERENDER_HUBS,
    PRERENDER_ROUTES,
    PRERENDER_TOPICS,
    TOPIC_PRERENDER_REWRITE,
    build_policy_v2_audit,
    prerender_artifact_findings,
    render_article_specific_shell,
)
from scripts.update_articles_hub_dates import render_articles_hub_dates


ARTICLE_CACHE_TOKEN = "agy-auto-new-v1-20270102-059-01"

NATIVE_PUBLIC_ARTICLE_PATHS = [
    "/en/articles/astrology/v2-zodiac-aries-work",
    "/ko/articles/astrology/v2-zodiac-aries-work",
    "/en/articles/astrology/v2-zodiac-gemini-work",
    "/en/articles/astrology/v2-zodiac-leo-work",
    "/en/articles/astrology/zodiac-aries-meeting-handover",
    "/ko/articles/astrology/v2-zodiac-gemini-work",
    "/ja/articles/astrology/zodiac-leo-schedule-change",
    "/ko/articles/astrology/zodiac-virgo-meeting-handover",
    "/ko/articles/astrology/zodiac-libra-schedule-change",
    "/ko/articles/astrology/zodiac-aries-meeting-notes",
    "/en/articles/astrology/zodiac-aries-priority-change",
    "/en/articles/astrology/zodiac-aries-feedback-questions",
    "/ja/articles/astrology/zodiac-aries-reply-pace",
    "/en/articles/astrology/zodiac-aries-team-boundaries",
    "/ja/articles/astrology/zodiac-aries-clarifying-questions",
    "/ko/articles/astrology/zodiac-aries-change-confirmation",
    "/en/articles/astrology/zodiac-taurus-meeting-followup",
    "/ko/articles/astrology/zodiac-aries-feedback-expressions",
    "/ja/articles/astrology/zodiac-aries-declining-requests",
    "/en/articles/astrology/v2-zodiac-taurus-work",
    "/ko/articles/astrology/v2-zodiac-taurus-work",
    "/en/articles/astrology/zodiac-aries-task-handover-questions",
    "/en/articles/astrology/zodiac-aries-meeting-followup",
    "/ko/articles/astrology/zodiac-aries-shared-roles",
    "/ko/articles/astrology/zodiac-aries-handover-checks",
    "/en/articles/astrology/zodiac-taurus-priority-change",
    "/ko/articles/astrology/zodiac-taurus-meeting-notes",
    "/en/articles/astrology/zodiac-taurus-feedback-questions",
    "/en/articles/astrology/zodiac-taurus-task-handover-questions",
    "/ko/articles/astrology/zodiac-taurus-change-confirmation",
    "/en/articles/astrology/zodiac-gemini-task-handover-questions",
    "/ko/articles/astrology/zodiac-taurus-feedback-expressions",
    "/en/articles/astrology/zodiac-taurus-team-boundaries",
    "/ko/articles/astrology/zodiac-taurus-shared-roles",
    "/en/articles/astrology/zodiac-gemini-meeting-followup",
    "/en/articles/astrology/zodiac-gemini-priority-change",
    "/en/articles/astrology/zodiac-gemini-feedback-questions",
    "/en/articles/astrology/zodiac-gemini-team-boundaries",
    "/ko/articles/astrology/zodiac-taurus-handover-checks",
    "/en/articles/astrology/zodiac-taurus-schedule-changes",
    "/ko/articles/astrology/zodiac-gemini-shared-roles",
    "/ko/articles/astrology/zodiac-gemini-feedback-expressions",
    "/ko/articles/astrology/zodiac-gemini-change-confirmation",
    "/ko/articles/astrology/zodiac-gemini-handover-checks",
    "/ko/articles/astrology/zodiac-gemini-meeting-notes",
    "/ko/articles/personality/v2-mbti-pair-infp-isfj-conflict",
    "/ko/articles/personality/v2-mbti-pair-istj-isfp-long-term",
    "/ja/articles/astrology/v2-zodiac-aries-work",
    "/ko/articles/personality/v2-mbti-pair-entj-infp-friendship",
    "/en/articles/personality/v2-mbti-pair-istj-isfp-long-term",
    "/ko/articles/personality/v2-mbti-pair-estj-estp-love",
    "/ko/articles/personality/v2-mbti-pair-enfp-isfj-work",
    "/en/articles/personality/v2-mbti-pair-entj-infp-friendship",
    "/ko/articles/personality/v2-mbti-pair-enfj-estj-conflict",
    "/en/articles/personality/v2-mbti-pair-estj-estp-love",
    "/ja/articles/astrology/v2-zodiac-gemini-work",
    "/ko/articles/personality/v2-mbti-pair-esfj-isfp-friendship",
    "/ja/articles/astrology/zodiac-aries-consultation-opening",
    "/ko/articles/personality/v2-mbti-pair-intj-infj-long-term",
    "/en/articles/personality/v2-mbti-pair-enfp-isfj-work",
    "/ja/articles/astrology/zodiac-aries-group-promises",
    "/ko/articles/personality/v2-mbti-pair-infp-istp-love",
    "/en/articles/personality/v2-mbti-pair-enfj-estj-conflict",
    "/ja/articles/astrology/zodiac-taurus-consultation-opening",
    "/ko/articles/personality/v2-mbti-pair-estp-estp-work",
    "/en/articles/personality/v2-mbti-pair-esfj-isfp-friendship",
    "/ja/articles/astrology/zodiac-taurus-reply-pace",
    "/ko/articles/personality/v2-mbti-pair-intj-isfj-conflict",
    "/en/articles/personality/v2-mbti-pair-intj-infj-long-term",
    "/ja/articles/astrology/zodiac-taurus-clarifying-questions",
    "/ko/articles/personality/v2-mbti-pair-intj-entj-friendship",
    "/en/articles/personality/v2-mbti-pair-infp-istp-love",
    "/ja/articles/astrology/zodiac-taurus-declining-requests",
    "/ko/articles/personality/v2-mbti-pair-infp-esfj-long-term",
    "/en/articles/personality/v2-mbti-pair-estp-estp-work",
    "/ja/articles/astrology/zodiac-taurus-group-promises",
    "/ko/articles/personality/v2-mbti-pair-isfj-esfj-love",
    "/en/articles/personality/v2-mbti-pair-intj-isfj-conflict",
    "/ja/articles/astrology/zodiac-gemini-consultation-opening",
    "/ko/articles/personality/v2-mbti-pair-entj-isfp-work",
    "/en/articles/personality/v2-mbti-pair-intj-entj-friendship",
    "/ja/articles/astrology/zodiac-gemini-reply-pace",
    "/ko/articles/personality/v2-mbti-pair-enfp-esfp-conflict",
    "/en/articles/personality/v2-mbti-pair-infp-esfj-long-term",
    "/ja/articles/astrology/zodiac-gemini-clarifying-questions",
    "/ko/articles/personality/v2-mbti-pair-infj-esfj-friendship",
    "/en/articles/personality/v2-mbti-pair-isfj-esfj-love",
    "/ja/articles/astrology/zodiac-gemini-declining-requests",
    "/ko/articles/personality/v2-mbti-pair-infp-enfj-long-term",
    "/en/articles/personality/v2-mbti-pair-entj-isfp-work",
    "/ja/articles/astrology/zodiac-gemini-group-promises",
    "/ko/articles/personality/v2-mbti-pair-esfj-esfp-love",
    "/ja/articles/astrology/zodiac-cancer-meeting-handover",
    "/en/articles/personality/v2-mbti-pair-infp-isfj-conflict",
    "/ja/articles/astrology/v2-zodiac-taurus-work",
    "/en/articles/personality/v2-mbti-pair-enfp-esfp-conflict",
    "/ja/articles/personality/v2-mbti-pair-infp-isfj-conflict",
    "/ja/articles/personality/v2-mbti-pair-istj-isfp-long-term",
    "/en/articles/personality/v2-mbti-pair-infp-enfj-long-term",
    "/ja/articles/personality/v2-mbti-pair-entj-infp-friendship",
    "/ja/articles/personality/v2-mbti-pair-estj-estp-love",
    "/en/articles/personality/v2-mbti-pair-esfj-esfp-love",
    "/ko/articles/personality/v2-mbti-pair-enfp-istp-conflict",
    "/en/articles/personality/v2-mbti-pair-intp-isfj-work",
    "/ja/articles/personality/v2-mbti-pair-enfp-isfj-work",
    "/ko/articles/personality/v2-mbti-pair-enfj-esfp-love",
    "/en/articles/personality/v2-mbti-pair-intp-intp-friendship",
    "/ja/articles/personality/v2-mbti-pair-enfj-estj-conflict",
    "/en/articles/personality/v2-mbti-pair-enfp-istp-conflict",
    "/ja/articles/personality/v2-mbti-pair-esfj-isfp-friendship",
    "/ko/articles/personality/v2-mbti-pair-istp-istp-work",
    "/en/articles/personality/v2-mbti-pair-istj-estj-long-term",
    "/ja/articles/personality/v2-mbti-pair-infp-istp-love",
    "/ko/articles/personality/v2-mbti-pair-enfp-istj-friendship",
    "/en/articles/personality/v2-mbti-pair-istp-istp-work",
    "/ja/articles/personality/v2-mbti-pair-estp-estp-work",
    "/ko/articles/personality/v2-mbti-pair-enfj-esfj-long-term",
    "/en/articles/personality/v2-mbti-pair-entj-istp-conflict",
    "/ja/articles/personality/v2-mbti-pair-intj-isfj-conflict",
    "/ko/articles/personality/v2-mbti-pair-intj-infp-work",
    "/en/articles/personality/v2-mbti-pair-enfp-istj-friendship",
    "/ja/articles/personality/v2-mbti-pair-intj-entj-friendship",
    "/ko/articles/personality/v2-mbti-pair-isfp-esfp-love",
    "/en/articles/personality/v2-mbti-pair-enfj-esfj-long-term",
    "/ja/articles/personality/v2-mbti-pair-infp-esfj-long-term",
    "/ko/articles/personality/v2-mbti-pair-istp-estp-conflict",
    "/en/articles/personality/v2-mbti-pair-intj-infp-work",
    "/ja/articles/personality/v2-mbti-pair-isfj-esfj-love",
    "/ko/articles/personality/v2-mbti-pair-infj-istj-long-term",
    "/en/articles/personality/v2-mbti-pair-isfp-esfp-love",
    "/ja/articles/personality/v2-mbti-pair-entj-isfp-work",
    "/ko/articles/personality/v2-mbti-pair-infj-enfj-friendship",
    "/en/articles/personality/v2-mbti-pair-istp-estp-conflict",
    "/ja/articles/personality/v2-mbti-pair-enfp-esfp-conflict",
    "/ko/articles/personality/v2-mbti-pair-infp-istj-love",
    "/ko/articles/personality/v2-mbti-pair-enfj-istp-work",
    "/en/articles/personality/v2-mbti-pair-infj-istj-long-term",
    "/ko/articles/personality/v2-mbti-pair-estj-estj-conflict",
    "/ko/articles/personality/v2-mbti-pair-intp-isfj-work",
    "/es/articles/personality/mbti-infj-profile",
    "/th/articles/personality/mbti-infj-profile",
    "/ko/articles/personality/v2-mbti-pair-intp-intp-friendship",
    "/es/articles/tarot/tarot-fool-meaning",
    "/th/articles/tarot/tarot-fool-meaning",
    "/en/articles/personality/v2-mbti-pair-enfj-esfp-love",
    "/th/articles/personality/mbti-infp-profile",
    "/es/articles/tarot/tarot-magician-meaning",
    "/th/articles/tarot/tarot-magician-meaning",
    "/es/articles/personality/mbti-intj-profile",
    "/th/articles/personality/mbti-intj-profile",
    "/es/articles/tarot/tarot-high-priestess-meaning",
    "/th/articles/tarot/tarot-high-priestess-meaning",
    "/es/articles/personality/mbti-enfp-profile",
    "/th/articles/personality/mbti-enfp-profile",
    "/es/articles/tarot/tarot-empress-meaning",
    "/th/articles/tarot/tarot-empress-meaning",
    "/es/articles/personality/mbti-intp-profile",
    "/es/articles/tarot/tarot-emperor-meaning",
    "/th/articles/personality/mbti-intp-profile",
    "/es/articles/personality/mbti-entp-profile",
    "/th/articles/tarot/tarot-emperor-meaning",
    "/es/articles/tarot/tarot-hierophant-meaning",
    "/es/articles/personality/mbti-isfp-profile",
    "/th/articles/personality/mbti-entp-profile",
    "/es/articles/tarot/tarot-lovers-meaning",
    "/th/articles/tarot/tarot-hierophant-meaning",
    "/es/articles/personality/mbti-isfj-profile",
    "/es/articles/tarot/tarot-chariot-meaning",
    "/th/articles/personality/mbti-isfp-profile",
    "/th/articles/tarot/tarot-lovers-meaning",
    "/th/articles/personality/mbti-isfj-profile",
    "/ja/articles/personality/v2-mbti-pair-intj-infj-long-term",
    "/ko/articles/personality/v2-mbti-pair-istj-estj-long-term",
    "/en/articles/personality/v2-mbti-pair-infj-enfj-friendship",
    "/es/articles/personality/mbti-enfj-profile",
    "/th/articles/tarot/tarot-chariot-meaning",
    "/ja/articles/personality/v2-mbti-pair-infj-esfj-friendship",
    "/ko/articles/personality/v2-mbti-pair-entj-istp-conflict",
    "/en/articles/personality/v2-mbti-pair-infp-istj-love",
    "/th/articles/personality/mbti-enfj-profile",
    "/ja/articles/personality/v2-mbti-pair-infp-enfj-long-term",
    "/ko/articles/personality/v2-mbti-pair-intp-isfp-friendship",
    "/en/articles/personality/v2-mbti-pair-enfj-istp-work",
    "/ja/articles/personality/v2-mbti-pair-esfj-esfp-love",
    "/ko/articles/personality/v2-mbti-pair-intj-entp-long-term",
    "/en/articles/personality/v2-mbti-pair-estj-estj-conflict",
    "/es/articles/personality/mbti-istp-profile",
    "/th/articles/tarot/tarot-strength-meaning",
    "/ko/articles/personality/v2-mbti-pair-intp-esfj-love",
    "/ja/articles/personality/v2-mbti-pair-intp-isfj-work",
    "/ko/articles/personality/v2-mbti-pair-intj-intj-work",
    "/th/articles/personality/mbti-istp-profile",
    "/en/articles/personality/v2-mbti-pair-intj-entp-long-term",
    "/ja/articles/personality/v2-mbti-pair-intp-intp-friendship",
    "/ko/articles/personality/v2-mbti-pair-esfp-esfp-friendship",
    "/th/articles/tarot/tarot-hermit-meaning",
    "/ja/articles/personality/v2-mbti-pair-enfp-istp-conflict",
    "/ko/articles/personality/v2-mbti-pair-infj-istp-conflict",
    "/en/articles/personality/v2-mbti-pair-intj-intj-work",
    "/th/articles/personality/mbti-entj-profile",
    "/ja/articles/personality/v2-mbti-pair-enfj-esfp-love",
    "/ko/articles/personality/v2-mbti-pair-intp-estj-work",
    "/en/articles/personality/v2-mbti-pair-esfp-esfp-friendship",
    "/th/articles/tarot/tarot-wheel-of-fortune-meaning",
    "/es/articles/tarot/tarot-wheel-of-fortune-meaning",
    "/ko/articles/personality/v2-mbti-pair-intp-estp-long-term",
    "/ja/articles/personality/v2-mbti-pair-istj-estj-long-term",
    "/th/articles/personality/mbti-istj-profile",
    "/es/articles/personality/mbti-istj-profile",
    "/en/articles/personality/v2-mbti-pair-infj-istp-conflict",
    "/ko/articles/personality/v2-mbti-pair-enfp-enfp-love",
    "/ja/articles/personality/v2-mbti-pair-istp-istp-work",
    "/en/articles/personality/v2-mbti-pair-intp-estj-work",
    "/th/articles/tarot/tarot-justice-meaning",
    "/es/articles/personality/mbti-infp-profile",
    "/ko/articles/personality/v2-mbti-pair-entp-infp-conflict",
    "/ja/articles/personality/v2-mbti-pair-entj-istp-conflict",
    "/en/articles/personality/v2-mbti-pair-infj-esfj-friendship",
    "/ko/articles/personality/v2-mbti-pair-enfj-isfp-friendship",
    "/ja/articles/personality/v2-mbti-pair-enfp-istj-friendship",
    "/es/articles/tarot/tarot-strength-meaning",
    "/th/articles/personality/mbti-esfp-profile",
    "/es/articles/tarot/tarot-hermit-meaning",
    "/en/articles/personality/v2-mbti-pair-intp-esfj-love",
    "/ja/articles/personality/v2-mbti-pair-enfj-esfj-long-term",
    "/ko/articles/personality/v2-mbti-pair-entp-infj-long-term",
    "/th/articles/tarot/tarot-hanged-man-meaning",
    "/en/articles/personality/v2-mbti-pair-intp-estp-long-term",
    "/es/articles/personality/mbti-entj-profile",
    "/ko/articles/personality/v2-mbti-pair-intj-esfp-love",
    "/th/articles/personality/mbti-estp-profile",
    "/ja/articles/personality/v2-mbti-pair-intj-infp-work",
    "/es/articles/tarot/tarot-justice-meaning",
    "/ja/articles/personality/v2-mbti-pair-isfp-esfp-love",
    "/th/articles/tarot/tarot-death-meaning",
    "/th/articles/personality/mbti-esfj-profile",
    "/es/articles/tarot/tarot-hanged-man-meaning",
    "/th/articles/tarot/tarot-temperance-meaning",
    "/en/articles/personality/v2-mbti-pair-entp-infj-long-term",
    "/es/articles/personality/mbti-estp-profile",
    "/es/articles/tarot/tarot-death-meaning",
    "/en/articles/personality/v2-mbti-pair-isfp-estp-work",
    "/es/articles/personality/mbti-esfj-profile",
    "/en/articles/personality/v2-mbti-pair-intp-entp-conflict",
    "/es/articles/tarot/tarot-temperance-meaning",
    "/ko/articles/personality/v2-mbti-pair-isfp-estp-work",
    "/th/articles/personality/mbti-estj-profile",
    "/ja/articles/personality/v2-mbti-pair-istp-estp-conflict",
    "/ko/articles/personality/v2-mbti-pair-intp-entp-conflict",
    "/th/articles/tarot/tarot-devil-meaning",
    "/es/articles/personality/mbti-estj-profile",
    "/ja/articles/personality/v2-mbti-pair-infj-istj-long-term",
    "/ko/articles/personality/v2-mbti-pair-entp-istp-friendship",
    "/ja/articles/personality/v2-mbti-pair-infj-enfj-friendship",
    "/es/articles/tarot/tarot-devil-meaning",
    "/en/articles/personality/v2-mbti-pair-intp-esfp-long-term",
    "/ko/articles/personality/v2-mbti-pair-intp-esfp-long-term",
    "/es/articles/tarot/tarot-tower-meaning",
    "/ja/articles/personality/v2-mbti-pair-infp-istj-love",
    "/th/articles/tarot/tarot-tower-meaning",
    "/ko/articles/personality/v2-mbti-pair-intj-isfp-love",
    "/ja/articles/personality/v2-mbti-pair-enfj-istp-work",
    "/th/articles/personality/mbti-pair-infj-enfp",
    "/es/articles/personality/mbti-esfp-profile",
    "/ko/articles/personality/v2-mbti-pair-infp-estj-friendship",
    "/ja/articles/personality/v2-mbti-pair-estj-estj-conflict",
    "/th/articles/tarot/tarot-star-meaning",
    "/ko/articles/personality/v2-mbti-pair-isfj-istp-work",
    "/en/articles/personality/v2-mbti-pair-enfp-enfp-love",
    "/ja/articles/personality/v2-mbti-pair-intp-isfp-friendship",
    "/es/articles/personality/mbti-pair-infj-enfp",
    "/th/articles/tarot/tarot-cups-ace-meaning",
    "/ko/articles/personality/v2-mbti-pair-intj-enfp-conflict",
    "/ja/articles/personality/v2-mbti-pair-intj-entp-long-term",
    "/es/articles/tarot/tarot-star-meaning",
    "/th/articles/tarot/tarot-moon-meaning",
    "/ja/articles/personality/v2-mbti-pair-intp-esfj-love",
    "/ko/articles/personality/v2-mbti-pair-esfj-estp-long-term",
    "/es/articles/tarot/tarot-cups-ace-meaning",
    "/ko/articles/personality/v2-mbti-pair-istj-esfj-love",
    "/ja/articles/personality/v2-mbti-pair-intj-intj-work",
    "/th/articles/tarot/tarot-fool-love",
    "/en/articles/personality/v2-mbti-pair-intj-esfp-love",
    "/es/articles/tarot/tarot-fool-love",
    "/ko/articles/personality/v2-mbti-pair-infj-isfj-conflict",
    "/ja/articles/personality/v2-mbti-pair-infj-istp-conflict",
    "/th/articles/personality/mbti-infj-love",
    "/en/articles/personality/v2-mbti-pair-intj-isfp-love",
    "/ko/articles/personality/v2-mbti-pair-intp-istj-friendship",
    "/ja/articles/personality/v2-mbti-pair-intp-estj-work",
    "/es/articles/personality/mbti-infj-love",
    "/en/articles/personality/v2-mbti-pair-isfj-istp-work",
    "/th/articles/tarot/tarot-judgement-meaning",
    "/ja/articles/personality/v2-mbti-pair-intp-estp-long-term",
    "/es/articles/tarot/tarot-judgement-meaning",
    "/en/articles/personality/v2-mbti-pair-intj-enfp-conflict",
    "/ko/articles/personality/v2-mbti-pair-entj-infj-love",
    "/th/articles/tarot/tarot-pentacles-08-meaning",
    "/ja/articles/personality/v2-mbti-pair-enfp-enfp-love",
    "/ko/articles/personality/v2-mbti-pair-esfj-esfj-work",
    "/th/articles/tarot/tarot-world-meaning",
    "/es/articles/tarot/tarot-world-meaning",
    "/en/articles/personality/v2-mbti-pair-istj-esfj-love",
    "/ja/articles/personality/v2-mbti-pair-entp-infp-conflict",
    "/th/articles/personality/mbti-infj-work",
    "/en/articles/personality/v2-mbti-pair-enfp-estj-work",
    "/es/articles/personality/mbti-infj-work",
    "/ja/articles/personality/v2-mbti-pair-enfj-isfp-friendship",
    "/en/articles/personality/v2-mbti-pair-infj-isfj-conflict",
    "/th/articles/personality/mbti-pair-infp-enfj",
    "/es/articles/personality/mbti-pair-infp-enfj",
    "/ko/articles/personality/v2-mbti-pair-entp-enfp-long-term",
    "/ja/articles/personality/v2-mbti-pair-entp-infj-long-term",
    "/th/articles/tarot/tarot-swords-ace-meaning",
    "/en/articles/personality/v2-mbti-pair-entj-estp-long-term",
    "/es/articles/tarot/tarot-swords-ace-meaning",
    "/ko/articles/personality/v2-mbti-pair-enfj-estp-love",
    "/ja/articles/personality/v2-mbti-pair-intj-esfp-love",
    "/th/articles/tarot/tarot-magician-love",
    "/en/articles/personality/v2-mbti-pair-entj-infj-love",
    "/ko/articles/personality/v2-mbti-pair-infj-estj-friendship",
    "/es/articles/tarot/tarot-magician-love",
    "/en/articles/personality/v2-mbti-pair-esfj-esfj-work",
    "/ja/articles/personality/v2-mbti-pair-isfp-estp-work",
    "/th/articles/personality/mbti-infp-love",
    "/ko/articles/personality/v2-mbti-pair-intj-enfj-work",
    "/es/articles/personality/mbti-infp-love",
    "/th/articles/tarot/tarot-wands-08-meaning",
    "/ko/articles/personality/v2-mbti-pair-intj-esfj-conflict",
    "/es/articles/tarot/tarot-wands-08-meaning",
    "/ko/articles/personality/v2-mbti-pair-entj-enfj-friendship",
    "/en/articles/personality/v2-mbti-pair-entp-enfp-long-term",
    "/ja/articles/personality/v2-mbti-pair-entp-istp-friendship",
    "/es/articles/personality/mbti-infp-work",
    "/th/articles/tarot/tarot-pentacles-ace-meaning",
    "/en/articles/personality/v2-mbti-pair-enfj-estp-love",
    "/ko/articles/personality/v2-mbti-pair-entj-entj-long-term",
    "/ja/articles/personality/v2-mbti-pair-intp-esfp-long-term",
    "/es/articles/personality/mbti-pair-intj-enfp",
    "/ko/articles/personality/v2-mbti-pair-entp-enfj-work",
    "/ja/articles/personality/v2-mbti-pair-intj-isfp-love",
    "/es/articles/tarot/tarot-pentacles-ace-meaning",
    "/th/articles/tarot/tarot-high-priestess-love",
    "/ja/articles/personality/v2-mbti-pair-infp-estj-friendship",
    "/es/articles/tarot/tarot-high-priestess-love",
    "/th/articles/personality/mbti-intj-love",
    "/en/articles/personality/v2-mbti-pair-intj-enfj-work",
    "/ja/articles/personality/v2-mbti-pair-isfj-istp-work",
    "/es/articles/personality/mbti-intj-love",
    "/ja/articles/personality/v2-mbti-pair-intj-enfp-conflict",
    "/en/articles/personality/v2-mbti-pair-intj-esfj-conflict",
    "/ko/articles/personality/v2-mbti-pair-intp-infj-friendship",
    "/ko/articles/personality/v2-mbti-pair-enfp-isfp-long-term",
    "/es/articles/tarot/tarot-cups-09-meaning",
    "/th/articles/tarot/tarot-cups-09-meaning",
    "/en/articles/personality/v2-mbti-pair-entj-enfj-friendship",
    "/ja/articles/personality/v2-mbti-pair-istj-esfj-love",
    "/en/articles/personality/v2-mbti-pair-entj-entj-long-term",
    "/es/articles/personality/mbti-intj-work",
    "/th/articles/personality/mbti-intj-work",
    "/th/articles/personality/mbti-pair-intj-infj",
    "/th/articles/tarot/tarot-wands-ace-meaning",
    "/es/articles/personality/mbti-pair-intj-infj",
    "/ja/articles/personality/v2-mbti-pair-esfp-esfp-friendship",
    "/es/articles/tarot/tarot-moon-meaning",
    "/th/articles/tarot/tarot-sun-meaning",
    "/ja/articles/personality/v2-mbti-pair-intp-entp-conflict",
    "/ko/articles/personality/v2-mbti-pair-entj-estp-long-term",
    "/th/articles/personality/mbti-infp-work",
    "/ko/articles/personality/v2-mbti-pair-intp-enfj-conflict",
    "/en/articles/personality/v2-mbti-pair-entp-istp-friendship",
    "/ja/articles/personality/v2-mbti-pair-esfj-estp-long-term",
    "/es/articles/tarot/tarot-sun-meaning",
    "/th/articles/personality/mbti-pair-intj-enfp",
    "/en/articles/personality/v2-mbti-pair-infp-estj-friendship",
    "/ja/articles/personality/v2-mbti-pair-enfp-estj-work",
    "/en/articles/personality/v2-mbti-pair-esfj-estp-long-term",
    "/ja/articles/personality/v2-mbti-pair-infj-isfj-conflict",
    "/es/articles/tarot/tarot-pentacles-08-meaning",
    "/ko/articles/personality/v2-mbti-pair-intj-intp-love",
    "/th/articles/tarot/tarot-empress-love",
    "/ja/articles/personality/v2-mbti-pair-intp-istj-friendship",
    "/es/articles/tarot/tarot-wands-ace-meaning",
    "/ja/articles/personality/v2-mbti-pair-entj-estp-long-term",
    "/ko/articles/personality/v2-mbti-pair-istj-istj-work",
    "/th/articles/personality/mbti-enfp-love",
    "/es/articles/tarot/tarot-empress-love",
    "/ja/articles/personality/v2-mbti-pair-entj-infj-love",
    "/th/articles/tarot/tarot-swords-09-meaning",
    "/es/articles/personality/mbti-enfp-love",
    "/en/articles/personality/v2-mbti-pair-intp-enfj-conflict",
    "/ja/articles/personality/v2-mbti-pair-esfj-esfj-work",
    "/ja/articles/personality/v2-mbti-pair-intp-enfj-conflict",
    "/es/articles/tarot/tarot-swords-09-meaning",
    "/th/articles/personality/mbti-enfp-work",
    "/ko/articles/personality/v2-mbti-pair-infj-infp-conflict",
    "/ja/articles/personality/v2-mbti-pair-entp-enfp-long-term",
    "/es/articles/personality/mbti-enfp-work",
    "/ko/articles/personality/v2-mbti-pair-enfp-estj-work",
    "/th/articles/personality/mbti-pair-infj-infp",
    "/es/articles/personality/mbti-pair-infj-infp",
    "/ko/articles/personality/v2-mbti-pair-istj-istp-conflict",
    "/th/articles/tarot/tarot-cups-02-meaning",
    "/en/articles/personality/v2-mbti-pair-entp-infp-conflict",
    "/es/articles/tarot/tarot-cups-02-meaning",
    "/ja/articles/personality/v2-mbti-pair-infj-estj-friendship",
    "/ko/articles/personality/v2-mbti-pair-enfp-estp-friendship",
    "/ja/articles/personality/v2-mbti-pair-intj-enfj-work",
    "/es/articles/tarot/tarot-emperor-love",
    "/en/articles/personality/v2-mbti-pair-infj-estj-friendship",
    "/ja/articles/personality/v2-mbti-pair-intj-esfj-conflict",
    "/es/articles/personality/mbti-intp-love",
    "/ko/articles/personality/v2-mbti-pair-entp-estp-love",
    "/th/articles/personality/mbti-intp-love",
    "/ko/articles/personality/v2-mbti-pair-entj-isfj-long-term",
    "/en/articles/personality/v2-mbti-pair-entp-enfj-work",
    "/es/articles/tarot/tarot-pentacles-09-meaning",
    "/ja/articles/personality/v2-mbti-pair-enfj-estp-love",
    "/es/articles/personality/mbti-intp-work",
    "/en/articles/personality/v2-mbti-pair-enfj-isfp-friendship",
    "/ja/articles/personality/v2-mbti-pair-entj-enfj-friendship",
    "/th/articles/tarot/tarot-pentacles-09-meaning",
    "/es/articles/personality/mbti-pair-intp-entj",
    "/en/articles/personality/v2-mbti-pair-intp-istj-friendship",
    "/ja/articles/personality/v2-mbti-pair-entj-entj-long-term",
    "/ko/articles/personality/v2-mbti-pair-isfj-esfp-work",
    "/th/articles/personality/mbti-intp-work",
    "/ko/articles/personality/v2-mbti-pair-entp-isfj-conflict",
    "/es/articles/tarot/tarot-hierophant-love",
    "/en/articles/personality/v2-mbti-pair-istj-istp-conflict",
    "/ko/articles/personality/v2-mbti-pair-enfj-isfj-friendship",
    "/ja/articles/personality/v2-mbti-pair-istj-istp-conflict",
    "/th/articles/personality/mbti-pair-intp-entj",
    "/en/articles/personality/v2-mbti-pair-intj-intp-love",
    "/ja/articles/personality/v2-mbti-pair-intj-intp-love",
    "/ko/articles/personality/v2-mbti-pair-enfj-istj-long-term",
    "/en/articles/personality/v2-mbti-pair-intp-infj-friendship",
    "/es/articles/tarot/tarot-wands-09-meaning",
    "/th/articles/tarot/tarot-swords-02-meaning",
    "/ja/articles/personality/v2-mbti-pair-intp-infj-friendship",
    "/ko/articles/personality/v2-mbti-pair-infj-enfp-love",
    "/en/articles/personality/v2-mbti-pair-enfp-isfp-long-term",
    "/ko/articles/personality/v2-mbti-pair-istj-esfp-work",
    "/es/articles/personality/mbti-entp-work",
    "/ja/articles/personality/v2-mbti-pair-entp-estj-love",
    "/ko/articles/personality/v2-mbti-pair-istp-isfp-conflict",
    "/es/articles/personality/mbti-pair-istj-esfp",
    "/th/articles/personality/mbti-entp-love",
    "/en/articles/personality/v2-mbti-pair-istj-istj-work",
    "/ja/articles/personality/v2-mbti-pair-istj-istj-work",
    "/ko/articles/personality/v2-mbti-pair-entp-estj-love",
    "/es/articles/tarot/tarot-swords-02-meaning",
    "/th/articles/tarot/tarot-emperor-love",
    "/ja/articles/personality/v2-mbti-pair-entp-enfj-work",
    "/ko/articles/personality/v2-mbti-pair-entp-esfp-friendship",
    "/en/articles/personality/v2-mbti-pair-intp-isfp-friendship",
    "/th/articles/tarot/tarot-hierophant-love",
    "/ja/articles/personality/v2-mbti-pair-enfp-isfp-long-term",
    "/es/articles/personality/mbti-entp-love",
    "/ja/articles/personality/v2-mbti-pair-enfp-estp-friendship",
    "/ko/articles/personality/v2-mbti-pair-istj-estp-long-term",
    "/th/articles/tarot/tarot-wands-09-meaning",
    "/es/articles/tarot/tarot-pentacles-02-meaning",
    "/en/articles/personality/v2-mbti-pair-enfp-estp-friendship",
    "/ja/articles/personality/v2-mbti-pair-infj-infp-conflict",
    "/ko/articles/personality/v2-mbti-pair-infj-isfp-love",
    "/th/articles/personality/mbti-entp-work",
    "/es/articles/tarot/tarot-lovers-love",
    "/ko/articles/personality/v2-mbti-pair-infj-esfp-work",
    "/th/articles/personality/mbti-pair-istj-esfp",
    "/ja/articles/personality/v2-mbti-pair-entj-isfj-long-term",
    "/en/articles/personality/v2-mbti-pair-entj-isfj-long-term",
    "/es/articles/personality/mbti-isfp-love",
    "/ja/articles/personality/v2-mbti-pair-entp-estp-love",
    "/ko/articles/personality/v2-mbti-pair-intp-infp-friendship",
    "/en/articles/personality/v2-mbti-pair-entp-estp-love",
    "/ko/articles/personality/v2-mbti-pair-entp-esfj-conflict",
    "/es/articles/tarot/tarot-cups-10-meaning",
    "/ja/articles/personality/v2-mbti-pair-isfj-esfp-work",
    "/th/articles/tarot/tarot-pentacles-02-meaning",
    "/en/articles/personality/v2-mbti-pair-isfj-esfp-work",
    "/ko/articles/personality/v2-mbti-pair-infp-enfp-long-term",
    "/es/articles/personality/mbti-isfp-work",
    "/ja/articles/personality/v2-mbti-pair-entp-isfj-conflict",
    "/th/articles/tarot/tarot-lovers-love",
    "/en/articles/personality/v2-mbti-pair-entp-isfj-conflict",
    "/es/articles/personality/mbti-pair-isfj-estp",
    "/ja/articles/personality/v2-mbti-pair-enfj-isfj-friendship",
    "/ko/articles/personality/v2-mbti-pair-isfj-isfj-love",
    "/th/articles/personality/mbti-isfp-love",
    "/ja/articles/personality/v2-mbti-pair-enfj-istj-long-term",
    "/es/articles/tarot/tarot-wands-02-meaning",
    "/ko/articles/personality/v2-mbti-pair-isfp-isfp-work",
    "/en/articles/personality/v2-mbti-pair-enfj-istj-long-term",
    "/en/articles/personality/v2-mbti-pair-infj-enfp-love",
    "/th/articles/tarot/tarot-cups-10-meaning",
    "/ja/articles/personality/v2-mbti-pair-infj-enfp-love",
    "/es/articles/tarot/tarot-chariot-love",
    "/ko/articles/personality/v2-mbti-pair-entj-esfj-conflict",
    "/th/articles/personality/mbti-isfp-work",
    "/ko/articles/personality/v2-mbti-pair-isfj-estp-friendship",
    "/es/articles/personality/mbti-isfj-love",
    "/ja/articles/personality/v2-mbti-pair-istp-isfp-conflict",
    "/ko/articles/personality/v2-mbti-pair-enfj-enfp-long-term",
    "/th/articles/personality/mbti-pair-isfj-estp",
    "/es/articles/tarot/tarot-swords-10-meaning",
    "/ja/articles/personality/v2-mbti-pair-entp-esfp-friendship",
    "/ko/articles/personality/v2-mbti-pair-intj-istp-love",
    "/th/articles/tarot/tarot-wands-02-meaning",
    "/es/articles/personality/mbti-isfj-work",
    "/ja/articles/personality/v2-mbti-pair-istj-estp-long-term",
    "/en/articles/personality/v2-mbti-pair-istj-estp-long-term",
    "/th/articles/tarot/tarot-chariot-love",
    "/es/articles/personality/mbti-pair-intp-infj",
    "/ko/articles/personality/v2-mbti-pair-estp-esfp-conflict",
    "/ja/articles/personality/v2-mbti-pair-infj-isfp-love",
    "/es/articles/tarot/tarot-cups-03-meaning",
    "/th/articles/personality/mbti-isfj-love",
    "/en/articles/personality/v2-mbti-pair-infj-esfp-work",
    "/ja/articles/personality/v2-mbti-pair-infj-esfp-work",
    "/ko/articles/personality/v2-mbti-pair-entj-esfp-work",
    "/th/articles/tarot/tarot-swords-10-meaning",
    "/es/articles/tarot/tarot-strength-love",
    "/ja/articles/personality/v2-mbti-pair-intp-infp-friendship",
    "/ko/articles/personality/v2-mbti-pair-estj-isfp-friendship",
    "/ja/articles/personality/v2-mbti-pair-entp-esfj-conflict",
    "/en/articles/personality/v2-mbti-pair-infp-enfp-long-term",
    "/th/articles/personality/mbti-isfj-work",
    "/ko/articles/personality/v2-mbti-pair-entp-istj-work",
    "/es/articles/personality/mbti-enfj-love",
    "/ja/articles/personality/v2-mbti-pair-infp-enfp-long-term",
    "/en/articles/personality/v2-mbti-pair-isfj-isfj-love",
    "/ko/articles/personality/v2-mbti-pair-istj-isfj-long-term",
    "/th/articles/personality/mbti-pair-intp-infj",
    "/en/articles/personality/v2-mbti-pair-isfp-isfp-work",
]

INITIAL_FIRST_30_ARTICLE_PATHS = [
    "/articles/personality/personality-0001",
    "/articles/personality/personality-0002",
    "/articles/personality/personality-0003",
    "/articles/personality/personality-0004",
    "/articles/personality/personality-0005",
    "/articles/personality/personality-0006",
    "/articles/personality/personality-0007",
    "/articles/personality/personality-0008",
    "/articles/tarot/tarot-0001",
    "/articles/tarot/tarot-0002",
    "/articles/tarot/tarot-0003",
    "/articles/tarot/tarot-0004",
    "/articles/tarot/tarot-0005",
    "/articles/tarot/tarot-0006",
    "/articles/tarot/tarot-0007",
    "/articles/tarot/tarot-0008",
    "/articles/fortune/fortune-0001",
    "/articles/fortune/fortune-0002",
    "/articles/fortune/fortune-0003",
    "/articles/fortune/fortune-0004",
    "/articles/fortune/fortune-0005",
    "/articles/fortune/fortune-0006",
    "/articles/astrology/astrology-0001",
    "/articles/astrology/astrology-0002",
    "/articles/astrology/astrology-0003",
    "/articles/love/love-0001",
    "/articles/career/career-0001",
    "/articles/interpersonal/interpersonal-0001",
    "/articles/wealth/wealth-0001",
    "/articles/life-direction/life-direction-0001",
]

EXTRA_PUBLIC_ARTICLE_PATHS = [
    "/articles/astrology/astrology-0004",
]

SECOND_BATCH_PUBLIC_ARTICLE_PATHS = [
    "/articles/tarot/tarot-0009",
    "/articles/tarot/tarot-0010",
    "/articles/tarot/tarot-0011",
    "/articles/fortune/fortune-0007",
    "/articles/fortune/fortune-0008",
    "/articles/fortune/fortune-0009",
    "/articles/personality/personality-0009",
    "/articles/personality/personality-0010",
    "/articles/personality/personality-0011",
    "/articles/astrology/astrology-0005",
    "/articles/love/love-0002",
    "/articles/love/love-0003",
    "/articles/love/love-0004",
    "/articles/career/career-0002",
    "/articles/career/career-0003",
    "/articles/career/career-0004",
    "/articles/interpersonal/interpersonal-0002",
    "/articles/wealth/wealth-0002",
    "/articles/wealth/wealth-0003",
    "/articles/life-direction/life-direction-0002",
]

NEXT_30_PUBLIC_ARTICLE_PATHS = [
    "/articles/tarot/tarot-0012",
    "/articles/tarot/tarot-0013",
    "/articles/tarot/tarot-0014",
    "/articles/tarot/tarot-0015",
    "/articles/tarot/tarot-0016",
    "/articles/tarot/tarot-0017",
    "/articles/tarot/tarot-0018",
    "/articles/tarot/tarot-0019",
    "/articles/tarot/tarot-0020",
    "/articles/tarot/tarot-0021",
    "/articles/tarot/tarot-0022",
    "/articles/tarot/tarot-0023",
    "/articles/tarot/tarot-0024",
    "/articles/tarot/tarot-0025",
    "/articles/tarot/tarot-0026",
    "/articles/tarot/tarot-0027",
    "/articles/tarot/tarot-0028",
    "/articles/tarot/tarot-0029",
    "/articles/tarot/tarot-0030",
    "/articles/tarot/tarot-0031",
    "/articles/tarot/tarot-0032",
    "/articles/personality/personality-0012",
    "/articles/personality/personality-0013",
    "/articles/personality/personality-0014",
    "/articles/personality/personality-0015",
    "/articles/personality/personality-0016",
    "/articles/personality/personality-0017",
    "/articles/personality/personality-0018",
    "/articles/personality/personality-0019",
    "/articles/personality/personality-0020",
]

SCALE_TO_125_PUBLIC_ARTICLE_PATHS = [
    "/articles/tarot/tarot-0033",
    "/articles/tarot/tarot-0034",
    "/articles/tarot/tarot-0035",
    "/articles/tarot/tarot-0036",
    "/articles/tarot/tarot-0037",
    "/articles/tarot/tarot-0038",
    "/articles/tarot/tarot-0039",
    "/articles/tarot/tarot-0040",
    "/articles/tarot/tarot-0041",
    "/articles/tarot/tarot-0042",
    "/articles/tarot/tarot-0043",
    "/articles/tarot/tarot-0044",
    "/articles/tarot/tarot-0045",
    "/articles/tarot/tarot-0046",
    "/articles/tarot/tarot-0047",
    "/articles/tarot/tarot-0048",
    "/articles/tarot/tarot-0049",
    "/articles/tarot/tarot-0050",
    "/articles/tarot/tarot-0051",
    "/articles/tarot/tarot-0052",
    "/articles/tarot/tarot-0053",
    "/articles/tarot/tarot-0054",
    "/articles/tarot/tarot-0055",
    "/articles/tarot/tarot-0056",
    "/articles/tarot/tarot-0057",
    "/articles/tarot/tarot-0058",
    "/articles/tarot/tarot-0059",
    "/articles/tarot/tarot-0060",
    "/articles/tarot/tarot-0061",
    "/articles/tarot/tarot-0062",
    "/articles/tarot/tarot-0063",
    "/articles/tarot/tarot-0064",
    "/articles/tarot/tarot-0065",
    "/articles/tarot/tarot-0066",
    "/articles/tarot/tarot-0067",
    "/articles/tarot/tarot-0068",
    "/articles/tarot/tarot-0069",
    "/articles/tarot/tarot-0070",
    "/articles/tarot/tarot-0071",
    "/articles/tarot/tarot-0072",
    "/articles/tarot/tarot-0073",
    "/articles/tarot/tarot-0074",
    "/articles/tarot/tarot-0075",
    "/articles/tarot/tarot-0076",
]

TAROT_COMPLETION_PUBLIC_ARTICLE_PATHS = [
    "/articles/tarot/tarot-0077",
    "/articles/tarot/tarot-0078",
    "/articles/tarot/tarot-0079",
    "/articles/tarot/tarot-0080",
]

EXPANSION_50_PUBLIC_ARTICLE_PATHS = [
    *(f"/articles/love/love-{serial:04d}" for serial in range(5, 13)),
    *(f"/articles/career/career-{serial:04d}" for serial in range(5, 13)),
    *(f"/articles/interpersonal/interpersonal-{serial:04d}" for serial in range(3, 13)),
    *(f"/articles/wealth/wealth-{serial:04d}" for serial in range(4, 13)),
    *(f"/articles/life-direction/life-direction-{serial:04d}" for serial in range(3, 13)),
    *(f"/articles/astrology/astrology-{serial:04d}" for serial in range(6, 11)),
]

EXPANSION_50C_PUBLIC_ARTICLE_PATHS = [
    *(f"/articles/personality/personality-{serial:04d}" for serial in range(21, 37)),
    *(f"/articles/astrology/astrology-{serial:04d}" for serial in range(11, 28)),
    *(f"/articles/fortune/fortune-{serial:04d}" for serial in range(10, 27)),
]

EXPANSION_50D_PUBLIC_ARTICLE_PATHS = [
    *(f"/articles/personality/personality-{serial:04d}" for serial in range(37, 53)),
    *(f"/articles/astrology/astrology-{serial:04d}" for serial in range(28, 45)),
    *(f"/articles/fortune/fortune-{serial:04d}" for serial in range(27, 44)),
]

AGY_V1_PUBLIC_ARTICLE_PATHS = [
    *(f"/articles/personality/personality-{serial:04d}" for serial in range(53, 57)),
    "/articles/fortune/fortune-0044",
    *(f"/articles/astrology/astrology-{serial:04d}" for serial in range(45, 48)),
]

AGY_ASC_BATCH_02_PUBLIC_ARTICLE_PATHS = [
    *(f"/articles/astrology/astrology-{serial:04d}" for serial in range(48, 53)),
]

AGY_ASC_VENUS_BATCH_03_PUBLIC_ARTICLE_PATHS = [
    *(f"/articles/astrology/astrology-{serial:04d}" for serial in range(53, 58)),
]

AGY_VENUS_BATCH_04_PUBLIC_ARTICLE_PATHS = [
    "/articles/astrology/astrology-0058",
    "/articles/astrology/astrology-0061",
    "/articles/astrology/astrology-0062",
    "/articles/astrology/astrology-0063",
    "/articles/astrology/astrology-0064",
]

EXPANSION_50E_PUBLIC_ARTICLE_PATHS = [
    *(f"/articles/astrology/astrology-{serial:04d}" for serial in range(65, 115)),
]

DAILY_PUBLIC_ARTICLE_PATHS = [
    "/articles/astrology/astrology-0115",
    "/articles/astrology/astrology-0139",
    "/articles/personality/personality-0069",
    "/articles/personality/personality-0089",
    "/articles/personality/personality-0063",
    "/articles/astrology/astrology-0136",
    "/articles/astrology/astrology-0177",
    "/articles/personality/personality-0087",
    "/articles/astrology/astrology-0165",
    "/articles/personality/personality-0083",
    "/articles/astrology/astrology-0171",
    "/articles/astrology/astrology-0145",
    "/articles/personality/personality-0085",
    "/articles/astrology/astrology-0158",
    "/articles/astrology/astrology-0180",
    "/articles/personality/personality-0072",
    "/articles/personality/personality-0065",
    "/articles/astrology/astrology-0151",
    "/articles/astrology/astrology-0154",
    "/articles/astrology/astrology-0125",
    "/articles/personality/personality-0066",
    "/articles/astrology/astrology-0119",
    "/articles/personality/personality-0071",
    "/articles/astrology/astrology-0128",
    "/articles/astrology/astrology-0124",
    "/articles/astrology/astrology-0169",
    "/articles/personality/personality-0058",
    "/articles/astrology/astrology-0150",
    "/articles/personality/personality-0059",
    "/articles/astrology/astrology-0176",
    "/articles/astrology/astrology-0148",
    "/articles/personality/personality-0067",
    "/articles/astrology/astrology-0156",
    "/articles/astrology/astrology-0129",
    "/articles/astrology/astrology-0170",
    "/articles/personality/personality-0076",
    "/articles/astrology/astrology-0178",
    "/articles/astrology/astrology-0153",
    "/articles/astrology/astrology-0133",
    "/articles/astrology/astrology-0140",
    "/articles/personality/personality-0074",
    "/articles/astrology/astrology-0155",
    "/articles/astrology/astrology-0138",
    "/articles/astrology/astrology-0173",
    "/articles/astrology/astrology-0142",
    "/articles/astrology/astrology-0120",
    "/articles/astrology/astrology-0134",
    "/articles/astrology/astrology-0167",
    "/articles/personality/personality-0061",
    "/articles/astrology/astrology-0116",
    "/articles/astrology/astrology-0172",
    "/articles/astrology/astrology-0166",
    "/articles/astrology/astrology-0163",
    "/articles/astrology/astrology-0131",
    "/articles/astrology/astrology-0175",
    "/articles/astrology/astrology-0147",
    "/articles/personality/personality-0078",
    "/articles/astrology/astrology-0164",
    "/articles/personality/personality-0090",
    "/articles/personality/personality-0057",
    "/articles/astrology/astrology-0127",
    "/articles/personality/personality-0084",
    "/articles/astrology/astrology-0179",
    "/articles/astrology/astrology-0174",
    "/articles/astrology/astrology-0159",
    "/articles/astrology/astrology-0157",
    "/articles/personality/personality-0073",
    "/articles/personality/personality-0060",
    "/articles/personality/personality-0108",
    "/articles/personality/personality-0109",
    "/articles/personality/personality-0110",
    "/articles/personality/personality-0143",
    "/articles/personality/personality-0144",
    "/articles/personality/personality-0177",
    "/articles/personality/personality-0178",
    "/articles/personality/personality-0179",
    "/articles/personality/personality-0217",
    "/articles/personality/personality-0218",
    "/articles/personality/personality-0222",
    "/articles/personality/personality-0223",
    "/articles/personality/personality-0236",
    "/articles/personality/personality-0237",
    "/articles/personality/personality-0238",
    "/articles/personality/personality-0244",
    "/articles/personality/personality-0245",
    "/articles/personality/personality-0241",
    "/articles/personality/personality-0242",
    "/articles/personality/personality-0243",
    "/articles/personality/personality-0278",
    "/articles/personality/personality-0279",
    "/articles/personality/personality-0273",
    "/articles/personality/personality-0274",
    "/articles/tarot/tarot-0105",
    "/articles/tarot/tarot-0106",
    "/articles/tarot/tarot-0192",
    "/articles/tarot/tarot-0193",
    "/articles/tarot/tarot-0194",
    "/articles/tarot/tarot-0260",
    "/articles/tarot/tarot-0261",
    "/articles/tarot/tarot-0391",
    "/articles/tarot/tarot-0392",
    "/articles/tarot/tarot-0393",
    "/articles/tarot/tarot-0527",
    "/articles/astrology/astrology-0193",
    "/articles/tarot/tarot-0567",
    "/articles/astrology/astrology-0196",
    "/articles/tarot/tarot-0613",
    "/articles/tarot/tarot-0609",
    "/articles/tarot/tarot-0632",
    "/articles/tarot/tarot-0597",
    "/articles/tarot/tarot-0561",
    "/articles/tarot/tarot-0562",
    "/articles/tarot/tarot-0549",
    "/articles/tarot/tarot-0566",
    "/articles/tarot/tarot-0647",
    "/articles/tarot/tarot-0526",
    "/articles/tarot/tarot-0644",
    "/articles/tarot/tarot-0602",
    "/articles/tarot/tarot-0558",
    "/articles/tarot/tarot-0904",
    "/articles/tarot/tarot-0640",
    "/articles/tarot/tarot-0603",
    "/articles/tarot/tarot-0611",
    "/articles/tarot/tarot-0512",
    "/articles/tarot/tarot-0624",
    "/articles/tarot/tarot-0634",
    "/articles/tarot/tarot-0648",
    "/articles/tarot/tarot-0590",
    "/articles/tarot/tarot-0521",
    "/articles/tarot/tarot-0564",
    "/articles/tarot/tarot-0621",
    "/articles/tarot/tarot-1170",
    "/articles/tarot/tarot-0639",
    "/articles/tarot/tarot-1174",
    "/articles/tarot/tarot-1442",
    "/articles/fortune/fortune-0056",
    "/articles/tarot/tarot-1786",
    "/articles/fortune/fortune-0061",
    "/articles/tarot/tarot-1789",
    "/articles/personality/personality-0340",
    "/articles/personality/personality-0432",
    "/articles/personality/personality-0454",
    "/articles/personality/personality-0458",
    "/articles/personality/personality-0467",
    "/articles/personality/personality-0471",
    "/articles/personality/personality-0498",
    "/articles/personality/personality-0506",
    "/articles/personality/personality-0675",
    "/articles/personality/personality-0844",
    "/articles/personality/personality-0848",
    "/articles/personality/personality-0861",
    "/articles/personality/personality-0864",
    "/articles/personality/personality-1054",
    "/articles/personality/personality-1061",
    "/articles/personality/personality-1253",
    "/articles/personality/personality-1063",
    "/articles/personality/personality-1270",
    "/articles/personality/personality-1273",
    "/articles/personality/personality-1276",
    "/articles/personality/personality-1279",
    "/articles/personality/personality-1281",
    "/articles/personality/personality-1282",
    "/articles/personality/personality-1286",
    "/articles/personality/personality-1291",
    "/articles/personality/personality-1296",
    "/articles/personality/personality-1299",
    "/articles/personality/personality-1525",
    "/articles/personality/personality-1534",
    "/articles/personality/personality-1536",
    "/articles/personality/personality-1540",
    "/articles/personality/personality-1544",
    "/articles/personality/personality-1545",
    "/articles/personality/personality-1555",
    "/articles/personality/personality-1558",
    "/articles/personality/personality-1559",
    "/articles/personality/personality-1564",
    "/articles/personality/personality-1565",
    "/articles/personality/personality-1568",
    "/articles/personality/personality-1573",
    "/articles/personality/personality-1574",
    "/articles/personality/personality-1578",
    "/articles/personality/personality-1842",
    "/articles/personality/personality-1848",
    "/articles/personality/personality-1851",
    "/articles/personality/personality-1852",
    "/articles/personality/personality-1854",
    "/articles/personality/personality-1857",
    "/articles/personality/personality-1861",
    "/articles/personality/personality-1862",
    "/articles/personality/personality-1868",
    "/articles/personality/personality-1869",
    "/articles/personality/personality-1870",
    "/articles/personality/personality-1873",
    "/articles/personality/personality-2177",
    "/articles/personality/personality-2178",
    "/articles/personality/personality-2181",
    "/articles/personality/personality-2184",
    "/articles/personality/personality-2189",
    "/articles/personality/personality-2191",
    "/articles/personality/personality-2216",
    "/articles/personality/personality-2217",
    "/articles/personality/personality-2220",
    "/articles/personality/personality-2224",
    "/articles/personality/personality-2233",
    "/articles/personality/personality-2237",
    "/articles/personality/personality-2243",
    "/articles/personality/personality-2248",
    "/articles/personality/personality-2250",
    "/articles/personality/personality-2257",
    "/articles/personality/personality-2260",
    "/articles/personality/personality-2271",
    "/articles/personality/personality-2277",
    "/articles/personality/personality-2282",
    "/articles/personality/personality-2289",
    "/articles/personality/personality-2292",
    "/articles/personality/personality-2293",
    "/articles/personality/personality-2299",
    "/articles/personality/personality-2301",
    "/articles/personality/personality-2304",
    "/articles/personality/personality-2305",
    "/articles/personality/personality-2307",
    "/articles/personality/personality-2316",
    "/articles/personality/personality-2317",
    "/articles/personality/personality-2318",
    "/articles/personality/personality-2322",
    "/articles/personality/personality-2326",
    "/articles/personality/personality-2328",
    "/articles/personality/personality-2332",
    "/articles/personality/personality-2338",
    "/articles/personality/personality-2339",
    "/articles/personality/personality-2341",
    "/articles/personality/personality-2345",
    "/articles/personality/personality-2349",
    "/articles/personality/personality-2367",
    "/articles/personality/personality-2369",
    "/articles/personality/personality-2372",
    "/articles/personality/personality-2377",
    "/articles/personality/personality-2386",
    "/articles/personality/personality-2396",
    "/articles/personality/personality-2399",
    "/articles/personality/personality-2403",
    "/articles/personality/personality-2886",
    "/articles/personality/personality-2898",
    "/articles/personality/personality-2904",
    "/articles/personality/personality-2927",
    "/articles/personality/personality-2931",
    "/articles/personality/personality-2943",
    "/articles/personality/personality-2947",
    "/articles/personality/personality-2946",
    "/articles/personality/personality-2950",
    "/articles/personality/personality-2953",
    "/articles/personality/personality-2949",
    "/articles/personality/personality-2959",
    "/articles/personality/personality-2964",
    "/articles/personality/personality-2970",
    "/articles/personality/personality-2972",
    "/articles/personality/personality-2971",
    "/articles/personality/personality-2984",
    "/articles/personality/personality-2987",
    "/articles/personality/personality-2985",
    "/articles/personality/personality-2991",
    "/articles/personality/personality-2994",
    "/articles/personality/personality-3565",
    "/articles/astrology/astrology-0197",
    "/articles/tarot/tarot-1818",
    "/articles/tarot/tarot-1884",
    "/articles/tarot/tarot-1951",
    "/articles/tarot/tarot-1952",
    "/articles/tarot/tarot-1954",
    "/articles/fortune/fortune-0062",
    "/articles/tarot/tarot-2021",
    "/articles/tarot/tarot-2037",
    "/articles/tarot/tarot-2068",
    "/articles/tarot/tarot-2112",
    "/articles/tarot/tarot-2230",
    "/articles/tarot/tarot-2235",
    "/articles/tarot/tarot-2249",
    "/articles/tarot/tarot-2242",
    "/articles/tarot/tarot-2265",
    "/articles/tarot/tarot-2231",
    "/articles/tarot/tarot-2240",
    "/articles/tarot/tarot-2236",
    "/articles/tarot/tarot-2251",
    "/articles/tarot/tarot-2256",
    "/articles/tarot/tarot-2254",
    "/articles/tarot/tarot-2228",
    "/articles/tarot/tarot-2267",
    "/articles/tarot/tarot-2268",
    "/articles/tarot/tarot-2296",
    "/articles/tarot/tarot-2293",
    "/articles/tarot/tarot-2284",
    "/articles/tarot/tarot-2276",
    "/articles/tarot/tarot-2281",
    "/articles/tarot/tarot-2519",
    "/articles/tarot/tarot-2520",
    "/articles/tarot/tarot-2526",
    "/articles/tarot/tarot-2768",
    "/articles/tarot/tarot-2522",
    "/articles/tarot/tarot-2791",
    "/articles/tarot/tarot-2798",
    "/articles/tarot/tarot-3071",
    "/articles/tarot/tarot-3088",
    "/articles/tarot/tarot-3099",
    "/articles/tarot/tarot-3106",
    "/articles/fortune/fortune-0075",
    "/articles/fortune/fortune-0086",
    "/articles/fortune/fortune-0097",
    "/articles/tarot/tarot-3093",
    "/articles/fortune/fortune-0078",
    "/articles/tarot/tarot-3105",
    "/articles/fortune/fortune-0128",
    "/articles/fortune/fortune-0137",
    "/articles/fortune/fortune-0083",
    "/articles/fortune/fortune-0119",
    "/articles/personality/personality-3603",
    "/articles/personality/personality-3606",
    "/articles/fortune/fortune-0076",
    "/articles/personality/personality-3625",
    "/articles/personality/personality-3644",
    "/articles/fortune/fortune-0071",
    "/articles/personality/personality-3656",
    "/articles/fortune/fortune-0167",
    "/articles/fortune/fortune-0111",
    "/articles/personality/personality-3681",
    "/articles/personality/personality-3682",
    "/articles/personality/personality-3693",
    "/articles/personality/personality-3697",
    "/articles/fortune/fortune-0082",
    "/articles/fortune/fortune-0080",
    "/articles/personality/personality-3630",
    "/articles/personality/personality-3701",
    "/articles/personality/personality-3700",
    "/articles/personality/personality-3718",
    "/articles/personality/personality-3722",
    "/articles/fortune/fortune-0072",
    "/articles/personality/personality-3731",
    "/articles/personality/personality-3714",
    "/articles/personality/personality-3688",
    "/articles/personality/personality-3753",
    "/articles/personality/personality-3750",
    "/articles/personality/personality-3766",
    "/articles/personality/personality-3768",
    "/articles/personality/personality-3765",
    "/articles/personality/personality-3782",
    "/articles/personality/personality-3773",
    "/articles/personality/personality-3795",
    "/articles/personality/personality-3805",
    "/articles/personality/personality-4029",
    "/articles/personality/personality-4037",
    "/articles/personality/personality-4052",
    "/articles/personality/personality-4062",
    "/articles/personality/personality-4018",
    "/articles/personality/personality-4205",
    "/articles/personality/personality-4319",
    "/articles/astrology/astrology-0239",
    "/articles/personality/personality-4153",
    "/articles/astrology/astrology-0263",
    "/articles/personality/personality-4318",
    "/articles/personality/personality-4077",
    "/articles/astrology/astrology-0305",
    "/articles/astrology/astrology-0331",
    "/articles/astrology/astrology-0306",
    "/articles/astrology/astrology-0358",
    "/articles/astrology/astrology-0367",
    "/articles/astrology/astrology-0568",
    "/articles/astrology/astrology-0386",
    "/articles/astrology/astrology-0603",
    "/articles/astrology/astrology-0343",
    "/articles/astrology/astrology-0609",
    "/articles/astrology/astrology-0615",
    "/articles/astrology/astrology-0596",
    "/articles/astrology/astrology-0903",
    "/articles/astrology/astrology-0904",
    "/articles/astrology/astrology-0346",
    "/articles/astrology/astrology-0956",
    "/articles/astrology/astrology-0969",
    "/articles/astrology/astrology-0952",
    "/articles/personality/personality-4287",
    "/articles/astrology/astrology-0614",
    "/articles/astrology/astrology-0930",
    "/articles/astrology/astrology-0958",
    "/articles/personality/personality-4074",
    "/articles/astrology/astrology-0285",
    "/articles/astrology/astrology-0225",
    "/articles/astrology/astrology-0227",
    "/articles/personality/personality-4254",
    "/articles/personality/personality-4194",
    "/articles/astrology/astrology-0228",
    "/articles/personality/personality-4149",
    "/articles/astrology/astrology-0373",
    "/articles/personality/personality-4151",
    "/articles/personality/personality-4264",
    "/articles/personality/personality-4242",
    "/articles/astrology/astrology-0226",
    "/articles/astrology/astrology-0368",
    "/articles/personality/personality-4221",
    "/articles/astrology/astrology-0579",
    "/articles/astrology/astrology-0391",
    "/articles/astrology/astrology-0229",
    "/articles/astrology/astrology-0309",
    "/articles/personality/personality-4349",
    "/articles/personality/personality-4078",
    "/articles/astrology/astrology-0236",
    "/articles/astrology/astrology-0310",
    "/articles/personality/personality-4241",
    "/articles/personality/personality-4119",
    "/articles/astrology/astrology-0395",
    "/articles/astrology/astrology-0327",
    "/articles/personality/personality-4158",
    "/articles/astrology/astrology-0301",
    "/articles/astrology/astrology-0235",
    "/articles/personality/personality-4271",
    "/articles/astrology/astrology-0599",
    "/articles/personality/personality-4190",
    "/articles/astrology/astrology-0890",
    "/articles/astrology/astrology-0564",
    "/articles/astrology/astrology-0592",
    "/articles/astrology/astrology-0955",
    "/articles/astrology/astrology-0241",
    "/articles/astrology/astrology-0329",
    "/articles/personality/personality-4304",
    "/articles/astrology/astrology-0348",
    "/articles/astrology/astrology-0560",
    "/articles/personality/personality-4130",
    "/articles/personality/personality-4297",
    "/articles/astrology/astrology-0300",
    "/articles/astrology/astrology-0317",
    "/articles/astrology/astrology-0964",
    "/articles/personality/personality-4138",
    "/articles/astrology/astrology-0574",
    "/articles/personality/personality-4173",
    "/articles/personality/personality-4326",
    "/articles/personality/personality-4118",
    "/articles/astrology/astrology-0924",
    "/articles/astrology/astrology-0289",
    "/articles/astrology/astrology-0934",
    "/articles/astrology/astrology-0248",
    "/articles/astrology/astrology-0362",
    "/articles/astrology/astrology-0323",
    "/articles/personality/personality-4327",
    "/articles/personality/personality-4083",
    "/articles/astrology/astrology-1005",
    "/articles/astrology/astrology-0268",
    "/articles/astrology/astrology-0979",
    "/articles/personality/personality-4265",
    "/articles/personality/personality-4247",
    "/articles/astrology/astrology-0898",
    "/articles/astrology/astrology-0271",
    "/articles/personality/personality-4341",
    "/articles/astrology/astrology-0311",
    "/articles/astrology/astrology-0266",
    "/articles/personality/personality-3800",
    "/articles/astrology/astrology-0948",
    "/articles/astrology/astrology-0330",
    "/articles/astrology/astrology-0907",
    "/articles/astrology/astrology-0258",
    "/articles/astrology/astrology-0623",
    "/articles/astrology/astrology-0915",
    "/articles/astrology/astrology-0611",
    "/articles/astrology/astrology-0383",
    "/articles/astrology/astrology-0889",
    "/articles/astrology/astrology-0953",
    "/articles/astrology/astrology-0295",
    "/articles/personality/personality-3679",
    "/articles/fortune/fortune-0121",
    "/articles/personality/personality-3758",
    "/articles/fortune/fortune-0095",
    "/articles/personality/personality-4332",
    "/articles/personality/personality-3692",
    "/articles/astrology/astrology-0275",
    "/articles/astrology/astrology-0283",
    "/articles/personality/personality-4175",
    "/articles/fortune/fortune-0149",
    "/articles/personality/personality-3694",
    "/articles/astrology/astrology-0940",
    "/articles/personality/personality-3659",
    "/articles/personality/personality-4162",
    "/articles/tarot/tarot-3095",
    "/articles/tarot/tarot-3102",
    "/articles/personality/personality-4359",
    "/articles/astrology/astrology-0567",
    "/articles/personality/personality-4266",
    "/articles/personality/personality-4082",
    "/articles/personality/personality-4244",
    "/articles/astrology/astrology-0906",
    "/articles/personality/personality-4100",
    "/articles/personality/personality-3777",
    "/articles/personality/personality-4313",
    "/articles/fortune/fortune-0099",
    "/articles/personality/personality-4063",
    "/articles/tarot/tarot-2752",
    "/articles/astrology/astrology-0606",
    "/articles/fortune/fortune-0127",
    "/articles/astrology/astrology-0944",
    "/articles/astrology/astrology-0270",
    "/articles/astrology/astrology-0970",
    "/articles/astrology/astrology-0594",
    "/articles/astrology/astrology-0618",
    "/articles/personality/personality-4228",
    "/articles/personality/personality-4102",
    "/articles/personality/personality-4176",
    "/articles/astrology/astrology-0598",
    "/articles/astrology/astrology-0351",
    "/articles/astrology/astrology-0267",
    "/articles/astrology/astrology-0563",
    "/articles/tarot/tarot-2753",
    "/articles/tarot/tarot-3084",
    "/articles/astrology/astrology-0230",
    "/articles/astrology/astrology-0892",
    "/articles/personality/personality-3726",
    "/articles/astrology/astrology-0243",
    "/articles/astrology/astrology-0222",
    "/articles/astrology/astrology-0886",
    "/articles/personality/personality-4282",
    "/articles/personality/personality-3622",
    "/articles/astrology/astrology-0902",
    "/articles/personality/personality-4085",
    "/articles/personality/personality-4233",
    "/articles/personality/personality-4132",
    "/articles/personality/personality-4268",
    "/articles/astrology/astrology-0986",
    "/articles/personality/personality-4041",
    "/articles/personality/personality-4160",
    "/articles/personality/personality-3680",
    "/articles/tarot/tarot-2787",
    "/articles/astrology/astrology-0308",
    "/articles/astrology/astrology-0893",
    "/articles/personality/personality-3717",
    "/articles/astrology/astrology-0959",
    "/articles/tarot/tarot-3090",
    "/articles/personality/personality-4081",
    "/articles/astrology/astrology-0322",
    "/articles/personality/personality-3614",
    "/articles/astrology/astrology-0363",
    "/articles/astrology/astrology-0900",
    "/articles/astrology/astrology-0264",
    "/articles/personality/personality-4197",
    "/articles/personality/personality-3650",
    "/articles/personality/personality-4177",
    "/articles/astrology/astrology-0307",
    "/articles/personality/personality-4335",
    "/articles/personality/personality-3779",
    "/articles/personality/personality-4180",
    "/articles/astrology/astrology-0971",
    "/articles/astrology/astrology-0604",
    "/articles/astrology/astrology-0561",
    "/articles/personality/personality-4353",
    "/articles/astrology/astrology-0347",
    "/articles/astrology/astrology-0936",
    "/articles/personality/personality-3776",
    "/articles/tarot/tarot-2778",
    "/articles/personality/personality-4207",
    "/articles/fortune/fortune-0112",
    "/articles/fortune/fortune-0180",
    "/articles/astrology/astrology-0355",
    "/articles/astrology/astrology-0333",
    "/articles/personality/personality-4224",
    "/articles/personality/personality-4208",
    "/articles/personality/personality-4137",
    "/articles/astrology/astrology-0991",
    "/articles/personality/personality-3770",
    "/articles/astrology/astrology-0916",
    "/articles/personality/personality-4316",
    "/articles/astrology/astrology-0221",
    "/articles/personality/personality-3620",
    "/articles/astrology/astrology-0253",
    "/articles/personality/personality-4344",
    "/articles/personality/personality-4272",
    "/articles/astrology/astrology-0962",
    "/articles/personality/personality-4040",
    "/articles/astrology/astrology-0223",
    "/articles/astrology/astrology-0911",
    "/articles/tarot/tarot-2789",
    "/articles/astrology/astrology-0334",
    "/articles/astrology/astrology-0269",
    "/articles/tarot/tarot-2797",
    "/articles/fortune/fortune-0081",
    "/articles/astrology/astrology-0946",
    "/articles/fortune/fortune-0163",
    "/articles/astrology/astrology-0999",
    "/articles/astrology/astrology-0325",
    "/articles/personality/personality-4172",
    "/articles/personality/personality-3749",
    "/articles/personality/personality-4267",
    "/articles/astrology/astrology-0909",
    "/articles/personality/personality-3629",
    "/articles/fortune/fortune-0104",
    "/articles/astrology/astrology-0988",
    "/articles/astrology/astrology-0949",
    "/articles/personality/personality-3788",
    "/articles/astrology/astrology-0974",
    "/articles/personality/personality-4066",
    "/articles/astrology/astrology-0384",
    "/articles/personality/personality-3634",
    "/articles/astrology/astrology-0887",
    "/articles/fortune/fortune-0077",
    "/articles/fortune/fortune-0168",
    "/articles/tarot/tarot-2803",
    "/articles/astrology/astrology-1001",
    "/articles/personality/personality-4204",
    "/articles/personality/personality-4090",
    "/articles/astrology/astrology-0392",
    "/articles/astrology/astrology-0578",
    "/articles/astrology/astrology-0287",
    "/articles/astrology/astrology-0947",
    "/articles/personality/personality-4087",
    "/articles/astrology/astrology-0339",
    "/articles/astrology/astrology-0316",
    "/articles/personality/personality-3637",
    "/articles/tarot/tarot-2777",
    "/articles/astrology/astrology-0914",
    "/articles/astrology/astrology-0997",
    "/articles/astrology/astrology-0332",
    "/articles/personality/personality-4275",
    "/articles/astrology/astrology-0313",
    "/articles/fortune/fortune-0160",
    "/articles/personality/personality-3611",
    "/articles/astrology/astrology-0242",
    "/articles/personality/personality-3677",
    "/articles/astrology/astrology-0628",
    "/articles/astrology/astrology-0926",
    "/articles/astrology/astrology-0963",
    "/articles/personality/personality-3653",
    "/articles/astrology/astrology-0933",
    "/articles/astrology/astrology-0622",
    "/articles/personality/personality-4302",
    "/articles/personality/personality-4343",
    "/articles/astrology/astrology-0624",
    "/articles/tarot/tarot-3075",
    "/articles/personality/personality-4019",
    "/articles/astrology/astrology-0577",
    "/articles/astrology/astrology-0314",
    "/articles/astrology/astrology-0935",
    "/articles/personality/personality-3769",
    "/articles/astrology/astrology-0255",
    "/articles/astrology/astrology-0617",
    "/articles/tarot/tarot-2802",
    "/articles/astrology/astrology-0600",
    "/articles/personality/personality-4046",
    "/articles/astrology/astrology-0601",
    "/articles/personality/personality-3695",
    "/articles/astrology/astrology-0244",
    "/articles/astrology/astrology-0884",
    "/articles/personality/personality-4179",
    "/articles/astrology/astrology-0967",
    "/articles/astrology/astrology-0372",
    "/articles/personality/personality-4136",
    "/articles/astrology/astrology-0928",
    "/articles/fortune/fortune-0125",
    "/articles/astrology/astrology-0394",
    "/articles/astrology/astrology-0995",
    "/articles/personality/personality-4220",
    "/articles/astrology/astrology-0261",
    "/articles/personality/personality-4034",
    "/articles/personality/personality-3730",
    "/articles/personality/personality-4276",
    "/articles/astrology/astrology-0929",
    "/articles/personality/personality-4256",
    "/articles/astrology/astrology-0320",
    "/articles/personality/personality-4294",
    "/articles/tarot/tarot-2518",
    "/articles/astrology/astrology-0353",
    "/articles/astrology/astrology-0965",
    "/articles/fortune/fortune-0073",
    "/articles/astrology/astrology-0294",
    "/articles/astrology/astrology-0219",
    "/articles/astrology/astrology-0238",
    "/articles/astrology/astrology-0972",
    "/articles/astrology/astrology-0901",
    "/articles/fortune/fortune-0139",
    "/articles/astrology/astrology-0371",
    "/articles/personality/personality-4354",
    "/articles/astrology/astrology-0337",
    "/articles/astrology/astrology-0304",
    "/articles/personality/personality-4168",
    "/articles/personality/personality-4103",
    "/articles/personality/personality-4104",
    "/articles/astrology/astrology-0938",
    "/articles/personality/personality-4054",
    "/articles/astrology/astrology-0576",
    "/articles/astrology/astrology-0288",
    "/articles/astrology/astrology-0364",
    "/articles/astrology/astrology-0593",
    "/articles/astrology/astrology-0284",
    "/articles/personality/personality-4140",
    "/articles/astrology/astrology-0984",
    "/articles/personality/personality-4274",
    "/articles/astrology/astrology-0366",
    "/articles/astrology/astrology-0897",
    "/articles/fortune/fortune-0134",
    "/articles/personality/personality-4080",
    "/articles/tarot/tarot-2796",
    "/articles/tarot/tarot-3083",
    "/articles/personality/personality-4280",
    "/articles/personality/personality-4296",
    "/articles/astrology/astrology-0996",
    "/articles/personality/personality-3624",
    "/articles/personality/personality-4347",
    "/articles/astrology/astrology-0259",
    "/articles/tarot/tarot-2786",
    "/articles/astrology/astrology-0941",
    "/articles/astrology/astrology-0894",
    "/articles/personality/personality-4098",
    "/articles/tarot/tarot-2793",
    "/articles/astrology/astrology-0217",
    "/articles/astrology/astrology-0354",
    "/articles/astrology/astrology-0565",
    "/articles/personality/personality-4157",
    "/articles/astrology/astrology-0616",
    "/articles/personality/personality-4164",
    "/articles/personality/personality-3762",
    "/articles/astrology/astrology-0360",
    "/articles/astrology/astrology-0570",
    "/articles/tarot/tarot-2525",
    "/articles/personality/personality-4303",
    "/articles/personality/personality-4154",
    "/articles/personality/personality-3704",
    "/articles/astrology/astrology-0369",
    "/articles/astrology/astrology-0918",
    "/articles/astrology/astrology-0361",
    "/articles/personality/personality-4150",
    "/articles/astrology/astrology-0370",
    "/articles/tarot/tarot-2773",
    "/articles/astrology/astrology-0349",
    "/articles/astrology/astrology-0932",
    "/articles/personality/personality-4121",
    "/articles/tarot/tarot-2782",
    "/articles/personality/personality-4230",
    "/articles/astrology/astrology-0276",
    "/articles/personality/personality-4124",
    "/articles/personality/personality-3735",
    "/articles/astrology/astrology-0359",
    "/articles/astrology/astrology-0303",
    "/articles/tarot/tarot-3081",
    "/articles/astrology/astrology-0975",
    "/articles/astrology/astrology-0985",
    "/articles/astrology/astrology-0375",
    "/articles/astrology/astrology-0966",
    "/articles/astrology/astrology-0927",
    "/articles/personality/personality-3767",
    "/articles/personality/personality-4324",
    "/articles/personality/personality-3759",
    "/articles/personality/personality-4314",
    "/articles/personality/personality-4059",
    "/articles/astrology/astrology-0382",
    "/articles/personality/personality-4352",
    "/articles/personality/personality-4216",
    "/articles/personality/personality-4346",
    "/articles/personality/personality-4342",
    "/articles/astrology/astrology-0931",
    "/articles/personality/personality-3643",
    "/articles/astrology/astrology-0203",
    "/articles/astrology/astrology-1008",
    "/articles/astrology/astrology-0961",
    "/articles/astrology/astrology-1011",
    "/articles/astrology/astrology-1020",
    "/articles/astrology/astrology-1014",
    "/articles/astrology/astrology-1019",
    "/articles/astrology/astrology-1017",
    "/articles/astrology/astrology-1015",
    "/articles/astrology/astrology-0388",
    "/articles/tarot/tarot-2776",
    "/articles/astrology/astrology-0951",
    "/articles/personality/personality-4253",
    "/articles/tarot/tarot-2514",
    "/articles/personality/personality-3721",
    "/articles/astrology/astrology-0274",
    "/articles/astrology/astrology-0573",
    "/articles/astrology/astrology-0626",
    "/articles/personality/personality-4170",
    "/articles/fortune/fortune-0109",
    "/articles/astrology/astrology-1028",
    "/articles/personality/personality-4321",
    "/articles/personality/personality-4377",
    "/articles/tarot/tarot-3113",
    "/articles/tarot/tarot-3114",
    "/articles/tarot/tarot-3118",
    "/articles/tarot/tarot-3122",
    "/articles/tarot/tarot-3124",
    "/articles/tarot/tarot-3125",
    "/articles/tarot/tarot-3126",
    "/articles/tarot/tarot-3127",
    "/articles/tarot/tarot-3131",
    "/articles/tarot/tarot-3138",
    "/articles/tarot/tarot-3141",
    "/articles/tarot/tarot-3139",
    "/articles/tarot/tarot-3143",
    "/articles/tarot/tarot-3145",
    "/articles/tarot/tarot-3142",
    "/articles/tarot/tarot-3144",
    "/articles/tarot/tarot-3152",
    "/articles/tarot/tarot-3150",
    "/articles/tarot/tarot-3155",
    "/articles/tarot/tarot-3157",
    "/articles/tarot/tarot-3160",
    "/articles/tarot/tarot-3154",
    "/articles/tarot/tarot-3159",
    "/articles/tarot/tarot-3153",
    "/articles/tarot/tarot-3165",
    "/articles/tarot/tarot-3167",
    "/articles/tarot/tarot-3169",
    "/articles/tarot/tarot-3146",
    "/articles/tarot/tarot-3170",
    "/articles/tarot/tarot-3171",
    "/articles/tarot/tarot-3173",
    "/articles/tarot/tarot-3174",
    "/articles/tarot/tarot-3178",
    "/articles/tarot/tarot-3180",
    "/articles/tarot/tarot-3189",
    "/articles/tarot/tarot-3184",
    "/articles/tarot/tarot-3177",
    "/articles/tarot/tarot-3182",
    "/articles/tarot/tarot-3198",
    "/articles/tarot/tarot-3199",
    "/articles/tarot/tarot-3207",
    "/articles/tarot/tarot-3202",
    "/articles/tarot/tarot-3211",
    "/articles/tarot/tarot-3186",
    "/articles/tarot/tarot-3191",
    "/articles/tarot/tarot-3196",
    "/articles/tarot/tarot-3194",
    "/articles/tarot/tarot-3197",
    "/articles/tarot/tarot-3225",
    "/articles/tarot/tarot-3221",
    "/articles/tarot/tarot-3227",
    "/articles/tarot/tarot-3229",
    "/articles/tarot/tarot-3233",
    "/articles/tarot/tarot-3216",
    "/articles/tarot/tarot-3224",
    "/articles/tarot/tarot-3228",
    "/articles/tarot/tarot-3175",
    "/articles/tarot/tarot-3206",
    "/articles/tarot/tarot-3244",
    "/articles/tarot/tarot-3190",
    "/articles/tarot/tarot-3257",
    "/articles/tarot/tarot-3258",
    "/articles/tarot/tarot-3265",
    "/articles/tarot/tarot-3266",
    "/articles/tarot/tarot-3269",
    "/articles/tarot/tarot-3273",
    "/articles/tarot/tarot-3272",
    "/articles/tarot/tarot-3276",
    "/articles/tarot/tarot-3271",
    "/articles/tarot/tarot-3279",
    "/articles/tarot/tarot-3278",
    "/articles/tarot/tarot-3283",
    "/articles/tarot/tarot-3282",
    "/articles/tarot/tarot-3281",
    "/articles/tarot/tarot-3287",
    "/articles/tarot/tarot-3291",
    "/articles/tarot/tarot-3288",
    "/articles/tarot/tarot-3299",
    "/articles/tarot/tarot-3293",
    "/articles/tarot/tarot-3302",
    "/articles/tarot/tarot-3305",
    "/articles/tarot/tarot-3307",
    "/articles/tarot/tarot-3308",
    "/articles/tarot/tarot-3309",
    "/articles/tarot/tarot-3311",
    "/articles/tarot/tarot-3304",
    "/articles/tarot/tarot-3314",
    "/articles/tarot/tarot-3315",
    "/articles/tarot/tarot-3318",
    "/articles/tarot/tarot-3320",
    "/articles/tarot/tarot-3319",
    "/articles/tarot/tarot-3321",
    "/articles/tarot/tarot-3322",
    "/articles/tarot/tarot-3323",
    "/articles/tarot/tarot-3325",
    "/articles/tarot/tarot-3329",
    "/articles/tarot/tarot-3330",
    "/articles/tarot/tarot-3331",
    "/articles/tarot/tarot-3332",
    "/articles/tarot/tarot-3333",
    "/articles/tarot/tarot-3335",
    "/articles/tarot/tarot-3336",
    "/articles/tarot/tarot-3338",
    "/articles/tarot/tarot-3339",
    "/articles/tarot/tarot-3354",
    "/articles/tarot/tarot-3355",
    "/articles/tarot/tarot-3357",
    "/articles/tarot/tarot-3359",
    "/articles/tarot/tarot-3366",
    "/articles/tarot/tarot-3368",
    "/articles/tarot/tarot-3372",
    "/articles/tarot/tarot-3374",
    "/articles/tarot/tarot-3376",
    "/articles/tarot/tarot-3380",
    "/articles/tarot/tarot-3381",
    "/articles/tarot/tarot-3382",
    "/articles/tarot/tarot-3386",
    "/articles/fortune/fortune-0181",
    "/articles/fortune/fortune-0185",
    "/articles/fortune/fortune-0186",
    "/articles/fortune/fortune-0190",
    "/articles/fortune/fortune-0195",
    "/articles/fortune/fortune-0198",
    "/articles/fortune/fortune-0200",
    "/articles/fortune/fortune-0201",
    "/articles/fortune/fortune-0203",
    "/articles/fortune/fortune-0206",
    "/articles/fortune/fortune-0208",
    "/articles/fortune/fortune-0207",
    "/articles/fortune/fortune-0209",
    "/articles/fortune/fortune-0210",
    "/articles/fortune/fortune-0212",
    "/articles/fortune/fortune-0214",
    "/articles/fortune/fortune-0213",
    "/articles/fortune/fortune-0215",
    "/articles/fortune/fortune-0217",
    "/articles/fortune/fortune-0219",
    "/articles/fortune/fortune-0222",
    "/articles/fortune/fortune-0224",
    "/articles/fortune/fortune-0223",
    "/articles/fortune/fortune-0228",
    "/articles/fortune/fortune-0231",
    "/articles/fortune/fortune-0235",
    "/articles/fortune/fortune-0238",
    "/articles/fortune/fortune-0239",
    "/articles/fortune/fortune-0240",
    "/articles/fortune/fortune-0243",
    "/articles/fortune/fortune-0245",
    "/articles/fortune/fortune-0246",
    "/articles/fortune/fortune-0253",
    "/articles/fortune/fortune-0254",
    "/articles/fortune/fortune-0255",
    "/articles/fortune/fortune-0257",
    "/articles/personality/personality-4395",
    "/articles/personality/personality-4398",
    "/articles/personality/personality-4404",
    "/articles/personality/personality-4405",
    "/articles/personality/personality-4408",
    "/articles/personality/personality-4413",
    "/articles/personality/personality-4416",
    "/articles/personality/personality-4419",
    "/articles/personality/personality-4421",
    "/articles/personality/personality-4422",
    "/articles/personality/personality-4426",
    "/articles/personality/personality-4428",
    "/articles/personality/personality-4434",
    "/articles/personality/personality-4437",
    "/articles/personality/personality-4438",
    "/articles/personality/personality-4439",
    "/articles/personality/personality-4440",
    "/articles/personality/personality-4441",
    "/articles/personality/personality-4443",
    "/articles/personality/personality-4445",
    "/articles/personality/personality-4446",
    "/articles/personality/personality-4451",
    "/articles/personality/personality-4453",
    "/articles/personality/personality-4454",
    "/articles/personality/personality-4456",
    "/articles/personality/personality-4458",
    "/articles/personality/personality-4459",
    "/articles/personality/personality-4461",
    "/articles/personality/personality-4463",
    "/articles/personality/personality-4464",
    "/articles/personality/personality-4465",
    "/articles/personality/personality-4466",
    "/articles/personality/personality-4467",
    "/articles/personality/personality-4469",
    "/articles/personality/personality-4473",
    "/articles/personality/personality-4474",
    "/articles/personality/personality-4475",
    "/articles/personality/personality-4477",
    "/articles/personality/personality-4481",
    "/articles/personality/personality-4485",
    "/articles/personality/personality-4490",
    "/articles/personality/personality-4491",
    "/articles/personality/personality-4493",
    "/articles/personality/personality-4494",
    "/articles/personality/personality-4496",
    "/articles/personality/personality-4497",
    "/articles/personality/personality-4498",
    "/articles/personality/personality-4499",
    "/articles/personality/personality-4500",
    "/articles/personality/personality-4503",
    "/articles/personality/personality-4504",
    "/articles/personality/personality-4505",
    "/articles/personality/personality-4508",
    "/articles/personality/personality-4516",
    "/articles/personality/personality-4517",
    "/articles/personality/personality-4519",
    "/articles/personality/personality-4520",
    "/articles/personality/personality-4523",
    "/articles/personality/personality-4527",
    "/articles/personality/personality-4528",
    "/articles/personality/personality-4531",
    "/articles/personality/personality-4532",
    "/articles/personality/personality-4537",
    "/articles/personality/personality-4538",
    "/articles/personality/personality-4543",
    "/articles/personality/personality-4544",
    "/articles/personality/personality-4545",
    "/articles/personality/personality-4546",
    "/articles/personality/personality-4547",
    "/articles/personality/personality-4551",
    "/articles/personality/personality-4552",
    "/articles/personality/personality-4555",
    "/articles/astrology/astrology-1224",
    "/articles/personality/personality-4686",
    "/articles/personality/personality-4830",
    "/articles/personality/personality-4979",
    "/articles/personality/personality-5131",
    "/articles/personality/personality-5285",
    "/articles/astrology/astrology-1232",
    "/articles/personality/personality-5441",
    "/articles/astrology/astrology-1427",
    "/articles/personality/personality-5599",
    "/articles/personality/personality-5600",
    "/articles/personality/personality-5768",
    "/articles/personality/personality-5769",
    "/articles/personality/personality-5938",
    "/articles/personality/personality-5940",
    "/articles/personality/personality-6109",
    "/articles/personality/personality-6110",
    "/articles/personality/personality-6114",
    "/articles/personality/personality-6122",
    "/articles/personality/personality-6123",
    "/articles/personality/personality-6124",
    "/articles/personality/personality-6126",
    "/articles/personality/personality-6127",
    "/articles/personality/personality-6130",
    "/articles/personality/personality-6132",
    "/articles/personality/personality-6135",
    "/articles/personality/personality-6141",
    "/articles/personality/personality-6142",
    "/articles/personality/personality-6148",
    "/articles/personality/personality-6150",
    "/articles/personality/personality-6156",
    "/articles/personality/personality-6157",
    "/articles/personality/personality-6158",
    "/articles/personality/personality-6163",
    "/articles/personality/personality-6165",
    "/articles/personality/personality-6173",
    "/articles/personality/personality-6174",
    "/articles/personality/personality-6175",
    "/articles/personality/personality-6176",
    "/articles/personality/personality-6177",
    "/articles/personality/personality-6178",
    "/articles/personality/personality-6181",
    "/articles/personality/personality-6182",
    "/articles/personality/personality-6377",
    "/articles/personality/personality-6379",
]

CODEX_EMERGENCY_PUBLIC_ARTICLE_PATHS = [
    "/articles/astrology/astrology-0181",
    "/articles/astrology/astrology-0182",
    "/articles/tarot/tarot-0394",
    "/articles/tarot/tarot-0395",
]
CODEX_EMERGENCY_PUBLICATION_DATE = "2026-07-26"
CODEX_EMERGENCY_FEED_PUB_DATE = "Sun, 26 Jul 2026 00:00:00 +0800"

PUBLIC_ARTICLE_PATHS = [
    *INITIAL_FIRST_30_ARTICLE_PATHS,
    *EXTRA_PUBLIC_ARTICLE_PATHS,
    *SECOND_BATCH_PUBLIC_ARTICLE_PATHS,
    *NEXT_30_PUBLIC_ARTICLE_PATHS,
    *SCALE_TO_125_PUBLIC_ARTICLE_PATHS,
    *TAROT_COMPLETION_PUBLIC_ARTICLE_PATHS,
    *EXPANSION_50_PUBLIC_ARTICLE_PATHS,
    *EXPANSION_50C_PUBLIC_ARTICLE_PATHS,
    *EXPANSION_50D_PUBLIC_ARTICLE_PATHS,
    *AGY_V1_PUBLIC_ARTICLE_PATHS,
    *AGY_ASC_BATCH_02_PUBLIC_ARTICLE_PATHS,
    *AGY_ASC_VENUS_BATCH_03_PUBLIC_ARTICLE_PATHS,
    *AGY_VENUS_BATCH_04_PUBLIC_ARTICLE_PATHS,
    *EXPANSION_50E_PUBLIC_ARTICLE_PATHS,
    *DAILY_PUBLIC_ARTICLE_PATHS,
    *CODEX_EMERGENCY_PUBLIC_ARTICLE_PATHS,
]


def registry_published_dates(paths: list[str]) -> dict[str, str]:
    script = """
import { getArticlePath, listArticleRecords } from "./app/web/static/article-registry.js";

const wanted = new Set(JSON.parse(process.argv[1]));
const records = Object.fromEntries(
  listArticleRecords()
    .filter((article) => wanted.has(getArticlePath(article)))
    .map((article) => [getArticlePath(article), article.published || ""])
);

console.log(JSON.stringify(records));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, json.dumps(paths, ensure_ascii=False)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)

def test_home_redirects_to_latest_articles() -> None:
    client = TestClient(app)
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/articles"
    for locale, title in {"en": "Latest Articles", "ja": "最新記事", "ko": "최신 글"}.items():
        response = client.get(f"/{locale}", follow_redirects=False)
        assert response.status_code == 301
        assert response.headers["location"] == f"/{locale}/articles"
        assert title in client.get(f"/{locale}").text


def test_non_article_product_pages_redirect_to_articles() -> None:
    client = TestClient(app)
    for path in [
        "/reading",
        "/index.html",
        "/personality",
        "/personality.html",
        "/effects-demo",
        "/effects-demo.html",
        "/strategy",
        "/strategy.html",
    ]:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/articles"


def test_articles_latest_hub_serves_collection_page() -> None:
    client = TestClient(app)
    response = client.get("/articles")
    assert response.status_code == 200
    assert "最新文章 | Pantheon" in response.text
    assert "感情、工作、人際卡住" in response.text
    assert "先從你的問題開始" in response.text
    assert "MBTI 是什麼、塔羅牌意思、命盤是什麼也會放回真實情境裡說清楚" in response.text
    assert "曖昧沒進展" in response.text
    assert "適合轉職嗎" in response.text
    assert "存不住錢" in response.text
    assert "class=\"destiny-screen articles-hub-screen\"" in response.text
    assert "articles-hub-breadcrumb" in response.text
    assert "data-home-articles" in response.text
    assert "content-hub-grid" in response.text
    assert "工作、財富與安全感卡住時怎麼整理" in response.text
    assert "相處很累、溝通不順與自我懷疑" in response.text
    assert "曖昧、復合、等待與下一步怎麼辦" in response.text
    assert "情緒安全感、喜歡方式與關係需求" in response.text
    assert "id=\"tarot-gap-cluster\"" not in response.text
    assert "下一批讀者常查的牌義與人際題" not in response.text
    assert "八字、紫微、命宮與財帛宮" not in response.text
    assert "MBTI、16 型人格與人際模式" not in response.text
    assert "牌義、正逆位與感情提問" not in response.text
    assert "星盤、上升星座與月亮星座" not in response.text
    assert "href=\"/articles/love/love-0002\"" in response.text
    assert "href=\"/reading\"" not in response.text
    assert "個人化解讀" not in response.text
    assert "\"@type\": \"CollectionPage\"" in response.text
    assert "name=\"author\" content=\"Pantheon 編輯部\"" in response.text
    assert f'property="article:published_time" content="{ARTICLE_PUBLISHED_DATE}"' in response.text
    assert f'property="article:modified_time" content="{ARTICLES_HUB_UPDATED_DATE}"' in response.text
    assert f'"datePublished": "{ARTICLE_PUBLISHED_DATE}"' in response.text
    assert f'"dateModified": "{ARTICLES_HUB_UPDATED_DATE}"' in response.text
    assert f'<time datetime="{ARTICLE_PUBLISHED_DATE}" data-articles-published>{ARTICLE_PUBLISHED_DATE}</time>' in response.text
    assert f'<time datetime="{ARTICLES_HUB_UPDATED_DATE}" data-articles-updated>{ARTICLES_HUB_UPDATED_DATE}</time>' in response.text
    assert render_articles_hub_dates(response.text) == response.text
    assert "\"author\": {" in response.text
    assert "\"@type\": \"Organization\"" in response.text
    assert "\"@id\": \"https://www.mysticpantheon.com/#organization\"" in response.text
    assert "\"@type\": \"WebSite\"" in response.text
    assert "\"@id\": \"https://www.mysticpantheon.com/#website\"" in response.text
    assert "\"@type\": \"FAQPage\"" in response.text
    assert "property=\"og:image\" content=\"https://www.mysticpantheon.com/static/pantheon-orb-alpha-poster.webp\"" in response.text
    assert "name=\"twitter:image\" content=\"https://www.mysticpantheon.com/static/pantheon-orb-alpha-poster.webp\"" in response.text
    assert "id=\"about-pantheon\"" in response.text
    assert "id=\"editorial-policy\"" in response.text
    assert "關於 Pantheon" in response.text
    assert "編輯政策" in response.text
    assert "聯絡 Pantheon" in response.text
    assert "公開文章不保證感情、工作、財富或人生結果" in response.text
    assert "href=\"https://schema.org/Article\"" in response.text
    assert "/static/pantheon-orb-alpha-poster.webp" in response.text
    assert "/static/pantheon-orb-alpha-v2.webm" in response.text
    assert "data-pantheon-motion-visual" in response.text
    assert "/static/styles.css?v=mobile-header-20261222-1" in response.text
    assert f"/static/articles.js?v={ARTICLE_CACHE_TOKEN}" in response.text
    assert "id=\"birth-form\"" not in response.text


def test_articles_hub_reserves_motion_visual_space_before_javascript_mounts() -> None:
    articles_html = Path("app/web/articles.html").read_text()
    styles_css = Path("app/web/static/styles.css").read_text()
    placeholder_rule = re.search(
        r"\.content-topic-panel \[data-pantheon-motion-visual\] \{(?P<body>[^}]+)\}",
        styles_css,
    )
    mobile_visual_rule = re.search(
        r"\.content-topic-panel \[data-pantheon-motion-visual\] > \.visual \{(?P<body>[^}]+)\}",
        styles_css,
    )

    assert placeholder_rule is not None
    assert "width: min(100%, 43rem);" in placeholder_rule["body"]
    assert "aspect-ratio: 5 / 6;" in placeholder_rule["body"]
    assert '<div class="visual" role="img"' in articles_html
    assert 'class="poster"' in articles_html
    assert 'fetchpriority="high"' in articles_html
    assert mobile_visual_rule is not None
    assert "width: 100%;" in mobile_visual_rule["body"]


def test_articles_hub_uses_balanced_display_order() -> None:
    script = """
import { getArticlePath, listArticleRecords } from "./app/web/static/article-registry.js";
import { ARTICLE_HUB_DISPLAY_LIMIT, pickLatestArticles } from "./app/web/static/articles.js";

const allArticles = listArticleRecords();
const summarize = (articles) => {
  const records = pickLatestArticles(articles).map((article) => ({
    path: getArticlePath(article),
    category: article.articleCategory,
  }));
  return {
    records,
    adjacentSameCategory: records.some(
      (record, index) => index > 0 && record.category === records[index - 1].category,
    ),
  };
};
const rewriteTarget = allArticles.find((article) => article.serial === "fortune-0039");
const rewrittenArticles = allArticles.map((article) => (
  article.id === rewriteTarget.id ? { ...article, updated: "9999-12-31" } : article
));
console.log(JSON.stringify({
  limit: ARTICLE_HUB_DISPLAY_LIMIT,
  categoryOrder: [...new Set(allArticles.map(
    (article) => article.articleCategory || article.section || article.product,
  ))],
  rewriteTargetPath: getArticlePath(rewriteTarget),
  baseline: summarize(allArticles),
  rewritten: summarize(rewrittenArticles),
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["limit"] == 12
    expected_categories = (data["categoryOrder"] * data["limit"])[: data["limit"]]
    baseline_paths = [record["path"] for record in data["baseline"]["records"]]
    rewritten_paths = [record["path"] for record in data["rewritten"]["records"]]
    assert len(baseline_paths) == len(rewritten_paths) == data["limit"]
    assert [record["category"] for record in data["baseline"]["records"]] == expected_categories
    assert [record["category"] for record in data["rewritten"]["records"]] == expected_categories
    assert data["baseline"]["adjacentSameCategory"] is False
    assert data["rewritten"]["adjacentSameCategory"] is False
    assert data["rewriteTargetPath"] in rewritten_paths
    if data["rewriteTargetPath"] not in baseline_paths:
        assert rewritten_paths != baseline_paths


def test_articles_hub_sorting_uses_date_fallback_and_serial_tie_break() -> None:
    script = """
import { getArticlePath } from "./app/web/static/article-registry.js";
import { compareNewestArticles } from "./app/web/static/articles.js";

const records = [
  { articleCategory: "synthetic", serial: "synthetic-0011", date: "2026-01-01" },
  { articleCategory: "synthetic", serial: "synthetic-0003", date: "2026-02-02" },
  {
    articleCategory: "synthetic",
    serial: "synthetic-0002",
    published: "2026-03-03",
    date: "2099-12-31",
  },
  {
    articleCategory: "synthetic",
    serial: "synthetic-0001",
    updated: "2026-01-15",
    published: "2099-12-31",
    date: "2099-12-31",
  },
  { articleCategory: "synthetic", serial: "synthetic-0020", date: "2026-01-01" },
];

console.log(JSON.stringify([...records].sort(compareNewestArticles).map(getArticlePath)));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(result.stdout) == [
        "/articles/synthetic/synthetic-0002",
        "/articles/synthetic/synthetic-0003",
        "/articles/synthetic/synthetic-0001",
        "/articles/synthetic/synthetic-0020",
        "/articles/synthetic/synthetic-0011",
    ]


def test_article_urls_serve_article_template() -> None:
    client = TestClient(app)
    for path in ["/articles/astrology/astrology-0004", "/articles/intents/love", "/topics/mbti"]:
        response = client.get(path)
        assert response.status_code == 200
        assert "data-article-header" in response.text
        assert "最新文章" in response.text
        assert "ui-topbar" in response.text
        assert "ui-topbar-inner" in response.text
        assert "ui-page-shell" in response.text
        assert "ui-chip-list" in response.text
        assert "ui-panel" in response.text
        assert "article-theme-visual" in response.text
        assert "data-product-theme-label" in response.text
        assert "data-product-theme-glyph" in response.text
        assert "href=\"/articles/fortune\"" in response.text
        assert "href=\"/articles/personality\"" in response.text
        assert "href=\"/strategy\"" not in response.text
        assert "name=\"robots\"" in response.text
        assert "name=\"keywords\"" in response.text
        assert "name=\"author\" content=\"Pantheon 編輯部\"" in response.text
        assert "property=\"article:published_time\" content=\"2026-07-10\"" in response.text
        expected_modified = article_updated_date(path)
        assert f'property="article:modified_time" content="{expected_modified}"' in response.text
        assert "property=\"og:type\" content=\"article\"" in response.text
        assert "name=\"twitter:card\" content=\"summary_large_image\"" in response.text
        assert "property=\"og:image\" content=\"https://www.mysticpantheon.com/static/pantheon-orb-alpha-poster.webp\"" in response.text
        assert "name=\"twitter:image\" content=\"https://www.mysticpantheon.com/static/pantheon-orb-alpha-poster.webp\"" in response.text
        assert "id=\"site-entity-jsonld\"" in response.text
        assert "\"@id\": \"https://www.mysticpantheon.com/#organization\"" in response.text
        assert "\"@id\": \"https://www.mysticpantheon.com/#website\"" in response.text
        assert "id=\"article-jsonld\"" in response.text
        assert "id=\"breadcrumb-jsonld\"" in response.text
        assert "id=\"faq-jsonld\"" in response.text
        assert "aria-label=\"文章產品\"" in response.text
        assert "href=\"/articles/astro\"" in response.text
        assert "href=\"/reading\"" not in response.text
        assert "href=\"/personality\"" not in response.text
        assert "熱門文章" in response.text
        assert "aria-label=\"麵包屑\"" in response.text
        assert "aria-label=\"重點答案\"" in response.text
        assert "data-answer-summary" in response.text
        assert "data-section-description" in response.text
        assert "data-article-body" in response.text
        assert "data-article-tags" in response.text
        assert "aria-label=\"常見問題\"" in response.text
        assert "href=\"/articles\"" in response.text
        assert "data-product-crumb" in response.text
        assert "data-title-crumb" in response.text
        assert "data-article-footer" in response.text
        assert "aria-label=\"文章頁尾產品\"" in response.text
        assert "href=\"/articles#about-pantheon\"" in response.text
        assert "href=\"/articles#editorial-policy\"" in response.text
        assert "href=\"mailto:hello@mysticpantheon.com\"" in response.text
        assert "href=\"https://schema.org/Article\"" in response.text
        assert "/static/pantheon-orb-alpha-poster.webp" in response.text
        assert "ui-brand-mark" in response.text
        assert 'rel="icon" href="/static/pantheon-orb-alpha-poster.webp"' in response.text
        assert "/static/styles.css?v=article-sidebar-layout-20261224-1" in response.text
        assert f'src="/static/article.js?v={ARTICLE_CACHE_TOKEN}"' in response.text


def test_article_raw_html_has_path_specific_seo_shell() -> None:
    client = TestClient(app)
    response = client.get("/articles/tarot/tarot-0001")

    assert response.status_code == 200
    assert "<title>塔羅牌意思總覽：78 張牌、正位逆位與情境怎麼看 | Pantheon</title>" in response.text
    assert 'rel="canonical" href="https://www.mysticpantheon.com/articles/tarot/tarot-0001"' in response.text
    assert 'property="og:url" content="https://www.mysticpantheon.com/articles/tarot/tarot-0001"' in response.text
    assert "整理塔羅牌意思、正位逆位、感情與工作情境" in response.text

    article_json = re.search(r'id="article-jsonld">(.*?)</script>', response.text, re.S)
    breadcrumb_json = re.search(r'id="breadcrumb-jsonld">(.*?)</script>', response.text, re.S)
    faq_json = re.search(r'id="faq-jsonld">(.*?)</script>', response.text, re.S)
    assert article_json
    assert breadcrumb_json
    assert faq_json

    article = json.loads(article_json.group(1))
    breadcrumb = json.loads(breadcrumb_json.group(1))
    faq = json.loads(faq_json.group(1))
    assert article["@type"] == "Article"
    assert article["url"] == "https://www.mysticpantheon.com/articles/tarot/tarot-0001"
    assert article["dateModified"] == ARTICLE_CONTENT_REFRESH_DATE
    assert breadcrumb["@type"] == "BreadcrumbList"
    assert faq["@type"] == "FAQPage"


def test_raw_article_descriptions_meet_citability_length_gate() -> None:
    for path, (_title, description) in RAW_ARTICLE_META.items():
        assert 50 <= len(description) <= 160, path


def test_content_refresh_articles_expose_current_update_date() -> None:
    client = TestClient(app)
    assert len(UPDATED_ARTICLE_PATHS) == 125
    for path in UPDATED_ARTICLE_PATHS:
        response = client.get(path)
        expected_date = article_updated_date(path)
        assert response.status_code == 200, path
        assert f'property="article:modified_time" content="{expected_date}"' in response.text, path
        assert f'"dateModified":"{expected_date}"' in response.text, path
        assert f'<time datetime="{expected_date}" data-article-updated>{expected_date}</time>' in response.text, path

    unchanged = client.get("/articles")
    assert f'property="article:modified_time" content="{ARTICLES_HUB_UPDATED_DATE}"' in unchanged.text
    assert f'"dateModified": "{ARTICLES_HUB_UPDATED_DATE}"' in unchanged.text


def test_tarot_completion_articles_expose_publish_date() -> None:
    client = TestClient(app)
    assert TAROT_COMPLETION_PATHS == set(TAROT_COMPLETION_PUBLIC_ARTICLE_PATHS)
    for path in TAROT_COMPLETION_PUBLIC_ARTICLE_PATHS:
        response = client.get(path)
        assert response.status_code == 200, path
        assert f'property="article:modified_time" content="{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path
        assert f'"dateModified":"{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path
        assert f'<time datetime="{ARTICLE_TAROT_COMPLETION_DATE}" data-article-updated>{ARTICLE_TAROT_COMPLETION_DATE}</time>' in response.text, path


def test_tarot_card_face_batch_exposes_current_update_date() -> None:
    client = TestClient(app)
    assert len(TAROT_CARD_FACE_REFRESH_PATHS) == 50
    for path in TAROT_CARD_FACE_REFRESH_PATHS:
        response = client.get(path)
        assert response.status_code == 200, path
        assert f'property="article:modified_time" content="{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path
        assert f'"dateModified":"{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path


def test_expansion_50_articles_expose_current_publish_date() -> None:
    client = TestClient(app)
    assert EXPANSION_50_PATHS == set(EXPANSION_50_PUBLIC_ARTICLE_PATHS)
    for path in EXPANSION_50_PUBLIC_ARTICLE_PATHS:
        response = client.get(path)
        assert response.status_code == 200, path
        assert f'property="article:modified_time" content="{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path
        assert f'"dateModified":"{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path
        assert f'<time datetime="{ARTICLE_TAROT_COMPLETION_DATE}" data-article-updated>{ARTICLE_TAROT_COMPLETION_DATE}</time>' in response.text, path


def test_expansion_50c_articles_expose_current_publish_date() -> None:
    client = TestClient(app)
    assert EXPANSION_50C_PATHS == set(EXPANSION_50C_PUBLIC_ARTICLE_PATHS)
    for path in EXPANSION_50C_PUBLIC_ARTICLE_PATHS:
        response = client.get(path)
        assert response.status_code == 200, path
        assert f'property="article:modified_time" content="{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path
        assert f'"dateModified":"{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path
        assert f'<time datetime="{ARTICLE_TAROT_COMPLETION_DATE}" data-article-updated>{ARTICLE_TAROT_COMPLETION_DATE}</time>' in response.text, path


def test_expansion_50d_articles_expose_current_publish_date() -> None:
    client = TestClient(app)
    assert EXPANSION_50D_PATHS == set(EXPANSION_50D_PUBLIC_ARTICLE_PATHS)
    for path in EXPANSION_50D_PUBLIC_ARTICLE_PATHS:
        response = client.get(path)
        assert response.status_code == 200, path
        assert f'property="article:modified_time" content="{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path
        assert f'"dateModified":"{ARTICLE_TAROT_COMPLETION_DATE}"' in response.text, path
        assert f'<time datetime="{ARTICLE_TAROT_COMPLETION_DATE}" data-article-updated>{ARTICLE_TAROT_COMPLETION_DATE}</time>' in response.text, path


def test_cloudflare_pages_wildcard_rewrite_uses_prerendered_article_shells() -> None:
    redirects = Path("app/web/_redirects").read_text()

    assert len(PRERENDER_ARTICLES) == len(PUBLIC_ARTICLE_PATHS) + len(NATIVE_PUBLIC_ARTICLE_PATHS)
    assert redirects.count(ARTICLE_PRERENDER_REWRITE) == 1
    for route, target in PRERENDER_ROUTES.items():
        prerendered = Path("app/web") / target
        assert prerendered.exists()
        html = prerendered.read_text()
        assert f'rel="canonical" href="https://www.mysticpantheon.com{route}"' in html
        assert 'id="article-jsonld">' in html
        assert 'id="breadcrumb-jsonld">' in html
        if route in {hub["route"] for hub in PRERENDER_HUBS}:
            # 舊快照仍有問答，新產物已移除；結構化資料必須與可見內容同步。
            faq_panel = re.search(r'<section[^>]*data-article-faq[^>]*>(.*?)</section>', html, re.S)
            assert ('id="faq-jsonld">' in html) == bool(faq_panel and "<summary>" in faq_panel[1]), route
        else:
            assert 'id="faq-jsonld">' in html
        assert 'id="article-jsonld"></script>' not in html
    assert redirects.count(" /seo/articles/") == 1
    assert redirects.count(" /seo/topics/") == 1


def test_legacy_article_slugs_use_permanent_server_redirects() -> None:
    redirects = Path("app/web/_redirects").read_text()

    assert len(LEGACY_REDIRECTS) == 30
    assert LEGACY_REDIRECTS["/articles/personality/infp-meaning"] == "/articles/personality/personality-0006"
    assert LEGACY_REDIRECTS["/articles/astro/birth-chart-astrology"] == "/articles/astrology/astrology-0001"
    for source, target in LEGACY_REDIRECTS.items():
        assert f"{source} {target} 301" in redirects

    first_legacy = redirects.index("# BEGIN GENERATED LEGACY ARTICLE REDIRECTS")
    first_rewrite = redirects.index(ARTICLE_PRERENDER_REWRITE)
    assert first_legacy < first_rewrite


def test_cloudflare_pages_wildcard_rewrite_uses_prerendered_product_hubs() -> None:
    redirects = Path("app/web/_redirects").read_text()
    expected_routes = {
        "/articles/fortune",
        "/articles/personality",
        "/articles/tarot",
        "/articles/astro",
    }

    assert {hub["route"] for hub in PRERENDER_HUBS} == expected_routes
    assert redirects.count(ARTICLE_PRERENDER_REWRITE) == 1
    for hub in PRERENDER_HUBS:
        route = hub["route"]
        target = PRERENDER_ROUTES[route]
        html = (Path("app/web") / target).read_text()
        assert f'rel="canonical" href="https://www.mysticpantheon.com{route}"' in html
        assert '"@type":"CollectionPage"' in html
        assert '"hasPart":[' in html
        assert html.count('class="home-article-card"') == 12
        card_routes = re.findall(r'<a class="home-article-card"[^>]* href="([^"]+)"', html)
        assert len(card_routes) == 12 and all(path.startswith("/articles/") for path in card_routes), route
        assert 'data-prerender-internal-links' in html
        assert '<section class="article-prerender-links" aria-label="文章內鏈" hidden' in html

    tarot_html = Path("app/web/seo/articles/tarot/index.html").read_text()
    assert tarot_html.count('class="home-article-card"') == 12
    # 中文分類頁的首尾文章只取自中文清單，外語文章另有各自的分類頁。
    tarot_routes = [
        article["route"] for article in PRERENDER_ARTICLES
        if article["product_hub"] == "tarot" and article["route"].startswith("/articles/")
    ]
    assert f'href="{tarot_routes[0]}"' in tarot_html
    assert f'href="{tarot_routes[-1]}"' in tarot_html
    assert 'href="/articles/love/love-0012"' in tarot_html
    astro_html = Path("app/web/seo/articles/astro/index.html").read_text()
    assert 'href="/articles/astrology/astrology-0001"' in astro_html


def test_tarot_hub_reading_guide_is_scanable() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";
import { listArticleRecords } from "./app/web/static/article-registry.js";

const content = buildArticleContent("/articles/tarot", "https://www.mysticpantheon.com", {});
const guide = content.bodySections.find((section) => section.heading === "這裡先讀哪幾篇塔羅文章？");
const tarotCount = listArticleRecords()
  .filter((item) => item.product === "tarot" || item.articleCategory === "tarot")
  .length;
console.log(JSON.stringify({
  paragraphCount: guide?.paragraphs.length || 0,
  maxParagraphChars: Math.max(...(guide?.paragraphs || []).map((paragraph) => [...paragraph].length)),
  hasCount: guide?.paragraphs[0]?.includes(`目前收錄 ${tarotCount} 篇塔羅文章`),
  hasDefinitionPath: guide?.paragraphs.some((paragraph) => paragraph.includes("塔羅牌意思總覽") && paragraph.includes("塔羅牌正位逆位")),
  hasLovePath: guide?.paragraphs.some((paragraph) => paragraph.includes("感情塔羅怎麼問") && paragraph.includes("曖昧")),
  hasFullTitleDump: (guide?.paragraphs.join("") || "").length > 1400,
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["paragraphCount"] == 4
    assert data["maxParagraphChars"] < 260
    assert data["hasCount"]
    assert data["hasDefinitionPath"]
    assert data["hasLovePath"]
    assert not data["hasFullTitleDump"]


def test_cloudflare_pages_wildcard_rewrite_uses_prerendered_topic_hubs() -> None:
    redirects = Path("app/web/_redirects").read_text()
    expected_routes = {
        "/topics/mbti",
        "/topics/personality",
        "/topics/tarot",
        "/topics/upright",
            "/topics/fortune",
            "/topics/bazi",
            "/topics/ziwei",
        "/topics/astrology",
        "/topics/love",
        "/topics/career",
        "/topics/interpersonal",
        "/topics/wealth",
        "/topics/life-direction",
        "/topics/reversed",
    }

    assert {topic["route"] for topic in PRERENDER_TOPICS} == expected_routes
    assert "/topics/fool" not in PRERENDER_ROUTES
    assert "/topics/fool /seo/topics/fool/ 200" not in redirects
    assert redirects.count(TOPIC_PRERENDER_REWRITE) == 1
    for topic in PRERENDER_TOPICS:
        route = topic["route"]
        target = PRERENDER_ROUTES[route]
        html = (Path("app/web") / target).read_text()
        assert f'rel="canonical" href="https://www.mysticpantheon.com{route}"' in html
        assert '"@type":"CollectionPage"' in html
        assert '"hasPart":[' in html
        assert 'data-topic-visible-links>' in html
        assert '<h2>相關文章</h2>' in html
        assert 'data-prerender-internal-links' in html
        assert '<section class="article-prerender-links" aria-label="文章內鏈" hidden' in html

    tarot_topic_html = Path("app/web/seo/topics/tarot/index.html").read_text()
    tarot_topic_visible = re.search(r'<section class="article-hub-visible-links ui-panel" aria-label="相關文章" data-topic-visible-links>(.*?)</section>', tarot_topic_html, re.S)
    assert tarot_topic_visible
    assert 6 <= tarot_topic_visible.group(1).count("<li>") <= 12
    assert 'data-hub-visible-links hidden' in tarot_topic_html
    assert 'href="/articles/tarot/tarot-0001"' in tarot_topic_html
    personality_topic_html = Path("app/web/seo/topics/personality/index.html").read_text()
    assert 'href="/articles/personality/personality-0001"' in personality_topic_html


def test_prerender_article_descriptions_meet_citability_length_gate() -> None:
    for article in PRERENDER_ARTICLES:
        if article.get("locale") in NATIVE_LOCALES:
            from scripts import agy_multilingual_pipeline as multilingual
            assert article["description"] and multilingual._metadata_matches_target_language(
                article["locale"], article["description"],
            ), article["route"]
        else:
            assert 50 <= len(article["description"]) <= 160, article["route"]


def test_policy_v2_prerender_initial_html_contains_specific_answer_body_faq_and_author() -> None:
    article = next(item for item in PRERENDER_ARTICLES if item["published"] and item["updated"])
    markup = render_article_specific_shell(article)

    assert "這篇文章會先回答核心問題" not in markup
    assert article["answer"] in markup
    assert article["bodySections"][0]["paragraphs"][0] in markup
    assert article["faq"][0]["question"] in markup
    assert article["faq"][0]["answer"] in markup
    assert "https://www.mysticpantheon.com/#organization" in markup


def test_policy_v2_prerender_rejects_placeholder_and_faq_jsonld_visible_mismatch() -> None:
    article = next(item for item in PRERENDER_ARTICLES if item["published"] and item["updated"])
    markup = render_article_specific_shell(article)
    placeholder_markup = markup.replace(
        "</article>",
        "<p>這篇文章會先回答核心問題，再補充通用內容。</p></article>",
        1,
    )
    mismatch_markup = markup.replace(str(article["faq"][0]["answer"]), "被竄改的可見答案", 1)
    malformed_markup = re.sub(
        r'(<script type="application/ld\+json" id="article-jsonld">).*?(</script>)',
        r"\1{\2",
        markup,
        count=1,
        flags=re.S,
    )

    placeholder_codes = {
        finding["code"]
        for finding in prerender_artifact_findings(article, placeholder_markup)
    }
    mismatch_codes = {
        finding["code"]
        for finding in prerender_artifact_findings(article, mismatch_markup)
    }
    malformed_codes = {
        finding["code"]
        for finding in prerender_artifact_findings(article, malformed_markup)
    }

    assert "initial_html_complete" in placeholder_codes
    assert "faq_visible_jsonld_match" in mismatch_codes
    assert "structured_visible_match" in malformed_codes


def test_policy_v2_prerender_never_emits_fallback_dates_for_legacy_missing_data() -> None:
    article = next(item for item in PRERENDER_ARTICLES if not item["published"] and not item["updated"])
    markup = render_article_specific_shell(article)
    article_json = re.search(r'id="article-jsonld">(.*?)</script>', markup, re.S)

    assert article_json
    payload = json.loads(article_json.group(1))
    assert "datePublished" not in payload
    assert "dateModified" not in payload
    assert "更新日期待真實資料補齊" in markup
    assert "2026-07-10" not in markup


def test_policy_v2_prerender_substantive_rewrite_uses_rewrite_mode() -> None:
    article = json.loads(
        json.dumps(
            next(item for item in PRERENDER_ARTICLES if item["published"] and item["updated"]),
            ensure_ascii=False,
        )
    )
    identity = pipeline.load_article_publication_policy()["identity"]
    article["publicationPolicy"] = {
        "policyVersion": pipeline.publication_policy_version(),
        "canonical": article["canonical"],
        "author": {
            "name": identity["author_name"],
            "url": identity["author_url"],
            "id": identity["author_id"],
        },
        "editorialResponsibility": identity["editorial_responsibility"],
        "evidence": {
            "mode": "sources",
            "sources": [
                {
                    "title": "測試來源",
                    "url": "https://example.com/source",
                    "supports": ["文章內容"],
                }
            ],
            "disclosure": "",
        },
        "published": article["published"],
        "modified": article["updated"],
        "changeType": "substantive_rewrite",
    }

    findings = prerender_artifact_findings(
        article,
        render_article_specific_shell(article),
        mode="rewrite_existing_body",
    )

    assert "substantive_modified_date" not in {
        finding["code"] for finding in findings
    }


def test_policy_v2_audit_binds_missing_artifact_and_inventory_duplicates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.prerender_article_shells as prerenderer

    seed = json.loads(
        json.dumps(
            next(item for item in PRERENDER_ARTICLES if item["published"] and item["updated"]),
            ensure_ascii=False,
        )
    )
    identity = pipeline.load_article_publication_policy()["identity"]

    def clone(article_id: str, serial: str, *, target: str, route: str) -> dict:
        article = json.loads(json.dumps(seed, ensure_ascii=False))
        article["id"] = article_id
        article["serial"] = serial
        article["urlSlug"] = route.rsplit("/", 1)[-1]
        article["route"] = route
        article["canonical"] = f"https://www.mysticpantheon.com{route}"
        article["target"] = target
        article["publicationPolicy"] = {
            "policyVersion": pipeline.publication_policy_version(),
            "canonical": article["canonical"],
            "author": {
                "name": identity["author_name"],
                "url": identity["author_url"],
                "id": identity["author_id"],
            },
            "editorialResponsibility": identity["editorial_responsibility"],
            "evidence": {
                "mode": "sources",
                "sources": [
                    {
                        "title": "測試來源",
                        "url": "https://example.com/source",
                        "supports": ["測試文章"],
                    }
                ],
                "disclosure": "",
            },
            "published": article["published"],
            "modified": article["updated"],
            "changeType": "created",
        }
        return article

    inventory = [
        clone("AUDIT-DUP-ID", "personality-9101", target="one.html", route="/articles/personality/audit-one"),
        clone("AUDIT-DUP-ID", "personality-9102", target="two.html", route="/articles/personality/audit-two"),
        clone("AUDIT-DUP-ROUTE", "personality-9103", target="three.html", route="/articles/personality/audit-two"),
        clone("AUDIT-MISSING", "personality-9104", target="missing.html", route="/articles/personality/audit-missing"),
    ]
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    for article in inventory[:-1]:
        (web_dir / article["target"]).write_text(
            render_article_specific_shell(article),
            encoding="utf-8",
        )
    sitemap = tmp_path / "sitemap.xml"
    sitemap.write_text(
        "<urlset>"
        + "".join(
            f"<url><loc>{article['canonical']}</loc><lastmod>{article['updated']}</lastmod></url>"
            for article in inventory
        )
        + "</urlset>",
        encoding="utf-8",
    )
    monkeypatch.setattr(prerenderer, "WEB_DIR", web_dir)
    monkeypatch.setattr(prerenderer, "SITEMAP_PATH", sitemap)

    audit = build_policy_v2_audit(inventory)

    assert audit["validator_result"] == "MIGRATION_REQUIRED"
    assert audit["migration_count"] == len(inventory)
    assert audit["failure_code_counts"]["initial_html_artifact_missing"] == 1
    assert audit["failure_code_counts"]["unique_identity"] == 2
    assert audit["failure_code_counts"]["canonical_consistency"] == 2
    assert audit["failure_code_counts"]["cross_corpus_originality"] == len(inventory)
    missing = next(
        item
        for item in audit["migration_queue"]
        if item["article_id"] == "AUDIT-MISSING"
    )
    assert "initial_html_artifact_missing" in missing["failure_codes"]
    assert all("inventory_index" in item for item in audit["migration_queue"])


def test_prerender_articles_have_non_visible_internal_link_clusters() -> None:
    valid_article_routes = {article["route"] for article in PRERENDER_ARTICLES}
    article_counts_by_category = {}
    for article in PRERENDER_ARTICLES:
        category = article["route"].split("/")[2]
        article_counts_by_category[category] = article_counts_by_category.get(category, 0) + 1

    for article in PRERENDER_ARTICLES:
        route = article["route"]
        category = route.split("/")[2]
        links = article["internal_links"]
        article_links = [link for link in links if link["href"] in valid_article_routes]
        same_category_links = [link for link in article_links if link["href"].split("/")[2] == category]
        locale = route.strip("/").split("/", 1)[0]
        if locale in NATIVE_LOCALES:
            prefix = f"/{locale}/articles"
            # 每個語言的第一篇也必須連回自己的首頁和分類頁。
            assert {prefix, f"{prefix}/{article['product_hub']}"} <= {link["href"] for link in links}, route
            assert all(link["href"] == prefix or link["href"].startswith(prefix + "/") for link in links)
            assert all(link["href"] in valid_article_routes or link["href"] in {prefix, prefix + "/" + article["product_hub"]} for link in links)
            continue
        assert len(links) >= 6, route
        assert any(link["href"] == f"/articles/{article['product_hub']}" for link in links), route
        assert len(same_category_links) >= min(3, article_counts_by_category[category] - 1), route
        # 同state第二篇native也會成為真related link；僅額外接受已生成的文章route。
        assert all(link["href"] == "/articles" or link["href"].startswith("/articles/")
                   or link["href"] in valid_article_routes for link in links), route

    sample_html = Path("app/web/seo/articles/tarot/tarot-0075/index.html").read_text()
    assert 'data-prerender-internal-links' in sample_html
    assert '<section class="article-prerender-links" aria-label="文章內鏈" hidden' in sample_html
    assert 'href="/articles/tarot"' in sample_html
    assert 'href="/articles/tarot/tarot-0074"' in sample_html


def test_codex_emergency_articles_keep_publication_dates_consistent_across_registry_and_outputs() -> None:
    registry_dates = registry_published_dates(CODEX_EMERGENCY_PUBLIC_ARTICLE_PATHS)
    expected_registry_dates = {
        path: CODEX_EMERGENCY_PUBLICATION_DATE
        for path in CODEX_EMERGENCY_PUBLIC_ARTICLE_PATHS
    }

    assert registry_dates == expected_registry_dates

    sitemap_xml = Path("app/web/sitemap.xml").read_text()
    feed_xml = Path("app/web/feed.xml").read_text()

    for path in CODEX_EMERGENCY_PUBLIC_ARTICLE_PATHS:
        prerender_target = Path("app/web") / PRERENDER_ROUTES[path]
        prerender_html = prerender_target.read_text()
        article_json = re.search(r'id="article-jsonld">(.*?)</script>', prerender_html, re.S)
        assert article_json is not None, path
        published_jsonld = json.loads(article_json.group(1))

        assert (
            f'property="article:published_time" content="{CODEX_EMERGENCY_PUBLICATION_DATE}"'
            in prerender_html
        ), path
        assert published_jsonld["datePublished"] == CODEX_EMERGENCY_PUBLICATION_DATE, path
        assert (
            f"<loc>https://www.mysticpantheon.com{path}</loc>\n    <lastmod>{CODEX_EMERGENCY_PUBLICATION_DATE}</lastmod>"
            in sitemap_xml
        ), path

        feed_item = re.search(
            rf"<item>\s*<title>.*?</title>\s*<link>https://www\.mysticpantheon\.com{re.escape(path)}</link>.*?<pubDate>([^<]+)</pubDate>",
            feed_xml,
            re.S,
        )
        assert feed_item is not None, path
        assert feed_item.group(1) == CODEX_EMERGENCY_FEED_PUB_DATE, path


def test_seo_intel_page_exposes_internal_audit_workspace() -> None:
    client = TestClient(app)
    response = client.get("/seo-intel")
    redirects = Path("app/web/_redirects").read_text()
    script = Path("app/web/static/seo-intel.js").read_text()

    assert response.status_code == 200
    assert "SEO 情蒐台" in response.text
    assert "data-audit-form" in response.text
    assert "data-score-grid" in response.text
    assert "name=\"robots\" content=\"noindex,nofollow\"" in response.text
    assert "/static/seo-intel.js?v=20260713-1" in response.text
    assert "/seo-intel /seo-intel.html 200" in redirects
    assert 'https://api.mysticpantheon.com' in script


def test_seo_audit_api_rejects_local_network_target() -> None:
    client = TestClient(app)
    response = client.post("/api/v1/seo/audit", json={"competitor_url": "http://127.0.0.1"})

    assert response.status_code == 422
    assert "內部網路" in response.json()["detail"]


def test_seo_audit_api_uses_bounded_crawl_settings(monkeypatch) -> None:
    calls = []

    def fake_crawl_site(**kwargs):
        calls.append(kwargs)
        return {"base_url": kwargs["base_url"], "site_name": kwargs["site_name"]}

    monkeypatch.setattr("app.api.routes._public_base_url", lambda value: value.rstrip("/"))
    monkeypatch.setattr("app.api.routes.crawl_site", fake_crawl_site)
    monkeypatch.setattr(
        "app.api.routes.build_web_summary",
        lambda competitor, own: {"competitor": competitor, "own_site": own},
    )
    client = TestClient(app)
    response = client.post(
        "/api/v1/seo/audit",
        json={
            "competitor_url": "https://competitor.example/",
            "competitor_name": "Competitor",
            "own_site_url": "https://own.example/",
            "own_site_name": "Own",
            "sample_limit": 8,
        },
    )

    assert response.status_code == 200
    assert response.json()["competitor"]["site_name"] == "Competitor"
    assert len(calls) == 2
    assert calls[0]["max_feed_pages"] == 3
    assert calls[0]["max_category_pages"] == 1
    assert calls[0]["sample_limit"] == 8


def test_article_mobile_header_backdrop_stays_inside_viewport() -> None:
    styles_css = Path("app/web/static/styles.css").read_text()

    assert "@media (max-width: 760px)" in styles_css
    assert ".article-page-header::before {\n    inset-inline: 0;" in styles_css


def test_article_breadcrumb_uses_product_and_slug_from_url() -> None:
    article_js = Path("app/web/static/article.js").read_text()
    article_meta_js = Path("app/web/static/article-meta.js").read_text()
    article_seo_js = Path("app/web/static/article-seo.js").read_text()
    article_registry_js = Path("app/web/static/article-registry.js").read_text()
    article_html = Path("app/web/article.html").read_text()
    articles_js = Path("app/web/static/articles.js").read_text()
    motion_visual_js = Path("app/web/static/pantheon-motion-visual.js").read_text()
    styles_css = Path("app/web/static/styles.css").read_text()
    redirects = Path("app/web/_redirects").read_text()
    assert _fanout_behavior_metrics()["entryLoad"]
    assert _fanout_behavior_metrics()["entryRedirect"]
    assert "window.location.replace(content.redirectTo)" in article_js
    assert "applyArticleSeo(content, dom, window.location.origin)" in article_js
    assert "document.body.dataset.locale = content.locale || \"zh-Hant\"" in article_js
    assert "getArticleSectionRecord(route.product)" in article_meta_js
    assert "getArticleRecord(route.product, route.slug)" in article_meta_js
    assert "parseArticleLocalePath(pathname)" in article_meta_js
    assert "getArticleLocaleRecord(article.id, locale)" in article_meta_js
    assert "buildArticleLanguageLinks(article.id, sourcePath, locale)" in article_meta_js
    assert "localizedArticlePath(sourcePath, locale)" in article_meta_js
    assert "DEFAULT_ARTICLE_PUBLISHED_DATE = \"2026-07-10\"" in article_meta_js
    assert "DEFAULT_ARTICLE_UPDATED_DATE = \"2026-07-12\"" in article_meta_js
    assert "new Date().toISOString().slice(0, 10)" not in article_meta_js
    assert "getProductThemeRecord(managedArticle.productTheme)" in article_meta_js
    assert "productThemeGlyph" in article_meta_js
    assert "intent" in article_meta_js
    assert "canonicalPath" in article_meta_js
    assert "faq:" in article_meta_js
    assert "dom.articleTags.replaceChildren" in article_js
    assert "document.body.dataset.productTheme = content.productTheme" in article_js
    assert "document.body.dataset.intent = content.intent" in article_js
    assert "dom.productThemeGlyph.textContent = content.productThemeGlyph" in article_js
    assert "item.className = \"ui-chip\"" in article_js
    assert "dom.productCrumb.href = content.productHref" in article_js
    assert "dom.articleTitle.textContent = content.title" in article_js
    assert "dom.titleCrumb.hidden = false" in article_js
    assert "renderArticleBody(content, inlineTopicState)" in article_js
    assert "renderHubVisibleLinks(content)" in article_js
    assert "renderArticleNavigation(content)" in article_js
    assert "renderArticleFaq(content)" in article_js
    assert "renderArticleRelated(content)" in article_js
    assert "renderArticleCta(content)" in article_js
    assert "content.hubVisibleLinks?.links?.length" in article_js
    assert "content.navigationLinks" in article_js
    assert "VISIBLE_RELATED_MAX_LINKS = 6" in article_js
    assert "buildVisibleRelatedLinks(content)" in article_js
    assert "content.relatedLinks || []" in article_js
    assert "content.productHref" in article_js
    assert "回到${content.productThemeLabel || content.productCrumbLabel || \"分類\"}文章" in article_js
    assert "links.slice(0, VISIBLE_RELATED_MAX_LINKS)" in article_js
    assert "const navigationLinks = content.navigationLinks || [];" in article_js
    assert "(content.navigationLinks || []).forEach(addLink)" not in article_js
    assert article_js.index("href: content.productHref") < article_js.index("(content.relatedLinks || []).forEach(addLink)")
    assert "article-sequence-button-${direction}" in article_js
    assert 'messages.previous || "上一篇"' in article_js
    assert 'messages.next || "下一篇"' in article_js
    assert "INLINE_TOPIC_MAX_LINKS = 8" in article_js
    assert "buildInlineTopicState(content)" in article_js
    assert "buildInlineTermsFromTag(tag)" in article_js
    assert "label.match(/^[A-Z][A-Z0-9]{1,}(?=\\s|$)/)" in article_js
    assert "content.displayTagLinks || []" in article_js
    assert "appendInlineTopicLinks(paragraph, text, inlineTopicState)" in article_js
    assert "article-inline-topic-link" in article_js
    assert "data-article-related" in article_html
    assert "data-visible-related-links" in article_html
    assert "data-hub-visible-links" in article_html
    assert "data-topic-visible-links" in article_html
    assert 'document.write(`<base href="${window.location.protocol === "file:" ? "./" : "/"}">`)' in article_html
    assert 'href="static/styles.css?v=article-sidebar-layout-20261224-1"' in article_html
    assert f'src="static/article.js?v={ARTICLE_CACHE_TOKEN}"' in article_html
    entry = Path("app/web/static/article-entry.js").read_text(encoding="utf-8")
    assert re.fullmatch(r'import "\./article\.js\?v=[^"\r\n]+";\n', entry)
    headers = Path("app/web/_headers").read_text(encoding="utf-8")
    assert "/static/article-entry.js\n  Cache-Control: no-cache, must-revalidate\n" in headers
    assert "data-article-main-column" in article_html
    assert "data-article-sidebar" in article_html
    assert "data-article-navigation" in article_html
    assert "data-article-cta" in article_html
    assert "id=\"site-entity-jsonld\"" in article_html
    assert "\"@type\": \"Organization\"" in article_html
    assert "\"@type\": \"WebSite\"" in article_html
    assert "property=\"og:image\" content=\"https://www.mysticpantheon.com/static/pantheon-orb-alpha-poster.webp\"" in article_html
    assert "name=\"twitter:image\" content=\"https://www.mysticpantheon.com/static/pantheon-orb-alpha-poster.webp\"" in article_html
    assert article_html.index("data-article-main-column") < article_html.index("data-article-body")
    assert article_html.index("data-article-body") < article_html.index("data-article-navigation")
    assert article_html.index("data-article-navigation") < article_html.index("data-article-sidebar")
    assert article_html.index("data-article-sidebar") < article_html.index("data-article-faq")
    assert article_html.index("data-article-navigation") < article_html.index("data-article-faq")
    assert article_html.index("data-article-faq") < article_html.index("data-article-related")
    assert "bodySections: localeRecord?.bodySections || buildBodySections" in article_meta_js
    assert "HUB_VISIBLE_MAX_LINKS = 12" in article_meta_js
    assert "hubVisibleLinks: buildHubVisibleLinks(route" in article_meta_js
    assert "function buildHubVisibleLinks" in article_meta_js
    assert "buildArticleBody(article, productTheme, managedArticle)" in article_meta_js
    assert "ARTICLE_BODY_LIBRARY" in article_meta_js
    assert _fanout_behavior_metrics()["relatedLinksParity"]
    assert "buildArticleRecommendationLinks(article)" in article_meta_js
    assert "sameCategoryRecommendations" in article_meta_js
    assert "crossCategoryRecommendations" in article_meta_js
    assert "getRecommendedArticleLinks(article)" in article_meta_js
    assert _fanout_behavior_metrics()["recommendationOrder"]
    assert _fanout_behavior_metrics()["recommendationScores"]
    assert "sharedTopicCount * 8" in article_meta_js
    assert "buildArticleCta(article, productTheme, route)" in article_meta_js
    assert "\"mbti-meaning\"" in article_meta_js
    assert "\"magician-card-meaning\"" in article_meta_js
    assert "MBTI 是一套描述人格偏好的分類工具" in article_meta_js
    assert "魔術師牌通常代表資源、行動、創造力" in article_meta_js
    assert "buildFallbackFaq(route, article, productTheme)" in article_meta_js
    assert "buildArticleFaq(route, article, productTheme)" in article_meta_js
    assert "cleanFaqTopic(primary)" in article_meta_js
    assert "想看自己的狀況，應該先整理什麼？" in article_meta_js
    assert "displayTags: localeDisplayTags" in article_meta_js
    assert "INTERNAL_DISPLAY_TAGS" in article_meta_js
    assert "content.displayTags || content.tags || []" in article_js
    assert "content.displayTagLinks" in article_js
    assert "getTopicForLabel" in article_meta_js
    assert "buildTopicContent(route, topic" in article_meta_js
    assert "getProductThemeRecord, limit = ARTICLE_HUB_DISPLAY_LIMIT" in articles_js
    assert "pickBalancedArticles(articles, ARTICLE_HUB_DISPLAY_LIMIT)" in articles_js
    assert "getArticlePath(article)" in articles_js
    assert "product: article.product" in articles_js
    assert "initPantheonMotionVisuals()" in articles_js
    assert "pantheon-motion-visual.js?v=articles-hub-20260711-mobile-motion-1" in articles_js
    assert "mask-image: none;" in styles_css
    assert "-webkit-mask-image: none;" in styles_css
    assert "clip-path: inset(15% 0 16% 0);" in styles_css
    assert ".playbackFallback .mediaFrame" in styles_css
    assert "@keyframes pantheonFallbackDrift" in styles_css
    assert 'video.canPlayType("video/webm")' in motion_visual_js
    assert 'document.createElement("source")' in motion_visual_js
    assert "visual.classList.toggle(\"playbackFallback\", playbackFallback)" in motion_visual_js
    assert "stroke: rgb(198 161 91 / 0.8);" in styles_css
    assert "stroke-width: 1.5;" in styles_css
    assert "stroke: rgb(178 145 83 / 0.72);" in styles_css
    assert "stroke: rgb(214 174 96 / 0.68);" in styles_css
    assert "SEARCH_SNIPPETS" in articles_js
    assert "MBTI 用四組偏好組成 16 型人格" in articles_js
    assert "塔羅牌意思先看你正在問的問題" in articles_js
    assert ".articles-hub-breadcrumb" in styles_css
    assert "color: rgba(244, 234, 211, 0.78)" in styles_css
    assert '--article-page-bg:' in styles_css
    assert '.article-screen[data-product-theme="fortune"]' in styles_css
    assert '.article-screen[data-product-theme="personality"]' in styles_css
    assert '.article-screen[data-product-theme="fortune"] {\n  --article-accent: var(--cinnabar);' in styles_css
    assert '.article-screen[data-product-theme="personality"] {\n  --article-accent: #b98624;' in styles_css
    assert '.article-screen[data-product-theme="tarot"]' in styles_css
    assert '.article-screen[data-product-theme="astro"]' in styles_css
    assert '--article-header-bg:' in styles_css
    assert '--article-panel-bg:' in styles_css
    assert "[hidden] {\n  display: none !important;" in styles_css
    assert ".article-related" in styles_css
    assert ".article-hub-visible-links" in styles_css
    assert "grid-template-columns: minmax(0, 760px) minmax(240px, 320px)" in styles_css
    assert ".article-main-column {\n  display: grid;\n  grid-column: 1;" in styles_css
    assert ".article-sidebar {\n  position: sticky;\n  top: 24px;\n  display: grid;\n  grid-column: 2;" in styles_css
    assert ".article-sidebar .article-visible-link-list {\n  grid-template-columns: 1fr;" in styles_css
    assert ".article-hub-visible-links {\n  grid-column: 1 / -1;" in styles_css
    assert ".article-visible-link-list" in styles_css
    assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in styles_css
    assert "overflow-wrap: anywhere;" in styles_css
    assert "@media (max-width: 980px)" in styles_css
    assert ".article-visible-link-list {\n    grid-template-columns: 1fr;" in styles_css
    assert ".article-sequence {\n  display: block;" in styles_css
    assert "background: transparent;" in styles_css
    assert ".article-sequence-actions" in styles_css
    assert ".article-sequence-button" in styles_css
    assert ".article-cta-actions" in styles_css
    assert ".article-inline-topic-link" in styles_css
    assert "document.title = content.pageTitle" in article_seo_js
    assert "document.documentElement.lang = content.htmlLang || \"zh-Hant\"" in article_seo_js
    assert "dom.keywords.content = content.keywords.join" in article_seo_js
    assert "meta[property='og:locale']" in article_seo_js
    assert "link[rel='alternate'][hreflang]" in article_seo_js
    assert "content.articlesHubPath || \"/articles\"" in article_seo_js
    assert "content.inLanguage || \"zh-Hant-TW\"" in article_seo_js
    assert "keywords: content.keywords.join" in article_seo_js
    assert "const organizationRef = { \"@id\": `${origin}/#organization` }" in article_seo_js
    assert "const websiteRef = { \"@id\": `${origin}/#website` }" in article_seo_js
    assert "publisher: organizationRef" in article_seo_js
    assert "isPartOf: websiteRef" in article_seo_js
    assert "image," in article_seo_js
    assert "about: (content.displayTags || content.tags || []).map" in article_seo_js
    assert "\"@type\": \"Article\"" not in article_js
    subprocess.run(
        ["node", "--input-type=module", "-e", """
import assert from "node:assert/strict";
import { buildBreadcrumbJsonLd } from "./app/web/static/article-seo.js";
const origin = "https://www.mysticpantheon.com";
for (const [locale, name, path] of [["ko", "최신 글", "/ko/articles"], ["ja", "最新記事", "/ja/articles"]]) {
  const canonicalUrl = origin + `/${locale}/articles/astrology/astrology-0063`;
  const content = {
    locale, articlesHubPath: `/${locale}/articles`, uiMessages: { latestArticles: name },
    title: "Article", slug: "astrology-0063", canonicalUrl, productCrumb: "astrology",
    productCrumbLabel: "星座", productHref: "/articles/astro",
  };
  assert.deepEqual(buildBreadcrumbJsonLd(content, origin).itemListElement.map(({ name, item }) => [name, item]), [
    ["Pantheon", origin + path], [name, origin + path], ["星座", origin + "/articles/astro"], ["Article", canonicalUrl],
  ]);
}
"""],
        check=True, capture_output=True, text=True, timeout=10,
    )
    assert "export function applyArticleSeo" in article_seo_js
    assert "\"@type\": \"Article\"" in article_seo_js
    assert "\"@type\": \"BreadcrumbList\"" in article_seo_js
    assert "\"@type\": \"FAQPage\"" in article_seo_js
    assert "GLOBAL_ARTICLE_POLICY" in article_registry_js
    assert "HUMANIZER_POLICY" in article_registry_js
    assert "PRODUCT_THEME_REGISTRY" in article_registry_js
    assert "ARTICLE_URL_CONTRACT" in article_registry_js
    assert "articlePattern: \"/articles/{category}/{category}-{number}\"" in article_registry_js
    assert "TOPIC_REGISTRY" in article_registry_js
    assert "export function listTopicRecords" in article_registry_js
    assert "export function getArticlePath" in article_registry_js
    assert "LIFE_INTENT_REGISTRY" in article_registry_js
    assert "export function getProductThemeRecord" in article_registry_js
    assert "TAG_TAXONOMY_POLICY" in article_registry_js
    assert "TAG_TAXONOMY_REGISTRY" in article_registry_js
    assert "export function listTagTaxonomyRecords" in article_registry_js
    assert "taxonomyStatus" in article_registry_js
    assert "indexPolicy" in article_registry_js
    assert "product: \"astro\"" in article_registry_js
    assert "product: \"personality\"" in article_registry_js
    assert "product: \"tarot\"" in article_registry_js
    assert "product: \"fortune\"" in article_registry_js
    for intent in ["感情", "事業", "人際", "財富", "人生方向"]:
        assert intent in article_registry_js
    assert "interpersonal:" in article_registry_js
    assert "intent: \"love\"" in article_registry_js
    assert "intent: \"interpersonal\"" in article_registry_js
    assert "requiredKeywordTags" in article_registry_js
    assert "bannedGenericPhrases" in article_registry_js
    assert "export function auditArticleVoice" in article_registry_js
    assert "export function listArticleVoiceAudits" in article_registry_js
    assert "ARTICLE_SECTION_REGISTRY" in article_registry_js
    assert "ARTICLE_REGISTRY" in article_registry_js
    assert "export function enforceArticlePolicy" in article_registry_js
    assert "export function buildArticleGraph" in article_registry_js
    assert "contains_article" in article_registry_js
    assert "has_tag" in article_registry_js
    assert "/ /articles 301" in redirects
    assert "/reading /articles 302" in redirects
    assert "/personality /articles 302" in redirects
    assert "/effects-demo /articles 302" in redirects
    assert "/strategy /articles 302" in redirects
    assert "/index.html /articles 302" in redirects
    assert "/personality.html /articles 302" in redirects
    assert "/effects-demo.html /articles 302" in redirects
    assert "/strategy.html /articles 302" in redirects
    assert "/articles/astro/12-zodiac-signs /articles/astro 302" in redirects
    assert "/articles /articles 200" in redirects
    assert "/en/articles/* /article 200" in redirects
    assert "/ja/articles/* /article 200" in redirects
    assert "/ko/articles/* /article 200" in redirects
    assert "/articles/* /article 200" not in redirects.splitlines()
    assert "/topics/* /article 200" not in redirects.splitlines()
    assert "/robots.txt /robots.txt 200" in redirects
    assert "/sitemap.xml /sitemap.xml 200" in redirects
    assert "/llms.txt /llms.txt 200" in redirects
    assert "/ai.txt /ai.txt 200" in redirects
    assert "/feed/ /feed.xml 200" in redirects
    assert "/feed.xml /feed.xml 200" in redirects
    assert "/reading /index.html 200" not in redirects
    assert "/articles /article.html 200" not in redirects
    assert "/personality /personality.html 200" not in redirects
    assert "/strategy /strategy.html 200" not in redirects
    assert "/effects-demo /effects-demo.html 200" not in redirects
    assert "/article-admin /article-admin.html 200" not in redirects


def test_product_and_topic_hubs_expose_visible_article_links() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";

const defaults = {
  author: "Pantheon 編輯部",
  updated: "2026-07-10",
};

function summarize(path) {
  const content = buildArticleContent(path, "https://www.mysticpantheon.com", defaults);
  const module = content.hubVisibleLinks;
  const links = module?.links || [];
  return {
    path,
    type: module?.type || "",
    title: module?.title || "",
    count: links.length,
    hrefs: links.map((item) => item.href),
    labels: links.map((item) => item.label),
    kinds: links.map((item) => item.kind),
    duplicateHrefCount: links.length - new Set(links.map((item) => item.href)).size,
    hasClickHere: links.some((item) => item.label === "點這裡"),
    hasSerialInLabel: links.some((item) => /[a-z]+-\\d{4}/i.test(item.label)),
    hasSerialInKind: links.some((item) => /[a-z]+-\\d{4}/i.test(item.kind)),
  };
}

console.log(JSON.stringify({
  tarotHub: summarize("/articles/tarot"),
  astroHub: summarize("/articles/astro"),
  tarotTopic: summarize("/topics/tarot"),
  article: summarize("/articles/tarot/tarot-0001"),
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)

    tarot_hub = data["tarotHub"]
    assert tarot_hub["type"] == "product"
    assert tarot_hub["title"] == "分類文章"
    assert tarot_hub["count"] == 12
    assert tarot_hub["duplicateHrefCount"] == 0
    assert all(href.startswith("/articles/") and href != "/articles/tarot" for href in tarot_hub["hrefs"])
    assert set(tarot_hub["kinds"]) == {"分類文章"}
    assert not tarot_hub["hasClickHere"]
    assert not tarot_hub["hasSerialInLabel"]
    assert not tarot_hub["hasSerialInKind"]

    astro_hub = data["astroHub"]
    assert astro_hub["type"] == "product"
    assert astro_hub["title"] == "分類文章"
    assert astro_hub["count"] == 12
    assert astro_hub["duplicateHrefCount"] == 0

    tarot_topic = data["tarotTopic"]
    assert tarot_topic["type"] == "topic"
    assert tarot_topic["title"] == "相關文章"
    assert tarot_topic["count"] == 12
    assert tarot_topic["duplicateHrefCount"] == 0
    assert all(href.startswith("/articles/") for href in tarot_topic["hrefs"])
    assert set(tarot_topic["kinds"]) == {"相關文章"}
    assert not tarot_topic["hasClickHere"]
    assert not tarot_topic["hasSerialInLabel"]
    assert not tarot_topic["hasSerialInKind"]

    assert data["article"]["type"] == ""
    assert data["article"]["count"] == 0


def test_public_articles_follow_latest_publication_standard() -> None:
    script = f"""
import {{ createArticleContentBatch }} from "./app/web/static/article-meta.js";
const buildArticleContent = createArticleContentBatch();
const paths = {json.dumps(PUBLIC_ARTICLE_PATHS)};
const data = paths.map((path) => {{
  const content = buildArticleContent(path, "https://www.mysticpantheon.com", {{
    author: "Pantheon 編輯部",
    updated: "2026-07-10",
  }});
  const headingText = content.bodySections.map((section) => section.heading).join("");
  const bodyText = content.bodySections.flatMap((section) => section.paragraphs).join("");
  const articleText = `${{headingText}}${{bodyText}}`;
  const forbidden = ["全面解析", "深度解析", "不可或缺", "賦能", "總而言之", "值得注意的是", "必看", "一定", "保證", "注定"];
  const forbiddenReaderPhrases = [
    "入口",
    "文章即可",
    "公開文章的任務",
    "公開文章負責",
    "可以先選一個入口",
    "五大主題文章",
    "人生方向入口",
    "焦慮放大器",
    "文章入口整理",
  ];
  const forbiddenTarotCoursePhrases = [
    "什麼時候需要抽牌",
    "什麼時候該從牌義進到抽牌",
    "牌義、逆位和情境要分開讀",
    "先理解 78 張牌",
    "讀塔羅文章時",
  ];
  const scaleVoicePhrases = [
    "通常不是想背牌義",
    "不能替任何人下結論",
    "正位不等於好消息",
    "公開文章只能整理通用牌義",
    "不能替你判定升遷",
    "如果你正在焦慮",
  ];
  const publicationText = `${{articleText}}${{content.title}}`;
  const positivePromiseText = publicationText.replace(/(?:不|未|並非|不是|不能|無法|沒有)(?:一定|保證|注定)/gu, "");
  return {{
    path,
    headings: headingText,
    bodySectionCount: content.bodySections.length,
    bodyLength: [...bodyText].length,
    faqCount: content.faq.length,
    relatedCount: content.relatedLinks.length,
    relatedHasEntrance: content.relatedLinks.some((item) => item.label.includes("入口") || item.kind.includes("入口")),
    relatedAllArticles: content.relatedLinks.every((item) => item.kind === "相關文章"),
    ctaCount: content.cta?.links?.length || 0,
    hasLimit: /不能|不適合|不代表|不是|無法/.test(bodyText),
    minBodyLength: 240,
    hasForbidden: forbidden.some((word) => positivePromiseText.includes(word)),
    hasReaderHostilePhrase: forbiddenReaderPhrases.some((word) => articleText.includes(word) || content.faq.some((item) => item.question.includes(word) || item.answer.includes(word))),
    hasTarotCoursePhrase: path.includes("/tarot/") && forbiddenTarotCoursePhrases.some((word) => articleText.includes(word)),
    hasScaleVoicePhrase: /^\/articles\/tarot\/tarot-00(3[3-9]|[4-6]\d|7[0-6])$/.test(path) && scaleVoicePhrases.some((word) => articleText.includes(word)),
  }};
}});
console.log(JSON.stringify(data));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    records = json.loads(result.stdout)
    assert len(records) == len(PUBLIC_ARTICLE_PATHS)
    for record in records:
        assert record["bodySectionCount"] >= 1, record
        assert record["bodyLength"] >= record["minBodyLength"], record
        assert 3 <= record["faqCount"] <= 5, record
        assert 1 <= record["relatedCount"] <= 5, record
        assert record["relatedAllArticles"], record
        assert not record["relatedHasEntrance"], record
        assert record["ctaCount"] == 0, record
        assert record["hasLimit"], record
        assert not record["hasForbidden"], record
        assert not record["hasReaderHostilePhrase"], record
        assert not record["hasTarotCoursePhrase"], record
        if re.match(r"^/articles/tarot/tarot-00(3[3-9]|[4-6]\d|7[0-6])$", record["path"]):
            assert not record["hasScaleVoicePhrase"], record


def test_next_30_voice_does_not_reintroduce_batch_templates() -> None:
    script = """
import { NEXT_30_ARTICLE_BODY_LIBRARY } from "./app/web/static/article-bodies-next-30.js";

const paragraphs = Object.values(NEXT_30_ARTICLE_BODY_LIBRARY)
  .flatMap((sections) => sections.flatMap((section) => section.paragraphs));
const sentenceCounts = new Map();
for (const paragraph of paragraphs) {
  for (const sentence of paragraph.split(/[。！？]/u).map((item) => item.trim()).filter(Boolean)) {
    sentenceCounts.set(sentence, (sentenceCounts.get(sentence) || 0) + 1);
  }
}
const repeated = [...sentenceCounts.entries()]
  .filter(([, count]) => count > 3)
  .map(([sentence, count]) => ({ sentence, count }));
const forbiddenTemplates = [
  "這比只問",
  "尤其要回到",
  "讀這一節時，可以先把問題寫成一句生活描述",
  "先定位可觀察行為，再決定要溝通、調整或停下",
];
console.log(JSON.stringify({
  articleCount: Object.keys(NEXT_30_ARTICLE_BODY_LIBRARY).length,
  emptyParagraphs: paragraphs.filter((paragraph) => !paragraph.trim()).length,
  repeated,
  forbiddenTemplates: forbiddenTemplates.filter((phrase) => paragraphs.some((paragraph) => paragraph.includes(phrase))),
  minChars: Math.min(...Object.values(NEXT_30_ARTICLE_BODY_LIBRARY).map((sections) => sections.flatMap((section) => section.paragraphs).join("").length)),
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["articleCount"] == 30
    assert data["emptyParagraphs"] == 0
    assert data["repeated"] == []
    assert data["forbiddenTemplates"] == []
    assert data["minChars"] >= 400


def test_scale_44_voice_does_not_share_full_sentence_templates() -> None:
    script = """
import { SCALE_44_ARTICLE_BODY_LIBRARY } from "./app/web/static/article-bodies-scale-44.js";

const paragraphs = Object.values(SCALE_44_ARTICLE_BODY_LIBRARY)
  .flatMap((sections) => sections.flatMap((section) => section.paragraphs));
const sentenceCounts = new Map();
for (const paragraph of paragraphs) {
  for (const sentence of paragraph.split(/[。！？]/u).map((item) => item.trim()).filter((item) => item.length >= 18)) {
    sentenceCounts.set(sentence, (sentenceCounts.get(sentence) || 0) + 1);
  }
}
const repeated = [...sentenceCounts.entries()]
  .filter(([, count]) => count > 3)
  .map(([sentence, count]) => ({ sentence, count }));
const forbiddenTemplates = [
  "它比較像把當下狀態照亮",
  "正位不等於好消息",
  "它不只是反過來變壞",
  "如果逆位讓你覺得不安",
  "比較實際的讀法，是把牌義拆成三個問題",
  "公開文章只能整理通用牌義",
  "如果你正在焦慮，先把牌義當成整理問題的工具",
];
console.log(JSON.stringify({
  articleCount: Object.keys(SCALE_44_ARTICLE_BODY_LIBRARY).length,
  emptyParagraphs: paragraphs.filter((paragraph) => !paragraph.trim()).length,
  repeated,
  forbiddenTemplates: forbiddenTemplates.filter((phrase) => paragraphs.some((paragraph) => paragraph.includes(phrase))),
  minChars: Math.min(...Object.values(SCALE_44_ARTICLE_BODY_LIBRARY).map((sections) => sections.flatMap((section) => section.paragraphs).join("").length)),
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["articleCount"] == 44
    assert data["emptyParagraphs"] == 0
    assert data["repeated"] == []
    assert data["forbiddenTemplates"] == []
    assert data["minChars"] >= 700


def test_tarot_completion_covers_all_78_cards_with_custom_bodies() -> None:
    script = """
import {
  auditArticleVoice,
  getArticlePath,
  listArticleRecords,
} from "./app/web/static/article-registry.js";
import { buildArticleContent } from "./app/web/static/article-meta.js";
import { TAROT_COMPLETION_4_ARTICLE_BODY_LIBRARY } from "./app/web/static/article-bodies-tarot-completion-4.js";

const tarotCards = listArticleRecords().filter((article) => article.id.startsWith("TAROT-") && !article.id.startsWith("TAROT-BASE-"));
const completionCards = tarotCards.filter((article) => [
  "TAROT-PENTACLES-10",
  "TAROT-PENTACLES-PAGE",
  "TAROT-PENTACLES-KNIGHT",
  "TAROT-PENTACLES-QUEEN",
].includes(article.id));
const paragraphs = Object.values(TAROT_COMPLETION_4_ARTICLE_BODY_LIBRARY)
  .flatMap((sections) => sections.flatMap((section) => section.paragraphs));
const sentenceCounts = new Map();
for (const paragraph of paragraphs) {
  for (const sentence of paragraph.split(/[。！？]/u).map((item) => item.trim()).filter((item) => item.length >= 18)) {
    sentenceCounts.set(sentence, (sentenceCounts.get(sentence) || 0) + 1);
  }
}
const rendered = completionCards.map((article) => {
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  const bodyText = content.bodySections.flatMap((section) => section.paragraphs).join("");
  return {
    id: article.id,
    path: getArticlePath(article),
    bodyLength: [...bodyText].length,
    firstHeading: content.bodySections[0]?.heading || "",
    faqCount: content.faq.length,
    recordPublished: article.published,
    recordUpdated: article.updated,
    policyPublished: article.publicationPolicy?.published || article.published,
    policyModified: article.publicationPolicy?.modified || article.updated,
    published: content.published,
    updated: content.updated,
    voice: auditArticleVoice(article).status,
  };
});
console.log(JSON.stringify({
  tarotCardCount: tarotCards.length,
  customBodyCount: Object.keys(TAROT_COMPLETION_4_ARTICLE_BODY_LIBRARY).length,
  repeatedSentences: [...sentenceCounts.entries()].filter(([, count]) => count > 3),
  forbiddenTemplates: ["全面解析", "深度解析", "總而言之", "值得注意的是", "通常不是想背牌義"]
    .filter((phrase) => paragraphs.some((paragraph) => paragraph.includes(phrase))),
  rendered,
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["tarotCardCount"] == 78
    assert data["customBodyCount"] == 4
    assert data["repeatedSentences"] == []
    assert data["forbiddenTemplates"] == []
    assert len(data["rendered"]) == 4
    for article in data["rendered"]:
        assert article["path"].startswith("/articles/tarot/tarot-00")
        assert article["bodyLength"] >= 1300, article
        assert "牌面" in article["firstHeading"], article
        assert 3 <= article["faqCount"] <= 5, article
        assert article["recordPublished"] == ARTICLE_TAROT_COMPLETION_DATE, article
        assert article["published"] == ARTICLE_TAROT_COMPLETION_DATE, article
        assert article["published"] == article["policyPublished"], article
        assert article["updated"] == article["recordUpdated"], article
        assert article["updated"] == article["policyModified"], article
        assert article["voice"] == "pass", article


def test_tarot_card_face_batch_covers_major_wands_and_cups_without_templates() -> None:
    script = """
import { TAROT_CARD_FACE_50_LIBRARY } from "./app/web/static/article-card-face-50.js";
import { buildArticleContent } from "./app/web/static/article-meta.js";
import { getArticlePath, listArticleRecords } from "./app/web/static/article-registry.js";

const targetArticles = listArticleRecords().filter((article) =>
  article.id.startsWith("TAROT-M")
  || article.id.startsWith("TAROT-WANDS-")
  || article.id.startsWith("TAROT-CUPS-")
);
const paragraphs = Object.values(TAROT_CARD_FACE_50_LIBRARY)
  .flatMap((sections) => sections.flatMap((section) => section.paragraphs));
const sentenceCounts = new Map();
for (const paragraph of paragraphs) {
  for (const sentence of paragraph.split(/[。！？]/u).map((item) => item.trim()).filter((item) => item.length >= 18)) {
    sentenceCounts.set(sentence, (sentenceCounts.get(sentence) || 0) + 1);
  }
}
const records = targetArticles.map((article) => {
  const sections = TAROT_CARD_FACE_50_LIBRARY[article.slug] || [];
  const addonText = sections.flatMap((section) => section.paragraphs).join("");
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  return {
    id: article.id,
    slug: article.slug,
    sectionCount: sections.length,
    addonLength: [...addonText].length,
    hasCardFaceHeading: sections.some((section) => section.heading.includes("牌面")),
    renderedCardFaceHeading: content.bodySections.some((section) => section.heading.includes("牌面")),
  };
});
console.log(JSON.stringify({
  targetCount: targetArticles.length,
  libraryCount: Object.keys(TAROT_CARD_FACE_50_LIBRARY).length,
  emptyParagraphCount: paragraphs.filter((paragraph) => !paragraph.trim()).length,
  repeatedSentences: [...sentenceCounts.entries()].filter(([, count]) => count > 3),
  forbiddenTemplates: [
    "全面解析", "深度解析", "總而言之", "值得注意的是", "通常不是想背牌義",
    "牌面不是要你", "這張牌不是在說", "如果你看到這張牌",
  ].filter((phrase) => paragraphs.some((paragraph) => paragraph.includes(phrase))),
  records,
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["targetCount"] == 50
    assert data["libraryCount"] == 50
    assert data["emptyParagraphCount"] == 0
    assert data["repeatedSentences"] == []
    assert data["forbiddenTemplates"] == []
    for record in data["records"]:
        assert record["sectionCount"] == 2, record
        assert record["addonLength"] >= 500, record
        assert record["hasCardFaceHeading"], record
        assert record["renderedCardFaceHeading"], record


def test_expansion_50_adds_unique_publishable_articles() -> None:
    script = f"""
import {{ EXPANSION_50_ARTICLE_BODY_LIBRARY, EXPANSION_50_ARTICLE_RECORDS }} from "./app/web/static/article-expansion-50.js";
import {{ buildArticleContent, getActiveArticleBodyOverride }} from "./app/web/static/article-meta.js";
import {{ getArticlePath, listArticleRecords }} from "./app/web/static/article-registry.js";

const expectedPaths = new Set({json.dumps(EXPANSION_50_PUBLIC_ARTICLE_PATHS)});
const allArticles = listArticleRecords();
const expansion = allArticles.filter((article) => expectedPaths.has(getArticlePath(article)));
const paragraphs = Object.values(EXPANSION_50_ARTICLE_BODY_LIBRARY)
  .flatMap((sections) => sections.flatMap((section) => section.paragraphs));
const sentenceCounts = new Map();
for (const paragraph of paragraphs) {{
  for (const sentence of paragraph.split(/[。！？]/u).map((item) => item.trim()).filter((item) => item.length >= 18)) {{
    sentenceCounts.set(sentence, (sentenceCounts.get(sentence) || 0) + 1);
  }}
}}
const rendered = expansion.map((article) => {{
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  const bodyText = content.bodySections.flatMap((section) => section.paragraphs).join("");
  const rewrite = getActiveArticleBodyOverride(article);
  return {{
    path: getArticlePath(article),
    bodyLength: [...bodyText].length,
    sectionCount: content.bodySections.length,
    expectedSectionCount: rewrite?.length || 4,
    bodyMatchesRewrite: !rewrite || JSON.stringify(content.bodySections) === JSON.stringify(rewrite),
    faqCount: content.faq.length,
    published: content.published,
    updated: content.updated,
    registryUpdated: article.updated,
    voice: article.description.length >= 50 && /不|不能|無法/.test(`${{article.description}}${{article.answer}}`),
  }};
}});
console.log(JSON.stringify({{
  totalCount: allArticles.length,
  recordCount: EXPANSION_50_ARTICLE_RECORDS.length,
  bodyCount: Object.keys(EXPANSION_50_ARTICLE_BODY_LIBRARY).length,
  expansionCount: expansion.length,
  uniquePaths: new Set(expansion.map(getArticlePath)).size,
  uniqueTitles: new Set(expansion.map((article) => article.title)).size,
  missingPaths: [...expectedPaths].filter((path) => !expansion.some((article) => getArticlePath(article) === path)),
  repeatedSentences: [...sentenceCounts.entries()].filter(([, count]) => count > 3),
  forbiddenTemplates: ["全面解析", "深度解析", "總而言之", "值得注意的是", "不可或缺", "賦能", "保證", "注定"]
    .filter((phrase) => paragraphs.some((paragraph) => paragraph.includes(phrase))),
  rendered,
}}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert len(EXPANSION_50_PUBLIC_ARTICLE_PATHS) == 50
    assert data["totalCount"] >= 179
    assert data["recordCount"] == 50
    assert data["bodyCount"] == 50
    assert data["expansionCount"] == 50
    assert data["uniquePaths"] == 50
    assert data["uniqueTitles"] == 50
    assert data["missingPaths"] == []
    assert data["repeatedSentences"] == []
    assert data["forbiddenTemplates"] == []
    for article in data["rendered"]:
        assert article["bodyLength"] >= 650, article
        assert article["sectionCount"] == article["expectedSectionCount"], article
        assert article["bodyMatchesRewrite"], article
        assert 3 <= article["faqCount"] <= 5, article
        assert article["published"] == ARTICLE_TAROT_COMPLETION_DATE, article
        assert article["updated"] == article["registryUpdated"], article
        assert article["updated"] >= article["published"], article
        assert article["voice"], article


def test_rewrite_policy_override_is_shared_by_registry_lookup_and_rendering() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";
import { getArticlePath, getArticleRecord, listArticleRecords } from "./app/web/static/article-registry.js";

const listed = listArticleRecords().find((article) => article.id === "THEME-LIFE-01");
const resolved = getArticleRecord(listed.articleCategory || listed.product, listed.urlSlug);
const rendered = buildArticleContent(getArticlePath(listed), "https://www.mysticpantheon.com");
console.log(JSON.stringify({
  listedUpdated: listed.updated,
  resolvedUpdated: resolved.updated,
  renderedUpdated: rendered.updated,
  listedPolicyModified: listed.publicationPolicy.modified,
  resolvedPolicyModified: resolved.publicationPolicy.modified,
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["resolvedUpdated"] == data["listedUpdated"]
    assert data["renderedUpdated"] == data["listedUpdated"]
    assert data["resolvedPolicyModified"] == data["listedPolicyModified"]


def test_expansion_50c_adds_parallel_card_articles() -> None:
    script = f"""
import {{ EXPANSION_50C_MBTI_ARTICLE_RECORDS, EXPANSION_50C_MBTI_ARTICLE_BODY_LIBRARY }} from "./app/web/static/article-expansion-50c-mbti.js";
import {{ EXPANSION_50C_ASTRO_ARTICLE_RECORDS, EXPANSION_50C_ASTRO_ARTICLE_BODY_LIBRARY }} from "./app/web/static/article-expansion-50c-astro.js";
import {{ EXPANSION_50C_FORTUNE_ARTICLE_RECORDS, EXPANSION_50C_FORTUNE_ARTICLE_BODY_LIBRARY }} from "./app/web/static/article-expansion-50c-fortune.js";
import {{ buildArticleContent, getActiveArticleBodyOverride }} from "./app/web/static/article-meta.js";
import {{ getArticlePath, listArticleRecords }} from "./app/web/static/article-registry.js";

const expectedPaths = new Set({json.dumps(EXPANSION_50C_PUBLIC_ARTICLE_PATHS)});
const records = [
  ...EXPANSION_50C_MBTI_ARTICLE_RECORDS,
  ...EXPANSION_50C_ASTRO_ARTICLE_RECORDS,
  ...EXPANSION_50C_FORTUNE_ARTICLE_RECORDS,
];
const libraries = [
  EXPANSION_50C_MBTI_ARTICLE_BODY_LIBRARY,
  EXPANSION_50C_ASTRO_ARTICLE_BODY_LIBRARY,
  EXPANSION_50C_FORTUNE_ARTICLE_BODY_LIBRARY,
];
const bodies = Object.assign({{}}, ...libraries);
const paragraphs = Object.values(bodies).flatMap((sections) => sections.flatMap((section) => section.paragraphs));
const sentenceCounts = new Map();
for (const paragraph of paragraphs) {{
  for (const sentence of paragraph.split(/[。！？]/u).map((item) => item.trim()).filter((item) => item.length >= 18)) {{
    sentenceCounts.set(sentence, (sentenceCounts.get(sentence) || 0) + 1);
  }}
}}
const allArticles = listArticleRecords();
const expansion = allArticles.filter((article) => expectedPaths.has(getArticlePath(article)));
const rendered = expansion.map((article) => {{
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  const bodyText = content.bodySections.flatMap((section) => section.paragraphs).join("");
  const rewrite = getActiveArticleBodyOverride(article);
  return {{
    path: getArticlePath(article),
    bodyLength: [...bodyText].length,
    sectionCount: content.bodySections.length,
    expectedSectionCount: rewrite?.length || 4,
    bodyMatchesRewrite: !rewrite || JSON.stringify(content.bodySections) === JSON.stringify(rewrite),
    faqCount: content.faq.length,
    published: content.published,
    updated: content.updated,
    registryUpdated: article.updated,
    hasBoundary: /不|不能|無法/.test(`${{article.description}}${{article.answer}}${{bodyText}}`),
  }};
}});
console.log(JSON.stringify({{
  totalCount: allArticles.length,
  recordCount: records.length,
  bodyCount: Object.keys(bodies).length,
  expansionCount: expansion.length,
  uniqueSerials: new Set(records.map((record) => record.serial)).size,
  uniqueSlugs: new Set(records.map((record) => record.slug)).size,
  uniqueTitles: new Set(records.map((record) => record.title)).size,
  missingPaths: [...expectedPaths].filter((path) => !expansion.some((article) => getArticlePath(article) === path)),
  repeatedSentences: [...sentenceCounts.entries()].filter(([, count]) => count > 3),
  forbiddenTemplates: ["全面解析", "深度解析", "總而言之", "值得注意的是", "不可或缺", "賦能", "必看", "一定", "保證", "注定", "入口"]
    .filter((phrase) => paragraphs.some((paragraph) => paragraph.includes(phrase))),
  rendered,
}}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert len(EXPANSION_50C_PUBLIC_ARTICLE_PATHS) == 50
    assert data["totalCount"] == len(PUBLIC_ARTICLE_PATHS)
    assert data["recordCount"] == 50
    assert data["bodyCount"] == 50
    assert data["expansionCount"] == 50
    assert data["uniqueSerials"] == 50
    assert data["uniqueSlugs"] == 50
    assert data["uniqueTitles"] == 50
    assert data["missingPaths"] == []
    assert data["repeatedSentences"] == []
    assert data["forbiddenTemplates"] == []
    for article in data["rendered"]:
        assert article["bodyLength"] >= 650, article
        assert article["sectionCount"] == article["expectedSectionCount"], article
        assert article["bodyMatchesRewrite"], article
        assert 3 <= article["faqCount"] <= 5, article
        assert article["published"] == ARTICLE_TAROT_COMPLETION_DATE, article
        assert article["updated"] == article["registryUpdated"], article
        assert article["updated"] >= article["published"], article
        assert article["hasBoundary"], article


def test_expansion_50d_adds_reviewed_articles() -> None:
    script = f"""
import {{ EXPANSION_50D_MBTI_ARTICLE_RECORDS, EXPANSION_50D_MBTI_ARTICLE_BODY_LIBRARY }} from "./app/web/static/article-expansion-50d-mbti.js";
import {{ EXPANSION_50D_ASTRO_ARTICLE_RECORDS, EXPANSION_50D_ASTRO_ARTICLE_BODY_LIBRARY }} from "./app/web/static/article-expansion-50d-astro.js";
import {{ EXPANSION_50D_FORTUNE_ARTICLE_RECORDS, EXPANSION_50D_FORTUNE_ARTICLE_BODY_LIBRARY }} from "./app/web/static/article-expansion-50d-fortune.js";
import {{ buildArticleContent }} from "./app/web/static/article-meta.js";
import {{ getArticlePath, listArticleRecords }} from "./app/web/static/article-registry.js";

const expectedPaths = new Set({json.dumps(EXPANSION_50D_PUBLIC_ARTICLE_PATHS)});
const records = [
  ...EXPANSION_50D_MBTI_ARTICLE_RECORDS,
  ...EXPANSION_50D_ASTRO_ARTICLE_RECORDS,
  ...EXPANSION_50D_FORTUNE_ARTICLE_RECORDS,
];
const bodies = Object.assign({{}},
  EXPANSION_50D_MBTI_ARTICLE_BODY_LIBRARY,
  EXPANSION_50D_ASTRO_ARTICLE_BODY_LIBRARY,
  EXPANSION_50D_FORTUNE_ARTICLE_BODY_LIBRARY,
);
const paragraphs = Object.values(bodies).flatMap((sections) => sections.flatMap((section) => section.paragraphs));
const sentenceCounts = new Map();
for (const paragraph of paragraphs) {{
  for (const sentence of paragraph.split(/[。！？]/u).map((item) => item.trim()).filter((item) => item.length >= 18)) {{
    sentenceCounts.set(sentence, (sentenceCounts.get(sentence) || 0) + 1);
  }}
}}
const allArticles = listArticleRecords();
const expansion = allArticles.filter((article) => expectedPaths.has(getArticlePath(article)));
const rendered = expansion.map((article) => {{
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  const sourceBody = bodies[article.slug];
  return {{
    path: getArticlePath(article),
    bodyLength: [...content.bodySections.flatMap((section) => section.paragraphs).join("")].length,
    sourceSectionCount: sourceBody.length,
    renderedSectionCount: content.bodySections.length,
    bodyMatchesSource: JSON.stringify(content.bodySections) === JSON.stringify(sourceBody),
    faqCount: content.faq.length,
    published: content.published,
    updated: content.updated,
  }};
}});
console.log(JSON.stringify({{
  totalCount: allArticles.length,
  recordCount: records.length,
  bodyCount: Object.keys(bodies).length,
  expansionCount: expansion.length,
  uniqueIds: new Set(records.map((record) => record.id)).size,
  uniqueSerials: new Set(records.map((record) => record.serial)).size,
  uniqueSlugs: new Set(records.map((record) => record.slug)).size,
  uniqueTitles: new Set(records.map((record) => record.title)).size,
  missingPaths: [...expectedPaths].filter((path) => !expansion.some((article) => getArticlePath(article) === path)),
  repeatedSentences: [...sentenceCounts.entries()].filter(([, count]) => count > 3),
  sourceSectionCounts: [...new Set(Object.values(bodies).map((sections) => sections.length))],
  forbiddenTemplates: ["全面解析", "深度解析", "總而言之", "值得注意的是", "不可或缺", "賦能", "必看", "一定", "保證", "注定"]
    .filter((phrase) => paragraphs.some((paragraph) => paragraph.includes(phrase))),
  rendered,
}}));
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], check=True, capture_output=True, text=True)
    data = json.loads(result.stdout)
    assert len(EXPANSION_50D_PUBLIC_ARTICLE_PATHS) == 50
    assert data["totalCount"] == len(PUBLIC_ARTICLE_PATHS)
    assert data["recordCount"] == data["bodyCount"] == data["expansionCount"] == 50
    assert data["uniqueIds"] == data["uniqueSerials"] == data["uniqueSlugs"] == data["uniqueTitles"] == 50
    assert data["missingPaths"] == []
    assert data["repeatedSentences"] == []
    assert data["forbiddenTemplates"] == []
    assert data["sourceSectionCounts"] == [4]
    for article in data["rendered"]:
        assert article["bodyLength"] >= 650, article
        assert article["sourceSectionCount"] == 4, article
        expected_rendered_sections = 4 if article["bodyMatchesSource"] else 5
        assert article["renderedSectionCount"] == expected_rendered_sections, article
        assert 3 <= article["faqCount"] <= 5, article
        assert article["published"] == ARTICLE_TAROT_COMPLETION_DATE, article
        assert article["updated"] >= article["published"], article


def _assert_expansion_50e_article_shape(
    article: dict[str, object],
    rewrite_profile: dict[str, object],
) -> None:
    rewrite_body = rewrite_profile["body_characters"]
    rewrite_sections = rewrite_profile["body_sections"]
    assert isinstance(rewrite_body, dict)
    assert isinstance(rewrite_sections, dict)
    assert article["sourceSectionCount"] == 4, article
    if article["bodyMatchesSource"]:
        assert 800 <= article["bodyLength"] <= 1400, article
        assert article["renderedSectionCount"] == 4, article
        return
    assert article["changeType"] == "substantive_rewrite", article
    assert (
        rewrite_body["minimum"]
        <= article["bodyLength"]
        <= rewrite_body["maximum"]
    ), article
    assert (
        rewrite_sections["minimum"]
        <= article["renderedSectionCount"]
        <= rewrite_sections["maximum"]
    ), article


def test_expansion_50e_untouched_legacy_shape_remains_required() -> None:
    rewrite_profile = pipeline.publication_presentation_profile(
        "rewrite_existing_body"
    )
    invalid_legacy = {
        "sourceSectionCount": 4,
        "bodyMatchesSource": True,
        "bodyLength": 1401,
        "renderedSectionCount": 4,
        "changeType": None,
    }

    with pytest.raises(AssertionError):
        _assert_expansion_50e_article_shape(invalid_legacy, rewrite_profile)


def test_expansion_50e_canonical_substantive_rewrite_shape_is_accepted() -> None:
    rewrite_profile = pipeline.publication_presentation_profile(
        "rewrite_existing_body"
    )
    canonical_rewrite = {
        "sourceSectionCount": 4,
        "bodyMatchesSource": False,
        "bodyLength": 1548,
        "renderedSectionCount": 5,
        "changeType": "substantive_rewrite",
    }

    _assert_expansion_50e_article_shape(canonical_rewrite, rewrite_profile)


def test_expansion_50e_adds_fifty_unique_full_articles() -> None:
    rewrite_profile = pipeline.publication_presentation_profile(
        "rewrite_existing_body"
    )
    script = f"""
import {{ EXPANSION_50E_ASTRO_ARTICLE_RECORDS as records, EXPANSION_50E_ASTRO_ARTICLE_BODY_LIBRARY as bodies }} from "./app/web/static/article-expansion-50e-astro.js";
import {{ buildArticleContent }} from "./app/web/static/article-meta.js";
import {{ getArticlePath, listArticleRecords }} from "./app/web/static/article-registry.js";

const expectedPaths = new Set({json.dumps(EXPANSION_50E_PUBLIC_ARTICLE_PATHS)});
const allArticles = listArticleRecords();
const batch = allArticles.filter((article) => expectedPaths.has(getArticlePath(article)));
const paragraphs = Object.values(bodies).flatMap((sections) => sections.flatMap((section) => section.paragraphs));
const sentenceCounts = new Map();
for (const paragraph of paragraphs) {{
  for (const sentence of paragraph.split(/[。！？]/u).map((item) => item.trim()).filter((item) => item.length >= 18)) {{
    sentenceCounts.set(sentence, (sentenceCounts.get(sentence) || 0) + 1);
  }}
}}
const rendered = batch.map((article) => {{
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  const sourceBody = bodies[article.slug];
  return {{
    path: getArticlePath(article),
    bodyLength: [...content.bodySections.flatMap((section) => section.paragraphs).join("")].length,
    sourceSectionCount: sourceBody.length,
    renderedSectionCount: content.bodySections.length,
    bodyMatchesSource: JSON.stringify(content.bodySections) === JSON.stringify(sourceBody),
    changeType: article.publicationPolicy?.changeType || null,
    faqCount: content.faq.length,
    published: content.published,
    updated: content.updated,
  }};
}});
console.log(JSON.stringify({{
  totalCount: allArticles.length,
  recordCount: records.length,
  bodyCount: Object.keys(bodies).length,
  batchCount: batch.length,
  uniqueIds: new Set(records.map((record) => record.id)).size,
  uniqueSerials: new Set(records.map((record) => record.serial)).size,
  uniqueSlugs: new Set(records.map((record) => record.slug)).size,
  uniqueTitles: new Set(records.map((record) => record.title)).size,
  missingPaths: [...expectedPaths].filter((path) => !batch.some((article) => getArticlePath(article) === path)),
  repeatedSentences: [...sentenceCounts.entries()].filter(([, count]) => count > 3),
  forbiddenTemplates: ["全面解析", "深度解析", "總而言之", "值得注意的是", "不可或缺", "賦能", "必看", "注定"]
    .filter((phrase) => paragraphs.some((paragraph) => paragraph.includes(phrase))),
  rendered,
}}));
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], check=True, capture_output=True, text=True)
    data = json.loads(result.stdout)

    assert len(EXPANSION_50E_PUBLIC_ARTICLE_PATHS) == 50
    assert data["totalCount"] == len(PUBLIC_ARTICLE_PATHS)
    assert data["recordCount"] == 50
    assert data["bodyCount"] == 50
    assert data["batchCount"] == 50
    assert data["uniqueIds"] == 50
    assert data["uniqueSerials"] == 50
    assert data["uniqueSlugs"] == 50
    assert data["uniqueTitles"] == 50
    assert data["missingPaths"] == []
    assert data["repeatedSentences"] == []
    assert data["forbiddenTemplates"] == []
    for article in data["rendered"]:
        _assert_expansion_50e_article_shape(article, rewrite_profile)
        assert 4 <= article["faqCount"] <= 5, article
        assert article["published"] == "2026-07-19", article
        assert article["updated"] >= article["published"], article


def test_agy_v1_adds_only_approved_full_standard_articles() -> None:
    script = f"""
import {{ buildArticleContent }} from "./app/web/static/article-meta.js";
import {{ getArticlePath, listArticleRecords }} from "./app/web/static/article-registry.js";

const expectedPaths = new Set({json.dumps(AGY_V1_PUBLIC_ARTICLE_PATHS)});
const records = listArticleRecords().filter((article) => expectedPaths.has(getArticlePath(article)));
const rendered = records.map((article) => {{
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  return {{
    id: article.id,
    path: getArticlePath(article),
    bodyLength: [...content.bodySections.flatMap((section) => section.paragraphs).join("")].length,
    sectionCount: content.bodySections.length,
    paragraphCounts: content.bodySections.map((section) => section.paragraphs.length),
    faqCount: content.faq.length,
    published: content.published,
    updated: content.updated,
  }};
}});
console.log(JSON.stringify(rendered));
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], check=True, capture_output=True, text=True)
    rendered = json.loads(result.stdout)

    assert len(AGY_V1_PUBLIC_ARTICLE_PATHS) == 8
    assert len(rendered) == 8
    assert {article["path"] for article in rendered} == set(AGY_V1_PUBLIC_ARTICLE_PATHS)
    assert len({article["id"] for article in rendered}) == 8
    for article in rendered:
        assert 1300 <= article["bodyLength"] <= 2000, article
        assert article["sectionCount"] == 5, article
        assert article["paragraphCounts"] == [3, 3, 3, 3, 3], article
        assert 3 <= article["faqCount"] <= 5, article
        assert article["published"] == "2026-07-18", article
        assert article["updated"] >= article["published"], article


def test_agy_asc_batch_02_adds_only_approved_full_standard_articles() -> None:
    script = f"""
import {{ buildArticleContent }} from "./app/web/static/article-meta.js";
import {{ getArticlePath, listArticleRecords }} from "./app/web/static/article-registry.js";

const expectedPaths = new Set({json.dumps(AGY_ASC_BATCH_02_PUBLIC_ARTICLE_PATHS)});
const records = listArticleRecords().filter((article) => expectedPaths.has(getArticlePath(article)));
const rendered = records.map((article) => {{
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  return {{
    id: article.id,
    path: getArticlePath(article),
    bodyLength: [...content.bodySections.flatMap((section) => section.paragraphs).join("")].length,
    sectionCount: content.bodySections.length,
    paragraphCounts: content.bodySections.map((section) => section.paragraphs.length),
    faqCount: content.faq.length,
    published: content.published,
    updated: content.updated,
  }};
}});
console.log(JSON.stringify(rendered));
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], check=True, capture_output=True, text=True)
    rendered = json.loads(result.stdout)

    assert len(AGY_ASC_BATCH_02_PUBLIC_ARTICLE_PATHS) == 5
    assert len(rendered) == 5
    assert {article["path"] for article in rendered} == set(AGY_ASC_BATCH_02_PUBLIC_ARTICLE_PATHS)
    assert len({article["id"] for article in rendered}) == 5
    for article in rendered:
        assert 1300 <= article["bodyLength"] <= 2000, article
        assert article["sectionCount"] == 5, article
        assert article["paragraphCounts"] == [3, 3, 3, 3, 3], article
        assert 3 <= article["faqCount"] <= 5, article
        assert article["published"] == "2026-07-18", article
        assert article["updated"] >= article["published"], article


def test_agy_asc_venus_batch_03_adds_only_approved_full_standard_articles() -> None:
    script = f"""
import {{ buildArticleContent }} from "./app/web/static/article-meta.js";
import {{ getArticlePath, listArticleRecords }} from "./app/web/static/article-registry.js";

const expectedPaths = new Set({json.dumps(AGY_ASC_VENUS_BATCH_03_PUBLIC_ARTICLE_PATHS)});
const records = listArticleRecords().filter((article) => expectedPaths.has(getArticlePath(article)));
const rendered = records.map((article) => {{
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  return {{
    id: article.id,
    path: getArticlePath(article),
    bodyLength: [...content.bodySections.flatMap((section) => section.paragraphs).join("")].length,
    sectionCount: content.bodySections.length,
    paragraphCounts: content.bodySections.map((section) => section.paragraphs.length),
    faqCount: content.faq.length,
    published: content.published,
    updated: content.updated,
  }};
}});
console.log(JSON.stringify(rendered));
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], check=True, capture_output=True, text=True)
    rendered = json.loads(result.stdout)

    assert len(AGY_ASC_VENUS_BATCH_03_PUBLIC_ARTICLE_PATHS) == 5
    assert len(rendered) == 5
    assert {article["path"] for article in rendered} == set(AGY_ASC_VENUS_BATCH_03_PUBLIC_ARTICLE_PATHS)
    assert len({article["id"] for article in rendered}) == 5
    for article in rendered:
        assert 1300 <= article["bodyLength"] <= 2000, article
        assert article["sectionCount"] == 5, article
        assert article["paragraphCounts"] == [3, 3, 3, 3, 3], article
        assert 3 <= article["faqCount"] <= 5, article
        assert article["published"] == "2026-07-18", article
        assert article["updated"] >= article["published"], article


def test_agy_venus_batch_04_adds_only_approved_full_standard_articles() -> None:
    script = f"""
import {{ buildArticleContent }} from "./app/web/static/article-meta.js";
import {{ getArticlePath, listArticleRecords }} from "./app/web/static/article-registry.js";

const expectedPaths = new Set({json.dumps(AGY_VENUS_BATCH_04_PUBLIC_ARTICLE_PATHS)});
const records = listArticleRecords().filter((article) => expectedPaths.has(getArticlePath(article)));
const rendered = records.map((article) => {{
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com");
  return {{
    id: article.id,
    path: getArticlePath(article),
    bodyLength: [...content.bodySections.flatMap((section) => section.paragraphs).join("")].length,
    sectionCount: content.bodySections.length,
    paragraphCounts: content.bodySections.map((section) => section.paragraphs.length),
    faqCount: content.faq.length,
    published: content.published,
    updated: content.updated,
  }};
}});
console.log(JSON.stringify(rendered));
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], check=True, capture_output=True, text=True)
    rendered = json.loads(result.stdout)

    assert len(AGY_VENUS_BATCH_04_PUBLIC_ARTICLE_PATHS) == 5
    assert len(rendered) == 5
    assert {article["path"] for article in rendered} == set(AGY_VENUS_BATCH_04_PUBLIC_ARTICLE_PATHS)
    assert len({article["id"] for article in rendered}) == 5
    for article in rendered:
        assert 1300 <= article["bodyLength"] <= 2000, article
        assert article["sectionCount"] == 5, article
        assert article["paragraphCounts"] == [3, 3, 3, 3, 3], article
        assert 3 <= article["faqCount"] <= 5, article
        assert article["published"] == "2026-07-18", article
        assert article["updated"] >= article["published"], article


def test_initial_31_voice_covers_every_legacy_article_without_batch_templates() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";
import { INITIAL_31_ARTICLE_BODY_LIBRARY } from "./app/web/static/article-bodies-initial-31.js";
import { getArticlePath, listArticleRecords } from "./app/web/static/article-registry.js";

const records = listArticleRecords().filter((article) =>
  /^personality-000[1-8]$/.test(article.urlSlug)
  || /^tarot-000[1-8]$/.test(article.urlSlug)
  || /^fortune-000[1-6]$/.test(article.urlSlug)
  || /^astrology-000[1-4]$/.test(article.urlSlug)
  || /^(love|career|interpersonal|wealth|life-direction)-0001$/.test(article.urlSlug)
);
const paragraphs = Object.values(INITIAL_31_ARTICLE_BODY_LIBRARY)
  .flatMap((sections) => sections.flatMap((section) => section.paragraphs));
const sentenceCounts = new Map();
for (const paragraph of paragraphs) {
  for (const sentence of paragraph.split(/[。！？]/u).map((item) => item.trim()).filter((item) => item.length >= 18)) {
    sentenceCounts.set(sentence, (sentenceCounts.get(sentence) || 0) + 1);
  }
}
const repeated = [...sentenceCounts.entries()]
  .filter(([, count]) => count > 3)
  .map(([sentence, count]) => ({ sentence, count }));
const forbiddenTemplates = [
  "通常不是想背牌義",
  "不能替任何人下結論",
  "正位不等於好消息",
  "全面解析",
  "深度解析",
];
const coverage = records.map((article) => {
  const content = buildArticleContent(getArticlePath(article), "https://www.mysticpantheon.com", {});
  return {
    slug: article.slug,
    hasLibrary: Boolean(INITIAL_31_ARTICLE_BODY_LIBRARY[article.slug]),
    hasReaderBody: content.bodySections.length >= 3
      && content.bodySections.every((section) =>
        typeof section.heading === "string"
        && section.heading.trim()
        && Array.isArray(section.paragraphs)
        && section.paragraphs.length >= 2
      ),
  };
});
console.log(JSON.stringify({
  recordCount: records.length,
  libraryCount: Object.keys(INITIAL_31_ARTICLE_BODY_LIBRARY).length,
  emptyParagraphs: paragraphs.filter((paragraph) => !paragraph.trim()).length,
  repeated,
  forbiddenTemplates: forbiddenTemplates.filter((phrase) => paragraphs.some((paragraph) => paragraph.includes(phrase))),
  missing: coverage.filter((item) => !item.hasLibrary || !item.hasReaderBody),
  minChars: Math.min(...Object.values(INITIAL_31_ARTICLE_BODY_LIBRARY).map((sections) => sections.flatMap((section) => section.paragraphs).join("").length)),
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["recordCount"] == 31
    assert data["libraryCount"] == 31
    assert data["emptyParagraphs"] == 0
    assert data["repeated"] == []
    assert data["forbiddenTemplates"] == []
    assert data["missing"] == []
    assert data["minChars"] >= 300


def test_public_generated_text_does_not_leak_internal_entry_language() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";
import { getArticlePath, listArticleRecords, listTopicRecords } from "./app/web/static/article-registry.js";

const paths = [
  "/articles",
  "/articles/personality",
  "/articles/tarot",
  "/articles/fortune",
  "/articles/astro",
  ...listArticleRecords().map(getArticlePath),
  ...listTopicRecords().map((topic) => topic.href),
];
const forbidden = [
  "入口",
  "文章即可",
  "讀文章即可",
  "哪個入口",
  "從哪個入口開始",
  "文章入口",
  "人生方向入口",
  "五大主題文章",
  "公開文章負責",
  "公開文章的任務",
  "標籤頁",
  "集結頁",
  "工具課",
];
const records = paths.map((path) => {
  const content = buildArticleContent(path, "https://www.mysticpantheon.com", {
    author: "Pantheon 編輯部",
    updated: "2026-07-10",
  });
  const text = [
    content.title,
    content.pageTitle,
    content.description,
    content.sectionDescription,
    content.answer,
    ...(content.bodySections || []).flatMap((section) => [
      section.heading,
      ...(section.paragraphs || []),
      ...(section.links || []).flatMap((link) => [link.label, link.kind]),
    ]),
    ...(content.faq || []).flatMap((item) => [item.question, item.answer]),
    ...(content.relatedLinks || []).flatMap((link) => [link.label, link.kind]),
    ...(content.displayTagLinks || []).map((tag) => tag.label),
  ].filter(Boolean).join("\\n");
  return {
    path,
    hits: forbidden.filter((phrase) => text.includes(phrase)),
  };
}).filter((record) => record.hits.length);
console.log(JSON.stringify(records));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(result.stdout) == []


def test_unknown_article_slug_redirects_to_product_hub() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";
const content = buildArticleContent("/articles/astro/12-zodiac-signs", "https://www.mysticpantheon.com", {
  author: "Pantheon 編輯部",
  updated: "2026-07-10",
});
console.log(JSON.stringify(content));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(result.stdout) == {"redirectTo": "/articles/astro"}


def test_locale_article_runtime_uses_translation_records_and_fails_closed() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";

const origin = "https://www.mysticpantheon.com";
const defaults = {
  author: "Pantheon 編輯部",
  updated: "2026-07-26",
};

const en = buildArticleContent("/en/articles/astrology/astrology-0181", origin, defaults);
const ja = buildArticleContent("/ja/articles/astrology/astrology-0181", origin, defaults);
const ko = buildArticleContent("/ko/articles/astrology/astrology-0181", origin, defaults);
const zh = buildArticleContent("/articles/astrology/astrology-0181", origin, defaults);
const missing = buildArticleContent("/en/articles/astrology/astrology-0180", origin, defaults);

console.log(JSON.stringify({
  en: {
    title: en.title,
    htmlLang: en.htmlLang,
    canonicalPath: en.canonicalPath,
    sourcePath: en.sourcePath,
    localeSourcePath: en.localeSourcePath,
    answer: en.answer,
    firstHeading: en.bodySections[0]?.heading || "",
    faqQuestion: en.faq[0]?.question || "",
    author: en.author,
    languageLinks: en.languageLinks,
  },
  ja: {
    title: ja.title,
    htmlLang: ja.htmlLang,
    canonicalPath: ja.canonicalPath,
    sourcePath: ja.sourcePath,
    answer: ja.answer,
    firstHeading: ja.bodySections[0]?.heading || "",
    author: ja.author,
  },
  ko: {
    title: ko.title,
    htmlLang: ko.htmlLang,
    canonicalPath: ko.canonicalPath,
    sourcePath: ko.sourcePath,
    answer: ko.answer,
    firstHeading: ko.bodySections[0]?.heading || "",
    author: ko.author,
  },
  zh: {
    title: zh.title,
    htmlLang: zh.htmlLang,
    canonicalPath: zh.canonicalPath,
    sourcePath: zh.sourcePath,
    answer: zh.answer,
    firstHeading: zh.bodySections[0]?.heading || "",
    author: zh.author,
  },
  missing,
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["en"]["title"] == "How to Use the Midheaven for Career Positioning: Start with How You Want to Be Seen"
    assert data["en"]["htmlLang"] == "en"
    assert data["en"]["canonicalPath"] == "/en/articles/astrology/astrology-0181"
    assert data["en"]["sourcePath"] == "/articles/astrology/astrology-0181"
    assert data["en"]["localeSourcePath"] == "/articles/astrology/astrology-0181"
    assert "career positioning" in data["en"]["answer"]
    assert data["en"]["firstHeading"] == "What This Question Is Usually Asking"
    assert data["en"]["faqQuestion"] == "Can the Midheaven decide what job suits me?"
    assert data["en"]["author"] == "Pantheon Editorial Team"
    assert [item["hreflang"] for item in data["en"]["languageLinks"]] == ["zh-Hant", "en", "ja", "ko"]
    assert [item["href"] for item in data["en"]["languageLinks"]] == [
        "/articles/astrology/astrology-0181",
        "/en/articles/astrology/astrology-0181",
        "/ja/articles/astrology/astrology-0181",
        "/ko/articles/astrology/astrology-0181",
    ]
    assert data["ja"]["title"] == "MCでキャリア定位を見るには？まず「どう見られたいか」を整理する"
    assert data["ja"]["htmlLang"] == "ja"
    assert data["ja"]["canonicalPath"] == "/ja/articles/astrology/astrology-0181"
    assert data["ja"]["sourcePath"] == "/articles/astrology/astrology-0181"
    assert data["ja"]["firstHeading"] == "MCが見せてくれること"
    assert data["ja"]["author"] == "Pantheon 編集部"
    assert data["ko"]["title"] == "미드헤븐으로 커리어 포지셔닝을 보는 법: 먼저 어떻게 보이고 싶은지 정리하기"
    assert data["ko"]["htmlLang"] == "ko"
    assert data["ko"]["canonicalPath"] == "/ko/articles/astrology/astrology-0181"
    assert data["ko"]["sourcePath"] == "/articles/astrology/astrology-0181"
    assert data["ko"]["firstHeading"] == "이 질문이 보통 묻는 것"
    assert data["ko"]["author"] == "Pantheon 편집팀"
    assert data["zh"]["title"] == "天頂星座職涯定位怎麼看？整理被看見的方式"
    assert data["zh"]["htmlLang"] == "zh-Hant"
    assert data["zh"]["canonicalPath"] == "/articles/astrology/astrology-0181"
    assert data["zh"]["sourcePath"] == "/articles/astrology/astrology-0181"
    assert data["zh"]["firstHeading"] == "這個問題通常在問什麼"
    assert data["zh"]["author"] == "Pantheon 編輯部"
    assert data["missing"] == {"redirectTo": "/en/articles/astro"}


def test_locale_article_jsonld_uses_locale_paths() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";
import { buildArticleJsonLd, buildBreadcrumbJsonLd } from "./app/web/static/article-seo.js";

const origin = "https://www.mysticpantheon.com";
const content = buildArticleContent("/ja/articles/astrology/astrology-0181", origin, {
  author: "Pantheon 編輯部",
  updated: "2026-07-26",
});

console.log(JSON.stringify({
  htmlLang: content.htmlLang,
  ogLocale: content.ogLocale,
  canonicalPath: content.canonicalPath,
  article: buildArticleJsonLd(content, origin),
  breadcrumb: buildBreadcrumbJsonLd(content, origin),
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["htmlLang"] == "ja"
    assert data["ogLocale"] == "ja_JP"
    assert data["canonicalPath"] == "/ja/articles/astrology/astrology-0181"
    assert data["article"]["@type"] == "Article"
    assert data["article"]["inLanguage"] == "ja"
    assert data["article"]["url"] == "https://www.mysticpantheon.com/ja/articles/astrology/astrology-0181"
    assert data["article"]["mainEntityOfPage"] == "https://www.mysticpantheon.com/ja/articles/astrology/astrology-0181"
    assert data["article"]["author"]["name"] == "Pantheon 編集部"
    assert data["article"]["articleSection"] == "占星術"
    breadcrumb_items = data["breadcrumb"]["itemListElement"]
    assert breadcrumb_items[0]["item"] == "https://www.mysticpantheon.com/ja/articles"
    assert breadcrumb_items[1]["item"] == "https://www.mysticpantheon.com/ja/articles"
    assert breadcrumb_items[1]["name"] == "最新記事"
    assert breadcrumb_items[2]["name"] == "占星術"
    assert breadcrumb_items[2]["item"] == "https://www.mysticpantheon.com/ja/articles/astro"
    assert breadcrumb_items[3]["item"] == "https://www.mysticpantheon.com/ja/articles/astrology/astrology-0181"


def test_legacy_article_slug_redirects_to_serial_url() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";
const legacy = buildArticleContent("/articles/personality/relationships-stuck", "https://www.mysticpantheon.com", {
  author: "Pantheon 編輯部",
  updated: "2026-07-10",
});
const canonical = buildArticleContent("/articles/interpersonal/interpersonal-0001", "https://www.mysticpantheon.com", {
  author: "Pantheon 編輯部",
  updated: "2026-07-10",
});
const sequenceArticle = buildArticleContent("/articles/personality/personality-0002", "https://www.mysticpantheon.com", {
  author: "Pantheon 編輯部",
  updated: "2026-07-10",
});
const topic = buildArticleContent("/topics/personality", "https://www.mysticpantheon.com", {
  author: "Pantheon 編輯部",
  updated: "2026-07-10",
});
const ineligibleTopic = buildArticleContent("/topics/fool", "https://www.mysticpantheon.com", {
  author: "Pantheon 編輯部",
  updated: "2026-07-10",
});
console.log(JSON.stringify({
  legacy,
  ineligibleTopic,
  canonical: {
    title: canonical.title,
    serial: canonical.serial,
    canonicalPath: canonical.canonicalPath,
    relatedLabels: canonical.relatedLinks.map((item) => item.label),
    interpersonalTagHref: canonical.displayTagLinks.find((tag) => tag.label === "人際")?.href || "",
  },
  sequenceArticle: {
    navigationLinks: sequenceArticle.navigationLinks,
    relatedLinks: sequenceArticle.relatedLinks.map((item) => ({
      label: item.label,
      kind: item.kind,
      href: item.href,
      category: item.href.split("/")[2],
    })),
  },
  topic: {
    title: topic.title,
    canonicalPath: topic.canonicalPath,
    bodyLinkCount: topic.bodySections.flatMap((section) => section.links || []).length,
    faqCount: topic.faq.length,
    relatedCount: topic.relatedLinks.length,
    bodyText: topic.bodySections.flatMap((section) => [section.heading, ...section.paragraphs]).join(" "),
  },
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["legacy"] == {"redirectTo": "/articles/interpersonal/interpersonal-0001"}
    assert data["canonical"]["serial"] == "interpersonal-0001"
    assert data["canonical"]["canonicalPath"] == "/articles/interpersonal/interpersonal-0001"
    assert [item["kind"] for item in data["sequenceArticle"]["navigationLinks"]] == ["上一篇", "下一篇"]
    assert not any("000" in label for label in data["canonical"]["relatedLabels"])
    related_links = data["sequenceArticle"]["relatedLinks"]
    assert len(related_links) <= 5
    assert all(item["kind"] == "相關文章" for item in related_links)
    assert not any("入口" in item["label"] or "入口" in item["kind"] for item in related_links)
    assert not any("000" in item["label"] for item in related_links)
    same_category = [item for item in related_links if item["category"] == "personality"]
    cross_category = [item for item in related_links if item["category"] != "personality"]
    assert len(same_category) <= 2
    assert len(cross_category) <= 3
    assert len({item["category"] for item in cross_category}) == len(cross_category)
    assert data["canonical"]["interpersonalTagHref"] == "/topics/interpersonal"
    assert data["ineligibleTopic"] == {"redirectTo": "/articles"}
    assert data["topic"]["canonicalPath"] == "/topics/personality"
    assert data["topic"]["title"] == "人格 相關文章"
    assert data["topic"]["bodyLinkCount"] >= 3
    assert data["topic"]["faqCount"] == 0
    assert data["topic"]["relatedCount"] == 0
    assert "標籤頁" not in data["topic"]["bodyText"]
    assert "集結頁" not in data["topic"]["bodyText"]


def test_article_body_runtime_contract_keeps_custom_body_unenriched() -> None:
    script = """
import { buildArticleContent, getActiveArticleBodyOverride } from "./app/web/static/article-meta.js";

const content = buildArticleContent("/articles/personality/personality-0001", "https://www.mysticpantheon.com", {
  author: "Pantheon 編輯部",
  updated: "2026-07-10",
});
const activeRewrite = getActiveArticleBodyOverride({ slug: "mbti-meaning" });
console.log(JSON.stringify({
  headings: content.bodySections.map((section) => section.heading),
  bodyMatchesRewrite: JSON.stringify(content.bodySections) === JSON.stringify(activeRewrite),
  text: content.bodySections.flatMap((section) => [section.heading, ...section.paragraphs]).join("\\n"),
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert len(data["headings"]) == 5
    assert data["bodyMatchesRewrite"]
    assert "查「MBTI 是什麼」時" not in data["text"]
    assert "感情、工作、人際各看哪一層？" not in data["text"]
    assert "人格文章不要只讀單一類型" not in data["text"]
    assert "什麼時候需要回到自己的互動經驗？" not in data["text"]


def test_article_body_runtime_contract_remains_reader_facing_after_rewrites() -> None:
    script = """
import { buildArticleContent } from "./app/web/static/article-meta.js";

const content = buildArticleContent("/articles/astrology/astrology-0004", "https://www.mysticpantheon.com", {
  author: "Pantheon 編輯部",
  updated: "2026-07-10",
});
console.log(JSON.stringify({
  bodySectionCount: content.bodySections.length,
  headings: content.bodySections.map((section) => section.heading),
  paragraphCounts: content.bodySections.map((section) => section.paragraphs.length),
  text: content.bodySections.flatMap((section) => [section.heading, ...section.paragraphs]).join("\\n"),
}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["bodySectionCount"] >= 3
    assert all(heading.strip() for heading in data["headings"])
    assert all(count >= 2 for count in data["paragraphCounts"])
    assert "查「星座感情運勢」時" not in data["text"]
    assert "延伸閱讀" not in data["text"]
    assert "下一步可以讀什麼" not in data["text"]
    assert "公開文章負責" not in data["text"]
    assert "文章入口" not in data["text"]


def test_article_knowledge_base_serial_and_topic_contract() -> None:
    script = f"""
import {{ buildArticleContent }} from "./app/web/static/article-meta.js";
import {{
  ARTICLE_URL_CONTRACT,
  TAG_TAXONOMY_POLICY,
  TAG_TAXONOMY_REGISTRY,
  getArticlePath,
  listArticleRecords,
  listArticlesForTopic,
  listTagManagementRecords,
  listTagTaxonomyRecords,
  listTopicRecords,
  normalizePublicTagLabel,
}} from "./app/web/static/article-registry.js";

const expectedPaths = new Set({json.dumps(PUBLIC_ARTICLE_PATHS)});
const records = listArticleRecords();
const topics = listTopicRecords();
const tagManagement = listTagManagementRecords();
const taxonomy = listTagTaxonomyRecords();
const articleSummaries = records.map((article) => {{
  const path = getArticlePath(article);
  const content = buildArticleContent(path, "https://www.mysticpantheon.com", {{
    author: "Pantheon 編輯部",
    updated: "2026-07-10",
  }});
  return {{
    id: article.id,
    path,
    serial: article.serial,
    canonicalPath: content.canonicalPath,
    visibleTagCount: content.displayTagLinks.length,
    linkedTagCount: content.displayTagLinks.filter((tag) => tag.href?.startsWith("/topics/")).length,
    internalTagVisible: content.displayTagLinks.some((tag) => ["SEO", "AEO", "GEO", "公開文章", "通用知識"].includes(tag.label)),
  }};
}});

const topicSummaries = topics.map((topic) => {{
  const topicArticlePaths = listArticlesForTopic(topic.slug).map(getArticlePath);
  const content = buildArticleContent(topic.href, "https://www.mysticpantheon.com", {{
    author: "Pantheon 編輯部",
    updated: "2026-07-10",
  }});
  return {{
    id: topic.id,
    slug: topic.slug,
    href: topic.href,
    canonicalPath: content.canonicalPath,
    contentType: content.contentType,
    bodyLinkCount: content.bodySections.flatMap((section) => section.links || []).length,
    bodyText: content.bodySections.flatMap((section) => [section.heading, ...section.paragraphs]).join(" "),
    faqCount: content.faq.length,
    relatedCount: content.relatedLinks.length,
    topicArticleCount: topicArticlePaths.length,
  }};
}});

console.log(JSON.stringify({{
  articlePattern: ARTICLE_URL_CONTRACT.articlePattern,
  topicPattern: ARTICLE_URL_CONTRACT.topicPattern,
  articleSummaries,
  topicSummaries,
  personalityPaths: listArticlesForTopic("personality").map(getArticlePath),
  fortunePaths: listArticlesForTopic("fortune").map(getArticlePath),
  interpersonalPaths: listArticlesForTopic("interpersonal").map(getArticlePath),
  generatedTopicLabels: topics.map((topic) => topic.label),
  taxonomyPolicy: TAG_TAXONOMY_POLICY,
  taxonomyCount: TAG_TAXONOMY_REGISTRY.length,
  normalizedTags: {{
    career: normalizePublicTagLabel("轉職"),
    tarot: normalizePublicTagLabel("塔羅牌意思"),
    internal: normalizePublicTagLabel("SEO"),
  }},
  taxonomy: taxonomy.map((item) => ({{
    topicSlug: item.topicSlug,
    canonicalLabel: item.canonicalLabel,
    indexPolicy: item.indexPolicy,
    articleCount: item.articleCount,
    minArticles: item.minArticles,
    isGenerated: item.isGenerated,
    href: item.href,
  }})),
  tagManagement: tagManagement.map((tag) => ({{
    label: tag.label,
    slug: tag.slug,
    articleCount: tag.articleCount,
    minArticles: tag.minArticles,
    taxonomyStatus: tag.taxonomyStatus,
    canonicalLabel: tag.canonicalLabel,
    indexPolicy: tag.indexPolicy,
    isGenerated: tag.isGenerated,
    href: tag.href,
  }})),
}}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    assert data["articlePattern"] == "/articles/{category}/{category}-{number}"
    assert data["topicPattern"] == "/topics/{topic-slug}"

    expected_paths = set(PUBLIC_ARTICLE_PATHS)
    assert {record["path"] for record in data["articleSummaries"]} == expected_paths
    for record in data["articleSummaries"]:
        category, slug = record["path"].removeprefix("/articles/").split("/")
        assert record["path"] in expected_paths
        assert record["serial"] == slug
        assert record["serial"].startswith(f"{category}-")
        assert record["canonicalPath"] == record["path"]
        assert record["visibleTagCount"] >= 1
        assert record["linkedTagCount"] >= 0
        assert not record["internalTagVisible"]

    assert data["taxonomyPolicy"]["publicTopicMinArticles"] == 10
    assert "SEO" in data["taxonomyPolicy"]["internalOnlyTags"]
    assert data["taxonomyCount"] == 20
    assert data["normalizedTags"] == {"career": "工作", "tarot": "塔羅", "internal": "SEO"}

    assert "/articles/personality/personality-0001" in data["personalityPaths"]
    assert "/articles/fortune/fortune-0001" in data["fortunePaths"]
    assert "/articles/interpersonal/interpersonal-0001" in data["interpersonalPaths"]
    assert set(data["generatedTopicLabels"]) == {"MBTI", "人格", "塔羅", "正位", "命盤", "八字", "紫微", "星盤", "感情", "工作", "人際", "財富", "人生方向", "逆位"}
    taxonomy = {item["topicSlug"]: item for item in data["taxonomy"]}
    assert set(taxonomy) == {
        "mbti",
        "personality",
        "tarot",
        "upright",
        "fortune",
        "bazi",
        "ziwei",
        "astrology",
        "love",
        "career",
        "interpersonal",
        "wealth",
        "life-direction",
        "reversed",
        "fool",
        "magician",
        "lovers",
        "death",
        "tower",
        "world",
    }
    assert taxonomy["career"]["canonicalLabel"] == "工作"
    assert taxonomy["career"]["indexPolicy"] == "min_articles"
    assert taxonomy["career"]["href"] == "/topics/career"
    assert taxonomy["fool"]["indexPolicy"] == "min_articles"
    assert taxonomy["fool"]["isGenerated"] is False
    assert taxonomy["fool"]["href"] == ""
    tag_management = {item["slug"]: item for item in data["tagManagement"]}
    assert tag_management["fool"]["label"] == "愚者"
    assert tag_management["fool"]["taxonomyStatus"] == "managed"
    assert tag_management["fool"]["canonicalLabel"] == "愚者"
    assert tag_management["fool"]["indexPolicy"] == "min_articles"
    assert tag_management["fool"]["articleCount"] < tag_management["fool"]["minArticles"]
    assert tag_management["fool"]["isGenerated"] is False
    assert tag_management["fool"]["href"] == ""
    assert tag_management["tarot"]["articleCount"] >= tag_management["tarot"]["minArticles"]
    assert tag_management["tarot"]["isGenerated"] is True
    assert tag_management["tarot"]["href"] == "/topics/tarot"

    topic_ids = [topic["id"] for topic in data["topicSummaries"]]
    assert len(topic_ids) == len(set(topic_ids))
    for topic in data["topicSummaries"]:
        assert topic["id"].startswith("topic-")
        assert topic["id"].split("-")[1].isdigit()
        assert len(topic["id"].split("-")[1]) == 4
        assert topic["href"] == f"/topics/{topic['slug']}"
        assert topic["canonicalPath"] == topic["href"]
        assert topic["contentType"] == "CollectionPage"
        assert topic["bodyLinkCount"] == min(topic["topicArticleCount"], 24)
        assert topic["faqCount"] == 0
        assert topic["relatedCount"] == 0
        assert "標籤頁" not in topic["bodyText"]
        assert "集結頁" not in topic["bodyText"]


def test_article_admin_serves_management_console() -> None:
    client = TestClient(app)
    response = client.get("/article-admin")
    assert response.status_code == 200
    assert "文章管理" in response.text
    assert "強制關鍵字標籤" in response.text
    assert "文章 Section 描述" in response.text
    assert "內容圖譜" in response.text
    assert "標籤集結頁管理" in response.text
    assert "語氣品質 Gate" in response.text
    assert "所有文章" in response.text
    assert "name=\"robots\" content=\"noindex,nofollow\"" in response.text
    assert "/static/article-admin.js" in response.text
    assert "/static/pantheon-orb-alpha-poster.webp" in response.text
    assert "ui-brand-mark" in response.text
    article_admin_js = Path("app/web/static/article-admin.js").read_text()
    assert "buildArticleGraph" in article_admin_js
    assert "renderHumanizerGate" in article_admin_js
    assert "listArticleVoiceAudits" in article_admin_js
    assert "listTagManagementRecords" in article_admin_js
    assert "renderTagManagement" in article_admin_js
    assert "ui-panel" in article_admin_js
    assert "ui-chip-list" in article_admin_js
    assert "ui-chip" in article_admin_js
    assert "data-graph-summary" in response.text
    assert "data-graph-links" in response.text
    assert "data-tag-management-table" in response.text
    assert "data-humanizer-checks" in response.text
    assert "data-humanizer-audits" in response.text


def test_article_robots_and_sitemap_are_served() -> None:
    client = TestClient(app)
    robots = client.get("/robots.txt")
    sitemap = client.get("/sitemap.xml")
    assert robots.status_code == 200
    assert "User-agent: *" in robots.text
    assert "Sitemap: https://www.mysticpantheon.com/sitemap.xml" in robots.text
    assert sitemap.status_code == 200
    assert "https://www.mysticpantheon.com/articles" in sitemap.text
    assert "https://www.mysticpantheon.com/</loc>" not in sitemap.text
    assert "https://www.mysticpantheon.com/articles/fortune" in sitemap.text
    assert "https://www.mysticpantheon.com/articles/personality" in sitemap.text
    assert "https://www.mysticpantheon.com/articles/astro" in sitemap.text
    assert "https://www.mysticpantheon.com/articles/fortune/fortune-0001" in sitemap.text
    assert "https://www.mysticpantheon.com/articles/interpersonal/interpersonal-0001" in sitemap.text
    assert "https://www.mysticpantheon.com/topics/tarot" in sitemap.text
    assert "https://www.mysticpantheon.com/topics/personality" in sitemap.text
    assert "https://www.mysticpantheon.com/topics/mbti" in sitemap.text
    assert "https://www.mysticpantheon.com/topics/upright" in sitemap.text
    assert "https://www.mysticpantheon.com/topics/interpersonal" in sitemap.text
    assert "https://www.mysticpantheon.com/topics/reversed" in sitemap.text
    assert "https://www.mysticpantheon.com/topics/fool" not in sitemap.text
    assert "https://www.mysticpantheon.com/articles/bazi" not in sitemap.text
    assert "https://www.mysticpantheon.com/articles/mbti" not in sitemap.text
    assert "https://www.mysticpantheon.com/articles/personality/relationships-stuck" not in sitemap.text

    sitemap_lastmods = re.findall(r"<lastmod>([^<]+)</lastmod>", sitemap.text)
    assert len(sitemap_lastmods) <= len(PRERENDER_ARTICLES)
    for article in PRERENDER_ARTICLES:
        loc = f"<loc>https://www.mysticpantheon.com{article['route']}</loc>"
        assert loc in sitemap.text
        if article["updated"]:
            entry = f"{loc}\n    <lastmod>{article['updated']}</lastmod>"
            assert entry in sitemap.text


def test_foundation_ai_and_feed_endpoints_are_served() -> None:
    client = TestClient(app)
    llms = client.get("/llms.txt")
    ai = client.get("/ai.txt")
    feed = client.get("/feed/")
    feed_xml = client.get("/feed.xml")
    feed_file = Path("app/web/feed.xml").read_text()
    feed_links = [item.findtext("link") for item in ET.fromstring(feed_file).findall("./channel/item")]
    expected_feed_links = [f"https://www.mysticpantheon.com{article['route']}" for article in PRERENDER_ARTICLES]

    assert llms.status_code == 200
    assert "Pantheon" in llms.text
    assert "https://www.mysticpantheon.com/articles" in llms.text
    assert "<!doctype html>" not in llms.text.lower()
    assert endpoint_label(
        {"status": llms.status_code, "content_type": llms.headers["content-type"], "bytes": len(llms.content), "body": llms.text},
        "llms_txt",
    ) == "present"

    assert ai.status_code == 200
    assert "AI Usage Policy" in ai.text
    assert "Allowed:" in ai.text
    assert "Attribution:" in ai.text
    assert "<!doctype html>" not in ai.text.lower()
    assert endpoint_label(
        {"status": ai.status_code, "content_type": ai.headers["content-type"], "bytes": len(ai.content), "body": ai.text},
        "ai_txt",
    ) == "present"

    assert feed.status_code == 200
    assert feed_xml.status_code == 200
    assert "<rss version=\"2.0\"" in feed.text
    assert "Pantheon 最新文章" in feed.text
    assert feed.text == feed_xml.text
    assert "https://www.mysticpantheon.com/articles/tarot/tarot-0001" in feed.text
    assert "https://www.mysticpantheon.com/articles/tarot/tarot-0080" in feed.text
    assert "https://www.mysticpantheon.com/articles/life-direction/life-direction-0001" in feed.text
    assert "<link>https://www.mysticpantheon.com/articles/life-direction</link>" not in feed.text
    assert feed_file.count("<item>") == len(PRERENDER_ARTICLES)
    assert feed_links == expected_feed_links


def test_first_30_article_plan_is_registered_for_site() -> None:
    article_registry_js = Path("app/web/static/article-registry.js").read_text()
    sitemap_xml = Path("app/web/sitemap.xml").read_text()
    expected_articles = [
        ("MBTI 是什麼", "/articles/personality/personality-0001"),
        ("16 型人格", "/articles/personality/personality-0002"),
        ("MBTI 測驗", "/articles/personality/personality-0003"),
        ("MBTI 準嗎", "/articles/personality/personality-0004"),
        ("INTJ 是什麼", "/articles/personality/personality-0005"),
        ("INFP 是什麼", "/articles/personality/personality-0006"),
        ("INFJ 是什麼", "/articles/personality/personality-0007"),
        ("ENFP 是什麼", "/articles/personality/personality-0008"),
        ("塔羅牌意思", "/articles/tarot/tarot-0001"),
        ("塔羅牌正位逆位", "/articles/tarot/tarot-0002"),
        ("愚者牌意思", "/articles/tarot/tarot-0003"),
        ("魔術師牌意思", "/articles/tarot/tarot-0004"),
        ("戀人牌意思", "/articles/tarot/tarot-0005"),
        ("死神牌意思", "/articles/tarot/tarot-0006"),
        ("高塔牌意思", "/articles/tarot/tarot-0007"),
        ("世界牌意思", "/articles/tarot/tarot-0008"),
        ("命盤是什麼", "/articles/fortune/fortune-0001"),
        ("八字是什麼", "/articles/fortune/fortune-0002"),
        ("紫微斗數是什麼", "/articles/fortune/fortune-0003"),
        ("命宮是什麼", "/articles/fortune/fortune-0004"),
        ("夫妻宮是什麼", "/articles/fortune/fortune-0005"),
        ("財帛宮是什麼", "/articles/fortune/fortune-0006"),
        ("星盤是什麼", "/articles/astrology/astrology-0001"),
        ("上升星座是什麼", "/articles/astrology/astrology-0002"),
        ("月亮星座是什麼", "/articles/astrology/astrology-0003"),
        ("感情塔羅", "/articles/love/love-0001"),
        ("事業運勢", "/articles/career/career-0001"),
        ("人際關係", "/articles/interpersonal/interpersonal-0001"),
        ("財富運勢", "/articles/wealth/wealth-0001"),
        ("人生方向", "/articles/life-direction/life-direction-0001"),
    ]
    for keyword, path in expected_articles:
        assert f'primaryKeyword: "{keyword}"' in article_registry_js
        assert f"https://www.mysticpantheon.com{path}" in sitemap_xml


def test_retired_static_product_pages_redirect_to_articles() -> None:
    retired_pages = [
        Path("app/web/index.html"),
        Path("app/web/personality.html"),
        Path("app/web/effects-demo.html"),
    ]
    styles_css = Path("app/web/static/styles.css").read_text()
    for selector in [
        ".ui-page-shell",
        ".ui-topbar",
        ".ui-topbar-row",
        ".ui-button",
        ".ui-panel",
        ".ui-chip",
    ]:
        assert selector in styles_css
    for page in retired_pages:
        html = page.read_text()
        assert 'content="0; url=/articles"' in html
        assert 'window.location.replace("/articles")' in html
        assert 'meta name="robots" content="noindex,follow"' in html
        assert "個人化解讀" not in html
        assert "人格測試" not in html
        assert "app-topbar" not in html


def test_mbti_questions_use_mixed_display_order() -> None:
    personality_js = Path("app/web/static/personality.js").read_text()
    assert "const QUESTION_ORDER" in personality_js
    assert "const QUESTIONS_PER_PAGE = 8" in personality_js
    assert "data-question-page" in personality_js
    order_start = personality_js.index("const QUESTION_ORDER")
    order_end = personality_js.index("];", order_start)
    order_block = personality_js[order_start:order_end]
    first_ids = [
        "mbti.sn.01",
        "mbti.ei.03",
        "mbti.hc.01",
        "mbti.jp.02",
        "mbti.tf.05",
        "mbti.ao.04",
    ]
    last_position = -1
    for question_id in first_ids:
        position = order_block.index(question_id)
        assert position > last_position
        last_position = position


def test_destiny_page_does_not_auto_generate_report() -> None:
    app_js = Path("app/web/static/app.js").read_text()
    assert "renderInitialState()" in app_js
    assert "尚未推演命盤" in app_js
    assert "listArticleRecords" in app_js
    assert "getProductThemeRecord" in app_js
    assert "renderHomeArticles()" in app_js
    assert "pickFeaturedArticles" in app_js
    assert "card.dataset.productTheme = article.product" in app_js
    assert "card.dataset.themeGlyph = productTheme.glyph" in app_js
    assert "home-article-product" in app_js
    assert "dispatchEvent(new Event(\"submit\"))" not in app_js
    styles_css = Path("app/web/static/styles.css").read_text()
    assert ".product-drawer:not([open]) > .destiny-workbench" in styles_css
    assert "content: attr(data-theme-glyph)" in styles_css
    assert ".home-article-product" in styles_css
    assert ".home-article-card {\n  --home-theme-accent: #ae4635;" in styles_css
    assert '.home-article-card[data-product-theme="personality"]' in styles_css
    assert '.home-article-card[data-product-theme="personality"],\n.content-hub-grid a[data-product-theme="personality"] {\n  --home-theme-accent: #b98624;' in styles_css
    assert '.home-article-card[data-product-theme="tarot"]' in styles_css
    assert '.home-article-card[data-product-theme="astro"]' in styles_css
    assert '.content-hub-grid a[data-product-theme="personality"]' in styles_css


def test_frontend_uses_public_api_base_outside_localhost() -> None:
    api_js = Path("app/web/static/api.js").read_text()
    assert "https://api.mysticpantheon.com" in api_js
    assert 'apiUrl("/api/v1/predict")' in api_js
    assert 'apiUrl("/api/v1/personality")' in api_js


def test_cors_allows_public_frontend_origin() -> None:
    client = TestClient(app)
    response = client.options(
        "/api/v1/health",
        headers={
            "Origin": "https://www.mysticpantheon.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://www.mysticpantheon.com"


def test_cors_rejects_unknown_origin() -> None:
    client = TestClient(app)
    response = client.options(
        "/api/v1/health",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in response.headers


def test_fortune_paper_renders_nameology_nested_fields_explicitly() -> None:
    paper_js = Path("app/web/static/paper.js").read_text()
    assert "function renderFiveGrid" in paper_js
    assert "function renderThreeTalents" in paper_js
    assert "renderKeyValueRows(grids)" not in paper_js
    assert "renderKeyValueRows(talents)" not in paper_js


def test_fortune_paper_uses_final_narrative_order() -> None:
    paper_js = Path("app/web/static/paper.js").read_text()
    sections = [
        "姓名合參",
        "本命底色",
        "五行怎麼用",
        "十神",
        "十二長生 / 祿刃",
        "神煞",
        "紫微星曜",
        "今年工作運",
        "今年財務、健康、人際",
        "算法依據",
    ]
    positions = [paper_js.index(section) for section in sections]
    assert positions == sorted(positions)
    assert "bazi.calculated_items" in paper_js
    assert "ziwei.calculated_items" in paper_js
    assert "function deriveGrowthStates" not in paper_js
    assert "function deriveSpecialForces" not in paper_js
    assert "function deriveShensha" not in paper_js
    assert "function nameologyNarrative" in paper_js


def test_fortune_paper_does_not_promote_inferred_forces() -> None:
    paper_js = Path("app/web/static/paper.js").read_text()
    assert 'label: "食祿"' not in paper_js
    assert 'label: "氣勢"' not in paper_js
    assert 'forceUseText(day.element, strongest.name)' not in paper_js


def test_fortune_paper_splits_visible_and_hidden_ten_gods() -> None:
    paper_js = Path("app/web/static/paper.js").read_text()
    assert "明顯十神" in paper_js
    assert "藏干補充" in paper_js
    assert "盤裡有的十神" not in paper_js
    assert "function listProminentTenGods" in paper_js
    assert "function listHiddenTenGods" in paper_js
    assert "tenGodUseText(listProminentTenGods" in paper_js


def test_fortune_paper_limits_ziwei_auxiliary_stars() -> None:
    paper_js = Path("app/web/static/paper.js").read_text()
    ziwei_py = Path("app/calculators/ziwei_items.py").read_text()
    assert 'SUPPORT_FOCUS_PALACES = {"命宮", "官祿", "財帛"}' in ziwei_py
    assert "[:4]" in ziwei_py
    assert '"天德"' not in paper_js


def test_fortune_paper_does_not_calculate_bazi_items_in_frontend() -> None:
    paper_js = Path("app/web/static/paper.js").read_text()
    forbidden = [
        "const TWELVE_GROWTH",
        "const LU_BRANCH",
        "const YANGREN_BRANCH",
        "const SIX_ELEGANCE_DAYS",
        "const YUEDE_STEM",
        "const TIAN_YI_BRANCHES",
        "function pillarBranches",
        "function groupKey",
    ]
    for text in forbidden:
        assert text not in paper_js


# 中文 SSR 減載契約：收錄於既有 test_web release gate。
FANOUT_ROOT = Path(__file__).resolve().parents[1]
FANOUT_ORIGIN = "https://www.mysticpantheon.com"
FANOUT_PATHS = ["/articles/personality/personality-0049", "/articles/tarot/tarot-0106"]


def _fanout_load_functions(filename, names, namespace):
    tree = ast.parse((FANOUT_ROOT / filename).read_text())
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in nodes} == set(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), filename, "exec"), namespace)


def _fanout_metadata(path):
    strings = "title pageTitle description htmlLang inLanguage ogLocale product productLabel productHref productSchemaHref articlesHubPath section productCrumb productCrumbLabel slug serial author updated published sectionDescription productTheme productThemeLabel productThemeGlyph productThemeDescription intent localeSourceSha256".split()
    value = {key: "fixture" for key in strings}
    value.update({key: [] for key in "languageLinks keywords tags displayTags displayTagLinks navigationLinks relatedLinks".split()})
    return {**value, "contentType": "Article", "locale": "zh-Hant", "canonicalPath": path,
            "sourcePath": path, "localeSourcePath": path, "canonicalUrl": FANOUT_ORIGIN + path,
            "uiMessages": {}, "hubVisibleLinks": None, "cta": None}


def _fanout_article(path=FANOUT_PATHS[0]):
    return {"path": path, "canonical": FANOUT_ORIGIN + path, "content_type": "Article",
            "title": "fixture", "page_title": "fixture | Pantheon", "description": "fixture",
            "product_label": "人格", "product": "personality", "product_hub": "/articles/personality",
            "answer": "renderer 的既有摘要", "bodySections": [{"heading": "正文", "paragraphs": ["只算一次的正文"]}],
            "faq": [{"question": "問題", "answer": "既有答案"}], "published": "2026-12-01", "updated": "2026-12-02"}


@pytest.fixture
def _fanout_renderer(monkeypatch):
    from app.article_covers import cover_image, render_cover

    calls = []
    index = {p: _fanout_metadata(p) for p in FANOUT_PATHS}

    def run(root, script):
        calls.append((root, script))
        assert "buildArticleContent" not in script and "buildBodySections" not in script
        assert "buildArticleHydrationMetadataIndex" in script
        return SimpleNamespace(stdout=json.dumps(index))

    monkeypatch.setattr(pipeline, "_run_registry_node_script", run)
    ns = {"cover_image": cover_image, "render_cover": render_cover,
          "lru_cache": lru_cache, "Path": Path, "json": json, "html": html, "re": re,
          "Any": Any, "urlsplit": __import__("urllib.parse", fromlist=["urlsplit"]).urlsplit,
          "WEB_DIR": FANOUT_ROOT / "app/web", "SITE_ORIGIN": FANOUT_ORIGIN,
          "ARTICLE_PUBLISHED_DATE": "2026-07-10", "ARTICLE_UPDATED_DATE": "2026-07-12",
          "HTMLResponse": lambda markup: SimpleNamespace(body=markup.encode()),
          "SITE_LOCALES": SITE_LOCALES, "language_menu_html": language_menu_html}
    _fanout_load_functions("main.py", ["json_script", "build_raw_jsonld", "replace_meta_content",
        "build_prerender_internal_links", "build_prerender_visible_links", "render_article_shell_from_meta",
        "_article_hydration_metadata_index", "_article_hydration_payload", "render_locale_chrome"], ns)
    return ns, calls, index


def _fanout_payload(markup):
    match = re.search(r'<script type="application/json" id="article-hydration">(.*?)</script>', markup, re.S)
    assert match
    return json.loads(match[1])


def test_article_fanout_renderer_one_metadata_child_preserves_body_and_policy(_fanout_renderer):
    ns, calls, index = _fanout_renderer
    for path in FANOUT_PATHS:
        meta = _fanout_article(path)
        markup = ns["render_article_shell_from_meta"](meta).body.decode()
        assert 'src="/static/article-hydration-entry-v1.js"' in markup
        assert 'src="/static/article-entry.js"' not in markup
        output = _fanout_payload(markup)
        assert output["path"] == path
        for key in ("answer", "bodySections", "faq"):
            assert output["content"][key] == meta[key]
        assert output["content"]["navigationLinks"] == index[path]["navigationLinks"]
    assert len(calls) == 1
    policy = pipeline.load_article_publication_policy(FANOUT_ROOT / "app/core/article_publication_policy_v2.json")
    assert json.dumps(policy["identity"]["author_name"]) in calls[0][1]


def test_article_fanout_guard_replaces_module_even_when_title_mentions_legacy_src(_fanout_renderer):
    ns, _, _ = _fanout_renderer
    meta = _fanout_article()
    meta["page_title"] = '引用 src="/static/article-entry.js" | Pantheon'
    markup = ns["render_article_shell_from_meta"](meta).body.decode()
    assert '<title>引用 src="/static/article-entry.js" | Pantheon</title>' in markup
    assert '<script type="module" src="/static/article-hydration-entry-v1.js"></script>' in markup
    assert '<script type="module" src="/static/article-entry.js"></script>' not in markup


@pytest.mark.parametrize("changes", [
    {"content_type": "CollectionPage"}, {"bodySections": []}, {"path": "/article"},
    {"path": "/topics/mbti"}, {"path": "/articles/intents/love"},
    *[{"path": f"/{locale}{FANOUT_PATHS[0]}", "canonical": f"{FANOUT_ORIGIN}/{locale}{FANOUT_PATHS[0]}"} for locale in ("en", "ja", "ko")],
    {"canonical": FANOUT_ORIGIN + FANOUT_PATHS[1]},
])
def test_article_fanout_raw_collection_locale_do_not_start_metadata_child(_fanout_renderer, changes):
    ns, calls, _ = _fanout_renderer
    meta = {**_fanout_article(), **changes}
    assert ns["_article_hydration_payload"](meta) == ""
    markup = ns["render_article_shell_from_meta"](meta).body.decode()
    assert f'src="/static/article.js?v={ARTICLE_CACHE_TOKEN}"' in markup
    assert 'src="/static/article-hydration-entry-v1.js"' not in markup
    assert calls == []


def test_article_fanout_payload_escapes_script_unicode_and_keeps_absent_dates(_fanout_renderer):
    ns, _, index = _fanout_renderer
    meta = _fanout_article()
    meta.pop("published"); meta.pop("updated")
    meta["answer"] = '</script><script>alert("x")</script>\\u003c\u2028\u2029繁中'
    raw = ns["_article_hydration_payload"](meta)
    assert "<" not in raw
    content = json.loads(raw)["content"]
    assert content["answer"] == meta["answer"]
    for key in ("published", "updated"):
        assert content[key] == ""


@pytest.mark.parametrize("bad", ["missing", "wrong-route", "missing-nav"])
def test_article_fanout_missing_metadata_fails_generation(_fanout_renderer, bad):
    ns, _, index = _fanout_renderer
    if bad == "missing": index.clear()
    elif bad == "wrong-route": index[FANOUT_PATHS[0]]["canonicalPath"] = FANOUT_PATHS[1]
    else: del index[FANOUT_PATHS[0]]["navigationLinks"]
    with pytest.raises(ValueError, match="metadata"):
        ns["_article_hydration_payload"](_fanout_article())


def test_article_fanout_metadata_cache_is_bound_to_source_root(_fanout_renderer, tmp_path):
    ns, calls, index = _fanout_renderer
    first = json.loads(ns["_article_hydration_payload"](_fanout_article()))
    repo = tmp_path / "next-release"
    (repo / "app/core").mkdir(parents=True)
    shutil.copyfile(FANOUT_ROOT / "app/core/article_publication_policy_v2.json", repo / "app/core/article_publication_policy_v2.json")
    ns["WEB_DIR"] = repo / "app/web"
    index[FANOUT_PATHS[0]]["title"] = "新版文章"
    second = json.loads(ns["_article_hydration_payload"](_fanout_article()))
    assert first["content"]["title"] != second["content"]["title"]
    assert len(calls) == 2 and calls[0][0] != calls[1][0]


def test_article_fanout_original_generator_single_article_seam(_fanout_renderer):
    ns, calls, _ = _fanout_renderer
    gen = {"Any": Any, "html": html, "json": json, "re": re, "pipeline": pipeline,
           "cover_image": ns["cover_image"],
           "SITE_ORIGIN": FANOUT_ORIGIN, "render_article_shell_from_meta": ns["render_article_shell_from_meta"]}
    _fanout_load_functions("scripts/prerender_article_shells.py", ["_json_script", "_replace_section", "render_article_specific_shell"], gen)
    for path in FANOUT_PATHS:
        meta = _fanout_article(path)
        markup = gen["render_article_specific_shell"](meta)
        assert "只算一次的正文" in markup and "renderer 的既有摘要" in markup
        assert _fanout_payload(markup)["content"]["bodySections"] == meta["bodySections"]
    assert len(calls) == 1


@pytest.mark.parametrize("entry_mode", ["versioned", "legacy-stable"])
def test_article_fanout_original_cache_bump_two_releases(tmp_path, entry_mode):
    for name in (
        "static/article.js", "static/article-entry.js", "static/article-meta.js",
        "static/article-content-loader.js", "static/article-hydration-entry-v1.js", "article.html",
    ):
        destination = tmp_path / "app/web" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(FANOUT_ROOT / "app/web" / name, destination)
    loader = (tmp_path / "app/web/static/article-content-loader.js").read_bytes()
    shell_path = tmp_path / "app/web/article.html"
    if entry_mode == "legacy-stable":
        shell_path.write_text(re.sub(r'src="static/article\.js\?v=[^"\r\n]+"',
                                    'src="static/article-entry.js"', shell_path.read_text()))
    shell = shell_path.read_bytes()
    stable_before = (tmp_path / "app/web/static/article-entry.js").read_text()
    for token in ("release-one", "release-two"):
        pipeline._bump_article_cache_queries(tmp_path, token)
        entry = (tmp_path / "app/web/static/article.js").read_text()
        meta = (tmp_path / "app/web/static/article-meta.js").read_text()
        stable_entry = (tmp_path / "app/web/static/article-entry.js").read_text()
        assert f'import("./article-meta.js?v={token}")' in entry
        if entry_mode == "legacy-stable":
            assert f'import "./article.js?v={token}";' in stable_entry
            assert shell_path.read_bytes() == shell
        else:
            assert stable_entry == stable_before
            assert f'src="static/article.js?v={token}"' in shell_path.read_text()
        hydration_entry = (tmp_path / "app/web/static/article-hydration-entry-v1.js").read_text()
        assert f'export {{ articleHydrationV1 }} from "./article.js?v={token}";' in hydration_entry
        assert f'article-registry.js?v={token}' in meta and f'article-locales.js?v={token}' in meta
        assert "article-content-loader.js?v=article-loader-20261227-1" in entry
        assert (tmp_path / "app/web/static/article-content-loader.js").read_bytes() == loader


@lru_cache(maxsize=1)
def _fanout_behavior_metrics():
    """原 release gate 共用一次真正 JS 行為驗證，不在 import 階段執行。"""
    result = subprocess.run(["node", "--experimental-vm-modules", str(FANOUT_ROOT / "tests/fixtures/article_resource_fanout.mjs"), str(FANOUT_ROOT)],
                            capture_output=True, text=True, timeout=60, check=True)
    return json.loads(result.stdout)


def test_article_fanout_js_parity_loader_and_metadata_cost():
    metrics = _fanout_behavior_metrics()
    assert metrics["bodyBuildersForbidden"] and metrics["staticModules"] == 3
    assert metrics["emptyBodyPreservesSSR"] and metrics["nullPreservesSSR"]


@pytest.mark.parametrize("value", [None, "", "   ", "2026-12-01"])
def test_article_fanout_date_override_uses_article_authority(_fanout_renderer, value):
    ns, _, index = _fanout_renderer
    meta = _fanout_article()
    for key in ("published", "updated"):
        meta[key] = value
    content = json.loads(ns["_article_hydration_payload"](meta))["content"]
    for key in ("published", "updated"):
        assert content[key] == (value if value and value.strip() else "")


def test_article_fanout_personality_0002_does_not_restore_legacy_fallback_dates(_fanout_renderer):
    ns, _, index = _fanout_renderer
    case = _fanout_behavior_metrics()["dateCase"]
    path = case["path"]
    index[path] = case["metadata"]
    meta = {**_fanout_article(path), "published": "", "updated": ""}
    content = json.loads(ns["_article_hydration_payload"](meta))["content"]
    # 保留舊客戶端預設值作反例；新 payload 與初始 HTML 都沿原始缺資料。
    assert case["clientDates"]["published"] == case["seoDates"]["datePublished"]
    assert case["clientDates"]["updated"] == case["seoDates"]["dateModified"]
    assert content["published"] == content["updated"] == ""
    assert index[path] == case["metadata"]


def test_article_fanout_new_article_refuses_legacy_loader_before_execution():
    """新入口遺失payload的保底能力不能被快取舊loader悄悄降級。"""
    script = r'''import fs from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";
const frame = vm.createContext({ oldRan: false });
const article = new vm.SourceTextModule(fs.readFileSync("app/web/static/article.js", "utf8"), { context: frame });
const previous = new vm.SourceTextModule("globalThis.oldRan = true; export async function loadArticleContent() {}", { context: frame });
const seo = new vm.SourceTextModule("export function applyArticleSeo() {}", { context: frame });
await assert.rejects(article.link((name) => name.includes("article-content-loader.js") ? previous : seo), /articleHydrationPayloadRequiredV2/);
assert.equal(frame.oldRan, false);
console.log("PASS_LINK_REFUSED_OLD_LOADER");
'''
    result = subprocess.run(["node", "--experimental-vm-modules", "--input-type=module", "-e", script],
                            cwd=FANOUT_ROOT, capture_output=True, text=True, check=True, timeout=10)
    assert "PASS_LINK_REFUSED_OLD_LOADER" in result.stdout


@pytest.mark.parametrize("locale", ["en", "ja", "ko"])
def test_translation_reader_warm_cache_tracks_two_publications(tmp_path, _fanout_renderer, locale):
    """重用實際四小時資產快取時，新發翻譯仍必須取得當輪 registry。"""
    ns, calls, _ = _fanout_renderer
    for name in ("article.html", "static/article.js", "static/article-entry.js", "static/article-meta.js",
                 "static/article-hydration-entry-v1.js"):
        target = tmp_path / "app/web" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(FANOUT_ROOT / "app/web" / name, target)
    ns["WEB_DIR"] = tmp_path / "app/web"
    cache = {}

    def warm_asset(reference):
        key = reference.removeprefix("./")
        if not key.startswith("/static/"):
            key = "/static/" + key
        if key not in cache:
            cache[key] = (ns["WEB_DIR"] / key.split("?", 1)[0].lstrip("/")).read_text()
        return cache[key]

    meta = {**_fanout_article(), "path": f"/{locale}{FANOUT_PATHS[0]}",
            "canonical": f"{FANOUT_ORIGIN}/{locale}{FANOUT_PATHS[0]}"}
    for token in ("translation-release-one", "translation-release-two"):
        pipeline._bump_article_cache_queries(tmp_path, token)
        markup = ns["render_article_shell_from_meta"](meta).body.decode()
        references = re.findall(r'<script type="module" src="([^"]+)"></script>', markup)
        assert len(references) == 1
        reference = references[0]
        javascript = warm_asset(reference)
        if "article-entry.js" in reference:
            child = re.search(r'import "([^"]+)"', javascript)
            assert child
            javascript = warm_asset(child.group(1))
        assert f'article-meta.js?v={token}' in javascript, "暖快取仍使用舊版翻譯 registry 圖"
        assert 'id="article-hydration"' not in markup
    assert calls == []


def test_translation_versioned_raw_entry_keeps_chinese_ssr_stable(tmp_path, _fanout_renderer):
    """原 Publisher 已支援的換 v 入口，不得使中文 SSR 每輪改寫或重算正文。"""
    ns, calls, _ = _fanout_renderer
    for name in ("article.html", "static/article.js", "static/article-entry.js", "static/article-meta.js",
                 "static/article-hydration-entry-v1.js"):
        target = tmp_path / "app/web" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(FANOUT_ROOT / "app/web" / name, target)
    ns["WEB_DIR"] = tmp_path / "app/web"
    policy = tmp_path / "app/core/article_publication_policy_v2.json"
    policy.parent.mkdir(parents=True)
    shutil.copyfile(FANOUT_ROOT / "app/core/article_publication_policy_v2.json", policy)
    shell = ns["WEB_DIR"] / "article.html"
    shell.write_text(shell.read_text().replace('src="static/article-entry.js"',
                                             'src="static/article.js?v=translation-initial"'))
    rendered = []
    for token in ("translation-release-one", "translation-release-two"):
        pipeline._bump_article_cache_queries(tmp_path, token)
        rendered.append(ns["render_article_shell_from_meta"](_fanout_article()).body)
        assert b'src="/static/article-hydration-entry-v1.js"' in rendered[-1]
        assert token.encode() not in rendered[-1]
    assert rendered[0] == rendered[1]
    assert len(calls) == 1


@pytest.mark.parametrize("path", NATIVE_PUBLIC_ARTICLE_PATHS)
def test_native_public_article_has_target_language_and_canonical(path: str) -> None:
    """既有發布fixture注入已接受的母語route；中文契約仍沿原清單。"""
    response = TestClient(app).get(path)
    assert response.status_code == 200
    locale = path.split("/")[1]
    assert re.search(rf'<html\b[^>]*\blang="{locale}"', response.text)
    data = json.loads(re.search(
        r'<script type="application/ld\+json" id="article-jsonld">(.*?)</script>',
        response.text, re.S,
    ).group(1))
    assert data["inLanguage"] == locale
    assert data["url"] == f"https://www.mysticpantheon.com{path}"
    assert re.search(r"<h2\b", response.text)
