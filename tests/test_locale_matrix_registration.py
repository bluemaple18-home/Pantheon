from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import date
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_gemini_runner as runner
from scripts import agy_seo_copy_pipeline as pipeline
from scripts.agy_gemini_outbox import ExternalJobPending, create_external_request, run_pipeline_tick
from test_locale_matrix_snapshot import snapshot_repo, _commit, _write_sources


@pytest.mark.parametrize("locale", ["zh-TW", "en", "ja", "ko", "es", "th"])
def test_registered_create_dispatch_selects_only_zh_tw_description_parts(
    snapshot_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str,
) -> None:
    root, commit = snapshot_repo
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    if locale in {"es", "th"}:
        _write_sources(root, locale, locale)
        commit = _commit(root, f"補齊 {locale} 語系測試題庫")
    source = pipeline.build_locale_matrix_source(root, locale, commit)
    brief_path = pipeline.prepare_matrix_runs(
        root, "description-contract", output_root=tmp_path / "runs", limit=1,
        matrix_source=source, inventory_snapshot=[], as_of_date=date(2026, 12, 13),
    )[0]
    brief = json.loads(brief_path.read_text())
    queue = tmp_path / "queue"
    lane = queue / "lanes/new"
    state = coordinator.register_run(brief_path.parent, queue, publisher_state_root=tmp_path / "publisher-state")
    assert state["create_input"]["source"]["locale"] == locale

    with pytest.raises(ExternalJobPending) as pending:
        run_pipeline_tick(brief_path.parent, lane)
    request = json.loads((lane / "outbox" / f"{pending.value.job_id}.json").read_text())
    schema = request["response_schema"]
    description = schema["properties"]["articles"]["items"]["properties"]["description"]
    assert description["type"] == ("object" if locale == "zh-TW" else "string")
    if locale == "zh-TW":
        assert "各段以 12 到 18 個 Unicode 字元為目標" in request["prompt"]
    else:
        assert schema == pipeline.external_candidate_schema("create")
        assert request["prompt"] == pipeline._writer_prompt(brief)

    # 舊測試只驗到排隊，實際送稿前還會用登記的稿件重新核對一次。
    runner.validate_external_request(request)
    runner._validate_create_dispatch(lane, request)
    if locale == "zh-TW":
        generic = pipeline.public_model_brief(brief)
        marker = "public brief:\n"
        prefix, tail = request["prompt"].split(marker, 1)
        expected, end = json.JSONDecoder().raw_decode(tail)
        assert expected["writingPolicy"]["generation_profile"] != generic["writingPolicy"]["generation_profile"]
        for field in ("generation_profile", "articles"):
            changed = deepcopy(expected)
            if field == "generation_profile":
                changed["writingPolicy"][field] = generic["writingPolicy"][field]
            else:
                changed["articles"][0]["slot"] = "article-99"
            altered = prefix + marker + json.dumps(changed, ensure_ascii=False) + tail[end:]
            with pytest.raises(ValueError, match="differs from queued Writer"):
                runner._validate_create_dispatch(lane, {**request, "prompt": altered})

        monkeypatch.delenv("AGY_GEMINI_V4_BROKER", raising=False)
        calls = []

        def reply(field):
            # 此測試只驗送件與收件，不產出可公開的文章。
            if field["type"] == "object":
                return {key: reply(field["properties"][key]) for key in field["required"]}
            if field["type"] == "array":
                return [reply(field["items"]) for _ in range(field.get("minItems", 1))]
            assert field["type"] == "string"
            return "隔離回件"

        def observe(role, model, prompt, schema):
            calls.append((role, prompt, schema))
            return reply(schema)

        result = runner.process_once(lane, generate_json=observe, lane="new")
        assert result["status"] == "processed"
        response = json.loads((lane / "inbox" / f"{pending.value.job_id}.json").read_text())
        assert response["request_sha256"] == request["request_sha256"]
        assert calls == [("writer", request["prompt"], schema)]


@pytest.fixture
def registered_pair(snapshot_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """兩個真 Git 核准祖先快照皆有效，只替換同 run 的輸入。"""
    root, sha_a = snapshot_repo
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root, raising=False)
    source_a = pipeline.build_locale_matrix_source(root, "en", sha_a)
    _write_sources(root, "en", "approved B")
    sha_b = _commit(root, "approved fixture B")
    source_b = pipeline.build_locale_matrix_source(root, "en", sha_b)
    briefs = []
    for index, source in enumerate((source_a, source_b)):
        assert pipeline.load_pinned_locale_matrix_rows(root, source)
        paths = pipeline.prepare_matrix_runs(
            root, f"fixture-{index}", output_root=tmp_path / f"prepared-{index}",
            limit=1, matrix_source=source, inventory_snapshot=[], as_of_date=date(2026, 12, 13),
        )
        brief = json.loads(paths[0].read_text())
        brief["run_id"] = "registered-same-run"
        pipeline.validate_new_brief(brief)
        briefs.append(brief)
    run_dir, queue = tmp_path / "runs" / briefs[0]["run_id"], tmp_path / "queue"
    pipeline.write_json(run_dir / "brief.json", briefs[0])
    state = coordinator.register_run(run_dir, queue, publisher_state_root=tmp_path / "publisher-state")
    return {"root": root, "run_dir": run_dir, "queue": queue, "a": briefs[0], "b": briefs[1], "state": state, "publisher_state_root": tmp_path / "publisher-state"}


def test_real_git_a_to_b_reentry_refuses_and_preserves_a(registered_pair: dict) -> None:
    item = registered_pair
    path = coordinator._state_path(item["a"]["run_id"], item["queue"])
    before = path.read_bytes()
    assert coordinator._identity_envelope_from_brief(item["a"]) == coordinator._identity_envelope_from_brief(item["b"])
    pipeline.write_json(item["run_dir"] / "brief.json", item["b"])
    with pytest.raises(ValueError, match="create input"):
        coordinator.register_run(item["run_dir"], item["queue"], publisher_state_root=item["publisher_state_root"])
    assert path.read_bytes() == before
    assert item["state"]["create_input"] == {
        "schema_version": 1, "source": item["a"]["source"], "brief_sha256": pipeline.article_sha256(item["a"]),
    }
    assert item["state"]["identity_envelope"]["schema_version"] == 1
    assert "result" not in item["state"]


def test_new_state_missing_pin_is_rejected_without_backfill(registered_pair: dict) -> None:
    item = registered_pair
    path = coordinator._state_path(item["a"]["run_id"], item["queue"])
    state = deepcopy(item["state"])
    state.pop("create_input")
    pipeline.write_json(path, state)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="create input"):
        coordinator.register_run(item["run_dir"], item["queue"], publisher_state_root=item["publisher_state_root"])
    assert path.read_bytes() == before


def test_reservation_activation_uses_same_input_binding(registered_pair: dict, tmp_path: Path) -> None:
    item = registered_pair
    # 首次 pin 的正例使用獨立 authority；原 fixture 的同 slot owner 保留不動。
    queue = tmp_path / "reservation-private-queue"
    state_root = tmp_path / "reservation-private-state"
    original_path = coordinator._state_path(item["a"]["run_id"], item["queue"])
    original_bytes = original_path.read_bytes()
    brief = deepcopy(item["a"])
    brief["run_id"] = "reserved-run"
    staging = tmp_path / "staging" / brief["run_id"]
    target = tmp_path / "activated" / brief["run_id"]
    target.parent.mkdir()
    pipeline.write_json(staging / "brief.json", brief)
    coordinator._reserve_run_identity(brief["run_id"], target, queue, "correlation", "token")
    state = coordinator._activate_run_reservation(
        brief["run_id"], staging, target, queue, "correlation", "token", publisher_state_root=state_root,
    )
    assert state["create_input"] == pipeline.create_input_from_brief(brief)
    state_path = coordinator._state_path(brief["run_id"], queue)
    first_binding_bytes = state_path.read_bytes()
    replacement = deepcopy(item["b"])
    replacement["run_id"] = brief["run_id"]
    pipeline.validate_new_brief(replacement)
    pipeline.validate_locale_matrix_brief(item["root"], replacement)
    pipeline.write_json(target / "brief.json", replacement)
    with pytest.raises(ValueError, match="create input"):
        coordinator.register_run(target, queue, publisher_state_root=state_root)
    assert state_path.read_bytes() == first_binding_bytes
    assert len(list((queue / "runs").glob("*.json"))) == 1
    assert original_path.read_bytes() == original_bytes


class _NeverClient:
    def __init__(self, queue: Path):
        self.queue_root = queue
        self.calls = 0

    def generate_json(self, *_args, **_kwargs):
        self.calls += 1
        raise AssertionError("替換 brief 不得送出模型請求")


def test_direct_sender_cannot_skip_registration_check(registered_pair: dict) -> None:
    item = registered_pair
    pipeline.write_json(item["run_dir"] / "brief.json", item["b"])
    client = _NeverClient(item["queue"])
    with pytest.raises(ValueError, match="create input"):
        pipeline.run_writer_reviewer(item["run_dir"], client, max_repairs=0)
    assert client.calls == 0


def test_coordinator_tick_checks_actual_brief_before_sender(registered_pair: dict) -> None:
    item = registered_pair
    pipeline.write_json(item["run_dir"] / "brief.json", item["b"])
    called = []
    def tick(*args):
        called.append(args)
        raise AssertionError("不得呼叫 sender")
    assert coordinator._advance(item["queue"], item["state"], tick) == "failed"
    assert called == []


def test_runner_checks_pin_before_provider_attempt(registered_pair: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    item = registered_pair
    monkeypatch.delenv("AGY_GEMINI_V4_BROKER", raising=False)
    jobs = item["queue"] / "lanes" / "new"
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}
    create_external_request(
        jobs, namespace=hashlib.sha256(item["a"]["run_id"].encode()).hexdigest()[:24],
        role="writer", model="gemini-3.5-flash-lite", prompt=pipeline._writer_prompt(item["a"]), response_schema=schema,
    )
    pipeline.write_json(item["run_dir"] / "brief.json", item["b"])
    calls = []
    def generate(*args):
        calls.append(args)
        return {"ok": True}
    result = runner.process_once(jobs, generate_json=generate, lane="new")
    assert result["status"] == "failed"
    assert calls == []


def test_publisher_cannot_freeze_replacement_as_new_baseline(registered_pair: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    item = registered_pair
    state = deepcopy(item["state"])
    state["status"] = "complete"
    state["result"] = {"candidate": str(item["run_dir"] / "candidate.json")}
    candidate = {"schema_version": 1, "run_id": state["run_id"], "mode": "create", "articles": [item["a"]["articles"][0]["target"]]}
    review = {"run_id": state["run_id"], "articles": []}
    path = coordinator._state_path(state["run_id"], item["queue"])
    pipeline.write_json(path, state)
    pipeline.write_json(item["run_dir"] / "candidate.json", candidate)
    pipeline.write_json(item["run_dir"] / "review.json", review)
    pipeline.write_json(item["run_dir"] / "brief.json", item["b"])
    monkeypatch.setattr(publisher, "_selected_run_files", lambda *_args, **_kwargs: [path])
    monkeypatch.setattr(publisher, "_validate_formal_runtime", lambda *_args: None)
    def git(_root, _args, _input=None):
        return "f" * 40
    with pytest.raises(publisher.PublishBlocked, match="create input"):
        publisher._freeze_publish_revalidation(item["root"], item["queue"], tmp_path / "state", [(state, candidate, review)], "f" * 40, "create", git)


def test_new_prompt_cannot_downgrade_through_existing_legacy_namespace(registered_pair: dict) -> None:
    item = registered_pair
    state = deepcopy(item["state"])
    state.pop("create_input")
    legacy = deepcopy(item["a"])
    legacy["source"] = {"type": "matrix", "paths": [pipeline.MATRIX_PLAN.as_posix(), pipeline.MATRIX_V2_PLAN.as_posix()]}
    pipeline.write_json(item["run_dir"] / "brief.json", legacy)
    pipeline.write_json(coordinator._state_path(state["run_id"], item["queue"]), state)
    request = {"namespace": hashlib.sha256(state["run_id"].encode()).hexdigest()[:24],
               "role": "writer", "prompt": pipeline._writer_prompt(item["a"])}
    with pytest.raises(ValueError, match="create input"):
        runner._validate_create_dispatch(item["queue"] / "lanes" / "new", request)
    request["prompt"] = pipeline._writer_prompt(legacy)
    runner._validate_create_dispatch(item["queue"] / "lanes" / "new", request)


@pytest.mark.parametrize("queued", ["a", "b"])
def test_runner_accepts_original_prompt_and_rejects_stale_other_snapshot(registered_pair: dict, monkeypatch: pytest.MonkeyPatch, queued: str) -> None:
    item = registered_pair
    monkeypatch.delenv("AGY_GEMINI_V4_BROKER", raising=False)
    jobs = item["queue"] / "lanes" / "new"
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}
    create_external_request(
        jobs, namespace=hashlib.sha256(item["a"]["run_id"].encode()).hexdigest()[:24],
        role="writer", model="gemini-3.5-flash-lite", prompt=pipeline._writer_prompt(item[queued]), response_schema=schema,
    )
    calls = []
    def generate(*args):
        calls.append(args)
        return {"ok": True}
    result = runner.process_once(jobs, generate_json=generate, lane="new")
    assert result["status"] == ("processed" if queued == "a" else "failed")
    assert len(calls) == (1 if queued == "a" else 0)


@pytest.mark.parametrize("replacement_mode", ["optimize", "rewrite_existing_body"])
def test_registered_create_cannot_bypass_pin_by_switching_mode(registered_pair: dict, replacement_mode: str) -> None:
    item = registered_pair
    if replacement_mode == "optimize":
        replacement = {
            "schema_version": 1, "run_id": item["a"]["run_id"], "mode": "optimize",
            "allowed_fields": ["title", "description", "answer"],
            "articles": [{"article_id": "TOPIC-FIRST", "canonical_path": "/articles/astrology/astrology-0001",
                          "source_file": "app/web/static/fixture.js",
                          "current": {"title": "既有標題", "description": "既有說明", "answer": "既有答案"}}],
        }
        pipeline.validate_optimize_brief(replacement)
    else:
        from test_agy_seo_copy_pipeline import make_rewrite_brief
        replacement = make_rewrite_brief("TOPIC-FIRST")
        replacement["run_id"] = item["a"]["run_id"]
        pipeline.validate_rewrite_brief(replacement)
    state_path = coordinator._state_path(item["a"]["run_id"], item["queue"])
    original_state = state_path.read_bytes()
    pipeline.write_json(item["run_dir"] / "brief.json", replacement)
    client = _NeverClient(item["queue"])
    with pytest.raises(ValueError, match="create input"):
        pipeline.run_writer_reviewer(item["run_dir"], client, max_repairs=0)
    assert client.calls == 0
    assert state_path.read_bytes() == original_state
