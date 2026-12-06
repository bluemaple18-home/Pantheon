from datetime import date, datetime, time, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
import sys
from xml.sax.saxutils import escape


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts.agy_seo_copy_pipeline import feed_article_metadata  # noqa: E402


WEB_DIR = Path("app/web")
FEED_PATH = WEB_DIR / "feed.xml"
SITE_ORIGIN = "https://www.mysticpantheon.com"
FEED_PUB_DATE = "Fri, 10 Jul 2026 00:00:00 +0800"
FEED_BUILD_DATE = "Sun, 12 Jul 2026 00:00:00 +0800"
FEED_TIMEZONE = timezone(timedelta(hours=8))


def xml_text(value: str) -> str:
    return escape(str(value or ""), {'"': "&quot;"})


def article_pub_date(article: dict[str, str]) -> str:
    published = article.get("published") or ""
    if not published:
        return FEED_PUB_DATE
    published_at = datetime.combine(date.fromisoformat(published), time.min, tzinfo=FEED_TIMEZONE)
    return format_datetime(published_at)


def build_item(article: dict[str, str]) -> str:
    link = f"{SITE_ORIGIN}{article['route']}"
    return "\n".join(
        [
            "    <item>",
            f"      <title>{xml_text(article['title'])}</title>",
            f"      <link>{xml_text(link)}</link>",
            f"      <guid isPermaLink=\"true\">{xml_text(link)}</guid>",
            f"      <pubDate>{article_pub_date(article)}</pubDate>",
            f"      <category>{xml_text(article['product_label'])}</category>",
            f"      <description>{xml_text(article['description'])}</description>",
            "    </item>",
        ]
    )


def build_feed() -> str:
    items = "\n".join(build_item(article) for article in feed_article_metadata(REPO_ROOT))
    return "\n".join(
        [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
            "  <channel>",
            "    <title>Pantheon 最新文章</title>",
            f"    <link>{SITE_ORIGIN}/articles</link>",
            "    <description>Pantheon 以繁體中文整理塔羅、人格、命盤、星座與人生方向文章。</description>",
            "    <language>zh-TW</language>",
            f"    <lastBuildDate>{FEED_BUILD_DATE}</lastBuildDate>",
            f"    <atom:link href=\"{SITE_ORIGIN}/feed/\" rel=\"self\" type=\"application/rss+xml\" />",
            items,
            "  </channel>",
            "</rss>",
            "",
        ]
    )


def main() -> None:
    FEED_PATH.write_text(build_feed(), encoding="utf-8")
    print(FEED_PATH)


if __name__ == "__main__":
    main()
