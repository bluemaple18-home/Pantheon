"""已發布native ledger不阻擋下一篇：同一私有actor／queue／state跨週期。"""
from copy import deepcopy
from contextlib import nullcontext
import threading
import hashlib
import json
import os
from pathlib import Path
import shutil

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_gemini_outbox as outbox
from scripts import agy_gemini_runner as runner
from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_seo_copy_pipeline as pipeline
from test_agy_multilingual_pipeline import source_article
from test_locale_matrix_native_vertical import MATRIX_ROOT, ROW_ID, _fixture_payload, _git, native_vertical_repo
from test_locale_matrix_native_entry import _advance_fixture_main

SECOND_ID = "V2-ZODIAC-TAURUS-NOTEBOOK"


def _second_payload() -> dict:
    """第二篇為測試自有獨立英文內容，不靠複製A正文躲過originality。"""
    payload = deepcopy(_fixture_payload("en"))
    article = payload["articles"][0]
    article.update(primaryKeyword="Taurus work notes", title="Taurus work notes: learning a role through practical observations",
        description="Use Taurus work notes to organize learning observations and questions about a role; not to predict ability, earnings, or a future appointment.",
        answer="Taurus work notes can serve as a cultural reflection prompt for observing how a role is learned. Keep factual training notes separate from zodiac labels and check uncertain instructions with the person responsible.")
    scenarios = [
        ("Record an equipment demonstration", [
            "Taurus work notes may begin with an equipment demonstration during training. Record which control the trainer adjusted and the visible result. Ask where the approved instructions are stored before attempting the procedure alone.",
            "A useful notebook distinguishes an observed setting from a guess about why it worked. Mark an unanswered question beside the relevant step so that the trainer can correct the interpretation during the next demonstration.",
            "Equipment varies between workplaces. An example from a cultural article cannot authorize operating a machine, replace a safety briefing, or establish that a trainee is ready to work without supervision."]),
        ("Follow an unfamiliar document trail", [
            "During an induction session, choose one routine document and trace how it moves between roles. Note its owner, the place where revisions are recorded, and the point at which another team relies on its contents.",
            "Compare a completed example with the current blank form. Bring a specific difference to the document owner rather than silently carrying an outdated field into a new submission.",
            "Local procedures may change after the notebook was written. Date the observation and ask which published procedure controls the next submission; a personal note should remain subordinate to that instruction."]),
        ("Observe a colleague handling a question", [
            "Shadowing a colleague can reveal which questions require specialist input. Describe the information the colleague gathered before responding and identify which facts were still uncertain at the end of the exchange.",
            "Request permission before recording an example and remove customer details from personal training notes. A brief description of the decision point is often sufficient for discussing the process with a supervisor.",
            "One observed exchange does not establish a universal rule about customers or coworkers. Compare another permitted example before deciding whether a pattern belongs in the training checklist."]),
        ("Review the boundaries of a new role", [
            "Before taking responsibility for a recurring task, write down which decisions the role may make independently. Ask the supervisor to identify the decisions that must be escalated and where that boundary is documented.",
            "Use a recent hypothetical exception to check the explanation. Clarifying who approves an unusual case can be more useful than collecting another page of general advice about confidence.",
            "Responsibility is determined by the actual workplace agreement, qualifications, and applicable instructions. A zodiac description cannot grant authority or resolve a disagreement about professional responsibilities."]),
        ("Turn practice into a focused question", [
            "After a supervised practice session, select one step that remained difficult and describe what happened without judging personal character. Include the material used, the instruction followed, and the result that could be observed.",
            "Bring that short account to the trainer and ask for a demonstration of the missing step. Record the correction separately from the first attempt so that the reason for the change remains visible.",
            "Progress may depend on access to instruction, equipment, and time for practice. Difficulty with one exercise does not determine suitability for an entire occupation or predict the outcome of a recruitment decision."]),
        ("Keep the cultural prompt in perspective", [
            "People can use Taurus as a cultural prompt for considering patience or routine, while others may find no connection at all. The notebook remains useful when its observations can be checked without accepting an astrological explanation.",
            "A person associated with another sign may keep equally careful training notes. Review the usefulness of the document with its reader and retain the observations that help clarify an actual task.",
            "These examples offer general reflection rather than an assessment of individual ability. They cannot predict promotions or determine employment outcomes, and they cannot replace qualified guidance about a specific workplace issue."]),
    ]
    article["bodySections"] = [{"heading": heading, "paragraphs": paragraphs} for heading, paragraphs in scenarios]
    article["secondaryKeywords"] = ["training notebook", "role observations", "learning questions"]
    article["tags"] = ["Taurus work notes", "training", "learning", "workplace notes", "cultural reflection", "role boundaries", "observation", "practice", "questions"]
    article["faq"] = [
        {"question": "Can Taurus work notes predict professional ability?", "answer": "No. They are a cultural prompt for organizing observations, not an assessment or a prediction of an employment outcome."},
        {"question": "Which instruction takes priority over a personal notebook?", "answer": "Use the current approved workplace instruction and ask its responsible owner to resolve uncertainty before acting."},
        {"question": "Should confidential examples be copied into training notes?", "answer": "No. Obtain permission and record only the process details needed for the training discussion, without identifying customers."},
    ]
    return payload


def _complete(queue: Path, state: dict, payload: dict) -> None:
    """原Outbox與Runner只在provider回覆邊界替身，決策與artifact均真跑。"""
    roles = []
    def generate(role, model, prompt, schema):
        roles.append(role)
        assert '"language": "English"' in prompt and payload["articles"][0]["primaryKeyword"] in prompt
        return payload if role == "writer" else {"articles": [{"slot": "article-01", "verdict": "APPROVE", "findings": [], "non_blocking_observations": []}]}
    for _ in range(3):
        status = coordinator._advance(queue, state, outbox.run_pipeline_tick, job_queue_root=queue / "lanes/new")
        if status == "complete": break
        assert status == "pending"
        assert runner.process_once(queue / "lanes/new", generate_json=generate, lane="new")["status"] == "processed"
    assert status == "complete" and roles == ["writer", "reviewer"], state


def _sync_private_origin(root: Path, private_parent: Path) -> None:
    origin = Path(_git(root, "remote", "get-url", "origin"))
    assert origin.is_relative_to(private_parent) and origin.name == "origin.git"
    _git(origin, "fetch", str(root), "HEAD:main")
    _git(root, "fetch", "origin", "main")


def _save_phase(evidence: Path, name: str, root: Path, queue: Path, state_root: Path, summary: dict) -> None:
    """只封存本case自有原JSON／module／HTML，與pytest retention分離。"""
    destination = evidence / name
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(publisher._ledger_path(state_root), destination / "ledger.json")
    ledger = publisher._load_ledger(state_root)
    native = [r for r in multilingual._locale_inventory(root) if r.get("origin") == "native"]
    pipeline.write_json(destination / "native-records.json", native)
    for entry in ledger["published_runs"]:
        run_id = entry["run_id"]
        state_file = coordinator._state_path(run_id, queue)
        state = json.loads(state_file.read_text())
        owned = destination / run_id
        owned.mkdir(exist_ok=True)
        shutil.copyfile(state_file, owned / "registered-state.json")
        run_dir = Path(state["run_dir"])
        for artifact in run_dir.rglob("*.json"):
            target = owned / "run" / artifact.relative_to(run_dir)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(artifact, target)
        slug = pipeline._safe_identifier(run_id)[0]
        shutil.copyfile(root / f"app/web/static/article-locale-{slug}.js", owned / "published-module.js")
        for article_id in entry["article_ids"]:
            record = next(r for r in native if r["articleId"] == article_id)
            shutil.copyfile(root / "app/web/seo" / record["canonicalPath"].strip("/") / "index.html", owned / "published.html")
    for directory in (queue / "lanes/new").iterdir():
        if directory.is_dir():
            for artifact in directory.glob("*.json"):
                target = destination / "external-artifacts" / directory.name / artifact.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(artifact, target)
    pipeline.write_json(destination / "summary.json", summary)


@pytest.mark.parametrize("locale", ["en"])
def test_same_native_ledger_allows_second_publish_and_unrelated_translation(native_vertical_repo: Path, tmp_path: Path, monkeypatch, locale: str) -> None:
    actor = native_vertical_repo
    a_payload, b_payload = _fixture_payload("en"), _second_payload()
    plan = actor / MATRIX_ROOT / "content-matrix-v2.json"
    matrix = json.loads(plan.read_text())
    second = deepcopy(matrix["rows"][0])
    second.update(id=SECOND_ID, entity="Taurus", primaryKeyword=b_payload["articles"][0]["primaryKeyword"], title=b_payload["articles"][0]["title"], intent=b_payload["articles"][0]["description"])
    matrix["rows"].append(second); matrix["total"] = 2
    pipeline.write_json(plan, matrix)
    with (actor / MATRIX_ROOT / "cluster_plan.md").open("a") as stream:
        stream.write(f'| P1 | {SECOND_ID} | {second["primaryKeyword"]} | {second["title"]} | informational |\n')
    _advance_fixture_main(actor)
    queue, state_root, runs = tmp_path / "queue", tmp_path / "publisher-state", tmp_path / "runs"
    evidence = Path(os.environ.get("NATIVE_LEDGER_EVIDENCE_ROOT", str(tmp_path / "evidence")))
    with publisher._isolated_transaction_worktree(actor, state_root) as root:
        monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
        journal = publisher.MutationJournal(root, publisher.run_git)
        # 競爭取題共用原Git/state真flock；只省去另一份內容相同的私有worktree複製。
        original_view = publisher._isolated_transaction_worktree
        original_collect = publisher.collect_ready_runs
        competing_results, compete_next_collect = [], []
        def view_scope(*args, **kwargs):
            if threading.current_thread().name == "competing-locale-seed":
                return nullcontext(root)
            return original_view(*args, **kwargs)
        def collect_with_competing_seed(*args, **kwargs):
            if compete_next_collect:
                compete_next_collect.pop()
                finished = threading.Event()
                errors = []
                before = {path: path.read_bytes() for path in (queue / "runs").glob("*.json")}
                def compete():
                    try:
                        competing_results.append(coordinator.seed_new_matrix_runs(actor, queue, runs,
                            locales=["en"], publisher_state_root=state_root))
                    except BaseException as error:
                        errors.append(error)
                    finally:
                        finished.set()
                worker = threading.Thread(target=compete, name="competing-locale-seed", daemon=True)
                worker.start()
                yielded = finished.wait(2)
                worker.join(0)
                assert yielded and not errors, "取題必須在Publisher持鎖時讓位"
                assert competing_results[-1] == {"status": "busy", "created": 0, "created_run_ids": []}
                assert {path: path.read_bytes() for path in (queue / "runs").glob("*.json")} == before
            return original_collect(*args, **kwargs)
        monkeypatch.setattr(publisher, "_isolated_transaction_worktree", view_scope)
        monkeypatch.setattr(publisher, "collect_ready_runs", collect_with_competing_seed)
        def seed():
            return coordinator.seed_new_matrix_runs(root, queue, runs, locales=["en"], min_active_runs=2,
                max_new_runs=1, publisher_state_root=state_root, publisher_journal=journal)
        first = seed()
        assert first["created"] == 1
        a_state = json.loads(coordinator._state_path(first["created_run_ids"][0], queue).read_text())
        a_brief = (Path(a_state["run_dir"]) / "brief.json").read_bytes()
        assert json.loads(a_brief)["articles"][0]["target"]["id"] == ROW_ID
        assert not any(r["id"] == ROW_ID for r in pipeline._registry_inventory(root))
        _complete(queue, a_state, a_payload)
        compete_next_collect.append(True)
        a_result = publisher.publish_ready_runs(root, queue, state_root, push=False, run_tests=False, release_gate=False)
        assert a_result["status"] == "PUBLISHED"
        a_pin = deepcopy(publisher._load_ledger(state_root)["published_runs"][0]["create_input"])
        a_record = next(r for r in multilingual._locale_inventory(root) if r["articleId"] == ROW_ID)
        _save_phase(evidence, "after-A", root, queue, state_root, {"status": a_result["status"], "pins": {a_state["run_id"]: a_pin}, "urls": [a_record["canonicalPath"]], "ledger_count": 1})
        _sync_private_origin(root, tmp_path)
        second_seed = seed()
        assert second_seed["created"] == 1, second_seed
        b_state = json.loads(coordinator._state_path(second_seed["created_run_ids"][0], queue).read_text())
        assert json.loads((Path(b_state["run_dir"]) / "brief.json").read_text())["articles"][0]["target"]["id"] == SECOND_ID
        _complete(queue, b_state, b_payload)
        compete_next_collect.append(True)
        b_result = publisher.publish_ready_runs(root, queue, state_root, push=False, run_tests=True, release_gate=False)
        assert b_result["status"] == "PUBLISHED" and b_result["run_ids"] == [b_state["run_id"]]
        _sync_private_origin(root, tmp_path)
        ledger = publisher._load_ledger(state_root)
        assert len(ledger["published_runs"]) == 2
        assert len(competing_results) == 2 and not compete_next_collect
        assert ledger["published_runs"][0]["create_input"] == a_pin
        assert (Path(a_state["run_dir"]) / "brief.json").read_bytes() == a_brief
        native = [r for r in multilingual._locale_inventory(root) if r.get("origin") == "native"]
        assert next(r for r in native if r["articleId"] == ROW_ID) == a_record
        assert len({r["canonicalPath"] for r in native if r["articleId"] in {ROW_ID, SECOND_ID}}) == 2
        metadata = publisher._locale_published_slot_metadata(root)
        originals = pipeline._registry_inventory(root)
        chinese = next(r for r in originals if not any(p["article_id"] == r["id"] and p["locale"] == "en" for p in metadata))
        source = source_article(); source.update(article_id=chinese["id"], canonical_path=chinese["path"])
        calls = []
        translations = multilingual.enqueue_article_translations(root, queue, source_run_id="unrelated-C", article_id=chinese["id"], locales=["en"], lane="i18n-new",
            source_loader=lambda *_: calls.append(True) or source, publisher_state_root=state_root, publisher_journal=journal)
        assert len(calls) == len(translations) == 1 and translations[0]["locale"] == "en"
        for label, identity, target in (
            ("same-id", ROW_ID, json.loads(a_brief)["articles"][0]["target"]),
            ("same-url", SECOND_ID, {**json.loads((Path(b_state["run_dir"]) / "brief.json").read_text())["articles"][0]["target"], "urlSlug": a_record["urlSlug"]}),
        ):
            template = json.loads(a_brief if label == "same-id" else (Path(b_state["run_dir"]) / "brief.json").read_bytes())
            template["run_id"] = "reoccupy-" + label
            template["articles"][0]["target"] = {**target, "id": identity}
            path = runs / template["run_id"] / "brief.json"; pipeline.write_json(path, template)
            with pytest.raises((publisher.PublishBlocked, ValueError), match="locale slot"):
                coordinator.register_run(path.parent, queue, publisher_state_root=state_root, publisher_journal=journal)
        _save_phase(evidence, "after-B-and-C", root, queue, state_root, {"status": b_result["status"], "pins": {r["run_id"]: r["create_input"] for r in ledger["published_runs"]}, "urls": [r["canonicalPath"] for r in native], "ledger_count": 2, "competing_seed": competing_results, "translation": translations, "source_loader": "test-owned source_article; admission only", "reoccupy_same_id_and_url": "rejected"})
        print(json.dumps({"A": a_result["status"], "B": b_result["status"], "ledger_count": 2, "translation_created": len(translations), "evidence": str(evidence)}))
