"""LM05 Repair1：沿原發文、母語修復與彙整入口重現具名缺口。"""
from copy import deepcopy
from datetime import date, timedelta
import json
import re
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_matrix_native_vertical import (
    ROW_ID, _fixture_payload, native_vertical_repo,
    test_native_create_writer_reviewer_publisher_and_locale_render as run_vertical,
)


def native_brief(locale: str) -> dict:
    """純母語修復測例自有內容，非正式SEO批准。"""
    payload = _fixture_payload(locale)
    target = dict(id=ROW_ID, section="astrology", product="astro", slug=ROW_ID.lower(),
                  serial="astrology-0001", urlSlug=ROW_ID.lower(), published=date.today().isoformat(),
                  updated=date.today().isoformat(), primaryKeyword=payload["articles"][0]["primaryKeyword"])
    brief = dict(schema_version=1, run_id=f"repair-native-{locale}", mode="create",
                 source={"type": "locale_matrix", "locale": locale},
                 articles=[{"target": target, "matrix": {"title": payload["articles"][0]["title"], "intent": payload["articles"][0]["description"]},
                            "policy": pipeline.compact_publication_policy(locale)}])
    return brief


def native_candidate(locale: str) -> dict:
    return pipeline.hydrate_candidate(native_brief(locale), _fixture_payload(locale), enforce_policy=False)


@pytest.mark.parametrize("locale", ["en", "ja", "ko"])
@pytest.mark.parametrize("code", ["target_language", "no_outcome_guarantee", "no_professional_advice_substitution", "description_context_and_limit"])
def test_native_bounded_repair_preserves_target_and_language(locale: str, code: str) -> None:
    good = native_candidate(locale)
    assert pipeline.article_publication_policy_findings(good["articles"][0], mode="create") == []
    prior = deepcopy(good)
    article = prior["articles"][0]
    if code == "target_language":
        article["title"] = "錯誤中文標題" if locale == "en" else "Wrong language title"
        message = "可見文字與目標語系不符"
    elif code == "no_outcome_guarantee":
        phrase = {"en": "guaranteed success", "ja": "必ず成功する", "ko": "반드시 성공"}[locale]
        article["description"] += " " + phrase + ". "
        message = "英文包含結果保證或專業替代" if locale == "en" else "禁止結果保證：" + phrase
    elif code == "no_professional_advice_substitution":
        article["description"] += {"en": " replace medical advice. ", "ja": " 医療の助言を代替します。", "ko": " 의료 조언을 대체합니다. "}[locale]
    else:
        article["description"] = {"en": "Read these career examples for a quick answer.",
                                  "ja": "仕事の場面を整理する説明です。", "ko": "업무 상황을 정리하는 설명입니다."}[locale]
        message = "英文描述缺少適用限制"
    findings = pipeline.article_publication_policy_findings(article, mode="create")
    expected_code = "no_outcome_guarantee" if locale == "en" and code == "no_professional_advice_substitution" else code
    assert expected_code in {finding["code"] for finding in findings}, (locale, code, findings)
    contract = pipeline._create_repair_contract(prior, findings, deterministic_findings=True)
    external = {"articles": [{"slot": "article-01", **{field: good["articles"][0][field]
                                                        for field in contract["article-01"]}}]}
    schema = pipeline.external_create_repair_schema(contract, locale=locale)
    if "description" in contract["article-01"]:
        assert schema["properties"]["articles"]["items"]["properties"]["description"]["type"] == "string"
    repaired = pipeline.hydrate_create_repair(prior, external, contract)
    assert repaired == good
    # 同一case再走原純函式bounded寫審重建，證第2輪schema/hydrate確實一致。
    calls = []
    def load_external(number, role, prompt, schema):
        calls.append((number, role))
        if role == "writer":
            if number == 1:
                first = deepcopy(_fixture_payload(locale))
                for field in pipeline.EXTERNAL_CREATE_FIELDS:
                    first["articles"][0][field] = prior["articles"][0][field]
                return first
            assert "repair schema 的 description 是 object" not in prompt
            assert "固定 boundary 句由本機附加" not in prompt
            fields = set(schema["properties"]["articles"]["items"]["properties"]) - {"slot"}
            return {"articles": [{"slot": "article-01", **{field: good["articles"][0][field] for field in fields}}]}
        assert number == 2, "第一輪必須由真detector拒絕，不能由替身Reviewer塞finding"
        return {"articles": [{"slot": "article-01", "verdict": "APPROVE", "findings": [],
                              "non_blocking_observations": []}]}
    final, review, content_repairs, schema_repairs = pipeline.reconstruct_create_outputs(native_brief(locale), 2, load_external)
    assert final == good and content_repairs == 1 and schema_repairs == 0
    assert (2, "writer") in calls and (2, "reviewer") in calls
    assert all(item["verdict"] == "APPROVE" for item in review["articles"])
    assert repaired["articles"][0]["published"] == prior["articles"][0]["published"]
    assert repaired["articles"][0]["publicationPolicy"] == prior["articles"][0]["publicationPolicy"]
    assert not any(f["code"] in {code, "target_language"}
                   for f in pipeline.article_publication_policy_findings(repaired["articles"][0], mode="create"))


def test_native_batch_same_id_across_locales_and_same_locale_duplicate() -> None:
    en, ja = native_candidate("en"), native_candidate("ja")
    publisher._assert_batch_unique([en, ja])
    with pytest.raises(publisher.PublishBlocked, match="duplicate article id"):
        publisher._assert_batch_unique([en, deepcopy(en)])


@pytest.mark.parametrize("locale", ["en"])
def test_previous_day_native_keeps_first_dates_and_fresh_proof(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str,
) -> None:
    original = pipeline.prepare_matrix_runs
    observed = {}
    def yesterday(*args, **kwargs):
        kwargs["as_of_date"] = date.today() - timedelta(days=1)
        paths = original(*args, **kwargs)
        observed.update({path: path.read_bytes() for path in paths})
        return paths
    monkeypatch.setattr(pipeline, "prepare_matrix_runs", yesterday)
    publish = publisher.publish_ready_runs
    def publish_without_repeating_suite(*args, **kwargs):
        kwargs["run_tests"] = False
        return publish(*args, **kwargs)
    monkeypatch.setattr(publisher, "publish_ready_runs", publish_without_repeating_suite)
    run_vertical(native_vertical_repo, tmp_path, monkeypatch, locale)
    assert observed and all(path.read_bytes() == value for path, value in observed.items())


@pytest.mark.parametrize("locale", ["en"])
def test_native_and_original_same_id_skip_native_then_seed_clear_locales(
    native_vertical_repo: Path, tmp_path: Path, locale: str,
) -> None:
    """真Node metadata辨識共存；正文僅使用既有測試自有source替身。"""
    from test_agy_multilingual_pipeline import source_article
    root = native_vertical_repo
    original = pipeline._registry_inventory(root)[0]
    article = native_candidate("en")["articles"][0]
    article["id"] = original["id"]
    record = {**article, "articleId": original["id"], "runId": "native-coexist",
              "origin": "native", "canonicalPath": pipeline._article_route(article)}
    multilingual._write_locale_records(root, "native-coexist", [record])
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    owners = publisher.locale_slot_owners(root, queue, state_root, original["id"], "en")
    assert [owner["kind"] for owner in owners] == ["published_native"]
    source = source_article()
    source.update(article_id=original["id"], canonical_path=original["path"])
    calls = []
    records = multilingual.enqueue_article_translations(
        root, queue, source_run_id="coexist-source", article_id=original["id"], lane="i18n-new",
        source_loader=lambda *_: calls.append(True) or source, publisher_state_root=state_root,
    )
    assert {item["locale"] for item in records} == {"ja", "ko"}
    assert len(calls) == 2


def test_prerender_required_route_does_not_apply_mode_to_other_locale(tmp_path: Path, monkeypatch) -> None:
    """只驗原caller的驗收範圍；實際HTML與policy沿三語垂直實跑。"""
    from scripts import prerender_article_shells as renderer
    original = deepcopy(renderer.PRERENDER_ARTICLES[0])
    native = {**deepcopy(original), "locale": "en", "route": "/en" + original["route"],
              "target": "seo/en/probe/index.html"}
    calls = []
    monkeypatch.setattr(renderer, "WEB_DIR", tmp_path)
    monkeypatch.setattr(renderer, "PRERENDER_PAGES", [original, native])
    monkeypatch.setattr(renderer, "render_article_specific_shell", lambda _: "<html></html>")
    monkeypatch.setattr(renderer, "prerender_artifact_findings",
                        lambda page, _, **kw: calls.append((page["route"], kw["mode"])) or [])
    monkeypatch.setattr(renderer, "update_redirects", lambda: None)
    monkeypatch.setattr(renderer, "update_sitemap", lambda: None)
    monkeypatch.setattr(renderer, "update_articles_hub_cards", lambda: tmp_path / "articles.html")
    renderer.prerender(required_article_modes={native["route"]: "create"})
    assert calls == [(native["route"], "create")]
    calls.clear()
    renderer.prerender(required_article_modes={original["id"]: "rewrite_existing_body"})
    assert calls == [(original["route"], "rewrite_existing_body")]


def test_policy_audit_same_id_across_locales_has_no_false_duplicate(tmp_path: Path, monkeypatch) -> None:
    from scripts import prerender_article_shells as renderer
    original = deepcopy(renderer.PRERENDER_ARTICLES[0])
    native = {**deepcopy(original), "locale": "en", "route": "/en" + original["route"],
              "target": "seo/en/probe/index.html"}
    monkeypatch.setattr(renderer, "WEB_DIR", tmp_path)
    monkeypatch.setattr(renderer, "SITEMAP_PATH", tmp_path / "sitemap.xml")
    audit = renderer.build_policy_v2_audit([original, native])
    assert "unique_identity" not in audit["failure_code_counts"]
    duplicate = renderer.build_policy_v2_audit([native, deepcopy(native)])
    assert duplicate["failure_code_counts"]["unique_identity"] == 2


def test_native_public_prefix_serves_existing_prerender(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    import main
    path = "/en/articles/astrology/native-public-probe"
    generated = tmp_path / "seo/en/articles/astrology/native-public-probe/index.html"
    generated.parent.mkdir(parents=True)
    generated.write_text('<html lang="en"><body>Native public body</body></html>')
    monkeypatch.setattr(main, "WEB_DIR", tmp_path)
    client = TestClient(main.app)
    response = client.get(path)
    assert response.status_code == 200 and "Native public body" in response.text
    assert client.get("/en/articles/astrology/missing-native").status_code == 404


@pytest.mark.parametrize("locale", ["en"])
def test_committed_native_unknown_push_recovers_same_pin(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch, locale: str,
) -> None:
    """只向私有bare Git傳fixture commit；注入遠端接受但本地未補帳停點。"""
    from test_locale_matrix_native_vertical import _git
    original = publisher.publish_ready_runs
    observed = []
    def recover(root, queue, state_root, **kwargs):
        kwargs["run_tests"] = False
        result = original(root, queue, state_root, **kwargs)
        assert result["status"] == "PUBLISHED"
        ledger = publisher._load_ledger(state_root)
        entry = ledger["published_runs"][-1]
        run_id, version = entry["run_id"], entry["version"]
        pin = deepcopy(entry["create_input"])
        sha = _git(root, "rev-parse", "HEAD")
        origin = Path(_git(root, "remote", "get-url", "origin"))
        assert origin.is_dir() and origin.is_relative_to(tmp_path)
        _git(origin, "fetch", str(root), "HEAD:main", f"refs/tags/v{version}:refs/tags/v{version}")
        evidence = state_root / "evidence" / f"publish-{version}" / "publish-evidence.json"
        ledger["published_runs"] = [row for row in ledger["published_runs"] if row["run_id"] != run_id]
        pipeline.write_json(publisher._ledger_path(state_root), ledger)
        evidence.unlink()
        control = {"schema_version": 1, "phase": "create", "candidate_sha": sha, "version": version,
                   "run_ids": [run_id], "publish_evidence": str(evidence)}
        pipeline.write_json(publisher._unresolved_push_path(state_root), control)
        reconciled = publisher._reconcile_unresolved_push_locked(root, state_root, publisher.run_git, queue_root=queue)
        assert reconciled["status"] == "PUSH_OUTCOME_RECONCILED"
        assert publisher._load_ledger(state_root)["published_runs"][-1]["create_input"] == pin
        assert json.loads(evidence.read_text())["create_inputs"] == {run_id: pin}
        assert not publisher._unresolved_push_path(state_root).exists()
        observed.append(reconciled)
        return result
    monkeypatch.setattr(publisher, "publish_ready_runs", recover)
    run_vertical(native_vertical_repo, tmp_path, monkeypatch, locale)
    assert len(observed) == 1


@pytest.mark.parametrize("locale,negative", [
    ("ja", "必ず成功するわけではありません。医療の助言を代替するものではありません。"),
    ("ko", "반드시 성공하는 것은 아닙니다. 의료 조언을 대체하지 않습니다."),
])
def test_native_policy_does_not_turn_explicit_limits_into_claims(locale: str, negative: str) -> None:
    article = native_candidate(locale)["articles"][0]
    article["description"] += negative
    codes = {finding["code"] for finding in pipeline.article_publication_policy_findings(article, mode="create")}
    assert not codes & {"no_outcome_guarantee", "no_professional_advice_substitution", "description_context_and_limit"}


@pytest.mark.parametrize("locale", ["en", "ja", "ko"])
def test_native_static_rewrite_precedes_translation_fallback_and_is_idempotent(tmp_path: Path, monkeypatch, locale: str) -> None:
    from scripts import prerender_article_shells as renderer
    root = Path(__file__).resolve().parents[1]
    redirects = tmp_path / "_redirects"
    redirects.write_text((root / "app/web/_redirects").read_text())
    native = f"/{locale}/articles/astrology/native-route-probe"
    monkeypatch.setattr(renderer, "REDIRECTS_PATH", redirects)
    monkeypatch.setattr(renderer, "PRERENDER_ARTICLES", [{"origin": "native", "locale": locale, "route": native}])
    renderer.update_redirects()
    first = redirects.read_bytes()
    rules = [line.split() for line in first.decode().splitlines() if line.strip() and not line.startswith("#")]
    def match(path):
        import fnmatch
        return next(row for row in rules if fnmatch.fnmatchcase(path, row[0]))
    assert match(native) == [native, "/seo" + native + "/", "200"]
    assert rules.count([native, "/seo" + native + "/", "200"]) == 1
    for locale in ("en", "ja", "ko"):
        assert match(f"/{locale}/articles/tarot/tarot-0001") == [f"/{locale}/articles/*", "/article", "200"]
    renderer.update_redirects()
    assert redirects.read_bytes() == first
