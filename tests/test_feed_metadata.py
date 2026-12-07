"""RSS 欄位、正文隔離及 Publisher 同版封印的回歸驗證。"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_seo_copy_pipeline as pipeline


def test_feed_never_imports_prerender_body_builder() -> None:
    script = """
import builtins
original = builtins.__import__
def guarded(name, *args, **kwargs):
    if name == 'scripts.prerender_article_shells':
        raise AssertionError('RSS must not construct article bodies')
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
from scripts.generate_feed import build_feed
feed = build_feed()
assert feed.startswith('<?xml version="1.0"')
assert '<item>' in feed
"""
    subprocess.run([sys.executable, "-B", "-c", script], check=True,
                   capture_output=True, text=True)


def test_feed_metadata_preserves_order_fields_and_live_child_lease(tmp_path, monkeypatch) -> None:
    static = tmp_path / "app/web/static"
    static.mkdir(parents=True)
    rows = [
        {"title": "第二篇 & <標題>", "description": "  摘要\n 分行  ", "published": "", "section": "tarot", "path": "/articles/tarot/two"},
        {"title": "第一篇", "description": "甲" * 170, "published": "2026-12-06", "product": "fortune", "path": "/articles/fortune/one"},
    ]
    (static / "article-registry.js").write_text(
        "export const listArticleRecords = () => " + json.dumps(rows, ensure_ascii=False) + ";\n"
        "export const getArticlePath = a => a.path;\n"
        "export const getArticleSectionRecord = s => s === 'tarot' ? {label:'塔羅文章'} : null;\n"
    )
    (tmp_path / "package.json").write_text('{"type":"module"}')
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", str(state))
    original_run = subprocess.run
    seen = []

    def checked_run(args, **kwargs):
        assert kwargs["cwd"] == tmp_path
        child_env = kwargs["env"]
        fd = kwargs["pass_fds"][0]
        assert child_env["PANTHEON_RUNTIME_WORK_LEASE_FD"] == str(fd)
        probe = "import fs from 'node:fs'; fs.fstatSync(Number(process.env.PANTHEON_RUNTIME_WORK_LEASE_FD));\n"
        seen.append(fd)
        return original_run([*args[:-1], probe + args[-1]], **kwargs)

    monkeypatch.setattr(pipeline.subprocess, "run", checked_run)
    with pipeline.formal_runtime.runtime_work_lease(state):
        records = pipeline.feed_article_metadata(tmp_path)
    assert len(seen) == 1
    assert records == [
        {"route": rows[0]["path"], "title": rows[0]["title"], "description": "摘要 分行閱讀時仍要搭配具體問題、情境脈絡與使用限制，不能直接當成個人結論。", "published": "", "product_label": "塔羅文章"},
        {"route": rows[1]["path"], "title": "第一篇", "description": "甲" * 160, "published": "2026-12-06", "product_label": "fortune"},
    ]


@pytest.mark.parametrize("relative", ["scripts/generate_feed.py", "scripts/agy_seo_copy_pipeline.py"])
def test_feed_dependency_drift_is_rejected_between_actor_and_transaction(tmp_path, relative) -> None:
    assert relative in publisher.TRANSACTION_RUNTIME_PATHS
    actor, transaction = tmp_path / "actor", tmp_path / "transaction"
    for root in (actor, transaction):
        for path in publisher.TRANSACTION_RUNTIME_PATHS:
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"fixture {path}\n")
    publisher._assert_transaction_runtime_matches(actor, transaction)
    target = transaction / relative
    target.write_bytes(target.read_bytes() + b"drift\n")
    with pytest.raises(publisher.PublishBlocked, match="runtime digest differs"):
        publisher._assert_transaction_runtime_matches(actor, transaction)
