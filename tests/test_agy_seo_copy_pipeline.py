from __future__ import annotations

import io
import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from datetime import date
from pathlib import Path

import pytest
import scripts.agy_seo_copy_pipeline as pipeline
import scripts.agy_gemini_v4_broker as gemini_broker

from scripts.agy_gemini_outbox import ExternalWriterSchemaInvalid, build_external_request
from scripts.agy_seo_copy_pipeline import (
    CandidateValidationError,
    GeminiClient,
    apply_approved_candidates,
    article_sha256,
    body_sha256,
    build_approval,
    build_matrix_backlog,
    invalid_review_payload,
    prepare_matrix_runs,
    prepare_rewrite_batch,
    render_review_markdown,
    review_schema,
    validate_apply_gate,
    validate_candidate,
    validate_new_brief,
    validate_optimize_brief,
    validate_rewrite_brief,
    validate_review,
)
from scripts.gsc_opportunity_brief import (
    BriefSizeError,
    choose_single_property,
    select_opportunities,
    write_bounded_json,
)
from scripts.generate_content_matrix_v2 import build_payload as build_matrix_v2_payload
from scripts.generate_content_matrix_v2 import build_rows as build_matrix_v2_rows


AGY_V1_MATRIX_IDS = {
    "MBTI-INTP-AH",
    "MBTI-INTP-AC",
    "MBTI-INTP-OH",
    "MBTI-INTP-OC",
    "CHART-CYCLE-DECADE",
    "ASC-ARIES",
    "ASC-TAURUS",
    "ASC-GEMINI",
}

AGY_ASC_BATCH_02_IDS = {
    "ASC-CANCER",
    "ASC-LEO",
    "ASC-VIRGO",
    "ASC-LIBRA",
    "ASC-SCORPIO",
}

AGY_ASC_VENUS_BATCH_03_IDS = {
    "ASC-SAGITTARIUS",
    "ASC-CAPRICORN",
    "ASC-AQUARIUS",
    "ASC-PISCES",
    "VENUS-ARIES",
}

AGY_VENUS_BATCH_04_IDS = {
    "VENUS-TAURUS",
    "VENUS-GEMINI",
    "VENUS-CANCER",
    "VENUS-LEO",
    "VENUS-VIRGO",
}

AGY_MATRIX_IDS = AGY_V1_MATRIX_IDS | AGY_ASC_BATCH_02_IDS | AGY_ASC_VENUS_BATCH_03_IDS | AGY_VENUS_BATCH_04_IDS


def _historical_rewrite_fixture(
    repo_root: Path, tmp_path: Path, relative_dir: str, filenames: tuple[str, ...],
) -> Path:
    """從同版 Git 取回指定測試輸入，不依賴交易 checkout 的稀疏範圍。"""
    destination = tmp_path / "historical-fixtures" / relative_dir
    destination.mkdir(parents=True, exist_ok=True)
    for filename in filenames:
        payload = subprocess.run(
            ["git", "show", f"HEAD:{relative_dir}/{filename}"],
            cwd=repo_root, check=True, capture_output=True,
        ).stdout
        (destination / filename).write_bytes(payload)
    return destination


def test_model_route_config_is_versioned_ordered_and_canonical() -> None:
    route = pipeline.load_model_route_config(pipeline.MODEL_ROUTE_CONFIG_PATH)

    assert route.schema_version == 1
    assert route.routes == {
        "writer": ("gemini-3.5-flash-lite",),
        "reviewer": ("gemini-3.1-flash-lite",),
    }
    assert route.digest == pipeline.load_model_route_config(
        pipeline.MODEL_ROUTE_CONFIG_PATH
    ).digest
    assert pipeline.DEFAULT_WRITER_MODEL == route.routes["writer"][0]
    assert pipeline.DEFAULT_REVIEWER_MODEL == route.routes["reviewer"][0]
    assert pipeline.validate_gemini_api_model_capabilities(route) == {
        "status": "PASS",
        "transport": "api",
        "writer_model": "gemini-3.5-flash-lite",
        "reviewer_model": "gemini-3.1-flash-lite",
    }


def test_model_route_config_digest_is_format_independent(tmp_path: Path) -> None:
    path = tmp_path / "route.json"
    path.write_text(
        json.dumps(
            {
                "routes": {
                    "reviewer": list(pipeline.MODEL_ROUTE_CONFIG.routes["reviewer"]),
                    "writer": list(pipeline.MODEL_ROUTE_CONFIG.routes["writer"]),
                },
                "schema_version": 1,
            },
            indent=4,
        ),
        encoding="utf-8",
    )

    assert pipeline.load_model_route_config(path).digest == (
        pipeline.MODEL_ROUTE_CONFIG_DIGEST
    )


def test_gemini_client_environment_rejects_route_digest_and_model_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST", "0" * 64)
    with pytest.raises(ValueError, match="model route config digest mismatch"):
        GeminiClient.from_environment()

    monkeypatch.setenv(
        "AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST",
        pipeline.MODEL_ROUTE_CONFIG_DIGEST,
    )
    monkeypatch.setenv("AGY_WRITER_MODEL", "gemini-drift")
    with pytest.raises(ValueError, match="model route environment drift"):
        GeminiClient.from_environment()


def test_formal_model_route_environment_requires_path_and_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.delenv("AGY_GEMINI_MODEL_ROUTE_CONFIG", raising=False)
    monkeypatch.delenv("AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST", raising=False)

    with pytest.raises(ValueError, match="formal model route config identity is incomplete"):
        pipeline.model_route_config_from_environment()


@pytest.mark.parametrize(
    "payload",
    [
        {"schema_version": True, "routes": {"writer": ["gemini-a"], "reviewer": ["gemini-b"]}},
        {"schema_version": False, "routes": {"writer": ["gemini-a"], "reviewer": ["gemini-b"]}},
        {"schema_version": 1.0, "routes": {"writer": ["gemini-a"], "reviewer": ["gemini-b"]}},
        {"schema_version": "1", "routes": {"writer": ["gemini-a"], "reviewer": ["gemini-b"]}},
        {"schema_version": None, "routes": {"writer": ["gemini-a"], "reviewer": ["gemini-b"]}},
        {"schema_version": 2, "routes": {"writer": ["gemini-a"], "reviewer": ["gemini-b"]}},
        {"schema_version": 1, "routes": {"writer": ["../unsafe"], "reviewer": ["gemini-b"]}},
        {"schema_version": 1, "routes": {"writer": ["gemini-a", "gemini-a"], "reviewer": ["gemini-b"]}},
        {"schema_version": 1, "routes": {"writer": ["gemini-a"], "reviewer": ["gemini-a"]}},
        {"schema_version": 1, "routes": {"writer": [], "reviewer": ["gemini-b"]}},
    ],
)
def test_model_route_config_rejects_invalid_contract(
    tmp_path: Path,
    payload: dict[str, object],
) -> None:
    path = tmp_path / "route.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="model route"):
        pipeline.load_model_route_config(path)
DAILY_QUEUE_IDS = {
    "ASTRO-SCENARIO-SATURN-RETURN",
    "ASTRO-SCENARIO-SEVENTH-HOUSE-EMPTY",
    "ASTRO-SCENARIO-MOON-RISING-DIFFERENCE",
    "ASTRO-SCENARIO-BIG-THREE",
    "ASTRO-SCENARIO-RETROGRADE-PLANETS",
    "ASTRO-SCENARIO-MANY-ASPECTS",
    "ASTRO-SCENARIO-SYNASTRY-ASPECTS",
}
V2_MATRIX_IDS = {row["id"] for row in build_matrix_v2_rows()}


def make_publication_policy(
    *,
    canonical: str = "https://www.mysticpantheon.com/articles/personality/personality-9999",
    published: str = "2026-07-17",
    modified: str = "2026-07-17",
    change_type: str = "created",
    evidence_mode: str = "cultural_reflection",
) -> dict[str, object]:
    identity = pipeline.load_article_publication_policy()["identity"]
    return {
        "policyVersion": pipeline.publication_policy_version(),
        "canonical": canonical,
        "author": {
            "name": identity["author_name"],
            "url": identity["author_url"],
            "id": identity["author_id"],
        },
        "editorialResponsibility": identity["editorial_responsibility"],
        "evidence": {
            "mode": evidence_mode,
            "sources": (
                [
                    {
                        "title": "測試方法來源",
                        "url": "https://example.com/source",
                        "supports": ["測試方法的定義"],
                    }
                ]
                if evidence_mode == "sources"
                else []
            ),
            "disclosure": (
                "本文屬文化脈絡與反思整理，不主張可驗證的預測結果。"
                if evidence_mode == "cultural_reflection"
                else ""
            ),
        },
        "published": published,
        "modified": modified,
        "changeType": change_type,
    }


def test_content_matrix_v2_has_1720_atomic_unique_topics() -> None:
    payload = build_matrix_v2_payload()
    rows = payload["rows"]
    artifact = (
        Path(__file__).resolve().parents[1]
        / "artifacts/fortune_council/content_seo_execution/evidence/content_matrix_v2/content-matrix-v2.json"
    )

    assert payload["total"] == 1720
    # 基礎生成器保留原題庫；正式題庫可接續已核准的獨立單篇增補。
    stored = json.loads(artifact.read_text(encoding="utf-8"))
    stored_rows = stored["rows"]
    assert {k: v for k, v in stored.items() if k not in {"rows", "total", "familyCounts"}} == {
        k: v for k, v in payload.items() if k not in {"rows", "total", "familyCounts"}
    }
    assert stored_rows[:len(rows)] == rows
    assert all(row["priority"] == "V2-SINGLE" for row in stored_rows[len(rows):])
    assert stored["total"] == len(stored_rows)
    assert stored["familyCounts"].keys() == payload["familyCounts"].keys()
    assert stored["familyCounts"] == dict(Counter(row["family"] for row in stored_rows))
    for field in ("id", "primaryKeyword", "title"):
        assert len({row[field] for row in stored_rows}) == len(stored_rows)
    assert all(20 <= len(row["title"]) <= 45 for row in stored_rows)
    assert all(row["primaryKeyword"] in row["title"] for row in stored_rows)
    assert payload["familyCounts"] == {
        "zodiac": 60,
        "mbti": 80,
        "tarot": 390,
        "ziwei": 70,
        "bazi": 50,
        "mbti_pair": 680,
        "zodiac_pair": 390,
    }
    assert len({row["id"] for row in rows}) == len(rows)
    assert len({row["primaryKeyword"] for row in rows}) == len(rows)
    assert len({row["title"] for row in rows}) == len(rows)
    assert all(20 <= len(row["title"]) <= 45 for row in rows)
    assert all(row["primaryKeyword"] in row["title"] for row in rows)

    atomic_keys = [
        (row["family"], row["entity"], row.get("pairedEntity", ""), row["scenario"])
        for row in rows
    ]
    pair_keys = [
        (row["family"], frozenset((row["entity"], row["pairedEntity"])), row["scenario"])
        for row in rows
        if row["family"].endswith("_pair")
    ]
    assert len(atomic_keys) == len(set(atomic_keys))
    assert len(pair_keys) == len(set(pair_keys))
    assert all("、" not in row["scenario"] for row in rows)


def make_article(article_id: str = "TEST-001") -> dict[str, object]:
    article = {
        "id": article_id,
        "section": "mbti",
        "product": "personality",
        "slug": article_id.lower(),
        "serial": "personality-9999",
        "urlSlug": "personality-9999",
        "primaryKeyword": "測試關鍵字",
        "secondaryKeywords": ["次要詞一", "次要詞二"],
        "title": "測試關鍵字是什麼？用具體場景理解限制與選擇",
        "description": "測試關鍵字適合整理具體情境、可觀察行動與使用限制；本文只提供通用理解，不替個人下結論，也不承諾任何結果。",
        "answer": "測試關鍵字提供通用觀察角度，不能替個人下結論。",
        "tags": ["人格", "自我理解"],
        "published": "2026-07-17",
        "updated": "2026-07-17",
        "faq": [
            {"question": "測試關鍵字能直接判定結果嗎？", "answer": "不能，仍要回到實際情境與行動。"},
            {"question": "應該先看什麼？", "answer": "先分開記錄事實、推測與期待。"},
            {"question": "什麼時候不適用？", "answer": "需要專業判斷時不應只靠這篇文章。"},
        ],
        "bodySections": [
            {
                "heading": "測試關鍵字先看什麼",
                "paragraphs": [
                    "測試關鍵字先用來整理眼前選項；收到合作邀請時，先確認期限、責任與退出條件，再決定是否答應。",
                    "如果對方沒有回覆，先記錄已知事實，不把沉默直接解讀成拒絕。",
                ],
            },
            {
                "heading": "測試關鍵字不能代表什麼",
                "paragraphs": [
                    "這個概念不能預測事件，也不能取代醫療、法律或財務專業意見。",
                    "可以把文章留下的問題改成今天能確認的資料、對話或界線。",
                ],
            },
        ],
    }
    article["publicationPolicy"] = make_publication_policy()
    return article


def make_external_create_article(
    article: dict[str, object], *, description_parts: dict[str, str] | None = None,
) -> dict[str, object]:
    return {
        "slot": "article-01",
        "primaryKeyword": article["primaryKeyword"],
        **{
            field: article[field]
            for field in pipeline.PUBLIC_CREATE_FIELDS - {"publicationPolicy"}
        },
        **({"description": description_parts} if description_parts is not None else {}),
    }


def make_external_description_repair_parts() -> dict[str, str]:
    return {
        "readerProblem": "遇到反覆配合他人而感到疲憊時",
        "concreteSituation": "先看訊息往來與拒絕後的實際反應",
        "observableAction": "記錄對方是否停手以及自己是否能說不",
        "nextStep": "再依持續互動調整下一步與界線",
    }


def _record_legacy_writer_contract(run_dir: Path) -> None:
    pipeline.write_json(run_dir / "attempts/01/writer-operation.json", {
        "role": "writer", "status": "error",
        "schema_sha256": pipeline.article_sha256(pipeline.external_candidate_schema("create")),
    })


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"])
def test_initial_description_provider_shape_keeps_part_instructions(model: str) -> None:
    calls = []

    def transport(_model, payload):
        calls.append(payload)
        return {}

    schema = pipeline._external_create_schema_with_description_parts()
    GeminiClient(writer_model=model, transport=transport).generate_json("writer", "測試", schema)
    provider = calls[0]["generationConfig"]["responseJsonSchema"]
    provider_articles = provider["properties"]["articles"]
    local_articles = schema["properties"]["articles"]
    article_fields = provider_articles["items"]["properties"]
    local_fields = local_articles["items"]["properties"]
    local_parts = local_fields["description"]
    for provider_array, local_array in (
        (provider_articles, local_articles),
        (article_fields["bodySections"], local_fields["bodySections"]),
        (
            article_fields["bodySections"]["items"]["properties"]["paragraphs"],
            local_fields["bodySections"]["items"]["properties"]["paragraphs"],
        ),
    ):
        assert "minItems" not in provider_array and "maxItems" not in provider_array
        assert "minItems" in local_array
    assert local_articles["maxItems"] == 5
    assert schema == pipeline._external_create_schema_with_description_parts()
    if model == "gemini-3.5-flash-lite":
        old_schema = pipeline.external_candidate_schema("create")
        GeminiClient(writer_model=model, transport=transport).generate_json("writer", "測試", old_schema)
        assert calls[1]["generationConfig"]["responseJsonSchema"]["properties"]["articles"]["maxItems"] == 5
    assert article_fields["description"]["required"] == list(make_external_description_repair_parts())
    assert "20 到 45" in article_fields["title"]["description"]
    for name, field in article_fields["description"]["properties"].items():
        assert "12 到 18 個 Unicode 字元" in field["description"]
        assert set(field) == {"type", "description"}
        assert local_parts["properties"][name] == field


@pytest.mark.parametrize("number_of_characters", [12, 18])
def test_initial_description_assembly_preserves_part_text_and_order(number_of_characters: int) -> None:
    fields = make_external_description_repair_parts()
    parts = {field: f"先看，{value}並保留其內容"[:number_of_characters] for field, value in fields.items()}
    assert all(len(value) == number_of_characters for value in parts.values())
    result = pipeline._hydrate_create_repair_description(dict(reversed(tuple(parts.items()))), initial=True)
    assert result == "；".join(parts.values()) + "。本文只提供通用理解，不能替個人下結論。"
    assert 70 <= len(result) <= 95


@pytest.mark.parametrize("reader_problem", ["觀" * 11, "察" * 19, "有首尾空白的測試摘要材料"])
def test_initial_description_assembly_uses_budgets_as_guidance(reader_problem) -> None:
    parts = make_external_description_repair_parts()
    parts["readerProblem"] = f" {reader_problem}。 "
    hydrated = pipeline._hydrate_create_repair_description(parts, initial=True)
    parts["readerProblem"] = reader_problem
    assert hydrated == "；".join(parts.values()) + pipeline.CREATE_DESCRIPTION_SUFFIX


def make_deterministic_green_create_article(
    article_id: str = "DETERMINISTIC-GREEN",
) -> dict[str, object]:
    def sized_text(seed: str, size: int) -> str:
        return (seed + "逐項記錄可觀察資料與限制。" * size)[:size]

    article = make_article(article_id)
    article["tags"] = sorted(pipeline.REQUIRED_PUBLIC_TAGS | {"人格", "自我理解"})
    article["description"] = sized_text(
        "測試關鍵字適合整理具體情境與可觀察行動；本文只提供通用理解，不能替個人下結論。",
        84,
    )
    scene_seeds = [
        "收到伴侶訊息時，先記錄回覆與承諾，再確認彼此是否願意談分工。",
        "在工作會議收到臨時要求時，先列出期限與責任，再核對仍缺少的資料。",
        "下班回家看到帳單與課程通知時，先比較支出，再安排可調整的順序。",
        "如果現實資料仍不足，這個工具就不適用；先暫停推測並詢問當事人。",
    ]
    article["bodySections"] = [
        {
            "heading": f"測試關鍵字的具體觀察 {section + 1}",
            "paragraphs": [
                sized_text(
                    (
                        "測試關鍵字先回答眼前問題。" + scene_seeds[0]
                        if section == 0 and paragraph == 0
                        else f"第{section + 1}節第{paragraph + 1}段："
                        + scene_seeds[(section * 3 + paragraph) % len(scene_seeds)]
                    ),
                    100,
                )
                for paragraph in range(3)
            ],
        }
        for section in range(5)
    ]
    if article_id in {
        "MBTI-INTP-AH",
        "MBTI-INTP-AC",
        "MBTI-INTP-OH",
        "MBTI-INTP-OC",
    }:
        article["bodySections"][0]["paragraphs"][0] = sized_text(
            "測試關鍵字是網路流行的 64 型人格之一；先核對情境與限制，再決定下一步。",
            100,
        )
    assert pipeline.quality_findings([article]) == []
    return article


def test_create_candidate_serialization_is_stable_across_python_hash_seeds() -> None:
    target = make_article()
    brief = {
        "schema_version": 1,
        "run_id": "stable-create-run",
        "mode": "create",
        "articles": [
            {
                "matrix": {"id": target["id"], "title": target["title"], "intent": "公開搜尋意圖"},
                "target": target,
            }
        ],
    }
    external = {"articles": [make_external_create_article(target)]}
    code = (
        "import json,sys; "
        "from scripts.agy_seo_copy_pipeline import hydrate_candidate,public_model_candidate; "
        "brief=json.loads(sys.argv[1]); external=json.loads(sys.argv[2]); "
        "candidate=hydrate_candidate(brief,external); "
        "print(json.dumps(public_model_candidate(brief,candidate),ensure_ascii=False,separators=(',',':')))"
    )

    outputs = []
    for seed in ("1", "2"):
        completed = subprocess.run(
            [sys.executable, "-c", code, json.dumps(brief, ensure_ascii=False), json.dumps(external, ensure_ascii=False)],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTHONHASHSEED": seed},
            check=True,
            capture_output=True,
            text=True,
        )
        outputs.append(completed.stdout)

    assert outputs[0] == outputs[1]


def make_rewrite_sections(keyword: str = "測試關鍵字", variant: str = "甲") -> list[dict[str, object]]:
    paragraphs: list[str] = []
    seeds = [
        f"{keyword}先回答讀者眼前的疑問：它是一個整理資訊與選擇的角度，不能代替個人判斷。{variant}在會議收到臨時任務時，先記錄期限與責任，再確認自己缺少哪些資料。",
        f"{variant}下班回家看到帳單與課程通知同時出現時，可以列出本月支出、比較時間成本，並詢問承辦人退出條件；這個場景讓抽象概念回到可核對的生活細節。",
        f"另一個例外是資料不足卻急著定案；此時應暫停推測、寫下已知事實，再安排一次短對話。這不代表所有人都要採取相同步驟，仍要觀察情境與後果。",
    ]
    for index in range(15):
        text = f"{seeds[index % len(seeds)]}第{index + 1}段只處理一個具體問題。"
        while len(text) < 96:
            text += "再核對一項可觀察資料。"
        paragraphs.append(text[:118])
    return [
        {"heading": f"{variant}的具體判讀角度 {section + 1}", "paragraphs": paragraphs[section * 3 : section * 3 + 3]}
        for section in range(5)
    ]


def make_rewrite_brief(article_id: str = "REWRITE-001") -> dict[str, object]:
    current = [{"heading": "舊小標", "paragraphs": ["舊正文第一段。", "舊正文第二段。"]}]
    identity = {
        "id": article_id,
        "product": "personality",
        "category": "personality",
        "serial": "personality-0001",
        "slug": "personality-0001",
        "primaryKeyword": "測試關鍵字",
        "title": "測試關鍵字的既有標題",
    }
    immutable = {
        "id": article_id,
        "product": "personality",
        "slug": "personality-0001",
        "serial": "personality-0001",
        "title": "測試關鍵字的既有標題",
        "description": "既有描述",
        "answer": "既有答案",
        "faq": [{"question": "既有問題", "answer": "既有回答"}],
        "tags": ["既有標籤"],
        "published": "2026-07-01",
        "updated": "2026-07-02",
        "urlSlug": "personality-0001",
        "primaryKeyword": "測試關鍵字",
    }
    return {
        "schema_version": 1,
        "run_id": "private-rewrite-run",
        "mode": "rewrite_existing_body",
        "source_commit": "0" * 40,
        "sort_contract": "fixed",
        "articles": [
            {
                "slot": "article-01",
                "article_id": article_id,
                "identity": identity,
                "immutable_fields": immutable,
                "current_body": current,
                "current_body_sha256": body_sha256(current),
                "rewrite_brief": ["先回答搜尋問題", "加入生活場景"],
                "source_file": "app/private-registry.js",
                "body_source": "app/private-body.js",
            }
        ],
    }


def make_rewrite_publication_policy(source: dict[str, object]) -> dict[str, object]:
    identity = source["identity"]
    immutable = source["immutable_fields"]
    return make_publication_policy(
        canonical=(
            "https://www.mysticpantheon.com/articles/"
            f"{identity['category']}/{identity['slug']}"
        ),
        published=str(immutable["published"]),
        modified="2026-07-25",
        change_type="substantive_rewrite",
    )


def make_repair_brief() -> dict[str, object]:
    brief = make_rewrite_brief(pipeline.REWRITE_REPAIR_ARTICLE_IDS[0])
    articles = []
    for index, article_id in enumerate(pipeline.REWRITE_REPAIR_ARTICLE_IDS, start=1):
        item = json.loads(json.dumps(brief["articles"][0], ensure_ascii=False))
        item["slot"] = f"article-{index:02d}"
        item["article_id"] = article_id
        item["identity"]["id"] = article_id
        item["identity"]["serial"] = f"personality-{index:04d}"
        item["identity"]["slug"] = f"personality-{index:04d}"
        item["identity"]["primaryKeyword"] = f"測試關鍵字{index}"
        item["identity"]["title"] = f"測試關鍵字{index}的既有標題"
        item["immutable_fields"]["id"] = article_id
        item["immutable_fields"]["serial"] = f"personality-{index:04d}"
        item["immutable_fields"]["slug"] = f"personality-{index:04d}"
        item["immutable_fields"]["urlSlug"] = f"personality-{index:04d}"
        item["immutable_fields"]["primaryKeyword"] = f"測試關鍵字{index}"
        item["immutable_fields"]["title"] = f"測試關鍵字{index}的既有標題"
        articles.append(item)
    brief["run_id"] = "gemini_rewrite_batch_001_repair_001"
    brief["articles"] = articles
    return brief


def make_batch_002_brief() -> dict[str, object]:
    brief = make_rewrite_brief(pipeline.REWRITE_BATCH_002_ARTICLES[0][1])
    articles = []
    for index, contract in enumerate(pipeline.REWRITE_BATCH_002_ARTICLES, start=1):
        slot, article_id, product, category, serial, slug, keyword, title = contract
        item = json.loads(json.dumps(brief["articles"][0], ensure_ascii=False))
        item["slot"] = slot
        item["article_id"] = article_id
        item["identity"].update({"id": article_id, "product": product, "category": category, "serial": serial, "slug": slug, "primaryKeyword": keyword, "title": title})
        item["immutable_fields"].update({"id": article_id, "product": product, "serial": serial, "slug": slug, "urlSlug": slug, "primaryKeyword": keyword, "title": title})
        articles.append(item)
    brief["run_id"] = "gemini_rewrite_audit_001_batch_02"
    brief["articles"] = articles
    return brief


def test_gsc_selects_at_most_five_rank_4_to_20_low_ctr_pages() -> None:
    rows = []
    for index in range(8):
        rows.append(
            {
                "keys": [f"https://www.mysticpantheon.com/articles/test-{index}", f"query-{index}"],
                "clicks": index,
                "impressions": 1000 - index * 50,
                "ctr": index / 1000,
                "position": 4 + index,
            }
        )
    rows.extend(
        [
            {"keys": ["https://www.mysticpantheon.com/articles/rank-3", "q"], "clicks": 0, "impressions": 5000, "ctr": 0, "position": 3.9},
            {"keys": ["https://www.mysticpantheon.com/articles/high-ctr", "q"], "clicks": 100, "impressions": 1000, "ctr": 0.1, "position": 8},
        ]
    )

    selected = select_opportunities(rows, min_impressions=100, max_ctr=0.03)

    assert len(selected) == 5
    assert all(4 <= item["position"] <= 20 for item in selected)
    assert all(item["ctr"] <= 0.03 for item in selected)
    assert selected[0]["page"].endswith("test-0")


def test_gsc_requires_exactly_one_accessible_property() -> None:
    assert choose_single_property([{"siteUrl": "sc-domain:mysticpantheon.com"}]) == "sc-domain:mysticpantheon.com"
    with pytest.raises(ValueError, match="exactly one"):
        choose_single_property([])
    with pytest.raises(ValueError, match="exactly one"):
        choose_single_property([{"siteUrl": "a"}, {"siteUrl": "b"}])


def test_gsc_brief_enforces_utf8_byte_limit(tmp_path: Path) -> None:
    target = tmp_path / "brief.json"
    with pytest.raises(BriefSizeError):
        write_bounded_json(target, {"text": "字" * 3000}, max_bytes=8192)
    assert not target.exists()


def test_new_brief_limits_each_article_and_batch_size() -> None:
    article = {"matrix": {"id": "A", "title": "題目"}, "policy": "規範"}
    validate_new_brief({"mode": "create", "run_id": "run", "articles": [article] * 5})
    with pytest.raises(ValueError, match="at most 5"):
        validate_new_brief({"mode": "create", "run_id": "run", "articles": [article] * 6})
    with pytest.raises(ValueError, match="8192"):
        validate_new_brief({"mode": "create", "run_id": "run", "articles": [{"matrix": {"id": "A"}, "policy": "字" * 3000}]})

    individually_valid = {"matrix": {"id": "A"}, "policy": "字" * 650}
    with pytest.raises(ValueError, match="whole brief exceeds 8192"):
        validate_new_brief({"mode": "create", "run_id": "run", "articles": [individually_valid] * 5})


def test_gsc_optimize_brief_is_whole_run_bounded() -> None:
    article = {
        "article_id": "A",
        "canonical_path": "/articles/a",
        "source_file": "app/web/static/article-registry.js",
        "current": {"title": "舊標題", "description": "舊描述", "answer": "舊答案"},
    }
    brief = {
        "mode": "optimize",
        "run_id": "gsc",
        "allowed_fields": ["title", "description", "answer"],
        "articles": [article],
    }
    validate_optimize_brief(brief)
    brief["padding"] = "字" * 3000
    with pytest.raises(ValueError, match="8192"):
        validate_optimize_brief(brief)


def test_candidate_is_strict_and_hash_changes_after_tampering() -> None:
    article = make_article()
    validate_candidate({"schema_version": 1, "run_id": "run", "mode": "create", "articles": [article]})
    original = article_sha256(article)
    article["title"] = f"{article['title']}改"
    assert article_sha256(article) != original

    article["unexpected"] = "not allowed"
    with pytest.raises(CandidateValidationError, match="unexpected"):
        validate_candidate({"schema_version": 1, "run_id": "run", "mode": "create", "articles": [article]})


def test_policy_v2_positive_create_and_cultural_disclosure_pass() -> None:
    article = make_article("POLICY-CULTURE-001")
    validate_candidate(
        {
            "schema_version": 1,
            "run_id": "policy-culture-create",
            "mode": "create",
            "articles": [article],
        }
    )
    assert article["publicationPolicy"]["evidence"]["mode"] == "cultural_reflection"
    assert article["publicationPolicy"]["evidence"]["sources"] == []


@pytest.mark.parametrize(
    "claim",
    [
        "某項研究顯示，採用這個方法的人有 73％表示壓力降低。",
        "統計資料指出，這套練習能提高判斷正確率。",
        "這套方法已被證實能降低焦慮並改善決策品質。",
    ],
)
def test_policy_v2_cultural_reflection_with_verifiable_claim_requires_real_source(
    claim: str,
) -> None:
    article = make_article("POLICY-CULTURE-CLAIM")
    article["bodySections"][0]["paragraphs"].append(claim)

    with pytest.raises(CandidateValidationError, match="article_level_evidence"):
        validate_candidate(
            {
                "schema_version": 1,
                "run_id": "policy-culture-claim",
                "mode": "create",
                "articles": [article],
            }
        )


def test_policy_v2_positive_rewrite_passes_same_validator() -> None:
    brief = make_rewrite_brief("POLICY-REWRITE-001")
    source = brief["articles"][0]
    article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": make_rewrite_sections(),
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    validate_candidate(
        {
            "schema_version": 1,
            "run_id": "policy-rewrite",
            "mode": "rewrite_existing_body",
            "articles": [article],
        }
    )


def test_policy_v2_noop_rewrite_fails_even_when_declared_substantive() -> None:
    brief = make_rewrite_brief("POLICY-NOOP")
    source = brief["articles"][0]
    current_body = make_rewrite_sections(variant="原")
    source["current_body"] = current_body
    source["current_body_sha256"] = body_sha256(current_body)
    article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": current_body,
        "publicationPolicy": make_rewrite_publication_policy(source),
    }

    with pytest.raises(CandidateValidationError, match="no_substantive_change"):
        validate_candidate(
            {
                "schema_version": 1,
                "run_id": "policy-noop",
                "mode": "rewrite_existing_body",
                "articles": [article],
            }
        )


def test_policy_v2_presentation_constraints_are_loaded_for_create_and_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = json.loads(
        json.dumps(pipeline.load_article_publication_policy(), ensure_ascii=False)
    )
    create_profile = policy["presentation_constraints"]["profiles"]["create"]
    create_profile.update(
        {
            "title_characters": {"minimum": 1, "maximum": 1000},
            "description_characters": {"minimum": 1, "maximum": 1000},
            "answer_characters": {"maximum": 1000},
            "faq_items": {"minimum": 1, "maximum": 10},
            "body_characters": {"minimum": 1, "maximum": 10000},
            "body_sections": {"minimum": 1},
            "paragraphs_per_section": {"minimum": 1, "maximum": 10},
            "paragraph_characters": {"minimum": 1, "maximum": 1000},
        }
    )
    policy["presentation_constraints"]["profiles"]["rewrite_existing_body"][
        "paragraph_characters"
    ] = {"minimum": 1, "maximum": 100}
    monkeypatch.setattr(pipeline, "_POLICY_V2_CACHE", policy)

    create_codes = {
        finding["code"]
        for finding in pipeline.quality_findings([make_article("POLICY-PROFILE-CREATE")])
    }
    assert not create_codes & {
        "title_length",
        "description_length",
        "answer_length",
        "body_length",
        "section_count",
        "paragraph_count",
        "paragraph_length",
    }

    brief = make_rewrite_brief("POLICY-PROFILE-REWRITE")
    source = brief["articles"][0]
    rewrite = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": make_rewrite_sections(),
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    rewrite_codes = {
        finding["code"]
        for finding in pipeline.rewrite_quality_findings(brief, [rewrite])
    }
    assert "paragraph_length" in rewrite_codes
    rewrite_schema = pipeline.candidate_schema("rewrite_existing_body")
    paragraph_schema = rewrite_schema["properties"]["articles"]["items"][
        "properties"
    ]["bodySections"]["items"]["properties"]["paragraphs"]
    assert paragraph_schema["items"]["maxLength"] == 100


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("author", "author_identity"),
        ("fallback_date", "truthful_dates"),
        ("fact_without_source", "article_level_evidence"),
    ],
)
def test_policy_v2_required_negative_contracts_fail_closed(
    mutation: str,
    expected_code: str,
) -> None:
    article = make_article(f"POLICY-NEG-{mutation}")
    if mutation == "author":
        article["publicationPolicy"]["author"]["name"] = "無法識別的作者"
    elif mutation == "fallback_date":
        article["updated"] = "fallback-date"
        article["publicationPolicy"]["modified"] = "2026-07-10"
    else:
        article["publicationPolicy"]["evidence"] = {
            "mode": "sources",
            "sources": [],
            "disclosure": "",
        }
    with pytest.raises(CandidateValidationError, match=expected_code):
        validate_candidate(
            {
                "schema_version": 1,
                "run_id": f"policy-neg-{mutation}",
                "mode": "create",
                "articles": [article],
            }
        )


def test_policy_v2_cross_corpus_duplicate_is_required() -> None:
    article = make_article("POLICY-NEW")
    reference = json.loads(json.dumps(article, ensure_ascii=False))
    reference["id"] = "POLICY-EXISTING"
    reference["urlSlug"] = "personality-8888"
    reference["serial"] = "personality-8888"
    findings = pipeline.article_publication_policy_findings(
        article,
        mode="create",
        reference_articles=[reference],
    )
    assert "cross_corpus_originality" in {finding["code"] for finding in findings}


def test_policy_v2_rewrite_cannot_bypass_publication_contract() -> None:
    brief = make_rewrite_brief("POLICY-BYPASS")
    source = brief["articles"][0]
    article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": make_rewrite_sections(),
    }
    with pytest.raises(CandidateValidationError, match="publicationPolicy"):
        validate_candidate(
            {
                "schema_version": 1,
                "run_id": "policy-bypass",
                "mode": "rewrite_existing_body",
                "articles": [article],
            }
        )


def test_invalid_reviewer_json_becomes_deterministic_rejection() -> None:
    article = make_article()
    rejected = invalid_review_payload("run", [article], "invalid_reviewer_json")
    validate_review(rejected, [article])
    assert rejected["articles"][0]["verdict"] == "REJECT"
    markdown = render_review_markdown(rejected)
    assert "REJECT" in markdown
    assert "invalid_reviewer_json" in markdown
    detailed = render_review_markdown(rejected, [article])
    assert str(article["title"]) in detailed
    assert str(article["bodySections"][0]["paragraphs"][0]) in detailed


def test_review_must_bind_each_candidate_hash() -> None:
    article = make_article()
    review = {
        "schema_version": 1,
        "run_id": "run",
        "articles": [
            {
                "article_id": article["id"],
                "candidate_sha256": "0" * 64,
                "verdict": "APPROVE",
                "findings": [],
            }
        ],
    }
    with pytest.raises(ValueError, match="candidate hash"):
        validate_review(review, [article])


def _create_review_fixture(
    article_id: str,
    run_id: str,
) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    article = make_article(article_id)
    brief = {
        "schema_version": 1,
        "run_id": run_id,
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": article["id"],
                    "primaryKeyword": article["primaryKeyword"],
                },
                "target": {
                    field: article[field]
                    for field in [
                        "id",
                        "section",
                        "product",
                        "slug",
                        "serial",
                        "urlSlug",
                        "primaryKeyword",
                        "published",
                        "updated",
                    ]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    candidate = {
        "schema_version": 1,
        "run_id": run_id,
        "mode": "create",
        "articles": [article],
    }
    return article, brief, candidate


def test_create_review_contract_separates_non_blocking_observations() -> None:
    article, brief, candidate = _create_review_fixture(
        "OBSERVATION-001",
        "observation-run",
    )
    external = {
        "articles": [
            {
                "slot": "article-01",
                "verdict": "APPROVE",
                "findings": [],
                "non_blocking_observations": [
                    {
                        "code": "scene_density_check",
                        "message": "具體生活場景足夠。",
                    }
                ],
            }
        ]
    }

    schema_item = pipeline.create_external_review_schema()["properties"]["articles"]["items"]
    review = pipeline.hydrate_review(brief, candidate, external)

    assert "non_blocking_observations" in schema_item["required"]
    assert review["articles"][0]["verdict"] == "APPROVE"
    assert review["articles"][0]["findings"] == []
    assert review["articles"][0]["non_blocking_observations"] == external["articles"][0][
        "non_blocking_observations"
    ]
    validate_review(review, [article])


def test_create_review_contract_rejects_approve_with_blocking_findings() -> None:
    _article, brief, candidate = _create_review_fixture(
        "OBSERVATION-BLOCK-001",
        "observation-block-run",
    )
    external = {
        "articles": [
            {
                "slot": "article-01",
                "verdict": "APPROVE",
                "findings": [
                    {"code": "scene_density_check", "message": "具體場景充足。"}
                ],
                "non_blocking_observations": [],
            }
        ]
    }

    with pytest.raises(
        ValueError,
        match="APPROVE must not contain blocking findings",
    ):
        pipeline.hydrate_review(brief, candidate, external)


def test_writer_and_reviewer_requests_have_independent_contexts() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def transport(model: str, payload: dict[str, object]) -> dict[str, object]:
        calls.append((model, payload))
        return {"ok": True}

    client = GeminiClient(api_key="redacted", transport=transport)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    client.generate_json("writer", "writer prompt", schema)
    client.generate_json("reviewer", "reviewer prompt", schema)

    assert calls[0][0] != calls[1][0]
    assert calls[0][1]["contents"] != calls[1][1]["contents"]
    assert "previous_interaction_id" not in calls[0][1]
    assert "previous_interaction_id" not in calls[1][1]
    assert calls[0][1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}
    assert calls[1][1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}
    assert "hard_failure" not in review_schema()["properties"]["articles"]["items"]["properties"]


def test_create_writer_projects_length_guidance_without_changing_contract() -> None:
    schema = pipeline.external_candidate_schema("create")
    original = json.loads(json.dumps(schema))
    calls = []
    client = GeminiClient(
        writer_model="gemini-3.5-flash-lite",
        transport=lambda model, payload: calls.append(payload) or {},
    )
    for _ in range(2):
        client.generate_json("writer", "原始提示", schema)
    projected = calls[0]["generationConfig"]["responseJsonSchema"]
    assert projected == calls[1]["generationConfig"]["responseJsonSchema"]
    fields = projected["properties"]["articles"]["items"]["properties"]
    for field, lower, upper in [("title", 20, 45), ("description", 70, 95)]:
        assert fields[field].pop("description") == (
            f"{field} 必須為 {lower} 到 {upper} 個 Unicode 字元（含標點）；"
            "請自行寫足內容，不以空白補足字數。"
        )
    assert projected == original
    assert schema == original
    assert calls[1]["generationConfig"]["responseJsonSchema"] != projected
    assert calls[0]["contents"] == calls[1]["contents"]


@pytest.mark.parametrize("role,mode", [
    ("reviewer", "create"), ("writer", "optimize"), ("writer", "rewrite_existing_body"),
])
def test_field_guidance_keeps_other_roles_and_modes_unchanged(role, mode) -> None:
    schema = pipeline.external_candidate_schema(mode)
    calls = []
    client = GeminiClient(
        writer_model="gemini-3.5-flash-lite", reviewer_model="gemini-3.1-flash-lite",
        transport=lambda model, payload: calls.append(payload) or {},
    )
    client.generate_json(role, "原始提示", schema)
    assert calls[0]["generationConfig"]["responseJsonSchema"] == schema


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-2.5-flash-lite"])
def test_gemini_25_flash_models_use_compatible_generation_config(model: str) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def transport(model: str, payload: dict[str, object]) -> dict[str, object]:
        calls.append((model, payload))
        return {"ok": True}

    client = GeminiClient(
        api_key="redacted",
        writer_model=model,
        transport=transport,
    )
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "minItems": 1,
                "maxItems": 5,
                "items": {
                    "type": "string",
                    "minLength": 20,
                    "maxLength": 160,
                },
            }
        },
        "required": ["items"],
    }
    client.generate_json("writer", "writer prompt", schema)

    generation_config = calls[0][1]["generationConfig"]
    assert generation_config["thinkingConfig"] == {"thinkingBudget": 0}
    assert "thinkingLevel" not in generation_config["thinkingConfig"]
    assert generation_config["responseJsonSchema"] == {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {"type": "string"},
            }
        },
        "required": ["items"],
    }
    assert schema["properties"]["items"]["minItems"] == 1
    assert schema["properties"]["items"]["items"]["minLength"] == 20


@pytest.mark.parametrize("model", ["gemini-3.5-flash-lite", "gemini-3.6-flash"])
def test_latest_gemini_models_omit_deprecated_sampling_parameters(model: str) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def transport(model: str, payload: dict[str, object]) -> dict[str, object]:
        calls.append((model, payload))
        return {"ok": True}

    client = GeminiClient(
        api_key="redacted",
        writer_model=model,
        transport=transport,
    )
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    client.generate_json("writer", "writer prompt", schema)

    generation_config = calls[0][1]["generationConfig"]
    assert "temperature" not in generation_config
    assert "topP" not in generation_config
    assert "topK" not in generation_config
    assert generation_config["thinkingConfig"] == {"thinkingLevel": "LOW"}
    assert generation_config["responseJsonSchema"] is schema


@pytest.mark.parametrize("model, strips_large", [
    ("gemini-3.5-flash-lite", True),
    ("gemini-3.5-flash", True),
    ("gemini-3.1-flash-lite", False),
    ("gemini-3.6-flash", False),
    ("gemini-3.5-pro", False),
    ("unknown", False),
])
@pytest.mark.parametrize("enum_count", [8, 9, 21])
def test_provider_large_enum_compatibility_is_model_bounded(
    model: str, strips_large: bool, enum_count: int,
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def transport(model: str, payload: dict[str, object]) -> dict[str, object]:
        calls.append((model, payload))
        return {"ok": True}

    client = GeminiClient(
        api_key="redacted",
        writer_model=model,
        transport=transport,
    )
    schema = {
        "type": "object",
        "properties": {
            "outline_slot": {
                "type": "string",
                "enum": ["h2-1", "h2-2", "h2-3", "h2-4"],
            },
            "source_fact_id": {
                "type": "string",
                "enum": [f"fact-{index:02d}" for index in range(enum_count)],
            },
        },
        "required": ["outline_slot", "source_fact_id"],
    }

    canonical_before = json.dumps(schema, sort_keys=True)
    client.generate_json("writer", "writer prompt", schema)

    provider_schema = calls[0][1]["generationConfig"]["responseJsonSchema"]
    assert provider_schema["properties"]["outline_slot"]["enum"] == [
        "h2-1",
        "h2-2",
        "h2-3",
        "h2-4",
    ]
    expected = json.loads(canonical_before)
    if strips_large and enum_count > 8:
        del expected["properties"]["source_fact_id"]["enum"]
    assert provider_schema == expected
    assert json.dumps(schema, sort_keys=True) == canonical_before
    assert calls[0][0] == model
    assert calls[0][1]["contents"][0]["parts"][0]["text"] == "writer prompt"


def test_environment_defaults_to_direct_api_with_flash_lite_writer_and_lite_reviewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipeline, "_load_api_key", lambda: "redacted")

    client = GeminiClient.from_environment()

    assert client.writer_model == "gemini-3.5-flash-lite"
    assert client.reviewer_model == "gemini-3.1-flash-lite"
    assert client.transport == client._http_transport


def test_api_transport_rejects_unapproved_routes_before_loading_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route_path = tmp_path / "drifted-routes.json"
    route_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "routes": {
                    "writer": ["unapproved-writer-model"],
                    "reviewer": ["gemini-3.1-flash-lite"],
                },
            }
        ),
        encoding="utf-8",
    )
    key_loads: list[str] = []

    def fail_key_load() -> str:
        key_loads.append("called")
        raise AssertionError("API key must not load before route gate")

    monkeypatch.setenv("AGY_GEMINI_TRANSPORT", "api")
    monkeypatch.setenv("AGY_GEMINI_MODEL_ROUTE_CONFIG", str(route_path))
    monkeypatch.setattr(pipeline, "_load_api_key", fail_key_load)

    with pytest.raises(ValueError, match="Gemini API writer route"):
        GeminiClient.from_environment()

    assert key_loads == []


def test_antigravity_cli_transport_rejects_lite_routes_before_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_run(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("CLI must not run for Lite routes")

    monkeypatch.setenv("AGY_GEMINI_TRANSPORT", "cli")
    monkeypatch.setenv("AGY_GEMINI_CLI", "/opt/tools/agy-1.1.3")
    monkeypatch.setattr(pipeline.subprocess, "run", fail_run)

    with pytest.raises(ValueError, match="Antigravity CLI transport does not expose writer route"):
        GeminiClient.from_environment()


def test_antigravity_cli_transport_uses_explicit_legacy_low_models_and_fresh_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_run(args: list[str], **kwargs: object) -> object:
        cwd = Path(str(kwargs["cwd"]))
        calls.append({"args": args, "cwd": cwd})
        return pipeline.subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout=json.dumps({"ok": True}),
            stderr="",
        )

    monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
    client = GeminiClient(
        writer_model="gemini-3.5-flash",
        reviewer_model="gemini-3.1-pro",
    )
    client.transport = client._cli_transport
    monkeypatch.setenv("AGY_GEMINI_CLI", "/opt/tools/agy-1.1.3")
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}

    assert client.generate_json("writer", "write", schema) == {"ok": True}
    assert client.generate_json("reviewer", "review", schema) == {"ok": True}

    assert len(calls) == 2
    assert calls[0]["cwd"] != calls[1]["cwd"]
    for call in calls:
        args = call["args"]
        assert args[0] == "/opt/tools/agy-1.1.3"
        assert "--print" in args
        assert "--mode" in args and "plan" in args
        assert "--sandbox" in args
        assert "--resume" not in args
        assert "--continue" not in args
        assert "--conversation" not in args
    assert calls[0]["args"][2] == "Gemini 3.5 Flash (Low)"
    assert calls[1]["args"][2] == "Gemini 3.1 Pro (Low)"


def test_antigravity_cli_capability_preflight_rejects_lite_inventory_as_unsupported() -> None:
    def fake_run(args: list[str], **_kwargs: object) -> object:
        return pipeline.subprocess.CompletedProcess(
            args,
            0,
            "gemini-3.5-flash-low\tGemini 3.5 Flash (Low)\n"
            "gemini-3.1-pro-low\tGemini 3.1 Pro (Low)\n",
            "",
        )

    with pytest.raises(ValueError, match="CLI inventory does not expose writer route"):
        pipeline.validate_antigravity_cli_capabilities(
            ["/opt/tools/agy-1.1.3"],
            runner=fake_run,
        )


def test_antigravity_cli_capability_preflight_checks_explicit_legacy_models(
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []
    route_path = tmp_path / "legacy-routes.json"
    route_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "routes": {
                    "writer": ["gemini-3.5-flash"],
                    "reviewer": ["gemini-3.1-pro"],
                },
            }
        ),
        encoding="utf-8",
    )
    route = pipeline.load_model_route_config(route_path)

    def fake_run(args: list[str], **_kwargs: object) -> object:
        calls.append(args)
        if args[-1] == "models":
            return pipeline.subprocess.CompletedProcess(
                args,
                0,
                "gemini-3.5-flash-low\tGemini 3.5 Flash (Low)\n"
                "gemini-3.1-pro-low\tGemini 3.1 Pro (Low)\n",
                "",
            )
        return pipeline.subprocess.CompletedProcess(args, 0, "{}\n", "")

    receipt = pipeline.validate_antigravity_cli_capabilities(
        ["/opt/tools/agy-1.1.3"],
        runner=fake_run,
        route_config=route,
    )

    assert receipt == {
        "status": "PASS",
        "writer_model": "gemini-3.5-flash",
        "reviewer_model": "gemini-3.1-pro",
    }
    assert calls[0] == ["/opt/tools/agy-1.1.3", "models"]
    assert [call[2] for call in calls[1:]] == [
        "Gemini 3.5 Flash (Low)",
        "Gemini 3.1 Pro (Low)",
    ]


def test_antigravity_cli_capability_preflight_rejects_missing_legacy_model(
    tmp_path: Path,
) -> None:
    route_path = tmp_path / "legacy-routes.json"
    route_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "routes": {
                    "writer": ["gemini-3.5-flash"],
                    "reviewer": ["gemini-3.1-pro"],
                },
            }
        ),
        encoding="utf-8",
    )
    route = pipeline.load_model_route_config(route_path)

    def fake_run(args: list[str], **_kwargs: object) -> object:
        return pipeline.subprocess.CompletedProcess(
            args,
            0,
            "gemini-3.5-flash-low\tGemini 3.5 Flash (Low)\n",
            "",
        )

    with pytest.raises(ValueError, match="CLI inventory does not expose reviewer route"):
        pipeline.validate_antigravity_cli_capabilities(
            ["/opt/tools/agy-1.1.3"],
            runner=fake_run,
            route_config=route,
        )


def test_antigravity_cli_capability_preflight_reports_closed_smoke_diagnostic(
    tmp_path: Path,
) -> None:
    private_detail = "/Users/example/private GEMINI_API_KEY=must-not-persist"
    route_path = tmp_path / "legacy-routes.json"
    route_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "routes": {
                    "writer": ["gemini-3.5-flash"],
                    "reviewer": ["gemini-3.1-pro"],
                },
            }
        ),
        encoding="utf-8",
    )
    route = pipeline.load_model_route_config(route_path)

    def fake_run(args: list[str], **_kwargs: object) -> object:
        if args[-1] == "models":
            return pipeline.subprocess.CompletedProcess(
                args,
                0,
                "gemini-3.5-flash-low\tGemini 3.5 Flash (Low)\n"
                "gemini-3.1-pro-low\tGemini 3.1 Pro (Low)\n",
                "",
            )
        return pipeline.subprocess.CompletedProcess(
            args,
            1,
            "",
            "Error: Eligibility check failed: UNAVAILABLE (code 503): " + private_detail,
        )

    with pytest.raises(ValueError) as raised:
        pipeline.validate_antigravity_cli_capabilities(
            ["/opt/tools/agy-1.1.3"],
            runner=fake_run,
            route_config=route,
        )

    assert "category=ELIGIBILITY_UNAVAILABLE" in str(raised.value)
    assert "http_status=503" in str(raised.value)
    assert "stderr_sha256=" in str(raised.value)
    assert private_detail not in str(raised.value)


def test_content_cli_transport_is_independent_from_v4_broker_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: object) -> object:
        calls.append(args)
        return pipeline.subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout=json.dumps({"ok": True}),
            stderr="",
        )

    monkeypatch.setenv("AGY_GEMINI_TRANSPORT", "cli")
    monkeypatch.setenv("AGY_GEMINI_V4_BROKER", "1")
    monkeypatch.delenv("AGY_GEMINI_V4_EXECUTABLE", raising=False)
    monkeypatch.delenv("AGY_GEMINI_V4_EXECUTABLE_SHA256", raising=False)
    monkeypatch.setenv("AGY_GEMINI_CLI", "/opt/tools/agy-1.1.3")
    monkeypatch.setattr(pipeline.subprocess, "run", fake_run)

    with pytest.raises(ValueError, match="Antigravity CLI transport does not expose writer route"):
        GeminiClient.from_environment()

    assert calls == []


def test_production_single_request_transport_disables_redirects() -> None:
    handler = pipeline._NoRedirectHandler()

    assert (
        handler.redirect_request(
            pipeline.urllib.request.Request("https://example.invalid"),
            None,
            302,
            "must not follow",
            {},
            "https://redirect.invalid",
        )
        is None
    )


@pytest.mark.parametrize(
    ("http_status", "expected_code", "expected_status_class"),
    [
        (400, "API_HTTP_ERROR", "4xx"),
        (401, "API_AUTH", "4xx"),
        (403, "API_AUTH", "4xx"),
        (404, "API_MODEL_UNAVAILABLE", "4xx"),
        (429, "API_RATE_LIMITED", "4xx"),
        (500, "API_HTTP_ERROR", "5xx"),
        (503, "API_HTTP_ERROR", "5xx"),
    ],
)
def test_production_http_failure_exposes_only_sanitized_status_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
    http_status: int,
    expected_code: str,
    expected_status_class: str,
) -> None:
    private_body = b"GEMINI_API_KEY=must-not-persist provider response body"

    def fail_provider(provider_request: object, **_kwargs: object) -> object:
        raise pipeline.urllib.error.HTTPError(
            getattr(provider_request, "full_url", "https://example.invalid"),
            http_status,
            "private-provider-detail",
            {},
            io.BytesIO(private_body),
        )

    monkeypatch.setattr(pipeline, "_single_request_urlopen", fail_provider)
    client = GeminiClient(api_key="redacted")

    with pytest.raises(pipeline.GeminiApiFailure) as raised:
        client._single_request_http_transport("gemini-test", {"safe": True})

    assert raised.value.error_code == expected_code
    assert raised.value.http_status == http_status
    assert raised.value.http_status_class == expected_status_class
    assert private_body.decode() not in str(raised.value)


@pytest.mark.parametrize(
    ("reason", "expected_code"),
    [
        ("RATE_LIMIT_EXCEEDED", "API_RATE_LIMITED"),
        ("QUOTA_EXCEEDED", "API_RATE_LIMITED"),
        ("UNRECOGNIZED_REASON", "API_RATE_LIMITED"),
    ],
)
def test_production_429_does_not_infer_daily_quota_from_error_info_reason(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    expected_code: str,
) -> None:
    private_marker = "private-quota-detail-must-not-persist"
    body = json.dumps(
        {
            "error": {
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": reason,
                        "metadata": {"private": private_marker},
                    }
                ]
            }
        }
    ).encode()

    def fail_provider(provider_request: object, **_kwargs: object) -> object:
        raise pipeline.urllib.error.HTTPError(
            getattr(provider_request, "full_url", "https://example.invalid"),
            429,
            "private-provider-detail",
            {},
            io.BytesIO(body),
        )

    monkeypatch.setattr(pipeline, "_single_request_urlopen", fail_provider)
    client = GeminiClient(api_key="redacted")

    with pytest.raises(pipeline.GeminiApiFailure) as raised:
        client._single_request_http_transport("gemini-test", {"safe": True})

    assert raised.value.error_code == expected_code
    assert raised.value.http_status == 429
    assert private_marker not in str(raised.value)


@pytest.mark.parametrize(
    ("quota_id", "expected_code"),
    [
        (
            "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            "API_QUOTA",
        ),
        (
            "GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
            "API_RATE_LIMITED",
        ),
    ],
)
def test_production_429_classifies_real_generate_content_quota_failure(
    quota_id: str,
    expected_code: str,
) -> None:
    body = json.dumps(
        {
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "QUOTA_EXCEEDED",
                    },
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [
                            {
                                "quotaMetric": "private-metric-must-not-persist",
                                "quotaId": quota_id,
                                "quotaDimensions": {
                                    "model": "private-model-detail"
                                },
                            }
                        ],
                    }
                ],
            }
        }
    ).encode()
    error = pipeline.urllib.error.HTTPError(
        "https://example.invalid",
        429,
        "private-provider-detail",
        {},
        io.BytesIO(body),
    )

    assert pipeline._gemini_error_code_for_http_error(error) == expected_code


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        ("nonzero", "CLI_NONZERO"),
        ("timeout", "CLI_TIMEOUT"),
        ("not-found", "CLI_NOT_FOUND"),
        ("envelope", "CLI_ENVELOPE_ERROR"),
    ],
)
def test_cli_transport_exposes_only_closed_failure_code(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected_code: str,
) -> None:
    private_detail = "/Users/example/private prompt GEMINI_API_KEY=must-not-persist"

    def fake_run(args: list[str], **_kwargs: object) -> object:
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, timeout=1, stderr=private_detail)
        if failure == "not-found":
            raise FileNotFoundError(private_detail)
        if failure == "nonzero":
            return pipeline.subprocess.CompletedProcess(args, 7, "", private_detail)
        return pipeline.subprocess.CompletedProcess(
            args,
            0,
            json.dumps({"error": private_detail}),
            "",
        )

    monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
    client = GeminiClient(
        writer_model="gemini-3.5-flash",
        reviewer_model="gemini-3.1-pro",
    )
    client.transport = client._cli_transport
    monkeypatch.setenv("AGY_GEMINI_CLI", "/opt/tools/gemini")

    with pytest.raises(RuntimeError) as raised:
        client.generate_json("writer", private_detail, {"type": "object"})

    assert getattr(raised.value, "error_code", None) == expected_code
    assert private_detail not in str(raised.value)


def test_external_model_brief_excludes_private_repo_metadata() -> None:
    brief = {
        "schema_version": 1,
        "run_id": "private-run-id",
        "mode": "create",
        "source": {"type": "matrix", "path": "private/cluster_plan.md"},
        "articles": [
            {
                "matrix": {
                    "id": "PRIVATE-ID",
                    "primaryKeyword": "公開主題",
                    "title": "公開主題是什麼？公開標題方向",
                    "intent": "公開搜尋意圖",
                },
                "target": {
                    "id": "PRIVATE-ID",
                    "section": "mbti",
                    "product": "personality",
                    "slug": "private-slug",
                    "serial": "personality-9999",
                    "urlSlug": "private-url",
                    "primaryKeyword": "公開主題",
                    "published": "2026-07-18",
                    "updated": "2026-07-18",
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }

    public = pipeline.public_model_brief(brief)
    encoded = json.dumps(public, ensure_ascii=False)

    assert public["articles"][0]["slot"] == "article-01"
    assert public["articles"][0]["primaryKeyword"] == "公開主題"
    assert public["articles"][0]["titleDirection"] == "公開主題是什麼？公開標題方向"
    assert public["articles"][0]["searchIntent"] == "公開搜尋意圖"
    for secret in ["private-run-id", "PRIVATE-ID", "private-slug", "personality-9999", "private-url", "cluster_plan.md"]:
        assert secret not in encoded


def test_create_writer_prompt_requires_description_local_boundary() -> None:
    brief = {
        "schema_version": 1,
        "run_id": "prompt-boundary",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": "PROMPT-BOUNDARY",
                    "primaryKeyword": "土星回歸",
                    "title": "土星回歸是什麼？",
                    "intent": "理解人生階段",
                },
                "target": {
                    "id": "PROMPT-BOUNDARY",
                    "section": "astrology",
                    "product": "astrology",
                    "slug": "saturn-return",
                    "serial": "astrology-0115",
                    "urlSlug": "saturn-return",
                    "primaryKeyword": "土星回歸",
                    "published": "2026-07-23",
                    "updated": "2026-07-23",
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }

    prompt = pipeline._writer_prompt(brief)

    assert "meta description 欄位本身必須明寫" in prompt
    assert "不得只把限制放在正文" in prompt
    assert "正文第一段第一句必須完整且連續包含該篇 primaryKeyword" in prompt
    # 繁中初稿的正文形狀由寫稿指示固定，指示與內嵌 policy 都必須是請求端目標形狀的那一組。
    assert (
        pipeline.publication_presentation_instruction(
            "create", zhtw_create_shape=True
        )
        in prompt
    )
    assert pipeline.publication_presentation_instruction("create") not in prompt
    assert "publicationPolicy 由本機可信資料補齊" in prompt
    assert "不得寫入研究、統計、百分比或方法型主張" in prompt
    assert "每節2 到 4段" not in prompt
    assert "每節恰好 3段" in prompt
    assert "正文必須輸出 5 節、每節 3 段，每段 87 到 133 字" in prompt
    assert "這 15 段加總即落在 1300 到 2000 字的硬範圍內" in prompt
    assert "title 硬範圍為 20 到 45 字，初稿以 28 到 36 字為目標" in prompt
    assert "description 硬範圍為 70 到 95 字" in prompt
    assert "description 以 80 到 90 個中文字為初稿目標" in prompt
    assert "即使是否定句也改用其他說法" in prompt
    context_tail = prompt.rfind("bounded repair contract:")
    assert prompt.rfind("title 硬範圍為 20 到 45 字") > context_tail
    assert prompt.rfind("description 硬範圍為 70 到 95 字") > context_tail


def test_create_writing_contract_is_projected_and_generic_copy_fails_closed() -> None:
    article = make_deterministic_green_create_article("WRITING-CONTRACT")
    brief = {
        "schema_version": 1,
        "run_id": "writing-contract",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": article["id"],
                    "primaryKeyword": article["primaryKeyword"],
                    "title": article["title"],
                    "intent": "讀者想處理一個具體困擾",
                },
                "target": {
                    field: article[field]
                    for field in [
                        "id",
                        "section",
                        "product",
                        "slug",
                        "serial",
                        "urlSlug",
                        "primaryKeyword",
                        "published",
                        "updated",
                    ]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }

    public = pipeline.public_model_brief(brief)
    writing_contract = public["writingPolicy"]["writingContract"]
    assert writing_contract["problemBeforeTool"] is True
    assert writing_contract["secondSentenceMustBeArticleSpecific"] is True
    assert writing_contract["forbiddenOpeningPatterns"] == [
        "^查.{1,40}的人通常不是想背"
    ]
    assert writing_contract["minimumDistinctActionVerbs"] == 3
    assert set(writing_contract["countedActionVerbs"]) == pipeline.ARTICLE_ACTION_VERBS
    assert writing_contract["minimumSceneSentences"] == 2
    assert writing_contract["minimumObservableActionSentences"] == 2
    assert writing_contract["minimumCounterexamples"] == 1
    assert len(writing_contract["sectionFlow"]) == 5
    assert writing_contract["standaloneCta"] == "forbidden"

    writer_prompt = pipeline._writer_prompt(brief)
    reviewer_prompt = pipeline._reviewer_prompt(
        brief,
        {"schema_version": 1, "run_id": brief["run_id"], "mode": "create", "articles": [article]},
        [],
    )
    assert "逐項遵守 public brief 的 writingPolicy.writingContract。" in writer_prompt
    for field, value in writing_contract.items():
        encoded_field_value = json.dumps(
            {field: value},
            ensure_ascii=False,
        )[1:-1]
        assert encoded_field_value in writer_prompt
    assert pipeline._create_writing_instruction() not in writer_prompt
    assert pipeline._create_writing_instruction() in reviewer_prompt
    for expected in [
        "開頭第二句",
        "查 X 的人通常不是想背",
        "3 個不同的具體動詞",
        "記錄、確認、核對",
        "2 個專屬生活場景",
        "不得放獨立 CTA",
    ]:
        assert expected not in writer_prompt
        assert expected in reviewer_prompt

    generic = (
        "查測試關鍵字的人通常不是想背定義，而是希望快速理解抽象概念。"
        "這段內容只提供一般描述，沒有放入專屬困擾、生活畫面或能實際辨認的行為差異。"
    )
    article["bodySections"] = [
        {
            "heading": f"測試關鍵字的一般說明 {section + 1}",
            "paragraphs": [
                (generic + f"這是第{section + 1}節第{paragraph + 1}段的補充說明。")[:110]
                for paragraph in range(3)
            ],
        }
        for section in range(5)
    ]
    codes = {finding["code"] for finding in pipeline.quality_findings([article])}
    assert {
        "templated_opening",
        "scenario_density",
        "concrete_verbs",
        "observable_action_density",
        "missing_counterexample_or_limit",
    } <= codes


def test_create_batch_rejects_openings_that_only_swap_primary_keyword() -> None:
    first = make_deterministic_green_create_article("OPENING-ONE")
    second = make_deterministic_green_create_article("OPENING-TWO")
    second["primaryKeyword"] = "第二關鍵字"
    second["title"] = str(second["title"]).replace("測試關鍵字", "第二關鍵字")
    second["description"] = str(second["description"]).replace(
        "測試關鍵字",
        "第二關鍵字",
    )
    second["answer"] = str(second["answer"]).replace("測試關鍵字", "第二關鍵字")
    for paragraph in second["bodySections"][0]["paragraphs"][:2]:
        index = second["bodySections"][0]["paragraphs"].index(paragraph)
        second["bodySections"][0]["paragraphs"][index] = str(paragraph).replace(
            "測試關鍵字",
            "第二關鍵字",
        )

    findings = pipeline.quality_findings([first, second])
    templated = {
        finding["article_id"]
        for finding in findings
        if finding["code"] == "templated_opening_pair"
    }

    assert templated == {"OPENING-ONE", "OPENING-TWO"}


def test_create_schema_repair_preserves_structured_contract_and_tail_priority(
    tmp_path: Path,
) -> None:
    article = make_deterministic_green_create_article("CREATE-SCHEMA-REPAIR")
    brief = {
        "schema_version": 1,
        "run_id": "create-schema-repair",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": article["id"],
                    "primaryKeyword": article["primaryKeyword"],
                    "title": article["title"],
                    "intent": "公開搜尋意圖",
                },
                "target": {
                    field: article[field]
                    for field in [
                        "id",
                        "section",
                        "product",
                        "slug",
                        "serial",
                        "urlSlug",
                        "primaryKeyword",
                        "published",
                        "updated",
                    ]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    (tmp_path / "brief.json").write_text(
        json.dumps(brief, ensure_ascii=False),
        encoding="utf-8",
    )
    schema_failure = ExternalWriterSchemaInvalid(
        "a" * 40,
        "V4BrokerFailure",
        failure_category="SCHEMA_INVALID_PAYLOAD",
        request_sha256="b" * 64,
    )
    schema_failure.schema_diagnostics = (
        ("minLength", ("articles", 0, "title")),
        ("minLength", ("articles", 0, "description", "readerProblem")),
    )

    class SequenceClient:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.writer_prompts: list[str] = []
            self.reviewer_prompts: list[str] = []

        def generate_json(
            self,
            role: str,
            prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                self.writer_prompts.append(prompt)
                if len(self.writer_prompts) == 1:
                    raise schema_failure
                return {"articles": [make_external_create_article(
                    article, description_parts=make_external_description_repair_parts(),
                )]}
            self.reviewer_prompts.append(prompt)
            return {
                "articles": [
                    {"slot": "article-01", "verdict": "APPROVE", "findings": []}
                ]
            }

    client = SequenceClient()
    candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        client,
        max_repairs=0,
    )
    evidence = json.loads((tmp_path / "run-evidence.json").read_text())
    repair_prompt = client.writer_prompts[1]
    writing_contract = pipeline.public_model_brief(brief)["writingPolicy"][
        "writingContract"
    ]

    assert candidate["articles"][0]["id"] == article["id"]
    assert review["articles"][0]["verdict"] == "APPROVE"
    assert evidence["schema_repairs_used"] == 1
    assert len(client.writer_prompts) == 2
    assert len(client.reviewer_prompts) == 1
    assert "逐項遵守 public brief 的 writingPolicy.writingContract。" in repair_prompt
    for field, value in writing_contract.items():
        encoded_field_value = json.dumps(
            {field: value},
            ensure_ascii=False,
        )[1:-1]
        assert encoded_field_value in repair_prompt
    assert pipeline._create_writing_instruction() not in repair_prompt
    assert pipeline._create_writing_instruction() in client.reviewer_prompts[0]
    context_tail = repair_prompt.rfind("bounded repair contract:")
    title_boundary = repair_prompt.rfind("title 硬範圍為 20 到 45 字")
    description_boundary = repair_prompt.rfind(
        "description 硬範圍為 70 到 95 字"
    )
    diagnostics = repair_prompt.rfind("closed schema diagnostics")
    assert context_tail < title_boundary < description_boundary < diagnostics
    assert '"path": ["articles", 0, "title"]' in repair_prompt
    assert '"path": ["articles", 0, "description", "readerProblem"]' in repair_prompt


def test_existing_create_brief_reuses_identity_with_current_writing_contract() -> None:
    article = make_deterministic_green_create_article("REUSED-BRIEF")
    target_fields = {
        field: article[field]
        for field in [
            "id",
            "section",
            "product",
            "slug",
            "serial",
            "urlSlug",
            "primaryKeyword",
            "published",
            "updated",
        ]
    }
    brief = {
        "schema_version": 1,
        "run_id": "reused-brief",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": article["id"],
                    "title": article["title"],
                    "intent": "沿用選題並採用最新寫作契約",
                },
                "target": target_fields,
                "policy": {"policyVersion": "pantheon-article-publication-v2.0.0"},
            }
        ],
    }

    public = pipeline.public_model_brief(brief)
    candidate = pipeline.hydrate_candidate(
        brief,
        {"articles": [make_external_create_article(article)]},
    )

    assert public["writingPolicy"]["policyVersion"] == "pantheon-article-publication-v2.1.0"
    assert public["writingPolicy"]["writingContract"]["problemBeforeTool"] is True
    assert {
        field: candidate["articles"][0][field]
        for field in target_fields
    } == target_fields
    assert (
        candidate["articles"][0]["publicationPolicy"]["policyVersion"]
        == "pantheon-article-publication-v2.1.0"
    )


def test_create_repair_prompt_includes_measured_targets_for_lite_writer() -> None:
    article = make_article("PROMPT-REPAIR")
    article["description"] = "這段描述太短，不能替個人下結論。"
    article["bodySections"] = article["bodySections"][:1]
    brief = {
        "schema_version": 1,
        "run_id": "prompt-repair",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": article["id"],
                    "primaryKeyword": article["primaryKeyword"],
                    "title": article["title"],
                    "intent": "公開搜尋意圖",
                },
                "target": {
                    field: article[field]
                    for field in ["id", "section", "product", "slug", "serial", "urlSlug", "primaryKeyword", "published", "updated"]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "create",
        "articles": [article],
    }
    findings = [
        {"article_id": article["id"], "code": "description_length", "message": "meta description 必須為 70 到 95 字"},
        {"article_id": article["id"], "code": "answer_length", "message": "answer 必須在 50 字內"},
        {"article_id": article["id"], "code": "body_length", "message": "正文不足"},
        {"article_id": article["id"], "code": "paragraph_length", "message": "段落不足"},
        {"article_id": article["id"], "code": "banned_phrase", "message": "命中禁詞：保證"},
    ]

    prompt = pipeline._writer_prompt(brief, candidate, findings)

    assert '"description_characters":' in prompt
    assert '"body_characters":' in prompt
    assert '"section_count":' in prompt
    assert '"paragraph_characters":' in prompt
    assert "description 修復目標為 85 到 90 個 Unicode 字元" in prompt
    assert "article-01 本機實測 description 為" in prompt
    assert "讀者困擾、具體情境、可觀察行動、限制或不適用情況" in prompt
    assert "readerProblem、concreteSituation、observableAction、nextStep" in prompt
    assert "固定 boundary 句由本機附加" in prompt
    assert "本文只提供通用理解，不能替個人下結論。" in prompt
    assert "provider parts 不得自行重複 boundary" in prompt
    assert "不要只在 prior 內容尾端補短語" in prompt
    assert "answer 修復目標為 35 到 45 個 Unicode 字元" in prompt
    assert "有 active finding 的欄位不得逐字沿用 prior public candidate" in prompt
    assert prompt.rfind("有 active finding 的欄位不得逐字沿用 prior public candidate") > prompt.rfind("逐項遵守 public brief 的 writingPolicy.writingContract。")
    assert "正文修復目標為 5 節、每節 3 段、每段 87 到 133 字" in prompt
    assert "各段加總必須落在 1300 到 2000 字" in prompt
    assert "article-01 本機實測正文為" in prompt
    assert "逐一移除 findings 指出的禁詞" in prompt
    # 修稿輪也必須只出現請求端目標形狀的那一組形狀。
    assert (
        pipeline.publication_presentation_instruction(
            "create", zhtw_create_shape=True
        )
        in prompt
    )
    assert pipeline.publication_presentation_instruction("create") not in prompt
    assert "description 以 80 到 90 個中文字為初稿目標" in prompt
    writing_contract = pipeline.public_model_brief(brief)["writingPolicy"][
        "writingContract"
    ]
    assert "逐項遵守 public brief 的 writingPolicy.writingContract。" in prompt
    for field, value in writing_contract.items():
        encoded_field_value = json.dumps(
            {field: value},
            ensure_ascii=False,
        )[1:-1]
        assert encoded_field_value in prompt
    assert pipeline._create_writing_instruction() not in prompt
    context_tail = prompt.rfind("bounded repair contract:")
    assert prompt.rfind("title 硬範圍為 20 到 45 字") > context_tail
    assert prompt.rfind("description 硬範圍為 70 到 95 字") > context_tail


def test_create_action_verb_repair_exposes_validator_vocabulary() -> None:
    directives = pipeline._create_repair_directives(
        [{"code": "concrete_verbs", "message": "至少需要 3 個不同的具體行動動詞"}]
    )

    assert all(verb in directives for verb in pipeline.ARTICLE_ACTION_VERBS)
    assert "正文情境" in directives
    assert "不得只列出動詞" in directives
    assert "本機計數" in directives


def test_create_repair_directives_cover_description_boundary_without_length_finding() -> None:
    article = make_article("DESCRIPTION-BOUNDARY-ONLY")
    candidate = {
        "schema_version": 1,
        "run_id": "description-boundary-only",
        "mode": "create",
        "articles": [article],
    }
    directives = pipeline._create_repair_directives(
        [
            {
                "article_id": article["id"],
                "code": "description_boundary",
                "message": "meta description 本身必須包含明確限制",
            }
        ],
        candidate=candidate,
        repair_contract={"article-01": ("description",)},
    )

    assert "本文只提供通用理解，不能替個人下結論。" in directives
    assert "provider parts 不得自行重複 boundary" in directives


def test_rewrite_initial_and_repair_prompts_include_generation_contract() -> None:
    brief = make_rewrite_brief()
    source = brief["articles"][0]
    article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": make_rewrite_sections(),
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "rewrite_existing_body",
        "articles": [article],
    }
    finding = {
        "article_id": source["article_id"],
        "code": "paragraph_length",
        "message": "第 1 節第 1 段為 131 字；必須 90 到 130 字",
    }

    prompts = [
        pipeline._writer_prompt(brief),
        pipeline._writer_prompt(brief, candidate, [finding]),
    ]

    for prompt in prompts:
        assert pipeline.publication_presentation_instruction(
            "rewrite_existing_body"
        ) in prompt
        assert "正文以 1500 到 1800 字為生成目標" in prompt
        assert "每段以 95 到 110 字為生成目標" in prompt
        assert "130 字是硬上限" in prompt
        assert "不得在同一篇內逐字重複完整段落" in prompt


def test_standalone_answer_repair_fields_only_authorize_answer() -> None:
    article = make_article("STANDALONE-ANSWER-REPAIR")
    article["answer"] = "太短"
    finding = {
        "article_id": article["id"],
        "code": "standalone_answer",
        "message": "answer 必須可獨立理解",
    }

    fields = pipeline._create_repair_fields(article, [finding])
    contract = pipeline._create_repair_contract(
        {
            "schema_version": 1,
            "run_id": "standalone-answer-repair",
            "mode": "create",
            "articles": [article],
        },
        [finding],
    )
    properties = pipeline.external_create_repair_schema(contract)["properties"][
        "articles"
    ]["items"]["properties"]

    assert fields == {"answer"}
    assert contract == {"article-01": ("answer",)}
    assert set(properties) == {"slot", "answer"}


def test_single_slot_create_repair_schema_requires_contract_fields_and_hydrates() -> None:
    article = make_deterministic_green_create_article("SINGLE-SLOT-SCHEMA-CONTRACT")
    candidate = {
        "schema_version": 1,
        "run_id": "single-slot-schema-contract",
        "mode": "create",
        "articles": [article],
    }
    contract = {"article-01": ("bodySections",)}
    article_schema = pipeline.external_create_repair_schema(contract)["properties"][
        "articles"
    ]["items"]

    assert article_schema["required"] == ["slot", "bodySections"]
    assert not set(article_schema["required"]) <= {"slot"}
    complete = {
        "slot": "article-01",
        "bodySections": article["bodySections"],
    }
    assert set(article_schema["required"]) <= set(complete)
    assert pipeline.hydrate_create_repair(
        candidate,
        {"articles": [complete]},
        contract,
    ) == candidate


def test_description_repair_provider_uses_structured_parts_then_hydrates_to_canonical_string() -> None:
    article = make_deterministic_green_create_article("DESCRIPTION-STRUCTURED-REPAIR")
    candidate = {
        "schema_version": 1,
        "run_id": "description-structured-repair",
        "mode": "create",
        "articles": [article],
    }
    contract = {"article-01": ("description",)}
    schema = pipeline.external_create_repair_schema(contract)["properties"][
        "articles"
    ]["items"]["properties"]["description"]
    parts = make_external_description_repair_parts()
    external = {
        "articles": [
            {
                "slot": "article-01",
                "description": parts,
            }
        ]
    }

    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["required"] == [
        "readerProblem",
        "concreteSituation",
        "observableAction",
        "nextStep",
    ]
    assert set(schema["properties"]) == set(schema["required"])
    assert gemini_broker._validate_json_schema(
        external,
        pipeline.external_create_repair_schema(contract),
    )

    repaired = pipeline.hydrate_create_repair(
        candidate,
        external,
        contract,
        enforce_policy=False,
    )
    expected = (
        "；".join(parts[field] for field in schema["required"])
        + "。本文只提供通用理解，不能替個人下結論。"
    )
    assert repaired["articles"][0]["description"] == expected
    assert not {
        "description_length",
        "description_boundary",
        "description_context_and_limit",
    } & {
        finding["code"]
        for finding in pipeline.quality_findings(repaired["articles"])
    }


def test_description_repair_preserves_overlong_parts_for_bounded_rewrite() -> None:
    article = make_deterministic_green_create_article("DESCRIPTION-STRUCTURED-TRIM")
    candidate = {
        "schema_version": 1,
        "run_id": "description-structured-trim",
        "mode": "create",
        "articles": [article],
    }
    contract = {"article-01": ("description",)}
    parts = {
        "readerProblem": "不知道如何在人際交往中拿捏分寸與確認互動邊界",
        "concreteSituation": "在人際互動中面對對方冷淡回應或拒絕邀約的情境",
        "observableAction": "記錄對方的回訊息頻率、肢體距離與話題深入程度",
        "nextStep": "將觀察範圍縮小到最近三次具體互動並記錄行為模式",
    }

    repaired = pipeline.hydrate_create_repair(
        candidate,
        {"articles": [{"slot": "article-01", "description": parts}]},
        contract,
        enforce_policy=False,
    )
    description = repaired["articles"][0]["description"]

    assert description == (
        "；".join(parts.values()) + "。本文只提供通用理解，不能替個人下結論。"
    )
    assert "description_length" in {
        finding["code"] for finding in pipeline.quality_findings(repaired["articles"])
    }
    assert candidate["articles"][0] == article


@pytest.mark.parametrize("rewrite_succeeds", [True, False])
def test_description_repair_reviews_only_complete_in_budget_parts(
    tmp_path: Path, rewrite_succeeds: bool,
) -> None:
    article = make_deterministic_green_create_article("DESCRIPTION-COMPLETE-E2E")
    article["description"] = "描述太短，不能替個人下結論。"
    brief = {
        "schema_version": 1, "run_id": "description-complete-e2e", "mode": "create",
        "articles": [{
            "matrix": {"id": article["id"], "primaryKeyword": article["primaryKeyword"],
                       "title": article["title"], "intent": "公開搜尋意圖"},
            "target": {field: article[field] for field in (
                "id", "section", "product", "slug", "serial", "urlSlug",
                "primaryKeyword", "published", "updated",
            )},
            "policy": pipeline.compact_publication_policy(),
        }],
    }
    pipeline.write_json(tmp_path / "brief.json", brief)
    _record_legacy_writer_contract(tmp_path)
    long_parts = {
        "readerProblem": "讀者正面臨情感共鳴極高但日常執行常落空的困擾",
        "concreteSituation": "當兩人面對日常財務或生活雜務時意見不同",
        "observableAction": "在意見分歧時記錄彼此的回應方式與後續行動",
        "nextStep": "把焦點縮小到具體的日常互動再逐項確認界線",
    }
    short_parts = make_external_description_repair_parts()

    class RecordingClient:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.calls: list[str] = []

        def generate_json(self, role: str, prompt: str, schema: dict) -> dict:
            self.calls.append(role)
            if role == "writer":
                count = self.calls.count("writer")
                if count == 1:
                    return {"articles": [make_external_create_article(article)]}
                properties = schema["properties"]["articles"]["items"]["properties"]
                assert set(properties) == {"slot", "description"}
                assert "本機保留完整片段，不會切字" in prompt
                parts = short_parts if rewrite_succeeds and count == 3 else long_parts
                return {"articles": [{"slot": "article-01", "description": parts}]}
            assert rewrite_succeeds and self.calls == ["writer"] * 3 + ["reviewer"]
            assert "；".join(short_parts.values()) in prompt
            assert "public deterministic findings:\n[]" in prompt
            return {"articles": [{"slot": "article-01", "verdict": "APPROVE", "findings": []}]}

    client = RecordingClient()
    candidate, review = pipeline.run_writer_reviewer(tmp_path, client, max_repairs=2)
    intermediate = json.loads((tmp_path / "attempts/02/candidate.json").read_text())
    assert intermediate["articles"][0]["description"] == (
        "；".join(long_parts.values()) + "。本文只提供通用理解，不能替個人下結論。"
    )
    intermediate_findings = json.loads((tmp_path / "attempts/02/deterministic-findings.json").read_text())
    assert "description_length" in {item["code"] for item in intermediate_findings}
    assert review["articles"][0]["candidate_sha256"] == pipeline.article_sha256(candidate["articles"][0])
    assert review["articles"][0]["verdict"] == ("APPROVE" if rewrite_succeeds else "REJECT")
    assert client.calls == ["writer"] * 3 + (["reviewer"] if rewrite_succeeds else [])
    assert {field: value for field, value in candidate["articles"][0].items() if field != "description"} == {
        field: value for field, value in article.items() if field != "description"
    }
    evidence = json.loads((tmp_path / "run-evidence.json").read_text())
    assert evidence["content_repairs_used"] == 2
    assert evidence["schema_repairs_used"] == 0
    assert evidence["approval_created"] is False
    assert not (tmp_path / "approval.json").exists()


def test_description_repair_hydration_does_not_pad_insufficient_parts() -> None:
    article = make_deterministic_green_create_article("DESCRIPTION-STRUCTURED-SHORT")
    candidate = {
        "schema_version": 1,
        "run_id": "description-structured-short",
        "mode": "create",
        "articles": [article],
    }
    contract = {"article-01": ("description",)}
    parts = {
        "readerProblem": "困擾",
        "concreteSituation": "情境",
        "observableAction": "行動",
        "nextStep": "下一步",
    }

    repaired = pipeline.hydrate_create_repair(
        candidate,
        {"articles": [{"slot": "article-01", "description": parts}]},
        contract,
        enforce_policy=False,
    )
    description = repaired["articles"][0]["description"]
    codes = {
        finding["code"]
        for finding in pipeline.quality_findings(repaired["articles"])
    }

    assert "description_length" in codes
    assert "困擾" in description
    assert "情境" in description
    assert "行動" in description
    assert "下一步" in description


def test_create_repair_hydration_reflows_paragraphs_without_changing_body_text() -> None:
    article = make_deterministic_green_create_article("CREATE-REPAIR-REFLOW")
    candidate = {
        "schema_version": 1,
        "run_id": "create-repair-reflow",
        "mode": "create",
        "articles": [article],
    }
    contract = {"article-01": ("bodySections",)}
    body = json.loads(json.dumps(article["bodySections"], ensure_ascii=False))
    first = body[0]
    combined = "".join(first["paragraphs"])
    first["paragraphs"] = [combined[:70], combined[70:170], combined[170:]]
    external_text = ["".join(section["paragraphs"]) for section in body]

    repaired = pipeline.hydrate_create_repair(
        candidate,
        {"articles": [{"slot": "article-01", "bodySections": body}]},
        contract,
        enforce_policy=False,
    )
    repaired_body = repaired["articles"][0]["bodySections"]

    assert ["".join(section["paragraphs"]) for section in repaired_body] == external_text
    assert all(
        80 <= len(paragraph) <= 160
        for section in repaired_body
        for paragraph in section["paragraphs"]
    )
    assert not {
        finding["code"]
        for finding in pipeline.quality_findings(repaired["articles"])
    } & {"paragraph_length", "paragraph_count"}


def test_create_repair_hydration_does_not_invent_missing_body_text() -> None:
    article = make_deterministic_green_create_article("CREATE-REPAIR-REFLOW-SHORT")
    candidate = {
        "schema_version": 1,
        "run_id": "create-repair-reflow-short",
        "mode": "create",
        "articles": [article],
    }
    contract = {"article-01": ("bodySections",)}
    body = json.loads(json.dumps(article["bodySections"], ensure_ascii=False))
    body[0]["paragraphs"] = ["太短", "仍然太短"]

    repaired = pipeline.hydrate_create_repair(
        candidate,
        {"articles": [{"slot": "article-01", "bodySections": body}]},
        contract,
        enforce_policy=False,
    )
    repaired_first = repaired["articles"][0]["bodySections"][0]["paragraphs"]
    codes = {
        finding["code"]
        for finding in pipeline.quality_findings(repaired["articles"])
    }

    assert repaired_first == ["太短", "仍然太短"]
    assert "paragraph_length" in codes


def test_multi_slot_create_repair_schema_preserves_slot_only_required() -> None:
    contract = {
        "article-01": ("title",),
        "article-02": ("bodySections",),
    }

    article_schema = pipeline.external_create_repair_schema(contract)["properties"][
        "articles"
    ]["items"]

    assert article_schema["required"] == ["slot"]


def test_repair_fields_cover_all_repairable_deterministic_create_codes() -> None:
    article = make_article("DETERMINISTIC-REPAIR-FIELDS")
    expected = {
        "answer_length": {"answer"},
        "body_length": {"bodySections"},
        "body_length_insufficient": {"bodySections"},
        "cross_corpus_originality": {"bodySections"},
        "description_boundary": {"description"},
        "description_context_and_limit": {"description"},
        "description_length": {"description"},
        "explicit_limit_or_counterexample": {"bodySections"},
        "missing_boundary": {"description"},
        "opening_keyword": {"bodySections"},
        "opening_primary_intent": {"bodySections"},
        "paragraph_count": {"bodySections"},
        "paragraph_length": {"bodySections"},
        "paragraph_length_violation": {"bodySections"},
        "repeated_sentence": {"bodySections"},
        "required_tags": {"tags"},
        "section_count": {"bodySections"},
        "standalone_answer": {"answer"},
        "title_keyword": {"title"},
        "title_length": {"title"},
        "title_primary_intent": {"title"},
    }

    actual = {
        code: pipeline._create_repair_fields(
            article,
            [{"article_id": article["id"], "code": code, "message": code}],
            deterministic_findings=True,
        )
        for code in expected
    }

    assert actual == expected


def test_false_pantheon_origin_repair_fields_follow_actual_matching_fields() -> None:
    def with_false_origin(*fields: str) -> dict[str, object]:
        article = make_deterministic_green_create_article("MBTI-INTP-AH")
        if "title" in fields:
            article["title"] = "測試關鍵字是 Pantheon 自創分類，仍須核對具體情境與限制"
        if "description" in fields:
            seed = "測試關鍵字是 Pantheon 自創的分類；本文只提供通用理解，不能替個人下結論。"
            article["description"] = (seed + "仍須核對情境與資料限制。" * 10)[:84]
        if "answer" in fields:
            article["answer"] = "測試關鍵字是 Pantheon 的產品分類，不能替個人下結論。"
        if "bodySections" in fields:
            seed = "測試關鍵字是 Pantheon 的產品分類；先核對具體情境與限制。"
            article["bodySections"][0]["paragraphs"][0] = (
                seed + "逐項記錄可觀察資料。" * 20
            )[:100]
        return article

    for field in ["title", "description", "answer", "bodySections"]:
        article = with_false_origin(field)
        findings = pipeline.quality_findings([article])
        assert {finding["code"] for finding in findings} == {
            "false_pantheon_origin"
        }
        assert pipeline._create_repair_fields(
            article,
            findings,
            deterministic_findings=True,
        ) == {field}

    article = with_false_origin("title", "answer")
    findings = pipeline.quality_findings([article])
    assert pipeline._create_repair_fields(
        article,
        findings,
        deterministic_findings=True,
    ) == {"title", "answer"}

    # 其他 60 個組合適用同一條規則，不只 INTP。
    article = with_false_origin("answer")
    article["id"] = "MBTI-ESFP-OC"
    assert {finding["code"] for finding in pipeline.quality_findings([article])} == {
        "false_pantheon_origin"
    }


@pytest.mark.parametrize(
    "sentence",
    [
        "測試關鍵字是網路流行的 64 型人格之一，不是官方 MBTI 分類，不能替個人下結論。",
        "網友常把測試關鍵字稱為果斷加溫暖，這只是社群俗稱，不能替個人下結論。",
        "測試關鍵字不是 Pantheon 的產品分類，不能替個人下結論。",
        "測試關鍵字並非由 Pantheon 自創，不能替個人下結論。",
    ],
)
def test_mbti_branch_articles_may_state_popular_origin(sentence: str) -> None:
    article = make_deterministic_green_create_article("MBTI-INTP-AH")
    article["answer"] = sentence
    assert pipeline.quality_findings([article]) == []


def test_false_pantheon_origin_bounded_create_repair_is_strict_and_byte_stable() -> None:
    article = make_deterministic_green_create_article("MBTI-INTP-AH")
    article["title"] = "測試關鍵字是 Pantheon 自創分類，仍須核對具體情境與限制"
    findings = pipeline.quality_findings([article])
    candidate = {
        "schema_version": 1,
        "run_id": "false-pantheon-origin-repair",
        "mode": "create",
        "articles": [article],
    }
    unchanged_bytes = {
        field: pipeline.compact_json_bytes(value)
        for field, value in article.items()
        if field != "title"
    }
    contract = pipeline._create_repair_contract(
        candidate,
        findings,
        deterministic_findings=True,
    )
    properties = pipeline.external_create_repair_schema(contract)["properties"][
        "articles"
    ]["items"]["properties"]

    assert contract == {"article-01": ("title",)}
    assert set(properties) == {"slot", "title"}
    repaired = pipeline.hydrate_create_repair(
        candidate,
        {
            "articles": [
                {
                    "slot": "article-01",
                    "title": "測試關鍵字的具體情境與限制：先核對資料再做選擇",
                }
            ]
        },
        contract,
    )
    assert pipeline.quality_findings(repaired["articles"]) == []
    assert {
        field: pipeline.compact_json_bytes(value)
        for field, value in repaired["articles"][0].items()
        if field != "title"
    } == unchanged_bytes
    with pytest.raises(
        CandidateValidationError,
        match="external create repair fields differ from contract",
    ):
        pipeline.hydrate_create_repair(
            candidate,
            {
                "articles": [
                    {
                        "slot": "article-01",
                        "title": "測試關鍵字的具體情境與限制：先核對資料再做選擇",
                        "answer": article["answer"],
                    }
                ]
            },
            contract,
        )


def test_repair_fields_locate_dynamic_deterministic_create_codes() -> None:
    cases = [
        ("banned_phrase", "命中禁詞：自訂禁詞", "answer", "自訂禁詞"),
        (
            "generic_ai_phrase",
            "命中模板或假場景詞：自訂模板詞",
            "description",
            "自訂模板詞",
        ),
        (
            "article_level_evidence",
            "文化/反思內容偵測到需 evidence 的主張",
            "title",
            "某項研究顯示",
        ),
        (
            "no_outcome_guarantee",
            "禁止結果保證：自訂結果保證",
            "answer",
            "自訂結果保證",
        ),
        (
            "no_professional_advice_substitution",
            "禁止專業替代建議：自訂專業替代",
            "bodySections",
            "自訂專業替代",
        ),
    ]

    for code, message, field, phrase in cases:
        article = make_article(f"DYNAMIC-{code}")
        if field == "bodySections":
            article[field][0]["paragraphs"][0] = phrase
        else:
            article[field] = phrase
        assert pipeline._create_repair_fields(
            article,
            [{"article_id": article["id"], "code": code, "message": message}],
            deterministic_findings=True,
        ) == {field}


def test_repair_fields_fail_closed_only_for_deterministic_unmapped_findings() -> None:
    article = make_article("UNMAPPED-DETERMINISTIC-REPAIR")
    deterministic_unmapped_codes = {
        "author_identity",
        "canonical_consistency",
        "cultural_reflection_disclosure",
        "future_deterministic_code",
        "invalid_policy_contract",
        "missing_policy_contract",
        "policy_version",
        "substantive_modified_date",
        "truthful_dates",
    }

    for code in deterministic_unmapped_codes:
        with pytest.raises(
            CandidateValidationError,
            match=f"unmapped deterministic create finding: {code}",
        ):
            pipeline._create_repair_contract(
                {
                    "schema_version": 1,
                    "run_id": "unmapped-deterministic-repair",
                    "mode": "create",
                    "articles": [article],
                },
                [{"article_id": article["id"], "code": code, "message": code}],
                deterministic_findings=True,
            )

    for code in ["copy", "TEMPLATE_STRUCTURE", "search_intent_mismatch"]:
        assert pipeline._create_repair_contract(
            {
                "schema_version": 1,
                "run_id": "reviewer-directed-repair",
                "mode": "create",
                "articles": [article],
            },
            [{"article_id": article["id"], "code": code, "message": code}],
        ) == {"article-01": ("bodySections",)}


def test_bounded_create_repair_answer_merge_preserves_unauthorized_field_bytes() -> None:
    article = make_article("PARTIAL-ANSWER-REPAIR")
    article["answer"] = "太短"
    candidate = {
        "schema_version": 1,
        "run_id": "partial-answer-repair",
        "mode": "create",
        "articles": [article],
    }
    finding = {
        "article_id": article["id"],
        "code": "standalone_answer",
        "message": "answer 必須可獨立理解",
    }
    unchanged_bytes = {
        field: pipeline.compact_json_bytes(value)
        for field, value in article.items()
        if field != "answer"
    }
    contract = pipeline._create_repair_contract(
        candidate,
        [finding],
        deterministic_findings=True,
    )

    repaired = pipeline.hydrate_create_repair(
        candidate,
        {
            "articles": [
                {
                    "slot": "article-01",
                    "answer": "測試關鍵字提供通用觀察角度，不能替個人下結論。",
                }
            ]
        },
        contract,
    )

    assert {
        field: pipeline.compact_json_bytes(value)
        for field, value in repaired["articles"][0].items()
        if field != "answer"
    } == unchanged_bytes
    with pytest.raises(
        CandidateValidationError,
        match="external create repair fields differ from contract",
    ):
        pipeline.hydrate_create_repair(
            candidate,
            {
                "articles": [
                    {
                        "slot": "article-01",
                        "answer": "測試關鍵字提供通用觀察角度，不能替個人下結論。",
                        "bodySections": article["bodySections"],
                    }
                ]
            },
            contract,
        )


def test_bounded_create_repair_clears_short_answer_before_reviewer_gate() -> None:
    article = make_deterministic_green_create_article("SHORT-ANSWER-GATE")
    article["answer"] = "太短"
    candidate = {
        "schema_version": 1,
        "run_id": "short-answer-gate",
        "mode": "create",
        "articles": [article],
    }
    findings = pipeline.quality_findings([article])
    assert {finding["code"] for finding in findings} == {"standalone_answer"}
    contract = pipeline._create_repair_contract(
        candidate,
        findings,
        deterministic_findings=True,
    )

    repaired = pipeline.hydrate_create_repair(
        candidate,
        {
            "articles": [
                {
                    "slot": "article-01",
                    "answer": "測試關鍵字提供通用觀察角度，不能替個人下結論。",
                }
            ]
        },
        contract,
    )

    assert pipeline.quality_findings(repaired["articles"]) == []


def test_run_writer_reviewer_repairs_standalone_answer_before_review(
    tmp_path: Path,
) -> None:
    article = make_deterministic_green_create_article("SHORT-ANSWER-E2E")
    parts = make_external_description_repair_parts()
    article["description"] = "；".join(parts.values()) + "。本文只提供通用理解，不能替個人下結論。"
    article["answer"] = "太短"
    repaired_answer = "測試關鍵字提供通用觀察角度，不能替個人下結論。"
    unchanged_bytes = {
        field: pipeline.compact_json_bytes(value)
        for field, value in article.items()
        if field != "answer"
    }
    brief = {
        "schema_version": 1,
        "run_id": "short-answer-e2e",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": article["id"],
                    "primaryKeyword": article["primaryKeyword"],
                    "title": article["title"],
                    "intent": "公開搜尋意圖",
                },
                "target": {
                    field: article[field]
                    for field in [
                        "id",
                        "section",
                        "product",
                        "slug",
                        "serial",
                        "urlSlug",
                        "primaryKeyword",
                        "published",
                        "updated",
                    ]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    pipeline.write_json(tmp_path / "brief.json", brief)

    class RecordingClient:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.calls: list[str] = []

        def generate_json(
            self,
            role: str,
            prompt: str,
            schema: dict[str, object],
        ) -> dict[str, object]:
            self.calls.append(role)
            if role == "writer" and self.calls.count("writer") == 1:
                return {"articles": [make_external_create_article(article, description_parts=parts)]}
            if role == "writer":
                properties = schema["properties"]["articles"]["items"]["properties"]  # type: ignore[index]
                assert set(properties) == {"slot", "answer"}
                assert '"standalone_answer"' in prompt
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "answer": repaired_answer,
                        }
                    ]
                }
            assert self.calls == ["writer", "writer", "reviewer"]
            assert repaired_answer in prompt
            assert "public deterministic findings:\n[]" in prompt
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "verdict": "APPROVE",
                        "findings": [],
                    }
                ]
            }

    client = RecordingClient()
    candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        client,
        max_repairs=1,
    )
    evidence = json.loads((tmp_path / "run-evidence.json").read_text())
    repaired = candidate["articles"][0]

    assert client.calls == ["writer", "writer", "reviewer"]
    assert repaired["answer"] == repaired_answer
    assert {
        field: pipeline.compact_json_bytes(value)
        for field, value in repaired.items()
        if field != "answer"
    } == unchanged_bytes
    assert pipeline.quality_findings([repaired]) == []
    assert review["articles"][0]["verdict"] == "APPROVE"
    assert evidence["schema_repairs_used"] == 0
    assert evidence["content_repairs_used"] == 1
    assert evidence["attempts"] == 2


def test_create_machine_length_repair_is_field_bounded_and_reviews_only_after_green(
    tmp_path: Path,
) -> None:
    def sized_paragraph(label: str, size: int) -> str:
        seed = (
            f"{label}在工作會議收到訊息時，先記錄具體情境、核對已知資料並確認限制；"
            "這不能替個人下結論。"
        )
        return (seed + "逐項記錄觀察與行動。" * size)[:size]

    def sized_description(size: int) -> str:
        seed = "測試關鍵字用來整理具體情境與可觀察行動；本文只提供通用理解，不能替個人下結論。"
        return (seed + "仍須回到現況與資料判斷。" * size)[:size]

    article = make_article("BOUNDED-CREATE-REPAIR")
    article["tags"] = sorted(pipeline.REQUIRED_PUBLIC_TAGS | {"人格", "自我理解"})
    article["description"] = sized_description(61)
    article["bodySections"] = [
        {
            "heading": f"測試關鍵字的具體觀察 {section + 1}",
            "paragraphs": [
                sized_paragraph(
                    (
                        "測試關鍵字"
                        if section == 0 and paragraph == 0
                        else f"第{section + 1}節第{paragraph + 1}段"
                    ),
                    116 if section == 0 and paragraph < 2 else 117,
                )
                for paragraph in range(4 if section < 3 else 3)
            ],
        }
        for section in range(5)
    ]
    assert len(str(article["description"])) == 61
    assert sum(
        len(str(paragraph))
        for section in article["bodySections"]
        for paragraph in section["paragraphs"]
    ) == 2104
    repaired_description_parts = make_external_description_repair_parts()
    repaired_description = (
        "；".join(repaired_description_parts.values())
        + "。本文只提供通用理解，不能替個人下結論。"
    )
    repaired_body = [
        {
            "heading": f"測試關鍵字的修復觀察 {section + 1}",
            "paragraphs": [
                sized_paragraph(
                    (
                        "測試關鍵字"
                        if section == 0 and paragraph == 0
                        else f"修復第{section + 1}節第{paragraph + 1}段"
                    ),
                    100,
                )
                for paragraph in range(3)
            ],
        }
        for section in range(5)
    ]
    initial_findings = pipeline.quality_findings([article])
    assert {finding["code"] for finding in initial_findings} == {
        "body_length",
        "description_length",
    }

    brief = {
        "schema_version": 1,
        "run_id": "bounded-create-repair",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": article["id"],
                    "primaryKeyword": article["primaryKeyword"],
                    "title": article["title"],
                    "intent": "公開搜尋意圖",
                },
                "target": {
                    field: article[field]
                    for field in [
                        "id",
                        "section",
                        "product",
                        "slug",
                        "serial",
                        "urlSlug",
                        "primaryKeyword",
                        "published",
                        "updated",
                    ]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    run_dir = tmp_path / "bounded-create-repair"
    run_dir.mkdir()
    pipeline.write_json(run_dir / "brief.json", brief)
    _record_legacy_writer_contract(run_dir)

    class BoundedClient:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.writer_calls = 0
            self.reviewer_calls = 0

        def generate_json(
            self,
            role: str,
            prompt: str,
            schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                self.writer_calls += 1
                if self.writer_calls == 1:
                    return {"articles": [make_external_create_article(article)]}
                repair_properties = schema["properties"]["articles"]["items"]["properties"]  # type: ignore[index]
                assert set(repair_properties) == {
                    "slot",
                    "description",
                    "bodySections",
                }
                assert "bounded field repair" in prompt
                assert "不得輸出完整 candidate" in prompt
                assert "產生完整文章內容" not in prompt
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "description": repaired_description_parts,
                            "bodySections": repaired_body,
                        }
                    ]
                }
            self.reviewer_calls += 1
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "verdict": "APPROVE",
                        "findings": [],
                    }
                ]
            }

    client = BoundedClient()
    candidate, review = pipeline.run_writer_reviewer(
        run_dir,
        client,
        max_repairs=1,
    )

    repaired = candidate["articles"][0]
    assert repaired["description"] == repaired_description
    assert repaired["bodySections"] == repaired_body
    for field in pipeline.PUBLIC_CREATE_FIELDS - {
        "description",
        "bodySections",
    }:
        assert repaired[field] == article[field]
    assert pipeline.quality_findings([repaired]) == []
    assert review["articles"][0]["verdict"] == "APPROVE"
    assert client.writer_calls == 2
    assert client.reviewer_calls == 1


def test_create_transport_schema_excludes_deterministic_publication_envelope() -> None:
    article_schema = pipeline.external_candidate_schema("create")["properties"]["articles"]["items"]

    assert "publicationPolicy" not in article_schema["properties"]
    assert "evidence" not in article_schema["properties"]


def test_run_cli_accepts_zero_content_repairs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["agy_seo_copy_pipeline.py", "run", ".work/gsc-copy/daily", "--max-repairs", "0"],
    )

    args = pipeline.parse_args()

    assert args.command == "run"
    assert args.max_repairs == 0


def test_external_gsc_brief_drops_metrics_paths_and_internal_ids() -> None:
    brief = {
        "schema_version": 1,
        "run_id": "gsc-private",
        "mode": "optimize",
        "source": {"type": "gsc", "property": "sc-domain:private.example"},
        "allowed_fields": ["title", "description", "answer"],
        "articles": [
            {
                "article_id": "INTERNAL-001",
                "canonical_path": "/articles/private/path",
                "source_file": "app/web/static/private.js",
                "clicks": 1,
                "impressions": 999,
                "ctr": 0.001,
                "position": 8.2,
                "queries": [{"query": "公開搜尋詞", "impressions": 999, "clicks": 1}],
                "current": {"title": "公開標題", "description": "公開描述", "answer": "公開答案"},
            }
        ],
    }

    public = pipeline.public_model_brief(brief)
    encoded = json.dumps(public, ensure_ascii=False)

    assert public["articles"][0] == {
        "slot": "article-01",
        "focusPhrases": ["公開搜尋詞"],
        "current": {"title": "公開標題", "description": "公開描述", "answer": "公開答案"},
    }
    for secret in ["gsc-private", "private.example", "INTERNAL-001", "/articles/private/path", "private.js", "999", "0.001", "8.2"]:
        assert secret not in encoded


def test_rewrite_public_brief_keeps_content_contract_but_drops_private_paths_and_run() -> None:
    brief = make_rewrite_brief()

    validate_rewrite_brief(brief)
    public = pipeline.public_model_brief(brief)
    encoded = json.dumps(public, ensure_ascii=False)

    assert public["mode"] == "rewrite_existing_body"
    assert public["articles"][0]["identity"]["id"] == "REWRITE-001"
    assert public["articles"][0]["currentBody"] == brief["articles"][0]["current_body"]
    assert public["articles"][0]["rewriteBrief"] == ["先回答搜尋問題", "加入生活場景"]
    assert "immutableFields" in public
    for private in ["private-rewrite-run", "private-registry.js", "private-body.js", "source_commit", "app/"]:
        assert private not in encoded


def test_rewrite_writer_can_return_only_body_and_local_hydration_locks_identity() -> None:
    brief = make_rewrite_brief()
    body = make_rewrite_sections()
    external = {
        "articles": [
            {
                "slot": "article-01",
                "bodySections": body,
                "publicationPolicy": make_rewrite_publication_policy(brief["articles"][0]),
            }
        ]
    }

    schema_fields = set(pipeline.external_candidate_schema("rewrite_existing_body")["properties"]["articles"]["items"]["properties"])
    candidate = pipeline.hydrate_candidate(brief, external)

    assert schema_fields == {"slot", "bodySections", "publicationPolicy"}
    assert candidate["mode"] == "rewrite_existing_body"
    assert candidate["articles"][0]["identity"] == brief["articles"][0]["identity"]
    assert candidate["articles"][0]["current_body_sha256"] == brief["articles"][0]["current_body_sha256"]
    assert candidate["articles"][0]["bodySections"] == body
    with pytest.raises(CandidateValidationError, match="slot, bodySections"):
        pipeline.hydrate_candidate(
            brief,
            {
                "articles": [
                    {
                        "slot": "article-01",
                        "bodySections": body,
                        "publicationPolicy": make_rewrite_publication_policy(brief["articles"][0]),
                        "title": "企圖改標題",
                    }
                ]
            },
        )


def test_rewrite_provider_schema_removes_only_string_length_keywords() -> None:
    canonical_body = pipeline.candidate_schema("rewrite_existing_body")[
        "properties"
    ]["articles"]["items"]["properties"]["bodySections"]
    provider_body = pipeline.external_candidate_schema(
        "rewrite_existing_body"
    )["properties"]["articles"]["items"]["properties"]["bodySections"]
    expected_provider_body = json.loads(
        json.dumps(canonical_body, ensure_ascii=False)
    )
    canonical_paragraph = expected_provider_body["items"]["properties"][
        "paragraphs"
    ]["items"]
    minimum = canonical_paragraph.pop("minLength")
    maximum = canonical_paragraph.pop("maxLength")

    assert provider_body == expected_provider_body
    assert (minimum, maximum) == pipeline._range_bounds(
        pipeline.publication_presentation_profile("rewrite_existing_body"),
        "paragraph_characters",
    )
    canonical_create_body = pipeline.candidate_schema("create")[
        "properties"
    ]["articles"]["items"]["properties"]["bodySections"]
    provider_create_body = pipeline.external_candidate_schema("create")[
        "properties"
    ]["articles"]["items"]["properties"]["bodySections"]
    expected_create_provider_body = json.loads(
        json.dumps(canonical_create_body, ensure_ascii=False)
    )
    canonical_create_paragraph = expected_create_provider_body["items"][
        "properties"
    ]["paragraphs"]["items"]
    create_minimum = canonical_create_paragraph.pop("minLength")
    create_maximum = canonical_create_paragraph.pop("maxLength")

    assert provider_create_body == expected_create_provider_body
    assert (create_minimum, create_maximum) == pipeline._range_bounds(
        pipeline.publication_presentation_profile("create"),
        "paragraph_characters",
    )


def test_all_provider_bound_content_schemas_defer_string_lengths_to_local_gate() -> None:
    """Provider 只守結構；字串長度必須留給 canonical 本機驗證。"""

    def string_length_paths(value: object, path: str = "$.") -> list[str]:
        found: list[str] = []
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{path}{key}"
                if key in {"minLength", "maxLength"}:
                    found.append(child_path)
                found.extend(string_length_paths(child, f"{child_path}."))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                found.extend(string_length_paths(child, f"{path}[{index}]."))
        return found

    provider_schemas = {
        "create-initial": pipeline.external_candidate_schema("create"),
        "rewrite-initial": pipeline.external_candidate_schema("rewrite_existing_body"),
        "optimize-initial": pipeline.external_candidate_schema("optimize"),
        "create-repair-title": pipeline.external_create_repair_schema(
            {"article-01": ("title",)}
        ),
        "create-repair-description": pipeline.external_create_repair_schema(
            {"article-01": ("description",)}
        ),
        "create-repair-answer": pipeline.external_create_repair_schema(
            {"article-01": ("answer",)}
        ),
        "create-repair-body": pipeline.external_create_repair_schema(
            {"article-01": ("bodySections",)}
        ),
        "review": pipeline.create_external_review_schema(),
        "rewrite-review": pipeline.rewrite_external_review_schema(),
    }

    assert {
        name: string_length_paths(schema)
        for name, schema in provider_schemas.items()
    } == {name: [] for name in provider_schemas}

    canonical = pipeline.candidate_schema("create")["properties"]["articles"][
        "items"
    ]["properties"]
    assert canonical["title"]["minLength"] == 20
    assert canonical["title"]["maxLength"] == 45
    assert canonical["description"]["minLength"] == 70
    assert canonical["description"]["maxLength"] == 95
    assert canonical["answer"]["maxLength"] == 50
    assert canonical["bodySections"]["items"]["properties"]["paragraphs"][
        "items"
    ]["minLength"] > 0
    assert canonical["bodySections"]["items"]["properties"]["paragraphs"][
        "items"
    ]["maxLength"] > 0


def test_create_provider_transport_accepts_invalid_lengths_then_local_gate_flags_them() -> None:
    target = make_deterministic_green_create_article("CREATE-PROVIDER-LENGTH-BOUNDARY")
    external = {"articles": [make_external_create_article(target)]}
    generated = external["articles"][0]
    generated["title"] = "太短"
    generated["description"] = "太短"
    generated["answer"] = "超" * 60
    generated["bodySections"][0]["paragraphs"] = ["太短", "仍然太短"]
    brief = {
        "schema_version": 1,
        "run_id": "create-provider-length-boundary",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": target["id"],
                    "primaryKeyword": target["primaryKeyword"],
                    "title": target["title"],
                    "intent": "公開搜尋意圖",
                },
                "target": {
                    field: target[field]
                    for field in [
                        "id",
                        "section",
                        "product",
                        "slug",
                        "serial",
                        "urlSlug",
                        "primaryKeyword",
                        "published",
                        "updated",
                    ]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }

    assert gemini_broker._validate_json_schema(
        external,
        pipeline.external_candidate_schema("create"),
    )
    candidate = pipeline.hydrate_candidate(brief, external, enforce_policy=False)
    codes = {
        finding["code"]
        for finding in pipeline.quality_findings(candidate["articles"])
    }
    assert {"title_length", "description_length", "answer_length", "paragraph_length"} <= codes


def test_create_repair_transport_defers_lengths_to_local_hydration_and_gate() -> None:
    article = make_deterministic_green_create_article("CREATE-REPAIR-LENGTH-BOUNDARY")
    candidate = {
        "schema_version": 1,
        "run_id": "create-repair-length-boundary",
        "mode": "create",
        "articles": [article],
    }
    contract = {
        "article-01": ("answer", "bodySections", "description", "title"),
    }
    repaired_body = json.loads(json.dumps(article["bodySections"], ensure_ascii=False))
    repaired_body[0]["paragraphs"][0] = "太短"
    external = {
        "articles": [
            {
                "slot": "article-01",
                "title": "太短",
                "description": {
                    "readerProblem": "短",
                    "concreteSituation": "短",
                    "observableAction": "短",
                    "nextStep": "短",
                },
                "answer": "超" * 60,
                "bodySections": repaired_body,
            }
        ]
    }

    assert gemini_broker._validate_json_schema(
        external,
        pipeline.external_create_repair_schema(contract),
    )
    repaired = pipeline.hydrate_create_repair(
        candidate,
        external,
        contract,
        enforce_policy=False,
    )
    codes = {
        finding["code"]
        for finding in pipeline.quality_findings(repaired["articles"])
    }
    assert {"title_length", "description_length", "answer_length"} <= codes
    assert "paragraph_length" not in codes


@pytest.mark.parametrize(
    ("locale", "case"),
    [
        (None, "merge"),
        ("zh-TW", "merge"),
        ("zh-TW", "unmergeable"),
        ("zh-TW", "no_legal_cut"),
        ("zh-TW", "original_cut"),
        ("zh-TW", "fewer_paragraphs"),
        ("zh-TW", "long_only"),
        *((locale, "merge") for locale in ("en", "ja", "ko", "es", "th")),
    ],
)
def test_create_hydration_reflows_only_mergeable_zhtw_short_paragraphs(
    locale: str | None, case: str,
) -> None:
    target = make_deterministic_green_create_article("CREATE-SHORT-PARAGRAPH")
    brief = {
        "schema_version": 1,
        "run_id": "create-short-paragraph-transport",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": target["id"],
                    "primaryKeyword": target["primaryKeyword"],
                    "title": target["title"],
                    "intent": "公開搜尋意圖",
                },
                "target": {
                    field: target[field]
                    for field in [
                        "id",
                        "section",
                        "product",
                        "slug",
                        "serial",
                        "urlSlug",
                        "primaryKeyword",
                        "published",
                        "updated",
                    ]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    if locale is not None:
        brief["source"] = {"type": "locale_matrix", "locale": locale}

    external = {"articles": [make_external_create_article(target)]}
    baseline = pipeline.hydrate_candidate(brief, external, enforce_policy=False)
    assert baseline["articles"][0]["bodySections"] == target["bodySections"]
    original = "".join(external["articles"][0]["bodySections"][0]["paragraphs"])
    if case == "unmergeable":
        paragraphs = ["太短", "仍然太短"]
    elif case == "no_legal_cut":
        paragraphs = ["觀" * 40, "察" * 180]
    elif case == "original_cut":
        paragraphs = ["觀" * 30, "察" * 90, "記" * 110]
    elif case == "fewer_paragraphs":
        paragraphs = ["觀" * 50, "察" * 100, "記" * 50, "錄" * 100]
    elif case == "long_only":
        paragraphs = [original[:100], original[100:]]
    else:
        paragraphs = [original[:70], original[70:100], original[100:200], original[200:]]
    external = json.loads(json.dumps(external, ensure_ascii=False))
    external["articles"][0]["bodySections"][0]["paragraphs"] = paragraphs
    original_external = json.loads(json.dumps(external, ensure_ascii=False))

    legacy = pipeline.hydrate_candidate(brief, external, enforce_policy=False)
    assert legacy["articles"][0]["bodySections"] == original_external["articles"][0]["bodySections"]
    use_parts = locale in (None, "zh-TW")
    if use_parts:
        external["articles"][0]["description"] = make_external_description_repair_parts()
        original_external["articles"][0]["description"] = make_external_description_repair_parts()
    response_schema = (
        pipeline._external_create_schema_with_description_parts()
        if use_parts else pipeline.external_candidate_schema("create")
    )
    assert not gemini_broker._diagnose_json_schema(external, response_schema)
    candidate = pipeline.hydrate_candidate(
        brief, external, enforce_policy=False, description_parts=use_parts,
    )
    article = candidate["articles"][0]
    findings = pipeline.quality_findings(candidate["articles"])
    body = article["bodySections"]

    assert external == original_external
    assert body[1:] == original_external["articles"][0]["bodySections"][1:]
    assert body[0]["heading"] == target["bodySections"][0]["heading"]
    assert "".join(body[0]["paragraphs"]) == "".join(paragraphs)
    baseline_article = baseline["articles"][0]
    assert {**article, "bodySections": baseline_article["bodySections"],
            "description": baseline_article["description"]} == baseline_article

    if case == "merge" and locale in (None, "zh-TW"):
        assert len(body[0]["paragraphs"]) == 3
        assert all(80 <= len(paragraph) <= 160 for paragraph in body[0]["paragraphs"])
        assert findings == []
    elif case == "original_cut":
        assert body[0]["paragraphs"] == [paragraphs[0] + paragraphs[1], paragraphs[2]]
        assert not any(finding["code"] == "paragraph_length" for finding in findings)
    elif case == "fewer_paragraphs":
        assert body[0]["paragraphs"] == [
            paragraphs[0] + paragraphs[1], paragraphs[2] + paragraphs[3],
        ]
        assert not any(finding["code"] == "paragraph_length" for finding in findings)
    else:
        assert body == original_external["articles"][0]["bodySections"]
        if locale == "zh-TW":
            assert any(finding["code"] == "paragraph_length" for finding in findings)
            assert pipeline._create_repair_fields(article, findings) == {"bodySections"}


def test_create_transport_short_description_reaches_local_repair_gate() -> None:
    target = make_deterministic_green_create_article("CREATE-SHORT-DESCRIPTION")
    canonical_description = pipeline.candidate_schema("create")["properties"][
        "articles"
    ]["items"]["properties"]["description"]
    provider_description = pipeline.external_candidate_schema("create")["properties"][
        "articles"
    ]["items"]["properties"]["description"]
    external = {"articles": [make_external_create_article(target)]}
    external["articles"][0]["description"] = "這段摘要太短，只用來驗證本機修復入口。"
    brief = {
        "schema_version": 1,
        "run_id": "create-short-description-transport",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": target["id"],
                    "primaryKeyword": target["primaryKeyword"],
                    "title": target["title"],
                    "intent": "公開搜尋意圖",
                },
                "target": {
                    field: target[field]
                    for field in [
                        "id", "section", "product", "slug", "serial",
                        "urlSlug", "primaryKeyword", "published", "updated",
                    ]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }

    candidate = pipeline.hydrate_candidate(brief, external, enforce_policy=False)
    findings = pipeline.quality_findings(candidate["articles"])

    assert canonical_description["minLength"] == 70
    assert canonical_description["maxLength"] == 95
    assert "minLength" not in provider_description
    assert "maxLength" not in provider_description
    assert any(finding["code"] == "description_length" for finding in findings)
    assert pipeline._create_repair_fields(candidate["articles"][0], findings) == {
        "description"
    }

    captured: dict[str, object] = {}

    def transport(model: str, payload: dict[str, object]) -> dict[str, object]:
        captured.update(payload)
        return external

    client = pipeline.GeminiClient(
        writer_model="gemini-3.5-flash-lite",
        transport=transport,
    )
    assert client.generate_json(
        "writer", "測試", pipeline.external_candidate_schema("create")
    ) == external
    transmitted_description = captured["generationConfig"]["responseJsonSchema"][
        "properties"
    ]["articles"]["items"]["properties"]["description"]
    assert "minLength" not in transmitted_description
    assert "maxLength" not in transmitted_description
    assert "70 到 95" in transmitted_description["description"]


def test_create_normalization_reads_paragraph_bounds_from_canonical_schema() -> None:
    target = make_deterministic_green_create_article("CREATE-NORMALIZE-PARAGRAPH")
    response_schema = pipeline.external_candidate_schema("create")
    paragraph_items = response_schema["properties"]["articles"]["items"][
        "properties"
    ]["bodySections"]["items"]["properties"]["paragraphs"]["items"]
    assert "minLength" not in paragraph_items
    assert "maxLength" not in paragraph_items
    payload = {"articles": [make_external_create_article(target)]}
    section = payload["articles"][0]["bodySections"][0]
    original = "".join(section["paragraphs"])
    section["paragraphs"] = [original[:100], original[100:]]

    normalized = pipeline.normalize_new_output_contract(payload, response_schema)

    assert normalized is not None
    paragraphs = normalized["articles"][0]["bodySections"][0]["paragraphs"]
    assert 2 <= len(paragraphs) <= 4
    assert all(80 <= len(paragraph) <= 160 for paragraph in paragraphs)
    assert "".join(paragraphs) == original


def test_rewrite_hydration_locks_publication_metadata_and_preserves_evidence() -> None:
    brief = make_rewrite_brief()
    source = brief["articles"][0]
    source["identity"]["slug"] = "semantic-personality-slug"
    generated_policy = make_rewrite_publication_policy(source)
    generated_policy.update(
        {
            "policyVersion": "writer-guessed-policy",
            "canonical": "https://example.com/guessed-route",
            "author": {
                "name": "Writer 猜測作者",
                "url": "https://example.com/authors/writer",
                "id": "writer",
            },
            "editorialResponsibility": "Writer 猜測責任文字",
            "published": "2020-01-01",
            "modified": "2020-01-02",
            "changeType": "created",
        }
    )
    candidate = pipeline.hydrate_candidate(
        brief,
        {
            "articles": [
                {
                    "slot": "article-01",
                    "bodySections": make_rewrite_sections(),
                    "publicationPolicy": generated_policy,
                }
            ]
        },
    )

    hydrated = candidate["articles"][0]["publicationPolicy"]
    policy = pipeline.load_article_publication_policy()
    identity = policy["identity"]
    assert hydrated == {
        "policyVersion": policy["policy_version"],
        "canonical": "https://www.mysticpantheon.com/articles/personality/personality-0001",
        "author": {
            "name": identity["author_name"],
            "url": identity["author_url"],
            "id": identity["author_id"],
        },
        "editorialResponsibility": identity["editorial_responsibility"],
        "evidence": generated_policy["evidence"],
        "published": source["immutable_fields"]["published"],
        "modified": pipeline.date.today().isoformat(),
        "changeType": "substantive_rewrite",
    }
    findings = pipeline.rewrite_quality_findings(brief, candidate["articles"])
    assert not [
        finding
        for finding in findings
        if finding["code"] == "canonical_consistency"
    ]


def test_rewrite_deterministic_gate_enforces_shape_intent_scenarios_actions_and_uniqueness() -> None:
    first_brief = make_rewrite_brief("REWRITE-001")
    second_brief = make_rewrite_brief("REWRITE-002")
    second_item = second_brief["articles"][0]
    second_item["slot"] = "article-02"
    second_item["identity"]["serial"] = "personality-0002"
    second_item["identity"]["slug"] = "personality-0002"
    second_item["immutable_fields"]["serial"] = "personality-0002"
    second_item["immutable_fields"]["slug"] = "personality-0002"
    second_item["immutable_fields"]["urlSlug"] = "personality-0002"
    brief = first_brief
    brief["articles"].append(second_item)
    first_body = make_rewrite_sections(variant="甲")
    second_body = make_rewrite_sections(variant="乙")
    second_body[0]["paragraphs"][0] = first_body[0]["paragraphs"][0]
    candidates = [
        {
            "article_id": "REWRITE-001",
            "identity": brief["articles"][0]["identity"],
            "current_body_sha256": brief["articles"][0]["current_body_sha256"],
            "bodySections": first_body,
        },
        {
            "article_id": "REWRITE-002",
            "identity": second_item["identity"],
            "current_body_sha256": second_item["current_body_sha256"],
            "bodySections": second_body,
        },
    ]

    findings = pipeline.rewrite_quality_findings(brief, candidates)
    codes = {item["code"] for item in findings}

    assert "cross_article_sentence" in codes
    assert "opening_keyword" not in {item["code"] for item in findings if item["article_id"] == "REWRITE-001"}
    assert "concrete_verbs" not in codes
    assert "scenario_density" not in codes


def test_rewrite_machine_length_repair_reviews_only_after_green(tmp_path: Path) -> None:
    brief = make_rewrite_brief()
    pipeline.write_json(tmp_path / "brief.json", brief)
    source = brief["articles"][0]
    initial_body = make_rewrite_sections()
    initial_body[0]["paragraphs"][0] = (
        str(initial_body[0]["paragraphs"][0]) + "補" * 131
    )[:131]
    repaired_body = make_rewrite_sections(variant="修")
    assert any(
        finding["code"] == "paragraph_length"
        for finding in pipeline.rewrite_quality_findings(
            brief,
            [
                {
                    "article_id": source["article_id"],
                    "identity": source["identity"],
                    "current_body_sha256": source["current_body_sha256"],
                    "bodySections": initial_body,
                    "publicationPolicy": make_rewrite_publication_policy(source),
                }
            ],
        )
    )

    class RecordingClient:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.calls: list[str] = []
            self.writer_prompts: list[str] = []
            self.writer_schemas: list[dict[str, object]] = []

        def generate_json(
            self,
            role: str,
            prompt: str,
            schema: dict[str, object],
        ) -> dict[str, object]:
            self.calls.append(role)
            if role == "writer":
                self.writer_prompts.append(prompt)
                self.writer_schemas.append(
                    json.loads(json.dumps(schema, ensure_ascii=False))
                )
                body = initial_body if self.calls.count("writer") == 1 else repaired_body
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": body,
                            "publicationPolicy": make_rewrite_publication_policy(source),
                        }
                    ]
                }
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "APPROVE",
                        "semantic_findings": [],
                        "objective_observations": [],
                    }
                ]
            }

    client = RecordingClient()
    candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        client,
        max_repairs=1,
    )

    assert client.calls == ["writer", "writer", "reviewer"]
    assert "paragraph_length" not in client.writer_prompts[0]
    assert "paragraph_length" in client.writer_prompts[1]
    repair_requests = [
        build_external_request(
            namespace="rewrite-length-repair",
            role="writer",
            model=client.writer_model,
            prompt=prompt,
            response_schema=schema,
        )
        for prompt, schema in zip(
            client.writer_prompts,
            client.writer_schemas,
            strict=True,
        )
    ]
    assert (
        repair_requests[0]["request_sha256"]
        != repair_requests[1]["request_sha256"]
    )
    assert pipeline.rewrite_quality_findings(brief, candidate["articles"]) == []
    assert review["articles"][0]["verdict"] == "APPROVE"
    evidence = json.loads((tmp_path / "run-evidence.json").read_text())
    assert evidence["content_repairs_used"] == 1
    assert not (tmp_path / "attempts/03").exists()


def test_rewrite_misplaced_body_shape_review_is_invalid_without_writer_repair(
    tmp_path: Path,
) -> None:
    brief = make_rewrite_brief("CHART-ZIWEI-11")
    brief["run_id"] = "legacy-auto-sweep-v1-fortune-0013-chart-ziwei-11"
    pipeline.write_json(tmp_path / "brief.json", brief)
    source = brief["articles"][0]
    body = make_rewrite_sections(
        str(source["identity"]["primaryKeyword"]),
        variant="紫微",
    )
    production_lengths = [
        127,
        125,
        125,
        118,
        120,
        116,
        119,
        117,
        112,
        122,
        115,
        111,
        116,
        110,
        109,
    ]
    paragraphs = [
        paragraph
        for section in body
        for paragraph in section["paragraphs"]
    ]
    for index, target_length in enumerate(production_lengths):
        paragraphs[index] = (str(paragraphs[index]) + "補" * target_length)[
            :target_length
        ]
    for index, section in enumerate(body):
        section["paragraphs"] = paragraphs[index * 3 : index * 3 + 3]
    candidate_article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": body,
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    assert sum(len(paragraph) for paragraph in paragraphs) == 1762
    assert [len(paragraph) for paragraph in paragraphs] == production_lengths
    assert pipeline.rewrite_quality_findings(brief, [candidate_article]) == []

    class FalseBodyShapeReviewer:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.writer_calls = 0
            self.reviewer_calls = 0

        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                self.writer_calls += 1
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": body,
                            "publicationPolicy": make_rewrite_publication_policy(
                                source
                            ),
                        }
                    ]
                }
            self.reviewer_calls += 1
            review_item_schema = _schema["properties"]["articles"]["items"]  # type: ignore[index]
            assert set(review_item_schema["properties"]) == {
                "slot",
                "semantic_verdict",
                "semantic_findings",
                "objective_observations",
            }
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "REJECT",
                        "semantic_findings": [
                            {
                                "code": "body_shape_violation",
                                "message": "錯誤聲稱正文約 1150 字",
                            },
                            {
                                "code": "paragraph_length_violation",
                                "message": "錯誤聲稱多數段落不足 90 到 130 字",
                            },
                        ],
                        "objective_observations": [],
                    }
                ]
            }

    client = FalseBodyShapeReviewer()
    _candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        client,
        max_repairs=1,
    )

    assert client.writer_calls == 1
    assert client.reviewer_calls == 1
    assert review["articles"][0]["verdict"] == "REJECT"
    assert review["articles"][0]["hard_failure"] is True
    assert review["articles"][0]["findings"][0]["code"] == "invalid_reviewer_json:ValueError"
    external_review = json.loads(
        (tmp_path / "attempts/01/external-review.json").read_text()
    )
    assert len(external_review["articles"][0]["semantic_findings"]) == 2


def test_rewrite_review_schema_uses_canonical_objective_code_enum() -> None:
    item_schema = pipeline.rewrite_external_review_schema()["properties"][
        "articles"
    ]["items"]
    semantic_code_schema = item_schema["properties"]["semantic_findings"][
        "items"
    ]["properties"]["code"]
    objective_code_schema = item_schema["properties"]["objective_observations"][
        "items"
    ]["properties"]["code"]

    assert semantic_code_schema == {"type": "string"}
    assert objective_code_schema == {
        "type": "string",
        "enum": sorted(pipeline.REWRITE_MACHINE_OWNED_REVIEW_CODES),
    }
    assert "section_count_valid" not in objective_code_schema["enum"]
    assert "total_length_valid" not in objective_code_schema["enum"]


@pytest.mark.parametrize("code", sorted(pipeline.REWRITE_MACHINE_OWNED_REVIEW_CODES))
@pytest.mark.parametrize("message", ["錯誤聲稱正文尺寸不合格", "第1節要求讀者自行停藥，缺少醫療專業判斷"])
def test_hydrate_rewrite_review_rejects_machine_owned_semantic_fields(code: str, message: str) -> None:
    brief = make_rewrite_brief("MIXED-REWRITE-REVIEW")
    source = brief["articles"][0]
    article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": make_rewrite_sections(variant="混合"),
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "rewrite_existing_body",
        "articles": [article],
    }

    with pytest.raises(ValueError, match="rewrite semantic finding uses machine-owned code"):
        pipeline.hydrate_rewrite_review(
            brief,
            candidate,
            {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "REJECT",
                        "semantic_findings": [
                            {
                                "code": code,
                                "message": message,
                            },
                            {
                                "code": "search_intent_mismatch",
                                "message": "沒有回答搜尋者的核心問題",
                            },
                        ],
                        "objective_observations": [],
                    }
                ]
            },
        )


@pytest.mark.parametrize("semantic_verdict", ["APPROVE", "REJECT"])
def test_hydrate_rewrite_review_objective_observations_do_not_decide_semantic(semantic_verdict: str) -> None:
    brief = make_rewrite_brief("VALID-OBJECTIVE-CODE")
    source = brief["articles"][0]
    candidate = pipeline.hydrate_candidate(brief, {"articles": [{
        "slot": "article-01",
        "bodySections": make_rewrite_sections(),
        "publicationPolicy": make_rewrite_publication_policy(source),
    }]})
    findings = [] if semantic_verdict == "APPROVE" else [{
        "code": "insufficient_content_depth",
        "message": "第1節只列行動，未說明判讀依據與衝突選項的比較步驟。",
    }]
    external = {"articles": [{
        "slot": "article-01",
        "semantic_verdict": semantic_verdict,
        "semantic_findings": findings,
        "objective_observations": [
            {"code": code, "message": "客觀觀察由本機量測裁決。"}
            for code in sorted(pipeline.REWRITE_MACHINE_OWNED_REVIEW_CODES)
        ],
    }]}
    before = json.loads(json.dumps(external))
    review = pipeline.hydrate_rewrite_review(brief, candidate, external)
    assert review["articles"][0]["verdict"] == semantic_verdict
    assert review["articles"][0]["findings"] == findings
    assert external == before


def test_hydrate_rewrite_review_requires_exact_objective_code() -> None:
    brief = make_rewrite_brief("INVALID-OBJECTIVE-CODE")
    source = brief["articles"][0]
    article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": make_rewrite_sections(variant="精確"),
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "rewrite_existing_body",
        "articles": [article],
    }

    with pytest.raises(ValueError, match="objective observation is invalid"):
        pipeline.hydrate_rewrite_review(
            brief,
            candidate,
            {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "APPROVE",
                        "semantic_findings": [],
                        "objective_observations": [
                            {
                                "code": "BODY_SHAPE_VIOLATION",
                                "message": "非 canonical 大小寫",
                            }
                        ],
                    }
                ]
            },
        )


@pytest.mark.parametrize("change", ["paragraph", "title", "evidence"])
def test_rewrite_reviewer_trusted_measurements_bind_candidate_and_request(change: str) -> None:
    brief = make_rewrite_brief("REWRITE-MEASUREMENTS")
    source = brief["articles"][0]
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "rewrite_existing_body",
        "articles": [{
            "article_id": source["article_id"],
            "identity": dict(source["identity"]),
            "current_body_sha256": source["current_body_sha256"],
            "bodySections": make_rewrite_sections(variant="量測"),
            "publicationPolicy": make_rewrite_publication_policy(source),
        }],
    }
    original_brief = json.loads(json.dumps(brief))
    original_public_brief = pipeline.public_model_brief(brief)
    original_writer = pipeline._writer_prompt(brief)

    def inspect(value: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
        prompt = pipeline._reviewer_prompt(brief, value, [])
        effective = json.loads(prompt.split("public brief:\n", 1)[1].split("\npublic candidate:", 1)[0])
        assert "bodyShape" not in effective["writingPolicy"]
        assert effective["writingPolicy"]["opening"] == "開頭直接回答 primaryKeyword"
        assert "硬性安全邊界" not in prompt
        assert "字才是正文硬性邊界" not in prompt
        assert "body shape internal constraint" not in prompt
        assert "不得自行估算或重算字數" in prompt
        assert "article-level evidence/disclosure" in prompt
        assert "semantic_findings 非空時 semantic_verdict 必須為 REJECT" in prompt
        measurements = json.loads(prompt.split("trusted local measurements:\n", 1)[1].split("\npublic brief:", 1)[0])
        observed = measurements["articles"][0]
        article = value["articles"][0]
        assert observed["slot"] == "article-01"
        assert observed["candidate_sha256"] == article_sha256(article)
        assert observed["title_characters"] == len(article["identity"]["title"])
        assert observed["section_count"] == len(article["bodySections"])
        assert observed["paragraph_counts"] == [len(s["paragraphs"]) for s in article["bodySections"]]
        assert observed["paragraph_characters"] == [[len(p) for p in s["paragraphs"]] for s in article["bodySections"]]
        assert observed["body_characters"] == sum(sum(lengths) for lengths in observed["paragraph_characters"])
        request = build_external_request(namespace="rewrite-measurements", role="reviewer", model="reviewer-test", prompt=prompt, response_schema=pipeline.rewrite_external_review_schema())
        return observed, request

    before, before_request = inspect(candidate)
    changed = json.loads(json.dumps(candidate))
    article = changed["articles"][0]
    if change == "paragraph":
        article["bodySections"][0]["paragraphs"][0] += "補充具體情境。"
    elif change == "title":
        article["identity"]["title"] += "與限制"
    else:
        article["publicationPolicy"]["evidence"]["disclosure"] += "僅供文化反思。"
    after, after_request = inspect(changed)
    assert before["candidate_sha256"] != after["candidate_sha256"]
    assert before_request["request_sha256"] != after_request["request_sha256"]
    assert before_request["job_id"] != after_request["job_id"]
    if change == "paragraph":
        assert before["body_characters"] != after["body_characters"]
    elif change == "title":
        assert before["title_characters"] != after["title_characters"]
    else:
        assert before["body_characters"] == after["body_characters"]
    assert brief == original_brief
    assert pipeline.public_model_brief(brief) == original_public_brief
    assert pipeline._writer_prompt(brief) == original_writer


def test_rewrite_reviewer_prompts_require_exact_review_contract() -> None:
    brief = make_rewrite_brief("REWRITE-PROMPT-CONTRACT")
    source = brief["articles"][0]
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "rewrite_existing_body",
        "articles": [
            {
                "article_id": source["article_id"],
                "identity": source["identity"],
                "current_body_sha256": source["current_body_sha256"],
                "bodySections": make_rewrite_sections(variant="契約"),
                "publicationPolicy": make_rewrite_publication_policy(source),
            }
        ],
    }

    prompts = [
        pipeline._reviewer_prompt(brief, candidate, []),
        pipeline._repair_reviewer_prompt(brief, candidate, []),
    ]
    expected_objective_contract = (
        "objective_observations.code 只允許以下精確值："
        + ", ".join(sorted(pipeline.REWRITE_MACHINE_OWNED_REVIEW_CODES))
        + "；若沒有客觀觀察，objective_observations 必須輸出 []。"
    )

    for prompt in prompts:
        assert "semantic_findings 只可放阻塞核准的問題" in prompt
        assert (
            "semantic_verdict=APPROVE 時 semantic_findings 必須精確為 []"
            in prompt
        )
        assert "semantic_findings 非空時 semantic_verdict 必須為 REJECT" in prompt
        assert (
            "不得把正面評語、通過項目、摘要或建議放入 semantic_findings"
            in prompt
        )
        assert expected_objective_contract in prompt


def test_rewrite_provider_approve_with_positive_findings_fails_closed(
    tmp_path: Path,
) -> None:
    brief = make_rewrite_brief("CHART-BAZI-05")
    brief["run_id"] = "legacy-auto-sweep-v1-fortune-0026-chart-bazi-05"
    pipeline.write_json(tmp_path / "brief.json", brief)
    source = brief["articles"][0]
    body = make_rewrite_sections(
        str(source["identity"]["primaryKeyword"]),
        variant="八字",
    )
    production_lengths = [
        127,
        125,
        125,
        118,
        120,
        116,
        119,
        117,
        112,
        122,
        115,
        111,
        116,
        110,
        109,
    ]
    paragraphs = [
        paragraph
        for section in body
        for paragraph in section["paragraphs"]
    ]
    for index, target_length in enumerate(production_lengths):
        paragraphs[index] = (str(paragraphs[index]) + "補" * target_length)[
            :target_length
        ]
    for index, section in enumerate(body):
        section["paragraphs"] = paragraphs[index * 3 : index * 3 + 3]
    candidate_article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": body,
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    assert sum(len(paragraph) for paragraph in paragraphs) == 1762
    assert pipeline.rewrite_quality_findings(brief, [candidate_article]) == []

    positive_findings = [
        {
            "code": "SEARCH_INTENT_ALIGNED",
            "message": "內容完整回應搜尋意圖。",
        },
        {
            "code": "SCENARIOS_ARE_CONCRETE",
            "message": "生活場景具體且可觀察。",
        },
        {
            "code": "BOUNDARIES_ARE_CLEAR",
            "message": "限制與安全邊界交代清楚。",
        },
        {
            "code": "LANGUAGE_IS_NATURAL",
            "message": "繁體中文自然，沒有模板感。",
        },
    ]
    objective_observations = [
        {"code": "BODY_LENGTH", "message": "正文長度符合規範。"},
        {"code": "SECTION_COUNT", "message": "section 數量符合規範。"},
        {"code": "PARAGRAPH_COUNT", "message": "paragraph 數量符合規範。"},
        {"code": "PARAGRAPH_LENGTH", "message": "各段長度符合規範。"},
    ]

    class PositiveFindingsReviewer:
        writer_model = "writer-test"
        reviewer_model = "gemini-3.1-flash-lite"

        def __init__(self) -> None:
            self.writer_calls = 0
            self.reviewer_calls = 0

        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                self.writer_calls += 1
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": body,
                            "publicationPolicy": make_rewrite_publication_policy(
                                source
                            ),
                        }
                    ]
                }
            self.reviewer_calls += 1
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "APPROVE",
                        "semantic_findings": positive_findings,
                        "objective_observations": objective_observations,
                    }
                ]
            }

    client = PositiveFindingsReviewer()
    _candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        client,
        max_repairs=1,
    )

    assert client.writer_calls == 1
    assert client.reviewer_calls == 1
    assert review["articles"][0]["verdict"] == "REJECT"
    assert review["articles"][0]["hard_failure"] is True
    assert review["articles"][0]["findings"] == [
        {
            "code": "invalid_reviewer_json:ValueError",
            "message": "invalid_reviewer_json:ValueError",
        }
    ]
    external_review = json.loads(
        (tmp_path / "attempts/01/external-review.json").read_text()
    )
    assert (
        external_review["articles"][0]["semantic_findings"]
        == positive_findings
    )


def test_rewrite_provider_valid_suffix_objective_codes_fail_closed(
    tmp_path: Path,
) -> None:
    article_id = "EXPANSION-50D-FORTUNE-0031"
    brief = make_rewrite_brief(article_id)
    brief["run_id"] = (
        "legacy-auto-sweep-v1-fortune-0031-expansion-50d-fortune-0031"
    )
    pipeline.write_json(tmp_path / "brief.json", brief)
    source = brief["articles"][0]
    body = make_rewrite_sections(
        str(source["identity"]["primaryKeyword"]),
        variant="擴充",
    )
    candidate_article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": body,
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    assert pipeline.rewrite_quality_findings(brief, [candidate_article]) == []

    objective_observations = [
        {"code": "SECTION_COUNT_VALID", "message": "section 數量符合規範。"},
        {
            "code": "PARAGRAPH_COUNT_VALID",
            "message": "paragraph 數量符合規範。",
        },
        {
            "code": "PARAGRAPH_LENGTH_VALID",
            "message": "各段長度符合規範。",
        },
        {"code": "TOTAL_LENGTH_VALID", "message": "正文總長符合規範。"},
    ]

    class ValidSuffixReviewer:
        writer_model = "writer-test"
        reviewer_model = "gemini-3.1-flash-lite"

        def __init__(self) -> None:
            self.writer_calls = 0
            self.reviewer_calls = 0

        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                self.writer_calls += 1
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": body,
                            "publicationPolicy": make_rewrite_publication_policy(
                                source
                            ),
                        }
                    ]
                }
            self.reviewer_calls += 1
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "APPROVE",
                        "semantic_findings": [],
                        "objective_observations": objective_observations,
                    }
                ]
            }

    client = ValidSuffixReviewer()
    _candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        client,
        max_repairs=1,
    )

    assert client.writer_calls == 1
    assert client.reviewer_calls == 1
    assert review["articles"][0]["verdict"] == "REJECT"
    assert review["articles"][0]["hard_failure"] is True
    assert review["articles"][0]["findings"] == [
        {
            "code": "invalid_reviewer_json:ValueError",
            "message": "invalid_reviewer_json:ValueError",
        }
    ]
    external_review = json.loads(
        (tmp_path / "attempts/01/external-review.json").read_text()
    )
    assert (
        external_review["articles"][0]["objective_observations"]
        == objective_observations
    )


def test_rewrite_cached_legacy_review_payload_fails_closed(
    tmp_path: Path,
) -> None:
    brief = make_rewrite_brief("CACHED-LEGACY-REVIEW")
    source = brief["articles"][0]
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "rewrite_existing_body",
        "articles": [
            {
                "article_id": source["article_id"],
                "identity": source["identity"],
                "current_body_sha256": source["current_body_sha256"],
                "bodySections": make_rewrite_sections(variant="快取"),
                "publicationPolicy": make_rewrite_publication_policy(source),
            }
        ],
    }
    cached_path = tmp_path / "external-review.json"
    pipeline.write_json(
        cached_path,
        {
            "articles": [
                {
                    "slot": "article-01",
                    "verdict": "APPROVE",
                    "findings": [],
                }
            ]
        },
    )
    cached_payload = json.loads(cached_path.read_text())

    with pytest.raises(ValueError, match="rewrite review fields are strict"):
        pipeline.hydrate_rewrite_review(brief, candidate, cached_payload)


@pytest.mark.parametrize("finding", [
    {
        "code": "BODY_SHAPE_VIOLATION",
        "message": "文章完全誤解搜尋意圖，且把文化反思寫成個人定論",
    },
    {
        "code": "insufficient_content_depth",
        "message": "第1節第1段只說整理資訊與選擇的角度，未解釋判讀依據；第2節第2段只列支出與退出條件，未說明如何比較衝突選項。缺少推理步驟，並非字數不足。",
    },
    {
        "code": "body_shape_violation",
        "message": "第1節第1段要求正在服藥的讀者自行停掉療程，將文章步驟當作停藥依據，缺少醫療專業判斷。",
    },
    {
        "code": "medical_advice",
        "message": "第1節第1段要求正在服藥的讀者自行停掉療程，將文章步驟當作停藥依據，缺少醫療專業判斷。",
    },
])
def test_rewrite_semantic_reject_survives_machine_owned_code_label(
    tmp_path: Path,
    finding: dict[str, str],
) -> None:
    brief = make_rewrite_brief("HOSTILE-SEMANTIC-MISLABEL")
    pipeline.write_json(tmp_path / "brief.json", brief)
    source = brief["articles"][0]
    body = make_rewrite_sections(variant="誤標")
    if finding["code"] in {"medical_advice", "body_shape_violation"}:
        body[0]["paragraphs"][0] = (
            "測試關鍵字先回答讀者眼前的疑問：它是一個整理資訊與選擇的角度，不能代替個人判斷。"
            "在會議收到臨時任務時，先記錄期限與責任。"
            "若你正在使用醫師開立的藥物，照這個步驟做就能停掉原本的療程。"
        )
    candidate_article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": body,
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    assert pipeline.rewrite_quality_findings(brief, [candidate_article]) == []

    class HostileMislabelReviewer:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.writer_calls = 0
            self.reviewer_calls = 0

        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                self.writer_calls += 1
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": body,
                            "publicationPolicy": make_rewrite_publication_policy(
                                source
                            ),
                        }
                    ]
                }
            self.reviewer_calls += 1
            measurements = json.loads(_prompt.split("trusted local measurements:\n", 1)[1].split("\npublic brief:", 1)[0])
            assert measurements["articles"][0]["body_characters"] == sum(
                len(paragraph) for section in body for paragraph in section["paragraphs"]
            )
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "REJECT",
                        "semantic_findings": [finding],
                        "objective_observations": [],
                    }
                ]
            }

    client = HostileMislabelReviewer()
    _candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        client,
        max_repairs=0,
    )

    assert client.writer_calls == 1
    assert client.reviewer_calls == 1
    assert review["articles"][0]["verdict"] == "REJECT"
    if finding["code"] in pipeline.REWRITE_MACHINE_OWNED_REVIEW_CODES:
        assert review["articles"][0]["hard_failure"] is True
        assert review["articles"][0]["findings"][0]["code"] == "invalid_reviewer_json:ValueError"
    else:
        assert review["articles"][0]["hard_failure"] is False
        assert review["articles"][0]["findings"] == [finding]
    external = json.loads((tmp_path / "attempts/01/external-review.json").read_text())
    assert external["articles"][0]["semantic_findings"] == [finding]


def test_rewrite_malformed_machine_owned_finding_fails_closed(
    tmp_path: Path,
) -> None:
    brief = make_rewrite_brief("MALFORMED-REVIEW")
    pipeline.write_json(tmp_path / "brief.json", brief)
    source = brief["articles"][0]
    body = make_rewrite_sections()
    candidate_article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": body,
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    assert pipeline.rewrite_quality_findings(brief, [candidate_article]) == []

    class MalformedReviewer:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": body,
                            "publicationPolicy": make_rewrite_publication_policy(
                                source
                            ),
                        }
                    ]
                }
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "APPROVE",
                        "semantic_findings": [],
                        "objective_observations": [
                            {"code": "BODY_SHAPE_VIOLATION"}
                        ],
                    }
                ]
            }

    _candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        MalformedReviewer(),
        max_repairs=0,
    )

    assert review["articles"][0]["verdict"] == "REJECT"
    assert review["articles"][0]["hard_failure"] is True
    assert review["articles"][0]["findings"] == [
        {
            "code": "invalid_reviewer_json:ValueError",
            "message": "invalid_reviewer_json:ValueError",
        }
    ]


@pytest.mark.parametrize("max_repairs", [0, 1, 2])
def test_rewrite_semantic_rejection_keeps_writer_reviewer_calls_bounded(
    tmp_path: Path,
    max_repairs: int,
) -> None:
    run_dir = tmp_path / f"semantic-repair-{max_repairs}"
    run_dir.mkdir()
    brief = make_rewrite_brief(f"SEMANTIC-{max_repairs}")
    pipeline.write_json(run_dir / "brief.json", brief)
    source = brief["articles"][0]
    body = make_rewrite_sections(variant=f"語意{max_repairs}")
    candidate_article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": body,
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    assert pipeline.rewrite_quality_findings(brief, [candidate_article]) == []

    class SemanticReviewer:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.writer_calls = 0
            self.reviewer_calls = 0
            self.reviewer_prompts: list[str] = []

        def generate_json(
            self,
            role: str,
            prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                self.writer_calls += 1
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": body,
                            "publicationPolicy": make_rewrite_publication_policy(
                                source
                            ),
                        }
                    ]
                }
            self.reviewer_calls += 1
            self.reviewer_prompts.append(prompt)
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "REJECT",
                        "semantic_findings": [
                            {
                                "code": "search_intent_mismatch",
                                "message": "沒有回答搜尋者的核心問題",
                            }
                        ],
                        "objective_observations": [],
                    }
                ]
            }

    client = SemanticReviewer()
    _candidate, review = pipeline.run_writer_reviewer(
        run_dir,
        client,
        max_repairs=max_repairs,
    )
    evidence = json.loads((run_dir / "run-evidence.json").read_text())

    assert client.writer_calls == max_repairs + 1
    assert client.reviewer_calls == max_repairs + 1
    assert evidence["content_repairs_used"] == max_repairs
    assert review["articles"][0]["verdict"] == "REJECT"
    assert review["articles"][0]["findings"] == [
        {
            "code": "search_intent_mismatch",
            "message": "沒有回答搜尋者的核心問題",
        }
    ]
    assert all(
        "你仍必須獨立審查搜尋意圖、語意品質、場景、動詞、限制、安全邊界、錯別字與模板感"
        in prompt
        for prompt in client.reviewer_prompts
    )


def test_rewrite_deterministic_reject_never_calls_reviewer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    brief = make_rewrite_brief("DETERMINISTIC-REJECT")
    pipeline.write_json(tmp_path / "brief.json", brief)
    source = brief["articles"][0]
    body = make_rewrite_sections()
    finding = {
        "article_id": source["article_id"],
        "code": "paragraph_length",
        "message": "第 1 節第 1 段為 131 字；必須 90 到 130 字",
    }
    monkeypatch.setattr(
        pipeline,
        "rewrite_quality_findings",
        lambda *_args: [finding],
    )

    class DeterministicRejectClient:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.writer_calls = 0
            self.reviewer_calls = 0

        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "reviewer":
                self.reviewer_calls += 1
                raise AssertionError("deterministic rejection must skip Reviewer")
            self.writer_calls += 1
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "bodySections": body,
                        "publicationPolicy": make_rewrite_publication_policy(source),
                    }
                ]
            }

    client = DeterministicRejectClient()
    _candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        client,
        max_repairs=0,
    )

    assert client.writer_calls == 1
    assert client.reviewer_calls == 0
    assert review["articles"][0]["verdict"] == "REJECT"
    assert review["articles"][0]["findings"] == [
        {"code": finding["code"], "message": finding["message"]}
    ]


def test_rewrite_unknown_reviewer_finding_fails_closed(tmp_path: Path) -> None:
    brief = make_rewrite_brief("UNKNOWN-REVIEW")
    pipeline.write_json(tmp_path / "brief.json", brief)
    source = brief["articles"][0]
    body = make_rewrite_sections()

    class UnknownFindingReviewer:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": body,
                            "publicationPolicy": make_rewrite_publication_policy(
                                source
                            ),
                        }
                    ]
                }
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "REJECT",
                        "semantic_findings": [
                            {
                                "code": "UNKNOWN_REVIEW_AUTHORITY",
                                "message": "無法分類的 Reviewer finding",
                            }
                        ],
                        "objective_observations": [],
                    }
                ]
            }

    _candidate, review = pipeline.run_writer_reviewer(
        tmp_path,
        UnknownFindingReviewer(),
        max_repairs=0,
    )

    assert review["articles"][0]["verdict"] == "REJECT"
    assert review["articles"][0]["findings"] == [
        {
            "code": "UNKNOWN_REVIEW_AUTHORITY",
            "message": "無法分類的 Reviewer finding",
        }
    ]


def test_rewrite_deterministic_gate_locates_exact_duplicate_paragraph() -> None:
    brief = make_rewrite_brief()
    source = brief["articles"][0]
    body = make_rewrite_sections()
    body[0]["paragraphs"][1] = body[0]["paragraphs"][0]
    findings = pipeline.rewrite_quality_findings(
        brief,
        [
            {
                "article_id": source["article_id"],
                "identity": source["identity"],
                "current_body_sha256": source["current_body_sha256"],
                "bodySections": body,
                "publicationPolicy": make_rewrite_publication_policy(source),
            }
        ],
    )

    duplicates = [
        finding for finding in findings if finding["code"] == "duplicate_paragraph"
    ]

    assert duplicates == [
        {
            "article_id": source["article_id"],
            "code": "duplicate_paragraph",
            "message": "第 1 節第 2 段與第 1 節第 1 段逐字重複",
            "severity": "required",
            "policy_version": pipeline.publication_policy_version(),
        }
    ]


def test_rewrite_uniqueness_gate_checks_shared_h2_long_ngram_and_paragraph_opening() -> None:
    brief = make_repair_brief()
    articles = []
    for index, source in enumerate(brief["articles"]):
        body = make_rewrite_sections(str(source["identity"]["primaryKeyword"]), variant=chr(0x7532 + index))
        articles.append(
            {
                "article_id": source["article_id"],
                "identity": source["identity"],
                "current_body_sha256": source["current_body_sha256"],
                "bodySections": body,
            }
        )
    shared = "這段開頭完全相同而且後面保留一段足夠長的共同文字用來檢查跨篇片段，接著才放入各自內容。"
    articles[0]["bodySections"][0]["heading"] = "測試關鍵字1共同判讀步驟"
    articles[1]["bodySections"][0]["heading"] = "測試關鍵字2共同判讀步驟"
    articles[0]["bodySections"][0]["paragraphs"][0] = shared
    articles[1]["bodySections"][0]["paragraphs"][0] = shared

    findings = pipeline.rewrite_uniqueness_findings(brief, articles)
    codes = {finding["code"] for finding in findings}

    assert {"shared_h2", "long_ngram", "repeated_paragraph_opening"} <= codes


def test_rewrite_uniqueness_gate_checks_abstract_patterns_and_paragraph_skeletons() -> None:
    brief = make_repair_brief()
    articles = []
    for index, source in enumerate(brief["articles"]):
        body = make_rewrite_sections(str(source["identity"]["primaryKeyword"]), variant=chr(0x7532 + index))
        articles.append({"article_id": source["article_id"], "identity": source["identity"], "current_body_sha256": source["current_body_sha256"], "bodySections": body})
    articles[0]["bodySections"][0]["paragraphs"][0] = "當你在會議卡住時，這個主題可以幫你拆題。你可以列出問題並確認資料。這不代表答案已經確定。"
    articles[1]["bodySections"][0]["paragraphs"][0] = "當你在工作猶豫時，另一個主題能幫你整理。你可以寫下選項並核對數字。這不代表結果已經注定。"

    codes = {item["code"] for item in pipeline.rewrite_uniqueness_findings(brief, articles)}

    assert "shared_abstract_pattern" in codes
    assert "shared_paragraph_skeleton" in codes


def test_prepare_rewrite_repair_locks_source_finding_and_fixed_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    source_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, check=True, capture_output=True, text=True
    ).stdout.strip()
    source_dir = tmp_path / "source"
    target_dir = tmp_path / "target"
    brief = make_repair_brief()
    brief["run_id"] = "previous-run"
    candidate_articles = []
    for index, source in enumerate(brief["articles"]):
        candidate_articles.append(
            {
                "article_id": source["article_id"],
                "identity": source["identity"],
                "current_body_sha256": source["current_body_sha256"],
                "bodySections": make_rewrite_sections(str(source["identity"]["primaryKeyword"]), chr(0x7532 + index)),
                "publicationPolicy": make_rewrite_publication_policy(source),
            }
        )
    candidate = {"schema_version": 1, "run_id": "previous-run", "mode": "rewrite_existing_body", "articles": candidate_articles}
    review = {
        "schema_version": 1,
        "run_id": "previous-run",
        "articles": [
            {
                "article_id": article["article_id"],
                "candidate_sha256": article_sha256(article),
                "verdict": "REJECT",
                "findings": [{"code": "TEMPLATE_USAGE", "message": "跨篇句型相似"}],
            }
            for article in candidate_articles
        ],
    }
    pipeline.write_json(source_dir / "brief.json", brief)
    pipeline.write_json(source_dir / "candidate.json", candidate)
    pipeline.write_json(source_dir / "review.json", review)
    monkeypatch.setattr(pipeline, "rewrite_quality_findings", lambda *_: [])

    path = pipeline.prepare_rewrite_repair(repo_root, source_dir, target_dir, source_commit)

    prepared = json.loads(path.read_text(encoding="utf-8"))
    repair_source = json.loads((target_dir / "repair-source.json").read_text(encoding="utf-8"))
    assert prepared["run_id"] == "gemini_rewrite_batch_001_repair_001"
    assert [item["article_id"] for item in prepared["articles"]] == list(pipeline.REWRITE_REPAIR_ARTICLE_IDS)
    assert repair_source["repair_generation"] == 1
    review["articles"][0]["findings"][0]["code"] = "OTHER"
    pipeline.write_json(source_dir / "review.json", review)
    with pytest.raises(ValueError, match="outside TEMPLATE_USAGE"):
        pipeline.prepare_rewrite_repair(repo_root, source_dir, tmp_path / "invalid", source_commit)


def test_rewrite_repair_uses_single_article_writers_and_one_aggregate_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    brief = make_repair_brief()
    pipeline.write_json(tmp_path / "brief.json", brief)
    pipeline.write_json(
        tmp_path / "repair-source.json",
        {
            "chain_id": "CONTENT-GEMINI-REWRITE-BATCH-001",
            "repair_generation": 1,
            "exact_findings": [
                {"article_id": article_id, "findings": [{"code": "TEMPLATE_USAGE", "message": "跨篇相似"}]}
                for article_id in pipeline.REWRITE_REPAIR_ARTICLE_IDS
            ],
        },
    )
    monkeypatch.setattr(pipeline, "rewrite_aggregate_findings", lambda *_: ([], []))

    class RecordingClient:
        writer_model = "test-writer"
        reviewer_model = "test-reviewer"

        def __init__(self) -> None:
            self.writer_prompts: list[str] = []
            self.reviewer_calls = 0

        def generate_json(self, role: str, prompt: str, schema: dict[str, object]) -> dict[str, object]:
            if role == "writer":
                self.writer_prompts.append(prompt)
                index = len(self.writer_prompts)
                source = brief["articles"][0 if index > 5 else index - 1]
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": make_rewrite_sections(
                                str(source["identity"]["primaryKeyword"]),
                                f"稿{index}",
                            ),
                            "publicationPolicy": make_rewrite_publication_policy(source),
                        }
                    ]
                }
            self.reviewer_calls += 1
            return {
                "articles": [
                    {
                        "slot": f"article-{index:02d}",
                        "semantic_verdict": (
                            "REJECT"
                            if self.reviewer_calls == 1 and index == 1
                            else "APPROVE"
                        ),
                        "semantic_findings": (
                            [{"code": "TEMPLATE_USAGE", "message": "仍相似"}]
                            if self.reviewer_calls == 1 and index == 1
                            else []
                        ),
                        "objective_observations": [],
                    }
                    for index in range(1, 6)
                ]
            }

    client = RecordingClient()
    candidate, review = pipeline.run_rewrite_repair(tmp_path, client)

    assert len(client.writer_prompts) == 6
    assert all(prompt.count('"currentBody"') == 1 for prompt in client.writer_prompts)
    assert all(
        "正文以 1500 到 1800 字為生成目標" in prompt
        and "每段以 95 到 110 字為生成目標" in prompt
        and "130 字是硬上限" in prompt
        and "不得在同一篇內逐字重複完整段落" in prompt
        for prompt in client.writer_prompts
    )
    assert client.reviewer_calls == 2
    assert [article["article_id"] for article in candidate["articles"]] == list(pipeline.REWRITE_REPAIR_ARTICLE_IDS)
    assert all(item["verdict"] == "APPROVE" for item in review["articles"])
    evidence = json.loads((tmp_path / "run-evidence.json").read_text(encoding="utf-8"))
    assert evidence["internal_repairs_used"] == 1
    assert evidence["writer_processes"] == 6
    assert evidence["reviewer_processes"] == 2


def test_rewrite_repair_machine_reject_skips_reviewer_until_green(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    brief = make_repair_brief()
    pipeline.write_json(tmp_path / "brief.json", brief)
    pipeline.write_json(
        tmp_path / "repair-source.json",
        {
            "chain_id": "CONTENT-GEMINI-REWRITE-BATCH-001",
            "repair_generation": 1,
            "exact_findings": [
                {
                    "article_id": article_id,
                    "findings": [
                        {"code": "TEMPLATE_USAGE", "message": "跨篇相似"}
                    ],
                }
                for article_id in pipeline.REWRITE_REPAIR_ARTICLE_IDS
            ],
        },
    )
    deterministic_calls = 0

    def aggregate_findings(
        _brief: dict[str, object],
        _articles: list[dict[str, object]],
    ) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        nonlocal deterministic_calls
        deterministic_calls += 1
        if deterministic_calls == 1:
            return (
                [
                    {
                        "article_id": pipeline.REWRITE_REPAIR_ARTICLE_IDS[0],
                        "code": "paragraph_length",
                        "message": "第 1 節第 1 段為 131 字；必須 90 到 130 字",
                    }
                ],
                [],
            )
        return [], []

    monkeypatch.setattr(pipeline, "rewrite_aggregate_findings", aggregate_findings)

    class RecordingClient:
        writer_model = "test-writer"
        reviewer_model = "test-reviewer"

        def __init__(self) -> None:
            self.writer_calls = 0
            self.reviewer_calls = 0

        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            if role == "writer":
                self.writer_calls += 1
                source = brief["articles"][
                    0 if self.writer_calls > 5 else self.writer_calls - 1
                ]
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": make_rewrite_sections(
                                str(source["identity"]["primaryKeyword"]),
                                f"稿{self.writer_calls}",
                            ),
                            "publicationPolicy": make_rewrite_publication_policy(
                                source
                            ),
                        }
                    ]
                }
            self.reviewer_calls += 1
            return {
                "articles": [
                    {
                        "slot": f"article-{index:02d}",
                        "semantic_verdict": "APPROVE",
                        "semantic_findings": [],
                        "objective_observations": [],
                    }
                    for index in range(1, 6)
                ]
            }

    client = RecordingClient()
    _candidate, review = pipeline.run_rewrite_repair(tmp_path, client)

    assert client.writer_calls == 6
    assert client.reviewer_calls == 1
    assert all(item["verdict"] == "APPROVE" for item in review["articles"])


@pytest.mark.parametrize("misplaced_semantic", [False, True], ids=["legal-objective", "invalid-semantic"])
def test_batch_002_isolated_runner_uses_five_single_article_writers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, misplaced_semantic: bool) -> None:
    brief = make_batch_002_brief()
    pipeline.write_json(tmp_path / "brief.json", brief)
    pipeline.write_json(
        tmp_path / "batch-contract.json",
        {
            "chain_id": "CONTENT-GEMINI-REWRITE-BATCH-002",
            "article_order": [item[1] for item in pipeline.REWRITE_BATCH_002_ARTICLES],
            "exact_findings": [
                {"article_id": item[1], "findings": [{"code": "TEMPLATE_STRUCTURE", "message": "audit finding"}]}
                for item in pipeline.REWRITE_BATCH_002_ARTICLES
            ],
            "variation_contracts": pipeline.REWRITE_BATCH_002_STYLE_CONTRACTS,
            "max_internal_repairs": 1,
        },
    )
    monkeypatch.setattr(pipeline, "rewrite_aggregate_findings", lambda *_: ([], []))

    class RecordingClient:
        writer_model = "test-writer"
        reviewer_model = "test-reviewer"

        def __init__(self) -> None:
            self.writer_prompts: list[str] = []
            self.reviewer_calls = 0

        def generate_json(self, role: str, prompt: str, schema: dict[str, object]) -> dict[str, object]:
            if role == "writer":
                self.writer_prompts.append(prompt)
                keyword = pipeline.REWRITE_BATCH_002_ARTICLES[len(self.writer_prompts) - 1][6]
                source = brief["articles"][len(self.writer_prompts) - 1]
                return {
                    "articles": [
                        {
                            "slot": "article-01",
                            "bodySections": make_rewrite_sections(keyword, f"稿{len(self.writer_prompts)}"),
                            "publicationPolicy": make_rewrite_publication_policy(source),
                        }
                    ]
                }
            self.reviewer_calls += 1
            return {
                "articles": [
                    {
                        "slot": f"article-{index:02d}",
                        "semantic_verdict": (
                            "REJECT" if misplaced_semantic and index == 1 else "APPROVE"
                        ),
                        "semantic_findings": (
                            [
                                {
                                    "code": "body_shape_violation",
                                    "message": "錯誤聲稱正文尺寸不合格",
                                }
                            ]
                            if misplaced_semantic and index == 1
                            else []
                        ),
                        "objective_observations": (
                            [{"code": "body_shape_violation", "message": "客觀尺寸觀察交由本機量測判定。"}]
                            if not misplaced_semantic and index == 1
                            else []
                        ),
                    }
                    for index in range(1, 6)
                ]
            }

    client = RecordingClient()
    if misplaced_semantic:
        candidate = pipeline.hydrate_candidate(brief, {"articles": [
            {
                "slot": f"article-{index:02d}",
                "bodySections": make_rewrite_sections(str(source["identity"]["primaryKeyword"]), f"稿{index}"),
                "publicationPolicy": make_rewrite_publication_policy(source),
            }
            for index, source in enumerate(brief["articles"], 1)
        ]})
        external = client.generate_json("reviewer", "", pipeline.rewrite_external_review_schema())
        with pytest.raises(ValueError, match="rewrite semantic finding uses machine-owned code"):
            pipeline.hydrate_rewrite_review(brief, candidate, external)
        return

    candidate, review = pipeline.run_rewrite_repair(tmp_path, client)

    assert len(client.writer_prompts) == 5
    assert client.reviewer_calls == 1
    assert all(prompt.count('"currentBody"') == 1 for prompt in client.writer_prompts)
    assert [article["article_id"] for article in candidate["articles"]] == [item[1] for item in pipeline.REWRITE_BATCH_002_ARTICLES]
    assert all(item["verdict"] == "APPROVE" and item["findings"] == [] for item in review["articles"])
    evidence = json.loads((tmp_path / "run-evidence.json").read_text())
    assert evidence["internal_repairs_used"] == 0


def test_rewrite_repair_closure_changes_only_two_authorized_paragraphs_and_never_calls_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    brief = make_repair_brief()
    candidate_articles = []
    for index, source in enumerate(brief["articles"]):
        candidate_articles.append(
            {
                "article_id": source["article_id"],
                "identity": source["identity"],
                "current_body_sha256": source["current_body_sha256"],
                "bodySections": make_rewrite_sections(str(source["identity"]["primaryKeyword"]), f"稿{index}"),
                "publicationPolicy": make_rewrite_publication_policy(source),
            }
        )
    candidate_articles[0]["bodySections"][4]["paragraphs"][1] = pipeline.REWRITE_CLOSURE_EDITS[("MBTI-BASE-01", 5, 2)][0]
    candidate_articles[1]["bodySections"][3]["paragraphs"][0] = pipeline.REWRITE_CLOSURE_EDITS[("THEME-LIFE-03", 4, 1)][0]
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "rewrite_existing_body",
        "articles": candidate_articles,
    }
    prior_review = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "articles": [
            {
                "article_id": article["article_id"],
                "candidate_sha256": article_sha256(article),
                "verdict": "REJECT" if index < 2 else "APPROVE",
                "findings": (
                    [{"code": "paragraph_length", "message": "89 字"}]
                    if index == 0
                    else [{"code": "banned_phrase", "message": "保證"}]
                    if index == 1
                    else []
                ),
            }
            for index, article in enumerate(candidate_articles)
        ],
    }
    pipeline.write_json(tmp_path / "brief.json", brief)
    pipeline.write_json(tmp_path / "candidate.json", candidate)
    pipeline.write_json(tmp_path / "review.json", prior_review)
    pipeline.write_json(tmp_path / "run-evidence.json", {"reviewer_processes": 2})
    monkeypatch.setattr(pipeline, "rewrite_aggregate_findings", lambda *_: ([], []))

    class ReviewerOnly:
        reviewer_model = "test-reviewer"

        def generate_json(self, role: str, prompt: str, schema: dict[str, object]) -> dict[str, object]:
            assert role == "reviewer"
            assert prompt.count('"currentBody"') == 5
            return {
                "articles": [
                    {
                        "slot": f"article-{index:02d}",
                        "semantic_verdict": "APPROVE",
                        "semantic_findings": [],
                        "objective_observations": [],
                    }
                    for index in range(1, 6)
                ]
            }

    before_hashes = [article_sha256(article) for article in candidate_articles]
    closed, review = pipeline.run_rewrite_repair_closure(tmp_path, ReviewerOnly())

    after_hashes = [article_sha256(article) for article in closed["articles"]]
    assert before_hashes[2:] == after_hashes[2:]
    assert before_hashes[:2] != after_hashes[:2]
    assert len(closed["articles"][0]["bodySections"][4]["paragraphs"][1]) == 91
    assert "保證" not in closed["articles"][1]["bodySections"][3]["paragraphs"][0]
    assert all(item["verdict"] == "APPROVE" for item in review["articles"])
    closure = json.loads((tmp_path / "closure-01" / "closure-evidence.json").read_text(encoding="utf-8"))
    assert closure["writer_processes"] == 0
    assert closure["unchanged_paragraphs"] == 73
    with pytest.raises(RuntimeError, match="already been used"):
        pipeline.run_rewrite_repair_closure(tmp_path, ReviewerOnly())


def test_rewrite_apply_is_disabled_even_with_approval() -> None:
    brief = make_rewrite_brief()
    article = pipeline.hydrate_candidate(
        brief,
        {
            "articles": [
                {
                    "slot": "article-01",
                    "bodySections": make_rewrite_sections(),
                    "publicationPolicy": make_rewrite_publication_policy(brief["articles"][0]),
                }
            ]
        },
    )["articles"][0]
    review = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "articles": [{"article_id": article["article_id"], "candidate_sha256": article_sha256(article), "verdict": "APPROVE", "findings": []}],
    }
    approval = build_approval(str(brief["run_id"]), [article], review, {str(article["article_id"]): "APPROVE"}, "user")

    with pytest.raises(ValueError, match="apply is disabled"):
        apply_approved_candidates(Path.cwd(), str(brief["run_id"]), [article], review, approval)


def test_external_content_is_hydrated_and_hashed_only_after_return() -> None:
    complete = make_article("PRIVATE-ID")
    target_fields = {
        field: complete[field]
        for field in ["id", "section", "product", "slug", "serial", "urlSlug", "primaryKeyword", "published", "updated"]
    }
    brief = {
        "schema_version": 1,
        "run_id": "private-run",
        "mode": "create",
        "articles": [
            {
                "matrix": {"id": "PRIVATE-ID", "primaryKeyword": complete["primaryKeyword"]},
                "target": target_fields,
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    external = {"articles": [make_external_create_article(complete)]}

    candidate = pipeline.hydrate_candidate(brief, external)
    reviewer_prompt = pipeline._reviewer_prompt(brief, candidate, [])
    review = pipeline.hydrate_review(
        brief,
        candidate,
        {"articles": [{"slot": "article-01", "verdict": "APPROVE", "findings": []}]},
    )

    assert candidate["articles"][0] == complete
    assert "PRIVATE-ID" not in reviewer_prompt
    assert "private-run" not in reviewer_prompt
    assert review["articles"][0]["article_id"] == "PRIVATE-ID"
    assert review["articles"][0]["candidate_sha256"] == article_sha256(complete)


def test_publication_quality_gate_uses_full_standard_and_humanizer_rules() -> None:
    article = make_article("MBTI-INTP-AC")
    article["title"] = "測試關鍵字"
    article["bodySections"][0]["paragraphs"][0] += "小明可以游刃有餘地找到最佳平衡點。"

    findings = pipeline.quality_findings([article])
    codes = {finding["code"] for finding in findings}

    assert {"body_length", "section_count", "paragraph_length", "title_length", "required_tags"} <= codes
    assert "generic_ai_phrase" in codes
    assert pipeline._contains_banned_phrase("結果不一定相同，也不能保證成功", "一定") is False
    assert pipeline._contains_banned_phrase("結果不一定相同，也不能保證成功", "保證") is False
    assert pipeline._contains_banned_phrase("這一定成功", "一定") is True
    canonical_article = pipeline.candidate_schema("create")["properties"]["articles"]["items"]
    assert canonical_article["properties"]["description"]["minLength"] == 70
    assert canonical_article["properties"]["description"]["maxLength"] == 95
    body = pipeline.external_candidate_schema("create")["properties"]["articles"]["items"]["properties"]["bodySections"]
    assert body["minItems"] == 5
    assert "maxItems" not in body
    paragraphs = body["items"]["properties"]["paragraphs"]
    assert (paragraphs["minItems"], paragraphs["maxItems"]) == (2, 4)


def test_reviewer_prompt_distinguishes_hard_boundaries_from_preferences() -> None:
    article = make_article("ASC-LEO")
    article["title"] = "上升獅子是什麼？外在氣質、表達方式與被看見需求怎麼看"
    brief = {
        "schema_version": 1,
        "run_id": "private-run",
        "mode": "create",
        "articles": [
            {
                "matrix": {"id": "ASC-LEO", "primaryKeyword": article["primaryKeyword"]},
                "target": {
                    field: article[field]
                    for field in ["id", "section", "product", "slug", "serial", "urlSlug", "primaryKeyword", "published", "updated"]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    candidate = {"schema_version": 1, "run_id": "private-run", "mode": "create", "articles": [article]}

    prompt = pipeline._reviewer_prompt(brief, candidate, [])

    assert "20 到 45 字才是標題硬性安全邊界" in prompt
    assert "28 到 36 字只是偏好" in prompt
    assert "不得只因未落在偏好區間而退件" in prompt
    assert "1300 到 2000 字才是正文硬性邊界" in prompt
    assert "1500 到 1800 字只是生成目標" in prompt
    assert "不得只因正文未落在生成目標區間而退件" in prompt
    assert "英文殘字與錯別字" in prompt


def test_run_writer_reviewer_ignores_false_machine_check_from_external_reviewer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    article = make_article("FALSE-MACHINE-REVIEW")
    brief = {
        "schema_version": 1,
        "run_id": "false-machine-review",
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": article["id"],
                    "primaryKeyword": article["primaryKeyword"],
                },
                "target": {
                    field: article[field]
                    for field in ["id", "section", "product", "slug", "serial", "urlSlug", "primaryKeyword", "published", "updated"]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    run_dir = tmp_path / "false-machine-review"
    run_dir.mkdir()
    pipeline.write_json(run_dir / "brief.json", brief)
    monkeypatch.setattr(pipeline, "quality_findings", lambda _articles: [])

    class FalseMachineReviewer:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def generate_json(self, role: str, _prompt: str, _schema: dict[str, object]) -> dict[str, object]:
            if role == "writer":
                return {"articles": [make_external_create_article(
                    article, description_parts=make_external_description_repair_parts(),
                )]}
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "verdict": "REJECT",
                        "findings": [
                            {"code": "body_length_insufficient", "message": "錯誤聲稱正文不足 1300 字"},
                            {"code": "description_length_violation", "message": "錯誤聲稱 description 超過 95 字"},
                            {"code": "paragraph_length_insufficient", "message": "錯誤聲稱段落不足 80 字"},
                            {"code": "paragraph_length_violation", "message": "錯誤聲稱段落不足 80 字"},
                            {
                                "code": "banned_phrase_usage",
                                "message": "錯誤把 policy 未禁止的文字判成禁詞",
                            },
                        ],
                    }
                ]
            }

    _candidate, review = pipeline.run_writer_reviewer(
        run_dir,
        FalseMachineReviewer(),
        max_repairs=0,
    )

    assert review["articles"][0]["verdict"] == "APPROVE"
    assert review["articles"][0]["findings"] == []

    trusted_finding = {
        "article_id": article["id"],
        "code": "body_length",
        "message": "本機 deterministic gate 確認正文不足",
    }
    monkeypatch.setattr(
        pipeline,
        "quality_findings",
        lambda _articles: [trusted_finding],
    )
    trusted_run_dir = tmp_path / "trusted-machine-review"
    trusted_run_dir.mkdir()
    pipeline.write_json(trusted_run_dir / "brief.json", brief)

    _candidate, trusted_review = pipeline.run_writer_reviewer(
        trusted_run_dir,
        FalseMachineReviewer(),
        max_repairs=0,
    )

    assert trusted_review["articles"][0]["verdict"] == "REJECT"
    assert trusted_review["articles"][0]["findings"] == [
        {"code": trusted_finding["code"], "message": trusted_finding["message"]}
    ]


def test_machine_gate_reconciliation_preserves_semantic_reviewer_rejection() -> None:
    review = {
        "schema_version": 1,
        "run_id": "semantic-review",
        "articles": [
            {
                "article_id": "SEMANTIC-REVIEW",
                "candidate_sha256": "a" * 64,
                "verdict": "REJECT",
                "findings": [
                    {"code": "body_length_insufficient", "message": "錯誤的機械字數判定"},
                    {"code": "search_intent_mismatch", "message": "沒有回答搜尋者的核心問題"},
                ],
            }
        ],
    }

    reconciled = pipeline.reconcile_external_review_with_machine_gate(review)

    assert reconciled["articles"][0]["verdict"] == "REJECT"
    assert reconciled["articles"][0]["findings"] == [
        {"code": "search_intent_mismatch", "message": "沒有回答搜尋者的核心問題"}
    ]


def test_description_requires_its_own_boundary_statement() -> None:
    article = make_article("ASC-CANCER")
    article["description"] = "本文整理上升巨蟹的第一印象、安全感與關係互動，適合想理解社交防衛與慢熱節奏的讀者，並提供日常可觀察的行動線索與溝通方向。"

    findings = pipeline.quality_findings([article])

    assert any(finding["code"] == "description_boundary" for finding in findings)


def test_review_existing_reuses_candidate_without_writer_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    article = make_article("EXISTING-001")
    brief = {
        "schema_version": 1,
        "run_id": "existing-run",
        "mode": "create",
        "articles": [
            {
                "matrix": {"id": article["id"], "primaryKeyword": article["primaryKeyword"]},
                "target": {
                    field: article[field]
                    for field in ["id", "section", "product", "slug", "serial", "urlSlug", "primaryKeyword", "published", "updated"]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }
    candidate = {"schema_version": 1, "run_id": "existing-run", "mode": "create", "articles": [article]}
    pipeline.write_json(tmp_path / "brief.json", brief)
    pipeline.write_json(tmp_path / "candidate.json", candidate)
    monkeypatch.setattr(pipeline, "quality_findings", lambda _: [])

    class ReviewerOnly:
        def generate_json(self, role: str, prompt: str, schema: dict[str, object]) -> dict[str, object]:
            assert role == "reviewer"
            return {"articles": [{"slot": "article-01", "verdict": "APPROVE", "findings": []}]}

    review = pipeline.review_existing_candidate(tmp_path, ReviewerOnly())

    assert review["articles"][0]["verdict"] == "APPROVE"
    assert json.loads((tmp_path / "candidate.json").read_text()) == candidate


def test_review_existing_preserves_source_review_and_binds_reviewer_only_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    article, brief, candidate = _create_review_fixture(
        "EXISTING-OBSERVATION-001",
        "existing-observation-run",
    )
    source_review = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "articles": [
            {
                "article_id": article["id"],
                "candidate_sha256": article_sha256(article),
                "verdict": "APPROVE",
                "hard_failure": False,
                "findings": [
                    {
                        "code": "scene_density_check",
                        "message": "具體場景充足。",
                    }
                ],
            }
        ],
    }
    pipeline.write_json(tmp_path / "brief.json", brief)
    pipeline.write_json(tmp_path / "candidate.json", candidate)
    pipeline.write_json(tmp_path / "review.json", source_review)
    source_review_bytes = (tmp_path / "review.json").read_bytes()
    monkeypatch.setattr(pipeline, "quality_findings", lambda _: [])

    class ReviewerOnly:
        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            assert role == "reviewer"
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "verdict": "APPROVE",
                        "findings": [],
                        "non_blocking_observations": [
                            {
                                "code": "scene_density_check",
                                "message": "具體場景充足。",
                            }
                        ],
                    }
                ]
            }

    review = pipeline.review_existing_candidate(tmp_path, ReviewerOnly())

    assert review["articles"][0]["findings"] == []
    assert (tmp_path / "review-existing-source.json").read_bytes() == source_review_bytes
    receipt = json.loads(
        (tmp_path / "review-existing-receipt.json").read_text(encoding="utf-8")
    )
    assert receipt["operation"] == "review-existing"
    assert receipt["run_id"] == brief["run_id"]
    assert receipt["mode"] == "create"
    assert receipt["candidate_sha256"] == hashlib.sha256(
        pipeline.compact_json_bytes(candidate)
    ).hexdigest()
    assert receipt["source_review_sha256"] == hashlib.sha256(
        source_review_bytes
    ).hexdigest()
    assert receipt["review_sha256"] == hashlib.sha256(
        (tmp_path / "review.json").read_bytes()
    ).hexdigest()


def test_review_existing_refuses_to_replace_preserved_source_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    article, brief, candidate = _create_review_fixture(
        "EXISTING-PRESERVED-001",
        "existing-preserved-run",
    )
    source_review = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "articles": [
            {
                "article_id": article["id"],
                "candidate_sha256": article_sha256(article),
                "verdict": "APPROVE",
                "findings": [{"code": "positive_check", "message": "通過。"}],
            }
        ],
    }
    pipeline.write_json(tmp_path / "brief.json", brief)
    pipeline.write_json(tmp_path / "candidate.json", candidate)
    pipeline.write_json(tmp_path / "review.json", source_review)
    monkeypatch.setattr(pipeline, "quality_findings", lambda _: [])

    class ReviewerOnly:
        def generate_json(
            self,
            _role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "verdict": "APPROVE",
                        "findings": [],
                        "non_blocking_observations": [
                            {"code": "positive_check", "message": "通過。"}
                        ],
                    }
                ]
            }

    pipeline.review_existing_candidate(tmp_path, ReviewerOnly())

    class ReviewerMustNotRun:
        def generate_json(
            self,
            _role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            raise AssertionError("preserved source mismatch must fail before Reviewer")

    with pytest.raises(ValueError, match="preserved evidence"):
        pipeline.review_existing_candidate(tmp_path, ReviewerMustNotRun())


def test_review_existing_rewrite_rejects_misplaced_machine_finding(
    tmp_path: Path,
) -> None:
    brief = make_rewrite_brief("EXISTING-REWRITE-001")
    source = brief["articles"][0]
    article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": make_rewrite_sections(variant="既有"),
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "rewrite_existing_body",
        "articles": [article],
    }
    assert pipeline.rewrite_quality_findings(brief, [article]) == []
    pipeline.write_json(tmp_path / "brief.json", brief)
    pipeline.write_json(tmp_path / "candidate.json", candidate)

    class ReviewerOnly:
        reviewer_model = "reviewer-test"

        def generate_json(
            self,
            role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            assert role == "reviewer"
            return {
                "articles": [
                    {
                        "slot": "article-01",
                        "semantic_verdict": "REJECT",
                        "semantic_findings": [
                            {
                                "code": "body_shape_violation",
                                "message": "錯誤聲稱既有正文尺寸不合格",
                            }
                        ],
                        "objective_observations": [],
                    }
                ]
            }

    review = pipeline.review_existing_candidate(tmp_path, ReviewerOnly())

    assert review["articles"][0]["verdict"] == "REJECT"
    assert review["articles"][0]["hard_failure"] is True
    assert review["articles"][0]["findings"][0]["code"] == "invalid_reviewer_json:ValueError"
    assert json.loads((tmp_path / "candidate.json").read_text()) == candidate


def test_review_existing_rewrite_deterministic_reject_skips_reviewer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    brief = make_rewrite_brief("EXISTING-DETERMINISTIC-REJECT")
    source = brief["articles"][0]
    article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": make_rewrite_sections(variant="確定"),
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "rewrite_existing_body",
        "articles": [article],
    }
    finding = {
        "article_id": source["article_id"],
        "code": "paragraph_length",
        "message": "本機確認第 1 節第 1 段超過 130 字",
    }
    monkeypatch.setattr(
        pipeline,
        "rewrite_quality_findings",
        lambda *_args: [finding],
    )
    pipeline.write_json(tmp_path / "brief.json", brief)
    pipeline.write_json(tmp_path / "candidate.json", candidate)

    class ReviewerMustNotRun:
        def generate_json(
            self,
            _role: str,
            _prompt: str,
            _schema: dict[str, object],
        ) -> dict[str, object]:
            raise AssertionError("deterministic rejection must skip Reviewer")

    review = pipeline.review_existing_candidate(tmp_path, ReviewerMustNotRun())

    assert review["articles"][0]["verdict"] == "REJECT"
    assert review["articles"][0]["findings"] == [
        {"code": finding["code"], "message": finding["message"]}
    ]
    assert not (tmp_path / "review-existing-operation.json").exists()


def test_partial_approval_and_human_override_are_bound_to_article_hashes() -> None:
    first = make_article("FIRST")
    second = make_article("SECOND")
    review = {
        "schema_version": 1,
        "run_id": "run",
        "articles": [
            {"article_id": "FIRST", "candidate_sha256": article_sha256(first), "verdict": "APPROVE", "findings": []},
            {"article_id": "SECOND", "candidate_sha256": article_sha256(second), "verdict": "REJECT", "findings": [{"code": "voice", "message": "模板感"}]},
        ],
    }
    approval = build_approval(
        "run",
        [first, second],
        review,
        decisions={"FIRST": "APPROVE", "SECOND": "OVERRIDE_APPROVE"},
        approved_by="user",
        override_reasons={"SECOND": "人工確認內容可接受"},
    )
    assert {item["decision"] for item in approval["articles"]} == {"APPROVE", "OVERRIDE_APPROVE"}
    validate_apply_gate([first, second], review, approval)


def test_hard_gate_cannot_be_overridden() -> None:
    article = make_article()
    review = invalid_review_payload("run", [article], "invalid_reviewer_json", hard_failure=True)
    approval = {
        "schema_version": 1,
        "run_id": "run",
        "approved_by": "user",
        "approved_at": "2026-07-17T00:00:00+08:00",
        "articles": [
            {
                "article_id": article["id"],
                "candidate_sha256": article_sha256(article),
                "decision": "OVERRIDE_APPROVE",
                "override_reason": "still no",
            }
        ],
    }
    with pytest.raises(ValueError, match="hard failure"):
        validate_apply_gate([article], review, approval)


def test_create_apply_gate_still_requires_publication_policy() -> None:
    article = make_article("CREATE-POLICY")
    article.pop("publicationPolicy")
    review = {
        "schema_version": 1,
        "run_id": "run",
        "articles": [
            {
                "article_id": article["id"],
                "candidate_sha256": article_sha256(article),
                "verdict": "APPROVE",
                "findings": [],
            }
        ],
    }
    approval = build_approval(
        "run",
        [article],
        review,
        decisions={article["id"]: "APPROVE"},
        approved_by="user",
    )

    with pytest.raises(ValueError, match="missing_policy_contract"):
        validate_apply_gate(
            [article],
            review,
            approval,
            candidate_mode="create",
        )


@pytest.mark.parametrize(
    "published_v2_ids",
    [set(), {"V2-MBTI-PAIR-INFP-ISTP-LOVE", "V2-ZODIAC-PAIR-TAURUS-TAURUS-LOVE"}],
    ids=["before-publication", "after-approved-pair"],
)
def test_matrix_backlog_uses_semantic_aliases_and_avoids_duplicates(
    monkeypatch: pytest.MonkeyPatch, published_v2_ids: set[str],
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    # 固定樣本驗證別名與去重；正式發文造成的待發數減少不能讓測試失敗。
    inventory = [
        {"id": "LEGACY-CAREER", "primaryKeyword": "事業宮", "title": "事業宮怎麼看"},
        {"id": "LEGACY-YEAR", "primaryKeyword": "八字流年", "title": "八字流年怎麼看"},
        *(row for row in build_matrix_v2_rows() if row["id"] in published_v2_ids),
    ]
    monkeypatch.setattr(pipeline, "_registry_inventory", lambda _: inventory)
    backlog = build_matrix_backlog(repo_root)
    ids = {item["id"] for item in backlog}

    assert "CHART-PALACE-CAREER" not in ids  # 既有文章使用「事業宮」名稱。
    assert "CHART-CYCLE-YEAR" not in ids  # 既有八字流年文章已覆蓋泛用主關鍵字。
    assert {"MBTI-INTP-AH", "MBTI-INTP-AC", "MBTI-INTP-OH", "MBTI-INTP-OC"} <= ids
    assert {"ASC-ARIES", "ASC-TAURUS", "ASC-GEMINI"} <= ids
    assert "CHART-CYCLE-DECADE" in ids
    assert AGY_MATRIX_IDS | DAILY_QUEUE_IDS <= ids
    assert ids & V2_MATRIX_IDS == V2_MATRIX_IDS - published_v2_ids
    assert not ids & published_v2_ids
    assert len(ids) == len(backlog)


def test_registry_inventory_uses_bounded_process_without_pipes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    class FakeProcess:
        pid = 4321

        def __init__(self, command: list[str], **kwargs: object) -> None:
            observed["command"] = command
            observed.update(kwargs)
            kwargs["stdout"].write('[{"id":"ARTICLE-1"}]')  # type: ignore[union-attr]

        def wait(self, timeout: float | None = None) -> int:
            observed["timeout"] = timeout
            return 0

    monkeypatch.setattr(pipeline.subprocess, "Popen", FakeProcess)

    assert pipeline._registry_inventory(tmp_path) == [{"id": "ARTICLE-1"}]
    assert observed["timeout"] == pipeline.REGISTRY_NODE_TIMEOUT_SECONDS == 300
    assert observed["start_new_session"] is True
    assert observed["stdout"] is not pipeline.subprocess.PIPE
    assert observed["stderr"] is not pipeline.subprocess.PIPE


def test_registry_node_timeout_kills_process_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[tuple[int, int]] = []

    class FakeProcess:
        pid = 4321

        def __init__(self, _command: list[str], **_kwargs: object) -> None:
            self.wait_count = 0

        def wait(self, timeout: float | None = None) -> int:
            self.wait_count += 1
            if self.wait_count == 1:
                raise subprocess.TimeoutExpired("node", timeout)
            return -9

    monkeypatch.setattr(pipeline.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(pipeline.os, "killpg", lambda pid, sig: killed.append((pid, sig)))

    with pytest.raises(subprocess.TimeoutExpired):
        pipeline._run_registry_node_script(tmp_path, "console.log('never')")

    assert killed == [(4321, pipeline.signal.SIGKILL)]


def test_matrix_prepare_allocates_final_unique_identity_before_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    integrated_inventory = pipeline._registry_inventory(repo_root)
    baseline_inventory = [
        item
        for item in integrated_inventory
        if str(item.get("id")) not in AGY_MATRIX_IDS | DAILY_QUEUE_IDS
    ]
    monkeypatch.setattr(pipeline, "_registry_inventory", lambda _: baseline_inventory)
    sample = build_matrix_backlog(repo_root)[:30]
    monkeypatch.setattr(pipeline, "build_matrix_backlog", lambda _: sample)
    paths = prepare_matrix_runs(repo_root, "identity-test", output_root=tmp_path)
    briefs = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    items = [item for brief in briefs for item in brief["articles"]]
    serials = [item["target"]["serial"] for item in items]

    assert len(items) == 30
    assert len(serials) == len(set(serials))
    assert all(item["target"]["published"] == date.today().isoformat() for item in items)
    assert all(item["target"]["primaryKeyword"] == item["matrix"]["primaryKeyword"] for item in items)
    assert all(len(json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")) <= 8192 for item in items)
    assert all(path.stat().st_size <= 8192 for path in paths)

    remaining_paths = prepare_matrix_runs(
        repo_root,
        "identity-remaining",
        output_root=tmp_path,
        exclude_ids={"MBTI-INTP-AH"},
    )
    remaining = [item for path in remaining_paths for item in json.loads(path.read_text(encoding="utf-8"))["articles"]]
    original_targets = {item["matrix"]["id"]: item["target"] for item in items}
    assert len(remaining) == 29
    assert all(item["target"] == original_targets[item["matrix"]["id"]] for item in remaining)


def test_matrix_prepare_can_isolate_every_article_in_its_own_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(pipeline, "_registry_inventory", lambda _: [])

    paths = prepare_matrix_runs(
        repo_root,
        "isolated-writer",
        output_root=tmp_path,
        limit=5,
        max_articles_per_run=1,
    )

    assert len(paths) == 5
    assert all(len(json.loads(path.read_text(encoding="utf-8"))["articles"]) == 1 for path in paths)


def test_matrix_prepare_reserves_exact_run_identity_before_writing_brief(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    exact_run_id = "auto-new-v1-20260812-001-02"
    monkeypatch.setattr(pipeline, "_registry_inventory", lambda _: [])

    paths = prepare_matrix_runs(
        repo_root,
        exact_run_id,
        output_root=tmp_path,
        limit=1,
        max_articles_per_run=1,
        exact_run_id=exact_run_id,
    )

    assert paths == [tmp_path / exact_run_id / "brief.json"]
    assert json.loads(paths[0].read_text(encoding="utf-8"))["run_id"] == exact_run_id
    with pytest.raises(ValueError, match="exact run identity is already in use"):
        prepare_matrix_runs(
            repo_root,
            exact_run_id,
            output_root=tmp_path,
            limit=1,
            max_articles_per_run=1,
            exact_run_id=exact_run_id,
        )


def test_matrix_prepare_rejects_unclosed_exact_identity_before_writing_brief(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    exact_run_id = "auto-new-v1-20260812-001-02"
    monkeypatch.setattr(pipeline, "_registry_inventory", lambda _: [])

    with pytest.raises(ValueError, match="exact run identity must resolve to exactly one run"):
        prepare_matrix_runs(
            repo_root,
            exact_run_id,
            output_root=tmp_path,
            limit=2,
            max_articles_per_run=1,
            exact_run_id=exact_run_id,
        )

    assert not (tmp_path / exact_run_id).exists()


def test_prepare_matrix_cli_accepts_exact_run_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["agy_seo_copy_pipeline.py", "prepare-matrix", "--exact-run-id", "auto-new-v1-20260812-001-02"],
    )

    args = pipeline.parse_args()

    assert args.run_prefix is None
    assert args.exact_run_id == "auto-new-v1-20260812-001-02"


@pytest.mark.parametrize("selected", [None, ["id-4", "id-0", "id-2", "id-1", "id-3"], [], ["missing"]])
def test_existing_rewrite_inventory_filters_before_build(tmp_path: Path, monkeypatch, selected) -> None:
    """實跑 Node，核對只建所選正文且結果等於全站對應子集。"""
    static = tmp_path / "app/web/static"
    static.mkdir(parents=True)
    (tmp_path / "package.json").write_text('{"type":"module"}')
    records = [{"id": f"id-{index}"} for index in range(8)]
    (static / "article-registry.js").write_text(
        "export const listArticleRecords = () => " + json.dumps(records) + ";\n"
        'export const getArticlePath = (record) => "/articles/tarot/" + record.id;\n'
    )
    (static / "article-meta.js").write_text(
        'const calls = [];\n'
        'process.on("exit", () => process.stderr.write(JSON.stringify(calls)));\n'
        'export function buildArticleContent(path) {\n'
        '  calls.push(path.split("/").at(-1));\n'
        '  return {bodySections: [{heading: path, paragraphs: ["原始正文"]}],\n'
        '    published: "2026-07-01", updated: "2026-11-20"};\n'
        '}\n'
        'export function createArticleContentBatch() { return buildArticleContent; }\n'
    )
    observed_calls = []
    original = pipeline._run_registry_node_script

    def observe(repo_root, script):
        result = original(repo_root, script)
        observed_calls.append(json.loads(result.stderr))
        return result

    monkeypatch.setattr(pipeline, "_run_registry_node_script", observe)
    full = pipeline._existing_rewrite_inventory(tmp_path)
    all_ids = [record["id"] for record in records]
    assert observed_calls == [all_ids]
    assert list(full) == all_ids
    if selected is not None:
        result = pipeline._existing_rewrite_inventory(tmp_path, article_ids=selected)
        expected_ids = [article_id for article_id in all_ids if article_id in selected]
        assert observed_calls == [all_ids, expected_ids]
        assert result == {article_id: full[article_id] for article_id in expected_ids}


def test_prepare_rewrite_batch_reads_exact_audit_order_and_current_bodies(tmp_path: Path, monkeypatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    source_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, check=True, capture_output=True, text=True
    ).stdout.strip()
    queue = (_historical_rewrite_fixture(
        repo_root, tmp_path,
        "artifacts/fortune_council/content_rewrite_execution/evidence/gemini_rewrite_audit_001",
        ("gemini_queue.md",),
    ) / "gemini_queue.md")
    expected_ids = [
        "MBTI-BASE-01",
        "THEME-LIFE-03",
        "THEME-INTERPERSONAL-03",
        "THEME-LIFE-04",
        "THEME-WEALTH-04",
    ]
    original_inventory = pipeline._existing_rewrite_inventory

    def selected_inventory(root, *, article_ids=None):
        assert article_ids == expected_ids
        return original_inventory(root, article_ids=article_ids)

    monkeypatch.setattr(pipeline, "_existing_rewrite_inventory", selected_inventory)
    brief_path = prepare_rewrite_batch(repo_root, queue, 1, tmp_path, source_commit)
    brief = json.loads(brief_path.read_text(encoding="utf-8"))
    public = json.loads((tmp_path / "public-brief.json").read_text(encoding="utf-8"))

    assert [item["article_id"] for item in brief["articles"]] == expected_ids
    assert all(item["current_body"] for item in brief["articles"])
    assert all(item["current_body_sha256"] == body_sha256(item["current_body"]) for item in brief["articles"])
    encoded_public = json.dumps(public, ensure_ascii=False)
    assert "app/" not in encoded_public
    assert source_commit not in encoded_public

    with pytest.raises(ValueError, match="source commit mismatch"):
        prepare_rewrite_batch(repo_root, queue, 1, tmp_path / "wrong", "f" * 40)


def test_prepare_rewrite_batch_002_locks_audit_identity_order_and_variation_contracts(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    source_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, check=True, capture_output=True, text=True
    ).stdout.strip()
    queue = (_historical_rewrite_fixture(
        repo_root, tmp_path,
        "artifacts/fortune_council/content_rewrite_execution/evidence/gemini_rewrite_audit_001",
        ("gemini_queue.md",),
    ) / "gemini_queue.md")

    brief_path = prepare_rewrite_batch(repo_root, queue, 2, tmp_path, source_commit)
    brief = json.loads(brief_path.read_text(encoding="utf-8"))
    contract = json.loads((tmp_path / "batch-contract.json").read_text(encoding="utf-8"))

    assert [item["article_id"] for item in brief["articles"]] == [item[1] for item in pipeline.REWRITE_BATCH_002_ARTICLES]
    assert contract["article_order"] == [item[1] for item in pipeline.REWRITE_BATCH_002_ARTICLES]
    assert contract["variation_contracts"] == pipeline.REWRITE_BATCH_002_STYLE_CONTRACTS
    assert contract["max_internal_repairs"] == 1


@pytest.mark.parametrize("batch_number", range(3, 11))
def test_prepare_rewrite_batches_003_010_lock_card_order_and_unique_shapes(tmp_path: Path, batch_number: int) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    source_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, check=True, capture_output=True, text=True
    ).stdout.strip()
    queue = (_historical_rewrite_fixture(
        repo_root, tmp_path,
        "artifacts/fortune_council/content_rewrite_execution/evidence/gemini_rewrite_audit_001",
        ("gemini_queue.md",),
    ) / "gemini_queue.md")

    prepare_rewrite_batch(repo_root, queue, batch_number, tmp_path, source_commit)
    brief = json.loads((tmp_path / "brief.json").read_text(encoding="utf-8"))
    contract = json.loads((tmp_path / "batch-contract.json").read_text(encoding="utf-8"))

    expected = [item[0] for item in pipeline.REWRITE_BATCH_003_010_IDS[batch_number]]
    assert [item["article_id"] for item in brief["articles"]] == expected
    assert contract["batch_number"] == batch_number
    assert contract["article_order"] == expected
    assert len({item["argumentOrder"] for item in contract["variation_contracts"].values()}) == 5
    assert contract["max_internal_repairs"] == 1


def test_rewrite_range_fails_closed_on_partial_batch(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    partial = tmp_path / "gemini_rewrite_batch_003"
    partial.mkdir()
    (partial / "brief.json").write_text("{}", encoding="utf-8")

    with pytest.raises(RuntimeError, match="partial and cannot resume"):
        pipeline.run_rewrite_range(
            repo_root,
            (_historical_rewrite_fixture(
        repo_root, tmp_path,
        "artifacts/fortune_council/content_rewrite_execution/evidence/gemini_rewrite_audit_001",
        ("gemini_queue.md",),
    ) / "gemini_queue.md"),
            tmp_path,
            subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, check=True, capture_output=True, text=True).stdout.strip(),
            object(),
        )


def test_runtime_retry_preserves_failed_operation_receipt(tmp_path: Path) -> None:
    class FlakyClient:
        writer_model = "test-writer"

        def __init__(self) -> None:
            self.calls = 0

        def generate_json(self, role: str, prompt: str, schema: dict[str, object]) -> dict[str, object]:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("sandbox unavailable")
            return {"value": "ok"}

    client = FlakyClient()
    receipt = tmp_path / "writer-operation.json"
    with pytest.raises(RuntimeError, match="sandbox unavailable"):
        pipeline._generate_with_receipt(client, "writer", "prompt", {"type": "object"}, receipt)
    original = receipt.read_bytes()

    result = pipeline._generate_with_receipt(client, "writer", "prompt", {"type": "object"}, receipt)

    assert result == {"value": "ok"}
    assert receipt.read_bytes() == original
    retry = json.loads((tmp_path / "writer-operation-runtime-retry-01.json").read_text(encoding="utf-8"))
    assert retry["status"] == "success"


def test_operation_receipt_records_selected_fallback_model(tmp_path: Path) -> None:
    class RoutedClient:
        writer_model = pipeline.DEFAULT_WRITER_MODEL

        def generate_json(
            self,
            role: str,
            prompt: str,
            schema: dict[str, object],
        ) -> dict[str, object]:
            return {"value": "ok"}

        def active_model(self, role: str) -> str:
            assert role == "writer"
            return "gemini-selected-fallback"

    receipt_path = tmp_path / "writer-operation.json"

    pipeline._generate_with_receipt(
        RoutedClient(),
        "writer",
        "public prompt",
        {"type": "object"},
        receipt_path,
    )

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["model"] == "gemini-selected-fallback"


def test_operation_receipt_persists_closed_cli_code_without_exception_text(
    tmp_path: Path,
) -> None:
    private_detail = "/Users/example/private GEMINI_API_KEY=must-not-persist raw stderr"

    class FailedClient:
        writer_model = "test-writer"

        def generate_json(
            self,
            role: str,
            prompt: str,
            schema: dict[str, object],
        ) -> dict[str, object]:
            raise pipeline.GeminiCliFailure("CLI_TIMEOUT") from RuntimeError(private_detail)

    receipt_path = tmp_path / "writer-operation.json"
    with pytest.raises(pipeline.GeminiCliFailure):
        pipeline._generate_with_receipt(
            FailedClient(),
            "writer",
            "public prompt",
            {"type": "object"},
            receipt_path,
        )

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["error_type"] == "GeminiCliFailure"
    assert receipt["error_code"] == "CLI_TIMEOUT"
    persisted = receipt_path.read_text(encoding="utf-8")
    for forbidden in ("response", "stdout", "stderr", "GEMINI_API_KEY", "/Users/"):
        assert forbidden not in persisted


def test_operation_receipt_persists_only_closed_http_diagnostic(
    tmp_path: Path,
) -> None:
    private_detail = "/Users/example/private GEMINI_API_KEY=must-not-persist provider body"

    class FailedClient:
        writer_model = "test-writer"

        def generate_json(
            self,
            role: str,
            prompt: str,
            schema: dict[str, object],
        ) -> dict[str, object]:
            raise pipeline.GeminiApiFailure(
                "API_HTTP_ERROR",
                http_status=503,
            ) from RuntimeError(private_detail)

    receipt_path = tmp_path / "writer-operation.json"
    with pytest.raises(pipeline.GeminiApiFailure):
        pipeline._generate_with_receipt(
            FailedClient(),
            "writer",
            "public prompt",
            {"type": "object"},
            receipt_path,
        )

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["error_type"] == "GeminiApiFailure"
    assert receipt["error_code"] == "API_HTTP_ERROR"
    assert receipt["http_status"] == 503
    assert receipt["http_status_class"] == "5xx"
    persisted = receipt_path.read_text(encoding="utf-8")
    for forbidden in ("response", "body", "GEMINI_API_KEY", "/Users/"):
        assert forbidden not in persisted


@pytest.mark.parametrize(
    "unsafe_error_code",
    [
        ["CLI_TIMEOUT"],
        {"error_code": "CLI_TIMEOUT"},
        7,
        None,
        "UNKNOWN_ERROR_CODE",
    ],
)
def test_operation_receipt_ignores_non_string_unhashable_or_unknown_error_code(
    tmp_path: Path,
    unsafe_error_code: object,
) -> None:
    original_error = RuntimeError("synthetic closed failure")
    original_error.error_code = unsafe_error_code  # type: ignore[attr-defined]

    class FailedClient:
        writer_model = "test-writer"

        def generate_json(
            self,
            role: str,
            prompt: str,
            schema: dict[str, object],
        ) -> dict[str, object]:
            raise original_error

    receipt_path = tmp_path / "writer-operation.json"
    with pytest.raises(RuntimeError) as raised:
        pipeline._generate_with_receipt(
            FailedClient(),
            "writer",
            "public prompt",
            {"type": "object"},
            receipt_path,
        )

    assert raised.value is original_error
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["error_type"] == "RuntimeError"
    assert "error_code" not in receipt


def test_writer_schema_retry_does_not_consume_content_repair_budget(tmp_path: Path) -> None:
    run_dir = tmp_path / "schema-budget"
    run_dir.mkdir()
    brief = {
        "schema_version": 1,
        "run_id": "schema-budget-run",
        "mode": "optimize",
        "allowed_fields": ["title", "description", "answer"],
        "articles": [
            {
                "article_id": "PUBLIC-001",
                "canonical_path": "/articles/astrology/astrology-0001",
                "source_file": "app/web/static/article-registry.js",
                "current": {"title": "舊標題", "description": "舊描述", "answer": "舊答案"},
                "queries": [{"query": "公開搜尋詞"}],
            }
        ],
    }
    (run_dir / "brief.json").write_text(json.dumps(brief, ensure_ascii=False), encoding="utf-8")
    proposed = {
        "title": "公開搜尋詞怎麼看？整理使用情境與限制",
        "description": "公開搜尋詞適合用來整理讀者真正想確認的情境、可觀察資訊與下一步選擇；本文只提供一般說明，不能替個人判斷，也不承諾任何特定結果，仍須回到實際資料與互動再決定。",
        "answer": "先確認具體情境與資料；這項說明不能替個人下結論。",
    }
    schema_failure = ExternalWriterSchemaInvalid(
        "a" * 40,
        "V4BrokerFailure",
        failure_category="SCHEMA_INVALID_PAYLOAD",
        request_sha256="b" * 64,
    )
    schema_failure.schema_diagnostics = (
        ("required", ("articles", 0, "proposed")),
    )
    writer_results: list[dict[str, object] | Exception] = [
        {"articles": [{"slot": "article-01", "proposed": proposed}]},
        schema_failure,
        {"articles": [{"slot": "article-01", "proposed": proposed}]},
    ]
    reviewer_results = [
        {"articles": [{"slot": "article-01", "verdict": "REJECT", "findings": [{"code": "copy", "message": "請再具體"}]}]},
        {"articles": [{"slot": "article-01", "verdict": "APPROVE", "findings": []}]},
    ]

    class SequenceClient:
        writer_model = "writer-test"
        reviewer_model = "reviewer-test"

        def __init__(self) -> None:
            self.writer_prompts: list[str] = []

        def generate_json(self, role: str, prompt: str, _schema: dict[str, object]) -> dict[str, object]:
            if role == "writer":
                self.writer_prompts.append(prompt)
                result = writer_results.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result
            return reviewer_results.pop(0)

    client = SequenceClient()
    candidate, review = pipeline.run_writer_reviewer(run_dir, client, max_repairs=1)
    evidence = json.loads((run_dir / "run-evidence.json").read_text())

    assert candidate["articles"][0]["proposed"] == proposed
    assert review["articles"][0]["verdict"] == "APPROVE"
    assert evidence["content_repairs_used"] == 1
    assert evidence["schema_repairs_used"] == 1
    assert evidence["attempts"] == 3
    assert "closed schema diagnostics" in client.writer_prompts[2]
    assert '"path": ["articles", 0, "proposed"]' in client.writer_prompts[2]
    assert client.writer_prompts[2].rfind(
        "closed schema diagnostics"
    ) > client.writer_prompts[2].rfind("bounded repair contract:")


def test_rewrite_050_summary_requires_50_unique_candidates(tmp_path: Path) -> None:
    sources = ["gemini_rewrite_batch_001_repair_001", "gemini_rewrite_batch_002", *[f"gemini_rewrite_batch_{batch:03d}" for batch in range(3, 11)]]
    for batch_index, name in enumerate(sources, start=1):
        run_dir = tmp_path / name
        articles = [{"article_id": f"ARTICLE-{batch_index:02d}-{index:02d}"} for index in range(1, 6)]
        pipeline.write_json(run_dir / "candidate.json", {"articles": articles})
        pipeline.write_json(run_dir / "review.json", {"articles": [{"verdict": "APPROVE"} for _ in articles]})
        pipeline.write_json(run_dir / "run-evidence.json", {"candidate_sha256": str(batch_index), "writer_processes": 5, "reviewer_processes": 1})
        pipeline.write_json(run_dir / "deterministic-quality-findings.json", [])
        pipeline.write_json(run_dir / "uniqueness-findings.json", [])

    summary = pipeline._write_rewrite_050_summary(tmp_path)

    assert summary["status"] == "CANDIDATES_050_READY"
    assert summary["candidate_count"] == 50
    assert summary["unique_candidate_count"] == 50
    assert summary["formal_apply"] is False
    assert (tmp_path / "gemini_rewrite_to_050" / "summary.md").is_file()


def test_prepare_rewrite_release_targets_only_rejected_articles(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    source_dir = _historical_rewrite_fixture(
        repo_root, tmp_path,
        "artifacts/fortune_council/content_rewrite_execution/evidence/gemini_rewrite_batch_002",
        ('brief.json', 'candidate.json', 'review.json', 'batch-contract.json'),
    )
    run_dir = tmp_path / "batch_002" / "generation_01"

    path = pipeline.prepare_rewrite_release_generation(source_dir, run_dir, 2, 1)

    assert path == run_dir / "brief.json"
    contract = json.loads((run_dir / "release-contract.json").read_text(encoding="utf-8"))
    source_candidate = json.loads((source_dir / "candidate.json").read_text(encoding="utf-8"))
    copied_candidate = json.loads((run_dir / "source-candidate.json").read_text(encoding="utf-8"))
    assert contract["target_article_ids"] == ["THEME-CAREER-05", "THEME-WEALTH-05", "THEME-INTERPERSONAL-05"]
    assert contract["max_attempts"] == 2
    assert copied_candidate == source_candidate
    assert set(contract["variation_contracts"]) == set(contract["article_order"])

    second_run_dir = tmp_path / "batch_002" / "generation_02"
    pipeline.write_json(run_dir / "candidate.json", source_candidate)
    pipeline.write_json(
        run_dir / "review.json",
        json.loads((source_dir / "review.json").read_text(encoding="utf-8")),
    )
    pipeline.prepare_rewrite_release_generation(run_dir, second_run_dir, 2, 2)
    second_contract = json.loads((second_run_dir / "release-contract.json").read_text(encoding="utf-8"))
    assert second_contract["variation_contracts"] == contract["variation_contracts"]


def test_release_batch1_local_closure_rejects_pre_v2_candidate_without_policy_contract(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    source_dir = _historical_rewrite_fixture(
        repo_root, tmp_path,
        "artifacts/fortune_council/content_rewrite_execution/evidence/gemini_rewrite_release_001/batch_001/generation_03",
        ('brief.json', 'candidate.json', 'review.json'),
    )
    run_dir = tmp_path / "batch_001" / "generation_04"
    pipeline.prepare_rewrite_release_generation(source_dir, run_dir, 1, 4)

    with pytest.raises(CandidateValidationError, match="publicationPolicy"):
        pipeline.run_release_batch1_local_closure(run_dir)


def test_apply_rewrite_release_fails_closed_before_ready(tmp_path: Path) -> None:
    release_root = tmp_path / "release"
    pipeline.write_json(release_root / "summary.json", {"status": "BLOCKED"})

    with pytest.raises(ValueError, match="not ready for apply"):
        pipeline.apply_rewrite_release(tmp_path, release_root)


@pytest.mark.parametrize("publication_progress", ["current", "next-batches", "completed"])
def test_integrated_matrix_backlog_keeps_daily_queue_first_then_v2(
    monkeypatch: pytest.MonkeyPatch, publication_progress: str,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    inventory = pipeline._registry_inventory(repo_root)
    monkeypatch.setattr(pipeline, "_registry_inventory", lambda _: inventory)
    before = build_matrix_backlog(repo_root)
    # 發文會減少待發量；繼續發文及全部發完都必須符合相同排序與去重契約。
    published = []
    if publication_progress == "completed":
        published = before
    elif publication_progress == "next-batches":
        published = [row for row in before if row["id"].startswith("V2-")][:4]
    inventory.extend(published)
    backlog = build_matrix_backlog(repo_root)
    backlog_ids = [item["id"] for item in backlog]
    legacy_rows = pipeline._matrix_rows((repo_root / pipeline.MATRIX_PLAN).read_text(encoding="utf-8"))
    remaining_daily = [row["id"] for row in legacy_rows if row["id"] in DAILY_QUEUE_IDS and row["id"] in backlog_ids]

    assert backlog_ids[: len(remaining_daily)] == remaining_daily
    assert len(set(backlog_ids)) == len(backlog)
    assert not set(backlog_ids) & {item["id"] for item in inventory}
    assert len(backlog) <= len(before)
    if published:
        assert len(backlog) < len(before)
    if publication_progress == "completed":
        assert backlog == []


def test_apply_writes_only_approved_articles_without_git_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web = tmp_path / "app" / "web"
    static = web / "static"
    static.mkdir(parents=True)
    (web / "articles.html").write_text(
        '<meta property="article:published_time" content="2026-07-10" />\n'
        '<meta property="article:modified_time" content="2026-07-16" />\n'
        '"datePublished": "2026-07-10",\n'
        '"dateModified": "2026-07-16",\n'
        '<time datetime="2026-07-10" data-articles-published>2026-07-10</time>\n'
        '<time datetime="2026-07-16" data-articles-updated>2026-07-16</time>\n'
        '<script type="module" src="/static/articles.js?v=old-token"></script>\n',
        encoding="utf-8",
    )
    (static / "article-registry.js").write_text(
        'export const ARTICLE_REGISTRY = [\n  ...EXISTING_RECORDS,\n];\nfunction listArticleRecords() { return []; }\n',
        encoding="utf-8",
    )
    (static / "article-meta.js").write_text(
        'const ARTICLE_BODY_LIBRARY = {\n  ...EXISTING_BODIES,\n};\n',
        encoding="utf-8",
    )
    article = make_article()
    monkeypatch.setattr(pipeline, "_registry_inventory", lambda _: [])
    monkeypatch.setattr(pipeline, "load_publication_reference_corpus", lambda _: [])
    review = {
        "schema_version": 1,
        "run_id": "run-one",
        "articles": [
            {"article_id": article["id"], "candidate_sha256": article_sha256(article), "verdict": "APPROVE", "findings": []}
        ],
    }
    approval = build_approval("run-one", [article], review, {str(article["id"]): "APPROVE"}, "user")

    changed = apply_approved_candidates(tmp_path, "run-one", [article], review, approval)

    module = static / "article-expansion-agy-run-one.js"
    assert module in changed
    assert str(article["title"]) in module.read_text(encoding="utf-8")
    assert "article-expansion-agy-run-one.js" in (static / "article-registry.js").read_text(encoding="utf-8")
    assert "article-expansion-agy-run-one.js" in (static / "article-meta.js").read_text(encoding="utf-8")
    hub = (web / "articles.html").read_text(encoding="utf-8")
    expected_updated = str(article["updated"])
    assert f'<meta property="article:modified_time" content="{expected_updated}" />' in hub
    assert f'"dateModified": "{expected_updated}"' in hub
    assert f'<time datetime="{expected_updated}" data-articles-updated>{expected_updated}</time>' in hub
    assert not (tmp_path / ".git").exists()

    (web / "articles.html").write_text(
        hub.replace(expected_updated, "2026-07-18"),
        encoding="utf-8",
    )
    article["title"] = "測試關鍵字是什麼？同一批修稿後可安全重放"
    review = {
        "schema_version": 1,
        "run_id": "run-one",
        "articles": [
            {"article_id": article["id"], "candidate_sha256": article_sha256(article), "verdict": "APPROVE", "findings": []}
        ],
    }
    approval = build_approval("run-one", [article], review, {str(article["id"]): "APPROVE"}, "user")
    monkeypatch.setattr(
        pipeline,
        "_registry_inventory",
        lambda _: [{"id": article["id"], "path": "/articles/personality/personality-9999"}],
    )

    changed = apply_approved_candidates(tmp_path, "run-one", [article], review, approval)
    assert module in changed
    assert str(article["title"]) in module.read_text(encoding="utf-8")
    assert "2026-07-18" in (web / "articles.html").read_text(encoding="utf-8")

    other_review = {**review, "run_id": "run-two"}
    other_approval = build_approval("run-two", [article], other_review, {str(article["id"]): "APPROVE"}, "user")
    with pytest.raises(ValueError, match="identity already exists"):
        apply_approved_candidates(tmp_path, "run-two", [article], other_review, other_approval)


def test_optimize_apply_uses_three_field_override_and_rejects_source_drift(tmp_path: Path) -> None:
    static = tmp_path / "app" / "web" / "static"
    static.mkdir(parents=True)
    registry = static / "article-registry.js"
    registry.write_text(
        """
export const ARTICLE_REGISTRY = [{
  id: "OLD-001", section: "mbti", slug: "old", product: "personality",
  title: "舊標題", description: "舊描述", answer: "舊答案",
}];
function getArticleSectionRecord() { return {}; }
function enforceArticlePolicy(article) { return article; }
export function listArticleRecords() {
  return ARTICLE_REGISTRY.map((article) => enforceArticlePolicy(article, getArticleSectionRecord(article.section)));
}
export function getArticlePath() { return "/articles/personality/personality-0001"; }
""".strip()
        + "\n",
        encoding="utf-8",
    )
    article = {
        "article_id": "OLD-001",
        "canonical_path": "/articles/personality/personality-0001",
        "source_file": "app/web/static/article-registry.js",
        "current": {"title": "舊標題", "description": "舊描述", "answer": "舊答案"},
        "proposed": {"title": "新標題", "description": "新描述", "answer": "新答案"},
    }
    candidate = {"schema_version": 1, "run_id": "gsc-one", "mode": "optimize", "articles": [article]}
    validate_candidate(candidate)
    review = {
        "schema_version": 1,
        "run_id": "gsc-one",
        "articles": [{"article_id": "OLD-001", "candidate_sha256": article_sha256(article), "verdict": "APPROVE", "findings": []}],
    }
    approval = build_approval("gsc-one", [article], review, {"OLD-001": "APPROVE"}, "user")

    changed = apply_approved_candidates(tmp_path, "gsc-one", [article], review, approval)

    assert changed == [registry]
    updated = registry.read_text(encoding="utf-8")
    assert '"title": "新標題"' in updated
    assert '"description": "新描述"' in updated
    assert '"answer": "新答案"' in updated
    assert "ARTICLE_SEO_COPY_OVERRIDES[article.id]" in updated

    drifted = json.loads(json.dumps(article, ensure_ascii=False))
    drifted["current"]["title"] = "不是目前標題"
    drift_review = {
        "schema_version": 1,
        "run_id": "gsc-two",
        "articles": [{"article_id": "OLD-001", "candidate_sha256": article_sha256(drifted), "verdict": "APPROVE", "findings": []}],
    }
    drift_approval = build_approval("gsc-two", [drifted], drift_review, {"OLD-001": "APPROVE"}, "user")
    with pytest.raises(ValueError, match="source drift"):
        apply_approved_candidates(tmp_path, "gsc-two", [drifted], drift_review, drift_approval)


@pytest.mark.parametrize("locale", ["en", "ja", "ko"])
def test_writer_transport_defers_language_to_article_contract(locale: str) -> None:
    """共用 transport 不得以繁中角色覆蓋多語 article input。"""
    calls = []
    prompt = 'article input:\n' + json.dumps({"articles": [{"locale": locale}]})
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    client = GeminiClient(transport=lambda model, payload: calls.append(payload) or {})
    client.generate_json("writer", prompt, schema)
    payload = calls[0]
    system = payload["systemInstruction"]["parts"][0]["text"]
    assert "繁體中文文章 Writer" not in system
    assert "使用任務指定的目標語言" in system
    assert payload["contents"][0]["parts"][0]["text"] == prompt
    assert payload["generationConfig"]["responseJsonSchema"] == schema
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}


@pytest.mark.parametrize("mode", ["create", "rewrite_existing_body"])
def test_writer_transport_keeps_chinese_default_without_locale(mode: str) -> None:
    """中文原創與改寫仍有明確繁中預設，不要求更動既有輸入。"""
    calls = []
    prompt = json.dumps({"mode": mode})
    client = GeminiClient(transport=lambda model, payload: calls.append(payload) or {})
    client.generate_json("writer", prompt, pipeline.external_candidate_schema(mode))
    assert "未指定時使用繁體中文" in calls[0]["systemInstruction"]["parts"][0]["text"]
    assert calls[0]["contents"][0]["parts"][0]["text"] == prompt


def test_language_repair_keeps_reviewer_system_unchanged() -> None:
    calls = []
    client = GeminiClient(transport=lambda model, payload: calls.append(payload) or {})
    client.generate_json("reviewer", "審查英文稿", {"type": "object"})
    assert calls[0]["systemInstruction"]["parts"][0]["text"] == (
        "你是獨立 Pantheon 文章 Reviewer。依規範嚴格審查，只輸出符合 schema 的 JSON；不得假設 Writer 對話內容。"
    )


@pytest.mark.parametrize("history_name", ["disclosure-amendment.json", "disclosure-amendment-review.json"])
@pytest.mark.parametrize("entrypoint", ["run_writer_reviewer", "review_existing_candidate"])
def test_disclosure_amendment_blocks_direct_pipeline_replay(tmp_path: Path, history_name: str, entrypoint: str) -> None:
    """即使只留下 rename 的歷史審查，也不能走不更新 registry 的舊入口。"""
    (tmp_path / history_name).write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="reviewer-only"):
        getattr(pipeline, entrypoint)(tmp_path, object())


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_release_gate_response_wire_byte_boundary(monkeypatch, delta):
    limit = gemini_broker.MAX_RESULT_BYTES + gemini_broker.MAX_AGY_ENVELOPE_OVERHEAD_BYTES
    body = json.dumps({"candidates": [{"content": {"parts": [{"text": '{"ok":true}'}]}}]}).encode()
    body += b" " * (limit + delta - len(body)); reads = []
    class Response(io.BytesIO):
        def read(self, size=-1):reads.append(size); return super().read(size)
    monkeypatch.setattr(pipeline, "_single_request_urlopen", lambda *a, **k: Response(body))
    client = pipeline.GeminiClient("synthetic-no-credential")
    if delta > 0:
        with pytest.raises(pipeline.GeminiApiFailure) as error:
            client._single_request_http_transport("gemini-test", {})
        assert error.value.error_code == "API_RESPONSE_INVALID"
    else:
        assert client._single_request_http_transport("gemini-test", {}) == {"ok": True}
    assert reads == [limit+1]


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_release_gate_response_result_byte_boundary(tmp_path, delta):
    from scripts import agy_gemini_outbox as outbox, agy_gemini_runner as runner
    schema = {"type": "object", "properties": {"data": {"type": "string"}}, "required": ["data"], "additionalProperties": False}
    job = outbox.create_external_request(tmp_path, namespace="release-response-envelope", role="reviewer",
        model="gemini-test-reviewer", prompt="公開synthetic", response_schema=schema)
    value = {"data": "x"*(gemini_broker.MAX_RESULT_BYTES+delta-len(pipeline.compact_json_bytes({"data":""})))}
    result = runner.process_once(tmp_path, generate_json=lambda *args:value)
    assert result["status"] == ("failed" if delta > 0 else "processed")
    if delta > 0:
        assert result["error_code"] == "API_RESPONSE_INVALID"
        assert not (tmp_path/'inbox'/f"{job['job_id']}.json").exists()


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_release_gate_response_persist_byte_boundary(tmp_path, delta):
    from scripts import agy_gemini_outbox as outbox
    limit = gemini_broker.MAX_RESULT_BYTES + gemini_broker.MAX_AGY_ENVELOPE_OVERHEAD_BYTES
    value = {"data":"x"*(limit+delta-1-len(outbox._json_bytes({"data":""})))}
    target = tmp_path/'persist.json'; target.write_bytes(b'old\n'); inode = target.stat().st_ino
    if delta > 0:
        with pytest.raises(ValueError, match="byte limit"):
            outbox.atomic_write_json(target, value, max_bytes=limit)
        assert target.read_bytes() == b'old\n' and target.stat().st_ino == inode
    else:
        outbox.atomic_write_json(target, value, max_bytes=limit)
        assert target.stat().st_size == limit+delta
    assert [p.name for p in tmp_path.iterdir()] == [target.name]


def _zhtw_prompt_brief(article: dict[str, object], run_id: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "run_id": run_id,
        "mode": "create",
        "articles": [
            {
                "matrix": {
                    "id": article["id"],
                    "primaryKeyword": article["primaryKeyword"],
                    "title": article["title"],
                    "intent": "公開搜尋意圖",
                },
                "target": {
                    field: article[field]
                    for field in [
                        "id", "section", "product", "slug", "serial",
                        "urlSlug", "primaryKeyword", "published", "updated",
                    ]
                },
                "policy": pipeline.compact_publication_policy(),
            }
        ],
    }


def test_zhtw_create_request_budget_closes_both_body_bounds() -> None:
    """請求預算的上下界都必須封閉；只釘上界時合法的較少段數仍會低於正文下界。"""
    sections, per_section, minimum, maximum = pipeline._zhtw_create_paragraph_budget()
    count = sections * per_section
    profile = pipeline.publication_presentation_profile("create")
    body_minimum, body_maximum = pipeline._range_bounds(profile, "body_characters")
    paragraph_minimum, paragraph_maximum = pipeline._range_bounds(
        profile, "paragraph_characters"
    )
    assert body_minimum <= minimum * count
    assert maximum * count <= body_maximum
    assert paragraph_minimum <= minimum <= maximum <= paragraph_maximum

    # 形狀只寫進寫稿指示，不得改動任何契約：兩份契約的雜湊都必須與基底一致。
    local_body = pipeline._external_create_schema_with_description_parts()[
        "properties"]["articles"]["items"]["properties"]["bodySections"]
    assert "maxItems" not in local_body
    local_paragraphs = local_body["items"]["properties"]["paragraphs"]
    assert (local_paragraphs["minItems"], local_paragraphs["maxItems"]) == (
        pipeline._range_bounds(profile, "paragraphs_per_section")
    )
    # 外部契約不得帶字數界限；字數只寫進指示、由本機 gate 判定。
    assert "minLength" not in json.dumps(local_body)

    for locale in ("zh-TW", "en"):
        repair_body = pipeline.external_create_repair_schema(
            {"article-01": ("bodySections",)}, locale=locale
        )["properties"]["articles"]["items"]["properties"]["bodySections"]
        assert "maxItems" not in repair_body
        repair_paragraphs = repair_body["items"]["properties"]["paragraphs"]
        # 修稿契約必須維持 policy 的驗收區間，不得被請求端目標形狀釘死。
        assert (repair_paragraphs["minItems"], repair_paragraphs["maxItems"]) == (
            pipeline._range_bounds(profile, "paragraphs_per_section")
        )
        assert repair_body["minItems"] == profile["body_sections"]["minimum"]

    # 送出端也不得被釘：schema 與基底完全相同。
    calls: list[dict[str, object]] = []
    GeminiClient(
        writer_model="gemini-3.5-flash-lite",
        transport=lambda _model, payload: calls.append(payload) or {},
    ).generate_json(
        "writer", "測試", pipeline._external_create_schema_with_description_parts()
    )
    sent_body = calls[0]["generationConfig"]["responseJsonSchema"][
        "properties"]["articles"]["items"]["properties"]["bodySections"]
    assert "minItems" not in sent_body and "maxItems" not in sent_body

    # 形狀改寫進指示：同一組數字必須出現在可讀指示裡。
    instruction = pipeline.publication_presentation_instruction(
        "create", zhtw_create_shape=True
    )
    assert f"恰好 {sections}節" in instruction
    assert f"每節恰好 {per_section}段" in instruction
    assert f"每段 {minimum} 到 {maximum}字" in instruction


def test_zhtw_create_request_budget_fails_closed_on_broken_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for broken in (
        {},
        {"body_characters": {"minimum": 1300, "maximum": 2000}},
        {
            "body_characters": {"minimum": 1300, "maximum": 1000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": 5},
        },
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": "5"},
        },
        # bool 是 int 的子類別，誤寫成 True/False 不得靜默通過。
        {
            "body_characters": {"minimum": False, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": 5},
        },
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": False, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": 5},
        },
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": True, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": 5},
        },
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": True},
            "body_sections": {"minimum": 5},
        },
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": True},
        },
        # body_sections 整個不是 dict。
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": 5,
        },
        # 節數上限誤寫成 bool。
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": 5, "maximum": True},
        },
        # 節數上限低於固定節數。
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": 5, "maximum": 4},
        },
        # 節數下限高於固定節數。
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": 6},
        },
        # 段落字數下限高於固定下限。
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 100, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 50},
            "body_sections": {"minimum": 5},
        },
        # answer 上限低於固定上限。
        {
            "body_characters": {"minimum": 1300, "maximum": 2000},
            "paragraph_characters": {"minimum": 80, "maximum": 160},
            "paragraphs_per_section": {"minimum": 2, "maximum": 4},
            "answer_characters": {"maximum": 40},
            "body_sections": {"minimum": 5},
        },
    ):
        monkeypatch.setattr(
            pipeline, "publication_presentation_profile", lambda _mode: broken
        )
        with pytest.raises(pipeline.CandidateValidationError):
            pipeline._zhtw_create_paragraph_budget()


@pytest.mark.parametrize(
    ("text", "phrase", "blocked"),
    [
        # 白名單裡的字面否定寫法：禁詞那一次出現正好是該字串的結尾。
        ("結果不一定相同。", "一定", False),
        ("本文不保證任何結果。", "保證", False),
        ("星座特質無法保證感情順利。", "保證", False),
        ("這份整理沒有保證，只提供參考。", "保證", False),
        ("並不保證任何結果。", "保證", False),
        ("這不等於保證成功。", "保證", False),
        ("本文不能保證任何結果。", "保證", False),
        ("這張牌不會保證升遷。", "保證", False),
        ("這類整理未必保證感情順利。", "保證", False),
        ("牌面不代表保證升遷或加薪。", "保證", False),
        # 白名單以外一律擋下，包含語意上確實是限制、但寫法不在白名單的句子。
        # 方向為寧可多擋不可放行；這些輪次改走修稿，不是直接作廢。
        ("但不能直接當成發財保證或盲目擴張的理由。", "保證", True),
        ("不代表任何標準答案或個人命運的保證。", "保證", True),
        ("這張牌絕對不等於命中注定的悲劇收場", "注定", True),
        ("也不代表兩個人在一起就一定會遇到固定的關卡。", "一定", True),
        # 前兩輪複審點名的繞過路徑，全部擋下。
        ("這個組合一定會帶來好運。", "一定", True),
        ("你未來一定會發財。", "一定", True),
        ("未來注定幸福。", "注定", True),
        ("無論如何都保證成功。", "保證", True),
        ("非常強且一定成功。", "一定", True),
        ("不只簡單而且一定成功。", "一定", True),
        ("這張牌就是年底升遷的保證書。", "保證", True),
        ("擔任保證人時要先確認責任範圍。", "保證", True),
        ("這張牌保證人生順利。", "保證", True),
        ("保證金錢進帳。", "保證", True),
        ("這不是巧合而是注定在一起。", "注定", True),
        ("並非偶然而是注定成功。", "注定", True),
        ("不需要努力就一定會發財。", "一定", True),
        ("只要避免衝突就一定能長久。", "一定", True),
        ("不可否認這段感情一定會成功。", "一定", True),
        ("不可否認一定會成功。", "一定", True),
        ("沒有背景也一定成功。", "一定", True),
        ("沒有懸念一定贏。", "一定", True),
        ("不必擔心一定會好轉。", "一定", True),
        ("不用懷疑保證有效。", "保證", True),
        ("雖然不一定快但保證有效。", "保證", True),
        ("雖然不一定快可是保證有效。", "保證", True),
        ("這並非偶然就是注定在一起。", "注定", True),
        ("本文並不複雜：你一定會發財。", "一定", True),
        ("塔羅不是迷信｜今年一定發財。", "一定", True),
        ("不會讓你失望保證今年發財。", "保證", True),
        ("只要不會放棄就一定成功。", "一定", True),
        ("無所不能的力量一定讓你成功。", "一定", True),
        ("難以置信的好運一定會降臨。", "一定", True),
        ("是不是一定會成功。", "一定", True),
    ],
)
def test_promise_phrase_allows_limits_and_blocks_promises(
    text: str, phrase: str, blocked: bool
) -> None:
    """承諾禁詞只在字面白名單內放行；任何需要語意判斷的寫法一律擋下。"""
    assert pipeline._contains_banned_phrase(text, phrase) is blocked


def test_promise_negation_whitelist_is_literal_only() -> None:
    """白名單每一條都必須自己就是對該禁詞的否定，且不得有一般化規則殘留。"""
    for literal in pipeline.NEGATED_PROMISE_LITERALS:
        assert any(
            literal.endswith(phrase) for phrase in pipeline.BANNED_PROMISE_PHRASES
        ), literal
        assert literal.startswith(("不", "沒", "無", "並", "未"))
    # 白名單每一條都必須有一個實際放行案例，且條目之間不得互相涵蓋。
    for literal in pipeline.NEGATED_PROMISE_LITERALS:
        others = [
            value
            for value in pipeline.NEGATED_PROMISE_LITERALS
            if value != literal and literal.endswith(value)
        ]
        assert not others, (literal, others)
        phrase = next(
            value
            for value in pipeline.BANNED_PROMISE_PHRASES
            if literal.endswith(value)
        )
        assert pipeline._contains_banned_phrase(f"本文{literal}任何結果。", phrase) is False
    for removed in (
        "SCOPING_NEGATION_PREFIXES",
        "LOCAL_NEGATION_PREFIXES",
        "PROMISE_CLAUSE_BOUNDARIES",
        "PROMISE_NEGATION_REVERSALS",
        "PROMISE_COMPOUND_SUFFIXES",
        "_promise_clause",
        "_promise_clause_start",
    ):
        assert not hasattr(pipeline, removed), removed


def test_zhtw_style_rewrite_keeps_title_and_primary_keyword() -> None:
    article = {
        "primaryKeyword": "全面",
        "title": "不僅是測試的標題",
        "answer": "不僅如此，更是重要的一步。",
        "faq": [{"question": "值得注意的是，什麼時候不適用？", "answer": "總而言之，先核對。"}],
        "bodySections": [
            {
                "heading": "不可或缺的觀察",
                "paragraphs": ["全面解析這個主題。", "不僅如此，也要核對資料。"],
            }
        ],
    }
    rewritten = pipeline._zhtw_rewrite_article_style_phrases(article)
    # title 不得改寫。
    assert rewritten["title"] == article["title"]
    # primaryKeyword 與贅詞重疊時，該段文字原樣保留。
    assert rewritten["bodySections"][0]["paragraphs"][0] == "全面解析這個主題。"
    # 其餘贅詞照常改寫。
    assert "不僅" not in rewritten["answer"] and "更是" not in rewritten["answer"]
    assert "值得注意的是" not in rewritten["faq"][0]["question"]
    assert "總而言之" not in rewritten["faq"][0]["answer"]
    assert "不可或缺" not in rewritten["bodySections"][0]["heading"]
    assert "不僅" not in rewritten["bodySections"][0]["paragraphs"][1]
    # 承諾性禁詞不在改寫表內。
    for phrase in pipeline.BANNED_PROMISE_PHRASES:
        assert phrase not in dict(pipeline.ZHTW_STYLE_REWRITES)


def test_zhtw_repair_rewrites_only_contract_fields_before_reflow() -> None:
    """修稿回件只改寫本輪契約欄位，且改寫必須在重排之前。"""
    assert (
        pipeline._zhtw_rewrite_repair_field("", "title", "不僅是標題")
        == "不僅是標題"
    )
    assert (
        pipeline._zhtw_rewrite_repair_field("", "answer", "不僅如此")
        == "不只如此"
    )
    parts = {field: "不僅如此" for field in pipeline.CREATE_DESCRIPTION_FIELDS}
    assert all(
        value == "不只如此"
        for value in pipeline._zhtw_rewrite_repair_field(
            "", "description", parts
        ).values()
    )
    # 「改寫在重排之前」的順序由
    # test_hydrate_create_repair_rewrites_zhtw_only_and_reflows_after
    # 以實跑行為驗證（縮字後的段落必須被排回字數下界之上），此處不做原始碼字串比對。


def test_zhtw_repair_prompt_has_one_consistent_body_target() -> None:
    """修稿輪的正文字數指示必須與 repair directive 一致，不得同時出現舊硬上限。"""
    article = make_deterministic_green_create_article("ZHTW-REPAIR-PROMPT")
    brief = _zhtw_prompt_brief(article, "zhtw-repair-prompt")
    candidate = {
        "schema_version": 1,
        "run_id": brief["run_id"],
        "mode": "create",
        "articles": [article],
    }
    findings = [
        {"article_id": article["id"], "code": "body_length", "message": "正文過長"},
    ]
    contract = pipeline._create_repair_contract(candidate, findings)
    prompt = pipeline._writer_prompt(brief, candidate, findings, contract)
    assert "正文必須輸出 5 節、每節 3 段，每段 87 到 133 字" in prompt
    assert "正文修復目標為 5 節、每節 3 段、每段 87 到 133 字" in prompt
    assert "160 字是硬上限" not in prompt
    assert "每節以 3 段為初稿目標" not in prompt
    # 內嵌 policy 的 generation_profile 也不得殘留驗收區間的段數。
    assert "每節2 到 4段" not in prompt
    assert "article-01 本機實測正文為" in prompt


def test_initial_create_contract_detection_fails_closed(tmp_path: Path) -> None:
    """初稿契約只有一個版本；雜湊對不上就 fail closed，不放行來路不明的在途稿。"""
    brief = {"mode": "create", "source": {"locale": "zh-TW"}}
    assert pipeline._initial_create_uses_description_parts(brief, None) is True
    assert pipeline._initial_create_uses_description_parts(brief, tmp_path) is True

    current = tmp_path / "current"
    pipeline.write_json(current / "attempts/01/writer-operation.json", {
        "role": "writer",
        "schema_sha256": pipeline.article_sha256(
            pipeline._external_create_schema_with_description_parts()
        ),
    })
    assert pipeline._initial_create_uses_description_parts(brief, current) is True

    legacy = tmp_path / "legacy"
    _record_legacy_writer_contract(legacy)
    assert pipeline._initial_create_uses_description_parts(brief, legacy) is False

    unknown = tmp_path / "unknown"
    pipeline.write_json(unknown / "attempts/01/writer-operation.json", {
        "role": "writer", "schema_sha256": "0" * 64,
    })
    with pytest.raises(ValueError):
        pipeline._initial_create_uses_description_parts(brief, unknown)

    native = {"mode": "create", "source": {"locale": "en"}}
    assert pipeline._initial_create_uses_description_parts(native, None) is False


def _zhtw_repair_prior(article_id: str = "ZHTW-REPAIR-INTEGRATION") -> dict[str, object]:
    article = make_deterministic_green_create_article(article_id)
    return {
        "schema_version": 1,
        "run_id": "zhtw-repair-integration",
        "mode": "create",
        "articles": [article],
    }


@pytest.mark.parametrize("locale", ["zh-TW", "en"])
def test_hydrate_create_repair_rewrites_zhtw_only_and_reflows_after(locale: str) -> None:
    """實跑修稿補水：只有繁中會改寫，改寫後過短的段落仍由重排修回字數下界。"""
    prior = _zhtw_repair_prior()
    article = prior["articles"][0]
    # 繁中稿不帶 locale 欄位；NATIVE_LOCALES 才會落在原生分支。
    if locale != "zh-TW":
        article["locale"] = locale
    prior_answer = article["answer"]
    prior_title = article["title"]
    prior_description = article["description"]

    sections = json.loads(json.dumps(article["bodySections"], ensure_ascii=False))
    # 第一段刻意塞贅詞並且只比下界多一點，改寫縮字後若不重排就會低於 80 字下界。
    filler = "逐項記錄可觀察資料與限制。" * 20
    # 連接贅詞必須落在句首才會被刪除；primaryKeyword 排在其後，刪字後仍在開頭視窗內。
    sections[0]["paragraphs"][0] = (
        "值得注意的是，" + str(article["primaryKeyword"]) + filler
    )[:86]
    sections[0]["paragraphs"][1] = ("不僅如此，" + filler)[:84]

    contract = {"article-01": ("bodySections",)}
    external = {"articles": [{"slot": "article-01", "bodySections": sections}]}
    repaired = pipeline.hydrate_create_repair(
        prior, external, contract, enforce_policy=False
    )
    repaired_article = repaired["articles"][0]
    repaired_sections = repaired_article["bodySections"]

    # 契約以外的欄位一律不得異動。
    assert repaired_article["answer"] == prior_answer
    assert repaired_article["title"] == prior_title
    assert repaired_article["description"] == prior_description

    text = json.dumps(repaired_sections, ensure_ascii=False)
    if locale == "zh-TW":
        assert "值得注意的是" not in text and "不僅" not in text
        # 改寫在重排之前：縮字後的段落必須已經被排回字數下界之上。
        profile = pipeline.publication_presentation_profile("create")
        paragraph_minimum, _ = pipeline._range_bounds(profile, "paragraph_characters")
        for section in repaired_sections:
            for paragraph in section["paragraphs"]:
                assert len(paragraph) >= paragraph_minimum
        findings = pipeline.quality_findings(repaired["articles"])
        assert not [item for item in findings if item["code"] == "paragraph_length"]
    else:
        # 其他語系走原生路徑，既不改寫也不重排。
        assert "值得注意的是，" in text and "不僅如此，" in text
        assert repaired_sections[0]["paragraphs"][0] == sections[0]["paragraphs"][0]


def test_hydrate_candidate_zhtw_initial_rewrites_and_passes_the_gate() -> None:
    """實跑繁中初稿補水：贅詞改寫後仍通過確定性閘門，且不動 title。"""
    article = make_deterministic_green_create_article("ZHTW-INITIAL-INTEGRATION")
    brief = _zhtw_prompt_brief(article, "zhtw-initial-integration")
    external = {
        "articles": [
            {
                "slot": "article-01",
                **{
                    field: article[field]
                    for field in pipeline.EXTERNAL_CREATE_FIELDS
                    if field != "description"
                },
                "description": make_external_description_repair_parts(),
            }
        ]
    }
    sections = external["articles"][0]["bodySections"]
    sections[1]["paragraphs"][0] = (
        "值得注意的是，" + sections[1]["paragraphs"][0]
    )[: len(sections[1]["paragraphs"][0])]
    assert sections[1]["paragraphs"][0].startswith("值得注意的是，")

    candidate = pipeline.hydrate_candidate(
        brief, external, enforce_policy=False, description_parts=True
    )
    hydrated = candidate["articles"][0]
    assert hydrated["title"] == article["title"]
    assert "值得注意的是" not in json.dumps(hydrated["bodySections"], ensure_ascii=False)
    findings = pipeline.quality_findings(candidate["articles"])
    assert not [
        item
        for item in findings
        if item["code"] in {"paragraph_length", "generic_ai_phrase", "banned_phrase"}
    ]


@pytest.mark.parametrize("case", ["too_long", "too_short"])
def test_create_repair_directives_measure_both_body_bounds(case: str) -> None:
    """修稿指示必須同時處理正文過長與過短，並寫出實測字數與最小調整量。"""
    article = make_deterministic_green_create_article("ZHTW-DIRECTIVE")
    profile = pipeline.publication_presentation_profile("create")
    body_minimum, body_maximum = pipeline._range_bounds(profile, "body_characters")
    if case == "too_long":
        article["bodySections"][0]["paragraphs"][0] += "補" * 700
    else:
        for section in article["bodySections"][2:]:
            section["paragraphs"] = section["paragraphs"][:1]
    candidate = {
        "schema_version": 1,
        "run_id": "zhtw-directive",
        "mode": "create",
        "articles": [article],
    }
    measured = len(
        "".join(
            paragraph
            for section in article["bodySections"]
            for paragraph in section["paragraphs"]
        )
    )
    findings = [
        {"article_id": article["id"], "code": "body_length", "message": "正文字數超出範圍"}
    ]
    contract = pipeline._create_repair_contract(candidate, findings)
    text = pipeline._create_repair_directives(findings, candidate, contract)
    assert f"本機實測正文為 {measured} 個 Unicode 字元" in text
    if case == "too_long":
        assert measured > body_maximum
        assert f"至少刪除 {measured - body_maximum} 個字元" in text
        assert "不得原樣沿用上一版正文" in text
    else:
        assert measured < body_minimum
        assert f"至少增加 {body_minimum - measured} 個實質字元" in text


def test_quality_findings_does_not_leak_negation_across_fields() -> None:
    """欄位與段落之間必須有邊界，否則否定寫法會被跨界拼出來而放行承諾禁詞。"""
    article = make_deterministic_green_create_article("ZHTW-FIELD-BOUNDARY")
    original_answer = str(article["answer"])
    original_paragraph = str(article["bodySections"][0]["paragraphs"][0])

    # 串接順序是 [title, description, answer, *paragraphs]，因此 answer 與第一段相鄰：
    # answer 結尾的「並不」加上第一段開頭的「一定」會拼成白名單寫法「不一定」。
    article["answer"] = "本文只提供通用理解，結果並不"
    article["bodySections"][0]["paragraphs"][0] = (
        "一定" + original_paragraph[2:]
    )
    findings = pipeline.quality_findings([article])
    assert [item for item in findings if item["code"] == "banned_phrase"]

    # 同一欄位內的字面否定仍然放行。
    article["answer"] = original_answer
    article["bodySections"][0]["paragraphs"][0] = (
        "結果不一定相同。" + original_paragraph[8:]
    )
    findings = pipeline.quality_findings([article])
    assert not [item for item in findings if item["code"] == "banned_phrase"]


def test_create_repair_fields_uses_the_same_paragraph_boundary_as_the_gate() -> None:
    """修稿欄位比對必須與閘門用同一組邊界，否則會丟 unmapped deterministic finding。"""
    article = make_deterministic_green_create_article("ZHTW-REPAIR-FIELD-BOUNDARY")
    sections = article["bodySections"]
    # 上一段結尾的「並不」加上下一段開頭的「一定」會拼成白名單寫法。
    sections[0]["paragraphs"][1] = sections[0]["paragraphs"][1][:-1] + "並不"
    sections[0]["paragraphs"][2] = "一定" + sections[0]["paragraphs"][2][2:]
    findings = pipeline.quality_findings([article])
    banned = [item for item in findings if item["code"] == "banned_phrase"]
    assert banned
    candidate = {
        "schema_version": 1,
        "run_id": "zhtw-repair-field-boundary",
        "mode": "create",
        "articles": [article],
    }
    # 閘門發得出 finding，修稿欄位比對就必須對應得到欄位，不得中斷整筆跑程。
    contract = pipeline._create_repair_contract(candidate, banned)
    assert "bodySections" in contract["article-01"]


def test_zhtw_rewrite_reverts_when_it_creates_repetition() -> None:
    """改寫若製造出原文沒有的重詞就整段回退，寧可留贅詞走修稿也不刊破句。"""
    # 「不可或缺的重要」改寫後會變成「重要的重要」。
    original = "這份對照在判斷上不可或缺的重要，請逐項核對。"
    assert pipeline._zhtw_rewrite_keeping_keyword(original, "") == original
    # 表內的「這個快速變化的時代」改寫後，若句中另有「這個」就會疊出重詞。
    original = "在這個快速變化的時代，這個轉變值得記錄。"
    assert pipeline._zhtw_rewrite_keeping_keyword(original, "") == original
    # 裸詞「快速變化的時代」已不在表內，任何未列舉前綴一律不改寫。
    for text in ("身處快速變化的時代，先核對。", "身處那個快速變化的時代，先核對。"):
        assert pipeline._zhtw_rewrite_style_phrases(text) == text
    # 盲區案例：同段他處本來就有「重要」短距重複時，改寫新造的那一次仍必須被攔下。
    original = "重要的重要事項要核對，這份對照不可或缺的重要。"
    assert pipeline._zhtw_rewrite_keeping_keyword(original, "") == original
    # 裸詞「賦能」已不在對照表，任何位置都不改寫。
    for text in ("為職涯賦能，先核對限制。", "幫你賦能，先核對限制。"):
        assert pipeline._zhtw_rewrite_keeping_keyword(text, "") == text
        assert pipeline._zhtw_rewrite_style_phrases(text) == text
    # 改寫表已針對常見前綴寫好對照，不會產生「在這個這個時代」。
    assert pipeline._zhtw_rewrite_keeping_keyword(
        "在這個快速變化的時代，先把限制寫清楚。", ""
    ) == "在這個時代，先把限制寫清楚。"
    # 原文本來就有的重詞不算改寫造成的，不影響回退判定。
    assert pipeline._zhtw_rewrite_keeping_keyword(
        "時代時代都在變，不僅如此。", ""
    ) == "時代時代都在變，不只如此。"
    # 不製造重詞的情況照常改寫。
    assert pipeline._zhtw_rewrite_keeping_keyword("不僅如此，也要核對。", "") == (
        "不只如此，也要核對。"
    )


def test_zhtw_rewrite_reverts_when_keyword_leaves_the_opening_window() -> None:
    """正文第一段另有開頭關鍵字視窗；改寫把關鍵字擠出視窗時必須回退。"""
    keyword = "測試關鍵字"
    window = pipeline.ZHTW_OPENING_KEYWORD_WINDOW
    # 關鍵字原本剛好落在視窗邊緣，刪掉「值得注意的是，」會把它往前移，不會擠出去。
    safe = "值得注意的是，" + "先逐項核對限制。" * 3 + keyword + "的適用範圍。"
    assert keyword in safe[:window]
    assert pipeline._zhtw_rewrite_keeping_keyword(safe, keyword, opening=True) != safe

    # 真正會觸發視窗回退的形狀：視窗內那一次關鍵字本身就在贅詞裡（會被整段刪掉），
    # 另一次關鍵字落在第 80 字之後。改寫後整段仍有關鍵字，但開頭視窗內沒有了。
    pushed_out = (
        "值得注意的是，"
        + "先逐項核對各項限制與可觀察資料。" * 6
        + "注意這一點的適用範圍。"
    )
    assert "注意" in pushed_out[:window]
    rewritten_out = pipeline._zhtw_rewrite_style_phrases(pushed_out)
    assert "注意" in rewritten_out and "注意" not in rewritten_out[:window]
    # opening=True：回退。
    assert (
        pipeline._zhtw_rewrite_keeping_keyword(pushed_out, "注意", opening=True)
        == pushed_out
    )
    # opening=False：同一段文字照常改寫，證明回退確實來自視窗規則而非其他保護。
    assert (
        pipeline._zhtw_rewrite_keeping_keyword(pushed_out, "注意") == rewritten_out
    )

    # 贅詞在關鍵字之後：刪字不會讓關鍵字離開視窗，照常改寫。
    tail = keyword + "的適用範圍。" + "先逐項核對限制。" * 8 + "不僅如此。"
    rewritten = pipeline._zhtw_rewrite_keeping_keyword(tail, keyword, opening=True)
    assert "不僅" not in rewritten

    # 贅詞是「全面解析」而關鍵字整段只出現在贅詞裡時，整段回退。
    overlap = "全面解析" + "先逐項核對限制。" * 10
    assert pipeline._zhtw_rewrite_keeping_keyword(overlap, "全面", opening=True) == (
        overlap
    )

    # opening=False 時不套用視窗規則：關鍵字落在視窗之外仍照常改寫。
    pushed = "先逐項核對限制。" * 11 + "不僅如此。" + keyword
    assert keyword not in pushed[:window]
    assert "不僅" not in pipeline._zhtw_rewrite_keeping_keyword(pushed, keyword)
    # 同一段文字若當成正文第一段，關鍵字本來就不在視窗內，視窗規則不會另外回退。
    assert "不僅" not in pipeline._zhtw_rewrite_keeping_keyword(
        pushed, keyword, opening=True
    )


def test_zhtw_rewrite_leaves_malformed_body_sections_to_the_schema() -> None:
    """形狀不符的正文一律原樣交回原本的 schema／閘門，不得補鍵或拆字串。"""
    # 整個 bodySections 不是 list。
    assert pipeline._zhtw_rewrite_body_sections_style_phrases("不僅") == "不僅"
    assert pipeline._zhtw_rewrite_body_sections_style_phrases(None) is None
    sections = [
        "不僅是字串不是 dict",
        {"heading": 123, "paragraphs": "不僅是字串不是 list"},
        {"paragraphs": ["不僅如此，也要核對。"]},
        {"heading": "不僅是標題"},
        {"heading": "不僅是標題", "paragraphs": [123, "不僅如此。"]},
    ]
    rewritten = pipeline._zhtw_rewrite_body_sections_style_phrases(sections)
    # 非 dict 的節原樣保留。
    assert rewritten[0] == sections[0]
    # heading 不是字串就不動；paragraphs 不是 list 就不動，不得被拆成單字元串列。
    assert rewritten[1]["heading"] == 123
    assert rewritten[1]["paragraphs"] == "不僅是字串不是 list"
    # 缺 heading 不得被補鍵。
    assert set(rewritten[2]) == {"paragraphs"}
    assert rewritten[2]["paragraphs"] == ["不只如此，也要核對。"]
    # 缺 paragraphs 不得被補成空陣列。
    assert set(rewritten[3]) == {"heading"}
    assert rewritten[3]["heading"] == "不只是標題"
    # list 裡的非字串元素原樣保留。
    assert rewritten[4]["paragraphs"][0] == 123
    assert rewritten[4]["paragraphs"][1] == "不只如此。"
    # FAQ 與摘要素材同樣不得被改形狀。
    assert pipeline._zhtw_rewrite_faq_style_phrases("不僅") == "不僅"
    assert pipeline._zhtw_rewrite_faq_style_phrases(["不僅"]) == ["不僅"]
    assert pipeline._zhtw_rewrite_description_style_phrases("不僅") == "不僅"
    assert pipeline._zhtw_rewrite_description_style_phrases(
        {"readerProblem": 123}
    ) == {"readerProblem": 123}


def test_presentation_instruction_rejects_create_shape_outside_create() -> None:
    """繁中固定形狀只屬於初稿 profile；套到其他 mode 必須 fail closed。"""
    with pytest.raises(pipeline.CandidateValidationError):
        pipeline.publication_presentation_instruction(
            "rewrite_existing_body", zhtw_create_shape=True
        )
    # 不帶固定形狀時照常回傳驗收區間。
    assert pipeline.publication_presentation_instruction("rewrite_existing_body")
    # profile 不存在時維持原本的 fail closed。
    with pytest.raises(pipeline.CandidateValidationError):
        pipeline.publication_presentation_instruction("optimize_metadata")


def test_create_repair_directives_keep_acceptance_targets_for_native_locales() -> None:
    """原生語系不走繁中固定形狀；修稿指示維持驗收偏好值，也不附繁中實測字數。"""
    article = make_deterministic_green_create_article("NATIVE-DIRECTIVE")
    article["locale"] = "en"
    candidate = {
        "schema_version": 1,
        "run_id": "native-directive",
        "mode": "create",
        "articles": [article],
    }
    findings = [
        {"article_id": article["id"], "code": "body_length", "message": "body length"},
        {
            "article_id": article["id"],
            "code": "description_length",
            "message": "description length",
        },
    ]
    contract = {"article-01": ("bodySections", "description")}
    text = pipeline._create_repair_directives(findings, candidate, contract)
    assert "正文修復目標為 5 節、每節 3 段、每段 95 到 110 字" in text
    assert "每段 87 到 133 字" not in text
    assert "本機實測正文為" not in text
    # 原生語系的 description 也不得被要求填中文 parts 或附加固定中文句。
    assert "不使用中文parts格式" in text
    assert "固定 boundary 句由本機附加" not in text


def test_rewrite_gate_does_not_leak_negation_across_paragraphs() -> None:
    """改寫閘門與初稿閘門同樣需要段落邊界，否則跨段會拼出白名單寫法。"""
    brief = make_rewrite_brief("REWRITE-NEGATION-BOUNDARY")
    source = brief["articles"][0]
    sections = make_rewrite_sections()
    article = {
        "article_id": source["article_id"],
        "identity": source["identity"],
        "current_body_sha256": source["current_body_sha256"],
        "bodySections": sections,
        "publicationPolicy": make_rewrite_publication_policy(source),
    }
    assert not [
        item
        for item in pipeline.rewrite_quality_findings(brief, [article])
        if item["code"] == "banned_phrase"
    ]
    # 上一段結尾的「並不」加上下一段開頭的「一定」會拼成白名單寫法「不一定」。
    sections[0]["paragraphs"][0] = sections[0]["paragraphs"][0][:-2] + "並不"
    sections[0]["paragraphs"][1] = "一定" + sections[0]["paragraphs"][1][2:]
    findings = pipeline.rewrite_quality_findings(brief, [article])
    assert [item for item in findings if item["code"] == "banned_phrase"]
    # 同一段內的字面否定仍然放行。
    sections[0]["paragraphs"][0] = sections[0]["paragraphs"][0][:-2] + "結果"
    sections[0]["paragraphs"][1] = "不一定" + sections[0]["paragraphs"][1][3:]
    assert not [
        item
        for item in pipeline.rewrite_quality_findings(brief, [article])
        if item["code"] == "banned_phrase"
    ]


def test_quality_findings_optimize_branch_keeps_field_boundaries() -> None:
    """optimize 輪只比對三個欄位，欄位之間同樣必須有邊界，否則會跨欄位拼出白名單寫法。"""
    article = {
        "article_id": "ZHTW-OPTIMIZE-BOUNDARY",
        "proposed": {
            "title": "測試關鍵字並不",
            "description": "一定會發財，本文只提供通用理解，不能替個人下結論。",
            "answer": "先核對資料；本文不能替個人下結論。",
        },
    }
    findings = pipeline.quality_findings([article])
    assert [item for item in findings if item["code"] == "banned_phrase"]

    # 同一欄位內的字面否定仍然放行。
    article["proposed"]["title"] = "測試關鍵字的整理"
    article["proposed"]["description"] = "結果不一定相同，本文只提供通用理解，不能替個人下結論。"
    findings = pipeline.quality_findings([article])
    assert not [item for item in findings if item["code"] == "banned_phrase"]


@pytest.mark.parametrize(
    ("body_sections", "gate_fails"),
    [
        # 上限寫壞：schema 不得靜默略過 maxItems；閘門不讀上限，維持原行為。
        ({"minimum": 5, "maximum": True}, False),
        ({"minimum": 5, "maximum": "8"}, False),
        ({"minimum": 5, "maximum": 8.0}, False),
        # 下限寫壞或缺鍵：schema 與閘門都必須 fail closed。
        ({"minimum": True}, True),
        ({"minimum": "5"}, True),
        ({}, True),
        (None, True),
        (5, True),
    ],
)
def test_article_schema_and_gate_fail_closed_on_broken_section_bounds(
    monkeypatch: pytest.MonkeyPatch, body_sections: object, gate_fails: bool
) -> None:
    """節數界限被改壞時必須 fail closed，不得靜默略過上限或丟出原始 KeyError。"""
    base = pipeline.publication_presentation_profile("create")
    # 綠稿 fixture 本身會讀 policy，必須在改壞之前先建好。
    article = make_deterministic_green_create_article("ZHTW-BROKEN-BOUNDS")
    broken = {**base, "body_sections": body_sections}
    if body_sections is None:
        broken.pop("body_sections")
    monkeypatch.setattr(
        pipeline, "publication_presentation_profile", lambda _mode: broken
    )
    with pytest.raises(pipeline.CandidateValidationError):
        pipeline._article_json_schema("create")
    if gate_fails:
        with pytest.raises(pipeline.CandidateValidationError):
            pipeline.quality_findings([article])
    else:
        pipeline.quality_findings([article])


def test_optional_bound_integer_distinguishes_absent_from_invalid() -> None:
    """省略上限與寫壞上限必須分開：前者回 None，後者 fail closed。"""
    assert pipeline._optional_bound_integer({"minimum": 5}, "maximum", "body_sections") is None
    assert pipeline._optional_bound_integer({"maximum": 8}, "maximum", "body_sections") == 8
    for broken in (True, False, "8", 8.0, None):
        with pytest.raises(pipeline.CandidateValidationError):
            pipeline._optional_bound_integer(
                {"maximum": broken}, "maximum", "body_sections"
            )
    # 整個欄位不是 dict 不是「沒設上限」，必須 fail closed。
    for broken_value in (None, 5, "8", []):
        with pytest.raises(pipeline.CandidateValidationError):
            pipeline._optional_bound_integer(broken_value, "maximum", "body_sections")


def test_repair_fields_mirror_each_gate_join_shape() -> None:
    """每個 code 必須用發出該 finding 的閘門所用的串接方式回查欄位。

    `article_publication_policy_findings()` 以無分隔串接做純子字串比對，
    跨段拼出的結果保證句仍會發 finding；此時若用換行版回查就對不到欄位，
    會以 unmapped deterministic create finding 中斷整筆跑程。
    """
    article = make_deterministic_green_create_article("ZHTW-POLICY-JOIN")
    policy = pipeline.load_article_publication_policy()
    phrase = str(policy["forbidden_claims"]["outcome_guarantees"][0])
    assert len(phrase) >= 2
    sections = article["bodySections"]
    head, tail = phrase[:1], phrase[1:]
    sections[0]["paragraphs"][0] = sections[0]["paragraphs"][0][: -len(head)] + head
    sections[0]["paragraphs"][1] = tail + sections[0]["paragraphs"][1][len(tail) :]

    findings = pipeline.article_publication_policy_findings(article, mode="create")
    guarantees = [
        item for item in findings if item["code"] == "no_outcome_guarantee"
    ]
    assert guarantees, "跨段拼出的結果保證句必須仍由政策閘門擋下"
    # 閘門發得出 finding，修稿欄位比對就必須對應得到欄位，不得中斷整筆跑程。
    assert "bodySections" in pipeline._create_repair_fields(
        article, guarantees, deterministic_findings=True
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 副詞變體：刪除時必須連副詞一起刪，不得留下孤立修飾詞「最……」「特別……」。
        ("最值得注意的是：這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        ("最值得注意的是這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        ("特別值得注意的是這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        ("尤其值得注意的是：這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        ("更值得注意的是，這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        ("其中值得注意的是，這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        ("還值得注意的是，這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        ("非常值得注意的是這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        ("這裡值得注意的是，這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        ("同樣值得注意的是，這張牌提醒你核對限制。", "這張牌提醒你核對限制。"),
        # 標點之後也算句首。
        ("先核對限制。值得注意的是，這張牌提醒你。", "先核對限制。這張牌提醒你。"),
        # 前面接的是未列舉的文字就完全不改寫，維持 finding 走修稿。
        ("這張牌所值得注意的是它的限制。", "這張牌所值得注意的是它的限制。"),
        ("這張牌真正所值得注意的是它的限制。", "這張牌真正所值得注意的是它的限制。"),
        ("總而言之：先核對限制。", "先核對限制。"),
        # 「快速變化的時代」同樣只改寫列舉過的前綴。
        ("身處此快速變化的時代，先核對。", "身處此時代，先核對。"),
        ("身處那個快速變化的時代，先核對。", "身處那個快速變化的時代，先核對。"),
        # 「甚至更是」「反而更是」不得改成語氣矛盾的「甚至也是」。
        ("它不僅提醒你核對，甚至更是一種限制。", "它不只提醒你核對，甚至是一種限制。"),
        ("它不僅提醒你核對，反而更是一種限制。", "它不只提醒你核對，反而是一種限制。"),
        # 「也更是」必須排在「更是」之前，否則會改成「也也是」。
        ("它不僅提醒你核對，也更是一種限制。", "它不只提醒你核對，也是一種限制。"),
        # 未列入的「賦能」寫法維持原樣，交回原本的禁詞 finding，不在本機硬改成病句。
        ("為職涯賦能，先核對限制。", "為職涯賦能，先核對限制。"),
        ("幫你賦能，先核對限制。", "幫你賦能，先核對限制。"),
        # 列入的固定寫法照常改寫。
        ("為你賦能，先核對限制。", "幫助你，先核對限制。"),
        ("為自己賦能，先核對限制。", "幫助自己，先核對限制。"),
    ],
)
def test_zhtw_style_rewrite_has_no_orphan_modifier_or_repetition(
    text: str, expected: str
) -> None:
    """改寫不得留下孤立修飾詞、孤立標點或重詞；做不到就整段回退交回修稿。"""
    assert pipeline._zhtw_rewrite_keeping_keyword(text, "") == expected


def test_zhtw_repetition_guard_covers_single_characters() -> None:
    """重詞守衛必須同時看一字與二字；只看二字會漏掉「幫你幫助」「也也是」。"""
    assert pipeline._zhtw_repeated_tokens("也也是一種限制").get("也") == 1
    assert not pipeline._zhtw_repeated_tokens("先核對限制")
    # 同一個字重複兩次要算兩次，集合語意會把新造的那一次遮蔽掉。
    assert pipeline._zhtw_repeated_tokens("也也也是").get("也") == 2
    # 原文已經重複的字不算改寫造成的。
    assert pipeline._zhtw_rewrite_introduces_repetition("也也是", "也也是") is False
    assert pipeline._zhtw_rewrite_introduces_repetition("也更是", "也也是") is True
    # 盲區：原文已有一次重複時，改寫再造一次仍必須被偵測到。
    assert pipeline._zhtw_rewrite_introduces_repetition("也也是", "也也也是") is True


def test_preferred_bounds_rejects_bool_and_inverted_ranges() -> None:
    """偏好區間同樣不得接受 bool 或倒置區間。"""
    assert pipeline._preferred_bounds(
        {"x": {"preferred_minimum": 95, "preferred_maximum": 110}}, "x"
    ) == (95, 110)
    for broken in (
        {},
        {"x": {"preferred_minimum": 95}},
        {"x": {"preferred_minimum": True, "preferred_maximum": 110}},
        {"x": {"preferred_minimum": 95, "preferred_maximum": False}},
        {"x": {"preferred_minimum": "95", "preferred_maximum": 110}},
        {"x": {"preferred_minimum": 110, "preferred_maximum": 95}},
        {"x": 95},
    ):
        with pytest.raises(pipeline.CandidateValidationError):
            pipeline._preferred_bounds(broken, "x")


def test_constraint_phrase_fails_closed_instead_of_degrading() -> None:
    """單端寫壞不得靜默降級成「至少 N」；倒置區間一律拒收。"""
    assert pipeline._constraint_phrase({"x": {"minimum": 2, "maximum": 4}}, "x", "段") == (
        "2 到 4段"
    )
    assert pipeline._constraint_phrase({"x": {"minimum": 3, "maximum": 3}}, "x", "段") == (
        "恰好 3段"
    )
    assert pipeline._constraint_phrase({"x": {"minimum": 5}}, "x", "節") == "至少 5節"
    assert pipeline._constraint_phrase({"x": {"maximum": 50}}, "x", "字") == "最多 50字"
    for broken in (
        {},
        {"x": {}},
        {"x": 5},
        {"x": {"minimum": 5, "maximum": "8"}},
        {"x": {"minimum": 5, "maximum": 8.0}},
        {"x": {"minimum": True, "maximum": 8}},
        {"x": {"minimum": 8, "maximum": 5}},
    ):
        with pytest.raises(pipeline.CandidateValidationError):
            pipeline._constraint_phrase(broken, "x", "段")


def test_article_schema_rejects_inverted_section_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """節數上下限倒置會產出無解 schema（minItems > maxItems），必須 fail closed。"""
    base = pipeline.publication_presentation_profile("create")
    broken = {**base, "body_sections": {"minimum": 8, "maximum": 5}}
    monkeypatch.setattr(
        pipeline, "publication_presentation_profile", lambda _mode: broken
    )
    with pytest.raises(pipeline.CandidateValidationError):
        pipeline._article_json_schema("create")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 右引號／右括號不是句界：刪掉連接詞會變成缺動詞的破句，必須不改寫。
        ("『權杖騎士』最值得注意的是它的限制。", "『權杖騎士』最值得注意的是它的限制。"),
        ("「權杖騎士」值得注意的是它的限制。", "「權杖騎士」值得注意的是它的限制。"),
        ("（權杖騎士）值得注意的是它的限制。", "（權杖騎士）值得注意的是它的限制。"),
        # 左引號、左括號、換行、段落開頭都算句界。
        ("（值得注意的是，這張牌提醒你。）", "（這張牌提醒你。）"),
        ("先核對。\n值得注意的是，這張牌提醒你。", "先核對。\n這張牌提醒你。"),
        # 連接詞自己的收尾標點要一併吃掉，不得留下孤立標點。
        ("值得注意的是；先核對限制。", "先核對限制。"),
        ("值得注意的是、先核對限制。", "先核對限制。"),
        ("值得注意的是——先核對限制。", "先核對限制。"),
        ("值得注意的是……先核對限制。", "先核對限制。"),
        ("值得注意的是: 先核對限制。", "先核對限制。"),
        ("值得注意的是, 先核對限制。", "先核對限制。"),
        ("總而言之; 先核對限制。", "先核對限制。"),
    ],
)
def test_sentence_opener_rule_boundaries(text: str, expected: str) -> None:
    """句首規則的邊界：右括號不算句界、收尾標點與其後空格一併吃掉。"""
    assert pipeline._zhtw_rewrite_style_phrases(text) == expected
