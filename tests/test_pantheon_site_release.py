"""驗固定上線流程的步驟順序與自動判讀；不碰正式服務。"""
import argparse
import json
from pathlib import Path
import plistlib
import subprocess
import time
from types import SimpleNamespace

import pytest

from scripts import pantheon_site_release as release


@pytest.fixture
def folder(tmp_path):
    release.save(tmp_path, step="stopped", branch="b", summary="s", base="old", digest="d", version=8,
                 copy=str(tmp_path / "copy.noindex"))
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


@pytest.mark.parametrize("step", ["applied", "restored"])
def test_換版開始後不能用停機前設定覆蓋(folder, monkeypatch, step):
    release.save(folder, step=step)
    monkeypatch.setattr(release, "run", lambda *a, **k: "" if a[0] == "pgrep" else pytest.fail("不應碰服務"))
    with pytest.raises(release.Stop):
        release.command_restore(options(folder))


@pytest.mark.parametrize("fact,allowed", [("推送前就失敗", True), ("主線已推", False), ("標籤已推", False),
                                          ("設定已換", False), ("閘門已放行", False), ("還在執行", False)])
def test_換版在推送前失敗才能恢復舊服務(folder, tmp_path, monkeypatch, fact, allowed):
    agents, before = tmp_path / "agents", folder / "plists-before"
    for path in (agents, before):
        path.mkdir()
    barrier = staged_with_barrier(folder)
    for label in release.manifest.SERVICE_LABELS:
        for path in (agents, before):
            (path / f"{label}.plist").write_text("舊")
    remote = "old\trefs/heads/main"
    if fact == "主線已推":
        remote = "new\trefs/heads/main"
    elif fact == "標籤已推":
        remote += "\nx\trefs/tags/v0.3.8"
    elif fact == "設定已換":
        (agents / f"{release.GUARD}.plist").write_text("新")
    elif fact == "閘門已放行":
        barrier.touch()
    started = []

    def run(*command, **_):
        if command[0] == "pgrep":
            return "123" if fact == "還在執行" else ""
        if command[1] == "bootstrap":
            started.append(command[-1])
        return ""

    monkeypatch.setattr(release, "AGENTS", agents)
    monkeypatch.setattr(release, "run", run)
    monkeypatch.setattr(release, "git", lambda *a, **k: remote)
    monkeypatch.setattr(release, "loaded", dict)
    release.save(folder, step="applying")
    if allowed:
        release.command_restore(options(folder))
        assert len(started) == 7 and release.state_of(folder)["step"] == "restored"
    else:
        with pytest.raises(release.Stop, match="換版已開始|還在執行"):
            release.command_restore(options(folder))
        assert not started and release.state_of(folder)["step"] == "applying"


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


def staged_with_barrier(root):
    (root / "staged").mkdir()
    barrier = root / "open.barrier"
    for label in release.manifest.SERVICE_LABELS:
        (root / "staged" / f"{label}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": ["python", "--barrier", str(barrier), "--", "work"]}))
    return barrier


def test_服務載入但閘門未放行時驗證不通過(folder, monkeypatch):
    staged_with_barrier(folder)
    release.save(folder, step="applied", sha="new", version=9)
    monkeypatch.setattr(release, "live", lambda: {"data": {"actor_head": "new"}, "staged": folder / "staged"})
    monkeypatch.setattr(release, "loaded", lambda: dict.fromkeys(release.manifest.SERVICE_LABELS, "1"))
    monkeypatch.setattr(release, "git", lambda *a, **k: "")
    with pytest.raises(release.Stop, match="等啟動閘門"):
        release.command_verify(options(folder))


@pytest.mark.parametrize("opened", [False, True])
def test_收尾只讓空等閘門的服務退場(folder, monkeypatch, opened):
    barrier, stopped, calls = staged_with_barrier(folder), [], []
    if opened:
        barrier.touch()
    release.save(folder, step="applying", sha="new")
    monkeypatch.setattr(release, "git", lambda *a, **k: "new\trefs/heads/main")
    monkeypatch.setattr(release, "loaded", lambda: {"com.pantheon.one": "1"})
    monkeypatch.setattr(release, "run", lambda *a, **k: "" if a[0] == "pgrep" else stopped.append(a))
    monkeypatch.setattr(release, "promote", lambda *a, **k: calls.append(a[2]) or {"status": "POSTCHECK_PENDING"})
    release.command_recover(options(folder))
    assert calls == ["recover"] and len(stopped) == (0 if opened else 1)
    assert release.state_of(folder)["step"] == "applied"
    with pytest.raises(release.Stop, match="不需要收尾"):
        release.command_recover(options(folder))


def test_主線不同版時不收尾(folder, monkeypatch):
    staged_with_barrier(folder)
    release.save(folder, step="applying", sha="new")
    monkeypatch.setattr(release, "git", lambda *a, **k: "other\trefs/heads/main")
    monkeypatch.setattr(release, "run", lambda *a, **k: "" if a[0] == "pgrep" else pytest.fail("不應碰服務"))
    monkeypatch.setattr(release, "promote", lambda *a, **k: pytest.fail("不應呼叫換版"))
    with pytest.raises(release.Stop, match="主線不是這一版"):
        release.command_recover(options(folder))


def test_只恢復舊版分類頁測試且保留其他設定():
    key = "--deselect=tests/test_web.py::test_cloudflare_pages_wildcard_rewrite_uses_prerendered_article_shells"
    env = {"PYTEST_ADDOPTS": key, "LANG": "zh_TW.UTF-8"}
    release._restore_publisher_test({"EnvironmentVariables": env})
    assert env == {"LANG": "zh_TW.UTF-8"}
    env["PYTEST_ADDOPTS"] = "-q"
    release._restore_publisher_test({"EnvironmentVariables": env})
    assert env["PYTEST_ADDOPTS"] == "-q"


def sh(cwd, *command):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *command], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(autouse=True)
def 禁止單元測試觸碰實機launchctl(monkeypatch):
    original = subprocess.run
    def isolated(argv, *args, **kwargs):
        command = argv[0] if isinstance(argv, (tuple, list)) else str(argv).split()[0]
        assert Path(command).name != "launchctl", "換版單元測試不得觸碰原生 launchctl"
        return original(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", isolated)


@pytest.fixture
def site(tmp_path, monkeypatch):
    """真的 Git：遠端、淺層檔庫（與正式相同）、工作目錄、要上線的分支；只有服務與換版工具是假的。"""
    for key, value in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                       "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": "/dev/null"}.items():
        monkeypatch.setenv(key, value)
    remote, writer, source, root = (tmp_path / name for name in ("remote.git", "writer", "source.git", "root"))
    sh(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    sh(tmp_path, "clone", "-q", str(remote), str(writer))
    sh(writer, "checkout", "-q", "-B", "main")
    (writer / "scripts").mkdir()
    (writer / "scripts/check_release_record.py").write_text("print('PASS')\n")
    (writer / ".gitignore").write_text(".work\n")
    (writer / "pyproject.toml").write_text('version = "0.3.7"\n')
    (writer / "package.json").write_text('{"version": "0.3.7"}\n')
    (writer / "CHANGELOG.md").write_text("## [0.3.7] - x\n\n- 公開文章總數：12\n")
    for number in range(3):
        (writer / "article.txt").write_text(str(number))
        sh(writer, "add", ".")
        sh(writer, "commit", "-qm", f"chore(content): publish {number}")
    sh(writer, "push", "-q", "origin", "main")
    sh(tmp_path, "clone", "-q", "--bare", "--depth", "2", f"file://{remote}", str(source))
    sh(source, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    sh(source, "fetch", "-q", "origin")
    sh(source, "worktree", "add", "-q", "-b", "feature", str(root), "origin/main")
    (root / "page.txt").write_text("新首頁")
    sh(root, "add", ".")
    sh(root, "commit", "-qm", "feat: 新首頁")

    actors, agents, staged = tmp_path / "actors", tmp_path / "agents", tmp_path / "staged"
    for path in (actors, agents, staged):
        path.mkdir()
    for label in release.manifest.SERVICE_LABELS:
        (agents / f"{label}.plist").write_bytes(plistlib.dumps({"EnvironmentVariables": {"PATH": "/usr/bin:/bin"}}))
    current = {"manifest": staged / "formal-manifest.json", "staged": staged, "quiesce": {},
               "data": {"actor_root": str(actors / "pantheon-release-v7-actor"), "uv_executable": "/usr/bin/true",
                        "python_executable": "python"},
               "promotion": {"source_repo": str(source), "expected_remote": str(remote), "staged_plists": [],
                             "transaction_root": str(tmp_path / "transactions/release-v7")}}
    calls = []
    monkeypatch.setattr(release, "ROOT", root)
    monkeypatch.setattr(release, "AGENTS", agents)
    monkeypatch.setattr(release, "live", lambda: current)
    monkeypatch.setattr(release, "loaded", dict)
    original_run = release.run
    def fake_control(*command, **kwargs):
        if command and Path(command[0]).name == "launchctl":
            return ""
        return original_run(*command, **kwargs)
    monkeypatch.setattr(release, "run", fake_control)
    monkeypatch.setattr(release, "blockers", lambda current: [])
    monkeypatch.setattr(release, "write_staged", lambda *a, **k: staged / "new.json")
    monkeypatch.setattr(release, "promote", lambda folder, state, action, *a: calls.append(action) or {"plan_digest": "d"})
    everything = release.rehearsal_checks
    checks = {}  # 網站與發文檢查另有專屬測試；這裡只真的做備妥新目錄這一項
    monkeypatch.setattr(release, "rehearsal_checks",
                        lambda *a: {"備好新目錄": everything(*a)["備好新目錄"], **checks})

    def article(subject="chore(content): publish 新文章", path="article.txt"):
        sh(writer, "pull", "-q", "origin", "main")
        (writer / path).write_text(subject)
        sh(writer, "add", ".")
        sh(writer, "commit", "-qm", subject)
        sh(writer, "push", "-q", "origin", "main")

    return SimpleNamespace(root=root, source=source, remote=remote, actors=actors, checks=checks, calls=calls, article=article,
                           copy=actors / release.COPY_NAME)


def rehearse(branch="feature"):
    release.command_rehearse(argparse.Namespace(branch=branch, summary="換首頁"))
    return release.release_dir(None)


def stop(folder):
    release.command_stop(argparse.Namespace(release=str(folder), timeout=5))


def test_演練到定版只補新文章且新目錄與重新複製一致(site, tmp_path, monkeypatch):
    before = sh(site.root, "rev-parse", "HEAD")
    site.article("chore(content): publish 分支切出後才發的文章")
    folder = rehearse()
    assert sh(site.root, "rev-parse", "HEAD") == before and not (folder / "trial.noindex").exists()
    assert not (folder / "scratch.noindex").exists() and site.calls == []
    site.article()
    stop(folder)
    seen = []
    original = release.run
    monkeypatch.setattr(release, "run", lambda *a, **k: seen.append(a) or original(*a, **k))
    release.command_prepare(options(folder))
    state = release.state_of(folder)
    actor = Path(state["actor"])
    assert state["step"] == "prepared" and site.calls == ["quiesce", "plan", "prepare"]
    assert not any({"cp", "clone", "init"} & set(command) for command in seen), "停機後不應再複製整個網站"
    assert (actor / "article.txt").read_text() == "chore(content): publish 新文章" and (actor / "page.txt").exists()
    assert not site.copy.exists() and sh(actor, "status", "--porcelain") == ""
    fresh = tmp_path / "fresh"
    sh(tmp_path, "clone", "-q", "--no-checkout", str(site.source), str(fresh))
    refs = ("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/remotes", "refs/tags")
    same = {line for line in sh(fresh, *refs).splitlines() if "origin/HEAD" not in line}
    assert {line for line in sh(actor, *refs).splitlines() if "origin/HEAD" not in line} == same
    assert sh(actor, "rev-parse", "HEAD") == sh(actor, "rev-parse", "main") == state["sha"]
    assert sh(actor, "config", "remote.origin.url") == str(site.remote)
    assert not (actor / ".git/objects/info/alternates").exists()


def test_演練沒過就停不了發文且一次列出全部問題(site, monkeypatch):
    def broken(reason):
        raise release.Stop(reason)

    site.checks.update({"甲": lambda: broken("連結錯"), "乙": lambda: None, "丙": lambda: broken("摘要錯")})
    with pytest.raises(release.Stop, match="發文沒有受影響") as failure:
        rehearse()
    assert "甲：連結錯" in str(failure.value) and "丙：摘要錯" in str(failure.value) and "乙" not in str(failure.value)
    folder = release.release_dir(None)
    assert release.state_of(folder)["step"] == "rehearsal_failed" and not (folder / "trial.noindex").exists()
    monkeypatch.setattr(release, "loaded", lambda: pytest.fail("不應碰服務"))
    with pytest.raises(release.Stop, match="要先演練通過"):
        stop(folder)
    with pytest.raises(release.Stop, match="還沒停機"):
        release.command_restore(options(folder))


def changed(site):
    (site.root / "page.txt").write_text("又改")
    sh(site.root, "commit", "-qam", "feat: 又改")


def other_release(site):
    site.article("chore(release): 別人的改版", "page2.txt")


def too_old(site):
    folder = release.release_dir(None)
    proof = release.state_of(folder)["rehearsal"]
    release.save(folder, rehearsal=proof | {"at": time.time() - release.REHEARSAL_HOURS * 3600 - 1})


def used(site):
    site.copy.rename(site.actors / "別次換版用掉")


@pytest.mark.parametrize("event,reason", [(changed, "又改了內容"), (other_release, "文章以外的修改"),
                                          (too_old, "已超過"), (used, "不見了")])
def test_演練後情況變了就不准停機(site, monkeypatch, event, reason):
    folder = rehearse()
    event(site)
    monkeypatch.setattr(release, "loaded", lambda: pytest.fail("不應碰服務"))
    with pytest.raises(release.Stop, match=reason):
        stop(folder)
    assert release.state_of(folder)["step"] == "rehearsed" and not (folder / "plists-before").exists()


def test_兩個換版流程不能同時用備用目錄(site, monkeypatch):
    folder = rehearse()
    time.sleep(1.1)  # 紀錄資料夾以秒命名
    main = sh(site.source, "rev-parse", "main")
    monkeypatch.setattr(release, "loaded", lambda: pytest.fail("不應碰服務"))
    with release.only_one(site.copy):
        for action in (rehearse, lambda: stop(folder)):
            with pytest.raises(release.Stop, match="另一個換版流程"):
                action()
        release.save(folder, step="stopped")
        with pytest.raises(release.Stop, match="另一個換版流程"):
            release.command_prepare(options(folder))
    assert sh(site.source, "rev-parse", "main") == main and release.state_of(folder)["step"] == "stopped"


@pytest.mark.parametrize("event,reason", [(changed, "又改了內容"), (other_release, "文章以外的修改")])
def test_停機後情況變了就不准定版(site, event, reason):
    folder = rehearse()
    stop(folder)
    main = sh(site.source, "rev-parse", "main")
    event(site)
    with pytest.raises(release.Stop, match=reason):
        release.command_prepare(options(folder))
    assert sh(site.source, "rev-parse", "main") == main and site.calls == []
    assert release.state_of(folder)["step"] == "stopped"


def test_停機後到上線前不能再演練_恢復後才行(site, monkeypatch):
    folder = rehearse()
    stop(folder)
    before = sorted(folder.parent.iterdir())
    time.sleep(1.1)  # 紀錄資料夾以秒命名
    with pytest.raises(release.Stop, match="另一個換版已停機"):
        rehearse()
    assert sorted(folder.parent.iterdir()) == before, "不能留下新紀錄，否則後續步驟會選錯"
    release.save(folder, step="restored")
    rehearse()


@pytest.mark.parametrize("command", ["command_apply", "command_recover", "command_restore"])
def test_別的步驟還在跑時上線收尾恢復都不能動(site, monkeypatch, command):
    folder = rehearse()
    release.save(folder, step="applying")
    monkeypatch.setattr(release, "promote", lambda *a: pytest.fail("不應換版"))
    monkeypatch.setattr(release, "loaded", lambda: pytest.fail("不應碰服務"))
    with release.only_one(site.copy, folder), pytest.raises(release.Stop, match="另一個換版流程"):
        getattr(release, command)(options(folder))
    assert release.state_of(folder)["step"] == "applying"


def test_換版程序還活著時不能收尾或恢復(site, monkeypatch):
    folder = rehearse()
    release.save(folder, step="applying", version=8)
    monkeypatch.setattr(release, "promote", lambda *a: pytest.fail("不應換版"))
    monkeypatch.setattr(release, "loaded", lambda: pytest.fail("不應碰服務"))
    for argument in (f"{folder}/request-promotion.json", "refs/tags/v0.3.8:refs/tags/v0.3.8"):
        child = subprocess.Popen(["python3", "-c", "import time; time.sleep(30)", argument])
        try:
            for command in (release.command_recover, release.command_restore):
                with pytest.raises(release.Stop, match="還在執行"):
                    command(options(folder))
        finally:
            child.kill()
            child.wait()


def test_上線中斷會擋住別次演練_服務真的在工作才不再擋(site, tmp_path, monkeypatch):
    folder = rehearse()
    stop(folder)
    release.save(folder, step="applying")
    time.sleep(1.1)  # 紀錄資料夾以秒命名
    with pytest.raises(release.Stop, match="另一個換版已停機"):
        rehearse()
    monkeypatch.setattr(release, "loaded", lambda: dict.fromkeys(release.manifest.SERVICE_LABELS, "-"))
    (tmp_path / "gate").mkdir()
    barrier = staged_with_barrier(tmp_path / "gate")
    current = release.live() | {"staged": tmp_path / "gate/staged"}
    monkeypatch.setattr(release, "live", lambda: current)
    with pytest.raises(release.Stop, match="另一個換版已停機"):
        rehearse()  # 都載入了，但還在等啟動閘門
    barrier.touch()
    rehearse()


def test_別次演練重建過備用目錄後舊的通過紀錄失效(site, monkeypatch):
    first = rehearse()
    time.sleep(1.1)  # 紀錄資料夾以秒命名
    rehearse()
    monkeypatch.setattr(release, "loaded", lambda: pytest.fail("不應碰服務"))
    with pytest.raises(release.Stop, match="已被別次演練"):
        stop(first)


@pytest.mark.parametrize("subject", ["chore(content): publish 改成別的", "chore(content): publish 改成一樣的結果"])
def test_新文章和修改撞到同一處會在停機前擋下(site, monkeypatch, subject):
    (site.root / "page.txt").write_text("chore(content): publish 改成一樣的結果")  # 整批合併看不出來，逐筆套用才會撞
    sh(site.root, "commit", "-qam", "feat: 首頁定稿")
    folder = rehearse()
    site.article(subject, path="page.txt")
    monkeypatch.setattr(release, "loaded", lambda: pytest.fail("不應碰服務"))
    with pytest.raises(release.Stop, match="改到同一處"):
        stop(folder)


def test_紀錄寫到一半中斷仍讀得到上一步(tmp_path, monkeypatch):
    release.save(tmp_path, step="stopping")
    monkeypatch.setattr(Path, "replace", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        release.save(tmp_path, step="stopped")
    assert release.state_of(tmp_path)["step"] == "stopping"


@pytest.mark.parametrize("where", ["root", "source", "actor"])
def test_上次沒做完的定版會在停機前就擋下(site, monkeypatch, where):
    folder = rehearse()
    if where == "actor":
        (site.actors / "pantheon-release-v8-actor").mkdir()
    else:
        sh(getattr(site, where), "tag", "v0.3.8")
    monkeypatch.setattr(release, "loaded", lambda: pytest.fail("不應碰服務"))
    with pytest.raises(release.Stop, match="上次沒做完"):
        stop(folder)


def test_原本沒載入的服務停機時也會停用(site, monkeypatch):
    folder, commands, original = rehearse(), [], release.run
    monkeypatch.setattr(release, "run", lambda *a, **k: commands.append(a[1]) if a[0] == "launchctl" else original(*a, **k))
    stop(folder)
    assert commands == ["disable"] * 7


def test_重新演練不沿用上次的備用目錄(site):
    sh(site.source, "tag", "舊標籤")
    (site.source / "objects/pack/tmp_pack_中斷").write_text("寫到一半")
    (site.source / "objects/tmp_objdir-incoming-x/pack").mkdir(parents=True)
    (site.source / "objects/tmp_objdir-incoming-x/pack/tmp_pack_y").write_text("正在接收")
    rehearse()
    assert "舊標籤" in sh(site.copy, "tag") and not list((site.copy / ".git/objects").rglob("tmp_*"))
    sh(site.source, "tag", "-d", "舊標籤")
    time.sleep(1.1)  # 紀錄資料夾以秒命名
    rehearse()
    assert "舊標籤" not in sh(site.copy, "tag")


def test_上次複製中斷的殘留不會被當成備好的目錄(site):
    partial = site.copy.with_suffix(".partial.noindex")
    partial.mkdir()
    (partial / "半成品").touch()
    rehearse()
    assert not partial.exists() and not (site.copy / "半成品").exists() and (site.copy / "article.txt").exists()


def test_備好的歷史是獨立檔案不和來源共用(site):
    rehearse()
    ours = {path.name: path.stat().st_ino for path in (site.copy / ".git/objects").rglob("*") if path.is_file()}
    source = {path.name: path.stat().st_ino for path in (site.source / "objects").rglob("*") if path.is_file()}
    assert set(source) <= set(ours) and not set(source.values()) & set(ours.values())
    assert (site.copy / ".git/shallow").read_text() == (site.source / "shallow").read_text()
    assert sh(site.copy, "remote", "get-url", "origin") == str(site.remote)


def test_上次演練被強制中斷的暫存會在下次清掉且紀錄保留(site):
    old = site.root / ".work/releases/20260101-000000-old"
    (old / "scratch.noindex").mkdir(parents=True)
    sh(site.root, "worktree", "add", "-q", "--detach", str(old / "trial.noindex"), "HEAD")
    release.save(old, step="rehearsing")
    rehearse()
    assert not (old / "trial.noindex").exists() and not (old / "scratch.noindex").exists()
    assert release.state_of(old)["step"] == "rehearsing"


def test_演練涵蓋每種語言與停機後才會遇到的檢查(tmp_path):
    current = {"data": {"uv_executable": "uv"}, "promotion": {}}
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents/com.pantheon.agy-content-publisher.plist").write_bytes(plistlib.dumps(
        {"EnvironmentVariables": {"PATH": "/svc", "PANTHEON_RUNTIME_QUEUE_ROOT": "/正式"}}))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(release, "AGENTS", tmp_path / "agents")
        patch.setenv("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", "/正式")
        patch.setenv("UV_PROJECT_ENVIRONMENT", "/正式/.venv")
        names = set(release.rehearsal_checks(current, tmp_path, tmp_path, tmp_path, tmp_path))
        environment = release.trial_environment(current, tmp_path)
    assert {f"試發 {locale}" for locale in release.NATIVE_LOCALES} <= names
    assert {"備好新目錄", "發文前檢查", "網站建置與連結", "歷史稿件核對"} <= names
    assert environment["PATH"] == "/svc" and environment["TMPDIR"] == str(tmp_path)
    assert not any("/正式" in value for value in environment.values()), "試發不得碰正式資料"


def test_有人在場窗口同時綁定新版本及原生換版請求(site, monkeypatch):
    folder = rehearse()
    stop(folder)
    current = release.live()
    current["data"].update(queue_root=str(site.root/"queue"), publisher_state_root=str(site.root/"state"))
    token = "封緘窗口參數"
    checks = []
    monkeypatch.setattr(release.manifest, "validate_attended_capacity_window",
        lambda window, queue, state: checks.append((window,queue,state)) or {"status":"ATTENDED_CAPACITY_WINDOW"})
    stages = []
    monkeypatch.setattr(release, "write_staged", lambda *args, **kwargs: stages.append(kwargs) or current["staged"]/"new.json")
    release.command_prepare(argparse.Namespace(release=str(folder), attended_capacity_window=token))
    promotion = json.loads((folder/"request-promotion.json").read_text())
    quiesce = json.loads((folder/"request-quiesce.json").read_text())
    assert checks and checks[0][0] == token
    assert stages == [{"attended_capacity_window":token}]
    for request in (promotion,quiesce):
        assert request["attended_capacity_window"] == token
        assert request["capacity_stop_handoff"] is False
    assert release.state_of(folder)["step"] == "prepared"


def test_正式容量交接沿原生被動停線且移除舊窗口(site, monkeypatch):
    from scripts import pantheon_capacity_stop_handoff as capacity_handoff
    folder = rehearse()
    current = release.live()
    current["promotion"].update(attended_capacity_window="已到期舊窗口", capacity_stop_handoff=False)
    current["quiesce"].update(attended_capacity_window="已到期舊窗口", capacity_stop_handoff=False)
    monkeypatch.setattr(release, "loaded", lambda: dict.fromkeys(release.manifest.SERVICE_LABELS, "-"))
    monkeypatch.setattr(capacity_handoff, "inspect", lambda data: {"closed":False})
    release.command_prepare(argparse.Namespace(release=str(folder), attended_capacity_window=None, capacity_stop_handoff=True))
    promotion=json.loads((folder/"request-promotion.json").read_text())
    quiesce=json.loads((folder/"request-quiesce.json").read_text())
    assert promotion["capacity_stop_handoff"] is quiesce["capacity_stop_handoff"] is True
    assert quiesce["admission_mode"] == "passive"
    assert all((folder/name).stat().st_mode & 0o777 == 0o600 for name in ("request-promotion.json","request-quiesce.json"))
    assert "attended_capacity_window" not in promotion and "attended_capacity_window" not in quiesce
    assert site.calls == ["quiesce", "plan", "prepare"]
    assert len(list((folder/"plists-before").glob("*.plist"))) == len(release.manifest.SERVICE_LABELS)


@pytest.mark.parametrize("fault", ["active", "missing", "window"])
def test_正式交接前提錯誤不碰服務或版本(tmp_path, monkeypatch, fault):
    services=dict.fromkeys(release.manifest.SERVICE_LABELS, "-")
    if fault == "active":services[release.GUARD]="123"
    if fault == "missing":services.pop(release.GUARD)
    monkeypatch.setattr(release, "loaded", lambda:services)
    monkeypatch.setattr(release, "live", lambda:pytest.fail("前置拒絕不得碰現役"))
    with pytest.raises(release.Stop):
        release.prepare(tmp_path, {}, capacity_stop_handoff=True,
                        attended_capacity_window="不准另開" if fault == "window" else None)


@pytest.mark.parametrize("old_window", [False, True])
def test_正式交接後下一次一般換版不繼承交接模式(site, old_window):
    folder = rehearse(); stop(folder)
    current = release.live()
    for request in (current["promotion"], current["quiesce"]):
        request["capacity_stop_handoff"] = True
        if old_window: request["attended_capacity_window"] = "舊窗口不得繼承"
    release.command_prepare(options(folder))
    promotion=json.loads((folder/"request-promotion.json").read_text())
    quiesce=json.loads((folder/"request-quiesce.json").read_text())
    assert promotion["capacity_stop_handoff"] is quiesce["capacity_stop_handoff"] is False
    assert "attended_capacity_window" not in promotion and "attended_capacity_window" not in quiesce
    assert quiesce["admission_mode"] == "operator_stopped"


def test_換版測試不得碰實機launchctl(site,monkeypatch):
    original = subprocess.run
    native=[]
    def isolated(*args,**kwargs):
        argv=args[0]
        if Path(argv[0]).name == "launchctl":
            native.append(argv)
            raise AssertionError("測試越界呼叫實機 launchctl")
        return original(*args,**kwargs)
    monkeypatch.setattr(subprocess,"run",isolated)
    folder=rehearse();stop(folder)
    assert native == []
