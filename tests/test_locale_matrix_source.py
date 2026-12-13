from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import agy_seo_copy_pipeline as pipeline


MATRIX_ROOT = Path("artifacts/fortune_council/content_seo_execution/evidence/locale_matrices")


def _source(
    repo_root: Path, locale: str, *, draft: bool = False, status: str | None = None,
) -> tuple[Path, Path]:
    """依修訂契約建立來源；status 僅供說明，不決定准入。"""
    if locale == "zh-TW":
        legacy_path, v2_path = repo_root / pipeline.MATRIX_PLAN, repo_root / pipeline.MATRIX_V2_PLAN
    else:
        directory = repo_root / MATRIX_ROOT / locale
        if draft:
            directory /= "draft"
        legacy_path, v2_path = directory / "cluster_plan.md", directory / "content-matrix-v2.json"
    for path in (legacy_path, v2_path):
        path.parent.mkdir(parents=True, exist_ok=True)
    label = f"{locale} draft" if draft else locale
    marker = f"<!-- locale-matrix-status: {status} -->\n" if status is not None else ""
    legacy_path.write_text(
        marker
        + "| priority | 文章 ID | keyword | title | intent |\n"
        "|---|---|---|---|---|\n"
        f"| P1 | SHARED-ID | {label} legacy | {label} legacy title | {label} legacy intent |\n"
        f"| P2 | LEGACY-ONLY | {label} extra | {label} extra title | {label} extra intent |\n",
        encoding="utf-8",
    )
    row = {
        "id": "SHARED-ID", "priority": f"{label}-P3",
        "primaryKeyword": f"{label} keyword", "title": f"{label} title",
        "intent": f"{label} intent", "family": "zodiac",
        "entityType": "zodiac_sign", "entity": "aries", "scenario": "work",
        "section": "astro", "product": "astro", "category": "astrology",
    }
    payload = {"schemaVersion": "content-matrix-v2.0", "total": 1, "rows": [row]}
    if status is not None:
        payload["status"] = status
    v2_path.write_text(json.dumps(payload), encoding="utf-8")
    return legacy_path, v2_path


def test_locale_sources_remain_independent_and_v2_wins_read_only(tmp_path: Path) -> None:
    paths = {locale: _source(tmp_path, locale) for locale in ("en", "ja", "ko")}
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for pair in paths.values() for path in pair}
    results = {locale: pipeline.resolve_locale_matrix_rows(tmp_path, locale) for locale in paths}
    for locale, rows in results.items():
        assert [row["id"] for row in rows] == ["SHARED-ID", "LEGACY-ONLY"]
        expected = json.loads(paths[locale][1].read_text(encoding="utf-8"))["rows"][0]
        assert rows[0] == expected
        assert rows[1] == {
            "priority": "P2", "id": "LEGACY-ONLY", "primaryKeyword": f"{locale} extra",
            "title": f"{locale} extra title", "intent": f"{locale} extra intent",
        }
    assert len({rows[0]["title"] for rows in results.values()}) == 3
    assert {path for path in tmp_path.rglob("*") if path.is_file()} == set(before)
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before} == before


def test_zh_tw_uses_existing_sources_without_new_locale_copy(tmp_path: Path) -> None:
    legacy_path, v2_path = _source(tmp_path, "zh-TW")
    expected = list({row["id"]: row for row in [
        *pipeline._matrix_rows(legacy_path.read_text(encoding="utf-8")),
        *pipeline._structured_matrix_rows(v2_path),
    ]}.values())
    assert pipeline.resolve_locale_matrix_rows(tmp_path, "zh-TW") == expected
    assert not (tmp_path / MATRIX_ROOT).exists()


@pytest.mark.parametrize("status", [None, "draft", "approved", "unknown"])
def test_file_status_does_not_replace_path_admission(tmp_path: Path, status: str | None) -> None:
    _source(tmp_path, "en", status=status)
    assert pipeline.resolve_locale_matrix_rows(tmp_path, "en")[0]["title"] == "en title"


@pytest.mark.parametrize("locale", ["en", "ja", "ko"])
@pytest.mark.parametrize("status", [None, "draft", "approved"])
def test_draft_never_falls_back_into_default_even_if_marked_approved(
    tmp_path: Path, locale: str, status: str | None,
) -> None:
    paths = _source(tmp_path, locale, draft=True, status=status)
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
    with pytest.raises(FileNotFoundError):
        pipeline.resolve_locale_matrix_rows(tmp_path, locale)
    rows = pipeline.resolve_locale_matrix_rows(tmp_path, locale, allow_draft=True)
    assert rows[0]["title"] == f"{locale} draft title"
    assert {path for path in tmp_path.rglob("*") if path.is_file()} == set(before)
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths} == before


def test_explicit_draft_mode_selects_draft_instead_of_merging_with_approved(tmp_path: Path) -> None:
    _source(tmp_path, "en")
    _source(tmp_path, "en", draft=True)
    assert pipeline.resolve_locale_matrix_rows(tmp_path, "en")[0]["title"] == "en title"
    rows = pipeline.resolve_locale_matrix_rows(tmp_path, "en", allow_draft=True)
    assert [row["title"] for row in rows] == ["en draft title", "en draft extra title"]


def test_zh_tw_draft_mode_rejected_without_fallback(tmp_path: Path) -> None:
    _source(tmp_path, "zh-TW")
    with pytest.raises(ValueError, match="draft"):
        pipeline.resolve_locale_matrix_rows(tmp_path, "zh-TW", allow_draft=True)


@pytest.mark.parametrize("locale", ["zh", "zh-tw", "EN", "", "../en", "en/draft"])
def test_unsupported_locale_rejected(tmp_path: Path, locale: str) -> None:
    _source(tmp_path, "en")
    with pytest.raises(ValueError, match="locale"):
        pipeline.resolve_locale_matrix_rows(tmp_path, locale)


@pytest.mark.parametrize("keyword", ["legacy_path", "structured_path"])
def test_caller_cannot_override_source_path(tmp_path: Path, keyword: str) -> None:
    paths = _source(tmp_path, "ja")
    with pytest.raises(TypeError):
        pipeline.resolve_locale_matrix_rows(tmp_path, "en", **{keyword: paths[0]})


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("source_index", [0, 1])
def test_missing_source_never_falls_back_to_another_mode_or_chinese(
    tmp_path: Path, draft: bool, source_index: int,
) -> None:
    paths = _source(tmp_path, "en", draft=draft)
    _source(tmp_path, "en", draft=not draft)
    _source(tmp_path, "zh-TW")
    paths[source_index].unlink()
    with pytest.raises(FileNotFoundError):
        pipeline.resolve_locale_matrix_rows(tmp_path, "en", allow_draft=draft)


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("source_index", [0, 1])
def test_symlink_cannot_redirect_to_other_locale(tmp_path: Path, draft: bool, source_index: int) -> None:
    paths = _source(tmp_path, "en", draft=draft)
    target = _source(tmp_path, "ja", draft=draft)[source_index]
    paths[source_index].unlink()
    paths[source_index].symlink_to(target)
    with pytest.raises(ValueError, match="path"):
        pipeline.resolve_locale_matrix_rows(tmp_path, "en", allow_draft=draft)


@pytest.mark.parametrize("draft", [False, True])
def test_symlink_cannot_cross_draft_boundary(tmp_path: Path, draft: bool) -> None:
    paths = _source(tmp_path, "en", draft=draft)
    targets = _source(tmp_path, "en", draft=not draft)
    for path, target in zip(paths, targets):
        path.unlink()
        path.symlink_to(target)
    with pytest.raises(ValueError, match="path"):
        pipeline.resolve_locale_matrix_rows(tmp_path, "en", allow_draft=draft)


def test_duplicate_v2_ids_rejected(tmp_path: Path) -> None:
    paths = _source(tmp_path, "en")
    payload = json.loads(paths[1].read_text())
    payload["rows"].append(dict(payload["rows"][0]))
    payload["total"] = 2
    paths[1].write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="ids must be unique"):
        pipeline.resolve_locale_matrix_rows(tmp_path, "en")


@pytest.mark.parametrize("mutation", ["schema", "total", "required"])
def test_existing_v2_validation_preserved(tmp_path: Path, mutation: str) -> None:
    paths = _source(tmp_path, "en")
    payload = json.loads(paths[1].read_text())
    if mutation == "schema":
        payload["schemaVersion"] = "other"
    elif mutation == "total":
        payload["total"] = 2
    else:
        payload["rows"][0].pop("intent")
    paths[1].write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="content matrix v2"):
        pipeline.resolve_locale_matrix_rows(tmp_path, "en")
