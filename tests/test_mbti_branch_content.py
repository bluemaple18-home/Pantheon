"""MBTI 64 分支內容一致性；獨立成檔，不列入每次發文的檢查，避免單篇問題擋下其他文章。"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import scripts.agy_seo_copy_pipeline as pipeline

POPULAR_NAMES = {"A": "果斷", "O": "糾結", "H": "溫暖", "C": "高冷"}


def test_published_mbti_branches_use_quiz_definitions() -> None:
    """文章對 64 分支的解釋須與測驗結果同一套名稱，避免同一類型兩種說法。"""
    from app.calculators.mbti import DIMENSIONS

    root = Path(__file__).resolve().parents[1]
    script = """
import { listArticleRecords, getArticlePath } from "./app/web/static/article-registry.js";
import { buildArticleContent } from "./app/web/static/article-meta.js";
const found = listArticleRecords()
  .filter((r) => /^[EI][NS][TF][JP]-[AO][HC]( |$)/.test(r.primaryKeyword) && /^MBTI-(64|BRANCH|INTP)-/.test(r.id))
  .map((r) => ({ keyword: r.primaryKeyword.slice(0, 7), content: buildArticleContent(getArticlePath(r), "https://www.mysticpantheon.com") }));
console.log(JSON.stringify(found));
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], cwd=root, check=True, capture_output=True, text=True)
    articles = json.loads(result.stdout)
    labels = {
        letter: label
        for first, second, first_label, second_label in (DIMENSIONS["AO"], DIMENSIONS["HC"])
        for letter, label in ((first, first_label), (second, second_label))
    }
    assert len({article["keyword"] for article in articles}) == len(articles) == 36
    for article in articles:
        first, second = article["keyword"][-2:]
        opening = "".join("".join(section["paragraphs"]) for section in article["content"]["bodySections"][:1])
        assert labels[first] in opening and labels[second] in opening, article["keyword"]
        text = json.dumps(article["content"], ensure_ascii=False)
        popular = f"{POPULAR_NAMES[first]} × {POPULAR_NAMES[second]}"
        assert popular in article["content"]["description"], article["keyword"]
        assert "64 型人格" in opening and "官方 MBTI" in opening, article["keyword"]
        assert not pipeline._claims_pantheon_origin(text), article["keyword"]
        for stale in ("Pantheon 64 分支", "Pantheon 亞型", "主動掌舵", "彈性流動", "高焦慮與高防禦", "水平探索"):
            assert stale not in text, (article["keyword"], stale)


def test_mbti_64_branches_are_all_published_or_queued() -> None:
    """16 型 × 4 分支缺一不可；待寫題目的分支定義須與測驗結果一致。"""
    from app.calculators.mbti import DIMENSIONS
    from scripts.generate_content_matrix_v2 import MBTI_TYPES

    root = Path(__file__).resolve().parents[1]
    rows = pipeline._matrix_rows((root / pipeline.MATRIX_PLAN).read_text(encoding="utf-8"))
    by_id = {row["id"]: row for row in rows}
    inventory = pipeline._registry_inventory(root)
    published = " ".join(str(record.get("title") or "") for record in inventory)
    meaning = {
        letter: label
        for first, second, first_label, second_label in (DIMENSIONS["AO"], DIMENSIONS["HC"])
        for letter, label in ((first, first_label), (second, second_label))
    }
    for code, _name in MBTI_TYPES:
        for branch in ("AH", "AC", "OH", "OC"):
            keyword = f"{code}-{branch}"
            row = by_id.get(f"MBTI-{keyword}")
            assert row is not None or keyword in published, keyword
            if row is None or keyword in published:
                continue
            assert row["primaryKeyword"] == f"{keyword} 是什麼"
            assert row["title"].startswith(row["primaryKeyword"])
            assert 20 <= len(row["title"]) <= 45
            assert f"{meaning[branch[0]]} × {meaning[branch[1]]}" in row["intent"]
            assert f"{POPULAR_NAMES[branch[0]]} × {POPULAR_NAMES[branch[1]]}" in row["intent"]
            assert "網路流行的 64 型人格" in row["intent"]
            assert not pipeline._claims_pantheon_origin(row["intent"]), keyword
