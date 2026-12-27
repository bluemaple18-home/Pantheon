"""程式改版的固定上線流程；不負責發文章，文章照常由 Publisher 發布。

check   唯讀：列出會上什麼、版號、有沒有擋路的東西
stop    等七個服務各自做完手上的工作再停（先備份設定）
prepare 定版、建新的執行目錄、換版前檢查；不碰正式網站
apply   推上主線並換版；一次上線只能執行一次
recover apply 推上主線後中斷時，沿用原交易把同一版裝完
verify  唯讀：服務、啟動閘門、版本、公開網址讀回
restore 換版沒成功時，回到停機前的設定並重新啟動

前一版、版號、目錄、交易編號全部由現場讀出，不需要每次改腳本。
換版本身沿用 scripts.pantheon_content_runtime_promotion，不另做一套。
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any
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
LANES = ("agy-gemini-new", "agy-gemini-rewrite", "agy-gemini-i18n-new", "agy-gemini-i18n-rewrite")


class Stop(Exception):
    """條件不符就停，不硬做。"""


def run(*args: str, cwd: Path = ROOT, check: bool = True, **kwargs: Any) -> str:
    result = subprocess.run(args, cwd=cwd, text=True, capture_output=True, **kwargs)
    if check and result.returncode:
        raise Stop(f"指令失敗：{' '.join(args[:4])}…\n{(result.stderr or result.stdout)[-600:]}")
    return result.stdout.strip()


def git(*args: str, cwd: Path = ROOT, check: bool = True) -> str:
    return run("git", *args, cwd=cwd, check=check)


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
    need(found, "還沒有進行中的上線，請先執行 stop")
    return found[-1].parent


def state_of(folder: Path) -> dict[str, Any]:
    return json.loads((folder / "state.json").read_text())


def save(folder: Path, **changes: Any) -> dict[str, Any]:
    path = folder / "state.json"
    state = (json.loads(path.read_text()) if path.exists() else {}) | changes
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    return state


def command_check(args: argparse.Namespace) -> None:
    facts, current = survey(args.branch), live()
    print(f"現役：{current['data']['identity']}；要上線：v0.3.{facts['version']}")
    print("\n".join(f"  - {subject}" for subject in facts["commits"]))
    # 服務執行中時，它們自己的子程序也會列出；停妥後還在的才真的擋路，prepare 會再查一次。
    watching = blockers(current)
    print("目前碰到執行目錄的程序：" + ("；".join(watching) if watching else "無"))
    print("服務：" + "、".join(f"{label.removeprefix('com.pantheon.')}{'（執行中）' if pid != '-' else ''}" for label, pid in loaded().items()))


def command_stop(args: argparse.Namespace) -> None:
    survey(args.branch)
    current = live()
    slug = re.sub(r"[^a-z0-9]+", "-", args.branch.lower()).strip("-")
    folder = ROOT / ".work/releases" / f"{datetime.now():%Y%m%d-%H%M%S}-{slug}"
    backup = folder / "plists-before"
    backup.mkdir(parents=True)
    folder.chmod(0o700)
    for label in manifest.SERVICE_LABELS:
        shutil.copy2(AGENTS / f"{label}.plist", backup)
    save(folder, branch=args.branch, summary=args.summary, step="stopping")
    domain, deadline = f"gui/{os.getuid()}", time.monotonic() + args.timeout
    # 守門員最後停：前面還在收尾時仍要有人看容量。
    for group in ([label for label in manifest.SERVICE_LABELS if label != GUARD], [GUARD]):
        waiting = list(group)
        while waiting:
            now = loaded()
            for label in list(waiting):
                if now.get(label, "-") != "-":
                    continue
                if label in now:
                    run("launchctl", "disable", f"{domain}/{label}")
                    run("launchctl", "bootout", f"{domain}/{label}")
                    print(f"{datetime.now():%H:%M:%S} 已停 {label}", flush=True)
                waiting.remove(label)
            need(time.monotonic() < deadline, f"逾時，仍在執行：{waiting}；可用 restore 恢復")
            time.sleep(0.5 if waiting else 0)
    save(folder, step="stopped")
    print(f"全部停妥：{folder}")


def bump(number: int, facts: dict[str, Any], summary: str, evidence: Path) -> None:
    old = number - 1
    for name, text in (("package.json", '"version": "0.3.{}"'), ("pyproject.toml", 'version = "0.3.{}"')):
        content = (ROOT / name).read_text(encoding="utf-8")
        need(content.count(text.format(old)) == 1, f"{name} 版號格式不符")
        (ROOT / name).write_text(content.replace(text.format(old), text.format(number)), encoding="utf-8")
    log = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    marker, total = f"## [0.3.{old}]", re.search(r"公開文章總數：(\d+)", log)
    need(log.count(marker) == 1 and total, "CHANGELOG 格式不符")
    entry = (f"## [0.3.{number}] - {datetime.now():%Y-%m-%d}\n\n- Release tag：`v0.3.{number}`\n- 公開文章總數：{total[1]}\n"
             f"- 發布範圍：{summary}。不含新文章，寫法規範與審稿標準不變。\n"
             f"- 內容：{'；'.join(facts['commits'])}\n"
             f"- 驗證：專項測試、回歸與未修改主線對照、release record gate。\n- 證據：`{evidence}`\n\n")
    (ROOT / "CHANGELOG.md").write_text(log.replace(marker, entry + marker), encoding="utf-8")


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


def write_staged(folder: Path, current: dict[str, Any], actor: Path, sha: str, number: int) -> Path:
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
        uv_executable=Path(old["uv_executable"]))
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
    folder = release_dir(args.release)
    state = state_of(folder)
    need(state["step"] == "stopped", f"目前步驟是 {state['step']}，不能準備")
    need(not loaded(), "服務沒有停妥")
    current, facts = live(), survey(state["branch"])
    found = blockers(current)
    need(not found, "還有程序在碰執行目錄，先關掉再試：\n" + "\n".join(found))
    source, remote = Path(current["promotion"]["source_repo"]), current["promotion"]["expected_remote"]
    actor = Path(current["data"]["actor_root"]).parent / f"pantheon-release-v{facts['version']}-actor"
    transaction = Path(current["promotion"]["transaction_root"]).parent / f"release-v{facts['version']}-{datetime.now():%H%M%S}"
    need(not actor.exists() and not transaction.exists(), "新版目錄或交易編號已存在")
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
    git("clone", "-q", "--no-checkout", str(source), str(actor), cwd=Path.home())
    git("remote", "set-url", "origin", remote, cwd=actor)
    git("checkout", "-q", "--detach", sha, cwd=actor)

    target = write_staged(folder, current, actor, sha, facts["version"])
    promotion = current["promotion"] | {
        "old_manifest_path": str(current["manifest"]), "new_manifest_path": str(target), "transaction_root": str(transaction),
        "release_tag": f"v0.3.{facts['version']}", "before_sha": facts["base"], "target_sha": sha,
        "staged_plists": [str(folder / "staged" / Path(path).name) for path in current["promotion"]["staged_plists"]]}
    quiesce = current["quiesce"] | {"old_manifest_path": str(current["manifest"]), "transaction_root": str(transaction),
                                    "admission_mode": "operator_stopped"}
    (folder / "request-promotion.json").write_text(json.dumps(promotion, ensure_ascii=False, indent=2))
    (folder / "request-quiesce.json").write_text(json.dumps(quiesce, ensure_ascii=False, indent=2))
    state = save(folder, version=facts["version"], sha=sha, base=facts["base"], actor=str(actor),
                 python=current["data"]["python_executable"])
    promote(folder, state, "quiesce", "request-quiesce.json")
    digest = promote(folder, state, "plan", "request-promotion.json")["plan_digest"]
    promote(folder, state, "prepare", "request-promotion.json", "--expected-plan-digest", digest)
    save(folder, step="prepared", digest=digest)
    print(f"準備完成 v0.3.{facts['version']}；尚未上線")


def command_apply(args: argparse.Namespace) -> None:
    folder = release_dir(args.release)
    state = state_of(folder)
    need(state["step"] == "prepared", f"目前步驟是 {state['step']}；換版只能執行一次")
    head = git("ls-remote", "origin", "refs/heads/main").split()[0]
    need(head == state["base"], "主線已變動，需重新準備")
    save(folder, step="applying")
    result = promote(folder, state, "apply", "request-promotion.json", "--expected-plan-digest", state["digest"])
    save(folder, step="applied", status=result.get("status"))


def command_recover(args: argparse.Namespace) -> None:
    """apply 在推送後中斷時，沿用原交易把同一版裝完；不重推、不換內容。"""
    folder = release_dir(args.release)
    state = state_of(folder)
    need(state["step"] == "applying", f"目前步驟是 {state['step']}，不需要收尾")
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
    need(current["data"]["actor_head"] == state["sha"], "現役版本不是這次上線的版本")
    need(set(services) == set(manifest.SERVICE_LABELS), f"服務不齊：{sorted(services)}")
    need(barrier_path(current["staged"]).is_file(), "服務只有載入、還在等啟動閘門，發文沒有恢復；請用 recover 收尾")
    git("fetch", "-q", "origin", "main")
    git("merge-base", "--is-ancestor", state["sha"], "origin/main")
    for path in ("/articles", *(f"/{locale}/articles" for locale in NATIVE_LOCALES), "/topics/mbti", "/sitemap-index.xml"):
        request = urllib.request.Request(SITE + path, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            need(response.status == 200, f"{path} 回應 {response.status}")
    print(f"v0.3.{state['version']} 已在運作：七個服務在線、主線含本版、主要頁面正常")


def command_restore(args: argparse.Namespace) -> None:
    folder = release_dir(args.release)
    step = state_of(folder)["step"]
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
    for name, action in (("check", command_check), ("stop", command_stop), ("prepare", command_prepare),
                         ("apply", command_apply), ("recover", command_recover), ("verify", command_verify),
                         ("restore", command_restore)):
        sub = commands.add_parser(name)
        sub.set_defaults(action=action)
        if name in ("check", "stop"):
            sub.add_argument("--branch", required=True, help="已驗收、要上線的分支")
        else:
            sub.add_argument("--release", help="上線資料夾；預設為最近一次")
        if name == "stop":
            sub.add_argument("--summary", required=True, help="一句話說明這次改了什麼，會寫進版本紀錄")
            sub.add_argument("--timeout", type=int, default=1500)
    args = parser.parse_args(argv)
    try:
        args.action(args)
    except Stop as reason:
        print(f"停止：{reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
