from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_gemini_outbox as outbox
from scripts import agy_gemini_runner as runner
from scripts import agy_seo_copy_pipeline as pipeline


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ROW_ID = "V2-ZODIAC-ARIES-WORK"
MATRIX_ROOT = Path("artifacts/fortune_council/content_seo_execution/evidence/locale_matrices/en")
ORIGIN = "https://native-vertical.example.invalid"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
         "-c", "user.name=LM05 Fixture", "-c", "user.email=lm05@example.invalid", *args],
        cwd=root, check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip()


def _event(name: str, **facts) -> None:
    print(json.dumps({"boundary": name, **facts}, ensure_ascii=False), flush=True)


def _english_payload() -> dict:
    """測試自有英文產物；沒有中文source或翻譯請求。"""
    scenarios = [
        ("Pause before accepting the urgent task", "When a teammate posts an urgent request during a planning meeting, ask which deadline would move if you accepted it. Write the answer beside your current commitments before offering help. A quick response is useful only when the scope and ownership are clear."),
        ("Make the handoff visible", "Before sending work to a colleague in another time zone, list the unfinished questions and name the next person responsible for each answer. Share the link in the agreed channel, then check that the recipient can open it. Speed without a usable handoff simply moves the delay."),
        ("Ask for examples in a feedback conversation", "If a manager says your updates feel rushed, ask for one recent example and repeat the concern in your own words. Compare that example with the message you sent. Choose one change to try in the next weekly update rather than defending every earlier decision."),
        ("Leave room for quieter teammates", "During a design discussion, put your first proposal in writing and invite each colleague to add a concern before deciding. Wait for the agreed review window to close. An immediate answer from one confident speaker does not show that everyone supports the plan."),
        ("Check a career story against real evidence", "After a difficult week, review your notes from two different projects before calling yourself bad at teamwork. Identify what you did, what others could observe, and what changed afterward. Ask a trusted colleague whether your summary misses a practical constraint."),
        ("Use astrology as a reflection prompt", "Aries career descriptions are cultural prompts, not a test of ability or a prediction of promotion. Someone who identifies with a different sign may face exactly the same meeting problem. Judge the usefulness of a suggestion by its effect on communication, not by whether it confirms a zodiac label."),
    ]
    return {"articles": [{
        "slot": "article-01", "primaryKeyword": "Aries career",
        "secondaryKeywords": ["Aries teamwork", "career reflection"],
        "title": "Aries career at work: communication, teamwork, and feedback",
        "description": "Explore Aries career themes as reflection prompts, with practical ways to handle urgent requests, share work, and hear feedback; not a prediction of career outcomes.",
        "answer": "Aries career themes can prompt reflection on initiative and direct communication. Compare them with specific workplace examples, ask for feedback, and test one small change; a zodiac sign cannot diagnose ability or predict a career outcome.",
        "tags": ["Pantheon", "Aries", "Career", "Teamwork", "Astrology", "Communication", "Workplace", "Feedback", "Reflection"],
        "faq": [{"question": "Can an Aries career profile tell me which job to choose?", "answer": "No. Compare the demands of a role with your experience, interests, and constraints. Use a zodiac description only as a prompt for questions you can check."},
                {"question": "What can I try after receiving critical feedback?", "answer": "Ask for one concrete example, repeat what you heard, and agree on one observable change. Review the result together after a suitable interval."},
                {"question": "Does a zodiac label explain every disagreement?", "answer": "No. Workload, role expectations, and missing information can explain a disagreement without reference to astrology. Check those practical explanations first."}],
        "bodySections": [{"heading": heading, "paragraphs": [("Aries career themes can prompt a question about workplace communication. " if index == 0 and number == 0 else "") + sentence for number, sentence in enumerate(re.split(r"(?<=[.!?])\s+", paragraph))]} for index, (heading, paragraph) in enumerate(scenarios)],
    }]}


@pytest.fixture
def native_vertical_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """私有Git及本機bare origin；draft資料只在fixture成為approved path。"""
    monkeypatch.setenv("UV_NO_SYNC", "1")
    monkeypatch.setenv("UV_OFFLINE", "1")
    _event("toolchain", uv_no_sync=os.environ["UV_NO_SYNC"], uv_offline=os.environ["UV_OFFLINE"])
    actor = tmp_path / "actor"
    subprocess.run(["git", "clone", "--shared", "--no-hardlinks", "--quiet", str(PROJECT_ROOT), str(actor)],
                   check=True, capture_output=True, text=True, timeout=60,
                   env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"})
    _git(actor, "checkout", "-B", "main")
    for relative in {*publisher.TRANSACTION_RUNTIME_PATHS,
                     "scripts/agy_gemini_runner.py", "main.py", "app/web/static/article-locales.js",
                     "app/web/static/article-meta.js", "app/web/static/article-registry.js"}:
        destination = actor / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT_ROOT / relative, destination)
    draft = json.loads((PROJECT_ROOT / MATRIX_ROOT / "draft/content-matrix-v2.json").read_text())
    row = next(row for row in draft["rows"] if row["id"] == ROW_ID)
    assert row["primaryKeyword"] == "Aries career" and row["entity"] == "Aries"
    directory = actor / MATRIX_ROOT
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cluster_plan.md").write_text(
        f'| P1 | {ROW_ID} | {row["primaryKeyword"]} | {row["title"]} | informational |\n', encoding="utf-8")
    (directory / "content-matrix-v2.json").write_text(
        json.dumps({"schemaVersion": "content-matrix-v2.0", "total": 1, "rows": [row]}), encoding="utf-8")
    _git(actor, "add", ".")
    _git(actor, "commit", "--allow-empty", "-qm", "LM05 private fixture, not formal SEO approval")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "--bare", "--shared", "--quiet", str(actor), str(origin)],
                   check=True, capture_output=True, text=True, timeout=30)
    _git(actor, "remote", "set-url", "origin", str(origin))
    _git(actor, "fetch", "origin", "main")
    (actor / ".venv").symlink_to(Path("/Users/mattkuo/ai-core/.venv"), target_is_directory=True)
    return actor


def test_en_native_create_writer_reviewer_publisher_and_locale_render(
    native_vertical_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = native_vertical_repo
    queue, state_root = tmp_path / "queue", tmp_path / "publisher-state"
    provider_roles = []
    with publisher._isolated_transaction_worktree(actor, state_root) as root:
        monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
        inventory = pipeline._registry_inventory(root)
        assert not any(record["id"] == ROW_ID for record in inventory)
        assert not any(record["article_id"] == ROW_ID for record in publisher._locale_published_slot_metadata(root))
        commit = _git(root, "rev-parse", "HEAD")
        assert commit == _git(root, "rev-parse", "origin/main")
        source = pipeline.build_locale_matrix_source(root, "en", commit)
        brief_path = pipeline.prepare_matrix_runs(
            root, "lm05-en-native", output_root=tmp_path / "runs", limit=1,
            matrix_source=source, inventory_snapshot=inventory, as_of_date=publisher.datetime.now(publisher.CONTINUOUS_TIMEZONE).date(),
        )[0]
        brief = json.loads(brief_path.read_text())
        assert brief["mode"] == "create" and brief["source"]["locale"] == "en"
        assert brief["articles"][0]["target"]["id"] == ROW_ID
        assert "source" not in brief["articles"][0]
        journal = publisher.MutationJournal(root, publisher.run_git)
        with journal.state_scope(state_root) as admitted:
            assert admitted
            state = coordinator.register_run(brief_path.parent, queue, publisher_journal=journal)
            _event("registered", mode=brief["mode"], locale=source["locale"], article_id=ROW_ID,
                   source_commit=commit, no_chinese_original=True, no_translation_dependency=True)

            def fixture_generation(role, model, prompt, schema):
                provider_roles.append(role)
                language = pipeline.public_model_brief(brief)["writingPolicy"]["language"]
                _event(role + "_provider_boundary", policy_language=language, model=model,
                       prompt_has_keyword="Aries career" in prompt)
                assert language == "English", "native en create must send an English writing contract"
                assert '\"language\": \"English\"' in prompt and "Aries career" in prompt
                assert '\"mode\": \"translate_existing\"' not in prompt
                if role == "writer":
                    return _english_payload()
                assert "繁體中文、英文殘字" not in prompt
                assert "中文字為初稿目標" not in prompt
                return {"articles": [{"slot": "article-01", "verdict": "APPROVE", "findings": [],
                                       "non_blocking_observations": []}]}

            for turn in range(3):
                status = coordinator._advance(queue, state, outbox.run_pipeline_tick, job_queue_root=queue / "lanes/new")
                _event("coordinator_tick", turn=turn, status=status)
                if status == "complete":
                    break
                assert status == "pending"
                processed = runner.process_once(queue / "lanes/new", generate_json=fixture_generation, lane="new")
                _event("runner_response", **processed)
                assert processed["status"] == "processed"
            _event("writer_reviewer_handoff", status=status, provider_roles=provider_roles, error_type=state.get("error_type"))
            if status != "complete":
                for artifact in sorted(brief_path.parent.glob("attempts/*/deterministic-findings.json")):
                    _event("deterministic_rejection", findings=json.loads(artifact.read_text()))
            assert status == "complete"
            assert provider_roles == ["writer", "reviewer"]
        result = publisher.publish_ready_runs(root, queue, state_root, push=False, run_tests=False,
                                               release_gate=False)
        _event("publisher", status=result["status"], published=result.get("published"), external_push=False,
               quarantine=publisher._load_ledger(state_root)["quarantined_runs"])
        assert result["status"] == "PUBLISHED" and result["run_ids"] == [state["run_id"]]
        target = brief["articles"][0]["target"]
        path = "/en/articles/astrology/" + target["urlSlug"]
        assert not re.fullmatch(r"astrology-\d{4}", target["urlSlug"])
        script = """
import { listArticleRecords } from './app/web/static/article-registry.js';
import { listArticleLocaleRecords } from './app/web/static/article-locales.js';
import { buildArticleContent, createArticleContentBatch } from './app/web/static/article-meta.js';
const path = PATH_VALUE;
console.log(JSON.stringify({ originals: listArticleRecords().filter(r => r.id === ROW_VALUE),
 locales: listArticleLocaleRecords().filter(r => r.articleId === ROW_VALUE),
 direct: buildArticleContent(path, ORIGIN_VALUE), context: createArticleContentBatch()(path, ORIGIN_VALUE) }));
""".replace("PATH_VALUE", json.dumps(path)).replace("ROW_VALUE", json.dumps(ROW_ID)).replace("ORIGIN_VALUE", json.dumps(ORIGIN))
        rendered = json.loads(pipeline._run_registry_node_script(root, script).stdout)
        assert rendered["originals"] == []
        assert len(rendered["locales"]) == 1 and rendered["locales"][0]["locale"] == "en"
        for view in (rendered["direct"], rendered["context"]):
            assert view["canonicalPath"] == path
            assert view["answer"] == _english_payload()["articles"][0]["answer"]
            assert view["bodySections"] == _english_payload()["articles"][0]["bodySections"]
            assert not any(link.get("locale") == "zh-Hant" for link in view.get("languageLinks", []))
        generated_html = root / "app/web/seo" / path.strip("/") / "index.html"
        markup = generated_html.read_text(encoding="utf-8")
        assert re.search(r'<html\b[^>]*\blang="en"', markup)
        assert f'https://www.mysticpantheon.com{path}' in markup
        assert _english_payload()["articles"][0]["answer"] in markup
        assert not (root / "app/web/seo/articles/astrology" / target["urlSlug"] / "index.html").exists()
        assert f"https://www.mysticpantheon.com{path}" in (root / "app/web/sitemap.xml").read_text(encoding="utf-8")
        assert len(list((queue / "runs").glob("*.json"))) == 1
        assert not (queue / "translation-pending-dependencies").exists()
        ledger = publisher._load_ledger(state_root)
        assert not ledger["published_runs"][0].get("translation_run_ids")
        with journal.state_scope(state_root) as admitted:
            assert admitted
            assert publisher._seed_pending_translations(root, queue, state_root, publisher_journal=journal) == []
        assert len(list((queue / "runs").glob("*.json"))) == 1
        _event("direct_and_context_render", canonical=path, english_body=True, fake_chinese_page=False,
               provider_calls=provider_roles, extra_translation_runs=0)
