"""只用微型合成根驗退役保存；舊 legacy RED 原件留在 maker，不重播 clone。"""
import hashlib
import json
import os
from pathlib import Path
import time
import ctypes
import stat
import plistlib
import subprocess
import sys

import pytest
from contextlib import contextmanager
from scripts import pantheon_content_runtime_promotion as promotion
from scripts import pantheon_runtime_activation as activation
from scripts import pantheon_content_runtime_manifest as runtime
from scripts import pantheon_content_capacity_guard as guard


@contextmanager
def _path_checkpoint_case(c, historical_paths=None):
    """原微型authority/EX；歷史資料只stat，可另傳入已保留fixture的22路徑。"""
    if historical_paths is None:
        parent = c['scratch']/'checkpoint-history'; parent.mkdir()
        historical_paths = []
        for index in range(22):
            path = parent/f'item-{index}.json'; path.write_bytes(b'fixture\n'); path.chmod(0o600)
            historical_paths.append(path)
    request = promotion._RetiredControllerRequest(c['tx'], Path(c['binding']['manifest_path']))
    with promotion._pg_controller_lock(request), runtime.runtime_shutdown_lease(Path(c['manifest']['publisher_state_root']),timeout_seconds=0) as fd:
        binding, manifest, _ = promotion._rp_under_lock(c['bp'], c['digest'])
        binding['_checked_historical'] = {str(p):activation._retired_file_stamp(p) for p in historical_paths}
        for label in ('dependencies','adoption'):
            path = c['scratch']/f'checkpoint-{label}.json'; path.write_bytes(b'fixture\n')
            binding['_checked_'+label] = {str(path):activation._retired_file_stamp(path)}
        baseline = activation.retired_maintenance_resources(binding); cache = {}
        def check(telemetry_cache=cache):
            return activation.retired_maintenance_checkpoint(c['bp'], c['digest'], binding, manifest, fd,
                resources=baseline, telemetry_cache=telemetry_cache)
        yield binding, cache, check, list(historical_paths)


def _assert_checkpoint_path_reuse(c, monkeypatch, historical_paths=None):
    with _path_checkpoint_case(c,historical_paths) as (binding,cache,check,paths):
        original = activation._retired_file_stamp; calls = []
        def recorded(path):calls.append(path); return original(path)
        monkeypatch.setattr(activation,'_retired_file_stamp',recorded)
        first_sample=check(); first=list(calls); calls.clear(); second_sample=check(); second=list(calls)
        assert [str(p) for p in first]==[str(p) for p in second]
        assert len(first)>=22 and all(p is q for p,q in zip(first,second))
        assert all(sum(str(p)==str(path) for p in first)==1 for path in paths)
        assert first_sample is second_sample and json.loads(json.dumps(second_sample))==second_sample
        cache.clear(); calls.clear(); check(); third=list(calls)
        historical={str(p) for p in paths}
        assert all(p is not q for p,q in zip(first,third) if str(p) in historical)


def test_checkpoint_path_objects_reused_but_every_stamp_rechecked(case,monkeypatch):
    _assert_checkpoint_path_reuse(case,monkeypatch)


@pytest.mark.parametrize('kind',['historical','dependencies','adoption','approval'])
@pytest.mark.parametrize('mutation',['metadata','inode'])
def test_checkpoint_path_reuse_does_not_cache_file_stamps(case,kind,mutation):
    with _path_checkpoint_case(case) as (binding,cache,check,paths):
        check()
        path=Path(binding['approval']['path']) if kind=='approval' else Path(next(iter(binding['_checked_'+kind])))
        before=path.lstat()
        if mutation=='metadata':os.utime(path,ns=(before.st_atime_ns,before.st_mtime_ns+1000000))
        else:
            replacement=case['scratch']/'checkpoint-replacement'; replacement.write_bytes(path.read_bytes())
            replacement.chmod(before.st_mode&0o777); os.utime(replacement,ns=(before.st_atime_ns,before.st_mtime_ns))
            os.replace(replacement,path)
        with pytest.raises(activation.RuntimeActivationError):check()


@pytest.mark.parametrize('change',['historical-name','approval-name','source-root','code-name'])
def test_checkpoint_path_keys_follow_current_inputs(case,change):
    with _path_checkpoint_case(case) as (binding,cache,check,paths):
        source=case['scratch']/'checkpoint-source'; source.mkdir(); code=source/'one.py'; code.write_bytes(b'one')
        binding['source_root']=str(source); binding['source_files']={'one.py':promotion.file_sha256(code)}
        binding['_checked_code']={'one.py':activation._retired_file_stamp(code)}
        check()
        if change=='historical-name':
            p=case['scratch']/'other-evidence';p.write_bytes(b'other')
            binding['_checked_historical']={str(p):binding['_checked_historical'][str(paths[0])]}
        elif change=='approval-name':
            p=case['scratch']/'other-go';p.write_bytes(b'other');binding['approval']['path']=str(p)
        elif change=='source-root':
            p=case['scratch']/'other-source';p.mkdir();(p/'one.py').write_bytes(b'other');binding['source_root']=str(p)
        else:
            p=source/'two.py';p.write_bytes(b'other');binding['source_files']={'two.py':promotion.file_sha256(p)}
            binding['_checked_code']={'two.py':binding['_checked_code']['one.py']}
        with pytest.raises(activation.RuntimeActivationError):check()


def test_checkpoint_path_cache_bound_does_not_drop_checks(case,monkeypatch):
    with _path_checkpoint_case(case) as (binding,cache,check,paths):
        more=[]
        for index in range(140):
            path=case['scratch']/f'cache-limit-{index}';path.write_bytes(b'x');more.append(path)
        binding['_checked_historical']={str(p):activation._retired_file_stamp(p) for p in more}
        original=activation._retired_file_stamp;calls=[]
        def recorded(path):calls.append(str(path));return original(path)
        monkeypatch.setattr(activation,'_retired_file_stamp',recorded)
        for _ in range(2):
            calls.clear();check()
            assert all(calls.count(str(p))==1 for p in more)
            assert len(cache.get('_retired_paths',{}))<=128


def test_checkpoint_without_telemetry_cache_keeps_fresh_behavior(case,monkeypatch):
    with _path_checkpoint_case(case) as (binding,cache,check,paths):
        original=activation._retired_file_stamp;calls=[]
        def recorded(path):calls.append(path);return original(path)
        monkeypatch.setattr(activation,'_retired_file_stamp',recorded)
        check(None);first=list(calls);calls.clear();check(None)
        wanted={str(p) for p in paths}
        assert [str(p) for p in first]==[str(p) for p in calls]
        assert all(p is not q for p,q in zip(first,calls) if str(p) in wanted)
        assert cache=={}


def test_checkpoint_path_reuse_keeps_birth_lease_and_resource_refresh(case,monkeypatch):
    with _path_checkpoint_case(case) as (binding,cache,check,paths):
        counts={'birth':0,'lease':0,'resources':0}
        def observed(name,fn):
            def call(*args,**kwargs):counts[name]+=1;return fn(*args,**kwargs)
            return call
        for name,attr in [('birth','_process_birth_identity'),('lease','maintenance_lease'),('resources','retired_maintenance_resources')]:
            monkeypatch.setattr(activation,attr,observed(name,getattr(activation,attr)))
        check();check();assert counts=={'birth':2,'lease':2,'resources':1}
        cache['at']=-float('inf');check();assert counts=={'birth':3,'lease':3,'resources':2}
        monkeypatch.setattr(activation,'_process_birth_identity',lambda *a,**k:'wrong-birth')
        with pytest.raises(activation.RuntimeActivationError,match='operator'):check()


def test_checkpoint_path_reuse_still_refuses_revoked_go(case):
    with _path_checkpoint_case(case) as (binding,cache,check,paths):
        check();go=json.loads(case['go_path'].read_bytes());go['revoked']=True;_write(case['go_path'],go)
        with pytest.raises(activation.RuntimeActivationError,match='go revoked'):check()


def test_creation_identity_is_durable_before_metadata_reader_can_refuse(case,monkeypatch):
    c=case;plan=_plan(c);reader=promotion._rp_restored_entry;observed=[]
    def refused(path,fd,parent_fd,leaf,**kwargs):
        if Path(path)==c['tx']/'retired-verify':
            observed.append(promotion._rp_identity(os.fstat(fd)))
            raise promotion.PromotionError('fixture metadata reader refused before owned')
        return reader(path,fd,parent_fd,leaf,**kwargs)
    monkeypatch.setattr(promotion,'_rp_restored_entry',refused)
    with pytest.raises(promotion.PromotionError,match='fixture metadata reader'):_run(c,plan)
    receipt=json.loads((c['tx']/'publisher-guard-receipt.json').read_bytes())
    pending=receipt['verification'].get('pending_directory')
    assert observed and pending and pending['relative']=='' and pending['identity']==observed[0]
    assert pending['parent']['inode']==c['tx'].stat().st_ino and pending['leaf']=='retired-verify'
    assert receipt['status']=='ARCHIVED' and receipt['removed_count']==0
    monkeypatch.setattr(promotion,'_rp_restored_entry',reader)
    assert _run(c,plan,recovering=True)['status']=='COMPLETE'


@contextmanager
def _creation_root_sample(tmp_path,monkeypatch):
    """真FD與metadata syscall；僅MACL讀值是明示替身，不建立安全grant。"""
    root=tmp_path/'retired-verify';root.mkdir(mode=0o700)
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    parent=os.open(tmp_path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    native=promotion._rp_raw_directory_attrs(fd)
    macl='11'*72;attrs={**native,promotion._RP_MACL:macl};writes=[]
    birth={'relative':'','identity':promotion._rp_identity(os.fstat(fd)),
           'parent':promotion._rp_identity(os.fstat(parent)),'leaf':root.name}
    policy={'kind':'restore-root-macl-v1','root':str(tmp_path/'source'),
            'transaction_root':str(tmp_path),'restore_root':str(root),'xattrs_hex':dict(attrs)}
    witness={'policy':policy,'birth':birth}
    context=promotion._rp_root_context(root,fd,witness)
    raw=promotion._rp_libc()
    def named(args):
        if isinstance(args[0],int):return args[0]==fd
        return os.fsdecode(args[0])==str(root)
    def listing(function):
        def invoke(*args):
            if not named(args):return function(*args)
            body=b''.join(os.fsencode(n)+b'\0' for n in attrs)
            if args[1] is not None:ctypes.memmove(args[1],body,len(body))
            return len(body)
        return invoke
    def reading(function):
        def invoke(*args):
            if not named(args):return function(*args)
            body=bytes.fromhex(attrs[os.fsdecode(args[1])])
            if args[2] is not None:ctypes.memmove(args[2],body,len(body))
            return len(body)
        return invoke
    def writing(function):
        def invoke(*args):
            writes.append(os.fsdecode(args[1]))
            assert args[1]!=b'com.apple.macl','不得對安全grant做set/remove'
            return function(*args)
        return invoke
    class Lib:
        def __init__(self):
            for name in ('listxattr','flistxattr'):setattr(self,name,listing(getattr(raw,name)))
            for name in ('getxattr','fgetxattr'):setattr(self,name,reading(getattr(raw,name)))
            for name in ('fsetxattr','fremovexattr'):setattr(self,name,writing(getattr(raw,name)))
        def __getattr__(self,name):return getattr(raw,name)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_rp_libc',Lib)
            yield root,fd,parent,context,attrs,writes,native,patch
    finally:os.close(fd);os.close(parent)


def test_creation_root_reader_setter_preserves_macl_without_grant_write(tmp_path,monkeypatch):
    with _creation_root_sample(tmp_path,monkeypatch) as (root,fd,parent,context,attrs,writes,native,patch):
        with pytest.raises(promotion.PromotionError,match='unknown xattr'):promotion._rp_metadata(root)
        expected=promotion._rp_metadata(root,_root_context=context)
        assert expected['xattrs']==attrs and len(bytes.fromhex(attrs['com.apple.macl']))==72
        expected['xattrs']=dict(native);expected['mode']=0o750;expected['mtime_ns']=1700000000123456789
        promotion._rp_set_metadata(root,expected,fd=fd,parent_fd=parent,leaf=root.name,
                                   root_context=context,preserve_creation=True)
        observed=promotion._rp_restored_entry(root,fd,parent,root.name,root_context=context)
        assert observed['metadata']=={**expected,'xattrs':attrs}
        assert promotion._rp_inventory(root,root_context=context)['']['metadata']==observed['metadata']
        assert 'com.apple.macl' not in writes
    # 離開讀值替身後，真FD reader證實測試沒有寫入MACL或其他新attr。
    reopened=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:assert promotion._rp_raw_directory_attrs(reopened)==native
    finally:os.close(reopened)


@pytest.mark.parametrize('bad',['value','length','unknown','identity','parent','scope','birth','acl'])
def test_creation_root_reader_rejects_mismatch_before_setter(tmp_path,monkeypatch,bad):
    with _creation_root_sample(tmp_path,monkeypatch) as (root,fd,parent,context,attrs,writes,native,patch):
        expected=promotion._rp_metadata(root,_root_context=context);before=os.fstat(fd)
        if bad=='value':attrs['com.apple.macl']='22'*72
        elif bad=='length':attrs['com.apple.macl']='11'*71
        elif bad=='unknown':attrs['com.apple.unknown']='ff'
        elif bad=='identity':context['identity']={**context['identity'],'inode':-1}
        elif bad=='parent':context['birth']['parent']['inode']=-1
        elif bad=='scope':context['restore_root']=str(root/'child')
        elif bad=='birth':context['birth']=None
        else:
            import struct
            original=promotion._rp_libc
            class ACL:
                def __init__(self):self.raw=original()
                def __getattr__(self,n):return getattr(self.raw,n)
                @staticmethod
                def getattrlist(path,attributes,buffer,size,options):
                    ctypes.memmove(buffer,struct.pack('=IiI',12,8,4),12);return 0
            patch.setattr(promotion,'_rp_libc',ACL)
        with pytest.raises(promotion.PromotionError):
            promotion._rp_set_metadata(root,expected,fd=fd,parent_fd=parent,leaf=root.name,root_context=context,preserve_creation=True)
        assert promotion._rp_identity(os.fstat(fd))==promotion._rp_identity(before) and not writes


@contextmanager
def _creation_grant_reads(c,monkeypatch):
    """僅自有scratch/保留根讀值注入72B MACL；所有寫入與其餘native API仍是真實。"""
    original=promotion._rp_libc;writes=[]
    def operand(value):
        if not c.get('_creation_grant_enabled',False):return False
        if not isinstance(value,int):
            p=Path(os.fsdecode(value));return p.parent==c['tx'] and p.name.startswith('retired-verify')
        actual=os.fstat(value)
        for p in c['tx'].iterdir():
            if p.name.startswith('retired-verify') and p.is_dir():
                now=p.lstat()
                if (now.st_dev,now.st_ino)==(actual.st_dev,actual.st_ino):return True
        return False
    class Lib:
        def __init__(self):
            self.raw=original()
            for n in ('listxattr','flistxattr'):setattr(self,n,self.listing(getattr(self.raw,n)))
            for n in ('getxattr','fgetxattr'):setattr(self,n,self.reading(getattr(self.raw,n)))
            for n in ('fsetxattr','fremovexattr'):setattr(self,n,self.writing(getattr(self.raw,n)))
        def __getattr__(self,n):return getattr(self.raw,n)
        def listing(self,fn):
            def call(*a):
                if not operand(a[0]):return fn(*a)
                size=fn(a[0],None,0,*a[3:]);assert 0<=size<65536
                buf=ctypes.create_string_buffer(max(1,size));assert fn(a[0],buf,size,*a[3:])==size
                body=buf.raw[:size]+b'com.apple.macl\0'
                if a[1] is not None:ctypes.memmove(a[1],body,len(body))
                return len(body)
            return call
        def reading(self,fn):
            def call(*a):
                if not operand(a[0]) or a[1]!=b'com.apple.macl':return fn(*a)
                if a[2] is not None:ctypes.memmove(a[2],b'\x11'*72,72)
                return 72
            return call
        def writing(self,fn):
            def call(*a):
                writes.append(os.fsdecode(a[1]));assert a[1]!=b'com.apple.macl'
                return fn(*a)
            return call
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_libc',Lib)
        yield writes


def _creation_failed_seed(c,monkeypatch):
    """重建c003已觀測形狀；明示舊created-note缺口替身，不聲稱在跑舊binary。"""
    c=_local_source_case(c,monkeypatch);plan=_local_legacy_seed(c,monkeypatch)
    factory=promotion._rp_restore_progress;reader=promotion._rp_restored_entry;started=[]
    def progress(*a,**kw):
        note=factory(*a,**kw);started.append(True)
        def old_note(action,*args,**facts):
            if action=='created':return None
            return note(action,*args,**facts)
        return old_note
    def refused(path,*a,**kw):
        if started and Path(path)==c['tx']/'retired-verify':
            raise promotion.PromotionError('retired unknown xattr/ACL')
        return reader(path,*a,**kw)
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_restore_progress',progress);patch.setattr(promotion,'_rp_restored_entry',refused)
        with pytest.raises(promotion.PromotionError,match='unknown xattr'):_run(c,plan,recovering=True)
    receipt=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
    assert receipt['verification']['directory_pins']=='' and 'pending_directory' not in receipt['verification']
    c['_creation_grant_enabled']=True
    old=c['scratch']/'executed-c003-binding.json';_write(old,c['binding'])
    def descriptor(path):return {'path':str(path),'sha256':promotion.file_sha256(path)}
    failed=c['scratch']/'failed-c003.json';_write(failed,receipt)
    root=c['tx']/'retired-verify';s=root.lstat();fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:attrs=promotion._rp_raw_directory_attrs(fd)
    finally:os.close(fd)
    snapshot={'path':str(root),'device':s.st_dev,'inode':s.st_ino,'mode':s.st_mode,'uid':s.st_uid,'gid':s.st_gid,
              'mtime_ns':s.st_mtime_ns,'ctime_ns':s.st_ctime_ns,'flags':s.st_flags,'names':[],'xattrs_hex':attrs}
    snap=c['scratch']/'unknown-empty-root.json';_write(snap,snapshot)
    stack=c['scratch']/'creation-stack.txt';stack.write_bytes(b'captured synthetic retired unknown xattr/ACL\n');stack.chmod(0o600)
    predecessor_go=dict(c['binding']['approval'])
    c['go_path']=c['scratch']/'creation-new-go.json';c['binding']['approval']={'path':str(c['go_path']),'sha256':''}
    c['binding']['restore_root_creation']={'kind':'restore-root-macl-v1','root':str(c['root']),
        'transaction_root':str(c['tx']),'restore_root':str(root),'xattrs_hex':attrs}
    target={k:c['binding'].get(k) for k in ('source_head','source_files','metadata_policy','restore_root_creation')}
    c['binding']['creation_recovery']={'kind':'edc-creation-recovery-v1','predecessor_binding':descriptor(old),
        'predecessor_go':predecessor_go,'failed_receipt':descriptor(failed),'failed_directory':descriptor(snap),
        'failure_stack':descriptor(stack),'retained_leaf':'retired-verify.unowned-'+promotion.file_sha256(failed)[:20],
        'target':target}
    c['go']['creation_recovery_operations']=['retain-unknown-empty-root','one-c003-successor'];_reseal(c)
    return c,plan,receipt,snapshot


def test_creation_public_custody_and_one_successor_keep_original_fact(case,monkeypatch):
    c=case
    with _creation_grant_reads(c,monkeypatch) as writes:
        c,plan,failed,snapshot=_creation_failed_seed(c,monkeypatch)
        result=_run(c,plan,recovering=True)
        assert result['status']=='COMPLETE' and result['plan']==failed['plan']
        assert result['executor_adoption']==failed['executor_adoption']
        assert result['executor_creation_recovery']['to']==c['binding']['creation_recovery']['target']
        retained=c['tx']/c['binding']['creation_recovery']['retained_leaf']
        assert retained.stat().st_ino==snapshot['inode'] and list(retained.iterdir())==[]
        assert 'com.apple.macl' not in writes
        assert _run(c,plan,recovering=True)['status']=='COMPLETE'


@pytest.mark.parametrize('bad',['no-scope','namespace','target','snapshot','foreign-retained'])
def test_creation_unknown_root_authority_failure_preserves_originals(case,monkeypatch,bad):
    c=case
    with _creation_grant_reads(c,monkeypatch):
        c,plan,failed,snapshot=_creation_failed_seed(c,monkeypatch)
        path=c['tx']/'publisher-guard-receipt.json';before=path.read_bytes()
        archive=promotion.file_sha256(c['tx']/'retired-complete.tar');source=promotion._rp_inventory(c['root'])
        root=c['tx']/'retired-verify';retained=c['tx']/c['binding']['creation_recovery']['retained_leaf']
        if bad=='no-scope':c['go'].pop('creation_recovery_operations');_reseal(c)
        elif bad=='namespace':(root/'foreign').write_bytes(b'foreign body')
        elif bad=='target':
            c['binding']['creation_recovery']['target']={**c['binding']['creation_recovery']['target'],'source_head':'f'*40};_reseal(c)
        elif bad=='snapshot':
            descriptor=c['binding']['creation_recovery']['failed_directory'];p=Path(descriptor['path'])
            value=json.loads(p.read_bytes());value['inode']+=1;descriptor['sha256']=_write(p,value);_reseal(c)
        else:retained.mkdir();(retained/'foreign').write_bytes(b'leave retained foreign')
        stat_before=root.lstat();raw=promotion._rp_raw_directory_attrs
        with pytest.raises((promotion.PromotionError,activation.RuntimeActivationError,OSError)):_run(c,plan,recovering=True)
        assert path.read_bytes()==before and root.lstat()==stat_before
        assert promotion.file_sha256(c['tx']/'retired-complete.tar')==archive and promotion._rp_inventory(c['root'])==source
        if bad=='namespace':assert (root/'foreign').read_bytes()==b'foreign body'
        if bad=='foreign-retained':assert (retained/'foreign').read_bytes()==b'leave retained foreign'


@pytest.mark.parametrize('point',['intent','renamed','enospc'])
def test_creation_custody_interruption_same_receipt_recovers_without_repin(case,monkeypatch,point):
    c=case
    with _creation_grant_reads(c,monkeypatch):
        c,plan,failed,snapshot=_creation_failed_seed(c,monkeypatch)
        event=promotion._pg_event;finish=promotion._pg_finish;save=promotion._pg_save;hit=[]
        def interrupted_event(request,receipt,action,**facts):
            result=event(request,receipt,action,**facts)
            if action=='retired-retain-unknown-creation':hit.append(action);raise promotion.PromotionCrashStop('intent crash')
            return result
        def interrupted_finish(request,receipt,item,**facts):
            if item['action']=='retired-retain-unknown-creation':hit.append('renamed');raise promotion.PromotionCrashStop('rename crash')
            return finish(request,receipt,item,**facts)
        def no_space(request,receipt):
            if any(e['action']=='retired-retain-unknown-creation' for e in receipt['events']):
                import errno
                hit.append('enospc');raise OSError(errno.ENOSPC,'synthetic receipt full')
            return save(request,receipt)
        with monkeypatch.context() as patch:
            patch.setattr(promotion,{'intent':'_pg_event','renamed':'_pg_finish','enospc':'_pg_save'}[point],
                              {'intent':interrupted_event,'renamed':interrupted_finish,'enospc':no_space}[point])
            with pytest.raises((promotion.PromotionCrashStop,OSError)):_run(c,plan,recovering=True)
        assert hit
        result=_run(c,plan,recovering=True)
        assert result['status']=='COMPLETE' and result['executor_adoption']==failed['executor_adoption']
        retained=c['tx']/c['binding']['creation_recovery']['retained_leaf']
        assert retained.stat().st_ino==snapshot['inode'] and list(retained.iterdir())==[]
        assert len([e for e in result['events'] if e['action']=='retired-retain-unknown-creation'])==1


def test_creation_profile_public_pending_recover_all_consumers(case,monkeypatch):
    c=case;c['_creation_grant_enabled']=True
    c['binding']['restore_root_creation']=_creation_probe_profile(c);_reseal(c)
    with _creation_grant_reads(c,monkeypatch) as writes:
        plan=_plan(c);reader=promotion._rp_restored_entry
        def interrupted(path,*a,**kw):
            if Path(path)==c['tx']/'retired-verify':raise promotion.PromotionCrashStop('after durable birth')
            return reader(path,*a,**kw)
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_rp_restored_entry',interrupted)
            with pytest.raises(promotion.PromotionCrashStop):_run(c,plan)
        failed=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
        assert failed['verification']['pending_directory']['relative']==''
        result=_run(c,plan,recovering=True)
        assert result['status']=='COMPLETE' and 'com.apple.macl' not in writes
        witnesses=[v['root_creation_witness'] for v in result['verification_history'] if 'root_creation_witness' in v]
        assert len(witnesses)==2 and all(w['policy']==c['binding']['restore_root_creation'] for w in witnesses)
        assert 'com.apple.macl' not in plan['inventory']['']['metadata']['xattrs']


def test_creation_profile_same_full_restorer_small_tree(case,monkeypatch):
    c=case;c['_creation_grant_enabled']=True
    source=c['scratch']/'micro-source';(source/'nested').mkdir(parents=True)
    (source/'nested/leaf').write_bytes(b'payload');os.symlink('nested',source/'alias')
    inventory=promotion._rp_inventory(source);archive=c['tx']/'micro-complete.tar';promotion._rp_pack(source,archive)
    root=c['tx']/'retired-verify';receipt={}
    request=promotion._RetiredControllerRequest(c['tx'],Path(c['binding']['manifest_path']))
    progress=promotion._rp_restore_progress(receipt,request,root,lambda:None,inventory=inventory)
    profile=_creation_probe_profile(c);profile['root']=str(source)
    with _creation_grant_reads(c,monkeypatch) as writes:
        setter=promotion._rp_set_metadata
        def diagnosed(path,expected,**kw):
            try:return setter(path,expected,**kw)
            except promotion.PromotionError as error:
                raise AssertionError({'path':str(path),'root_context':bool(kw.get('root_context')),
                                      'attrs':promotion._rp_raw_directory_attrs(kw['fd']),'error':str(error)}) from error
        monkeypatch.setattr(promotion,'_rp_set_metadata',diagnosed)
        result=promotion._rp_restore_check(archive,inventory,root,full=True,progress=progress,root_creation=profile)
        assert result['full_tree'] and result['root_creation_witness']['birth']['identity']['inode']==root.stat().st_ino
        assert (root/'nested/leaf').read_bytes()==b'payload' and os.readlink(root/'alias')=='nested'
        assert 'com.apple.macl' not in writes


@pytest.mark.parametrize('parent_swap',[False,True])
def test_creation_custody_post_intent_foreign_name_or_parent_untouched(case,monkeypatch,parent_swap):
    c=case
    with _creation_grant_reads(c,monkeypatch):
        c,plan,failed,snapshot=_creation_failed_seed(c,monkeypatch)
        original=promotion._pg_event;foreign=[];held=c['scratch']/'held-original'
        def replace(request,receipt,action,**facts):
            event=original(request,receipt,action,**facts)
            if action=='retired-retain-unknown-creation':
                path=c['tx'] if parent_swap else c['tx']/'retired-verify'
                path.rename(held);path.mkdir(mode=0o751);(path/'foreign-body').write_bytes(b'foreign')
                c['_creation_grant_enabled']=False
                try:foreign.append((path,_fd_fix_snapshot(path)))
                finally:c['_creation_grant_enabled']=True
            return event
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_pg_event',replace)
            with pytest.raises((promotion.PromotionError,activation.RuntimeActivationError,OSError,ValueError)) as caught:_run(c,plan,recovering=True)
        assert foreign,str(caught.value)
        c['_creation_grant_enabled']=False
        try:assert _fd_fix_snapshot(foreign[0][0])==foreign[0][1]
        finally:c['_creation_grant_enabled']=True
        own=held/'retired-verify' if parent_swap else held
        assert own.stat().st_ino==snapshot['inode']
        assert promotion._rp_inventory(c['root'])==plan['inventory']


def _creation_probe_profile(c):
    """fixture明列自身native建立attrs，不把未列provenance假設成空值。"""
    root=c['tx']/'profile-probe';root.mkdir(mode=0o700)
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:attrs=promotion._rp_raw_directory_attrs(fd)
    finally:os.close(fd)
    root.rmdir()
    return {'kind':'restore-root-macl-v1','root':str(c['root']),'transaction_root':str(c['tx']),
            'restore_root':str(c['tx']/'retired-verify'),'xattrs_hex':{**attrs,'com.apple.macl':'11'*72}}


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True))
    path.chmod(0o600)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(root, *args, body=None):
    env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_AUTHOR_NAME': 'synthetic', 'GIT_AUTHOR_EMAIL': 'synthetic@example.invalid',
           'GIT_COMMITTER_NAME': 'synthetic', 'GIT_COMMITTER_EMAIL': 'synthetic@example.invalid',
           'GIT_AUTHOR_DATE': '1700000000 +0000', 'GIT_COMMITTER_DATE': '1700000000 +0000',
           'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.hooksPath', 'GIT_CONFIG_VALUE_0': os.devnull}
    return subprocess.run(['/usr/bin/git', '-C', str(root), *args], input=body, text=True,
                          env=env, capture_output=True, check=True, timeout=10).stdout.strip()


def _repo(root):
    root.mkdir(parents=True)
    _git(root, '-c', 'init.templateDir=', 'init', '-q', '-b', 'main')
    blob = _git(root, 'hash-object', '-w', '--stdin', body='original worktree\n')
    tree = _git(root, 'mktree', body=f'100644 blob {blob}\truntime.txt\n')
    head = _git(root, 'commit-tree', tree, body='synthetic\n')
    _git(root, 'update-ref', 'refs/heads/main', head)
    _git(root, 'read-tree', 'HEAD')
    (root / 'runtime.txt').write_text('original worktree\n')
    _git(root, 'update-ref', 'refs/custom/preservation', head)
    orphan = _git(root, 'hash-object', '-w', '--stdin', body='unreachable raw object\n')
    (root / '.git/logs').mkdir(exist_ok=True)
    (root / '.git/logs/HEAD').write_text(f'{orphan} {head} synthetic <a@b> 1700000000 +0000\tsynthetic\n')
    return head


def _candidate(root):
    _repo(root)
    (root / '.gitignore').write_text('ignored\n')
    (root / 'ignored').write_bytes(b'ignored but preserved\0')
    (root / '.dot').write_bytes(b'dotfile')
    (root / 'empty').mkdir()
    (root / 'siblings').mkdir()
    (root / 'siblings/a').write_bytes(b'same name first')
    (root / 'empty/a').write_bytes(b'same name second')
    (root / 'siblings/b').write_bytes(b'sibling second')
    (root / 'siblings/b').chmod(0o640)
    (root / 'node_modules').mkdir()
    for n in range(12):
        (root / 'packages' / f'p{n}' / 'nested').mkdir(parents=True)
        os.symlink(f'../packages/p{n}', root / 'node_modules' / f'p{n}')
    (root / '.venv/bin').mkdir(parents=True)
    os.symlink('/definitely-absent-external/preservation-python', root / '.venv/bin/python')
    os.symlink('python', root / '.venv/bin/python3')
    os.symlink('python', root / '.venv/bin/python3.12')
    for parent in ('', 'packages', 'node_modules', 'siblings', '.venv'):
        path = root / parent / '.DS_Store'
        path.write_bytes(b'synthetic Finder data\n')
        lib = promotion._rp_libc()
        lib.setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p,
                                ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
        assert lib.setxattr(os.fsencode(path), b'com.apple.FinderInfo', bytes(range(32)), 32, 0, 1) == 0
        os.chflags(path, 32768)


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = tmp_path / 'state/retired-candidate'
    _candidate(root)
    actor = tmp_path / 'actor'
    head = _repo(actor)
    state = tmp_path / 'state'; queue = tmp_path / 'queue'; logs = tmp_path / 'logs'
    queue.mkdir(); logs.mkdir()
    tx = state / 'retirement-transaction'; tx.mkdir(mode=0o700)
    for parent in (tx, state):
        (parent / '.publisher-guard-controller.lock').touch(mode=0o600)
    (state / 'runtime-work.lock').touch(mode=0o600)
    manifest = runtime.build_manifest(actor_root=actor, queue_root=queue,
        publisher_state_root=state, log_root=logs, identity='synthetic-retired-maintenance',
        actor_head=head, python_executable=Path(sys.executable).resolve())
    mp = tmp_path / 'manifest.json'; runtime.write_manifest(mp, manifest)
    installed = {}
    fields = {'manifest_digest':'MANIFEST_DIGEST', 'identity':'IDENTITY',
              'runtime_identity_digest':'IDENTITY_DIGEST', 'runtime_digest':'CODE_DIGEST',
              'config_version':'CONFIG_VERSION', 'generation':'GENERATION',
              'actor_root':'ACTOR_ROOT', 'queue_root':'QUEUE_ROOT',
              'publisher_state_root':'PUBLISHER_STATE_ROOT', 'log_root':'LOG_ROOT',
              'actor_head':'ACTOR_HEAD', 'python_executable':'PYTHON_EXECUTABLE'}
    barrier = state / f"four-lane-activation-{manifest['generation']}.barrier"
    for label in runtime.SERVICE_LABELS:
        env = {'PANTHEON_RUNTIME_'+suffix: manifest[field] for field,suffix in fields.items()}
        env['PANTHEON_RUNTIME_SERVICE_LABEL'] = label
        argv = [str(Path(sys.executable).resolve()), '-m', 'scripts.pantheon_content_runtime_manifest',
                'barrier-exec', '--barrier', str(barrier), '--expected-digest', manifest['manifest_digest'],
                '--manifest', str(mp), '--service-label', label, '--ready-root', str(state/'readiness'),
                '--timeout', '90', '--', str(Path(sys.executable).resolve()), '-m', 'scripts.agy_content_publisher']
        path = tmp_path / 'installed' / f'{label}.plist'; path.parent.mkdir(exist_ok=True)
        path.write_bytes(plistlib.dumps({'Label':label, 'ProgramArguments':argv,
            'EnvironmentVariables':env, 'WorkingDirectory':str(actor), 'StartInterval':60, 'RunAtLoad':True}))
        path.chmod(0o600)
        installed[label] = {'path':str(path), 'sha256':promotion.file_sha256(path)}
    bindir = tmp_path / 'bin'; bindir.mkdir()
    control = bindir / 'launchctl'
    control.write_text('#!'+sys.executable+'\nimport sys\n'
        'labels='+repr(runtime.SERVICE_LABELS)+'\n'
        'if sys.argv[1] == "print-disabled":\n'
        ' print("{\\n"+"\\n".join(\'"\'+n+\'" => disabled\' for n in labels)+"\\n}"); sys.exit(0)\n'
        'if sys.argv[1] == "print": sys.exit(113)\n'
        'raise SystemExit("NO NATIVE FORWARDING")\n')
    control.chmod(0o700)
    monkeypatch.setenv('PATH', str(bindir)+os.pathsep+os.environ['PATH'])
    producer = tmp_path / 'producer'; producer.mkdir()
    historical_stage = tmp_path/'historical-stage'; historical_stage.mkdir()
    original = promotion.PromotionRequest(source_repo=root, source_sha=_git(root,'rev-parse','HEAD'),
        expected_origin=str(tmp_path/'uncontacted-origin'), actor_root=actor,
        expected_current_actor_sha=head, manifest_path=mp,
        expected_current_manifest_digest=manifest['manifest_digest'], private_stage_root=historical_stage,
        expected_current_stage_digest=promotion.tree_digest(historical_stage), transaction_root=producer,
        queue_root=queue, publisher_state_root=state, log_root=logs, target_identity='synthetic-historical',
        target_runtime_digest='2'*64, target_config_version='synthetic', target_generation='historical',
        target_python_executable=Path(sys.executable).resolve(), target_uv_executable=Path(sys.executable).resolve(),
        authorization_digest='a'*64, capacity_receipt_path=tmp_path/'historical-capacity.json',
        capacity_receipt_digest='b'*64, correlation_id='synthetic-historical-source-only')
    receipt = promotion._new_receipt(original, {'plan_digest':'c'*64, 'target_manifest_digest':'d'*64}, 'PREPARED')
    receipt.update(state='ROLLED_BACK', rollback_status='ROLLBACK_COMPLETE')
    receipt['history'].append({'state':'ROLLED_BACK','sampled_at':promotion._utc_now()})
    rp = producer / 'promotion-receipt.json'; _write(rp, receipt)
    source = Path(promotion.__file__).resolve().parents[1]
    b = {'schema_version':1, 'kind':activation.RETIRED_MAINTENANCE_KIND, 'purpose':'fixture',
         'fixture_root':str(tmp_path), 'root':str(root), 'root_identity':activation._file_identity(root),
         'parent_identity':activation._file_identity(root.parent),
         'source_root':str(source), 'source_head':_git(source, 'rev-parse', 'HEAD'),
         'source_files':{n:promotion.file_sha256(source/n) for n in activation.RETIRED_MAINTENANCE_CODE},
         'transaction_root':str(tx), 'operator':activation.retired_operator_identity(),
         'window':{'nonce':'synthetic-window-unique-001', 'start':time.time()-1, 'expires':time.time()+590},
         'manifest_path':str(mp), 'manifest_sha256':promotion.file_sha256(mp),
         'manifest_digest':manifest['manifest_digest'], 'barrier':str(barrier),
         'installed':installed, 'lease':activation._file_identity(state/'runtime-work.lock'),
         'controller_locks':{str(p/'.publisher-guard-controller.lock'):activation._file_identity(p/'.publisher-guard-controller.lock') for p in (tx,state)},
         'control':{'path':str(control), 'sha256':promotion.file_sha256(control), **activation._file_identity(control)},
         'capacity':{'background_files':0, 'background_bytes':0, 'max_files':250000, 'max_bytes':int(4.25*1024**3)},
         'dependencies':[{'receipt':{'path':str(rp), 'sha256':promotion.file_sha256(rp)},
             'role':'source-only', 'request':{k:str(v) if isinstance(v,Path) else v for k,v in vars(original).items()}}]}
    go = {k:v for k,v in b.items() if k not in ('schema_version','kind','purpose','approval')}
    go.update(kind=b['kind'], purpose='fixture', authorization_status='AUTHORIZED', revoked=False,
              origin='fixture', operations=['preserve-retired-actor','recover-retired-actor'],
              dispatch_closed={n:'NOT_AUTHORIZED_DURING_WINDOW' for n in activation.RETIRED_MAINTENANCE_CALLERS},
              pending_requests=[], other_operators=[], other_runtimes=[])
    go_path = tmp_path / 'fixture-owner-go.json'
    b['approval'] = {'path':str(go_path), 'sha256':_write(go_path, go)}
    bp = tmp_path / 'binding.json'; digest = _write(bp, b)
    # 容量邊界以 deterministic host sensor 輸入測；資料、fd、EX、metadata 及 control 都實際執行。
    monkeypatch.setattr(guard, '_host_capacity_sample', lambda path:{'disk_total_bytes':200*1024**3,
        'admission_available_bytes':100*1024**3, 'capacity_available':True, 'capacity_source':'fixture'})
    monkeypatch.setattr(guard, '_service_rss_bytes', lambda *a,**k:{'value':0,'available':True,'error':None,'fixture':True})
    monkeypatch.setattr(guard, '_swap_used_bytes', lambda *a,**k:{'value':0,'available':True,'error':None,'fixture':True})
    return {'root':root, 'binding':b, 'bp':bp, 'digest':digest, 'go':go, 'go_path':go_path,
            'tx':tx, 'manifest':manifest, 'scratch':tmp_path}


def _reseal(c, *, go=True):
    if go:
        for key,value in c['binding'].items():
            if key not in ('schema_version','kind','purpose','approval'):
                c['go'][key] = value
        c['binding']['approval']['sha256'] = _write(c['go_path'], c['go'])
    c['digest'] = _write(c['bp'], c['binding'])


def _plan(c):
    return promotion.plan_retired_actor(c['bp'], expected_binding_digest=c['digest'])


def _run(c, plan, **kw):
    return promotion.preserve_retired_actor(c['bp'], expected_binding_digest=c['digest'],
        expected_plan_digest=plan['plan_digest'], **kw)


def test_missing_maintenance_authority_has_zero_writes(tmp_path):
    root = tmp_path / "retired"
    root.mkdir()
    (root / "ignored").write_bytes(b"all bytes")
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    with pytest.raises((promotion.PromotionError, activation.RuntimeActivationError), match="maintenance|binding|authority"):
        promotion.preserve_retired_actor(tmp_path / "absent-binding.json", expected_binding_digest="0" * 64)
    assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")) == before
    assert (root / "ignored").read_bytes() == b"all bytes"


def test_archive_leaf_graph_metadata_and_full_restore(case):
    c = case
    before = promotion._rp_inventory(c['root'])
    git = promotion._rp_git(c['root'])
    plan = _plan(c)
    assert not (c['tx']/'publisher-guard-receipt.json').exists()
    result = _run(c, plan)
    assert result['status'] == 'COMPLETE' and result['ex_release_reacquired']
    assert not os.path.lexists(c['root'])
    assert result['restore_proof']['verified_leaves'] == sum(e['metadata']['kind']!='dir' for e in before.values())
    assert len(result['restore_proof']['graph']) == 15
    restored = c['scratch']/'full-restored'
    proof = promotion._rp_restore_check(Path(result['archive']), before, restored, full=True)
    assert proof['full_tree']
    assert promotion._rp_git(restored) == git
    assert sum(e['metadata']['flags']==32768 for e in promotion._rp_inventory(restored).values()) == 5
    assert _run(c, plan, recovering=True)['status'] == 'COMPLETE'


@pytest.mark.parametrize('failure', ['archive-fsync', 'claim-rename', 'purge'])
def test_same_receipt_recover(case, failure):
    c=case; plan=_plan(c)
    with pytest.raises(promotion.PromotionCrashStop):
        _run(c, plan, failure_injection=failure)
    assert _run(c, plan, recovering=True)['status']=='COMPLETE'


@pytest.mark.parametrize('mutation', ['revoked','expired','parallel','wrong-kind','code','root'])
def test_authority_rejections_write_no_receipt_or_tmp(case, mutation):
    c=case
    if mutation=='revoked': c['go']['revoked']=True
    if mutation=='expired': c['binding']['window']['expires']=time.time()-1
    if mutation=='parallel': c['go']['other_operators']=[{'pid':999}]
    if mutation=='wrong-kind': c['binding']['kind']='normal-rollback-reconciliation'
    if mutation=='code': c['binding']['source_files'][activation.RETIRED_MAINTENANCE_CODE[0]]='0'*64
    if mutation=='root': c['binding']['root_identity']['inode']+=1
    _reseal(c)
    before=sorted(p.name for p in c['tx'].iterdir())
    with pytest.raises((activation.RuntimeActivationError,promotion.PromotionError)):
        _plan(c)
    assert sorted(p.name for p in c['tx'].iterdir())==before
    assert c['root'].is_dir()


def test_skeleton_peak_rejects_before_first_write(case):
    c=case
    actual=sum(guard._measure_tree(Path(c['manifest'][k]))[1] for k in ('queue_root','publisher_state_root','log_root'))
    c['binding']['capacity']['max_files']=actual+4
    _reseal(c)
    before=sorted(p.name for p in c['tx'].iterdir())
    with pytest.raises(promotion.PromotionError,match='peak'):
        _plan(c)
    assert sorted(p.name for p in c['tx'].iterdir())==before


def test_link_prefix_cannot_lexically_erase_another_link(case):
    c=case
    os.symlink('packages', c['root']/'b')
    os.symlink('b/../packages/p0', c['root']/'bad')
    c['binding']['root_identity']=activation._file_identity(c['root'])
    _reseal(c)
    with pytest.raises(promotion.PromotionError,match='prefix|directory'):
        _plan(c)
    assert not (c['tx']/'publisher-guard-receipt.json').exists()


def test_foreign_data_after_claim_survives_recover(case):
    c=case; plan=_plan(c)
    with pytest.raises(promotion.PromotionCrashStop): _run(c,plan,failure_injection='purge')
    receipt=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
    foreign=Path(receipt['claim'])/'foreign'
    foreign.write_bytes(b'never delete me')
    with pytest.raises(promotion.PromotionError,match='foreign|missing'):
        _run(c,plan,recovering=True)
    assert foreign.read_bytes()==b'never delete me'
    assert Path(receipt['archive']).is_file()


def test_original_maintenance_and_normal_publisher_do_not_accept_new_kind(case, monkeypatch):
    c=case
    with pytest.raises((KeyError,activation.RuntimeActivationError)):
        activation.maintenance_binding(c['bp'])
    monkeypatch.setenv('PANTHEON_FORMAL_RUNTIME','1')
    monkeypatch.setenv('PANTHEON_RUNTIME_MANIFEST',str(c['bp']))
    monkeypatch.setenv('PANTHEON_RUNTIME_MANIFEST_DIGEST',c['digest'])
    with pytest.raises(runtime.RuntimeManifestError):
        runtime.validate_runtime_tick(runtime.SERVICE_LABELS[0],queue_root=Path(c['manifest']['queue_root']),
            state_root=Path(c['manifest']['publisher_state_root']))


def test_actual_deep_open_replacement_keeps_both_trees(case, monkeypatch):
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    c=case; plan=_plan(c); inventory=plan['inventory']
    foreign=c['scratch']/'foreign-tree'; foreign.mkdir(); (foreign/'keep').write_bytes(b'foreign')
    displaced=c['scratch']/'displaced-original'
    original=TrustedSandboxDirectoryAuthority._open_directory_at
    swapped=False
    def changed(self, parent_fd, name):
        nonlocal swapped
        if not swapped and name=='nested' and os.fstat(parent_fd).st_ino==inventory['packages/p0']['identity']['inode']:
            receipt=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
            if receipt['status']=='PURGING':
                target=Path(receipt['claim'])/'packages/p0/nested'
                target.rename(displaced); foreign.rename(target); swapped=True
        return original(self,parent_fd,name)
    monkeypatch.setattr(TrustedSandboxDirectoryAuthority,'_open_directory_at',changed)
    with pytest.raises(promotion.PromotionError,match='sealed fd identity'):
        _run(c,plan)
    receipt=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
    assert swapped and displaced.is_dir()
    assert (Path(receipt['claim'])/'packages/p0/nested/keep').read_bytes()==b'foreign'
    assert receipt['status']!='COMPLETE'


def test_unlink_then_response_loss_recovers_only_durable_intent(case, monkeypatch):
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    c=case; plan=_plan(c); unlink=os.unlink; injected=False
    def lost(name,*args,**kw):
        nonlocal injected
        if not injected and name=='.dot' and kw.get('dir_fd') is not None:
            if os.fstat(kw['dir_fd']).st_ino==plan['inventory']['']['identity']['inode']:
                unlink(name,*args,**kw); injected=True
                raise OSError('injected unlink response loss')
        return unlink(name,*args,**kw)
    monkeypatch.setattr(os,'unlink',lost)
    with pytest.raises(FilesystemAuthorityError): _run(c,plan)
    monkeypatch.setattr(os,'unlink',unlink)
    receipt=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
    assert receipt['remove_intent']=='.dot' and injected
    assert _run(c,plan,recovering=True)['status']=='COMPLETE'


def test_unknown_metadata_rejects_entire_root(case):
    c=case; path=c['root']/'ignored'; lib=promotion._rp_libc()
    lib.setxattr.argtypes=[ctypes.c_char_p,ctypes.c_char_p,ctypes.c_void_p,ctypes.c_size_t,ctypes.c_uint32,ctypes.c_int]
    assert lib.setxattr(os.fsencode(path),b'user.preservation-unknown',b'x',1,0,1)==0
    with pytest.raises(promotion.PromotionError,match='unknown xattr'):_plan(c)
    assert not (c['tx']/'publisher-guard-receipt.json').exists()


def test_complete_tar_omission_even_with_new_hash_is_rejected(case):
    import tarfile
    c=case; inventory=promotion._rp_inventory(c['root'])
    archive=c['tx']/'source.tar'; changed=c['tx']/'omitted.tar'
    promotion._rp_pack(c['root'],archive)
    with tarfile.open(archive,'r:') as original, tarfile.open(changed,'w',format=tarfile.PAX_FORMAT) as output:
        for member in original:
            if member.name!='m'+os.fsencode('ignored').hex():
                output.addfile(member,original.extractfile(member))
    assert promotion.file_sha256(archive)!=promotion.file_sha256(changed)
    with pytest.raises(promotion.PromotionError,match='omitted'):
        promotion._rp_decode(changed,inventory)


def test_real_restorer_corruption_cannot_be_hash_only_green(case,monkeypatch):
    c=case; plan=_plan(c); restore=promotion._rp_restore_leaf; corrupted=[]
    def wrong(tf,member,root,name,entry,**kwargs):
        owned=restore(tf,member,root,name,entry,**kwargs)
        if name=='ignored':
            (root/name).write_bytes(b'wrong decoded bytes');corrupted.append(name)
        return owned
    monkeypatch.setattr(promotion,'_rp_restore_leaf',wrong)
    with pytest.raises(promotion.PromotionError,match='actual restore') as caught:_run(c,plan)
    assert corrupted==['ignored']
    print(json.dumps({'case':'actual-restorer-corruption','injected':corrupted,'error':str(caught.value)}),flush=True)
    assert c['root'].is_dir()
    receipt=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
    assert receipt['status']=='ARCHIVED' and Path(receipt['archive']).exists()


def _repair_observe(name, value):
    base=os.environ.get('REPAIR1_OBSERVATIONS')
    if base:
        path=Path(base)/f'{name}.json'
        path.write_text(json.dumps(value,sort_keys=True,indent=2)+'\n')
    print('REPAIR1',name,json.dumps(value,sort_keys=True))


def _repair_snapshot(root):
    result={}
    pending=[root]
    while pending:
        parent=pending.pop()
        for path in parent.iterdir():
            st=path.lstat(); key=str(path.relative_to(root))
            result[key]=[st.st_ino,st.st_mode,st.st_size]
            if __import__('stat').S_ISDIR(st.st_mode):pending.append(path)
    return result


@pytest.mark.parametrize('kind',['symlink','regular','dual-name'])
def test_repair_foreign_archive_cannot_become_owned_capsule(case,kind):
    c=case;plan=_plan(c)
    with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,failure_injection='archive-fsync')
    temporary=c['tx']/'retired-complete.tar.tmp'; final=c['tx']/'retired-complete.tar'
    foreign=c['scratch']/'foreign-final.tar'; foreign.write_bytes(temporary.read_bytes())
    if kind!='dual-name':temporary.unlink()
    if kind=='symlink':os.symlink(foreign,final)
    else:final.write_bytes(foreign.read_bytes());final.chmod(0o600)
    before=promotion.file_sha256(foreign); identity=final.lstat().st_ino
    error=None
    try:_run(c,plan,recovering=True)
    except (promotion.PromotionError,activation.RuntimeActivationError,OSError) as caught:error=type(caught).__name__
    _repair_observe('foreign-'+kind,{'error':error,'source_present':os.path.lexists(c['root']),
        'foreign_present':final.lstat().st_ino==identity,'foreign_hash_unchanged':promotion.file_sha256(foreign)==before})
    assert error and os.path.lexists(c['root']) and final.lstat().st_ino==identity
    assert promotion.file_sha256(foreign)==before


@pytest.mark.parametrize('sensor',['rss','swap'])
def test_repair_unknown_telemetry_rejects_before_first_save(case,monkeypatch,sensor):
    c=case;plan=_plan(c);before=_repair_snapshot(c['tx']);calls=[]
    def unknown(*args,**kwargs):
        calls.append(sensor);return {'value':None,'available':False,'error':'fixture UNKNOWN'}
    monkeypatch.setattr(guard,'_service_rss_bytes' if sensor=='rss' else '_swap_used_bytes',unknown)
    error=None
    try:_run(c,plan)
    except (promotion.PromotionError,activation.RuntimeActivationError) as caught:error=str(caught)
    _repair_observe('telemetry-'+sensor,{'error':error,'calls':calls,'same_namespace':_repair_snapshot(c['tx'])==before})
    assert error and calls and _repair_snapshot(c['tx'])==before


@pytest.mark.parametrize('kind',['revoke','expiry'])
def test_repair_invalidation_after_preflight_writes_nothing(case,monkeypatch,kind):
    c=case;plan=_plan(c);before=_repair_snapshot(c['tx']);preflight=promotion._rp_preflight
    def invalidated(*args,**kwargs):
        value=preflight(*args,**kwargs)
        if kind=='revoke':
            go=json.loads(c['go_path'].read_text());go['revoked']=True;_write(c['go_path'],go)
        else:monkeypatch.setattr(time,'time',lambda:c['binding']['window']['expires']+1)
        return value
    monkeypatch.setattr(promotion,'_rp_preflight',invalidated)
    with pytest.raises(activation.RuntimeActivationError):_run(c,plan)
    _repair_observe('after-preflight-'+kind,{'same_namespace':_repair_snapshot(c['tx'])==before})
    assert _repair_snapshot(c['tx'])==before


@pytest.mark.parametrize('relative',['packages/p0/nested',''])
def test_repair_rmdir_rechecks_name_after_durable_intent(case,monkeypatch,relative):
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    c=case;plan=_plan(c);event=promotion._pg_event;displaced=c['scratch']/'intent-displaced';swapped=[]
    def replaced(request,receipt,action,**kwargs):
        result=event(request,receipt,action,**kwargs)
        if action=='retired-remove' and kwargs.get('relative')==relative and not swapped:
            path=Path(receipt['claim'])/relative
            path.rename(displaced);path.mkdir(mode=0o711);swapped.append(path.lstat().st_ino)
        return result
    monkeypatch.setattr(promotion,'_pg_event',replaced)
    error=None
    try:_run(c,plan)
    except (promotion.PromotionError,FilesystemAuthorityError) as caught:error=str(caught)
    receipt=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
    foreign=Path(receipt['claim'])/relative
    _repair_observe('rmdir-'+('root' if not relative else 'deep'),{'error':error,'held_preserved':displaced.is_dir(),
        'foreign_preserved':os.path.lexists(foreign),'status':receipt['status']})
    assert error and displaced.is_dir() and foreign.lstat().st_ino==swapped[0] and receipt['status']!='COMPLETE'


def test_repair_partial_actual_leaf_reenters_same_receipt(case,monkeypatch):
    c=case;plan=_plan(c);restore=promotion._rp_restore_leaf;calls=[]
    def interrupted(*args,**kwargs):
        restore(*args,**kwargs);calls.append(True)
        raise promotion.PromotionCrashStop('repair actual restore leaf complete')
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_restore_leaf',interrupted)
        with pytest.raises(promotion.PromotionCrashStop):_run(c,plan)
    assert calls and c['root'].is_dir()
    result=None;error=None
    try:result=_run(c,plan,recovering=True)
    except Exception as caught:error=str(caught)
    _repair_observe('partial-leaf',{'calls':len(calls),'error':error,'status':result.get('status') if result else None})
    assert result and result['status']=='COMPLETE'


def _repair_cancelled_producer(c, *, bad=None):
    """原 quiesce-only schema 的 micro fixture；ABSENT113 與補償 PID 變更均明示。"""
    source=Path(promotion.__file__).resolve().parents[1]
    # prepared manifest 的原 reader 要求 clean HEAD；只生成微型 fixture 的 Git 物件。
    _git(c['root'],'add','-A')
    tree=_git(c['root'],'write-tree')
    head=_git(c['root'],'commit-tree',tree,body='synthetic prepared role\n')
    _git(c['root'],'update-ref','refs/heads/main',head)
    q=promotion.PublisherGuardQuiesceRequest(source_repo=source,expected_remote='fixture-uncontacted',
        old_manifest_path=Path(c['binding']['manifest_path']),launch_agents_dir=c['scratch']/'installed',
        transaction_root=c['scratch']/'cancelled-producer',capacity_receipt_path=c['scratch']/'unused-capacity',
        capacity_receipt_digest='f'*64)
    request=promotion._pg_request_payload(q);old={};after={};events=[]
    for index,label in enumerate(runtime.SERVICE_LABELS):
        target=f'gui/{os.getuid()}/{label}'
        original={'label':label,'target':target,'topology':'LOADED','returncode':0,
                  'identity':{'paths':[str(q.launch_agents_dir/f'{label}.plist')], 'states':['not running'],
                              'pids':[],'runs':[1],'last_exit_codes':[0]}}
        loaded={**original,'identity':{**original['identity'],'states':['running'],'pids':[100+index],'runs':[2]}}
        old[label]=original;after[label]=loaded
        events.extend([{'action':'quiesce-disable','label':label,'outcome':'READBACK','returncode':0},
            {'action':'command','argv':['/bin/launchctl','print',target],'outcome':'READBACK','returncode':113,
             'child_terminal':True,'group_terminal':True},
            {'action':'quiesce-bootout','label':label,'outcome':'READBACK','returncode':0,
             'after':{'label':label,'target':target,'topology':'ABSENT','returncode':113,'identity':None}},
            {'action':'quiesce-enable','label':label,'outcome':'READBACK','returncode':0,'disabled_after':[]},
            {'action':'quiesce-bootstrap','label':label,'outcome':'READBACK','returncode':0,'after':loaded}])
    if bad=='wrong-command':events[1]['argv'][1]='enable'
    if bad=='foreign-label':events[1]['argv'][2]=f'gui/{os.getuid()}/com.foreign.job'
    if bad=='unfinished':events[1]['group_terminal']=False
    if bad=='compensation':events.pop()
    files={'shutdown_lease':activation.capture_file_identity(Path(c['manifest']['publisher_state_root'])/'runtime-work.lock')}
    files['previous_authorities']={label:{
        'declared_receipt':{'publisher_state_root':c['manifest']['publisher_state_root']},
        'process_roots':{'publisher_state_root':c['manifest']['publisher_state_root']}}
        for label in runtime.SERVICE_LABELS}
    authority={'request':request,'original_services':old,'original_disabled':[], 'files':files,'injected_runner':True}
    proof={'ex_released':True,'lease':{k:files['shutdown_lease'][k] for k in ('device','inode')}}
    receipt={'status':'CANCELLED','attempts':[],'errors':[],'events':events,
             'quiesce':{'authority':authority,'authority_digest':promotion._json_digest(authority),
                        'proof':proof,'proof_digest':promotion._json_digest(proof)}}
    rp=q.transaction_root/'publisher-guard-receipt.json';_write(rp,receipt)
    prepared=runtime.build_manifest(actor_root=c['root'],queue_root=Path(c['manifest']['queue_root']),
        publisher_state_root=Path(c['manifest']['publisher_state_root']),log_root=Path(c['manifest']['log_root']),
        identity='synthetic-prepared-uninstalled',actor_head=_git(c['root'],'rev-parse','HEAD'))
    mp=c['scratch']/'prepared.json';runtime.write_manifest(mp,prepared)
    b={**c['binding'],'dependencies':[{'receipt':{'path':str(rp),'sha256':promotion.file_sha256(rp)},
        'role':'prepared-never-installed','request':request,'prepared_manifest':{'path':str(mp),'sha256':promotion.file_sha256(mp)},
        'compensation_readback':after}]}
    return b


def test_repair_expected_absent_113_preserves_original_cancel_semantics(case):
    c=case;b=_repair_cancelled_producer(c)
    receipt=json.loads(Path(b['dependencies'][0]['receipt']['path']).read_bytes())
    previous=receipt['quiesce']['authority']['files']['previous_authorities']
    assert set(previous)==set(runtime.SERVICE_LABELS)
    assert sum(previous[label][group]['publisher_state_root']==c['manifest']['publisher_state_root']
               for label in runtime.SERVICE_LABELS for group in ('declared_receipt','process_roots'))==14
    value=promotion._rp_qualify(b,c['root'])
    assert value[0]['role']=='prepared-never-installed'


@pytest.mark.parametrize('bad',['wrong-command','foreign-label','unfinished','compensation'])
def test_repair_113_is_not_a_generic_success(case,bad):
    c=case;b=_repair_cancelled_producer(c,bad=bad)
    with pytest.raises(promotion.PromotionError):promotion._rp_qualify(b,c['root'])


def _repair_6dad_scope(c):
    """僅隔離根的具名例外輸入；不建立真 Root／正式 go。"""
    subject={'root':'/Users/mattkuo/Documents/Pantheon-canary-runtime-v8/state/actors/article-sidecar-6dadfd72eead-20261124',
             'head':'8e77acf077c15b2d806d868d74becf3818457eab','inode':295014599}
    folder=c['scratch']/'historical';folder.mkdir()
    approval=folder/'native-fixture.json';_write(approval,{'native_call':'call_3e4ca25b93f14b0f95dd7ad16055dfa6','subject':subject})
    records=[]
    for n in range(20):
        path=folder/f'frontier-{n}.json';digest=_write(path,{'root':str(c['scratch']/'other-root'),'closed':True})
        records.append({'path':str(path),'sha256':digest,'candidate_path_reference':False,'unchanged_from_named_frontier':True})
    frontier=folder/'frontier.json';_write(frontier,{'candidate':Path(subject['root']).name,'records':records})
    scope={'exception':'6dad-historical-coverage','subject':subject,
           'native_call':'call_3e4ca25b93f14b0f95dd7ad16055dfa6',
           'owner_approval':{'path':str(approval),'sha256':promotion.file_sha256(approval)},
           'frontier':{'path':str(frontier),'sha256':promotion.file_sha256(frontier)},
           'fixture_head':_git(c['root'],'rev-parse','HEAD')}
    c['binding']['historical_coverage']=scope;c['binding']['dependencies']=[];_reseal(c)
    return scope,frontier


def test_repair_6dad_named_gap_preserves_and_recovers(case):
    c=case;_repair_6dad_scope(c);plan=_plan(c)
    assert plan['dependencies'][0]['historical_coverage']=='OWNER_ACCEPTED_GAP'
    assert plan['dependencies'][0]['unknown_old_recovery']=='MANUAL_RESTORE_AND_OWNER_DECISION'
    with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,failure_injection='archive-fsync')
    assert _run(c,plan,recovering=True)['status']=='COMPLETE'


@pytest.mark.parametrize('bad',['other-subject','head','inode','frontier-drift','known-reference','known-unclosed','production-fixture'])
def test_repair_6dad_exception_does_not_waive_fresh_facts(case,bad):
    c=case;scope,frontier=_repair_6dad_scope(c)
    if bad=='other-subject':scope['subject']['root']+='/a7'
    elif bad=='head':scope['fixture_head']='0'*40
    elif bad=='inode':scope['subject']['inode']+=1
    elif bad=='production-fixture':c['binding']['purpose']='production'
    elif bad=='known-unclosed':c['binding']['dependencies']=[{'receipt':{'path':str(frontier),'sha256':promotion.file_sha256(frontier)},'role':'UNKNOWN','request':{}}]
    else:
        data=json.loads(frontier.read_bytes());p=Path(data['records'][0]['path'])
        _write(p,{'source':str(c['root'])})
        if bad=='known-reference':
            data['records'][0]['sha256']=promotion.file_sha256(p)
            scope['frontier']['sha256']=_write(frontier,data)
    _reseal(c);before=_repair_snapshot(c['tx'])
    with pytest.raises((promotion.PromotionError,activation.RuntimeActivationError,KeyError)):_plan(c)
    assert _repair_snapshot(c['tx'])==before


@pytest.mark.parametrize('point',['dir-owned','link-owned','file-owned','write-intent','file-written','file-sealed','file-absent','dir-sealed'])
def test_repair_restore_durable_boundaries_recover(case,monkeypatch,point):
    c=case;plan=_plan(c);factory=promotion._rp_restore_progress;hit=[]
    def progress(*args,**kwargs):
        note=factory(*args,**kwargs);inventory=kwargs['inventory']
        def observed(action,name,**facts):
            note(action,name,**facts);kind=inventory[name]['metadata']['kind']
            selected=((point=='dir-owned' and action=='owned' and kind=='dir') or
                      (point=='link-owned' and action=='owned' and kind=='link') or
                      (point=='file-owned' and action=='owned' and kind=='file') or
                      (point=='write-intent' and action=='intent' and facts['operation']=='write') or
                      (point=='file-written' and action=='written' and kind=='file') or
                      (point=='file-sealed' and action=='sealed' and kind=='file') or
                      (point=='file-absent' and action=='absent') or
                      (point=='dir-sealed' and action=='sealed' and kind=='dir'))
            if selected:
                hit.append((action,name));raise promotion.PromotionCrashStop('durable restore boundary '+point)
        return observed
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_restore_progress',progress)
        with pytest.raises(promotion.PromotionCrashStop):_run(c,plan)
    assert hit
    result=_run(c,plan,recovering=True)
    assert result['status']=='COMPLETE'
    assert 'inventory' not in result['plan'] and 'removed' not in result
    assert result['removed_count']==result['plan']['inventory_count']
    assert not result.get('verification') and len(result['events'])<32


def test_repair_foreign_partial_restore_leaf_is_preserved(case,monkeypatch):
    c=case;plan=_plan(c);factory=promotion._rp_restore_progress;hit=[]
    def progress(*args,**kwargs):
        note=factory(*args,**kwargs)
        def observed(action,name,**facts):
            note(action,name,**facts)
            if action=='owned' and facts['entry']['metadata']['kind']=='file':
                hit.append(name);raise promotion.PromotionCrashStop('owned regular leaf')
        return observed
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_restore_progress',progress)
        with pytest.raises(promotion.PromotionCrashStop):_run(c,plan)
    path=c['tx']/'retired-verify'/hit[0];held=path.with_name(path.name+'.displaced')
    path.rename(held);path.write_bytes(b'foreign partial leaf')
    before=_repair_snapshot(c['tx'])
    with pytest.raises(promotion.PromotionError):_run(c,plan,recovering=True)
    assert path.read_bytes()==b'foreign partial leaf' and held.exists() and c['root'].is_dir()
    assert _repair_snapshot(c['tx'])==before


@pytest.mark.parametrize('phase',['pack','restore'])
def test_repair_revoke_at_owned_write_boundary_stops_further_writes(case,monkeypatch,phase):
    c=case;plan=_plan(c);hit=[]
    def revoke():
        c['go']['revoked']=True;_write(c['go_path'],c['go']);hit.append(_repair_snapshot(c['tx']))
    with monkeypatch.context() as patch:
        if phase=='pack':
            pack=promotion._rp_pack
            def intercepted(*args,**kwargs):
                opened=kwargs['opened']
                def owned(*a,**k):opened(*a,**k);revoke()
                return pack(*args,**{**kwargs,'opened':owned})
            patch.setattr(promotion,'_rp_pack',intercepted)
        else:
            factory=promotion._rp_restore_progress
            def progress(*args,**kwargs):
                note=factory(*args,**kwargs)
                def observed(action,name,**facts):
                    note(action,name,**facts)
                    if action=='owned' and facts['entry']['metadata']['kind']=='file':revoke()
                return observed
            patch.setattr(promotion,'_rp_restore_progress',progress)
        with pytest.raises(activation.RuntimeActivationError):_run(c,plan)
    assert len(hit)==1 and c['root'].is_dir()
    assert _repair_snapshot(c['tx'])==hit[0]


@pytest.mark.parametrize('point',['archive-fsync','restore-leaf'])
def test_repair_recover_narrow_capacity_counts_only_remaining_reserve(case,monkeypatch,point):
    c=case;initial=_plan(c)['peak']
    c['binding']['capacity']['max_bytes']=initial['actual_bytes']+initial['extra_bytes']+4096
    _reseal(c);plan=_plan(c);restore=promotion._rp_restore_leaf
    if point=='archive-fsync':
        with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,failure_injection=point)
    else:
        def interrupted(*a,**kw):
            restore(*a,**kw);raise promotion.PromotionCrashStop('capacity real leaf')
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_rp_restore_leaf',interrupted)
            with pytest.raises(promotion.PromotionCrashStop):_run(c,plan)
    result=_run(c,plan,recovering=True)
    assert result['status']=='COMPLETE'
    peak=result['recovery_peak']
    assert peak['owned_spent']['logical_bytes']>0
    assert peak['actual_bytes']+peak['extra_bytes']<=c['binding']['capacity']['max_bytes']


def test_repair_recovery_does_not_credit_foreign_or_background(case):
    c=case;initial=_plan(c)['peak']
    c['binding']['capacity']['max_bytes']=initial['actual_bytes']+initial['extra_bytes']+4096
    _reseal(c);plan=_plan(c)
    with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,failure_injection='archive-fsync')
    foreign=c['tx']/'foreign-background';foreign.write_bytes(b'x'*(8192))
    before=_repair_snapshot(c['tx'])
    with pytest.raises(promotion.PromotionError,match='peak exceeds capacity'):_run(c,plan,recovering=True)
    assert _repair_snapshot(c['tx'])==before and foreign.read_bytes()==b'x'*8192


@pytest.mark.parametrize('bad',['wrong-state','candidate','candidate-child','unknown-field','unknown-service','other-ancestor','manifest-digest','missing-context','actor-root','helper-root','rollback-root'])
def test_repair2_shared_state_scope_does_not_exempt_resource_references(case,bad):
    c=case;b=_repair_cancelled_producer(c);dep=b['dependencies'][0];path=Path(dep['receipt']['path'])
    receipt=json.loads(path.read_bytes());authority=receipt['quiesce']['authority']
    previous=authority['files']['previous_authorities'];label=runtime.SERVICE_LABELS[0]
    if bad=='wrong-state':previous[label]['declared_receipt']['publisher_state_root']=str(c['scratch']/'elsewhere')
    elif bad=='candidate':previous[label]['process_roots']['publisher_state_root']=str(c['root'])
    elif bad=='candidate-child':previous[label]['declared_receipt']['publisher_state_root']=str(c['root']/'children')
    elif bad=='unknown-field':previous[label]['rollback_root']=c['manifest']['publisher_state_root']
    elif bad=='unknown-service':previous['com.foreign.job']=previous[label]
    elif bad=='other-ancestor':previous[label]['process_roots']['publisher_state_root']=str(c['root'].parent.parent)
    elif bad in ('actor-root','helper-root','rollback-root'):previous[label][bad.replace('-','_')]=str(c['root'])
    elif bad=='manifest-digest':b['manifest_digest']='0'*64
    elif bad=='missing-context':b.pop('manifest_path')
    receipt['quiesce']['authority_digest']=promotion._json_digest(authority)
    dep['receipt']['sha256']=_write(path,receipt);before=_repair_snapshot(c['tx'])
    with pytest.raises((promotion.PromotionError,runtime.RuntimeManifestError)):
        promotion._rp_qualify(b,c['root'])
    assert _repair_snapshot(c['tx'])==before


def _repair3_barrier(c):
    ready=c['scratch']/'barrier-readiness'
    for label in runtime.SERVICE_LABELS:runtime.write_readiness_ack(ready,c['manifest'],label)
    path=Path(c['binding']['barrier']);runtime.activate_barrier(path,ready,c['manifest'])
    c['binding']['barrier_identity']=activation.capture_file_identity(path)
    c['binding']['parent_identity']=activation._file_identity(c['root'].parent)
    _reseal(c)
    return path


def _repair3_quiesce(c):
    """沿既有微型normal plist template，真跑原quiesce；只有Git/launchctl runner離線。"""
    import importlib.util
    template_root=Path(promotion.__file__).resolve().parents[1]/'tests'
    spec=importlib.util.spec_from_file_location('repair3_normal_templates',template_root/'test_p1_07_pubguard_controller.py')
    saved_path=list(sys.path);saved_alias=sys.modules.get('pubguard_controller_under_test')
    try:
        unit=importlib.util.module_from_spec(spec);spec.loader.exec_module(unit)
    finally:
        sys.path[:]=saved_path
        if saved_alias is None:sys.modules.pop('pubguard_controller_under_test',None)
        else:sys.modules['pubguard_controller_under_test']=saved_alias
    # 舊檔只供plist template與offline runner；產品呼叫固定為本SOURCE模組。
    unit.controller=promotion;unit.manifest=runtime;unit.activation=activation
    assert unit.controller is promotion and unit.manifest is runtime
    host=unit.PublisherGuardControllerUnit();host.setUp()
    try:
        host._mixed_previous_full_target_fixture()
        old=host.new
        replacements={str(host.new_path):c['binding']['manifest_path'],
                      str(host.state/f"four-lane-activation-{old['generation']}.barrier"):c['binding']['barrier'],
                      str(host.ready):str(c['scratch']/'barrier-readiness')}
        for key,value in old.items():
            if isinstance(value,str) and isinstance(c['manifest'].get(key),str):replacements[value]=c['manifest'][key]
        for label in runtime.SERVICE_LABELS:
            payload=plistlib.loads((host.stage/f'{label}.plist').read_bytes())
            def relocate(value):
                if isinstance(value,dict):return {k:relocate(v) for k,v in value.items()}
                if isinstance(value,list):return [relocate(v) for v in value]
                if isinstance(value,str):
                    if value in replacements:return replacements[value]
                    for prefix in sorted(replacements,key=len,reverse=True):
                        if prefix.startswith('/') and value.startswith(prefix+'/'):
                            return replacements[prefix]+value[len(prefix):]
                return value
            payload=relocate(payload)
            lane=label.removeprefix('com.pantheon.agy-gemini-')
            if lane in ('new','rewrite','i18n-new','i18n-rewrite'):
                # 真normal尾參依原契約構造，不能把lane字串當成generation一起搬移。
                payload['ProgramArguments'][17:]=[c['manifest']['python_executable'],'-m','scripts.agy_gemini_runner',
                    '--queue-root',str(Path(c['manifest']['queue_root'])/'lanes'/lane),'--lane',lane,'process-once']
                if 'AGY_GEMINI_LANE' in payload['EnvironmentVariables']:payload['EnvironmentVariables']['AGY_GEMINI_LANE']=lane
            path=Path(c['binding']['installed'][label]['path']);path.write_bytes(plistlib.dumps(payload));path.chmod(0o600)
            c['binding']['installed'][label]['sha256']=promotion.file_sha256(path)
        capacity=c['scratch']/'quiesce-capacity.json';capacity.write_bytes(host.capacity_path.read_bytes())
        q=promotion.PublisherGuardQuiesceRequest(source_repo=Path(promotion.__file__).resolve().parents[1],
            expected_remote=host.request.expected_remote,old_manifest_path=Path(c['binding']['manifest_path']),
            launch_agents_dir=Path(c['binding']['installed'][runtime.SERVICE_LABELS[0]]['path']).parent,
            transaction_root=c['scratch']/'quiesce-transaction',capacity_receipt_path=capacity,
            capacity_receipt_digest=promotion.file_sha256(capacity),wait_timeout_seconds=5,command_timeout_seconds=2)
        host.source=q.source_repo;host.old_actor=Path(c['manifest']['actor_root']);host.launch=q.launch_agents_dir
        host.old_path=q.old_manifest_path;host.old=c['manifest'];host.state=Path(c['manifest']['publisher_state_root']);host.request=q
        unit.OLD=c['manifest']['actor_head']
        runner=host.runner;runner.loaded={label:True for label in runtime.SERVICE_LABELS};runner.disabled=set()
    finally:
        host.doCleanups()  # template自有暫檔及其actor-head mock在產品執行前已結束。
    def offline(argv,*,timeout):
        if argv[:2] in (['/bin/launchctl','enable'],['/bin/launchctl','disable']):
            label=argv[2].split('/')[-1];assert label in runtime.SERVICE_LABELS
            if argv[1]=='disable':
                runtime.assert_runtime_shutdown_lease(host.state);runner.disabled.add(label)
            else:runner.disabled.discard(label)
            return subprocess.CompletedProcess(argv,0,'','')
        return runner(argv,timeout=timeout)
    barrier=_repair3_barrier(c);before=activation.capture_file_identity(barrier)
    receipt=promotion.quiesce_publisher_guard(q,runner=offline)
    assert receipt['status']=='QUIESCED' and receipt['errors']==[] and receipt['quiesce']['proof']['ex_released']
    assert runner.disabled==set(runtime.SERVICE_LABELS) and not any(runner.loaded.values())
    seals=[r['barrier'] for r in receipt['quiesce']['authority']['files']['previous_authorities'].values()]
    assert len(seals)==7 and all(seal==before for seal in seals)
    assert activation.capture_file_identity(barrier)==before
    c['binding']['barrier_identity']=seals[0];_reseal(c)
    evidence=os.environ.get('REPAIR1_OBSERVATIONS')
    if evidence:
        raw=Path(evidence);raw.mkdir(exist_ok=True)
        prefix=Path(os.environ['TMPDIR']).name
        (raw/(prefix+'-quiesce-receipt.json')).write_bytes(promotion._pg_receipt_path(q).read_bytes())
        (raw/(prefix+'-barrier.json')).write_bytes(barrier.read_bytes())
        _repair_observe(prefix+'-barrier-handoff',{'barrier_identity':before,'seven_seals':seals,'status':receipt['status']})
    return barrier,receipt


def test_repair3_original_quiesce_to_preservation_retains_sealed_barrier(case):
    c=case;barrier,qreceipt=_repair3_quiesce(c);before=activation.capture_file_identity(barrier)
    plan=_plan(c)
    assert plan['binding']['barrier_identity']==before
    result=_run(c,plan)
    assert result['status']=='COMPLETE' and activation.capture_file_identity(barrier)==before
    assert qreceipt['status']=='QUIESCED'


@pytest.mark.parametrize('bad',['unsealed','seal-path','binding-path','generation','manifest','owner','labels','symlink','inode','missing','bytes','mtime','mode','owner-go'])
def test_repair3_barrier_admission_rejects_drift(case,bad):
    c=case;path=_repair3_barrier(c)
    if bad=='unsealed':c['binding'].pop('barrier_identity')
    elif bad=='seal-path':c['binding']['barrier_identity']['path']=str(c['scratch']/'another.barrier')
    elif bad=='binding-path':c['binding']['barrier']=str(c['scratch']/'another.barrier')
    elif bad in ('generation','manifest','owner','labels'):
        value=json.loads(path.read_bytes());key={'generation':'generation','manifest':'manifest_digest','owner':'owner_uid','labels':'service_labels'}[bad]
        value[key]={'generation':'wrong-generation','manifest':'0'*64,'owner':os.getuid()+1,'labels':[]}[bad]
        _write(path,value);c['binding']['barrier_identity']=activation.capture_file_identity(path)
    elif bad in ('symlink','inode','missing'):
        moved=path.with_name('original-barrier-held');path.rename(moved)
        if bad=='symlink':os.symlink(moved,path)
        elif bad=='inode':path.write_bytes(moved.read_bytes());path.chmod(0o600)
    elif bad=='bytes':path.write_bytes(path.read_bytes()+b' ')
    elif bad=='mtime':os.utime(path,ns=(path.stat().st_atime_ns,path.stat().st_mtime_ns+1000000))
    elif bad=='mode':path.chmod(0o640)
    elif bad=='owner-go':c['binding']['barrier_identity']['sha256']='0'*64
    _reseal(c,go=bad!='owner-go');before=_repair_snapshot(c['tx'])
    with pytest.raises((activation.RuntimeActivationError,promotion.PromotionError,runtime.RuntimeManifestError,OSError)):_plan(c)
    assert _repair_snapshot(c['tx'])==before and c['root'].is_dir()


@pytest.mark.parametrize('sealed',[False,True])
def test_repair3_barrier_checkpoint_before_first_save(case,monkeypatch,sealed):
    c=case
    if sealed:_repair3_barrier(c)
    plan=_plan(c);preflight=promotion._rp_preflight
    def drift(*args,**kwargs):
        value=preflight(*args,**kwargs)
        path=Path(c['binding']['barrier'])
        if sealed:os.utime(path,ns=(path.stat().st_atime_ns,path.stat().st_mtime_ns+1000000))
        else:path.write_bytes(b'foreign barrier appeared')
        return value
    before=_repair_snapshot(c['tx'])
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_preflight',drift)
        with pytest.raises(activation.RuntimeActivationError):_run(c,plan)
    assert _repair_snapshot(c['tx'])==before and c['root'].is_dir()


@pytest.mark.parametrize('phase',['pack','restore'])
def test_repair3_barrier_drift_stops_next_owned_write(case,monkeypatch,phase):
    c=case;path=_repair3_barrier(c);plan=_plan(c);hit=[]
    def drift():
        os.utime(path,ns=(path.stat().st_atime_ns,path.stat().st_mtime_ns+1000000))
        hit.append(_repair_snapshot(c['tx']))
    with monkeypatch.context() as patch:
        if phase=='pack':
            pack=promotion._rp_pack
            def intercepted(*args,**kwargs):
                opened=kwargs['opened']
                def owned(*a,**k):opened(*a,**k);drift()
                return pack(*args,**{**kwargs,'opened':owned})
            patch.setattr(promotion,'_rp_pack',intercepted)
        else:
            factory=promotion._rp_restore_progress
            def progress(*args,**kwargs):
                note=factory(*args,**kwargs)
                def observed(action,name,**facts):
                    note(action,name,**facts)
                    if action=='owned' and facts['entry']['metadata']['kind']=='file':drift()
                return observed
            patch.setattr(promotion,'_rp_restore_progress',progress)
        with pytest.raises(activation.RuntimeActivationError):_run(c,plan)
    assert len(hit)==1 and _repair_snapshot(c['tx'])==hit[0] and c['root'].is_dir()


@pytest.mark.parametrize('bad',['inode','missing','bytes','mtime','mode','new-seal','drop-seal'])
def test_repair3_same_receipt_barrier_seal_cannot_change(case,bad):
    c=case;path=_repair3_barrier(c);plan=_plan(c)
    with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,failure_injection='archive-fsync')
    if bad in ('inode','missing','new-seal','drop-seal'):
        moved=path.with_name('recover-original-held');path.rename(moved)
        if bad in ('inode','new-seal'):path.write_bytes(moved.read_bytes());path.chmod(0o600)
        if bad=='new-seal':c['binding']['barrier_identity']=activation.capture_file_identity(path);_reseal(c)
        if bad=='drop-seal':c['binding'].pop('barrier_identity');_reseal(c)
    elif bad=='bytes':path.write_bytes(path.read_bytes()+b' ')
    elif bad=='mtime':os.utime(path,ns=(path.stat().st_atime_ns,path.stat().st_mtime_ns+1000000))
    elif bad=='mode':path.chmod(0o640)
    before=_repair_snapshot(c['tx'])
    with pytest.raises((activation.RuntimeActivationError,promotion.PromotionError,OSError)):_run(c,plan,recovering=True)
    assert _repair_snapshot(c['tx'])==before and c['root'].is_dir()


def test_repair3_preserved_barrier_same_receipt_recover(case):
    c=case;path=_repair3_barrier(c);before=activation.capture_file_identity(path);plan=_plan(c)
    with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,failure_injection='archive-fsync')
    assert _run(c,plan,recovering=True)['status']=='COMPLETE'
    assert activation.capture_file_identity(path)==before


@pytest.mark.parametrize('label',runtime.SERVICE_LABELS)
@pytest.mark.parametrize('fault',['loaded','enabled'])
def test_repair3_preserved_barrier_does_not_bypass_service_fence(case,label,fault):
    c=case;_repair3_barrier(c);control=Path(c['binding']['control']['path'])
    script='#!'+sys.executable+'\nimport sys\nlabels='+repr(runtime.SERVICE_LABELS)+'\n'
    script+='if sys.argv[1]=="print-disabled":\n print("{\\n"+"\\n".join(\'"\'+n+\'" => \'+(\'enabled\' if n=='+repr(label)+' and '+repr(fault=='enabled')+' else \'disabled\') for n in labels)+"\\n}");sys.exit(0)\n'
    script+='if sys.argv[1]=="print":sys.exit(0 if sys.argv[2].split("/")[-1]=='+repr(label)+' and '+repr(fault=='loaded')+' else 113)\nraise SystemExit("NO NATIVE FORWARDING")\n'
    control.write_text(script);control.chmod(0o700)
    c['binding']['control']={'path':str(control),'sha256':promotion.file_sha256(control),**activation._file_identity(control)}
    _reseal(c);before=_repair_snapshot(c['tx'])
    with pytest.raises(activation.RuntimeActivationError,match='loaded/UNKNOWN|disabled identity'):_plan(c)
    assert _repair_snapshot(c['tx'])==before and c['root'].is_dir()


@pytest.mark.parametrize('fault',['expired','operator','code','ex'])
def test_repair3_preserved_barrier_retains_authority_fences(case,fault):
    c=case;_repair3_barrier(c)
    if fault=='expired':c['binding']['window']['expires']=time.time()-1
    elif fault=='operator':c['binding']['operator']['birth']='wrong-birth'
    elif fault=='code':c['binding']['source_files'][activation.RETIRED_MAINTENANCE_CODE[0]]='0'*64
    _reseal(c);before=_repair_snapshot(c['tx'])
    if fault=='ex':
        import fcntl
        with (Path(c['manifest']['publisher_state_root'])/'runtime-work.lock').open('rb') as held:
            fcntl.flock(held,fcntl.LOCK_SH|fcntl.LOCK_NB)
            with pytest.raises(runtime.RuntimeWorkBusy):_plan(c)
    else:
        with pytest.raises(activation.RuntimeActivationError):_plan(c)
    assert _repair_snapshot(c['tx'])==before and c['root'].is_dir()


_LOCAL_NAMES=('.DS_Store','artifacts/.DS_Store','artifacts/fortune_council/.DS_Store','app/.DS_Store','app/web/.DS_Store')
_LOCAL_PROVENANCE='01020030bc9b4446856a4d'


def _local_source_case(c,monkeypatch):
    """原archive的來源缺標記作明示oracle；還原inode/FD/實際OS標記與所有bytes仍真讀寫。"""
    import ctypes
    for name in _LOCAL_NAMES:
        path=c['root']/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'original Finder data'+b'\0'*(6148-20))
        lib=promotion._rp_libc();lib.setxattr.argtypes=[ctypes.c_char_p,ctypes.c_char_p,ctypes.c_void_p,ctypes.c_size_t,ctypes.c_uint32,ctypes.c_int]
        assert lib.setxattr(os.fsencode(path),b'com.apple.FinderInfo',bytes.fromhex('2020202020202020401000000000000000000000000000000000000000000000'),32,0,1)==0
        os.chflags(path,32768)
    original=promotion._rp_xattrs
    def source_oracle(path):
        attrs=original(path);p=Path(path)
        claim=c['root'].with_name(c['root'].name+'.retired-'+hashlib.sha256(str(c['tx']).encode()).hexdigest()[:20])
        for source in (c['root'],claim):
            if p.is_relative_to(source) and str(p.relative_to(source)) in _LOCAL_NAMES:attrs.pop('com.apple.provenance',None)
        return attrs
    monkeypatch.setattr(promotion,'_rp_xattrs',source_oracle)
    c['binding']['root_identity']=activation._file_identity(c['root']);_reseal(c)
    return c



def _local_policy(c,inventory):
    return {'kind':'creation-provenance-v1','root':str(c['root']),'transaction_root':str(c['tx']),
            'inventory_digest':promotion._json_digest(inventory),'creation_value':_LOCAL_PROVENANCE,
            'members':{n:promotion._json_digest(inventory[n]['metadata']) for n in _LOCAL_NAMES}}


def _local_legacy_seed(c,monkeypatch):
    """legacy原writer的ARCHIVED半樹；舊setter RED已另留，只重建其已觀測終態不重試刪OS標記。"""
    c['go_path']=c['scratch']/'origin-owner-go.json';c['binding']['approval']['path']=str(c['go_path']);_reseal(c)
    plan=_plan(c);setter=promotion._rp_set_metadata
    def legacy_failure(path,expected,**kwargs):
        desired=json.loads(json.dumps(expected))
        if Path(path).name=='.DS_Store' and Path(path).is_relative_to(c['tx']):
            desired['xattrs']['com.apple.provenance']=_LOCAL_PROVENANCE
            setter(path,desired,**{**kwargs,'preserve_creation':True})
            raise promotion.PromotionError('captured legacy metadata restore readback mismatch')
        return setter(path,expected,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_set_metadata',legacy_failure)
        with pytest.raises(promotion.PromotionError,match='captured legacy'):_run(c,plan)
    old=c['scratch']/'origin-binding.json';old.write_bytes(c['bp'].read_bytes());old.chmod(0o600)
    receipt=json.loads((c['tx']/'publisher-guard-receipt.json').read_bytes())
    assert receipt['status']=='ARCHIVED' and receipt['removed_count']==0
    c['go_path']=c['scratch']/'new-owner-go.json';c['binding']['approval']['path']=str(c['go_path'])
    c['binding']['metadata_policy']=_local_policy(c,plan['inventory'])
    c['binding']['adoption']={'kind':'edc-fixed-executor-v1','origin_binding':{'path':str(old),'sha256':promotion.file_sha256(old)},
        'plan_digest':plan['plan_digest'],'inventory_digest':plan['inventory_digest'],'archive_sha256':receipt['archive_sha256'],
        'to_source_head':c['binding']['source_head'],'to_source_files':c['binding']['source_files'],
        'metadata_policy_digest':promotion._json_digest(c['binding']['metadata_policy'])}
    _reseal(c);return plan


def test_local_public_recover_metadata_policy_and_retained_witnesses(case,monkeypatch):
    c=_local_source_case(case,monkeypatch);plan=_local_legacy_seed(c,monkeypatch)
    original=json.loads((c['tx']/'publisher-guard-receipt.json').read_bytes())['plan']
    result=_run(c,plan,recovering=True)
    assert result['status']=='COMPLETE' and result['plan']==original
    assert result['executor_adoption']['to']['metadata_policy']==c['binding']['metadata_policy']
    records=[v for h in result['verification_history'] for v in h['metadata_witnesses']]
    assert len(records)==5 and all(v['sealed']['metadata']['xattrs']['com.apple.provenance']==_LOCAL_PROVENANCE for v in records)
    assert _run(c,plan,recovering=True)['status']=='COMPLETE'


@pytest.mark.parametrize('point',['owned','sealed','absent','purging'])
def test_local_adopted_same_to_reentry_after_actual_side_effect(case,monkeypatch,point):
    c=_local_source_case(case,monkeypatch);plan=_local_legacy_seed(c,monkeypatch)
    factory=promotion._rp_restore_progress;hit=[]
    def progress(*args,**kwargs):
        note=factory(*args,**kwargs)
        def observed(action,name,**facts):
            note(action,name,**facts)
            if name in _LOCAL_NAMES and action==point:
                hit.append(name);raise promotion.PromotionCrashStop('new executor actual '+point)
        return observed
    with monkeypatch.context() as patch:
        if point!='purging':patch.setattr(promotion,'_rp_restore_progress',progress)
        with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,recovering=True,**({'failure_injection':'purge'} if point=='purging' else {}))
    receipt=json.loads((c['tx']/'publisher-guard-receipt.json').read_bytes());assert receipt.get('executor_adoption')
    if point=='purging':assert receipt['status']=='PURGING'
    else:assert hit
    c['binding']['window'].update(nonce='same-to-new-window-0001',start=time.time()-1,expires=time.time()+590);_reseal(c)
    assert _run(c,plan,recovering=True)['status']=='COMPLETE'


@pytest.mark.parametrize('field',['manifest_path','manifest_sha256','installed','barrier','lease','controller_locks','control','dependencies','capacity','historical_coverage','source_root'])
def test_local_adoption_cannot_wash_original_control_both_sides(case,monkeypatch,field):
    c=_local_source_case(case,monkeypatch);plan=_local_legacy_seed(c,monkeypatch)
    # 新go同時跟著變仍不能冒充原sealed binding；不走錯值的現場操作。
    b=c['binding'];old=json.loads(Path(b['adoption']['origin_binding']['path']).read_bytes())
    changed=json.loads(json.dumps(b));changed[field]={'washed':True}
    if field in ('manifest_path','manifest_sha256','barrier','source_root'):changed[field]='washed'
    # 此層唯讀validator先對原件比較；外部控制面不需也不准執行。
    with pytest.raises((activation.RuntimeActivationError,KeyError,TypeError)):
        activation.retired_adoption_origin(changed)
    assert c['root'].is_dir() and old[field] if field in old else c['root'].is_dir()


def test_local_policy_full_same_restorer_and_source_stays_raw(case,monkeypatch):
    c=_local_source_case(case,monkeypatch);inventory=promotion._rp_inventory(c['root']);policy=_local_policy(c,inventory)
    archive=c['tx']/'full-fixture.tar';promotion._rp_pack(c['root'],archive)
    proof=promotion._rp_restore_check(archive,inventory,c['tx']/'full-fixture',full=True,policy=policy)
    assert proof['full_tree'] and set(proof['creation_witnesses'])==set(_LOCAL_NAMES)
    assert all('com.apple.provenance' not in inventory[n]['metadata']['xattrs'] for n in _LOCAL_NAMES)


@pytest.mark.parametrize('bad',['different-name','alias','source-mark','FinderInfo','flags','missing-witness','wrong-name','wrong-tx','wrong-root','creation-value','borrowed-fd','hardlink'])
def test_local_effective_expectation_requires_actual_creation_witness(case,monkeypatch,bad):
    c=_local_source_case(case,monkeypatch);inventory=promotion._rp_inventory(c['root']);policy=_local_policy(c,inventory)
    name='.DS_Store';root=c['tx']/'witness-check';root.mkdir();path=root/name
    fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        entry=json.loads(json.dumps(inventory[name]));created=promotion._rp_entry(path)
        witness={'relative':name,'transaction_root':str(c['tx']),'restore_root':str(root),'created':created}
        identity=promotion._rp_identity(os.fstat(fd));actual=promotion._rp_effective(entry,name,witness,policy,identity,root)
        assert actual['metadata']['xattrs']['com.apple.provenance']==_LOCAL_PROVENANCE
        assert 'com.apple.provenance' not in entry['metadata']['xattrs']
        if bad in ('different-name','alias'):
            other='ordinary.bin' if bad=='different-name' else 'nested/.DS_Store'
            got=promotion._rp_effective(entry,other,witness,policy,identity,root)
            assert 'com.apple.provenance' not in got['metadata']['xattrs'];return
        if bad=='source-mark':entry['metadata']['xattrs']['com.apple.provenance']='00'
        elif bad=='FinderInfo':entry['metadata']['xattrs'].pop('com.apple.FinderInfo')
        elif bad=='flags':entry['metadata']['flags']=0
        elif bad=='missing-witness':witness=None
        elif bad=='wrong-name':witness['relative']='app/.DS_Store'
        elif bad=='wrong-tx':witness['transaction_root']=str(c['scratch'])
        elif bad=='wrong-root':witness['restore_root']=str(c['scratch'])
        elif bad=='creation-value':witness['created']['metadata']['xattrs']['com.apple.provenance']='00'
        elif bad=='borrowed-fd':
            other=root/'equal-empty-bytes';other.touch();identity=promotion._rp_entry(other)['identity']
        elif bad=='hardlink':os.link(path,root/'other-name');identity=promotion._rp_identity(os.fstat(fd))
        with pytest.raises(promotion.PromotionError):promotion._rp_effective(entry,name,witness,policy,identity,root)
    finally:os.close(fd)


@pytest.mark.parametrize('drift',['missing','changed'])
def test_local_sealed_mark_drift_public_recover_does_not_reapprove_source_equal(case,monkeypatch,drift):
    c=_local_source_case(case,monkeypatch);plan=_local_legacy_seed(c,monkeypatch);factory=promotion._rp_restore_progress
    def factory_stop(*args,**kwargs):
        note=factory(*args,**kwargs)
        def observed(action,name,**facts):
            note(action,name,**facts)
            if action=='sealed' and name=='.DS_Store':raise promotion.PromotionCrashStop('sealed special leaf')
        return observed
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_restore_progress',factory_stop)
        with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,recovering=True)
    reader=promotion._rp_xattrs
    def changed(path):
        values=reader(path)
        if Path(path)==c['tx']/'retired-verify/.DS_Store':
            if drift=='missing':values.pop('com.apple.provenance',None)
            else:values['com.apple.provenance']='00'
        return values
    before=(c['tx']/'publisher-guard-receipt.json').read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_xattrs',changed)  # 明示讀回故障；不寫或刪OS生成屬性。
        with pytest.raises(promotion.PromotionError):_run(c,plan,recovering=True)
    assert (c['tx']/'publisher-guard-receipt.json').read_bytes()==before and c['root'].is_dir()


@pytest.mark.parametrize('bad',['new-policy','downgrade','archive','inventory','pending-remove','source','helper','go','origin-go','origin-both'])
def test_local_public_recover_adoption_rejects_changed_authority(case,monkeypatch,bad):
    c=_local_source_case(case,monkeypatch);plan=_local_legacy_seed(c,monkeypatch)
    if bad in ('new-policy','downgrade'):
        factory=promotion._rp_restore_progress
        def stop(*a,**kw):
            note=factory(*a,**kw)
            def observed(action,name,**facts):
                note(action,name,**facts)
                if action=='owned' and name=='.DS_Store':raise promotion.PromotionCrashStop('adopted')
            return observed
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_rp_restore_progress',stop)
            with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,recovering=True)
        if bad=='new-policy':
            c['binding']['metadata_policy']['creation_value']='00'
            c['binding']['adoption']['metadata_policy_digest']=promotion._json_digest(c['binding']['metadata_policy'])
        else:
            c['binding'].pop('adoption');c['binding'].pop('metadata_policy')
    elif bad in ('archive','inventory'):c['binding']['adoption'][bad+'_sha256' if bad=='archive' else 'inventory_digest']='0'*64
    elif bad=='source':c['binding']['source_head']='2'*40;c['binding']['adoption']['to_source_head']='2'*40
    elif bad=='helper':c['binding']['source_files'][activation.RETIRED_MAINTENANCE_CODE[0]]='0'*64
    elif bad=='go':c['go']['revoked']=True
    elif bad in ('origin-go','origin-both'):
        origin_path=Path(c['binding']['adoption']['origin_binding']['path']);origin=json.loads(origin_path.read_bytes())
        old_go_path=Path(origin['approval']['path']);old_go=json.loads(old_go_path.read_bytes());old_go['revoked']=True
        changed=_write(old_go_path,old_go)
        if bad=='origin-both':
            origin['approval']['sha256']=changed;c['binding']['adoption']['origin_binding']['sha256']=_write(origin_path,origin)
    else:
        receipt=json.loads((c['tx']/'publisher-guard-receipt.json').read_bytes());receipt['remove_event']={'outcome':'INTENT'}
        _write(c['tx']/'publisher-guard-receipt.json',receipt)
    _reseal(c);before=(c['tx']/'publisher-guard-receipt.json').read_bytes()
    with pytest.raises((promotion.PromotionError,activation.RuntimeActivationError)):_run(c,plan,recovering=True)
    assert (c['tx']/'publisher-guard-receipt.json').read_bytes()==before and c['root'].is_dir()


def test_local_adoption_budget_refusal_precedes_first_receipt_update(case,monkeypatch):
    c=_local_source_case(case,monkeypatch);plan=_local_legacy_seed(c,monkeypatch)
    before=(c['tx']/'publisher-guard-receipt.json').read_bytes()
    monkeypatch.setattr(guard,'_host_capacity_sample',lambda path:{'disk_total_bytes':200*1024**3,
        'admission_available_bytes':1,'capacity_available':True,'capacity_source':'explicit fixture insufficient'})
    with pytest.raises(promotion.PromotionError,match='host/restart'):_run(c,plan,recovering=True)
    assert (c['tx']/'publisher-guard-receipt.json').read_bytes()==before and c['root'].is_dir()


def test_local_adoption_durable_ack_response_loss_reenters(case,monkeypatch):
    c=_local_source_case(case,monkeypatch);plan=_local_legacy_seed(c,monkeypatch);save=promotion._pg_save;hit=[]
    def interrupted(request,receipt):
        save(request,receipt)
        if receipt.get('executor_adoption') and not hit:
            hit.append(True);raise promotion.PromotionCrashStop('durable adoption ack then response loss')
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_pg_save',interrupted)
        with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,recovering=True)
    assert hit and _run(c,plan,recovering=True)['status']=='COMPLETE'


def test_local_historical_operator_not_reactivated_or_immutable(case,monkeypatch):
    c=_local_source_case(case,monkeypatch);plan=_local_legacy_seed(c,monkeypatch)
    # 舊go只讀作歷史；這兩個合法變動不落入舊control逐欄相等要求。
    fresh=json.loads(json.dumps(c['binding']));fresh['operator']={'pid':123,'uid':os.getuid(),'birth':[1,2]}
    fresh['window']={'nonce':'next-legal-window-00001','start':0,'expires':1}
    origin,_=activation.retired_adoption_origin(fresh)
    assert origin['operator']!=fresh['operator']
    # 真正public入口仍必拒絕這個當前無效operator/window，不能靠歷史核對通過授權。
    c['binding']=fresh;_reseal(c)
    with pytest.raises(activation.RuntimeActivationError):_run(c,plan,recovering=True)


@pytest.mark.parametrize('with_policy',[False,True])
def test_local_foreign_replacement_before_owned_never_becomes_receipt_authority(case,monkeypatch,with_policy):
    c=case
    if with_policy:
        _local_source_case(c,monkeypatch);c['binding']['metadata_policy']=_local_policy(c,promotion._rp_inventory(c['root']));_reseal(c)
    plan=_plan(c);entry=promotion._rp_entry;target=c['tx']/'retired-verify/.DS_Store';hit=[]
    def swapped(path):
        p=Path(path)
        if p==target and p.exists() and p.stat().st_size==0 and not hit:
            p.rename(c['scratch']/'original-created-held');p.write_bytes(b'');p.chmod(0o600);hit.append(p.stat().st_ino)
        return entry(path)
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_entry',swapped)
        with pytest.raises(Exception):_run(c,plan)
    assert len(hit)==1 and target.exists() and target.stat().st_ino==hit[0] and c['root'].is_dir()
    receipt=json.loads((c['tx']/'publisher-guard-receipt.json').read_bytes());current=receipt.get('verification',{}).get('current')
    assert current is None or current['created']['identity']['inode']!=hit[0]
    with pytest.raises(Exception):_run(c,plan,recovering=True)
    assert target.exists() and target.stat().st_ino==hit[0] and c['root'].is_dir()
    assert promotion._rp_inventory(c['root'])==plan['inventory']
    assert promotion.file_sha256(Path(receipt['archive']))==receipt['archive_sha256']


# 後審修正1：完整外來原件與真 Darwin descriptor 能力，不以晚到拒絕冒充保全。
def _fd_fix_snapshot(path):
    entry = promotion._rp_entry(path)
    # 列目錄本身可能更新atime；觀測先完成再取完整stat，不刪除任何欄位。
    children = {p.name:_fd_fix_snapshot(p) for p in path.iterdir()} if path.is_dir() and not path.is_symlink() else None
    s = path.lstat()
    fields = ('st_dev','st_ino','st_mode','st_nlink','st_uid','st_gid','st_size',
              'st_atime_ns','st_mtime_ns','st_ctime_ns','st_birthtime','st_flags','st_blocks')
    result = {'entry':entry,'stat':{n:getattr(s,n) for n in fields}}
    if children is not None:
        result['children'] = children
    return result


def _fd_fix_foreign(path, kind, scratch):
    held = scratch/'held-original'
    path.rename(held)
    if kind == 'dir':
        path.mkdir();(path/'foreign-body').write_bytes(b'FOREIGN DIRECTORY CONTENT')
    elif kind == 'link':
        os.symlink(str(scratch/'foreign-target'),path)
    else:
        path.write_bytes(b'FOREIGN SENTINEL')
    os.chmod(path,0o750 if kind=='dir' else 0o640,follow_symlinks=False)
    os.utime(path,ns=(1700000010000000000,1700000010000000000),follow_symlinks=False)
    lib=promotion._rp_libc();body=b'FREN'.ljust(32,b'\0')
    assert lib.setxattr(os.fsencode(path),b'com.apple.FinderInfo',body,32,0,1)==0
    return _fd_fix_snapshot(path)


@pytest.mark.parametrize('with_policy',[False,True])
@pytest.mark.parametrize('kind',['file','dir','link'])
def test_fd_fix_durable_metadata_intent_keeps_foreign_and_receipt(case,monkeypatch,kind,with_policy):
    """原public writer三類INTENT後換名；foreign不變且同receipt recover不能認領。"""
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    c=case
    if with_policy:
        _local_source_case(c,monkeypatch)
        c['binding']['metadata_policy']=_local_policy(c,promotion._rp_inventory(c['root']));_reseal(c)
    plan=_plan(c);factory=promotion._rp_restore_progress;hit=[]
    name='.DS_Store' if kind=='file' else '.venv/bin/python' if kind=='link' else '.venv'
    target=c['tx']/'retired-verify'/name
    def factory_with_swap(*a,**kw):
        note=factory(*a,**kw)
        def observe(action,relative,**facts):
            note(action,relative,**facts)
            if action=='intent' and relative==name and facts.get('operation')=='metadata' and not hit:
                hit.append(_fd_fix_foreign(target,kind,c['scratch']))
        return observe
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_restore_progress',factory_with_swap)
        with pytest.raises((promotion.PromotionError,FilesystemAuthorityError)):_run(c,plan)
    assert len(hit)==1 and _fd_fix_snapshot(target)==hit[0]
    print(json.dumps({'case':'fd-durable-intent','kind':kind,'policy':with_policy,'name':name,
                      'fired':len(hit),'before':hit[0],'after':_fd_fix_snapshot(target)},sort_keys=True),flush=True)
    receipt=json.loads((c['tx']/'publisher-guard-receipt.json').read_bytes())
    assert receipt['status']=='ARCHIVED' and receipt['removed_count']==0
    members=promotion._rp_verification_members(receipt,plan['inventory'])
    assert members[name]['created']['identity']['inode']!=target.lstat().st_ino
    with pytest.raises((promotion.PromotionError,FilesystemAuthorityError)):_run(c,plan,recovering=True)
    assert _fd_fix_snapshot(target)==hit[0] and promotion._rp_inventory(c['root'])==plan['inventory']
    assert promotion.file_sha256(Path(receipt['archive']))==receipt['archive_sha256']


def _fd_fix_operand(tmp_path,kind):
    target=tmp_path/'external-target';target.write_bytes(b'EXTERNAL MUST NOT CHANGE')
    path=tmp_path/('.DS_Store' if kind=='file' else kind)
    if kind=='file':path.write_bytes(b'OWNED BODY')
    elif kind=='dir':path.mkdir()
    else:os.symlink(str(target),path)
    flags=os.O_RDONLY|os.O_NONBLOCK
    flags|=0x00200000 if kind=='link' else os.O_NOFOLLOW
    if kind=='dir':flags|=os.O_DIRECTORY
    fd=os.open(path,flags);parent=os.open(tmp_path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    return path,fd,parent,target


@pytest.mark.parametrize('kind',['file','dir','link'])
def test_fd_fix_native_descriptor_metadata_and_symlink_target(tmp_path,kind):
    """真f*支援含FinderInfo刪/寫與ns時間；外部target完整stat/body不變。"""
    path,fd,parent,target=_fd_fix_operand(tmp_path,kind)
    before=_fd_fix_snapshot(target)
    try:
        expected=promotion._rp_metadata(path);expected['mode']=0o640;expected['mtime_ns']=1700000000123456789
        expected['flags']=32768 if kind=='file' else 0
        expected['xattrs']['com.apple.FinderInfo']=(b'FDFX'.ljust(32,b'\0')).hex()
        promotion._rp_set_metadata(path,expected,fd=fd,parent_fd=parent,leaf=path.name)
        assert promotion._rp_metadata(path)==expected
        del expected['xattrs']['com.apple.FinderInfo']
        promotion._rp_set_metadata(path,expected,fd=fd,parent_fd=parent,leaf=path.name)
        assert promotion._rp_metadata(path)==expected and _fd_fix_snapshot(target)==before
    finally:os.close(fd);os.close(parent)


@pytest.mark.parametrize('kind',['file','dir','link'])
@pytest.mark.parametrize('operation',['remove','set','owner','mode','time','flags'])
@pytest.mark.parametrize('boundary',['checkpoint','syscall','failure'])
def test_fd_fix_metadata_operation_boundary_never_changes_foreign(tmp_path,monkeypatch,kind,operation,boundary):
    """逐副作用矩陣：回呼後／最後seal之後換名，或原生失敗，均不作用外來名稱。"""
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    path,fd,parent,external=_fd_fix_operand(tmp_path,kind);external_before=_fd_fix_snapshot(external)
    desired=promotion._rp_metadata(path);desired['mode']=0o644;desired['mtime_ns']=1700000000000000000
    lib=promotion._rp_libc();finder=b'OWND'.ljust(32,b'\0')
    if operation=='remove':
        assert lib.fsetxattr(fd,b'com.apple.FinderInfo',finder,32,0,0)==0
    else:desired['xattrs']['com.apple.FinderInfo']=finder.hex()
    # 已存在provenance只走原保留分支，不把OS標記當可寫測試資料。
    hit=[];checks=[0];calls=[];original_lib=promotion._rp_libc
    names={'remove':'fremovexattr','set':'fsetxattr','owner':'fchown','mode':'fchmod','time':'utime','flags':'fchflags'}
    # setter依序：初始讀取、xattr、owner、mode、time、flags、結尾。
    index={'remove':2,'set':2,'owner':3,'mode':4,'time':5,'flags':6}[operation]
    def swap():
        if not hit:hit.append(_fd_fix_foreign(path,kind,tmp_path))
    def checkpoint():
        checks[0]+=1
        if boundary=='checkpoint' and checks[0]==index:swap()
    def wrap(function):
        def invoke(*a,**kw):
            if a[0]!=fd:return function(*a,**kw)
            calls.append(names[operation])
            if boundary=='syscall':swap()
            if boundary=='failure':raise OSError('synthetic descriptor failure')
            return function(*a,**kw)
        return invoke
    class Lib:
        def __init__(self):
            self.raw=raw=original_lib()
            for name in ('flistxattr','fgetxattr','fsetxattr','fremovexattr','fchflags'):
                value=getattr(raw,name)
                setattr(self,name,wrap(value) if name==names[operation] else value)
        def __getattr__(self,name):return getattr(self.raw,name)
    try:
        with monkeypatch.context() as patch:
            if operation in ('remove','set','flags'):patch.setattr(promotion,'_rp_libc',Lib)
            else:patch.setattr(os,names[operation],wrap(getattr(os,names[operation])))
            with pytest.raises((promotion.PromotionError,FilesystemAuthorityError,OSError)):
                promotion._rp_set_metadata(path,desired,fd=fd,parent_fd=parent,leaf=path.name,
                                           checkpoint=checkpoint,preserve_creation=True)
        if boundary=='failure':assert calls and not hit
        else:assert len(hit)==1 and _fd_fix_snapshot(path)==hit[0]
        assert _fd_fix_snapshot(external)==external_before
    finally:os.close(fd);os.close(parent)


@pytest.mark.parametrize('kind',['file','dir','link'])
def test_fd_fix_final_named_readback_rejects_foreign_without_mutation(tmp_path,monkeypatch,kind):
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    path,fd,parent,external=_fd_fix_operand(tmp_path,kind);before=_fd_fix_snapshot(external)
    expected=promotion._rp_metadata(path);entry=promotion._rp_metadata;swapped=[];hit=[]
    def readback(candidate):
        if Path(candidate)==path and not swapped:
            swapped.append(True);hit.append(_fd_fix_foreign(path,kind,tmp_path))
        return entry(candidate)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_rp_metadata',readback)
            with pytest.raises((promotion.PromotionError,FilesystemAuthorityError)):
                promotion._rp_set_metadata(path,expected,fd=fd,parent_fd=parent,leaf=path.name,preserve_creation=True)
        assert len(hit)==1 and _fd_fix_snapshot(path)==hit[0] and _fd_fix_snapshot(external)==before
    finally:os.close(fd);os.close(parent)


@pytest.mark.parametrize('with_policy',[False,True])
@pytest.mark.parametrize('kind',['file','dir','link'])
def test_fd_fix_full_restore_intent_foreign_retained(case,monkeypatch,kind,with_policy):
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    c=case
    if with_policy:_local_source_case(c,monkeypatch)
    inventory=promotion._rp_inventory(c['root']);policy=_local_policy(c,inventory) if with_policy else None
    archive=c['tx']/'full-fd.tar';promotion._rp_pack(c['root'],archive);digest=promotion.file_sha256(archive)
    target=c['tx']/'full-fd';name='.DS_Store' if kind=='file' else '.venv/bin/python' if kind=='link' else '.venv';hit=[]
    def note(action,relative,**facts):
        if action=='intent' and relative==name and facts.get('operation')=='metadata' and not hit:
            hit.append(_fd_fix_foreign(target/name,kind,c['scratch']))
    with pytest.raises((promotion.PromotionError,FilesystemAuthorityError)):
        promotion._rp_restore_check(archive,inventory,target,full=True,policy=policy,progress=note)
    assert len(hit)==1 and _fd_fix_snapshot(target/name)==hit[0]
    assert promotion._rp_inventory(c['root'])==inventory and promotion.file_sha256(archive)==digest


def test_fd_fix_directory_owned_identity_checked_before_metadata_intent(case,monkeypatch):
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    c=case;plan=_plan(c);graph=promotion._rp_graph;hit=[];intents=[];factory=promotion._rp_restore_progress
    target=c['tx']/'retired-verify/.venv/bin'
    def replaced_before_open(root,inventory):
        result=graph(root,inventory)
        if root==c['tx']/'retired-verify' and not hit:hit.append(_fd_fix_foreign(target,'dir',c['scratch']))
        return result
    def observed(*a,**kw):
        note=factory(*a,**kw)
        def progress(action,name,**facts):
            if action=='intent' and name=='.venv/bin' and facts.get('operation')=='metadata':intents.append(True)
            note(action,name,**facts)
        return progress
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_graph',replaced_before_open);patch.setattr(promotion,'_rp_restore_progress',observed)
        with pytest.raises((promotion.PromotionError,FilesystemAuthorityError)):_run(c,plan)
    assert len(hit)==1 and not intents and _fd_fix_snapshot(target)==hit[0]


# 後審修正2：creation→snapshot→owned及每個parent consumer共用同一能力。
_CREATION_NAMES={'root':'','nested':'.venv','empty':'packages/p0/nested','file':'.DS_Store','link':'.venv/bin/python'}


def _creation_case(c,monkeypatch,policy):
    if policy:
        _local_source_case(c,monkeypatch)
        c['binding']['metadata_policy']=_local_policy(c,promotion._rp_inventory(c['root']));_reseal(c)
    return _plan(c)


def _creation_foreign(path,shape,scratch):
    original=promotion._rp_metadata(path);displaced=scratch/'creation-displaced'
    path.rename(displaced)
    if shape in ('root','nested','empty','parent'):
        path.mkdir(mode=0o700)
        if shape!='empty':
            (path/'foreign-child').write_bytes(b'PRESERVE FOREIGN BODY')
            (path/'foreign-subtree').mkdir();(path/'foreign-subtree/payload').write_bytes(b'PRESERVE SUBTREE')
        common=lambda m:{k:v for k,v in m.items() if k!='mtime_ns'}
        assert common(promotion._rp_metadata(path))==common(original)
    elif shape=='file':path.write_bytes(b'FOREIGN FILE CONTENT')
    else:os.symlink(str(scratch/'external-foreign-target'),path)
    return {'snapshot':_fd_fix_snapshot(path),'displaced':displaced}


def _creation_assert_preserved(c,plan,target,before,*,recover=True):
    assert _fd_fix_snapshot(target)==before
    receipt=json.loads((c['tx']/'publisher-guard-receipt.json').read_bytes())
    assert receipt['status']=='ARCHIVED' and receipt['removed_count']==0
    assert promotion._rp_inventory(c['root'])==plan['inventory']
    assert promotion.file_sha256(Path(receipt['archive']))==receipt['archive_sha256']
    members=promotion._rp_verification_members(receipt,plan['inventory'])
    name=str(target.relative_to(c['tx']/'retired-verify'));name='' if name=='.' else name
    if name in members:assert members[name]['created']['identity']['inode']!=target.lstat().st_ino
    if recover:
        original_receipt=(c['tx']/'publisher-guard-receipt.json').read_bytes()
        # 無durable root pin的未知partial也必須保留，不能以新path快照授權cleanup。
        with pytest.raises(Exception):_run(c,plan,recovering=True)
        assert _fd_fix_snapshot(target)==before
        assert (c['tx']/'publisher-guard-receipt.json').read_bytes()==original_receipt
        assert promotion._rp_inventory(c['root'])==plan['inventory']
    return receipt


@pytest.mark.parametrize('policy',[False,True])
@pytest.mark.parametrize('shape',['root','nested','empty','file','link'])
@pytest.mark.parametrize('boundary',['snapshot-before','snapshot-after','owned-before','owned-after','first-checkpoint'])
def test_creation_capability_foreign_never_owned(case,monkeypatch,policy,shape,boundary):
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    c=case;plan=_creation_case(c,monkeypatch,policy);name=_CREATION_NAMES[shape]
    target=c['tx']/'retired-verify'/name;entry=promotion._rp_entry;factory=promotion._rp_restore_progress
    restore=promotion._rp_restore_check;fired=[];hit=[]
    def swap():
        if not fired:
            fired.append(True);hit.append(_creation_foreign(target,shape,c['scratch']))
    def readback(path):
        if Path(path)==target and not fired and boundary=='snapshot-before':swap()
        observed=entry(path)
        if Path(path)==target and not fired and boundary=='snapshot-after':swap()
        return observed
    def progress(*a,**kw):
        note=factory(*a,**kw)
        def observed(action,relative,**facts):
            if action=='owned' and relative==name and boundary=='owned-before':swap()
            note(action,relative,**facts)
            if action=='owned' and relative==name and boundary=='owned-after':swap()
        return observed
    def guarded_restore(*a,**kw):
        checkpoint=kw.get('checkpoint') or (lambda:None)
        def observed():
            checkpoint()
            if boundary=='first-checkpoint' and not fired and os.path.lexists(target):swap()
        return restore(*a,**{**kw,'checkpoint':observed})
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_entry',readback);patch.setattr(promotion,'_rp_restore_progress',progress)
        patch.setattr(promotion,'_rp_restore_check',guarded_restore)
        with pytest.raises((promotion.PromotionError,FilesystemAuthorityError)):_run(c,plan)
    assert len(fired)==len(hit)==1
    _creation_assert_preserved(c,plan,target,hit[0]['snapshot'])
    print(json.dumps({'case':'creation-foreign','shape':shape,'boundary':boundary,'policy':policy,
                      'fired':1,'before':hit[0]['snapshot'],'after':_fd_fix_snapshot(target)},sort_keys=True),flush=True)


@pytest.mark.parametrize('policy',[False,True])
@pytest.mark.parametrize('deep',[False,True])
@pytest.mark.parametrize('consumer',['mkdir','leaf','reopen','unlink','metadata'])
def test_creation_owned_parent_every_consumer_refuses_before_side_effect(case,monkeypatch,policy,deep,consumer):
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    c=case;plan=_creation_case(c,monkeypatch,policy);factory=promotion._rp_restore_progress;restore=promotion._rp_restore_leaf
    parent_name=('.git' if consumer=='unlink' else '.venv') if deep else ''
    target=c['tx']/'retired-verify'/parent_name;fired=[];hit=[];held=[]
    def swap():
        if not fired:
            fired.append(True);hit.append(_creation_foreign(target,'parent',c['scratch']))
            held.append(_fd_fix_snapshot(hit[0]['displaced']))
    def progress(*a,**kw):
        note=factory(*a,**kw)
        def observed(action,name,**facts):
            note(action,name,**facts)
            if action=='intent' and not fired:
                event=(facts.get('operation'),name)
                wanted={'mkdir':('mkdir','.venv/bin' if deep else '.venv'),
                        'leaf':('create','.venv/bin/python'),
                        'unlink':('unlink','.git/HEAD' if deep else '.DS_Store'),
                        'metadata':('metadata','.venv/bin')}.get(consumer)
                if event==wanted:swap()
        return observed
    def reopened(*a,**kw):
        result=restore(*a,**kw)
        if consumer=='reopen' and a[3]=='.venv/bin/python':swap()
        return result
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_restore_progress',progress);patch.setattr(promotion,'_rp_restore_leaf',reopened)
        with pytest.raises((promotion.PromotionError,FilesystemAuthorityError)):_run(c,plan)
    assert len(fired)==len(hit)==1
    assert _fd_fix_snapshot(hit[0]['displaced'])==held[0], '未知parent出現後仍對原held子樹施副作用'
    _creation_assert_preserved(c,plan,target,hit[0]['snapshot'])
    print(json.dumps({'case':'owned-parent','consumer':consumer,'deep':deep,'policy':policy,'fired':1,
                      'foreign':hit[0]['snapshot'],'held_subtree_unchanged':True},sort_keys=True),flush=True)


@pytest.mark.parametrize('policy',[False,True])
@pytest.mark.parametrize('shape',['root','file','link'])
def test_creation_full_restorer_snapshot_foreign_retained(case,monkeypatch,policy,shape):
    from scripts.pantheon_runtime_fs_authority import FilesystemAuthorityError
    c=case
    if policy:_local_source_case(c,monkeypatch)
    inventory=promotion._rp_inventory(c['root']);expected=_local_policy(c,inventory) if policy else None
    archive=c['tx']/'creation-full.tar';promotion._rp_pack(c['root'],archive);digest=promotion.file_sha256(archive)
    target=c['tx']/'creation-full'/_CREATION_NAMES[shape];entry=promotion._rp_entry;fired=[];hit=[]
    def readback(path):
        observed=entry(path)
        if Path(path)==target and not fired:
            fired.append(True);hit.append(_creation_foreign(target,shape,c['scratch']))
        return observed
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_entry',readback)
        with pytest.raises((promotion.PromotionError,FilesystemAuthorityError)):
            promotion._rp_restore_check(archive,inventory,c['tx']/'creation-full',full=True,policy=expected)
    assert len(fired)==1 and _fd_fix_snapshot(target)==hit[0]['snapshot']
    assert promotion.file_sha256(archive)==digest and promotion._rp_inventory(c['root'])==inventory


@pytest.mark.parametrize('policy',[False,True])
def test_creation_transaction_parent_fixed_before_first_callback(case,monkeypatch,policy):
    c=case
    if policy:_local_source_case(c,monkeypatch)
    inventory=promotion._rp_inventory(c['root']);expected=_local_policy(c,inventory) if policy else None
    archive=c['scratch']/'outside-parent.tar';promotion._rp_pack(c['root'],archive);digest=promotion.file_sha256(archive)
    parent=c['tx'];fired=[];hit=[]
    def note(action,name,**facts):
        if action=='intent' and name=='' and facts.get('operation')=='mkdir' and not fired:
            fired.append(True);hit.append(_creation_foreign(parent,'parent',c['scratch']))
    with pytest.raises(promotion.PromotionError,match='transaction parent drift'):
        promotion._rp_restore_check(archive,inventory,parent/'creation-full',full=True,policy=expected,progress=note)
    assert len(fired)==1 and _fd_fix_snapshot(parent)==hit[0]['snapshot']
    assert promotion.file_sha256(archive)==digest and promotion._rp_inventory(c['root'])==inventory


def test_creation_observer_snapshot_retains_atime_after_children(tmp_path):
    path=tmp_path/'observer';path.mkdir();(path/'child').write_bytes(b'NO PRODUCT RESTORE')
    first=_fd_fix_snapshot(path);second=_fd_fix_snapshot(path)
    assert 'st_atime_ns' in first['stat'] and first==second


# 原生初始化的受控見證與拒絕矩陣。
from copy import deepcopy

def _native_initialization_birth(context):
    return deepcopy(context['birth'])


def _native_initialization_policy(context):
    return {**context['policy'], 'kind': 'restore-root-macl-initialization-v1'}


def _native_initialization_progress(tmp_path, mutate=None):
    events=[]
    def progress(action, record):
        p=tmp_path/f'{len(events)}.json'
        with p.open('x') as stream:
            json.dump({'action':action,'record':record},stream)
            stream.flush();os.fsync(stream.fileno())
        events.append((action,deepcopy(record)))
        if mutate:mutate(action)
    return events,progress


def _native_initialization_change_ctime(fd):
    mode=stat.S_IMODE(os.fstat(fd).st_mode)
    os.fchmod(fd,mode ^ stat.S_IXGRP);os.fchmod(fd,mode)


@pytest.mark.parametrize('change', [False,True])
def test_initialize_and_read_completed_witness(tmp_path,monkeypatch,change):
    with _creation_root_sample(tmp_path,monkeypatch) as (root,fd,parent,context,attrs,writes,native,patch):
        raw=promotion._rp_raw_directory_attrs; calls=[]
        def native_initial_call(operand):
            calls.append(operand)
            if len(calls)==1 and change:_native_initialization_change_ctime(fd)
            return raw(operand)
        patch.setattr(promotion,'_rp_raw_directory_attrs',native_initial_call)
        events,note=_native_initialization_progress(tmp_path)
        record=promotion._rp_initialize_root(root,fd,parent,root.name,_native_initialization_birth(context),_native_initialization_policy(context),note)
        assert [name for name,_ in events]==['native-init-intent','native-init-complete']
        assert record['before']==context['birth']['identity']
        assert record['entry']==promotion._rp_recover_initialized_root(root,fd,parent,root.name,_native_initialization_birth(context),_native_initialization_policy(context),record)
        assert (record['before']['ctime_ns']!=record['after']['ctime_ns'])==change
        _native_initialization_change_ctime(fd)
        with pytest.raises(promotion.PromotionError,match='recovered identity drift'):
            promotion._rp_recover_initialized_root(root,fd,parent,root.name,_native_initialization_birth(context),_native_initialization_policy(context),record)
        assert 'com.apple.macl' not in writes


def test_original_guard_still_rejects_same_observed_transition(tmp_path,monkeypatch):
    with _creation_root_sample(tmp_path,monkeypatch) as (root,fd,parent,context,attrs,writes,native,patch):
        raw=promotion._rp_raw_directory_attrs
        def changed(operand):_native_initialization_change_ctime(fd);return raw(operand)
        patch.setattr(promotion,'_rp_raw_directory_attrs',changed)
        with pytest.raises(promotion.PromotionError,match='not held fd'):
            promotion._rp_restored_entry(root,fd,parent,root.name,root_context=context)


@pytest.mark.parametrize('stage',['native-init-intent','native-init-complete'])
def test_callback_cannot_change_held_identity(tmp_path,monkeypatch,stage):
    with _creation_root_sample(tmp_path,monkeypatch) as (root,fd,parent,context,attrs,writes,native,patch):
        events,note=_native_initialization_progress(tmp_path,lambda action:_native_initialization_change_ctime(fd) if action==stage else None)
        with pytest.raises(promotion.PromotionError,match='callback changed fd'):
            promotion._rp_initialize_root(root,fd,parent,root.name,_native_initialization_birth(context),_native_initialization_policy(context),note)


@pytest.mark.parametrize('fault',['attrs','namespace','mode'])
def test_native_initialization_refuses_non_ctime_change(tmp_path,monkeypatch,fault):
    with _creation_root_sample(tmp_path,monkeypatch) as (root,fd,parent,context,attrs,writes,native,patch):
        raw=promotion._rp_raw_directory_attrs;first=True
        def changed(operand):
            nonlocal first
            value=raw(operand)
            if first:
                first=False
                if fault=='attrs':return {**value,'unknown':'aa'}
                if fault=='namespace':(root/'foreign').write_text('保留')
                if fault=='mode':os.fchmod(fd,0o750)
            return value
        patch.setattr(promotion,'_rp_raw_directory_attrs',changed)
        events,note=_native_initialization_progress(tmp_path)
        with pytest.raises(promotion.PromotionError,match='drift'):
            promotion._rp_initialize_root(root,fd,parent,root.name,_native_initialization_birth(context),_native_initialization_policy(context),note)
        assert len(events)==1
        if fault=='namespace':assert (root/'foreign').read_text()=='保留'


@pytest.mark.parametrize('fault',['INTENT','birth','policy','after','attrs'])
def test_recovery_requires_exact_durable_record(tmp_path,monkeypatch,fault):
    with _creation_root_sample(tmp_path,monkeypatch) as (root,fd,parent,context,attrs,writes,native,patch):
        events,note=_native_initialization_progress(tmp_path)
        record=promotion._rp_initialize_root(root,fd,parent,root.name,_native_initialization_birth(context),_native_initialization_policy(context),note)
        broken=deepcopy(record)
        if fault=='INTENT':broken['state']='INTENT'
        elif fault=='birth':broken['birth']['identity']['ctime_ns']+=1
        elif fault=='policy':broken['profile']['root']+='/wrong'
        elif fault=='after':broken['after']['inode']+=1
        else:broken['attrs']['unknown']='bb'
        with pytest.raises(promotion.PromotionError):
            promotion._rp_recover_initialized_root(root,fd,parent,root.name,_native_initialization_birth(context),_native_initialization_policy(context),broken)


def test_disk_failure_does_not_complete_initialization(tmp_path,monkeypatch):
    with _creation_root_sample(tmp_path,monkeypatch) as (root,fd,parent,context,attrs,writes,native,patch):
        events=[]
        def failed(action,record):
            events.append(action)
            if action=='native-init-intent':raise OSError(28,'no space')
        with pytest.raises(OSError):
            promotion._rp_initialize_root(root,fd,parent,root.name,_native_initialization_birth(context),_native_initialization_policy(context),failed)
        assert events==['native-init-intent'] and root.exists()


def _prepare_native_initialization_case(c,monkeypatch):
    c['_creation_grant_enabled']=True
    profile=_creation_probe_profile(c);profile['kind']='restore-root-macl-initialization-v1'
    c['binding']['restore_root_creation']=profile;_reseal(c)
    root=c['tx']/'retired-verify';raw=promotion._rp_raw_directory_attrs;seen=set()
    def initial_read(fd):
        value=os.fstat(fd)
        if root.exists() and root.stat().st_ino==value.st_ino and value.st_ino not in seen:
            seen.add(value.st_ino);mode=stat.S_IMODE(value.st_mode)
            os.fchmod(fd,mode ^ stat.S_IXGRP);os.fchmod(fd,mode)
        return raw(fd)
    monkeypatch.setattr(promotion,'_rp_raw_directory_attrs',initial_read)


def test_full_controller_native_init_cycle(case,monkeypatch):
    c=case;_prepare_native_initialization_case(c,monkeypatch)
    with _creation_grant_reads(c,monkeypatch):
        plan=_plan(c);result=_run(c,plan)
    assert result['status']=='COMPLETE' and result['ex_release_reacquired']
    witnesses=[v['root_creation_witness'] for v in result['verification_history'] if 'root_creation_witness' in v]
    assert witnesses and all(v['native_initialization']['state']=='COMPLETE' for v in witnesses)
    assert all(v['birth']['identity']==v['native_initialization']['before'] for v in witnesses)


def test_completed_initialization_interruption_can_recover(case,monkeypatch):
    c=case;_prepare_native_initialization_case(c,monkeypatch)
    with _creation_grant_reads(c,monkeypatch):
        plan=_plan(c);original=promotion._rp_initialize_root;trigger=[False]
        def interrupted(*args,**kwargs):
            record=original(*args,**kwargs)
            if not trigger[0]:trigger[0]=True;raise promotion.PromotionCrashStop('after initialization complete')
            return record
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_rp_initialize_root',interrupted)
            with pytest.raises(promotion.PromotionCrashStop):_run(c,plan)
        failed=json.loads((c['tx']/'publisher-guard-receipt.json').read_text())
        assert failed['verification']['pending_directory']['native_initialization']['state']=='COMPLETE'
        result=_run(c,plan,recovering=True)
        assert result['status']=='COMPLETE'


def test_incomplete_native_transition_is_preserved_not_reborn(case,monkeypatch):
    c=case;_prepare_native_initialization_case(c,monkeypatch)
    with _creation_grant_reads(c,monkeypatch):
        plan=_plan(c);raw=promotion._rp_raw_directory_attrs
        def crash_after_initial_read(fd):
            value=raw(fd)
            root=c['tx']/'retired-verify'
            if root.exists() and os.fstat(fd).st_ino==root.stat().st_ino:
                raise promotion.PromotionCrashStop('after attributes, before completion')
            return value
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_rp_raw_directory_attrs',crash_after_initial_read)
            with pytest.raises(promotion.PromotionCrashStop):_run(c,plan)
        root=c['tx']/'retired-verify';inode=root.stat().st_ino
        receipt_path=c['tx']/'publisher-guard-receipt.json';before=receipt_path.read_bytes()
        receipt=json.loads(before)
        assert receipt['verification']['pending_directory']['native_initialization']['state']=='INTENT'
        with pytest.raises(promotion.PromotionError,match='pending birth identity/namespace drift'):
            _run(c,plan,recovering=True)
        assert root.stat().st_ino==inode and receipt_path.read_bytes()==before
        assert receipt['removed_count']==0


@pytest.mark.parametrize('boundary',['before-init','intent-before-read'])
@pytest.mark.parametrize('admission',['allow','capacity-reject'])
def test_stable_pending_initialization_waits_for_full_reserve(case,monkeypatch,boundary,admission):
    """原 B 的兩個中斷：唯讀不授 scratch credit，容量通過才可初始化。"""
    c=case;_prepare_native_initialization_case(c,monkeypatch)
    with _creation_grant_reads(c,monkeypatch):
        plan=_plan(c)
        with monkeypatch.context() as patch:
            if boundary=='before-init':
                def interrupted(*args,**kwargs):
                    raise promotion.PromotionCrashStop('before first initialization IO')
                patch.setattr(promotion,'_rp_initialize_root',interrupted)
            else:
                factory=promotion._rp_restore_progress
                def observed(*args,**kwargs):
                    note=factory(*args,**kwargs)
                    def interrupted(action,name,**facts):
                        result=note(action,name,**facts)
                        if action=='native-init-intent':
                            raise promotion.PromotionCrashStop('durable INTENT before attrs read')
                        return result
                    return interrupted
                patch.setattr(promotion,'_rp_restore_progress',observed)
            with pytest.raises(promotion.PromotionCrashStop):_run(c,plan)
        path=c['tx']/'publisher-guard-receipt.json';before=path.read_bytes()
        receipt=json.loads(before);birth=receipt['verification']['pending_directory']
        root=c['tx']/'retired-verify'
        assert promotion._rp_identity(root.lstat())==birth['identity'] and not os.listdir(root)
        assert (birth.get('native_initialization') is None)==(boundary=='before-init')
        peak=promotion._rp_peak;initialize=promotion._rp_initialize_root;admitted=[];started=[]
        def checked_peak(*args,**kwargs):
            spent=kwargs.get('owned_spent')
            if spent is not None:
                assert not started and path.read_bytes()==before
                assert promotion._rp_identity(root.lstat())==birth['identity']
                assert spent['files']==2
                assert spent['logical_bytes']==spent['archive_bytes']+spent['receipt_bytes']
                if admission=='capacity-reject':
                    raise promotion.PromotionError('test full reserve rejected')
                admitted.append(True)
            return peak(*args,**kwargs)
        def checked_initialization(*args,**kwargs):
            assert admitted
            started.append(True)
            return initialize(*args,**kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_rp_peak',checked_peak)
            patch.setattr(promotion,'_rp_initialize_root',checked_initialization)
            if admission=='capacity-reject':
                with pytest.raises(promotion.PromotionError,match='test full reserve rejected'):
                    _run(c,plan,recovering=True)
                assert not admitted and not started and path.read_bytes()==before
                assert promotion._rp_identity(root.lstat())==birth['identity'] and not os.listdir(root)
            else:
                result=_run(c,plan,recovering=True)
                assert result['status']=='COMPLETE' and admitted and started


def _native_initialization_failed_seed(c,monkeypatch):
    """同一唯讀 Source 的三層契約 fixture；ctime 轉換為明示故障替身。"""
    c,plan,_,_=_creation_failed_seed(c,monkeypatch)
    root=c['tx']/'retired-verify';reader=promotion._rp_restored_entry
    def failed_read(path,fd,*args,**kwargs):
        if Path(path)==root:
            mode=stat.S_IMODE(os.fstat(fd).st_mode)
            os.fchmod(fd,mode ^ stat.S_IXGRP);os.fchmod(fd,mode)
            raise promotion.PromotionError('retired restore readback not held fd')
        return reader(path,fd,*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_restored_entry',failed_read)
        with pytest.raises(promotion.PromotionError,match='readback not held fd'):_run(c,plan,recovering=True)
    failed=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
    assert failed['executor_creation_recovery']['to']['source_head']==c['binding']['source_head']
    assert promotion._rp_identity(root.lstat())!=failed['verification']['pending_directory']['identity']
    old=c['scratch']/'executed-creation-binding.json';_write(old,c['binding'])
    predecessor_go=dict(c['binding']['approval'])
    receipt_path=c['scratch']/'failed-initialization-receipt.json';_write(receipt_path,failed)
    s=root.lstat();snapshot={'path':str(root),'device':s.st_dev,'inode':s.st_ino,'mode':s.st_mode,
        'uid':s.st_uid,'gid':s.st_gid,'mtime_ns':s.st_mtime_ns,'ctime_ns':s.st_ctime_ns,'flags':s.st_flags,
        'names':[],'xattrs_hex':c['binding']['restore_root_creation']['xattrs_hex']}
    snap=c['scratch']/'failed-initialization-root.json';_write(snap,snapshot)
    stack=c['scratch']/'initialization-stack.txt';stack.write_bytes(b'synthetic retired restore readback not held fd\n');stack.chmod(0o600)
    def descriptor(path):return {'path':str(path),'sha256':promotion.file_sha256(path)}
    c['binding']['restore_root_creation']={**c['binding']['restore_root_creation'],
        'kind':'restore-root-macl-initialization-v1'}
    target={k:c['binding'].get(k) for k in ('source_head','source_files','metadata_policy','restore_root_creation')}
    c['binding']['creation_recovery']={'kind':'edc-native-initialization-recovery-v1',
        'predecessor_binding':descriptor(old),'predecessor_go':predecessor_go,
        'failed_receipt':descriptor(receipt_path),'failed_directory':descriptor(snap),'failure_stack':descriptor(stack),
        'retained_leaf':'retired-verify.unowned-'+descriptor(receipt_path)['sha256'][:20],'target':target}
    c['go_path']=c['scratch']/'native-initialization-go.json'
    c['binding']['approval']={'path':str(c['go_path']),'sha256':''}
    c['go']['creation_recovery_operations']=['retain-failed-pending-root','one-f964-initialization-successor'];_reseal(c)
    return c,plan,failed,snapshot


@pytest.fixture
def readonly_source(monkeypatch):
    """原 fixture 的 source_root 是真 Source；測試不得向它寫 Git 或標記。"""
    source=Path(promotion.__file__).resolve().parents[1];original=_git
    before=(_git(source,'rev-parse','HEAD'),_git(source,'status','--porcelain'),_git(source,'diff','--binary','HEAD'))
    def checked(root,*args):
        if Path(root).resolve()==source:
            assert args[0] in ('rev-parse','status','diff'),'禁止測試修改真 Source Git'
        return original(root,*args)
    monkeypatch.setitem(globals(),'_git',checked)
    yield
    assert (_git(source,'rev-parse','HEAD'),_git(source,'status','--porcelain'),_git(source,'diff','--binary','HEAD'))==before


def test_native_initialization_successor_preserves_original_chain(case,monkeypatch,readonly_source):
    c=case
    with _creation_grant_reads(c,monkeypatch) as writes:
        c,plan,failed,snapshot=_native_initialization_failed_seed(c,monkeypatch)
        result=_run(c,plan,recovering=True)
        assert result['status']=='COMPLETE' and result['plan']==failed['plan']
        for key in ('executor_adoption','executor_creation_recovery'):
            assert result[key]==failed[key]
        assert result['executor_native_initialization']['previous_to']==failed['executor_creation_recovery']['to']
        assert result['executor_native_initialization']['to']==c['binding']['creation_recovery']['target']
        assert result['events'][:len(failed['events'])]==failed['events']
        event=promotion._rp_creation_event(result,c['binding']['creation_recovery'])
        assert event['verification_before']==failed['verification'] and event['verification_retained'] is True
        retained=c['tx']/c['binding']['creation_recovery']['retained_leaf']
        assert retained.stat().st_ino==snapshot['inode'] and not list(retained.iterdir())
        assert 'com.apple.macl' not in writes
        assert _run(c,plan,recovering=True)['status']=='COMPLETE'
        predecessor=json.loads(Path(c['binding']['creation_recovery']['predecessor_binding']['path']).read_bytes())
        with pytest.raises(promotion.PromotionError,match='initialization successor downgrade'):
            promotion._rp_recover_executor(predecessor,result,plan,Path(result['claim']))


def test_native_initialization_custody_reuses_validated_predecessor(case,monkeypatch,readonly_source):
    """重複 custody 不重讀歷史 JSON；保全根仍逐次做完整原生快照。"""
    c=case
    with _creation_grant_reads(c,monkeypatch):
        c,plan,_,_=_native_initialization_failed_seed(c,monkeypatch)
        result=_run(c,plan,recovering=True)
        binding=json.loads(c['bp'].read_bytes())
        info,stamps=activation.retired_creation_recovery_authority(binding)
        checked={**binding,'_checked_creation_info':info}
        request=promotion._RetiredControllerRequest(c['tx'],Path(c['binding']['manifest_path']))
        snapshots=[];reader=promotion._rp_creation_snapshot
        def observed(*args,**kwargs):
            snapshots.append(args[0]);return reader(*args,**kwargs)
        def no_reparse(*args,**kwargs):
            raise AssertionError('已驗歷史權限不得在 custody 重新解析')
        monkeypatch.setattr(promotion,'_rp_creation_snapshot',observed)
        monkeypatch.setattr(activation,'retired_creation_recovery_authority',no_reparse)
        for _ in range(3):
            assert all(activation._retired_file_stamp(Path(path))==stamp for path,stamp in stamps.items())
            promotion._rp_creation_custody(checked,result,request,lambda:None)
        assert len(snapshots)==6 and len(set(snapshots))==2
        retained=c['tx']/c['binding']['creation_recovery']['retained_leaf']
        foreign='保留外來資料'.encode()
        (retained/'foreign').write_bytes(foreign)
        with pytest.raises(promotion.PromotionError,match='snapshot/namespace drift'):
            promotion._rp_creation_custody(checked,result,request,lambda:None)
        assert (retained/'foreign').read_bytes()==foreign


@pytest.mark.parametrize('point',['intent','renamed','readback'])
def test_native_initialization_custody_interruption_keeps_both_histories(case,monkeypatch,readonly_source,point):
    c=case
    with _creation_grant_reads(c,monkeypatch):
        c,plan,failed,snapshot=_native_initialization_failed_seed(c,monkeypatch)
        event=promotion._pg_event;finish=promotion._pg_finish;hit=[]
        def interrupted_event(request,receipt,action,**facts):
            result=event(request,receipt,action,**facts)
            if action=='retired-retain-failed-initialization':
                hit.append(point);raise promotion.PromotionCrashStop('initialization custody INTENT')
            return result
        def interrupted_finish(request,receipt,item,**facts):
            if item['action']=='retired-retain-failed-initialization':
                hit.append(point)
                if point=='readback':finish(request,receipt,item,**facts)
                raise promotion.PromotionCrashStop('initialization custody rename/readback')
            return finish(request,receipt,item,**facts)
        with monkeypatch.context() as patch:
            patch.setattr(promotion,'_pg_event' if point=='intent' else '_pg_finish',
                          interrupted_event if point=='intent' else interrupted_finish)
            with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,recovering=True)
        assert hit
        result=_run(c,plan,recovering=True)
        assert result['status']=='COMPLETE' and result['executor_creation_recovery']==failed['executor_creation_recovery']
        assert result['events'][:len(failed['events'])]==failed['events']
        assert len([e for e in result['events'] if e['action']=='retired-retain-failed-initialization'])==1
        retained=c['tx']/c['binding']['creation_recovery']['retained_leaf']
        assert retained.stat().st_ino==snapshot['inode'] and not list(retained.iterdir())


@pytest.mark.parametrize('bad',['no-scope','target','snapshot','prior-retained','predecessor-chain'])
def test_native_initialization_successor_refuses_drift_before_write(case,monkeypatch,readonly_source,bad):
    c=case
    with _creation_grant_reads(c,monkeypatch):
        c,plan,failed,snapshot=_native_initialization_failed_seed(c,monkeypatch)
        if bad=='no-scope':c['go'].pop('creation_recovery_operations');_reseal(c)
        elif bad=='target':
            c['binding']['creation_recovery']['target']['source_head']='f'*40;_reseal(c)
        elif bad=='snapshot':
            root=c['tx']/'retired-verify';s=root.stat();os.utime(root,ns=(s.st_atime_ns,s.st_mtime_ns+1))
        elif bad=='prior-retained':
            old=next(e for e in failed['events'] if e['action']=='retired-retain-unknown-creation')
            (c['tx']/old['retained_leaf']/'foreign').write_bytes(b'keep foreign bytes')
        else:
            d=c['binding']['creation_recovery']['failed_receipt'];path=Path(d['path'])
            changed=json.loads(path.read_bytes());changed['executor_creation_recovery']['to']['source_head']='f'*40
            d['sha256']=_write(path,changed);_reseal(c)
        path=c['tx']/'publisher-guard-receipt.json';before=path.read_bytes()
        root=c['tx']/'retired-verify';identity=promotion._rp_identity(root.lstat())
        inventory=promotion._rp_inventory(c['root']);archive=promotion.file_sha256(c['tx']/'retired-complete.tar')
        with pytest.raises((promotion.PromotionError,activation.RuntimeActivationError)):_run(c,plan,recovering=True)
        assert path.read_bytes()==before and promotion._rp_identity(root.lstat())==identity
        assert promotion._rp_inventory(c['root'])==inventory and promotion.file_sha256(c['tx']/'retired-complete.tar')==archive
        if bad=='prior-retained':assert (c['tx']/old['retained_leaf']/'foreign').read_bytes()==b'keep foreign bytes'


def _postboot_identity_component(tmp_path):
    root = tmp_path / 'state/actors/named-retired'
    transaction = tmp_path / 'state/named-transaction'
    binding = {'root': str(root), 'transaction_root': str(transaction),
               'manifest_path': str(tmp_path / 'manifest.json'),
               'controller_locks': {str(transaction / '.publisher-guard-controller.lock'): {}},
               'barrier_identity': {'path': str(tmp_path / 'barrier')},
               '_checked_postboot': {'kind': 'edc-postboot-recovery-v1',
                                    'from_device': 31, 'device': 34}}
    return binding, root, transaction


def test_postboot_expected_identity_keeps_raw_records_and_live_epoch(tmp_path):
    binding, root, transaction = _postboot_identity_component(tmp_path)
    original = {'device': 31, 'inode': 42, 'ctime_ns': 123, 'mode': 0o40700}
    before = dict(original)
    actual = activation.retired_postboot_expected_identity(binding, original, root / 'article.json')
    assert actual == {**before, 'device': 34} and original == before
    current = {**original, 'device': 34}
    assert activation.retired_postboot_expected_identity(binding, current, root) is current
    plain = {k: v for k, v in binding.items() if not k.startswith('_')}
    assert activation.retired_postboot_expected_identity(plain, original, root) is original


@pytest.mark.parametrize('location', ['retained', 'claim', 'control', 'barrier', 'manifest', 'lease'])
def test_postboot_expected_identity_only_resolves_named_operands(tmp_path, location):
    binding, root, transaction = _postboot_identity_component(tmp_path)
    claim = root.with_name(root.name + '.retired-' + hashlib.sha256(str(transaction).encode()).hexdigest()[:20])
    operand = {'retained': transaction / 'retired-verify.unowned-original/child',
               'claim': claim / 'child', 'control': Path(next(iter(binding['controller_locks']))),
               'barrier': Path(binding['barrier_identity']['path']),
               'manifest': Path(binding['manifest_path']),
               'lease': transaction.parent / 'runtime-work.lock'}[location]
    assert activation.retired_postboot_expected_identity(binding, {'device': 31, 'inode': 7}, operand) == {'device': 34, 'inode': 7}


@pytest.mark.parametrize('location', ['active', 'foreign', 'parent_escape', 'relative'])
def test_postboot_expected_identity_refuses_outside_scope(tmp_path, location):
    binding, root, transaction = _postboot_identity_component(tmp_path)
    operand = {'active': root.parent / 'active-a7/child', 'foreign': tmp_path / 'foreign',
               'parent_escape': root / '../active-a7', 'relative': Path('relative')}[location]
    with pytest.raises(activation.RuntimeActivationError, match='outside named scope'):
        activation.retired_postboot_expected_identity(binding, {'device': 31, 'inode': 7}, operand)


@pytest.mark.parametrize('fault', [None, 'snapshot', 'readonly', 'volume_unknown', 'boot_unknown', 'mount_drift'])
def test_postboot_native_volume_probe_fails_closed(tmp_path, monkeypatch, fault):
    path = tmp_path.resolve(); mount = Path('/System/Volumes/Data')
    uuid = '0B3936E4-2F4C-4B9C-9F0D-650BE127C1E1'
    boot_uuid = 'DC547884-9950-46BE-844D-DE3E1BAA5B38'
    volume = {'MountPoint': str(mount), 'FilesystemType': 'apfs', 'APFSSnapshot': False,
              'WritableVolume': True, 'VolumeUUID': uuid}
    if fault == 'snapshot': volume['APFSSnapshot'] = True
    if fault == 'readonly': volume['WritableVolume'] = False
    if fault == 'volume_unknown': volume.pop('VolumeUUID')
    if fault == 'boot_unknown': boot_uuid = ''
    calls = []
    native_run = subprocess.run
    def run(argv, **kwargs):
        if argv not in (['/usr/sbin/diskutil', 'info', '-plist', str(mount)],
                        ['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid']):
            return native_run(argv, **kwargs)
        calls.append(argv)
        if argv[0] == '/usr/sbin/diskutil':
            return subprocess.CompletedProcess(argv, 0, plistlib.dumps(volume), b'')
        assert argv == ['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid']
        return subprocess.CompletedProcess(argv, 0, boot_uuid, '')
    def identity(operand):
        return {'device': 99 if fault == 'mount_drift' and operand == mount else 34,
                'inode': 42, 'uid': os.getuid(), 'mode': 0o700, 'nlink': 2}
    monkeypatch.setattr(activation.sys, 'platform', 'darwin')
    monkeypatch.setattr(activation, '_file_identity', identity)
    monkeypatch.setattr(activation.subprocess, 'run', run)
    if fault:
        with pytest.raises(activation.RuntimeActivationError):
            activation.retired_postboot_volume_identity(path)
    else:
        assert activation.retired_postboot_volume_identity(path) == {
            'device': 34, 'volume_uuid': uuid, 'boot_uuid': boot_uuid, 'mount_point': str(mount)}
    assert calls[0] == ['/usr/sbin/diskutil', 'info', '-plist', str(mount)]


def _postboot_authority_component(tmp_path):
    root = tmp_path / 'state/actors/retired'; root.mkdir(parents=True)
    transaction = tmp_path / 'state/transaction'; transaction.mkdir()
    files = {'scripts/pantheon_runtime_fs_authority.py': 'a' * 64}
    previous = {'kind': activation.RETIRED_MAINTENANCE_KIND, 'purpose': 'fixture',
                'schema_version': 1, 'fixture_root': str(tmp_path), 'root': str(root),
                'root_identity': {'device': 31, 'inode': root.stat().st_ino},
                'source_head': 'a' * 40, 'source_files': files, 'transaction_root': str(transaction),
                'creation_recovery': {'kind': 'edc-native-initialization-recovery-v1'},
                'operator': {}, 'window': {}}
    def descriptor(name, value):
        path = tmp_path / name
        return {'path': str(path), 'sha256': _write(path, value)}
    go = {**previous, 'authorization_status': 'AUTHORIZED', 'revoked': False,
          'operations': ['preserve-retired-actor', 'recover-retired-actor']}
    previous['approval'] = descriptor('old-go.json', go)
    original = descriptor('old-binding.json', previous)
    target = {k: previous.get(k) for k in
              ('source_head', 'source_files', 'metadata_policy', 'restore_root_creation')}
    failed = {'kind': activation.RETIRED_MAINTENANCE_KIND, 'status': 'ARCHIVED',
              'removed_count': 0, 'remove_intent': None, 'plan_digest': 'c' * 64,
              'plan': {'plan_digest': 'c' * 64, 'inventory_digest': 'd' * 64, 'inventory_count': 2},
              'executor_native_initialization': {'to': target},
              'archive': str(transaction / 'retired-complete.tar'), 'archive_sha256': 'e' * 64,
              'transaction_identity': {'path': str(transaction)}}
    failed_descriptor = descriptor('failed.json', failed)
    observation = {'kind': 'edc-postboot-observation-v1', 'root': str(root),
                   'transaction_root': str(transaction), 'from_device': 31, 'device': 34,
                   'volume_uuid_before': 'UNKNOWN',
                   'volume_uuid': '0B3936E4-2F4C-4B9C-9F0D-650BE127C1E1',
                   'boot_uuid': 'DC547884-9950-46BE-844D-DE3E1BAA5B38',
                   'mount_point': '/System/Volumes/Data', 'original_inventory_digest': 'd' * 64,
                   'current_inventory_digest': 'f' * 64, 'archive_sha256': 'e' * 64,
                   'failed_receipt_sha256': failed_descriptor['sha256'], 'member_count': 2,
                   'entry_device_changes': 2, 'child_device_changes': 1, 'other_changes': []}
    current = {**previous, 'source_head': 'b' * 40,
               'postboot_recovery': {'kind': 'edc-postboot-recovery-v1', 'nonce': '1' * 32,
                                    'predecessor_binding': original, 'failed_receipt': failed_descriptor,
                                    'observation': descriptor('observation.json', observation),
                                    'target': {'source_head': 'b' * 40, 'source_files': files}}}
    return current, previous, failed, observation, descriptor


@pytest.mark.parametrize('fault', [None, 'old_uuid', 'non_device', 'member_count', 'target',
                                   'helper', 'outside_field', 'volume', 'boot', 'raw_descriptor'])
def test_postboot_authority_component_preserves_originals(tmp_path, monkeypatch, fault):
    current, previous, failed, observation, descriptor = _postboot_authority_component(tmp_path)
    original_bytes = {p: p.read_bytes() for p in tmp_path.glob('*.json')}
    native = {k: observation[k] for k in ('device', 'volume_uuid', 'boot_uuid', 'mount_point')}
    if fault == 'old_uuid': observation['volume_uuid_before'] = native['volume_uuid']
    elif fault == 'non_device': observation['other_changes'] = ['metadata']
    elif fault == 'member_count': observation['entry_device_changes'] = 1
    elif fault == 'target': current['postboot_recovery']['target']['source_head'] = '9' * 40
    elif fault == 'helper': current['source_files'] = {'scripts/pantheon_runtime_fs_authority.py': '9' * 64}
    elif fault == 'outside_field': current['root_identity'] = {**current['root_identity'], 'inode': 9}
    elif fault == 'volume': native['volume_uuid'] = '11111111-1111-4111-8111-111111111111'
    elif fault == 'boot': native['boot_uuid'] = '22222222-2222-4222-8222-222222222222'
    elif fault == 'raw_descriptor':
        Path(current['postboot_recovery']['predecessor_binding']['path']).write_bytes(b'changed')
    if fault in ('old_uuid', 'non_device', 'member_count'):
        current['postboot_recovery']['observation'] = descriptor('observation.json', observation)
    monkeypatch.setattr(activation, 'retired_postboot_volume_identity', lambda path: dict(native))
    if fault:
        with pytest.raises(activation.RuntimeActivationError):
            activation.retired_postboot_recovery_authority(current)
    else:
        info, stamps = activation.retired_postboot_recovery_authority(current)
        assert info['origin'] == previous and info['failed'] == failed
        assert info['target']['source_head'] == 'b' * 40 and len(stamps) == 4
    for path, raw in original_bytes.items():
        if fault in ('old_uuid', 'non_device', 'member_count') and path.name == 'observation.json': continue
        if fault == 'raw_descriptor' and path.name == 'old-binding.json': continue
        assert path.read_bytes() == raw


@pytest.mark.parametrize('fault', [None, 'content', 'inode', 'metadata', 'namespace', 'device',
                                   'observation', 'recorded_epoch'])
def test_postboot_inventory_comparison_preserves_raw_sides(tmp_path, fault):
    from copy import deepcopy
    binding, root, _ = _postboot_identity_component(tmp_path)
    old = {'': {'identity': {'device': 31, 'inode': 7}, 'metadata': {'mode': 0o700},
                'children': [['61', 31, 8]]},
           'a': {'identity': {'device': 31, 'inode': 8}, 'metadata': {'mode': 0o600}, 'sha256': 'a' * 64}}
    live = deepcopy(old)
    for entry in live.values(): entry['identity']['device'] = 34
    live['']['children'][0][1] = 34
    binding['_checked_postboot']['observation']={'current_inventory_digest':promotion._json_digest(live)}
    if fault == 'content': live['a']['sha256'] = 'b' * 64
    elif fault == 'inode': live['a']['identity']['inode'] = 9
    elif fault == 'metadata': live['a']['metadata']['mode'] = 0o644
    elif fault == 'namespace': live['']['children'][0][0] = '62'
    elif fault == 'device': live['a']['identity']['device'] = 99
    elif fault == 'observation':binding['_checked_postboot']['observation']['current_inventory_digest']='0'*64
    elif fault == 'recorded_epoch':old['a']['identity']['device']=34
    before_old, before_live = deepcopy(old), deepcopy(live)
    assert activation.retired_postboot_inventory_equal(binding, live, old) is (fault is None)
    assert old == before_old and live == before_live


def test_postboot_native_snapshot_resolves_only_explicit_expected_epoch(tmp_path):
    binding, root, _ = _postboot_identity_component(tmp_path)
    root.mkdir(parents=True)
    parent = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fd = os.open(root.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        attrs = promotion._rp_raw_directory_attrs(fd)
        s = os.fstat(fd)
        expected = {'path': str(root), 'device': s.st_dev - 1, 'inode': s.st_ino,
                    'mode': s.st_mode, 'uid': s.st_uid, 'gid': s.st_gid,
                    'mtime_ns': s.st_mtime_ns, 'ctime_ns': s.st_ctime_ns, 'flags': s.st_flags,
                    'names': [], 'xattrs_hex': attrs}
        before = json.loads(json.dumps(expected))
        binding['_checked_postboot'].update(from_device=s.st_dev - 1, device=s.st_dev)
        with pytest.raises(promotion.PromotionError, match='snapshot/namespace drift'):
            promotion._rp_creation_snapshot(root, parent, root.name, fd, expected)
        observed = promotion._rp_creation_snapshot(root, parent, root.name, fd, expected, binding=binding)
        assert observed['device'] == s.st_dev and expected == before
        (root / 'foreign').write_bytes(b'keep')
        with pytest.raises(promotion.PromotionError, match='snapshot/namespace drift'):
            promotion._rp_creation_snapshot(root, parent, root.name, fd, expected, binding=binding)
        assert (root / 'foreign').read_bytes() == b'keep' and expected == before
    finally:
        os.close(fd); os.close(parent)


def _postboot_partial_sample(c):
    """只封定當前partial供保留；不授予舊partial刪除權。"""
    root=c['tx']/'retired-verify'
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    parent=os.open(c['tx'],os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        value=os.fstat(fd)
        snapshot={'path':str(root),'device':value.st_dev,'inode':value.st_ino,
                  'mode':value.st_mode,'uid':value.st_uid,'gid':value.st_gid,
                  'mtime_ns':value.st_mtime_ns,'ctime_ns':value.st_ctime_ns,
                  'flags':value.st_flags,'names':sorted(os.listdir(fd)),
                  'xattrs_hex':promotion._rp_raw_directory_attrs(fd)}
        context={'restore_root':str(root),'fd':fd,'identity':promotion._rp_identity(value),'custody':snapshot}
        inventory=promotion._rp_inventory(root,root_context=context)
        promotion._rp_creation_snapshot(root,parent,root.name,fd,snapshot)
        return snapshot,inventory
    finally:
        os.close(fd);os.close(parent)


def _postboot_public_seed(c,monkeypatch):
    """真controller／codec／rename；boot讀者為明示替身，device consumer另測。"""
    from copy import deepcopy
    c,plan,_,_=_native_initialization_failed_seed(c,monkeypatch)
    original=promotion._rp_restore_leaf;hit=[]
    def interrupted(*args,**kwargs):
        entry=original(*args,**kwargs)
        if args[4]['metadata']['kind'] != 'file':return entry
        hit.append(True)
        raise promotion.PromotionCrashStop('fixture before first regular completion')
    with monkeypatch.context() as patch:
        patch.setattr(promotion,'_rp_restore_leaf',interrupted)
        with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,recovering=True)
    assert hit
    failed=activation.load_action_receipt(c['tx']/'publisher-guard-receipt.json')
    snapshot,inventory=_postboot_partial_sample(c)
    previous=json.loads(json.dumps(c['binding']))
    previous_path=c['scratch']/'postboot-original-binding.json';_write(previous_path,previous)
    failed_path=c['scratch']/'postboot-original-receipt.json';_write(failed_path,failed)
    authority={'kind':'edc-postboot-recovery-v1','nonce':'8'*32,
               'predecessor_binding':{'path':str(previous_path),'sha256':promotion.file_sha256(previous_path)},
               'failed_receipt':{'path':str(failed_path),'sha256':promotion.file_sha256(failed_path)},
               'target':{k:previous[k] for k in ('source_head','source_files')}}
    info={'kind':authority['kind'],'from_device':snapshot['device']-1,'device':snapshot['device'],
          'volume_uuid':'fixture-volume','boot_uuid':'fixture-boot','origin':previous,'failed':failed,
          'target':authority['target'],'authority_digest':promotion._json_digest(authority),
          'partial_snapshot':snapshot,'partial_inventory':inventory}
    reader=activation.retired_postboot_recovery_authority
    def epoch(binding):
        if binding.get('postboot_recovery') is not None:return info,{}
        return reader(binding)
    monkeypatch.setattr(activation,'retired_postboot_recovery_authority',epoch)
    c['binding']['postboot_recovery']=authority
    c['go_path']=c['scratch']/'postboot-go.json'
    c['binding']['approval']={'path':str(c['go_path']),'sha256':''};_reseal(c)
    return c,plan,failed,snapshot,inventory


@pytest.mark.parametrize('point',[None,'postboot-retain-rename'])
def test_postboot_public_recovery_preserves_partial_and_original_chain(case,monkeypatch,readonly_source,point):
    with _creation_grant_reads(case,monkeypatch) as writes:
        c,plan,failed,snapshot,inventory=_postboot_public_seed(case,monkeypatch)
        original_receipt=Path(c['binding']['postboot_recovery']['failed_receipt']['path']).read_bytes()
        archive=promotion.file_sha256(c['tx']/'retired-complete.tar')
        if point:
            with pytest.raises(promotion.PromotionCrashStop):_run(c,plan,recovering=True,failure_injection=point)
            assert c['root'].is_dir()
        result=_run(c,plan,recovering=True)
        assert result['status']=='COMPLETE' and not c['root'].exists()
        events=[e for e in result['events'] if e['action']=='retired-retain-preboot-partial']
        assert len(events)==1 and events[0]['verification_retained']
        retained=c['tx']/events[0]['retained_leaf']
        assert retained.stat().st_ino==snapshot['inode'] and retained.is_dir()
        assert events[0]['verification_before']==failed['verification']
        for key in ('executor_adoption','executor_creation_recovery','executor_native_initialization'):
            assert result[key]==failed[key]
        assert Path(c['binding']['postboot_recovery']['failed_receipt']['path']).read_bytes()==original_receipt
        assert promotion.file_sha256(c['tx']/'retired-complete.tar')==archive
        checked,_,_=promotion._rp_under_lock(c['bp'],c['digest'],recovering=True)
        request=promotion._RetiredControllerRequest(c['tx'],Path(c['binding']['manifest_path']),retired_identity_binding=checked)
        promotion._rp_postboot_custody(checked,result,request,lambda:None,full=True)
        assert _run(c,plan,recovering=True)['status']=='COMPLETE'
        assert 'com.apple.macl' not in writes


@pytest.mark.parametrize('fault',['body','namespace','mode','foreign-retained','archive'])
def test_postboot_public_drift_refuses_before_receipt_write(case,monkeypatch,readonly_source,fault):
    with _creation_grant_reads(case,monkeypatch):
        c,plan,failed,snapshot,inventory=_postboot_public_seed(case,monkeypatch)
        root=c['tx']/'retired-verify';path=c['tx']/'publisher-guard-receipt.json'
        if fault=='body':
            leaf=next(p for p in root.rglob('*') if p.is_file() and not p.is_symlink())
            leaf.write_bytes(b'changed old partial')
        elif fault=='namespace':(root/'foreign').write_bytes(b'preserve foreign')
        elif fault=='mode':root.chmod(0o750)
        elif fault=='foreign-retained':
            leaf='retired-verify.preboot-'+c['binding']['postboot_recovery']['failed_receipt']['sha256'][:20]
            (c['tx']/leaf).mkdir()
        else:
            capsule=c['tx']/'retired-complete.tar'
            with capsule.open('ab') as stream:stream.write(b'foreign')
        before=path.read_bytes();source=promotion._rp_inventory(c['root'])
        with pytest.raises((promotion.PromotionError,activation.RuntimeActivationError,OSError)):
            _run(c,plan,recovering=True)
        assert path.read_bytes()==before and promotion._rp_inventory(c['root'])==source
        assert root.is_dir()


@pytest.mark.parametrize('limit,scope,accepted',[(600,False,True),(601,False,False),(1800,True,True),
                                               (3600,True,True),(3601,True,False),(True,True,False),(0,True,False)])
def test_named_maintenance_time_budget(limit,scope,accepted):
    go={'maintenance_window_seconds':limit,'origin':'fixture'}
    if scope:go['native_time_event']={'origin':'fixture'}
    binding={'purpose':'fixture'}
    if accepted:assert activation.retired_maintenance_window_limit(binding,go)==limit
    else:
        with pytest.raises(activation.RuntimeActivationError):activation.retired_maintenance_window_limit(binding,go)


@pytest.mark.parametrize('fault',[None,'inode','body','outside'])
def test_postboot_remove_resolves_expected_device_and_keeps_other_guards(tmp_path,fault):
    from copy import deepcopy
    root=tmp_path/'actors/retired';root.mkdir(parents=True)
    (root/'body').write_bytes(b'original body')
    inventory=promotion._rp_inventory(root);raw=deepcopy(inventory)
    current=root.stat().st_dev;old=current-1
    for entry in raw.values():
        entry['identity']['device']=old
        for child in entry.get('children',[]):child[1]=old
    binding={'root':str(root),'transaction_root':str(tmp_path/'transaction'),
             'manifest_path':str(tmp_path/'manifest.json'),'controller_locks':{},
             '_checked_postboot':{'kind':'edc-postboot-recovery-v1','from_device':old,'device':current}}
    request=promotion._RetiredControllerRequest(tmp_path/'transaction',tmp_path/'manifest.json',
        retired_checkpoint=lambda:None,retired_identity_binding=binding)
    receipt={'events':[],'removed_count':0,'remove_intent':None}
    if fault=='inode':raw['body']['identity']['inode']+=1
    elif fault=='body':(root/'body').write_bytes(b'foreign body')
    elif fault=='outside':binding['root']=str(tmp_path/'different')
    if fault:
        with pytest.raises((promotion.PromotionError,activation.RuntimeActivationError)):
            promotion._rp_remove(root,raw,receipt=receipt,request=request,recheck=lambda:None)
        assert root.is_dir() and (root/'body').exists()
    else:
        # 此切片只測fd刪除consumer；journal寫入以明示替身隔離，公共controller另有全鏈路測試。
        from unittest.mock import patch
        with patch.object(promotion,'_pg_save',lambda *args:None):
            promotion._rp_remove(root,raw,receipt=receipt,request=request,recheck=lambda:None)
        assert not root.exists() and receipt['removed_count']==len(raw)
    assert all(entry['identity']['device']==old for entry in raw.values())


@pytest.mark.parametrize('fault',[None,'descriptor','reference','birth','root','receipt','member_count'])
def test_postboot_partial_reference_is_pinned_to_original_initialized_root(tmp_path,monkeypatch,fault):
    current,previous,failed,observation,descriptor=_postboot_authority_component(tmp_path)
    failed['verification']={'root_creation_witness':{'birth':{'identity':{'device':31,'inode':42}}}}
    current['postboot_recovery']['failed_receipt']=descriptor('failed.json',failed)
    observation['failed_receipt_sha256']=current['postboot_recovery']['failed_receipt']['sha256']
    current['postboot_recovery']['observation']=descriptor('observation.json',observation)
    members={'':{'identity':{'device':34,'inode':42}}}
    reference=descriptor('partial-inventory.json',members)
    partial={'root_snapshot':{'path':str(Path(current['transaction_root'])/'retired-verify'),
                             'device':34,'inode':42},
             'inventory':{**reference,'members':1,'digest':promotion._json_digest(members)},
             'original_receipt_sha256':observation['failed_receipt_sha256']}
    if fault=='birth':partial['root_snapshot']['inode']=43;members['']['identity']['inode']=43
    elif fault=='root':partial['root_snapshot']['path']=str(tmp_path/'foreign')
    elif fault=='receipt':partial['original_receipt_sha256']='0'*64
    elif fault=='member_count':partial['inventory']['members']=2
    if fault=='birth':
        partial['inventory'].update(**descriptor('partial-inventory.json',members),digest=promotion._json_digest(members))
    current['postboot_recovery']['partial_snapshot']=descriptor('partial-snapshot.json',partial)
    if fault=='descriptor':Path(current['postboot_recovery']['partial_snapshot']['path']).write_bytes(b'changed')
    if fault=='reference':Path(reference['path']).write_bytes(b'changed')
    native={k:observation[k] for k in ('device','volume_uuid','boot_uuid','mount_point')}
    monkeypatch.setattr(activation,'retired_postboot_volume_identity',lambda path:dict(native))
    if fault:
        with pytest.raises((activation.RuntimeActivationError,ValueError)):
            activation.retired_postboot_recovery_authority(current)
    else:
        info,stamps=activation.retired_postboot_recovery_authority(current)
        assert info['partial_snapshot']==partial['root_snapshot'] and info['partial_inventory']==members
        assert len(stamps)==6


@pytest.mark.parametrize('fault',[None,'inode','body','mode','path','unscoped'])
def test_postboot_control_binary_keeps_canonical_hash_owner_and_identity(tmp_path,monkeypatch,fault):
    binding,root,transaction=_postboot_identity_component(tmp_path)
    control=tmp_path/'native-control';control.write_bytes(b'fixture executable');control.chmod(0o700)
    actual=activation._file_identity(control)
    # 此元件用真inode／hash；僅歷史device是明示舊epoch替身。
    binding['_checked_postboot'].update(from_device=actual['device']-1,device=actual['device'])
    record={'path':str(control),'sha256':promotion.file_sha256(control),**actual,'device':actual['device']-1}
    binding['control']=dict(record)
    monkeypatch.setattr(activation.shutil,'which',lambda name:str(control))
    if fault=='inode':record['inode']+=1
    elif fault=='body':control.write_bytes(b'foreign executable')
    elif fault=='mode':control.chmod(0o750)
    elif fault=='path':record['path']=str(tmp_path/'unrecognized-control')
    elif fault=='unscoped':binding.pop('control')
    raw=json.loads(json.dumps(record))
    if fault:
        with pytest.raises((activation.RuntimeActivationError,OSError)):
            activation.maintenance_control_identity(record,'fixture',identity_binding=binding)
    else:activation.maintenance_control_identity(record,'fixture',identity_binding=binding)
    assert record==raw


@pytest.mark.parametrize('epoch',['checked','none','wrong-target','wrong-origin','ordinary'])
def test_postboot_peak_expected_device_keeps_raw_and_foreign_filesystem_refusal(case,epoch):
    from copy import deepcopy
    b=deepcopy(case['binding']);inventory=promotion._rp_inventory(case['root'])
    current=case['tx'].stat().st_dev;old=current-1
    if epoch!='ordinary':
        for entry in inventory.values():
            entry['identity']['device']=old
            for child in entry.get('children',[]):child[1]=old
    raw=deepcopy(inventory)
    if epoch not in ('none','ordinary'):
        b['_checked_postboot']={'kind':'edc-postboot-recovery-v1','from_device':old,'device':current}
        if epoch=='wrong-target':b['_checked_postboot']['device']=current+1
        if epoch=='wrong-origin':b['_checked_postboot']['from_device']=old-1
    if epoch in ('checked','ordinary'):
        result=promotion._rp_peak(b,case['manifest'],inventory)
        assert result['actual_files']>=0
    else:
        with pytest.raises(promotion.PromotionError,match='destination not same filesystem'):
            promotion._rp_peak(b,case['manifest'],inventory)
    assert inventory==raw
