from __future__ import annotations

import ast
from contextlib import nullcontext
import fcntl
import hashlib
import json
import os
import plistlib
from pathlib import Path
import subprocess
import sys
import time

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from scripts import pantheon_content_runtime_manifest as runtime_manifest
from scripts.agy_seo_copy_pipeline import article_sha256, body_sha256
from tests.test_agy_multilingual_pipeline import approved_stage_fixture, replacement_approved_stage_fixture


def make_publication_policy(
    *,
    canonical: str,
    published: str,
    modified: str,
    change_type: str,
) -> dict[str, object]:
    identity = publisher.pipeline.load_article_publication_policy()["identity"]
    return {
        "policyVersion": publisher.pipeline.publication_policy_version(),
        "canonical": canonical,
        "author": {
            "name": identity["author_name"],
            "url": identity["author_url"],
            "id": identity["author_id"],
        },
        "editorialResponsibility": identity["editorial_responsibility"],
        "evidence": {
            "mode": "cultural_reflection",
            "sources": [],
            "disclosure": "本文屬文化脈絡與反思整理，不主張可驗證的預測結果。",
        },
        "published": published,
        "modified": modified,
        "changeType": change_type,
    }


def test_formal_publisher_rejects_manifest_drift_before_state_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir()
    manifest = runtime_manifest.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="formal-publisher",
        runtime_digest="3" * 64,
        generation="generation-publisher",
    )
    manifest_path = tmp_path / "manifest.json"
    runtime_manifest.write_manifest(manifest_path, manifest)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANIFEST", str(manifest_path))
    monkeypatch.setenv("PANTHEON_RUNTIME_MANIFEST_DIGEST", manifest["manifest_digest"])
    monkeypatch.setenv("PANTHEON_RUNTIME_GENERATION", manifest["generation"])
    monkeypatch.setenv(
        "PANTHEON_RUNTIME_IDENTITY_DIGEST", manifest["runtime_identity_digest"]
    )
    monkeypatch.setenv(
        "PANTHEON_RUNTIME_SERVICE_LABEL", "com.pantheon.agy-content-publisher"
    )
    manifest_path.write_text("{}\n", encoding="utf-8")

    with pytest.raises(runtime_manifest.RuntimeManifestError):
        publisher.publish_ready_runs(
            actor,
            queue,
            state,
            dry_run=True,
            git=lambda *_args: pytest.fail("git must not run"),
        )

    assert not (state / "publisher.lock").exists()


def test_formal_publisher_rejects_forged_bounded_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    transaction = state / "transaction-test" / "repo"
    for path in (actor, queue, transaction):
        path.mkdir(parents=True)
    _write_runtime_manifest_fixture(actor)
    _write_runtime_manifest_fixture(transaction)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_ACTOR_ROOT", str(actor))
    def fake_validate_runtime_tick(
        _label: str,
        *,
        actor_root: Path,
        **_kwargs: object,
    ) -> dict[str, object]:
        if actor_root != actor:
            raise runtime_manifest.RuntimeManifestError(
                "formal runtime actor_root mismatch"
            )
        return {"status": "valid"}

    monkeypatch.setattr(
        publisher.formal_runtime,
        "validate_runtime_tick",
        fake_validate_runtime_tick,
    )

    with pytest.raises(
        runtime_manifest.RuntimeManifestError,
        match="actor_root mismatch",
    ):
        publisher._validate_formal_runtime(transaction, queue, state)


def _long(text: str) -> str:
    value = text
    while len(value) < 96:
        value += "再核對一項具體資料，避免把通用描述當成個人結論。"
    return value[:108]


def make_publishable_article(article_id: str = "AUTO-001") -> dict[str, object]:
    keyword = "測試關鍵字"
    scene_seeds = [
        "在工作會議收到臨時訊息時，先記錄期限、核對責任並確認仍缺少的資料。",
        "下班看到帳單與課程通知時，先列出支出、比較選項並安排可調整的順序。",
        "收到伴侶回覆時，先等待情緒緩和、詢問彼此期待，再談清楚分工。",
        "若現實資料不足，這個工具就不適用；先暫停推測並回到可查證的事實。",
    ]
    paragraphs = [
        _long(
            f"{keyword}在 {article_id} 測試案例中，"
            f"{scene_seeds[index % len(scene_seeds)]}"
        )
        for index in range(15)
    ]
    article = {
        "id": article_id,
        "section": "mbti",
        "product": "personality",
        "slug": article_id.lower(),
        "serial": "personality-9999",
        "urlSlug": f"{article_id.lower()}-9999",
        "primaryKeyword": keyword,
        "secondaryKeywords": ["具體場景", "通用觀察"],
        "title": "測試關鍵字是什麼？用生活場景理解限制與選擇",
        "description": "測試關鍵字適合整理具體情境、可觀察行動與使用限制；本文只提供通用理解，不替個人下結論，也不承諾任何結果，仍需回到現況判斷與實際資料再做選擇。",
        "answer": "測試關鍵字提供通用觀察，不能替個人下結論。",
        "tags": ["AEO", "GEO", "Pantheon", "SEO", "公開文章", "繁體中文", "通用知識", "人格", "自我理解"],
        "published": "2026-07-23",
        "updated": "2026-07-23",
        "faq": [
            {"question": "測試關鍵字能直接判定結果嗎？", "answer": "不能，仍要回到實際情境與行動。"},
            {"question": "應該先看什麼？", "answer": "先分開記錄事實、推測與期待。"},
            {"question": "什麼時候不適用？", "answer": "需要專業判斷時不應只靠這篇文章。"},
        ],
        "bodySections": [
            {"heading": f"測試關鍵字的觀察角度 {section + 1}", "paragraphs": paragraphs[section * 3 : section * 3 + 3]}
            for section in range(5)
        ],
    }
    article["publicationPolicy"] = make_publication_policy(
        canonical=f"https://www.mysticpantheon.com/articles/personality/{article['urlSlug']}",
        published=str(article["published"]),
        modified=str(article["updated"]),
        change_type="created",
    )
    return article


def test_assert_batch_unique_blocks_keyword_swap_openings() -> None:
    first = make_publishable_article("BATCH-OPENING-ONE")
    second = make_publishable_article("BATCH-OPENING-TWO")
    second["serial"] = "personality-9998"
    second["urlSlug"] = "batch-opening-two-9998"
    second["primaryKeyword"] = "第二關鍵字"
    for field in ["title", "description", "answer"]:
        second[field] = str(second[field]).replace("測試關鍵字", "第二關鍵字")
    for section in second["bodySections"]:
        section["heading"] = str(section["heading"]).replace(
            "測試關鍵字",
            "第二關鍵字",
        )
        section["paragraphs"] = [
            str(paragraph).replace("測試關鍵字", "第二關鍵字")
            for paragraph in section["paragraphs"]
        ]
    for index in range(2):
        second["bodySections"][0]["paragraphs"][index] = str(
            first["bodySections"][0]["paragraphs"][index]
        ).replace("測試關鍵字", "第二關鍵字")

    with pytest.raises(publisher.PublishBlocked, match="templated_opening_pair"):
        publisher._assert_batch_unique(
            [
                {"articles": [first]},
                {"articles": [second]},
            ]
        )


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")


def _write_run(queue_root: Path, run_dir: Path, article: dict[str, object], verdict: str = "APPROVE") -> None:
    candidate = {"schema_version": 1, "run_id": run_dir.name, "mode": "create", "articles": [article]}
    review = {
        "schema_version": 1,
        "run_id": run_dir.name,
        "articles": [
            {
                "article_id": article["id"],
                "candidate_sha256": article_sha256(article),
                "verdict": verdict,
                "hard_failure": verdict != "APPROVE",
                "findings": [] if verdict == "APPROVE" else [{"code": "reject", "message": "退件"}],
            }
        ],
    }
    _write_json(run_dir / "candidate.json", candidate)
    _write_json(run_dir / "review.json", review)
    _write_json(
        queue_root / "runs" / f"{run_dir.name}.json",
        {
            "schema_version": 1,
            "run_id": run_dir.name,
            "run_dir": str(run_dir),
            "status": "complete",
            "result": {"status": "complete", "run_id": run_dir.name, "candidate": str(run_dir / "candidate.json")},
        },
    )


def _write_exhausted_create_retry(
    state_root: Path,
    run_id: str,
    *,
    error: str = "test_web hub display fixture marker not found",
) -> Path:
    evidence_path = state_root / "evidence" / f"failed-create-{run_id}" / "failure.json"
    _write_json(
        evidence_path,
        {
            "schema_version": 1,
            "status": "FAILED_RECOVERED",
            "phase": "create",
            "run_ids": [run_id],
            "error_type": "PublishBlocked",
            "repo_recovered": True,
            "retry_status": "candidate_preserved",
            "concurrent_write_conflicts": [],
            "status_after_recovery": [],
        },
    )
    retry_path = publisher._retry_path(state_root, "create", run_id)
    _write_json(
        retry_path,
        {
            "schema_version": 1,
            "phase": "create",
            "run_id": run_id,
            "attempts": publisher.MAX_RETRY_ATTEMPTS,
            "max_attempts": publisher.MAX_RETRY_ATTEMPTS,
            "error_type": "PublishBlocked",
            "error": error,
            "evidence": str(evidence_path),
            "last_attempt_at": "2026-07-30T12:00:00+08:00",
            "next_eligible_at": "2026-07-30T12:20:00+08:00",
            "eligibility": "exhausted",
            "candidate_preserved": True,
        },
    )
    return retry_path


def _write_review_quarantine_fixture(
    tmp_path: Path,
    *,
    run_name: str,
    article_id: str,
) -> tuple[Path, Path, Path, Path, dict[str, object], bytes, bytes]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / run_name
    article = make_publishable_article(article_id)
    _write_run(queue_root, run_dir, article)
    candidate = publisher._read_json(run_dir / "candidate.json")
    review = publisher._read_json(run_dir / "review.json")
    review["articles"][0]["non_blocking_observations"] = [
        {"code": "scene_density_check", "message": "具體場景充足。"}
    ]
    _write_json(run_dir / "review.json", review)
    source_review = json.loads(json.dumps(review))
    source_review["articles"][0]["non_blocking_observations"] = []
    source_review["articles"][0]["findings"] = [
        {"code": "scene_density_check", "message": "具體場景充足。"}
    ]
    _write_json(run_dir / "review-existing-source.json", source_review)
    source_bytes = (run_dir / "review-existing-source.json").read_bytes()
    review_bytes = (run_dir / "review.json").read_bytes()
    _write_json(
        run_dir / "review-existing-receipt.json",
        {
            "schema_version": 1,
            "operation": "review-existing",
            "run_id": run_name,
            "mode": "create",
            "candidate_sha256": hashlib.sha256(
                publisher.pipeline.compact_json_bytes(candidate)
            ).hexdigest(),
            "source_review_sha256": hashlib.sha256(source_bytes).hexdigest(),
            "review_sha256": hashlib.sha256(review_bytes).hexdigest(),
        },
    )
    ledger = publisher._load_ledger(state_root)
    ledger["quarantined_runs"].append(
        {
            "run_id": run_name,
            "reason": publisher.REVIEWER_QUARANTINE_REASON,
            "recorded_at": "2026-09-19T00:00:00+08:00",
        }
    )
    _write_json(publisher._ledger_path(state_root), ledger)
    return (
        repo_root,
        queue_root,
        state_root,
        run_dir,
        candidate,
        source_bytes,
        review_bytes,
    )


def make_rewrite_article(article_id: str = "LEGACY-001", slug: str = "legacy-001") -> dict[str, object]:
    body_sections = [
        {
            "heading": f"舊文重寫段落 {section + 1}",
            "paragraphs": [_long(f"這是第{section + 1}段第{index + 1}則舊文重寫內容，保留原主題但改成更貼近使用者的說法。") for index in range(3)],
        }
        for section in range(5)
    ]
    body_sections[0]["paragraphs"][0] = _long(
        "舊文測試先回答讀者的問題：這份文化反思不能取代個人判斷，仍要回到具體情境。"
    )
    return {
        "article_id": article_id,
        "identity": {
            "id": article_id,
            "product": "astrology",
            "category": "astrology",
            "serial": "astrology-0001",
            "slug": slug,
            "primaryKeyword": "舊文測試",
            "title": "舊文測試標題",
        },
        "current_body_sha256": body_sha256([{"heading": "舊內容", "paragraphs": [_long("舊文原始內容。")]}]),
        "bodySections": body_sections,
        "publicationPolicy": make_publication_policy(
            canonical=f"https://www.mysticpantheon.com/articles/astrology/{slug}",
            published="2026-07-01",
            modified="2026-07-25",
            change_type="substantive_rewrite",
        ),
    }


def make_schema_conformant_rewrite_article(
    article_id: str = "LEGACY-SCHEMA-CONFORMANT",
    slug: str = "legacy-schema-conformant",
) -> dict[str, object]:
    article = make_rewrite_article(article_id, slug)
    keyword = str(article["identity"]["primaryKeyword"])
    seeds = [
        (
            f"{keyword}先回答讀者眼前的疑問：它是一個整理資訊與選擇的角度，"
            "不能代替個人判斷。下班在會議收到臨時任務時，先記錄期限與責任，再確認缺少哪些資料。"
        ),
        (
            "回家看到帳單與進修通知同時出現時，可以列出本月支出、比較時間成本，"
            "並詢問承辦人退出條件；這個場景讓抽象概念回到可核對的生活細節。"
        ),
        (
            "另一個例外是資料不足卻急著定案；此時應暫停推測、寫下已知事實，"
            "再安排一次短對話。這不代表所有人都要採取相同步驟，仍要觀察情境與後果。"
        ),
    ]
    paragraphs: list[str] = []
    for index in range(15):
        text = f"{seeds[index % len(seeds)]}第{index + 1}段只處理一個具體問題。"
        while len(text) < 96:
            text += "再核對一項可觀察資料。"
        paragraphs.append(text[:118])
    article["bodySections"] = [
        {
            "heading": f"具體判讀角度 {section + 1}",
            "paragraphs": paragraphs[section * 3 : section * 3 + 3],
        }
        for section in range(5)
    ]
    return article


def _write_rewrite_run(queue_root: Path, run_dir: Path, article: dict[str, object], verdict: str = "APPROVE") -> None:
    candidate = {"schema_version": 1, "run_id": run_dir.name, "mode": "rewrite_existing_body", "articles": [article]}
    review = {
        "schema_version": 1,
        "run_id": run_dir.name,
        "articles": [
            {
                "article_id": article["article_id"],
                "candidate_sha256": article_sha256(article),
                "verdict": verdict,
                "hard_failure": verdict != "APPROVE",
                "findings": [] if verdict == "APPROVE" else [{"code": "reject", "message": "退件"}],
            }
        ],
    }
    brief = {
        "schema_version": 1,
        "run_id": run_dir.name,
        "mode": "rewrite_existing_body",
        "articles": [
            {
                "slot": "article-01",
                "article_id": article["article_id"],
                "identity": article["identity"],
                "immutable_fields": {
                    **article["identity"],
                    "description": "原 description",
                    "answer": "原 answer",
                    "faq": [{"question": "原問題？", "answer": "原回答。"}],
                    "tags": ["測試"],
                    "published": "2026-07-01",
                    "updated": "2026-07-01",
                    "urlSlug": article["identity"]["slug"],
                    "canonical_path": f"/articles/astrology/{article['identity']['slug']}",
                    "source_file": "app/web/static/article-meta.js",
                },
                "current_body": [{"heading": "舊內容", "paragraphs": [_long("舊文原始內容。")]}],
                "current_body_sha256": article["current_body_sha256"],
                "rewrite_brief": ["改得更口語，但保留使用者情境與限制。"],
                "source_file": "app/web/static/article-meta.js",
                "body_source": "ARTICLE_BODY_LIBRARY",
            }
        ],
    }
    _write_json(run_dir / "candidate.json", candidate)
    _write_json(run_dir / "review.json", review)
    _write_json(run_dir / "brief.json", brief)
    _write_json(
        queue_root / "runs" / f"{run_dir.name}.json",
        {
            "schema_version": 1,
            "run_id": run_dir.name,
            "run_dir": str(run_dir),
            "status": "complete",
            "result": {"status": "complete", "run_id": run_dir.name, "candidate": str(run_dir / "candidate.json")},
        },
    )


def _write_active_rewrite_run(queue_root: Path, run_dir: Path, article: dict[str, object]) -> None:
    brief = {
        "schema_version": 1,
        "run_id": run_dir.name,
        "mode": "rewrite_existing_body",
        "articles": [
            {
                "slot": "article-01",
                "article_id": article["article_id"],
                "identity": article["identity"],
                "immutable_fields": {
                    **article["identity"],
                    "description": "原 description",
                    "answer": "原 answer",
                    "faq": [{"question": "原問題？", "answer": "原回答。"}],
                    "tags": ["測試"],
                    "published": "2026-07-01",
                    "updated": "2026-07-01",
                    "urlSlug": article["identity"]["slug"],
                },
                "current_body": [{"heading": "舊內容", "paragraphs": [_long("舊文原始內容。")]}],
                "current_body_sha256": article["current_body_sha256"],
                "rewrite_brief": ["改得更口語，但保留使用者情境與限制。"],
                "source_file": "app/web/static/article-meta.js",
                "body_source": "ARTICLE_BODY_LIBRARY",
            }
        ],
    }
    _write_json(run_dir / "brief.json", brief)
    _write_json(
        queue_root / "runs" / f"{run_dir.name}.json",
        {
            "schema_version": 1,
            "run_id": run_dir.name,
            "run_dir": str(run_dir),
            "status": "active",
            "last_job_id": "pending-job",
        },
    )


def _write_active_create_run(queue_root: Path, run_dir: Path, article_id: str = "V2-NEW-001") -> None:
    _write_json(
        run_dir / "brief.json",
        {
            "schema_version": 1,
            "run_id": run_dir.name,
            "mode": "create",
            "articles": [{"target": {"id": article_id}}],
        },
    )
    _write_json(
        queue_root / "runs" / f"{run_dir.name}.json",
        {
            "schema_version": 1,
            "run_id": run_dir.name,
            "run_dir": str(run_dir),
            "status": "active",
            "last_job_id": "pending-create-job",
        },
    )


def _minimal_article_static(repo_root: Path) -> None:
    web = repo_root / "app" / "web"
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
        "export const ARTICLE_REGISTRY = [\n];\n"
        "function getArticleSectionRecord() { return {}; }\n"
        "function enforceArticlePolicy(article) { return article; }\n"
        "export function getActiveArticlePolicyOverride(article) {\n"
        "  const customPolicy = {};\n"
        "  return customPolicy;\n"
        "}\n"
        "function resolveArticleRecord(article) {\n"
        "  return enforceArticlePolicy({ ...article, ...getActiveArticlePolicyOverride(article) }, getArticleSectionRecord(article.section));\n"
        "}\n"
        "export function listArticleRecords() {\n"
        "  return ARTICLE_REGISTRY.map(resolveArticleRecord);\n"
        "}\n"
        "export function getArticleRecord() {\n"
        "  const article = ARTICLE_REGISTRY[0];\n"
        "  return article ? resolveArticleRecord(article) : null;\n"
        "}\n",
        encoding="utf-8",
    )
    (static / "article-meta.js").write_text(
        "const ARTICLE_BODY_LIBRARY = {\n};\n\n"
        "export function buildArticleContent() {\n"
        '  const article = { slug: "legacy-001" };\n'
        "  const customBody = ARTICLE_BODY_LIBRARY[article.slug];\n"
        "  return customBody;\n"
        "}\n",
        encoding="utf-8",
    )
    tests = repo_root / "tests"
    tests.mkdir()
    (tests / "test_web.py").write_text(
        'ARTICLE_CACHE_TOKEN = "old-token"\n\n'
        "DAILY_PUBLIC_ARTICLE_PATHS = [\n"
        "]\n\n"
        "PUBLIC_ARTICLE_PATHS = [\n"
        "    *DAILY_PUBLIC_ARTICLE_PATHS,\n"
        "]\n",
        encoding="utf-8",
    )


def test_collect_ready_runs_skips_reviewer_reject(tmp_path: Path) -> None:
    queue_root = tmp_path / "queue"
    run_dir = tmp_path / "runs" / "run-rejected"
    _write_run(queue_root, run_dir, make_publishable_article(), verdict="REJECT")

    ready = publisher.collect_ready_runs(queue_root, tmp_path / "state")

    assert ready == []
    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["quarantined_runs"][0]["reason"] == "reviewer did not cleanly approve every article"


def test_collect_ready_runs_accepts_non_blocking_review_observations(tmp_path: Path) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "run-observations"
    _write_run(queue_root, run_dir, make_publishable_article("OBS-READY"))
    review = publisher._read_json(run_dir / "review.json")
    review["articles"][0]["non_blocking_observations"] = [
        {"code": "scene_density_check", "message": "具體場景充足。"}
    ]
    _write_json(run_dir / "review.json", review)

    ready = publisher.collect_ready_runs(queue_root, state_root)

    assert [state["run_id"] for state, _candidate, _review in ready] == [run_dir.name]
    assert not (state_root / "ledger.json").exists()


def test_collect_ready_runs_keeps_legacy_approve_with_findings_quarantined(
    tmp_path: Path,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "run-legacy-ambiguous"
    _write_run(queue_root, run_dir, make_publishable_article("LEGACY-AMBIGUOUS"))
    review = publisher._read_json(run_dir / "review.json")
    review["articles"][0]["findings"] = [
        {"code": "scene_density_check", "message": "具體場景充足。"}
    ]
    _write_json(run_dir / "review.json", review)

    ready = publisher.collect_ready_runs(queue_root, state_root)

    assert ready == []
    ledger = publisher._load_ledger(state_root)
    assert ledger["quarantined_runs"] == [
        {
            "run_id": run_dir.name,
            "reason": publisher.REVIEWER_QUARANTINE_REASON,
            "recorded_at": ledger["quarantined_runs"][0]["recorded_at"],
        }
    ]


def test_collect_ready_runs_exact_selector_excludes_unlisted_ready_run(tmp_path: Path) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    old_run = tmp_path / "runs" / "old-ready-run"
    target_run = tmp_path / "runs" / "target-ja-run"
    _write_run(
        queue_root,
        old_run,
        make_publishable_article("AUTO-OLD"),
        verdict="REJECT",
    )
    _write_run(queue_root, target_run, make_publishable_article("AUTO-TARGET"))

    ready = publisher.collect_ready_runs(
        queue_root,
        state_root,
        limit=10,
        exact_run_ids=[target_run.name],
    )

    assert [state["run_id"] for state, _candidate, _review in ready] == [
        target_run.name
    ]
    assert not (state_root / "ledger.json").exists()


def test_collect_ready_runs_without_exact_selector_keeps_existing_selection(tmp_path: Path) -> None:
    queue_root = tmp_path / "queue"
    target_run = tmp_path / "runs" / "target-ja-run"
    _write_run(queue_root, target_run, make_publishable_article("AUTO-TARGET"))

    ready = publisher.collect_ready_runs(queue_root, tmp_path / "state", limit=10)

    assert [state["run_id"] for state, _candidate, _review in ready] == [
        target_run.name,
    ]


def test_recover_create_review_quarantine_uses_hash_bound_reviewer_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        repo_root,
        queue_root,
        state_root,
        run_dir,
        candidate,
        source_bytes,
        review_bytes,
    ) = _write_review_quarantine_fixture(
        tmp_path,
        run_name="review-quarantine",
        article_id="REVIEW-QUARANTINE",
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )

    preview = publisher.recover_create_review_quarantine(
        repo_root,
        queue_root,
        state_root,
        run_id=run_dir.name,
        expected_quarantine_reason="reviewer did not cleanly approve every article",
        reason="Reviewer contract repaired and exact candidate re-reviewed",
        dry_run=True,
    )
    result = publisher.recover_create_review_quarantine(
        repo_root,
        queue_root,
        state_root,
        run_id=run_dir.name,
        expected_quarantine_reason="reviewer did not cleanly approve every article",
        reason="Reviewer contract repaired and exact candidate re-reviewed",
        expected_recovery_digest=preview["recovery_digest"],
    )

    assert result["status"] == "RECOVERED"
    assert result["run_id"] == run_dir.name
    assert publisher._load_ledger(state_root)["quarantined_runs"] == []
    recovery_receipt = publisher._read_json(Path(result["receipt"]))
    assert recovery_receipt["candidate_sha256"] == hashlib.sha256(
        publisher.pipeline.compact_json_bytes(candidate)
    ).hexdigest()
    assert recovery_receipt["source_review_sha256"] == hashlib.sha256(
        source_bytes
    ).hexdigest()
    assert recovery_receipt["review_sha256"] == hashlib.sha256(review_bytes).hexdigest()
    ready = publisher.collect_ready_runs(
        queue_root,
        state_root,
        repo_root=repo_root,
        exact_run_ids=[run_dir.name],
    )
    assert [state["run_id"] for state, _candidate, _review in ready] == [run_dir.name]


def test_recover_create_review_quarantine_rejects_post_dry_run_ledger_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, queue_root, state_root, run_dir, *_ = _write_review_quarantine_fixture(
        tmp_path,
        run_name="review-quarantine-drift",
        article_id="REVIEW-QUARANTINE-DRIFT",
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )
    preview = publisher.recover_create_review_quarantine(
        repo_root,
        queue_root,
        state_root,
        run_id=run_dir.name,
        expected_quarantine_reason=publisher.REVIEWER_QUARANTINE_REASON,
        reason="Reviewer contract repaired and exact candidate re-reviewed",
        dry_run=True,
    )
    drifted = publisher._load_ledger(state_root)
    drifted["translation_deferred_runs"].append(
        {
            "run_id": "peer-run",
            "reason": "peer-state",
            "recorded_at": "2026-09-19T00:01:00+08:00",
        }
    )
    _write_json(publisher._ledger_path(state_root), drifted)

    with pytest.raises(
        publisher.PublishBlocked,
        match="state differs from approved dry-run",
    ):
        publisher.recover_create_review_quarantine(
            repo_root,
            queue_root,
            state_root,
            run_id=run_dir.name,
            expected_quarantine_reason=publisher.REVIEWER_QUARANTINE_REASON,
            reason="Reviewer contract repaired and exact candidate re-reviewed",
            expected_recovery_digest=preview["recovery_digest"],
        )

    assert publisher._load_ledger(state_root)["quarantined_runs"][0]["run_id"] == run_dir.name


def test_recover_create_review_quarantine_does_not_claim_recovered_before_ledger_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, queue_root, state_root, run_dir, *_ = _write_review_quarantine_fixture(
        tmp_path,
        run_name="review-quarantine-io",
        article_id="REVIEW-QUARANTINE-IO",
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )
    preview = publisher.recover_create_review_quarantine(
        repo_root,
        queue_root,
        state_root,
        run_id=run_dir.name,
        expected_quarantine_reason=publisher.REVIEWER_QUARANTINE_REASON,
        reason="Reviewer contract repaired and exact candidate re-reviewed",
        dry_run=True,
    )
    original_atomic_write = publisher._atomic_write_json
    ledger_path = publisher._ledger_path(state_root)

    def fail_ledger_write(path: Path, payload: object) -> None:
        if path == ledger_path:
            raise OSError("synthetic ledger write failure")
        original_atomic_write(path, payload)

    monkeypatch.setattr(publisher, "_atomic_write_json", fail_ledger_write)
    with pytest.raises(OSError, match="synthetic ledger write failure"):
        publisher.recover_create_review_quarantine(
            repo_root,
            queue_root,
            state_root,
            run_id=run_dir.name,
            expected_quarantine_reason=publisher.REVIEWER_QUARANTINE_REASON,
            reason="Reviewer contract repaired and exact candidate re-reviewed",
            expected_recovery_digest=preview["recovery_digest"],
        )

    receipts = list(
        (state_root / "evidence" / "review-quarantine-recovery").glob("*.json")
    )
    assert len(receipts) == 1
    assert publisher._read_json(receipts[0])["status"] == "RECOVERY_AUTHORIZED"


def test_collect_ready_runs_excludes_only_authoritative_superseded_create(
    tmp_path: Path,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    superseded_run = tmp_path / "runs" / "superseded-create"
    pending_run = tmp_path / "runs" / "pending-create"
    _write_run(queue_root, superseded_run, make_publishable_article("SUPERSEDED-001"))
    _write_run(queue_root, pending_run, make_publishable_article("PENDING-001"))
    ledger = publisher._load_ledger(state_root)
    ledger["superseded_runs"] = [
        {
            "run_id": superseded_run.name,
            "article_ids": ["SUPERSEDED-001"],
            "recorded_at": "2026-08-26T00:00:00+00:00",
        }
    ]
    _write_json(publisher._ledger_path(state_root), ledger)

    ready = publisher.collect_ready_runs(queue_root, state_root, limit=10)

    assert [state["run_id"] for state, _candidate, _review in ready] == [
        pending_run.name
    ]


@pytest.mark.parametrize(
    ("superseded_entry", "message"),
    [
        (
            {"run_id": "target-run", "article_ids": "TARGET-001"},
            "superseded ledger identity mismatch",
        ),
        (
            {"run_id": "target-run", "article_ids": ["OTHER-001"]},
            "superseded ledger identity mismatch",
        ),
        (
            {"run_id": "target-run", "article_ids": ["TARGET-001", "TARGET-001"]},
            "superseded ledger identity mismatch",
        ),
    ],
)
def test_collect_ready_runs_superseded_owner_fails_closed_on_identity_drift(
    tmp_path: Path,
    superseded_entry: dict[str, object],
    message: str,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    target_run = tmp_path / "runs" / "target-run"
    _write_run(queue_root, target_run, make_publishable_article("TARGET-001"))
    ledger = publisher._load_ledger(state_root)
    ledger["superseded_runs"] = [superseded_entry]
    _write_json(publisher._ledger_path(state_root), ledger)

    with pytest.raises(publisher.PublishBlocked, match=message):
        publisher.collect_ready_runs(queue_root, state_root, limit=10)


def test_collect_ready_runs_superseded_conflict_with_published_fails_closed(
    tmp_path: Path,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    target_run = tmp_path / "runs" / "target-run"
    _write_run(queue_root, target_run, make_publishable_article("TARGET-001"))
    ledger = publisher._load_ledger(state_root)
    ledger["published_runs"] = [{"run_id": target_run.name, "article_ids": ["TARGET-001"]}]
    ledger["superseded_runs"] = [{"run_id": target_run.name, "article_ids": ["TARGET-001"]}]
    _write_json(publisher._ledger_path(state_root), ledger)

    with pytest.raises(publisher.PublishBlocked, match="ledger lifecycle conflict"):
        publisher.collect_ready_runs(queue_root, state_root, limit=10)


def _write_exact_fresh_ja_translation_run(
    queue_root: Path,
    run_dir: Path,
    *,
    run_id: str = "auto-i18n-ja-fresh-001",
    locale: str = "ja",
    source_article_id: str = "V2-NEW-001",
    replacement_of: str | None = None,
) -> None:
    _write_json(
        run_dir / "brief.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "mode": "translate_existing",
            "articles": [
                {
                    "translation_id": f"{source_article_id}:{locale}",
                    "locale": locale,
                    "source_article_id": source_article_id,
                    "source_path": "/articles/mbti/v2-new-001",
                    "source_sha256": "a" * 64,
                    "source": {
                        "article_id": source_article_id,
                        "canonical_path": "/articles/mbti/v2-new-001",
                        "title": "元記事",
                        "description": "元記事の説明です。",
                        "answer": "元記事の回答です。",
                        "tags": ["性格"],
                        "faq": [{"question": "質問ですか？", "answer": "回答です。"}],
                        "bodySections": [
                            {"heading": "概要", "paragraphs": ["元記事の段落です。"]}
                        ],
                    },
                }
            ],
        },
    )
    state: dict[str, object] = {
        "schema_version": 1,
        "run_id": run_id,
        "run_dir": str(run_dir),
        "status": "complete",
        "result": {"candidate": str(run_dir / "candidate.json")},
    }
    if replacement_of is not None:
        state["replacement_of"] = replacement_of
    _write_json(
        queue_root / "runs" / f"{run_id}.json",
        state,
    )


@pytest.mark.parametrize(
    ("run_id", "locale", "source_article_id", "replacement_of", "error"),
    [
        ("auto-i18n-ko-fresh-001", "ko", "V2-NEW-001", None, "must be JA"),
        ("auto-i18n-ja-fresh-001-replacement-01", "ja", "V2-NEW-001", None, "replacement lineage"),
        ("auto-i18n-ja-fresh-001", "ja", "LEGACY-001", None, "i18n-new"),
        ("auto-i18n-ja-fresh-001", "ja", "V2-NEW-001", "prior-run", "replacement lineage"),
    ],
)
def test_exact_fresh_ja_selector_rejects_non_fresh_or_wrong_lane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_id: str,
    locale: str,
    source_article_id: str,
    replacement_of: str | None,
    error: str,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / run_id
    _write_exact_fresh_ja_translation_run(
        queue_root,
        run_dir,
        run_id=run_id,
        locale=locale,
        source_article_id=source_article_id,
        replacement_of=replacement_of,
    )
    monkeypatch.setattr(publisher, "legacy_article_ids", lambda _repo: {"LEGACY-001"})

    with pytest.raises(publisher.PublishBlocked, match=error):
        publisher.publish_exact_fresh_ja_translation_run(
            tmp_path,
            queue_root,
            state_root,
            run_id,
        )


def test_exact_fresh_ja_selector_requires_one_existing_fresh_run(
    tmp_path: Path,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"

    with pytest.raises(publisher.PublishBlocked, match="must name exactly one"):
        publisher.publish_exact_fresh_ja_translation_run(
            tmp_path, queue_root, state_root, None
        )

    with pytest.raises(publisher.PublishBlocked, match="not found"):
        publisher.publish_exact_fresh_ja_translation_run(
            tmp_path, queue_root, state_root, "auto-i18n-ja-missing-001"
        )

    with pytest.raises(publisher.PublishBlocked, match="must name exactly one"):
        publisher.publish_exact_fresh_ja_translation_run(
            tmp_path,
            queue_root,
            state_root,
            ["auto-i18n-ja-first-001", "auto-i18n-ja-second-001"],  # type: ignore[arg-type]
        )


def test_exact_fresh_ja_selector_rejects_old_retry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_id = "auto-i18n-ja-fresh-001"
    _write_exact_fresh_ja_translation_run(queue_root, tmp_path / "runs" / run_id)
    _write_json(publisher._retry_path(state_root, "translation", run_id), {"attempts": 1})
    monkeypatch.setattr(publisher, "legacy_article_ids", lambda _repo: set())

    with pytest.raises(publisher.PublishBlocked, match="old retry"):
        publisher.publish_exact_fresh_ja_translation_run(
            tmp_path, queue_root, state_root, run_id
        )


def test_exact_fresh_ja_selector_uses_existing_publisher_transaction_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_id = "auto-i18n-ja-fresh-001"
    _write_exact_fresh_ja_translation_run(queue_root, tmp_path / "runs" / run_id)
    monkeypatch.setattr(publisher, "legacy_article_ids", lambda _repo: set())
    calls: list[dict[str, object]] = []

    def publish_transaction(*args: object, **kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {
            "status": "PUBLISHED_TRANSLATION",
            "run_ids": [run_id],
            "commit_sha": "c" * 40,
            "pushed": True,
        }

    monkeypatch.setattr(publisher, "publish_ready_translation_runs", publish_transaction)

    evidence = publisher.publish_exact_fresh_ja_translation_run(
        tmp_path,
        queue_root,
        state_root,
        run_id,
        push=True,
    )

    assert calls == [
        {
            "max_runs": 1,
            "dry_run": False,
            "push": True,
            "run_tests": True,
            "release_gate": True,
            "exact_run_ids": [run_id],
        }
    ]
    assert evidence["status"] == "PUBLISHED_TRANSLATION"
    assert evidence["run_ids"] == [run_id]
    assert evidence["commit_sha"] == "c" * 40
    assert evidence["pushed"] is True


@pytest.mark.parametrize(
    ("source_run_id", "article_id", "error"),
    [
        ("", "V2-NEW-001", "source run id"),
        ("source-run-001", "LEGACY-001", "i18n-new"),
        ("source-replacement-01", "V2-NEW-001", "replacement lineage"),
    ],
)
def test_prepare_exact_fresh_ja_run_rejects_other_selectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_run_id: str,
    article_id: str,
    error: str,
) -> None:
    monkeypatch.setattr(publisher, "legacy_article_ids", lambda _repo: {"LEGACY-001"})

    with pytest.raises(publisher.PublishBlocked, match=error):
        publisher.prepare_exact_fresh_ja_translation_run(
            tmp_path,
            tmp_path / "queue",
            tmp_path / "state",
            source_run_id,
            article_id,
        )


def test_prepare_exact_fresh_ja_run_uses_existing_queue_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_root = tmp_path / "queue"
    repo_root = Path(__file__).resolve().parents[1]
    source_run_id = "ja-topology-canary-20260806-01"
    article_id = "V2-MBTI-PAIR-ISFJ-ESTJ-LOVE"
    expected_run_id = publisher.multilingual.translation_run_id(source_run_id, article_id, "ja")
    # 舊真實文章尚有 policy migration debt；本測試只以合格來源驗證既有 registration。
    from tests.test_agy_source_authority_contract import new_brief
    source = new_brief()["articles"][0]["source"]
    source["article_id"] = article_id
    enqueue = publisher.multilingual.enqueue_article_translations
    def enqueue_with_current_source(*args, **kwargs):
        return enqueue(*args, **kwargs, source_loader=lambda *_args: source)
    monkeypatch.setattr(publisher.multilingual, "enqueue_article_translations", enqueue_with_current_source)

    record = publisher.prepare_exact_fresh_ja_translation_run(
        repo_root,
        queue_root,
        tmp_path / "state",
        source_run_id,
        article_id,
    )

    assert record["run_id"] == expected_run_id
    assert record["locale"] == "ja"
    state_path = next((queue_root / "runs").glob("*.json"))
    state = publisher._read_json(state_path)
    assert state["run_id"] == expected_run_id
    brief = publisher._read_json(Path(record["run_dir"]) / "brief.json")
    assert brief["run_id"] == expected_run_id
    assert [article["locale"] for article in brief["articles"]] == ["ja"]


def test_publish_ready_runs_exact_selector_does_not_seed_unlisted_translations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    repo_root.mkdir()
    ledger = publisher._load_ledger(state_root)
    ledger["published_runs"] = [
        {
            "run_id": "unlisted-published-run",
            "article_ids": ["UNLISTED-001"],
            "translation_seed_status": "pending",
        }
    ]
    ledger_path = publisher._ledger_path(state_root)
    _write_json(ledger_path, ledger)
    ledger_before = ledger_path.read_bytes()
    unlisted_queue_marker = queue_root / "unlisted-translation-run.json"
    seed_calls: list[tuple[str, str, str]] = []

    def seed_unlisted_translation(
        _repo_root: Path,
        _queue_root: Path,
        *,
        source_run_id: str,
        article_id: str,
        lane: str,
    ) -> list[dict[str, str]]:
        seed_calls.append((source_run_id, article_id, lane))
        _write_json(unlisted_queue_marker, {"run_id": "unlisted-translation-run"})
        return [
            {
                "run_id": "unlisted-translation-run",
                "locale": "ja",
                "run_dir": str(tmp_path / "runs" / "unlisted-translation-run"),
            }
        ]

    monkeypatch.setattr(
        publisher.multilingual,
        "enqueue_article_translations",
        seed_unlisted_translation,
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo_root: [],
    )

    def fake_git(
        _repo_root: Path,
        args: list[str],
        _input_text: str | None = None,
    ) -> str:
        if args == ["rev-parse", "--git-common-dir"]:
            return ".git"
        if args == ["status", "--porcelain"]:
            return ""
        if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]):
            return "a" * 40
        return ""

    with pytest.raises(publisher.PublishBlocked, match="missing or ambiguous"):
        publisher.publish_ready_runs(
            repo_root,
            queue_root,
            state_root,
            git=fake_git,
            run_tests=False,
            release_gate=False,
            max_runs=1, exact_run_ids=["target-ja-run"],
        )

    assert seed_calls == []
    assert ledger_path.read_bytes() == ledger_before
    assert not unlisted_queue_marker.exists()


def test_recover_exhausted_create_retry_dry_run_is_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "run-exhausted"
    _write_run(queue_root, run_dir, make_publishable_article())
    retry_path = _write_exhausted_create_retry(state_root, run_dir.name)
    before = retry_path.read_bytes()
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )

    result = publisher.recover_exhausted_create_retries(
        repo_root,
        queue_root,
        state_root,
        run_ids=[run_dir.name],
        expected_error="test_web hub display fixture marker not found",
        reason="fixture contract repaired by ac042b42b",
        dry_run=True,
    )

    assert result["status"] == "dry-run"
    assert result["recoverable_runs"] == [run_dir.name]
    assert len(result["recovery_digest"]) == 64
    assert retry_path.read_bytes() == before
    assert not (state_root / "evidence/retry-recovery").exists()
    assert not (state_root / "publisher.lock").exists()


def test_recover_exhausted_create_retry_resets_budget_with_audit_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "run-exhausted"
    _write_run(queue_root, run_dir, make_publishable_article())
    retry_path = _write_exhausted_create_retry(state_root, run_dir.name)
    before = retry_path.read_bytes()
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )

    preview = publisher.recover_exhausted_create_retries(
        repo_root,
        queue_root,
        state_root,
        run_ids=[run_dir.name],
        expected_error="test_web hub display fixture marker not found",
        reason="fixture contract repaired by ac042b42b",
        dry_run=True,
    )
    result = publisher.recover_exhausted_create_retries(
        repo_root,
        queue_root,
        state_root,
        run_ids=[run_dir.name],
        expected_error="test_web hub display fixture marker not found",
        reason="fixture contract repaired by ac042b42b",
        expected_recovery_digest=preview["recovery_digest"],
    )

    assert result["status"] == "RECOVERED"
    assert result["recovered_runs"] == [run_dir.name]
    retry = publisher._read_json(retry_path)
    assert retry["attempts"] == 0
    assert retry["eligibility"] == "recovered"
    assert retry["candidate_preserved"] is True
    assert retry["recovered_from_retry_sha256"] == publisher._bytes_sha256(before)
    receipt = publisher._read_json(Path(retry["evidence"]))
    assert receipt["status"] == "RECOVERED"
    assert receipt["run_id"] == run_dir.name
    assert receipt["source_retry_sha256"] == publisher._bytes_sha256(before)
    assert receipt["reason"] == "fixture contract repaired by ac042b42b"
    ready = publisher.collect_ready_runs(
        queue_root,
        state_root,
        repo_root=repo_root,
    )
    assert [state["run_id"] for state, _candidate, _review in ready] == [
        run_dir.name
    ]


def test_recover_exhausted_rewrite_retry_resets_budget_with_hash_bound_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "rewrite-exhausted"
    _write_rewrite_run(queue_root, run_dir, make_rewrite_article())
    create_retry_path = _write_exhausted_create_retry(state_root, run_dir.name)
    retry = publisher._read_json(create_retry_path)
    evidence_path = Path(retry["evidence"])
    rewrite_retry_path = publisher._retry_path(state_root, "rewrite", run_dir.name)
    retry["phase"] = "rewrite"
    evidence = publisher._read_json(evidence_path)
    evidence["phase"] = "rewrite"
    _write_json(evidence_path, evidence)
    _write_json(rewrite_retry_path, retry)
    create_retry_path.unlink()
    ledger = publisher._load_ledger(state_root)
    ledger["quarantined_runs"].append({"run_id": run_dir.name, "reason": "publisher only supports create mode"})
    _write_json(publisher._ledger_path(state_root), ledger)
    monkeypatch.setattr(publisher.pipeline, "load_publication_reference_corpus", lambda _repo: [])
    monkeypatch.setattr(publisher, "_rewrite_findings_for_run", lambda *_args, **_kwargs: [])

    preview = publisher.recover_exhausted_create_retries(
        repo_root, queue_root, state_root, run_ids=[run_dir.name],
        expected_error="test_web hub display fixture marker not found",
        reason="舊版發布測試已由 target 7b3193e862 修復",
        dry_run=True, phase="rewrite",
        expected_quarantine_reason="publisher only supports create mode",
    )
    result = publisher.recover_exhausted_create_retries(
        repo_root, queue_root, state_root, run_ids=[run_dir.name],
        expected_error="test_web hub display fixture marker not found",
        reason="舊版發布測試已由 target 7b3193e862 修復",
        expected_recovery_digest=preview["recovery_digest"], phase="rewrite",
        expected_quarantine_reason="publisher only supports create mode",
    )

    assert result["status"] == "RECOVERED"
    recovered = publisher._read_json(rewrite_retry_path)
    assert recovered["phase"] == "rewrite"
    assert recovered["attempts"] == 0
    assert recovered["eligibility"] == "recovered"
    receipt = publisher._read_json(Path(recovered["evidence"]))
    assert receipt["phase"] == "rewrite"
    assert receipt["candidate_sha256"]
    assert receipt["recovered_quarantine"]["reason"] == "publisher only supports create mode"
    assert publisher._load_ledger(state_root)["quarantined_runs"] == []
    ready = publisher.collect_ready_rewrite_runs(queue_root, state_root)
    assert [state["run_id"] for state, _candidate, _review, _brief in ready] == [run_dir.name]


@pytest.mark.parametrize(
    ("invalid_field", "invalid_value", "message"),
    [
        ("status", "RECOVERY_PENDING", "failure evidence is not fully recovered"),
        ("repo_recovered", False, "failure evidence is not fully recovered"),
        ("retry_status", "unknown", "candidate preservation is not proven"),
        ("error_type", "OSError", "failure type is not bound"),
    ],
)
def test_recover_exhausted_create_retry_rejects_invalid_failure_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_field: str,
    invalid_value: object,
    message: str,
) -> None:
    repo_root = tmp_path / "repo"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "run-exhausted"
    _write_run(queue_root, run_dir, make_publishable_article())
    retry_path = _write_exhausted_create_retry(state_root, run_dir.name)
    retry = publisher._read_json(retry_path)
    evidence_path = Path(retry["evidence"])
    evidence = publisher._read_json(evidence_path)
    evidence[invalid_field] = invalid_value
    _write_json(evidence_path, evidence)
    before = retry_path.read_bytes()
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )

    with pytest.raises(publisher.PublishBlocked, match=message):
        publisher.recover_exhausted_create_retries(
            repo_root,
            queue_root,
            state_root,
            run_ids=[run_dir.name],
            expected_error="test_web hub display fixture marker not found",
            reason="fixture contract repaired by ac042b42b",
            expected_recovery_digest="0" * 64,
        )

    assert retry_path.read_bytes() == before


def test_recover_exhausted_create_retry_rejects_error_or_ledger_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "run-exhausted"
    _write_run(queue_root, run_dir, make_publishable_article())
    retry_path = _write_exhausted_create_retry(state_root, run_dir.name)
    before = retry_path.read_bytes()
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )

    with pytest.raises(publisher.PublishBlocked, match="retry error differs"):
        publisher.recover_exhausted_create_retries(
            repo_root,
            queue_root,
            state_root,
            run_ids=[run_dir.name],
            expected_error="different failure",
            reason="fixture contract repaired by ac042b42b",
            expected_recovery_digest="0" * 64,
        )

    ledger = publisher._load_ledger(state_root)
    ledger["published_runs"].append({"run_id": run_dir.name})
    _write_json(publisher._ledger_path(state_root), ledger)
    with pytest.raises(publisher.PublishBlocked, match="already published"):
        publisher.recover_exhausted_create_retries(
            repo_root,
            queue_root,
            state_root,
            run_ids=[run_dir.name],
            expected_error="test_web hub display fixture marker not found",
            reason="fixture contract repaired by ac042b42b",
            expected_recovery_digest="0" * 64,
        )

    assert retry_path.read_bytes() == before


def test_recover_exhausted_create_retry_rejects_post_dry_run_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "run-exhausted"
    _write_run(queue_root, run_dir, make_publishable_article())
    retry_path = _write_exhausted_create_retry(state_root, run_dir.name)
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )
    preview = publisher.recover_exhausted_create_retries(
        repo_root,
        queue_root,
        state_root,
        run_ids=[run_dir.name],
        expected_error="test_web hub display fixture marker not found",
        reason="fixture contract repaired by ac042b42b",
        dry_run=True,
    )
    retry = publisher._read_json(retry_path)
    retry["last_attempt_at"] = "2026-07-30T12:01:00+08:00"
    _write_json(retry_path, retry)
    changed = retry_path.read_bytes()

    with pytest.raises(
        publisher.PublishBlocked,
        match="state differs from approved dry-run",
    ):
        publisher.recover_exhausted_create_retries(
            repo_root,
            queue_root,
            state_root,
            run_ids=[run_dir.name],
            expected_error="test_web hub display fixture marker not found",
            reason="fixture contract repaired by ac042b42b",
            expected_recovery_digest=preview["recovery_digest"],
        )

    assert retry_path.read_bytes() == changed
    assert not (state_root / "evidence/retry-recovery").exists()


def test_policy_v2_scheduler_rejection_is_terminal_and_never_enters_retry_loop(
    tmp_path: Path,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "policy-reject"
    article = make_publishable_article("POLICY-REJECT")
    _write_run(queue_root, run_dir, article)
    candidate_path = run_dir / "candidate.json"
    candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
    candidate["articles"][0]["publicationPolicy"]["author"]["name"] = "不明作者"
    _write_json(candidate_path, candidate)

    assert publisher.collect_ready_runs(queue_root, state_root) == []
    evidence_path = publisher._policy_rejection_path(state_root, "create", "policy-reject")
    first = evidence_path.read_bytes()
    assert publisher.collect_ready_runs(queue_root, state_root) == []

    evidence = json.loads(first)
    assert evidence["status"] == "POLICY_REJECTED"
    assert evidence["terminal"] is True
    assert evidence["retry_eligible"] is False
    assert evidence["policy_version"] == publisher.pipeline.publication_policy_version()
    assert evidence["validator_result"] == "FAIL"
    assert evidence["article_ids"] == ["POLICY-REJECT"]
    assert evidence["input_hash"]
    assert evidence_path.read_bytes() == first
    assert not publisher._retry_path(state_root, "create", "policy-reject").exists()


@pytest.mark.parametrize(
    ("invalid_shape", "expected_code"),
    [
        ("body_too_long", "body_length"),
        ("section_count", "invalid_candidate_contract"),
    ],
)
def test_canonical_rewrite_profile_rejection_is_terminal_before_release_suite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_shape: str,
    expected_code: str,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / f"rewrite-{invalid_shape}"
    article = make_rewrite_article("LEGACY-POLICY-REJECT")
    if invalid_shape == "body_too_long":
        article["bodySections"][0]["paragraphs"][0] += "過長內容" * 300
    else:
        article["bodySections"] = article["bodySections"][:4]
    _write_rewrite_run(queue_root, run_dir, article)
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )

    assert publisher.collect_ready_rewrite_runs(
        queue_root,
        state_root,
        repo_root=tmp_path,
    ) == []

    evidence_path = publisher._policy_rejection_path(
        state_root,
        "rewrite",
        run_dir.name,
    )
    evidence = publisher._read_json(evidence_path)
    assert evidence["terminal"] is True
    assert evidence["retry_eligible"] is False
    assert expected_code in evidence["failure_codes"]
    assert not publisher._retry_path(
        state_root,
        "rewrite",
        run_dir.name,
    ).exists()


def test_policy_v2_required_finding_cannot_use_publisher_override() -> None:
    article = make_publishable_article("POLICY-OVERRIDE")
    article["publicationPolicy"]["author"]["url"] = "https://example.com/untrusted"
    review = {
        "schema_version": 1,
        "run_id": "policy-override",
        "articles": [
            {
                "article_id": article["id"],
                "candidate_sha256": article_sha256(article),
                "verdict": "REJECT",
                "findings": [{"code": "author_identity", "message": "作者 identity 不一致"}],
            }
        ],
    }
    approval = publisher.pipeline.build_approval(
        "policy-override",
        [article],
        review,
        {str(article["id"]): "OVERRIDE_APPROVE"},
        "publisher-test",
        {str(article["id"]): "人工 override"},
    )

    with pytest.raises(ValueError, match="cannot be overridden"):
        publisher.pipeline.validate_apply_gate([article], review, approval)


def test_policy_v2_run_prerender_passes_explicit_rewrite_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(
        publisher,
        "_run_checked",
        lambda _repo, command, **_kwargs: commands.append(command),
    )

    publisher._run_prerender(
        tmp_path,
        required_article_modes={"LEGACY-001": "rewrite_existing_body"},
    )

    assert len(commands) == 1
    assert "--required-article-mode" in commands[0]
    assert "LEGACY-001=rewrite_existing_body" in commands[0]


def test_run_prerender_times_out_with_observable_fail_closed_diagnostic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command: list[str] = []

    def never_finishes(
        args: list[str],
        *,
        cwd: Path,
        check: bool,
        timeout: float | None = None,
    ) -> None:
        command.extend(args)
        assert cwd == tmp_path
        assert check is True
        assert timeout == 300
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(publisher.subprocess, "run", never_finishes)

    with pytest.raises(publisher.PrerenderTimeout) as raised:
        publisher._run_prerender(tmp_path)

    assert raised.value.diagnostic == {
        "command": command,
        "cwd": str(tmp_path),
        "elapsed_seconds": pytest.approx(0.0, abs=1.0),
        "timeout_seconds": 300,
        "process_outcome": "timed_out",
    }


def test_run_prerender_preserves_policy_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject_for_policy(_repo: Path, command: list[str], **_kwargs: object) -> None:
        output_index = command.index("--policy-failure-output") + 1
        Path(command[output_index]).write_text(
            json.dumps(
                {
                    "article_ids": ["LEGACY-001"],
                    "failure_codes": ["initial_html_complete"],
                }
            ),
            encoding="utf-8",
        )
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(publisher, "_run_checked", reject_for_policy)

    with pytest.raises(publisher.PolicyRejected, match="initial_html_complete"):
        publisher._run_prerender(tmp_path)


def test_policy_v2_noop_rewrite_apply_fails_before_modified_is_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    article = make_rewrite_article("LEGACY-NOOP")
    article["current_body_sha256"] = body_sha256(article["bodySections"])
    candidate = {
        "schema_version": 1,
        "run_id": "rewrite-noop",
        "mode": "rewrite_existing_body",
        "articles": [article],
    }
    monkeypatch.setattr(publisher, "_assert_rewrite_source_matches", lambda *_args: None)
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )

    with pytest.raises(publisher.PublishBlocked, match="no_substantive_change"):
        publisher.apply_rewrite_release(tmp_path, "rewrite-noop", [candidate])

    assert not (tmp_path / "app/web/static").exists()


def test_apply_rewrite_release_uses_inventory_slug_for_body_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _minimal_article_static(tmp_path)
    article = make_rewrite_article("EXPANSION-50D-FORTUNE-0039", "fortune-0039")
    candidate = {
        "schema_version": 1,
        "run_id": "rewrite-split-slug",
        "mode": "rewrite_existing_body",
        "articles": [article],
    }
    monkeypatch.setattr(
        publisher.pipeline,
        "_existing_rewrite_inventory",
        lambda _repo: {
            "EXPANSION-50D-FORTUNE-0039": {
                "record": {
                    "id": "EXPANSION-50D-FORTUNE-0039",
                    "product": "astrology",
                    "articleCategory": "astrology",
                    "serial": "astrology-0001",
                    "slug": "yongshen-meaning",
                    "urlSlug": "fortune-0039",
                    "primaryKeyword": "舊文測試",
                    "title": "舊文測試標題",
                },
                "currentBody": [
                    {
                        "heading": "舊內容",
                        "paragraphs": [_long("舊文原始內容。")],
                    }
                ],
            }
        },
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "required_policy_findings",
        lambda _findings: [],
    )

    changed = publisher.apply_rewrite_release(
        tmp_path,
        "rewrite-split-slug",
        [candidate],
    )

    module = tmp_path / "app/web/static/article-rewrite-rewrite-split-slug.js"
    assert module in changed
    text = module.read_text(encoding="utf-8")
    assert '"yongshen-meaning": [' in text
    assert '"fortune-0039": [' not in text
    policy_marker = (
        "export const AGY_REWRITE_SPLIT_SLUG_REWRITE_POLICY_OVERRIDES = "
    )
    policy_payload = json.loads(
        text.split(policy_marker, maxsplit=1)[1].strip().removesuffix(";")
    )
    override = policy_payload["EXPANSION-50D-FORTUNE-0039"]
    assert set(override) == {"updated", "publicationPolicy"}
    assert override["updated"] == "2026-07-25"
    assert override["publicationPolicy"]["published"] == "2026-07-01"
    assert override["publicationPolicy"]["modified"] == override["updated"]
    assert override["publicationPolicy"]["changeType"] == "substantive_rewrite"
    registry = (tmp_path / "app/web/static/article-registry.js").read_text(
        encoding="utf-8"
    )
    assert "REWRITE_POLICY_OVERRIDES[article.id] || {}" in registry
    assert "ARTICLE_REGISTRY.map(resolveArticleRecord)" in registry
    assert "return article ? resolveArticleRecord(article) : null" in registry


def test_apply_rewrite_release_refuses_to_overwrite_existing_release_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _minimal_article_static(tmp_path)
    article = make_rewrite_article("EXPANSION-50D-FORTUNE-0039", "fortune-0039")
    candidate = {
        "schema_version": 1,
        "run_id": "rewrite-collision",
        "mode": "rewrite_existing_body",
        "articles": [article],
    }
    monkeypatch.setattr(
        publisher,
        "_assert_rewrite_source_matches",
        lambda _repo, _candidates: {
            article["article_id"]: {
                "record": {"slug": "yongshen-meaning"},
            }
        },
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "required_policy_findings",
        lambda _findings: [],
    )
    module = (
        tmp_path
        / "app/web/static/article-rewrite-agy-rewrite-20260731-01.js"
    )
    module.write_text("existing release\n", encoding="utf-8")

    with pytest.raises(
        publisher.PublishBlocked,
        match="rewrite release id already exists",
    ):
        publisher.apply_rewrite_release(
            tmp_path,
            "agy-rewrite-20260731-01",
            [candidate],
        )

    assert module.read_text(encoding="utf-8") == "existing release\n"


def test_apply_rewrite_release_reuses_validated_inventory_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _minimal_article_static(tmp_path)
    article = make_rewrite_article("EXPANSION-50D-FORTUNE-0039", "fortune-0039")
    candidate = {
        "schema_version": 1,
        "run_id": "rewrite-inventory-snapshot",
        "mode": "rewrite_existing_body",
        "articles": [article],
    }
    current_body = [
        {
            "heading": "舊內容",
            "paragraphs": [_long("舊文原始內容。")],
        }
    ]
    valid_record = {
        "id": "EXPANSION-50D-FORTUNE-0039",
        "product": "astrology",
        "articleCategory": "astrology",
        "serial": "astrology-0001",
        "slug": "yongshen-meaning",
        "urlSlug": "fortune-0039",
        "primaryKeyword": "舊文測試",
        "title": "舊文測試標題",
    }
    loads: list[Path] = []

    def load_inventory(repo_root: Path) -> dict[str, object]:
        loads.append(repo_root)
        record = dict(valid_record)
        if len(loads) > 1:
            record["slug"] = "unverified-drift"
        return {
            "EXPANSION-50D-FORTUNE-0039": {
                "record": record,
                "currentBody": current_body,
            }
        }

    monkeypatch.setattr(
        publisher.pipeline,
        "_existing_rewrite_inventory",
        load_inventory,
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "required_policy_findings",
        lambda _findings: [],
    )

    changed = publisher.apply_rewrite_release(
        tmp_path,
        "rewrite-inventory-snapshot",
        [candidate],
    )

    module = tmp_path / "app/web/static/article-rewrite-rewrite-inventory-snapshot.js"
    assert module in changed
    assert loads == [tmp_path]
    text = module.read_text(encoding="utf-8")
    assert '"yongshen-meaning": [' in text
    assert '"unverified-drift": [' not in text


@pytest.mark.parametrize(
    ("invalid_source", "message"),
    [
        ("missing_article", "rewrite source article no longer exists"),
        ("missing_record", "rewrite source record is missing"),
        ("missing_slug", "rewrite source body slug is missing"),
        ("blank_slug", "rewrite source body slug is missing"),
    ],
)
def test_apply_rewrite_release_invalid_inventory_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_source: str,
    message: str,
) -> None:
    article_id = "EXPANSION-50D-FORTUNE-0039"
    article = make_rewrite_article(article_id, "fortune-0039")
    candidate = {
        "schema_version": 1,
        "run_id": "rewrite-invalid-inventory",
        "mode": "rewrite_existing_body",
        "articles": [article],
    }
    record = {
        "id": article_id,
        "product": "astrology",
        "articleCategory": "astrology",
        "serial": "astrology-0001",
        "slug": "yongshen-meaning",
        "urlSlug": "fortune-0039",
        "primaryKeyword": "舊文測試",
        "title": "舊文測試標題",
    }
    source: dict[str, object] = {
        "record": record,
        "currentBody": [
            {
                "heading": "舊內容",
                "paragraphs": [_long("舊文原始內容。")],
            }
        ],
    }
    inventory = {article_id: source}
    if invalid_source == "missing_article":
        inventory = {}
    elif invalid_source == "missing_record":
        source.pop("record")
    elif invalid_source == "missing_slug":
        record.pop("slug")
    else:
        record["slug"] = " \t"

    monkeypatch.setattr(
        publisher.pipeline,
        "_existing_rewrite_inventory",
        lambda _repo: inventory,
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )
    monkeypatch.setattr(
        publisher.pipeline,
        "required_policy_findings",
        lambda _findings: [],
    )

    with pytest.raises(publisher.PublishBlocked, match=message):
        publisher.apply_rewrite_release(
            tmp_path,
            "rewrite-invalid-inventory",
            [candidate],
        )


def test_policy_v2_batch_rejection_marks_only_matching_run_non_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, queue_root, state_root, base_sha = _init_recovery_repo(tmp_path)
    run_id = "rewrite-prerender-policy-reject"
    clean_run_id = "rewrite-prerender-policy-clean"
    run_dir = tmp_path / "runs" / run_id
    clean_run_dir = tmp_path / "runs" / clean_run_id
    candidate = {
        "schema_version": 1,
        "run_id": run_id,
        "mode": "rewrite_existing_body",
        "articles": [make_rewrite_article("LEGACY-PRERENDER-REJECT")],
    }
    _write_json(run_dir / "candidate.json", candidate)
    clean_candidate = {
        "schema_version": 1,
        "run_id": clean_run_id,
        "mode": "rewrite_existing_body",
        "articles": [make_rewrite_article("LEGACY-PRERENDER-CLEAN")],
    }
    _write_json(clean_run_dir / "candidate.json", clean_candidate)
    for selected_run_id, selected_run_dir in (
        (run_id, run_dir),
        (clean_run_id, clean_run_dir),
    ):
        _write_json(
            queue_root / "runs" / f"{selected_run_id}.json",
            {
                "schema_version": 1,
                "run_id": selected_run_id,
                "run_dir": str(selected_run_dir),
                "status": "complete",
                "result": {
                    "candidate": str(selected_run_dir / "candidate.json")
                },
            },
        )
    monkeypatch.setattr(
        publisher,
        "_assert_clean_origin_head",
        lambda _repo, _git: base_sha,
    )

    @publisher._recoverable_publish("rewrite", "rewritten")
    def failing_rewrite(
        repo: Path,
        _queue: Path,
        _state: Path,
        *,
        git: publisher.GitRunner = publisher.run_git,
        _transaction_base_sha: str | None = None,
        _mutation_journal: publisher.MutationJournal | None = None,
    ) -> dict[str, object]:
        assert _mutation_journal is not None
        _mutation_journal.select_runs([run_id, clean_run_id])
        _mutation_journal.begin()
        _mutation_journal.capture(
            lambda: (repo / "app/web/owned.txt").write_text(
                "rewrite mutation\n",
                encoding="utf-8",
            )
        )
        raise publisher.PolicyRejected(
            [
                publisher.pipeline._policy_finding(
                    "LEGACY-PRERENDER-REJECT",
                    "initial_html_complete",
                    "rewrite prerender policy rejection",
                )
            ]
        )

    result = failing_rewrite(repo_root, queue_root, state_root)

    assert result["status"] == "policy_rejected"
    assert result["status"] in publisher.SUCCESS_STATUSES
    assert result["retry_eligible"] is False
    rejection = publisher._read_json(
        publisher._policy_rejection_path(state_root, "rewrite", run_id)
    )
    assert rejection["terminal"] is True
    assert rejection["failure_codes"] == ["initial_html_complete"]
    assert result["policy_rejection_evidence"] == [
        str(publisher._policy_rejection_path(state_root, "rewrite", run_id))
    ]
    assert not publisher._policy_rejection_path(
        state_root,
        "rewrite",
        clean_run_id,
    ).exists()
    retry = publisher._read_json(
        publisher._retry_path(state_root, "rewrite", run_id)
    )
    assert retry["eligibility"] == "non_retryable"
    assert retry["retryable"] is False
    assert not publisher._retry_path(
        state_root,
        "rewrite",
        clean_run_id,
    ).exists()
    assert publisher._retry_eligibility(
        state_root,
        "rewrite",
        clean_run_id,
    ) == "eligible"
    assert subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout == ""


def test_rewrite_full_test_failure_rolls_back_updated_date_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, queue_root, state_root, base_sha = _init_recovery_repo(tmp_path)
    run_id = "rewrite-updated-date-full-test-failure"
    owned = repo_root / "app/web/owned.txt"
    monkeypatch.setattr(
        publisher,
        "_assert_clean_origin_head",
        lambda _repo, _git: base_sha,
    )
    test_commands: list[list[str]] = []

    def fail_full_test(
        _repo: Path,
        command: list[str],
        **_kwargs: object,
    ) -> None:
        test_commands.append(command)
        if command == publisher.TEST_COMMAND:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(publisher, "_run_checked", fail_full_test)

    @publisher._recoverable_publish("rewrite", "rewritten")
    def failing_rewrite(
        repo: Path,
        _queue: Path,
        _state: Path,
        *,
        git: publisher.GitRunner = publisher.run_git,
        _transaction_base_sha: str | None = None,
        _mutation_journal: publisher.MutationJournal | None = None,
    ) -> dict[str, object]:
        assert _transaction_base_sha == base_sha
        assert _mutation_journal is not None
        _mutation_journal.select_runs([run_id])
        _mutation_journal.begin()
        _mutation_journal.capture(
            lambda: owned.write_text(
                "published=2026-07-16\nupdated=2026-08-03\n",
                encoding="utf-8",
            )
        )
        publisher._run_release_tests(repo)
        raise AssertionError("full test failure should abort the transaction")

    result = failing_rewrite(repo_root, queue_root, state_root)

    assert test_commands == [publisher.PREFLIGHT_TEST_COMMAND, publisher.TEST_COMMAND]
    assert result["status"] == "failed_recovered"
    assert result["error_type"] == "CalledProcessError"
    assert owned.read_bytes() == b"base\n"
    assert subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout == ""
    failure = json.loads(Path(str(result["evidence"])).read_text(encoding="utf-8"))
    assert failure["run_ids"] == [run_id]
    assert failure["repo_recovered"] is True
    assert failure["retry_status"] == "candidate_preserved"
    retry = publisher._read_json(
        publisher._retry_path(state_root, "rewrite", run_id)
    )
    assert retry["eligibility"] == "deferred"
    assert retry["retryable"] is True


def test_collect_ready_translation_runs_keeps_reject_deferred_without_blocking_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_agy_source_authority_contract import new_brief
    source = new_brief()["articles"][0]["source"]
    queue_root = tmp_path / "queue"
    for locale, verdict in [("en", "APPROVE"), ("ja", "REJECT")]:
        run_id = f"translate-{locale}"
        run_dir = tmp_path / "runs" / run_id
        article = {
            "article_id": f"AUTO-001:{locale}",
            "locale": locale,
            "source_article_id": "AUTO-001",
        }
        _write_json(
            run_dir / "brief.json",
            {
                "schema_version": 1,
                "run_id": run_id,
                "mode": "translate_existing",
                "articles": [{"source_article_id": "AUTO-001", "source_sha256": "same", "source": source}],
            },
        )
        _write_json(run_dir / "candidate.json", {"run_id": run_id, "mode": "translate_existing", "articles": [article]})
        _write_json(
            run_dir / "review.json",
            {
                "run_id": run_id,
                "articles": [
                    {
                        "article_id": article["article_id"],
                        "verdict": verdict,
                        "hard_failure": verdict != "APPROVE",
                        "findings": [] if verdict == "APPROVE" else [{"code": "reject", "message": "退件"}],
                    }
                ],
            },
        )
        _write_json(
            queue_root / "runs" / f"{run_id}.json",
            {
                "schema_version": 1,
                "run_id": run_id,
                "run_dir": str(run_dir),
                "status": "complete",
                "result": {"candidate": str(run_dir / "candidate.json")},
            },
        )
    monkeypatch.setattr(publisher.multilingual, "validate_translation_candidate", lambda _brief, _candidate: None)
    monkeypatch.setattr(publisher.pipeline, "validate_review", lambda _review, _articles: None)
    monkeypatch.setattr(publisher.multilingual, "translation_findings", lambda _brief, _articles: [])
    monkeypatch.setattr(publisher.multilingual, "load_source_article", lambda _repo, _article_id: source)
    monkeypatch.setattr(publisher.multilingual, "source_sha256", lambda _source: "same")

    state_root = tmp_path / "state"
    assert publisher.collect_ready_runs(queue_root, state_root, limit=10) == []
    ready = publisher.collect_ready_translation_runs(tmp_path, queue_root, state_root, limit=10)

    assert [state["run_id"] for state, _, _, _ in ready] == ["translate-en"]
    ledger = json.loads((state_root / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["translation_deferred_runs"][0]["run_id"] == "translate-ja"
    assert ledger["quarantined_runs"] == []



def test_collect_ready_translation_runs_orders_fresh_runs_by_registered_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_agy_source_authority_contract import new_brief

    source = new_brief()["articles"][0]["source"]
    queue_root = tmp_path / "queue"
    runs = [
        ("translate-older", "en", "2026-09-23T17:20:21+08:00", "zz-older.json"),
        ("translate-newer", "ko", "2026-09-23T17:40:21+08:00", "aa-newer.json"),
    ]
    for run_id, locale, registered_at, state_name in runs:
        run_dir = tmp_path / "runs" / run_id
        article = {
            "article_id": f"AUTO-001:{locale}",
            "locale": locale,
            "source_article_id": "AUTO-001",
        }
        _write_json(
            run_dir / "brief.json",
            {
                "schema_version": 1,
                "run_id": run_id,
                "mode": "translate_existing",
                "articles": [
                    {
                        "source_article_id": "AUTO-001",
                        "source_sha256": "same",
                        "source": source,
                    }
                ],
            },
        )
        _write_json(
            run_dir / "candidate.json",
            {"run_id": run_id, "mode": "translate_existing", "articles": [article]},
        )
        _write_json(
            run_dir / "review.json",
            {
                "run_id": run_id,
                "articles": [
                    {
                        "article_id": article["article_id"],
                        "verdict": "APPROVE",
                        "hard_failure": False,
                        "findings": [],
                    }
                ],
            },
        )
        _write_json(
            queue_root / "runs" / state_name,
            {
                "schema_version": 1,
                "run_id": run_id,
                "run_dir": str(run_dir),
                "registered_at": registered_at,
                "lane": "i18n-new" if locale == "en" else "i18n-rewrite",
                "status": "complete",
                "result": {"candidate": str(run_dir / "candidate.json")},
            },
        )

    monkeypatch.setattr(
        publisher.multilingual, "validate_translation_candidate", lambda _brief, _candidate: None
    )
    monkeypatch.setattr(publisher.pipeline, "validate_review", lambda _review, _articles: None)
    monkeypatch.setattr(
        publisher.multilingual, "translation_findings", lambda _brief, _articles: []
    )
    monkeypatch.setattr(
        publisher.multilingual, "load_source_article", lambda _repo, _article_id: source
    )
    monkeypatch.setattr(publisher.multilingual, "source_sha256", lambda _source: "same")

    ready = publisher.collect_ready_translation_runs(
        tmp_path, queue_root, tmp_path / "state", limit=1
    )

    assert [state["run_id"] for state, _, _, _ in ready] == ["translate-older"]
    rewrite_ready = publisher.collect_ready_translation_runs(
        tmp_path, queue_root, tmp_path / "state", limit=1, lane="i18n-rewrite"
    )
    assert [state["run_id"] for state, _, _, _ in rewrite_ready] == ["translate-newer"]


def _sealed_publisher_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *, current_contract: bool = True,
) -> tuple[dict[str, object], dict[str, object]]:
    from tests.test_agy_source_authority_contract import new_brief
    fixture = approved_stage_fixture(tmp_path, source_contract=new_brief()["articles"][0]["source"] if current_contract else None)
    (fixture["repo_root"] / "pyproject.toml").write_text(
        '[project]\nversion = "0.3.998"\n', encoding="utf-8"
    )
    (fixture["repo_root"] / "package.json").write_text(
        '{"version":"0.3.998"}\n', encoding="utf-8"
    )
    plan = publisher.multilingual.plan_approved_edited_candidate_stage(**fixture["kwargs"])
    receipt = publisher.multilingual.apply_approved_edited_candidate_stage(
        **fixture["kwargs"], expected_plan_digest=plan["plan_digest"]
    )
    brief = json.loads((fixture["run_dir"] / "brief.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(
        publisher.multilingual,
        "load_source_article",
        lambda _repo, _article_id: brief["articles"][0]["source"],
    )
    monkeypatch.setattr(publisher.multilingual, "translation_findings", lambda _brief, _articles: [])
    return fixture, receipt


def _sealed_replacement_publisher_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, native: bool = False,
) -> tuple[dict[str, object], dict[str, object]]:
    from tests.test_agy_source_authority_contract import new_brief
    from tests.test_agy_multilingual_pipeline import native_approved_stage_fixture, native_reviewer_replacement
    factory = native_approved_stage_fixture if native else replacement_approved_stage_fixture
    fixture = factory(tmp_path, source_contract=new_brief()["articles"][0]["source"])
    if native:
        native_reviewer_replacement(fixture)
    (fixture["repo_root"] / "pyproject.toml").write_text('[project]\nversion = "0.3.998"\n', encoding="utf-8")
    (fixture["repo_root"] / "package.json").write_text('{"version":"0.3.998","type":"module"}\n', encoding="utf-8")
    plan = publisher.multilingual.plan_approved_edited_candidate_stage(**fixture["kwargs"])
    receipt = publisher.multilingual.apply_approved_edited_candidate_stage(
        **fixture["kwargs"], expected_plan_digest=plan["plan_digest"]
    )
    brief = json.loads((fixture["run_dir"] / "brief.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(publisher.multilingual, "load_source_article", lambda _repo, _article_id: brief["articles"][0]["source"])
    monkeypatch.setattr(publisher.multilingual, "translation_findings", lambda _brief, _articles: [])
    return fixture, receipt


def _sealed_publisher_roots(fixture: dict[str, object]) -> tuple[Path, Path, Path]:
    queue_state_path = fixture["queue_state_path"]
    publisher_ledger_path = fixture["publisher_ledger_path"]
    return fixture["repo_root"], queue_state_path.parents[1], publisher_ledger_path.parent


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def test_collect_ready_translation_runs_selects_valid_approved_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, receipt = _sealed_publisher_fixture(tmp_path, monkeypatch)
    repo_root, queue_root, state_root = _sealed_publisher_roots(fixture)

    ready = publisher.collect_ready_translation_runs(
        repo_root, queue_root, state_root, exact_run_ids=[fixture["kwargs"]["expected_run_id"]]
    )

    assert len(ready) == 1
    assert ready[0][2] == fixture["candidate"]
    assert ready[0][0]["_approved_revision_stage"]["receipt_sha256"] == hashlib.sha256(
        Path(receipt["receipt_path"]).read_bytes()
    ).hexdigest()
    assert ready[0][0]["_approved_revision_stage"]["terminal_owner"]["kind"] == "continuation_generation"


@pytest.mark.parametrize("damage", ["missing_current", "tampered_payload"])
def test_collect_ready_translation_runs_rejects_missing_or_tampered_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    fixture, receipt = _sealed_publisher_fixture(tmp_path, monkeypatch)
    repo_root, queue_root, state_root = _sealed_publisher_roots(fixture)
    if damage == "missing_current":
        Path(receipt["current_seal_path"]).unlink()
    else:
        payload_path = Path(receipt["payload_path"])
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        payload["candidate"]["run_id"] = "tampered"
        _write_json(payload_path, payload)

    assert publisher.collect_ready_translation_runs(repo_root, queue_root, state_root) == []
    ledger = json.loads((state_root / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["translation_deferred_runs"][0]["run_id"] == fixture["kwargs"]["expected_run_id"]


@pytest.mark.parametrize("lifecycle", ["deferred", "published"])
def test_collect_ready_translation_runs_does_not_bypass_ledger_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lifecycle: str,
) -> None:
    fixture, _receipt = _sealed_publisher_fixture(tmp_path, monkeypatch)
    repo_root, queue_root, state_root = _sealed_publisher_roots(fixture)
    ledger_path = fixture["publisher_ledger_path"]
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    key = "translation_deferred_runs" if lifecycle == "deferred" else "translation_published_runs"
    ledger[key].append({"run_id": fixture["kwargs"]["expected_run_id"]})
    _write_json(ledger_path, ledger)

    assert publisher.collect_ready_translation_runs(repo_root, queue_root, state_root) == []


@pytest.mark.parametrize("reason", ["reviewer rejection", "publisher only supports create mode"])
@pytest.mark.parametrize("quarantined", [True, False])
@pytest.mark.parametrize("lane", ["i18n-new", "i18n-rewrite"])
def test_collect_ready_translation_runs_respects_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    quarantined: bool,
    lane: str,
    reason: str,
) -> None:
    run_id = "translation-quarantine-fixture"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "translation"
    state_path = tmp_path / "run.json"
    state = {"run_id": run_id, "run_dir": str(run_dir), "lane": lane, "status": "complete"}
    brief = {"mode": "translate_existing", "articles": [{"source_article_id": "SOURCE-01", "source_sha256": "same"}]}
    candidate = {"run_id": run_id, "articles": [{"article_id": "SOURCE-01:en", "source_article_id": "SOURCE-01", "locale": "en"}]}
    review = {"run_id": run_id}
    _write_json(state_root / "ledger.json", {
        "schema_version": 1,
        "quarantined_runs": ([{"run_id": run_id, "reason": reason}] if quarantined else []),
    })
    _write_json(state_path, state)
    _write_json(run_dir / "brief.json", brief)
    _write_json(run_dir / "candidate.json", candidate)
    _write_json(run_dir / "review.json", review)
    monkeypatch.setattr(publisher, "_selected_run_files", lambda *_args: [state_path])
    monkeypatch.setattr(publisher, "_retry_eligible", lambda *_args: True)
    monkeypatch.setattr(publisher.multilingual, "read_translation_brief_payload", lambda *_args: brief)
    monkeypatch.setattr(publisher.multilingual, "validate_translation_candidate", lambda *_args: None)
    monkeypatch.setattr(publisher.pipeline, "validate_review", lambda *_args: None)
    monkeypatch.setattr(publisher, "_review_is_clean_approve", lambda *_args: True)
    monkeypatch.setattr(publisher.multilingual, "translation_findings", lambda *_args: [])
    monkeypatch.setattr(publisher.multilingual, "validate_source_contract", lambda *_args: None)
    monkeypatch.setattr(publisher.multilingual, "load_source_article", lambda *_args: {})
    monkeypatch.setattr(publisher.multilingual, "source_sha256", lambda *_args: "same")

    ready = publisher.collect_ready_translation_runs(tmp_path, tmp_path, state_root, lane=lane)
    assert len(ready) == (0 if quarantined else 1)
    if quarantined:
        with pytest.raises(publisher.PublishBlocked, match="no longer eligible"):
            publisher._revalidate_selected_run_state(state_root, [(state, brief, candidate, review)], "translation")


def test_approved_stage_publisher_dry_run_has_zero_runtime_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, _receipt = _sealed_publisher_fixture(tmp_path, monkeypatch)
    repo_root, queue_root, state_root = _sealed_publisher_roots(fixture)
    (repo_root / ".git").mkdir()
    (repo_root / ".git" / "agy-content-publisher.transaction.lock").touch()
    (state_root / "publisher.lock").touch()
    monkeypatch.setattr(publisher, "_assert_clean_origin_head", lambda _repo, _git: "b" * 40)
    fake_git = lambda _repo, args, _input=None: ".git" if args == ["rev-parse", "--git-common-dir"] else ""
    before = _tree_bytes(tmp_path)

    result = publisher.publish_ready_translation_runs(
        repo_root, queue_root, state_root, dry_run=True, git=fake_git,
        max_runs=1, exact_run_ids=[fixture["kwargs"]["expected_run_id"]]
    )

    assert result["status"] == "dry-run"
    assert _tree_bytes(tmp_path) == before


@pytest.mark.parametrize("native", [False, True])
def test_replacement_publisher_dry_run_recomputes_after_bytes_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool,
) -> None:
    fixture, _receipt = _sealed_replacement_publisher_fixture(tmp_path, monkeypatch, native=native)
    repo_root, queue_root, state_root = _sealed_publisher_roots(fixture)
    monkeypatch.setattr(publisher, "_public_article_count", lambda _repo: 1)
    (repo_root / ".git").mkdir(); (repo_root / ".git/agy-content-publisher.transaction.lock").touch()
    (state_root / "publisher.lock").touch()
    monkeypatch.setattr(publisher, "_assert_clean_origin_head", lambda _repo, _git: "b" * 40)
    fake_git = lambda _repo, args, _input=None: ".git" if args == ["rev-parse", "--git-common-dir"] else ""
    before = _tree_bytes(tmp_path)

    result = publisher.publish_ready_translation_runs(
        repo_root, queue_root, state_root, dry_run=True, git=fake_git,
        max_runs=1, exact_run_ids=[fixture["kwargs"]["expected_run_id"]],
    )

    assert result["replacement_plans"] == [{
        "run_id": fixture["kwargs"]["expected_run_id"], "state": "EXACT_OLD",
        "record_after_sha256": fixture["public_replacement"]["replacement_record_sha256"],
        "module_after_sha256": fixture["public_replacement"]["module_after_sha256"],
    }]
    assert _tree_bytes(tmp_path) == before


def test_approved_stage_publish_binds_receipt_and_preserves_terminal_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, receipt = _sealed_publisher_fixture(tmp_path, monkeypatch)
    repo_root, queue_root, state_root = _sealed_publisher_roots(fixture)
    (repo_root / ".git").mkdir()
    fixture_path = repo_root / "cache-fixture.txt"
    fixture_path.write_text("stable\n", encoding="utf-8")
    monkeypatch.setattr(publisher, "_assert_clean_origin_head", lambda _repo, _git: "b" * 40)
    monkeypatch.setattr(
        publisher, "_bump_patch_version", lambda _repo, _plan: "0.3.999"
    )
    monkeypatch.setattr(publisher, "_public_article_count", lambda _repo: 1)
    monkeypatch.setattr(publisher.pipeline, "_bump_article_cache_queries", lambda _repo, _token: [])
    monkeypatch.setattr(publisher, "_sync_web_test_cache_token", lambda _repo, **_kwargs: fixture_path)
    monkeypatch.setattr(publisher, "_run_prerender", lambda _repo: None)
    monkeypatch.setattr(publisher, "_run_feed", lambda _repo: None)
    monkeypatch.setattr(publisher, "_prepend_translation_changelog", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(publisher, "_stage_commit_tag_push", lambda *_args, **_kwargs: "c" * 40)
    monkeypatch.setattr(publisher.multilingual, "apply_approved_translations", lambda *_args, **_kwargs: [])
    fake_git = lambda _repo, args, _input=None: ".git" if args == ["rev-parse", "--git-common-dir"] else ""
    run_dir = fixture["run_dir"]
    audit_paths = [run_dir / "candidate.json", run_dir / "review.json",
                   run_dir / "generations/06/candidate.json", run_dir / "generations/06/review.json"]
    audit_before = {path: path.read_bytes() for path in audit_paths}
    stage_before = _tree_bytes(run_dir / "editorial-staging")

    result = publisher.publish_ready_translation_runs(
        repo_root, queue_root, state_root, run_tests=False, release_gate=False,
        git=fake_git, max_runs=1, exact_run_ids=[fixture["kwargs"]["expected_run_id"]]
    )

    ledger = json.loads((state_root / "ledger.json").read_text(encoding="utf-8"))
    assert result["status"] == "PUBLISHED_TRANSLATION"
    assert ledger["translation_published_runs"][-1]["staging_receipt_sha256"] == hashlib.sha256(
        Path(receipt["receipt_path"]).read_bytes()
    ).hexdigest()
    assert _tree_bytes(run_dir / "editorial-staging") == stage_before
    assert {path: path.read_bytes() for path in audit_paths} == audit_before


@pytest.mark.parametrize("native", [False, True])
def test_replacement_publisher_applies_exact_module_and_binds_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool,
) -> None:
    fixture, _receipt = _sealed_replacement_publisher_fixture(tmp_path, monkeypatch, native=native)
    repo_root, queue_root, state_root = _sealed_publisher_roots(fixture)
    (repo_root / ".git").mkdir(); fixture_path = repo_root / "cache-fixture.txt"
    fixture_path.write_text("stable\n", encoding="utf-8")
    monkeypatch.setattr(publisher, "_assert_clean_origin_head", lambda _repo, _git: "b" * 40)
    monkeypatch.setattr(publisher, "_bump_patch_version", lambda _repo, _plan: "0.3.999")
    monkeypatch.setattr(publisher, "_public_article_count", lambda _repo: 1)
    monkeypatch.setattr(publisher.pipeline, "_bump_article_cache_queries", lambda _repo, _token: [])
    monkeypatch.setattr(publisher, "_sync_web_test_cache_token", lambda _repo, **_kwargs: fixture_path)
    monkeypatch.setattr(publisher, "_run_prerender", lambda _repo: None)
    monkeypatch.setattr(publisher, "_run_feed", lambda _repo: None)
    monkeypatch.setattr(publisher, "_prepend_translation_changelog", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(publisher, "_stage_commit_tag_push", lambda *_args, **_kwargs: "c" * 40)
    original_apply = publisher.multilingual.apply_approved_translations
    source = json.loads((fixture["run_dir"] / "brief.json").read_text())["articles"][0]["source"]
    monkeypatch.setattr(
        publisher.multilingual, "apply_approved_translations",
        lambda *args, **kwargs: original_apply(
            *args, **kwargs, source_loader=lambda _repo, _article_id: source
        ),
    )
    fake_git = lambda _repo, args, _input=None: ".git" if args == ["rev-parse", "--git-common-dir"] else ""
    manifest_before = fixture["manifest_path"].read_bytes()

    result = publisher.publish_ready_translation_runs(
        repo_root, queue_root, state_root, run_tests=False, release_gate=False,
        git=fake_git, max_runs=1, exact_run_ids=[fixture["kwargs"]["expected_run_id"]],
    )

    entry = json.loads((state_root / "ledger.json").read_text())["translation_published_runs"][-1]
    assert result["status"] == "PUBLISHED_TRANSLATION"
    assert fixture["manifest_path"].read_bytes() == manifest_before
    assert hashlib.sha256(fixture["module_path"].read_bytes()).hexdigest() == fixture["public_replacement"]["module_after_sha256"]
    assert entry["replaces_run_id"] == fixture["public_replacement"]["old_run_id"]
    assert entry["replacement_record_sha256"] == fixture["public_replacement"]["replacement_record_sha256"]
    assert len(entry["publication_plan_digest"]) == 64


def test_translation_gate_failure_restores_clean_repo_and_preserves_candidate_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    run_dir = tmp_path / "runs" / "translate-ko"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "publisher-state"
    static = repo_root / "app/web/static"
    tests_dir = repo_root / "tests"
    static.mkdir(parents=True)
    tests_dir.mkdir()
    run_dir.mkdir(parents=True)
    (static / "article-locales.js").write_text("export const ARTICLE_LOCALE_REGISTRY = [];\n", encoding="utf-8")
    (repo_root / "app/web/article.html").write_text(
        '<script type="module" src="static/article.js?v=old-token"></script>\n',
        encoding="utf-8",
    )
    (tests_dir / "test_web.py").write_text('ARTICLE_CACHE_TOKEN = "old-token"\n', encoding="utf-8")
    (repo_root / "pyproject.toml").write_text('[project]\nversion = "0.3.58"\n', encoding="utf-8")
    (repo_root / "package.json").write_text('{"version":"0.3.58"}\n', encoding="utf-8")
    (repo_root / "CHANGELOG.md").write_text(
        "# Pantheon Release Log\n\n## [0.3.58] - 2026-07-24\n\n- baseline\n",
        encoding="utf-8",
    )
    candidate = {
        "run_id": "translate-ko",
        "articles": [{"article_id": "AUTO-001:ko", "source_article_id": "AUTO-001", "locale": "ko"}],
    }
    _write_json(
        run_dir / "brief.json",
        {"run_id": "translate-ko", "mode": "translate_existing", "articles": []},
    )
    _write_json(run_dir / "candidate.json", candidate)
    state = {"run_id": "translate-ko", "run_dir": str(run_dir)}
    _write_json(
        queue_root / "runs" / "translate-ko.json",
        {**state, "status": "complete", "result": {"candidate": str(run_dir / "candidate.json")}},
    )
    subprocess.run(["git", "init", "-q"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.email", "publisher-test@example.invalid"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.name", "Publisher Test"], cwd=repo_root, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(repo_root)], cwd=repo_root, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_root, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo_root, check=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    state = publisher._read_json(queue_root / "runs/translate-ko.json")
    brief = publisher._read_json(run_dir / "brief.json")
    review = {"run_id": "translate-ko"}
    _write_json(run_dir / "review.json", review)
    monkeypatch.setattr(publisher, "_assert_clean_origin_head", lambda _repo, _git: base_sha)
    monkeypatch.setattr(
        publisher,
        "collect_ready_translation_runs",
        lambda *_args, **_kwargs: [(state, brief, candidate, review)],
    )

    def apply_translation(repo: Path, run: Path, _approver: str) -> list[Path]:
        run_id = run.name
        _write_json(run / "approval.json", {"run_id": run_id, "status": "approved"})
        module = repo / f"app/web/static/article-locale-{run_id}.js"
        module.write_text("export const KO = [];\n", encoding="utf-8")
        manifest = repo / "app/web/static/article-locales.js"
        manifest.write_text(f"import './article-locale-{run_id}.js';\n", encoding="utf-8")
        return [module, manifest]

    monkeypatch.setattr(publisher.multilingual, "approve_and_apply_translation_run", apply_translation)
    monkeypatch.setattr(publisher, "_public_article_count", lambda _repo: 440)
    monkeypatch.setattr(publisher, "_run_prerender", lambda _repo, **_kwargs: None)
    monkeypatch.setattr(publisher, "_run_feed", lambda _repo: None)
    monkeypatch.setattr(
        publisher,
        "_run_checked",
        lambda _repo, args, **_kwargs: (_ for _ in ()).throw(subprocess.CalledProcessError(1, args)),
    )

    result = publisher.publish_ready_translation_runs(
        repo_root,
        queue_root,
        state_root,
        run_tests=True,
        release_gate=True,
    )

    assert result["status"] == "failed_recovered"
    assert result["error_type"] == "CalledProcessError"
    assert subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout == ""
    assert (run_dir / "candidate.json").is_file()
    assert (run_dir / "approval.json").is_file()
    assert (queue_root / "runs" / "translate-ko.json").is_file()
    failure = json.loads(Path(str(result["evidence"])).read_text(encoding="utf-8"))
    assert failure["base_sha"] == base_sha
    assert failure["run_ids"] == ["translate-ko"]
    assert failure["repo_recovered"] is True
    assert failure["retry_status"] == "candidate_preserved"
    retry = publisher._read_json(
        publisher._retry_path(state_root, "translation", "translate-ko")
    )
    assert retry["eligibility"] == "deferred"
    assert retry["retryable"] is True

    next_run_dir = tmp_path / "runs" / "translate-en"
    next_run_dir.mkdir()
    next_candidate = {
        "run_id": "translate-en",
        "articles": [{"article_id": "AUTO-002:en", "source_article_id": "AUTO-002", "locale": "en"}],
    }
    _write_json(next_run_dir / "candidate.json", next_candidate)
    next_state = {"run_id": "translate-en", "run_dir": str(next_run_dir)}
    _write_json(queue_root / "runs/translate-en.json", next_state)
    _write_json(next_run_dir / "brief.json", {"run_id": "translate-en"})
    _write_json(next_run_dir / "review.json", {"run_id": "translate-en"})
    monkeypatch.setattr(
        publisher,
        "collect_ready_translation_runs",
        lambda *_args, **_kwargs: [(next_state, {"run_id": "translate-en"}, next_candidate, {"run_id": "translate-en"})],
    )
    monkeypatch.setattr(publisher, "_run_checked", lambda _repo, _args, **_kwargs: None)

    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", base_sha], cwd=repo_root, check=True)
    next_result = publisher.publish_ready_translation_runs(
        repo_root,
        queue_root,
        state_root,
        run_tests=True,
        release_gate=False,
    )

    assert next_result["status"] == "PUBLISHED_TRANSLATION"
    assert next_result["run_ids"] == ["translate-en"]
    assert (next_run_dir / "approval.json").is_file()


def test_publish_ready_runs_applies_approved_candidate_without_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = tmp_path
    queue_root = tmp_path / "queue"
    state_root = tmp_path / ".work" / "content-publisher"
    _minimal_article_static(repo_root)
    (repo_root / "pyproject.toml").write_text('[project]\nversion = "0.3.0"\n', encoding="utf-8")
    (repo_root / "package.json").write_text('{"version":"0.3.0"}\n', encoding="utf-8")
    (repo_root / "CHANGELOG.md").write_text(
        "# Pantheon Release Log\n\n## [0.3.0] - 2026-07-23\n\n- Release tag：`v0.3.0`\n- 公開文章總數：353\n- 發布範圍：測試。\n- 驗證：測試。\n- 證據：`test`\n",
        encoding="utf-8",
    )
    article = make_publishable_article()
    run_dir = tmp_path / "runs" / "run-approved"
    _write_run(queue_root, run_dir, article)
    monkeypatch.setattr(publisher.pipeline, "_registry_inventory", lambda _repo: [])
    monkeypatch.setattr(publisher.pipeline, "load_publication_reference_corpus", lambda _repo: [])
    monkeypatch.setattr(publisher, "_run_prerender", lambda _repo, **_kwargs: None)
    monkeypatch.setattr(publisher, "_run_feed", lambda _repo: None)
    seeded: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        publisher.multilingual,
        "enqueue_article_translations",
        lambda _repo, _queue, *, source_run_id, article_id, lane, publisher_state_root=None, publisher_journal=None: seeded.append((source_run_id, article_id, lane))
        or [{"run_id": f"{article_id}-en", "locale": "en", "run_dir": "/tmp/en"}],
    )
    git_calls: list[list[str]] = []

    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        git_calls.append(args)
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["rev-parse", "HEAD"] or args == ["rev-parse", "origin/main"]:
            return "a" * 40
        if args == ["rev-parse", "HEAD"]:
            return "b" * 40
        return ""

    result = publisher.publish_ready_runs(repo_root, queue_root, state_root, git=fake_git, push=False, run_tests=False, release_gate=False)

    assert result["status"] == "PUBLISHED"
    assert result["version"] == "0.3.1"
    assert (repo_root / "app/web/static/article-expansion-agy-run-approved.js").exists()
    assert (run_dir / "approval.json").exists()
    hub = (repo_root / "app/web/articles.html").read_text(encoding="utf-8")
    expected_updated = str(article["updated"])
    assert f'<meta property="article:modified_time" content="{expected_updated}" />' in hub
    assert f'"dateModified": "{expected_updated}"' in hub
    assert f'<time datetime="{expected_updated}" data-articles-updated>{expected_updated}</time>' in hub
    assert ["push", "origin", "HEAD:main", "v0.3.1"] not in git_calls
    assert "## [0.3.1]" in (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert seeded == [("run-approved", "AUTO-001", "i18n-new")]
    ledger = json.loads((state_root / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["published_runs"][0]["translation_seed_status"] == "seeded"
    assert ledger["published_runs"][0]["translation_run_ids"] == ["AUTO-001-en"]


def test_translation_release_namespace_is_planned_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "auto-i18n-ja-1414b75a404721e95e74"
    (repo_root / "app/web").mkdir(parents=True)
    queue_root.mkdir()
    state_root.mkdir()
    run_dir.mkdir(parents=True)
    (repo_root / "pyproject.toml").write_text(
        '[project]\nversion = "0.3.372"\n', encoding="utf-8"
    )
    (repo_root / "package.json").write_text(
        '{"version":"0.3.372"}\n', encoding="utf-8"
    )
    protected = {
        repo_root / "app/web/article.html": b"public-before\n",
        queue_root / "run.json": b"queue-before\n",
        state_root / "ledger.json": b"ledger-before\n",
        state_root / "retry/translation" / f"{run_dir.name}.json": b"retry-before\n",
        run_dir / "candidate.json": b"candidate-before\n",
        run_dir / "review.json": b"review-before\n",
        run_dir / "stage-seal.json": b"stage-before\n",
    }
    for path, body in protected.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    run_id = "auto-i18n-ja-1414b75a404721e95e74"
    state = {"run_id": run_id, "run_dir": str(run_dir)}
    candidate = {
        "mode": "translate_existing",
        "run_id": run_id,
        "articles": [
            {
                "article_id": "AUTO-001:ja",
                "source_article_id": "AUTO-001",
                "locale": "ja",
            }
        ],
    }
    monkeypatch.setattr(
        publisher,
        "collect_ready_translation_runs",
        lambda *_args, **_kwargs: [
            (state, {"run_id": run_id}, candidate, {"verdict": "APPROVE"})
        ],
    )
    _write_json(queue_root / "runs" / (run_id + ".json"), state)
    _write_json(run_dir / "candidate.json", candidate)
    before = {path: path.read_bytes() for path in protected}
    mutation_calls: list[str] = []
    monkeypatch.setattr(
        publisher.multilingual,
        "approve_and_apply_translation_run",
        lambda *_args, **_kwargs: mutation_calls.append("translation-apply"),
    )
    monkeypatch.setattr(
        publisher,
        "_run_prerender",
        lambda *_args, **_kwargs: mutation_calls.append("prerender"),
    )
    monkeypatch.setattr(
        publisher,
        "_run_feed",
        lambda *_args, **_kwargs: mutation_calls.append("feed"),
    )
    monkeypatch.setattr(
        publisher,
        "_run_release_tests",
        lambda *_args, **_kwargs: mutation_calls.append("release-tests"),
    )
    git_calls: list[list[str]] = []
    journal_begin_calls: list[str] = []

    class DryRunJournal:
        def select_runs(self, _run_ids: list[str]) -> None:
            return None

        def begin(self) -> None:
            journal_begin_calls.append("begin")

    def fake_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        git_calls.append(args)
        if args == ["status", "--porcelain"]:
            return ""
        if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]):
            return "1" * 40
        if args == ["for-each-ref", "--format=%(refname:short)", "refs/tags"]:
            return "v0.3.373\n"
        if args == ["ls-remote", "--tags", "origin", "refs/tags/v*"]:
            return (
                "295ae1fc246f99f78335c407e974aa33142ef912"
                "\trefs/tags/v0.3.373\n"
            )
        return ""

    results = [
        publisher.publish_ready_translation_runs(
            repo_root,
            queue_root,
            state_root,
            dry_run=True,
            push=False,
            run_tests=False,
            release_gate=False,
            git=fake_git,
            max_runs=1, exact_run_ids=(run_id,),
            _mutation_journal=DryRunJournal(),
        )
        for _ in range(2)
    ]

    assert results[0]["release_plan"] == results[1]["release_plan"]
    assert results[0]["release_plan"]["base_version"] == "0.3.372"
    assert results[0]["release_plan"]["selected_version"] == "0.3.374"
    assert results[0]["release_plan"]["selected_tag"] == "v0.3.374"
    assert "0.3.373" in results[0]["release_plan"]["occupied_versions"]
    assert mutation_calls == []
    assert journal_begin_calls == []
    assert not any(
        args and args[0] in {"add", "commit", "tag", "push"}
        for args in git_calls
    )
    assert {path: path.read_bytes() for path in protected} == before


def test_release_namespace_planner_rejects_version_file_drift_before_git_read(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "0.3.372"\n', encoding="utf-8"
    )
    (tmp_path / "package.json").write_text(
        '{"version":"0.3.371"}\n', encoding="utf-8"
    )
    git_calls: list[list[str]] = []

    with pytest.raises(
        publisher.PublishBlocked, match="package and pyproject versions differ"
    ):
        publisher.plan_release_namespace(
            tmp_path,
            lambda _repo, args, _input=None: git_calls.append(args) or "",
        )

    assert git_calls == []


def test_release_namespace_drift_blocks_before_commit(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "0.3.372"\n', encoding="utf-8"
    )
    (tmp_path / "package.json").write_text(
        '{"version":"0.3.372"}\n', encoding="utf-8"
    )
    remote_drifted = False
    git_calls: list[list[str]] = []

    def fake_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        git_calls.append(args)
        if args == ["for-each-ref", "--format=%(refname:short)", "refs/tags"]:
            return "v0.3.373\n"
        if args == ["ls-remote", "--tags", "origin", "refs/tags/v*"]:
            suffix = (
                "2" * 40 + "\trefs/tags/v0.3.374\n"
                if remote_drifted
                else ""
            )
            return "1" * 40 + "\trefs/tags/v0.3.373\n" + suffix
        return ""

    plan = publisher.plan_release_namespace(tmp_path, fake_git)
    assert plan.selected_version == "0.3.374"
    publisher._bump_patch_version(tmp_path, plan)
    remote_drifted = True
    git_calls.clear()

    with pytest.raises(
        publisher.PublishBlocked, match="release tag namespace drifted"
    ):
        publisher._stage_commit_tag_push(
            tmp_path,
            plan.selected_version,
            fake_git,
            namespace_plan=plan,
            push=False,
            release_gate=False,
        )

    assert not any(
        args and args[0] in {"add", "commit", "tag", "push"}
        for args in git_calls
    )


def test_collect_ready_rewrite_runs_respects_quarantine_and_reject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    approved = make_rewrite_article("LEGACY-APPROVED", "legacy-approved")
    rejected = make_rewrite_article("LEGACY-REJECTED", "legacy-rejected")
    _write_rewrite_run(queue_root, tmp_path / "runs" / "rewrite-approved", approved)
    _write_rewrite_run(queue_root, tmp_path / "runs" / "rewrite-rejected", rejected, verdict="REJECT")
    _write_json(
        state_root / "ledger.json",
        {
            "schema_version": 1,
            "published_runs": [],
            "quarantined_runs": [{"run_id": "rewrite-approved", "reason": "reviewer rejection"}],
        },
    )
    monkeypatch.setattr(publisher.pipeline, "rewrite_aggregate_findings", lambda _brief, _articles: ([], []))

    ready = publisher.collect_ready_rewrite_runs(queue_root, state_root, limit=10)

    assert ready == []


@pytest.mark.parametrize("legacy_quarantine", [False, True])
def test_new_to_rewrite_lifecycle_preserves_legacy_mode_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_quarantine: bool,
) -> None:
    """new 掃描不得污染 rewrite；歷史誤標仍須通過來源與 commit 前重驗。"""
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    run_dir = tmp_path / "runs" / "rewrite-cross-lane"
    article = make_schema_conformant_rewrite_article()
    _write_rewrite_run(queue, run_dir, article)
    _write_run(queue, tmp_path / "runs" / "healthy-create", make_publishable_article())
    quarantines = ([{"run_id": run_dir.name, "reason": "publisher only supports create mode"}]
                   if legacy_quarantine else [])
    _write_json(state_root / "ledger.json", {"schema_version": 1, "quarantined_runs": quarantines})

    created = publisher.collect_ready_runs(queue, state_root, limit=10)
    assert [state["run_id"] for state, _, _ in created] == ["healthy-create"]
    assert publisher._load_ledger(state_root)["quarantined_runs"] == quarantines
    ready = publisher.collect_ready_rewrite_runs(queue, state_root, limit=10)
    assert [state["run_id"] for state, _, _, _ in ready] == [run_dir.name]
    brief = ready[0][3]
    monkeypatch.setattr(publisher.pipeline, "_existing_rewrite_inventory", lambda _: {
        article["article_id"]: {
            "record": {**article["identity"], "articleCategory": article["identity"]["category"],
                       "urlSlug": article["identity"]["slug"]},
            "currentBody": brief["articles"][0]["current_body"],
        },
    })
    ready = publisher._filter_rewrite_runs_with_current_sources(
        tmp_path, state_root, ready, quarantine=True,
    )
    assert len(ready) == 1
    base = "a" * 40
    def fake_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        assert args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"], ["fetch", "origin", "main"])
        return "" if args[0] == "fetch" else base
    revalidate = publisher._freeze_publish_revalidation(
        tmp_path, queue, state_root, ready, base, "rewrite", fake_git,
    )
    revalidate()
    # 凍結後才出現真正隔離，仍須在最後寫入前拒絕。
    publisher._record_quarantine(state_root, ready[0][0], "operator quarantine")
    with pytest.raises(publisher.PublishBlocked, match="no longer eligible"):
        revalidate()


def test_rewrite_precommit_revalidates_legacy_mode_quarantine(tmp_path: Path) -> None:
    """即使 selector 已放行，commit 前也必須套用相同的 rewrite 隔離語義。"""
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    run_dir = tmp_path / "runs" / "rewrite-legacy-precommit"
    _write_rewrite_run(queue, run_dir, make_schema_conformant_rewrite_article())
    _write_json(state_root / "ledger.json", {"schema_version": 1, "quarantined_runs": [
        {"run_id": run_dir.name, "reason": "publisher only supports create mode"},
    ]})
    state, candidate, review = publisher._load_completed_run(queue / "runs" / f"{run_dir.name}.json")
    brief = publisher._load_rewrite_brief(run_dir, run_dir.name)
    base = "a" * 40
    def fake_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        assert args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"], ["fetch", "origin", "main"])
        return "" if args[0] == "fetch" else base
    publisher._freeze_publish_revalidation(
        tmp_path, queue, state_root, [(state, candidate, review, brief)], base, "rewrite", fake_git,
    )()


@pytest.mark.parametrize("reason", ["reviewer rejection", "rewrite identity drift for LEGACY-001", "operator quarantine"])
def test_rewrite_true_quarantine_blocks_even_with_legacy_mode_reason(
    tmp_path: Path, reason: str,
) -> None:
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    run_dir = tmp_path / "runs" / "rewrite-real-quarantine"
    _write_rewrite_run(queue, run_dir, make_schema_conformant_rewrite_article())
    _write_json(state_root / "ledger.json", {"schema_version": 1, "quarantined_runs": [
        {"run_id": run_dir.name, "reason": "publisher only supports create mode"},
        {"run_id": run_dir.name, "reason": reason},
    ]})
    assert publisher.collect_ready_rewrite_runs(queue, state_root) == []
    state, candidate, review = publisher._load_completed_run(queue / "runs" / f"{run_dir.name}.json")
    brief = publisher._load_rewrite_brief(run_dir, run_dir.name)
    with pytest.raises(publisher.PublishBlocked, match="no longer eligible"):
        publisher._revalidate_selected_run_state(state_root, [(state, candidate, review, brief)], "rewrite")


@pytest.mark.parametrize("reason", ["reviewer rejection", "publisher only supports create mode"])
def test_create_quarantine_keeps_blocking_its_own_lane(tmp_path: Path, reason: str) -> None:
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    run_dir = tmp_path / "runs" / "create-quarantined"
    _write_run(queue, run_dir, make_publishable_article())
    _write_json(state_root / "ledger.json", {"schema_version": 1, "quarantined_runs": [
        {"run_id": run_dir.name, "reason": reason},
    ]})
    assert publisher.collect_ready_runs(queue, state_root) == []
    ready = [publisher._load_completed_run(queue / "runs" / f"{run_dir.name}.json")]
    with pytest.raises(publisher.PublishBlocked, match="no longer eligible"):
        publisher._revalidate_selected_run_state(state_root, ready, "create")


def test_create_selector_unknown_mode_still_fails_closed(tmp_path: Path) -> None:
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    run_dir = tmp_path / "runs" / "unknown-mode"
    _write_run(queue, run_dir, make_publishable_article())
    candidate = publisher._read_json(run_dir / "candidate.json")
    candidate["mode"] = "unknown-mode"
    _write_json(run_dir / "candidate.json", candidate)
    assert publisher.collect_ready_runs(queue, state_root) == []
    assert publisher._policy_rejection_path(state_root, "create", run_dir.name).is_file()


def test_schema_conformant_rewrite_passes_offline_generation_to_publisher_eligibility(
    tmp_path: Path,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "rewrite-schema-conformant"
    article = make_schema_conformant_rewrite_article()
    current_body = [{"heading": "舊內容", "paragraphs": [_long("舊文原始內容。")]}]
    article["current_body_sha256"] = body_sha256(current_body)
    identity = article["identity"]
    brief = {
        "schema_version": 1,
        "run_id": run_dir.name,
        "mode": "rewrite_existing_body",
        "source_commit": "0" * 40,
        "sort_contract": "fixed",
        "articles": [
            {
                "slot": "article-01",
                "article_id": article["article_id"],
                "identity": identity,
                "immutable_fields": {
                    **identity,
                    "description": "原 description",
                    "answer": "原 answer",
                    "faq": [{"question": "原問題？", "answer": "原回答。"}],
                    "tags": ["測試"],
                    "published": "2026-07-01",
                    "updated": "2026-07-01",
                    "urlSlug": identity["slug"],
                },
                "current_body": current_body,
                "current_body_sha256": article["current_body_sha256"],
                "rewrite_brief": ["改得更口語，但保留使用者情境與限制。"],
                "source_file": "synthetic/article-meta.js",
                "body_source": "synthetic/article-body.js",
            }
        ],
    }
    _write_json(run_dir / "brief.json", brief)

    class OfflineApprovedClient:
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
                            "bodySections": article["bodySections"],
                            "publicationPolicy": article["publicationPolicy"],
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

    candidate, review = publisher.pipeline.run_writer_reviewer(
        run_dir,
        OfflineApprovedClient(),
        max_repairs=1,
    )
    publisher.pipeline.validate_candidate(candidate)
    assert publisher.pipeline.rewrite_quality_findings(
        brief,
        candidate["articles"],
    ) == []
    assert review["articles"][0]["verdict"] == "APPROVE"
    _write_json(
        queue_root / "runs" / f"{run_dir.name}.json",
        {
            "schema_version": 1,
            "run_id": run_dir.name,
            "run_dir": str(run_dir),
            "status": "complete",
            "result": {
                "status": "complete",
                "run_id": run_dir.name,
                "candidate": str(run_dir / "candidate.json"),
            },
        },
    )

    ready = publisher.collect_ready_rewrite_runs(
        queue_root,
        state_root,
        limit=1,
        allowed_article_ids={str(article["article_id"])},
    )

    assert len(ready) == 1
    assert ready[0][1] == candidate
    assert ready[0][2] == review


def test_collect_ready_rewrite_runs_skips_non_legacy_articles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    _write_rewrite_run(queue_root, tmp_path / "runs" / "rewrite-newer", make_rewrite_article("NEW-AUTO-001", "new-auto-001"))
    monkeypatch.setattr(publisher.pipeline, "rewrite_aggregate_findings", lambda _brief, _articles: ([], []))

    ready = publisher.collect_ready_rewrite_runs(queue_root, state_root, limit=10, allowed_article_ids={"LEGACY-001"})

    assert ready == []


@pytest.mark.parametrize(
    "drift",
    ["title", "primary_keyword", "serial", "category", "url_slug"],
)
def test_publish_ready_rewrite_runs_quarantines_identity_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
) -> None:
    monkeypatch.setattr(publisher.pipeline, "load_publication_reference_corpus", lambda _repo: [])
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    candidate_slug = "yongshen-meaning" if drift == "url_slug" else "legacy-001"
    inventory_url_slug = "fortune-0039" if drift == "url_slug" else "legacy-001"
    article = make_rewrite_article("LEGACY-001", candidate_slug)
    _write_rewrite_run(queue_root, tmp_path / "runs" / "rewrite-drift", article)
    _write_json(
        state_root / "ledger.json",
        {
            "schema_version": 1,
            "published_runs": [],
            "quarantined_runs": [],
            "rewrite_released_runs": [],
        },
    )

    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["rev-parse", "HEAD"] or args == ["rev-parse", "origin/main"]:
            return "a" * 40
        return ""

    monkeypatch.setattr(publisher.pipeline, "rewrite_aggregate_findings", lambda _brief, _articles: ([], []))
    monkeypatch.setattr(publisher, "legacy_article_records", lambda _repo: [{"id": "LEGACY-001", "serial": "astrology-0001", "articleCategory": "astrology"}])
    monkeypatch.setattr(
        publisher.pipeline,
        "_existing_rewrite_inventory",
        lambda _repo: {
            "LEGACY-001": {
                "record": {
                    "id": "LEGACY-001",
                    "product": "astrology",
                    "articleCategory": "fortune" if drift == "category" else "astrology",
                    "serial": "astrology-9999" if drift == "serial" else "astrology-0001",
                    "slug": "yongshen-meaning" if drift == "url_slug" else "legacy-001",
                    "urlSlug": inventory_url_slug,
                    "primaryKeyword": "已變動的關鍵字" if drift == "primary_keyword" else "舊文測試",
                    "title": "已變動的舊文標題" if drift == "title" else "舊文測試標題",
                },
                "currentBody": [{"heading": "舊內容", "paragraphs": [_long("舊文原始內容。")]}],
            }
        },
    )

    result = publisher.publish_ready_rewrite_runs(
        tmp_path,
        queue_root,
        state_root,
        git=fake_git,
        run_tests=False,
        release_gate=False,
    )

    assert result["status"] == "idle"
    assert result["legacy_rewrite_backlog"]["quarantined"] == 1
    ledger = json.loads((state_root / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["quarantined_runs"][-1]["run_id"] == "rewrite-drift"
    assert ledger["quarantined_runs"][-1]["reason"] == "rewrite identity drift for LEGACY-001"


def test_legacy_rewrite_backlog_blocks_reject_repair_until_all_legacy_attempted(tmp_path: Path) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    rejected = make_rewrite_article("LEGACY-REJECTED", "legacy-rejected")
    _write_rewrite_run(queue_root, tmp_path / "runs" / "rewrite-rejected", rejected, verdict="REJECT")
    legacy_records = [
        {"id": "LEGACY-REJECTED", "serial": "astrology-0001", "articleCategory": "astrology"},
        {"id": "LEGACY-UNATTEMPTED", "serial": "astrology-0002", "articleCategory": "astrology"},
    ]

    summary = publisher.summarize_legacy_rewrite_backlog(
        queue_root,
        state_root,
        allowed_article_ids={"LEGACY-REJECTED", "LEGACY-UNATTEMPTED"},
        legacy_records=legacy_records,
    )

    assert summary["clean_approve"] == 0
    assert summary["reject"] == 1
    assert summary["attempted"] == 1
    assert summary["unattempted"] == 1
    assert summary["unattempted_articles"][0]["serial"] == "astrology-0002"
    assert summary["repair_rejects_allowed"] is False


def test_legacy_rewrite_backlog_classifies_retry_terminal_states_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_specs = {
        "rewrite-fresh": ("LEGACY-FRESH", "legacy-fresh", "APPROVE"),
        "rewrite-deferred": ("LEGACY-DEFERRED", "legacy-deferred", "APPROVE"),
        "rewrite-exhausted": (
            "LEGACY-EXHAUSTED",
            "legacy-exhausted",
            "APPROVE",
        ),
        "rewrite-non-retryable": (
            "LEGACY-NON-RETRYABLE",
            "legacy-non-retryable",
            "APPROVE",
        ),
        "rewrite-invalid": ("LEGACY-INVALID", "legacy-invalid", "APPROVE"),
        "rewrite-rejected": ("LEGACY-REJECTED", "legacy-rejected", "REJECT"),
        "rewrite-published": (
            "LEGACY-PUBLISHED",
            "legacy-published",
            "APPROVE",
        ),
    }
    for run_id, (article_id, slug, verdict) in run_specs.items():
        _write_rewrite_run(
            queue_root,
            tmp_path / "runs" / run_id,
            make_rewrite_article(article_id, slug),
            verdict=verdict,
        )
    _write_json(
        publisher._ledger_path(state_root),
        {
            **publisher._load_ledger(state_root),
            "rewrite_released_runs": [{"run_id": "rewrite-published"}],
        },
    )
    retry_payloads = {
        "rewrite-deferred": {
            "attempts": 1,
            "next_eligible_at": "2999-01-01T00:00:00+08:00",
            "eligibility": "deferred",
        },
        "rewrite-exhausted": {
            "attempts": publisher.MAX_RETRY_ATTEMPTS,
            "next_eligible_at": "2026-07-30T12:20:00+08:00",
            "eligibility": "exhausted",
        },
        "rewrite-invalid": {
            "attempts": 1,
            "next_eligible_at": "not-a-timestamp",
            "eligibility": "deferred",
        },
        "rewrite-non-retryable": {
            "attempts": 1,
            "next_eligible_at": "2999-01-01T00:00:00+08:00",
            "eligibility": "non_retryable",
            "retryable": False,
        },
    }
    retry_before: dict[Path, bytes] = {}
    for run_id, payload in retry_payloads.items():
        retry_path = publisher._retry_path(state_root, "rewrite", run_id)
        _write_json(
            retry_path,
            {
                "schema_version": 1,
                "phase": "rewrite",
                "run_id": run_id,
                "max_attempts": publisher.MAX_RETRY_ATTEMPTS,
                "candidate_preserved": True,
                **payload,
            },
        )
        retry_before[retry_path] = retry_path.read_bytes()
    monkeypatch.setattr(
        publisher.pipeline,
        "rewrite_aggregate_findings",
        lambda *_args, **_kwargs: ([], []),
    )
    legacy_records = [
        {
            "id": article_id,
            "serial": f"astrology-{index:04d}",
            "articleCategory": "astrology",
        }
        for index, (article_id, _slug, _verdict) in enumerate(
            run_specs.values(),
            start=1,
        )
    ]
    allowed_article_ids = {str(record["id"]) for record in legacy_records}

    first = publisher.summarize_legacy_rewrite_backlog(
        queue_root,
        state_root,
        allowed_article_ids=allowed_article_ids,
        legacy_records=legacy_records,
    )
    second = publisher.summarize_legacy_rewrite_backlog(
        queue_root,
        state_root,
        allowed_article_ids=allowed_article_ids,
        legacy_records=legacy_records,
    )
    ready = publisher.collect_ready_rewrite_runs(
        queue_root,
        state_root,
        limit=10,
        allowed_article_ids=allowed_article_ids,
    )

    assert first == second
    assert first["released"] == 1
    assert first["reject"] == 1
    assert first["clean_approve"] == 5
    assert first["publish_ready_run_ids"] == ["rewrite-fresh"]
    assert first["retry_deferred_run_ids"] == ["rewrite-deferred"]
    assert first["retry_exhausted_run_ids"] == ["rewrite-exhausted"]
    assert first["retry_non_retryable_run_ids"] == ["rewrite-non-retryable"]
    assert first["retry_invalid_run_ids"] == ["rewrite-invalid"]
    assert [state["run_id"] for state, _candidate, _review, _brief in ready] == [
        "rewrite-fresh"
    ]
    assert {
        path: path.read_bytes() for path in retry_before
    } == retry_before


@pytest.mark.parametrize("retry_payload", [[], {"attempts": None}])
def test_malformed_rewrite_retry_blocks_coordinator_without_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_payload: object,
) -> None:
    repo_root = tmp_path / "repo"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_root = tmp_path / "private-runs"
    repo_root.mkdir()
    run_id = "rewrite-malformed"
    article_id = "LEGACY-MALFORMED"
    _write_rewrite_run(
        queue_root,
        tmp_path / "runs" / run_id,
        make_rewrite_article(article_id, "legacy-malformed"),
    )
    retry_path = publisher._retry_path(state_root, "rewrite", run_id)
    _write_json(retry_path, retry_payload)
    retry_before = retry_path.read_bytes()
    legacy_records = [
        {
            "id": article_id,
            "serial": "astrology-0001",
            "articleCategory": "astrology",
        },
        {
            "id": "LEGACY-UNATTEMPTED",
            "serial": "astrology-0002",
            "articleCategory": "astrology",
        },
    ]
    monkeypatch.setattr(
        publisher.pipeline,
        "rewrite_aggregate_findings",
        lambda *_args, **_kwargs: ([], []),
    )
    monkeypatch.setattr(
        publisher,
        "legacy_article_records",
        lambda _repo: legacy_records,
    )

    first = publisher.summarize_legacy_rewrite_backlog(
        queue_root,
        state_root,
        allowed_article_ids={str(record["id"]) for record in legacy_records},
        legacy_records=legacy_records,
    )
    result = coordinator.seed_legacy_rewrite_runs(
        repo_root,
        queue_root,
        state_root,
        run_root,
        source_commit="a" * 40,
    )
    second = publisher.summarize_legacy_rewrite_backlog(
        queue_root,
        state_root,
        allowed_article_ids={str(record["id"]) for record in legacy_records},
        legacy_records=legacy_records,
    )

    assert first == second
    assert first["retry_invalid"] == 1
    assert first["retry_invalid_run_ids"] == [run_id]
    assert result["status"] == "rewrite_retry_blocked"
    assert result["backlog"]["retry_invalid"] == 1
    assert retry_path.read_bytes() == retry_before
    assert not run_root.exists()


def test_legacy_rewrite_backlog_counts_active_runs_as_attempted(tmp_path: Path) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    rejected = make_rewrite_article("LEGACY-REJECTED", "legacy-rejected")
    active = make_rewrite_article("LEGACY-ACTIVE", "legacy-active")
    _write_rewrite_run(queue_root, tmp_path / "runs" / "rewrite-rejected", rejected, verdict="REJECT")
    _write_active_rewrite_run(queue_root, tmp_path / "runs" / "rewrite-active", active)
    legacy_records = [
        {"id": "LEGACY-REJECTED", "serial": "astrology-0001", "articleCategory": "astrology"},
        {"id": "LEGACY-ACTIVE", "serial": "astrology-0002", "articleCategory": "astrology"},
    ]

    summary = publisher.summarize_legacy_rewrite_backlog(
        queue_root,
        state_root,
        allowed_article_ids={"LEGACY-REJECTED", "LEGACY-ACTIVE"},
        legacy_records=legacy_records,
    )

    assert summary["attempted"] == 2
    assert summary["unattempted"] == 0
    assert summary["active_or_incomplete"] == 1
    assert summary["repair_rejects_allowed"] is False


def test_legacy_rewrite_backlog_ignores_active_create_runs(tmp_path: Path) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    active = make_rewrite_article("LEGACY-ACTIVE", "legacy-active")
    _write_active_rewrite_run(queue_root, tmp_path / "runs" / "rewrite-active", active)
    _write_active_create_run(queue_root, tmp_path / "runs" / "create-active")
    legacy_records = [{"id": "LEGACY-ACTIVE", "serial": "astrology-0001", "articleCategory": "astrology"}]

    summary = publisher.summarize_legacy_rewrite_backlog(
        queue_root,
        state_root,
        allowed_article_ids={"LEGACY-ACTIVE"},
        legacy_records=legacy_records,
    )

    assert summary["attempted"] == 1
    assert summary["unattempted"] == 0
    assert summary["active_or_incomplete"] == 1
    assert summary["non_legacy"] == 0


def test_legacy_rewrite_backlog_allows_reject_repair_after_all_legacy_attempted(tmp_path: Path) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    rejected = make_rewrite_article("LEGACY-REJECTED", "legacy-rejected")
    _write_rewrite_run(queue_root, tmp_path / "runs" / "rewrite-rejected", rejected, verdict="REJECT")
    legacy_records = [{"id": "LEGACY-REJECTED", "serial": "astrology-0001", "articleCategory": "astrology"}]

    summary = publisher.summarize_legacy_rewrite_backlog(
        queue_root,
        state_root,
        allowed_article_ids={"LEGACY-REJECTED"},
        legacy_records=legacy_records,
    )

    assert summary["unattempted"] == 0
    assert summary["repair_rejects_allowed"] is True


def test_legacy_serial_report_uses_pre_automated_gemini_cutoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = [
        {"id": f"OLD-{index}", "serial": f"astrology-{index:04d}", "articleCategory": "astrology"}
        for index in range(1, publisher.LEGACY_ARTICLE_COUNT_CUTOFF + 1)
    ]
    records.append({"id": "NEW-001", "serial": "astrology-0999", "articleCategory": "astrology"})
    monkeypatch.setattr(publisher.pipeline, "_registry_inventory", lambda _repo: records)

    report = publisher.legacy_serial_report(tmp_path)

    assert report["legacy_article_count"] == publisher.LEGACY_ARTICLE_COUNT_CUTOFF
    assert "astrology-0001" in report["serials_by_category"]["astrology"]
    assert "astrology-0999" not in report["serials_by_category"]["astrology"]


@pytest.mark.parametrize("independent", [False, True])
def test_publish_ready_rewrite_runs_applies_body_override_without_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, independent: bool) -> None:
    monkeypatch.setattr(publisher.pipeline, "load_publication_reference_corpus", lambda _repo: [])
    repo_root = tmp_path
    queue_root = tmp_path / "queue"
    state_root = tmp_path / ".work" / "content-publisher"
    _minimal_article_static(repo_root)
    (repo_root / "pyproject.toml").write_text('[project]\nversion = "0.3.0"\n', encoding="utf-8")
    (repo_root / "package.json").write_text('{"version":"0.3.0"}\n', encoding="utf-8")
    (repo_root / "CHANGELOG.md").write_text(
        "# Pantheon Release Log\n\n## [0.3.0] - 2026-07-23\n\n- Release tag：`v0.3.0`\n- 公開文章總數：353\n- 發布範圍：測試。\n- 驗證：測試。\n- 證據：`test`\n",
        encoding="utf-8",
    )
    prior_release = (
        repo_root
        / "app/web/static"
        / f"article-rewrite-agy-rewrite-{publisher.date.today().strftime('%Y%m%d')}-01.js"
    )
    prior_release.write_text("existing release\n", encoding="utf-8")
    article = make_rewrite_article()
    run_dir = tmp_path / "runs" / "rewrite-approved"
    _write_rewrite_run(queue_root, run_dir, article)
    monkeypatch.setattr(publisher.pipeline, "rewrite_aggregate_findings", lambda _brief, _articles: ([], []))
    monkeypatch.setattr(publisher, "legacy_article_records", lambda _repo: [{"id": "LEGACY-001", "serial": "astrology-0001", "articleCategory": "astrology"}])
    monkeypatch.setattr(
        publisher.pipeline,
        "_existing_rewrite_inventory",
        lambda _repo: {
            "LEGACY-001": {
                "record": {
                    "id": "LEGACY-001",
                    "product": "astrology",
                    "articleCategory": "astrology",
                    "serial": "astrology-0001",
                    "slug": "legacy-001",
                    "urlSlug": "legacy-001",
                    "primaryKeyword": "舊文測試",
                    "title": "舊文測試標題",
                },
                "currentBody": [{"heading": "舊內容", "paragraphs": [_long("舊文原始內容。")]}],
            }
        },
    )
    monkeypatch.setattr(publisher, "_public_article_count", lambda _repo: 353)
    prerender_commands: list[list[str]] = []
    monkeypatch.setattr(
        publisher,
        "_run_checked",
        lambda _repo, command, **_kwargs: prerender_commands.append(command),
    )
    monkeypatch.setattr(publisher, "_run_feed", lambda _repo: None)
    seeded: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        publisher.multilingual,
        "enqueue_article_translations",
        lambda _repo, _queue, *, source_run_id, article_id, lane, publisher_state_root=None, publisher_journal=None: seeded.append((source_run_id, article_id, lane))
        or [
            {"run_id": f"{article_id}-{locale}", "locale": locale, "run_dir": f"/tmp/{locale}"}
            for locale in ("en", "ja", "ko")
        ],
    )
    git_calls: list[list[str]] = []

    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        git_calls.append(args)
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["rev-parse", "HEAD"] or args == ["rev-parse", "origin/main"]:
            return "a" * 40
        return ""

    if independent:
        from scripts import agy_gemini_coordinator as coordinator
        publisher.pipeline.write_json(repo_root / "config/agy_content_locale_policy.json",
            {"enabled": True, "daily_total": 40, "enabled_locales": ["zh-TW"]})
        brief = publisher._read_json(run_dir / "brief.json")
        brief["lane"] = "rewrite"
        publisher.pipeline.write_json(run_dir / "brief.json", brief)
        path = queue_root / "runs" / f"{run_dir.name}.json"
        state = publisher._read_json(path)
        state.update(mode="rewrite_existing_body", lane="rewrite",
            identity_envelope=coordinator._identity_envelope_from_brief(brief))
        publisher.pipeline.write_json(path, state)
        # 原collector、source比對及apply均照跑；只隔離既有輸出／Git transport邊界。
        assert publisher._select_continuous_run(repo_root, queue_root, state_root, 0, fake_git) == ("rewrite", "rewrite", run_dir.name)
    result = publisher.publish_ready_rewrite_runs(repo_root, queue_root, state_root, git=fake_git, push=False, run_tests=False, release_gate=False)

    assert result["status"] == "PUBLISHED_REWRITE"
    assert result["public_article_count"] == 353
    hub = (repo_root / "app/web/articles.html").read_text(encoding="utf-8")
    expected_updated = str(article["publicationPolicy"]["modified"])
    assert f'<meta property="article:modified_time" content="{expected_updated}" />' in hub
    assert f'"dateModified": "{expected_updated}"' in hub
    assert f'<time datetime="{expected_updated}" data-articles-updated>{expected_updated}</time>' in hub
    modules = list((repo_root / "app/web/static").glob("article-rewrite-agy-rewrite-*.js"))
    assert len(modules) == 2
    assert prior_release.read_text(encoding="utf-8") == "existing release\n"
    assert (
        repo_root
        / "app/web/static"
        / f"article-rewrite-agy-rewrite-{publisher.date.today().strftime('%Y%m%d')}-02.js"
    ).is_file()
    meta = (repo_root / "app/web/static/article-meta.js").read_text(encoding="utf-8")
    assert "REWRITE_BODY_OVERRIDES[article.slug] || ARTICLE_BODY_LIBRARY[article.slug]" in meta
    ledger = json.loads((state_root / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["rewrite_released_runs"][0]["run_id"] == "rewrite-approved"
    assert ledger["rewrite_released_runs"][0]["article_ids"] == ["LEGACY-001"]
    if independent:
        assert ledger["rewrite_released_runs"][0]["translation_seed_status"] == "not_required"
        assert ledger["rewrite_released_runs"][0]["translation_seed_policy"] == "independent_locales"
        assert ledger["rewrite_released_runs"][0]["translation_run_ids"] == []
        assert seeded == [] and result["seeded_translation_runs"] == []
    else:
        assert ledger["rewrite_released_runs"][0]["translation_seed_status"] == "seeded"
        assert ledger["rewrite_released_runs"][0]["translation_run_ids"] == [
            "LEGACY-001-en",
            "LEGACY-001-ja",
            "LEGACY-001-ko",
        ]
        assert seeded == [("rewrite-approved", "LEGACY-001", "i18n-rewrite")]
        assert result["seeded_translation_runs"] == [
            "LEGACY-001-en",
            "LEGACY-001-ja",
            "LEGACY-001-ko",
        ]
    assert any(
        "LEGACY-001=rewrite_existing_body" in command
        for command in prerender_commands
    )
    assert ["push", "origin", "HEAD:main", "v0.3.1"] not in git_calls


def test_seed_pending_translations_backfills_recovered_rewrite_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "rewrite-recovered"
    _write_rewrite_run(queue_root, run_dir, make_rewrite_article("LEGACY-RECOVERED"))
    _write_json(
        state_root / "ledger.json",
        {
            "schema_version": 1,
            "published_runs": [],
            "quarantined_runs": [],
            "rewrite_released_runs": [
                {
                    "run_id": "rewrite-recovered",
                    "recovered_from": "CHANGELOG.md",
                }
            ],
            "translation_published_runs": [],
            "translation_deferred_runs": [],
        },
    )
    seeded: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        publisher.multilingual,
        "enqueue_article_translations",
        lambda _repo, _queue, *, source_run_id, article_id, lane, publisher_state_root=None, publisher_journal=None: seeded.append((source_run_id, article_id, lane))
        or [
            {"run_id": f"{article_id}-{locale}", "locale": locale, "run_dir": f"/tmp/{locale}"}
            for locale in ("en", "ja", "ko")
        ],
    )

    run_ids = publisher._seed_pending_translations(tmp_path, queue_root, state_root)

    assert seeded == [("rewrite-recovered", "LEGACY-RECOVERED", "i18n-rewrite")]
    assert run_ids == [
        "LEGACY-RECOVERED-en",
        "LEGACY-RECOVERED-ja",
        "LEGACY-RECOVERED-ko",
    ]
    ledger = json.loads((state_root / "ledger.json").read_text(encoding="utf-8"))
    rewrite = ledger["rewrite_released_runs"][0]
    assert rewrite["article_ids"] == ["LEGACY-RECOVERED"]
    assert rewrite["translation_seed_status"] == "seeded"


def test_publish_blocks_when_head_differs_from_origin(tmp_path: Path) -> None:
    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["fetch", "origin", "main"]:
            return ""
        if args == ["rev-parse", "HEAD"]:
            return "a" * 40
        if args == ["rev-parse", "origin/main"]:
            return "b" * 40
        return ""

    with pytest.raises(publisher.PublishBlocked, match="local HEAD differs"):
        publisher.publish_ready_runs(tmp_path, tmp_path / "queue", tmp_path / "state", git=fake_git, run_tests=False, release_gate=False)


def _write_runtime_manifest_fixture(repo_root: Path) -> None:
    for relative in publisher.TRANSACTION_RUNTIME_PATHS:
        path = repo_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"runtime fixture: {relative}\n", encoding="utf-8")


def test_runtime_manifest_digest_is_path_ordered_and_byte_sensitive(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    actor.mkdir()
    _write_runtime_manifest_fixture(actor)

    manifest = publisher.runtime_manifest(actor)
    digest = publisher.runtime_manifest_digest(actor)

    assert manifest["schema_version"] == publisher.RUNTIME_MANIFEST_SCHEMA_VERSION
    assert [item["path"] for item in manifest["files"]] == sorted(
        publisher.TRANSACTION_RUNTIME_PATHS
    )
    assert len(digest) == 64
    changed = actor / publisher.TRANSACTION_RUNTIME_PATHS[0]
    changed.write_bytes(changed.read_bytes() + b"drift\n")
    assert publisher.runtime_manifest_digest(actor) != digest


def test_runtime_manifest_digest_is_path_set_sensitive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = tmp_path / "actor"
    actor.mkdir()
    _write_runtime_manifest_fixture(actor)
    digest = publisher.runtime_manifest_digest(actor)
    extra = actor / "scripts/runtime-membership-marker.py"
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text("RUNTIME_MARKER = True\n", encoding="utf-8")

    monkeypatch.setattr(
        publisher,
        "TRANSACTION_RUNTIME_PATHS",
        (*publisher.TRANSACTION_RUNTIME_PATHS, "scripts/runtime-membership-marker.py"),
    )

    assert publisher.runtime_manifest_digest(actor) != digest


def test_deployment_preflight_returns_read_only_plan_without_mutation(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    actor.mkdir()
    (queue_root / "runs").mkdir(parents=True)
    state_root.mkdir()
    _write_runtime_manifest_fixture(actor)
    runtime_sha = "a" * 40
    runtime_digest = publisher.runtime_manifest_digest(actor)
    git_calls: list[list[str]] = []

    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        git_calls.append(args)
        if args == ["status", "--porcelain"]:
            return ""
        if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]):
            return runtime_sha
        raise AssertionError(f"unexpected git command: {args}")

    before = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))
    plan = publisher.deployment_preflight(
        actor,
        queue_root,
        state_root,
        expected_repo_root=actor,
        expected_queue_root=queue_root,
        expected_state_root=state_root,
        expected_runtime_sha=runtime_sha,
        expected_runtime_digest=runtime_digest,
        push=True,
        expected_push_mode="push",
        git=fake_git,
    )
    after = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*"))

    assert plan == {
        "schema_version": publisher.SCHEMA_VERSION,
        "status": "ready",
        "operation": "deployment-preflight",
        "mode": "read-only",
        "dry_run": True,
        "mutation_permitted": False,
        "actor": "matched",
        "queue": "matched",
        "state": "matched",
        "runtime_sha": runtime_sha,
        "runtime_manifest_schema_version": publisher.RUNTIME_MANIFEST_SCHEMA_VERSION,
        "runtime_digest": runtime_digest,
        "origin_main_sha": runtime_sha,
        "push_mode": "push",
    }
    assert git_calls == [
        ["status", "--porcelain"],
        ["rev-parse", "HEAD"],
        ["rev-parse", "origin/main"],
    ]
    assert after == before


def test_deployment_preflight_allows_descendant_content_only_origin_advance(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    actor.mkdir()
    (queue_root / "runs").mkdir(parents=True)
    state_root.mkdir()
    _write_runtime_manifest_fixture(actor)
    runtime_sha = "a" * 40
    runtime_digest = publisher.runtime_manifest_digest(actor)
    origin_main_sha = "b" * 40

    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["rev-parse", "HEAD"]:
            return runtime_sha
        if args == ["rev-parse", "origin/main"]:
            return origin_main_sha
        if args == ["merge-base", runtime_sha, origin_main_sha]:
            return runtime_sha
        if args == [
            "diff",
            "--name-only",
            runtime_sha,
            origin_main_sha,
            "--",
            *publisher.TRANSACTION_RUNTIME_PATHS,
        ]:
            return ""
        raise AssertionError(f"unexpected git command: {args}")

    plan = publisher.deployment_preflight(
        actor,
        queue_root,
        state_root,
        expected_repo_root=actor,
        expected_queue_root=queue_root,
        expected_state_root=state_root,
        expected_runtime_sha=runtime_sha,
        expected_runtime_digest=runtime_digest,
        push=True,
        expected_push_mode="push",
        git=fake_git,
    )

    assert plan["status"] == "ready"
    assert plan["runtime_sha"] == runtime_sha
    assert plan["runtime_digest"] == runtime_digest
    assert plan["origin_main_sha"] == origin_main_sha


def test_deployment_preflight_manifest_authority_accepts_promoted_production_tuple(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    actor.mkdir()
    (queue_root / "runs").mkdir(parents=True)
    state_root.mkdir()
    _write_runtime_manifest_fixture(actor)
    runtime_sha = "28b8b84b6dfa319d8151aac3bc1a6a819ae82aa1"
    origin_main_sha = "79bdc809b0b7e17005c5420236dfb71e2bf794c2"
    runtime_digest = publisher.runtime_manifest_digest(actor)
    manifest_authority = {
        "actor_root": str(actor.resolve()),
        "actor_head": runtime_sha,
        "runtime_digest": runtime_digest,
        "manifest_digest": "c57a95aa72d8e01c676e50a9a54156da04ef1f9c3b4c86fa788819200df586a2",
    }

    def manifest_git(
        _repo_root: Path,
        args: list[str],
        _input_text: str | None = None,
    ) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["rev-parse", "HEAD"]:
            return runtime_sha
        raise AssertionError(f"manifest authority must not query remote refs: {args}")

    plan = publisher.deployment_preflight(
        actor,
        queue_root,
        state_root,
        expected_repo_root=actor,
        expected_queue_root=queue_root,
        expected_state_root=state_root,
        expected_runtime_sha=runtime_sha,
        expected_runtime_digest=runtime_digest,
        push=True,
        expected_push_mode="push",
        manifest_authority=manifest_authority,
        expected_manifest_digest=manifest_authority["manifest_digest"],
        git=manifest_git,
    )

    assert plan["status"] == "ready"
    assert plan["authority_mode"] == "manifest"
    assert plan["manifest_digest"] == manifest_authority["manifest_digest"]
    assert "origin_main_sha" not in plan

    def normal_git(
        _repo_root: Path,
        args: list[str],
        _input_text: str | None = None,
    ) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["rev-parse", "HEAD"]:
            return runtime_sha
        if args == ["rev-parse", "origin/main"]:
            return origin_main_sha
        if args == ["merge-base", runtime_sha, origin_main_sha]:
            return "0" * 40
        raise AssertionError(f"unexpected git command: {args}")

    with pytest.raises(
        publisher.PublishBlocked,
        match="origin/main is not a descendant",
    ):
        publisher.deployment_preflight(
            actor,
            queue_root,
            state_root,
            expected_repo_root=actor,
            expected_queue_root=queue_root,
            expected_state_root=state_root,
            expected_runtime_sha=runtime_sha,
            expected_runtime_digest=runtime_digest,
            push=True,
            expected_push_mode="push",
            git=normal_git,
        )


@pytest.mark.parametrize(
    "drift",
    ["actor-root", "actor-head", "runtime-digest", "manifest-digest"],
)
def test_deployment_preflight_manifest_authority_fails_closed_on_tuple_drift(
    tmp_path: Path,
    drift: str,
) -> None:
    actor = tmp_path / "actor"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    actor.mkdir()
    (queue_root / "runs").mkdir(parents=True)
    state_root.mkdir()
    _write_runtime_manifest_fixture(actor)
    runtime_sha = "a" * 40
    runtime_digest = publisher.runtime_manifest_digest(actor)
    manifest_digest = "b" * 64
    manifest_authority = {
        "actor_root": str(actor.resolve()),
        "actor_head": runtime_sha,
        "runtime_digest": runtime_digest,
        "manifest_digest": manifest_digest,
    }
    field = drift.replace("-", "_")
    manifest_authority[field] = (
        str(tmp_path.resolve())
        if drift == "actor-root"
        else "c" * (40 if drift == "actor-head" else 64)
    )

    def fake_git(
        _repo_root: Path,
        args: list[str],
        _input_text: str | None = None,
    ) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["rev-parse", "HEAD"]:
            return runtime_sha
        raise AssertionError(f"manifest authority must not query remote refs: {args}")

    with pytest.raises(
        publisher.PublishBlocked,
        match="manifest authority differs from deployment contract",
    ):
        publisher.deployment_preflight(
            actor,
            queue_root,
            state_root,
            expected_repo_root=actor,
            expected_queue_root=queue_root,
            expected_state_root=state_root,
            expected_runtime_sha=runtime_sha,
            expected_runtime_digest=runtime_digest,
            push=True,
            expected_push_mode="push",
            manifest_authority=manifest_authority,
            expected_manifest_digest=manifest_digest,
            git=fake_git,
        )


def test_deployment_preflight_rejects_incomplete_manifest_authority(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    actor.mkdir()
    (queue_root / "runs").mkdir(parents=True)
    state_root.mkdir()
    _write_runtime_manifest_fixture(actor)
    runtime_sha = "a" * 40
    runtime_digest = publisher.runtime_manifest_digest(actor)

    def fake_git(
        _repo_root: Path,
        args: list[str],
        _input_text: str | None = None,
    ) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["rev-parse", "HEAD"]:
            return runtime_sha
        raise AssertionError(f"incomplete authority must not query remote refs: {args}")

    with pytest.raises(
        publisher.PublishBlocked,
        match="manifest authority contract is incomplete",
    ):
        publisher.deployment_preflight(
            actor,
            queue_root,
            state_root,
            expected_repo_root=actor,
            expected_queue_root=queue_root,
            expected_state_root=state_root,
            expected_runtime_sha=runtime_sha,
            expected_runtime_digest=runtime_digest,
            push=True,
            expected_push_mode="push",
            manifest_authority={"actor_root": str(actor.resolve())},
            git=fake_git,
        )


def test_deployment_preflight_canary_requires_exact_single_run(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    actor.mkdir()
    (queue_root / "runs").mkdir(parents=True)
    state_root.mkdir()
    _write_runtime_manifest_fixture(actor)
    runtime_sha = "a" * 40
    runtime_digest = publisher.runtime_manifest_digest(actor)

    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]):
            return runtime_sha
        raise AssertionError(f"unexpected git command: {args}")

    plan = publisher.deployment_preflight(
        actor,
        queue_root,
        state_root,
        expected_repo_root=actor,
        expected_queue_root=queue_root,
        expected_state_root=state_root,
        expected_runtime_sha=runtime_sha,
        expected_runtime_digest=runtime_digest,
        push=True,
        expected_push_mode="push",
        max_runs=1,
        expected_exact_run_ids=["canary-run-001"],
        git=fake_git,
    )

    assert plan["exact_run_ids"] == ["canary-run-001"]
    assert plan["max_runs"] == 1

    with pytest.raises(publisher.PublishBlocked, match="max-runs 1"):
        publisher.deployment_preflight(
            actor,
            queue_root,
            state_root,
            expected_repo_root=actor,
            expected_queue_root=queue_root,
            expected_state_root=state_root,
            expected_runtime_sha=runtime_sha,
            expected_runtime_digest=runtime_digest,
            push=True,
            expected_push_mode="push",
            max_runs=2,
            expected_exact_run_ids=["canary-run-001"],
            git=fake_git,
        )
    with pytest.raises(publisher.PublishBlocked, match="one exact run"):
        publisher.deployment_preflight(
            actor,
            queue_root,
            state_root,
            expected_repo_root=actor,
            expected_queue_root=queue_root,
            expected_state_root=state_root,
            expected_runtime_sha=runtime_sha,
            expected_runtime_digest=runtime_digest,
            push=True,
            expected_push_mode="push",
            max_runs=1,
            expected_exact_run_ids=["canary-run-001", "canary-run-002"],
            git=fake_git,
        )


def test_main_deployment_preflight_returns_before_state_or_publish_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    actor = tmp_path / "actor"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    actor.mkdir()
    queue_root.mkdir()
    runtime_sha = "a" * 40
    expected_plan = {
        "schema_version": publisher.SCHEMA_VERSION,
        "status": "ready",
        "operation": "deployment-preflight",
        "mode": "read-only",
    }
    monkeypatch.setattr(
        publisher,
        "deployment_preflight",
        lambda *_args, **_kwargs: expected_plan,
    )
    monkeypatch.setattr(
        publisher,
        "publish_ready_all",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("deployment preflight must not publish")
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agy_content_publisher.py",
            "--repo-root",
            str(actor),
            "--queue-root",
            str(queue_root),
            "--state-root",
            str(state_root),
            "--include-rewrites",
            "--push",
            "--deployment-preflight",
            "--expected-repo-root",
            str(actor),
            "--expected-queue-root",
            str(queue_root),
            "--expected-state-root",
            str(state_root),
            "--expected-runtime-sha",
            runtime_sha,
            "--expected-runtime-digest",
            "d" * 64,
            "--expected-push-mode",
            "push",
        ],
    )

    assert publisher.main() == 0
    assert json.loads(capsys.readouterr().out) == expected_plan
    assert not state_root.exists()


@pytest.mark.parametrize(
    ("drift", "message"),
    [
        ("actor", "actor root"),
        ("queue", "queue root"),
        ("state", "state root"),
        ("runtime", "runtime SHA"),
        ("runtime-digest", "runtime digest"),
        ("dirty", "worktree is not clean"),
        ("origin", "origin/main is not a descendant"),
        ("origin-runtime", "publisher runtime differs from origin/main"),
        ("push", "push mode"),
    ],
)
def test_deployment_preflight_fails_closed_on_contract_drift(
    tmp_path: Path,
    drift: str,
    message: str,
) -> None:
    actor = tmp_path / "actor"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    actor.mkdir()
    (queue_root / "runs").mkdir(parents=True)
    state_root.mkdir()
    _write_runtime_manifest_fixture(actor)
    runtime_sha = "a" * 40
    runtime_digest = publisher.runtime_manifest_digest(actor)

    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        if args == ["status", "--porcelain"]:
            return "M drift" if drift == "dirty" else ""
        if args == ["rev-parse", "HEAD"]:
            return runtime_sha
        if args == ["rev-parse", "origin/main"]:
            return "b" * 40 if drift in {"origin", "origin-runtime"} else runtime_sha
        if args == ["merge-base", runtime_sha, "b" * 40]:
            return "c" * 40 if drift == "origin" else runtime_sha
        if args == [
            "diff",
            "--name-only",
            runtime_sha,
            "b" * 40,
            "--",
            *publisher.TRANSACTION_RUNTIME_PATHS,
        ]:
            return publisher.TRANSACTION_RUNTIME_PATHS[0] if drift == "origin-runtime" else ""
        raise AssertionError(f"unexpected git command: {args}")

    with pytest.raises(publisher.PublishBlocked, match=message):
        publisher.deployment_preflight(
            actor,
            queue_root,
            state_root,
            expected_repo_root=tmp_path / "other-actor" if drift == "actor" else actor,
            expected_queue_root=tmp_path / "other-queue" if drift == "queue" else queue_root,
            expected_state_root=tmp_path / "other-state" if drift == "state" else state_root,
            expected_runtime_sha="b" * 40 if drift == "runtime" else runtime_sha,
            expected_runtime_digest="d" * 64 if drift == "runtime-digest" else runtime_digest,
            push=drift != "push",
            expected_push_mode="push",
            git=fake_git,
        )


def test_publish_ready_all_runs_create_then_rewrite_then_translation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, bool, bool, bool]] = []

    def fake_create(
        _repo_root: Path,
        _queue_root: Path,
        _state_root: Path,
        *,
        max_runs: int,
        dry_run: bool,
        push: bool,
        run_tests: bool,
        release_gate: bool,
        git: publisher.GitRunner,
    ) -> dict[str, object]:
        calls.append(("create", push, run_tests, release_gate))
        assert max_runs == 3
        assert dry_run is True
        assert git is publisher.run_git
        return {"schema_version": 1, "status": "idle", "published": 0}

    def fake_rewrite(
        _repo_root: Path,
        _queue_root: Path,
        _state_root: Path,
        *,
        max_runs: int,
        dry_run: bool,
        push: bool,
        run_tests: bool,
        release_gate: bool,
        git: publisher.GitRunner,
    ) -> dict[str, object]:
        calls.append(("rewrite", push, run_tests, release_gate))
        assert max_runs == 3
        assert dry_run is True
        assert git is publisher.run_git
        return {"schema_version": 1, "status": "idle_rejects_only", "rewritten": 0}

    def fake_translation(
        _repo_root: Path,
        _queue_root: Path,
        _state_root: Path,
        *,
        max_runs: int,
        dry_run: bool,
        push: bool,
        run_tests: bool,
        release_gate: bool,
        git: publisher.GitRunner,
    ) -> dict[str, object]:
        calls.append(("translation", push, run_tests, release_gate))
        assert max_runs == 3
        assert dry_run is True
        assert git is publisher.run_git
        return {"schema_version": 1, "status": "idle", "translated": 0}

    monkeypatch.setattr(publisher, "publish_ready_runs", fake_create)
    monkeypatch.setattr(publisher, "publish_ready_rewrite_runs", fake_rewrite)
    monkeypatch.setattr(publisher, "publish_ready_translation_runs", fake_translation)

    result = publisher.publish_ready_all(
        tmp_path,
        tmp_path / "queue",
        tmp_path / "state",
        max_runs=3,
        dry_run=True,
        push=True,
        run_tests=False,
        release_gate=False,
    )

    assert result["status"] == "ok"
    assert calls == [
        ("create", True, False, False),
        ("rewrite", True, False, False),
        ("translation", True, False, False),
    ]


def test_launchd_template_runs_content_publisher_and_installer_is_valid_shell() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    installer = (repo_root / "scripts/install_agy_content_publisher_launchd.sh").read_text(encoding="utf-8")
    plist = plistlib.loads((repo_root / "ops/launchd/com.pantheon.agy-content-publisher.plist.example").read_bytes())
    arguments = plist["ProgramArguments"]

    assert publisher.DEFAULT_MAX_RUNS == 3
    assert 'MAX_RUNS="${PANTHEON_PUBLISH_MAX_RUNS:-3}"' in installer
    assert 'EXACT_RUN_ID="${PANTHEON_PUBLISH_EXACT_RUN_ID:-}"' in installer
    assert "Canary exact run 必須搭配 PANTHEON_PUBLISH_MAX_RUNS=1" in installer
    assert 'NEW_ONLY="${PANTHEON_PUBLISH_NEW_ONLY:-0}"' in installer
    assert "四軌 recovery 禁止 new-only" in installer
    assert arguments[1:3] == ["-m", "scripts.pantheon_content_runtime_manifest"]
    separator = arguments.index("--")
    service_arguments = arguments[separator + 1 :]
    assert service_arguments[1:3] == ["-m", "scripts.agy_content_publisher"]
    assert service_arguments[3:11] == [
        "--repo-root",
        "__REPO_ROOT__",
        "--queue-root",
        "__QUEUE_ROOT__",
        "--state-root",
        "__REPO_ROOT__/.work/content-publisher",
        "--max-runs",
        "__MAX_RUNS__",
    ]
    assert service_arguments[11:] == [
        "--include-rewrites",
        "--push",
        "--expected-repo-root",
        "__REPO_ROOT__",
        "--expected-queue-root",
        "__QUEUE_ROOT__",
        "--expected-state-root",
        "__REPO_ROOT__/.work/content-publisher",
        "--expected-runtime-sha",
        "__RUNTIME_SHA__",
        "--expected-runtime-digest",
        "__RUNTIME_DIGEST__",
        "--expected-push-mode",
        "push",
    ]
    assert 'ACTION="${1:---install}"' in installer
    assert 'USER_HOME_DIR="${PANTHEON_USER_HOME_DIR:-}"' in installer
    assert 'if [[ "${ACTION}" == "--preflight" ]]' in installer
    assert "--deployment-preflight" in installer
    assert "--manifest-authorized-deployment-preflight" in installer
    assert "--runtime-manifest-authority" in installer
    assert "--expected-manifest-digest" in installer
    assert "--exact-run-id" in installer
    assert "runtime_manifest_digest" in installer
    assert "--expected-runtime-digest" in installer
    assert "--expected-python-executable" in installer
    assert 'PYTHON_BIN="${PYTHON_REALPATH}"' in installer
    assert "ProgramArguments:0 ${PYTHON_BIN}" in installer
    assert "ProgramArguments:17 ${PYTHON_BIN}" in installer
    assert 'run_preflight >/dev/null' in installer
    assert 'launchctl bootstrap "gui/${USER_ID}"' not in installer
    assert ".pantheon-four-lane-stage" in installer
    assert plist["EnvironmentVariables"]["PATH"] == "__PATH__"
    assert (
        plist["EnvironmentVariables"]["PANTHEON_PUBLISHER_STDOUT_LOG"]
        == "__STDOUT_LOG__"
    )
    assert (
        plist["EnvironmentVariables"]["PANTHEON_PUBLISHER_STDERR_LOG"]
        == "__STDERR_LOG__"
    )
    assert "PANTHEON_PUBLISHER_STDOUT_LOG" in installer
    assert "PANTHEON_PUBLISHER_STDERR_LOG" in installer
    assert "manifest_field actor_head" in installer
    assert "optional_manifest_field python_executable" in installer
    assert "manifest_field uv_executable" in installer
    assert 'ORIGIN_MAIN_SHA=' not in installer
    assert "PANTHEON_RUNTIME_ACTOR_HEAD" in installer
    assert "PANTHEON_RUNTIME_PYTHON_EXECUTABLE" in installer
    assert "PANTHEON_RUNTIME_UV_EXECUTABLE" in installer
    assert plist["StartInterval"] == 60
    completed = subprocess.run(
        ["bash", "-n", "scripts/install_agy_content_publisher_launchd.sh"],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_project_python_command_uses_manifest_bound_uv_with_restricted_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    uv_target = tmp_path / "uv"
    uv_target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uv_target.chmod(0o755)
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir()
    manifest = runtime_manifest.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="publisher-uv-bound",
        uv_executable=uv_target,
    )
    manifest_path = tmp_path / "manifest.json"
    runtime_manifest.write_manifest(manifest_path, manifest)
    formal_environment = {
        "PANTHEON_FORMAL_RUNTIME": "1",
        "PANTHEON_RUNTIME_MANIFEST": str(manifest_path),
        "PANTHEON_RUNTIME_MANIFEST_DIGEST": manifest["manifest_digest"],
        "PANTHEON_RUNTIME_IDENTITY": manifest["identity"],
        "PANTHEON_RUNTIME_IDENTITY_DIGEST": manifest["runtime_identity_digest"],
        "PANTHEON_RUNTIME_CODE_DIGEST": manifest["runtime_digest"],
        "PANTHEON_RUNTIME_CONFIG_VERSION": manifest["config_version"],
        "PANTHEON_RUNTIME_GENERATION": manifest["generation"],
        "PANTHEON_RUNTIME_SERVICE_LABEL": "com.pantheon.agy-content-publisher",
        "PANTHEON_RUNTIME_ACTOR_ROOT": manifest["actor_root"],
        "PANTHEON_RUNTIME_QUEUE_ROOT": manifest["queue_root"],
        "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": manifest["publisher_state_root"],
        "PANTHEON_RUNTIME_LOG_ROOT": manifest["log_root"],
        "PANTHEON_RUNTIME_UV_EXECUTABLE": manifest["uv_executable"],
    }
    for key, value in formal_environment.items():
        monkeypatch.setenv(key, str(value))
    assert runtime_manifest.validate_runtime_tick(
        "com.pantheon.agy-content-publisher",
        queue_root=queue,
        state_root=state,
        actor_root=actor,
        log_root=logs,
        require_activation_token=False,
    )["status"] == "PASS"
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "PANTHEON_RUNTIME_UV_EXECUTABLE": str(uv_target),
    }

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import subprocess; from scripts import agy_content_publisher as p; "
            "subprocess.run(p.PROJECT_PYTHON_COMMAND + ['--version'], check=True)",
        ],
        cwd=repo_root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


def test_project_python_command_fails_closed_without_uv_on_restricted_path() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import subprocess; from scripts import agy_content_publisher as p; "
            "subprocess.run(p.PROJECT_PYTHON_COMMAND + ['--version'], check=True)",
        ],
        cwd=repo_root,
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    assert "No such file or directory" in completed.stderr


def test_content_publisher_installer_rejects_python_symlink_to_non_executable(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    python_target = tmp_path / "python-target"
    python_target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python_alias = tmp_path / "python-alias"
    python_alias.symlink_to(python_target)
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "PANTHEON_USER_HOME_DIR": str(tmp_path / "home"),
        "PANTHEON_PYTHON_PATH": str(python_alias),
        "PANTHEON_EXPECTED_RUNTIME_MANIFEST_DIGEST": "a" * 64,
        "TMPDIR": str(tmp_path),
    }

    completed = subprocess.run(
        ["/bin/bash", str(repo_root / "scripts/install_agy_content_publisher_launchd.sh"), "--preflight"],
        cwd=repo_root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    assert "找不到 Pantheon Python" in completed.stderr
    assert not (tmp_path / "home").exists()


def _run_content_publisher_installer_authority_case(
    tmp_path: Path,
    *,
    actor_head: str | None,
    local_head: str,
    origin_main: str,
    manifest_runtime_digest: str,
    actual_runtime_digest: str,
    dirty: bool = False,
    manifest_valid: bool = True,
    formal_preflight: bool = False,
    action: str = "--preflight",
    route_pin_case: str = "",
) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[1]
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    fake_bin = tmp_path / "bin"
    for path in (queue / "runs", state, logs, fake_bin):
        path.mkdir(parents=True)
    python_target = tmp_path / "python-target"
    uv_target = tmp_path / "uv-target"
    manifest = tmp_path / "runtime-manifest.json"
    fields = {
        "actor_root": str(repo_root),
        "queue_root": str(queue),
        "publisher_state_root": str(state),
        "log_root": str(logs),
        "manifest_digest": "a" * 64,
        "identity": "gate2-authority-test",
        "runtime_identity_digest": "b" * 64,
        "runtime_digest": manifest_runtime_digest,
        "config_version": "formal-runtime-v2-gate2",
        "generation": "g2-authority-test",
        "python_executable": str(python_target),
        "uv_executable": str(uv_target),
    }
    if actor_head is not None:
        fields["actor_head"] = actor_head
    if formal_preflight:
        python_target.write_text(
            f"#!/bin/sh\nexec {json.dumps(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
    else:
        python_target.write_text(
            "\n".join(
                [
                    "#!/bin/sh",
                    "if [ \"$1\" = \"-m\" ] && [ \"$2\" = \"scripts.pantheon_content_runtime_manifest\" ]; then",
                    "  if [ \"$3\" = \"validate\" ]; then",
                    f"    {'exit 0' if manifest_valid else 'echo runtime manifest expected digest mismatch >&2; exit 9'}",
                    "  fi",
                    "  if [ \"$3\" = \"field\" ]; then",
                    "    name=\"\"",
                    "    while [ \"$#\" -gt 0 ]; do",
                    "      if [ \"$1\" = \"--name\" ]; then name=\"$2\"; fi",
                    "      shift",
                    "    done",
                    "    case \"$name\" in",
                    *[
                        f"      {name}) echo \"{value}\" ;;"
                        for name, value in fields.items()
                    ],
                    "      *) echo runtime manifest field missing >&2; exit 8 ;;",
                    "    esac",
                    "    exit 0",
                    "  fi",
                    "fi",
                    "if [ \"$1\" = \"-c\" ]; then",
                    f"  case \"$2\" in *model_route*) exec {sys.executable} \"$@\" ;; esac",
                    f"  echo \"{actual_runtime_digest}\"",
                    "  exit 0",
                    "fi",
                    "if [ \"$1\" = \"-m\" ] && [ \"$2\" = \"scripts.agy_content_publisher\" ]; then",
                    "  echo '{\"schema_version\":1,\"status\":\"ready\"}'",
                    "  exit 0",
                    "fi",
                    "exit 7",
                    "",
                ]
            ),
            encoding="utf-8",
        )
    python_target.chmod(0o755)
    uv_target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uv_target.chmod(0o755)
    if formal_preflight:
        formal_manifest = runtime_manifest.build_manifest(
            actor_root=repo_root,
            queue_root=queue,
            publisher_state_root=state,
            log_root=logs,
            identity="gate2-authority-test",
            runtime_digest=manifest_runtime_digest,
            config_version="formal-runtime-v2-gate2",
            generation="g2-authority-test",
            actor_head=local_head,
            python_executable=python_target,
            uv_executable=uv_target,
        )
        runtime_manifest.write_manifest(manifest, formal_manifest)
        fields = {name: str(value) for name, value in formal_manifest.items()}
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                "if [ \"$1\" = \"-C\" ]; then shift 2; fi",
                "if [ \"$1\" = \"status\" ] && [ \"$2\" = \"--porcelain\" ]; then",
                f"  {'echo dirty' if dirty else 'exit 0'}",
                "  exit 0",
                "fi",
                "if [ \"$1\" = \"rev-parse\" ] && [ \"$2\" = \"--show-toplevel\" ]; then",
                f"  echo \"{repo_root}\"",
                "  exit 0",
                "fi",
                "if [ \"$1\" = \"rev-parse\" ] && [ \"$2\" = \"HEAD\" ]; then",
                f"  echo \"{local_head}\"",
                "  exit 0",
                "fi",
                "if [ \"$1\" = \"rev-parse\" ] && [ \"$2\" = \"origin/main\" ]; then",
                f"  echo \"{origin_main}\"",
                "  exit 0",
                "fi",
                "exit 6",
                "",
            ]
        ),
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        "PANTHEON_USER_HOME_DIR": str(tmp_path / "home"),
        "PANTHEON_PYTHON_PATH": str(python_target),
        "PANTHEON_RUNTIME_MANIFEST_FILE": str(manifest),
        "PANTHEON_EXPECTED_RUNTIME_MANIFEST_DIGEST": fields["manifest_digest"],
        "TMPDIR": str(tmp_path),
    }
    if route_pin_case:
        route = pipeline.MODEL_ROUTE_CONFIG
        pin = tmp_path / "home/Library/LaunchAgents/.pantheon-model-routes" / f"model-route-config-{route.digest}.json"
        env.update(AGY_GEMINI_MODEL_ROUTE_CONFIG=str(pin),
                   AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST=route.digest)
        if route_pin_case == "missing_digest":
            del env["AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST"]
        elif route_pin_case == "wrong_digest":
            env["AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST"] = "0" * 64
        elif route_pin_case == "wrong_path":
            env["AGY_GEMINI_MODEL_ROUTE_CONFIG"] = str(tmp_path / "wrong.json")
        elif route_pin_case == "staged_tamper":
            pin.parent.mkdir(parents=True)
            pin.write_text("{}")
    return subprocess.run(
        [
            "/bin/bash",
            str(repo_root / "scripts/install_agy_content_publisher_launchd.sh"),
            action,
        ],
        cwd=repo_root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.skipif(
    not Path("/usr/libexec/PlistBuddy").exists(),
    reason="content publisher installer preflight is macOS launchd specific",
)
def test_content_publisher_installer_accepts_manifest_authorized_detached_actor(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    local_head = "28b8b84b6dfa319d8151aac3bc1a6a819ae82aa1"
    runtime_digest = publisher.runtime_manifest_digest(repo_root)
    completed = _run_content_publisher_installer_authority_case(
        tmp_path,
        actor_head=local_head,
        local_head=local_head,
        origin_main="79bdc809b0b7e17005c5420236dfb71e2bf794c2",
        manifest_runtime_digest=runtime_digest,
        actual_runtime_digest=runtime_digest,
        formal_preflight=True,
    )

    assert completed.returncode == 0, completed.stderr


@pytest.mark.skipif(
    not Path("/usr/libexec/PlistBuddy").exists(),
    reason="content publisher installer preflight is macOS launchd specific",
)
@pytest.mark.parametrize(
    ("overrides", "expected_error"),
    [
        ({"dirty": True}, "publisher actor worktree 不乾淨"),
        ({"local_head": "f" * 40}, "runtime manifest actor_head 不一致"),
        ({"actor_head": None}, "runtime manifest field missing"),
        ({"actor_head": ""}, "runtime manifest actor_head 無效"),
        ({"actor_head": "not-a-sha"}, "runtime manifest actor_head 無效"),
        ({"actual_runtime_digest": "f" * 64}, "publisher runtime digest 與 runtime manifest 不一致"),
        ({"manifest_valid": False}, "runtime manifest expected digest mismatch"),
    ],
)
def test_content_publisher_installer_manifest_authority_fails_closed(
    tmp_path: Path,
    overrides: dict[str, object],
    expected_error: str,
) -> None:
    values: dict[str, object] = {
        "actor_head": "c" * 40,
        "local_head": "c" * 40,
        "origin_main": "d" * 40,
        "manifest_runtime_digest": "e" * 64,
        "actual_runtime_digest": "e" * 64,
    }
    values.update(overrides)

    completed = _run_content_publisher_installer_authority_case(
        tmp_path,
        **values,
    )

    assert completed.returncode != 0
    assert expected_error in completed.stderr


@pytest.mark.skipif(
    not Path("/usr/libexec/PlistBuddy").exists(),
    reason="content publisher installer preflight is macOS launchd specific",
)
def test_content_publisher_installer_accepts_python_symlink_and_uses_realpath(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    fake_bin = tmp_path / "bin"
    for path in (queue / "runs", state, logs, fake_bin):
        path.mkdir(parents=True)
    python_target = tmp_path / "python-target"
    python_alias = tmp_path / "python-alias"
    manifest = tmp_path / "runtime-manifest.json"
    invocations = tmp_path / "python-invocations.log"
    runtime_digest = "d" * 64
    runtime_sha = "e" * 40
    fields = {
        "actor_root": str(repo_root),
        "queue_root": str(queue),
        "publisher_state_root": str(state),
        "log_root": str(logs),
        "manifest_digest": "a" * 64,
        "identity": "canary-symlink-positive",
        "runtime_identity_digest": "b" * 64,
        "runtime_digest": runtime_digest,
        "config_version": "formal-runtime-v2-canary",
        "generation": "canary-symlink-positive",
        "actor_head": runtime_sha,
        "uv_executable": str(python_target),
    }
    python_target.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                f"echo \"$0 $*\" >> {invocations}",
                "if [ \"$1\" = \"-m\" ] && [ \"$2\" = "
                "\"scripts.pantheon_content_runtime_manifest\" ]; then",
                "  if [ \"$3\" = \"validate\" ]; then",
                "    expected=\"\"",
                "    while [ \"$#\" -gt 0 ]; do",
                "      if [ \"$1\" = \"--expected-python-executable\" ]; then",
                "        expected=\"$2\"",
                "      fi",
                "      shift",
                "    done",
                "    [ \"$expected\" = \"$0\" ] || exit 9",
                "    exit 0",
                "  fi",
                "  if [ \"$3\" = \"field\" ]; then",
                "    name=\"\"",
                "    optional=0",
                "    while [ \"$#\" -gt 0 ]; do",
                "      if [ \"$1\" = \"--name\" ]; then",
                "        name=\"$2\"",
                "      fi",
                "      if [ \"$1\" = \"--optional\" ]; then",
                "        optional=1",
                "      fi",
                "      shift",
                "    done",
                "    case \"$name\" in",
                *[
                    f"      {name}) echo \"{value}\" ;;"
                    for name, value in fields.items()
                ],
                "      *) [ \"$optional\" = 1 ] || exit 8 ;;",
                "    esac",
                "    exit 0",
                "  fi",
                "fi",
                "if [ \"$1\" = \"-c\" ]; then",
                f"  echo \"{runtime_digest}\"",
                "  exit 0",
                "fi",
                "if [ \"$1\" = \"-m\" ] && [ \"$2\" = "
                "\"scripts.agy_content_publisher\" ]; then",
                "  echo '{\"schema_version\":1,\"status\":\"ready\"}'",
                "  exit 0",
                "fi",
                "exit 7",
                "",
            ]
        ),
        encoding="utf-8",
    )
    python_target.chmod(0o755)
    python_alias.symlink_to(python_target)
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                "if [ \"$1\" = \"-C\" ]; then shift 2; fi",
                "if [ \"$1\" = \"status\" ] && [ \"$2\" = \"--porcelain\" ]; then",
                "  exit 0",
                "fi",
                "if [ \"$1\" = \"rev-parse\" ]; then",
                f"  echo \"{runtime_sha}\"",
                "  exit 0",
                "fi",
                "exit 6",
                "",
            ]
        ),
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        "PANTHEON_USER_HOME_DIR": str(tmp_path / "home"),
        "PANTHEON_PYTHON_PATH": str(python_alias),
        "PANTHEON_RUNTIME_MANIFEST_FILE": str(manifest),
        "PANTHEON_EXPECTED_RUNTIME_MANIFEST_DIGEST": "a" * 64,
        "PANTHEON_PUBLISH_EXACT_RUN_ID": "canary-run-001",
        "PANTHEON_PUBLISH_MAX_RUNS": "1",
        "TMPDIR": str(tmp_path),
    }

    completed = subprocess.run(
        [
            "/bin/bash",
            str(repo_root / "scripts/install_agy_content_publisher_launchd.sh"),
            "--preflight",
        ],
        cwd=repo_root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    lines = invocations.read_text(encoding="utf-8").splitlines()
    assert lines
    assert all(line.startswith(str(python_target)) for line in lines)
    assert any(
        f"--expected-python-executable {python_target}" in line
        for line in lines
    )
    publisher_invocations = [
        line for line in lines if " -m scripts.agy_content_publisher " in line
    ]
    assert len(publisher_invocations) == 1
    assert publisher_invocations[0].count("--exact-run-id") == 1
    assert "canary-run-001" in publisher_invocations[0]
    assert not any(line.startswith(str(python_alias)) for line in lines)


@pytest.mark.skipif(
    not Path("/usr/libexec/PlistBuddy").exists(),
    reason="content publisher installer preflight is macOS launchd specific",
)
@pytest.mark.parametrize("action", ["--preflight", "--install"])
def test_content_publisher_installer_omits_unset_exact_run_args_under_bash32_set_u(
    tmp_path: Path,
    action: str,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    fake_bin = tmp_path / "bin"
    home = tmp_path / "home"
    for path in (queue / "runs", state, logs, fake_bin, home / "Library" / "LaunchAgents"):
        path.mkdir(parents=True)
    python_target = tmp_path / "python-target"
    manifest = tmp_path / "runtime-manifest.json"
    invocations = tmp_path / "python-invocations.log"
    runtime_digest = "d" * 64
    runtime_sha = "e" * 40
    fields = {
        "actor_root": str(repo_root),
        "queue_root": str(queue),
        "publisher_state_root": str(state),
        "log_root": str(logs),
        "manifest_digest": "a" * 64,
        "identity": "canary-exact-unset",
        "runtime_identity_digest": "b" * 64,
        "runtime_digest": runtime_digest,
        "config_version": "formal-runtime-v2-canary",
        "generation": "canary-exact-unset",
        "actor_head": runtime_sha,
        "uv_executable": str(python_target),
    }
    python_target.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                f"echo \"$0 $*\" >> {invocations}",
                "if [ \"$1\" = \"-m\" ] && [ \"$2\" = "
                "\"scripts.pantheon_content_runtime_manifest\" ]; then",
                "  if [ \"$3\" = \"validate\" ]; then exit 0; fi",
                "  if [ \"$3\" = \"field\" ]; then",
                "    name=\"\"",
                "    optional=0",
                "    while [ \"$#\" -gt 0 ]; do",
                "      if [ \"$1\" = \"--name\" ]; then name=\"$2\"; fi",
                "      if [ \"$1\" = \"--optional\" ]; then optional=1; fi",
                "      shift",
                "    done",
                "    case \"$name\" in",
                *[
                    f"      {name}) echo \"{value}\" ;;"
                    for name, value in fields.items()
                ],
                "      *) [ \"$optional\" = 1 ] || exit 8 ;;",
                "    esac",
                "    exit 0",
                "  fi",
                "fi",
                "if [ \"$1\" = \"-c\" ]; then",
                f"  echo \"{runtime_digest}\"",
                "  exit 0",
                "fi",
                "if [ \"$1\" = \"-m\" ] && [ \"$2\" = "
                "\"scripts.agy_content_publisher\" ]; then",
                "  case \" $* \" in *\" --exact-run-id \"*) exit 11 ;; esac",
                "  echo '{\"schema_version\":1,\"status\":\"ready\"}'",
                "  exit 0",
                "fi",
                "exit 7",
                "",
            ]
        ),
        encoding="utf-8",
    )
    python_target.chmod(0o755)
    fake_git = fake_bin / "git"
    fake_git.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                "if [ \"$1\" = \"-C\" ]; then shift 2; fi",
                "if [ \"$1\" = \"status\" ] && [ \"$2\" = \"--porcelain\" ]; then exit 0; fi",
                "if [ \"$1\" = \"rev-parse\" ]; then",
                f"  echo \"{runtime_sha}\"",
                "  exit 0",
                "fi",
                "exit 6",
                "",
            ]
        ),
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        "PANTHEON_USER_HOME_DIR": str(home),
        "PANTHEON_PYTHON_PATH": str(python_target),
        "PANTHEON_RUNTIME_MANIFEST_FILE": str(manifest),
        "PANTHEON_EXPECTED_RUNTIME_MANIFEST_DIGEST": "a" * 64,
        "TMPDIR": str(tmp_path),
    }

    completed = subprocess.run(
        [
            "/bin/bash",
            str(repo_root / "scripts/install_agy_content_publisher_launchd.sh"),
            action,
        ],
        cwd=repo_root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    lines = invocations.read_text(encoding="utf-8").splitlines()
    publisher_invocations = [
        line for line in lines if " -m scripts.agy_content_publisher " in line
    ]
    assert len(publisher_invocations) == 1
    assert all("--exact-run-id" not in line for line in publisher_invocations)
    if action == "--install":
        staged = home / "Library" / "LaunchAgents" / ".pantheon-four-lane-stage"
        assert (staged / "com.pantheon.agy-content-publisher.plist").is_file()
        assert (staged / "manifest-digest").read_text(encoding="utf-8").strip() == (
            "a" * 64
        )
        assert (staged / "generation").read_text(encoding="utf-8").strip() == (
            "canary-exact-unset"
        )
        assert (staged / "publisher-max-runs").read_text(encoding="utf-8").strip() == "3"
        assert not (staged / "publisher-exact-run-id").exists()


def test_four_lane_recovery_publisher_rejects_new_only_before_mutation(
    tmp_path: Path,
) -> None:
    """REG-PANTHEON-FOUR-LANE-REJECT-NEW-ONLY-001。"""
    repo_root = Path(__file__).resolve().parents[1]
    queue = tmp_path / "queue"
    (queue / "runs").mkdir(parents=True)
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "PANTHEON_USER_HOME_DIR": str(tmp_path / "home"),
        "PANTHEON_PYTHON_PATH": "/usr/bin/true",
        "PANTHEON_GEMINI_QUEUE_ROOT": str(queue),
        "PANTHEON_PUBLISH_NEW_ONLY": "1",
        "TMPDIR": str(tmp_path),
    }

    completed = subprocess.run(
        ["/bin/bash", str(repo_root / "scripts/install_agy_content_publisher_launchd.sh"), "--preflight"],
        cwd=repo_root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    assert "四軌 recovery 禁止 new-only" in completed.stderr
    assert not (tmp_path / "home").exists()


def test_publish_ready_runs_new_only_does_not_seed_translations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        publisher,
        "_seed_pending_translations",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("new-only must not seed translations")
        ),
    )
    monkeypatch.setattr(publisher, "collect_ready_runs", lambda *_args, **_kwargs: [])

    def fake_git(
        _repo_root: Path,
        args: list[str],
        _input_text: str | None = None,
    ) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]):
            return "a" * 40
        return ""

    result = publisher.publish_ready_runs(
        tmp_path,
        tmp_path / "queue",
        tmp_path / "state",
        git=fake_git,
        run_tests=False,
        release_gate=False,
        seed_translations=False,
    )

    assert result["status"] == "idle"
    assert result["seeded_translation_runs"] == []


def test_main_new_only_passes_translation_seed_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    captured: dict[str, object] = {}

    def fake_publish(*_args: object, **kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"schema_version": 1, "status": "idle", "published": 0}

    monkeypatch.setattr(
        publisher,
        "parse_args",
        lambda: publisher.argparse.Namespace(
            repo_root=tmp_path,
            queue_root=queue_root,
            state_root=state_root,
            max_runs=3,
            exact_run_id=None,
            exact_fresh_ja_run_id=None,
            prepare_exact_fresh_ja_source_run_id=None,
            prepare_exact_fresh_ja_article_id=None,
            dry_run=True,
            rewrite_release=False,
            include_rewrites=False,
            new_only=True,
            legacy_report=False,
            push=False,
            deployment_preflight=False,
            recover_exhausted_create_run=[],
            skip_tests=False,
            skip_release_gate=False,
            expected_repo_root=None,
            expected_queue_root=None,
            expected_state_root=None,
            expected_runtime_sha=None,
            expected_runtime_digest=None,
            expected_push_mode=None,
        ),
    )
    monkeypatch.setattr(publisher, "publish_ready_runs", fake_publish)
    monkeypatch.setattr(
        publisher,
        "_isolated_transaction_worktree",
        lambda _actor, _state: nullcontext(tmp_path),
    )

    assert publisher.main() == 0
    assert captured["seed_translations"] is False
    assert json.loads(capsys.readouterr().out)["status"] == "idle"


def _release_stage_plan(repo_root: Path, version: str) -> publisher.ReleaseNamespacePlan:
    repo_root.mkdir(parents=True, exist_ok=True)
    (repo_root / "pyproject.toml").write_text(
        f'[project]\nversion = "{version}"\n', encoding="utf-8"
    )
    (repo_root / "package.json").write_text(
        json.dumps({"version": version}) + "\n", encoding="utf-8"
    )
    return publisher.ReleaseNamespacePlan(
        base_version=version,
        selected_version=version,
        selected_tag=f"v{version}",
        occupied_versions=(),
        local_tags=(),
        remote_tags=(),
    )


def test_stage_commit_pushes_release_commit_and_tag_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    checked: list[list[str]] = []

    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        calls.append(args)
        return "c" * 40 if args == ["rev-parse", "HEAD"] else ""

    monkeypatch.setattr(publisher, "_run_checked", lambda _repo, args: checked.append(args))

    publisher._stage_commit_tag_push(
        tmp_path,
        "0.3.59",
        fake_git,
        namespace_plan=_release_stage_plan(tmp_path, "0.3.59"),
        push=True,
        release_gate=True,
    )

    assert checked == [
        [*publisher.PROJECT_PYTHON_COMMAND, "scripts/verify_host_canonical.py"],
        [
            *publisher.PROJECT_PYTHON_COMMAND,
            "scripts/check_release_record.py",
            "--base-ref",
            "origin/main",
            "--require-head-tag",
        ],
    ]
    assert calls[-1] == ["push", "--atomic", "origin", "HEAD:main", "v0.3.59"]


def test_push_checks_live_canonical_host_before_git_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, list[str]]] = []

    def fake_checked(_repo_root: Path, args: list[str]) -> None:
        events.append(("check", args))

    def fake_git(_repo_root: Path, args: list[str], _input_text: str | None = None) -> str:
        events.append(("git", args))
        return "c" * 40 if args == ["rev-parse", "HEAD"] else ""

    monkeypatch.setattr(publisher, "_run_checked", fake_checked)

    publisher._stage_commit_tag_push(
        tmp_path,
        "0.3.59",
        fake_git,
        namespace_plan=_release_stage_plan(tmp_path, "0.3.59"),
        push=True,
        release_gate=False,
    )

    canonical_check = (
        "check",
        [*publisher.PROJECT_PYTHON_COMMAND, "scripts/verify_host_canonical.py"],
    )
    first_mutation = next(
        index
        for index, event in enumerate(events)
        if event[0] == "git" and event[1][0] in {"add", "commit", "tag", "push"}
    )
    assert canonical_check in events
    assert events.index(canonical_check) < first_mutation


def test_local_release_does_not_require_live_canonical_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[list[str]] = []

    monkeypatch.setattr(publisher, "_run_checked", lambda _repo, args: checked.append(args))

    publisher._stage_commit_tag_push(
        tmp_path,
        "0.3.59",
        lambda _repo, args, _input=None: "c" * 40 if args == ["rev-parse", "HEAD"] else "",
        namespace_plan=_release_stage_plan(tmp_path, "0.3.59"),
        push=False,
        release_gate=False,
    )

    assert checked == []


def test_recovery_removes_unpushed_commit_and_tag_but_preserves_failure_evidence(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    state_root = tmp_path / "state"
    (repo_root / "app/web").mkdir(parents=True)
    article_html = repo_root / "app/web/article.html"
    article_html.write_text("old\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.email", "publisher-test@example.invalid"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.name", "Publisher Test"], cwd=repo_root, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_root, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo_root, check=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    article_html.write_text("new\n", encoding="utf-8")
    subprocess.run(["git", "add", "app/web/article.html"], cwd=repo_root, check=True)
    subprocess.run(["git", "commit", "-qm", "candidate"], cwd=repo_root, check=True)
    subprocess.run(["git", "tag", "-a", "v0.3.59", "-m", "candidate"], cwd=repo_root, check=True)

    evidence = publisher._recover_failed_publish(
        repo_root,
        state_root,
        base_sha=base_sha,
        phase="translation",
        run_ids=["translate-ko"],
        error=subprocess.CalledProcessError(1, ["release-gate"]),
        git=publisher.run_git,
    )

    assert subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip() == base_sha
    assert subprocess.run(
        ["git", "tag", "--list", "v0.3.59"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout == ""
    assert subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout == ""
    failure = json.loads(evidence.read_text(encoding="utf-8"))
    assert failure["removed_local_tags"] == ["v0.3.59"]
    assert failure["repo_recovered"] is True


def _init_recovery_repo(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    repo_root = tmp_path / "repo"
    state_root = tmp_path / "state"
    queue_root = tmp_path / "queue"
    owned = repo_root / "app/web/owned.txt"
    owned.parent.mkdir(parents=True)
    owned.write_bytes(b"base\n")
    (repo_root / "app/web/untouched.txt").write_bytes(b"untouched\n")
    subprocess.run(["git", "init", "-q"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.email", "publisher-test@example.invalid"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.name", "Publisher Test"], cwd=repo_root, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_root, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo_root, check=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return repo_root, queue_root, state_root, base_sha


def test_transaction_preserves_owned_change_between_clean_check_and_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root, queue_root, state_root, base_sha = _init_recovery_repo(tmp_path)
    owned = repo_root / "app/web/owned.txt"

    def clean_check(_repo: Path, _git: publisher.GitRunner) -> str:
        owned.write_bytes(b"concurrent-before-mutation\n")
        return base_sha

    monkeypatch.setattr(publisher, "_assert_clean_origin_head", clean_check)

    @publisher._recoverable_publish("create", "published")
    def failing_publish(
        repo: Path,
        _queue: Path,
        _state: Path,
        *,
        git: publisher.GitRunner = publisher.run_git,
        _transaction_base_sha: str | None = None,
        _mutation_journal: publisher.MutationJournal | None = None,
    ) -> dict[str, object]:
        assert _transaction_base_sha == base_sha
        assert _mutation_journal is not None
        _mutation_journal.begin()
        _mutation_journal.capture(
            lambda: (repo / "app/web/owned.txt").write_bytes(b"publisher\n")
        )
        raise RuntimeError("candidate-specific failure")

    with pytest.raises(publisher.PublishBlocked, match="did not restore a clean repo"):
        failing_publish(repo_root, queue_root, state_root)

    assert owned.read_bytes() == b"concurrent-before-mutation\n"
    failure = json.loads(next((state_root / "evidence").glob("failed-create-*/failure.json")).read_text(encoding="utf-8"))
    assert failure["status_after_recovery"] == ["M app/web/owned.txt"]


def test_recovery_never_overwrites_concurrent_post_image_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root, queue_root, state_root, base_sha = _init_recovery_repo(tmp_path)
    owned = repo_root / "app/web/owned.txt"
    monkeypatch.setattr(publisher, "_assert_clean_origin_head", lambda _repo, _git: base_sha)

    @publisher._recoverable_publish("create", "published")
    def failing_publish(
        repo: Path,
        _queue: Path,
        _state: Path,
        *,
        git: publisher.GitRunner = publisher.run_git,
        _transaction_base_sha: str | None = None,
        _mutation_journal: publisher.MutationJournal | None = None,
    ) -> dict[str, object]:
        assert _mutation_journal is not None
        _mutation_journal.begin()
        (repo / "app/web/owned.txt").write_bytes(b"publisher\n")
        _mutation_journal.checkpoint(["app/web/owned.txt"])
        (repo / "app/web/owned.txt").write_bytes(b"concurrent-after-mutation\n")
        raise RuntimeError("candidate-specific failure")

    with pytest.raises(publisher.PublishBlocked, match="did not restore a clean repo"):
        failing_publish(repo_root, queue_root, state_root)

    assert owned.read_bytes() == b"concurrent-after-mutation\n"
    failure = json.loads(next((state_root / "evidence").glob("failed-create-*/failure.json")).read_text(encoding="utf-8"))
    assert failure["concurrent_write_conflicts"] == ["app/web/owned.txt"]


def test_recovery_preserves_concurrent_owned_write_before_unattributed_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root, queue_root, state_root, base_sha = _init_recovery_repo(tmp_path)
    owned = repo_root / "app/web/owned.txt"
    monkeypatch.setattr(publisher, "_assert_clean_origin_head", lambda _repo, _git: base_sha)

    @publisher._recoverable_publish("create", "published")
    def failing_publish(
        repo: Path,
        _queue: Path,
        _state: Path,
        *,
        git: publisher.GitRunner = publisher.run_git,
        _transaction_base_sha: str | None = None,
        _mutation_journal: publisher.MutationJournal | None = None,
    ) -> dict[str, object]:
        assert _mutation_journal is not None
        _mutation_journal.begin()
        (repo / "app/web/owned.txt").write_bytes(b"publisher\n")
        (repo / "app/web/owned.txt").write_bytes(b"concurrent-before-checkpoint\n")
        _mutation_journal.checkpoint(["app/web/owned.txt"])
        raise RuntimeError("candidate-specific failure")

    with pytest.raises(publisher.PublishBlocked, match="did not restore a clean repo"):
        failing_publish(repo_root, queue_root, state_root)

    assert owned.read_bytes() == b"concurrent-before-checkpoint\n"
    failure = json.loads(next((state_root / "evidence").glob("failed-create-*/failure.json")).read_text(encoding="utf-8"))
    assert failure["concurrent_write_conflicts"] == ["app/web/owned.txt"]
    assert failure["repo_recovered"] is False


@pytest.mark.parametrize(
    ("remote_main", "remote_tag", "expected"),
    [
        ("base", "", "rollback"),
        ("candidate", "candidate", "committed"),
        ("candidate", "", "unknown"),
    ],
)
def test_atomic_push_exception_reconciles_remote_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    remote_main: str,
    remote_tag: str,
    expected: str,
) -> None:
    candidate = "c" * 40
    base = "b" * 40
    evidence_dir = tmp_path / "evidence"
    namespace_plan = _release_stage_plan(tmp_path, "0.3.59")

    def fake_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        if args[:2] == ["push", "--atomic"]:
            raise subprocess.CalledProcessError(1, args)
        if args == ["rev-parse", "HEAD"]:
            return candidate
        if args == ["rev-parse", "origin/main"]:
            return candidate if remote_main == "candidate" else base
        if args == ["rev-parse", "refs/agy-publisher-reconcile/v0.3.59^{}"]:
            return candidate if remote_tag == "candidate" else base
        if args[:2] == ["ls-remote", "origin"]:
            return f"{candidate}\trefs/tags/v0.3.59^{{}}\n" if remote_tag == "candidate" else ""
        return ""

    monkeypatch.setattr(publisher, "_run_checked", lambda _repo, _args: None)
    if expected == "rollback":
        with pytest.raises(subprocess.CalledProcessError):
            publisher._stage_commit_tag_push(
                tmp_path,
                "0.3.59",
                fake_git,
                namespace_plan=namespace_plan,
                push=True,
                release_gate=False,
                outcome_evidence_dir=evidence_dir,
            )
    elif expected == "unknown":
        with pytest.raises(publisher.PushOutcomeUnknown):
            publisher._stage_commit_tag_push(
                tmp_path,
                "0.3.59",
                fake_git,
                namespace_plan=namespace_plan,
                push=True,
                release_gate=False,
                outcome_evidence_dir=evidence_dir,
            )
        unknown = json.loads((evidence_dir / "push-outcome-unknown.json").read_text(encoding="utf-8"))
        assert unknown["status"] == "PUSH_OUTCOME_UNKNOWN"
        assert unknown["remote_main"] == candidate
        assert unknown["remote_tag"] is None
    else:
        assert publisher._stage_commit_tag_push(
            tmp_path,
            "0.3.59",
            fake_git,
            namespace_plan=namespace_plan,
            push=True,
            release_gate=False,
            outcome_evidence_dir=evidence_dir,
        ) == candidate


def test_replacement_publish_prepared_before_remote_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    evidence_dir = state_root / "evidence" / "translation-0.3.59"
    candidate = "c" * 40
    base = "b" * 40
    namespace_plan = _release_stage_plan(tmp_path, "0.3.59")
    context = {
        "stage_receipt_sha256": "1" * 64, "approved_candidate_file_sha256": "2" * 64,
        "approved_article_sha256": "3" * 64, "approved_review_file_sha256": "4" * 64,
        "formal_review_result_sha256": "5" * 64, "formal_job_id": "6" * 40,
        "formal_request_sha256": "6" * 64, "replacement_of": "old-run",
        "replacement_reason": "reviewed replacement", "record_before_sha256": "7" * 64,
        "record_after_sha256": "8" * 64, "module_before_sha256": "9" * 64,
        "module_after_sha256": "a" * 64, "manifest_sha256": "d" * 64,
        "base_sha": base, "expected_remote_main_before": base,
        "publication_plan_digest": "e" * 64,
        "ledger_path": str(state_root / "ledger.json"),
        "publish_evidence_path": str(evidence_dir / "translation-evidence.json"),
        "recorded_at": "2026-08-30T00:00:00+00:00",
    }

    def fake_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        if args == ["rev-parse", "HEAD"]:
            return candidate
        if args[:2] == ["push", "--atomic"]:
            prepared = json.loads(publisher._unresolved_push_path(state_root).read_text())
            assert prepared["status"] == "PUSH_PREPARED"
            assert prepared["target_commit_sha"] == candidate
        return ""

    monkeypatch.setattr(publisher, "_run_checked", lambda _repo, _args: None)
    publisher._stage_commit_tag_push(
        tmp_path, "0.3.59", fake_git, namespace_plan=namespace_plan,
        push=True, release_gate=False, outcome_evidence_dir=evidence_dir,
        state_root=state_root, phase="translation", run_ids=["replacement-01"],
        prepared_context=context,
    )

    assert publisher._unresolved_push_path(state_root).is_file()


def test_replacement_publish_local_commit_before_prepared_fails_closed_without_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"; queue_root = tmp_path / "queue"; state_root = tmp_path / "state"
    (repo_root / ".git").mkdir(parents=True)
    monkeypatch.setattr(publisher, "_validate_formal_runtime", lambda *_args: None)
    monkeypatch.setattr(
        publisher, "_assert_clean_origin_head",
        lambda _repo, _git: (_ for _ in ()).throw(publisher.PublishBlocked("local HEAD is ahead")),
    )
    remote_calls: list[list[str]] = []

    def fake_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        if args == ["rev-parse", "--git-common-dir"]:
            return ".git"
        if args and args[0] in {"fetch", "push", "ls-remote"}:
            remote_calls.append(args)
        return ""

    with pytest.raises(publisher.PublishBlocked, match="local HEAD is ahead"):
        publisher.publish_ready_translation_runs(
            repo_root, queue_root, state_root, git=fake_git,
            max_runs=1, exact_run_ids=["replacement-01"], push=True,
        )

    assert remote_calls == []
    assert not publisher._unresolved_push_path(state_root).exists()


@pytest.mark.parametrize(
    ("initial_main", "initial_tag", "expected_second_push", "crash_after_ledger", "ledger_drift"),
    [("target", "target", None, False, False), ("target", "target", None, True, False),
     ("target", "target", "BLOCKED_LEDGER", True, True),
     ("target", None, "refs/tags", False, False), ("base", "target", "HEAD:refs/heads/main", False, False),
     ("base", None, "--atomic", False, False), ("third", "target", "BLOCKED", False, False),
     ("target", "wrong-object", "BLOCKED_TAG", False, False),
     ("target", "duplicate-peeled", "BLOCKED_TAG", False, False),
     ("target", "duplicate-unpeeled", "BLOCKED_TAG", False, False),
     ("target", "malformed", "BLOCKED_TAG", False, False),
     ("target", "extra-line", "BLOCKED_TAG", False, False)],
)
@pytest.mark.parametrize("native", [False, True])
def test_replacement_publish_reconciles_crash_after_push_before_ledger_without_second_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    initial_main: str, initial_tag: str | None, expected_second_push: str | None,
    crash_after_ledger: bool, ledger_drift: bool, native: bool,
) -> None:
    fixture, _receipt = _sealed_replacement_publisher_fixture(tmp_path, monkeypatch, native=native)
    repo_root, queue_root, state_root = _sealed_publisher_roots(fixture)
    monkeypatch.setattr(publisher, "_public_article_count", lambda _repo: 1)
    ready = publisher.collect_ready_translation_runs(
        repo_root, queue_root, state_root,
        exact_run_ids=[fixture["kwargs"]["expected_run_id"]],
    )
    state, brief, candidate, review = ready[0]
    approval = publisher.pipeline.build_approval(
        candidate["run_id"], candidate["articles"], review,
        {candidate["articles"][0]["article_id"]: "APPROVE"}, publisher.PUBLISHER_ID,
    )
    publisher.multilingual.apply_approved_translations(
        repo_root, candidate["run_id"], brief, candidate, review, approval,
        public_replacement=state["_approved_revision_stage"]["public_replacement"],
        source_loader=lambda _repo, _article_id: brief["articles"][0]["source"],
    )
    version = "0.3.998"; base = "b" * 40; target = "c" * 40
    evidence_dir = state_root / "evidence" / f"translation-{version}"
    published = [(candidate["run_id"], "en", candidate["articles"][0]["source_article_id"],
                  state["_approved_revision_stage"]["receipt_sha256"], state["_approved_revision_stage"])]
    context = publisher._translation_prepared_context(
        published, [candidate["run_id"]], base, version, state_root, evidence_dir
    )
    namespace_plan = _release_stage_plan(tmp_path, version)
    pushes: list[list[str]] = []

    def first_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        if args == ["rev-parse", "HEAD"]:
            return target
        if args[:2] == ["push", "--atomic"]:
            pushes.append(args)
        return ""

    monkeypatch.setattr(publisher, "_run_checked", lambda _repo, _args: None)
    publisher._stage_commit_tag_push(
        repo_root, version, first_git, namespace_plan=namespace_plan, push=True,
        release_gate=False, outcome_evidence_dir=evidence_dir, state_root=state_root,
        phase="translation", run_ids=[candidate["run_id"]], prepared_context=context,
    )

    converged = False; local_only = False

    def reconcile_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        nonlocal converged
        if local_only and args and args[0] in {"fetch", "ls-remote", "push"}:
            raise AssertionError(f"remote call forbidden: {args}")
        if args in (["rev-parse", "HEAD"], ["rev-parse", f"v{version}^{{}}"]):
            return target
        if args == ["rev-parse", f"{target}^"]:
            return base
        if args == ["rev-parse", f"refs/tags/v{version}"]:
            return "d" * 40
        if args[:2] == ["diff", "--name-only"]:
            return fixture["module_path"].relative_to(repo_root).as_posix()
        if args == ["rev-parse", "origin/main"]:
            return target if converged or initial_main == "target" else ("e" * 40 if initial_main == "third" else base)
        if args[:2] == ["ls-remote", "origin"]:
            present = converged or initial_tag not in {None}
            tag_object = "e" * 40 if initial_tag == "wrong-object" else "d" * 40
            if initial_tag == "duplicate-peeled":
                return f"{target}\trefs/tags/v{version}^{{}}\n{target}\trefs/tags/v{version}^{{}}\n"
            if initial_tag == "duplicate-unpeeled":
                return f"{'d' * 40}\trefs/tags/v{version}\n{'d' * 40}\trefs/tags/v{version}\n"
            if initial_tag == "malformed":
                return "malformed-tag-output\n"
            if initial_tag == "extra-line":
                return f"{'d' * 40}\trefs/tags/v{version}\n{target}\trefs/tags/v{version}^{{}}\n{'e' * 40}\trefs/tags/other\n"
            return f"{tag_object}\trefs/tags/v{version}\n{target}\trefs/tags/v{version}^{{}}\n" if present else ""
        if args and args[0] == "push":
            _assert_lifecycle_held(repo_root / "agy-content-publisher.lifecycle.lock", True)
            pushes.append(args)
            converged = True
        return ""

    if expected_second_push in {"BLOCKED", "BLOCKED_TAG"}:
        with pytest.raises(publisher.PublishBlocked, match="remote refs diverged|tag identity"):
            publisher._resume_prepared_translation(
                repo_root, queue_root, state_root, reconcile_git,
                json.loads(publisher._unresolved_push_path(state_root).read_text()),
            )
        assert len(pushes) == 1
        assert publisher._unresolved_push_path(state_root).is_file()
        return
    if crash_after_ledger:
        atomic_write = publisher._atomic_write_json
        def crash_after_ledger_write(path: Path, payload: object) -> None:
            atomic_write(path, payload)
            if path == publisher._ledger_path(state_root):
                raise RuntimeError("crash after ledger")
        monkeypatch.setattr(publisher, "_atomic_write_json", crash_after_ledger_write)
        with pytest.raises(RuntimeError, match="crash after ledger"):
            publisher._resume_prepared_translation(repo_root, queue_root, state_root, reconcile_git,
                                                   json.loads(publisher._unresolved_push_path(state_root).read_text()))
        monkeypatch.setattr(publisher, "_atomic_write_json", atomic_write)
        local_only = True
        monkeypatch.setattr(publisher, "collect_ready_translation_runs", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("collector forbidden")))
        protected_paths = [publisher._ledger_path(state_root), fixture["module_path"], fixture["queue_state_path"], fixture["run_dir"] / "editorial-staging/current.json"]
        protected_before = {path: path.read_bytes() for path in protected_paths}
        if ledger_drift:
            ledger = json.loads(publisher._ledger_path(state_root).read_text())
            ledger["translation_published_runs"][-1]["published_at"] = "drift"
            publisher._atomic_write_json(publisher._ledger_path(state_root), ledger)
            with pytest.raises(publisher.PublishBlocked, match="ledger differs"):
                publisher._resume_prepared_translation(repo_root, queue_root, state_root, reconcile_git,
                                                       json.loads(publisher._unresolved_push_path(state_root).read_text()))
            assert len(pushes) == 1
            return
        remove_control = publisher._remove_prepared_control
        monkeypatch.setattr(publisher, "_remove_prepared_control", lambda _state: (_ for _ in ()).throw(RuntimeError("crash before control cleanup")))
        with pytest.raises(RuntimeError, match="crash before control cleanup"):
            publisher._resume_prepared_translation(repo_root, queue_root, state_root, reconcile_git,
                                                   json.loads(publisher._unresolved_push_path(state_root).read_text()))
        evidence_path = state_root / "evidence" / f"translation-{version}" / "translation-evidence.json"
        evidence_before_cleanup = evidence_path.read_bytes()
        monkeypatch.setattr(publisher, "_remove_prepared_control", remove_control)
    prepared_control = json.loads(publisher._unresolved_push_path(state_root).read_text())
    canonical_entry, canonical_evidence = publisher._translation_finalization_records(repo_root, reconcile_git, prepared_control, candidate, state["_approved_revision_stage"]["public_replacement"])
    result = publisher._resume_prepared_translation(
        repo_root, queue_root, state_root, reconcile_git,
        prepared_control,
    )

    ledger = json.loads((state_root / "ledger.json").read_text())
    assert result["status"] == ("ALREADY_PUBLISHED" if crash_after_ledger else "PUBLISHED_TRANSLATION")
    assert len(pushes) == (1 if expected_second_push is None else 2)
    if expected_second_push is not None:
        assert expected_second_push in " ".join(pushes[-1])
    assert len([item for item in ledger["translation_published_runs"] if item["run_id"] == candidate["run_id"]]) == 1
    assert [item for item in ledger["translation_published_runs"] if item["run_id"] == candidate["run_id"]] == [canonical_entry]
    assert (state_root / "evidence" / f"translation-{version}" / "translation-evidence.json").read_bytes() == json.dumps(canonical_evidence, ensure_ascii=False, indent=2).encode() + b"\n"
    assert not publisher._unresolved_push_path(state_root).exists()
    if crash_after_ledger:
        assert evidence_path.read_bytes() == evidence_before_cleanup
        assert {path: path.read_bytes() for path in protected_paths} == protected_before
    if initial_main == initial_tag == "target" and not crash_after_ledger:
        publisher._atomic_write_json(publisher._unresolved_push_path(state_root), prepared_control)
        assert publisher._resume_prepared_translation(repo_root, queue_root, state_root, reconcile_git,
                                                      prepared_control)["status"] == "ALREADY_PUBLISHED"
        assert len(pushes) == 1


def test_unresolved_push_record_blocks_next_full_publish_before_clean_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = "c" * 40
    base = "b" * 40
    state_root = tmp_path / "state"
    evidence_dir = state_root / "evidence" / "publish-0.3.59"
    namespace_plan = _release_stage_plan(tmp_path, "0.3.59")

    def fake_git(_repo: Path, args: list[str], _input: str | None = None) -> str:
        if args[:2] == ["push", "--atomic"]:
            raise subprocess.CalledProcessError(1, args)
        if args == ["rev-parse", "HEAD"]:
            return candidate
        if args == ["rev-parse", "origin/main"]:
            return candidate
        if args[:2] == ["ls-remote", "origin"]:
            return ""
        if args == ["rev-parse", "--git-common-dir"]:
            return str(tmp_path / "git-common")
        return ""

    monkeypatch.setattr(publisher, "_run_checked", lambda _repo, _args: None)
    with pytest.raises(publisher.PushOutcomeUnknown):
        publisher._stage_commit_tag_push(
            tmp_path,
            "0.3.59",
            fake_git,
            namespace_plan=namespace_plan,
            push=True,
            release_gate=False,
            outcome_evidence_dir=evidence_dir,
            state_root=state_root,
            phase="create",
            run_ids=["run-failed"],
        )

    control_path = publisher._unresolved_push_path(state_root)
    control = json.loads(control_path.read_text(encoding="utf-8"))
    assert control["status"] == "PUSH_OUTCOME_UNKNOWN"
    assert control["candidate_sha"] == candidate
    assert control["remote_main"] == candidate
    assert control["remote_tag"] is None

    clean_origin_called = False

    def fail_if_clean_origin_runs(_repo: Path, _git: publisher.GitRunner) -> str:
        nonlocal clean_origin_called
        clean_origin_called = True
        raise AssertionError("clean-origin must not run while push control is unresolved")

    monkeypatch.setattr(publisher, "_assert_clean_origin_head", fail_if_clean_origin_runs)
    with pytest.raises(publisher.PublishBlocked, match="unresolved push"):
        publisher.publish_ready_runs(
            tmp_path,
            tmp_path / "queue",
            state_root,
            git=fake_git,
            push=False,
            run_tests=False,
            release_gate=False,
        )

    assert clean_origin_called is False
    assert control_path.is_file()
    with pytest.raises(publisher.PublishBlocked, match="remote refs have not converged"):
        publisher._reconcile_unresolved_push(tmp_path, state_root, fake_git)
    assert control_path.is_file()


def test_failed_first_queue_run_is_deferred_and_second_run_remains_publishable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publisher.pipeline, "load_publication_reference_corpus", lambda _repo: [])
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dirs: dict[str, Path] = {}
    states: dict[str, dict[str, object]] = {}
    for index, run_id in enumerate(("run-bad", "run-good"), start=1):
        run_dir = tmp_path / "runs" / run_id
        run_dir.mkdir(parents=True)
        run_dirs[run_id] = run_dir
        _write_json(run_dir / "brief.json", {"run_id": run_id, "mode": "create"})
        _write_json(
            run_dir / "candidate.json",
            {
                "run_id": run_id,
                "mode": "create",
                "articles": [
                    {
                        "id": f"AUTO-{index:03d}",
                        "serial": f"astrology-{index:04d}",
                        "urlSlug": f"queue-{index}",
                        "bodySections": [],
                    }
                ],
            },
        )
        _write_json(run_dir / "review.json", {"run_id": run_id})
        state = {
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "complete",
            "result": {"candidate": str(run_dir / "candidate.json")},
        }
        states[run_id] = state
        _write_json(queue_root / "runs" / f"{index:02d}-{run_id}.json", state)

    monkeypatch.setattr(
        publisher,
        "_load_completed_run",
        lambda path: (
            states["run-bad" if "run-bad" in path.name else "run-good"],
            publisher._read_json(run_dirs["run-bad" if "run-bad" in path.name else "run-good"] / "candidate.json"),
            {"run_id": "run-bad" if "run-bad" in path.name else "run-good"},
        ),
    )
    monkeypatch.setattr(publisher, "_review_is_clean_approve", lambda _review: True)
    monkeypatch.setattr(publisher.pipeline, "quality_findings", lambda _articles: [])
    failure_evidence = state_root / "evidence" / "failed-run-bad" / "failure.json"
    _write_json(failure_evidence, {"status": "FAILED_RECOVERED"})
    publisher._record_retry_failure(state_root, "create", ["run-bad"], RuntimeError("bad candidate"), failure_evidence)
    retry_path = publisher._retry_path(state_root, "create", "run-bad")
    retry_state = publisher._read_json(retry_path)
    retry_state["next_eligible_at"] = "2000-01-01T00:00:00+08:00"
    _write_json(retry_path, retry_state)

    ready = publisher.collect_ready_runs(queue_root, state_root, limit=1)

    assert [state["run_id"] for state, _candidate, _review in ready] == ["run-good"]
    assert (queue_root / "runs" / "01-run-bad.json").is_file()
    assert (run_dirs["run-bad"] / "candidate.json").is_file()
    retry = publisher._read_json(publisher._retry_path(state_root, "create", "run-bad"))
    assert retry["attempts"] == 1
    assert retry["candidate_preserved"] is True

    repo_root = tmp_path / "repo"
    published_path = repo_root / "app/web/published.txt"
    published_path.parent.mkdir(parents=True)
    published_path.write_text("base\n", encoding="utf-8")
    (repo_root / "tests").mkdir()
    (repo_root / "tests/test_web.py").write_text("baseline\n", encoding="utf-8")
    for relative, content in (
        ("pyproject.toml", '[project]\nversion = "0.3.58"\n'),
        ("package.json", '{"version":"0.3.58"}\n'),
        ("CHANGELOG.md", "# changelog\n"),
    ):
        (repo_root / relative).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.email", "publisher-test@example.invalid"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.name", "Publisher Test"], cwd=repo_root, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(repo_root)], cwd=repo_root, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_root, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo_root, check=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    monkeypatch.setattr(publisher, "_assert_clean_origin_head", lambda _repo, _git: base_sha)
    monkeypatch.setattr(
        publisher,
        "_seed_pending_translations",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("new-only must not seed translations after publish")
        ),
    )
    monkeypatch.setattr(publisher.pipeline, "build_approval", lambda *_args, **_kwargs: {"status": "approved"})

    def apply_good(repo: Path, *_args: object, **_kwargs: object) -> list[Path]:
        target = repo / "app/web/published.txt"
        target.write_text("run-good\n", encoding="utf-8")
        return [target]

    monkeypatch.setattr(publisher.pipeline, "apply_approved_candidates", apply_good)
    monkeypatch.setattr(
        publisher, "_bump_patch_version", lambda _repo, _plan: "0.3.59"
    )
    monkeypatch.setattr(publisher, "_public_article_count", lambda _repo: 1)
    monkeypatch.setattr(publisher, "_run_prerender", lambda _repo, **_kwargs: None)
    monkeypatch.setattr(publisher, "_run_feed", lambda _repo: None)
    monkeypatch.setattr(publisher, "_prepend_changelog", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(publisher, "_sync_web_test_release_fixture", lambda *_args, **_kwargs: repo_root / "tests/test_web.py")
    monkeypatch.setattr(publisher, "_stage_commit_tag_push", lambda *_args, **_kwargs: "d" * 40)

    result = publisher.publish_ready_runs(
        repo_root,
        queue_root,
        state_root,
        max_runs=1,
        push=False,
        run_tests=False,
        release_gate=False,
        seed_translations=False,
    )

    assert result["status"] == "PUBLISHED"
    assert result["run_ids"] == ["run-good"]
    assert result["seeded_translation_runs"] == []
    assert published_path.read_text(encoding="utf-8") == "run-good\n"


def test_recovery_retry_uses_collector_selected_run_and_leaves_third_publishable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        publisher.pipeline,
        "load_publication_reference_corpus",
        lambda _repo: [],
    )
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    repo_root = tmp_path / "repo"
    target = repo_root / "app/web/published.txt"
    target.parent.mkdir(parents=True)
    target.write_text("base\n", encoding="utf-8")
    (repo_root / "pyproject.toml").write_text(
        '[project]\nversion = "0.3.58"\n', encoding="utf-8"
    )
    (repo_root / "package.json").write_text(
        '{"version":"0.3.58"}\n', encoding="utf-8"
    )
    subprocess.run(["git", "init", "-q"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.email", "publisher-test@example.invalid"], cwd=repo_root, check=True)
    subprocess.run(["git", "config", "user.name", "Publisher Test"], cwd=repo_root, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(repo_root)], cwd=repo_root, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_root, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repo_root, check=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    run_ids = ("run-published", "run-failing", "run-healthy")
    completed: dict[str, tuple[dict[str, object], dict[str, object], dict[str, object]]] = {}
    for index, run_id in enumerate(run_ids, start=1):
        run_dir = tmp_path / "runs" / run_id
        run_dir.mkdir(parents=True)
        _write_json(run_dir / "brief.json", {"run_id": run_id, "mode": "create"})
        state = {"run_id": run_id, "run_dir": str(run_dir), "status": "complete"}
        candidate = {
            "run_id": run_id,
            "mode": "create",
            "articles": [
                {
                    "id": f"AUTO-{index:03d}",
                    "serial": f"astrology-{index:04d}",
                    "urlSlug": f"queue-{index}",
                    "bodySections": [],
                }
            ],
        }
        review = {"run_id": run_id, "articles": []}
        _write_json(run_dir / "candidate.json", candidate)
        _write_json(run_dir / "review.json", review)
        completed[run_id] = (state, candidate, review)
        _write_json(queue_root / "runs" / f"{index:02d}-{run_id}.json", state)

    _write_json(
        publisher._ledger_path(state_root),
        {
            **publisher._load_ledger(state_root),
            "published_runs": [
                {
                    "run_id": "run-published",
                    "article_ids": ["AUTO-001"],
                    "version": "0.3.58",
                    "commit_sha": base_sha,
                    "published_at": "2026-07-24T00:00:00+08:00",
                }
            ],
        },
    )

    def load_completed(path: Path) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
        run_id = path.stem.split("-", 1)[1]
        return completed[run_id]

    monkeypatch.setattr(publisher, "_load_completed_run", load_completed)
    monkeypatch.setattr(publisher, "_review_is_clean_approve", lambda _review: True)
    monkeypatch.setattr(publisher.pipeline, "quality_findings", lambda _articles: [])
    monkeypatch.setattr(publisher, "_assert_clean_origin_head", lambda _repo, _git: base_sha)
    monkeypatch.setattr(publisher, "_seed_pending_translations", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(publisher.pipeline, "build_approval", lambda *_args, **_kwargs: {"status": "approved"})

    def fail_selected(repo: Path, run_id: str, *_args: object, **_kwargs: object) -> list[Path]:
        assert run_id == "run-failing"
        changed = repo / "app/web/published.txt"
        changed.write_text("run-failing\n", encoding="utf-8")
        raise RuntimeError("selected candidate failed")

    monkeypatch.setattr(publisher.pipeline, "apply_approved_candidates", fail_selected)

    result = publisher.publish_ready_runs(
        repo_root,
        queue_root,
        state_root,
        max_runs=1,
        push=False,
        run_tests=False,
        release_gate=False,
    )

    assert result["status"] == "failed_recovered"
    assert not publisher._retry_path(state_root, "create", "run-published").exists()
    retry = publisher._read_json(publisher._retry_path(state_root, "create", "run-failing"))
    assert retry["run_id"] == "run-failing"
    assert target.read_text(encoding="utf-8") == "base\n"
    failure = json.loads(Path(str(result["evidence"])).read_text(encoding="utf-8"))
    assert failure["run_ids"] == ["run-failing"]

    ready = publisher.collect_ready_runs(queue_root, state_root, limit=1)
    assert [state["run_id"] for state, _candidate, _review in ready] == ["run-healthy"]


@pytest.mark.parametrize(
    "fault",
    ["archive-copy", "update-ref", "restore", "unlink", "tag-delete", "final-evidence-write"],
)
def test_recovery_fault_always_has_pre_cleanup_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    repo_root, _queue_root, state_root, base_sha = _init_recovery_repo(tmp_path)
    owned = repo_root / "app/web/owned.txt"
    owned.write_bytes(b"publisher\n")
    subprocess.run(["git", "add", "."], cwd=repo_root, check=True)
    subprocess.run(["git", "commit", "-qm", "candidate"], cwd=repo_root, check=True)
    subprocess.run(["git", "tag", "-a", "v0.3.59", "-m", "candidate"], cwd=repo_root, check=True)
    untracked = repo_root / "app/web/untracked.txt"
    untracked.write_bytes(b"untracked\n")

    original_git = publisher.run_git
    original_write_json = publisher._write_json
    original_unlink = Path.unlink

    def fault_git(repo: Path, args: list[str], input_text: str | None = None) -> str:
        operation = (
            "tag-delete"
            if args[:2] == ["update-ref", "-d"]
            else "update-ref"
            if args and args[0] == "update-ref"
            else "restore"
            if args and args[0] == "restore"
            else "tag-delete"
            if args[:2] == ["tag", "-d"]
            else ""
        )
        if operation == fault:
            raise subprocess.CalledProcessError(70, ["git", *args])
        return original_git(repo, args, input_text)

    if fault == "archive-copy":
        monkeypatch.setattr(publisher.shutil, "copy2", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("archive fault")))
    if fault == "unlink":
        monkeypatch.setattr(
            Path,
            "unlink",
            lambda self, *args, **kwargs: (_ for _ in ()).throw(OSError("unlink fault"))
            if self == untracked
            else original_unlink(self, *args, **kwargs),
        )
    if fault == "final-evidence-write":
        monkeypatch.setattr(
            publisher,
            "_write_json",
            lambda path, payload: (_ for _ in ()).throw(OSError("evidence fault"))
            if path.name == "failure.json"
            else original_write_json(path, payload),
        )

    with pytest.raises(Exception):
        publisher._recover_failed_publish(
            repo_root,
            state_root,
            base_sha=base_sha,
            phase="create",
            run_ids=["run-bad"],
            error=RuntimeError("publish failed"),
            git=fault_git,
        )

    attempts = list((state_root / "evidence").glob("failed-create-*/failure-attempt.json"))
    assert len(attempts) == 1
    attempt = json.loads(attempts[0].read_text(encoding="utf-8"))
    assert attempt["base_sha"] == base_sha
    assert attempt["run_ids"] == ["run-bad"]
    assert attempt["status_before_recovery"]
    recovery = json.loads(attempts[0].with_name("recovery-result.json").read_text(encoding="utf-8"))
    assert recovery["steps"][-1]["step"] == fault
    assert recovery["steps"][-1]["status"] == "failed"


def test_sync_web_test_release_fixture_updates_cache_token_and_paths(tmp_path: Path) -> None:
    test_dir = tmp_path / "tests"
    test_dir.mkdir()
    (test_dir / "test_web.py").write_text(
        'ARTICLE_CACHE_TOKEN = "old-token"\n\n'
        "DAILY_PUBLIC_ARTICLE_PATHS = [\n"
        '    "/articles/astrology/astrology-0115",\n'
        "]\n\n"
        "PUBLIC_ARTICLE_PATHS = [\n"
        "    *DAILY_PUBLIC_ARTICLE_PATHS,\n"
        "]\n",
        encoding="utf-8",
    )
    article = make_publishable_article("AUTO-NEW")
    article["serial"] = "astrology-0139"
    article["urlSlug"] = "astrology-0139"

    publisher._sync_web_test_release_fixture(tmp_path, cache_token="new-token", articles=[article])
    text = (test_dir / "test_web.py").read_text(encoding="utf-8")

    assert 'ARTICLE_CACHE_TOKEN = "new-token"' in text
    assert '    "/articles/astrology/astrology-0139",\n' in text


def test_sync_web_test_release_fixture_does_not_require_public_paths_to_be_adjacent(
    tmp_path: Path,
) -> None:
    test_dir = tmp_path / "tests"
    test_dir.mkdir()
    middle_block = (
        "EMERGENCY_PUBLIC_ARTICLE_PATHS = [\n"
        '    "/articles/astrology/astrology-emergency",\n'
        "]\n\n"
        'PUBLIC_ARTICLE_DATE = "2026-07-29"\n\n'
    )
    public_block = (
        "PUBLIC_ARTICLE_PATHS = [\n"
        "    *DAILY_PUBLIC_ARTICLE_PATHS,\n"
        "]\n"
    )
    (test_dir / "test_web.py").write_text(
        'ARTICLE_CACHE_TOKEN = "old-token"\n\n'
        "DAILY_PUBLIC_ARTICLE_PATHS = [\n"
        '    "/articles/astrology/astrology-0115",\n'
        "]\n\n"
        f"{middle_block}"
        f"{public_block}",
        encoding="utf-8",
    )
    article = make_publishable_article("AUTO-NEW")
    article["serial"] = "astrology-0139"
    article["urlSlug"] = "astrology-0139"

    publisher._sync_web_test_release_fixture(
        tmp_path,
        cache_token="new-token",
        articles=[article],
    )
    text = (test_dir / "test_web.py").read_text(encoding="utf-8")

    assert 'ARTICLE_CACHE_TOKEN = "new-token"' in text
    assert text.count('    "/articles/astrology/astrology-0139",\n') == 1
    assert middle_block in text
    assert public_block in text
    assert text.index('    "/articles/astrology/astrology-0139",\n') < text.index(
        "EMERGENCY_PUBLIC_ARTICLE_PATHS"
    )


def test_sync_web_test_release_fixture_preserves_runtime_hub_assertions(
    tmp_path: Path,
) -> None:
    test_dir = tmp_path / "tests"
    static_dir = tmp_path / "app/web/static"
    test_dir.mkdir()
    static_dir.mkdir(parents=True)
    runtime_assertions = (
        "def test_articles_hub_uses_balanced_display_order() -> None:\n"
        '    baseline_paths = [record["path"] for record in data["baseline"]["records"]]\n'
        '    rewritten_paths = [record["path"] for record in data["rewritten"]["records"]]\n'
        "    assert len(baseline_paths) == len(rewritten_paths) == data[\"limit\"]\n"
    )
    (test_dir / "test_web.py").write_text(
        'ARTICLE_CACHE_TOKEN = "old-token"\n\n'
        "DAILY_PUBLIC_ARTICLE_PATHS = [\n"
        '    "/articles/astrology/astrology-0115",\n'
        "]\n\n"
        f"{runtime_assertions}",
        encoding="utf-8",
    )
    (static_dir / "article-registry.js").write_text(
        "export const listArticleRecords = () => [\n"
        '  { serial: "astrology-0115", articleCategory: "astrology" },\n'
        "];\n"
        "export const getArticlePath = (article) => "
        "`/articles/${article.articleCategory}/${article.serial}`;\n",
        encoding="utf-8",
    )
    (static_dir / "articles.js").write_text(
        "export const pickLatestArticles = (articles) => articles;\n",
        encoding="utf-8",
    )
    article = make_publishable_article("AUTO-NEW")
    article["serial"] = "astrology-0139"
    article["urlSlug"] = "astrology-0139"

    publisher._sync_web_test_release_fixture(
        tmp_path,
        cache_token="new-token",
        articles=[article],
    )
    text = (test_dir / "test_web.py").read_text(encoding="utf-8")

    assert 'ARTICLE_CACHE_TOKEN = "new-token"' in text
    assert '    "/articles/astrology/astrology-0139",\n' in text
    assert runtime_assertions in text


def test_sync_web_test_cache_token_updates_runtime_templates_from_same_token(tmp_path: Path) -> None:
    test_dir = tmp_path / "tests"
    web_dir = tmp_path / "app/web"
    test_dir.mkdir(parents=True)
    web_dir.mkdir(parents=True)
    static = web_dir / "static"
    static.mkdir()
    (static / "article.js").write_text(
        'import { render } from "./article-meta.js?v=old-token";\n', encoding="utf-8",
    )
    (static / "article-meta.js").write_text(
        'import { records } from "./article-registry.js?v=old-token";\n'
        'import { locales } from "./article-locales.js?v=agy-i18n-0-3-80";\n',
        encoding="utf-8",
    )
    (test_dir / "test_web.py").write_text('ARTICLE_CACHE_TOKEN = "old-token"\n', encoding="utf-8")
    (web_dir / "article.html").write_text(
        '<script type="module" src="static/article-entry.js"></script>\n',
        encoding="utf-8",
    )
    shell_before = (web_dir / "article.html").read_bytes()
    entry = static / "article-entry.js"
    entry.write_text('import "./article.js?v=old-token";\n', encoding="utf-8")
    (web_dir / "articles.html").write_text(
        '<meta property="article:modified_time" content="2026-07-23" />\n'
        '"dateModified": "2026-07-23",\n'
        '<time datetime="2026-07-23" data-articles-updated>2026-07-23</time>\n'
        '<script type="module" src="/static/articles.js?v=old-token"></script>\n',
        encoding="utf-8",
    )

    publisher._sync_web_test_cache_token(tmp_path, cache_token="agy-i18n-0-3-59")

    assert 'ARTICLE_CACHE_TOKEN = "agy-i18n-0-3-59"' in (test_dir / "test_web.py").read_text(encoding="utf-8")
    assert './article.js?v=agy-i18n-0-3-59' in entry.read_text(encoding="utf-8")
    hub = (web_dir / "articles.html").read_text(encoding="utf-8")
    assert "static/articles.js?v=agy-i18n-0-3-59" in hub
    assert '<meta property="article:modified_time" content="2026-07-23" />' in hub
    assert '"dateModified": "2026-07-23"' in hub
    assert '<time datetime="2026-07-23" data-articles-updated>2026-07-23</time>' in hub

    # 同一瀏覽器經過下一次發布，語言目錄也必須取得新的快取識別。
    for token in ("agy-i18n-0-3-59", "agy-i18n-0-3-60"):
        publisher._sync_web_test_cache_token(tmp_path, cache_token=token)
        assert (web_dir / "article.html").read_bytes() == shell_before
        assert f'./article.js?v={token}' in entry.read_text(encoding="utf-8")
        assert f"article-meta.js?v={token}" in (static / "article.js").read_text()
        meta = (static / "article-meta.js").read_text()
        assert f"article-registry.js?v={token}" in meta
        assert f"article-locales.js?v={token}" in meta


def test_cache_token_refuses_missing_fixed_article_entry_before_writing(tmp_path: Path) -> None:
    web = tmp_path / "app/web"
    static = web / "static"
    static.mkdir(parents=True)
    (web / "article.html").write_text('<script type="module" src="static/article-entry.js"></script>')
    module = static / "article.js"
    prior = b'import "./article-meta.js?v=old-token";\n'
    module.write_bytes(prior)
    with pytest.raises(ValueError, match="stable article entry is missing"):
        publisher.pipeline._bump_article_cache_queries(tmp_path, "new-token")
    assert module.read_bytes() == prior


def test_run_release_tests_runs_fast_preflight_before_full_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    formal_environment = {
        "PANTHEON_FORMAL_RUNTIME": "1",
        "PANTHEON_RUNTIME_MANIFEST": "/formal/manifest.json",
        "PANTHEON_RUNTIME_MANIFEST_DIGEST": "a" * 64,
        "PANTHEON_RUNTIME_ACTIVATION_TOKEN": "/formal/activation.token",
        "AGY_GEMINI_MODEL_ROUTE_CONFIG": "/formal/model-routes.json",
        "AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST": "b" * 64,
        "AGY_WRITER_MODEL": "formal-writer",
        "AGY_REVIEWER_MODEL": "formal-reviewer",
        "UNRELATED_SETTING": "kept",
    }
    for key, value in formal_environment.items():
        monkeypatch.setenv(key, value)
    calls: list[tuple[list[str], dict[str, str]]] = []

    def record_release_test_env(
        _repo: Path,
        args: list[str],
        **kwargs: object,
    ) -> None:
        env = kwargs.get("env")
        assert isinstance(env, dict)
        calls.append((args, env))

    monkeypatch.setattr(publisher, "_run_checked", record_release_test_env)

    publisher._run_release_tests(tmp_path)

    assert [args for args, _env in calls] == [
        publisher.PREFLIGHT_TEST_COMMAND,
        publisher.TEST_COMMAND,
    ]
    assert publisher.TEST_COMMAND.count("tests/test_create_redraft_publication.py") == 1
    assert "tests/test_create_redraft_publication.py" not in publisher.PREFLIGHT_TEST_COMMAND
    assert calls[0][1] == calls[1][1]
    for key in formal_environment:
        assert os.environ.get(key) == formal_environment[key]
    child_env = calls[0][1]
    assert child_env["UNRELATED_SETTING"] == "kept"
    for key in (
        "PANTHEON_FORMAL_RUNTIME",
        "PANTHEON_RUNTIME_MANIFEST",
        "PANTHEON_RUNTIME_MANIFEST_DIGEST",
        "PANTHEON_RUNTIME_ACTIVATION_TOKEN",
        "AGY_GEMINI_MODEL_ROUTE_CONFIG",
        "AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST",
        "AGY_WRITER_MODEL",
        "AGY_REVIEWER_MODEL",
    ):
        assert key not in child_env


def test_run_git_passes_runtime_work_lease_to_git_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", str(state_root))
    observed: dict[str, object] = {}

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        observed["args"] = args
        observed.update(kwargs)
        return subprocess.CompletedProcess(args, 0, "ok\n", "")

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    with publisher.formal_runtime.runtime_work_lease(state_root):
        assert publisher.run_git(tmp_path, ["status", "--porcelain"], None) == "ok"

    pass_fds = observed.get("pass_fds")
    assert isinstance(pass_fds, tuple) and len(pass_fds) == 1
    child_env = observed.get("env")
    assert isinstance(child_env, dict)
    assert child_env["PANTHEON_RUNTIME_WORK_LEASE_FD"] == str(pass_fds[0])
    assert child_env["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"] == str(state_root)


def test_run_checked_reintroduces_only_lease_transport_for_nested_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", str(state_root))
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    observed: dict[str, object] = {}

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        observed.update(kwargs)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    scrubbed = {"UNRELATED_SETTING": "kept"}
    with publisher.formal_runtime.runtime_work_lease(state_root):
        publisher._run_checked(tmp_path, ["true"], env=scrubbed)

    pass_fds = observed.get("pass_fds")
    assert isinstance(pass_fds, tuple) and len(pass_fds) == 1
    child_env = observed.get("env")
    assert isinstance(child_env, dict)
    assert child_env["UNRELATED_SETTING"] == "kept"
    assert child_env["PANTHEON_RUNTIME_WORK_LEASE_FD"] == str(pass_fds[0])
    assert child_env["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"] == str(state_root)
    assert "PANTHEON_FORMAL_RUNTIME" not in child_env


def test_run_git_child_keeps_runtime_lease_after_parent_abrupt_exit(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_root = tmp_path / "state"
    state_root.mkdir()
    ready = tmp_path / "git-child-ready"
    done = tmp_path / "git-child-done"
    parent_script = tmp_path / "parent.py"
    parent_script.write_text(
        '''import os, subprocess, sys, time
from pathlib import Path

repo, state, ready, done = map(Path, sys.argv[1:])
sys.path.insert(0, str(repo))
from scripts import agy_content_publisher as publisher

real_popen = subprocess.Popen

def fake_run(args, **kwargs):
    child_code = (
        "from pathlib import Path; import sys, time; "
        "ready=Path(sys.argv[1]); done=Path(sys.argv[2]); "
        "ready.write_text('ready'); time.sleep(1.0); done.write_text('done')"
    )
    real_popen(
        [sys.executable, "-c", child_code, str(ready), str(done)],
        cwd=kwargs.get("cwd"),
        env=kwargs.get("env"),
        pass_fds=kwargs.get("pass_fds", ()),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 5
    while not ready.exists() and time.time() < deadline:
        time.sleep(0.01)
    os._exit(77)

publisher.subprocess.run = fake_run
os.environ["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"] = str(state)
with publisher.formal_runtime.runtime_work_lease(state):
    publisher.run_git(repo, ["status", "--porcelain"], None)
''',
        encoding="utf-8",
    )
    parent = subprocess.Popen(
        [sys.executable, "-B", str(parent_script), str(repo_root), str(state_root), str(ready), str(done)],
        cwd=repo_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert parent.wait(timeout=5) == 77
    assert ready.exists()

    lock_path = state_root / "runtime-work.lock"
    with lock_path.open("r+") as probe:
        with pytest.raises(BlockingIOError):
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deadline = time.time() + 5
        while not done.exists() and time.time() < deadline:
            time.sleep(0.02)
        assert done.exists()
        deadline = time.time() + 5
        while True:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise
                time.sleep(0.02)
        fcntl.flock(probe, fcntl.LOCK_UN)


def test_preflight_test_command_selectors_resolve_to_top_level_tests() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    functions_by_path: dict[str, set[str]] = {}
    selectors = [argument for argument in publisher.PREFLIGHT_TEST_COMMAND if "::" in argument]

    assert selectors
    for selector in selectors:
        path_text, function_name = selector.split("::", maxsplit=1)
        if path_text not in functions_by_path:
            tree = ast.parse((repo_root / path_text).read_text(encoding="utf-8"))
            functions_by_path[path_text] = {
                node.name
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
        assert function_name in functions_by_path[path_text], selector


def test_run_release_tests_skips_full_gate_when_preflight_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def fail_preflight(_repo: Path, args: list[str], **kwargs: object) -> None:
        assert "env" in kwargs
        calls.append(args)
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(publisher, "_run_checked", fail_preflight)

    with pytest.raises(subprocess.CalledProcessError) as failure:
        publisher._run_release_tests(tmp_path)

    assert failure.value.returncode == 1
    assert calls == [publisher.PREFLIGHT_TEST_COMMAND]


def test_run_release_tests_keeps_transient_preflight_failure_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def fail_infrastructure(_repo: Path, args: list[str], **kwargs: object) -> None:
        assert "env" in kwargs
        calls.append(args)
        raise subprocess.CalledProcessError(3, args)

    monkeypatch.setattr(publisher, "_run_checked", fail_infrastructure)

    with pytest.raises(subprocess.CalledProcessError) as failure:
        publisher._run_release_tests(tmp_path)

    assert failure.value.returncode == 3
    assert calls == [publisher.PREFLIGHT_TEST_COMMAND]


def test_isolated_transaction_never_mutates_actor_concurrent_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    actor = tmp_path / "actor"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    subprocess.run(["git", "config", "user.email", "publisher-test@example.invalid"], cwd=seed, check=True)
    subprocess.run(["git", "config", "user.name", "Publisher Test"], cwd=seed, check=True)
    target = seed / "app/web/owned.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"base\n")
    _write_runtime_manifest_fixture(seed)
    (seed / ".gitignore").write_text(".venv\nnode_modules/\n.work/\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=seed, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=seed, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=seed, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=seed, check=True)
    subprocess.run(["git", "clone", "-q", "-b", "main", str(remote), str(actor)], check=True)

    state_root = actor / ".work/content-publisher"
    state_root.mkdir(parents=True)
    actor_venv_python = actor / ".venv/bin/python"
    actor_venv_python.parent.mkdir(parents=True)
    actor_venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
    (actor / "node_modules").mkdir()
    actor_target = actor / "app/web/owned.txt"
    observed_runtime_roots: list[Path] = []

    def fake_validate_runtime_tick(
        _label: str,
        *,
        actor_root: Path,
        **_kwargs: object,
    ) -> dict[str, object]:
        observed_runtime_roots.append(actor_root)
        return {"status": "valid"}

    monkeypatch.setattr(
        publisher.formal_runtime,
        "validate_runtime_tick",
        fake_validate_runtime_tick,
    )
    orphan_parent = state_root / "transaction-orphan"
    orphan_root = orphan_parent / "repo"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(orphan_root), "origin/main"],
        cwd=actor,
        check=True,
        capture_output=True,
        text=True,
    )
    incomplete_parent = state_root / "transaction-incomplete"
    incomplete_parent.mkdir()
    (incomplete_parent / "partial").write_bytes(b"incomplete\n")

    with publisher._isolated_transaction_worktree(actor, state_root) as transaction_root:
        assert not orphan_parent.exists()
        assert not incomplete_parent.exists()
        assert transaction_root != actor
        assert (transaction_root / "app/web/owned.txt").read_bytes() == b"base\n"
        assert (transaction_root / ".venv").resolve() == (actor / ".venv").resolve()
        assert (transaction_root / "node_modules").is_dir()
        assert publisher._repo_clean(transaction_root)
        publisher._validate_formal_runtime(transaction_root, tmp_path / "queue", state_root)
        assert observed_runtime_roots == [actor]
        actor_target.write_bytes(b"concurrent-user\n")
        (transaction_root / "app/web/owned.txt").write_bytes(b"publisher\n")

    assert actor_target.read_bytes() == b"concurrent-user\n"
    assert subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=actor,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip() == "M app/web/owned.txt"
    assert not list(state_root.glob("transaction-*"))


def test_transaction_lifecycle_lock_blocks_concurrent_scavenger(tmp_path: Path) -> None:
    actor = tmp_path / "actor"
    subprocess.run(["git", "init", "-q", str(actor)], check=True)
    lock_path = actor / ".git/agy-content-publisher.lifecycle.lock"

    with lock_path.open("a+") as held_lock:
        fcntl.flock(held_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(publisher.PublishBlocked, match="transaction is busy"):
            with publisher._transaction_lifecycle_lock(actor):
                pytest.fail("busy lifecycle lock must not be entered")


def test_trim_log_file_keeps_only_bounded_tail(tmp_path: Path) -> None:
    log_path = tmp_path / "publisher.log"
    payload = b"old-prefix\n" + b"x" * 96 + b"\nkept-tail\n"
    log_path.write_bytes(payload)

    assert publisher._trim_log_file(log_path, max_bytes=64, retain_bytes=24) is True
    assert log_path.read_bytes() == payload[-24:]
    assert publisher._trim_log_file(log_path, max_bytes=64, retain_bytes=24) is False


def test_isolated_transaction_blocks_stale_actor_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        publisher,
        "TRANSACTION_RUNTIME_PATHS",
        ("scripts/agy_content_publisher.py",),
    )
    actor = tmp_path / "actor"
    transaction = tmp_path / "transaction"
    for root, body in ((actor, b"old\n"), (transaction, b"new\n")):
        path = root / "scripts/agy_content_publisher.py"
        path.parent.mkdir(parents=True)
        path.write_bytes(body)

    with pytest.raises(publisher.PublishBlocked, match="runtime digest differs"):
        publisher._assert_transaction_runtime_matches(actor, transaction)


def test_main_runs_dry_run_in_latest_origin_transaction_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = tmp_path / "actor"
    transaction = tmp_path / "transaction"
    queue_root = tmp_path / "queue"
    state_root = tmp_path / "state"
    actor.mkdir()
    transaction.mkdir()
    observed_roots: list[Path] = []

    def fake_publish(repo_root: Path, *_args: object, **_kwargs: object) -> dict[str, object]:
        observed_roots.append(repo_root)
        return {"schema_version": publisher.SCHEMA_VERSION, "status": "idle", "published": 0}

    monkeypatch.setattr(
        publisher,
        "_isolated_transaction_worktree",
        lambda _actor, _state: nullcontext(transaction),
    )
    monkeypatch.setattr(
        publisher,
        "parse_args",
        lambda: publisher.argparse.Namespace(
            repo_root=actor,
            queue_root=queue_root,
            state_root=state_root,
            max_runs=1,
            dry_run=True,
            rewrite_release=False,
            include_rewrites=False,
            legacy_report=False,
            push=False,
            skip_tests=True,
            skip_release_gate=True,
        ),
    )
    monkeypatch.setattr(publisher, "publish_ready_runs", fake_publish)

    assert publisher.main() == 0
    assert observed_roots == [transaction]


def test_main_runs_real_publish_in_isolated_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    actor = tmp_path / "actor"
    queue_root = tmp_path / "queue"
    state_root = actor / ".work/content-publisher"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    subprocess.run(["git", "config", "user.email", "publisher-test@example.invalid"], cwd=seed, check=True)
    subprocess.run(["git", "config", "user.name", "Publisher Test"], cwd=seed, check=True)
    target = seed / "app/web/owned.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"base\n")
    _write_runtime_manifest_fixture(seed)
    subprocess.run(["git", "add", "."], cwd=seed, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=seed, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=seed, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=seed, check=True)
    subprocess.run(["git", "clone", "-q", "-b", "main", str(remote), str(actor)], check=True)

    transaction_roots: list[Path] = []

    def fake_publish(repo_root: Path, *_args: object, **_kwargs: object) -> dict[str, object]:
        transaction_roots.append(repo_root)
        (actor / "app/web/owned.txt").write_bytes(b"concurrent-user\n")
        (repo_root / "app/web/owned.txt").write_bytes(b"publisher\n")
        return {"schema_version": publisher.SCHEMA_VERSION, "status": "idle", "published": 0}

    monkeypatch.setattr(
        publisher,
        "parse_args",
        lambda: publisher.argparse.Namespace(
            repo_root=actor,
            queue_root=queue_root,
            state_root=state_root,
            max_runs=1,
            dry_run=False,
            rewrite_release=False,
            include_rewrites=False,
            legacy_report=False,
            push=False,
            skip_tests=True,
            skip_release_gate=True,
        ),
    )
    monkeypatch.setattr(publisher, "publish_ready_runs", fake_publish)

    assert publisher.main() == 0
    assert len(transaction_roots) == 1
    assert transaction_roots[0] != actor
    assert not transaction_roots[0].exists()
    assert (actor / "app/web/owned.txt").read_bytes() == b"concurrent-user\n"


@pytest.mark.parametrize("drift", ["legacy", "policy"])
def test_translation_publication_rejects_obsolete_source_authority(tmp_path, monkeypatch, drift):
    import copy
    fixture, _receipt = _sealed_publisher_fixture(tmp_path, monkeypatch, current_contract=drift != "legacy")
    repo_root, queue_root, state_root = _sealed_publisher_roots(fixture)
    if drift == "policy":
        brief = json.loads((fixture["run_dir"] / "brief.json").read_text())
        current = copy.deepcopy(brief["articles"][0]["source"])
        current["publication_policy"]["article_policy"]["evidence"]["disclosure"] += "新限制。"
        monkeypatch.setattr(publisher.multilingual, "load_source_article", lambda *_args: current)
    assert publisher.collect_ready_translation_runs(repo_root, queue_root, state_root) == []
    ledger = json.loads((state_root / "ledger.json").read_text())
    assert ledger["translation_deferred_runs"][0]["run_id"] == fixture["kwargs"]["expected_run_id"]


def test_handoff_mixed_sources_continue_and_pending_is_observable(tmp_path, monkeypatch):
    from tests.test_agy_multilingual_pipeline import source_article_with_policy
    multi = publisher.multilingual
    queue, state = tmp_path/'queue', tmp_path/'state'
    ledger = publisher._load_ledger(state)
    ids = ['UNKNOWN', 'OLD-KNOWN', 'CURRENT']
    ledger['published_runs'] = [{'run_id': 'published-'+article, 'article_ids':[article], 'translation_seed_status':'pending'} for article in ids]
    publisher._write_json(publisher._ledger_path(state), ledger)
    original = multi.enqueue_article_translations
    def enqueue(repo, queue, **kwargs):
        source = source_article_with_policy(); source['article_id'] = kwargs['article_id']
        source['publication_policy']['article_policy']['policyVersion'] = {'UNKNOWN':'unknown', 'OLD-KNOWN':'pantheon-article-publication-v2.0.0', 'CURRENT':'pantheon-article-publication-v2.1.0'}[kwargs['article_id']]
        def loader(*args): return multi.validate_source_contract(source)
        return original(repo, queue, **kwargs, source_loader=loader)
    monkeypatch.setattr(multi, 'enqueue_article_translations', enqueue)
    assert len(publisher._seed_pending_translations(tmp_path, queue, state)) == 6
    updated = publisher._load_ledger(state)['published_runs']
    assert [item['translation_seed_status'] for item in updated] == ['pending', 'seeded', 'seeded']
    assert updated[0]['translation_seed_errors'][0]['article_id'] == 'UNKNOWN'
    assert publisher._translation_seed_evidence(state)['translation_seed_status'] == 'pending'
    before = {path:path.read_bytes() for path in queue.rglob('*') if path.is_file()}
    assert publisher._seed_pending_translations(tmp_path, queue, state) == []
    assert before == {path:path.read_bytes() for path in queue.rglob('*') if path.is_file()}


@pytest.mark.parametrize('phase', ['create', 'rewrite'])
@pytest.mark.parametrize('fault', ['ledger', 'seed', 'seed-progress', 'evidence', 'ack-lost-seed'])
def test_handoff_postpush_fault_never_rolls_back_or_republishes(tmp_path, monkeypatch, phase, fault):
    repo, queue, state = tmp_path/'repo', tmp_path/'queue', tmp_path/'state'
    namespace = _release_stage_plan(repo, '0.3.99')
    candidate, base = 'c'*40, 'b'*40
    calls = []; remote = {}; local = {'head':base}
    def git(_repo, args, _input=None):
        calls.append(args)
        if args[0] == 'commit': local['head'] = candidate
        if args[0] == 'tag': local['tag'] = candidate
        if args[0] == 'push':
            remote.update(head=candidate, tag=candidate)
            if fault == 'ack-lost-seed': raise OSError('synthetic lost push acknowledgement')
        if args[:2] == ['rev-parse','HEAD']: return local['head']
        if args[:2] == ['rev-parse','origin/main']: return remote.get('head',base)
        if args[0] == 'rev-parse' and args[1].startswith('refs/agy-publisher-reconcile/'): return remote['tag']
        if args[0] == 'ls-remote' and remote: return candidate+'\trefs/tags/v0.3.99^{}'
        return ''
    monkeypatch.setattr(publisher, '_repo_lock_path', lambda *_: tmp_path/'repo.lock')
    monkeypatch.setattr(publisher, '_assert_clean_origin_head', lambda *_: local['head'])
    monkeypatch.setattr(publisher, '_run_checked', lambda *_: None)
    def forbidden(*args, **kwargs): pytest.fail('已確認 push 不可 rollback 或登記中文 retry')
    monkeypatch.setattr(publisher, '_recover_failed_publish', forbidden)
    monkeypatch.setattr(publisher, '_record_retry_failure', forbidden)
    original_write = publisher._write_json
    writes = 0
    def write(path, value):
        nonlocal writes
        if path == publisher._ledger_path(state):
            writes += 1
            if (fault == 'ledger' and writes == 1) or (fault == 'seed-progress' and writes == 2): raise OSError('synthetic ledger I/O')
        if fault == 'evidence' and path.name in ('publish-evidence.json','rewrite-evidence.json'): raise OSError('synthetic evidence I/O')
        original_write(path,value)
    monkeypatch.setattr(publisher, '_write_json', write)
    def enqueue(*args, **kwargs):
        if fault in ('seed','ack-lost-seed'): raise RuntimeError('synthetic handoff failure')
        return [{'run_id':'translation-'+locale} for locale in ('en','ja','ko')]
    monkeypatch.setattr(publisher.multilingual,'enqueue_article_translations',enqueue)
    @publisher._recoverable_publish(phase, 'published')
    def publish(repo_root, queue_root, state_root, *, git, _transaction_base_sha=None, _mutation_journal=None):
        _mutation_journal.begin(); _mutation_journal.select_runs(['source-01'])
        commit = publisher._stage_commit_tag_push(repo_root,'0.3.99',git,namespace_plan=namespace,push=True,release_gate=False,outcome_evidence_dir=state/'evidence',state_root=state_root,phase=phase,run_ids=['source-01'],mutation_journal=_mutation_journal)
        ledger = publisher._load_ledger(state_root)
        key = 'published_runs' if phase=='create' else 'rewrite_released_runs'
        ledger[key].append({'run_id':'source-01','article_ids':['TEST-001'],'translation_seed_status':'pending','commit_sha':commit,'version':'0.3.99'})
        publisher._write_json(publisher._ledger_path(state_root),ledger)
        publisher._seed_pending_translations(repo_root,queue_root,state_root)
        publisher._write_json(state/'evidence'/('publish-evidence.json' if phase=='create' else 'rewrite-evidence.json'),{'status':'PUBLISHED'})
        return {'status':'PUBLISHED'}
    with pytest.raises(publisher.PushOutcomeUnknown): publish(repo,queue,state,git=git)
    assert local == {'head':candidate,'tag':candidate} and remote == {'head':candidate,'tag':candidate}
    control = json.loads(publisher._unresolved_push_path(state).read_text())
    assert control['candidate_sha'] == candidate
    with pytest.raises(publisher.PublishBlocked,match='unresolved push'): publish(repo,queue,state,git=git)
    assert sum(args[0]=='push' for args in calls) == 1
    assert sum(args[0]=='commit' for args in calls) == 1
    assert not (state/'retry').exists()


def test_native_stage_selector_replaces_one_record_and_repeated_apply_is_noop(tmp_path, monkeypatch):
    fixture, receipt = _sealed_replacement_publisher_fixture(tmp_path, monkeypatch, native=True)
    repo, queue, state_root = _sealed_publisher_roots(fixture)
    ledger_before = fixture['publisher_ledger_path'].read_bytes()
    manifest_before = fixture['manifest_path'].read_bytes()
    ready = publisher.collect_ready_translation_runs(repo, queue, state_root)
    assert len(ready) == 1
    state, brief, candidate, review = ready[0]
    assert state['_approved_revision_stage']['receipt_sha256']
    approval = publisher.pipeline.build_approval(candidate['run_id'], candidate['articles'], review,
        {candidate['articles'][0]['article_id']: 'APPROVE'}, 'offline-test')
    def apply():
        return publisher.multilingual.apply_approved_translations(repo, candidate['run_id'], brief, candidate,
            review, approval, source_loader=publisher.multilingual.load_source_article,
            public_replacement=state['_approved_revision_stage']['public_replacement'])
    assert apply() == [fixture['module_path']]
    after = _tree_bytes(repo)
    with monkeypatch.context() as guard:
        guard.setattr(publisher.multilingual, '_atomic_write_bytes', lambda *_: pytest.fail('重複 apply 不應寫檔'))
        assert apply() == [fixture['module_path']]
    assert _tree_bytes(repo) == after
    records = publisher.multilingual._locale_inventory(repo)
    assert len(records) == 2 and fixture['sibling'] in records
    assert next(item for item in records if item['locale'] == 'en')['runId'] == candidate['run_id']
    assert fixture['manifest_path'].read_bytes() == manifest_before
    assert fixture['publisher_ledger_path'].read_bytes() == ledger_before
    assert json.loads((fixture['run_dir']/'review.json').read_text()) == review


@pytest.mark.parametrize('damage', ['missing_stage', 'payload', 'queue', 'ledger', 'deferral',
    'candidate', 'review', 'source', 'request', 'lineage', 'published', 'module', 'manifest'])
def test_native_stage_selector_fails_closed_without_writes(tmp_path, monkeypatch, damage):
    fixture, receipt = _sealed_replacement_publisher_fixture(tmp_path, monkeypatch, native=True)
    repo, queue, state_root = _sealed_publisher_roots(fixture)
    if damage == 'missing_stage': Path(receipt['current_seal_path']).unlink()
    elif damage == 'source':
        monkeypatch.setattr(publisher.multilingual, 'load_source_article', lambda *_: {'wrong': True})
    elif damage in ('deferral', 'published'):
        path = fixture['publisher_ledger_path']; value = json.loads(path.read_text())
        if damage == 'deferral': value['translation_deferred_runs'][0]['reason'] = 'other'
        else: value['translation_published_runs'].append({'run_id': fixture['kwargs']['expected_run_id']})
        _write_json(path, value)
    else:
        path = {'payload': Path(receipt['payload_path']), 'queue': fixture['queue_state_path'],
            'ledger': fixture['publisher_ledger_path'], 'candidate': fixture['run_dir']/'candidate.json',
            'review': fixture['run_dir']/'review.json', 'request': fixture['request_path'],
            'lineage': fixture['decision_path'], 'module': fixture['module_path'], 'manifest': fixture['manifest_path']}[damage]
        path.write_bytes(path.read_bytes() + b'\n')
    before = _tree_bytes(tmp_path)
    assert publisher.collect_ready_translation_runs(repo, queue, state_root) == []
    assert _tree_bytes(tmp_path) == before


def test_native_unstaged_duplicate_still_rejected(tmp_path, monkeypatch):
    fixture, receipt = _sealed_replacement_publisher_fixture(tmp_path, monkeypatch, native=True)
    repo, queue, state_root = _sealed_publisher_roots(fixture)
    Path(receipt['current_seal_path']).unlink()
    ledger = json.loads(fixture['publisher_ledger_path'].read_text())
    ledger['translation_deferred_runs'] = []; _write_json(fixture['publisher_ledger_path'], ledger)
    state, brief, candidate, review = publisher.collect_ready_translation_runs(repo, queue, state_root)[0]
    assert '_approved_revision_stage' not in state
    approval = publisher.pipeline.build_approval(candidate['run_id'], candidate['articles'], review,
        {candidate['articles'][0]['article_id']: 'APPROVE'}, 'offline-test')
    before = _tree_bytes(tmp_path)
    with pytest.raises(ValueError, match='translation already exists'):
        publisher.multilingual.apply_approved_translations(repo, candidate['run_id'], brief, candidate, review, approval,
            source_loader=publisher.multilingual.load_source_article)
    assert _tree_bytes(tmp_path) == before


@pytest.mark.parametrize("drift", [False, True])
def test_scheduled_child_uses_validated_tick_authority_without_origin_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: bool,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    actor.mkdir()
    (queue / "runs").mkdir(parents=True)
    _write_runtime_manifest_fixture(actor)
    sha = "a" * 40
    digest = publisher.runtime_manifest_digest(actor)
    receipt = {"status": "PASS", "actor_root": str(actor.resolve()), "actor_head": sha,
               "runtime_digest": "c" * 64 if drift else digest, "manifest_digest": "b" * 64}
    monkeypatch.setattr(publisher, "_validate_formal_runtime", lambda *_args: receipt)
    original_preflight = publisher.deployment_preflight

    def git(_root: Path, args: list[str], _input: str | None = None) -> str:
        if args == ["status", "--porcelain"]:
            return ""
        if args == ["rev-parse", "HEAD"]:
            return sha
        raise AssertionError(f"新 actor 尚無 origin/main，不可改用 remote authority: {args}")

    monkeypatch.setattr(publisher, "deployment_preflight", lambda *args, **kwargs: original_preflight(*args, **kwargs, git=git))
    monkeypatch.setattr(publisher, "_isolated_transaction_worktree", lambda *_args: nullcontext(actor))
    published = []
    monkeypatch.setattr(publisher, "publish_ready_all", lambda *_args, **_kwargs: published.append(True) or {"status": "ok"})
    template = Path(__file__).resolve().parents[1] / "ops/launchd/com.pantheon.agy-content-publisher.plist.example"
    arguments = plistlib.loads(template.read_bytes())["ProgramArguments"]
    child = arguments[arguments.index("--") + 1:]
    replacements = {"__REPO_ROOT__": str(actor), "__QUEUE_ROOT__": str(queue),
                    "__REPO_ROOT__/.work/content-publisher": str(state), "__MAX_RUNS__": "1",
                    "__RUNTIME_SHA__": sha, "__RUNTIME_DIGEST__": digest}
    # 使用正式 template 的 child 參數，不能以 installer-only preflight 冒充實跑。
    monkeypatch.setattr(sys, "argv", ["publisher", *[replacements.get(x, x) for x in child[3:]]])
    if drift:
        with pytest.raises(publisher.PublishBlocked, match="manifest authority differs"):
            publisher.main()
        assert not published
    else:
        assert publisher.main() == 0
        assert published == [True]


def _assert_lifecycle_held(lock_path: Path, expected: bool) -> None:
    """用另一個 fd 實際探測 flock，不靠函式名稱或事件旗標推測。"""
    with lock_path.open("a+") as probe:
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            assert expected, "建置持有 lifecycle lock"
        else:
            assert not expected, "mutation 未持有 lifecycle lock"


@pytest.mark.parametrize("phase", ["create", "rewrite", "translation"])
@pytest.mark.parametrize("drift", [None, "actor", "runtime", "origin", "namespace", "candidate", "review", "state", "brief"])
def test_lock_scope_build_and_commit_revalidation(tmp_path, monkeypatch, phase, drift):
    """兩條 lane 跑真實 orchestration，Git／建置子程序只使用 synthetic runner。"""
    if drift == "brief" and phase == "create":
        pytest.skip("New lane 沒有 rewrite brief")
    import shutil
    from contextlib import contextmanager

    actor = tmp_path / "actor"
    actor.mkdir()
    (actor / ".git").mkdir()
    (actor / "runtime.py").write_text("runtime\n")
    (actor / "pyproject.toml").write_text('[project]\nversion = "0.3.0"\n')
    (actor / "package.json").write_text('{"version":"0.3.0"}\n')
    (actor / "CHANGELOG.md").write_text("# 發布記錄\n")
    queue = tmp_path / "queue"
    state_root = tmp_path / "state"
    run_dir = tmp_path / "runs" / "scope-01"
    if phase == "create":
        _write_run(queue, run_dir, make_publishable_article())
    elif phase == "rewrite":
        _write_rewrite_run(queue, run_dir, make_rewrite_article())
    else:
        _write_run(queue, run_dir, make_publishable_article())
        candidate_path = run_dir / "candidate.json"
        translated = publisher._read_json(candidate_path)
        translated["mode"] = "translate_existing"
        translated["articles"][0].update(locale="en", source_article_id="AUTO-001", article_id="AUTO-001")
        _write_json(candidate_path, translated)
        translated_review = publisher._read_json(run_dir / "review.json")
        translated_review["articles"][0]["candidate_sha256"] = article_sha256(translated["articles"][0])
        _write_json(run_dir / "review.json", translated_review)
        _write_json(run_dir / "brief.json", {"run_id": "scope-01", "mode": "translate_existing", "articles": []})
    state_path = queue / "runs" / "scope-01.json"
    state = publisher._read_json(state_path)
    candidate = publisher._read_json(run_dir / "candidate.json")
    review = publisher._read_json(run_dir / "review.json")
    ready = [(state, candidate, review)]
    if phase == "rewrite":
        ready = [(state, candidate, review, publisher._read_json(run_dir / "brief.json"))]
    elif phase == "translation":
        ready = [(state, publisher._read_json(run_dir / "brief.json"), candidate, review)]
    lock_path = actor / ".git/agy-content-publisher.lifecycle.lock"
    events = []
    remote = "a" * 40
    actor_head = remote
    namespace = ""
    committed = False

    def git(root, args, _input=None):
        nonlocal committed
        if args == ["rev-parse", "--git-common-dir"]:
            return str(actor / ".git")
        if args == ["rev-parse", "HEAD"]:
            return actor_head if root == actor else ("b" * 40 if committed else "a" * 40)
        if args == ["rev-parse", "origin/main"]:
            return remote
        if args[:3] == ["for-each-ref", "--format=%(refname:short)", "refs/tags"]:
            return namespace
        if args[:3] == ["worktree", "add", "--detach"]:
            shutil.copytree(actor, Path(args[3]), ignore=shutil.ignore_patterns(".git"))
        if args[:3] == ["worktree", "remove", "--force"]:
            shutil.rmtree(Path(args[3]))
        if args[0] in {"add", "commit", "push"} or args[:2] == ["tag", "-a"]:
            _assert_lifecycle_held(lock_path, True)
            events.append(args[0])
            if args[0] == "commit":
                committed = True
        return ""

    original_lock = publisher._transaction_lifecycle_lock
    acquisitions = 0

    @contextmanager
    def lock(*args, **kwargs):
        nonlocal acquisitions, remote, actor_head, namespace
        with original_lock(*args, **kwargs):
            acquisitions += 1
            if events == ["prerender", "feed", "preflight", "suite"]:
                if drift == "actor":
                    actor_head = "d" * 40
                elif drift == "runtime":
                    (actor / "runtime.py").write_text("changed\n")
                elif drift == "origin":
                    remote = "d" * 40
                elif drift == "namespace":
                    namespace = "v0.3.1"
                elif drift in {"candidate", "review", "state", "brief"}:
                    path = state_path if drift == "state" else run_dir / f"{drift}.json"
                    path.write_text(path.read_text() + "\n")
            yield

    def build(name):
        def run(*_args, **_kwargs):
            _assert_lifecycle_held(lock_path, False)
            events.append(name)
        return run

    monkeypatch.setattr(publisher, "_transaction_lifecycle_lock", lock)
    monkeypatch.setattr(publisher, "TRANSACTION_RUNTIME_PATHS", ("runtime.py",))
    monkeypatch.setattr(publisher, "collect_ready_translation_runs", lambda *a, **k: ready)
    monkeypatch.setattr(publisher.multilingual, "approve_and_apply_translation_run", lambda *a: [])
    monkeypatch.setattr(publisher.multilingual, "validate_translation_candidate", lambda *a: None)
    monkeypatch.setattr(publisher.multilingual, "apply_approved_translations", lambda *a: [])
    monkeypatch.setattr(publisher.pipeline, "_bump_article_cache_queries", lambda *a: [])
    monkeypatch.setattr(publisher, "collect_ready_runs", lambda *a, **k: ready)
    monkeypatch.setattr(publisher, "collect_ready_rewrite_runs", lambda *a, **k: ready)
    monkeypatch.setattr(publisher, "_filter_rewrite_runs_with_current_sources", lambda *a, **k: ready)
    monkeypatch.setattr(publisher, "legacy_article_records", lambda *a: [])
    monkeypatch.setattr(publisher, "summarize_legacy_rewrite_backlog", lambda *a, **k: {})
    monkeypatch.setattr(publisher, "_public_article_count", lambda *a: 1)
    monkeypatch.setattr(publisher, "_seed_pending_translations", lambda *a: [])
    monkeypatch.setattr(publisher.pipeline, "build_approval", lambda *a: {})
    monkeypatch.setattr(publisher.pipeline, "apply_approved_candidates", lambda *a: [])
    monkeypatch.setattr(publisher, "apply_rewrite_release", lambda *a: [])
    monkeypatch.setattr(publisher, "_sync_web_test_release_fixture", lambda root, **k: root / "tests/test_web.py")
    monkeypatch.setattr(publisher, "_sync_web_test_cache_token", lambda root, **k: root / "tests/test_web.py")
    monkeypatch.setattr(publisher, "_run_prerender", build("prerender"))
    monkeypatch.setattr(publisher, "_run_feed", build("feed"))

    def checked(root, args, **kwargs):
        if args in (publisher.PREFLIGHT_TEST_COMMAND, publisher.TEST_COMMAND):
            build("preflight" if args == publisher.PREFLIGHT_TEST_COMMAND else "suite")()
        else:
            _assert_lifecycle_held(lock_path, True)
    monkeypatch.setattr(publisher, "_run_checked", checked)
    # 不啟動 recovery；本測試直接檢驗 lane 在 mutation 前拋出的拒絕。
    publish = {"create": publisher.publish_ready_runs, "rewrite": publisher.publish_ready_rewrite_runs, "translation": publisher.publish_ready_translation_runs}[phase].__wrapped__.__wrapped__
    with publisher._isolated_transaction_worktree(actor, state_root, git) as root:
        if drift is None:
            result = publish(root, queue, state_root, git=git, push=True)
            assert result["status"] in {"PUBLISHED", "PUBLISHED_REWRITE", "PUBLISHED_TRANSLATION"}
            assert events == ["prerender", "feed", "preflight", "suite", "add", *(["add"] if phase == "rewrite" else []), "commit", "tag", "push"]
        else:
            with pytest.raises(publisher.PublishBlocked):
                publish(root, queue, state_root, git=git, push=True)
            assert events == ["prerender", "feed", "preflight", "suite"]
    assert not list(state_root.glob("transaction-*"))


@pytest.mark.parametrize("authority_enabled", [False, True])
def test_lock_scope_scavenger_preserves_active_transaction(tmp_path, authority_enabled):
    """包含 sandbox authority 的兩條 cleanup 路徑都必須尊重正在建置的 fd。"""
    from contextlib import ExitStack
    actor = tmp_path / "actor"
    actor.mkdir()
    state = tmp_path / "state"
    active = state / "transaction-active"
    stale = state / "transaction-stale"
    for parent in (active, stale):
        (parent / "repo").mkdir(parents=True)
        (parent / "repo/keep").write_text("建置中\n")
    calls = []
    with ExitStack() as stack:
        authority = stack.enter_context(publisher.TrustedSandboxDirectoryAuthority(tmp_path)) if authority_enabled else None
        held = stack.enter_context((active / ".active.lock").open("a+"))
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cleaned = publisher._cleanup_stale_transaction_worktrees(actor, state, lambda r, a, i: calls.append(a) or "", sandbox_authority=authority)
        assert cleaned == [stale]
        assert (active / "repo/keep").read_text() == "建置中\n"
        assert all(str(active / "repo") not in call for call in calls)
    cleaned = publisher._cleanup_stale_transaction_worktrees(actor, state, lambda *a: "")
    assert cleaned == [active]


def test_lock_scope_stage_mutations_hold_lock(tmp_path, monkeypatch):
    lock_path = tmp_path / "agy-content-publisher.lifecycle.lock"
    calls = []
    def git(root, args, _input=None):
        if args[0] in {"add", "commit", "push"} or args[:2] == ["tag", "-a"]:
            _assert_lifecycle_held(lock_path, True)
            calls.append(args[0])
        return "a" * 40 if args == ["rev-parse", "HEAD"] else ""
    monkeypatch.setattr(publisher, "_run_checked", lambda *a, **k: None)
    publisher._stage_commit_tag_push(tmp_path, "0.3.59", git, namespace_plan=_release_stage_plan(tmp_path, "0.3.59"), push=True, release_gate=False)
    assert calls == ["add", "commit", "tag", "push"]


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("drift", ["payload", "root_review", "ledger", "unrelated-ledger", "owner-ledger"])
def test_lock_scope_translation_stage_identity(tmp_path, monkeypatch, native, drift):
    """使用既有已封存的翻譯 fixture，確保續代與 native stage 都重驗。"""
    fixture, _receipt = _sealed_replacement_publisher_fixture(tmp_path, monkeypatch, native=native)
    root, queue, state_root = _sealed_publisher_roots(fixture)
    ready = publisher.collect_ready_translation_runs(root, queue, state_root, exact_run_ids=[fixture["kwargs"]["expected_run_id"]])
    def git(_root, args, _input=None):
        return "a" * 40 if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]) else ""
    revalidate = publisher._freeze_publish_revalidation(root, queue, state_root, ready, "a" * 40, "translation", git)
    with publisher._transaction_lifecycle_lock(root, git):
        revalidate()
        if drift in {"unrelated-ledger", "owner-ledger"}:
            ledger = publisher._load_ledger(state_root)
            replacement = (ready[0][0].get("_approved_revision_stage") or {}).get("public_replacement") or {}
            owner = replacement.get("old_run_id", str(ready[0][0]["run_id"]))
            ledger["translation_published_runs"].append({"run_id": "unrelated-run" if drift == "unrelated-ledger" else owner, "commit_sha": "peer ownership"})
            publisher._write_json(publisher._ledger_path(state_root), ledger)
            if drift == "unrelated-ledger":
                revalidate()
            else:
                with pytest.raises(publisher.PublishBlocked):
                    revalidate()
            return
        if drift == "ledger":
            ledger = publisher._load_ledger(state_root)
            ledger["quarantined_runs"].append({"run_id": str(ready[0][0]["run_id"]), "reason": "peer quarantine"})
            publisher._write_json(publisher._ledger_path(state_root), ledger)
            path = publisher._ledger_path(state_root)
        elif drift == "root_review":
            path = fixture["run_dir"] / "review.json"
        else:
            seal = publisher.multilingual.load_approved_edited_candidate_stage(fixture["run_dir"])["seal"]
            path = Path(seal["payload_path"])
        path.write_bytes(path.read_bytes() + b"\n")
        with pytest.raises((publisher.PublishBlocked, ValueError)):
            revalidate()


@pytest.mark.parametrize("replace_owned", [False, True])
def test_lock_scope_rollback_preserves_other_tag(tmp_path, replace_owned):
    """本輪 tag 被替換或另有同 HEAD tag 時，rollback 不得刪到他人 ref。"""
    root, _queue, state, base = _init_recovery_repo(tmp_path)
    journal = publisher.MutationJournal(root, publisher.run_git)
    journal.begin()
    owned_file = root / "app/web/owned.txt"
    journal.capture(lambda: owned_file.write_bytes(b"publisher\n"))
    publisher.run_git(root, ["add", "."], None)
    publisher.run_git(root, ["commit", "-m", "synthetic candidate"], None)
    publisher.run_git(root, ["tag", "-a", "v0.3.59", "-m", "owned"], None)
    journal.created_tags = {"v0.3.59": publisher.run_git(root, ["rev-parse", "refs/tags/v0.3.59"], None)}
    publisher.run_git(root, ["tag", "-a", "v0.3.60", "-m", "other"], None)
    other = publisher.run_git(root, ["rev-parse", "refs/tags/v0.3.60"], None)
    if replace_owned:
        publisher.run_git(root, ["update-ref", "refs/tags/v0.3.59", other], None)
    def git(repo, args, input_text=None):
        if args[0] in {"update-ref", "restore", "reset", "add"} or args[:2] == ["tag", "-d"]:
            _assert_lifecycle_held(root / ".git/agy-content-publisher.lifecycle.lock", True)
        return publisher.run_git(repo, args, input_text)
    kwargs = dict(base_sha=base, phase="create", run_ids=["scope-01"], error=RuntimeError("synthetic failure"), git=git, journal=journal)
    if replace_owned:
        with pytest.raises(subprocess.CalledProcessError):
            publisher._recover_failed_publish(root, state, **kwargs)
        assert publisher.run_git(root, ["rev-parse", "refs/tags/v0.3.59"], None) == other
    else:
        evidence = publisher._recover_failed_publish(root, state, **kwargs)
        assert publisher._read_json(evidence)["removed_local_tags"] == ["v0.3.59"]
    assert publisher.run_git(root, ["rev-parse", "refs/tags/v0.3.60"], None) == other


def test_lock_scope_teardown_waits_without_masking_result(tmp_path, monkeypatch):
    """另輪正在 mutation 時，teardown 等待短鎖且不覆蓋已產生的結果。"""
    import threading
    import shutil
    actor = tmp_path / "actor"
    actor.mkdir()
    (actor / ".git").mkdir()
    state = tmp_path / "state"
    lock_path = actor / ".git/agy-content-publisher.lifecycle.lock"
    def git(root, args, _input=None):
        if args == ["rev-parse", "--git-common-dir"]:
            return str(actor / ".git")
        if args == ["rev-parse", "origin/main"]:
            return "a" * 40
        if args[:3] == ["worktree", "add", "--detach"]:
            Path(args[3]).mkdir()
        if args[:3] == ["worktree", "remove", "--force"]:
            _assert_lifecycle_held(lock_path, True)
            shutil.rmtree(args[3])
        return ""
    monkeypatch.setattr(publisher, "_assert_transaction_runtime_matches", lambda *a: None)
    waiting = threading.Event()
    held = threading.Event()
    original_flock = publisher.fcntl.flock
    main_thread = threading.get_ident()
    def flock(fd, flags):
        if threading.get_ident() == main_thread and flags == fcntl.LOCK_EX:
            waiting.set()
        return original_flock(fd, flags)
    monkeypatch.setattr(publisher.fcntl, "flock", flock)
    def competing_mutation():
        with lock_path.open("a+") as stream:
            original_flock(stream, fcntl.LOCK_EX)
            held.set()
            waiting.wait(timeout=5)
    worker = None
    try:
        with publisher._isolated_transaction_worktree(actor, state, git):
            result = {"status": "PUBLISHED"}
            worker = threading.Thread(target=competing_mutation)
            worker.start()
            assert held.wait(timeout=5)
        assert waiting.is_set()
        assert result == {"status": "PUBLISHED"}
        assert not list(state.glob("transaction-*"))
    finally:
        waiting.set()
        if worker is not None:
            worker.join(timeout=5)


def test_lock_scope_busy_recovery_preserves_evidence_tags_and_retry(tmp_path, monkeypatch):
    """另一輪短暫持鎖時，recovery 必須完成證據、回收與 retry，保留原始錯誤。"""
    import threading
    actor, queue, state, base = _init_recovery_repo(tmp_path)
    publisher.run_git(actor, ["branch", "-M", "main"], None)
    publisher.run_git(actor, ["remote", "add", "origin", str(actor)], None)
    monkeypatch.setattr(publisher, "_assert_transaction_runtime_matches", lambda *a: None)
    holder = None
    timer = None

    @publisher._recoverable_publish("create", "published")
    def fail(root, _queue, _state, **kwargs):
        nonlocal holder, timer
        journal = kwargs["_mutation_journal"]
        journal.select_runs(["scope-busy"])
        journal.begin()
        journal.capture(lambda: (root / "app/web/owned.txt").write_bytes(b"candidate\n"))
        with publisher._transaction_lifecycle_lock(root):
            publisher.run_git(root, ["add", "."], None)
            publisher.run_git(root, ["commit", "-m", "synthetic candidate"], None)
            publisher.run_git(root, ["tag", "-a", "v0.0.1", "-m", "synthetic candidate"], None)
            journal.created_tags["v0.0.1"] = publisher.run_git(root, ["rev-parse", "refs/tags/v0.0.1"], None)
        holder = (actor / ".git/agy-content-publisher.lifecycle.lock").open("a+")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        timer = threading.Timer(0.3, lambda: fcntl.flock(holder, fcntl.LOCK_UN))
        timer.start()
        raise RuntimeError("synthetic release gate failed")

    try:
        with publisher._isolated_transaction_worktree(actor, state) as root:
            result = fail(root, queue, state)
            assert result["status"] == "failed_recovered"
            assert publisher.run_git(root, ["rev-parse", "HEAD"], None) == base
            assert publisher._repo_clean(root)
            assert (root / "app/web/owned.txt").read_bytes() == b"base\n"
        assert not list(state.glob("transaction-*"))
        assert publisher.run_git(actor, ["tag", "--list", "v0.0.1"], None) == ""
        failure_path = Path(result["evidence"])
        failure = publisher._read_json(failure_path)
        attempt = publisher._read_json(failure_path.parent / "failure-attempt.json")
        assert failure["repo_recovered"] is True
        assert failure["error_type"] == "RuntimeError"
        assert failure["removed_local_tags"] == ["v0.0.1"]
        assert attempt["error"] == "synthetic release gate failed"
        assert (failure_path.parent / "working-tree.patch").is_file()
        retry = publisher._read_json(publisher._retry_path(state, "create", "scope-busy"))
        assert retry["retryable"] is True
        assert retry["eligibility"] == "deferred"
        assert retry["error_type"] == "RuntimeError"
    finally:
        if timer is not None:
            timer.join(timeout=5)
        if holder is not None:
            holder.close()


def test_concurrent_transaction_prepare_uses_decorated_new_and_rewrite(tmp_path, monkeypatch, brief_abort=None):
    """共用 Git／state 的兩個真實 transaction 可並行 prepare，最後 writer 必須互斥。"""
    from concurrent.futures import ThreadPoolExecutor
    import threading

    remote = tmp_path / "remote.git"
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    shared_state = tmp_path / "publisher-state"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    actor.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(actor)], check=True)
    for key, value in [("user.name", "Publisher Synthetic Test"), ("user.email", "publisher@example.invalid")]:
        publisher.run_git(actor, ["config", key, value], None)
    _minimal_article_static(actor)
    _write_runtime_manifest_fixture(actor)
    (actor / "pyproject.toml").write_text('[project]\nversion = "0.3.0"\n', encoding="utf-8")
    (actor / "package.json").write_text('{"version":"0.3.0"}\n', encoding="utf-8")
    (actor / "CHANGELOG.md").write_text("# 發布記錄\n", encoding="utf-8")
    fixture = actor / "tests/test_web.py"
    fixture.parent.mkdir(exist_ok=True)
    fixture.write_text('ARTICLE_CACHE_TOKEN = "old"\nDAILY_PUBLIC_ARTICLE_PATHS = [\n]\n', encoding="utf-8")
    publisher.run_git(actor, ["add", "."], None)
    publisher.run_git(actor, ["commit", "-m", "synthetic baseline"], None)
    publisher.run_git(actor, ["remote", "add", "origin", str(remote)], None)
    publisher.run_git(actor, ["push", "-u", "origin", "main"], None)
    _write_run(queue, tmp_path / "runs/new-prepare", make_publishable_article())

    watched_brief = tmp_path / "runs/rewrite-prepare/brief.json"
    updated_brief = None
    original_hash = publisher._file_sha256

    def hash_with_peer_revision(path):
        nonlocal updated_brief
        if path == watched_brief and updated_brief is None:
            # 在凍結 A bytes 後的下一次取樣，插入合法 brief B 換代。
            revision = publisher._read_json(path)
            revision["articles"][0]["rewrite_brief"] = ["新版要求：新增具體例子並釐清適用限制。"]
            publisher.pipeline.validate_rewrite_brief(revision)
            updated_brief = json.dumps(revision, ensure_ascii=False).encode()
            path.write_bytes(updated_brief)
        return original_hash(path)

    # 僅替換內容 fixture 與建置負載；公開入口、collector、journal、Git 與所有 flock 都走原碼。
    monkeypatch.setattr(publisher.pipeline, "load_publication_reference_corpus", lambda _root: [])
    monkeypatch.setattr(publisher.pipeline, "rewrite_aggregate_findings", lambda *a, **k: ([], []))
    monkeypatch.setattr(publisher, "legacy_article_records", lambda _root: [{"id": "LEGACY-001", "serial": "astrology-0001", "articleCategory": "astrology"}])
    monkeypatch.setattr(publisher.pipeline, "_existing_rewrite_inventory", lambda _root: {
        "LEGACY-001": {
            "record": {"id": "LEGACY-001", "product": "astrology", "articleCategory": "astrology", "serial": "astrology-0001", "slug": "legacy-001", "urlSlug": "legacy-001", "primaryKeyword": "舊文測試", "title": "舊文測試標題"},
            "currentBody": [{"heading": "舊內容", "paragraphs": [_long("舊文原始內容。")]}],
        }
    })
    monkeypatch.setattr(publisher, "_public_article_count", lambda _root: 353)
    monkeypatch.setattr(publisher.multilingual, "enqueue_article_translations", lambda *a, **k: [])

    def apply_payload(root, *_args, **_kwargs):
        path = root / "app/web/prepared-content.txt"
        path.write_text(root.parent.name, encoding="utf-8")
        return [path]
    monkeypatch.setattr(publisher.pipeline, "apply_approved_candidates", apply_payload)
    monkeypatch.setattr(publisher, "apply_rewrite_release", apply_payload)

    condition = threading.Condition()
    events = []
    roots = {}
    common_dirs = {}
    outcomes = {}
    lock_observations = []
    ready = {phase: threading.Event() for phase in ("new", "rewrite")}
    start = {phase: threading.Event() for phase in ready}
    in_suite = {phase: threading.Event() for phase in ready}
    release_suite = {phase: threading.Event() for phase in ready}
    rewrite_final_attempt = threading.Event()
    new_commit_entered = threading.Event()
    release_commit = threading.Event()
    active_mutations = set()
    max_mutations = 0
    local = threading.local()

    def record(phase, event, **details):
        with condition:
            events.append({"sequence": len(events), "phase": phase, "event": event, **details})
            condition.notify_all()

    def lock_is_held(path):
        with path.open("a+") as probe:
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def git(root, args, input_text=None):
        nonlocal max_mutations
        phase = local.phase
        if phase == "rewrite" and in_suite[phase].is_set() and release_suite[phase].is_set() and args == ["rev-parse", "--git-common-dir"]:
            rewrite_final_attempt.set()
        mutation = args[0] in {"add", "commit", "push", "update-ref", "restore", "reset"} or args[:2] in (["tag", "-a"], ["tag", "-d"])
        if not mutation:
            return publisher.run_git(root, args, input_text)
        if args[0] == "push":
            assert Path(publisher.run_git(root, ["remote", "get-url", "origin"], None)).resolve() == remote.resolve()
        assert lock_is_held(actor / ".git/agy-content-publisher.lifecycle.lock"), f"{phase} {args} 未持 writer lifecycle lock"
        with condition:
            active_mutations.add(phase)
            max_mutations = max(max_mutations, len(active_mutations))
            assert len(active_mutations) == 1, "不同 transaction 同時 mutation"
        record(phase, "mutation-enter", command=args)
        try:
            if phase == "new" and args[0] == "commit":
                new_commit_entered.set()
                assert release_commit.wait(timeout=20), "test coordinator 未釋放 commit"
            return publisher.run_git(root, args, input_text)
        finally:
            record(phase, "mutation-exit", command=args)
            with condition:
                active_mutations.remove(phase)

    def checked(root, command, **_kwargs):
        phase = local.phase
        if command == publisher.TEST_COMMAND:
            stage = "full-suite"
        elif command == publisher.PREFLIGHT_TEST_COMMAND:
            stage = "preflight"
        elif "scripts/prerender_article_shells.py" in command:
            stage = "prerender"
        elif "scripts/generate_feed.py" in command:
            stage = "feed"
        else:
            record(phase, "synthetic-final-check", command=command)
            return
        held = {
            "lifecycle": lock_is_held(actor / ".git/agy-content-publisher.lifecycle.lock"),
            "repo": lock_is_held(actor / ".git/agy-content-publisher.transaction.lock"),
            "state": lock_is_held(shared_state / "publisher.lock"),
        }
        with condition:
            lock_observations.append({"phase": phase, "stage": stage, "held": held})
        subprocess.run([
            sys.executable, "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')",
            (str(tmp_path / f"synthetic-{phase}-{stage}.txt") if stage in {"preflight", "full-suite"} else f"app/web/synthetic-{phase}-{stage}.txt"), stage,
        ], cwd=root, check=True)
        if brief_abort is not None and stage == "prerender" and phase == "rewrite":
            # G1 在 apply 前新增重驗；abort fixture 在建置同步點才讓合法 brief 換代。
            hash_with_peer_revision(watched_brief)
        if brief_abort == "policy" and stage == "prerender" and phase == "rewrite":
            in_suite[phase].set()
            record(phase, "prerender-wait-before-failure")
            assert release_suite[phase].wait(timeout=20)
            failure_path = Path(command[command.index("--policy-failure-output") + 1])
            failure_path.write_text(json.dumps({"article_ids": [make_rewrite_article()["article_id"]], "failure_codes": ["initial_html_complete"]}))
            raise subprocess.CalledProcessError(1, command)
        if stage == "full-suite":
            in_suite[phase].set()
        record(phase, stage)
        if stage == "full-suite":
            assert release_suite[phase].wait(timeout=20), "test coordinator 未釋放 full suite"
            record(phase, "suite-released")

    monkeypatch.setattr(publisher, "_run_checked", checked)
    original_json = publisher._write_json
    original_atomic = publisher._atomic_write_json
    original_unlink = Path.unlink

    def observe_state_write(path, payload, write):
        if path.is_relative_to(shared_state) and not any(part.startswith("transaction-") for part in path.relative_to(shared_state).parts):
            assert lock_is_held(actor / ".git/agy-content-publisher.transaction.lock")
            assert lock_is_held(shared_state / "publisher.lock")
            if new_commit_entered.is_set():
                assert lock_is_held(actor / ".git/agy-content-publisher.lifecycle.lock")
            record(local.phase, "shared-write", path=str(path), status=payload.get("status") if isinstance(payload, dict) else None)
        return write(path, payload)

    def unlink(path, *args, **kwargs):
        if path == publisher._unresolved_push_path(shared_state):
            assert all(lock_is_held(lock) for lock in (
                actor / ".git/agy-content-publisher.transaction.lock",
                shared_state / "publisher.lock",
                actor / ".git/agy-content-publisher.lifecycle.lock",
            ))
            record(local.phase, "control-finalized")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(publisher, "_write_json", lambda p, v: observe_state_write(p, v, original_json))
    monkeypatch.setattr(publisher, "_atomic_write_json", lambda p, v: observe_state_write(p, v, original_atomic))
    monkeypatch.setattr(Path, "unlink", unlink)

    def worker(phase):
        local.phase = phase
        try:
            with publisher._isolated_transaction_worktree(actor, shared_state, git) as root:
                roots[phase] = str(root)
                common_dirs[phase] = str(Path(publisher.run_git(root, ["rev-parse", "--git-common-dir"], None)).resolve())
                ready[phase].set()
                record(phase, "transaction-ready", root=str(root), state_root=str(shared_state))
                assert start[phase].wait(timeout=20), "test coordinator 未啟動入口"
                record(phase, "decorated-entry")
                if phase == "new":
                    result = publisher.publish_ready_runs(root, queue, shared_state, git=git, push=True)
                else:
                    result = publisher.publish_ready_rewrite_runs(root, queue, shared_state, git=git, push=True, max_runs=1, exact_run_ids=["rewrite-prepare"])
                outcomes[phase] = result
                record(phase, "returned", status=result.get("status"))
        except Exception as error:
            outcomes[phase] = {"exception": type(error).__name__, "message": str(error)}
            record(phase, "raised", **outcomes[phase])
        finally:
            record(phase, "finished")

    concurrent_prepare = False
    coordinator_errors = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = []
        try:
            # 先逐一完成 worktree setup，排除 setup 的 nonblocking admission 與 prepare 競爭混淆。
            for phase in ("new", "rewrite"):
                futures.append(pool.submit(worker, phase))
                assert ready[phase].wait(timeout=20), f"{phase} worktree setup 失敗：{outcomes}"
            assert roots["new"] != roots["rewrite"]
            assert common_dirs["new"] == common_dirs["rewrite"] == str((actor / ".git").resolve())
            start["new"].set()
            with condition:
                assert condition.wait_for(lambda: in_suite["new"].is_set() or "new" in outcomes, timeout=20)
            assert in_suite["new"].is_set(), f"New 未進 full suite：{outcomes}"
            _write_rewrite_run(queue, tmp_path / "runs/rewrite-prepare", make_rewrite_article())
            start["rewrite"].set()
            with condition:
                assert condition.wait_for(lambda: in_suite["rewrite"].is_set() or "rewrite" in outcomes, timeout=20)
                concurrent_prepare = in_suite["rewrite"].is_set()
            record("coordinator", "prepare-overlap", observed=concurrent_prepare)
            if not concurrent_prepare:
                # busy 路徑先等 B teardown 結束，避免另一個短 lifecycle 競爭掩蓋 prepare 缺陷。
                futures[1].result(timeout=20)
            release_suite["new"].set()
            assert new_commit_entered.wait(timeout=20), f"New 未進最後 mutation：{outcomes}"
            release_suite["rewrite"].set()
            if concurrent_prepare:
                assert rewrite_final_attempt.wait(timeout=20), "Rewrite 未到最後 writer admission"
            release_commit.set()
        except AssertionError as error:
            coordinator_errors.append(str(error))
        finally:
            for event in [*start.values(), *release_suite.values(), release_commit]:
                event.set()
            for future in futures:
                future.result(timeout=30)

    trace = {"roots": roots, "common_dirs": common_dirs, "state_root": str(shared_state), "concurrent_prepare": concurrent_prepare, "outcomes": outcomes, "lock_observations": lock_observations, "max_mutation_concurrency": max_mutations, "coordinator_errors": coordinator_errors, "events": events}
    (tmp_path / "concurrent-prepare.json").write_text(json.dumps(trace, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("CONCURRENT_PREPARE_TRACE=" + json.dumps(trace, ensure_ascii=False))
    assert not coordinator_errors, coordinator_errors
    assert concurrent_prepare, f"A 停在 full suite，B 必須能進 prerender/full suite；實際 B={outcomes.get('rewrite')}，locks={lock_observations}"
    assert all(not any(item["held"].values()) for item in lock_observations), "prepare 仍持共用長鎖"
    assert max_mutations == 1
    assert outcomes["new"].get("status") == "PUBLISHED"
    assert not any(event["phase"] == "rewrite" and event["event"] == "mutation-enter" and event["command"][0] in {"commit", "push"} for event in events), "落後於 New release 的 Rewrite 必須拒絕 Git publication"
    assert publisher.run_git(actor, ["ls-remote", "origin", "refs/heads/main"], None).split()[0] == outcomes["new"]["commit_sha"]
    assert publisher._repo_clean(actor)
    ledger = publisher._load_ledger(shared_state)
    winner = ledger["published_runs"]
    assert len(winner) == 1 and winner[0]["run_id"] == "new-prepare"
    assert winner[0]["commit_sha"] == outcomes["new"]["commit_sha"]
    assert winner[0]["translation_seed_status"] == "seeded"
    assert ledger["rewrite_released_runs"] == []
    evidence = publisher._read_json(shared_state / "evidence" / f"publish-{outcomes['new']['version']}" / "publish-evidence.json")
    assert evidence == outcomes["new"]
    assert not publisher._unresolved_push_path(shared_state).exists()
    assert any(event["event"] == "control-finalized" for event in events)
    loser = outcomes["rewrite"]
    assert loser["status"] == ("policy_rejected" if brief_abort == "policy" else "failed_recovered")
    retry_path = publisher._retry_path(shared_state, "rewrite", "rewrite-prepare")
    retry = publisher._read_json(retry_path) if retry_path.exists() else None
    if brief_abort is None:
        assert retry["eligibility"] == "deferred" and retry["evidence"] == loser["evidence"]
    else:
        assert updated_brief is not None and watched_brief.read_bytes() == updated_brief
        assert not any(entry["run_id"] == "rewrite-prepare" for entry in ledger["quarantined_runs"]), "舊 brief 失敗不得隔離新版輸入"
        assert not publisher._policy_rejection_path(shared_state, "rewrite", "rewrite-prepare").exists()
        assert retry is None, "abort 不得接受比 prepare 更新的 brief 摘要"
    failure = publisher._read_json(Path(loser["evidence"]))
    assert failure["repo_recovered"] is True and failure["removed_local_tags"] == []
    if brief_abort is None:
        assert publisher._read_json(Path(loser["evidence"]).parent / "failure-attempt.json")["error"].startswith("publisher origin/main")
    assert not list(shared_state.glob("transaction-*"))
    assert (tmp_path / "runs/rewrite-prepare/candidate.json").is_file()
    state_result = {"winner_ledger": winner, "winner_evidence": evidence, "control_exists": False, "loser_retry": retry, "loser_failure": failure, "transactions_remaining": []}
    (tmp_path / "concurrent-state.json").write_text(json.dumps(state_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("CONCURRENT_STATE_TRACE=" + json.dumps(state_result, ensure_ascii=False))


@pytest.mark.parametrize("brief_abort", ["ordinary", "policy"])
def test_abort_brief_snapshot_preserves_payload_digest(tmp_path, monkeypatch, brief_abort):
    """凍結後在建置同步點合法換代 brief，普通／policy abort 都不得污染新版。"""
    test_concurrent_transaction_prepare_uses_decorated_new_and_rewrite(tmp_path, monkeypatch, brief_abort=brief_abort)


@pytest.mark.parametrize("change", ["unrelated", "published", "superseded", "retry", "quarantine", "policy", "foreign-control", "candidate", "review", "brief", "candidate-policy", "review-policy", "brief-policy"])
def test_decorated_isolated_publish_revalidates_selected_shared_state(tmp_path, monkeypatch, change):
    """真實 prepare 中另一個 writer 修改 state；final 不可沿用 stale selection。"""
    from concurrent.futures import ThreadPoolExecutor
    policy_failure = change.endswith("-policy")
    change = change.removesuffix("-policy")
    actor, queue, state_root, _base = _init_recovery_repo(tmp_path)
    _minimal_article_static(actor)
    _write_runtime_manifest_fixture(actor)
    (actor / "pyproject.toml").write_text('[project]\nversion = "0.3.0"\n')
    (actor / "package.json").write_text('{"version":"0.3.0"}\n')
    (actor / "CHANGELOG.md").write_text("# 發布記錄\n")
    fixture = actor / "tests/test_web.py"
    fixture.parent.mkdir(exist_ok=True)
    fixture.write_text('ARTICLE_CACHE_TOKEN = "old"\nDAILY_PUBLIC_ARTICLE_PATHS = [\n]\n')
    publisher.run_git(actor, ["add", "."], None)
    publisher.run_git(actor, ["commit", "-m", "synthetic runtime fixture"], None)
    publisher.run_git(actor, ["branch", "-M", "main"], None)
    publisher.run_git(actor, ["remote", "add", "origin", str(actor)], None)
    run_dir = tmp_path / "runs/selected-run"
    _write_run(queue, run_dir, make_publishable_article())
    _write_json(run_dir / "brief.json", {"run_id": "selected-run", "mode": "create"})
    monkeypatch.setattr(publisher.pipeline, "load_publication_reference_corpus", lambda *a: [])
    monkeypatch.setattr(publisher, "_public_article_count", lambda *a: 1)
    monkeypatch.setattr(publisher.pipeline, "apply_approved_candidates", lambda root, *a: [(root / "app/web/owned.txt")])
    initial_candidate = (run_dir / "candidate.json").read_bytes()
    peer_entry = {"run_id": "selected-run", "article_ids": ["AUTO-001"]}
    peer_control = {"status": "PUSH_OUTCOME_UNKNOWN", "phase": "rewrite", "run_ids": ["peer-run"], "candidate_sha": "f" * 40}
    base = publisher.run_git(actor, ["rev-parse", "HEAD"], None)
    mutations = []

    def other_writer():
        with publisher._publisher_writer_scope(actor, state_root, publisher.run_git):
            ledger = publisher._load_ledger(state_root)
            if change in {"published", "superseded"}:
                ledger[f"{change}_runs"].append(peer_entry)
            elif change == "quarantine":
                ledger["quarantined_runs"].append({"run_id": "selected-run", "reason": "peer quarantine"})
            elif change == "unrelated":
                ledger["translation_published_runs"].append({"run_id": "other-lane-run"})
            publisher._write_json(publisher._ledger_path(state_root), ledger)
            if change == "retry":
                publisher._write_json(publisher._retry_path(state_root, "create", "selected-run"), {"retryable": False, "eligibility": "non_retryable"})
            elif change == "policy":
                candidate = publisher._read_json(run_dir / "candidate.json")
                publisher._write_json(publisher._policy_rejection_path(state_root, "create", "selected-run"), {"terminal": True, "input_hash": hashlib.sha256(publisher.pipeline.compact_json_bytes(candidate)).hexdigest()})
            elif change == "foreign-control":
                publisher._atomic_write_json(publisher._unresolved_push_path(state_root), peer_control)
            elif change in {"candidate", "review", "brief"}:
                path = run_dir / f"{change}.json"
                path.write_bytes(path.read_bytes() + b"\n")

    def checked(root, command, **kwargs):
        if command == publisher.TEST_COMMAND:
            for lock in (actor / ".git/agy-content-publisher.transaction.lock", state_root / "publisher.lock", actor / ".git/agy-content-publisher.lifecycle.lock"):
                _assert_lifecycle_held(lock, False)
            assert not (run_dir / "approval.json").exists()
            assert list(root.parent.glob("prepare/*/approval.json"))
            assert not (state_root / "evidence").exists()
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(other_writer).result(timeout=10)
            if policy_failure:
                raise publisher.PolicyRejected([publisher.pipeline._policy_finding("AUTO-001", "stale_policy", "舊候選失敗", severity="required")])

    def git(root, args, input_text=None):
        if args[0] in {"commit", "push"} or args[:2] == ["tag", "-a"]:
            mutations.append(args)
        return publisher.run_git(root, args, input_text)

    monkeypatch.setattr(publisher, "_run_checked", checked)
    with publisher._isolated_transaction_worktree(actor, state_root, git) as root:
        result = publisher.publish_ready_runs(root, queue, state_root, git=git, max_runs=1, exact_run_ids=["selected-run"], run_tests=True, release_gate=False)
    ledger = publisher._load_ledger(state_root)
    if change == "unrelated":
        assert result["status"] == "PUBLISHED"
        assert ledger["translation_published_runs"] == [{"run_id": "other-lane-run"}]
        assert len(ledger["published_runs"]) == 1
        assert (run_dir / "approval.json").is_file()
    else:
        assert result["status"] == ("policy_rejected" if policy_failure else "failed_recovered")
        assert mutations == []
        assert publisher._read_json(Path(result["evidence"]))["repo_recovered"] is True
        assert (Path(result["evidence"]).parent / "prepare/selected-run/approval.json").is_file()
        assert not (run_dir / "approval.json").exists()
    if change in {"published", "superseded"}:
        assert ledger[f"{change}_runs"] == [peer_entry]
    if change == "quarantine":
        assert ledger["quarantined_runs"] == [{"run_id": "selected-run", "reason": "peer quarantine"}]
    if change in {"candidate", "review", "brief"}:
        assert ledger["quarantined_runs"] == []
        assert not publisher._policy_rejection_path(state_root, "create", "selected-run").exists()
    if change in {"published", "superseded", "quarantine", "policy", "candidate", "review", "brief"}:
        assert not publisher._retry_path(state_root, "create", "selected-run").exists()
    if change == "retry":
        assert publisher._read_json(publisher._retry_path(state_root, "create", "selected-run")) == {"retryable": False, "eligibility": "non_retryable"}
    if change == "foreign-control":
        assert publisher._read_json(publisher._unresolved_push_path(state_root)) == peer_control
    assert (run_dir / "candidate.json").read_bytes() == initial_candidate + (b"\n" if change == "candidate" else b"")
    assert publisher.run_git(actor, ["rev-parse", "HEAD"], None) == base
    assert not list(state_root.glob("transaction-*"))


@pytest.mark.parametrize("change", ["unchanged", "published", "retry", "stage", "brief", "owner"])
def test_translation_deferred_flush_revalidates_abort_authority(tmp_path, monkeypatch, change):
    """deferred 與 retry/policy 共用同一輸入及 lifecycle 權限檢查。"""
    fixture, _receipt = _sealed_replacement_publisher_fixture(tmp_path, monkeypatch, native=True)
    root, queue, state = _sealed_publisher_roots(fixture)
    ready = publisher.collect_ready_translation_runs(root, queue, state, exact_run_ids=[fixture["kwargs"]["expected_run_id"]])
    run_id = str(ready[0][0]["run_id"])
    def git(_root, args, _input=None):
        return "a" * 40 if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]) else ""
    journal = publisher.MutationJournal(root, git)
    journal.selected_inputs = ready
    journal.select_runs([run_id])
    with journal.state_scope(state):
        publisher._freeze_publish_revalidation(root, queue, state, ready, "a" * 40, "translation", git, journal=journal)
        journal.deferred.append((run_id, "本輪 translation apply failure"))
        ledger = publisher._load_ledger(state)
        if change in {"published", "owner"}:
            owner = run_id if change == "published" else ready[0][0]["_approved_revision_stage"]["public_replacement"]["old_run_id"]
            ledger["translation_published_runs"].append({"run_id": owner, "commit_sha": "peer"})
            publisher._write_json(publisher._ledger_path(state), ledger)
        elif change == "retry":
            publisher._write_json(publisher._retry_path(state, "translation", run_id), {"retryable": False, "eligibility": "non_retryable"})
        elif change in {"stage", "brief"}:
            path = fixture["run_dir"] / ("editorial-staging/current.json" if change == "stage" else "brief.json")
            path.write_bytes(path.read_bytes().replace(b"{", b'{"peer_generation": true,', 1))
        before = publisher._ledger_path(state).read_bytes()
        journal.flush_deferred()
        after = publisher._load_ledger(state)
        if change == "unchanged":
            assert any(entry.get("reason") == "本輪 translation apply failure" for entry in after["translation_deferred_runs"])
        else:
            assert publisher._ledger_path(state).read_bytes() == before
        assert journal.deferred == []


@pytest.mark.parametrize("count", [2, 5])
def test_g1_exact_rejects_multiple_articles_before_apply(tmp_path, monkeypatch, count):
    """原缺口 RED：一個 exact run 的多篇不能進入第一個 apply。"""
    root = tmp_path / "repo"
    root.mkdir()
    _minimal_article_static(root)
    (root / "pyproject.toml").write_text('[project]\nversion = "0.3.0"\n')
    (root / "package.json").write_text('{"version":"0.3.0"}\n')
    (root / "CHANGELOG.md").write_text("# 發布記錄\n")
    queue, state = tmp_path / "queue", tmp_path / "state"
    run = tmp_path / "runs" / "g1-multiple"
    _write_run(queue, run, make_publishable_article())
    candidate = publisher._read_json(run / "candidate.json")
    candidate["articles"] = [make_publishable_article(f"G1-{index}") for index in range(count)]
    _write_json(run / "candidate.json", candidate)
    selected = publisher._read_json(queue / "runs" / "g1-multiple.json")
    review = publisher._read_json(run / "review.json")
    monkeypatch.setattr(publisher, "collect_ready_runs", lambda *a, **k: [(selected, candidate, review)])
    monkeypatch.setattr(publisher.pipeline, "build_approval", lambda *a: {})
    applied = []
    def forbidden_apply(*args, **kwargs):
        applied.append(True)
        pytest.fail("G1 超額集合進入 apply")
    monkeypatch.setattr(publisher.pipeline, "apply_approved_candidates", forbidden_apply)
    def git(root, args, _input=None):
        return "a" * 40 if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]) else ""
    with pytest.raises(publisher.PublishBlocked):
        publisher.publish_ready_runs(root, queue, state, exact_run_ids=[run.name], max_runs=1,
                                     git=git, run_tests=False, release_gate=False)
    assert applied == []
    assert not list((root / "app/web/static").glob("article-expansion-*.js"))


def _g1_fixture(tmp_path, monkeypatch, phase, *, observe_apply=True):
    """只封閉外部讀取／建置／Git；三 lane 均保留正式 apply 與檔案產物。"""
    from tests.test_agy_multilingual_pipeline import translation_brief, translation_candidate
    from tests.test_agy_source_authority_contract import new_brief
    root = tmp_path / "repo"
    root.mkdir()
    _minimal_article_static(root)
    (root / "app/web/static/article-locales.js").write_text("export const ARTICLE_LOCALE_REGISTRY = [\n];\n")
    (root / "pyproject.toml").write_text('[project]\nversion = "0.3.0"\n')
    (root / "package.json").write_text('{"version":"0.3.0"}\n')
    (root / "CHANGELOG.md").write_text("# 發布記錄\n")
    queue, state = tmp_path / "queue", tmp_path / "state"
    run = tmp_path / "runs" / ("g1-" + phase)
    source = None
    if phase == "create":
        _write_run(queue, run, make_publishable_article())
    elif phase == "rewrite":
        article = make_rewrite_article()
        _write_rewrite_run(queue, run, article)
        monkeypatch.setattr(publisher.pipeline, "rewrite_aggregate_findings", lambda *a, **k: ([], []))
        monkeypatch.setattr(publisher, "legacy_article_records", lambda *a: [{"id": "LEGACY-001", "serial": "astrology-0001", "articleCategory": "astrology"}])
        monkeypatch.setattr(publisher.pipeline, "_existing_rewrite_inventory", lambda *a: {
            "LEGACY-001": {"record": {**article["identity"], "articleCategory": "astrology", "urlSlug": "legacy-001"},
                           "currentBody": [{"heading": "舊內容", "paragraphs": [_long("舊文原始內容。")]}]}})
    else:
        brief, candidate = translation_brief("ja"), translation_candidate("ja")
        source = new_brief()["articles"][0]["source"]
        brief["run_id"] = candidate["run_id"] = run.name
        brief["articles"][0]["source"] = source
        digest = publisher.multilingual.source_sha256(source)
        brief["articles"][0]["source_sha256"] = candidate["articles"][0]["source_sha256"] = digest
        article = candidate["articles"][0]
        review = {"schema_version": 1, "run_id": run.name, "articles": [{"article_id": article["article_id"],
                  "candidate_sha256": article_sha256(article), "verdict": "APPROVE", "hard_failure": False, "findings": []}]}
        _write_json(run / "brief.json", brief)
        _write_json(run / "candidate.json", candidate)
        _write_json(run / "review.json", review)
        _write_json(queue / "runs" / (run.name + ".json"), {"schema_version": 1, "run_id": run.name,
                    "run_dir": str(run), "status": "complete", "result": {"candidate": str(run / "candidate.json")}})
        monkeypatch.setattr(publisher.multilingual, "load_source_article", lambda *a: source)
        monkeypatch.setattr(publisher.multilingual, "translation_findings", lambda *a: [])
        monkeypatch.setattr(publisher, "legacy_article_ids", lambda *a: set())
    monkeypatch.setattr(publisher.pipeline, "_registry_inventory", lambda *a: [])
    monkeypatch.setattr(publisher.pipeline, "load_publication_reference_corpus", lambda *a: [])
    monkeypatch.setattr(publisher, "_run_prerender", lambda *a, **k: None)
    monkeypatch.setattr(publisher, "_run_feed", lambda *a, **k: None)
    monkeypatch.setattr(publisher, "_run_checked", lambda *a, **k: pytest.fail("G1 不可啟子程序"))
    monkeypatch.setattr(publisher, "_public_article_count", lambda *a: 1)
    seeds, calls, applies = [], [], []
    monkeypatch.setattr(publisher, "_seed_pending_translations", lambda *a: seeds.append(True) or [])
    def git(root, args, _input=None):
        calls.append(args)
        return "a" * 40 if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]) else ""
    for lane, owner, name in [("create", publisher.pipeline, "apply_approved_candidates"),
                              ("rewrite", publisher, "apply_rewrite_release"),
                              ("translation", publisher.multilingual, "apply_approved_translations")]:
        if not observe_apply:
            continue
        original = getattr(owner, name)
        def spy(*args, _lane=lane, _original=original, **kwargs):
            candidates = args[2] if _lane == "rewrite" else [args[3] if _lane == "translation" else {"articles": args[2]}]
            for candidate in candidates:
                for article in candidate["articles"]:
                    applies.append((_lane, article.get("id") or article.get("article_id"), article.get("locale")))
            if _lane == "translation":
                kwargs["source_loader"] = lambda *a: source
            return _original(*args, **kwargs)
        monkeypatch.setattr(owner, name, spy)
    return root, queue, state, run, git, calls, applies, seeds


def _g1_publish(fixture, phase, *, aggregate=False, exact=True, **kwargs):
    root, queue, state, run, git, *_ = fixture
    fn = publisher.publish_ready_all if aggregate else {
        "create": publisher.publish_ready_runs, "rewrite": publisher.publish_ready_rewrite_runs,
        "translation": publisher.publish_ready_translation_runs}[phase]
    return fn(root, queue, state, git=git, max_runs=kwargs.pop("max_runs", 1),
              exact_run_ids=[run.name] if exact else None, run_tests=False, release_gate=False, **kwargs)


def _g1_assert_artifact(fixture, phase):
    root, _, state, run, _, calls, applies, _ = fixture
    candidate = publisher._read_json(run / "candidate.json")
    article = candidate["articles"][0]
    identifier = article.get("id") or article["article_id"]
    assert applies == [(phase, identifier, article.get("locale"))]
    static = root / "app/web/static"
    pattern = {"create": "article-expansion-*.js", "rewrite": "article-rewrite-*.js", "translation": "article-locale-*.js"}[phase]
    outputs = list(static.glob(pattern))
    assert len(outputs) == 1
    body = outputs[0].read_text()
    assert article["bodySections"][0]["paragraphs"][0] in body
    assert (article["source_article_id"] if phase == "translation" else identifier) in body
    registry = static / ("article-locales.js" if phase == "translation" else "article-registry.js")
    assert outputs[0].name in registry.read_text()
    if phase == "translation":
        assert '"locale": "ja"' in body
    assert sum(command[0] == "commit" for command in calls) == 1
    assert not any(command[0] == "push" for command in calls)
    _write_json(run.parent / "g1-artifact-receipt.json", {
        "operations": applies,
        "candidate_sha256": hashlib.sha256((run / "candidate.json").read_bytes()).hexdigest(),
        "output_sha256": {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() for path in [*outputs, registry]},
        "ledger_sha256": hashlib.sha256((state / "ledger.json").read_bytes()).hexdigest(),
        "git_commands": calls,
    })


@pytest.mark.parametrize("phase", ["create", "rewrite", "translation"])
@pytest.mark.parametrize("aggregate", [False, True])
def test_g1_single_real_apply_and_artifacts(tmp_path, monkeypatch, phase, aggregate):
    fixture = _g1_fixture(tmp_path, monkeypatch, phase)
    result = _g1_publish(fixture, phase, aggregate=aggregate)
    assert result["status"] in {"ok", "PUBLISHED", "PUBLISHED_REWRITE", "PUBLISHED_TRANSLATION"}
    _g1_assert_artifact(fixture, phase)
    assert fixture[-1] == []


@pytest.mark.parametrize("phase", ["create", "rewrite", "translation"])
@pytest.mark.parametrize("shape", ["two", "five", "duplicate", "two-runs"])
def test_g1_excess_ready_set_zero_apply(tmp_path, monkeypatch, phase, shape):
    fixture = _g1_fixture(tmp_path, monkeypatch, phase)
    root, queue, state, run, _, calls, applies, seeds = fixture
    state_data = publisher._read_json(queue / "runs" / (run.name + ".json"))
    candidate = publisher._read_json(run / "candidate.json")
    review = publisher._read_json(run / "review.json")
    if shape != "two-runs":
        candidate["articles"] *= 5 if shape == "five" else 2
        if shape != "duplicate":
            candidate = json.loads(json.dumps(candidate))
            key = "id" if phase == "create" else "article_id"
            for index, article in enumerate(candidate["articles"]):
                article[key] += str(index)
        _write_json(run / "candidate.json", candidate)
    ready = [(state_data, candidate, review)]
    if phase == "rewrite":
        ready = [(state_data, candidate, review, publisher._read_json(run / "brief.json"))]
    elif phase == "translation":
        ready = [(state_data, publisher._read_json(run / "brief.json"), candidate, review)]
    if shape == "two-runs":
        ready.append(({**state_data, "run_id": "second-run"}, *ready[0][1:]))
    collector = {"create": "collect_ready_runs", "rewrite": "collect_ready_rewrite_runs", "translation": "collect_ready_translation_runs"}[phase]
    monkeypatch.setattr(publisher, collector, lambda *a, **k: ready)
    if phase == "rewrite":
        monkeypatch.setattr(publisher, "_filter_rewrite_runs_with_current_sources", lambda *a, **k: ready)
    before = _tree_bytes(root / "app")
    with pytest.raises(publisher.PublishBlocked, match="exact canary"):
        _g1_publish(fixture, phase)
    assert applies == seeds == []
    assert _tree_bytes(root / "app") == before
    assert not any(c[0] in {"commit", "push"} for c in calls)


@pytest.mark.parametrize("shape", ["two-ids", "three-lanes", "duplicate-id", "mode-conflict", "missing", "zero", "negative", "empty"])
def test_g1_aggregate_invalid_contract_zero_lane_calls(tmp_path, monkeypatch, shape):
    fixture = _g1_fixture(tmp_path, monkeypatch, "create")
    root, queue, state, run, git, calls, applies, seeds = fixture
    selected, maximum = [run.name], 1
    if shape in {"two-ids", "three-lanes"}:
        selected += ["other"] if shape == "two-ids" else ["rewrite", "translation"]
    elif shape == "duplicate-id":
        payload = publisher._read_json(queue / "runs" / (run.name + ".json"))
        _write_json(queue / "runs/duplicate.json", payload)
    elif shape == "mode-conflict":
        _write_json(run / "brief.json", {"run_id": run.name, "mode": "translate_existing"})
    elif shape == "missing":
        selected = ["missing"]
    elif shape == "empty":
        selected = []
    else:
        maximum = 0 if shape == "zero" else -1
    for name in ("publish_ready_runs", "publish_ready_rewrite_runs", "publish_ready_translation_runs"):
        monkeypatch.setattr(publisher, name, lambda *a, **k: pytest.fail("無效 aggregate 不可呼叫 lane"))
    with pytest.raises((publisher.PublishBlocked, ValueError)):
        publisher.publish_ready_all(root, queue, state, exact_run_ids=selected, max_runs=maximum, git=git)
    assert applies == seeds == []


@pytest.mark.parametrize("phase", ["create", "rewrite", "translation"])
@pytest.mark.parametrize("point", ["prepare", "commit"])
@pytest.mark.parametrize("drift", ["bytes", "articles"])
def test_g1_synchronized_drift_blocks_apply_or_commit(tmp_path, monkeypatch, phase, point, drift):
    """Event 握手保證另一程序在指定同步點完成改寫；無 sleep／時間競賽。"""
    import multiprocessing
    fixture = _g1_fixture(tmp_path, monkeypatch, phase)
    root, queue, state, run, _, calls, applies, _ = fixture
    frozen_candidate = publisher._read_json(run / "candidate.json")
    frozen_article = frozen_candidate["articles"][0]
    context = multiprocessing.get_context("fork")
    released, changed = context.Event(), context.Event()
    def mutate():
        released.wait()
        try:
            path = run / "candidate.json"
            if drift == "bytes":
                path.write_bytes(path.read_bytes() + b"\n")
            else:
                payload = publisher._read_json(path)
                payload["articles"] *= 2
                _write_json(path, payload)
        finally:
            changed.set()
    worker = context.Process(target=mutate)
    worker.start()
    def barrier():
        released.set()
        changed.wait()
        worker.join()
        assert worker.exitcode == 0
    if point == "prepare":
        original = publisher.MutationJournal.prepare
        def prepare(journal):
            # 與 production 的 prepare 相同釋鎖路徑，來源修改完成後才回到 apply。
            journal.isolated = True
            original(journal)
            barrier()
        monkeypatch.setattr(publisher.MutationJournal, "prepare", prepare)
    else:
        monkeypatch.setattr(publisher, "_run_feed", lambda *a: barrier())
    # 保留 runtime lease 與 journal；unwrap recovery 僅讓拒絕的原始原因可觀察。
    public = {"create": publisher.publish_ready_runs, "rewrite": publisher.publish_ready_rewrite_runs,
              "translation": publisher.publish_ready_translation_runs}[phase]
    lane = public.__wrapped__.__wrapped__
    try:
        with pytest.raises(publisher.PublishBlocked, match="drift"):
            lane(root, queue, state, exact_run_ids=[run.name], max_runs=1, git=fixture[4], run_tests=False, release_gate=False)
    finally:
        released.set()
        worker.join()
        assert worker.exitcode == 0
    assert len(applies) == (0 if point == "prepare" else 1)
    assert not any(c[0] in {"commit", "push"} for c in calls)
    if point == "commit":
        pattern = {"create": "article-expansion-*.js", "rewrite": "article-rewrite-*.js", "translation": "article-locale-*.js"}[phase]
        outputs = list((root / "app/web/static").glob(pattern))
        assert len(outputs) == 1
        body = outputs[0].read_text()
        identifier = frozen_article.get("id") or frozen_article["article_id"]
        assert applies == [(phase, identifier, frozen_article.get("locale"))]
        assert frozen_article["bodySections"][0]["paragraphs"][0] in body
        public_id = frozen_article["source_article_id"] if phase == "translation" else identifier
        assert public_id in body
        _write_json(run.parent / "g1-drift-receipt.json", {
            "frozen_candidate_sha256": hashlib.sha256(publisher.pipeline.compact_json_bytes(frozen_candidate)).hexdigest(),
            "drifted_candidate_sha256": hashlib.sha256((run / "candidate.json").read_bytes()).hexdigest(),
            "actual_operations": applies, "commit_or_push": [],
            "output_sha256": hashlib.sha256(outputs[0].read_bytes()).hexdigest(),
        })


def test_g1_same_article_second_apply_is_not_deduplicated(tmp_path, monkeypatch):
    fixture = _g1_fixture(tmp_path, monkeypatch, "create")
    original = publisher.MutationJournal.capture_article_apply
    def duplicate(journal, mutation):
        result = original(journal, mutation)
        original(journal, mutation)
        return result
    monkeypatch.setattr(publisher.MutationJournal, "capture_article_apply", duplicate)
    result = _g1_publish(fixture, "create")
    assert result["status"] == "failed_recovered"
    assert len(fixture[6]) == 1
    assert not any(c[0] in {"commit", "push"} for c in fixture[5])


@pytest.mark.parametrize("count", [1, 2])
def test_g1_exact_fresh_ja_real_apply_or_reject(tmp_path, monkeypatch, count):
    fixture = _g1_fixture(tmp_path, monkeypatch, "translation")
    root, queue, state, run, git, *_ = fixture
    candidate = publisher._read_json(run / "candidate.json")
    if count == 2:
        candidate["articles"] *= 2
        _write_json(run / "candidate.json", candidate)
    # 既有 fresh-JA 函式無 git 注入參數；只綁原公開 lane 的 Git seam。
    original = publisher.publish_ready_translation_runs
    monkeypatch.setattr(publisher, "publish_ready_translation_runs", lambda *a, **k: original(*a, **k, git=git))
    if count == 1:
        result = publisher.publish_exact_fresh_ja_translation_run(root, queue, state, run.name, run_tests=False, release_gate=False)
        assert result["status"] == "PUBLISHED_TRANSLATION"
        _g1_assert_artifact(fixture, "translation")
    else:
        with pytest.raises(publisher.PublishBlocked):
            publisher.publish_exact_fresh_ja_translation_run(root, queue, state, run.name, run_tests=False, release_gate=False)
        assert fixture[6] == []


def test_g1_nonexact_batch_keeps_multiple_real_applies(tmp_path, monkeypatch):
    fixture = _g1_fixture(tmp_path, monkeypatch, "create")
    root, queue, state, run, *_ = fixture
    article = make_publishable_article("AUTO-002")
    # 使用不同 run／id／slug，保留正常批次的兩次正式 apply。
    _write_run(queue, run.parent / "g1-second", article)
    monkeypatch.setattr(publisher, "_run_checked", lambda *_a, **_k: None)
    result = _g1_publish(fixture, "create", exact=False, max_runs=2, push=True)
    assert result["status"] == "PUBLISHED"
    assert len(fixture[6]) == 2
    assert len(list((root / "app/web/static").glob("article-expansion-*.js"))) == 2


def _p1_batch_fixture(tmp_path, monkeypatch, count):
    fixture = _g1_fixture(tmp_path, monkeypatch, "create")
    root, queue, state, run, original_git, *_ = fixture
    for index in range(1, count):
        article_id = f"AUTO-{index + 1:03d}"
        article = make_publishable_article(article_id)
        for section in article["bodySections"]:
            section["paragraphs"] = [
                paragraph.replace("再核對一項具體資料", f"為{article_id}再核對一項具體資料")
                for paragraph in section["paragraphs"]
            ]
        _write_run(queue, run.parent / f"g1-batch-{index:02d}", article)
    assert len(publisher.collect_ready_runs(queue, state, limit=count, repo_root=root)) == count
    def git(repo, args, _input=None):
        if args[:2] == ["ls-files", "-co"]:
            return "\0".join(str(path.relative_to(repo)) for path in repo.rglob("*") if path.is_file()) + "\0"
        return original_git(repo, args, _input)
    return (*fixture[:4], git, *fixture[5:])


@pytest.mark.parametrize("count", [2, 10])
def test_p1_batch_one_snapshot_release_and_ledger(tmp_path, monkeypatch, count):
    fixture = _p1_batch_fixture(tmp_path, monkeypatch, count)
    root, queue, state, _, git, calls, applies, _ = fixture
    gates = []
    snapshot_steps = []
    original_fixture_sync = publisher._sync_web_test_release_fixture
    def fixture_sync(*args, **kwargs):
        snapshot_steps.append("fixture")
        return original_fixture_sync(*args, **kwargs)
    monkeypatch.setattr(publisher, "_sync_web_test_release_fixture", fixture_sync)
    monkeypatch.setattr(publisher, "_run_prerender",
                        lambda *_a, **_k: snapshot_steps.append("prerender"))
    monkeypatch.setattr(publisher, "_run_feed",
                        lambda *_a, **_k: snapshot_steps.append("feed"))
    monkeypatch.setattr(publisher, "_run_checked", lambda _root, command, **_k: gates.append(command))
    result = publisher.publish_ready_runs(root, queue, state, git=git, max_runs=count,
                                          push=True, run_tests=True, release_gate=False,
                                          seed_translations=False)
    assert result["status"] == "PUBLISHED"
    assert len(result["run_ids"]) == count == len(applies)
    assert snapshot_steps == ["fixture", "prerender", "feed"]
    assert gates == [publisher.PREFLIGHT_TEST_COMMAND, publisher.TEST_COMMAND,
                     [*publisher.PROJECT_PYTHON_COMMAND, "scripts/verify_host_canonical.py"]]
    assert len(list((root / "app/web/static").glob("article-expansion-*.js"))) == count
    ledger = publisher._load_ledger(state)["published_runs"]
    assert len(ledger) == count
    assert {entry["run_id"] for entry in ledger} == set(result["run_ids"])
    assert {entry["commit_sha"] for entry in ledger} == {result["commit_sha"]}
    assert {entry["version"] for entry in ledger} == {result["version"]}
    assert [command[0] for command in calls].count("commit") == 1
    assert [command[:2] for command in calls].count(["tag", "-a"]) == 1
    assert publisher.release_git_plan(result["version"])["push"] == [
        "push", "--atomic", "origin", "HEAD:main", f"v{result['version']}"]
    assert sum(command[0] == "push" for command in calls) == 1


def test_p1_batch_late_canonical_timeout_rolls_back_and_retries(tmp_path, monkeypatch):
    fixture = _p1_batch_fixture(tmp_path, monkeypatch, 2)
    root, queue, state, _, git, calls, applies, _ = fixture
    before = _tree_bytes(root / "app")
    gates = []

    def timed_out(_root, command, **_kwargs):
        gates.append(command)
        if command[-1] == "scripts/verify_host_canonical.py":
            raise TimeoutError("synthetic late canonical read timeout")

    monkeypatch.setattr(publisher, "_run_checked", timed_out)
    result = publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                          push=True, run_tests=True, release_gate=False,
                                          seed_translations=False)
    assert result["status"] == "failed_recovered"
    assert gates == [publisher.PREFLIGHT_TEST_COMMAND, publisher.TEST_COMMAND,
                     [*publisher.PROJECT_PYTHON_COMMAND, "scripts/verify_host_canonical.py"]]
    assert len(applies) == 2
    assert publisher._load_ledger(state)["published_runs"] == []
    assert _tree_bytes(root / "app") == before
    assert not any(command[0] in {"commit", "tag", "push"} for command in calls)
    failure = publisher._read_json(Path(result["evidence"]))
    assert failure["repo_recovered"] is True
    assert set(failure["run_ids"]) == {"g1-create", "g1-batch-01"}
    assert publisher.collect_ready_runs(queue, state, limit=2, repo_root=root) == []
    for run_id in failure["run_ids"]:
        retry_path = publisher._retry_path(state, "create", run_id)
        retry_record = publisher._read_json(retry_path)
        assert retry_record["eligibility"] == "deferred"
        assert retry_record["candidate_preserved"] is True
        retry_record["next_eligible_at"] = "2000-01-01T00:00:00+08:00"
        _write_json(retry_path, retry_record)
    monkeypatch.setattr(publisher, "_run_checked", lambda *_a, **_k: None)
    retry = publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                         push=True, run_tests=True, release_gate=False,
                                         seed_translations=False)
    assert retry["status"] == "PUBLISHED"
    assert len(publisher._load_ledger(state)["published_runs"]) == 2


@pytest.mark.parametrize("fault", ["second_apply", "policy", "prerender", "feed", "quick", "full", "canonical", "commit", "tag"])
def test_p1_batch_fault_has_no_partial_ledger_or_repo(tmp_path, monkeypatch, fault):
    fixture = _p1_batch_fixture(tmp_path, monkeypatch, 2)
    root, queue, state, _, base_git, calls, applies, _ = fixture
    before = _tree_bytes(root / "app")
    original_apply = publisher.pipeline.apply_approved_candidates

    def apply(*args, **kwargs):
        if len(applies) == 1 and fault in {"second_apply", "policy"}:
            if fault == "policy":
                raise publisher.PolicyRejected([{"article_id": args[2][0]["id"],
                                                 "code": "test_required_policy", "severity": "required"}])
            raise RuntimeError("synthetic second apply failure")
        return original_apply(*args, **kwargs)

    monkeypatch.setattr(publisher.pipeline, "apply_approved_candidates", apply)
    for name in ("prerender", "feed"):
        if fault == name:
            monkeypatch.setattr(publisher, f"_run_{name}",
                                lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("synthetic build failure")))

    def checked(_root, command, **_kwargs):
        if (fault == "quick" and command == publisher.PREFLIGHT_TEST_COMMAND
            or fault == "full" and command == publisher.TEST_COMMAND
            or fault == "canonical" and command[-1] == "scripts/verify_host_canonical.py"):
            raise TimeoutError(f"synthetic {fault} failure")

    monkeypatch.setattr(publisher, "_run_checked", checked)

    def git(repo, args, _input=None):
        if (fault == "commit" and args[0] == "commit"
            or fault == "tag" and args[:2] == ["tag", "-a"]):
            calls.append(args)
            raise RuntimeError(f"synthetic {fault} failure")
        return base_git(repo, args, _input)

    result = publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                          push=True, run_tests=True,
                                          release_gate=False, seed_translations=False)
    assert result["status"] == ("policy_rejected" if fault == "policy" else "failed_recovered")
    assert publisher._load_ledger(state)["published_runs"] == []
    assert _tree_bytes(root / "app") == before
    assert not any(command[0] == "push" for command in calls)
    if fault in {"second_apply", "policy", "prerender", "feed", "quick", "full", "canonical"}:
        assert not any(command[0] in {"commit", "tag"} for command in calls)
    assert publisher._read_json(Path(result["evidence"]))["repo_recovered"] is True


@pytest.mark.parametrize("count", [2, 10])
def test_p1_batch_local_serial_comparison(tmp_path, monkeypatch, count):
    measurements = {}
    for mode in ("serial", "batch"):
        location = tmp_path / mode
        location.mkdir()
        fixture = _p1_batch_fixture(location, monkeypatch, count)
        root, queue, state, _, git, _, _, _ = fixture
        gates = []
        monkeypatch.setattr(publisher, "_run_checked",
                            lambda _root, command, **_k: gates.append(command))
        start = time.monotonic()
        for _ in range(count if mode == "serial" else 1):
            result = publisher.publish_ready_runs(root, queue, state, git=git,
                                                  max_runs=1 if mode == "serial" else count,
                                                  push=True, run_tests=True, release_gate=False,
                                                  seed_translations=False)
            assert result["status"] == "PUBLISHED"
        elapsed = time.monotonic() - start
        assert len(publisher._load_ledger(state)["published_runs"]) == count
        quick = gates.count(publisher.PREFLIGHT_TEST_COMMAND)
        full = gates.count(publisher.TEST_COMMAND)
        assert (quick, full) == ((count, count) if mode == "serial" else (1, 1))
        measurements[mode] = {"seconds": round(elapsed, 3), "quick": quick, "full": full}
    print(f"P1 local N={count} same fixtures/env; gate commands stubbed: {measurements}")


@pytest.mark.parametrize("fault", ["ledger", "seed", "evidence"])
def test_p1_batch_postpush_handoff_requires_reconciliation(tmp_path, monkeypatch, fault):
    fixture = _p1_batch_fixture(tmp_path, monkeypatch, 2)
    root, queue, state, _, git, calls, applies, _ = fixture
    monkeypatch.setattr(publisher, "_run_checked", lambda *_a, **_k: None)
    if fault == "seed":
        seed_calls = []
        def seed(*_args):
            seed_calls.append(_args)
            if len(seed_calls) == 2:
                assert _args[-1] is True
                raise OSError("synthetic translation seed failure")
            return []
        monkeypatch.setattr(publisher, "_seed_pending_translations", seed)
    original_write = publisher._atomic_write_json
    def write(path, payload):
        if (fault == "ledger" and path == publisher._ledger_path(state)
            or fault == "evidence" and path.name == "publish-evidence.json"):
            raise OSError(f"synthetic {fault} write failure")
        original_write(path, payload)
    monkeypatch.setattr(publisher, "_atomic_write_json", write)
    with pytest.raises(publisher.PushOutcomeUnknown):
        publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                     push=True, run_tests=True, release_gate=False)
    control = publisher._read_json(publisher._unresolved_push_path(state))
    assert control["run_ids"] == ["g1-batch-01", "g1-create"]
    assert len(applies) == 2
    assert sum(command[0] == "push" for command in calls) == 1
    assert len(publisher._load_ledger(state)["published_runs"]) == (0 if fault == "ledger" else 2)
    assert not list((state / "retry").rglob("*.json"))
    with pytest.raises(publisher.PublishBlocked, match="unresolved push"):
        publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                     push=True, run_tests=True, release_gate=False)
    assert sum(command[0] == "push" for command in calls) == 1


@pytest.mark.parametrize("target", ["ledger", "evidence"])
def test_p1_batch_atomic_handoff_write_failure_keeps_json_readable(tmp_path, monkeypatch, target):
    fixture = _p1_batch_fixture(tmp_path, monkeypatch, 2)
    root, queue, state, _, git, calls, _, _ = fixture
    monkeypatch.setattr(publisher, "_run_checked", lambda *_a, **_k: None)
    destination = (publisher._ledger_path(state) if target == "ledger"
                   else state / "evidence" / "publish-0.3.1" / "publish-evidence.json")
    original_replace = publisher.os.replace
    def replace(source, dest):
        if Path(dest) == destination:
            raise OSError(f"synthetic interrupted {target} replace")
        return original_replace(source, dest)
    monkeypatch.setattr(publisher.os, "replace", replace)
    with pytest.raises(publisher.PushOutcomeUnknown):
        publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                     push=True, run_tests=True, release_gate=False,
                                     seed_translations=False)
    assert publisher._unresolved_push_path(state).is_file()
    assert len(publisher._load_ledger(state)["published_runs"]) == (0 if target == "ledger" else 2)
    if target == "evidence":
        assert not destination.exists()
    else:
        assert publisher._load_ledger(state)["published_runs"] == []
    assert sum(command[0] == "push" for command in calls) == 1


def test_p1_single_run_keeps_existing_handoff_writer(tmp_path, monkeypatch):
    fixture = _g1_fixture(tmp_path, monkeypatch, "create")
    root, queue, state, _, git, _, _, _ = fixture
    original_atomic = publisher._atomic_write_json
    def atomic(path, payload):
        if path == publisher._ledger_path(state) or path.name == "publish-evidence.json":
            pytest.fail("單篇不得改走批次帳證寫法")
        original_atomic(path, payload)
    monkeypatch.setattr(publisher, "_atomic_write_json", atomic)
    result = publisher.publish_ready_runs(root, queue, state, git=git, max_runs=1,
                                          run_tests=False, release_gate=False,
                                          seed_translations=False)
    assert result["status"] == "PUBLISHED"


@pytest.mark.parametrize("target", ["ledger", "evidence"])
def test_p1_batch_direct_truncated_write_cannot_corrupt_handoff(tmp_path, monkeypatch, target):
    fixture = _p1_batch_fixture(tmp_path, monkeypatch, 2)
    root, queue, state, _, git, _, _, _ = fixture
    monkeypatch.setattr(publisher, "_run_checked", lambda *_a, **_k: None)
    original_write_bytes = Path.write_bytes
    attempted = []
    def write_bytes(path, data):
        if (target == "ledger" and path == publisher._ledger_path(state)
            or target == "evidence" and path.name == "publish-evidence.json"):
            attempted.append(path)
            original_write_bytes(path, b"{")
            raise OSError("synthetic truncated direct write")
        return original_write_bytes(path, data)
    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    result = publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                          push=True, run_tests=True, release_gate=False,
                                          seed_translations=False)
    assert result["status"] == "PUBLISHED"
    assert attempted == []
    assert len(publisher._load_ledger(state)["published_runs"]) == 2
    assert publisher._read_json(state / "evidence" / f"publish-{result['version']}" / "publish-evidence.json") == result


def test_p1_batch_translation_seed_progress_uses_atomic_ledger(tmp_path, monkeypatch):
    state = tmp_path / "state"
    ledger = publisher._load_ledger(state)
    ledger["published_runs"] = [
        {"run_id": f"batch-{index}", "article_ids": [f"AUTO-{index:03d}"],
         "translation_seed_status": "pending"}
        for index in (1, 2)
    ]
    _write_json(publisher._ledger_path(state), ledger)
    monkeypatch.setattr(publisher.multilingual, "enqueue_article_translations",
                        lambda _repo, _queue, *, source_run_id, article_id, lane, atomic_brief=False, publisher_state_root=None, publisher_journal=None:
                        [{"run_id": f"i18n-{source_run_id}"}])
    original_write_bytes = Path.write_bytes
    def write_bytes(path, data):
        if path == publisher._ledger_path(state):
            pytest.fail("批次翻譯進度不得直接截寫 ledger")
        return original_write_bytes(path, data)
    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    seeded = publisher._seed_pending_translations(tmp_path, tmp_path / "queue", state, True)
    assert seeded == ["i18n-batch-1", "i18n-batch-2"]
    assert [item["translation_seed_status"] for item in publisher._load_ledger(state)["published_runs"]] == ["seeded", "seeded"]


def test_p1_batch_preselection_seed_cannot_truncate_ledger(tmp_path, monkeypatch):
    real_seed = publisher._seed_pending_translations
    fixture = _p1_batch_fixture(tmp_path, monkeypatch, 2)
    root, queue, state, _, git, _, _, _ = fixture
    ledger = publisher._load_ledger(state)
    ledger["published_runs"].append({"run_id": "older-source", "article_ids": ["OLDER-001"],
                                     "translation_seed_status": "pending"})
    _write_json(publisher._ledger_path(state), ledger)
    monkeypatch.setattr(publisher, "_seed_pending_translations", real_seed)
    monkeypatch.setattr(publisher.multilingual, "enqueue_article_translations",
                        lambda *_a, **_k: [])
    monkeypatch.setattr(publisher, "_run_checked", lambda *_a, **_k: None)
    original_write_bytes = Path.write_bytes
    def truncate(path, data):
        if path == publisher._ledger_path(state):
            original_write_bytes(path, b"{")
            raise OSError("synthetic preselection seed truncation")
        return original_write_bytes(path, data)
    monkeypatch.setattr(Path, "write_bytes", truncate)
    result = publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                          push=True, run_tests=False, release_gate=False)
    assert result["status"] == "PUBLISHED"
    assert len(publisher._load_ledger(state)["published_runs"]) == 3


def test_p1_batch_no_push_fails_closed_before_directory_fsync_ghost(tmp_path, monkeypatch):
    fixture = _p1_batch_fixture(tmp_path, monkeypatch, 2)
    root, queue, state, _, git, calls, applies, _ = fixture
    original_open, original_fsync = publisher.os.open, publisher.os.fsync
    directory_fds = set()
    faulted = []
    def open_directory(path, flags, *args, **kwargs):
        fd = original_open(path, flags, *args, **kwargs)
        if Path(path) == state:
            directory_fds.add(fd)
        return fd
    def fsync(fd):
        if fd in directory_fds and not faulted:
            faulted.append(True)
            raise OSError("synthetic directory fsync after ledger replace")
        return original_fsync(fd)
    monkeypatch.setattr(publisher.os, "open", open_directory)
    monkeypatch.setattr(publisher.os, "fsync", fsync)
    with pytest.raises(publisher.PublishBlocked, match="batch.*push"):
        publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                     push=False, run_tests=False, release_gate=False,
                                     seed_translations=False)
    assert faulted == []
    assert applies == []
    assert publisher._load_ledger(state)["published_runs"] == []
    assert not any(command[0] in {"commit", "tag", "push"} for command in calls)


@pytest.mark.parametrize(
    ("directory_fsync_failures", "crash_before_cleanup"),
    [(1, False), (2, False), (1, True)],
)
def test_p1_batch_pre_push_control_fsync_failure_recovers_real_git(
    tmp_path, monkeypatch, directory_fsync_failures, crash_before_cleanup
):
    repo, queue, state, _ = _init_recovery_repo(tmp_path)
    version = "0.3.59"
    for relative, content in (
        ("tests/test_web.py", "# 測試基線\n"),
        ("pyproject.toml", f'[project]\nversion = "{version}"\n'),
        ("package.json", json.dumps({"version": version}) + "\n"),
        ("CHANGELOG.md", "# 更新紀錄\n"),
    ):
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "publisher baseline"], cwd=repo, check=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=repo, check=True)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=repo, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=repo, check=True)
    base = publisher.run_git(repo, ["rev-parse", "HEAD"])
    plan = publisher.ReleaseNamespacePlan(version, version, f"v{version}", (), (), ())
    monkeypatch.setattr(publisher, "_validate_formal_runtime", lambda *_args: None)
    monkeypatch.setattr(publisher, "_run_checked", lambda *_args, **_kwargs: None)
    original_write = publisher._atomic_write_json
    original_fsync = publisher.os.fsync
    original_open = publisher.os.open
    original_close = publisher.os.close
    injected = []
    push_calls = []
    state_fds = set()
    armed = []

    def open_directory(path, flags, *args, **kwargs):
        fd = original_open(path, flags, *args, **kwargs)
        if Path(path) == state:
            state_fds.add(fd)
        return fd

    def close_directory(fd):
        state_fds.discard(fd)
        return original_close(fd)

    def fsync(fd):
        if armed and fd in state_fds and len(injected) < directory_fsync_failures:
            injected.append(True)
            raise OSError("injected control directory fsync after replace")
        return original_fsync(fd)

    def write_with_directory_fault(path, payload):
        if Path(path) != publisher._unresolved_push_path(state):
            return original_write(path, payload)
        armed.append(True)
        return original_write(path, payload)

    def real_git(root, args, input_text=None):
        if args[:2] == ["push", "--atomic"]:
            push_calls.append(args)
        return publisher.run_git(root, args, input_text)

    monkeypatch.setattr(publisher, "_atomic_write_json", write_with_directory_fault)
    monkeypatch.setattr(publisher.os, "open", open_directory)
    monkeypatch.setattr(publisher.os, "close", close_directory)
    monkeypatch.setattr(publisher.os, "fsync", fsync)
    original_unlink = Path.unlink
    if crash_before_cleanup:
        def crash_on_control_unlink(path, *args, **kwargs):
            if path == publisher._unresolved_push_path(state):
                raise SystemExit("injected crash after rollback and retry")
            return original_unlink(path, *args, **kwargs)
        monkeypatch.setattr(Path, "unlink", crash_on_control_unlink)

    @publisher._recoverable_publish("create", "published")
    def publish(repo_root, _queue_root, state_root, *, git=publisher.run_git,
                _transaction_base_sha=None, _mutation_journal=None):
        journal = _mutation_journal
        journal.begin()
        journal.select_runs(["batch-one", "batch-two"])
        journal.capture(lambda: (repo_root / "app/web/owned.txt").write_text("batch\n"))
        publisher._stage_commit_tag_push(
            repo_root, version, git, namespace_plan=plan, push=True, release_gate=False,
            state_root=state_root, phase="create", run_ids=["batch-one", "batch-two"],
            outcome_evidence_dir=state_root / "evidence" / f"publish-{version}",
            mutation_journal=journal,
        )
        raise AssertionError("push 前故障不可到達發布完成")

    if crash_before_cleanup:
        with pytest.raises(SystemExit, match="injected crash after rollback and retry"):
            publish(repo, queue, state, git=real_git)
        monkeypatch.setattr(Path, "unlink", original_unlink)
        assert publisher._unresolved_push_path(state).is_file()
        @publisher._recoverable_publish("create", "published")
        def resume(_repo_root, _queue_root, _state_root, *, git=publisher.run_git,
                   _transaction_base_sha=None, _mutation_journal=None):
            return {"status": "idle", "published": 0}
        publisher.run_git(remote, ["tag", f"v{version}", base])
        with pytest.raises(publisher.PublishBlocked, match="local or remote Git identity differs"):
            resume(repo, queue, state, git=real_git)
        assert publisher._unresolved_push_path(state).is_file()
        publisher.run_git(remote, ["tag", "-d", f"v{version}"])
        assert resume(repo, queue, state, git=real_git)["status"] == "idle"
    elif directory_fsync_failures == 1:
        result = publish(repo, queue, state, git=real_git)
        assert result["status"] == "failed_recovered"
    else:
        with pytest.raises(publisher.PublishBlocked, match="pre-push control cleanup failed after rollback"):
            publish(repo, queue, state, git=real_git)
    assert len(injected) == directory_fsync_failures
    assert push_calls == []
    failure = json.loads(next((state / "evidence").glob("failed-create-*/failure.json")).read_text(encoding="utf-8"))
    assert failure["failed_head"] != base
    assert failure["removed_local_tags"] == [f"v{version}"]
    assert failure["repo_recovered"] is True
    assert publisher.run_git(repo, ["rev-parse", "HEAD"]) == base
    assert publisher.run_git(remote, ["rev-parse", "refs/heads/main"]) == base
    assert publisher.run_git(repo, ["tag", "--list", f"v{version}"]) == ""
    assert publisher.run_git(remote, ["tag", "--list", f"v{version}"]) == ""
    assert not publisher._unresolved_push_path(state).exists()
    assert sorted(path.name for path in (state / "retry/create").glob("*.json")) == ["batch-one.json", "batch-two.json"]


def test_p1_batch_rollback_failure_preserves_pending_evidence(tmp_path, monkeypatch):
    fixture = _p1_batch_fixture(tmp_path, monkeypatch, 2)
    root, queue, state, _, base_git, calls, _, _ = fixture
    monkeypatch.setattr(publisher, "_run_checked", lambda *_a, **_k: None)
    head = ["a" * 40]
    def git(repo, args, _input=None):
        if args == ["rev-parse", "HEAD"]:
            return head[0]
        if args[0] == "commit":
            head[0] = "c" * 40
        if args[:2] == ["tag", "-a"]:
            calls.append(args)
            raise RuntimeError("synthetic tag failure")
        if args[0] == "update-ref":
            calls.append(args)
            raise OSError("synthetic rollback ref failure")
        return base_git(repo, args, _input)
    with pytest.raises(OSError, match="synthetic rollback ref failure"):
        publisher.publish_ready_runs(root, queue, state, git=git, max_runs=2,
                                     push=True, run_tests=False, release_gate=False,
                                     seed_translations=False)
    attempts = list((state / "evidence").glob("failed-create-*/failure-attempt.json"))
    assert len(attempts) == 1
    assert publisher._read_json(attempts[0])["run_ids"] == ["g1-batch-01", "g1-create"]
    result = publisher._read_json(attempts[0].with_name("recovery-result.json"))
    assert result["steps"][-1]["step"] == "update-ref"
    assert result["steps"][-1]["status"] == "failed"
    assert not attempts[0].with_name("failure.json").exists()
    assert publisher._load_ledger(state)["published_runs"] == []
    assert head[0] == "c" * 40
    assert not any(command[0] == "push" for command in calls)


@pytest.mark.parametrize("intent", ["--exact-run-id", "--exact-fresh-ja-run-id"])
@pytest.mark.parametrize("partial", [False, True])
def test_g1_main_exact_requires_complete_existing_contract(tmp_path, monkeypatch, intent, partial):
    argv = ["publisher", "--repo-root", str(tmp_path), "--queue-root", str(tmp_path / "queue"), intent, "g1-run", "--max-runs", "1"]
    if partial:
        argv += ["--expected-repo-root", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(publisher, "_validate_formal_runtime", lambda *a: {})
    monkeypatch.setattr(publisher, "_trim_configured_launchd_logs", lambda: None)
    monkeypatch.setattr(publisher, "_isolated_transaction_worktree", lambda *a, **k: pytest.fail("缺契約不可進交易"))
    with pytest.raises(SystemExit, match="complete deployment contract"):
        publisher.main()


@pytest.mark.parametrize("flags", [
    ["--batch-new", "--push", "--max-runs", "1"],
    ["--batch-new", "--push", "--max-runs", "11"],
    ["--batch-new", "--push", "--max-runs", "2", "--new-only"],
    ["--batch-new", "--push", "--max-runs", "2", "--skip-tests"],
    ["--push", "--max-runs", "10", "--new-only"],
    ["--push", "--max-runs", "11", "--include-rewrites", "--skip-tests", "--skip-release-gate"],
])
def test_p1_batch_cli_rejects_unbounded_or_bypass_before_runtime(tmp_path, monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", ["publisher", "--queue-root", str(tmp_path / "queue"), *flags])
    monkeypatch.setattr(publisher, "_validate_formal_runtime",
                        lambda *_a: pytest.fail("無效批次不可讀 runtime"))
    with pytest.raises(SystemExit, match="batch NEW|multi-run NEW"):
        publisher.main()


def test_p1_aggregate_direct_multi_run_push_rejects_before_selection(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher, "_exact_publish_lane",
                        lambda *_args, **_kwargs: pytest.fail("聚合多筆 push 不得進選取"))
    with pytest.raises(publisher.PublishBlocked, match="multi-run aggregate push"):
        publisher.publish_ready_all(tmp_path, tmp_path / "queue", tmp_path / "state",
                                    max_runs=11, push=True, run_tests=False,
                                    release_gate=False)


def test_p1_batch_guard_rechecks_stop_day_and_existing_daily_limit(tmp_path, monkeypatch):
    day = publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat()
    usage = []
    monkeypatch.setattr(publisher, "_continuous_daily_usage",
                        lambda _queue, _state, selected_day: (usage.append(selected_day) or 291, None))
    monkeypatch.setattr(publisher, "_continuous_preexisting_stop", lambda *_args: None)
    publisher._batch_new_guard(tmp_path / "queue", tmp_path / "state", day, 9)
    assert usage == [day]
    with pytest.raises(publisher.PublishBlocked, match="daily article limit"):
        publisher._batch_new_guard(tmp_path / "queue", tmp_path / "state", day, 10)
    monkeypatch.setattr(publisher, "_continuous_preexisting_stop",
                        lambda *_args: {"status": "OPERATOR_REQUIRED"})
    with pytest.raises(publisher.PublishBlocked, match="stopped"):
        publisher._batch_new_guard(tmp_path / "queue", tmp_path / "state", day, 1)
    with pytest.raises(publisher.PublishBlocked, match="day rolled over"):
        publisher._batch_new_guard(tmp_path / "queue", tmp_path / "state", "2000-01-01", 1)


def test_p1_batch_quota_rejects_before_mutating_collector(tmp_path, monkeypatch):
    root, queue, state, _, git, _, _, _ = _p1_batch_fixture(tmp_path, monkeypatch, 2)
    day = publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat()
    monkeypatch.setattr(publisher, "_continuous_daily_usage", lambda *_args: (291, None))
    monkeypatch.setattr(publisher, "_continuous_preexisting_stop", lambda *_args: None)
    monkeypatch.setattr(publisher, "collect_ready_runs",
                        lambda *_args, **_kwargs: pytest.fail("額度不足不得先掃描並改寫題庫"))
    with pytest.raises(publisher.PublishBlocked, match="daily article limit"):
        publisher.publish_ready_runs(root, queue, state, git=git, max_runs=10,
                                     push=True, run_tests=True, release_gate=True,
                                     batch_day=day)


@pytest.mark.parametrize("selection", ["create", "rewrite", "translation", "all", "ambiguous"])
def test_g1_three_qualified_lanes_dispatch_one_or_reject(tmp_path, monkeypatch, selection):
    chosen = selection if selection in {"create", "rewrite", "translation"} else "create"
    phases = [p for p in ("create", "rewrite", "translation") if p != chosen] + [chosen]
    fixtures = {}
    for phase in phases:
        folder = tmp_path / phase
        folder.mkdir()
        fixtures[phase] = _g1_fixture(folder, monkeypatch, phase, observe_apply=phase == chosen)
    fixture = fixtures[chosen]
    root, queue, state, run, git, calls, applies, seeds = fixture
    for phase, item in fixtures.items():
        if phase != chosen:
            source_state = item[1] / "runs" / (item[3].name + ".json")
            _write_json(queue / "runs" / source_state.name, publisher._read_json(source_state))
    # 三個實體 queue run 均經原 collector 證明可選；不以三個字串代替合格資料。
    ready = {
        "create": publisher.collect_ready_runs(queue, state, repo_root=root, exact_run_ids=[fixtures["create"][3].name]),
        "rewrite": publisher.collect_ready_rewrite_runs(queue, state, repo_root=root, exact_run_ids=[fixtures["rewrite"][3].name], allowed_article_ids={"LEGACY-001"}),
        "translation": publisher.collect_ready_translation_runs(root, queue, state, exact_run_ids=[fixtures["translation"][3].name]),
    }
    assert {phase: len(items) for phase, items in ready.items()} == {"create": 1, "rewrite": 1, "translation": 1}
    if selection == "ambiguous":
        other = fixtures["translation"][3]
        for filename in ("candidate.json", "review.json", "brief.json"):
            payload = publisher._read_json(other / filename)
            payload["run_id"] = run.name
            _write_json(other / filename, payload)
        path = queue / "runs" / (other.name + ".json")
        payload = publisher._read_json(path)
        payload["run_id"] = run.name
        _write_json(path, payload)
    if selection in {"all", "ambiguous"}:
        selected = [f[3].name for f in fixtures.values()] if selection == "all" else [run.name]
        with pytest.raises(publisher.PublishBlocked):
            publisher.publish_ready_all(root, queue, state, exact_run_ids=selected, max_runs=1, git=git)
        assert applies == seeds == []
        assert not any(c[0] in {"commit", "push"} for c in calls)
    else:
        lane_calls = []
        for phase, name in [("create", "publish_ready_runs"), ("rewrite", "publish_ready_rewrite_runs"), ("translation", "publish_ready_translation_runs")]:
            original = getattr(publisher, name)
            def lane(*a, _phase=phase, _original=original, **k):
                lane_calls.append(_phase)
                return _original(*a, **k)
            monkeypatch.setattr(publisher, name, lane)
        result = _g1_publish(fixture, chosen, aggregate=True)
        assert result["status"] == "ok"
        assert lane_calls == [chosen]
        _g1_assert_artifact(fixture, chosen)
        assert seeds == []


@pytest.mark.parametrize("phase", ["create", "rewrite", "translation"])
@pytest.mark.parametrize("maximum", [0, -1, 2])
def test_g1_direct_lane_invalid_limit_zero_apply(tmp_path, monkeypatch, phase, maximum):
    fixture = _g1_fixture(tmp_path, monkeypatch, phase)
    with pytest.raises(publisher.PublishBlocked, match="max_runs"):
        _g1_publish(fixture, phase, max_runs=maximum)
    assert fixture[6] == []


def test_g1_memory_candidate_drift_is_rejected_before_apply(tmp_path, monkeypatch):
    fixture = _g1_fixture(tmp_path, monkeypatch, "create")
    original = publisher.MutationJournal.prepare
    def prepare(journal):
        original(journal)
        journal.selected_inputs[0][1]["articles"][0]["title"] = "記憶體候選遭修改"
    monkeypatch.setattr(publisher.MutationJournal, "prepare", prepare)
    result = _g1_publish(fixture, "create")
    assert result["status"] == "failed_recovered"
    assert fixture[6] == []


@pytest.mark.parametrize("phase,key", [("create", "quarantined_runs"), ("translation", "translation_deferred_runs")])
def test_g1_collector_rejection_records_existing_side_effects_without_apply(tmp_path, monkeypatch, phase, key):
    fixture = _g1_fixture(tmp_path, monkeypatch, phase)
    root, queue, state, run, _, calls, applies, seeds = fixture
    review = publisher._read_json(run / "review.json")
    review["articles"][0].update(verdict="REJECT", hard_failure=True, findings=[{"code": "AI_TEMPLATE_STYLE", "message": "測試退件"}])
    _write_json(run / "review.json", review)
    before = _tree_bytes(root / "app")
    with pytest.raises(publisher.PublishBlocked, match="one ready run"):
        _g1_publish(fixture, phase)
    ledger = publisher._load_ledger(state)
    assert ledger[key][0]["run_id"] == run.name
    assert applies == seeds == []
    assert _tree_bytes(root / "app") == before
    assert not any(c[0] in {"commit", "push"} for c in calls)
    _write_json(run.parent / "g1-rejected-receipt.json", {"operations": [], "collector_side_effect": ledger[key]})


@pytest.mark.parametrize("phase", ["create", "rewrite"])
def test_continuous_single_source_reaches_translation_queue(tmp_path_factory, monkeypatch, phase):
    """單篇發布留下的交接，下一個正常週期須建立三語任務。"""
    from tests.test_agy_multilingual_pipeline import source_article_with_policy

    tmp_path = tmp_path_factory.mktemp("translation-handoff-" + phase, numbered=False)

    seed = publisher._seed_pending_translations
    enqueue = publisher.multilingual.enqueue_article_translations
    fixture = _g1_fixture(tmp_path, monkeypatch, phase, observe_apply=False)
    root, queue, state, run, git, *_ = fixture
    if phase == "create":
        monkeypatch.setattr(publisher, "legacy_article_records", lambda *_: [])
    for state_path in publisher._run_files(queue):
        registered = publisher._read_json(state_path)
        if registered["run_id"] == run.name:
            registered["lane"] = "new" if phase == "create" else "rewrite"
            publisher._write_json(state_path, registered)
    monkeypatch.setattr(publisher, "_seed_pending_translations", seed)
    monkeypatch.setattr(publisher, "_run_checked", lambda *a, **k: None)
    loaded = []

    def enqueue_source(repo, target_queue, **kwargs):
        assert kwargs["source_run_id"] == run.name
        source = source_article_with_policy()
        source["article_id"] = kwargs["article_id"]
        loaded.append((repo, source["article_id"]))
        return enqueue(repo, target_queue, **kwargs, source_loader=lambda *_: source)

    monkeypatch.setattr(publisher.multilingual, "enqueue_article_translations", enqueue_source)
    published = _g1_publish(fixture, phase, push=True)
    assert published["status"] == ("PUBLISHED" if phase == "create" else "PUBLISHED_REWRITE")
    result = publisher.publish_continuous_tick(
        root, queue, state, max_runs=1, push=True, git=git,
        run_tests=False, release_gate=False,
    )
    assert result["status"] == "idle"
    ledger = publisher._load_ledger(state)
    bucket = "published_runs" if phase == "create" else "rewrite_released_runs"
    entry = next(item for item in ledger[bucket] if item["run_id"] == run.name)
    assert entry["translation_seed_status"] == "seeded"
    assert len(entry["translation_run_ids"]) == 3
    expected_lane = "i18n-new" if phase == "create" else "i18n-rewrite"
    states = [json.loads(path.read_text()) for path in (queue / "runs").glob("*.json")]
    translations = [item for item in states if item.get("lane") == expected_lane]
    assert {item["run_id"] for item in translations} == set(entry["translation_run_ids"])
    briefs = [publisher._read_json(Path(item["run_dir"]) / "brief.json") for item in translations]
    assert {brief["articles"][0]["locale"] for brief in briefs} == {"en", "ja", "ko"}
    assert loaded and all(repo == root for repo, _ in loaded)


@pytest.mark.parametrize(
    ("scenario", "expected_exit", "expected_error"),
    [("outer_stop", os.EX_TEMPFAIL, None), ("nested_stop", os.EX_TEMPFAIL, None),
     ("manifest_error", 1, "RuntimeManifestError"),
     ("unknown_push", 1, "PublishBlocked"), ("unexpected_error", 1, "RuntimeError")],
)
def test_cli_preserves_capacity_stop_exit_contract(
    tmp_path: Path, scenario: str, expected_exit: int, expected_error: str | None,
) -> None:
    """跑真 main／nested lease／CLI 邊界；僅替換外部前置工作。"""
    source_root = Path(publisher.__file__).resolve().parents[1]
    child = r'''
import ast, os, sys
from contextlib import contextmanager
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts import agy_content_publisher as p
base=Path(sys.argv[2]); scenario=sys.argv[3]
repo,queue,state=(base/name for name in ('repo','queue','state'))
for path in (repo,queue,state): path.mkdir()
for key in list(os.environ):
    if key.startswith('PANTHEON_'): del os.environ[key]
os.environ.update(PANTHEON_FORMAL_RUNTIME='1',
    PANTHEON_RUNTIME_QUEUE_ROOT=str(queue),
    PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT=str(state),
    PANTHEON_RUNTIME_SERVICE_LABEL='com.pantheon.agy-content-publisher')
p.capacity_guard._write_state(queue/'capacity-guard-state.json',
    {'status':'STOPPING' if scenario=='outer_stop' else 'PASS'})
sys.argv=['publisher','--repo-root',str(repo),'--queue-root',str(queue),
    '--state-root',str(state),'--continuous-tick','--include-rewrites',
    '--max-runs','1','--push']
args=p.parse_args()
for key in ('repo_root','queue_root','state_root'):
    setattr(args,'expected_'+key,getattr(args,key))
args.expected_runtime_sha='f'*40; args.expected_runtime_digest='f'*64
args.expected_push_mode='fixture'
p.parse_args=lambda:args
p._validate_formal_runtime=lambda *a,**kw:{'status':'fixture'}
p.deployment_preflight=lambda *a,**kw:{}
p._trim_configured_launchd_logs=lambda:None
@contextmanager
def transaction(*a,**kw):
    try: yield repo
    finally: (base/'transaction-unwound').write_text('yes')
p._isolated_transaction_worktree=transaction
p._continuous_daily_usage=lambda *a,**kw:(0,None)
def select(*a,**kw):
    if scenario=='manifest_error': raise p.formal_runtime.RuntimeManifestError('identity drift')
    if scenario=='unknown_push': raise p.PublishBlocked('push outcome unknown')
    if scenario=='unexpected_error': raise RuntimeError('unexpected failure')
    p.capacity_guard._write_state(queue/'capacity-guard-state.json',{'status':'STOPPING'})
    return ('rewrite','rewrite','isolated-cli-stop')
p._select_continuous_run=select
def forbidden(*a,**kw): raise AssertionError('external command forbidden')
p.subprocess.run=forbidden; p.subprocess.Popen=forbidden
# 使用真正的 CLI 區塊與 main；不複寫產品的例外處理。
source=Path(p.__file__); entry=ast.parse(source.read_text()).body[-1]
assert isinstance(entry,ast.If)
exec(compile(ast.Module(body=[entry],type_ignores=[]),str(source),'exec'),
     dict(vars(p),__name__='__main__'))
'''
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("PANTHEON_", "GIT_"))}
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-B", "-c", child, str(source_root), str(tmp_path), scenario],
        cwd=source_root, env=environment, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == expected_exit, result.stderr
    assert "external command forbidden" not in result.stderr
    assert (tmp_path / "transaction-unwound").exists() is (scenario != "outer_stop")
    if expected_error is None:
        assert "Traceback" not in result.stderr
        assert json.loads((tmp_path / "queue/capacity-guard-state.json").read_text())["status"] == "STOPPING"
    else:
        assert expected_error in result.stderr
    with (tmp_path / "state/runtime-work.lock").open("rb") as lease:
        fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_publisher_installer_stages_coordinator_route_identity(tmp_path, monkeypatch):
    completed = _run_content_publisher_installer_authority_case(
        tmp_path, actor_head="c" * 40, local_head="c" * 40, origin_main="c" * 40,
        manifest_runtime_digest="d" * 64, actual_runtime_digest="d" * 64, action="--install")
    assert completed.returncode == 0, completed.stderr
    root = tmp_path / "home/Library/LaunchAgents"
    payload = plistlib.loads((root / ".pantheon-four-lane-stage/com.pantheon.agy-content-publisher.plist").read_bytes())
    env = payload["EnvironmentVariables"]
    route = pipeline.MODEL_ROUTE_CONFIG
    assert env["AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST"] == route.digest
    assert env["AGY_GEMINI_MODEL_ROUTE_CONFIG"] == str(root / ".pantheon-model-routes" / f"model-route-config-{route.digest}.json")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert pipeline.model_route_config_from_environment() == pipeline.load_model_route_config(Path(env["AGY_GEMINI_MODEL_ROUTE_CONFIG"]))
    assert pipeline.model_route_config_from_environment().routes == route.routes


@pytest.mark.parametrize("defect", ["missing_digest", "wrong_digest", "wrong_path", "staged_tamper"])
def test_publisher_installer_route_pin_fails_before_staging(tmp_path, defect):
    completed = _run_content_publisher_installer_authority_case(
        tmp_path, actor_head="c" * 40, local_head="c" * 40, origin_main="c" * 40,
        manifest_runtime_digest="d" * 64, actual_runtime_digest="d" * 64,
        action="--install", route_pin_case=defect)
    assert completed.returncode != 0
    assert "model route" in completed.stderr
    assert not (tmp_path / "home/Library/LaunchAgents/.pantheon-four-lane-stage").exists()

def test_stopped_exact_cli_checks_selector_before_admission(tmp_path, monkeypatch):
    """全停例外只能用於唯一 exact，並須在交易前拒絕。"""
    state = tmp_path / "state"
    queue = tmp_path / "queue"
    state.mkdir()
    queue.mkdir()
    source = queue / "capacity-guard-state.json"
    source.write_text('{"status":"OPERATOR_REQUIRED"}')
    source.chmod(0o600)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_SERVICE_LABEL", runtime_manifest.SERVICE_LABELS[0])
    monkeypatch.setenv("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", str(state))
    monkeypatch.setenv("PANTHEON_RUNTIME_QUEUE_ROOT", str(queue))
    monkeypatch.setattr(sys, "argv", ["publisher", "--push", "--all-stop-receipt",
        str(tmp_path / "stop.json"), "--all-stop-sha256", "a" * 64])
    with pytest.raises(SystemExit, match="exact"):
        publisher.main()



def test_stopped_exact_cli_child_and_content_descendant(tmp_path, monkeypatch):
    """兩個 run 實走 preflight、隔離交易與 recoverable wrapper，觸及文章前停止。"""
    from tests.test_pantheon_content_runtime_manifest import _stopped_exact_case, _run_git

    source = Path(publisher.__file__).resolve().parents[1]
    q, state, proof, pin, _ = _stopped_exact_case(tmp_path, monkeypatch)
    seed = tmp_path / "local-origin"
    actor = tmp_path / "new-publisher"
    seed.mkdir()
    _run_git(seed, "init", "-b", "main")
    _run_git(seed, "config", "user.name", "Offline")
    _run_git(seed, "config", "user.email", "offline@example.invalid")
    for rel in (*publisher.TRANSACTION_RUNTIME_PATHS, "scripts/pantheon_content_runtime_manifest.py",
                "scripts/pantheon_runtime_activation.py", "scripts/pantheon_content_capacity_guard.py"):
        dest = seed / rel
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes((source / rel).read_bytes())
    _run_git(seed, "add", ".")
    _run_git(seed, "commit", "-m", "fixture")
    subprocess.run(["git", "clone", "-q", str(seed), str(actor)], check=True)
    head = _run_git(actor, "rev-parse", "HEAD")
    args = ["publisher", "--push", "--max-runs", "1", "--all-stop-receipt", str(proof),
            "--all-stop-sha256", pin, "--repo-root", str(actor), "--queue-root", str(q),
            "--state-root", str(state), "--expected-repo-root", str(actor), "--expected-queue-root", str(q),
            "--expected-state-root", str(state), "--expected-runtime-sha", head,
            "--expected-runtime-digest", publisher.runtime_manifest_digest(actor), "--expected-push-mode", "push"]
    monkeypatch.setattr(sys, "argv", args + ["--exact-run-id", "one"])
    with pytest.raises(publisher.PublishBlocked, match="載入程式"):
        publisher.main()
    # 此 case 在 pytest 已匯入模組；僅替換剛獨立驗過的來源路徑核對。
    publisher._check_stopped_publisher_source(source)
    monkeypatch.setattr(publisher, "_check_stopped_publisher_source", lambda repo: None)
    monkeypatch.setenv("PYTHONPATH", str(source))
    class AtArticle(BaseException):
        pass
    observed = []
    def before_article(queue, control, selected, max_runs, phase):
        assert phase == "create" and max_runs == 1
        original, transaction = publisher._TRANSACTION_RUNTIME_AUTHORITY.get()
        receipt = publisher._validate_formal_runtime(transaction, queue, control)
        assert receipt["execution_sha"] == head and receipt["historical_runtime"]["actor_root"] != str(original)
        observed.append((_run_git(transaction, "rev-parse", "HEAD"), selected))
        # 使用 TEST_COMMAND / generator 的原 caller，觀察獨立直系 child 的 FD 與普通准入。
        child = """
import fcntl, os
from pathlib import Path
from scripts import pantheon_content_runtime_manifest as r
s = Path(os.environ["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"])
assert os.environ["PANTHEON_FORMAL_RUNTIME"] == "1"
(fd,) = r.runtime_work_pass_fds()
assert os.path.samestat(os.fstat(fd), (s/"runtime-work.lock").stat())
with (s/"runtime-work.lock").open("rb") as probe:
    try: fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: pass
    else: raise AssertionError("缺少工作租約")
try:
    with r.runtime_work_lease(s): raise AssertionError("普通 child 誤獲准入")
except r.RuntimeWorkBusy: pass
"""
        publisher._run_checked(transaction, [sys.executable, "-B", "-c", child])
        raise AtArticle()
    monkeypatch.setattr(publisher, "_exact_publish_lane", before_article)
    before = (q / "capacity-guard-state.json").read_bytes()
    for run in ("one", "two"):
        if run == "two":
            (seed / "article.md").write_text("已發布文章")
            _run_git(seed, "add", "article.md")
            _run_git(seed, "commit", "-m", "article")
        monkeypatch.setattr(sys, "argv", args + ["--exact-run-id", run])
        with pytest.raises(AtArticle):
            publisher.main()
        assert observed[-1] == (_run_git(seed, "rev-parse", "HEAD"), {run})
    assert observed[0][0] != observed[1][0]
    assert (q / "capacity-guard-state.json").read_bytes() == before
    helper = seed / "scripts/pantheon_content_runtime_manifest.py"
    with helper.open("a") as stream:
        stream.write("\n# 已變更\n")
    _run_git(seed, "add", str(helper))
    _run_git(seed, "commit", "-m", "helper drift")
    with pytest.raises(publisher.PublishBlocked, match="驗證程式已漂移"):
        publisher.main()
    assert len(observed) == 2

@pytest.mark.parametrize("extra", [
    ["--exact-run-id", "additional"], ["--continuous-tick"], ["--skip-tests"],
    ["--skip-release-gate"], ["--deployment-preflight"], ["--expected-push-mode", "no-push"], [],
])
def test_stopped_exact_refuses_mixed_or_incomplete_contract(monkeypatch, tmp_path, extra):
    args = ["publisher", "--exact-run-id", "selected", "--push", "--max-runs", "1",
            "--repo-root", str(tmp_path), "--queue-root", str(tmp_path), "--state-root", str(tmp_path),
            "--all-stop-receipt", str(tmp_path / "unused"), "--all-stop-sha256", "1" * 64,
            "--expected-repo-root", str(tmp_path), "--expected-queue-root", str(tmp_path),
            "--expected-state-root", str(tmp_path), "--expected-runtime-sha", "2" * 40,
            "--expected-push-mode", "push"]
    if extra:
        args += ["--expected-runtime-digest", "3" * 64]
    monkeypatch.setattr(sys, "argv", args + extra)
    monkeypatch.setattr(publisher.formal_runtime, "stopped_exact_publish_lease",
                        lambda *a: pytest.fail("不完整參數不應取得准入"))
    with pytest.raises(SystemExit):
        publisher.main()


def _lock_git(_root, args, _input=None):
    return "a" * 40 if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]) else ""


@pytest.fixture
def _state_lock_budget(monkeypatch):
    """每筆測試用獨立的等待預算，不讓行程累計值互相汙染。"""
    monkeypatch.setattr(publisher, "_STATE_LOCK_WAIT_SPENT", 0.0)
    yield
    monkeypatch.setattr(publisher, "_STATE_LOCK_WAIT_SPENT", 0.0)


def test_state_scope_default_waits_until_holder_releases(tmp_path, monkeypatch, _state_lock_budget):
    """協調器／寫手都會排隊等；發文機預設改為有界等待而不是立刻回 busy。"""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_SECONDS", 5.0)
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_POLL_SECONDS", 0.02)
    holder = publisher.MutationJournal(tmp_path, _lock_git)
    waiter = publisher.MutationJournal(tmp_path, _lock_git)
    slept: list[float] = []
    real_sleep = time.sleep

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 3:
            holder._release_locks()
        real_sleep(0.001)

    monkeypatch.setattr(publisher.time, "sleep", sleep)
    holder._acquire_state(blocking=False)
    try:
        with waiter.state_scope(state) as admitted:
            assert admitted is True
    finally:
        holder._release_locks()
        waiter._release_locks()
    assert len(slept) == 3


def test_state_scope_default_gives_up_after_bounded_wait(tmp_path, monkeypatch, _state_lock_budget):
    """等待有界：超過上限仍回 busy，不改成無限等待。"""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_POLL_SECONDS", 0.01)
    holder = publisher.MutationJournal(tmp_path, _lock_git)
    waiter = publisher.MutationJournal(tmp_path, _lock_git)
    holder._acquire_state(blocking=False)
    try:
        with waiter.state_scope(state) as admitted:
            assert admitted is False
    finally:
        holder._release_locks()
    assert publisher._state_lock_wait_remaining() < publisher.STATE_LOCK_WAIT_BUDGET_SECONDS


def test_state_scope_explicit_non_blocking_still_fails_immediately(tmp_path, monkeypatch, _state_lock_budget):
    """明確要求讓路的准入檢查（協調器扣稿判定等）維持立即放棄。"""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(
        publisher.time, "sleep", lambda _seconds: pytest.fail("立即放棄的呼叫不應等待")
    )
    holder = publisher.MutationJournal(tmp_path, _lock_git)
    waiter = publisher.MutationJournal(tmp_path, _lock_git)
    holder._acquire_state(blocking=False)
    try:
        with waiter.state_scope(state, blocking=False) as admitted:
            assert admitted is False
    finally:
        holder._release_locks()
    assert publisher._state_lock_wait_remaining() == publisher.STATE_LOCK_WAIT_BUDGET_SECONDS


def test_state_lock_wait_budget_bounds_whole_process(tmp_path, monkeypatch, _state_lock_budget):
    """預算用盡後不再等待，單一 tick 不會被多個入口累加成長時間空轉。"""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_SECONDS", 60.0)
    monkeypatch.setattr(publisher, "_STATE_LOCK_WAIT_SPENT", publisher.STATE_LOCK_WAIT_BUDGET_SECONDS)
    monkeypatch.setattr(
        publisher.time, "sleep", lambda _seconds: pytest.fail("預算用盡後不應再等待")
    )
    holder = publisher.MutationJournal(tmp_path, _lock_git)
    waiter = publisher.MutationJournal(tmp_path, _lock_git)
    holder._acquire_state(blocking=False)
    try:
        with waiter.state_scope(state) as admitted:
            assert admitted is False
    finally:
        holder._release_locks()


def test_state_lock_wait_yields_immediately_when_capacity_stop_pending(
    tmp_path, monkeypatch, _state_lock_budget
):
    """等待期間仍握著 runtime-work.lock 的 SH；Guard 一標示待停機就必須立刻放手。"""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_SECONDS", 20.0)
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_POLL_SECONDS", 0.01)
    checks: list[int] = []

    def stop_check() -> None:
        checks.append(1)
        if len(checks) >= 3:
            raise runtime_manifest.RuntimeWorkBusy("capacity stop pending")

    monkeypatch.setattr(
        publisher.formal_runtime, "_assert_capacity_stop_not_pending", stop_check
    )
    holder = publisher.MutationJournal(tmp_path, _lock_git)
    waiter = publisher.MutationJournal(tmp_path, _lock_git)
    holder._acquire_state(blocking=False)
    try:
        with pytest.raises(runtime_manifest.RuntimeWorkBusy):
            with waiter.state_scope(state):
                pytest.fail("待停機時不得取得 state 鎖")
    finally:
        holder._release_locks()
    assert len(checks) == 3
    assert waiter._locks is None


def test_state_lock_wait_rechecks_capacity_stop_after_acquiring(
    tmp_path, monkeypatch, _state_lock_budget
):
    """取得鎖的當下再查一次：等待中才寫入的停機意圖不得被忽略而開新交易。

    刻意只讓第 3 次查詢（= 成功取鎖之後那次）拋出，確保覆蓋的是取鎖後的
    重驗分支而非輪詢前的那次；並斷言已取得的鎖在上拋時完整釋放。
    """
    state = tmp_path / "state"
    state.mkdir()
    calls: list[int] = [0]

    def stop_check() -> None:
        calls[0] += 1
        if calls[0] >= 3:
            raise runtime_manifest.RuntimeWorkBusy("capacity stop pending")

    monkeypatch.setattr(
        publisher.formal_runtime, "_assert_capacity_stop_not_pending", stop_check
    )
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_SECONDS", 5.0)
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_POLL_SECONDS", 0.01)
    holder = publisher.MutationJournal(tmp_path, _lock_git)
    waiter = publisher.MutationJournal(tmp_path, _lock_git)
    real_sleep = time.sleep

    def sleep(_seconds: float) -> None:
        holder._release_locks()
        real_sleep(0.001)

    monkeypatch.setattr(publisher.time, "sleep", sleep)
    holder._acquire_state(blocking=False)
    try:
        with pytest.raises(runtime_manifest.RuntimeWorkBusy):
            with waiter.state_scope(state):
                pytest.fail("等待中轉為待停機時不得進入交易")
        # 第 1 次=輪詢前、第 2 次=重試前、第 3 次=取鎖後重驗
        assert calls[0] == 3
        assert waiter._locks is None
    finally:
        holder._release_locks()
        waiter._release_locks()


def test_publish_ready_all_short_circuits_remaining_lanes_on_busy(
    tmp_path, monkeypatch
):
    """前一條 lane 等鎖耗盡回 busy 後，其餘 lane 不得再各等一輪吃滿整行程預算。"""
    called: list[str] = []

    def _create(*_args, **_kwargs):
        called.append("create")
        return {"status": "busy"}

    def _rewrite(*_args, **_kwargs):
        called.append("rewrite")
        return {"status": "ok"}

    def _translation(*_args, **_kwargs):
        called.append("translation")
        return {"status": "ok"}

    monkeypatch.setattr(publisher, "publish_ready_runs", _create)
    monkeypatch.setattr(publisher, "publish_ready_rewrite_runs", _rewrite)
    monkeypatch.setattr(publisher, "publish_ready_translation_runs", _translation)
    result = publisher.publish_ready_all(
        tmp_path, tmp_path / "queue", tmp_path / "state", dry_run=True
    )
    assert called == ["create"]
    assert result["rewrite"]["status"] == "busy"
    assert result["translation"]["status"] == "busy"
    assert result["rewrite"]["reason"] == "state_lock_busy_upstream_lane"


def test_publish_ready_all_short_circuits_translation_when_rewrite_busy(
    tmp_path, monkeypatch
):
    """第二條 lane 回 busy 時，翻譯線同樣不再進入 state_scope 空等。"""
    called: list[str] = []
    monkeypatch.setattr(
        publisher, "publish_ready_runs",
        lambda *a, **k: (called.append("create"), {"status": "ok"})[1],
    )
    monkeypatch.setattr(
        publisher, "publish_ready_rewrite_runs",
        lambda *a, **k: (called.append("rewrite"), {"status": "busy"})[1],
    )
    monkeypatch.setattr(
        publisher, "publish_ready_translation_runs",
        lambda *a, **k: (called.append("translation"), {"status": "ok"})[1],
    )
    result = publisher.publish_ready_all(
        tmp_path, tmp_path / "queue", tmp_path / "state", dry_run=True
    )
    assert called == ["create", "rewrite"]
    assert result["translation"]["status"] == "busy"


def test_state_lock_wait_resolves_lock_paths_once(
    tmp_path, monkeypatch, _state_lock_budget
):
    """輪詢重試不得每輪重跑 git rev-parse --git-common-dir。"""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(publisher, "STATE_LOCK_WAIT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(
        publisher.formal_runtime, "_assert_capacity_stop_not_pending", lambda: None
    )
    git_calls: list[list[str]] = []

    def counting_git(root, args, _input=None):
        git_calls.append(args)
        return _lock_git(root, args, _input)

    holder = publisher.MutationJournal(tmp_path, _lock_git)
    waiter = publisher.MutationJournal(tmp_path, counting_git)
    holder._acquire_state(blocking=False)
    try:
        with waiter.state_scope(state) as admitted:
            assert admitted is False
    finally:
        holder._release_locks()
    common_dir_calls = [a for a in git_calls if a == ["rev-parse", "--git-common-dir"]]
    assert len(common_dir_calls) <= 1, git_calls


def test_state_lock_wait_bounds_stay_inside_guard_shutdown_timeout():
    """等待上限必須遠小於守門員停線／回滾的 30 秒 LOCK_EX 逾時。"""
    assert publisher.STATE_LOCK_WAIT_SECONDS <= 25.0
    assert publisher.STATE_LOCK_WAIT_BUDGET_SECONDS <= 60.0
    assert (
        publisher.STATE_LOCK_WAIT_SECONDS
        < publisher.capacity_guard.RECOVERY_SHUTDOWN_TIMEOUT_SECONDS
    )
