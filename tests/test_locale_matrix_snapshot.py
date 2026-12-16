from __future__ import annotations

import json
import os
import shlex
import subprocess
from copy import deepcopy
from datetime import date
from pathlib import Path

import pytest

from scripts import agy_seo_copy_pipeline as pipeline


MATRIX_ROOT = Path("artifacts/fortune_council/content_seo_execution/evidence/locale_matrices")


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=LM02 Fixture", "-c", "user.email=lm02@example.invalid", *arguments],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _paths(locale: str) -> list[str]:
    if locale == "zh-TW":
        return [pipeline.MATRIX_PLAN.as_posix(), pipeline.MATRIX_V2_PLAN.as_posix()]
    return [(MATRIX_ROOT / locale / name).as_posix() for name in ("cluster_plan.md", "content-matrix-v2.json")]


def _write_sources(root: Path, locale: str, label: str) -> None:
    """隔離 Git fixture 具有兩筆同 category 的題目及 legacy/V2 同 ID。"""
    legacy, structured = (root / path for path in _paths(locale))
    legacy.parent.mkdir(parents=True, exist_ok=True)
    structured.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(f"| P1 | TOPIC-FIRST | legacy {label} | legacy title | informational |\n", encoding="utf-8")
    rows = [{
        "id": f"TOPIC-{suffix}", "priority": "P1", "primaryKeyword": f"{label} {suffix}",
        "title": f"{label} title {suffix}", "intent": f"{label} intent",
        "family": "zodiac", "entityType": "zodiac_sign", "entity": "aries",
        "scenario": "work", "section": "astro", "product": "astro", "category": "astrology",
    } for suffix in ("FIRST", "SECOND")]
    structured.write_text(json.dumps({"schemaVersion": "content-matrix-v2.0", "total": 2, "rows": rows}), encoding="utf-8")


def _commit(root: Path, message: str) -> str:
    """僅提交測試暫存 repository，不操作專案 Git。"""
    _git(root, "add", ".")
    _git(root, "commit", "-qm", message)
    sha = _git(root, "rev-parse", "HEAD")
    _git(root, "update-ref", "refs/remotes/origin/main", sha)
    return sha


@pytest.fixture
def snapshot_repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repository"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    metadata = root / "app/web/static"
    metadata.mkdir(parents=True)
    (metadata / "article-registry.js").write_text(
        "export const listArticleRecords = () => []; export const getArticlePath = r => r.path;", encoding="utf-8",
    )
    (metadata / "article-locales.js").write_text(
        "export const listArticleLocaleRecords = () => []; export const localizedArticlePath = (p,l) => '/' + l + p;", encoding="utf-8",
    )
    for locale in ("zh-TW", "en", "ja", "ko"):
        _write_sources(root, locale, locale)
    return root, _commit(root, "approved fixture A")


@pytest.mark.parametrize("locale", ["zh-TW", "en", "ja", "ko"])
def test_source_tuple_uses_exact_approved_paths_and_git_blobs(snapshot_repo: tuple[Path, str], locale: str) -> None:
    root, sha = snapshot_repo
    paths = _paths(locale)
    source = pipeline.build_locale_matrix_source(root, locale, sha)
    assert source == {
        "type": "locale_matrix", "locale": locale, "commit_sha": sha, "paths": paths,
        "blobs": {path: _git(root, "rev-parse", f"{sha}:{path}") for path in paths},
    }
    rows = pipeline.load_pinned_locale_matrix_rows(root, source)
    assert [row["id"] for row in rows] == ["TOPIC-FIRST", "TOPIC-SECOND"]
    assert rows[0]["primaryKeyword"] == f"{locale} FIRST"
    assert rows[1]["intent"] == f"{locale} intent"


def test_fixed_snapshot_survives_main_advance_and_dirty_or_missing_worktree(snapshot_repo: tuple[Path, str]) -> None:
    root, sha = snapshot_repo
    source = pipeline.build_locale_matrix_source(root, "en", sha)
    expected = pipeline.load_pinned_locale_matrix_rows(root, source)
    _write_sources(root, "en", "version B")
    newer = _commit(root, "approved fixture B")
    assert newer != sha
    _write_sources(root, "en", "dirty C")
    for path in _paths("en"):
        (root / path).unlink()
    assert pipeline.load_pinned_locale_matrix_rows(root, source) == expected
    assert pipeline.build_locale_matrix_source(root, "en", sha) == source
    assert pipeline.load_pinned_locale_matrix_rows(root, pipeline.build_locale_matrix_source(root, "en", newer))[0]["title"] == "version B title FIRST"


@pytest.mark.parametrize("mutation", ["commit_alias", "missing_commit", "wrong_blob", "missing_blob", "cross_locale", "draft", "extra", "reordered_paths", "absolute_path"])
def test_tampered_source_tuple_rejected(snapshot_repo: tuple[Path, str], mutation: str) -> None:
    root, sha = snapshot_repo
    source = deepcopy(pipeline.build_locale_matrix_source(root, "en", sha))
    first_path = source["paths"][0]
    if mutation == "commit_alias":
        source["commit_sha"] = "HEAD"
    elif mutation == "missing_commit":
        source["commit_sha"] = "0" * 40
    elif mutation == "wrong_blob":
        source["blobs"][first_path] = source["blobs"][source["paths"][1]]
    elif mutation == "missing_blob":
        source["blobs"].pop(first_path)
    elif mutation == "cross_locale":
        source["locale"] = "ja"
    elif mutation == "draft":
        source["paths"][0] = str(Path(first_path).parent / "draft" / "cluster_plan.md")
    elif mutation == "extra":
        source["unapproved"] = True
    elif mutation == "reordered_paths":
        source["paths"].reverse()
    else:
        source["paths"][0] = str(root / first_path)
    with pytest.raises(ValueError, match="locale matrix"):
        pipeline.load_pinned_locale_matrix_rows(root, source)


@pytest.mark.parametrize("locale", ["zh", "EN", "en/draft", "../en"])
def test_source_builder_rejects_unsupported_locale(snapshot_repo: tuple[Path, str], locale: str) -> None:
    root, sha = snapshot_repo
    with pytest.raises(ValueError, match="locale"):
        pipeline.build_locale_matrix_source(root, locale, sha)


def test_non_main_ancestor_rejected(snapshot_repo: tuple[Path, str]) -> None:
    root, old_sha = snapshot_repo
    _write_sources(root, "en", "side branch")
    new_sha = _commit(root, "not yet approved on main")
    _git(root, "update-ref", "refs/remotes/origin/main", old_sha)
    with pytest.raises(ValueError, match="ancestor"):
        pipeline.build_locale_matrix_source(root, "en", new_sha)


def test_missing_main_ref_does_not_fall_back_to_head(snapshot_repo: tuple[Path, str]) -> None:
    root, sha = snapshot_repo
    _git(root, "update-ref", "-d", "refs/remotes/origin/main")
    with pytest.raises(ValueError, match="locale matrix"):
        pipeline.build_locale_matrix_source(root, "en", sha)


@pytest.mark.parametrize("object_kind", ["blob", "tag"])
def test_sha40_must_name_a_commit_object(snapshot_repo: tuple[Path, str], object_kind: str) -> None:
    root, sha = snapshot_repo
    if object_kind == "blob":
        sha = _git(root, "rev-parse", f"{sha}:{_paths('en')[0]}")
    else:
        _git(root, "tag", "-a", "fixture-tag", "-m", "fixture")
        sha = _git(root, "rev-parse", "refs/tags/fixture-tag")
    with pytest.raises(ValueError, match="commit"):
        pipeline.build_locale_matrix_source(root, "en", sha)


@pytest.mark.parametrize("file_kind", ["symlink", "directory", "missing"])
def test_committed_source_must_be_regular_blob(snapshot_repo: tuple[Path, str], file_kind: str) -> None:
    root, _ = snapshot_repo
    path = root / _paths("en")[0]
    path.unlink()
    if file_kind == "symlink":
        path.symlink_to("../ja/cluster_plan.md")
    elif file_kind == "directory":
        path.mkdir()
        (path / "nested.md").write_text("fixture", encoding="utf-8")
    sha = _commit(root, f"fixture {file_kind}")
    with pytest.raises(ValueError, match="locale matrix"):
        pipeline.build_locale_matrix_source(root, "en", sha)


def test_committed_draft_cannot_replace_missing_approved_source(snapshot_repo: tuple[Path, str]) -> None:
    root, _ = snapshot_repo
    for path in _paths("en"):
        approved = root / path
        draft = approved.parent / "draft" / approved.name
        draft.parent.mkdir(exist_ok=True)
        draft.write_bytes(approved.read_bytes())
        approved.unlink()
    sha = _commit(root, "only committed draft remains")
    with pytest.raises(ValueError, match="locale matrix"):
        pipeline.build_locale_matrix_source(root, "en", sha)


def test_duplicate_v2_ids_still_rejected_at_fixed_snapshot(snapshot_repo: tuple[Path, str]) -> None:
    root, _ = snapshot_repo
    path = root / _paths("en")[1]
    payload = json.loads(path.read_text())
    payload["rows"][1]["id"] = payload["rows"][0]["id"]
    path.write_text(json.dumps(payload))
    sha = _commit(root, "duplicate fixture IDs")
    source = pipeline.build_locale_matrix_source(root, "en", sha)
    with pytest.raises(ValueError, match="ids must be unique"):
        pipeline.load_pinned_locale_matrix_rows(root, source)


def test_fixed_targets_do_not_consult_live_inventory_or_date(snapshot_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    root, sha = snapshot_repo
    rows = pipeline.load_pinned_locale_matrix_rows(root, pipeline.build_locale_matrix_source(root, "en", sha))
    def forbidden_live_inventory(_: Path) -> list:
        raise AssertionError("固定模式不可讀即時 inventory")
    monkeypatch.setattr(pipeline, "_registry_inventory", forbidden_live_inventory)
    inventory = [{"id": "OLD", "path": "/en/articles/astrology/astrology-0040"}]
    targets = pipeline._matrix_targets(root, rows, inventory_snapshot=inventory, as_of_date=date(2026, 12, 13))
    assert targets["TOPIC-FIRST"]["serial"] == "astrology-0041"
    assert targets["TOPIC-SECOND"] == {
        "id": "TOPIC-SECOND", "section": "astro", "product": "astro", "slug": "topic-second",
        "serial": "astrology-0042", "urlSlug": "astrology-0042", "published": "2026-12-13",
        "updated": "2026-12-13", "primaryKeyword": "en SECOND",
    }
    assert inventory == [{"id": "OLD", "path": "/en/articles/astrology/astrology-0040"}]


@pytest.mark.parametrize("provided", ["inventory", "date"])
def test_fixed_target_inputs_must_be_supplied_together(snapshot_repo: tuple[Path, str], provided: str) -> None:
    root, _ = snapshot_repo
    options = {"inventory_snapshot": []} if provided == "inventory" else {"as_of_date": date(2026, 12, 13)}
    with pytest.raises(ValueError, match="fixed"):
        pipeline._matrix_targets(root, [], **options)


def test_pinned_prepare_second_row_matches_full_backlog_target(snapshot_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, sha = snapshot_repo
    source = pipeline.build_locale_matrix_source(root, "en", sha)
    def forbidden_live_inventory(_: Path) -> list:
        raise AssertionError("固定模式不可讀即時 inventory")
    monkeypatch.setattr(pipeline, "_registry_inventory", forbidden_live_inventory)
    options = {"matrix_source": source, "inventory_snapshot": [], "as_of_date": date(2026, 12, 13)}
    batch_paths = pipeline.prepare_matrix_runs(root, "batch", output_root=tmp_path / "batch", **options)
    single_paths = pipeline.prepare_matrix_runs(
        root, "single", output_root=tmp_path / "single", exclude_ids={"TOPIC-FIRST"}, **options,
    )
    batch = [item for path in batch_paths for item in json.loads(path.read_text())["articles"]]
    single = json.loads(single_paths[0].read_text())
    assert single["source"] == source
    assert single["articles"][0] == batch[1]
    assert single["articles"][0]["target"]["serial"] == "astrology-0002"
    assert single["articles"][0]["target"]["published"] == "2026-12-13"
    expected = pipeline._matrix_targets(root, pipeline.load_pinned_locale_matrix_rows(root, source), inventory_snapshot=[], as_of_date=date(2026, 12, 13))
    expected["TOPIC-SECOND"].update(slug="topic-second", urlSlug="topic-second")
    assert single["articles"][0]["target"] == expected["TOPIC-SECOND"]


@pytest.mark.parametrize("missing", ["inventory_snapshot", "as_of_date"])
def test_pinned_prepare_requires_all_fixed_inputs(snapshot_repo: tuple[Path, str], tmp_path: Path, missing: str) -> None:
    root, sha = snapshot_repo
    options = {
        "matrix_source": pipeline.build_locale_matrix_source(root, "en", sha),
        "inventory_snapshot": [], "as_of_date": date(2026, 12, 13),
    }
    options.pop(missing)
    with pytest.raises(ValueError, match="fixed"):
        pipeline.prepare_matrix_runs(root, "incomplete", output_root=tmp_path / "output", **options)
    assert not (tmp_path / "output").exists()


def test_pinned_retry_does_not_overwrite_old_target_when_date_and_inventory_advance(snapshot_repo: tuple[Path, str], tmp_path: Path) -> None:
    root, sha = snapshot_repo
    source = pipeline.build_locale_matrix_source(root, "en", sha)
    output = tmp_path / "runs"
    paths = pipeline.prepare_matrix_runs(root, "retry", output_root=output, matrix_source=source,
                                         inventory_snapshot=[], as_of_date=date(2026, 12, 13))
    before = {path: path.read_bytes() for path in paths}
    with pytest.raises(ValueError, match="already|reuse"):
        pipeline.prepare_matrix_runs(root, "retry", output_root=output, matrix_source=source,
                                     inventory_snapshot=[{"id": "OTHER", "path": "/en/articles/astrology/astrology-0090"}],
                                     as_of_date=date(2030, 1, 1))
    assert {path: path.read_bytes() for path in paths} == before


def test_actual_adapter_second_row_matches_batch_target(snapshot_repo: tuple[Path, str], tmp_path: Path) -> None:
    from scripts import agy_gemini_coordinator as coordinator
    root, sha = snapshot_repo
    source = pipeline.build_locale_matrix_source(root, "en", sha)
    options = {"matrix_source": source, "inventory_snapshot": [], "as_of_date": date(2026, 12, 13)}
    paths = pipeline.prepare_matrix_runs(root, "batch-parity", output_root=tmp_path / "batch-parity", **options)
    batch = [article for path in paths for article in json.loads(path.read_text())["articles"]]
    actual = coordinator._create_run_adapter_new_brief(
        root, {"article_id": "TOPIC-SECOND", "locale": "en", "campaign_version": "fixture-v1"},
        "single-parity", **options,
    )
    assert actual["source"] == source
    assert actual["articles"][0] == batch[1]
    assert len(actual["articles"][0]["target"]) == 9
    assert actual["articles"][0]["target"]["serial"] == "astrology-0002"


@pytest.mark.parametrize("injection", ["git_dir", "git_dir_and_work_tree", "common_dir", "object_directory", "alternates", "work_tree"])
def test_git_environment_cannot_replace_requested_repository(
    snapshot_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, injection: str,
) -> None:
    """兩個自有 Git repo 的 refs／objects 不可被 ambient 環境互換。"""
    root, sha_a = snapshot_repo
    expected = pipeline.build_locale_matrix_source(root, "en", sha_a)
    other = tmp_path / "other-repository"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    _write_sources(other, "en", "other repository")
    sha_b = _commit(other, "other approved fixture")
    settings = {
        "git_dir": {"GIT_DIR": str(other / ".git")},
        "git_dir_and_work_tree": {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)},
        "common_dir": {"GIT_COMMON_DIR": str(other / ".git")},
        "object_directory": {"GIT_OBJECT_DIRECTORY": str(other / ".git/objects")},
        "alternates": {"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(other / ".git/objects")},
        "work_tree": {"GIT_WORK_TREE": str(other)},
    }[injection]
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="locale matrix"):
        pipeline.build_locale_matrix_source(root, "en", sha_b)
    assert pipeline.build_locale_matrix_source(root, "en", sha_a) == expected
    assert pipeline.load_pinned_locale_matrix_rows(root, expected)[0]["title"] == "en title FIRST"
    assert all(os.environ[key] == value for key, value in settings.items())


def test_git_environment_config_injection_does_not_change_source(
    snapshot_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, sha = snapshot_repo
    expected = pipeline.build_locale_matrix_source(root, "en", sha)
    poison = tmp_path / "injected-gitconfig"
    poison.write_text("[broken config\n", encoding="utf-8")
    settings = {
        "GIT_CONFIG_GLOBAL": str(poison), "GIT_CONFIG_SYSTEM": str(poison),
        "GIT_CONFIG_COUNT": "invalid-count", "GIT_CONFIG_KEY_0": "core.worktree",
        "GIT_CONFIG_VALUE_0": str(tmp_path), "GIT_CONFIG_PARAMETERS": "invalid config arguments",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    assert pipeline.build_locale_matrix_source(root, "en", sha) == expected
    assert all(os.environ[key] == value for key, value in settings.items())


def test_replace_ref_cannot_change_pinned_commit_content(snapshot_repo: tuple[Path, str]) -> None:
    root, sha = snapshot_repo
    source = pipeline.build_locale_matrix_source(root, "en", sha)
    _write_sources(root, "en", "replacement")
    _commit(root, "replacement content fixture")
    tree = _git(root, "rev-parse", "HEAD^{tree}")
    replacement = _git(root, "commit-tree", tree, "-m", "orphan replacement fixture")
    _git(root, "replace", sha, replacement)
    assert pipeline.build_locale_matrix_source(root, "en", sha) == source
    assert pipeline.load_pinned_locale_matrix_rows(root, source)[0]["title"] == "en title FIRST"


def test_missing_promisor_blob_fails_without_lazy_fetch(snapshot_repo: tuple[Path, str], tmp_path: Path) -> None:
    """缺物件時，即使自有本地 donor 可供取回，也不得啟動 upload-pack。"""
    root, sha = snapshot_repo
    source = pipeline.build_locale_matrix_source(root, "en", sha)
    donor = tmp_path / "local-promisor-donor"
    _git(tmp_path, "clone", "--no-hardlinks", str(root), str(donor))
    marker = tmp_path / "lazy-fetch-upload-pack-invoked"
    upload_pack = tmp_path / "record-upload-pack"
    upload_pack.write_text(
        "#!/bin/sh\nprintf invoked > " + shlex.quote(str(marker)) + '\nexec git-upload-pack "$@"\n',
        encoding="utf-8",
    )
    upload_pack.chmod(0o700)
    _git(root, "config", "core.repositoryformatversion", "1")
    _git(root, "config", "extensions.partialClone", "origin")
    _git(root, "config", "remote.origin.url", donor.as_uri())
    _git(root, "config", "remote.origin.promisor", "true")
    _git(root, "config", "remote.origin.uploadpack", str(upload_pack))
    blob = source["blobs"][source["paths"][0]]
    object_path = root / ".git/objects" / blob[:2] / blob[2:]
    assert object_path.is_file()
    object_path.unlink()
    with pytest.raises(ValueError, match="locale matrix"):
        pipeline.load_pinned_locale_matrix_rows(root, source)
    assert not marker.exists()
    assert not object_path.exists()


def test_git_child_keeps_real_runtime_work_lease(snapshot_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, sha = snapshot_repo
    lease_root = tmp_path / "runtime-state"
    lease_root.mkdir()
    real_run = subprocess.run
    observed = []
    def capture(command, **kwargs):
        observed.append(kwargs)
        return real_run(command, **kwargs)
    monkeypatch.setattr(pipeline.subprocess, "run", capture)
    with pipeline.formal_runtime.runtime_work_lease(lease_root) as descriptor:
        assert pipeline._locale_matrix_git(root, "cat-file", "-t", sha).strip() == "commit"
        assert observed[-1]["pass_fds"] == (descriptor,)
        assert observed[-1]["env"]["PANTHEON_RUNTIME_WORK_LEASE_FD"] == str(descriptor)
        assert observed[-1]["env"]["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"] == str(lease_root)


def test_git_timeout_is_bounded_and_rejected_as_source_unavailable(snapshot_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    root, sha = snapshot_repo
    observed = []
    def expire(command, **kwargs):
        observed.append(kwargs)
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
    monkeypatch.setattr(pipeline.subprocess, "run", expire)
    with pytest.raises(ValueError, match="locale matrix"):
        pipeline._locale_matrix_git(root, "cat-file", "-t", sha)
    assert observed[-1]["timeout"] == 30


def test_git_child_has_only_owned_git_settings_and_isolated_config(snapshot_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch) -> None:
    root, sha = snapshot_repo
    monkeypatch.setenv("GIT_UNTRUSTED_PROBE", "must-not-inherit")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    real_run = subprocess.run
    observed = []
    def capture(command, **kwargs):
        observed.append((command, kwargs))
        return real_run(command, **kwargs)
    monkeypatch.setattr(pipeline.subprocess, "run", capture)
    assert pipeline._locale_matrix_git(root, "cat-file", "-t", sha).strip() == "commit"
    command, kwargs = observed[-1]
    environment = kwargs.get("env", {})
    assert "GIT_UNTRUSTED_PROBE" not in environment
    assert environment["GIT_NO_LAZY_FETCH"] == "1"
    assert environment["GIT_TERMINAL_PROMPT"] == "0"
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
    assert environment["GIT_CONFIG_GLOBAL"] == os.devnull
    assert environment["GIT_OPTIONAL_LOCKS"] == "0"
    assert "--no-replace-objects" in command
    assert "core.hooksPath=" + os.devnull in command
    assert "core.fsmonitor=false" in command
    assert kwargs["timeout"] == 30
