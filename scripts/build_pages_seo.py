"""Cloudflare Pages 專用建置：在原生暫存副本套用 SEO 差異，只匯出網站。"""
from __future__ import annotations

import argparse
import re
from copy import deepcopy
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.article_tag_archives import build_archives
from scripts.article_internal_links import apply_internal_links, hub_pages, topic_pages  # noqa: E402
from scripts.pantheon_locales import SITE_LOCALE_CODES  # noqa: E402


SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
SITE_ORIGIN = "https://www.mysticpantheon.com"
LOCALES = SITE_LOCALE_CODES


def split_sitemap(web: Path) -> None:
    """依正式網址拆分總表，保留每筆 URL 的完整子節點。"""
    tag = lambda name: f"{{{SITEMAP_NS}}}{name}"
    root = ET.parse(web / "sitemap.xml").getroot()
    if root.tag != tag("urlset"):
        raise ValueError("總表根節點必須為 urlset")
    groups = {locale: ET.Element(tag("urlset")) for locale in LOCALES}
    seen = set()
    for entry in root:
        if entry.tag != tag("url"):
            raise ValueError("總表包含非 URL 節點")
        locations = entry.findall(tag("loc"))
        if len(locations) != 1 or not locations[0].text:
            raise ValueError("URL 必須有唯一 loc")
        loc = locations[0].text
        parts = urlsplit(loc)
        if (loc != loc.strip() or parts.scheme != "https"
                or parts.netloc != "www.mysticpantheon.com"
                or parts.fragment or loc in seen):
            raise ValueError(f"無效或重複的正式網址：{loc}")
        seen.add(loc)
        locale = next((lang for lang in LOCALES[1:]
                       if parts.path == f"/{lang}" or parts.path.startswith(f"/{lang}/")), "zh-Hant")
        groups[locale].append(deepcopy(entry))
    if not seen:
        raise ValueError("總表不得為空")
    active = [locale for locale in LOCALES if len(groups[locale])]
    index = ET.Element(tag("sitemapindex"))
    for locale in active:
        item = ET.SubElement(index, tag("sitemap"))
        ET.SubElement(item, tag("loc")).text = f"{SITE_ORIGIN}/sitemap-{locale}.xml"

    # 僅清除舊索引列出的本功能子表，避免刪除其他檔案。
    index_path = web / "sitemap-index.xml"
    stale = []
    if index_path.exists():
        previous = ET.parse(index_path).getroot()
        if previous.tag != tag("sitemapindex"):
            raise ValueError("既有索引格式錯誤")
        previous_locations = {node.text for node in previous.findall(f"{tag('sitemap')}/{tag('loc')}")}
        for locale in LOCALES:
            path = web / f"sitemap-{locale}.xml"
            if (locale not in active and path.exists()
                    and f"{SITE_ORIGIN}/{path.name}" in previous_locations):
                if ET.parse(path).getroot().tag != tag("urlset"):
                    raise ValueError(f"既有子表格式錯誤：{path.name}")
                stale.append(path)
    for locale in active:
        ET.ElementTree(groups[locale]).write(web / f"sitemap-{locale}.xml",
                                             encoding="utf-8", xml_declaration=True)
    ET.ElementTree(index).write(index_path, encoding="utf-8", xml_declaration=True)
    for path in stale:
        path.unlink()


def apply_family_scenes(web: Path) -> None:
    """依既有路由套用系列效果。首頁沿用原本的互動背景。"""
    pages = {page: "product" for page, _, category in hub_pages(web) if category}
    for page in topic_pages(web).values():
        pages[page] = "topic"
    pages.update({page: "tag" for page in web.glob("seo/**/topics/*/page/*/index.html")})
    for page, kind in pages.items():
        markup = page.read_text()
        if 'class="article-screen archive-screen"' in markup:
            kind = "tag"
        assets = ('<link rel="stylesheet" href="/static/article-family-effects.css?v=12">'
                  '<script defer src="/static/article-family-effects.js?v=8"></script>')
        sky = ('<div class="family-sky" aria-hidden="true"><i class="family-sheen"></i>'
               '<i class="family-ripple"></i></div>')
        markup = markup.replace("</head>", assets + "</head>", 1)
        markup, count = re.subn(r"<body\b([^>]*)>", lambda m: f'<body{m[1]} data-family-scene="{kind}">{sky}',
                                markup, count=1)
        if count != 1:
            raise ValueError(f"無法加入系列效果：{page}")
        page.write_text(markup)


def build(output: Path) -> None:
    """原 checkout 與 Publisher runtime 不寫入；Git 快照與建置副本同生共滅。"""
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("Pages建置需要支援tarfile data filter的Python；請使用已驗3.12.12")
    output = output.absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"建置輸出已存在，拒絕覆寫：{output}")
    source_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    with tempfile.TemporaryDirectory(prefix="pantheon-pages-") as temporary:
        stage = Path(temporary) / "source"
        stage.mkdir()
        archive = Path(temporary) / "source.tar"
        with archive.open("wb") as handle:
            subprocess.run(["git", "archive", "--format=tar", source_sha], cwd=ROOT,
                           stdout=handle, check=True)
        with tarfile.open(archive) as package:
            package.extractall(stage, filter="data")
        patch = stage / "config/pages_seo_build.patch"
        subprocess.run(["git", "apply", "--check", str(patch)], cwd=stage, check=True)
        subprocess.run(["git", "apply", str(patch)], cwd=stage, check=True)
        subprocess.run([sys.executable, "-B", "scripts/prerender_article_shells.py"],
                       cwd=stage, check=True)
        try:
            print(f"站內連結：{apply_internal_links(stage / 'app/web')}")
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            # 連結是加分項；算不出來就照原頁面上線，不能擋住發文。
            print(f"站內連結略過，沿用原頁面：{type(error).__name__}: {error}", file=sys.stderr)
        print(f"標籤匯總頁：{build_archives(stage / 'app/web')}")
        apply_family_scenes(stage / "app/web")
        web = stage / "app/web"
        subprocess.run([sys.executable, "-B", "-m", "scripts.product_pagination"], cwd=stage, check=True)
        split_sitemap(web)
        robots = web / "robots.txt"
        lines = robots.read_text().splitlines()
        index_hint = f"Sitemap: {SITE_ORIGIN}/sitemap-index.xml"
        if index_hint not in lines:
            robots.write_text("\n".join([*lines, index_hint, ""]))
        output.parent.mkdir(parents=True, exist_ok=True)
        # 同一建置的唯一輸出在完整複製後才交付；單一 writer 不覆蓋既存目錄。
        with tempfile.TemporaryDirectory(prefix=f".{output.name}-", dir=output.parent) as delivery:
            ready = Path(delivery) / "site"
            shutil.copytree(stage / "app/web", ready)
            if output.exists() or output.is_symlink():
                raise FileExistsError(f"建置輸出已存在，拒絕覆寫：{output}")
            ready.rename(output)
    print(f"Pages 網站輸出：{output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    build(parser.parse_args().output_dir)
