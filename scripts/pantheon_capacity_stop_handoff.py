"""讓原生換版交易承接一筆仍在保護發文的容量停線收據。"""

from datetime import datetime
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import math
import os
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import time

from scripts import pantheon_content_capacity_guard as guard
from scripts import pantheon_content_runtime_manifest as runtime
from scripts import pantheon_runtime_activation as activation


INCIDENT = "capacity-9cda989bd741e1446ef5"
ORIGINAL = "5a0a6a78711916a5f782a7519dde9965cc01d3b300a8b6f8533b34da7aec552b"
JOURNAL = "1b04af8d139be9dff90b543e76cce5e71ebaefa3afef9ca1d6091266f3f0bdcd"
READER = "35439ee7ccd7a6e535c30f18e2bb2acb8d473f203e1e16224569c980400d7250"
GUARD_CODE = "91f99c3344f333bffdffb6f83351c46e581c87ae19a6a5c04ae5d56b0cdf28dd"
STOP_JOURNAL = "1a9183ae872a646cff13114a5d0e2a3e0691a3282197caf1e89c9978517e2ee6"
BOOT = 1796025651
PUBLISHER = runtime.SERVICE_LABELS[0]
GUARD = runtime.SERVICE_LABELS[-1]
OLD_COALITIONS = dict(zip(runtime.SERVICE_LABELS, (
    (35317, 35318), (35319, 35320), (35325, 35326), (35327, 35328), (35321, 35322), (35323, 35324), (34253, 34254),
), strict=True))
OLD_GUARD_PLIST = "9a524e1466f9fff798e045b4809453afd107b8392e8c5c2a8a94774ae777ab04"

D648_OLD_MANIFEST = "2479f1a8b9479a59f2f237a56db2c6e2e82a929ba4271bcedb833b15d65c2b4b"
D648_RAW = "53c49cb034354745213002d31e5c084a1a371c6512a1a1ae24e5a7d672dd3921"
D648_INCIDENT_DIGEST = "8c192562d697cb90f32ac78b9e66c07c5dcdf96bd924e20af1c668d62b291762"
D648_STOP_JOURNAL = "ca85babf337b19a86e132bb4d4a89596f7b93ba18f9d1e623366e260fdb42afc"
D648_RESUME_JOURNAL = "79288835a3c75a158ea6484754e1f140a308054b0c9381e115f8942987413321"
D648_MANIFEST_FILE = "89d1a04e443ace7d37057cc115237e62b9ffbcd3d15950fb4cd9f6b461d8519a"
D648_WINDOW_JOURNAL = "e6d0a3babc8f0cf458cb8b7ca9706efdf9be1625ee4d49fbab967d560d4fb154"
D648_WINDOW_RESULT = "eae84fe9872be7ba2520b7a7016567bde9b74090fb12c53ec4a6fc00dfb0d540"
D648_INSTALLED = "b3aca8cd6fcbd806c974c031717abf17265a98094fb277609dcfca1c78524129"
D648_WINDOW = f"16777231:323877270:{D648_RAW}:1796183804:1796187404"
D648_HISTORICAL_DEVICE = 16777232
D648_CURRENT_DEVICE = 16777231  # 原窗口裝置；不得改原窗口或舊收據。
D648_POSTBOOT_DEVICE = 16777234
D648_POSTBOOT_VOLUME_UUID = "0B3936E4-2F4C-4B9C-9F0D-650BE127C1E1"
D648_POSTBOOT_BOOT_UUID = "DC547884-9950-46BE-844D-DE3E1BAA5B38"
D648_POSTBOOT_BOOT_EPOCH = 1796382446
D648_POSTBOOT_CURRENT_SIZE = 24647
D648_POSTBOOT_CURRENT_MTIME_NS = 1796122206334743526
D648_SUPPLY = "supply-stable-acquisition-repair1/evidence-1796183805601320000"
_HELD_WRITER = ContextVar("d648_guard_writer", default=None)
_CLOSED_HISTORY_EPOCH = ContextVar("d648_closed_history_epoch", default=None)


@contextmanager
def terminal_writer(path):
    """沿用 guard 的唯一寫鎖，覆蓋普通 Guard 首次喚醒至 current 提交。"""
    with guard._state_writer_lock(path):
        token = _HELD_WRITER.set((os.getpid(), path))
        try:
            yield
        finally:
            _HELD_WRITER.reset(token)


@contextmanager
def _writer_scope(path):
    if _HELD_WRITER.get() == (os.getpid(), path):
        yield
    else:
        with guard._state_writer_lock(path):
            yield


@dataclass(frozen=True)
class _IncidentProof:
    incident: str
    original: str
    stop_journal: str
    resume_journal: str
    mode: str
    result: str

    rollback_journal: str | None = None
    boot_epoch: int = BOOT

    @property
    def completed_rollback(self):
        return self.rollback_journal is not None

    @property
    def terminal_window(self):
        return self.incident == runtime.ATTENDED_CAPACITY_INCIDENT

    @property
    def reader(self):
        return guard._file_sha256(Path(runtime.__file__)) if (self.terminal_window or self.completed_rollback
                or self.incident in {runtime.JA503_CAPACITY_INCIDENT, runtime.EB1B_CAPACITY_INCIDENT, runtime.COORDINATOR_CAPACITY_INCIDENT, FF9_PROOF.incident}) else READER


# 原1828已審定且仍現役的 reader；新operator須能先核對它，再走原交易換版。
RESTART_RESERVE_PREVIOUS_READER = "6bb5930df84e87acf71315a829018b4caf97f09d284c19ad87b89415ef52a5ca"

# 只承接這筆已完成回退的原事故，原動作／程序原件與失敗量測不改寫。
RESTART_RESERVE_PROOF = _IncidentProof(
    "capacity-027ad7125d0cc3455ca1",
    "950ca87d99279733ad347e4409609fc18f462679a3a183dc3e37d19eeb948a39",
    "6eeaae90c9efe9829206137b22df0c6c5892acf94446b879e92596a9f9afc281",
    "99b691c9b78ee2fdade7fb1e95191f26afe2d8e8495003beec3446eedd0c9e93",
    "RESTART_RESERVE_COMPLETE_ROLLBACK", "ATTENDED_RESTART_RESERVE_HANDOFF",
    "f47f21a110e3076e65fae0a61cb57d5e7056860bafc8b007a5cce0be8337f007",
    1797400117,
)


# Owner 只核准此事故一次原生交接；原 UNKNOWN 回退、False 與 1/1 全數保留。
JA503_PROOF = _IncidentProof(
    "capacity-2e2ad5a55b8d8aa215de",
    "e598045ecd61c4ed443b5d792f239129517a245b4bf34037bcc2c40c4108534f",
    "3980c077f22655699bbe445b8e71b56ddf1ad4c45b165c15c547fe539f95e32a",
    "cb601adc0f283a247c9b7923f1fb11b5ee04719501a37352bff420e779d7a5f3",
    "NATIVE_PROMOTION_JA503_ROLLBACK_UNKNOWN", "ATTENDED_JA503_HANDOFF",
    boot_epoch=1797589388,
)
JA503_GUARD_PLIST = "4ab650dddb848b8fb79ef8741bd20f2f52e05b53bbeb0d1fcd72f9091062c776"
JA503_OLD_COALITIONS = dict(zip(runtime.SERVICE_LABELS, (
    (674837, 674838), (674839, 674840), (674845, 674846), (674847, 674848),
    (674841, 674842), (674843, 674844), (652479, 652480),
), strict=True))

# Owner只核准此事故一次原生交接；保留原1/1、False與UNKNOWN，沿原程序原件及當次cohort核對。
COORDINATOR_PROOF = _IncidentProof(
    "capacity-39ecdc79a038aed61607",
    "23f8edbe8278c6aa4d96ff778d8a71e8a2217ecf0b696522579c9227599828dd",
    "1f0c854d15fc4fb9c7c272ac3d71097c73cfe35ab81512860a66f78a521945a4",
    "4d4a55f4949b2045685f227cda909bc01fc83ed6bdf6adca3e91b0056b154a61",
    "NATIVE_PROMOTION_COORDINATOR_ROLLBACK_UNKNOWN", "ATTENDED_COORDINATOR_HANDOFF",
    boot_epoch=1797903558,
)
COORDINATOR_GUARD_PLIST = "1bc68f70497c5ffc06179cf2493dc410e51909f8db71206a8faef96dc03d90ef"
COORDINATOR_OLD_COALITIONS = dict(zip(runtime.SERVICE_LABELS, (
    (88343, 88344), (88345, 88346), (88351, 88352), (88353, 88354), (88347, 88348), (88349, 88350), (20158, 20159),
), strict=True))

# Owner 核准的單筆跨重開機交接；原事故與零次恢復計數不改。
EB1B_PROOF = _IncidentProof(
    "capacity-eb1b61f8c43fe1412da6",
    "c20cc4a94b0318200d69d2135649059363bb2fe5eee1fe7753b136410b3f542e",
    None, None, "NATIVE_PROMOTION_DEFERRED_STOP_POSTBOOT",
    "ATTENDED_DEFERRED_STOP_POSTBOOT_HANDOFF", boot_epoch=1797903558,
)
EB1B_FROM_DEVICE, EB1B_DEVICE = 16777230, 16777234
EB1B_VOLUME_UUID = "0B3936E4-2F4C-4B9C-9F0D-650BE127C1E1"
EB1B_BOOT_UUID = "C9F53D36-4524-4420-93B6-4563AA741A01"
EB1B_BOOT_EPOCH = 1797903558
EB1B_GUARD_PLIST = "0caa67ebbfd4f7e3230f9e4195e4e03a34587395c5752522e30db8739782c8f7"
EB1B_COALITIONS = dict(zip(runtime.SERVICE_LABELS, (
    (1045, 1046), (1079, 1080), (1053, 1054), (1043, 1044),
    (1005, 1006), (1051, 1052), (1039, 1040),
), strict=True))

RESTART_MANIFEST_SEAL = {
        "device": 16777240, "inode": 27593484, "mtime_ns": 1797313853254700019,
        "path": "/Volumes/VibeCode/Development/Codex-Worktrees/pantheon-guard-busy-release-20261215/on-v0.3.1826/formal-manifest.json",
        "sha256": "d15a7ce10cce87f821fdae181a6aa72387a4399de69fe2eee3fcefd628979b2e", "size": 1440,
    }
RESTART_MOUNT = Path("/Volumes/VibeCode")
RESTART_CURRENT_DEVICE = 16777244


def _restart_manifest_seal(record):
    """僅映射本事故已核對外接卷的重開機 device；其餘原件欄位逐項不變。"""
    require(record == RESTART_MANIFEST_SEAL, "完成回退原 manifest 封印不符")
    mount = RESTART_MOUNT
    before = activation.capture_file_identity(Path(record["path"]))
    try:
        volume = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", str(mount)],
                                capture_output=True, timeout=10)
        boot = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
                              capture_output=True, text=True, timeout=5)
        require(volume.returncode == 0 and not volume.stderr and boot.returncode == 0 and not boot.stderr,
                "完成回退卷或開機身分未知")
        native = plistlib.loads(volume.stdout)
        require(isinstance(native, dict), "完成回退卷資料未知")
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.SubprocessError) as error:
        raise Preserve("完成回退卷或開機身分未知") from error
    require(native.get("MountPoint") == str(mount) and native.get("FilesystemType") == "apfs"
            and native.get("VolumeUUID") == "30802630-CBA5-404D-8045-7B9952C7658D"
            and boot.stdout.strip() == "B8925FF5-A605-4551-BB9A-602944809747"
            and mount.stat().st_dev == RESTART_CURRENT_DEVICE
            and guard._same_file_identity({**record, "device": RESTART_CURRENT_DEVICE})
            and activation.file_identity_matches(before), "完成回退原卷或 manifest 漂移")
    return before


# 只承接 Owner 已核的本筆事故；原九項資格、原件、False 與 1/1 不變。
FF9_PROOF = _IncidentProof(
    "capacity-ff9cfaa8650168b57669",
    "0182c417786788a9e6c591b67259e6b35af8d92c96c75738cd823efa7eb2d814",
    "817fc807b80432d5fa53b47c3e22d27f7f104bd364060671ee975cc416837bcd",
    "6a6a08312d4064b1b7b2399ccae29f37ad7ffe661ed7379d1ffd4171f91c287d",
    "NATIVE_PROMOTION_FF9_POSTBOOT_OWNER", "ATTENDED_FF9_ORDINARY_HANDOFF",
    boot_epoch=1798449902,
)
FF9_DEVICE = 16777234
FF9_FROM_DEVICE = 16777230
FF9_VOLUME_UUID = "0B3936E4-2F4C-4B9C-9F0D-650BE127C1E1"
FF9_BOOT_UUID = "32B97699-8EE2-4744-B102-C727E6E35368"


def _ff9_epoch(identity, commands):
    native = activation.retired_postboot_volume_identity(Path(identity["path"]))
    require((native["device"], native["volume_uuid"], native["boot_uuid"])
            == (FF9_DEVICE, FF9_VOLUME_UUID, FF9_BOOT_UUID)
            and identity["device"] == FF9_DEVICE and activation.file_identity_matches(identity),
            "本次事故卷、開機或現役原件漂移")
    return {"device": FF9_DEVICE, "volume_uuid": FF9_VOLUME_UUID, "boot_uuid": FF9_BOOT_UUID,
            "boot_epoch": _boot(commands, expected=FF9_PROOF.boot_epoch)}


def _ff9_seal(sealed):
    # 只映射已核原卷的裝置號，其餘完整身分逐欄相等，原件不改寫。
    require(sealed["device"] == FF9_FROM_DEVICE, "本次事故原卷身分不符")
    current = activation.capture_file_identity(Path(sealed["path"]))
    require(current == {**sealed, "device": FF9_DEVICE}, "本次事故原件漂移")
    _ff9_epoch(current, lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=5))
    return current


def _lineage_epoch(identity, commands, incident_id):
    return (_ff9_epoch(identity, commands) if incident_id == FF9_PROOF.incident
            else _d648_lineage_epoch(identity, commands))


def _policy(incident_id):
    if incident_id == FF9_PROOF.incident:
        return FF9_PROOF
    if incident_id == COORDINATOR_PROOF.incident:
        return COORDINATOR_PROOF
    if incident_id == EB1B_PROOF.incident:
        return EB1B_PROOF
    if incident_id == JA503_PROOF.incident:
        return JA503_PROOF
    if incident_id == RESTART_RESERVE_PROOF.incident:
        return RESTART_RESERVE_PROOF
    if incident_id == runtime.ATTENDED_CAPACITY_INCIDENT:
        return _IncidentProof(incident_id, D648_INCIDENT_DIGEST,
                              D648_STOP_JOURNAL,
                              D648_RESUME_JOURNAL,
                              "D648_TERMINAL_TO_ORDINARY", "ATTENDED_D648_TERMINAL_HANDOFF")
    require(incident_id == INCIDENT, "未授權的事故")
    return _IncidentProof(INCIDENT, ORIGINAL, STOP_JOURNAL, JOURNAL,
                          "NATIVE_PROMOTION_FAILED_RESUME", "ATTENDED_FAILED_RESUME_HANDOFF")


def _committed_reader_identity():
    """執行中helper須等於自己的已提交Git原件，不用新hash常數取代舊封印。"""
    helper = Path(__file__).resolve(strict=True)
    try:
        before = activation.capture_file_identity(helper, require_private=False)
        committed = subprocess.run(["git", "-C", str(helper.parent.parent), "show",
                                    "HEAD:scripts/pantheon_capacity_stop_handoff.py"],
                                   capture_output=True, timeout=5)
        require(committed.returncode == 0 and before["sha256"] == hashlib.sha256(committed.stdout).hexdigest()
                and activation.capture_file_identity(helper, require_private=False) == before,
                "執行中helper未綁定已提交原件")
        return before
    except (OSError, subprocess.SubprocessError, activation.RuntimeActivationError) as error:
        raise Preserve("執行中helper原件無法核對") from error


@contextmanager
def _closed_history_read(manifest, *, enabled=True):
    """只在已結案歷史消費期間映射重開機的裝置號，原件與現役准入不改。"""
    path = Path(manifest["queue_root"]) / "capacity-guard-state.json"
    active = _CLOSED_HISTORY_EPOCH.get()
    if active is not None:
        require(enabled and active["path"] == path, "結案歷史查核跨越其他queue")
        yield
        return
    if not enabled:
        yield
        return
    identity = activation.capture_file_identity(path)
    snapshot = activation.load_action_receipt(path)
    incident = snapshot.get("recovery_incident")
    if not (snapshot.get("status") == "PASS" and isinstance(incident, dict)
            and incident.get("status") == "RECOVERED"
            and incident.get("incident_id") == runtime.ATTENDED_CAPACITY_INCIDENT):
        yield
        return
    proof = incident.get("attended_recovery", {})
    require(isinstance(proof, dict), "已結案歷史缺完整recovery證明")
    if proof.get("boot_epoch") != D648_POSTBOOT_BOOT_EPOCH:
        # 原窗口與其他事故不提升為新的跨開機授權，仍由原嚴格reader判斷。
        yield
        return
    native = activation.retired_postboot_volume_identity(path)
    if (native.get("device") == D648_POSTBOOT_DEVICE
            and native.get("boot_uuid") == D648_POSTBOOT_BOOT_UUID
            and native.get("volume_uuid") == D648_POSTBOOT_VOLUME_UUID):
        yield
        return
    try:
        boot = _boot(lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=5), expected=None)
    except (OSError, subprocess.SubprocessError) as error:
        raise Preserve("當前開機觀測失敗") from error
    require(native.get("device") == identity["device"]
            and native.get("volume_uuid") == D648_POSTBOOT_VOLUME_UUID
            and isinstance(native.get("boot_uuid"), str)
            and re.fullmatch(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}", native["boot_uuid"])
            and native["boot_uuid"] != D648_POSTBOOT_BOOT_UUID
            and proof.get("status") == "VERIFIED"
            and proof.get("boot_epoch") == D648_POSTBOOT_BOOT_EPOCH < boot,
            "已結案歷史的當前開機或卷身分不符")
    require(activation.file_identity_matches(identity), "結案原件在開機查核時改變")
    reader = _committed_reader_identity()
    token = _CLOSED_HISTORY_EPOCH.set({"path": path, "device": identity["device"], "native": native,
                                       "reader": reader})
    try:
        yield
        require(activation.file_identity_matches(identity)
                and activation.file_identity_matches(reader, require_private=False)
                and activation.retired_postboot_volume_identity(path) == native,
                "結案歷史查核期間原件或開機改變")
    finally:
        _CLOSED_HISTORY_EPOCH.reset(token)


def _history_expected(identity):
    """歷史完整seal只換算同卷的裝置號；其餘欄位逐項保留。"""
    epoch = _CLOSED_HISTORY_EPOCH.get()
    if (epoch is not None and isinstance(identity, dict)
            and (activation.valid_file_identity_record(identity) or set(identity) == {"device", "inode"})
            and identity.get("device") == D648_POSTBOOT_DEVICE):
        return {**identity, "device": epoch["device"]}
    return identity


def _history_equal(left, right):
    def projected(value):
        if isinstance(value, dict):
            return {key: projected(item) for key, item in _history_expected(value).items()}
        if isinstance(value, list):
            return [projected(item) for item in value]
        return value
    return projected(left) == projected(right)


def _same_recorded_file(identity):
    return guard._same_file_identity(_history_expected(identity))


def _d648_live_device(identity):
    """只接本次具名開機；使用呼叫端原捕獲值，原件完整讀回不省略。"""
    path = Path(identity["path"])
    require(activation.valid_file_identity_record(identity)
            and path.resolve(strict=True) == path, "d648 當前原件身分或路徑無效")
    epoch = _CLOSED_HISTORY_EPOCH.get()
    if epoch is not None:
        require(identity["device"] == epoch["device"] and activation.file_identity_matches(identity),
                "結案歷史原件不在已驗當前卷")
        return epoch["device"]
    if identity["device"] == D648_CURRENT_DEVICE:
        require(activation.file_identity_matches(identity), "d648 原窗口原件在查核時改變")
        return D648_CURRENT_DEVICE
    native = activation.retired_postboot_volume_identity(path)
    require(native["device"] == D648_POSTBOOT_DEVICE
            and native["volume_uuid"] == D648_POSTBOOT_VOLUME_UUID
            and native["boot_uuid"] == D648_POSTBOOT_BOOT_UUID
            and identity["device"] == native["device"], "d648 具名開機或卷身分不符")
    require(activation.file_identity_matches(identity), "d648 原件在原生卷查核時改變")
    return D648_POSTBOOT_DEVICE


def _d648_guard_before(path, incident):
    """提交前捕獲與提交後封存分開；PASS 檔不能取代原 guard_before。"""
    if incident["status"] == "RECOVERED":
        proof = incident["attended_recovery"]
        before = proof["before"]
        sealed = proof["handoff"]["plan"]["guard_stop_authority"]["current_seals"]["guard_before"]
        require(before == sealed, "d648 提交前原件與結案計畫封印不符")
        require(before["device"] in (D648_CURRENT_DEVICE, D648_POSTBOOT_DEVICE),
                "d648 提交前封存裝置不在具名範圍")
        expected_device = before["device"]
    else:
        before = activation.capture_file_identity(path)
        expected_device = _d648_live_device(before)
    dev, ino, raw, _, _ = runtime._attended_window_fields(D648_WINDOW)
    require(dev == D648_CURRENT_DEVICE, "d648 原窗口裝置封印漂移")
    require(activation.valid_file_identity_record(before) and before["path"] == str(path)
            and (before["device"], before["inode"], before["sha256"]) == (expected_device, ino, raw),
            "d648 current 原件身分不符")
    if expected_device == D648_POSTBOOT_DEVICE:
        require(before["size"] == D648_POSTBOOT_CURRENT_SIZE
                and before["mtime_ns"] == D648_POSTBOOT_CURRENT_MTIME_NS,
                "d648 具名提交前原件屬性漂移")
    return before


def _d648_historical_seal(historical):
    """原件可核的 device 對限此事故。傳回當前完整 seal，後續須全欄相等。"""
    path = Path(historical["path"])
    require(path.resolve(strict=True) == path, "d648 歷史路徑漂移")
    live = activation.capture_file_identity(path)
    require(historical["device"] == D648_HISTORICAL_DEVICE
            and live == {**historical, "device": _d648_live_device(live)}, "d648 歷史身分漂移")
    return live


def _d648_authority(path, incident):
    """從封存事故衍生固定 evidence；新交易封定所有當前 device/inode/SHA。"""
    case = _policy(incident["incident_id"])
    require(case.terminal_window and original_digest(incident) == case.original, "d648 原事故漂移")
    seals = {key: _d648_historical_seal(incident[key])
             for key in ("stop_action_receipt", "resume_action_receipt", "manifest_file", "barrier")}
    evidence = Path(seals["manifest_file"]["path"]).parent.parent / D648_SUPPLY
    fixed = {
        "archive": (evidence / "originals/68-capacity-guard-state.json", D648_RAW),
        "old_manifest": (evidence / "runtime-manifest.json", D648_MANIFEST_FILE),
        "window_journal": (evidence / "journal.jsonl", D648_WINDOW_JOURNAL),
        "window_result": (evidence / "result.json", D648_WINDOW_RESULT),
    }
    for action, suffix, expected in (("stop", "processes", case.stop_journal),
                                     ("resume", "verification-processes", case.resume_journal)):
        source = Path(seals[f"{action}_action_receipt"]["path"])
        fixed[f"{action}_journal"] = (source.with_name(f".{source.name}.{suffix}.json"), expected)
    for key, (source, expected) in fixed.items():
        require(source.resolve(strict=True) == source, "d648 證據路徑漂移")
        identity = activation.capture_file_identity(source, require_private=key not in {"window_journal", "window_result"})
        require(identity["sha256"] == expected, f"d648 證據漂移：{key}")
        seals[key] = identity
    before = _d648_guard_before(path, incident)
    seals["guard_before"] = before
    return {"incident_id": case.incident, "original_digest": case.original, "queue_state": str(path),
            "current_seals": seals}


def _authority(path, incident):
    if incident["incident_id"] == runtime.ATTENDED_CAPACITY_INCIDENT:
        return _d648_authority(path, incident)
    case = _policy(incident["incident_id"])
    return {"incident_id": case.incident, "original_digest": case.original, "queue_state": str(path)}


def terminal_guard_pending(manifest_path, manifest, *, receipt_path=None):
    """在既有 barrier-exec 已 ACK 後停泊 Guard。即使 controller 退出也保留 raw。"""
    require("attended_capacity_window" not in manifest, "Guard 交接需要普通目標 manifest")
    receipt_path = receipt_path or manifest_path.with_name("publisher-guard-receipt.json")
    receipt = activation.load_action_receipt(receipt_path)
    plan = receipt["plan"]
    require(receipt["plan_digest"] == digest(plan)
            and plan["request"]["capacity_stop_handoff"] is True
            and (Path(plan["request"]["transaction_root"]) == manifest_path.parent
                 if plan["guard_stop_authority"]["incident_id"] == runtime.ATTENDED_CAPACITY_INCIDENT
                 else Path(plan["request"].get("new_manifest_path", "")) == manifest_path)
            and activation.capture_file_identity(manifest_path) == plan["manifest"]
            and plan["manifest_digest"] == manifest["manifest_digest"]
            and receipt_path == Path(plan["request"]["transaction_root"]) / "publisher-guard-receipt.json"
            and plan["guard_stop_authority"]["incident_id"] in {runtime.ATTENDED_CAPACITY_INCIDENT, FF9_PROOF.incident},
            "d648 Guard 與 installed 交易不符")
    path = Path(manifest["queue_root"]) / "capacity-guard-state.json"
    current = activation.load_action_receipt(path)
    incident = current.get("recovery_incident") or {}
    if incident.get("incident_id") != plan["guard_stop_authority"]["incident_id"]:
        require(any(row["action"] == "finalize-capacity-stop-handoff" and row["outcome"] == "READBACK"
                    and row.get("closed") is True for row in receipt["events"]), "d648 未結案而 current 已改變")
        return False
    observed = inspect(manifest, allow_closed=True, require_capacity=False)
    require(observed["authority"] == plan["guard_stop_authority"], "d648 Guard current seal 漂移")
    if observed["closed"]:
        _sync_closed(path, current, incident)
    return not observed["closed"]


def _d648_capacity(manifest):
    roots = [Path(manifest[field]) for field in ("queue_root", "publisher_state_root", "log_root")]
    sample = guard._snapshot(*roots, expected_idle_labels=frozenset(runtime.SERVICE_LABELS))
    floor = max(24_510_719_591, guard.HOST_RESERVE_MIN_BYTES, (sample["disk_total_bytes"] + 9) // 10)
    require(sample["capacity_available"] is True and sample["rss_available"] is True
            and sample["swap_available"] is True and not sample.get("capacity_error")
            and all(type(sample[key]) is int and sample[key] >= 0 for key in
                    ("file_count", "bytes", "admission_available_bytes", "rss_bytes", "swap_used_bytes"))
            and sample["file_count"] <= guard.MAX_FILE_COUNT and sample["bytes"] <= guard.MAX_BYTES
            and sample["admission_available_bytes"] - guard.RECOVERY_PROJECTED_RESTART_BYTES >= floor,
            "d648 即時普通容量未通過")
    guard._validate_capacity_admission_receipt({
        **sample, "status": "PASS", "reasons": [], "capacity_path": str(roots[0]),
        "projected_bytes": guard.DEFAULT_PROJECTED_BYTES,
        "projected_admission_available_bytes": sample["admission_available_bytes"] - guard.DEFAULT_PROJECTED_BYTES,
        "reserve_bytes": max(guard.HOST_RESERVE_MIN_BYTES, (sample["disk_total_bytes"] + 9) // 10),
    })
    return sample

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


def _eb1b_epoch(path):
    """只承認 Owner 核准的當代卷與開機，不推認舊 epoch UUID。"""
    native = activation.retired_postboot_volume_identity(path)
    require((native["device"], native["volume_uuid"], native["boot_uuid"])
            == (EB1B_DEVICE, EB1B_VOLUME_UUID, EB1B_BOOT_UUID), "eb1b 具名卷或開機漂移")
    boot = _boot(lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=5),
                 expected=EB1B_BOOT_EPOCH)
    require(boot == EB1B_BOOT_EPOCH, "eb1b 開機時間漂移")
    return {"device": native["device"], "volume_uuid": native["volume_uuid"],
            "boot_uuid": native["boot_uuid"], "boot_epoch": boot}


def _eb1b_seal(sealed, *, require_private=True):
    path = Path(sealed["path"])
    require(path.resolve(strict=True) == path and sealed["device"] == EB1B_FROM_DEVICE,
            "eb1b 原封印或路徑漂移")
    before = _eb1b_epoch(path)
    current = activation.capture_file_identity(path, require_private=require_private)
    require(current == {**sealed, "device": EB1B_DEVICE}
            and _eb1b_epoch(path) == before, "eb1b 原件內容、屬性或epoch漂移")
    return current


def _read_deferred_postboot(path, identity, state, incident):
    targets = set(runtime.SERVICE_LABELS) - {GUARD}
    require(incident["automatic_recovery_authorized"] is False
            and incident["authorization_blocker"] == "deferred_stop_authority_drift"
            and incident["stop_deferred_for_work"] is True
            and incident["attempts_started"] == 0 and incident["max_attempts"] == 1
            and incident["stopped_services"] == incident["stopped_by_guard"] == []
            and incident["attempted_labels"] == incident["started_labels"] == []
            and len(incident["stop_targets"]) == len(targets)
            and set(incident["stop_targets"]) == set(incident["pre_stop_loaded_labels"]) == targets
            and set(incident["plists"]) == targets
            and incident["disabled_labels_before_stop"] == []
            and all(incident["pre_stop_services"][label]["topology"] == "LOADED" for label in targets)
            and incident["rollback"] is None
            and incident["started_epoch"] < EB1B_BOOT_EPOCH, "eb1b 原零次延後停線範圍不符")
    for action in ("stop", "resume", "rollback"):
        require(incident[action + "_action_receipt"] is None, "eb1b 不得偽造原動作收據")
        action_path = guard._recovery_action_receipt_path(path, incident, action)
        for candidate in (action_path, action_path.with_name(f".{action_path.name}.processes.json"),
                          action_path.with_name(f".{action_path.name}.verification-processes.json")):
            require_absent(candidate)
    require(guard._same_file_identity(incident["manifest_file"]), "eb1b 外接manifest漂移")
    _eb1b_epoch(path)
    # plist 由原交易合法替換；舊檔只在 verify_old 的安裝前邊界查核。
    _eb1b_seal(incident["barrier"])
    require(activation.file_identity_matches(identity), "eb1b 原事故查核中改變")
    return path, identity, state, incident


def _read_state(queue):
    path = queue / "capacity-guard-state.json"
    identity = activation.capture_file_identity(path)
    state = activation.load_action_receipt(path)
    require(activation.file_identity_matches(identity), "Guard 收據在讀取時改變")
    incident = state["recovery_incident"]
    require(isinstance(incident, dict), "原事故缺失")
    case = _policy(incident.get("incident_id"))
    require(original_digest(incident) == case.original, "原事故身分或證據漂移")
    if case.incident == runtime.EB1B_CAPACITY_INCIDENT:
        return _read_deferred_postboot(path, identity, state, incident)
    if case.terminal_window and state["status"] != "PASS":
        dev, ino, raw, _, _ = runtime._attended_window_fields(D648_WINDOW)
        require(dev == D648_CURRENT_DEVICE, "d648 原窗口裝置封印漂移")
        require((identity["device"], identity["inode"], identity["sha256"])
                == (_d648_live_device(identity), ino, raw), "已關窗口的 current 原件漂移")
    require(incident["automatic_recovery_authorized"] is False
            and incident["pre_stop_services"][PUBLISHER]["topology"] == "LOADED"
            and incident["stopped_services"] == incident["stop_targets"]
            and set(incident["stopped_services"]) == set(runtime.SERVICE_LABELS) - {GUARD}
            and incident["attempts_started"] == 1
            and BOOT < incident["started_epoch"], "原停線範圍不符")
    if case.completed_rollback:
        rollback = incident.get("rollback")
        require(incident["authorization_blocker"] == "restart_measurement_outside_reserve"
                and isinstance(rollback, dict) and rollback.get("status") == "ROLLBACK_COMPLETE"
                and rollback.get("launchd_absent") is True
                and rollback.get("stopped_labels") == incident["stop_targets"]
                and set(rollback.get("services", {})) == set(incident["stop_targets"])
                and all(row.get("post_stop", {}).get("topology") == "ABSENT"
                        for row in rollback["services"].values())
                and incident.get("rollback_action_receipt") is not None
                and incident.get("restart_projected_bytes") == guard.RECOVERY_PROJECTED_RESTART_BYTES
                and incident["restart_measurement"]["measured_restart_bytes"]
                    > incident["restart_projected_bytes"], "原完成回退或失敗量測證據不符")
    else:
        require(incident["authorization_blocker"] == "partial_recovery_rollback_unknown"
                and incident["rollback_action_receipt"] is None
                and incident["rollback"] == {"reason": "runtime_shutdown_lease_unavailable",
                                            "services": {}, "status": "ROLLBACK_UNKNOWN"},
                "原未執行回退證據不符")
        rollback = guard._recovery_action_receipt_path(path, incident, "rollback")
        for candidate in (rollback, rollback.with_name(f".{rollback.name}.processes.json"),
                          rollback.with_name(f".{rollback.name}.verification-processes.json")):
            require_absent(candidate)
    seals = [incident["stop_action_receipt"], incident["resume_action_receipt"],
             incident["manifest_file"], incident["barrier"]]
    if case.completed_rollback:
        seals.append(incident["rollback_action_receipt"])
    for sealed in seals:
        if case.terminal_window:
            _d648_historical_seal(sealed)
        elif case.completed_rollback and sealed == incident["manifest_file"] and not guard._same_file_identity(sealed):
            _restart_manifest_seal(sealed)
        else:
            require(guard._same_file_identity(sealed), "原動作收據、manifest 或 barrier 已漂移")
    authority = {"schema_version": 1, **{key: incident[key] for key in (
        "generation", "manifest_digest", "runtime_identity_digest", "manifest_file", "barrier", "plists")}}
    actions = [("stop", "STOPPED", case.stop_journal, "processes"),
               ("resume", "STARTED", case.resume_journal, "verification-processes")]
    if case.completed_rollback:
        actions.append(("rollback", "STOPPED", case.rollback_journal, "processes"))
    for action, status, journal_sha, suffix in actions:
        action_path = guard._recovery_action_receipt_path(path, incident, action)
        require(incident[f"{action}_action_receipt"]["path"] == str(action_path), "原動作路徑不符")
        document = activation.load_action_receipt(action_path)
        expected_action = "stop" if action == "rollback" else action
        require(document["schema_version"] == 1 and document["action"] == f"capacity-{expected_action}"
                and document["status"] == status and document["receipt_path"] == str(action_path)
                and document["incident_id"] == case.incident and document["authority"] == authority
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
        elif action == "rollback":
            drain = incident["rollback"]["process_drain"]
            require(document["stopped_labels"] == incident["stop_targets"]
                    and document["process_drain"] == drain
                    and drain["after_bootout"]["status"] == "DRAINED"
                    and drain["after_bootout"]["active"] == []
                    and drain["after_bootout"]["journal"] == str(journal), "原 rollback 動作未閉合")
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


def _previous_boot_cohort(boundary, lineage, incident, proof):
    """現役證明維持原規則；舊cohort只由永久原件與具名epoch見證承接。"""
    witness = boundary.get("previous_boot_lineage")
    if witness is None:
        return boundary["observation"]
    ff9 = incident["incident_id"] == FF9_PROOF.incident
    epoch = FF9_PROOF.boot_epoch if ff9 else D648_POSTBOOT_BOOT_EPOCH
    device = FF9_DEVICE if ff9 else D648_POSTBOOT_DEVICE
    expected_epoch = {"boot_epoch": epoch, "device": device,
                      "volume_uuid": FF9_VOLUME_UUID if ff9 else D648_POSTBOOT_VOLUME_UUID,
                      "boot_uuid": FF9_BOOT_UUID if ff9 else D648_POSTBOOT_BOOT_UUID}
    require(incident["incident_id"] in {runtime.ATTENDED_CAPACITY_INCIDENT, FF9_PROOF.incident}
            and proof["boot_epoch"] == epoch
            and witness.get("epoch") == expected_epoch and witness.get("live") is False,
            "d648 歷史cohort不屬具名當代")
    resume = (_ff9_seal(incident["resume_action_receipt"]) if ff9
              else _d648_historical_seal(incident["resume_action_receipt"]))
    source_path = Path(resume["path"]).with_name(f".{Path(resume['path']).name}.verification-processes.json")
    source = witness["source"]
    require(_history_equal(witness["resume"], resume) and source["path"] == str(source_path)
            and source["device"] == device
            and source["sha256"] == _policy(incident["incident_id"]).resume_journal
            and _same_recorded_file(source), "d648 永久程序原件見證漂移")
    expected = {"processes": lineage["processes"], "groups": sorted(set(lineage["groups"])),
                "seen_labels": list(dict.fromkeys(lineage["seen_labels"])),
                "active": sorted(set(lineage["active"])), "resample_required": lineage["resample_required"]}
    sample = lineage.get("sampled_at")
    require(lineage.get("status") == "OBSERVED" and lineage["resample_required"] is False
            and type(sample) in (int, float) and math.isfinite(sample)
            and 0 < sample < epoch
            and all(0 < row["birth"][0] < epoch
                    and 0 <= row["birth"][1] < 1_000_000
                    and row["birth"][0] + row["birth"][1] / 1_000_000 <= sample
                    for row in lineage["processes"].values())
            and witness["source_sampled_at"] == sample and witness["cohort_sha256"] == digest(expected)
            and witness["previous_processes"] == expected["processes"]
            and witness["previous_active"] == lineage["active"]
            and witness["groups"] == lineage["groups"] and witness["seen_labels"] == lineage["seen_labels"]
            and witness["process_count"] == len(lineage["processes"]), "d648 歷史程序內容未完整保存")
    observed = boundary["observation"]
    overlap = sorted(set(observed["processes"]) & set(lineage["processes"]))
    require(witness["current_pid_intersection"] == overlap
            and all(observed["processes"][pid]["birth"][0] >= epoch for pid in overlap),
            "d648 當代程序與歷史身分混用")
    return {"groups": witness["groups"], "seen_labels": witness["seen_labels"],
            "processes": witness["previous_processes"]}


def _epoch_event_evidence(receipt, boundaries, lineage, incident, boot_epoch):
    """提交前與結案後共驗原交易見證；不得先寫PASS才發現證據缺失。"""
    if incident["incident_id"] == FF9_PROOF.incident:
        require(all(boundary.get("previous_boot_lineage") is not None for boundary in boundaries),
                "本次事故不可省略前次開機程序證明")
    if not any(boundary.get("previous_boot_lineage") is not None for boundary in boundaries):
        return
    require(incident["incident_id"] in {runtime.ATTENDED_CAPACITY_INCIDENT, FF9_PROOF.incident},
            "未授權事故不得承接具名程序epoch")
    action = ("capacity-previous-boot-observed" if incident["incident_id"] == FF9_PROOF.incident
              else "d648-previous-boot-observed")
    events = [row for row in receipt["events"] if row["action"] == action]
    require(len(events) == 1 and events[0]["outcome"] == "READBACK"
            and events[0]["boot_epoch"] == boot_epoch
            and events[0]["proof_digest"] == digest(events[0]["process_boundary"]),
            "d648 缺原交易耐久開機見證")
    original = events[0]["process_boundary"]
    _previous_boot_cohort(original, lineage, incident, {"boot_epoch": boot_epoch})
    basis = {k: v for k, v in original["previous_boot_lineage"].items() if k != "current_pid_intersection"}
    for boundary in boundaries:
        if boundary.get("previous_boot_lineage") is not None:
            _previous_boot_cohort(boundary, lineage, incident, {"boot_epoch": boot_epoch})
            current = {k: v for k, v in boundary["previous_boot_lineage"].items() if k != "current_pid_intersection"}
            require(current == basis, "d648 見證與原交易永久來源不符")


def _handoff_matches(proof, manifest, binding=None):
    handoff = proof.get("handoff")
    path, _, _, incident = _read_state(Path(manifest["queue_root"]))
    case = _policy(incident["incident_id"])
    require(isinstance(handoff, dict) and handoff.get("incident_id") == case.incident
            and handoff.get("manifest_digest") == manifest["manifest_digest"]
            and handoff.get("generation") == manifest["generation"]
            and handoff.get("reader_sha256") == case.reader
            and bool(runtime.SHA256_PATTERN.fullmatch(str(handoff.get("plan_digest", ""))))
            and (binding is None or handoff == binding), "已結案收據不屬本次換版")

    roots = _manifest_roots(manifest, incident)
    require(guard._file_sha256(roots["actor_root"] / "scripts/pantheon_content_runtime_manifest.py") == case.reader
            and guard._file_sha256(roots["actor_root"] / "scripts/pantheon_content_capacity_guard.py") == GUARD_CODE,
            "結案目標程式漂移")
    plan = handoff["plan"]
    historical_helper = guard._file_sha256(roots["actor_root"] / "scripts/pantheon_capacity_stop_handoff.py")
    epoch = _CLOSED_HISTORY_EPOCH.get()
    current_reader = guard._file_sha256(Path(__file__))
    require(plan["helpers"].get(__name__) == historical_helper
            and current_reader == (epoch["reader"]["sha256"] if epoch is not None else historical_helper),
            "結案 helper 與原生計畫封印不符")
    require(digest(plan) == handoff["plan_digest"]
            and _history_equal(plan["guard_stop_authority"], _authority(path, incident))
            and plan["request"]["capacity_stop_handoff"] is True
            and plan["manifest_digest"] == manifest["manifest_digest"]
            and manifest["manifest_digest"] == runtime._manifest_digest(
                {k: v for k, v in manifest.items() if k != "manifest_digest"})
            and plan["actor_root"] == manifest["actor_root"]
            and plan["target_labels"] == list(runtime.SERVICE_LABELS)
            and _same_recorded_file(plan["manifest"])
            and _same_recorded_file(handoff["barrier"])
            and handoff["barrier"]["path"] == plan["barrier"],
            "結案計畫或 barrier 漂移")
    barrier = runtime.validate_barrier(Path(plan["barrier"]), manifest)
    acks = [runtime._load_readiness_ack(Path(plan["ready_root"]) / f"{label}.json", manifest, label)
            for label in runtime.SERVICE_LABELS]
    require(json.loads(Path(plan["barrier"]).read_bytes())["ack_digests"]
            == [ack["ack_digest"] for ack in acks], "結案七份 ACK 不符")
    require_absent(Path(manifest["publisher_state_root"]) / "push-outcome-unresolved.json")
    if case.terminal_window:
        receipt_path = Path(plan["request"]["transaction_root"]) / "publisher-guard-receipt.json"
        require(receipt_path.resolve(strict=True) == receipt_path, "d648 交易收據路徑漂移")
        persisted = activation.load_action_receipt(receipt_path)
        intent = next((row for row in reversed(persisted["events"]) if row["action"] == "d648-current-commit"), {})
        lock = (roots["publisher_state_root"] / "runtime-work.lock").lstat()
        require(persisted["plan"] == plan and persisted["plan_digest"] == handoff["plan_digest"]
                and intent.get("proof_digest") == digest(proof) and intent.get("lease") == persisted["lease"]
                and _history_equal(persisted["lease"], {"device": lock.st_dev, "inode": lock.st_ino})
                and plan["old_manifest"] == plan["guard_stop_authority"]["current_seals"]["old_manifest"]
                and intent.get("boot_epoch") == proof["boot_epoch"]
                and manifest.get("attended_capacity_window") is None, "d648 原交易結案證據漂移")
        for label, installed in _latest_actions(persisted, "install-plist").items():
            require(installed["identity"]["sha256"] == plan["staged_plists"][label]["sha256"]
                    and _same_recorded_file(installed["identity"]), f"d648 現役安裝身分漂移：{label}")
    require(proof["original_journal_sha256"] == case.resume_journal
            and (case.terminal_window or proof["boot_epoch"] == case.boot_epoch)
            and proof["mode"] == case.mode and proof["original_digest"] == case.original, "結案事故來源不符")
    if case.completed_rollback or case.incident in {runtime.JA503_CAPACITY_INCIDENT, runtime.EB1B_CAPACITY_INCIDENT, runtime.COORDINATOR_CAPACITY_INCIDENT, FF9_PROOF.incident}:
        persisted = activation.load_action_receipt(Path(plan["request"]["transaction_root"]) / "publisher-guard-receipt.json")
        require(persisted["plan"] == plan and persisted["plan_digest"] == handoff["plan_digest"]
                and proof.get("restart_measurement") == _restart_measurement(persisted, manifest),
                "完成回退的新量測與原交易不符")
    if case.incident == runtime.EB1B_CAPACITY_INCIDENT:
        require(proof.get("postboot_epoch") == _eb1b_epoch(path), "eb1b 結案epoch見證漂移")
        for key in ("process_boundary", "previous_process_boundary"):
            boundary = proof[key]
            observed = boundary["observation"]
            require(boundary["status"] == observed["status"] == "OBSERVED"
                    and boundary["active"] == observed["active"] == []
                    and boundary["resample_required"] is observed["resample_required"] is False
                    and EB1B_BOOT_EPOCH <= observed["sampled_at"] <= incident["updated_epoch"],
                    "eb1b 結案缺當代無殘留程序證明")
    else:
        resume = activation.load_action_receipt(Path(incident["resume_action_receipt"]["path"]))
        lineage = activation._load_boundary_record(Path(resume["process_journal_path"]))
        boundaries = ["process_boundary", "previous_process_boundary"]
        if case.terminal_window:
            boundaries.append("incident_process_boundary")
        if case.terminal_window or case.incident == FF9_PROOF.incident:
            _epoch_event_evidence(persisted, [proof[key] for key in boundaries], lineage, incident, proof["boot_epoch"])
        for key in boundaries:
            boundary = proof[key]
            observed = boundary["observation"]
            cohort = _previous_boot_cohort(boundary, lineage, incident, proof)
            require(boundary["status"] == observed["status"] == "OBSERVED"
                    and boundary["active"] == observed["active"] == []
                    and boundary["resample_required"] is observed["resample_required"] is False
                    and incident["started_epoch"] <= observed["sampled_at"] <= incident["updated_epoch"]
                    and set(lineage["groups"]) <= set(cohort["groups"])
                    and set(lineage["seen_labels"]) <= set(cohort["seen_labels"])
                    and all(cohort["processes"].get(pid, {}).get("birth") == row["birth"]
                            for pid, row in lineage["processes"].items()),
                    "結案缺少當前程序觀測或歷史血緣")

def _installed_owner_manifest(manifest, launch_agents_dir):
    """共用原七份 normal plist 的 manifest owner 判讀，不另啟動 Git。"""
    paths = [launch_agents_dir / f"{label}.plist" for label in runtime.SERVICE_LABELS]
    runtime.aggregate_plist_preflight(manifest, paths, expected_activation_mode="normal")
    pointers = {plistlib.loads(path.read_bytes())["ProgramArguments"][9] for path in paths}
    require(len(pointers) == 1, "現役 manifest 不是已安裝 owner")
    path = Path(pointers.pop())
    require(activation.load_action_receipt(path) == manifest
            and manifest["manifest_digest"] == runtime._manifest_digest(
                {key: value for key, value in manifest.items() if key != "manifest_digest"}),
            "現役 manifest 與原生驗證不符")
    return path


def inspect(manifest, *, allow_closed=False, require_capacity=True):
    """已結案歷史可跨後續開機消費；普通准入仍使用原安全閘門。"""
    with _closed_history_read(manifest, enabled=allow_closed):
        return _inspect(manifest, allow_closed=allow_closed, require_capacity=require_capacity)


def _inspect(manifest, *, allow_closed=False, require_capacity=True):
    """核對原事故、七服務與永久血緣；不把歷史cohort當成現役程序。"""
    require(guard._file_sha256(Path(guard.__file__)) == GUARD_CODE, "隔離 operator Guard 漂移")
    path, identity, snapshot, incident = _read_state(Path(manifest["queue_root"]))
    roots = _manifest_roots(manifest, incident)
    require_absent(roots["publisher_state_root"] / "push-outcome-unresolved.json")
    case = _policy(incident["incident_id"])
    authority = _authority(path, incident)
    if case.incident == FF9_PROOF.incident and "attended_capacity_window" in manifest:
        # 關窗只終止臨時資格，正式交易仍須逐項驗原九項與完整原件。
        window = manifest["attended_capacity_window"]
        runtime.validate_attended_capacity_window(window, roots["queue_root"], roots["publisher_state_root"], require_open=False)
        require(time.time() >= runtime._attended_window_fields(window)[4], "本次臨時窗口尚未關閉")
        require(guard._file_sha256(roots["actor_root"] / "scripts/pantheon_content_runtime_manifest.py")
                == "d3f651b913a7b4f61f9382d39fdf224a2a1e37e5836e9d9bb1037a14ed4856b6"
                and guard._file_sha256(roots["actor_root"] / "scripts/pantheon_content_capacity_guard.py") == GUARD_CODE,
                "本次現役 reader 或 Guard 漂移")
    elif case.terminal_window and "attended_capacity_window" in manifest:
        require(manifest["manifest_digest"] == D648_OLD_MANIFEST and manifest["attended_capacity_window"] == D648_WINDOW
                and time.time() >= runtime._attended_window_fields(D648_WINDOW)[4], "舊值守窗口非指定終態")
    elif roots["actor_root"] == Path(incident["owned_roots"]["actor_root"]):
        require(not case.terminal_window, "d648 歷史 actor 不是現役值守世代")
        require(manifest["manifest_digest"] == incident["manifest_digest"]
                and manifest["generation"] == incident["generation"], "舊世代身分不符")
    else:
        reader = roots["actor_root"] / "scripts/pantheon_content_runtime_manifest.py"
        reader_sha = guard._file_sha256(reader)
        if case.completed_rollback and reader_sha == RESTART_RESERVE_PREVIOUS_READER:
            parents = {Path(row["path"]).parent for row in incident["plists"].values()}
            require(len(parents) == 1, "原服務目錄歸屬不明")
            _installed_owner_manifest(manifest, parents.pop())
        else:
            require(reader_sha == case.reader, "目標工作入口未裝入審定修補")
        target_guard = reader.with_name("pantheon_content_capacity_guard.py")
        require(guard._file_sha256(target_guard) == GUARD_CODE, "目標 Guard 與停線版本不符")
    closed = snapshot["status"] == "PASS" and incident["status"] == "RECOVERED"
    if closed:
        require(allow_closed and incident.get("recovery_result") == case.result,
                "只接受本次換版結案")
        _handoff_matches(incident.get("attended_recovery", {}), manifest)
    else:
        require(snapshot["status"] == incident["status"] == "OPERATOR_REQUIRED"
                and "attended_recovery" not in incident and "recovery_result" not in incident,
                "原停線保護已改變")
        if require_capacity and case.terminal_window:
            _d648_capacity(manifest)
        elif require_capacity:
            floor = _capacity(roots)
            require(snapshot["stop_floor_bytes"] == floor and not snapshot["reasons"]
                    and not snapshot["telemetry_gaps"] and snapshot["bytes"] <= guard.MAX_BYTES
                    and snapshot["file_count"] <= guard.MAX_FILE_COUNT, "Guard 容量或監測未過線")
    require(activation.file_identity_matches(identity), "Guard 收據在查核時改變")
    return {"authority": authority, "closed": closed}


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
    path, _, _, incident = _read_state(Path(manifest["queue_root"]))
    case = _policy(incident["incident_id"])
    require(plan["guard_stop_authority"] == _authority(path, incident), "交易未綁定原事故")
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
    return {"plan": plan, "incident_id": case.incident, "generation": manifest["generation"], "manifest_digest": manifest["manifest_digest"],
            "reader_sha256": case.reader, "plan_digest": receipt["plan_digest"], "barrier": activation.capture_file_identity(barrier)}


def _one_block(text, name):
    blocks = re.findall(r"^\t" + re.escape(name) + r" = \{\n((?:\t\t[^\n]*\n)*)\t\}$", text, re.M)
    require(len(blocks) == 1, f"載入的 {name} 不完整")
    return blocks[0].splitlines()


def _services(request, commands, labels=runtime.SERVICE_LABELS, *, terminal_old=False):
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
        if terminal_old:
            allowed += ("0", "75", "75: EX_TEMPFAIL")
        elif label == GUARD and (getattr(request, "new_manifest_path", Path()).name == runtime.D648_TARGET_NAME
                                or getattr(request, "capacity_stop_handoff", False)):
            allowed += ("0", "75", "75: EX_TEMPFAIL")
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


def _boot(commands, *, expected=BOOT):
    response = commands(["/usr/sbin/sysctl", "-n", "kern.boottime"])
    found = re.search(r"sec = (\d+),", response.stdout)
    require(response.returncode == 0 and not response.stderr and found
            and 0 < int(found[1]) <= time.time() and (expected is None or int(found[1]) == expected),
            "本次重開機身分不符")
    return int(found[1])


def verify_old(request, manifest, commands):
    """只在首次改動服務前核對同事故的七服務與原 resume 血緣。"""
    _, identity, _, incident = _read_state(Path(manifest["queue_root"]))
    if incident["incident_id"] == runtime.ATTENDED_CAPACITY_INCIDENT:
        require(manifest.get("attended_capacity_window") == D648_WINDOW
                and manifest["manifest_digest"] == D648_OLD_MANIFEST, "d648 舊世代漂移")
        installed = {label: guard._file_sha256(request.launch_agents_dir / f"{label}.plist")
                     for label in runtime.SERVICE_LABELS}
        require(digest(installed) == D648_INSTALLED,
                "d648 舊 installed plist 漂移")
        boot = _boot(commands, expected=(D648_POSTBOOT_BOOT_EPOCH
                     if identity["device"] == D648_POSTBOOT_DEVICE else None))
        first = _services(request, commands, terminal_old=True)
        require(all(not row["pids"] for row in first.values()), "舊服務仍在運作")
        with tempfile.TemporaryDirectory(prefix="capacity-old-observe-", dir=request.transaction_root) as folder:
            boundary = _processes(manifest, Path(folder), commands)
        require(first == _services(request, commands, terminal_old=True), "d648 舊程序在取樣中改變")
        if boundary.get("previous_boot_lineage") is not None:
            from scripts import pantheon_content_runtime_promotion as promotion
            receipt = getattr(commands, "receipt", None)
            require(receipt is not None, "d648 當代見證缺原交易收據")
            durable = promotion._pg_event(request, receipt, "d648-previous-boot-observed", boot_epoch=boot,
                                          process_boundary=boundary, proof_digest=digest(boundary))
            saved = activation.load_action_receipt(promotion._pg_receipt_path(request))
            event = saved["events"][-1]
            require(event["action"] == "d648-previous-boot-observed" and event["boot_epoch"] == boot
                    and event["process_boundary"] == boundary and event["proof_digest"] == digest(boundary),
                    "d648 當代見證未耐久讀回")
            promotion._pg_finish(request, receipt, durable, evidence_readback=True)
            require(activation.load_action_receipt(promotion._pg_receipt_path(request))["events"][-1]["outcome"]
                    == "READBACK", "d648 當代見證讀回終態不符")
        return boot
    case = _policy(incident["incident_id"])
    if (case.completed_rollback or case.incident == FF9_PROOF.incident) and str(request.old_manifest_path) != incident["manifest_file"]["path"]:
        # 原交易已安裝現役世代時，原事故留作歷史；目前 owner 沿既有 manifest／native 契約核對。
        from scripts import pantheon_content_runtime_promotion as promotion
        from scripts import agy_content_publisher as publisher
        query = (promotion._PublisherGuardCommands(request)
                 if isinstance(commands, promotion._PublisherGuardCommands) and commands.runner is None else commands)
        if query is not commands:
            query.deadline = commands.deadline
        _manifest_roots(manifest, incident)
        installed = promotion._pg_load_manifest(request.old_manifest_path, query, manifest["manifest_digest"])
        require(installed == manifest, "現役 manifest 與原生驗證不符")
        require(_installed_owner_manifest(manifest, request.launch_agents_dir) == request.old_manifest_path,
                "現役 manifest 不是已安裝 owner")
        actor = Path(manifest["actor_root"])
        remote = promotion._pg_q_remote(request, query)
        promotion._pg_git(query, request.source_repo, "merge-base", "--is-ancestor", manifest["actor_head"], remote)
        # 沿原 Publisher／Controller 控管路徑判讀相容後代，不冒造 origin/main。
        paths = (*publisher.TRANSACTION_RUNTIME_PATHS, "scripts/pantheon_content_runtime_manifest.py",
                 "scripts/pantheon_runtime_activation.py", "scripts/pantheon_content_runtime_promotion.py",
                 "scripts/pantheon_content_capacity_guard.py", "scripts/pantheon_capacity_stop_handoff.py",
                 "scripts/agy_gemini_runner.py")
        promotion._pg_git(query, request.source_repo, "diff", "--quiet", manifest["actor_head"], remote,
                          "--", *paths)
        require(promotion._pg_git(query, actor, "rev-parse", "HEAD") == manifest["actor_head"]
                and promotion._pg_git(query, actor, "remote", "get-url", "origin") == request.expected_remote
                and not promotion._pg_git(query, actor, "status", "--porcelain", "--untracked-files=all")
                and guard._file_sha256(actor / "scripts/pantheon_content_capacity_guard.py") == GUARD_CODE,
                "現役 actor／遠端／Guard 來源未閉合")
        publisher.validate_runtime_checkout(actor, lambda repo, args, _input=None: promotion._pg_git(query, repo, *args))
        _boot(query, expected=case.boot_epoch)
        services = _services(request, query, terminal_old=True)
        require(all(not row["pids"] for row in services.values()), "現役 owner 仍有工作")
        with tempfile.TemporaryDirectory(prefix="capacity-current-owner-", dir=request.transaction_root) as folder:
            scratch = Path(folder)
            previous = {**manifest, "actor_root": incident["owned_roots"]["actor_root"]}
            for name, owner in (("original", previous), ("current", manifest)):
                part = scratch / name
                part.mkdir(mode=0o700)
                boundary = _processes(owner, part, query)
                if case.incident == FF9_PROOF.incident and name == "original":
                    require(boundary.get("previous_boot_lineage") is not None, "本次事故缺前次開機程序證明")
                    event = promotion._pg_event(request, commands.receipt, "capacity-previous-boot-observed",
                        boot_epoch=case.boot_epoch, process_boundary=boundary, proof_digest=digest(boundary))
                    saved = activation.load_action_receipt(promotion._pg_receipt_path(request))["events"][-1]
                    require(saved["process_boundary"] == boundary and saved["proof_digest"] == digest(boundary),
                            "本次開機程序見證未耐久讀回")
                    promotion._pg_finish(request, commands.receipt, event, evidence_readback=True)
        require(_services(request, query, terminal_old=True) == services
                and _read_state(Path(manifest["queue_root"]))[3] == incident,
                "現役 owner 或原事故在觀測期間漂移")
        return None
    require(str(request.old_manifest_path) == incident["manifest_file"]["path"], "原manifest路徑已改變")
    if case.incident == runtime.EB1B_CAPACITY_INCIDENT:
        for row in incident["plists"].values():
            _eb1b_seal(row, require_private=False)
    else:
        require(all(guard._same_file_identity(row) for row in incident["plists"].values()),
                "原七服務封存身分已改變")
    guard_plist = request.launch_agents_dir / f"{GUARD}.plist"
    expected_guard = (COORDINATOR_GUARD_PLIST if case.incident == runtime.COORDINATOR_CAPACITY_INCIDENT else EB1B_GUARD_PLIST if case.incident == runtime.EB1B_CAPACITY_INCIDENT else JA503_GUARD_PLIST if case.incident == runtime.JA503_CAPACITY_INCIDENT else
                      ("8f1cf3e1bc9a3cd41be74dd2e692102287e9826c1634ba5984b29acbbd7b2469"
                       if case.completed_rollback else OLD_GUARD_PLIST))
    require(guard._file_sha256(guard_plist) == expected_guard, "原 Guard plist 已漂移")
    _boot(commands, expected=case.boot_epoch)
    services = _services(request, commands, terminal_old=case.incident == runtime.EB1B_CAPACITY_INCIDENT)
    if case.completed_rollback:
        require(all(not row["pids"] for row in services.values()), "完成回退後仍有現行工作")
    else:
        coalitions = COORDINATOR_OLD_COALITIONS if case.incident == runtime.COORDINATOR_CAPACITY_INCIDENT else EB1B_COALITIONS if case.incident == runtime.EB1B_CAPACITY_INCIDENT else JA503_OLD_COALITIONS if case.incident == runtime.JA503_CAPACITY_INCIDENT else OLD_COALITIONS
        for label, (resource, jetsam) in coalitions.items():
            require(not services[label]["pids"] and services[label]["coalitions"] ==
                    {"resource": resource, "jetsam": jetsam}, f"重開機載入證據不符：{label}")
    with tempfile.TemporaryDirectory(prefix="capacity-old-observe-", dir=request.transaction_root) as folder:
        _processes(manifest, Path(folder), commands)
    require(_services(request, commands, terminal_old=case.incident == runtime.EB1B_CAPACITY_INCIDENT) == services
            and _read_state(Path(manifest["queue_root"]))[3] == incident,
            "原服務或事故在停線前的程序觀測期間改變")


def _require_bootstrapped(receipt, services):
    owned = _latest_actions(receipt, "bootstrap")
    require(all(row["coalitions"] == owned[label]["capacity_target_binding"] for label, row in services.items()),
            "目標載入後有其他控制者重載")


def _d648_lineage_epoch(identity, commands):
    """實讀並核定具名卷、開機UUID及kernel秒數；不把宣告當觀測。"""
    native = activation.retired_postboot_volume_identity(Path(identity["path"]))
    require((native["device"], native["volume_uuid"], native["boot_uuid"])
            == (D648_POSTBOOT_DEVICE, D648_POSTBOOT_VOLUME_UUID, D648_POSTBOOT_BOOT_UUID)
            and identity["device"] == native["device"], "d648 程序開機或卷身分不符")
    boot = _boot(commands, expected=D648_POSTBOOT_BOOT_EPOCH)
    require(activation.file_identity_matches(identity), "d648 程序查證期間guard改變")
    return {"boot_epoch": boot, "device": native["device"],
            "volume_uuid": native["volume_uuid"], "boot_uuid": native["boot_uuid"]}


def _handoff_process_lineage(resume, stop, journal, commands, incident, identity):
    """原件完整驗證後才分開前一開機cohort；同boot與未知仍沿原守衛。"""
    ff9 = incident["incident_id"] == FF9_PROOF.incident
    if not ff9 and (incident["incident_id"] != runtime.ATTENDED_CAPACITY_INCIDENT
            or identity["device"] != D648_POSTBOOT_DEVICE):
        activation._inherit_resume_process_lineage(resume, stop, journal, None)
        return None
    epoch = _lineage_epoch(identity, commands, incident["incident_id"])
    require(activation.file_identity_matches(resume), "d648 原resume身分漂移")
    resume_path = Path(resume["path"])
    source_path = resume_path.with_name(f".{resume_path.name}.verification-processes.json")
    prior = activation.load_action_receipt(resume_path)
    require(prior.get("process_journal_path") == str(source_path), "d648 原journal綁定不符")
    source_identity = activation.capture_file_identity(source_path)
    require(source_identity["sha256"] == _policy(incident["incident_id"]).resume_journal,
            "d648 原程序journal封印漂移")
    source = activation._load_boundary_record(source_path)
    sample = source.get("sampled_at")
    require(source.get("status") == "OBSERVED" and source.get("resample_required") is False
            and type(sample) in (int, float) and math.isfinite(sample) and sample > 0
            and activation.file_identity_matches(source_identity), "d648 原程序觀測不完整")
    require_absent(journal)
    historical = journal.with_name("previous-boot-processes.json")
    require_absent(historical)
    # 先由原函式核action／authority／labels／birth schema，再碰birth分類。
    inherited = activation._inherit_resume_process_lineage(resume, stop, historical, None)
    require(inherited["process_journal_path"] == str(source_path), "d648 血緣來源改變")
    copied = activation._load_boundary_record(historical)
    expected = {"processes": source["processes"], "groups": sorted(set(source["groups"])),
                "seen_labels": list(dict.fromkeys(source["seen_labels"])),
                "active": sorted(set(source["active"])), "resample_required": source["resample_required"]}
    require(all(copied.get(k) == value for k, value in expected.items())
            and copied.get("deadline") == source.get("deadline")
            and activation.file_identity_matches(source_identity)
            and activation.file_identity_matches(resume), "d648 驗證副本或原件改變")
    births = [process["birth"] for process in source["processes"].values()]
    require(all(0 <= usec < 1_000_000 and sec + usec / 1_000_000 <= sample
                for sec, usec in births), "d648 birth晚於原觀測或格式無效")
    if sample >= epoch["boot_epoch"] or any(sec >= epoch["boot_epoch"] for sec, _ in births):
        activation._inherit_resume_process_lineage(resume, stop, journal, None)
        return None
    require(_lineage_epoch(identity, commands, incident["incident_id"]) == epoch, "d648 開機界線漂移")
    return {"epoch": epoch, "resume": dict(resume), "source": source_identity,
            "source_sampled_at": sample, "cohort_sha256": digest(expected),
            "previous_active": source["active"], "process_count": len(source["processes"]),
            "previous_processes": source["processes"], "groups": source["groups"],
            "seen_labels": source["seen_labels"], "live": False}


def _processes(manifest, scratch, commands):
    journal = scratch / "target-processes.json"
    _, identity, _, incident = _read_state(Path(manifest["queue_root"]))
    case = _policy(incident["incident_id"])
    if case.incident == runtime.EB1B_CAPACITY_INCIDENT:
        _eb1b_epoch(Path(manifest["queue_root"]) / "capacity-guard-state.json")
        previous_boot = None
    else:
        stop = activation.load_action_receipt(Path(incident["stop_action_receipt"]["path"]))
        resume = incident["resume_action_receipt"]
        if incident["incident_id"] == runtime.ATTENDED_CAPACITY_INCIDENT:
            resume = _d648_historical_seal(resume)
        elif incident["incident_id"] == FF9_PROOF.incident:
            resume = _ff9_seal(resume)
        previous_boot = _handoff_process_lineage(resume, stop, journal, commands, incident, identity)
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
    if previous_boot is not None:
        require(_lineage_epoch(identity, commands, incident["incident_id"]) == previous_boot["epoch"],
                "d648 現役觀測跨越開機界線")
        overlap = sorted(set(observed["processes"]) & set(previous_boot["previous_processes"]))
        require(all(observed["processes"][pid]["birth"][0] >= previous_boot["epoch"]["boot_epoch"]
                    for pid in overlap), "d648 現役birth未在本次開機")
        previous_boot["current_pid_intersection"] = overlap
        require(activation.file_identity_matches(previous_boot["source"])
                and activation.file_identity_matches(previous_boot["resume"]), "d648 歷史原件在現役觀測中改變")
    return {key: value for key, value in proof.items() if key != "journal"} | {
        "observation": {**observed, "status": "OBSERVED"},
        **({"previous_boot_lineage": previous_boot} if previous_boot is not None else {}),
    }



def _restart_measurement(receipt, manifest, *, complete=True):
    incident_id = receipt["plan"]["guard_stop_authority"]["incident_id"]
    rows = [row for row in receipt["events"] if row["action"] == "restart-capacity-sample"]
    require(rows and rows[0].get("phase") == "before-bootstrap", "缺少同交易啟動前量測")
    baseline_index = receipt["events"].index(rows[0])
    require(not any(row["action"] == "bootstrap" for row in receipt["events"][:baseline_index]),
            "首次基線晚於啟動動作")
    if complete:
        phases = {row.get("phase") for row in rows}
        require({"after-bootstrap:" + label for label in runtime.SERVICE_LABELS} <= phases
                and rows[-1].get("phase") == "finalize", "七服務啟動後量測未齊")
    fields = ("admission_available_bytes", "bytes", "file_count", "rss_bytes", "swap_used_bytes", "service_swap_used_bytes", "disk_total_bytes")
    for row in rows:
        sample = row.get("sample", {})
        require(row.get("outcome") == "READBACK" and row.get("plan_digest") == receipt["plan_digest"]
                and row.get("manifest_digest") == manifest["manifest_digest"]
                and row.get("incident_id") == incident_id
                and all(type(sample.get(key)) is int and sample[key] >= 0 for key in fields)
                and all(sample.get(key) is True for key in ("capacity_available", "rss_available", "swap_available", "service_swap_available")),
                "同交易啟動量測未知或身分不符")
        floor = max(guard.HOST_RESERVE_MIN_BYTES, (sample["disk_total_bytes"] + 9) // 10)
        require(sample["disk_total_bytes"] > 0 and sample["bytes"] <= guard.MAX_BYTES
                and sample["file_count"] <= guard.MAX_FILE_COUNT
                and sample["admission_available_bytes"] - guard.RECOVERY_PROJECTED_RESTART_BYTES >= floor,
                "同交易啟動容量未過線")
    baseline = rows[0]["sample"]
    peak = lambda key: max(max(0, row["sample"][key] - baseline[key]) for row in rows)
    drop = max(max(0, baseline["admission_available_bytes"] - row["sample"]["admission_available_bytes"]) for row in rows)
    measured = max(drop, peak("bytes"))
    require(measured <= guard.RECOVERY_PROJECTED_RESTART_BYTES
            and peak("rss_bytes") <= guard.RECOVERY_RSS_GROWTH_LIMIT_BYTES
            and peak("service_swap_used_bytes") <= guard.RECOVERY_SWAP_GROWTH_LIMIT_BYTES,
            "新啟動量測仍超出原預留")
    return {"samples": rows, "measured_restart_bytes": measured,
            "projected_restart_bytes": guard.RECOVERY_PROJECTED_RESTART_BYTES,
            "rss_growth_bytes": peak("rss_bytes"), "swap_growth_bytes": peak("swap_used_bytes"),
            "service_swap_growth_bytes": peak("service_swap_used_bytes"), "swap_scope": "service_labels"}


def record_restart_sample(request, receipt, manifest, phase):
    """只對本事故沿原交易取樣；重入保留首次基線與全部高水位。"""
    authority = receipt["plan"].get("guard_stop_authority", {})
    if authority.get("incident_id") not in {RESTART_RESERVE_PROOF.incident, JA503_PROOF.incident, EB1B_PROOF.incident, COORDINATOR_PROOF.incident, FF9_PROOF.incident}:
        return None
    prior = [row for row in receipt["events"] if row["action"] == "restart-capacity-sample"]
    require(prior or (phase == "before-bootstrap" and not any(
        row["action"] == "bootstrap" for row in receipt["events"])), "啟動後不得補造基線")
    require(authority == _authority(Path(manifest["queue_root"]) / "capacity-guard-state.json",
                                   _read_state(Path(manifest["queue_root"]))[3]), "啟動量測事故權威漂移")
    sample = guard._snapshot(Path(manifest["queue_root"]), Path(manifest["publisher_state_root"]),
                             Path(manifest["log_root"]), expected_idle_labels=frozenset(runtime.SERVICE_LABELS[:-1]))
    from scripts import pantheon_content_runtime_promotion as promotion
    event = promotion._pg_event(request, receipt, "restart-capacity-sample", phase=phase,
        incident_id=authority["incident_id"], plan_digest=receipt["plan_digest"],
        manifest_digest=manifest["manifest_digest"], sampled_at=time.time(), sample=sample)
    promotion._pg_finish(request, receipt, event)
    return _restart_measurement(receipt, manifest, complete=False)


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
        with _writer_scope(path):
            _, _, snapshot, incident = _read_state(roots["queue_root"])
            require(snapshot["status"] == "PASS" and incident["status"] == "RECOVERED", "已結案收據狀態改變")
            _handoff_matches(incident["attended_recovery"], manifest, binding)
            _sync_closed(path, snapshot, incident)
        return True
    launch = _services(request, commands)
    _require_bootstrapped(receipt, launch)
    if any(service["pids"] for service in launch.values()):
        return False
    with _writer_scope(path), runtime.runtime_shutdown_lease(state, timeout_seconds=5):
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
        case = _policy(incident["incident_id"])
        sample = (_d648_capacity(manifest) if case.terminal_window else
                  guard._snapshot(roots["queue_root"], state, roots["log_root"],
                                  expected_idle_labels=frozenset(runtime.SERVICE_LABELS[:-1])))
        restart_measurement = None
        if case.completed_rollback or case.incident in {runtime.JA503_CAPACITY_INCIDENT, runtime.EB1B_CAPACITY_INCIDENT, runtime.COORDINATOR_CAPACITY_INCIDENT, FF9_PROOF.incident}:
            record_restart_sample(request, receipt, manifest, "finalize")
            restart_measurement = _restart_measurement(receipt, manifest)
            # 容量盤點期間 EX 已排除真工作；在程序證明前重驗原 bootstrap cohort。
            first = _services(request, commands)
            _require_bootstrapped(receipt, first)
            if any(service["pids"] for service in first.values()):
                return False
        require(sample["capacity_available"] and sample["rss_available"] and sample["swap_available"]
                and sample["bytes"] <= guard.MAX_BYTES and sample["file_count"] <= guard.MAX_FILE_COUNT
                and sample["admission_available_bytes"] - guard.RECOVERY_PROJECTED_RESTART_BYTES >= snapshot["stop_floor_bytes"],
                "即時容量或監測不可用")
        with tempfile.TemporaryDirectory(prefix="capacity-observe-", dir=request.transaction_root) as folder:
            scratch = Path(folder)
            old_observation = scratch / "old"
            old_observation.mkdir(mode=0o700)
            previous = {**manifest, "actor_root": incident["owned_roots"]["actor_root"]}
            if case.terminal_window:
                historical_dir = scratch / "incident"
                historical_dir.mkdir(mode=0o700)
                historical_census = _processes(previous, historical_dir, commands)
                previous = activation.load_action_receipt(Path(receipt["plan"]["old_manifest"]["path"]))
                require(previous["manifest_digest"] == D648_OLD_MANIFEST
                        and previous.get("attended_capacity_window") == D648_WINDOW, "已安裝舊世代漂移")
            old_census = _processes(previous, old_observation, commands)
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
        expected_boot = case.boot_epoch
        if case.terminal_window:
            observed = [row for row in receipt["events"] if row["action"] == "d648-old-observed"]
            require(len(observed) == 1 and observed[0]["lease"] == receipt["lease"]
                    and observed[0]["authority_digest"] == promotion._json_digest(before["authority"]),
                    "舊 EX 與本交易封印不符")
            expected_boot = observed[0]["boot_epoch"]
            require(type(expected_boot) is int and expected_boot > 0, "d648 開機身分不明")
        _boot(commands, expected=expected_boot)
        if case.terminal_window or case.incident == FF9_PROOF.incident:
            prior_resume = activation.load_action_receipt(Path(incident["resume_action_receipt"]["path"]))
            historical_lineage = activation._load_boundary_record(Path(prior_resume["process_journal_path"]))
            _epoch_event_evidence(receipt, [census, old_census] + ([historical_census] if case.terminal_window else []),
                                  historical_lineage, incident, expected_boot)
        require(incident["started_epoch"] <= old_census["observation"]["sampled_at"]
                <= census["observation"]["sampled_at"] <= timestamp,
                "重開機和本次程序觀測的時間不符")
        proof = {"status": "VERIFIED", "before": identity, "boot_epoch": expected_boot, "services": last,
                 "process_boundary": census, "previous_process_boundary": old_census,
                 "original_journal_sha256": case.resume_journal, "handoff": binding,
                 "mode": case.mode, "original_digest": case.original}
        if case.incident == runtime.EB1B_CAPACITY_INCIDENT:
            proof["postboot_epoch"] = _eb1b_epoch(path)
        if case.completed_rollback or case.incident in {runtime.JA503_CAPACITY_INCIDENT, runtime.EB1B_CAPACITY_INCIDENT, runtime.COORDINATOR_CAPACITY_INCIDENT, FF9_PROOF.incident}:
            proof["restart_measurement"] = restart_measurement
        if case.terminal_window:
            proof["capacity"] = sample
            proof["incident_process_boundary"] = historical_census
            promotion._pg_event(request, receipt, "d648-current-commit", proof_digest=digest(proof),
                                boot_epoch=expected_boot, lease=receipt["lease"])
            require(activation.file_identity_matches(identity)
                    and _authority(path, incident) == before["authority"], "d648 寫入前 current seal 漂移")
        recovered = {**incident, "status": "RECOVERED", "updated_epoch": timestamp,
                     "recovery_result": case.result, "attended_recovery": proof}
        guard._write_state(path, {**snapshot, **sample, "status": "PASS", "recovery_incident": recovered,
                                 "sampled_epoch": timestamp, "sampled_at": datetime.now().astimezone().isoformat()})
    return True


def _sync_closed(path, snapshot, incident):
    try:
        plan = incident["attended_recovery"]["handoff"]["plan"]
        manifest_path = Path(plan["manifest"]["path"])
        manifest = activation.load_action_receipt(manifest_path)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Preserve("結案同步manifest不可讀") from error
    require(manifest.get("manifest_digest") == plan["manifest_digest"] == runtime._manifest_digest(
                {key: value for key, value in manifest.items() if key != "manifest_digest"}),
            "結案同步manifest摘要不符")
    require(Path(manifest["queue_root"]) / "capacity-guard-state.json" == path, "結案同步queue不符")
    with _closed_history_read(manifest):
        return _sync_closed_current(path, snapshot, incident)


def _sync_closed_current(path, snapshot, incident):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        initial = os.fstat(descriptor)
        with os.fdopen(descriptor, encoding="utf-8", closefd=False) as stream:
            require(json.load(stream) == snapshot, "已結案收據讀回改變")
        runtime._sync_attended_capacity_recovery(path, descriptor, initial, incident)
    finally:
        os.close(descriptor)
