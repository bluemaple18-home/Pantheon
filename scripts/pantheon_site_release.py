"""程式改版的固定上線流程；不負責發文章，文章照常由 Publisher 發布。

check    唯讀：列出會上什麼、版號、有沒有擋路的東西
rehearse 不停發文：先備好新的執行目錄、跑完整檢查、每種語言各試發一篇
stop     演練通過才准停；等七個服務各自做完手上的工作再停（先備份設定）
prepare  定版、把演練後新發的文章補進新目錄、換版前檢查；不碰正式網站
apply    推上主線並換版；一次上線只能執行一次
recover  apply 推上主線後中斷時，沿用原交易把同一版裝完
verify   唯讀：服務、啟動閘門、版本、公開網址讀回
restore  換版沒成功時，回到停機前的設定並重新啟動

前一版、版號、目錄、交易編號全部由現場讀出，不需要每次改腳本。
換版本身沿用 scripts.pantheon_content_runtime_promotion，不另做一套。
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Iterator
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import pantheon_content_runtime_manifest as manifest  # noqa: E402
from scripts.pantheon_locales import NATIVE_LOCALES  # noqa: E402

AGENTS = Path.home() / "Library/LaunchAgents"
GUARD = "com.pantheon.content-capacity-guard"
CODE_PATHS = ("scripts", "ops", "config")
SITE = "https://www.mysticpantheon.com"
COPY_NAME = "pantheon-release-next.noindex"  # 演練時備好的下一版執行目錄；定版時改成正式名稱
REHEARSAL_HOURS = 6
UNFINISHED = ("stopping", "stopped", "preparing", "prepared", "applying")
REHEARSAL_SLOWDOWN = 2  # 12-27 實測：同一份完整性檢查，停機後約 97 秒，演練時低優先又和發文並行要 235 秒
REHEARSAL_WORKERS = 1  # 12-28 單份展開實測 27 秒；完整演練串行保留全部檢查，避免競爭外接碟
YIELD = ("taskpolicy", "-d", "utility", "nice", "-n", "10")  # 演練一律讓路給正在進行的發文
FSCK_BYTES = 1024 * 1024  # 與換版工具的指令輸出上限相同
FSCK_SECONDS = 240  # 與換版工具的上限相同
CONTENT_COMMIT = "chore(content): publish "
LANES = ("agy-gemini-new", "agy-gemini-rewrite", "agy-gemini-i18n-new", "agy-gemini-i18n-rewrite")


class Stop(Exception):
    """條件不符就停，不硬做。"""


def run(*args: str, cwd: Path | None = None, check: bool = True, **kwargs: Any) -> str:
    result = subprocess.run(args, cwd=cwd or ROOT, text=True, capture_output=True, **kwargs)
    if check and result.returncode:
        raise Stop(f"指令失敗：{' '.join(args[:4])}…\n{(result.stderr or result.stdout)[-600:]}")
    return result.stdout.strip()


def git(*args: str, cwd: Path | None = None, check: bool = True, **kwargs: Any) -> str:
    return run("git", *args, cwd=cwd, check=check, **kwargs)


def need(condition: Any, message: str) -> None:
    if not condition:
        raise Stop(message)


def version_at(ref: str) -> int:
    match = re.search(r'"version": "0\.3\.(\d+)"', git("show", f"{ref}:package.json"))
    need(match, f"讀不到 {ref} 的版號")
    return int(match[1])


def live() -> dict[str, Any]:
    """現役設定：以實際安裝的服務設定為準，七個服務必須指向同一份。"""
    paths = set()
    for label in manifest.SERVICE_LABELS:
        payload = plistlib.loads((AGENTS / f"{label}.plist").read_bytes())
        paths.add(payload["EnvironmentVariables"]["PANTHEON_RUNTIME_MANIFEST"])
    need(len(paths) == 1, f"七個服務指向不同版本：{sorted(paths)}")
    path = Path(paths.pop())
    staged = path.parent
    for label in manifest.SERVICE_LABELS:
        need((staged / f"{label}.plist").read_bytes() == (AGENTS / f"{label}.plist").read_bytes(),
             f"{label} 的現場設定和上次成品不同，請先查清楚")
    return {"manifest": path, "staged": staged, "release": staged.parent, "data": json.loads(path.read_text()),
            "promotion": json.loads((staged.parent / "request-promotion.json").read_text()),
            "quiesce": json.loads((staged.parent / "request-quiesce.json").read_text())}


def loaded() -> dict[str, str]:
    rows = (line.split("\t") for line in run("launchctl", "list").splitlines())
    return {row[2]: row[0] for row in rows if len(row) == 3 and row[2] in manifest.SERVICE_LABELS}


def barrier_path(staged: Path) -> Path:
    """啟動閘門：檔案出現前，服務只是載入等待，不會真的工作。"""
    paths = set()
    for label in manifest.SERVICE_LABELS:
        arguments = plistlib.loads((staged / f"{label}.plist").read_bytes())["ProgramArguments"]
        paths.add(arguments[arguments.index("--barrier") + 1])
    need(len(paths) == 1, f"七個服務的啟動閘門不同：{sorted(paths)}")
    return Path(paths.pop())


def working() -> bool:
    """七個服務都在，而且啟動閘門已放行；只有載入時服務不會真的工作。"""
    return set(loaded()) == set(manifest.SERVICE_LABELS) and barrier_path(live()["staged"]).is_file()


def blockers(current: dict[str, Any]) -> list[str]:
    """服務停妥後，還有誰在碰執行目錄；換版工具會把這些算成沒停乾淨。"""
    roots = [current["data"]["actor_root"], str(Path(current["data"]["queue_root"]).parent)]
    mine, pid = {os.getpid()}, os.getppid()
    while pid > 1:
        mine.add(pid)
        pid = int(run("ps", "-o", "ppid=", "-p", str(pid), check=False) or 0)
    found = []
    for line in run("ps", "-axo", "pid=,command=").splitlines():
        number, _, command = line.strip().partition(" ")
        if int(number) not in mine and any(root in command for root in roots):
            found.append(f"程序 {number}：{command[:120]}")
    number = ""
    for line in run("lsof", "-n", "-d", "cwd", "-Fpn", check=False).splitlines():
        if line.startswith("p"):
            number = line[1:]
        elif line.startswith("n") and any(line[1:].startswith(root) for root in roots):
            found.append(f"程序 {number} 停在執行目錄：{line[1:]}")
    return found


def survey(branch: str) -> dict[str, Any]:
    """上線前的事實盤點；只讀不寫。"""
    need(not git("status", "--porcelain"), "工作目錄還有未提交的修改")
    git("fetch", "-q", "origin", "main")
    base = git("rev-parse", "origin/main")
    fork = git("merge-base", base, branch)
    commits = git("log", "--reverse", "--format=%s", f"{fork}..{branch}").splitlines()
    need(commits, f"{branch} 沒有要上線的修改")
    drift = git("diff", "--name-only", fork, base, "--", *CODE_PATHS)
    need(not drift, f"主線的程式已變動，請先更新分支再驗收：{drift[:300]}")
    number = version_at(base) + 1
    need(not git("ls-remote", "--tags", "origin", f"v0.3.{number}"), f"版號 v0.3.{number} 已存在")
    return {"base": base, "fork": fork, "branch": branch, "branch_sha": git("rev-parse", branch), "version": number, "commits": commits}


def release_dir(value: str | None) -> Path:
    if value:
        return Path(value).resolve()
    found = sorted((ROOT / ".work/releases").glob("*/state.json"))
    need(found, "還沒有進行中的上線，請先執行 rehearse")
    return found[-1].parent


def state_of(folder: Path) -> dict[str, Any]:
    return json.loads((folder / "state.json").read_text())


def save(folder: Path, **changes: Any) -> dict[str, Any]:
    path = folder / "state.json"
    state = (json.loads(path.read_text()) if path.exists() else {}) | changes
    fresh = path.with_suffix(".tmp")
    fresh.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    fresh.replace(path)  # 寫到一半被中斷也要讀得到上一步，才能恢復
    return state


def command_check(args: argparse.Namespace) -> None:
    facts, current = survey(args.branch), live()
    print(f"現役：{current['data']['identity']}；要上線：v0.3.{facts['version']}")
    print("\n".join(f"  - {subject}" for subject in facts["commits"]))
    # 服務執行中時，它們自己的子程序也會列出；停妥後還在的才真的擋路，prepare 會再查一次。
    watching = blockers(current)
    print("目前碰到執行目錄的程序：" + ("；".join(watching) if watching else "無"))
    print("服務：" + "、".join(f"{label.removeprefix('com.pantheon.')}{'（執行中）' if pid != '-' else ''}" for label, pid in loaded().items()))


@contextmanager
def only_one(copy: Path, release: Path | None = None) -> Iterator[None]:
    """會改現場的步驟同一時間只准一個；停機後到服務回來前的空檔也算占用，不論從哪一份工作目錄執行。"""
    with open(copy.with_suffix(".lock"), "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("另一個換版流程正在執行，等它做完再試") from None
        handle.seek(0)
        owner = Path(handle.read() or "/")
        if owner != release and (owner / "state.json").exists():
            need(state_of(owner)["step"] not in UNFINISHED or working(),
                 f"另一個換版已停機、還沒做完，先完成或恢復它：{owner}")
        if release and owner != release:
            handle.truncate(0)
            handle.write(str(release))
            handle.flush()
        yield


@contextmanager
def my_turn(value: str | None) -> Iterator[tuple[Path, dict[str, Any]]]:
    """先拿到鎖才讀目前步驟，兩邊同時操作時不會各自以為輪到自己。

    本工具被強制終止後，它啟動的換版程序和推送仍可能在跑，那時鎖已放開，要另外確認。
    """
    folder = release_dir(value)
    with only_one(Path(state_of(folder)["copy"]), folder):
        state = state_of(folder)
        running = run("pgrep", "-f", f"{folder}/request-|refs/tags/v0.3.{state.get('version')}:", check=False)
        need(not running, f"上一步的換版程序還在執行（{running.split()}），等它結束再試")
        yield folder, state


def build_copy(copy: Path, source: Path, remote: str) -> None:
    """每次演練都重建備用目錄，不沿用上次的，已刪的標籤或舊的歷史邊界才不會留下來。

    歷史用檔案系統的瞬間複本（各自獨立，不是連結）：git clone 遇到淺層來源會把整份歷史重新打包，搶走發文的外接碟。
    """
    partial = copy.with_suffix(".partial.noindex")
    for old in (partial, copy):  # 這兩個名稱只有本工具會建立
        if old.exists():
            shutil.rmtree(old)
    run("git", "init", "-q", "-b", "main", str(partial), cwd=Path.home())
    git("remote", "add", "origin", remote, cwd=partial)
    objects, shallow = (Path(git("rev-parse", "--path-format=absolute", "--git-path", name, cwd=source))
                        for name in ("objects", "shallow"))
    run("cp", "-cR", f"{objects}/", str(partial / ".git/objects"))
    for unfinished in list((partial / ".git/objects").rglob("tmp_*")):  # 來源庫寫到一半或中斷的暫存，不屬於歷史
        shutil.rmtree(unfinished) if unfinished.is_dir() else unfinished.unlink(missing_ok=True)
    if shallow.exists():
        shutil.copy2(shallow, partial / ".git/shallow")
    refresh_copy(partial, source)
    partial.rename(copy)


def refresh_copy(copy: Path, source: Path) -> None:
    """只補差異；不觸發 Git 背景整理，檢查過的檔案才不會又變。"""
    git("-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "-q", "--prune", "--tags", "--force", str(source),
        "+refs/heads/*:refs/remotes/origin/*", cwd=copy)


def trial_environment(current: dict[str, Any], scratch: Path) -> dict[str, str]:
    """沿用發文服務的工具位置，但不帶正式資料位置；暫存一律放外接碟。"""
    service = plistlib.loads((AGENTS / "com.pantheon.agy-content-publisher.plist").read_bytes())["EnvironmentVariables"]
    kept = {key: value for key, value in service.items() if not key.startswith(("PANTHEON_", "AGY_", "PYTEST_"))}
    base = {key: value for key, value in os.environ.items() if not key.startswith(("PANTHEON_", "AGY_", "PYTEST_"))}
    return base | kept | {"PANTHEON_RUNTIME_UV_EXECUTABLE": current["data"]["uv_executable"], "TMPDIR": str(scratch),
                          "PYTHONDONTWRITEBYTECODE": "1", "UV_PROJECT_ENVIRONMENT": ".venv"}


def rehearsal_checks(current: dict[str, Any], trial: Path, scratch: Path, logs: Path,
                     copy: Path) -> dict[str, Callable[[], None]]:
    """停機後才會做、或發文當下才會做的事，全部先做一遍。"""
    environment = trial_environment(current, scratch)
    python = (*YIELD, current["data"]["uv_executable"], "run", "--frozen", "python", "-B")

    def logged(name: str, *command: str, **extra: str) -> None:
        with open(logs / f"{name}.log", "a") as handle:
            code = subprocess.run((*python, *command), cwd=trial, env=environment | extra, stdout=handle,
                                  stderr=subprocess.STDOUT, text=True).returncode
        need(code == 0, f"原因見 {logs / f'{name}.log'}")

    def site() -> None:
        logged("site", "scripts/build_pages_seo.py", "--output-dir", str(scratch / "site"))
        logged("site", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_pages_seo_artifacts.py",
               PANTHEON_PAGES_SITE=str(scratch / "site"))

    def publish(locale: str) -> None:
        logged(f"publish-{locale}", "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={scratch / locale}",
               f"tests/test_locale_matrix_native_vertical.py::test_native_create_writer_reviewer_publisher_and_locale_render[{locale}]")

    def gate() -> None:
        logged("gate", "-c", "from pathlib import Path; from scripts.agy_content_publisher import _run_release_tests; "
               "_run_release_tests(Path.cwd())")

    def history() -> None:
        # 在途稿件與歷史收據的核對只讀不寫；發文剛好在收尾時會暫時不符，隔一會再看。
        code = ("import json, sys; from pathlib import Path; from types import SimpleNamespace as N; "
                "from scripts.pantheon_content_release_preservation import inventory; "
                "a = json.loads(sys.argv[1]); inventory(N(source_repo=Path(a['source']), transaction_root=Path(a['transaction'])), a['data'])")
        payload = json.dumps({"source": current["promotion"]["source_repo"], "data": current["data"],
                              "transaction": str(Path(current["promotion"]["transaction_root"]).parent / "release-rehearsal")})
        for attempt in range(3):
            try:
                return logged("history", "-c", code, payload)
            except Stop:
                if attempt == 2:
                    raise
                time.sleep(60)

    def copied() -> None:
        build_copy(copy, Path(current["promotion"]["source_repo"]), current["promotion"]["expected_remote"])
        git("checkout", "-q", "--detach", "refs/remotes/origin/main", cwd=copy)  # 先放好上一版的檔案，定版時只換差異
        need(not git("status", "--porcelain", "--untracked-files=all", cwd=copy), f"備用目錄有多餘的檔案：{copy}")
        started = time.monotonic()
        output = run(*YIELD, "git", "fsck", "--full", "--no-reflogs", cwd=copy)
        seconds = round(time.monotonic() - started)
        need(len(output.encode()) < FSCK_BYTES, "完整性檢查的輸出超過換版工具上限，停機後會被擋；來源庫要先整理")
        need(seconds <= FSCK_SECONDS * REHEARSAL_SLOWDOWN, f"完整性檢查要 {seconds} 秒，停機後可能逾時；等外接碟空閒再演練")

    return {"備好新目錄": copied, "發文前檢查": gate, "網站建置與連結": site, "歷史稿件核對": history,
            **{f"試發 {locale}": lambda locale=locale: publish(locale) for locale in NATIVE_LOCALES}}


def discard(folder: Path) -> None:
    """清掉演練用的試驗目錄與暫存；紀錄留著。"""
    if (folder / "trial.noindex").exists():
        git("worktree", "remove", "--force", str(folder / "trial.noindex"), check=False)
    shutil.rmtree(folder / "scratch.noindex", ignore_errors=True)


def command_rehearse(args: argparse.Namespace) -> None:
    """發文照常進行；全部通過才會留下可以停機的紀錄。"""
    current = live()
    copy = Path(current["data"]["actor_root"]).parent / COPY_NAME
    with only_one(copy):
        rehearse(args, current, copy)


def rehearse(args: argparse.Namespace, current: dict[str, Any], copy: Path) -> None:
    facts = survey(args.branch)
    slug = re.sub(r"[^a-z0-9]+", "-", args.branch.lower()).strip("-")
    folder = ROOT / ".work/releases" / f"{datetime.now():%Y%m%d-%H%M%S}-{slug}"
    logs, scratch, trial = folder / "rehearsal", folder / "scratch.noindex", folder / "trial.noindex"
    for path in (logs, scratch):
        path.mkdir(parents=True)
    folder.chmod(0o700)
    save(folder, branch=args.branch, summary=args.summary, copy=str(copy), step="rehearsing")
    failed, seconds = {}, {}

    def timed(name: str, action: Callable[[], None]) -> None:
        started = time.monotonic()
        try:
            action()
        except Exception as reason:  # 一次列出全部問題，不要修一個才看到下一個
            failed[name] = str(reason)
        seconds[name] = round(time.monotonic() - started)
        print(f"{datetime.now():%H:%M:%S} {'未通過' if name in failed else '通過'} {name}（{seconds[name]} 秒）", flush=True)

    for old in folder.parent.iterdir():  # 上次演練被強制中斷時留下的暫存
        if old != folder:
            discard(old)
    try:
        git("worktree", "add", "-q", "--detach", str(trial), facts["base"])
        git("cherry-pick", f"{facts['fork']}..{facts['branch_sha']}", cwd=trial)
        run(current["data"]["uv_executable"], "sync", "--frozen", "-q", cwd=trial, env=trial_environment(current, scratch))
        checks = rehearsal_checks(current, trial, scratch, logs, copy)
        with ThreadPoolExecutor(REHEARSAL_WORKERS) as pool:
            list(pool.map(lambda item: timed(*item), checks.items()))
    finally:
        discard(folder)
        save(folder, step="rehearsal_failed")
    need(not failed, "演練沒過，發文沒有受影響：\n" + "\n".join(f"- {name}：{reason}" for name, reason in failed.items()))
    options = {}
    if getattr(args, "with_unopened_return", False):
        workspace = folder / "unopened-return"
        workspace.mkdir(mode=0o700)
        standby = workspace / "actor.noindex"
        build_copy(standby, Path(current["promotion"]["source_repo"]),
                   current["promotion"]["expected_remote"])
        output = run(*YIELD, "git", "fsck", "--full", "--no-reflogs", cwd=standby, timeout=FSCK_SECONDS)
        need(len(output.encode()) < FSCK_BYTES, "退回副本完整性檢查輸出超限")
        options["with_unopened_return"] = True
    save(folder, step="rehearsed", rehearsal={"at": time.time(), "base": facts["base"], "branch_sha": facts["branch_sha"],
                                              "copy_id": copy.stat().st_ino, "seconds": seconds}, **options)
    print(f"演練通過，可以停機換版：{folder}")


def next_actor(current: dict[str, Any], number: int) -> Path:
    return Path(current["data"]["actor_root"]).parent / f"pantheon-release-v{number}-actor"


def as_rehearsed(state: dict[str, Any]) -> dict[str, Any]:
    """停機前與定版前都要成立：同一份內容、之後主線只多了新文章、新版的名稱還沒被用過。"""
    proof, facts = state["rehearsal"], survey(state["branch"])
    need(facts["branch_sha"] == proof["branch_sha"], "演練後又改了內容，請重新演練")
    copy = Path(state["copy"])
    need(copy.is_dir() and copy.stat().st_ino == proof["copy_id"], "備好的新目錄不見了或已被別次演練、換版用掉，請重新演練")
    git("merge-base", "--is-ancestor", proof["base"], facts["base"])
    later = git("log", "--format=%s", f"{proof['base']}..{facts['base']}").splitlines()
    others = [subject for subject in later if not subject.startswith(CONTENT_COMMIT)]
    need(not others, "演練後主線多了文章以外的修改，請重新演練：" + "；".join(others[:3]))
    try:
        head = facts["base"]  # 和定版一樣逐筆套用，但不動工作目錄
        for commit in git("rev-list", "--reverse", f"{facts['fork']}..{facts['branch_sha']}").splitlines():
            tree = git("merge-tree", "--write-tree", "--merge-base", f"{commit}^", head, commit).splitlines()[0]
            need(tree != git("rev-parse", f"{head}^{{tree}}"), f"{commit[:9]} 的內容主線已經有了")
            head = git("commit-tree", tree, "-p", head, "-m", "預檢")
    except Stop as reason:
        raise Stop(f"新發的文章和這次修改改到同一處，請更新分支再演練：{reason}") from None
    current, tag = live(), f"v0.3.{facts['version']}"
    for repository in (ROOT, Path(current["promotion"]["source_repo"])):
        need(not git("tag", "-l", tag, cwd=repository), f"{repository} 已有 {tag}，是上次沒做完的定版留下的，先處理再換版")
    need(not next_actor(current, facts["version"]).exists(), f"{tag} 的執行目錄已存在，是上次沒做完的定版留下的，先處理再換版")
    return facts


def command_stop(args: argparse.Namespace) -> None:
    with my_turn(args.release) as (folder, state):
        need(state["step"] == "rehearsed", f"目前步驟是 {state['step']}；要先演練通過才能停機")
        need(time.time() - state["rehearsal"]["at"] < REHEARSAL_HOURS * 3600, f"演練已超過 {REHEARSAL_HOURS} 小時，請重新演練")
        stop(folder, state, args.timeout)


def stop(folder: Path, state: dict[str, Any], timeout: int) -> None:
    as_rehearsed(state)
    refresh_copy(Path(state["copy"]), Path(live()["promotion"]["source_repo"]))  # 來源庫補不了差異的話，要在停機前就知道
    backup = folder / "plists-before"
    backup.mkdir(exist_ok=True)
    for label in manifest.SERVICE_LABELS:
        shutil.copy2(AGENTS / f"{label}.plist", backup)
    save(folder, step="stopping")
    domain, deadline = f"gui/{os.getuid()}", time.monotonic() + timeout
    # 守門員最後停：前面還在收尾時仍要有人看容量。
    for group in ([label for label in manifest.SERVICE_LABELS if label != GUARD], [GUARD]):
        waiting = list(group)
        while waiting:
            now = loaded()
            for label in list(waiting):
                if now.get(label, "-") != "-":
                    continue
                run("launchctl", "disable", f"{domain}/{label}")  # 原本就沒載入的也要停用，否則停機後定版會被擋
                if label in now:
                    run("launchctl", "bootout", f"{domain}/{label}")
                    print(f"{datetime.now():%H:%M:%S} 已停 {label}", flush=True)
                waiting.remove(label)
            need(time.monotonic() < deadline, f"逾時，仍在執行：{waiting}；可用 restore 恢復")
            time.sleep(0.5 if waiting else 0)
    save(folder, step="stopped")
    print(f"全部停妥：{folder}")


def bump(number: int, facts: dict[str, Any], summary: str, evidence: Path, *, repo: Path | None = None) -> None:
    root = repo or ROOT
    old = number - 1
    for name, text in (("package.json", '"version": "0.3.{}"'), ("pyproject.toml", 'version = "0.3.{}"')):
        content = (root / name).read_text(encoding="utf-8")
        need(content.count(text.format(old)) == 1, f"{name} 版號格式不符")
        (root / name).write_text(content.replace(text.format(old), text.format(number)), encoding="utf-8")
    log = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    marker, total = f"## [0.3.{old}]", re.search(r"公開文章總數：(\d+)", log)
    need(log.count(marker) == 1 and total, "CHANGELOG 格式不符")
    entry = (f"## [0.3.{number}] - {datetime.now():%Y-%m-%d}\n\n- Release tag：`v0.3.{number}`\n- 公開文章總數：{total[1]}\n"
             f"- 發布範圍：{summary}。不含新文章，寫法規範與審稿標準不變。\n"
             f"- 內容：{'；'.join(facts['commits'])}\n"
             f"- 驗證：專項測試、回歸與未修改主線對照、release record gate。\n- 證據：`{evidence}`\n\n")
    (root / "CHANGELOG.md").write_text(log.replace(marker, entry + marker), encoding="utf-8")


def rebind(value: Any, mapping: list[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        for old, new in mapping:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [rebind(item, mapping) for item in value]
    if isinstance(value, dict):
        return {key: rebind(item, mapping) for key, item in value.items()}
    return value


def _restore_publisher_test(payload: dict[str, Any]) -> None:
    """只移除舊版分類頁的單項排除，保留其他啟動設定。"""
    env = payload.get("EnvironmentVariables", {})
    if env.get("PYTEST_ADDOPTS") == "--deselect=tests/test_web.py::test_cloudflare_pages_wildcard_rewrite_uses_prerendered_article_shells":
        del env["PYTEST_ADDOPTS"]


def write_staged(folder: Path, current: dict[str, Any], actor: Path, sha: str, number: int,
                 *, attended_capacity_window: str | None = None) -> Path:
    """沿用現役排程與參數，只換成新版本；服務類型以新版範本為準。"""
    from scripts import agy_content_publisher as publisher

    old, staged = current["data"], folder / "staged"
    staged.mkdir(mode=0o700)
    identity = f"release-v0.3.{number}"
    new = manifest.build_manifest(
        actor_root=actor, actor_head=sha, queue_root=Path(old["queue_root"]),
        publisher_state_root=Path(old["publisher_state_root"]), log_root=Path(old["log_root"]),
        identity=identity, generation=f"{identity}-{sha[:9]}-native", runtime_digest=publisher.runtime_manifest_digest(actor),
        config_version=old["config_version"], python_executable=Path(old["python_executable"]),
        uv_executable=Path(old["uv_executable"]), attended_capacity_window=attended_capacity_window)
    target = staged / "formal-manifest.json"
    manifest.write_manifest(target, new)
    pairs = {str(current["manifest"]): str(target)} | {
        old[key]: new[key] for key in ("actor_root", "generation", "identity", "actor_head", "manifest_digest",
                                       "runtime_identity_digest", "runtime_digest")}
    mapping = sorted(pairs.items(), key=lambda pair: -len(pair[0]))
    paths = []
    for label in manifest.SERVICE_LABELS:
        payload = rebind(plistlib.loads((current["staged"] / f"{label}.plist").read_bytes()), mapping)
        short = label.removeprefix("com.pantheon.")
        if short == "agy-content-publisher":
            _restore_publisher_test(payload)
        if label == GUARD:
            node = os.environ.get("PANTHEON_ALERT_NODE_BIN") or shutil.which("node")
            entry = Path(os.environ.get("PANTHEON_ALERT_OPENCLAW_BIN", str(Path.home() / "new clawd/openclaw.mjs")))
            need(node and Path(node).is_file() and entry.is_file(), "既有通知程式不存在，不能上線後才發現通知失效")
            payload["EnvironmentVariables"].update(PANTHEON_ALERT_NODE_BIN=node, PANTHEON_ALERT_OPENCLAW_BIN=str(entry))
        template = actor / f"ops/launchd/com.pantheon.{'agy-gemini-lane' if short in LANES else short}.plist.example"
        payload["ProcessType"] = plistlib.loads(template.read_bytes())["ProcessType"]
        path = staged / f"{label}.plist"
        path.write_bytes(plistlib.dumps(payload))
        path.chmod(0o600)
        need(old["actor_root"] not in path.read_text(), f"{label} 仍指向舊版")
        paths.append(path)
    result = manifest.aggregate_plist_preflight(new, paths, expected_activation_mode="normal")
    print("設定預檢：", result["status"])
    return target


def promote(folder: Path, state: dict[str, Any], action: str, request: str, *extra: str) -> dict[str, Any]:
    """呼叫既有換版工具；輸出原件留在上線資料夾。"""
    environment = os.environ | {"PYTHONPATH": state["actor"], "PYTHONDONTWRITEBYTECODE": "1"}
    command = [state["python"], "-B", "-m", "scripts.pantheon_content_runtime_promotion", f"{action}-publisher-guard",
               "--request-json", str(folder / request), *extra]
    result = subprocess.run(command, cwd=Path.home(), env=environment, text=True, capture_output=True)
    (folder / f"{action}.out").write_text(result.stdout)
    (folder / f"{action}.err").write_text(result.stderr)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = {}
    print(f"{action}：{payload.get('status')} {payload.get('error') or ''}", flush=True)
    need(result.returncode == 0, f"{action} 未通過，原件在 {folder}\n{result.stderr[-400:]}")
    return payload


def command_prepare(args: argparse.Namespace) -> None:
    with my_turn(args.release) as (folder, state):
        handoff = getattr(args, "capacity_stop_handoff", False)
        need(state["step"] == ("rehearsed" if handoff else "stopped"), f"目前步驟是 {state['step']}，不能準備")
        options = {"capacity_stop_handoff": True} if handoff else {}
        prepare(folder, state, attended_capacity_window=getattr(args, "attended_capacity_window", None), **options)


def prepare(folder: Path, state: dict[str, Any], *, attended_capacity_window: str | None = None,
            capacity_stop_handoff: bool = False) -> None:
    need(not (capacity_stop_handoff and attended_capacity_window is not None), "正式交接不得另開臨時窗口")
    services = loaded()
    need((set(services) == set(manifest.SERVICE_LABELS) and all(pid == "-" for pid in services.values()))
         if capacity_stop_handoff else not services, "服務沒有停妥")
    current = live()
    if capacity_stop_handoff:
        from scripts import pantheon_capacity_stop_handoff as capacity_handoff
        need(not capacity_handoff.inspect(current["data"])["closed"], "原事故已結案，不另開交接")
    if attended_capacity_window is not None:
        manifest.validate_attended_capacity_window(attended_capacity_window,
            Path(current["data"]["queue_root"]), Path(current["data"]["publisher_state_root"]))
    found = blockers(current)
    need(not found, "還有程序在碰執行目錄，先關掉再試：\n" + "\n".join(found))
    facts = as_rehearsed(state)
    if capacity_stop_handoff:
        backup = folder / "plists-before"
        backup.mkdir(mode=0o700)
        for label in manifest.SERVICE_LABELS:
            shutil.copy2(AGENTS / f"{label}.plist", backup)
    source, actor = Path(current["promotion"]["source_repo"]), next_actor(current, facts["version"])
    transaction = Path(current["promotion"]["transaction_root"]).parent / f"release-v{facts['version']}-{datetime.now():%H%M%S}"
    need(not transaction.exists(), "交易編號已存在")
    save(folder, step="preparing")

    git("checkout", "-q", "-B", f"release/v0.3.{facts['version']}", facts["base"])
    git("cherry-pick", f"{facts['fork']}..{facts['branch_sha']}")
    need(not git("diff", facts["branch_sha"], "HEAD", "--", *CODE_PATHS), "程式和已驗收的版本不同")
    bump(facts["version"], facts, state["summary"], folder)
    git("add", "CHANGELOG.md", "package.json", "pyproject.toml")
    git("diff", "--cached", "--check")
    title = f"v0.3.{facts['version']} {state['summary']}"
    git("commit", "-q", "-m", f"chore(release): {title}")
    git("tag", "-a", f"v0.3.{facts['version']}", "-m", title)
    sha = git("rev-parse", "HEAD")
    print(run(sys.executable, "-B", "scripts/check_release_record.py", "--base-ref", "origin/main", "--target-ref", "HEAD",
              "--require-head-tag").splitlines()[-1])
    if Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")) != source:
        git("push", "-q", str(source), f"refs/tags/v0.3.{facts['version']}")
    git("push", "-q", "-f", str(source), f"{sha}:refs/heads/main")
    copy = Path(state["copy"])
    refresh_copy(copy, source)  # 演練時已備好，這裡只補之後新發的文章
    git("checkout", "-q", "--detach", sha, cwd=copy)
    git("branch", "-q", "-f", "main", sha, cwd=copy)
    copy.rename(actor)

    window_options = ({"attended_capacity_window": attended_capacity_window}
                      if attended_capacity_window is not None else {})
    target = write_staged(folder, current, actor, sha, facts["version"], **window_options)
    promotion = current["promotion"] | {
        "old_manifest_path": str(current["manifest"]), "new_manifest_path": str(target), "transaction_root": str(transaction),
        "release_tag": f"v0.3.{facts['version']}", "before_sha": facts["base"], "target_sha": sha,
        "staged_plists": [str(folder / "staged" / Path(path).name) for path in current["promotion"]["staged_plists"]]}
    quiesce = current["quiesce"] | {"old_manifest_path": str(current["manifest"]), "transaction_root": str(transaction),
                                    "admission_mode": "operator_stopped"}
    for request in (promotion, quiesce):
        request.pop("attended_capacity_window", None)
        request["capacity_stop_handoff"] = False
    if attended_capacity_window is not None:
        promotion.update(attended_capacity_window=attended_capacity_window, capacity_stop_handoff=False)
        quiesce.update(attended_capacity_window=attended_capacity_window, capacity_stop_handoff=False)
    if capacity_stop_handoff:
        for request in (promotion, quiesce):
            request.pop("attended_capacity_window", None)
            request["capacity_stop_handoff"] = True
        quiesce["admission_mode"] = "passive"
    (folder / "request-promotion.json").write_text(json.dumps(promotion, ensure_ascii=False, indent=2))
    (folder / "request-quiesce.json").write_text(json.dumps(quiesce, ensure_ascii=False, indent=2))
    for name in ("request-promotion.json", "request-quiesce.json"):
        (folder / name).chmod(0o600)
    state = save(folder, version=facts["version"], sha=sha, base=facts["base"], actor=str(actor),
                 python=current["data"]["python_executable"])
    promote(folder, state, "quiesce", "request-quiesce.json")
    digest = promote(folder, state, "plan", "request-promotion.json")["plan_digest"]
    promote(folder, state, "prepare", "request-promotion.json", "--expected-plan-digest", digest)
    if state.get("with_unopened_return"):
        prepare_unopened_return(folder, state | {"digest": digest})
    save(folder, step="prepared", digest=digest)
    print(f"準備完成 v0.3.{facts['version']}；尚未上線")


UNOPENED_CONTROL = {
    "scripts/pantheon_site_release.py", "scripts/pantheon_content_runtime_promotion.py",
}
UNOPENED_METADATA = {"CHANGELOG.md", "package.json", "pyproject.toml"}
UNOPENED_PRODUCT = {"scripts/agy_content_publisher.py", "scripts/agy_seo_copy_pipeline.py"}


def prepare_unopened_return(folder: Path, state: dict[str, Any]) -> None:
    """送出前定版退回產物及設定，保留同版退回控制程式。"""
    workspace = folder / "unopened-return"
    actor = workspace / "actor.noindex"
    current = live()
    from scripts import pantheon_runtime_activation as activation, pantheon_content_runtime_promotion as controller

    original = controller._pg_request_from_file(folder / "request-promotion.json")
    need(original.controlled_quiesce and not original.capacity_stop_handoff
         and original.attended_capacity_window is None, "未開閘退回只支援一般換版")
    receipt = activation.load_action_receipt(controller._pg_receipt_path(original))
    need(receipt["status"] == "PREPARED" and receipt["plan_digest"] == state["digest"],
         "原換版尚未定版")
    refresh_copy(actor, original.source_repo)
    git("checkout", "-q", "--detach", original.target_sha, cwd=actor)
    changed = set(git("diff", "--name-only", original.before_sha, original.target_sha, cwd=actor).splitlines())
    affected = changed - UNOPENED_METADATA - UNOPENED_CONTROL
    need(affected and all(path in UNOPENED_PRODUCT or path.startswith("tests/") for path in affected),
         "候選超出本次可退回的繁中修改")
    git("restore", f"--source={original.before_sha}", "--staged", "--worktree", "--", *sorted(affected), cwd=actor)
    number = state["version"] + 1
    tag = f"v0.3.{number}"
    need(not git("tag", "-l", tag, cwd=actor), "退回版號已用")
    title = f"撤回 {original.release_tag} 的繁中發文修改，保留已發文章"
    bump(number, {"commits": [title]}, title, workspace, repo=actor)
    git("add", "--", *sorted(UNOPENED_METADATA), cwd=actor)
    git("diff", "--cached", "--check", cwd=actor)
    git("commit", "-q", "-m", f"chore(release): {tag} {title}", cwd=actor)
    target = git("rev-parse", "HEAD", cwd=actor)
    git("tag", "-a", tag, "-m", title, cwd=actor)
    need(set(git("diff", "--name-only", original.before_sha, target, cwd=actor).splitlines())
         <= UNOPENED_CONTROL | UNOPENED_METADATA, "退回版未保留原程式和文章")
    gate = run(state["python"], "-B", "scripts/check_release_record.py", "--base-ref", original.target_sha,
               "--target-ref", target, "--require-head-tag", cwd=actor)
    need(json.loads(gate).get("status") == "PASS", "退回版號未通過驗證")
    manifest_path = write_staged(workspace, current, actor, target, number)
    plists = [manifest_path.parent / f"{label}.plist" for label in manifest.SERVICE_LABELS]
    replacement = controller._pg_request_payload(original) | {
        "before_sha": original.target_sha, "target_sha": target, "release_tag": tag,
        "new_manifest_path": str(manifest_path), "staged_plists": [str(path) for path in plists],
        "transaction_root": str(original.transaction_root.parent / ("unopened-return-" + target)),
    }
    quiesce = json.loads((folder / "request-quiesce.json").read_text())
    quiesce["transaction_root"] = replacement["transaction_root"]
    for name, payload in (("promotion", replacement), ("quiesce", quiesce)):
        activation._write_private_json(workspace / f"request-{name}.json", payload)
    sealed = [manifest_path, *plists, workspace / "request-promotion.json", workspace / "request-quiesce.json"]
    proof = {
        "before_sha": original.target_sha, "target_sha": target, "original_plan": state["digest"],
        "tag": tag, "tag_object": git("rev-parse", f"refs/tags/{tag}", cwd=actor),
        "files": {str(path.relative_to(workspace)): controller.file_sha256(path) for path in sealed},
    }
    activation._write_private_json(workspace / "proof.json", proof)
    save(folder, unopened_return=controller._json_digest(proof))
    print(f"已備妥未開閘退回版 {tag}", flush=True)


def checked_unopened_return(folder: Path, state: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    from scripts import pantheon_runtime_activation as activation, pantheon_content_runtime_promotion as controller

    workspace = folder / "unopened-return"
    actor = workspace / "actor.noindex"
    need(workspace.resolve() == workspace and actor.resolve() == actor
         and (actor / ".git").is_dir() and not (actor / ".git").is_symlink()
         and not (actor / ".git/objects/info/alternates").exists(), "退回位置或來源已改變")
    proof = activation.load_action_receipt(workspace / "proof.json")
    need(controller._json_digest(proof) == state.get("unopened_return")
         and proof["original_plan"] == state["digest"] and proof["before_sha"] == state["sha"],
         "退回版本與原交易不符")
    need(all((workspace / relative).is_file() and not (workspace / relative).is_symlink()
             and controller.file_sha256(workspace / relative) == digest
             for relative, digest in proof["files"].items()), "退回設定缺件或改變")
    tag = f"refs/tags/{proof['tag']}"
    need(git("rev-parse", "HEAD", cwd=actor) == proof["target_sha"]
         and git("rev-parse", tag, cwd=actor) == proof["tag_object"]
         and git("rev-parse", tag + "^{commit}", cwd=actor) == proof["target_sha"]
         and git("rev-parse", "HEAD^", cwd=actor) == proof["before_sha"]
         and not git("status", "--porcelain", cwd=actor), "退回程式或版本已改變")
    return workspace, proof


def clear_unopened_waiters(request, receipt: dict[str, Any]) -> None:
    """只關閉原交易已嘗試啟動、且仍在等同一個閘門的服務。"""
    from scripts import pantheon_content_runtime_promotion as controller

    plan = receipt["plan"]
    need(receipt["plan_digest"] == controller._json_digest(plan)
         and plan["request"] == controller._pg_request_payload(request)
         and not controller._pg_handoff_published(receipt)
         and not any(event["action"] == "activate-barrier" for event in receipt["events"])
         and not os.path.lexists(plan["barrier"]), "無法證明服務仍未開閘")
    started = {event.get("label") for event in receipt["events"] if event["action"] == "bootstrap"}
    labels = set(loaded())
    for label in labels:
        installed = request.launch_agents_dir / f"{label}.plist"
        need(label in started and controller.file_sha256(installed) == plan["staged_plists"][label]["sha256"],
             "有不屬於本次未開閘交易的服務")
    for label in sorted(labels):
        need(not os.path.lexists(plan["barrier"]), "服務已開閘")
        run("launchctl", "bootout", f"gui/{os.getuid()}/{label}")
    need(not loaded(), "等候啟動的服務尚未退場")


def recover_unopened(folder: Path, state: dict[str, Any]) -> None:
    """用一次原交易交接，再由原換版控制器啟動已封定的退回版。"""
    from scripts import pantheon_runtime_activation as activation, pantheon_content_runtime_promotion as controller

    workspace, proof = checked_unopened_return(folder, state)
    original = controller._pg_request_from_file(folder / "request-promotion.json")
    replacement = controller._pg_request_from_file(workspace / "request-promotion.json")
    original_receipt = activation.load_action_receipt(controller._pg_receipt_path(original))
    need(original_receipt["plan_digest"] == controller._json_digest(original_receipt["plan"]) == state["digest"]
         and original_receipt["plan"]["request"] == controller._pg_request_payload(original)
         and original.launch_agents_dir == AGENTS and original.before_sha == state["base"]
         and original.target_sha == state["sha"] and not controller._pg_handoff_published(original_receipt)
         and not any(event["action"] == "activate-barrier" for event in original_receipt["events"]),
         "原交易不屬於尚未開閘的退回")
    child_path = controller._pg_receipt_path(replacement)
    child = activation.load_action_receipt(child_path) if child_path.exists() else None
    child_state = {"actor": str(workspace / "actor.noindex"), "python": state["python"]}
    ref, tag = original.remote_ref, f"refs/tags/{proof['tag']}"
    old_tag = original_receipt["plan"]["release"]["tag_ref"]
    ref_rows = git("ls-remote", "--refs", original.expected_remote, ref, old_tag, tag,
                   cwd=original.source_repo, timeout=original.command_timeout_seconds)
    remote = {key: value for value, key in (line.split() for line in ref_rows.splitlines())}
    symbolic = original_receipt["plan"]["release"]["tag_object_sha"]
    need(remote.get(old_tag) == symbolic and ref == "refs/heads/main", "原送達標籤已改變")
    target = proof["target_sha"]
    if remote.get(ref) == target:
        need(remote.get(tag) == proof["tag_object"] and child is not None and "plan_digest" in child
             and original_receipt["status"] == "STOPPED_FOR_REVERSAL"
             and original_receipt.get("unopened_return") == proof, "無法證明退回已由本交易送達")
    else:
        need(remote.get(ref) == original.target_sha and tag not in remote, "來源已改變，禁止退回")
        if original_receipt["status"] != "STOPPED_FOR_REVERSAL":
            clear_unopened_waiters(original, original_receipt)
            result = promote(folder, state, "handoff-unopened", "request-promotion.json",
                             "--expected-plan-digest", state["digest"],
                             "--return-proof", str(workspace / "proof.json"))
            need(result["status"] == "STOPPED_FOR_REVERSAL", "原交易未交出服務")
        else:
            need(original_receipt.get("unopened_return") == proof, "原交接的退回版本不符")
            controller._pg_preservation().verify(original, original_receipt)
        source = original.source_repo
        present = git("for-each-ref", "--format=%(objectname)", tag, cwd=source)
        head = git("rev-parse", ref, cwd=source)
        if head != target:
            need(head == original.target_sha and not present, "原來源或退回標籤已改變")
            git("fetch", "--no-tags", "--no-write-fetch-head", str(workspace / "actor.noindex"), proof["tag_object"],
                cwd=source, env=os.environ | {"GIT_ALLOW_PROTOCOL": "file"}, timeout=original.command_timeout_seconds)
            need(git("rev-parse", proof["tag_object"] + "^{commit}", cwd=source) == target,
                 "退回版本未進到原來源")
            commands = (f"start\nverify {old_tag} {symbolic}\nupdate {ref} {target} {head}\n"
                        f"create {tag} {proof['tag_object']}\nprepare\ncommit\n")
            git("update-ref", "--stdin", cwd=source, input=commands, timeout=original.command_timeout_seconds)
        need(git("rev-parse", ref, tag, cwd=source).splitlines() == [target, proof["tag_object"]],
             "退回來源未能核對")
        if child is None:
            promote(workspace, child_state, "quiesce", "request-quiesce.json")
            child = activation.load_action_receipt(child_path)
        if child["status"] in {"QUIESCED", "PREPARING"}:
            planned = (promote(workspace, child_state, "plan", "request-promotion.json")
                       if child["status"] == "QUIESCED" else child)
            promote(workspace, child_state, "prepare", "request-promotion.json",
                    "--expected-plan-digest", planned["plan_digest"], "--unopened-return-prepare")
            child = activation.load_action_receipt(child_path)
        need(child["status"] == "PREPARED" and not child.get("attempts"),
             "退回送達狀態不明，保留原交易")

    digest = child["plan_digest"]
    action = "recover" if remote.get(ref) == target else "apply"
    if action == "recover" and not controller._pg_handoff_published(child):
        clear_unopened_waiters(replacement, child)
    result = promote(workspace, child_state, action, "request-promotion.json", "--expected-plan-digest", digest)
    save(folder, step="applied" if result["status"] == "HEALTHY" else "applying",
         status=result["status"], unopened_return_sha=target)
    print(f"退回 {proof['tag']}：{result['status']}", flush=True)


def command_apply(args: argparse.Namespace) -> None:
    with my_turn(args.release) as (folder, state):
        need(state["step"] == "prepared", f"目前步驟是 {state['step']}；換版只能執行一次")
        if state.get("with_unopened_return"):
            checked_unopened_return(folder, state)
        head = git("ls-remote", "origin", "refs/heads/main").split()[0]
        need(head == state["base"], "主線已變動，需重新準備")
        save(folder, step="applying")
        result = promote(folder, state, "apply", "request-promotion.json", "--expected-plan-digest", state["digest"])
        save(folder, step="applied", status=result.get("status"))


def command_recover(args: argparse.Namespace) -> None:
    """apply 在推送後中斷時，沿用原交易把同一版裝完；不重推、不換內容。"""
    with my_turn(args.release) as (folder, state):
        need(state["step"] == "applying", f"目前步驟是 {state['step']}，不需要收尾")
        if getattr(args, "return_unopened", False):
            recover_unopened(folder, state)
            return
        if not barrier_path(folder / "staged").exists():
            need(git("ls-remote", "origin", "refs/heads/main").split()[0] == state["sha"], "主線不是這一版，請先查清楚")
            # 空等閘門的服務會占住執行鎖，讓收尾拿不到獨佔；閘門未放行即代表沒有真正工作。
            for label in loaded():
                run("launchctl", "bootout", f"gui/{os.getuid()}/{label}")
        result = promote(folder, state, "recover", "request-promotion.json", "--expected-plan-digest", state["digest"])
        save(folder, step="applied", status=result.get("status"))


def command_verify(args: argparse.Namespace) -> None:
    state = state_of(release_dir(args.release))
    current, services = live(), loaded()
    need(current["data"]["actor_head"] == state.get("unopened_return_sha", state["sha"]),
         "現役版本不是這次上線的版本")
    need(set(services) == set(manifest.SERVICE_LABELS), f"服務不齊：{sorted(services)}")
    need(barrier_path(current["staged"]).is_file(), "服務只有載入、還在等啟動閘門，發文沒有恢復；請用 recover 收尾")
    git("fetch", "-q", "origin", "main")
    git("merge-base", "--is-ancestor", state.get("unopened_return_sha", state["sha"]), "origin/main")
    for path in ("/articles", *(f"/{locale}/articles" for locale in NATIVE_LOCALES), "/topics/mbti", "/sitemap-index.xml"):
        request = urllib.request.Request(SITE + path, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            need(response.status == 200, f"{path} 回應 {response.status}")
    print(f"{current['data']['identity']} 已在運作：七個服務在線、主線含本版、主要頁面正常")


def not_yet_pushed(folder: Path, state: dict[str, Any]) -> bool:
    """apply 在推送前就失敗：主線、標籤、現場設定都沒變，等於還沒換版，可以恢復舊服務。"""
    return (state["step"] == "applying" and git("ls-remote", "origin", "refs/heads/main", f"refs/tags/v0.3.{state['version']}").split()
            == [state["base"], "refs/heads/main"] and not barrier_path(folder / "staged").exists()
            and all((folder / "plists-before" / f"{label}.plist").read_bytes() == (AGENTS / f"{label}.plist").read_bytes()
                    for label in manifest.SERVICE_LABELS))


def command_restore(args: argparse.Namespace) -> None:
    with my_turn(args.release) as (folder, state):
        step = "prepared" if not_yet_pushed(folder, state) else state["step"]
        need(step not in ("rehearsing", "rehearsal_failed", "rehearsed"), "還沒停機，發文照常，不需要恢復")
        need(step in ("stopping", "stopped", "preparing", "prepared"),
             f"目前步驟是 {step}：換版已開始，請看資料夾內 apply 原件，改用換版工具自己的復原")
        domain = f"gui/{os.getuid()}"
        # 守門員先起，其餘服務才有容量保護。
        for label in (GUARD, *(label for label in manifest.SERVICE_LABELS if label != GUARD)):
            source, target = folder / "plists-before" / f"{label}.plist", AGENTS / f"{label}.plist"
            if source.read_bytes() != target.read_bytes():
                shutil.copyfile(source, target)
                target.chmod(0o600)
            run("launchctl", "enable", f"{domain}/{label}")
            if label not in loaded():
                run("launchctl", "bootstrap", domain, str(target))
        save(folder, step="restored")
        print("已恢復停機前的設定，服務重新啟動：", "、".join(sorted(loaded())))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, action in (("check", command_check), ("rehearse", command_rehearse), ("stop", command_stop), ("prepare", command_prepare),
                         ("apply", command_apply), ("recover", command_recover), ("verify", command_verify),
                         ("restore", command_restore)):
        sub = commands.add_parser(name)
        sub.set_defaults(action=action)
        if name in ("check", "rehearse"):
            sub.add_argument("--branch", required=True, help="已驗收、要上線的分支")
        else:
            sub.add_argument("--release", help="上線資料夾；預設為最近一次")
        if name == "rehearse":
            sub.add_argument("--summary", required=True, help="一句話說明這次改了什麼，會寫進版本紀錄")
            sub.add_argument("--with-unopened-return", action="store_true", help="送出前備妥未開閘退回")
        if name == "recover":
            sub.add_argument("--return-unopened", action="store_true", help="送達未開閘時改用已備妥的退回版本")
        if name == "stop":
            sub.add_argument("--timeout", type=int, default=1500)
        if name == "prepare":
            admission = sub.add_mutually_exclusive_group()
            admission.add_argument("--attended-capacity-window", help="已核資格且由操作員持有的限時窗口權杖")
            admission.add_argument("--capacity-stop-handoff", action="store_true", help="沿已審事故正式交接，由原生交易停線")
    args = parser.parse_args(argv)
    try:
        args.action(args)
    except Stop as reason:
        print(f"停止：{reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
