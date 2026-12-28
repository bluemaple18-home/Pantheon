#!/usr/bin/env python3
"""Pantheon 七服務 activation、程序排空與同 generation 復機控制接點。"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import ctypes
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, TypeVar

from scripts import pantheon_content_runtime_manifest as formal_runtime


T = TypeVar("T")
CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]
ACTION_RECEIPT_SCHEMA_VERSION = 1
TERMINAL_SERVICE_STATES = frozenset({"waiting", "not running", "exited"})
LAUNCHCTL_OBJECT_START_PATTERN = re.compile(r"^[^{}]+ (?:=|=>) \{$")
LAUNCHCTL_STATE_FIELD_PATTERN = re.compile(r"^state = ([^\r\n]+)$")
LAUNCHCTL_PATH_FIELD_PATTERN = re.compile(r"^path = ([^\r\n]+)$")
LAUNCHCTL_LAST_EXIT_CODE_FIELD_PATTERN = re.compile(r"^last exit code = (-?[0-9]+)$")
LAUNCHCTL_RUNS_FIELD_PATTERN = re.compile(r"^runs = ([0-9]+)$")
LAUNCHCTL_PID_FIELD_PATTERN = re.compile(r"^pid = ([1-9][0-9]*)$")
OWNED_ROOT_FIELDS = ("actor_root", "queue_root", "publisher_state_root", "log_root")


class RuntimeActivationError(ValueError):
    """activation、程序生命週期或 action receipt 無法被可靠證明。"""


class ProcessBirth(ctypes.Structure):
    """Darwin PROC_PIDTBSDINFO 的程序出生身分。"""

    _fields_ = [
        (name, ctypes.c_uint32)
        for name in (
            "flags",
            "status",
            "xstatus",
            "pid",
            "ppid",
            "uid",
            "gid",
            "ruid",
            "rgid",
            "svuid",
            "svgid",
            "reserved",
        )
    ]
    _fields_ += [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)]
    _fields_ += [
        (name, ctypes.c_uint32)
        for name in ("nfiles", "pgid", "jobc", "tdev", "tpgid")
    ]
    _fields_ += [
        ("nice", ctypes.c_int32),
        ("sec", ctypes.c_uint64),
        ("usec", ctypes.c_uint64),
    ]


def publish_generation_token(
    token_path: Path,
    ready_root: Path,
    manifest: dict[str, Any],
    *,
    correlation_id: str,
) -> dict[str, Any]:
    """七個服務 ack 完整一致時，原子發布單一 generation token。"""
    if not correlation_id or correlation_id.strip() != correlation_id:
        raise RuntimeActivationError("activation correlation id is invalid")
    try:
        activation = formal_runtime.activate_barrier(token_path, ready_root, manifest)
    except formal_runtime.RuntimeManifestError as error:
        raise RuntimeActivationError(str(error)) from error
    return {
        **activation,
        "activation_token": str(token_path),
        "correlation_id": correlation_id,
    }


def validate_token_payload(
    token_path: Path,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    """驗證 token 與當前 manifest generation/identity 完全一致。"""
    if not token_path.is_absolute():
        raise RuntimeActivationError("activation token path is invalid")
    try:
        return formal_runtime.validate_barrier(token_path, manifest)
    except formal_runtime.RuntimeManifestError as error:
        raise RuntimeActivationError(str(error)) from error


def validate_service_before_io(
    token_path: Path,
    manifest: dict[str, Any],
    service_label: str,
    *,
    queue_root: Path,
    state_root: Path,
    actor_root: Path,
    log_root: Path,
) -> dict[str, Any]:
    """在服務第一次 queue/state I/O 前重驗 token 與 runtime identity。"""
    token_receipt = validate_token_payload(token_path, manifest)
    try:
        runtime_receipt = formal_runtime.validate_runtime_tick(
            service_label,
            queue_root=queue_root,
            state_root=state_root,
            actor_root=actor_root,
            log_root=log_root,
        )
    except formal_runtime.RuntimeManifestError as error:
        raise RuntimeActivationError(str(error)) from error
    return {
        "status": "PASS",
        "activation": token_receipt,
        "runtime": runtime_receipt,
    }


def run_after_activation_token(
    token_path: Path,
    manifest: dict[str, Any],
    service_label: str,
    *,
    queue_root: Path,
    state_root: Path,
    actor_root: Path,
    log_root: Path,
    operation: Callable[[], T],
) -> T:
    """共享 lease 涵蓋驗證到 callback 返回；非同步後代須另有繼承／等待證據。"""
    with formal_runtime.runtime_work_lease(state_root):
        validate_service_before_io(
            token_path,
            manifest,
            service_label,
            queue_root=queue_root,
            state_root=state_root,
            actor_root=actor_root,
            log_root=log_root,
        )
        return operation()


def validate_rollback_loaded_identities(
    expected: dict[str, dict[str, Any]],
    actual: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    try:
        return formal_runtime.validate_rollback_identities(expected, actual)
    except formal_runtime.RuntimeManifestError as error:
        raise RuntimeActivationError(str(error)) from error

# maintenance 沿 installer rollback；此處僅提供身分、lease 與原子發布原語。
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys

_MAINTENANCE_FILES = (
    'scripts/install_agy_gemini_coordinator_launchd.sh',
    'scripts/pantheon_runtime_activation.py',
    'scripts/pantheon_content_runtime_manifest.py',
)


def _exact_bytes(path: Path, *, expected_uid: int | None = None) -> bytes:
    owner = os.getuid() if expected_uid is None else expected_uid
    if path.resolve(strict=True) != path:
        raise RuntimeActivationError(f'noncanonical identity: {path}')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_uid != owner or before.st_nlink != 1:
            raise RuntimeActivationError(f'file identity: {path}')
        data = stream.read()
        after = os.fstat(stream.fileno())
    if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise RuntimeActivationError(f'file changed: {path}')
    if path.stat().st_ino != after.st_ino:
        raise RuntimeActivationError(f'file replaced: {path}')
    return data


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_identity(path: Path) -> dict[str, int]:
    value = path.lstat()
    return dict(device=value.st_dev, inode=value.st_ino, uid=value.st_uid,
                mode=stat.S_IMODE(value.st_mode), nlink=value.st_nlink)


def retired_postboot_volume_identity(path: Path) -> dict[str, Any]:
    """讀取本次具名接續的原生卷與開機身分；不回填歷史卷身分。"""
    _require(sys.platform == 'darwin', 'postboot native volume platform unavailable')
    _require(path.resolve(strict=True) == path, 'postboot native volume noncanonical path')
    before = _file_identity(path)
    mount = Path('/System/Volumes/Data')
    reply = subprocess.run(['/usr/sbin/diskutil', 'info', '-plist', str(mount)],
                           capture_output=True, timeout=10)
    _require(reply.returncode == 0 and not reply.stderr, 'postboot native volume UNKNOWN')
    try:
        volume = plistlib.loads(reply.stdout)
    except (ValueError, TypeError, plistlib.InvalidFileException) as error:
        raise RuntimeActivationError('postboot native volume invalid') from error
    _require(isinstance(volume, dict), 'postboot native volume invalid')
    _require(volume.get('MountPoint') == str(mount)
             and volume.get('FilesystemType') == 'apfs'
             and volume.get('APFSSnapshot') is False
             and volume.get('WritableVolume') is True,
             'postboot native volume is not writable original mount')
    boot = subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'],
                          capture_output=True, text=True, timeout=5)
    uuid_pattern = r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'
    volume_uuid = volume.get('VolumeUUID')
    boot_uuid = boot.stdout.strip()
    _require(isinstance(volume_uuid, str) and re.fullmatch(uuid_pattern, volume_uuid)
             and boot.returncode == 0 and not boot.stderr
             and re.fullmatch(uuid_pattern, boot_uuid), 'postboot native UUID UNKNOWN')
    _require(_file_identity(mount)['device'] == before['device']
             and _file_identity(path) == before, 'postboot native volume changed during read')
    return {'device': before['device'], 'volume_uuid': volume_uuid.upper(),
            'boot_uuid': boot_uuid.upper(), 'mount_point': str(mount)}


def retired_postboot_expected_identity(binding: dict, recorded: dict, operand: Path) -> dict:
    """只解析已驗具名接續的歷史預期值；原件與現場原生值不變。"""
    info = binding.get('_checked_postboot')
    if info is None or recorded.get('device') != info['from_device']:
        return recorded
    _require(info.get('kind') == 'edc-postboot-recovery-v1'
             and type(info['from_device']) is int and type(info['device']) is int
             and info['from_device'] != info['device'], 'postboot checked identity invalid')
    root = Path(binding['root']); transaction = Path(binding['transaction_root'])
    claim = root.with_name(root.name + '.retired-' + hashlib.sha256(str(transaction).encode()).hexdigest()[:20])
    exact = {root.parent, transaction.parent / 'runtime-work.lock', Path(binding['manifest_path']),
             *map(Path, binding['controller_locks'])}
    if binding.get('barrier_identity') is not None:
        exact.add(Path(binding['barrier_identity']['path']))
    if binding.get('control') is not None:
        exact.add(Path(binding['control']['path']))
    _require(operand.is_absolute() and '..' not in operand.parts
             and (operand in exact or any(operand.is_relative_to(base) for base in (root, claim, transaction))),
             'postboot identity outside named scope')
    return {**recorded, 'device': info['device']}


def retired_postboot_inventory_equal(binding: dict, observed: dict, recorded: dict) -> bool:
    """對原始兩側逐欄比較；只解析具名接續的預期 device，不產生替代 inventory。"""
    if set(observed) != set(recorded):
        return False
    epoch = binding.get('_checked_postboot')
    if epoch is not None and epoch.get('observation') is not None:
        observation = epoch['observation']
        if (_digest(json.dumps(observed, sort_keys=True, separators=(',', ':')).encode())
                != observation['current_inventory_digest']
                or any(entry['identity']['device'] != epoch['from_device'] for entry in recorded.values())):
            return False
    root = Path(binding['root'])
    for relative, old in recorded.items():
        current = observed[relative]
        if set(current) != set(old):
            return False
        expected_identity = retired_postboot_expected_identity(binding, old['identity'], root / relative)
        if current['identity'] != expected_identity:
            return False
        for key in old:
            if key == 'identity':
                continue
            if key != 'children':
                if current[key] != old[key]:
                    return False
                continue
            if len(current[key]) != len(old[key]):
                return False
            for actual_child, old_child in zip(current[key], old[key]):
                if len(actual_child) != 3 or len(old_child) != 3 or actual_child[0] != old_child[0]:
                    return False
                child = root / relative / os.fsdecode(bytes.fromhex(old_child[0]))
                expected_device = retired_postboot_expected_identity(binding, {'device': old_child[1]}, child)['device']
                if actual_child != [old_child[0], expected_device, old_child[2]]:
                    return False
    return True


def retired_postboot_recovery_authority(binding: dict):
    """原 EDC 的一次身分／Source 後繼；舊資料只讀，當前控制仍由原入口取得。"""
    authority = binding.get('postboot_recovery')
    if authority is None:
        return None, {}
    fields = {'kind', 'predecessor_binding', 'failed_receipt', 'observation', 'nonce', 'target'}
    _require(set(authority) in (fields, fields | {'partial_snapshot'}),
             'postboot recovery fields mismatch')
    _require(authority['kind'] == 'edc-postboot-recovery-v1'
             and isinstance(authority['nonce'], str)
             and re.fullmatch(r'[0-9a-f]{32}', authority['nonce']), 'postboot recovery kind/nonce invalid')
    stamps = {}
    def read(descriptor):
        _require(set(descriptor) == {'path', 'sha256'}, 'postboot descriptor fields mismatch')
        path = Path(descriptor['path']); before = _retired_file_stamp(path)
        raw = _exact_bytes(path)
        _require(_digest(raw) == descriptor['sha256'] and _retired_file_stamp(path) == before,
                 'postboot original descriptor changed')
        stamps[str(path)] = before
        return json.loads(raw)
    previous = read(authority['predecessor_binding'])
    old_go = read(previous['approval'])
    failed = read(authority['failed_receipt'])
    observation = read(authority['observation'])
    _require(old_go.get('authorization_status') == 'AUTHORIZED' and old_go.get('revoked') is False
             and old_go.get('kind') == RETIRED_MAINTENANCE_KIND
             and old_go.get('purpose') == previous.get('purpose') == binding['purpose']
             and old_go.get('operations') == ['preserve-retired-actor', 'recover-retired-actor']
             and all(old_go.get(k) == v for k, v in previous.items()
                     if k not in ('schema_version', 'kind', 'purpose', 'approval')),
             'postboot original approval mismatch')
    mutable = {'source_head', 'source_files', 'operator', 'window', 'approval', 'postboot_recovery'}
    _require({k: v for k, v in binding.items() if k not in mutable and not k.startswith('_')}
             == {k: v for k, v in previous.items() if k not in mutable},
             'postboot original binding changed outside scope')
    target = {k: binding[k] for k in ('source_head', 'source_files')}
    _require(authority['target'] == target
             and binding['source_files']['scripts/pantheon_runtime_fs_authority.py']
                 == previous['source_files']['scripts/pantheon_runtime_fs_authority.py'],
             'postboot target/authority helper mismatch')
    original_target = {k: previous.get(k) for k in
                       ('source_head', 'source_files', 'metadata_policy', 'restore_root_creation')}
    _require('postboot_recovery' not in previous
             and previous.get('creation_recovery', {}).get('kind') == 'edc-native-initialization-recovery-v1'
             and failed.get('kind') == RETIRED_MAINTENANCE_KIND
             and failed.get('status') == 'ARCHIVED' and failed.get('removed_count') == 0
             and failed.get('remove_intent') is None
             and 'executor_postboot_recovery' not in failed
             and failed.get('plan_digest') == failed['plan']['plan_digest']
             and failed['executor_native_initialization']['to'] == original_target,
             'postboot predecessor is not original pristine initialized receipt')
    root = Path(binding['root']); transaction = Path(binding['transaction_root'])
    _require(failed['archive'] == str(transaction / 'retired-complete.tar')
             and failed['transaction_identity']['path'] == str(transaction), 'postboot transaction/archive mismatch')
    expected_fields = {'kind', 'root', 'transaction_root', 'from_device', 'device',
                       'volume_uuid_before', 'volume_uuid', 'boot_uuid', 'mount_point',
                       'original_inventory_digest', 'current_inventory_digest', 'archive_sha256',
                       'failed_receipt_sha256', 'member_count', 'entry_device_changes',
                       'child_device_changes', 'other_changes'}
    _require(set(observation) == expected_fields
             and observation['kind'] == 'edc-postboot-observation-v1'
             and observation['root'] == str(root) and observation['transaction_root'] == str(transaction)
             and observation['volume_uuid_before'] == 'UNKNOWN'
             and all(type(observation[k]) is int for k in
                     ('from_device', 'device', 'member_count', 'entry_device_changes', 'child_device_changes'))
             and observation['from_device'] == previous['root_identity']['device']
             and type(observation['device']) is int
             and observation['device'] != observation['from_device']
             and observation['original_inventory_digest'] == failed['plan']['inventory_digest']
             and re.fullmatch(r'[0-9a-f]{64}', observation['current_inventory_digest'])
             and observation['archive_sha256'] == failed['archive_sha256']
             and observation['failed_receipt_sha256'] == authority['failed_receipt']['sha256']
             and observation['other_changes'] == []
             and observation['member_count'] == failed['plan']['inventory_count']
             and observation['entry_device_changes'] == observation['member_count']
             and observation['child_device_changes'] == observation['member_count'] - 1,
             'postboot observation scope/difference invalid')
    if binding['purpose'] == 'production':
        _require(str(root) == '/Users/mattkuo/Documents/Pantheon-canary-runtime-v8/state/actors/guard-b0cf-edc69e81c449decb'
                 and binding['root_identity']['inode'] == 312315387
                 and previous['source_head'] == 'c8700748cf81dd5148f18f21350cb063dc0c5282'
                 and binding['source_head'] != previous['source_head']
                 and authority['predecessor_binding']['sha256'] == 'ed5e833b57767aed1f19acc3d9273312e3d9d10c199ac839e431359859625cab'
                 and authority['failed_receipt']['sha256'] == '0e8d20b5180f0a133e3b1c737b572c4ddcb50fcc63871b6e0795b025857609b0'
                 and failed['archive_sha256'] == '989baa905851b8ab4489ed6e3720b32fb2a24a9df198f8f3d3f76d90b712122f'
                 and observation['from_device'] == 16777231 and observation['device'] == 16777234
                 and observation['member_count'] == 14536, 'postboot production is only original EDC')
    else:
        fixture = Path(binding['fixture_root'])
        _require(root.is_relative_to(fixture) and transaction.is_relative_to(fixture)
                 and all(Path(d['path']).is_relative_to(fixture) for d in
                         (authority['predecessor_binding'], previous['approval'],
                          authority['failed_receipt'], authority['observation'])), 'postboot fixture escapes fixture')
    native = retired_postboot_volume_identity(transaction)
    _require(all(observation[k] == native[k] for k in ('device', 'volume_uuid', 'boot_uuid', 'mount_point')),
             'postboot native volume/boot changed')
    info = {'kind': authority['kind'], 'from_device': observation['from_device'],
            **native, 'origin': previous, 'failed': failed, 'observation': observation,
            'target': target, 'authority_digest': _digest(json.dumps(authority, sort_keys=True, separators=(',', ':')).encode())}
    if 'partial_snapshot' in authority:
        partial = read(authority['partial_snapshot'])
        reference = {k: partial['inventory'][k] for k in ('path', 'sha256')}
        members = read(reference)
        snapshot = partial['root_snapshot']
        expected = transaction / 'retired-verify'
        _require(snapshot['path'] == str(expected) and snapshot['device'] == native['device']
                 and partial['original_receipt_sha256'] == authority['failed_receipt']['sha256']
                 and partial['inventory']['members'] == len(members) > 0
                 and partial['inventory']['digest'] == _digest(json.dumps(members, sort_keys=True, separators=(',', ':')).encode())
                 and members['']['identity']['inode'] == snapshot['inode']
                 and members['']['identity']['device'] == snapshot['device'],
                 'postboot retained partial reference mismatch')
        birth = failed['verification']['root_creation_witness']['birth']['identity']
        _require((birth['device'], birth['inode']) == (observation['from_device'], snapshot['inode']),
                 'postboot partial is not original initialized root')
        if binding['purpose'] == 'fixture':
            _require(all(Path(d['path']).is_relative_to(Path(binding['fixture_root']))
                         for d in (authority['partial_snapshot'], reference)),
                     'postboot partial reference escapes fixture')
        info.update(partial_snapshot=snapshot, partial_inventory=members)
    return info, stamps


def _require(value: bool, reason: str) -> None:
    if not value:
        raise RuntimeActivationError(reason)


def _head(root: Path) -> str:
    return subprocess.check_output(['/usr/bin/git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()


def maintenance_binding(binding_path: Path) -> tuple[dict, dict, str]:
    raw = _exact_bytes(binding_path)
    binding = json.loads(raw)
    _require(binding.get('schema_version') == 1, 'binding schema mismatch')
    token = _digest(raw)
    source = Path(__file__).resolve().parents[1]
    _require(binding['source_root'] == str(source) and _head(source) == binding['source_head'], 'source HEAD/root mismatch')
    _require(set(binding['source_files']) == set(_MAINTENANCE_FILES), 'source file set mismatch')
    for name, digest in binding['source_files'].items():
        _require(_digest(_exact_bytes(source / name)) == digest, f'source hash mismatch: {name}')
    mp = Path(binding['manifest_path'])
    _require(_digest(_exact_bytes(mp)) == binding['manifest_sha256'], 'manifest hash mismatch')
    manifest = formal_runtime.load_manifest(mp, binding['manifest_digest'])
    _require(manifest['actor_root'] == binding['actor_root'] and manifest.get('actor_head') == binding['actor_head']
             and _head(Path(binding['actor_root'])) == binding['actor_head'], 'actor HEAD/root mismatch')
    stage = Path(binding['stage_path'])
    expected_stage = Path(os.environ['PANTHEON_USER_HOME_DIR']) / 'Library/LaunchAgents/.pantheon-four-lane-stage'
    _require(stage == expected_stage and stage.resolve(strict=True) == stage, 'stage path mismatch')
    required = {'failure-receipt.json', 'manifest-digest', 'generation'}
    for label in formal_runtime.SERVICE_LABELS:
        required.update({f'{label}.plist', f'{label}.previous_loaded', f'backups/{label}.plist'})
    _require(required <= binding['stage_files'].keys(), 'stage binding incomplete')
    for name, digest in binding['stage_files'].items():
        _require(not Path(name).is_absolute() and '..' not in Path(name).parts, 'stage binding path invalid')
        _require(_digest(_exact_bytes(stage / name)) == digest, f'stage {name} hash mismatch')
    _require((stage/'manifest-digest').read_text().strip() == manifest['manifest_digest']
             and (stage/'generation').read_text().strip() == manifest['generation'], 'stage manifest/generation mismatch')
    failure = json.loads(_exact_bytes(stage/'failure-receipt.json'))
    _require(failure.get('status') == 'ROLLBACK_FAILED' and failure.get('stage_identity') == {
        key: manifest[key] for key in ('manifest_digest', 'generation')}, 'failure identity mismatch')
    archive = stage/'normal-rollback-drain.original.json'
    original = _exact_bytes(archive if archive.exists() else stage/'normal-rollback-drain.json')
    _require(_digest(original) == binding['drain_sha256'], 'drain original hash mismatch')
    record = json.loads(original)
    _require(record.get('status') == 'UNKNOWN_OR_FAILED' and isinstance(record.get('processes'), dict)
             and isinstance(record.get('groups'), list), 'drain original status mismatch')
    actual = _exact_bytes(stage/'normal-rollback-drain.json')
    expected = maintenance_journal(original, token)
    _require(actual in (original, expected), 'drain journal binding mismatch')
    barrier = Path(manifest['publisher_state_root']) / f"four-lane-activation-{manifest['generation']}.barrier"
    _require(not os.path.lexists(barrier), 'fence current barrier present')
    previous = stage/'previous-barrier-path'
    if previous.exists():
        _require('previous-barrier-path' in binding['stage_files'], 'stage previous fence unbound')
        prior = Path(previous.read_text().strip())
        _require(prior.is_absolute() and not os.path.lexists(prior), 'fence previous barrier present')
    formal_runtime.aggregate_plist_preflight(manifest, [stage/'backups'/f'{label}.plist' for label in formal_runtime.SERVICE_LABELS], expected_activation_mode='activation-only')
    for label in formal_runtime.SERVICE_LABELS:
        _require((stage/f'{label}.previous_loaded').read_text().strip() == '0', 'stage previous_loaded must be 0')
        backup = _exact_bytes(stage/'backups'/f'{label}.plist')
        plist = plistlib.loads(backup)
        args = plist.get('ProgramArguments', [])
        _require(len(args) > 18 and args[1:4] == ['-m', 'scripts.pantheon_content_runtime_manifest', 'barrier-exec']
                 and args[4:12] == ['--barrier', str(barrier), '--expected-digest', manifest['manifest_digest'],
                    '--manifest', binding['manifest_path'], '--service-label', label]
                 and args[12] == '--ready-root' and args[14] == '--timeout'
                 and args[16:18] == ['--activation-only', '--'], 'stage backup wrapper identity mismatch')
        live = stage.parent/f'{label}.plist'
        _require(_exact_bytes(live) in (backup, _exact_bytes(stage/f'{label}.plist'))
                 and _file_identity(live)['mode'] == 0o600, f'live plist identity mismatch: {label}')
    result = stage/'normal-rollback-reconciliation.json'
    if result.exists():
        _require(_exact_bytes(result) == maintenance_result(binding, token), 'receipt identity mismatch')
        _require(archive.exists() and actual == expected, 'receipt drain readback drift')
        for label in formal_runtime.SERVICE_LABELS:
            _require(_exact_bytes(stage.parent/f'{label}.plist') == _exact_bytes(stage/'backups'/f'{label}.plist'),
                     'receipt live readback drift')
    maintenance_control_identity(binding['control'], binding['purpose'])
    cp = Path(binding['control']['path'])
    _require(binding['purpose'] in ('fixture', 'production'), 'binding purpose invalid')
    if binding['purpose'] == 'fixture':
        _require(cp != Path('/bin/launchctl') and cp != Path('/usr/bin/launchctl')
                 and manifest['identity'].startswith('synthetic-'), 'fixture cannot authorize production')
    return binding, manifest, token


RETIRED_MAINTENANCE_KIND = 'retired-actor-preservation'
RETIRED_MAINTENANCE_CODE = (
    'scripts/pantheon_content_runtime_promotion.py',
    'scripts/pantheon_runtime_fs_authority.py',
    'scripts/pantheon_runtime_activation.py',
)
RETIRED_MAINTENANCE_CALLERS = (
    'legacy-apply', 'legacy-rollback', 'legacy-finalize', 'publisher-guard',
    'restart-retry', 'queued-dispatch', 'other-runtime', 'other-operator',
)


def _retired_file_stamp(path):
    s = path.lstat()
    return (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid, s.st_nlink,
            s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def retired_historical_coverage(binding, observed_head):
    """只承接原生 Owner 具名 6dad 歷史缺口；不替代當前依賴／窗口權威。"""
    scope = binding.get('historical_coverage')
    if scope is None:
        return None
    subject = {'root': '/Users/mattkuo/Documents/Pantheon-canary-runtime-v8/state/actors/article-sidecar-6dadfd72eead-20261124',
               'head': '8e77acf077c15b2d806d868d74becf3818457eab', 'inode': 295014599}
    call = 'call_3e4ca25b93f14b0f95dd7ad16055dfa6'
    _require(scope.get('exception') == '6dad-historical-coverage' and scope.get('subject') == subject
             and scope.get('native_call') == call, 'historical exception is only the named 6dad subject')
    fixture = binding['purpose'] == 'fixture'
    allowed = {'exception', 'subject', 'native_call', 'owner_approval', 'frontier'} | ({'fixture_head'} if fixture else set())
    _require(set(scope) == allowed, 'historical exception scope fields mismatch')
    if fixture:
        _require(Path(binding['root']).is_relative_to(Path(binding['fixture_root']))
                 and observed_head == scope['fixture_head'], 'historical fixture HEAD/root drift')
        evidence_root = Path(binding['fixture_root'])
    else:
        _require(binding['root'] == subject['root'] and observed_head == subject['head']
                 and binding['root_identity']['inode'] == subject['inode'], 'historical exact root/HEAD/inode mismatch')
        evidence_root = Path(binding['source_root']).parents[3]
    stamps = {}
    def read(descriptor):
        path = Path(descriptor['path'])
        if not path.is_absolute():
            path = evidence_root / path
        _require(path.is_relative_to(evidence_root) and path.resolve(strict=True) == path,
                 'historical evidence canonical root mismatch')
        stamp = _retired_file_stamp(path); raw = _exact_bytes(path)
        _require(_digest(raw) == descriptor['sha256'] and _retired_file_stamp(path) == stamp,
                 'historical evidence drift')
        stamps[str(path)] = stamp
        return raw
    owner_raw = read(scope['owner_approval'])
    frontier_raw = read(scope['frontier'])
    if fixture:
        owner = json.loads(owner_raw)
        _require(owner == {'native_call': call, 'subject': subject}, 'historical fixture approval mismatch')
    else:
        _require(scope['owner_approval']['sha256'] == 'b68eef9af15b5b938207d731194b33d35aefe64358488f66ddeeaf80d281f15d'
                 and scope['frontier']['sha256'] == '2083872dc9a38634c8d09d9f7527f7fb8fcb60c80286f3a7b2c677484bfcfb9b',
                 'historical native approval/frontier pin mismatch')
    frontier = json.loads(frontier_raw); rows = frontier.get('records', [])
    _require(frontier.get('candidate') == Path(subject['root']).name and len(rows) == 20
             and len({r['path'] for r in rows}) == 20, 'historical named frontier incomplete')
    for row in rows:
        raw = read(row)
        _require(row.get('candidate_path_reference') is False and row.get('unchanged_from_named_frontier') is True
                 and os.fsencode(Path(subject['root']).name) not in raw and os.fsencode(binding['root']) not in raw,
                 'historical known consumer retains candidate')
    binding['_checked_historical'] = stamps
    return {'historical_coverage': 'OWNER_ACCEPTED_GAP', 'subject': subject,
            'native_call': call, 'frontier': scope['frontier'],
            'unknown_old_recovery': 'MANUAL_RESTORE_AND_OWNER_DECISION',
            'known_frontier_records': 20, 'historical_dependencies_proven_zero': False}


def retired_operator_identity(pid: int | None = None) -> dict:
    """沿原 libproc birth 身分，不以 uid 或 PID 單獨認定 operator。"""
    pid = os.getpid() if pid is None else pid
    _require(type(pid) is int and pid > 1, 'maintenance operator PID invalid')
    value = ProcessBirth()
    library = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    library.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    count = library.proc_pidinfo(pid, 3, 0, ctypes.byref(value), ctypes.sizeof(value))
    _require(count == ctypes.sizeof(value) and value.pid == pid and value.uid == os.getuid(),
             'maintenance operator process/owner UNKNOWN')
    record = {'processes': {}, 'resample_required': False}
    birth = _process_birth_identity(pid, {'ppid': value.ppid, 'pgid': value.pgid}, record)
    _require(birth is not None and not record['resample_required'], 'maintenance operator birth UNKNOWN')
    return {'pid': pid, 'uid': os.getuid(), 'birth': birth}


def retired_creation_profile(binding):
    """只驗本筆go所明列的restore根，不變更Source/archive的metadata profile。"""
    policy=binding.get('restore_root_creation')
    if policy is None:return None
    _require(type(policy) is dict and set(policy)=={'kind','root','transaction_root','restore_root','xattrs_hex'}
             and policy['kind'] in ('restore-root-macl-v1','restore-root-macl-initialization-v1')
             and policy['root']==binding['root']
             and policy['transaction_root']==binding['transaction_root']
             and policy['restore_root']==str(Path(binding['transaction_root'])/'retired-verify'),
             'maintenance creation profile scope invalid')
    attrs=policy['xattrs_hex']
    _require(type(attrs) is dict and 'com.apple.macl' in attrs
             and set(attrs)<={'com.apple.macl','com.apple.provenance'}
             and all(isinstance(v,str) and len(v)%2==0 and re.fullmatch('[0-9a-f]*',v) for v in attrs.values())
             and len(attrs['com.apple.macl'])==144 and sum(len(v) for v in attrs.values())<=131072,
             'maintenance creation profile bytes invalid')
    return policy


_SIXDAD_PROFILE_RECOVERY = 'sixdad-profile-recovery-v1'


def _retired_sixdad_profile_authority(binding, *, material_only=False):
    """僅接6dad已封存的錯profile故障；不改原plan或把它當EDC後繼。"""
    from scripts import pantheon_content_runtime_promotion as promotion
    c = binding['creation_recovery']
    fields = {'kind', 'predecessor_binding', 'predecessor_go', 'failed_receipt',
              'failed_directory', 'failure_stack', 'retained_leaf', 'target'}
    _require(set(c) == fields and c['kind'] == _SIXDAD_PROFILE_RECOVERY
             and not any(k in binding for k in ('adoption', 'postboot_recovery', 'restore_root_creation')),
             'sixdad successor schema/profile invalid')
    stamps = {}
    def read(descriptor):
        _require(type(descriptor) is dict and set(descriptor) == {'path', 'sha256'},
                 'sixdad evidence descriptor invalid')
        path = Path(descriptor['path']); before = _retired_file_stamp(path); raw = _exact_bytes(path)
        _require(_digest(raw) == descriptor['sha256'] and _retired_file_stamp(path) == before
                 and stat.S_IMODE(path.stat().st_mode) == 0o600,
                 'sixdad original evidence changed')
        if binding['purpose'] == 'fixture':
            _require(path.resolve(strict=True).is_relative_to(Path(binding['fixture_root'])),
                     'sixdad fixture evidence escapes fixture')
        stamps[str(path)] = before
        return raw
    previous = json.loads(read(c['predecessor_binding']))
    old_go = json.loads(read(c['predecessor_go']))
    _require(c['predecessor_go'] == previous['approval']
             and previous['kind'] == binding['kind']
             and previous['purpose'] == binding['purpose']
             and not any(k in previous for k in ('adoption', 'creation_recovery', 'postboot_recovery'))
             and previous.get('restore_root_creation', {}).get('kind') == 'restore-root-macl-initialization-v1',
             'sixdad predecessor is not original profile failure')
    retired_creation_profile(previous)
    mutable = {'source_head', 'source_files', 'operator', 'window', 'approval',
               'creation_recovery', 'restore_root_creation'}
    _require({k: v for k, v in binding.items() if k not in mutable and not k.startswith('_checked_')}
             == {k: v for k, v in previous.items() if k not in mutable}
             and binding['source_files']['scripts/pantheon_runtime_fs_authority.py']
             == previous['source_files']['scripts/pantheon_runtime_fs_authority.py'],
             'sixdad original control/policy/fs drift')
    target = {k: binding.get(k) for k in ('source_head', 'source_files', 'metadata_policy', 'restore_root_creation')}
    _require(c['target'] == target and target['restore_root_creation'] is None,
             'sixdad fixed generic successor mismatch')
    go = None if material_only else json.loads(read(binding['approval']))
    signed = [(old_go, previous)] + ([] if material_only else [(go, binding)])
    for payload, original in signed:
        _require(payload.get('authorization_status') == 'AUTHORIZED' and payload.get('revoked') is False
                 and payload.get('kind') == original['kind'] and payload.get('purpose') == original['purpose']
                 and payload.get('operations') == ['preserve-retired-actor', 'recover-retired-actor']
                 and all(payload.get(k) == v for k, v in original.items()
                         if k not in ('schema_version', 'kind', 'purpose', 'approval')
                         and not k.startswith('_checked_')),
                 'sixdad predecessor/target go mismatch')
    if not material_only:
        _require(go.get('creation_recovery_operations')
                 == ['retain-failed-pending-root', 'one-sixdad-generic-successor'],
                 'sixdad native recovery scope missing')
    failed = json.loads(read(c['failed_receipt'])); snapshot = json.loads(read(c['failed_directory']))
    _require(b'native initialization attributes or namespace drift' in read(c['failure_stack']),
             'sixdad original failure stack missing')
    plan = failed.get('plan', {})
    _require(failed.get('kind') == RETIRED_MAINTENANCE_KIND and failed.get('status') == 'ARCHIVED'
             and failed.get('removed_count') == 0 and failed.get('remove_intent') is None
             and failed.get('remove_event', {}).get('outcome') != 'INTENT'
             and failed.get('verification_cleanup') == {'removed_count': 0, 'remove_intent': None}
             and not any(k in failed for k in ('executor_adoption', 'executor_creation_recovery',
                                               'executor_native_initialization', 'executor_postboot_recovery'))
             and plan.get('binding') == promotion._rp_immutable(previous)
             and failed.get('plan_digest') == plan.get('plan_digest')
             and promotion._json_digest({k: v for k, v in plan.items() if k not in ('peak', 'plan_digest')})
             == failed['plan_digest'], 'sixdad original pristine plan/receipt mismatch')
    transaction = Path(binding['transaction_root'])
    _require(failed.get('archive') == str(transaction / 'retired-complete.tar')
             and failed['transaction_identity']['path'] == str(transaction),
             'sixdad original transaction/archive mismatch')
    v = failed.get('verification', {}); pending = v.get('pending_directory', {})
    _require(set(v) == {'directory_pins', 'links', 'regular_done', 'current', 'intent', 'pending_directory'}
             and {k: value for k, value in v.items() if k != 'pending_directory'}
             == {'directory_pins': '', 'links': [], 'regular_done': 0, 'current': None,
                 'intent': {'operation': 'mkdir', 'relative': ''}}
             and set(pending) == {'relative', 'identity', 'parent', 'leaf', 'native_initialization'},
             'sixdad pending birth shape invalid')
    initial = pending['native_initialization']
    birth = {k: value for k, value in pending.items() if k != 'native_initialization'}
    _require(initial == {'kind': 'first-fd-attrs-v1', 'birth': birth,
                         'profile': previous['restore_root_creation'], 'state': 'INTENT'}
             and birth['relative'] == '' and birth['leaf'] == 'retired-verify'
             and all(birth['parent'][k] == failed['transaction_identity'][k] for k in ('device', 'inode')),
             'sixdad original native intent drift')
    expected_fields = {'path', 'device', 'inode', 'mode', 'uid', 'gid', 'mtime_ns',
                       'ctime_ns', 'flags', 'names', 'xattrs_hex'}
    _require(set(snapshot) == expected_fields and snapshot['path'] == str(transaction / 'retired-verify')
             and snapshot['names'] == [] and snapshot['mode'] == stat.S_IFDIR | 0o700
             and snapshot['uid'] == os.getuid() and snapshot['flags'] == 0
             and all(snapshot[k] == birth['identity'][k] for k in ('device', 'inode', 'mode', 'ctime_ns'))
             and type(snapshot['xattrs_hex']) is dict
             and set(snapshot['xattrs_hex']) <= {'com.apple.provenance'}
             and all(isinstance(value, str) and len(value) % 2 == 0
                     and re.fullmatch('[0-9a-f]*', value) is not None
                     for value in snapshot['xattrs_hex'].values())
             and c['retained_leaf'] == 'retired-verify.unowned-' + c['failed_receipt']['sha256'][:20],
             'sixdad exact empty snapshot/scope invalid')
    if binding['purpose'] == 'production':
        _require(binding['root'] == '/Users/mattkuo/Documents/Pantheon-canary-runtime-v8/state/actors/article-sidecar-6dadfd72eead-20261124'
                 and binding['root_identity']['inode'] == 295014599
                 and str(transaction) == '/Users/mattkuo/Documents/Pantheon-canary-runtime-v8/state/retired-preservation-6dad-bed49cd9b8684911defd716cb058c553'
                 and c['failed_receipt']['sha256'] == 'a4319bf3b6339096c54883de1cc1a5431a56a343df4f57924249809232106f17'
                 and failed['archive_sha256'] == '78e37a4569e87d2bf4a7595faf9b62e1d0867888c73a3e864f0475023b9cfa36'
                 and plan['inventory_digest'] == 'd36f3cc9334b15a18b76e2a0e4164eaea266c9d41ac5b3fe9f5f042d22afa654',
                 'sixdad successor is only the named original transaction')
        if not material_only:
            event = go.get('native_owner_event', {})
            _require(go.get('origin') == 'native-owner-interaction' and event != old_go.get('native_owner_event')
                     and all(event.get(k) for k in ('thread_id', 'event_id'))
                     and re.fullmatch('[0-9a-f]{64}', event.get('owner_message_sha256', '')) is not None,
                     'sixdad recovery needs distinct native Owner scope')
    elif not material_only:
        _require(go.get('origin') == 'fixture', 'sixdad fixture cannot authorize production')
    # 原根進入claim或已回收後仍可驗明；由原封定capsule證明generic並未忽略MACL。
    request = promotion._RetiredControllerRequest(transaction, Path(previous['manifest_path']),
                                                  retired_identity_binding=previous)
    with promotion._rp_owned_capsule(request, failed) as stream:
        inventory = promotion._rp_capsule_inventory(stream, plan['inventory_digest'])
    _require('com.apple.macl' not in inventory['']['metadata']['xattrs'],
             'sixdad generic source contains MACL')
    return {'predecessor': previous, 'predecessor_info': None, 'failed': failed,
            'snapshot': snapshot, 'target': target, 'origin': previous,
            'authorization_checked': not material_only}, stamps


def retired_creation_recovery_authority(binding):
    """只接原 EDC 的兩個具名故障邊界；不授保留根刪除權或任意後繼。"""
    if binding.get('postboot_recovery') is not None:
        epoch = binding.get('_checked_postboot')
        epoch_stamps = binding.get('_checked_postboot_stamps')
        if epoch is None:
            epoch, epoch_stamps = retired_postboot_recovery_authority(binding)
        legacy, stamps = retired_creation_recovery_authority(epoch['origin'])
        return legacy, {**stamps, **(epoch_stamps or {})}
    c=binding.get('creation_recovery')
    if c is None:return None,{}
    if type(c) is dict and c.get('kind') == _SIXDAD_PROFILE_RECOVERY:
        return _retired_sixdad_profile_authority(binding)
    _require(type(c) is dict and set(c)=={'kind','predecessor_binding','predecessor_go','failed_receipt',
             'failed_directory','failure_stack','retained_leaf','target'}
             and c['kind'] in ('edc-creation-recovery-v1','edc-native-initialization-recovery-v1'),
             'maintenance creation recovery schema invalid')
    initializing=c['kind']=='edc-native-initialization-recovery-v1'
    stamps={}
    def raw_read(d):
        _require(type(d) is dict and set(d)=={'path','sha256'},'maintenance creation evidence descriptor invalid')
        path=Path(d['path']);stamp=_retired_file_stamp(path);raw=_exact_bytes(path)
        _require(_digest(raw)==d['sha256'] and _retired_file_stamp(path)==stamp
                 and stat.S_IMODE(path.stat().st_mode)==0o600,'maintenance creation evidence drift')
        if binding['purpose']=='fixture':
            _require(path.resolve(strict=True).is_relative_to(Path(binding['fixture_root'])),
                     'fixture creation evidence escapes fixture')
        stamps[str(path)]=stamp;return raw
    predecessor=json.loads(raw_read(c['predecessor_binding']))
    old_go=json.loads(raw_read(c['predecessor_go']))
    _require(c['predecessor_go']['sha256']==predecessor['approval']['sha256']
             and old_go.get('authorization_status')=='AUTHORIZED' and old_go.get('revoked') is False
             and old_go.get('kind')==predecessor['kind'] and old_go.get('purpose')==binding['purpose']
             and old_go.get('operations')==['preserve-retired-actor','recover-retired-actor']
             and all(old_go.get(k)==v for k,v in predecessor.items() if k not in ('schema_version','kind','purpose','approval')),
             'maintenance creation predecessor go/binding mismatch')
    if initializing:
        _require(predecessor.get('creation_recovery',{}).get('kind')=='edc-creation-recovery-v1'
                 and predecessor.get('restore_root_creation',{}).get('kind')=='restore-root-macl-v1',
                 'maintenance initialization requires original creation predecessor')
        prior,origin_stamps=retired_creation_recovery_authority(predecessor)
        origin=prior['origin']
    else:
        _require('creation_recovery' not in predecessor and 'restore_root_creation' not in predecessor,
                 'maintenance creation second successor refused')
        origin,origin_stamps=retired_adoption_origin(predecessor)
    stamps.update(origin_stamps)
    _require(origin is not None,'maintenance creation requires original EDC adoption')
    mutable={'source_head','source_files','operator','window','approval','creation_recovery','restore_root_creation'}
    _require({k:v for k,v in binding.items() if k not in mutable and not k.startswith('_checked_')}
             == {k:v for k,v in predecessor.items() if k not in mutable},
             'maintenance creation original control/policy drift')
    _require(binding['source_files']['scripts/pantheon_runtime_fs_authority.py']
             == predecessor['source_files']['scripts/pantheon_runtime_fs_authority.py'],
             'maintenance creation fs authority changed')
    profile=retired_creation_profile(binding)
    target={'source_head':binding['source_head'],'source_files':binding['source_files'],
            'metadata_policy':binding.get('metadata_policy'),'restore_root_creation':profile}
    _require(profile is not None and c['target']==target,'maintenance creation fixed successor mismatch')
    go=json.loads(raw_read(binding['approval']))
    _require(go.get('authorization_status')=='AUTHORIZED' and go.get('revoked') is False
             and go.get('kind')==binding['kind'] and go.get('purpose')==binding['purpose']
             and all(go.get(k)==v for k,v in binding.items() if k not in ('schema_version','kind','purpose','approval') and not k.startswith('_checked_'))
             and go.get('creation_recovery_operations')==(
                 ['retain-failed-pending-root','one-f964-initialization-successor'] if initializing
                 else ['retain-unknown-empty-root','one-c003-successor'])
             and go.get('operations')==['preserve-retired-actor','recover-retired-actor'],
             'maintenance creation native scope missing')
    if binding['purpose']=='production':
        if initializing:
            _require(predecessor['source_head']=='f96403bbde01193e7ef50dfea0f265907ed7c6c8'
                     and binding['source_head']!=predecessor['source_head']
                     and c['predecessor_binding']['sha256']=='a96e14ed18c5fae1fa8487bb4bf5c3896dcc0c0f347b85ebcd624508a38dafec'
                     and c['predecessor_go']['sha256']=='fbc55ee25db6b75e2245708d59ce96c8086ffdeb600fcc743223ea9d477b6bc6'
                     and c['failed_receipt']['sha256']=='a720d0c3d4b4ec297b7794d07f7c301449bfeb3260a10922119e645984bd5524'
                     and c['failed_directory']['sha256']=='c3b1c4eb09fb9f2da650e372f16d6d538f1cd77b23d093f0f133641216864323',
                     'maintenance initialization is only original f964 EDC failure')
        else:_require(predecessor['source_head']=='c003365fb761f59d47abebc5ed4565b5e0609077'
                 and binding['source_head']!=predecessor['source_head']
                 and c['predecessor_binding']['sha256']=='c209d87841d567b827756a5d37aaa9a7504cb691df3242aa025a4e26bc3606fa'
                 and c['predecessor_go']['sha256']=='7481e250937667e831588ff788afc46a1823076811129a379b0ab77bc54306cd'
                 and c['failed_receipt']['sha256']=='7280cc741c3b10606abb50ac78ad8c21e074939da2a6ed72ec7e1183fa8a6f09'
                 and c['failed_directory']['sha256']=='123c077960b40ed1c7be91a3b5b19223638794d52313706516b09258d700dc68',
                 'maintenance creation is only original c003 EDC failure')
        event=go.get('native_owner_event',{})
        _require(go.get('origin')=='native-owner-interaction' and event!=old_go.get('native_owner_event')
                 and all(isinstance(event.get(k),str) and event[k] for k in ('thread_id','event_id'))
                 and re.fullmatch('[0-9a-f]{64}',event.get('owner_message_sha256','')) is not None,
                 'maintenance creation needs distinct native Owner scope')
    else:_require(go.get('origin')=='fixture','fixture creation cannot authorize production')
    failed=json.loads(raw_read(c['failed_receipt']));snapshot=json.loads(raw_read(c['failed_directory']))
    stack=raw_read(c['failure_stack'])
    _require((b'retired restore readback not held fd' if initializing else b'retired unknown xattr/ACL') in stack,
             'maintenance original creation failure stack missing')
    v=failed.get('verification',{})
    _require(failed.get('kind')=='retired-actor-preservation' and failed.get('status')=='ARCHIVED'
             and failed.get('removed_count')==0 and failed.get('remove_intent') is None
             and failed.get('remove_event',{}).get('outcome')!='INTENT',
             'maintenance creation failed receipt not pristine ARCHIVED')
    if initializing:
        previous=prior['failed']
        _require(failed.get('executor_creation_recovery')=={
                    'kind':'edc-creation-recovery-v1',
                    'authority_digest':_digest(json.dumps(predecessor['creation_recovery'],sort_keys=True,separators=(',',':')).encode()),
                    'previous_to':previous['executor_adoption']['to'],'to':prior['target']}
                 and all(failed.get(k)==previous.get(k) for k in (
                     'plan','plan_digest','archive_sha256','executor_adoption','transaction_identity'))
                 and 'executor_native_initialization' not in failed
                 and set(v)=={'intent','directory_pins','links','regular_done','current','pending_directory'}
                 and {k:value for k,value in v.items() if k!='pending_directory'}=={
                     'intent':{'relative':'','operation':'mkdir'},'directory_pins':'','links':[],
                     'regular_done':0,'current':None},
                 'maintenance initialization failed receipt chain/shape invalid')
        birth=v['pending_directory']
        _require(set(birth)=={'relative','identity','parent','leaf'}
                 and birth['relative']=='' and birth['leaf']=='retired-verify'
                 and all(birth['identity'][k]==snapshot[k] for k in ('device','inode','mode'))
                 and all(birth['parent'][k]==failed['transaction_identity'][k] for k in ('device','inode'))
                 and profile['kind']=='restore-root-macl-initialization-v1'
                 and {k:value for k,value in profile.items() if k!='kind'}
                     =={k:value for k,value in predecessor['restore_root_creation'].items() if k!='kind'},
                 'maintenance initialization pending birth/profile drift')
    else:_require(
             failed.get('executor_adoption',{}).get('to')=={
                 'source_head':predecessor['source_head'],'source_files':predecessor['source_files'],
                 'metadata_policy':predecessor.get('metadata_policy')}
             and not any(k in failed for k in ('executor_creation_recovery',))
             and set(v)=={'intent','directory_pins','links','regular_done','current'}
             and v=={'intent':{'relative':'','operation':'mkdir'},'directory_pins':'','links':[],
                      'regular_done':0,'current':None},'maintenance creation failed receipt shape invalid')
    _require(snapshot['path']==str(Path(binding['transaction_root'])/'retired-verify')
             and snapshot['names']==[] and snapshot['mode']==stat.S_IFDIR|0o700
             and snapshot['uid']==os.getuid() and snapshot['flags']==0
             and set(snapshot['xattrs_hex'])<={'com.apple.macl','com.apple.provenance'}
             and len(bytes.fromhex(snapshot['xattrs_hex']['com.apple.macl']))==72
             and c['retained_leaf']=='retired-verify.unowned-'+c['failed_receipt']['sha256'][:20],
             'maintenance unknown root exact snapshot/scope invalid')
    # 只沿本次完整驗證的回傳值傳遞；checkpoint 仍逐項核對合併後的證據 stamps。
    return {'predecessor':predecessor,'predecessor_info':prior if initializing else None,
            'failed':failed,'snapshot':snapshot,'target':target,'origin':origin},stamps


def retired_adoption_origin(binding):
    """原sealed binding＋go逐欄錨定；歷史窗口只作原件，不復活其操作權限。"""
    a = binding.get('adoption')
    if a is None:
        return None, {}
    _require(set(a) == {'kind', 'origin_binding', 'plan_digest', 'inventory_digest', 'archive_sha256',
                        'to_source_head', 'to_source_files', 'metadata_policy_digest'}
             and a['kind'] == 'edc-fixed-executor-v1', 'maintenance adoption schema invalid')
    _require(binding.get('metadata_policy') is not None, 'maintenance adoption policy missing')
    _require(a['to_source_head'] == binding['source_head'] and a['to_source_files'] == binding['source_files']
             and a['metadata_policy_digest'] == _digest(json.dumps(binding.get('metadata_policy'), sort_keys=True,
                  separators=(',', ':')).encode()), 'maintenance adoption target mismatch')
    stamps = {}
    def read(descriptor):
        p = Path(descriptor['path']); stamp = _retired_file_stamp(p); raw = _exact_bytes(p)
        _require(_digest(raw) == descriptor['sha256'] and _retired_file_stamp(p) == stamp
                 and stat.S_IMODE(p.stat().st_mode) == 0o600, 'maintenance adoption origin drift')
        stamps[str(p)] = stamp
        return json.loads(raw)
    old = read(a['origin_binding']); old_go = read(old['approval'])
    _require(old.get('kind') == RETIRED_MAINTENANCE_KIND and old.get('purpose') == binding['purpose']
             and old_go.get('kind') == old['kind'] and old_go.get('purpose') == old['purpose']
             and old_go.get('authorization_status') == 'AUTHORIZED' and old_go.get('revoked') is False,
             'maintenance adoption original approval invalid')
    _require(old_go.get('operations') == ['preserve-retired-actor', 'recover-retired-actor']
             and old_go.get('dispatch_closed') == {n:'NOT_AUTHORIZED_DURING_WINDOW' for n in RETIRED_MAINTENANCE_CALLERS}
             and all(old_go.get(k) == [] for k in ('pending_requests','other_operators','other_runtimes')),
             'maintenance original go operation/caller scope invalid')
    _require(all(old_go.get(k) == v for k, v in old.items() if k not in ('schema_version','kind','purpose','approval')),
             'maintenance adoption original go/binding mismatch')
    if binding['purpose'] == 'production':
        _require(binding['source_head'] != old['source_head'], 'production adoption must pin the new reviewed head')
        _require(a['origin_binding']['sha256'] == '97f73bcaa3c5e2d7313a52cec8ee9ee331475d410cd974a2b841360a735398ee'
                 and old['root'] == '/Users/mattkuo/Documents/Pantheon-canary-runtime-v8/state/actors/guard-b0cf-edc69e81c449decb'
                 and old['root_identity']['inode'] == 312315387, 'maintenance adoption is only original EDC')
    else:
        _require(Path(a['origin_binding']['path']).is_relative_to(Path(binding['fixture_root']))
                 and Path(old['approval']['path']).is_relative_to(Path(binding['fixture_root'])), 'fixture adoption escapes fixture')
    mutable = {'source_head','source_files','metadata_policy','adoption','window','operator','approval'}
    # 不以兩邊一起洗pin冒充原installed/control/manifest/依賴；未知欄位也逐欄鎖住。
    _require({k:v for k,v in binding.items() if k not in mutable and not k.startswith('_checked_')}
             == {k:v for k,v in old.items() if k not in mutable}, 'maintenance adoption original control field drift')
    _require(old['source_files'].get('scripts/pantheon_runtime_fs_authority.py')
             == binding['source_files'].get('scripts/pantheon_runtime_fs_authority.py'), 'maintenance adoption authority helper changed')
    return old, stamps


def retired_maintenance_window_limit(binding: dict, go: dict) -> int:
    """只承接本次上線優先指示的具名有界時間；普通維護仍為600秒。"""
    limit = go.get('maintenance_window_seconds', 600)
    _require(type(limit) is int and 600 <= limit <= 3600, 'maintenance time budget invalid')
    if limit == 600:
        return limit
    event = go.get('native_time_event')
    if binding['purpose'] == 'production':
        subjects = {
            '/Users/mattkuo/Documents/Pantheon-canary-runtime-v8/state/actors/guard-b0cf-edc69e81c449decb': 312315387,
            '/Users/mattkuo/Documents/Pantheon-canary-runtime-v8/state/actors/article-sidecar-6dadfd72eead-20261124': 295014599,
        }
        _require(subjects.get(binding['root']) == binding['root_identity']['inode']
                 and event == {'thread_id': '01a23a82-7b2c-7611-b82f-af562e46f3e6',
                               'event_id': '01a241b5-32a3-7952-8967-81ae90414e51',
                               'owner_message_sha256': 'e644d67fd0643dc5e3bfb9e9a2d71a26ba90d0e57259d0e8e47d5ff67266e3c9'},
                 'maintenance time exception is only named Owner scope')
    else:
        _require(go.get('origin') == 'fixture' and event == {'origin': 'fixture'},
                 'fixture maintenance time scope missing')
    return limit


def retired_maintenance_binding(binding_path: Path, expected_digest: str, *, recovering=False):
    """新操作的唯讀接點；不接受舊 rollback binding，也不改普通服務准入。

    expected_digest 是原生 Owner go／Mainline 交付的固定 binding 身分；fixture
    的 go 只能用於隔離合成根。原生批准的真實性仍由值守 operator 的交付負責。
    """
    binding_stamp = _retired_file_stamp(binding_path)
    raw = _exact_bytes(binding_path)
    _require(re.fullmatch(r'[0-9a-f]{64}', expected_digest or '') is not None
             and _digest(raw) == expected_digest, 'maintenance binding digest mismatch')
    b = json.loads(raw)
    _require(not any(k.startswith('_') for k in b), 'maintenance raw binding contains reserved cache fields')
    _require(b.get('kind') == RETIRED_MAINTENANCE_KIND and b.get('schema_version') == 1,
             'maintenance kind mismatch')
    _require(stat.S_IMODE(binding_path.stat().st_mode) == 0o600, 'maintenance binding not private')
    purpose = b.get('purpose')
    _require(purpose in ('fixture', 'production'), 'maintenance purpose invalid')
    source = Path(__file__).resolve().parents[1]
    _require(b['source_root'] == str(source) and _head(source) == b['source_head'],
             'maintenance source HEAD/root drift')
    _require(set(b['source_files']) == set(RETIRED_MAINTENANCE_CODE), 'maintenance code set mismatch')
    code_stamps = {}
    for name, digest in b['source_files'].items():
        code_stamps[name] = _retired_file_stamp(source / name)
        _require(_digest(_exact_bytes(source / name)) == digest
                 and _retired_file_stamp(source / name) == code_stamps[name], f'maintenance code drift: {name}')
    approval_stamp = _retired_file_stamp(Path(b['approval']['path']))
    approval_raw = _exact_bytes(Path(b['approval']['path']))
    _require(_digest(approval_raw) == b['approval']['sha256'], 'maintenance Owner go changed')
    go = json.loads(approval_raw)
    _require(go.get('kind') == RETIRED_MAINTENANCE_KIND and go.get('purpose') == purpose
             and go.get('authorization_status') == 'AUTHORIZED' and go.get('revoked') is False,
             'maintenance Owner go scope/revoked mismatch')
    expected = {key: value for key, value in b.items() if key not in ('schema_version', 'kind', 'purpose', 'approval')}
    _require(all(go.get(key) == value for key, value in expected.items()), 'maintenance Owner go binding mismatch')
    _require(go.get('operations') == ['preserve-retired-actor', 'recover-retired-actor'],
             'maintenance operation scope mismatch')
    import time
    window = b['window']
    now = time.time()
    _require(isinstance(window.get('nonce'), str) and len(window['nonce']) >= 16
             and all(type(window.get(k)) in (int, float) for k in ('start', 'expires'))
             and window['start'] <= now < window['expires']
             and 0 < window['expires'] - window['start'] <= retired_maintenance_window_limit(b, go), 'maintenance window expired/invalid')
    _require(go.get('dispatch_closed') == {name: 'NOT_AUTHORIZED_DURING_WINDOW'
                                         for name in RETIRED_MAINTENANCE_CALLERS},
             'maintenance parallel legal caller not closed')
    _require(go.get('pending_requests') == [] and go.get('other_operators') == []
             and go.get('other_runtimes') == [], 'maintenance pending/parallel consumer')
    _require(b['operator'] == retired_operator_identity(b['operator']['pid']), 'maintenance operator drift')
    if purpose == 'production':
        event = go.get('native_owner_event', {})
        _require(go.get('origin') == 'native-owner-interaction'
                 and all(isinstance(event.get(k), str) and event[k] for k in ('thread_id', 'event_id'))
                 and re.fullmatch(r'[0-9a-f]{64}', event.get('owner_message_sha256', '')) is not None,
                 'maintenance native Owner go missing')
    else:
        _require(go.get('origin') == 'fixture', 'fixture cannot authorize production')
    epoch, epoch_stamps = retired_postboot_recovery_authority(b)
    if epoch is not None:
        _require(purpose != 'production' or go.get('native_owner_event', {}).get('event_id')
                 == '01a24165-7d54-7220-b20d-ed13b182cecb', 'postboot native Owner scope missing')
        b['_checked_postboot'] = epoch
        b['_checked_postboot_stamps'] = epoch_stamps
    mp = Path(b['manifest_path'])
    _require(_digest(_exact_bytes(mp)) == b['manifest_sha256'], 'maintenance manifest changed')
    manifest = formal_runtime.load_manifest(mp, b['manifest_digest'])
    root = Path(b['root'])
    parent = root.parent
    parent_now = _file_identity(parent)
    expected_parent = retired_postboot_expected_identity(b, b['parent_identity'], parent)
    _require(parent.resolve(strict=True) == parent
             and all(parent_now[k] == expected_parent[k] for k in parent_now if k != 'nlink')
             and (parent_now['nlink'] == b['parent_identity']['nlink'] or
                  (recovering and not os.path.lexists(root)
                   and parent_now['nlink'] == b['parent_identity']['nlink'] - 1)),
             'maintenance canonical parent drift')
    if not recovering or os.path.lexists(root):
        _require(root.resolve(strict=True) == root and _file_identity(root) == retired_postboot_expected_identity(b, b['root_identity'], root),
                 'maintenance exact root identity drift')
    actor = Path(manifest['actor_root'])
    _require(root != actor and root not in actor.parents and actor not in root.parents,
             'maintenance installed actor overlap')
    for path in (Path(b['transaction_root']), Path(manifest['publisher_state_root'])):
        _require(path.resolve(strict=True) == path and path.stat().st_uid == os.getuid(),
                 'maintenance controller root invalid')
        lock = path / '.publisher-guard-controller.lock'
        _require(_file_identity(lock) == retired_postboot_expected_identity(b, b['controller_locks'][str(lock)], lock)
                 and not lock.is_symlink(), 'maintenance controller lock changed/missing')
    _require(stat.S_IMODE(Path(b['transaction_root']).stat().st_mode) == 0o700,
             'maintenance transaction not private')
    _require(retired_postboot_expected_identity(b, b['lease'], Path(manifest['publisher_state_root']) / 'runtime-work.lock') == _file_identity(Path(manifest['publisher_state_root']) / 'runtime-work.lock'),
             'maintenance lease changed/missing')
    _require(set(b['installed']) == set(formal_runtime.SERVICE_LABELS), 'maintenance installed set incomplete')
    for label, descriptor in b['installed'].items():
        path = Path(descriptor['path'])
        body = _exact_bytes(path)
        _require(_digest(body) == descriptor['sha256'], 'maintenance installed plist drift')
        plist = plistlib.loads(body)
        _require(plist.get('Label') == label and plist.get('WorkingDirectory') == str(actor),
                 'maintenance installed actor/label mismatch')
    formal_runtime.aggregate_plist_preflight(manifest, [Path(x['path']) for x in b['installed'].values()],
                                           expected_activation_mode='normal')
    barrier = Path(manifest['publisher_state_root']) / f"four-lane-activation-{manifest['generation']}.barrier"
    _require(b['barrier'] == str(barrier), 'maintenance barrier path mismatch')
    barrier_stamp = None
    if 'barrier_identity' in b:
        seal = b['barrier_identity']
        _require(valid_file_identity_record(seal) and seal['path'] == str(barrier),
                 'maintenance barrier seal path/identity invalid')
        barrier_stamp = _retired_file_stamp(barrier)
        _require(capture_file_identity(barrier) == retired_postboot_expected_identity(b, seal, barrier), 'maintenance sealed barrier drift')
        formal_runtime.validate_barrier(barrier, manifest)
        _require(_retired_file_stamp(barrier) == barrier_stamp, 'maintenance barrier changed during validation')
    else:
        _require(not os.path.lexists(barrier), 'maintenance barrier not fenced')
    maintenance_control_identity(b['control'], purpose, identity_binding=b)
    if purpose == 'fixture':
        sandbox = Path(b['fixture_root'])
        _require(sandbox.resolve(strict=True) == sandbox and manifest['identity'].startswith('synthetic-')
                 and root.is_relative_to(sandbox)
                 and all(Path(manifest[k]).is_relative_to(sandbox) for k in OWNED_ROOT_FIELDS)
                 and Path(b['transaction_root']).is_relative_to(sandbox), 'fixture root cannot authorize production')
    # 只作本次呼叫的唯讀 cache，原 go/binding bytes 不新增欄位。
    _require(_retired_file_stamp(binding_path) == binding_stamp
             and _retired_file_stamp(Path(b['approval']['path'])) == approval_stamp, 'maintenance authority changed while reading')
    retired_creation_profile(b)
    recovery,recovery_stamps=retired_creation_recovery_authority(b)
    if recovery is None:
        origin,origin_stamps=retired_adoption_origin(b)
    else:
        origin,origin_stamps=recovery['origin'],recovery_stamps
        b['_checked_creation_info']=recovery
    if origin is not None:
        b['_checked_adoption'] = origin_stamps
    b['_checked_code'] = code_stamps
    b['_checked_binding'] = (str(binding_path), expected_digest, binding_stamp)
    b['_checked_approval'] = approval_stamp
    if barrier_stamp is not None:
        _require(_retired_file_stamp(barrier) == barrier_stamp, 'maintenance barrier changed while reading authority')
        b['_checked_barrier'] = barrier_stamp
    return b, manifest, _digest(raw)


def retired_maintenance_control(binding, manifest, fd, *, operand: Path):
    """同原控制面＋當前 candidate cwd/fd 排空；不賦予新 operator 權限。"""
    maintenance_control(binding, manifest, fd)
    _require(binding['operator'] == retired_operator_identity(binding['operator']['pid']),
             'maintenance operator identity changed')
    if not os.path.lexists(operand):
        return
    result = subprocess.run(['/usr/sbin/lsof', '-nP', '-Fpcn', '+D', str(operand)],
                            capture_output=True, text=True, timeout=10)
    _require(result.returncode in (0, 1) and not result.stderr, 'maintenance cwd/fd observation UNKNOWN')
    pids = {int(line[1:]) for line in result.stdout.splitlines() if line.startswith('p') and line[1:].isdigit()}
    _require(pids <= {os.getpid(), binding['operator']['pid']}, 'maintenance other consumer cwd/fd active')


def retired_maintenance_resources(binding, reference=None):
    """沿原 guard 的 fresh RSS／swap 感測與限值；UNKNOWN 不等於零。"""
    import resource
    from scripts import pantheon_content_capacity_guard as guard
    def run(argv):
        command = list(argv)
        if command[0] == 'launchctl':
            command[0] = binding['control']['path']
        elif command[0] == 'sysctl':
            command[0] = '/usr/sbin/sysctl'
        elif command[0] == 'ps':
            command[0] = '/bin/ps'
        elif command[0] == '/usr/bin/vmmap':
            pass
        else:
            raise RuntimeActivationError('maintenance telemetry command outside original guard')
        return subprocess.run(command, capture_output=True, text=True, timeout=5)
    rss = guard._service_rss_bytes(runner=run)
    swap = guard._swap_used_bytes(runner=run)
    for name, sample in (('RSS', rss), ('swap', swap)):
        _require(sample.get('available') is True and type(sample.get('value')) is int
                 and sample['value'] >= 0 and sample.get('error') is None,
                 f'maintenance {name} telemetry UNKNOWN')
    _require(rss['value'] == 0, 'maintenance RSS indicates an active service')
    controller_swap = guard._process_swap_bytes(os.getpid(), run)
    _require(controller_swap.get('available') is True, 'maintenance controller swap UNKNOWN')
    own = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    _require(type(own) is int and own > 0, 'maintenance controller RSS UNKNOWN')
    limits = {'rss_growth_bytes': guard.RECOVERY_RSS_GROWTH_LIMIT_BYTES,
              'swap_growth_bytes': guard.RECOVERY_SWAP_GROWTH_LIMIT_BYTES}
    if reference is not None:
        _require(own - reference['controller_rss_bytes'] <= limits['rss_growth_bytes']
                 and controller_swap['value'] - reference['controller_swap']['value'] <= limits['swap_growth_bytes'],
                 'maintenance RSS/swap growth stop-loss')
    return {'rss': rss, 'swap': swap, 'controller_swap': controller_swap, 'controller_rss_bytes': own,
            'limits': limits, 'purpose': binding['purpose']}


def _retired_checkpoint_path(telemetry_cache, *parts):
    """單次preserve只重用Path物件；不保存檔案查值，滿128項安全重建。"""
    if telemetry_cache is None:
        return Path(*parts)
    paths = telemetry_cache.setdefault('_retired_paths', {})
    if parts not in paths:
        if len(paths) >= 128:
            paths.clear()
        paths[parts] = Path(*parts)
    return paths[parts]


def retired_maintenance_checkpoint(path, digest, binding, manifest, fd, *, resources=None, telemetry_cache=None):
    """每個 fd 副作用前核值守、撤銷與 lease；全量控制面另於各階段核。"""
    barrier = _retired_checkpoint_path(telemetry_cache, binding['barrier'])
    if 'barrier_identity' in binding:
        if '_checked_barrier' in binding:
            _require(_retired_file_stamp(barrier) == binding['_checked_barrier'], 'maintenance barrier changed during window')
        else:
            _require(capture_file_identity(barrier) == binding['barrier_identity'], 'maintenance sealed barrier drift')
            formal_runtime.validate_barrier(barrier, manifest)
    else:
        _require(not os.path.lexists(barrier), 'maintenance barrier appeared during window')
    if '_checked_binding' in binding:
        checked_path, checked_digest, checked_stamp = binding['_checked_binding']
        _require(str(path) == checked_path and digest == checked_digest and _retired_file_stamp(path) == checked_stamp,
                 'maintenance binding changed during window')
        _require(_retired_file_stamp(_retired_checkpoint_path(telemetry_cache, binding['approval']['path'])) == binding['_checked_approval'],
                 'maintenance Owner go revoked/changed during window')
    else:
        _require(_digest(_exact_bytes(path)) == digest, 'maintenance binding changed during window')
        _require(_digest(_exact_bytes(_retired_checkpoint_path(telemetry_cache, binding['approval']['path']))) == binding['approval']['sha256'],
                 'maintenance Owner go revoked/changed during window')
    source = _retired_checkpoint_path(telemetry_cache, binding['source_root'])
    for evidence, stamp in binding.get('_checked_dependencies', {}).items():
        _require(_retired_file_stamp(_retired_checkpoint_path(telemetry_cache, evidence)) == stamp, 'maintenance dependency evidence changed')
    for evidence, stamp in binding.get('_checked_adoption', {}).items():
        _require(_retired_file_stamp(_retired_checkpoint_path(telemetry_cache, evidence)) == stamp, 'maintenance original adoption evidence changed')
    for evidence, stamp in binding.get('_checked_historical', {}).items():
        _require(_retired_file_stamp(_retired_checkpoint_path(telemetry_cache, evidence)) == stamp, 'historical evidence changed during window')
    for name, code_digest in binding['source_files'].items():
        code_path = source / name if telemetry_cache is None else _retired_checkpoint_path(telemetry_cache, binding['source_root'], name)
        if '_checked_code' in binding:
            actual = _retired_file_stamp(code_path)
            _require(actual == binding['_checked_code'][name], 'maintenance code changed during window')
        else:
            _require(_digest(_exact_bytes(code_path)) == code_digest, 'maintenance code changed during window')
    import time
    _require(binding['window']['start'] <= time.time() < binding['window']['expires'], 'maintenance window expired')
    identity = binding['operator']
    record = {'processes': {str(identity['pid']): {'birth': identity['birth']}}, 'resample_required': False}
    _require(_process_birth_identity(identity['pid'], {}, record) == identity['birth']
             and not record['resample_required'], 'maintenance operator left/reused')
    maintenance_lease(binding, manifest, fd)
    import resource
    if resources is not None:
        _require(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - resources['controller_rss_bytes']
                 <= resources['limits']['rss_growth_bytes'], 'maintenance controller RSS growth stop-loss')
    now = time.monotonic()
    if telemetry_cache is None or now - telemetry_cache.get('at', -float('inf')) >= 1:
        sample = retired_maintenance_resources(binding, resources)
        sample['sampled_monotonic'] = now
        if telemetry_cache is not None:
            telemetry_cache.update(at=now, sample=sample)
        return sample
    return telemetry_cache['sample']


def maintenance_control_identity(control: dict, purpose: str, *, identity_binding=None) -> None:
    """系統 controller 僅允許 canonical /bin/launchctl、root owner；evidence owner 不變。"""
    path = Path(control['path'])
    if purpose == 'production':
        _require(path == Path('/bin/launchctl') and control['uid'] == 0, 'control identity must be root /bin/launchctl')
        owner = 0
    else:
        _require(purpose == 'fixture' and path not in (Path('/bin/launchctl'), Path('/usr/bin/launchctl')),
                 'control identity fixture path invalid')
        owner = os.getuid()
    expected = control if identity_binding is None else retired_postboot_expected_identity(identity_binding, control, path)
    _require(shutil.which('launchctl') == str(path)
             and _digest(_exact_bytes(path, expected_uid=owner)) == control['sha256']
             and _file_identity(path) == {key: expected[key] for key in _file_identity(path)},
             'control identity mismatch')


def maintenance_reconciled(binding: dict, token: str) -> None:
    """直接 helper 也不能越過原 UNKNOWN 的 archive/journal 邊界。"""
    stage = Path(binding['stage_path'])
    archive = stage/'normal-rollback-drain.original.json'
    _require(archive.exists(), 'reconciled archive/journal required')
    original = _exact_bytes(archive)
    _require(_digest(original) == binding['drain_sha256']
             and _exact_bytes(stage/'normal-rollback-drain.json') == maintenance_journal(original, token),
             'reconciled archive/journal required')


def maintenance_journal(original: bytes, token: str) -> bytes:
    value = json.loads(original)
    value.pop('deadline', None)
    value.pop('error', None)
    value.update(status='DRAINED', active=[], resample_required=False, reconciliation_binding=token, original_sha256=_digest(original))
    return (json.dumps(value, sort_keys=True) + '\n').encode()


def maintenance_result(binding: dict, token: str) -> bytes:
    return (json.dumps(dict(status='ROLLBACK_COMPLETE_FENCED', binding_sha256=token,
        original_sha256=binding['drain_sha256'], source_head=binding['source_head'], actor_head=binding['actor_head'],
        manifest_digest=binding['manifest_digest'], stage_path=binding['stage_path'],
        bootout='NOT_SENT', containment='PREREQUISITE_DISABLED_UNLOADED'), sort_keys=True)+'\n').encode()


def maintenance_lease(binding: dict, manifest: dict, fd: int) -> None:
    path = Path(manifest['publisher_state_root'])/'runtime-work.lock'
    formal_runtime._verify_work_lease(fd, path)
    _require(_file_identity(path) == retired_postboot_expected_identity(binding, binding['lease'], path), 'lease inode/control identity mismatch')
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise RuntimeActivationError('lease BUSY') from error
    formal_runtime._verify_work_lease(fd, path)


def maintenance_control(binding: dict, manifest: dict, fd: int) -> None:
    domain = f'gui/{os.getuid()}'
    def run(*args):
        maintenance_lease(binding, manifest, fd)
        reply = subprocess.run([binding['control']['path'], *args], capture_output=True, text=True, timeout=5, pass_fds=(fd,))
        maintenance_lease(binding, manifest, fd)
        return reply
    disabled = run('print-disabled', domain)
    _require(disabled.returncode == 0, 'disabled readback UNKNOWN')
    for label in formal_runtime.SERVICE_LABELS:
        marker = f'"{label}"'
        lines = [line for line in disabled.stdout.splitlines() if marker in line]
        _require(len(lines) == 1, f'disabled identity drift: {label}')
        match = re.fullmatch(
            r'\s*"' + re.escape(label) + r'"\s*=>\s*(true|false|enabled|disabled)\s*',
            lines[0],
        )
        _require(match is not None and match.group(1) in ('true', 'disabled'),
                 f'disabled identity drift: {label}')
        reply = run('print', f'{domain}/{label}')
        _require(reply.returncode in (3, 113), f'loaded/UNKNOWN service: {label}: {reply.returncode}')


def maintenance_atomic(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + f'.tmp.{os.getpid()}')
    try:
        with temporary.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def maintenance_publish_journal(binding: dict, token: str, fd: int, manifest: dict) -> None:
    stage = Path(binding['stage_path'])
    archive = stage/'normal-rollback-drain.original.json'
    path = stage/'normal-rollback-drain.json'
    original = _exact_bytes(archive if archive.exists() else path)
    _require(_digest(original) == binding['drain_sha256'], 'drain archive mismatch')
    maintenance_lease(binding, manifest, fd)
    if not archive.exists():
        maintenance_atomic(archive, original)
    desired = maintenance_journal(original, token)
    if _exact_bytes(path) != desired:
        maintenance_atomic(path, desired)
    maintenance_lease(binding, manifest, fd)


def _maintenance_main(argv: Sequence[str] | None = None) -> int:
    mode, path, *arguments = sys.argv[1:] if argv is None else argv
    bp = Path(path)
    binding, manifest, token = maintenance_binding(bp)
    if mode in ('restore', 'finish'):
        maintenance_reconciled(binding, token)
    if mode == 'run':
        fd = os.open(Path(manifest['publisher_state_root'])/'runtime-work.lock', os.O_RDWR | os.O_NOFOLLOW)
        try:
            maintenance_lease(binding, manifest, fd)
            env = {**os.environ, 'PANTHEON_MAINTENANCE_LEASE_FD': str(fd)}
            child = subprocess.run(['/bin/bash', str(Path(binding['source_root'])/_MAINTENANCE_FILES[0]),
                '--reconcile-normal-rollback-held', str(bp)], env=env, pass_fds=(fd,))
            maintenance_lease(binding, manifest, fd)
            return child.returncode
        finally:
            # 不 LOCK_UN：控制 child 意外超過 parent lifetime 時仍持 exclusion。
            os.close(fd)
    fd = int(os.environ['PANTHEON_MAINTENANCE_LEASE_FD'])
    maintenance_lease(binding, manifest, fd)
    maintenance_control(binding, manifest, fd)
    stage = Path(binding['stage_path'])
    if mode == 'prepare':
        values = dict(STAGE_DIR=str(stage), RUNTIME_MANIFEST_FILE=binding['manifest_path'],
            ACTIVATION_BARRIER=str(Path(manifest['publisher_state_root'])/f"four-lane-activation-{manifest['generation']}.barrier"))
        for key, value in values.items():
            print(key+'='+shlex.quote(value))
        print('LABELS=('+' '.join(shlex.quote(x) for x in formal_runtime.SERVICE_LABELS)+')')
        print('TARGET_PLISTS=('+' '.join(shlex.quote(str(stage.parent/f'{x}.plist')) for x in formal_runtime.SERVICE_LABELS)+')')
    elif mode == 'restore':
        label, = arguments
        _require(label in formal_runtime.SERVICE_LABELS, 'restore label identity mismatch')
        target = stage.parent/f'{label}.plist'
        desired = _exact_bytes(stage/'backups'/f'{label}.plist')
        if _exact_bytes(target) != desired:
            maintenance_atomic(target, desired)
        maintenance_lease(binding, manifest, fd)
    elif mode == 'finish':
        for label in formal_runtime.SERVICE_LABELS:
            _require(_exact_bytes(stage.parent/f'{label}.plist') == _exact_bytes(stage/'backups'/f'{label}.plist'), 'restore readback mismatch')
        receipt = stage/'normal-rollback-reconciliation.json'
        desired = maintenance_result(binding, token)
        if receipt.exists():
            _require(_exact_bytes(receipt) == desired, 'receipt identity mismatch')
            print('IDLE')
        else:
            maintenance_atomic(receipt, desired)
            print('ROLLBACK_COMPLETE_FENCED')
    else:
        raise RuntimeActivationError('unknown maintenance helper')
    maintenance_lease(binding, manifest, fd)
    return 0



def parse_launchctl_service_identity(
    output: str,
    *,
    expected_target: str,
) -> dict[str, list[Any]] | None:
    """只解析 launchctl root service object；nested coalition 欄位不得混入。"""
    depth = 0
    root_started = False
    root_closed = False
    fields: dict[str, list[Any]] = {
        "states": [],
        "paths": [],
        "last_exit_codes": [],
        "runs": [],
        "pids": [],
    }
    patterns: tuple[tuple[str, re.Pattern[str], Callable[[str], Any]], ...] = (
        ("states", LAUNCHCTL_STATE_FIELD_PATTERN, str),
        ("paths", LAUNCHCTL_PATH_FIELD_PATTERN, str),
        ("last_exit_codes", LAUNCHCTL_LAST_EXIT_CODE_FIELD_PATTERN, int),
        ("runs", LAUNCHCTL_RUNS_FIELD_PATTERN, int),
        ("pids", LAUNCHCTL_PID_FIELD_PATTERN, int),
    )
    for raw_line in output.splitlines():
        if not raw_line.strip():
            continue
        if not root_started:
            if raw_line != f"{expected_target} = {{":
                return None
            root_started = True
            depth = 1
            continue
        line = raw_line.strip()
        if root_closed:
            return None
        if line == "}":
            depth -= 1
            if depth < 0:
                return None
            if depth == 0:
                root_closed = True
            continue
        if LAUNCHCTL_OBJECT_START_PATTERN.fullmatch(line) is not None:
            depth += 1
            continue
        if "{" in line or "}" in line:
            return None
        if depth == 1:
            for field, pattern, converter in patterns:
                match = pattern.fullmatch(line)
                if match is not None:
                    fields[field].append(converter(match.group(1)))
    if not root_started or not root_closed or depth != 0:
        return None
    return fields


def observe_launchctl_service(
    label: str,
    plist_path: Path | None,
    *,
    runner: CommandRunner,
    domain: str | None = None,
) -> dict[str, Any]:
    """讀取單一 label 的 exact live identity；不可解析時回 UNKNOWN。"""
    selected_domain = domain or f"gui/{os.getuid()}"
    target = f"{selected_domain}/{label}"
    try:
        result = runner(["launchctl", "print", target])
    except OSError as error:
        return {
            "label": label,
            "target": target,
            "topology": "UNKNOWN",
            "returncode": None,
            "error": f"{type(error).__name__}: {error}",
            "identity": None,
        }
    if result.returncode in {3, 113}:
        return {
            "label": label,
            "target": target,
            "topology": "ABSENT",
            "returncode": result.returncode,
            "identity": None,
        }
    identity = (
        parse_launchctl_service_identity(result.stdout, expected_target=target)
        if result.returncode == 0
        else None
    )
    expected_path = None if plist_path is None else str(plist_path)
    valid = (
        identity is not None
        and len(identity["states"]) == 1
        and len(identity["paths"]) == 1
        and len(identity["runs"]) == 1
        and len(identity["last_exit_codes"]) <= 1
        and len(identity["pids"]) <= 1
        and (expected_path is None or identity["paths"] == [expected_path])
    )
    return {
        "label": label,
        "target": target,
        "topology": "LOADED" if valid else "UNKNOWN",
        "returncode": result.returncode,
        "identity": identity,
    }


def verify_services_absent(
    labels: Sequence[str],
    *,
    runner: CommandRunner,
    domain: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """逐 label 證明 launchd absence；任一 UNKNOWN/LOADED 即失敗。"""
    observations: dict[str, Any] = {}
    for label in labels:
        observation = observe_launchctl_service(
            label,
            None,
            runner=runner,
            domain=domain,
        )
        observations[label] = observation
        if observation["topology"] != "ABSENT":
            return False, observations
    return True, observations



def read_disabled_service_labels(
    labels: Sequence[str],
    *,
    runner: CommandRunner,
    domain: str | None = None,
) -> frozenset[str]:
    """精確解析 launchctl print-disabled；任何不完整輸出皆 UNKNOWN。"""
    selected_domain = domain or f"gui/{os.getuid()}"
    try:
        result = runner(["launchctl", "print-disabled", selected_domain])
    except OSError as error:
        raise RuntimeActivationError("launchctl print-disabled outcome is unknown") from error
    if result.returncode != 0:
        raise RuntimeActivationError(
            f"launchctl print-disabled failed: {result.returncode}"
        )
    rows = [line for line in result.stdout.splitlines() if line.strip()]
    if not rows or rows[0].strip() != "disabled services = {" or rows[-1].strip() != "}":
        raise RuntimeActivationError("launchctl print-disabled grammar is invalid")
    allowed = set(labels)
    disabled: set[str] = set()
    pattern = re.compile(r'^\s*"([^"]+)"\s*=>\s*(true|false|enabled|disabled),?\s*$')
    for line in rows[1:-1]:
        match = pattern.fullmatch(line)
        if match is None:
            raise RuntimeActivationError("launchctl print-disabled grammar is invalid")
        if match.group(2) in {"true", "disabled"} and match.group(1) in allowed:
            disabled.add(match.group(1))
    return frozenset(disabled)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW,
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _is_private_file(path: Path) -> bool:
    try:
        metadata = path.stat()
    except OSError:
        return False
    return (
        path.is_file()
        and not path.is_symlink()
        and path.resolve(strict=True) == path
        and metadata.st_uid == os.getuid()
        and metadata.st_nlink == 1
        and stat.S_IMODE(metadata.st_mode) == 0o600
    )


def capture_file_identity(
    path: Path,
    *,
    require_private: bool = True,
) -> dict[str, Any]:
    """以 no-follow FD 綁定 path、inode 與 bytes；authority 可要求 owner-private。"""
    if not path.is_absolute():
        raise RuntimeActivationError("authority file path is not absolute")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise RuntimeActivationError("authority file is unavailable") from error
    try:
        held = os.fstat(descriptor)
        current = path.lstat()
        if (
            not stat.S_ISREG(held.st_mode)
            or not stat.S_ISREG(current.st_mode)
            or current.st_uid != os.getuid()
            or current.st_nlink != 1
            or (require_private and stat.S_IMODE(current.st_mode) != 0o600)
            or (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino)
        ):
            raise RuntimeActivationError("authority file identity is invalid")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(descriptor)
        current_after = path.lstat()
        if (
            (held.st_dev, held.st_ino, held.st_size, held.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or (after.st_dev, after.st_ino)
            != (current_after.st_dev, current_after.st_ino)
            or current_after.st_uid != os.getuid()
            or current_after.st_nlink != 1
            or (require_private and stat.S_IMODE(current_after.st_mode) != 0o600)
        ):
            raise RuntimeActivationError("authority file changed during read")
        return {
            "path": str(path),
            "device": after.st_dev,
            "inode": after.st_ino,
            "size": after.st_size,
            "mtime_ns": after.st_mtime_ns,
            "sha256": digest.hexdigest(),
        }
    finally:
        os.close(descriptor)


def valid_file_identity_record(value: object) -> bool:
    """驗證 action authority 使用的 immutable file identity schema。"""
    if not isinstance(value, dict):
        return False
    path = value.get("path")
    return (
        isinstance(path, str)
        and Path(path).is_absolute()
        and type(value.get("device")) is int
        and type(value.get("inode")) is int
        and type(value.get("size")) is int
        and type(value.get("mtime_ns")) is int
        and formal_runtime.SHA256_PATTERN.fullmatch(
            str(value.get("sha256", ""))
        )
        is not None
    )


def file_identity_matches(
    expected: object,
    *,
    require_private: bool = True,
) -> bool:
    """重新開啟 exact path，確認 path/inode/content/owner/mode 未漂移。"""
    if not valid_file_identity_record(expected):
        return False
    assert isinstance(expected, dict)
    try:
        return (
            capture_file_identity(
                Path(str(expected["path"])),
                require_private=require_private,
            )
            == expected
        )
    except RuntimeActivationError:
        return False


def _write_private_json(path: Path, payload: Mapping[str, Any], *, checkpoint=None) -> None:
    """file fsync → replace → parent fsync → exact readback。"""
    if not path.is_absolute():
        raise RuntimeActivationError("action receipt path must be absolute")
    check = checkpoint or (lambda: None)
    check()
    if checkpoint is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        _require(path.parent.is_dir(), 'maintenance receipt parent missing')
    check()
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
    )
    temporary = Path(temporary_name)
    temporary_identity = os.fstat(descriptor)
    try:
        check()
        os.fchmod(descriptor, 0o600)
        encoded = (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        offset = 0
        while offset < len(encoded):
            check()
            written = os.write(descriptor, encoded[offset:])
            if written <= 0:
                raise OSError("action receipt write made no progress")
            offset += written
        check(); os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        check()
        if checkpoint is not None:
            actual = temporary.lstat()
            _require((actual.st_dev, actual.st_ino) == (temporary_identity.st_dev, temporary_identity.st_ino),
                     'maintenance receipt temporary inode drift')
        os.replace(temporary, path)
        check(); _fsync_directory(path.parent)
        try:
            readback = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise OSError("action receipt readback failed") from error
        if readback != dict(payload) or not _is_private_file(path):
            raise OSError("action receipt durable readback mismatch")
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if checkpoint is None:
            temporary.unlink(missing_ok=True)
        elif os.path.lexists(temporary):
            current = temporary.lstat()
            if (current.st_dev, current.st_ino) == (temporary_identity.st_dev, temporary_identity.st_ino):
                temporary.unlink()


def load_action_receipt(path: Path) -> dict[str, Any]:
    """讀取 private action receipt；不接受 symlink、寬鬆權限或非 object。"""
    if not path.is_absolute() or not _is_private_file(path):
        raise RuntimeActivationError("action receipt identity is invalid")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeActivationError("action receipt is unreadable") from error
    if not isinstance(payload, dict):
        raise RuntimeActivationError("action receipt must be an object")
    return payload


def _validate_owned_roots(owned_roots: Mapping[str, object]) -> tuple[str, ...]:
    if set(owned_roots) != set(OWNED_ROOT_FIELDS):
        raise RuntimeActivationError("runtime owned roots are incomplete")
    roots: list[str] = []
    for field in OWNED_ROOT_FIELDS:
        value = owned_roots[field]
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise RuntimeActivationError(f"runtime owned root is invalid: {field}")
        roots.append(str(Path(value).resolve(strict=True)))
    return tuple(roots)


def _load_boundary_record(path: Path, *, maintenance: bool = False) -> dict[str, Any]:
    if not path.exists():
        return {
            "schema_version": 1,
            "processes": {},
            "groups": [],
            "seen_labels": [],
            "resample_required": False,
        }
    payload = json.loads(_exact_bytes(path)) if maintenance else load_action_receipt(path)
    if not isinstance(payload, dict):
        raise RuntimeActivationError("process boundary journal is invalid")
    if maintenance:
        # 僅 bound maintenance 接受 upstream 舊 journal 的缺省 metadata；不發布此投影。
        payload.setdefault("schema_version", 1)
        payload.setdefault("resample_required", False)
    if (
        payload.get("schema_version") != 1
        or not isinstance(payload.get("processes"), dict)
        or not isinstance(payload.get("groups"), list)
        or not isinstance(payload.get("seen_labels"), list)
        or not isinstance(payload.get("resample_required"), bool)
    ):
        raise RuntimeActivationError("process boundary journal is invalid")
    return payload


def _process_birth_identity(
    pid: int,
    row: Mapping[str, Any],
    record: dict[str, Any],
) -> list[int] | None:
    """以 libproc birth identity 關閉 PID reuse／ps→identity race。"""
    value = ProcessBirth()
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    library.proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    ctypes.set_errno(0)
    count = library.proc_pidinfo(
        pid,
        3,
        0,
        ctypes.byref(value),
        ctypes.sizeof(value),
    )
    error_number = ctypes.get_errno()
    previous = record["processes"].get(str(pid))
    if count != ctypes.sizeof(value):
        if error_number == errno.ESRCH:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                if not previous:
                    record["processes"][str(pid)] = {"birth": None, **dict(row)}
                record["resample_required"] = True
                return None
            except OSError as probe_error:
                raise RuntimeActivationError(
                    "process identity UNKNOWN: "
                    f"{pid}: bytes={count}, errno={error_number}, "
                    f"confirmation_errno={probe_error.errno}"
                ) from probe_error
            # ESRCH 與 kill0 可在退出、尚未回收時同時成立；只進入原有界重取樣。
            # 未取得 birth 不得提升 lineage／seen_labels，持續不明仍由原 deadline 拒絕。
            record["_birth_pending"] = True
            if not previous:
                record["processes"][str(pid)] = {"birth": None, **dict(row)}
            record["resample_required"] = True
            return None
        raise RuntimeActivationError(
            f"process identity UNKNOWN: {pid}: bytes={count}, errno={error_number}"
        )
    birth = [int(value.sec), int(value.usec)]
    if value.pid != pid or not value.sec:
        raise RuntimeActivationError(f"process identity UNKNOWN: {pid}")
    if previous and previous.get("birth") != birth:
        raise RuntimeActivationError(f"PID reuse: {pid}")
    if not previous and (
        value.ppid != int(row["ppid"]) or value.pgid != int(row["pgid"])
    ):
        raise RuntimeActivationError(f"unobserved process ancestry UNKNOWN: {pid}")
    return birth


def run_process_boundary(
    *,
    journal_path: Path,
    timeout_seconds: float,
    domain: str,
    owned_roots: Mapping[str, object],
    mode: str,
    arguments: Sequence[str],
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """唯一 process identity／descendant／orphan boundary；UNKNOWN 一律 fail closed。"""
    if (
        not journal_path.is_absolute()
        or not 0 < timeout_seconds <= 300
        or not domain.startswith("gui/")
        or mode not in {"observe", "drain", "control", "absent", "reconcile"}
    ):
        raise RuntimeActivationError("process boundary arguments are invalid")
    roots = _validate_owned_roots(owned_roots)
    labels_or_control = [str(value) for value in arguments]
    if not labels_or_control:
        raise RuntimeActivationError("process boundary arguments are empty")
    maintenance = None
    if mode == "reconcile":
        try:
            binding_path = Path(os.environ["PANTHEON_MAINTENANCE_BINDING"])
            maintenance_fd = int(os.environ["PANTHEON_MAINTENANCE_LEASE_FD"])
        except (KeyError, ValueError) as error:
            raise RuntimeActivationError("maintenance binding/lease is required") from error
        binding, manifest, token = maintenance_binding(binding_path)
        _require(
            journal_path == Path(binding["stage_path"]) / "normal-rollback-drain.json"
            and domain == f"gui/{os.getuid()}"
            and labels_or_control == list(formal_runtime.SERVICE_LABELS)
            and roots == _validate_owned_roots({field: manifest[field] for field in OWNED_ROOT_FIELDS}),
            "maintenance observer binding mismatch",
        )
        maintenance_lease(binding, manifest, maintenance_fd)
        maintenance_control(binding, manifest, maintenance_fd)
        maintenance = (binding, manifest, token, maintenance_fd)
    record = _load_boundary_record(journal_path, maintenance=maintenance is not None)
    if record.get("status") == "UNKNOWN_OR_FAILED" and maintenance is None:
        raise RuntimeActivationError(
            "prior process evidence is unresolved: " + str(record.get("error", "unknown"))
        )
    now = time.monotonic()
    if mode == "drain" and "deadline" not in record:
        record["deadline"] = now + timeout_seconds
        _write_private_json(journal_path, record)
    deadline = now + timeout_seconds if maintenance else float(record.get("deadline", now + timeout_seconds))

    provisional: dict[str, dict[str, Any]] = {}
    provisional_groups: set[int] = set()
    live_seeds: list[int] = []
    fenced = False

    def save(*, failed: bool = False) -> None:
        # maintenance 保留原 UNKNOWN/archive bytes；唯一發布點是既有原語。
        if maintenance is None and (not fenced or failed):
            _write_private_json(journal_path, record)

    def remaining() -> float:
        value = deadline - time.monotonic()
        if value <= 0:
            raise RuntimeActivationError("process drain deadline exceeded")
        return min(value, 5.0)

    def command(argv: list[str]) -> subprocess.CompletedProcess[str]:
        try:
            if maintenance:
                binding, manifest, _token, fd = maintenance
                maintenance_lease(binding, manifest, fd)
            if runner is not None:
                result = runner(argv)
            else:
                result = subprocess.run(
                    argv, check=False, capture_output=True, text=True,
                    timeout=remaining(), pass_fds=(fd,) if maintenance else (),
                )
            if maintenance:
                maintenance_lease(binding, manifest, fd)
            return result
        except subprocess.TimeoutExpired as error:
            raise RuntimeActivationError(
                f"command outcome UNKNOWN: {argv[:2]}"
            ) from error

    def services() -> dict[str, tuple[int | None, str]]:
        result: dict[str, tuple[int | None, str]] = {}
        for label in labels_or_control:
            target = f"{domain}/{label}"
            reply = command(["launchctl", "print", target])
            if reply.returncode in {3, 113}:
                result[label] = (None, "ABSENT")
                continue
            if reply.returncode != 0:
                raise RuntimeActivationError(
                    f"service state UNKNOWN: {label}: {reply.returncode}"
                )
            identity = parse_launchctl_service_identity(
                reply.stdout,
                expected_target=target,
            )
            if (
                identity is None
                or len(identity["pids"]) > 1
                or len(identity["states"]) != 1
                or len(identity["runs"]) != 1
            ):
                raise RuntimeActivationError(
                    f"service process evidence UNKNOWN: {label}"
                )
            if identity["pids"]:
                result[label] = (int(identity["pids"][0]), identity["states"][0])
            elif (
                identity["states"][0] in TERMINAL_SERVICE_STATES
                or identity["states"][0] == "xpcproxy"
            ):
                result[label] = (None, identity["states"][0])
            else:
                raise RuntimeActivationError(f"service PID UNKNOWN: {label}")
        return result

    def pending_observation() -> list[int]:
        """未穩定的取樣只保留舊 lineage；不得提升新 birth／group 或宣稱無殘留。"""
        remaining()
        live_seeds.clear()
        record.update(status="OBSERVED", resample_required=True, sampled_at=time.time())
        save()
        return list(record.get("active", []))

    def missing_known_pids_are_absent(rows: Mapping[int, Any]) -> bool:
        """ps 漏掉的 durable lineage 只能以既有 targeted birth／kill0 證明消失。"""
        observed = {**record, "processes": {**record["processes"], **provisional}}
        for known_pid, previous in observed["processes"].items():
            if int(known_pid) not in rows:
                if _process_birth_identity(int(known_pid), previous, observed) is not None:
                    return False
                # 暫時無birth不等於absence；此旗標只在本輪暫存，不能提升為終止證明。
                if observed.get("_birth_pending"):
                    return False
        return True

    def observe_snapshot() -> list[int]:
        nonlocal fenced
        remaining()
        first = services()
        reply = command(["/bin/ps", "-axo", "pid=,ppid=,pgid=,stat=,command="])
        if reply.returncode != 0:
            raise RuntimeActivationError("process snapshot UNKNOWN")
        rows: dict[int, dict[str, Any]] = {}
        for line in reply.stdout.splitlines():
            fields = line.split(None, 4)
            if len(fields) != 5 or not all(value.isdigit() for value in fields[:3]):
                raise RuntimeActivationError("process snapshot grammar UNKNOWN")
            pid, parent, group = map(int, fields[:3])
            rows[pid] = {
                "ppid": parent,
                "pgid": group,
                "zombie": fields[3].startswith("Z"),
                "command": fields[4],
            }
        if maintenance:
            # 已 bound 的 known PID 即使漏於 ps，也須 targeted libproc／kill0 證明。
            _require(missing_known_pids_are_absent(rows), "maintenance cohort not terminal: known PID absent from snapshot but still present")
        excluded = {os.getpid()}
        parent = os.getpid()
        while parent in rows and rows[parent]["ppid"] not in excluded:
            parent = int(rows[parent]["ppid"])
            excluded.add(parent)
        diagnostic = {os.getpid()}
        while True:
            added = {
                pid for pid, row in rows.items() if row["ppid"] in diagnostic
            } - diagnostic
            if not added:
                break
            diagnostic |= added
        excluded |= diagnostic
        cwd = command(
            ["/usr/sbin/lsof", "-a", "-u", str(os.getuid()), "-d", "cwd", "-Fpn"]
        )
        if cwd.returncode != 0:
            raise RuntimeActivationError("runtime cwd observation UNKNOWN")
        selected: int | None = None
        for line in cwd.stdout.splitlines():
            if line.startswith("p") and line[1:].isdigit():
                selected = int(line[1:])
            elif line == "fcwd":
                continue
            elif line.startswith("n") and selected is not None:
                if selected in rows:
                    rows[selected]["cwd"] = line[1:]
            else:
                raise RuntimeActivationError("cwd observation grammar UNKNOWN")
        owned = {
            pid
            for pid, row in rows.items()
            if pid not in excluded
            and any(
                row.get("cwd") == root
                or str(row.get("cwd", "")).startswith(root + "/")
                or root + "/" in str(row["command"])
                for root in roots
            )
        }
        second = services()
        unstable = first != second or any(
            state == "xpcproxy" for _pid, state in [*first.values(), *second.values()]
        )
        if unstable and not fenced:
            return pending_observation()
        seeds = {
            pid for pid, _state in [*first.values(), *second.values()] if pid is not None
        }
        if seeds - rows.keys():
            raise RuntimeActivationError(
                "unobserved service PID missing from process snapshot"
            )
        incomplete = not maintenance and not missing_known_pids_are_absent(rows)
        if incomplete and not fenced:
            return pending_observation()
        record["resample_required"] = False
        active = (
            owned
            | (seeds & rows.keys())
            | {int(pid) for pid in (*record["processes"], *provisional) if int(pid) in rows}
        )
        tracked = {int(pid) for pid in (*record["processes"], *provisional)}
        groups = {int(value) for value in record["groups"]} | provisional_groups
        while True:
            previous = set(active)
            groups |= {int(rows[pid]["pgid"]) for pid in active}
            if any(group <= 1 or group == os.getpgrp() for group in groups):
                raise RuntimeActivationError("service process group ownership UNKNOWN")
            active |= {
                pid
                for pid, row in rows.items()
                if pid not in excluded
                and (
                    row["ppid"] in active
                    or row["ppid"] in tracked
                    or row["pgid"] in groups
                )
            }
            if previous == active:
                break
        alive: list[int] = []
        # 所有 birth 完成驗證前只暫存；消失或失敗不能污染持久 lineage。
        observation_record = {**record, "processes": {**record["processes"], **provisional}}
        if not maintenance and not fenced and any(str(pid) not in record["processes"] for pid in active):
            # 在讀取初見 birth 前封鎖；硬中斷也不得留下可沿用的舊 OBSERVED。
            _write_private_json(journal_path, {
                **record, "status": "UNKNOWN_OR_FAILED",
                "error": "process birth observation incomplete", "sampled_at": time.time(),
            })
            fenced = True
        # 已有暫存 cohort 時，即使 topology 不穩，也先保存當輪新 child／PG。
        disappeared = unstable or incomplete
        for pid in active:
            row = rows[pid]
            birth = _process_birth_identity(pid, row, observation_record)
            if birth is None:
                if maintenance and str(pid) not in record["processes"]:
                    raise RuntimeActivationError(
                        f"unobserved process birth missing from stable snapshot: {pid}"
                    )
                disappeared = True
                continue
            previous = record["processes"].get(str(pid))
            if previous and previous.get("birth") != birth:
                raise RuntimeActivationError(f"PID reuse: {pid}")
            observation_record["processes"][str(pid)] = {"birth": birth, **row}
            if not row["zombie"]:
                alive.append(pid)
        if disappeared:
            if fenced:
                # 同快照的有效 birth、消失 PID 與全部群組一起保留到本呼叫閉合。
                provisional.update({pid: row for pid, row in observation_record["processes"].items()
                                    if pid not in record["processes"]})
                provisional_groups.update(groups)
            return pending_observation()
        remaining()
        record["processes"] = {pid: row for pid, row in observation_record["processes"].items()
                               if row.get("birth") is not None}
        # 已證消失但未取得 birth 的 PID 不升為可信 lineage／seen_labels。
        groups = set(record["groups"]) | {row["pgid"] for row in record["processes"].values()}
        for label, (pid, _state) in {**first, **second}.items():
            if (
                pid is not None
                and str(pid) in record["processes"]
                and label not in record["seen_labels"]
            ):
                record["seen_labels"].append(label)
        live_seeds[:] = sorted(pid for pid in seeds if pid in alive)
        record.update(
            groups=sorted(groups),
            active=sorted(alive),
            sampled_at=time.time(),
        )
        if fenced:
            record["status"] = "OBSERVED"
            fenced = False
            provisional.clear()
            provisional_groups.clear()
        save()
        return alive

    def observe() -> list[int]:
        while True:
            active = observe_snapshot()
            if not fenced:
                return active
            time.sleep(min(0.1, remaining()))

    try:
        if maintenance:
            active = observe()
            _require(not active and not record["resample_required"], "maintenance cohort not terminal")
            binding, manifest, token, fd = maintenance
            current_binding, current_manifest, current_token = maintenance_binding(binding_path)
            _require(
                current_binding == binding and current_manifest == manifest and current_token == token,
                "maintenance binding changed during observation",
            )
            maintenance_control(binding, manifest, fd)
            remaining()
            maintenance_publish_journal(binding, token, fd, manifest)
            return {"status": "DRAINED", "active": [], "journal": str(journal_path)}
        if mode == "absent":
            result = command(["launchctl", "print", *labels_or_control])
            if result.returncode not in {3, 113}:
                raise RuntimeActivationError(
                    f"service absence UNKNOWN: {result.returncode}"
                )
            return {"status": "ABSENT", "returncode": result.returncode}
        if mode == "control":
            result = command(["launchctl", *labels_or_control])
            if result.returncode != 0:
                raise RuntimeActivationError(
                    f"launchctl control failed: {result.returncode}"
                )
            return {
                "status": "PASS",
                "returncode": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }
        if mode == "observe":
            active = observe()
            return {
                "status": "OBSERVED",
                "active": active,
                "service_seeds": list(live_seeds),
                "lineage": {str(pid): {key: record["processes"][str(pid)].get(key)
                           for key in ("ppid", "pgid", "birth", "command")} for pid in active},
                "resample_required": bool(record["resample_required"]),
                "seen_labels": list(record["seen_labels"]),
                "journal": str(journal_path),
            }
        while True:
            active = observe()
            if not active and not record["resample_required"]:
                break
            time.sleep(min(0.1, remaining()))
        record["status"] = "DRAINED"
        save()
        return {
            "status": "DRAINED",
            "active": [],
            "seen_labels": list(record["seen_labels"]),
            "journal": str(journal_path),
        }
    except Exception as error:
        record.update(
            status="UNKNOWN_OR_FAILED",
            error=f"{type(error).__name__}: {error}",
            sampled_at=time.time(),
        )
        try:
            save(failed=True)
        except Exception as write_error:
            raise RuntimeActivationError(
                f"{record['error']}; journal: {type(write_error).__name__}: {write_error}"
            ) from error
        if isinstance(error, RuntimeActivationError):
            raise
        raise RuntimeActivationError(str(error)) from error


def _validate_action_inputs(
    *,
    labels: Sequence[str],
    plist_paths: Mapping[str, Path],
    owned_roots: Mapping[str, object],
    state_root: Path,
    receipt_path: Path,
) -> tuple[list[str], dict[str, Path]]:
    selected = [str(label) for label in labels]
    if (
        not selected
        or len(selected) != len(set(selected))
        or any(label not in formal_runtime.SERVICE_LABELS for label in selected)
    ):
        raise RuntimeActivationError("capacity action labels are invalid")
    if not state_root.is_absolute() or state_root.resolve(strict=True) != state_root:
        raise RuntimeActivationError("capacity action state root is invalid")
    if not receipt_path.is_absolute():
        raise RuntimeActivationError("capacity action receipt path is invalid")
    _validate_owned_roots(owned_roots)
    normalized: dict[str, Path] = {}
    for label in selected:
        path = plist_paths.get(label)
        if (
            not isinstance(path, Path)
            or not path.is_absolute()
            or not path.is_file()
            or path.resolve(strict=True) != path
            or path.is_symlink()
        ):
            raise RuntimeActivationError(f"capacity action plist is invalid: {label}")
        normalized[label] = path
    return selected, normalized


def _normalize_action_authority(
    authority: Mapping[str, Any],
    *,
    labels: Sequence[str],
    plist_paths: Mapping[str, Path],
    generation: str,
    manifest_digest: str,
    runtime_identity_digest: str,
) -> dict[str, Any]:
    """鎖定本次 mutation 可用的 immutable runtime authority。"""
    if (
        authority.get("schema_version") != 1
        or authority.get("generation") != generation
        or authority.get("manifest_digest") != manifest_digest
        or authority.get("runtime_identity_digest") != runtime_identity_digest
        or not valid_file_identity_record(authority.get("manifest_file"))
        or not valid_file_identity_record(authority.get("barrier"))
        or not isinstance(authority.get("plists"), Mapping)
    ):
        raise RuntimeActivationError("runtime action authority is invalid")
    raw_plists = authority["plists"]
    normalized_plists: dict[str, dict[str, Any]] = {}
    for label in labels:
        record = raw_plists.get(label)
        if (
            not valid_file_identity_record(record)
            or Path(str(record["path"])) != plist_paths[label]
        ):
            raise RuntimeActivationError(
                f"runtime action plist authority is invalid: {label}"
            )
        normalized_plists[label] = dict(record)
    return {
        "schema_version": 1,
        "generation": generation,
        "manifest_digest": manifest_digest,
        "runtime_identity_digest": runtime_identity_digest,
        "manifest_file": dict(authority["manifest_file"]),
        "barrier": dict(authority["barrier"]),
        "plists": normalized_plists,
    }


def _assert_static_authority(
    authority: Mapping[str, Any],
    *,
    labels: Sequence[str],
) -> None:
    """每個 launchctl side effect 緊鄰前後都重驗 exact runtime bytes。"""
    if not file_identity_matches(authority.get("manifest_file")):
        raise RuntimeActivationError("runtime authority drift: manifest_file")
    if not file_identity_matches(authority.get("barrier")):
        raise RuntimeActivationError("runtime authority drift: barrier")
    plists = authority.get("plists")
    if not isinstance(plists, Mapping):
        raise RuntimeActivationError("runtime authority drift: plists")
    for label in labels:
        if not file_identity_matches(plists.get(label)):
            raise RuntimeActivationError(f"runtime authority drift: plist:{label}")


def _same_launchctl_root_identity(
    expected: Mapping[str, Any],
    actual: Mapping[str, Any],
) -> bool:
    """process drain 後的 launchd root identity 必須保持 exact stable fields。"""
    if expected.get("topology") != "LOADED" or actual.get("topology") != "LOADED":
        return False
    return all(
        actual.get(field) == expected.get(field)
        for field in ("label", "target", "identity")
    )


def _action_identity(
    *,
    action: str,
    incident_id: str,
    generation: str,
    manifest_digest: str,
    runtime_identity_digest: str,
    labels: Sequence[str],
    owned_roots: Mapping[str, object],
    receipt_path: Path,
    domain: str,
) -> dict[str, Any]:
    if (
        not incident_id
        or incident_id.strip() != incident_id
        or formal_runtime.GENERATION_PATTERN.fullmatch(generation) is None
        or formal_runtime.SHA256_PATTERN.fullmatch(manifest_digest) is None
        or formal_runtime.SHA256_PATTERN.fullmatch(runtime_identity_digest) is None
    ):
        raise RuntimeActivationError("capacity action identity is invalid")
    return {
        "schema_version": ACTION_RECEIPT_SCHEMA_VERSION,
        "action": action,
        "incident_id": incident_id,
        "generation": generation,
        "manifest_digest": manifest_digest,
        "runtime_identity_digest": runtime_identity_digest,
        "labels": list(labels),
        "owned_roots": dict(owned_roots),
        "domain": domain,
        "receipt_path": str(receipt_path),
        "created_epoch": time.time(),
        "updated_epoch": time.time(),
    }


def _inherit_resume_process_lineage(
    resume_identity: Mapping[str, Any],
    stop_receipt: Mapping[str, Any],
    journal_path: Path,
    previous_stop: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """只從同 action scope 的 private resume receipt 衍生 lineage；UNKNOWN 不可換檔清除。"""
    if not file_identity_matches(resume_identity):
        raise RuntimeActivationError("prior resume action receipt identity drift")
    source_path = Path(str(resume_identity["path"]))
    prior = load_action_receipt(source_path)
    fields = ("incident_id", "generation", "manifest_digest", "runtime_identity_digest", "owned_roots", "domain")
    source_labels = prior.get("labels")
    attempted = prior.get("attempted_labels")
    selected = stop_receipt["labels"]
    if (
        prior.get("schema_version") != ACTION_RECEIPT_SCHEMA_VERSION
        or prior.get("action") != "capacity-resume"
        or prior.get("receipt_path") != str(source_path)
        or prior.get("status") not in {"STARTED", "PARTIAL", "STARTING"}
        or any(prior.get(field) != stop_receipt[field] for field in fields)
        or not isinstance(source_labels, list)
        or not all(isinstance(label, str) for label in source_labels)
        or len(source_labels) != len(set(source_labels))
        or not set(selected) <= set(source_labels)
        or not isinstance(attempted, list)
        or not all(isinstance(label, str) for label in attempted)
        or not set(attempted) <= set(selected)
    ):
        raise RuntimeActivationError("prior resume action scope mismatch")
    prior_authority = _normalize_action_authority(
        prior.get("authority", {}), labels=selected,
        plist_paths={label: Path(stop_receipt["authority"]["plists"][label]["path"]) for label in selected},
        generation=stop_receipt["generation"], manifest_digest=stop_receipt["manifest_digest"],
        runtime_identity_digest=stop_receipt["runtime_identity_digest"],
    )
    if prior_authority != stop_receipt["authority"]:
        raise RuntimeActivationError("prior resume action authority mismatch")
    source_journal = source_path.with_name(f".{source_path.name}.verification-processes.json")
    if prior.get("process_journal_path") != str(source_journal) or not source_journal.exists():
        raise RuntimeActivationError("prior resume process journal binding is invalid")
    source = _load_boundary_record(source_journal)
    target = _load_boundary_record(journal_path)
    for record in (source, target):
        if record.get("status") == "UNKNOWN_OR_FAILED":
            raise RuntimeActivationError("prior process evidence is unresolved: " + str(record.get("error", "unknown")))
        valid_processes = all(
            isinstance(pid, str) and pid.isdigit() and str(int(pid)) == pid and int(pid) > 1
            and isinstance(process, dict)
            and isinstance(process.get("birth"), list) and len(process["birth"]) == 2
            and all(type(value) is int for value in process["birth"])
            and process["birth"][0] > 0 and process["birth"][1] >= 0
            and type(process.get("ppid")) is int and process["ppid"] >= 0
            and type(process.get("pgid")) is int and process["pgid"] > 1
            for pid, process in record["processes"].items()
        )
        if (
            not valid_processes
            or not all(type(group) is int and group > 1 for group in record["groups"])
            or not all(isinstance(label, str) and label in source_labels for label in record["seen_labels"])
            or not all(type(pid) is int and str(pid) in record["processes"] for pid in record.get("active", []))
            or ("deadline" in record and (type(record["deadline"]) not in {int, float} or not math.isfinite(record["deadline"])))
        ):
            raise RuntimeActivationError("prior process lineage is invalid")
    if journal_path.exists():
        if (
            previous_stop is None or previous_stop.get("action") != "capacity-stop"
            or previous_stop.get("receipt_path") != stop_receipt["receipt_path"]
            or previous_stop.get("process_journal_path") != str(journal_path)
            or any(previous_stop.get(field) != stop_receipt[field] for field in (*fields, "labels", "authority"))
        ):
            raise RuntimeActivationError("prior stop process journal scope mismatch")
    merged = {**target, "processes": dict(target["processes"])}
    for pid, process in source["processes"].items():
        if pid in merged["processes"] and merged["processes"][pid].get("birth") != process.get("birth"):
            raise RuntimeActivationError(f"prior process lineage identity conflict: {pid}")
        merged["processes"][pid] = dict(process)
    merged.update(
        groups=sorted(set(source["groups"]) | set(target["groups"])),
        seen_labels=list(dict.fromkeys([*target["seen_labels"], *source["seen_labels"]])),
        active=sorted(set(source.get("active", [])) | set(target.get("active", []))),
        resample_required=source["resample_required"] or target["resample_required"],
    )
    deadlines = [record["deadline"] for record in (source, target) if "deadline" in record]
    if deadlines:
        merged["deadline"] = min(deadlines)
    if not file_identity_matches(resume_identity):
        raise RuntimeActivationError("prior resume action receipt identity drift")
    _write_private_json(journal_path, merged)
    return {"resume_action_receipt": dict(resume_identity), "process_journal_path": str(source_journal)}


def stop_capacity_services(
    labels: Sequence[str],
    *,
    plist_paths: Mapping[str, Path],
    authority: Mapping[str, Any],
    owned_roots: Mapping[str, object],
    state_root: Path,
    receipt_path: Path,
    incident_id: str,
    generation: str,
    manifest_digest: str,
    runtime_identity_digest: str,
    timeout_seconds: float,
    runner: CommandRunner,
    domain: str | None = None,
    allow_absent: bool = False,
    resume_action_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """canonical stop；復機後 rollback 須交付綁定的 resume receipt，延續原 lineage。"""
    formal_runtime.assert_runtime_shutdown_lease(state_root)
    selected, normalized = _validate_action_inputs(
        labels=labels,
        plist_paths=plist_paths,
        owned_roots=owned_roots,
        state_root=state_root,
        receipt_path=receipt_path,
    )
    action_authority = _normalize_action_authority(
        authority,
        labels=selected,
        plist_paths=normalized,
        generation=generation,
        manifest_digest=manifest_digest,
        runtime_identity_digest=runtime_identity_digest,
    )
    selected_domain = domain or f"gui/{os.getuid()}"
    receipt = {
        **_action_identity(
            action="capacity-stop",
            incident_id=incident_id,
            generation=generation,
            manifest_digest=manifest_digest,
            runtime_identity_digest=runtime_identity_digest,
            labels=selected,
            owned_roots=owned_roots,
            receipt_path=receipt_path,
            domain=selected_domain,
        ),
        "status": "PREPARED",
        "mutation_started": False,
        "pre_stop": {},
        "mutation_authority": {},
        "services": {},
        "process_drain": {},
        "stopped_labels": [],
        "already_absent_labels": [],
        "authority": action_authority,
    }
    journal_path = receipt_path.with_name(f".{receipt_path.name}.processes.json")
    previous_stop = load_action_receipt(receipt_path) if receipt_path.exists() else None
    if journal_path.exists():
        # 驗證前不可覆寫舊 action metadata，否則重試會把不屬本 scope 的 journal 洗成合法。
        bound_fields = ("schema_version", "action", "incident_id", "generation", "manifest_digest",
                        "runtime_identity_digest", "labels", "owned_roots", "domain", "receipt_path", "authority")
        if (
            previous_stop is None or previous_stop.get("process_journal_path") != str(journal_path)
            or any(previous_stop.get(field) != receipt[field] for field in bound_fields)
        ):
            raise RuntimeActivationError("prior stop process journal scope mismatch")
    receipt["process_journal_path"] = str(journal_path)
    _write_private_json(receipt_path, receipt)
    try:
        _assert_static_authority(action_authority, labels=selected)
        if resume_action_receipt is not None:
            receipt["prior_lineage"] = _inherit_resume_process_lineage(
                resume_action_receipt, receipt, journal_path, previous_stop,
            )
        for label in selected:
            observation = observe_launchctl_service(
                label,
                normalized[label],
                runner=runner,
                domain=selected_domain,
            )
            receipt["pre_stop"][label] = observation
            if observation["topology"] == "ABSENT" and allow_absent:
                continue
            if observation["topology"] != "LOADED":
                raise RuntimeActivationError(
                    f"capacity stop target identity changed before mutation: {label}"
                )
        receipt["status"] = "DRAINING"
        receipt["updated_epoch"] = time.time()
        _write_private_json(receipt_path, receipt)
        receipt["process_drain"]["before_bootout"] = run_process_boundary(
            journal_path=journal_path,
            timeout_seconds=timeout_seconds,
            domain=selected_domain,
            owned_roots=owned_roots,
            mode="drain",
            arguments=selected,
            runner=runner,
        )
        _assert_static_authority(action_authority, labels=selected)
        for label in selected:
            observation = observe_launchctl_service(
                label,
                normalized[label],
                runner=runner,
                domain=selected_domain,
            )
            if observation["topology"] == "ABSENT" and allow_absent:
                receipt["mutation_authority"][label] = observation
                continue
            if (
                observation["topology"] != "LOADED"
                or observation.get("identity", {}).get("pids") != []
            ):
                raise RuntimeActivationError(
                    f"capacity stop root identity is not quiescent: {label}"
                )
            receipt["mutation_authority"][label] = observation
        receipt["status"] = "STOPPING"
        receipt["updated_epoch"] = time.time()
        _write_private_json(receipt_path, receipt)
        for label in selected:
            formal_runtime.assert_runtime_shutdown_lease(state_root)
            _assert_static_authority(action_authority, labels=selected)
            current = observe_launchctl_service(
                label,
                normalized[label],
                runner=runner,
                domain=selected_domain,
            )
            expected = receipt["mutation_authority"][label]
            if expected["topology"] == "ABSENT":
                if current["topology"] != "ABSENT":
                    raise RuntimeActivationError(
                        f"capacity rollback absence identity changed: {label}"
                    )
                receipt["already_absent_labels"].append(label)
                receipt["services"][label] = {
                    "bootout_returncode": None,
                    "post_stop": current,
                    "already_absent": True,
                }
                receipt["stopped_labels"].append(label)
                receipt["updated_epoch"] = time.time()
                _write_private_json(receipt_path, receipt)
                continue
            if not _same_launchctl_root_identity(expected, current):
                raise RuntimeActivationError(
                    f"capacity stop root identity drift before mutation: {label}"
                )
            receipt["mutation_started"] = True
            receipt["updated_epoch"] = time.time()
            _write_private_json(receipt_path, receipt)
            target = f"{selected_domain}/{label}"
            try:
                bootout = runner(["launchctl", "bootout", target])
                bootout_returncode: int | None = bootout.returncode
            except OSError:
                bootout_returncode = None
            _assert_static_authority(action_authority, labels=selected)
            observation = observe_launchctl_service(
                label,
                None,
                runner=runner,
                domain=selected_domain,
            )
            receipt["services"][label] = {
                "bootout_returncode": bootout_returncode,
                "post_stop": observation,
            }
            if observation["topology"] != "ABSENT":
                raise RuntimeActivationError(
                    f"capacity stop absence is unproven: {label}"
                )
            if bootout_returncode != 0:
                raise RuntimeActivationError(
                    f"capacity stop mutation outcome is unproven: {label}"
                )
            receipt["stopped_labels"].append(label)
            receipt["updated_epoch"] = time.time()
            _write_private_json(receipt_path, receipt)
        _assert_static_authority(action_authority, labels=selected)
        receipt["process_drain"]["after_bootout"] = run_process_boundary(
            journal_path=journal_path,
            timeout_seconds=timeout_seconds,
            domain=selected_domain,
            owned_roots=owned_roots,
            mode="drain",
            arguments=selected,
            runner=runner,
        )
        receipt["status"] = "STOPPED"
        receipt["updated_epoch"] = time.time()
        _write_private_json(receipt_path, receipt)
        return receipt
    except Exception as error:
        receipt["status"] = (
            "UNKNOWN_OR_FAILED" if receipt["mutation_started"] else "BLOCKED"
        )
        receipt["error"] = f"{type(error).__name__}: {error}"
        receipt["updated_epoch"] = time.time()
        _write_private_json(receipt_path, receipt)
        if isinstance(error, RuntimeActivationError):
            raise
        raise RuntimeActivationError(str(error)) from error


def _required_success_runs(identity: Mapping[str, list[Any]]) -> int:
    """復機成功必須來自 bootstrap baseline 之後的新一次 launchd run。"""
    return int(identity["runs"][0]) + 1


def resume_capacity_services(
    labels: Sequence[str],
    *,
    plist_paths: Mapping[str, Path],
    authority: Mapping[str, Any],
    owned_roots: Mapping[str, object],
    state_root: Path,
    receipt_path: Path,
    incident_id: str,
    generation: str,
    manifest_digest: str,
    runtime_identity_digest: str,
    runner: CommandRunner,
    domain: str | None = None,
) -> dict[str, Any]:
    """canonical resume：exact absence preflight 後 bootstrap；不宣稱 workload success。"""
    formal_runtime.assert_runtime_shutdown_lease(state_root)
    selected, normalized = _validate_action_inputs(
        labels=labels,
        plist_paths=plist_paths,
        owned_roots=owned_roots,
        state_root=state_root,
        receipt_path=receipt_path,
    )
    action_authority = _normalize_action_authority(
        authority,
        labels=selected,
        plist_paths=normalized,
        generation=generation,
        manifest_digest=manifest_digest,
        runtime_identity_digest=runtime_identity_digest,
    )
    selected_domain = domain or f"gui/{os.getuid()}"
    receipt = {
        **_action_identity(
            action="capacity-resume",
            incident_id=incident_id,
            generation=generation,
            manifest_digest=manifest_digest,
            runtime_identity_digest=runtime_identity_digest,
            labels=selected,
            owned_roots=owned_roots,
            receipt_path=receipt_path,
            domain=selected_domain,
        ),
        "status": "PREPARED",
        "mutation_started": False,
        "pre_resume": {},
        "services": {},
        "attempted_labels": [],
        "started_labels": [],
        "authority": action_authority,
        "process_journal_path": str(
            receipt_path.with_name(f".{receipt_path.name}.verification-processes.json")
        ),
    }
    _write_private_json(receipt_path, receipt)
    try:
        _assert_static_authority(action_authority, labels=selected)
        for label in selected:
            observation = observe_launchctl_service(
                label,
                None,
                runner=runner,
                domain=selected_domain,
            )
            receipt["pre_resume"][label] = observation
            if observation["topology"] != "ABSENT":
                raise RuntimeActivationError(
                    f"capacity resume target is not absent: {label}"
                )
        disabled = read_disabled_service_labels(
            selected,
            runner=runner,
            domain=selected_domain,
        )
        if disabled:
            raise RuntimeActivationError("owned_service_manually_disabled")
        receipt["status"] = "STARTING"
        receipt["updated_epoch"] = time.time()
        _write_private_json(receipt_path, receipt)
        for label in selected:
            formal_runtime.assert_runtime_shutdown_lease(state_root)
            _assert_static_authority(action_authority, labels=selected)
            disabled = read_disabled_service_labels(
                selected,
                runner=runner,
                domain=selected_domain,
            )
            if label in disabled:
                receipt["status"] = "PARTIAL" if receipt["mutation_started"] else "BLOCKED"
                receipt["failed_label"] = label
                receipt["error"] = "owned_service_manually_disabled"
                receipt["updated_epoch"] = time.time()
                _write_private_json(receipt_path, receipt)
                return receipt
            current = observe_launchctl_service(
                label,
                None,
                runner=runner,
                domain=selected_domain,
            )
            if current["topology"] != "ABSENT":
                receipt["status"] = (
                    "PARTIAL" if receipt["mutation_started"] else "BLOCKED"
                )
                receipt["failed_label"] = label
                receipt["error"] = "pre_bootstrap_service_identity_changed"
                receipt["updated_epoch"] = time.time()
                _write_private_json(receipt_path, receipt)
                return receipt
            receipt["attempted_labels"].append(label)
            receipt["mutation_started"] = True
            receipt["updated_epoch"] = time.time()
            _write_private_json(receipt_path, receipt)
            try:
                bootstrap = runner(
                    ["launchctl", "bootstrap", selected_domain, str(normalized[label])]
                )
                bootstrap_returncode: int | None = bootstrap.returncode
            except OSError:
                bootstrap_returncode = None
            service = {
                "bootstrap_returncode": bootstrap_returncode,
                "post_bootstrap": None,
                "baseline_runs": None,
                "required_success_runs": None,
                "lineage_capture": None,
            }
            receipt["services"][label] = service
            _assert_static_authority(action_authority, labels=selected)
            observation = observe_launchctl_service(
                label,
                normalized[label],
                runner=runner,
                domain=selected_domain,
            )
            service["post_bootstrap"] = observation
            if bootstrap_returncode != 0 or observation["topology"] != "LOADED":
                receipt["status"] = "PARTIAL"
                receipt["failed_label"] = label
                receipt["error"] = "bootstrap_or_identity_failed"
                receipt["updated_epoch"] = time.time()
                _write_private_json(receipt_path, receipt)
                return receipt
            identity = observation["identity"]
            assert isinstance(identity, dict)
            service["baseline_runs"] = int(identity["runs"][0])
            service["required_success_runs"] = _required_success_runs(identity)
            service["lineage_capture"] = run_process_boundary(
                journal_path=Path(str(receipt["process_journal_path"])),
                timeout_seconds=30.0,
                domain=selected_domain,
                owned_roots=owned_roots,
                mode="observe",
                arguments=[label],
                runner=runner,
            )
            _assert_static_authority(action_authority, labels=selected)
            receipt["started_labels"].append(label)
            receipt["updated_epoch"] = time.time()
            _write_private_json(receipt_path, receipt)
        receipt["status"] = "STARTED"
        receipt["updated_epoch"] = time.time()
        _write_private_json(receipt_path, receipt)
        return receipt
    except Exception as error:
        receipt["status"] = (
            "PARTIAL" if receipt["mutation_started"] else "BLOCKED"
        )
        receipt["error"] = f"{type(error).__name__}: {error}"
        receipt["updated_epoch"] = time.time()
        _write_private_json(receipt_path, receipt)
        if receipt["mutation_started"]:
            return receipt
        if isinstance(error, RuntimeActivationError):
            raise
        raise RuntimeActivationError(str(error)) from error


def verify_capacity_resume_execution(
    resume_receipt: Mapping[str, Any],
    *,
    runner: CommandRunner,
    timeout_seconds: float,
) -> dict[str, Any]:
    """跨 tick 驗證每個 exact label 至少一次成功 terminal run 與無殘留程序。"""
    if (
        resume_receipt.get("schema_version") != ACTION_RECEIPT_SCHEMA_VERSION
        or resume_receipt.get("action") != "capacity-resume"
        or resume_receipt.get("status") != "STARTED"
        or not isinstance(resume_receipt.get("labels"), list)
        or not isinstance(resume_receipt.get("services"), dict)
        or not isinstance(resume_receipt.get("owned_roots"), dict)
        or not isinstance(resume_receipt.get("domain"), str)
        or not isinstance(resume_receipt.get("process_journal_path"), str)
    ):
        raise RuntimeActivationError("capacity resume receipt is invalid")
    labels = [str(label) for label in resume_receipt["labels"]]
    services: dict[str, Any] = {}
    running_pass_pids: set[int] = set()
    overall = "PASS"
    for label in labels:
        service_plan = resume_receipt["services"].get(label)
        if not isinstance(service_plan, dict):
            raise RuntimeActivationError("capacity resume service plan is invalid")
        post_bootstrap = service_plan.get("post_bootstrap")
        if not isinstance(post_bootstrap, dict):
            raise RuntimeActivationError("capacity resume bootstrap evidence is invalid")
        bootstrap_identity = post_bootstrap.get("identity")
        if not isinstance(bootstrap_identity, dict):
            raise RuntimeActivationError("capacity resume bootstrap identity is invalid")
        paths = bootstrap_identity.get("paths")
        baseline_runs = service_plan.get("baseline_runs")
        required_runs = service_plan.get("required_success_runs")
        if (
            not isinstance(paths, list)
            or len(paths) != 1
            or type(baseline_runs) is not int
            or baseline_runs < 0
            or type(required_runs) is not int
            or required_runs != baseline_runs + 1
        ):
            raise RuntimeActivationError("capacity resume execution threshold is invalid")
        observation = observe_launchctl_service(
            label,
            Path(str(paths[0])),
            runner=runner,
            domain=str(resume_receipt["domain"]),
        )
        service_status = "PENDING"
        reason = "successful_terminal_run_not_observed"
        if observation["topology"] == "ABSENT":
            service_status = "FAILED"
            reason = "service_disappeared_after_resume"
        elif observation["topology"] == "UNKNOWN":
            service_status = "UNKNOWN"
            reason = "service_identity_unknown"
        else:
            identity = observation["identity"]
            assert isinstance(identity, dict)
            runs = int(identity["runs"][0])
            state = str(identity["states"][0])
            exit_codes = [int(value) for value in identity["last_exit_codes"]]
            pids = [int(value) for value in identity["pids"]]
            if exit_codes == [0] and (
                (runs >= required_runs and state in TERMINAL_SERVICE_STATES and not pids)
                or (runs > required_runs and state == "running"
                    and len(pids) == 1 and pids[0] > 1)
            ):
                service_status = "PASS"
                reason = None
                if state == "running":
                    # 後續自然輪次不抹去已完成的成功輪次；只認原 launchctl 的 exact PID。
                    running_pass_pids.add(pids[0])
            elif (
                runs >= required_runs
                and state in TERMINAL_SERVICE_STATES
                and not pids
                and exit_codes
                and exit_codes != [0]
            ):
                service_status = "FAILED"
                reason = f"service_exit_nonzero:{exit_codes[0]}"
        services[label] = {
            "status": service_status,
            "reason": reason,
            "required_success_runs": required_runs,
            "observation": observation,
        }
        if service_status == "UNKNOWN":
            overall = "UNKNOWN"
        elif service_status == "FAILED" and overall != "UNKNOWN":
            overall = "FAILED"
        elif service_status == "PENDING" and overall == "PASS":
            overall = "PENDING"
    process_observation: dict[str, Any] | None = None
    lineage_missing_labels: list[str] = []
    if overall in {"PASS", "PENDING"}:
        try:
            process_observation = run_process_boundary(
                journal_path=Path(str(resume_receipt["process_journal_path"])),
                timeout_seconds=timeout_seconds,
                domain=str(resume_receipt["domain"]),
                owned_roots=resume_receipt["owned_roots"],
                mode="observe",
                arguments=labels,
                runner=runner,
            )
        except RuntimeActivationError as error:
            overall = "UNKNOWN"
            process_observation = {
                "status": "UNKNOWN",
                "error": str(error),
            }
        else:
            seen_labels = process_observation.get("seen_labels")
            if not isinstance(seen_labels, list) or any(
                not isinstance(label, str) for label in seen_labels
            ):
                overall = "UNKNOWN"
                process_observation = {
                    **process_observation,
                    "status": "UNKNOWN",
                    "error": "process lineage journal is invalid",
                }
            else:
                lineage_missing_labels = [
                    label for label in labels if label not in seen_labels
                ]
            active = process_observation.get("active", [])
            unowned = bool(active)
            if (not isinstance(active, list)
                    or any(type(pid) is not int or pid <= 1 for pid in active)):
                overall = "UNKNOWN"
            elif overall == "PASS" and active:
                seeds = process_observation.get("service_seeds")
                lineage = process_observation.get("lineage")
                if (not isinstance(seeds, list) or not isinstance(lineage, dict)
                        or any(type(pid) is not int or pid <= 1 for pid in seeds)):
                    overall = "UNKNOWN"
                else:
                    live = set(active)

                    def row(pid):
                        entry = lineage.get(str(pid))
                        if not (isinstance(entry, dict) and type(entry.get("ppid")) is int
                                and type(entry.get("pgid")) is int and entry["pgid"] > 1
                                and isinstance(entry.get("birth"), list) and len(entry["birth"]) == 2
                                and all(type(value) is int for value in entry["birth"])
                                and entry["birth"][0] > 0 and 0 <= entry["birth"][1] < 1_000_000
                                and isinstance(entry.get("command"), str) and entry["command"]):
                            return None
                        return entry

                    roots = {pid for pid in active if pid in running_pass_pids
                             and pid in seeds and row(pid) and row(pid)["pgid"] == pid}

                    def owned(pid):
                        entry, seen = row(pid), {pid}
                        if entry is None:
                            return False
                        while pid not in roots:
                            parent = row(entry["ppid"]) if entry["ppid"] in live else None
                            if (parent is None or entry["ppid"] in seen
                                    or parent["birth"] > entry["birth"]):
                                return False
                            seen.add(entry["ppid"])
                            pid, entry = entry["ppid"], parent
                        return True

                    # 同次穩定快照的合法後代可自成 session；已失去根的孤兒仍須等待。
                    if (roots and process_observation.get("status") == "OBSERVED"
                            and process_observation.get("resample_required") is False
                            and all(owned(pid) for pid in active)):
                        unowned = False
            if overall != "UNKNOWN" and (
                unowned or process_observation.get("resample_required") or lineage_missing_labels
            ):
                overall = "PENDING"
    return {
        "status": overall,
        "services": services,
        "process_observation": process_observation,
        "lineage_missing_labels": lineage_missing_labels,
        "sampled_epoch": time.time(),
    }


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    boundary = subparsers.add_parser("process-boundary")
    boundary.add_argument("--journal", type=Path, required=True)
    boundary.add_argument("--timeout", type=float, required=True)
    boundary.add_argument("--domain", required=True)
    boundary.add_argument("--manifest", type=Path, required=True)
    boundary.add_argument(
        "mode",
        choices=("observe", "drain", "control", "absent", "reconcile"),
    )
    boundary.add_argument("arguments", nargs=argparse.REMAINDER)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        selected = sys.argv[1:] if argv is None else list(argv)
        if selected and selected[0] in {"run", "prepare", "restore", "finish"}:
            return _maintenance_main(selected)
        args = parse_args(selected)
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise RuntimeActivationError("runtime manifest must be an object")
        result = run_process_boundary(
            journal_path=args.journal,
            timeout_seconds=args.timeout,
            domain=args.domain,
            owned_roots={field: manifest.get(field) for field in OWNED_ROOT_FIELDS},
            mode=args.mode,
            arguments=args.arguments,
        )
        if args.mode == "control":
            sys.stdout.write(str(result.get("stdout", "")))
            sys.stderr.write(str(result.get("stderr", "")))
        return 0
    except (OSError, json.JSONDecodeError, RuntimeActivationError, formal_runtime.RuntimeManifestError) as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
