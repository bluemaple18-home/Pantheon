"""驗固定上線流程的步驟順序與自動判讀；不碰正式服務。"""
import argparse
import json
from pathlib import Path
import plistlib
import subprocess

import pytest

from scripts import pantheon_site_release as release


@pytest.fixture
def folder(tmp_path):
    release.save(tmp_path, step="stopped", branch="b", summary="s", base="old", digest="d")
    return tmp_path


def options(folder):
    return argparse.Namespace(release=str(folder))


def test_換版只能執行一次(folder, monkeypatch):
    calls = []
    monkeypatch.setattr(release, "git", lambda *a, **k: "old\trefs/heads/main")
    monkeypatch.setattr(release, "promote", lambda *a, **k: calls.append(a) or {"status": "POSTCHECK_PENDING"})
    with pytest.raises(release.Stop, match="只能執行一次"):
        release.command_apply(options(folder))
    release.save(folder, step="prepared")
    release.command_apply(options(folder))
    with pytest.raises(release.Stop, match="只能執行一次"):
        release.command_apply(options(folder))
    assert len(calls) == 1


def test_主線變動時不換版(folder, monkeypatch):
    release.save(folder, step="prepared")
    monkeypatch.setattr(release, "git", lambda *a, **k: "new\trefs/heads/main")
    monkeypatch.setattr(release, "promote", lambda *a, **k: pytest.fail("不應呼叫換版"))
    with pytest.raises(release.Stop, match="主線已變動"):
        release.command_apply(options(folder))


@pytest.mark.parametrize("step", ["applying", "applied", "restored"])
def test_換版開始後不能用停機前設定覆蓋(folder, monkeypatch, step):
    release.save(folder, step=step)
    monkeypatch.setattr(release, "run", lambda *a, **k: pytest.fail("不應碰服務"))
    with pytest.raises(release.Stop):
        release.command_restore(options(folder))


def test_還有程序碰執行目錄就不準備(folder, monkeypatch):
    monkeypatch.setattr(release, "loaded", dict)
    monkeypatch.setattr(release, "live", dict)
    monkeypatch.setattr(release, "survey", lambda branch: {})
    monkeypatch.setattr(release, "blockers", lambda current: ["程序 9：監看"])
    monkeypatch.setattr(release, "git", lambda *a, **k: pytest.fail("不應定版"))
    with pytest.raises(release.Stop, match="程序 9"):
        release.command_prepare(options(folder))


def test_找得到停在執行目錄的程序(tmp_path):
    actor = tmp_path / "actor"
    actor.mkdir()
    child = subprocess.Popen(["sleep", "30"], cwd=actor)
    try:
        current = {"data": {"actor_root": str(actor.resolve()), "queue_root": str(tmp_path / "runtime/queue")}}
        assert any(str(child.pid) in item for item in release.blockers(current))
    finally:
        child.kill()
        child.wait()


def test_重綁先換長字串且保留其他設定():
    mapping = [("/old/actor/x", "/new/x"), ("/old/actor", "/new/actor")]
    payload = {"A": ["/old/actor/x", "/old/actor/y"], "B": 30, "C": {"D": "同"}}
    assert release.rebind(payload, mapping) == {"A": ["/new/x", "/new/actor/y"], "B": 30, "C": {"D": "同"}}


def test_現場設定和成品不同就停(tmp_path, monkeypatch):
    agents, staged = tmp_path / "agents", tmp_path / "rel/staged"
    agents.mkdir()
    staged.mkdir(parents=True)
    payload = {"EnvironmentVariables": {"PANTHEON_RUNTIME_MANIFEST": str(staged / "formal-manifest.json")}}
    for label in release.manifest.SERVICE_LABELS:
        (agents / f"{label}.plist").write_bytes(plistlib.dumps(payload))
        (staged / f"{label}.plist").write_bytes(plistlib.dumps(payload | {"X": 1}))
    monkeypatch.setattr(release, "AGENTS", agents)
    with pytest.raises(release.Stop, match="和上次成品不同"):
        release.live()


def test_版本紀錄自動帶入修改內容(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "ROOT", tmp_path)
    (tmp_path / "package.json").write_text('{"version": "0.3.7"}')
    (tmp_path / "pyproject.toml").write_text('version = "0.3.7"')
    (tmp_path / "CHANGELOG.md").write_text("# 紀錄\n\n## [0.3.7] - x\n\n- 公開文章總數：12\n")
    release.bump(8, {"commits": ["feat: 甲", "fix: 乙"]}, "說明", Path("/evidence"))
    log = (tmp_path / "CHANGELOG.md").read_text()
    assert log.index("[0.3.8]") < log.index("[0.3.7]") and "feat: 甲；fix: 乙" in log and "公開文章總數：12" in log
    assert json.loads((tmp_path / "package.json").read_text())["version"] == "0.3.8"
