from __future__ import annotations

import json

from scripts.gsc_daily_inspection import (
    classify_records,
    compare_classifications,
    compare_snapshots,
    extract_declared_breadcrumbs,
    inspect_records,
    load_sitemap_urls,
    normalize_inspection,
    plan_inspection,
    sitemap_urls_from_bytes,
)


def test_sitemap_urlset_and_index_are_same_origin_and_unique() -> None:
    index = b"""<?xml version="1.0"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://www.mysticpantheon.com/a.xml</loc></sitemap>
      <sitemap><loc>https://www.mysticpantheon.com/b.xml</loc></sitemap>
    </sitemapindex>"""
    child_a = b"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://www.mysticpantheon.com/articles/a</loc></url>
    </urlset>"""
    child_b = b"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://www.mysticpantheon.com/articles/a</loc></url>
      <url><loc>https://www.mysticpantheon.com/articles/b</loc></url>
    </urlset>"""
    fixtures = {
        "https://www.mysticpantheon.com/sitemap.xml": index,
        "https://www.mysticpantheon.com/a.xml": child_a,
        "https://www.mysticpantheon.com/b.xml": child_b,
    }
    assert sitemap_urls_from_bytes(index)[0] == "sitemapindex"
    assert load_sitemap_urls(
        "https://www.mysticpantheon.com/sitemap.xml",
        request_bytes=fixtures.__getitem__,
    ) == [
        "https://www.mysticpantheon.com/articles/a",
        "https://www.mysticpantheon.com/articles/b",
    ]


def test_extracts_breadcrumb_urls_from_jsonld_graph() -> None:
    payload = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": 2,
                        "name": "文章",
                        "item": {"@id": "https://www.mysticpantheon.com/articles/a"},
                    },
                    {
                        "@type": "ListItem",
                        "position": 1,
                        "name": "首頁",
                        "item": "https://www.mysticpantheon.com/",
                    },
                ],
            }
        ],
    }
    html = f'<script type="application/ld+json">{json.dumps(payload, ensure_ascii=False)}</script>'
    breadcrumbs, errors = extract_declared_breadcrumbs(html)
    assert errors == []
    assert breadcrumbs == [
        {
            "items": [
                {"position": 1, "name": "首頁", "url": "https://www.mysticpantheon.com/"},
                {"position": 2, "name": "文章", "url": "https://www.mysticpantheon.com/articles/a"},
            ]
        }
    ]


def test_normalizes_index_and_gsc_breadcrumb_result() -> None:
    normalized = normalize_inspection(
        {
            "inspectionResultLink": "https://search.google.com/search-console/inspect",
            "indexStatusResult": {
                "verdict": "PASS",
                "coverageState": "Submitted and indexed",
                "indexingState": "INDEXING_ALLOWED",
                "pageFetchState": "SUCCESSFUL",
                "lastCrawlTime": "2026-07-24T00:00:00Z",
            },
            "richResultsResult": {
                "verdict": "PASS",
                "detectedItems": [
                    {
                        "richResultType": "Breadcrumbs",
                        "items": [{"name": "Unnamed item", "issues": []}],
                    }
                ],
            },
        }
    )
    assert normalized["index"]["verdict"] == "PASS"
    assert normalized["index"]["coverageState"] == "Submitted and indexed"
    assert normalized["gsc_breadcrumb"] == {
        "detected": True,
        "verdict": "PASS",
        "items": [{"name": "Unnamed item", "issues": []}],
    }


def test_normalizes_localized_gsc_breadcrumb_type() -> None:
    normalized = normalize_inspection(
        {
            "richResultsResult": {
                "verdict": "PASS",
                "detectedItems": [{"richResultType": "導覽標記", "items": [{"name": "未命名的項目"}]}],
            }
        }
    )
    assert normalized["gsc_breadcrumb"]["detected"] is True


def test_compares_index_and_breadcrumb_url_changes() -> None:
    previous = {
        "observation_date": "2026-07-23",
        "records": [
            {
                "url": "https://www.mysticpantheon.com/a",
                "inspection": {"index": {"verdict": "NEUTRAL"}},
                "declared_breadcrumb": {
                    "breadcrumbs": [{"items": [{"url": "https://www.mysticpantheon.com/old"}]}]
                },
            },
            {"url": "https://www.mysticpantheon.com/removed"},
        ],
    }
    current = [
        {
            "url": "https://www.mysticpantheon.com/a",
            "inspection": {"index": {"verdict": "PASS"}},
            "declared_breadcrumb": {
                "breadcrumbs": [{"items": [{"url": "https://www.mysticpantheon.com/new"}]}]
            },
        },
        {"url": "https://www.mysticpantheon.com/added"},
    ]
    changes = compare_snapshots(previous, current)
    assert changes["baseline"] is False
    assert changes["urls_added"] == ["https://www.mysticpantheon.com/added"]
    assert changes["urls_removed"] == ["https://www.mysticpantheon.com/removed"]
    assert changes["index_changes"][0]["fields"]["verdict"] == {
        "before": "NEUTRAL",
        "after": "PASS",
    }
    assert changes["breadcrumb_url_changes"][0] == {
        "url": "https://www.mysticpantheon.com/a",
        "before": [["https://www.mysticpantheon.com/old"]],
        "after": [["https://www.mysticpantheon.com/new"]],
    }


def test_inspection_keeps_failed_url_with_structured_warning() -> None:
    class FakeClient:
        def inspect_url(self, _property_url: str, inspection_url: str) -> dict:
            if inspection_url.endswith("/bad"):
                raise RuntimeError("inspection failed")
            return {"indexStatusResult": {"verdict": "PASS"}}

    html = b"""<script type="application/ld+json">
    {"@type":"BreadcrumbList","itemListElement":[{"position":1,"name":"Home","item":"https://www.mysticpantheon.com/"}]}
    </script>"""
    records, warnings = inspect_records(
        ["https://www.mysticpantheon.com/good", "https://www.mysticpantheon.com/bad"],
        property_url="sc-domain:mysticpantheon.com",
        client=FakeClient(),  # type: ignore[arg-type]
        inspection_interval=0,
        workers=2,
        request_bytes=lambda _url: html,
    )
    assert [record["url"] for record in records] == [
        "https://www.mysticpantheon.com/good",
        "https://www.mysticpantheon.com/bad",
    ]
    assert records[1]["inspection"] == {"available": False}
    assert records[0]["inspection"]["available"] is True
    assert warnings[0]["reason_code"] == "URL_INSPECTION_FAILED"
    assert warnings[0]["record"] == "https://www.mysticpantheon.com/bad"


def test_classifies_index_and_breadcrumb_research_groups() -> None:
    records = [
        {
            "url": "https://www.mysticpantheon.com/indexed-breadcrumb",
            "inspection": {
                "available": True,
                "index": {"verdict": "PASS", "coverageState": "Submitted and indexed"},
                "gsc_breadcrumb": {"detected": True},
            },
            "declared_breadcrumb": {"present": True},
        },
        {
            "url": "https://www.mysticpantheon.com/indexed-gap",
            "inspection": {
                "available": True,
                "index": {"verdict": "PASS"},
                "gsc_breadcrumb": {"detected": False},
            },
            "declared_breadcrumb": {"present": True},
        },
        {
            "url": "https://www.mysticpantheon.com/not-indexed",
            "inspection": {
                "available": True,
                "index": {"verdict": "NEUTRAL", "coverageState": "Crawled - currently not indexed"},
                "gsc_breadcrumb": {"detected": False},
            },
            "declared_breadcrumb": {"present": True},
        },
        {
            "url": "https://www.mysticpantheon.com/unknown",
            "inspection": {"available": False},
            "declared_breadcrumb": {"present": False},
        },
    ]
    classification = classify_records(records)
    assert classification["counts"]["indexed_gsc_breadcrumb"] == 1
    assert classification["counts"]["indexed_declared_not_recognized"] == 1
    assert classification["counts"]["not_indexed_declared_breadcrumb"] == 1
    assert classification["counts"]["unknown"] == 1
    assert classification["non_indexed_reason_counts"] == {
        "Crawled - currently not indexed": 1
    }
    assert len(classification["diagnosis_queue"]) == 3

    changes = compare_classifications(
        {"classification": {"groups": {"unknown": ["https://www.mysticpantheon.com/unknown"]}}},
        classification,
    )
    assert changes["unknown"]["entered"] == []
    assert changes["unknown"]["left"] == []
    assert changes["indexed_gsc_breadcrumb"]["entered"] == [
        "https://www.mysticpantheon.com/indexed-breadcrumb"
    ]


def _record(url: str, verdict: str, inspected_on: str | None = None) -> dict[str, object]:
    record: dict[str, object] = {
        "url": url,
        "inspection": {"available": True, "index": {"verdict": verdict}},
        "declared_breadcrumb": {"available": True, "present": False, "breadcrumbs": []},
    }
    if inspected_on is not None:
        record["inspected_on"] = inspected_on
    return record


def test_plan_prefers_unseen_then_stalest_and_carries_the_rest() -> None:
    previous = {
        "observation_date": "2026-12-10",
        "records": [
            _record("u/fresh", "PASS", "2026-12-10"),
            _record("u/legacy", "PASS"),  # 舊格式沒有逐筆日期，視同快照日期。
            _record("u/stale", "PASS", "2026-12-08"),
            _record("u/not-indexed", "NEUTRAL", "2026-12-10"),
            {"url": "u/failed", "inspection": {"available": False}, "inspected_on": None},
        ],
    }
    urls = ["u/failed", "u/fresh", "u/legacy", "u/new", "u/not-indexed", "u/stale"]
    planned, carried = plan_inspection(urls, previous, daily_limit=4)
    assert planned == ["u/failed", "u/new", "u/not-indexed", "u/stale"]
    assert {url: record["inspected_on"] for url, record in carried.items()} == {
        "u/fresh": "2026-12-10",
        "u/legacy": "2026-12-10",
    }


def test_daily_rotation_covers_every_url_without_starvation() -> None:
    urls = [f"u/{index:04d}" for index in range(2_447)]
    snapshot = None
    seen: set[str] = set()
    for day in ("2026-12-26", "2026-12-27", "2026-12-28", "2026-12-29"):
        planned, carried = plan_inspection(urls, snapshot, daily_limit=1_900)
        assert len(planned) == 1_900
        assert set(planned) | set(carried) == set(urls)
        assert not set(planned) & set(carried)
        # 即使全部都未收錄，也不能讓同一批每天重查而餓死其他網址。
        records = [_record(url, "NEUTRAL", day) for url in planned] + list(carried.values())
        if snapshot is not None:
            changes = compare_snapshots(snapshot, records)
            assert changes["urls_added"] == changes["urls_removed"] == []
            assert changes["index_changes"] == [], "首次查到結果與沿用結果都不算變化"
        snapshot = {"observation_date": day, "records": records}
        seen |= set(planned)
        if day == "2026-12-27":
            assert seen == set(urls), "兩天內每個網址都要查過"


def test_main_writes_rotating_snapshot_with_honest_coverage(tmp_path, monkeypatch, capsys) -> None:
    from scripts import gsc_daily_inspection as module

    class Client:
        def __init__(self, _token: str) -> None:
            self.inspected: list[str] = []

        def list_properties(self) -> list[dict[str, str]]:
            return [{"siteUrl": "sc-domain:mysticpantheon.com"}]

        def inspect_url(self, _property: str, url: str) -> dict[str, object]:
            return {"indexStatusResult": {"verdict": "PASS"}}

    monkeypatch.setattr(module, "GscReadonlyClient", Client)
    monkeypatch.setattr(module, "access_token", lambda: "token")
    monkeypatch.setattr(module, "load_sitemap_urls", lambda *_args, **_kwargs: ["u/a", "u/b", "u/c"])
    original = module.inspect_records
    monkeypatch.setattr(
        module, "inspect_records",
        lambda urls, **kwargs: original(urls, **kwargs, request_bytes=lambda _url: b"<html></html>"),
    )
    base = ["--property", "sc-domain:mysticpantheon.com", "--output-root", str(tmp_path),
            "--daily-limit", "2", "--inspection-interval", "0"]
    coverages = []
    for day in ("2026-12-26", "2026-12-27"):
        assert module.main([*base, "--observation-date", day]) == 0
        snapshot = json.loads((tmp_path / f"{day}.json").read_text())
        assert snapshot["url_count"] == len(snapshot["records"]) == 3
        coverages.append((snapshot["complete"], snapshot["inspection_coverage"]))
    assert coverages == [
        (False, {"daily_limit": 2, "inspected_today": 2, "carried_over": 0, "pending": 1,
                 "oldest_inspected_on": "2026-12-26"}),
        (True, {"daily_limit": 2, "inspected_today": 2, "carried_over": 1, "pending": 0,
                "oldest_inspected_on": "2026-12-26"}),
    ]
    capsys.readouterr()
