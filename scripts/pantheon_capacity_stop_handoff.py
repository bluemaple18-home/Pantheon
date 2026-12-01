"""讓原生換版交易承接一筆仍在保護發文的容量停線收據。"""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import tempfile
import time

from scripts import pantheon_content_capacity_guard as guard
from scripts import pantheon_content_runtime_manifest as runtime
from scripts import pantheon_runtime_activation as activation


INCIDENT = "capacity-9cda989bd741e1446ef5"
ORIGINAL = "5a0a6a78711916a5f782a7519dde9965cc01d3b300a8b6f8533b34da7aec552b"
JOURNAL = "1b04af8d139be9dff90b543e76cce5e71ebaefa3afef9ca1d6091266f3f0bdcd"
READER = "35439ee7ccd7a6e535c30f18e2bb2acb8d473f203e1e16224569c980400d7250"
GUARD_CODE = "ecece0020038e8cd2f6de57e681467fa2cb061bb86ad2e696195401d0daddc25"
STOP_JOURNAL = "1a9183ae872a646cff13114a5d0e2a3e0691a3282197caf1e89c9978517e2ee6"
BOOT = 1796025651
PUBLISHER = runtime.SERVICE_LABELS[0]
GUARD = runtime.SERVICE_LABELS[-1]
OLD_COALITIONS = dict(zip(runtime.SERVICE_LABELS, (
    (35317, 35318), (35319, 35320), (35325, 35326), (35327, 35328), (35321, 35322), (35323, 35324), (34253, 34254),
), strict=True))
OLD_GUARD_PLIST = "9a524e1466f9fff798e045b4809453afd107b8392e8c5c2a8a94774ae777ab04"


class Preserve(RuntimeError):
    """證據不完整時，保留原事故及原生換版收據。"""


def require(condition, reason):
    if not condition:
        raise Preserve(reason)


def digest(payload):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def original_digest(incident):
    volatile = {"updated_epoch", "operator_alert", "status", "attended_recovery", "recovery_result"}
    return digest({key: value for key, value in incident.items() if key not in volatile})


def require_absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise Preserve(f"未結控制須先釐清：{path.name}")


def _capacity(roots):
    sample = guard._host_capacity_sample(roots["queue_root"])
    floor = max(guard.HOST_RESERVE_MIN_BYTES, (sample["disk_total_bytes"] + 9) // 10)
    require(sample["capacity_available"] is True
            and sample["admission_available_bytes"] > floor
            and sample["admission_available_bytes"] - guard.RECOVERY_PROJECTED_RESTART_BYTES >= floor,
            "可用容量未知或容量不足")
    return floor


def _read_state(queue):
    path = queue / "capacity-guard-state.json"
    identity = activation.capture_file_identity(path)
    state = activation.load_action_receipt(path)
    require(activation.file_identity_matches(identity), "Guard 收據在讀取時改變")
    incident = state["recovery_incident"]
    require(isinstance(incident, dict) and incident.get("incident_id") == INCIDENT
            and original_digest(incident) == ORIGINAL, "原事故身分或證據漂移")
    require(incident["automatic_recovery_authorized"] is False
            and incident["pre_stop_services"][PUBLISHER]["topology"] == "LOADED"
            and incident["stopped_services"] == incident["stop_targets"]
            and set(incident["stopped_services"]) == set(runtime.SERVICE_LABELS) - {GUARD}
            and incident["attempts_started"] == 1
            and incident["authorization_blocker"] == "partial_recovery_rollback_unknown"
            and incident["rollback_action_receipt"] is None
            and incident["rollback"] == {"reason": "runtime_shutdown_lease_unavailable",
                                        "services": {}, "status": "ROLLBACK_UNKNOWN"}
            and BOOT < incident["started_epoch"], "原停線範圍或未執行回退證據不符")
    rollback = guard._recovery_action_receipt_path(path, incident, "rollback")
    for candidate in (rollback, rollback.with_name(f".{rollback.name}.processes.json"),
                      rollback.with_name(f".{rollback.name}.verification-processes.json")):
        require_absent(candidate)
    for sealed in (incident["stop_action_receipt"], incident["resume_action_receipt"],
                   incident["manifest_file"], incident["barrier"]):
        require(guard._same_file_identity(sealed), "原動作收據、manifest 或 barrier 已漂移")
    authority = {"schema_version": 1, **{key: incident[key] for key in (
        "generation", "manifest_digest", "runtime_identity_digest", "manifest_file", "barrier", "plists")}}
    for action, status, journal_sha, suffix in (
        ("stop", "STOPPED", STOP_JOURNAL, "processes"),
        ("resume", "STARTED", JOURNAL, "verification-processes"),
    ):
        action_path = guard._recovery_action_receipt_path(path, incident, action)
        require(incident[f"{action}_action_receipt"]["path"] == str(action_path), "原動作路徑不符")
        document = activation.load_action_receipt(action_path)
        require(document["schema_version"] == 1 and document["action"] == f"capacity-{action}"
                and document["status"] == status and document["receipt_path"] == str(action_path)
                and document["incident_id"] == INCIDENT and document["authority"] == authority
                and all(document[key] == incident[key] for key in (
                    "generation", "manifest_digest", "runtime_identity_digest", "owned_roots"))
                and document["domain"] == f"gui/{os.getuid()}"
                and document["labels"] == incident["stop_targets"], "原動作權威不符")
        journal = action_path.with_name(f".{action_path.name}.{suffix}.json")
        require(document["process_journal_path"] == str(journal)
                and journal.resolve(strict=True) == journal
                and activation.capture_file_identity(journal)["sha256"] == journal_sha,
                "原程序證據已漂移")
        activation._load_boundary_record(journal)
        if action == "stop":
            require(document["stopped_labels"] == incident["stopped_services"]
                    and document["process_drain"] == incident["canonical_process_drain"]
                    and str(journal) == incident["canonical_process_drain"]["after_bootout"]["journal"],
                    "原 stop 動作未閉合")
        else:
            require(document["attempted_labels"] == incident["attempted_labels"]
                    and document["started_labels"] == incident["started_labels"]
                    and document["services"] == incident["activation_verification"], "原 resume 證據不符")
    require(activation.file_identity_matches(identity), "原事故在證據查核時改變")
    return path, identity, state, incident


def _manifest_roots(manifest, incident):
    roots = {field: Path(manifest[field]) for field in runtime.PATH_FIELDS}
    require(all(roots[k] == Path(incident["owned_roots"][k])
                for k in ("queue_root", "publisher_state_root", "log_root")), "共用 runtime 根目錄不同")
    return roots


def _handoff_matches(proof, manifest, binding=None):
    handoff = proof.get("handoff")
    require(isinstance(handoff, dict) and handoff.get("incident_id") == INCIDENT
            and handoff.get("manifest_digest") == manifest["manifest_digest"]
            and handoff.get("generation") == manifest["generation"]
            and handoff.get("reader_sha256") == READER
            and bool(runtime.SHA256_PATTERN.fullmatch(str(handoff.get("plan_digest", ""))))
            and (binding is None or handoff == binding), "已結案收據不屬本次換版")

    _, _, _, incident = _read_state(Path(manifest["queue_root"]))
    roots = _manifest_roots(manifest, incident)
    require(guard._file_sha256(roots["actor_root"] / "scripts/pantheon_content_runtime_manifest.py") == READER
            and guard._file_sha256(roots["actor_root"] / "scripts/pantheon_content_capacity_guard.py") == GUARD_CODE,
            "結案目標程式漂移")
    plan = handoff["plan"]
    require(plan["helpers"].get(__name__) == guard._file_sha256(Path(__file__))
            == guard._file_sha256(roots["actor_root"] / "scripts/pantheon_capacity_stop_handoff.py"),
            "結案 helper 與原生計畫封印不符")
    require(digest(plan) == handoff["plan_digest"]
            and plan["guard_stop_authority"] == {
                "incident_id": INCIDENT, "original_digest": ORIGINAL,
                "queue_state": str(Path(manifest["queue_root"]) / "capacity-guard-state.json")}
            and plan["request"]["capacity_stop_handoff"] is True
            and plan["manifest_digest"] == manifest["manifest_digest"]
            and manifest["manifest_digest"] == runtime._manifest_digest(
                {k: v for k, v in manifest.items() if k != "manifest_digest"})
            and plan["actor_root"] == manifest["actor_root"]
            and plan["target_labels"] == list(runtime.SERVICE_LABELS)
            and guard._same_file_identity(plan["manifest"])
            and guard._same_file_identity(handoff["barrier"])
            and handoff["barrier"]["path"] == plan["barrier"],
            "結案計畫或 barrier 漂移")
    barrier = runtime.validate_barrier(Path(plan["barrier"]), manifest)
    acks = [runtime._load_readiness_ack(Path(plan["ready_root"]) / f"{label}.json", manifest, label)
            for label in runtime.SERVICE_LABELS]
    require(json.loads(Path(plan["barrier"]).read_bytes())["ack_digests"]
            == [ack["ack_digest"] for ack in acks], "結案七份 ACK 不符")
    require_absent(Path(manifest["publisher_state_root"]) / "push-outcome-unresolved.json")
    require(proof["original_journal_sha256"] == JOURNAL and proof["boot_epoch"] == BOOT
            and proof["mode"] == "NATIVE_PROMOTION_FAILED_RESUME"
            and proof["original_digest"] == ORIGINAL, "結案事故來源不符")
    resume = activation.load_action_receipt(Path(incident["resume_action_receipt"]["path"]))
    lineage = activation._load_boundary_record(Path(resume["process_journal_path"]))
    for key in ("process_boundary", "previous_process_boundary"):
        boundary = proof[key]
        observed = boundary["observation"]
        require(boundary["status"] == observed["status"] == "OBSERVED"
                and boundary["active"] == observed["active"] == []
                and boundary["resample_required"] is observed["resample_required"] is False
                and incident["started_epoch"] <= observed["sampled_at"] <= incident["updated_epoch"]
                and set(lineage["groups"]) <= set(observed["groups"])
                and set(lineage["seen_labels"]) <= set(observed["seen_labels"])
                and all(observed["processes"].get(pid, {}).get("birth") == row["birth"]
                        for pid, row in lineage["processes"].items()),
                "結案缺少當前程序觀測或歷史血緣")


def inspect(manifest, *, allow_closed=False, require_capacity=True):
    """在原生換版的指定入口核對精確事故。一般入口繼續使用原安全閘門。"""
    require(guard._file_sha256(Path(guard.__file__)) == GUARD_CODE, "隔離 operator Guard 漂移")
    path, identity, snapshot, incident = _read_state(Path(manifest["queue_root"]))
    roots = _manifest_roots(manifest, incident)
    require_absent(roots["publisher_state_root"] / "push-outcome-unresolved.json")
    if roots["actor_root"] == Path(incident["owned_roots"]["actor_root"]):
        require(manifest["manifest_digest"] == incident["manifest_digest"]
                and manifest["generation"] == incident["generation"], "舊世代身分不符")
    else:
        reader = roots["actor_root"] / "scripts/pantheon_content_runtime_manifest.py"
        require(guard._file_sha256(reader) == READER, "目標工作入口未裝入審定修補")
        target_guard = reader.with_name("pantheon_content_capacity_guard.py")
        require(guard._file_sha256(target_guard) == GUARD_CODE, "目標 Guard 與停線版本不符")
    closed = snapshot["status"] == "PASS" and incident["status"] == "RECOVERED"
    if closed:
        require(allow_closed and incident.get("recovery_result") == "ATTENDED_FAILED_RESUME_HANDOFF",
                "只接受本次換版結案")
        _handoff_matches(incident.get("attended_recovery", {}), manifest)
    else:
        require(snapshot["status"] == incident["status"] == "OPERATOR_REQUIRED"
                and "attended_recovery" not in incident and "recovery_result" not in incident,
                "原停線保護已改變")
        if require_capacity:
            floor = _capacity(roots)
            require(snapshot["stop_floor_bytes"] == floor and not snapshot["reasons"]
                    and not snapshot["telemetry_gaps"] and snapshot["bytes"] <= guard.MAX_BYTES
                    and snapshot["file_count"] <= guard.MAX_FILE_COUNT, "Guard 容量或監測未過線")
    require(activation.file_identity_matches(identity), "Guard 收據在查核時改變")
    return {"authority": {"incident_id": INCIDENT, "original_digest": ORIGINAL,
                          "queue_state": str(path)}, "closed": closed}


def _latest_actions(receipt, action):
    result = {}
    for event in receipt["events"]:
        if event["action"] == action:
            result[event["label"]] = event
    require(set(result) == set(runtime.SERVICE_LABELS)
            and all(event["outcome"] == "READBACK" for event in result.values()), f"七份 {action} 讀回不完整")
    return result


def _binding(request, receipt, manifest):
    plan = receipt["plan"]
    require(plan["guard_stop_authority"] == {
        "incident_id": INCIDENT, "original_digest": ORIGINAL,
        "queue_state": str(Path(manifest["queue_root"]) / "capacity-guard-state.json")},
        "交易未綁定原事故")
    require(receipt["plan_digest"] == digest(plan)
            and plan["request"]["capacity_stop_handoff"] is True
            and plan["manifest_digest"] == manifest["manifest_digest"]
            and manifest["manifest_digest"] == runtime._manifest_digest(
                {k: v for k, v in manifest.items() if k != "manifest_digest"})
            and plan["actor_root"] == manifest["actor_root"]
            and manifest.get("actor_head") == request.target_sha
            and plan["target_labels"] == list(runtime.SERVICE_LABELS)
            and guard._same_file_identity(plan["manifest"]), "封存換版計畫與目標不符")
    require(receipt.get("permit_revoked") is True and receipt["ex_releases"][-1]["fd_closed"] is True,
            "換版 EX 與 permit 尚未收尾")
    barrier = Path(plan["barrier"])
    target_barrier = runtime.validate_barrier(barrier, manifest)
    event = next((event for event in reversed(receipt["events"]) if event["action"] == "activate-barrier"), {})
    require(event.get("outcome") == "READBACK"
            and all(event.get("result", {}).get(key) == value for key, value in target_barrier.items()),
            "缺少本交易 barrier 讀回")
    ready = Path(plan["ready_root"])
    require(set(event["ack_files"]) == set(runtime.SERVICE_LABELS), "七份 ACK 不齊")
    acknowledgements = []
    for label in runtime.SERVICE_LABELS:
        ack = runtime._load_readiness_ack(ready / f"{label}.json", manifest, label)
        # 正常 wrapper 可能在同世代重寫同內容 ACK，歷史 readback 仍綁定原內容。
        require(event["ack_files"][label]["sha256"] == guard._file_sha256(ready / f"{label}.json"),
                f"ACK 身分漂移：{label}")
        acknowledgements.append(ack)
    require(acknowledgements == event["acknowledgements"] == event["result"]["acknowledgements"]
            and json.loads(barrier.read_bytes())["ack_digests"] == [ack["ack_digest"] for ack in acknowledgements],
            "barrier 與七份 ACK 不符")
    pushes = [row for row in receipt["events"] if row.get("action") == "source-push"]
    require(len(pushes) == 1 and pushes[0].get("outcome") == "READBACK"
            and pushes[0].get("target_sha") == request.target_sha
            and pushes[0].get("release") == plan["release"], "同收據的原子推送尚未閉合")
    require(pushes[0].get("remote", {}).get("status") == "TARGET",
            "同收據的原子推送尚未確認 TARGET")
    from scripts import pantheon_content_runtime_promotion as promotion

    require(plan["helpers"] == promotion._pg_helper_identities(request)
            and plan["helpers"][__name__] == guard._file_sha256(
                Path(manifest["actor_root"]) / "scripts/pantheon_capacity_stop_handoff.py"),
            "目標 helper 與原生計畫封印不符")
    promotion._pg_capacity_stop_source_proof(request, receipt, pushes[0]["remote"])
    installed = _latest_actions(receipt, "install-plist")
    bootstrapped = _latest_actions(receipt, "bootstrap")
    for label in runtime.SERVICE_LABELS:
        destination = request.launch_agents_dir / f"{label}.plist"
        require(installed[label]["identity"]["path"] == str(destination)
                and installed[label]["identity"]["sha256"] == plan["staged_plists"][label]["sha256"]
                and guard._same_file_identity(installed[label]["identity"])
                and bootstrapped[label]["returncode"] == 0
                and bootstrapped[label]["after"]["topology"] == "LOADED"
                and set(bootstrapped[label]["capacity_target_binding"]) == {"resource", "jetsam"},
                f"安裝或載入證據錯誤：{label}")
    return {"plan": plan, "incident_id": INCIDENT, "generation": manifest["generation"], "manifest_digest": manifest["manifest_digest"],
            "reader_sha256": READER, "plan_digest": receipt["plan_digest"], "barrier": activation.capture_file_identity(barrier)}


def _one_block(text, name):
    blocks = re.findall(r"^\t" + re.escape(name) + r" = \{\n((?:\t\t[^\n]*\n)*)\t\}$", text, re.M)
    require(len(blocks) == 1, f"載入的 {name} 不完整")
    return blocks[0].splitlines()


def _services(request, commands, labels=runtime.SERVICE_LABELS):
    require(not activation.read_disabled_service_labels(labels, runner=commands), "有目標服務 disabled")
    all_services = {}
    for label in labels:
        plist_path = request.launch_agents_dir / f"{label}.plist"
        plist = plistlib.loads(plist_path.read_bytes())
        target = f"gui/{os.getuid()}/{label}"
        reply = commands(["launchctl", "print", target])
        live = activation.parse_launchctl_service_identity(reply.stdout, expected_target=target)
        require(reply.returncode == 0 and not reply.stderr and live
                and live["paths"] == [str(plist_path)] and len(live["states"]) == 1
                and len(live["runs"]) == 1 and len(live["pids"]) <= 1, f"服務歸屬不明：{label}")
        args = plist["ProgramArguments"]
        require([line[2:] for line in _one_block(reply.stdout, "arguments")] == args
                and f"\tprogram = {args[0]}" in reply.stdout.splitlines()
                and f"\tworking directory = {plist['WorkingDirectory']}" in reply.stdout.splitlines(),
                f"服務執行身分漂移：{label}")
        expected = {f"\t\t{key} => {value}" for key, value in plist["EnvironmentVariables"].items()
                    if key.startswith(("PANTHEON_RUNTIME_", "PANTHEON_FORMAL_RUNTIME"))}
        actual = {line for line in _one_block(reply.stdout, "environment")
                  if line.startswith(("\t\tPANTHEON_RUNTIME_", "\t\tPANTHEON_FORMAL_RUNTIME =>"))}
        require(actual == expected, f"服務環境世代不符：{label}")
        ids = {}
        for kind in ("resource", "jetsam"):
            block = _one_block(reply.stdout, f"{kind} coalition")
            entries = [line.removeprefix("\t\tID = ") for line in block if line.startswith("\t\tID = ")]
            require(len(entries) == 1 and entries[0].isdecimal() and int(entries[0]) > 0
                    and f"\t\tname = {label}" in block, f"服務 coalition 不明：{label}")
            ids[kind] = int(entries[0])
        exits = re.findall(r"^\tlast exit code = ([^\n]+)$", reply.stdout, re.M)
        allowed = ("1", "(never exited)") if label == GUARD else ("75: EX_TEMPFAIL", "75", "(never exited)")
        if live["pids"]:
            require(live["states"] == ["running"], f"服務程序狀態不明：{label}")
        else:
            require(live["states"] == ["not running"] and len(exits) <= 1
                    and all(code in allowed for code in exits), f"服務終態不明：{label}")
        all_services[label] = {**live, "coalitions": ids, "last_exit": exits}
    return all_services


def bootstrap_binding(request, label, commands):
    """由 native bootstrap 核對並封存實際載入的 job identity。"""
    return _services(request, commands, (label,))[label]["coalitions"]


def _boot(commands):
    response = commands(["/usr/sbin/sysctl", "-n", "kern.boottime"])
    found = re.search(r"sec = (\d+),", response.stdout)
    require(response.returncode == 0 and not response.stderr and found and int(found[1]) == BOOT,
            "本次重開機身分不符")


def verify_old(request, manifest, commands):
    """只在首次改動服務前核對同事故的七服務與原 resume 血緣。"""
    _, _, _, incident = _read_state(Path(manifest["queue_root"]))
    require(str(request.old_manifest_path) == incident["manifest_file"]["path"]
            and all(guard._same_file_identity(row) for row in incident["plists"].values()),
            "原七服務封存身分已改變")
    guard_plist = request.launch_agents_dir / f"{GUARD}.plist"
    require(guard._file_sha256(guard_plist) == OLD_GUARD_PLIST, "原 Guard plist 已漂移")
    _boot(commands)
    services = _services(request, commands)
    for label, (resource, jetsam) in OLD_COALITIONS.items():
        require(not services[label]["pids"] and services[label]["coalitions"] ==
                {"resource": resource, "jetsam": jetsam}, f"重開機載入證據不符：{label}")
    with tempfile.TemporaryDirectory(prefix="capacity-old-observe-", dir=request.transaction_root) as folder:
        _processes(manifest, Path(folder), commands)
    require(_services(request, commands) == services
            and _read_state(Path(manifest["queue_root"]))[3] == incident,
            "原服務或事故在停線前的程序觀測期間改變")


def _require_bootstrapped(receipt, services):
    owned = _latest_actions(receipt, "bootstrap")
    require(all(row["coalitions"] == owned[label]["capacity_target_binding"] for label, row in services.items()),
            "目標載入後有其他控制者重載")


def _processes(manifest, scratch, commands):
    journal = scratch / "target-processes.json"
    _, _, _, incident = _read_state(Path(manifest["queue_root"]))
    stop = activation.load_action_receipt(Path(incident["stop_action_receipt"]["path"]))
    activation._inherit_resume_process_lineage(incident["resume_action_receipt"], stop, journal, None)
    sampled_pids = set()
    zombies = set()

    def runner(argv):
        reply = commands(argv)
        if argv[0] == "/bin/ps":
            require(reply.returncode == 0 and not reply.stderr, "程序表不完整")
            sampled_pids.clear()
            zombies.clear()
            for line in reply.stdout.splitlines():
                columns = line.split(None, 4)
                require(len(columns) == 5 and columns[0].isdigit(), "程序表語法不明")
                (zombies if columns[3].startswith("Z") else sampled_pids).add(int(columns[0]))
        elif argv[0] == "/usr/sbin/lsof":
            require(reply.returncode == 0 and not reply.stderr, "cwd 觀測不完整")
            pairs = re.findall(r"^p(\d+)\nfcwd\nn(/[^\n]*)$", reply.stdout, re.M)
            cwds = {int(pid): path for pid, path in pairs}
            require(len(pairs) == len(cwds) and cwds.get(os.getpid()) == os.getcwd()
                    and os.getpid() in sampled_pids, "程序與 cwd 未成對")
            uids = commands(["/bin/ps", "-axo", "uid=,pid=,state="])
            require(uids.returncode == 0 and not uids.stderr, "程序 UID 不明")
            non_business = set()
            for line in uids.stdout.splitlines():
                owner, pid, state = line.split()
                if int(owner) != os.getuid() or state.startswith("Z"):
                    non_business.add(int(pid))
            for pid in (sampled_pids - cwds.keys() - non_business) | (cwds.keys() - sampled_pids - zombies):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    continue
                raise Preserve(f"存活程序的觀測未閉合：{pid}")
        return reply

    started = time.time()
    outer_deadline = commands.deadline
    commands.deadline = min(outer_deadline, time.monotonic() + 10)
    try:
        proof = activation.run_process_boundary(journal_path=journal, timeout_seconds=10, mode="observe",
            domain=f"gui/{os.getuid()}", owned_roots={key: manifest[key] for key in runtime.PATH_FIELDS},
            arguments=runtime.SERVICE_LABELS, runner=runner)
    finally:
        commands.deadline = outer_deadline
    observed = activation._load_boundary_record(journal)
    require(proof["status"] == "OBSERVED" and proof["active"] == observed["active"] == []
            and proof["resample_required"] is observed["resample_required"] is False
            and observed["sampled_at"] >= started, "有業務程序或未閉合血緣")
    return {key: value for key, value in proof.items() if key != "journal"} | {
        "observation": {**observed, "status": "OBSERVED"},
    }


def finalize(request, receipt, manifest, commands):
    """同一原生換版交易在新世代就緒後結清舊事故。"""
    commands.deadline = time.monotonic() + 60
    roots = {name: Path(manifest[name]) for name in runtime.PATH_FIELDS}
    before = inspect(manifest, allow_closed=True)
    require(before["authority"] == receipt["plan"]["guard_stop_authority"], "停線 authority 漂移")
    binding = _binding(request, receipt, manifest)
    path = roots["queue_root"] / "capacity-guard-state.json"
    state = roots["publisher_state_root"]
    if before["closed"]:
        with guard._state_writer_lock(path):
            _, _, snapshot, incident = _read_state(roots["queue_root"])
            require(snapshot["status"] == "PASS" and incident["status"] == "RECOVERED", "已結案收據狀態改變")
            _handoff_matches(incident["attended_recovery"], manifest, binding)
            _sync_closed(path, snapshot, incident)
        return True
    launch = _services(request, commands)
    _require_bootstrapped(receipt, launch)
    if any(service["pids"] for service in launch.values()):
        return False
    with guard._state_writer_lock(path), runtime.runtime_shutdown_lease(state, timeout_seconds=5):
        from scripts import pantheon_content_runtime_promotion as promotion

        inspection = inspect(manifest)
        require(inspection == before and _binding(request, receipt, manifest) == binding,
                "目標或原停線權威在 EX 內改變")
        lock = (state / "runtime-work.lock").lstat()
        seal = receipt["plan"]["shutdown_lease"]
        require((lock.st_dev, lock.st_ino) == (seal["device"], seal["inode"]), "runtime EX 鎖身分漂移")
        require_absent(runtime.shutdown_readiness_permit_path(state))
        require_absent(state / "push-outcome-unresolved.json")
        _, identity, snapshot, incident = _read_state(roots["queue_root"])
        first = _services(request, commands)
        _require_bootstrapped(receipt, first)
        if any(service["pids"] for service in first.values()):
            return False
        sample = guard._snapshot(roots["queue_root"], state, roots["log_root"],
                                 expected_idle_labels=frozenset(runtime.SERVICE_LABELS[:-1]))
        require(sample["capacity_available"] and sample["rss_available"] and sample["swap_available"]
                and sample["bytes"] <= guard.MAX_BYTES and sample["file_count"] <= guard.MAX_FILE_COUNT
                and sample["admission_available_bytes"] - guard.RECOVERY_PROJECTED_RESTART_BYTES >= snapshot["stop_floor_bytes"],
                "即時容量或監測不可用")
        with tempfile.TemporaryDirectory(prefix="capacity-observe-", dir=request.transaction_root) as folder:
            scratch = Path(folder)
            old_observation = scratch / "old"
            old_observation.mkdir(mode=0o700)
            old_census = _processes({**manifest, "actor_root": incident["owned_roots"]["actor_root"]},
                                    old_observation, commands)
            census = _processes(manifest, scratch, commands)
        last = _services(request, commands)
        require(last == first and _binding(request, receipt, manifest) == binding
                and activation.file_identity_matches(identity), "收據、服務或目標在結案前改變")
        require_absent(runtime.shutdown_readiness_permit_path(state))
        require_absent(state / "push-outcome-unresolved.json")
        require(promotion._pg_remote(request, commands, expected_release=receipt["plan"]["release"])["status"]
                == "TARGET", "結案前遠端主線或 tag 漂移")
        require(activation.file_identity_matches(identity)
                and _read_state(roots["queue_root"])[1:] == (identity, snapshot, incident),
                "原事故在提交前漂移")
        timestamp = time.time()
        _boot(commands)
        require(BOOT < incident["started_epoch"] <= old_census["observation"]["sampled_at"]
                <= census["observation"]["sampled_at"] <= timestamp,
                "重開機和本次程序觀測的時間不符")
        proof = {"status": "VERIFIED", "before": identity, "boot_epoch": BOOT, "services": last,
                 "process_boundary": census, "previous_process_boundary": old_census,
                 "original_journal_sha256": JOURNAL, "handoff": binding,
                 "mode": "NATIVE_PROMOTION_FAILED_RESUME", "original_digest": ORIGINAL}
        recovered = {**incident, "status": "RECOVERED", "updated_epoch": timestamp,
                     "recovery_result": "ATTENDED_FAILED_RESUME_HANDOFF", "attended_recovery": proof}
        guard._write_state(path, {**snapshot, **sample, "status": "PASS", "recovery_incident": recovered,
                                 "sampled_epoch": timestamp, "sampled_at": datetime.now().astimezone().isoformat()})
    return True


def _sync_closed(path, snapshot, incident):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        initial = os.fstat(descriptor)
        with os.fdopen(descriptor, encoding="utf-8", closefd=False) as stream:
            require(json.load(stream) == snapshot, "已結案收據讀回改變")
        runtime._sync_attended_capacity_recovery(path, descriptor, initial, incident)
    finally:
        os.close(descriptor)
