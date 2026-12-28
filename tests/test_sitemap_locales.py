"""驗證 Pages 語系 Sitemap 拆分契約。"""
import xml.etree.ElementTree as ET

import pytest

from scripts.build_pages_seo import LOCALES, SITE_ORIGIN, SITEMAP_NS, split_sitemap

NS = {"s": SITEMAP_NS}


def write_source(web, paths):
    """建立含真實欄位形狀與擴充節點的測試總表。"""
    entries = "".join(
        f"<url><loc>{SITE_ORIGIN}{path}</loc><lastmod>2026-01-02</lastmod>"
        "<x:extra>保留</x:extra></url>" for path in paths
    )
    data = (f'<urlset xmlns="{SITEMAP_NS}" xmlns:x="urn:example">'
            f"{entries}</urlset>").encode()
    (web / "sitemap.xml").write_bytes(data)
    return data


def locations(path):
    return [node.text for node in ET.parse(path).findall("s:url/s:loc", NS)]


def test_partition_preserves_source_and_extensions(tmp_path):
    paths = ["/articles", *(f"/{code}/a" for code in LOCALES if code != "zh-Hant"), "/enough"]
    original = write_source(tmp_path, paths)
    split_sitemap(tmp_path)
    assert (tmp_path / "sitemap.xml").read_bytes() == original
    all_locations = []
    for locale in LOCALES:
        path = tmp_path / f"sitemap-{locale}.xml"
        all_locations.extend(locations(path))
        for entry in ET.parse(path).getroot():
            assert entry.find("s:lastmod", NS).text == "2026-01-02"
            assert entry.find("{urn:example}extra").text == "保留"
    assert len(all_locations) == len(set(all_locations)) == len(paths)
    assert set(all_locations) == {SITE_ORIGIN + path for path in paths}
    assert locations(tmp_path / "sitemap-zh-Hant.xml") == [
        SITE_ORIGIN + "/articles", SITE_ORIGIN + "/enough"]
    index = ET.parse(tmp_path / "sitemap-index.xml")
    assert [n.text for n in index.findall("s:sitemap/s:loc", NS)] == [
        f"{SITE_ORIGIN}/sitemap-{locale}.xml" for locale in LOCALES]


def test_regeneration_and_empty_locale(tmp_path):
    write_source(tmp_path, ["/articles"])
    split_sitemap(tmp_path)
    assert not (tmp_path / "sitemap-en.xml").exists()
    write_source(tmp_path, ["/articles", "/en", "/ja", "/ko", "/enough", "/xx/test"])
    split_sitemap(tmp_path)
    for locale in ("en", "ja", "ko"):
        assert locations(tmp_path / f"sitemap-{locale}.xml") == [f"{SITE_ORIGIN}/{locale}"]
    assert locations(tmp_path / "sitemap-zh-Hant.xml") == [
        SITE_ORIGIN + "/articles", SITE_ORIGIN + "/enough", SITE_ORIGIN + "/xx/test"]
    write_source(tmp_path, ["/articles", "/ja/new"])
    split_sitemap(tmp_path)
    assert not (tmp_path / "sitemap-en.xml").exists()
    assert not (tmp_path / "sitemap-ko.xml").exists()
    index = ET.parse(tmp_path / "sitemap-index.xml")
    urls = [n.text for n in index.findall("s:sitemap/s:loc", NS)]
    assert urls == [f"{SITE_ORIGIN}/sitemap-{locale}.xml" for locale in ("zh-Hant", "ja")]
    for url in urls:
        assert locations(tmp_path / url.rsplit("/", 1)[1])


def test_empty_source_preserves_existing_outputs(tmp_path):
    write_source(tmp_path, ["/articles", "/en/a"])
    split_sitemap(tmp_path)
    write_source(tmp_path, [])
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(ValueError, match="總表不得為空"):
        split_sitemap(tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_reject_duplicate_and_foreign_urls(tmp_path):
    write_source(tmp_path, ["/a", "/a"])
    with pytest.raises(ValueError):
        split_sitemap(tmp_path)
    (tmp_path / "sitemap.xml").write_text(
        f'<urlset xmlns="{SITEMAP_NS}"><url><loc>https://example.org/a</loc></url></urlset>')
    with pytest.raises(ValueError):
        split_sitemap(tmp_path)


def test_new_locale_appears_with_first_page(tmp_path, monkeypatch):
    from scripts import build_pages_seo

    monkeypatch.setattr(build_pages_seo, "LOCALES", (*LOCALES, "fr"))
    for paths in (["/articles"], ["/articles", "/fr/articles"]):
        write_source(tmp_path, paths)
        split_sitemap(tmp_path)
        index = ET.parse(tmp_path / "sitemap-index.xml")
        indexed = [n.text for n in index.findall("s:sitemap/s:loc", NS)]
        assert (f"{SITE_ORIGIN}/sitemap-fr.xml" in indexed) == (len(paths) == 2)
    assert locations(tmp_path / "sitemap-fr.xml") == [f"{SITE_ORIGIN}/fr/articles"]
