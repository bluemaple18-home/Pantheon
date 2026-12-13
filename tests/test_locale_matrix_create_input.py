from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_matrix_snapshot import snapshot_repo


def _brief(run_id: str, variant: str) -> dict:
    """建立同一文章身分、但來源與內容不同的合法隔離 brief。"""
    base = "artifacts/fortune_council/content_seo_execution/evidence/locale_matrices/en"
    paths = [f"{base}/cluster_plan.md", f"{base}/content-matrix-v2.json"]
    return {
        "schema_version": 1, "run_id": run_id, "mode": "create",
        "source": {
            "type": "locale_matrix", "locale": "en", "commit_sha": variant * 40,
            "paths": paths, "blobs": {path: variant * 40 for path in paths},
        },
        "articles": [{
            "matrix": {
                "id": "TOPIC-FIRST", "priority": "P1", "primaryKeyword": f"keyword {variant}",
                "title": f"title {variant}", "intent": "informational",
            },
            "target": {
                "id": "TOPIC-FIRST", "section": "astro", "product": "astro",
                "slug": "topic-first", "serial": "astrology-0001", "urlSlug": "astrology-0001",
                "published": "2026-12-13", "updated": "2026-12-13",
                "primaryKeyword": f"keyword {variant}",
            },
            "policy": {"fixture": variant},
        }],
    }


def test_register_rejects_valid_brief_replacement_and_preserves_first_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot_repo: tuple[Path, str]) -> None:
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", snapshot_repo[0])
    # 本測例只隔離首次綁定；真 Git 來源由 registration 測例驗證。
    monkeypatch.setattr(pipeline, "validate_locale_matrix_brief", lambda *_args: None)
    run_dir, queue = tmp_path / "runs" / "same-run", tmp_path / "queue"
    run_dir.mkdir(parents=True)
    first, replacement = _brief(run_dir.name, "a"), _brief(run_dir.name, "b")
    pipeline.validate_new_brief(first)
    pipeline.validate_new_brief(replacement)
    assert coordinator._identity_envelope_from_brief(first) == coordinator._identity_envelope_from_brief(replacement)
    pipeline.write_json(run_dir / "brief.json", first)
    registered = deepcopy(coordinator.register_run(run_dir, queue, publisher_state_root=tmp_path / "publisher-state"))
    state_path = coordinator._state_path(run_dir.name, queue)
    original_bytes = state_path.read_bytes()
    pipeline.write_json(run_dir / "brief.json", replacement)

    with pytest.raises(ValueError, match="create input"):
        coordinator.register_run(run_dir, queue, publisher_state_root=tmp_path / "publisher-state")

    assert state_path.read_bytes() == original_bytes
    assert json.loads(original_bytes) == registered
