"""驗證封面按語系與文章精準套用，並保留未配圖頁的分享圖。"""
from fastapi.testclient import TestClient

from main import app


def test_article_cover_routes():
    client = TestClient(app)
    for route in (
        "/articles/astrology/astrology-0037",
        "/en/articles/personality/v2-mbti-pair-intj-isfj-conflict",
        "/ja/articles/astrology/zodiac-taurus-reply-pace",
        "/ko/articles/personality/v2-mbti-pair-infp-esfj-long-term",
    ):
        page = client.get(route)
        assert page.status_code == 200
        locale, tail = route.split("/articles/")
        src = f"/static/article-covers/{locale.strip('/') or 'zh-Hant'}/{tail}.webp"
        assert f'class="article-cover" src="{src}"' in page.text
        assert page.text.count(f'content="https://www.mysticpantheon.com{src}"') == 2
        assert 'property="og:image:alt"' in page.text
        assert client.get(src).headers["content-type"] == "image/webp"
    hub = client.get("/articles/intents/love")
    assert hub.status_code == 200
    assert 'class="article-cover"' not in hub.text
    assert 'property="og:image" content="https://www.mysticpantheon.com/static/pantheon-orb-alpha-poster.webp"' in hub.text
