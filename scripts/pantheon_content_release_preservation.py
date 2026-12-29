"""原 promotion 控制器的在途保全資料操作；不提供獨立控制入口。"""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
from contextvars import ContextVar
import copy
import hashlib
import json
import os
import operator
from pathlib import Path
import stat
import threading


def _controller():
    from scripts import pantheon_content_runtime_promotion
    return pantheon_content_runtime_promotion


def require(value, reason):
    _controller()._pg_require(value, reason)


def stamp(path):
    """封印原 inode 與位元；禁止 symlink、hardlink 與非本使用者檔案。"""
    path = Path(path)
    require(path.resolve(strict=True) == path, 'preservation noncanonical path')
    before = path.lstat()
    require(before.st_uid == os.getuid() and (stat.S_ISDIR(before.st_mode) or
            stat.S_ISREG(before.st_mode)), 'preservation owner/type UNKNOWN')
    value = {'device': before.st_dev, 'inode': before.st_ino, 'mode': stat.S_IMODE(before.st_mode)}
    if stat.S_ISDIR(before.st_mode) and hasattr(os, 'O_NOFOLLOW_ANY'):
        # 根禁止所有祖先 symlink；子節點只從已核對的父目錄 fd 讀取。
        fields = ('st_dev', 'st_ino', 'st_mode', 'st_uid', 'st_nlink',
                  'st_size', 'st_mtime_ns', 'st_ctime_ns')
        def same(*observations):
            identities = [tuple(getattr(item, field) for field in fields) for item in observations]
            require(all(item == identities[0] for item in identities), 'preservation changed during read')
        def walk(fd, initial):
            same(initial, os.fstat(fd))
            result = {'device': initial.st_dev, 'inode': initial.st_ino,
                      'mode': stat.S_IMODE(initial.st_mode)}
            if stat.S_ISDIR(initial.st_mode):
                children = {}
                for name in sorted(os.listdir(fd)):
                    entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    require(not stat.S_ISLNK(entry.st_mode), 'preservation noncanonical path')
                    require(entry.st_uid == os.getuid() and (stat.S_ISDIR(entry.st_mode) or
                            stat.S_ISREG(entry.st_mode)), 'preservation owner/type UNKNOWN')
                    if stat.S_ISREG(entry.st_mode):
                        require(entry.st_nlink == 1, 'preservation hardlink refused')
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    if stat.S_ISDIR(entry.st_mode):
                        flags |= os.O_DIRECTORY
                    child = os.open(name, flags, dir_fd=fd)
                    try:
                        children[name] = walk(child, entry)
                        same(entry, os.stat(name, dir_fd=fd, follow_symlinks=False))
                    finally:
                        os.close(child)
                result.update(kind='directory', children=children)
            else:
                digest = hashlib.sha256()
                while block := os.read(fd, 1024 * 1024):
                    digest.update(block)
                result.update(kind='file', sha256=digest.hexdigest())
            same(initial, os.fstat(fd))
            return result
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY | os.O_NONBLOCK)
        try:
            value = walk(fd, before)
            require(path.resolve(strict=True) == path, 'preservation noncanonical path')
            same(before, os.fstat(fd), path.lstat())
        finally:
            os.close(fd)
    elif stat.S_ISDIR(before.st_mode):
        # 缺少整條祖先拒絕 symlink 的原生能力時，保留既有嚴格走訪。
        value.update(kind='directory', children={child.name: stamp(child) for child in sorted(path.iterdir())})
    else:
        require(before.st_nlink == 1, 'preservation hardlink refused')
        value.update(kind='file', sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    after = path.lstat()
    require((before.st_dev, before.st_ino, before.st_mode, before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
            (after.st_dev, after.st_ino, after.st_mode, after.st_size, after.st_mtime_ns, after.st_ctime_ns),
            'preservation changed during read')
    return value


def _json(path):
    return _controller()._read_json_file(path, 'preservation identity')



def _publication_clear(state):
    """未決發布仍由原 Publisher 收斂；不得先搬走它需要的稿件。"""
    require(not os.path.lexists(Path(state) / 'push-outcome-unresolved.json'),
            'PUBLICATION_RECOVERY_REQUIRED: unresolved publication; preserve original owner inputs')



_RESTORED_RECEIPT = (Path.home() / 'Documents' / 'pantheon-control-v1583e-20261208'
                     / 'publisher-guard-receipt.json')
_RESTORATION_SHA256 = '2f7c5a85ba80b3e0bb4e7761f0dd4425ee496ab9ac4ee9dcbeb78af4bd234787'


def _restored_entries(identity, entries):
    """僅對已逐檔核對的歷史副本換算檔案編號，保留原收據與所有其他欄位。"""
    activation = _controller()._pg_activation()
    proof_path = _RESTORED_RECEIPT.with_name('v1583e-restore-20261227.json')
    fingerprint = _fingerprint(proof_path)
    sealed = activation.capture_file_identity(proof_path)
    require(sealed['sha256'] == _RESTORATION_SHA256, 'historical restoration proof changed')
    proof = activation.load_action_receipt(proof_path)
    require(fingerprint is not None and _fingerprint(proof_path) == fingerprint
            and activation.file_identity_matches(sealed)
            and identity['sha256'] == proof['receipt_sha256'],
            'historical restoration proof mismatch')
    numbers = proof['inodes']

    def restored(item):
        number = numbers.get(str(item['inode']))
        require(type(number) is int and number > 0, 'unverified historical file')
        result = {**item, 'inode': number}
        if item['kind'] == 'directory':
            result['children'] = {name: restored(child) for name, child in item['children'].items()}
        return result

    return ([{**entry, 'identity': restored(entry['identity'])} for entry in entries],
            (proof_path, fingerprint))


def _restoration_unchanged(view):
    """快取只能保留首次觀測值；使用與退出前均讀回真正的證明檔。"""
    proof = view.get('restoration')
    return proof is None or (proof[1] is not None and _fingerprint(proof[0]) == proof[1])


def _same_history_view(first, other):
    """快取、跨列與scope只可引用同一份收據及復原證明權威。"""
    return (first['identity'] == other['identity']
            and first.get('restoration') == other.get('restoration'))


def historical_view_unchanged(view):
    """沿原查詢出口同時核收據與既有復原證明，不另建權威。"""
    return (_controller()._pg_activation().file_identity_matches(view['identity'])
            and _restoration_unchanged(view))


def _historical_stamp_matches(observed, recorded, *, archived=False):
    """已讀回的歷史保全比對持久欄位；本次交易仍沿 stamp 全欄位封印。"""
    if (not isinstance(recorded, dict) or observed.keys() != recorded.keys()
            or any(type(recorded.get(key)) is not int or recorded[key] <= 0
                   for key in ('device', 'inode'))):
        return False
    expected = {**recorded, 'device': observed['device']}
    # 封存副本可跨碟；完整內容、權限及子集合仍逐一比對。現役登記不適用。
    if archived:
        expected['inode'] = observed['inode']
    if observed['kind'] == 'directory':
        children = recorded.get('children')
        if (not isinstance(children, dict) or observed['children'].keys() != children.keys()
                or not all(_historical_stamp_matches(value, children[name], archived=archived)
                           for name, value in observed['children'].items())):
            return False
        expected['children'] = observed['children']
    return observed == expected


_HISTORICAL_PROOFS: ContextVar[dict | None] = ContextVar("historical_preservation_proofs", default=None)


def _proof_scope_live(scope):
    return (scope is not None and scope["active"] and scope["pid"] == os.getpid()
            and scope["thread"] == threading.get_ident()
            and scope["journal"]._locks is scope["locks"]
            and scope["journal"]._scope_active
            and scope["journal"].repo_root == scope["repo"]
            and scope["journal"]._state_root == scope["state"])


def history_proof_context(repo, queue, state):
    """每次原查詢核 roots 與現有 SH；缺證即維持完整驗證。"""
    scope = _HISTORICAL_PROOFS.get()
    if (not _proof_scope_live(scope) or state != scope["state"]
            or (repo is not None and repo not in scope["repos"])):
        return None
    runtime = _controller().runtime_manifest
    fds = runtime.runtime_work_pass_fds()
    if not fds:
        return None
    runtime._verify_work_lease(fds[0], state / "runtime-work.lock")
    return {"scope": scope, "queue": queue}


@contextmanager
def historical_proof_scope(journal, locks, repos):
    """只借現有 publisher 鎖生命週期；放鎖前完整複驗原件，例外亦同。"""
    proofs = {}
    scope = {"proofs": proofs, "receipts": {}, "active": True, "journal": journal, "locks": locks,
             "repo": journal.repo_root, "repos": repos, "state": journal._state_root,
             "pid": os.getpid(), "thread": threading.get_ident()}
    token = _HISTORICAL_PROOFS.set(scope)
    try:
        yield
    finally:
        scope["active"] = False  # 複製出去的 context 也立即失效。
        _HISTORICAL_PROOFS.set(None)
        try:
            views = {}
            require(all(historical_view_unchanged(view) for view in scope['receipts'].values()), 'preserved receipt changed during lock scope')
            for path, proof in proofs.items():
                require(_controller()._pg_activation().file_identity_matches(proof['registry']),
                        'preserved registry changed during lock scope')
                _reserved_registry(path, proof['row'], views, historical=True, expected_stamps=proof['stamps'])
            require(views.keys() == scope['receipts'].keys()
                    and all(_same_history_view(view, views[path])
                            and historical_view_unchanged(view)
                            for path, view in scope['receipts'].items()),
                    'preserved receipt changed during scope recheck')
        finally:
            _HISTORICAL_PROOFS.reset(token)


# 本行程已完整讀過內容的歷史保全；只存比對值，不落盤、不跨行程。
_VERIFIED_HISTORY = {'owner': None, 'rows': {}, 'prepared': False}
_FINGERPRINT_FIELDS = ('st_dev', 'st_ino', 'st_mode', 'st_uid', 'st_nlink',
                       'st_size', 'st_mtime_ns', 'st_ctime_ns')


def _verified_history():
    """只有本行程持有原生 SH 租約時可沿用；換行程或換 state root 一律重驗。"""
    runtime = _controller().runtime_manifest
    lease, root = runtime._WORK_LEASE.get(), runtime._WORK_LEASE_ROOT.get()
    if lease is None or root is None:
        return None
    try:
        runtime._verify_work_lease(lease, root / 'runtime-work.lock')
    except (OSError, ValueError):
        return None  # 租約已關閉或漂移：不沿用，回到完整驗證。
    owner = (os.getpid(), root)
    if _VERIFIED_HISTORY['owner'] != owner:
        _VERIFIED_HISTORY.update(owner=owner, rows={}, prepared=False)
    return _VERIFIED_HISTORY['rows']


def _fingerprint(path):
    """整棵樹的 inode、權限、大小與修改／變更時間；讀不到或路徑非正規即回 None。"""
    digest = hashlib.sha256()

    def add(name, info):
        digest.update(repr((name, *(getattr(info, field) for field in _FINGERPRINT_FIELDS))).encode())

    def walk(directory, prefix):
        with os.scandir(directory) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
        for entry in children:
            info = entry.stat(follow_symlinks=False)
            add(prefix + entry.name, info)
            if stat.S_ISDIR(info.st_mode):
                walk(entry.path, prefix + entry.name + '/')

    try:
        if os.path.realpath(path, strict=True) != str(path):
            return None
        info = os.lstat(path)
        add('', info)
        if stat.S_ISDIR(info.st_mode):
            walk(path, '')
    except OSError:
        return None
    return digest.digest()


def _unchanged_since_verified(known, row, views):
    """完整驗過之後沒有任何檔案被動過才成立；有疑義回 False，由原完整驗證裁決。"""
    if known is None or known['row'] != row:
        return False
    receipt = Path(known['receipt']['path'])
    if receipt in views:
        if not _same_history_view(views[receipt], known['view']):
            return False
    elif not _controller()._pg_activation().file_identity_matches(known['receipt']):
        return False
    if any(_fingerprint(path) != value for path, value in known['fingerprints']):
        return False
    views.setdefault(receipt, known['view'])
    return True


def prepare_history(queue, state, stop_check):
    """取得 publisher 鎖之前先完整讀過歷史保全；鎖內只需證明其後沒有變動。

    這裡不下結論：任何異常都留給鎖內原路徑重驗並回報原錯誤。
    同一行程只做一次；stop_check 在守門員要停線時上拋，不讓長時間讀取拖住停線。
    """
    runtime = _controller().runtime_manifest
    if runtime._WORK_LEASE.get() is None or runtime._WORK_LEASE_ROOT.get() != state:
        return
    stop_check()
    if _verified_history() is None or _VERIFIED_HISTORY['prepared']:
        return
    views = {}
    for index, path in enumerate(sorted((queue / 'runs').glob('*.json'))):
        if index % 32 == 31:
            stop_check()
        try:
            row = json.loads(path.read_bytes())
            if isinstance(row, dict) and row.get('runtime_preservation') is not None:
                _reserved_registry(path, row, views, historical=True)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            continue
    _VERIFIED_HISTORY['prepared'] = True


def _reserved_registry(path, row, receipt_views=None, *, historical=False, proof_context=None, expected_stamps=None):
    """只承認原 receipt 已讀回的 failed 身分，不建立另一份身分表。"""
    c = _controller()
    scope = proof_context["scope"] if historical and proof_context is not None else None
    proofs = scope["proofs"] if (_proof_scope_live(scope)
             and path.parent == proof_context["queue"] / "runs") else None
    if proofs is not None and path in proofs:
        proof = proofs[path]
        require(row == proof['row'] and c._pg_activation().file_identity_matches(proof['registry']),
                'preserved registry changed during lock scope')
        receipt = proof['view']['identity']
        require(_restoration_unchanged(proof['view']), 'historical restoration proof changed')
        if receipt_views is None:
            require(historical_view_unchanged(proof['view']), 'preserved registry receipt drift')
        else:
            prior_view = receipt_views.setdefault(Path(receipt['path']), proof['view'])
            require(_same_history_view(prior_view, proof['view']) and _restoration_unchanged(prior_view),
                    'preserved receipt changed during lock scope')
        return row['identity_envelope']
    views = receipt_views if receipt_views is not None else {}
    verified = _verified_history() if historical else None
    known = verified.get(path) if verified is not None else None
    if _unchanged_since_verified(known, row, views):
        require(expected_stamps is None or known['stamps'] == expected_stamps,
                'preserved historical object changed after verification')
        _remember_proof(path, row, views[Path(known['receipt']['path'])], scope, proofs, proof_context, known['stamps'])
        return row['identity_envelope']
    stamp_matches = _historical_stamp_matches if historical else operator.eq
    marker = row.get('runtime_preservation')
    require(isinstance(marker, dict) and set(marker) == {'receipt', 'original_registry', 'original_registry_sha256'},
            'preserved registry authority UNKNOWN')
    # 只限這次 inventory 共用已驗原件；退出前仍核完整 file identity。
    receipt_path = Path(marker['receipt'])
    if 'sources' not in views.get(receipt_path, {}):
        activation = c._pg_activation()
        identity = activation.capture_file_identity(receipt_path)
        prior = activation.load_action_receipt(receipt_path)
        require(activation.file_identity_matches(identity)
                and views.get(receipt_path, {}).get('identity', identity) == identity,
                'preserved registry receipt changed during read')
        require(c._json_digest(prior['plan']) == prior.get('plan_digest'), 'preserved registry plan drift')
        entries = prior['plan']['inflight_preservation']['entries']
        restoration = None
        if historical and receipt_path == _RESTORED_RECEIPT:
            entries, restoration = _restored_entries(identity, entries)
        sources, destinations, events = {}, {}, {}
        for entry in entries:
            if 'reservation' in entry:
                sources.setdefault(entry['source'], []).append(entry)
            destinations.setdefault((entry['destination'], entry['owner']), []).append(entry)
        for event in prior['events']:
            if event['action'] == 'preserve-inflight':
                events.setdefault(event.get('source'), []).append(event)
        candidate_view = {'identity': identity, 'restoration': restoration, 'state_root': prior['plan'].get('state_root'),
                          'queue_root': prior['plan']['inflight_preservation'].get('queue_root'), 'sources': sources,
                          'destinations': destinations, 'events': events}
        require(receipt_path not in views or _same_history_view(views[receipt_path], candidate_view),
                'preserved receipt changed during view reuse')
        views[receipt_path] = candidate_view
    view = views[receipt_path]
    require(_restoration_unchanged(view), 'historical restoration proof changed')
    matches = view['sources'].get(str(path), [])
    require(len(matches) == 1, 'preserved registry owner UNKNOWN')
    entry = matches[0]
    require(row == entry['reservation'] and row.get('status') == 'failed'
            and marker['original_registry'] == entry['destination']
            and marker['original_registry_sha256'] == entry['identity']['sha256']
            and Path(marker['receipt']) == Path(entry['destination']).parent.parent / 'publisher-guard-receipt.json',
            'preserved registry identity drift')
    # 指紋先於讀內容取得：日後指紋相同，即證明從讀內容前到當下都未變動。
    fingerprints = [(item, _fingerprint(item)) for item in
                    (path, Path(entry['destination']), Path(row['run_dir']))] if verified is not None else []
    if verified is not None and view.get('restoration') is not None:
        fingerprints.append(view['restoration'])
    observed = {item: stamp(item) for item in
                (path, Path(entry['destination']), Path(row['run_dir']))}
    # 收據與既有復原證明也屬本程序／本鎖首次觀測，不可同內容換實體。
    observed[receipt_path] = view['identity']
    if view.get('restoration') is not None:
        proof_path, proof_fingerprint = view['restoration']
        current_fingerprint = _fingerprint(proof_path)
        require(current_fingerprint is not None and current_fingerprint == proof_fingerprint,
                'historical restoration proof changed')
        observed[proof_path] = current_fingerprint
    def archived_matches(value, recorded):
        return (_historical_stamp_matches(value, recorded, archived=True)
                if historical else value == recorded)
    events = view['events'].get(str(path), [])
    require(len(events) == 1 and events[0].get('outcome') == 'READBACK'
            and events[0].get('registry_reserved') is True
            and stamp_matches(observed[path], events[0].get('reservation_identity'))
            and archived_matches(observed[Path(entry['destination'])], entry['identity']),
            'preserved registry readback drift')
    artifacts = view['destinations'].get((row.get('run_dir'), row['run_id']), [])
    require(len(artifacts) == 1
            and archived_matches(observed[Path(row['run_dir'])], artifacts[0]['identity']),
            'preserved run artifact drift')
    # 初次完整讀回後，程序／鎖內的觀測身分必須連續；同內容換 inode 仍拒絕。
    for prior_stamps in (known['stamps'] if known is not None else None, expected_stamps):
        require(prior_stamps is None or observed == prior_stamps,
                'preserved historical object changed after verification')
    if receipt_views is None:
        require(historical_view_unchanged(view), 'preserved registry receipt drift')
    if verified is not None:
        verified.pop(path, None)
        if all(value is not None for _, value in fingerprints):
            verified[path] = {'row': copy.deepcopy(row), 'receipt': view['identity'],
                              'state_root': view['state_root'], 'queue_root': view['queue_root'],
                              'fingerprints': fingerprints, 'stamps': observed, 'view': view}
    _remember_proof(path, row, view, scope, proofs, proof_context, observed)
    return row['identity_envelope']


def _remember_proof(path, row, view, scope, proofs, proof_context, observed):
    """同一把鎖內後續查詢共用；第一次看到的收據身分不可被替換。"""
    if (proofs is not None and view['state_root'] == str(scope['state'])
            and proof_context['queue'] == Path(str(view['queue_root']))):
        receipt_path = Path(view['identity']['path'])
        first_view = scope['receipts'].setdefault(receipt_path, view)
        require(_same_history_view(first_view, view) and _restoration_unchanged(first_view),
                'preserved receipt changed during lock scope')
        proofs[path] = {'row': copy.deepcopy(row),
                        'registry': _controller()._pg_activation().capture_file_identity(path),
                        'view': first_view, 'stamps': copy.deepcopy(observed)}

def inventory(request, manifest):
    """唯讀列舉原 Coordinator registry 與 Runner 可執行檔，不以 published 跳過 namespace。"""
    from scripts import agy_gemini_coordinator as coordinator
    from scripts import agy_gemini_outbox as outbox
    c = _controller()
    queue = Path(manifest['queue_root'])
    state = Path(manifest['publisher_state_root'])
    _publication_clear(state)
    require(queue.resolve(strict=True) == queue and queue.is_dir(), 'queue authority UNKNOWN')
    ledger_path = state / 'ledger.json'
    ledger = _json(ledger_path) if os.path.lexists(ledger_path) else {'schema_version': 1}
    require(ledger.get('schema_version') == 1, 'publisher ledger schema UNKNOWN')
    namespaces, selected, owners, retained, ledger_evidence = {}, {}, [], [], {}
    receipt_views = {}

    def add(path, owner):
        path = Path(path)
        require(not any(path == root or path in root.parents or root in path.parents for root in
                (request.source_repo, Path(manifest['actor_root']), state, request.transaction_root)),
                'preservation overlaps protected root')
        if str(path) in selected:
            require(selected[str(path)]['owner'] == owner, 'preservation duplicate owner')
            return
        selected[str(path)] = {'source': str(path), 'owner': owner, 'identity': stamp(path)}

    # ledger 的 run_id 可擁有已發布但 registry 已不在的殘留 request。
    for descriptor in c.LEDGER_COLLECTION_DESCRIPTORS:
        entries = ledger.get(descriptor.key, [])
        require(isinstance(entries, list), 'publisher ledger collection UNKNOWN')
        for entry in entries:
            require(isinstance(entry, dict) and isinstance(entry.get('run_id'), str), 'ledger run owner UNKNOWN')
            run_id = entry['run_id']
            evidence = c._publisher_ledger_evidence(type('LedgerRoot', (), {'publisher_state_root': state})(), run_id)
            namespace = hashlib.sha256(run_id.encode()).hexdigest()[:24]
            require(namespace not in namespaces, 'ledger duplicate run namespace')
            namespaces[namespace] = (run_id, evidence['lane'])
            ledger_evidence[namespace] = evidence
    runs = queue / 'runs'
    if os.path.lexists(runs):
        require(runs.resolve(strict=True) == runs and runs.is_dir(), 'run registry UNKNOWN')
        for path in sorted(runs.iterdir()):
            require(path.suffix == '.json' and path.is_file() and not path.is_symlink(), 'run registry residue UNKNOWN')
            row = _json(path)
            run_id = row.get('run_id')
            require(isinstance(run_id, str) and c.SAFE_ID_PATTERN.fullmatch(run_id) and
                    row.get('status') in c.PRESERVABLE_RUN_STATUSES, 'run identity/status UNKNOWN')
            namespace = hashlib.sha256(run_id.encode()).hexdigest()[:24]
            require(path.name == namespace + '.json', 'run registry filename identity mismatch')
            if row.get('runtime_preservation') is not None:
                require(namespace not in namespaces, 'reserved run unexpectedly published')
                marker = row['runtime_preservation']
                historical = (isinstance(marker, dict) and
                              marker.get('receipt') != str(c._pg_receipt_path(request)))
                identity = _reserved_registry(path, row, receipt_views, historical=historical)
                owners.append({'run_id': run_id, 'status': 'failed', 'published': False,
                               'namespace': namespace, 'lane': identity['lane'],
                               'identity_source': 'same_receipt_preservation', 'identity': identity})
                retained.extend({'source': str(item), 'identity': stamp(item)}
                                for item in (path, Path(row['run_dir'])))
                # 不授權已保全 namespace 的新 executable request；晚 inbox 不會被領取。
                continue
            run_dir = Path(row.get('run_dir', ''))
            require(run_dir.is_absolute() and run_dir.resolve(strict=False) == run_dir and not run_dir.is_symlink(),
                    'run artifact authority UNKNOWN')
            if not run_dir.exists():
                require(row['status'] == 'failed' and namespace not in ledger_evidence,
                        'missing artifact is not terminal history')
                if row.get('identity_envelope') is not None:
                    identity = c._validated_run_identity_envelope_value(row['identity_envelope'])
                    source = 'current_identity_envelope'
                    lifecycle = 'terminal_failed_tombstone'
                else:
                    identity = c._terminalized_dangling_active_identity(
                        type('QueueRoot', (), {'queue_root': queue})(), run_id, run_dir, row)
                    source, lifecycle = 'terminalization_receipt', 'terminal_abandoned'
                    proof = queue / row['dangling_active_terminalization']['receipt']
                    retained.append({'source': str(proof), 'identity': stamp(proof)})
                retained.append({'source': str(path), 'identity': stamp(path)})
                owners.append({'run_id': run_id, 'status': 'failed', 'published': False,
                               'namespace': namespace, 'lane': identity['lane'], 'identity_source': source,
                               'lifecycle': lifecycle, 'identity': identity})
                # 已結案 ID 仍保留，但不授權該 namespace 的可執行殘留。
                continue
            require(run_dir.is_dir(), 'run artifact authority UNKNOWN')
            brief = _json(run_dir / 'brief.json')
            require(brief.get('run_id') == run_id, 'run brief owner mismatch')
            # 舊 reader 可由 brief＋既有 lane 還原身分；不把缺新欄位視為未知。
            normalized = dict(brief)
            if normalized.get('mode') == 'translate_existing' and normalized.get('lane') is None:
                normalized['lane'] = row.get('lane')
            identity = c._run_identity_from_brief(normalized)
            if row.get('identity_envelope') is not None:
                c._validated_run_identity_envelope(row['identity_envelope'], normalized, row.get('lane'))
                require(row['identity_envelope'] == identity, 'run identity envelope mismatch')
            require(row.get('lane', identity['lane']) == identity['lane'], 'run lane mismatch')
            terminal_ledger = namespace in ledger_evidence
            published = terminal_ledger and ledger_evidence[namespace]['lifecycle'] != 'superseded_create'
            if terminal_ledger:
                c._validated_ledger_history_identity(run_id, normalized, ledger_evidence[namespace])
                require(namespaces[namespace][0] == run_id and row['status'] == 'complete' and
                        namespaces[namespace][1] in (None, identity['lane']), 'ledger/run lifecycle mismatch')
            namespaces[namespace] = (run_id, identity['lane'])
            owners.append({'run_id': run_id, 'status': row['status'], 'published': published,
                           'namespace': namespace, 'lane': identity['lane'],
                           'identity_source': 'identity_envelope' if row.get('identity_envelope') else 'legacy_brief',
                           'identity': identity,
                           'lifecycle': ledger_evidence[namespace]['lifecycle'] if terminal_ledger else row['status']})
            if terminal_ledger:
                retained.extend({'source': str(item), 'identity': stamp(item)} for item in (path, run_dir))
            if not terminal_ledger:
                add(path, run_id)
                add(run_dir, run_id)
    roots = [queue]
    lanes = queue / 'lanes'
    if os.path.lexists(lanes):
        require(lanes.resolve(strict=True) == lanes and lanes.is_dir(), 'lane roots UNKNOWN')
        for lane in sorted(lanes.iterdir()):
            require(lane.name in coordinator.CONTENT_LANES and lane.resolve(strict=True) == lane and lane.is_dir(),
                    'unknown lane owner')
            roots.append(lane)
    for root in roots:
        for name in ('outbox', 'processing'):
            folder = root / name
            if not os.path.lexists(folder):
                continue
            require(folder.resolve(strict=True) == folder and folder.is_dir(), 'executable queue UNKNOWN')
            for path in sorted(folder.iterdir()):
                require(path.suffix == '.json' and not path.is_symlink() and path.is_file(), 'executable residue UNKNOWN')
                item = _json(path)
                try:
                    outbox.validate_external_request(item)
                except (ValueError, KeyError, TypeError) as error:
                    raise c.PromotionError('request identity UNKNOWN') from error
                require(path.stem == item['job_id'] and item['namespace'] in namespaces, 'request owner UNKNOWN')
                run_id, lane = namespaces[item['namespace']]
                require(root == queue or lane in (None, root.name), 'request lane owner mismatch')
                add(path, run_id)
                for response_folder in ('inbox', 'failed'):
                    response = root / response_folder / path.name
                    if os.path.lexists(response):
                        payload = _json(response)
                        require(payload.get('job_id') == item['job_id'] and
                                payload.get('request_sha256') == item['request_sha256'], 'response identity mismatch')
                        add(response, run_id)
    paths = sorted(selected)
    source_paths = set(paths)
    require(not any(str(parent) in source_paths for path in paths for parent in Path(path).parents),
            'preservation overlapping artifacts')
    for index, path in enumerate(paths):
        selected[path]['destination'] = str(request.transaction_root / 'preserved-inflight' / f'{index:06d}')
        require(selected[path]['identity']['device'] == request.transaction_root.parent.stat().st_dev,
                'preservation cross-device rename refused')
    # 原 registry 以 failed 身分原位留存；原 bytes/inode 由原子交換保全。
    for entry in selected.values():
        path = Path(entry['source'])
        if path.parent != runs:
            continue
        original = _json(path)
        identity = next(owner['identity'] for owner in owners if owner['run_id'] == entry['owner'])
        artifact = selected.get(original['run_dir'])
        require(artifact is not None, 'registry artifact preservation authority missing')
        reservation = dict(original)
        reservation.pop('result', None)
        reservation.pop('last_job_id', None)
        reservation.update(schema_version=1, status='failed', run_dir=artifact['destination'],
                           identity_envelope=identity, routing_schema_version=1,
                           mode=identity['mode'], lane=identity['lane'], error_type='RuntimeCutoverPreserved',
                           runtime_preservation={'receipt': str(c._pg_receipt_path(request)),
                               'original_registry': entry['destination'],
                               'original_registry_sha256': entry['identity']['sha256']})
        entry['reservation'] = reservation
    for view in receipt_views.values():
        require(c._pg_activation().file_identity_matches(view['identity']), 'preserved registry receipt drift')
    return {'scope': 'all-registered-runs-and-owned-executable-requests' , 'runs': owners,
            'retained': retained, 'entries': list(selected.values()), 'ledger': stamp(ledger_path) if ledger_path.exists() else None,
            'ledger_path': str(ledger_path), 'queue_root': str(queue)}


def _rename_exclusive(source, destination):
    """沿主機原生 no-replace rename，未知平台直接拒絕。"""
    c = _controller()
    lib = c._rp_libc()
    if hasattr(lib, 'renamex_np'):
        fn = lib.renamex_np
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = fn(os.fsencode(source), os.fsencode(destination), 4)
    else:
        require(hasattr(lib, 'renameat2'), 'exclusive rename unavailable')
        fn = lib.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = fn(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    if result != 0:
        raise c.PromotionError(f'exclusive preservation rename refused: errno={ctypes.get_errno()}')



def _exchange(source, destination):
    """沿原控制器的 native 原子交換；registry 在任何時點都不缺席。"""
    lib = _controller()._rp_libc()
    if hasattr(lib, 'renamex_np'):
        fn = lib.renamex_np
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = fn(os.fsencode(source), os.fsencode(destination), 2)
    else:
        require(hasattr(lib, 'renameat2'), 'atomic registry exchange unavailable')
        fn = lib.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = fn(-100, os.fsencode(source), -100, os.fsencode(destination), 2)
    require(result == 0, f'atomic registry exchange refused: errno={ctypes.get_errno()}')


def _reserve_registry(request, receipt, entry, event, *, defer_readback=False):
    """可重入的 original↔failed 交換；未知組合保留兩端並拒絕。"""
    c = _controller()
    source, destination = Path(entry['source']), Path(entry['destination'])
    require(os.path.lexists(source), 'reserved registry missing; run identity must remain allocated')
    actual = stamp(source)
    target = stamp(destination) if os.path.lexists(destination) else None
    if actual == entry['identity']:
        require(event is None or event.get('outcome') == 'INTENT', 'reserved registry source regressed')
        if event is None:
            require(target is None, 'unowned registry exchange destination')
            event = c._pg_event(request, receipt, 'preserve-inflight', **entry)
        if target is None:
            require('reservation_identity' not in event, 'reserved after-image disappeared')
            # 原 atomic writer 先 fsync 完整 after-image，再以一次交換保留唯一原件。
            c._pg_activation()._write_private_json(destination, entry['reservation'])
            target = stamp(destination)
        require(target['kind'] == 'file' and _json(destination) == entry['reservation'],
                'registry exchange after-image UNKNOWN')
        if 'reservation_identity' in event:
            require(event['reservation_identity'] == target, 'registry after-image identity drift')
        else:
            event['reservation_identity'] = target
            c._pg_save(request, receipt)
        _exchange(source, destination)
    else:
        require(event is not None and event.get('reservation_identity') == actual
                and target == entry['identity'], 'registry exchange state UNKNOWN; preserve originals')
    c._pg_activation()._fsync_directory(source.parent)
    c._pg_activation()._fsync_directory(destination.parent)
    require(stamp(source) == event['reservation_identity'] and _json(source) == entry['reservation']
            and stamp(destination) == entry['identity'], 'registry exchange readback mismatch')
    if event.get('outcome') != 'READBACK':
        c._pg_finish(request, receipt, event, identity=entry['identity'], registry_reserved=True,
                     _defer_write=defer_readback)

def _ledger_unchanged(plan):
    path = Path(plan['ledger_path'])
    require((stamp(path) if os.path.lexists(path) else None) == plan['ledger'], 'published ledger drift before admission')


def _prepare_preservation_batch(request, receipt, entries):
    """先耐久全部 INTENT 與交換身分，才允許任一原件移動。"""
    c = _controller()
    by_source = {}
    for event in receipt['events']:
        if event['action'] == 'preserve-inflight':
            source = event.get('source')
            require(source not in by_source, 'duplicate preservation INTENT')
            by_source[source] = event
    added = False
    for entry in entries:
        if entry['source'] not in by_source:
            require(os.path.lexists(entry['source']) and not os.path.lexists(entry['destination']),
                    'unowned preservation destination or missing source')
            by_source[entry['source']] = c._pg_event(
                request, receipt, 'preserve-inflight', _defer_write=True, **entry)
            added = True
    if added:
        c._pg_save(request, receipt)
    changed = False
    for entry in entries:
        if 'reservation' not in entry:
            continue
        event = by_source[entry['source']]
        source, destination = Path(entry['source']), Path(entry['destination'])
        require(os.path.lexists(source), 'reserved registry missing; run identity must remain allocated')
        actual = stamp(source)
        target = stamp(destination) if os.path.lexists(destination) else None
        if actual == entry['identity']:
            require(event.get('outcome') == 'INTENT', 'reserved registry source regressed')
            if target is None:
                require('reservation_identity' not in event, 'reserved after-image disappeared')
                c._pg_activation()._write_private_json(destination, entry['reservation'])
                target = stamp(destination)
            require(target['kind'] == 'file' and _json(destination) == entry['reservation'],
                    'registry exchange after-image UNKNOWN')
            if 'reservation_identity' in event:
                require(event['reservation_identity'] == target, 'registry after-image identity drift')
            else:
                event['reservation_identity'] = target
                changed = True
        else:
            require(event.get('reservation_identity') == actual and target == entry['identity'],
                    'registry exchange state UNKNOWN; preserve originals')
    if changed:
        c._pg_save(request, receipt)
    return by_source


def preserve(request, receipt, manifest):
    """由原 apply/recover 在同一 EX 內逐件執行；中斷只按同一 INTENT 對帳。"""
    c = _controller()
    c.runtime_manifest.assert_runtime_shutdown_lease(Path(manifest['publisher_state_root']))
    _publication_clear(manifest['publisher_state_root'])
    plan = receipt['plan']['inflight_preservation']
    _ledger_unchanged(plan)
    for item in plan['retained']:
        require(stamp(Path(item['source'])) == item['identity'], 'published run artifact drift')
    parent = request.transaction_root / 'preserved-inflight'
    if not os.path.lexists(parent):
        parent.mkdir(mode=0o700)
        c._pg_activation()._fsync_directory(parent.parent)
    require(parent.resolve(strict=True) == parent and parent.is_dir() and parent.stat().st_uid == os.getuid()
            and stat.S_IMODE(parent.stat().st_mode) == 0o700, 'preservation destination UNKNOWN')
    events = _prepare_preservation_batch(request, receipt, plan['entries'])
    for entry in plan['entries']:
        source, destination = Path(entry['source']), Path(entry['destination'])
        event = events[entry['source']]
        if 'reservation' in entry:
            _reserve_registry(request, receipt, entry, event, defer_readback=True)
            continue
        src, dst = os.path.lexists(source), os.path.lexists(destination)
        require(src != dst, 'preservation both present or both missing; preserve originals')
        if src:
            require(event is None or event.get('outcome') == 'INTENT', 'preserved source reappeared')
            require(stamp(source) == entry['identity'], 'preservation source drift')
            if event is None:
                event = c._pg_event(request, receipt, 'preserve-inflight', **entry)
            _rename_exclusive(source, destination)
        else:
            require(event is not None, 'unowned preservation destination')
        c._pg_activation()._fsync_directory(source.parent)
        c._pg_activation()._fsync_directory(destination.parent)
        require(not os.path.lexists(source) and stamp(destination) == entry['identity'], 'preservation readback mismatch')
        if event.get('outcome') != 'READBACK':
            c._pg_finish(request, receipt, event, identity=entry['identity'], _defer_write=True)
    # marker 驗讀必須看到磁碟上的 READBACK，不以記憶體結果冒充提交。
    c._pg_save(request, receipt)
    # 重建剩餘 inventory，不能讓新 request／重新出現的 run 混進准入。
    remaining = inventory(request, manifest)
    require(remaining['entries'] == [], 'late executable work appeared before admission')
    _ledger_unchanged(plan)
    _publication_clear(manifest['publisher_state_root'])
    receipt['inflight_preserved'] = True
    c._pg_save(request, receipt)


def verify(request, receipt):
    """已准入只驗封存位元；不搬走下一輪新工作或晚回件。"""
    verify_closed_history(request, receipt)
    _publication_clear(Path(receipt['plan']['inflight_preservation']['ledger_path']).parent)
    receipt_views = {}
    for entry in receipt['plan']['inflight_preservation']['entries']:
        if 'reservation' in entry:
            _reserved_registry(Path(entry['source']), _json(Path(entry['source'])), receipt_views)
        require(stamp(Path(entry['destination'])) == entry['identity'], 'retained inflight artifact drift')
    for view in receipt_views.values():
        require(_controller()._pg_activation().file_identity_matches(view['identity']),
                'preserved registry receipt drift')


def _history_bytes(path, expected=None):
    """讀取前後皆封印同一私密原件。"""
    a = _controller()._pg_activation()
    identity = a.capture_file_identity(path)
    require(expected is None or identity == expected, 'closed history identity drift')
    raw = path.read_bytes()
    require(a.capture_file_identity(path) == identity, 'closed history changed during read')
    return identity, raw




def closed_history_plan(request, old, receipt=None):
    """只在原受控保全交易驗明舊安裝世代的完整結案，普通工作入口仍用原 reader。"""
    c = _controller()
    if receipt is not None and 'closed_capacity_history' in receipt['plan']:
        plan = receipt['plan']['closed_capacity_history']
        verify_closed_history(request, receipt)
        return plan
    if not c._pg_preservation_required(request):
        return None
    path = Path(old['queue_root']) / 'capacity-guard-state.json'
    if not os.path.lexists(path):
        return None
    current = _json(path)
    incident = current.get('recovery_incident')
    supported = {c.runtime_manifest.ATTENDED_CAPACITY_INCIDENT,
                 c.runtime_manifest.RESTART_RESERVE_CAPACITY_INCIDENT,
                 c.runtime_manifest.FF9_CAPACITY_INCIDENT}
    if not isinstance(incident, dict) or incident.get('incident_id') not in supported:
        # 僅承接清單內且通過原結案查核的事故；其他事故仍保留原檔。
        return None
    cap = c._pg_capacity_stop()
    a = c._pg_activation()
    require(current.get('status') == 'PASS' and isinstance(incident, dict)
            and incident.get('status') == 'RECOVERED'
            and incident.get('incident_id') in supported
            and current.get('reasons') == [] and current.get('telemetry_gaps') == [],
            'closed history requires complete healthy recovered incident')
    observed = cap.inspect(old, allow_closed=True)
    require(observed['closed'] is True, 'closed history is not closed')
    cap._sync_closed(path, current, incident)
    before, raw = _history_bytes(path)
    terminal = Path(incident['attended_recovery']['handoff']['plan']['request']['transaction_root']) / 'publisher-guard-receipt.json'
    original = a.load_action_receipt(terminal)
    require(any(row.get('action') == 'finalize-capacity-stop-handoff'
                and row.get('outcome') == 'READBACK' and row.get('closed') is True
                for row in original.get('events', [])), 'closed history outer terminal READBACK missing')
    result = {'before': before, 'before_sha256': hashlib.sha256(raw).hexdigest(),
              'old_manifest': a.capture_file_identity(request.old_manifest_path),
              'terminal_receipt': a.capture_file_identity(terminal), 'authority': observed['authority'],
              'archive': str(request.transaction_root / 'verified-closed-capacity.original.json'),
              'after_image': str(request.transaction_root / 'verified-closed-capacity.ordinary.json')}
    _history_bytes(path, before)
    return result


def _history_rows(receipt, action):
    rows = [row for row in receipt.get('events', []) if row.get('action') == action]
    require(len(rows) <= 1, 'closed history duplicate action')
    return rows[0] if rows else None


def _history_payload(data):
    import json
    return (json.dumps(data, sort_keys=True, separators=(',', ':')) + '\n').encode()


def _history_sample_ok(data):
    """沿原 Guard 的容量、檔案、reserve 與感測閾值核對可恢復狀態。"""
    import math
    guard = _controller()._pg_capacity_stop().guard
    require(all(data.get(key) is True for key in ('capacity_available', 'rss_available', 'swap_available')),
            'closed history capacity telemetry UNKNOWN')
    for key in ('bytes', 'file_count', 'disk_total_bytes', 'admission_available_bytes'):
        require(type(data.get(key)) is int and data[key] >= 0, 'closed history invalid capacity sample')
    require(data['bytes'] <= guard.MAX_BYTES and data['file_count'] <= guard.MAX_FILE_COUNT
            and data['admission_available_bytes'] >= max(guard.HOST_RESERVE_MIN_BYTES,
                                                       (data['disk_total_bytes'] + 9) // 10),
            'closed history capacity budget exceeded')
    epoch = data.get('sampled_epoch')
    require(type(epoch) in (int, float) and math.isfinite(epoch), 'closed history sample epoch UNKNOWN')


def _history_create(path, raw):
    """只建立新原件；中斷留下的異常內容不覆寫。"""
    a = _controller()._pg_activation()
    if os.path.lexists(path):
        identity, actual = _history_bytes(path)
        require(actual == raw, 'closed history existing archive/image UNKNOWN')
        return identity
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'wb', closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(descriptor)
    finally:
        os.close(descriptor)
    a._fsync_directory(path.parent)
    identity, actual = _history_bytes(path)
    require(actual == raw, 'closed history retained bytes mismatch')
    return identity


def verify_closed_history(request, receipt):
    """同收據只承認固定 before／after，准入後容許原 Guard 合法監測前進。"""
    import json
    import time
    c = _controller()
    plan = receipt['plan'].get('closed_capacity_history')
    if plan is None:
        return None
    path = Path(plan['before']['path'])
    current, raw = _history_bytes(path)
    archive = _history_rows(receipt, 'archive-closed-capacity')
    retired = _history_rows(receipt, 'retire-closed-capacity')
    if archive is not None:
        require(archive.get('before') == plan['before'] and archive.get('archive_path') == plan['archive'],
                'closed history archive intent differs from plan')
        if os.path.lexists(Path(plan['archive'])):
            identity, original = _history_bytes(Path(plan['archive']), archive.get('archive'))
            require(hashlib.sha256(original).hexdigest() == plan['before_sha256'],
                    'closed history original digest mismatch')
        else:
            require(archive['outcome'] == 'INTENT' and retired is None, 'closed history original missing')
    expected = None
    if retired is not None:
        require(archive is not None and archive.get('outcome') == 'READBACK'
                and retired.get('before') == plan['before']
                and retired.get('archive') == archive.get('archive')
                and retired.get('after_path') == plan['after_image'], 'closed history retire intent differs')
        payload = retired['after_payload']
        expected = _history_payload(payload)
        require(hashlib.sha256(expected).hexdigest() == retired['after_sha256'],
                'closed history fixed after digest mismatch')
        require(payload.get('schema_version') == 2 and payload.get('status') == 'PASS'
                and payload.get('recovery_incident') is None and payload.get('reasons') == []
                and payload.get('telemetry_gaps') == [], 'closed history after is not ordinary healthy state')
        _history_sample_ok(payload)
        if os.path.lexists(Path(plan['after_image'])):
            _, image = _history_bytes(Path(plan['after_image']), retired.get('after_image'))
            require(image == expected, 'closed history fixed after bytes mismatch')
        else:
            require(current == plan['before'] and retired.get('after_image') is None,
                    'closed history fixed after image missing')
    if current == plan['before']:
        require(retired is None or retired.get('outcome') == 'INTENT', 'closed history committed before regressed')
        require(hashlib.sha256(raw).hexdigest() == plan['before_sha256'], 'closed history before bytes changed')
        return {'status': 'BEFORE', 'current': current}
    require(archive is not None and archive.get('outcome') == 'READBACK' and retired is not None,
            'closed history current UNKNOWN without retained intent')
    if raw == expected:
        require(retired.get('after') in (None, current), 'closed history committed identity drift')
        return {'status': 'AFTER', 'current': current}
    require(retired.get('outcome') == 'READBACK' and retired.get('committed') is True
            and c._pg_handoff_published(receipt), 'closed history current is neither fixed before nor after')
    manifest = c._pg_activation().load_action_receipt(request.new_manifest_path)
    c._pg_capacity_stop_barrier(receipt, manifest)
    data = json.loads(raw)
    require(data.get('schema_version') == 2 and data.get('status') == 'PASS'
            and data.get('recovery_incident') is None and data.get('reasons') == []
            and data.get('telemetry_gaps') == [], 'closed history advanced guard is not healthy ordinary state')
    _history_sample_ok(data)
    require(retired['after_payload']['sampled_epoch'] <= data['sampled_epoch'] <= time.time(),
            'closed history advanced guard time drift')
    return {'status': 'ADVANCED', 'current': current}


def retire_closed_history(request, receipt, old):
    """原 controller 已持 EX、七服務排空後，封存結案並原子退場；可同收據續接。"""
    import time
    c = _controller()
    plan = receipt['plan'].get('closed_capacity_history')
    if plan is None:
        return None
    c.runtime_manifest.assert_runtime_shutdown_lease(Path(old['publisher_state_root']))
    cap = c._pg_capacity_stop()
    a = c._pg_activation()
    path = Path(plan['before']['path'])
    with cap.guard._state_writer_lock(path):
        status = verify_closed_history(request, receipt)
        archive = _history_rows(receipt, 'archive-closed-capacity')
        retired = _history_rows(receipt, 'retire-closed-capacity')
        if status['status'] == 'BEFORE':
            # 固定after影像不變；每次實際提交仍重驗目前容量，不能沿用中斷前的樣本。
            sample = cap.guard._snapshot(*(Path(old[key]) for key in ('queue_root', 'publisher_state_root', 'log_root')),
                                         expected_idle_labels=frozenset(c.runtime_manifest.SERVICE_LABELS))
            sample = {**sample, 'sampled_epoch': time.time()}
            _history_sample_ok(sample)
            require(a.file_identity_matches(plan['old_manifest'])
                    and a.file_identity_matches(plan['terminal_receipt']), 'closed history original authority drift')
            observed = cap.inspect(old, allow_closed=True)
            require(observed == {'authority': plan['authority'], 'closed': True}, 'closed history authority changed')
            current = _json(path)
            cap._sync_closed(path, current, current['recovery_incident'])
            _, raw = _history_bytes(path, plan['before'])
            if archive is None:
                require(not os.path.lexists(Path(plan['archive']))
                        and not os.path.lexists(Path(plan['after_image'])), 'closed history unowned retained path')
                archive = c._pg_event(request, receipt, 'archive-closed-capacity',
                                      before=plan['before'], archive_path=plan['archive'])
            identity = _history_create(Path(plan['archive']), raw)
            if archive['outcome'] != 'READBACK':
                c._pg_finish(request, receipt, archive, archive=identity)
            if retired is None:
                ordinary = {key: value for key, value in current.items() if key != 'recovery_incident'}
                ordinary.update(sample, sampled_epoch=time.time(), sampled_at=c._utc_now())
                _history_sample_ok(ordinary)
                payload = _history_payload(ordinary)
                retired = c._pg_event(request, receipt, 'retire-closed-capacity', before=plan['before'],
                    archive=identity, after_path=plan['after_image'], after_payload=ordinary,
                    after_sha256=hashlib.sha256(payload).hexdigest())
            payload = _history_payload(retired['after_payload'])
            image = _history_create(Path(plan['after_image']), payload)
            if 'after_image' not in retired:
                retired['after_image'] = image
                c._pg_save(request, receipt)
            else:
                require(retired['after_image'] == image, 'closed history after image identity drift')
            _history_bytes(path, plan['before'])
            a.maintenance_atomic(path, payload)
            a._fsync_directory(path.parent)
            status = verify_closed_history(request, receipt)
        require(status['status'] == 'AFTER', 'closed history cannot retire advanced/unknown state')
        if retired.get('outcome') != 'READBACK':
            c._pg_finish(request, receipt, retired, after=status['current'], committed=True)
        return verify_closed_history(request, receipt)
