from __future__ import annotations

import json
import hashlib
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_seo_copy_pipeline as pipeline
from test_agy_multilingual_pipeline import source_article
from test_locale_matrix_ownership import owner_context, _register_native
from test_locale_matrix_snapshot import snapshot_repo


def _source() -> dict:
    """僅用測試自有正文替身，不呼叫 C1 loader/cache 或 provider。"""
    source = source_article()
    source["article_id"] = "TOPIC-FIRST"
    return source


def test_native_owner_blocks_translation_before_body_loader(owner_context: dict) -> None:
    context = owner_context
    owner_brief, owner = _register_native(context, "native-owner")
    owner_path = context["queue"] / "runs" / (hashlib.sha256(owner["run_id"].encode()).hexdigest()[:24] + ".json")
    before = {path: path.read_bytes() for path in (owner_brief, owner_path)}
    calls = []
    def source_loader(*args):
        calls.append(args)
        return _source()
    records = multilingual.enqueue_article_translations(
        context["root"], context["queue"], source_run_id="translation-source", article_id="TOPIC-FIRST",
        locales=["en"], lane="i18n-new", source_loader=source_loader,
        publisher_state_root=context["state_root"],
    )
    print(json.dumps({"body_loader_calls": len(calls), "returned_records": len(records),
                      "queue_states": len(list((context["queue"] / "runs").glob("*.json")))}))
    assert calls == []
    assert records == []
    assert {path: path.read_bytes() for path in before} == before
    assert len(list((context["queue"] / "runs").glob("*.json"))) == 1


def _enqueue(context: dict, **kwargs) -> list[dict]:
    return multilingual.enqueue_article_translations(
        context["root"], context["queue"], source_run_id=kwargs.pop("source_run_id", "translation-source"),
        article_id="TOPIC-FIRST", lane=kwargs.pop("lane", "i18n-new"),
        source_loader=kwargs.pop("source_loader", lambda *_: _source()),
        publisher_state_root=context["state_root"], **kwargs,
    )


def test_clear_locales_are_idempotent_without_native_owner(owner_context: dict) -> None:
    context = owner_context
    records = _enqueue(context)
    before = {path: path.read_bytes() for path in context["queue"].rglob("*") if path.is_file()}
    assert [record["locale"] for record in records] == ["en", "ja", "ko"]
    assert _enqueue(context) == records
    assert {path: path.read_bytes() for path in before} == before
    assert len(list((context["queue"] / "runs").glob("*.json"))) == 3


def test_native_en_skips_body_but_other_locales_continue(owner_context: dict) -> None:
    context = owner_context
    owner_brief, owner = _register_native(context, "native-owner")
    owner_path = coordinator._state_path(owner["run_id"], context["queue"])
    before = {path: path.read_bytes() for path in (owner_brief, owner_path)}
    calls = []
    records = _enqueue(context, source_loader=lambda *args: calls.append(args) or _source())
    assert [record["locale"] for record in records] == ["ja", "ko"]
    assert len(calls) == 2
    assert len(list((context["queue"] / "runs").glob("*.json"))) == 3
    assert {path: path.read_bytes() for path in before} == before


_LOCK_PROBE = r'''
import json, sys
from pathlib import Path
from scripts import agy_content_publisher as publisher
journal = publisher.MutationJournal(Path(sys.argv[1]), publisher.run_git)
with journal.state_scope(Path(sys.argv[2])) as admitted:
    print(json.dumps({"admitted": admitted}))
'''


def test_original_journal_borrowed_and_shared_locks_cover_body_and_state_write(owner_context: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    context = owner_context
    journal = publisher.MutationJournal(context["root"], publisher.run_git)
    writes, briefs = [], []
    original_write = multilingual._atomic_write_json
    original_brief_write = pipeline.write_json
    with journal.state_scope(context["state_root"]) as admitted:
        assert admitted
        locks = journal._locks
        def loader(*args):
            assert journal._locks is locks
            result = subprocess.run(
                [sys.executable, "-c", _LOCK_PROBE, str(context["root"]), str(context["state_root"])],
                check=True, text=True, capture_output=True, timeout=10,
            )
            assert json.loads(result.stdout) == {"admitted": False}
            return _source()
        def write(path, value):
            assert journal._locks is locks
            writes.append(path)
            return original_write(path, value)
        def brief_write(path, value):
            if path.name == "brief.json":
                assert journal._locks is locks
                briefs.append(path)
            return original_brief_write(path, value)
        def no_second_flock(*args):
            raise AssertionError("same journal must not acquire another flock FD")
        with monkeypatch.context() as scope:
            scope.setattr(publisher.fcntl, "flock", no_second_flock)
            scope.setattr(multilingual, "_atomic_write_json", write)
            scope.setattr(pipeline, "write_json", brief_write)
            records = multilingual.enqueue_article_translations(
                context["root"], context["queue"], source_run_id="translation-source", article_id="TOPIC-FIRST",
                locales=["ja"], lane="i18n-new", source_loader=loader, publisher_journal=journal,
            )
        assert journal._scope_active and journal._locks is locks
        assert len(records) == len(writes) == len(briefs) == 1
    other = publisher.MutationJournal(context["root"], publisher.run_git)
    with other.state_scope(context["state_root"]) as admitted:
        assert admitted


def test_missing_explicit_root_rejects_before_body_or_control_write(owner_context: dict) -> None:
    context = owner_context
    calls = []
    with pytest.raises(ValueError, match="publisher_state_root"):
        multilingual.enqueue_article_translations(
            context["root"], context["queue"], source_run_id="missing-root", article_id="TOPIC-FIRST",
            locales=["en"], lane="i18n-new", source_loader=lambda *args: calls.append(args) or _source(),
        )
    assert calls == []
    assert not context["queue"].exists()
    assert not context["state_root"].exists()


def test_invalid_formal_runtime_rejected_before_lockfile(owner_context: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    context = owner_context
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    calls = []
    with pytest.raises((publisher.formal_runtime.RuntimeManifestError, ValueError, OSError)):
        _enqueue(context, locales=["en"], source_loader=lambda *args: calls.append(args) or _source())
    assert calls == []
    assert not context["state_root"].exists()
    assert not context["queue"].exists()


def test_publisher_seed_passes_same_root_and_journal(owner_context: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    context = owner_context
    pipeline.write_json(context["state_root"] / "ledger.json", {
        "schema_version": 1, "published_runs": [{"run_id": "translation-source", "article_ids": ["TOPIC-FIRST"],
                                                  "translation_seed_status": "pending"}],
    })
    original = multilingual.enqueue_article_translations
    seen = []
    journal = publisher.MutationJournal(context["root"], publisher.run_git)
    def enqueue(*args, **kwargs):
        assert kwargs["publisher_journal"] is journal
        assert kwargs["publisher_state_root"] == context["state_root"]
        seen.append(kwargs)
        return original(*args, **kwargs, source_loader=lambda *_: _source())
    monkeypatch.setattr(multilingual, "enqueue_article_translations", enqueue)
    with journal.state_scope(context["state_root"]) as admitted:
        assert admitted
        locks = journal._locks
        runs = publisher._seed_pending_translations(
            context["root"], context["queue"], context["state_root"], publisher_journal=journal,
        )
        assert journal._scope_active and journal._locks is locks
    assert len(seen) == 1 and len(runs) == 3
    assert publisher._load_ledger(context["state_root"])["published_runs"][0]["translation_seed_status"] == "seeded"


@pytest.mark.parametrize("borrowed", [False, True])
def test_fresh_ja_normal_entry_forwards_control_root(owner_context: dict, monkeypatch: pytest.MonkeyPatch, borrowed: bool) -> None:
    context = owner_context
    monkeypatch.setattr(publisher, "legacy_article_ids", lambda _: set())
    journal = publisher.MutationJournal(context["root"], publisher.run_git)
    original = multilingual.enqueue_article_translations
    def enqueue(*args, **kwargs):
        assert kwargs["publisher_state_root"] == context["state_root"]
        assert kwargs["publisher_journal"] is (journal if borrowed else None)
        return original(*args, **kwargs, source_loader=lambda *_: _source())
    monkeypatch.setattr(multilingual, "enqueue_article_translations", enqueue)
    with journal.state_scope(context["state_root"]) if borrowed else nullcontext(True):
        record = publisher.prepare_exact_fresh_ja_translation_run(
            context["root"], context["queue"], context["state_root"], "translation-source", "TOPIC-FIRST",
            **({"publisher_journal": journal} if borrowed else {}),
        )
        assert record["locale"] == "ja"
        if borrowed:
            assert journal._scope_active and journal._locks is not None


def _cross_article_native_owner(context: dict, canonical: str) -> tuple[dict, dict]:
    """原文 metadata 與 native 來自不同文章；僅比既有 URL，不讀正文。"""
    from test_locale_matrix_snapshot import _commit

    article_id = "ASC-AQUARIUS"
    registry = context["root"] / "app/web/static/article-registry.js"
    registry.write_text(
        "export const listArticleRecords = () => "
        + json.dumps([{"id": article_id, "path": canonical}])
        + "; export const getArticlePath = r => r.path;", encoding="utf-8",
    )
    _commit(context["root"], "published original metadata for translation URL")
    brief_path, state = _register_native(context, "native-url-owner")
    state_path = coordinator._state_path(state["run_id"], context["queue"])
    target = json.loads(brief_path.read_text())["articles"][0]["target"]
    assert target["id"] != article_id
    assert "/en" + publisher._article_path(target) == "/en/articles/astrology/astrology-0001"
    source = _source()
    source["article_id"], source["canonical_path"] = article_id, canonical
    before = {path: path.read_bytes() for path in (brief_path, state_path)}
    return source, before


def test_different_article_native_keeps_same_translation_url_before_body(owner_context: dict) -> None:
    context = owner_context
    canonical = "/articles/astrology/astrology-0001"
    source, before = _cross_article_native_owner(context, canonical)
    calls = []
    journal = publisher.MutationJournal(context["root"], publisher.run_git)
    with journal.state_scope(context["state_root"]) as admitted:
        assert admitted
        locks = journal._locks
        records = multilingual.enqueue_article_translations(
            context["root"], context["queue"], source_run_id="legacy-rewrite-source", article_id=source["article_id"],
            locales=["en"], lane="i18n-rewrite", source_loader=lambda *args: calls.append(args) or source,
            publisher_state_root=context["state_root"], publisher_journal=journal,
        )
        assert journal._scope_active and journal._locks is locks
    print(json.dumps({"native_article_id": "TOPIC-FIRST", "translation_article_id": source["article_id"],
                      "native_url": "/en/articles/astrology/astrology-0001", "translation_url": "/en" + canonical,
                      "body_loader_calls": len(calls), "returned_records": len(records),
                      "queue_states": len(list((context["queue"] / "runs").glob("*.json"))), "provider_used": False}))
    assert calls == []
    assert records == []
    assert {path: path.read_bytes() for path in before} == before
    assert len(list((context["queue"] / "runs").glob("*.json"))) == 1
    assert not (context["queue"] / "translation-runs").exists()


@pytest.mark.parametrize(("canonical", "locale"), [
    ("/articles/astrology/astrology-0002", "en"),
    ("/articles/astrology/astrology-0001", "ja"),
])
def test_other_translation_url_or_locale_can_continue(owner_context: dict, canonical: str, locale: str) -> None:
    context = owner_context
    source, before = _cross_article_native_owner(context, canonical)
    calls = []
    records = multilingual.enqueue_article_translations(
        context["root"], context["queue"], source_run_id="legacy-rewrite-source", article_id=source["article_id"],
        locales=[locale], lane="i18n-rewrite", source_loader=lambda *args: calls.append(args) or source,
        publisher_state_root=context["state_root"],
    )
    assert len(calls) == 1
    assert [record["locale"] for record in records] == [locale]
    assert len(list((context["queue"] / "runs").glob("*.json"))) == 2
    assert {path: path.read_bytes() for path in before} == before
