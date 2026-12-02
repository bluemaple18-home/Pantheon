#!/usr/bin/env python3
"""以可信 directory fd 執行 sandbox 相對 filesystem I/O。"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import errno
import os
from pathlib import Path
import stat
import sys
from typing import Any, Callable


class FilesystemAuthorityError(ValueError):
    """filesystem authority 驗證失敗，呼叫端必須 fail-closed。"""


@dataclass(frozen=True)
class DirectoryIdentity:
    """固定 directory 的 device/inode identity。"""

    device: int
    inode: int

    @classmethod
    def from_stat(cls, stat_result: os.stat_result) -> DirectoryIdentity:
        return cls(device=stat_result.st_dev, inode=stat_result.st_ino)

    def as_dict(self) -> dict[str, int]:
        return {"device": self.device, "inode": self.inode}


def path_identity(path: Path) -> dict[str, int | str] | None:
    try:
        result = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(result.st_mode):
        kind = "directory"
    elif stat.S_ISREG(result.st_mode):
        kind = "file"
    elif stat.S_ISLNK(result.st_mode):
        kind = "symlink"
    else:
        kind = "other"
    return {
        "device": result.st_dev,
        "inode": result.st_ino,
        "mode": stat.S_IMODE(result.st_mode),
        "kind": kind,
    }


class OperationTraceRecorder:
    """由實際允許的 filesystem/Git operation 產生 mutation trace。"""

    def __init__(
        self,
        *,
        anchor_root: Path,
        anchor_identity: DirectoryIdentity,
        correlation_id: str,
        runtime_identity_digest: str,
    ) -> None:
        self.anchor_root = Path(anchor_root)
        self.anchor_identity = anchor_identity
        self.correlation_id = correlation_id
        self.runtime_identity_digest = runtime_identity_digest
        self._events: list[dict[str, Any]] = []

    def record_path_operation(
        self,
        operation: str,
        target: Path,
        mutation: Callable[[], Any],
    ) -> Any:
        relative_target = self._relative_target(target)
        pre_identity = path_identity(target)
        try:
            result = mutation()
        except Exception:
            post_identity = path_identity(target)
            self._append_event(
                operation,
                relative_target,
                pre_identity,
                post_identity,
                "BLOCKED",
            )
            raise
        post_identity = path_identity(target)
        self._append_event(
            operation,
            relative_target,
            pre_identity,
            post_identity,
            "PASS",
        )
        return result

    def events(self) -> list[dict[str, Any]]:
        return json.loads(json.dumps(self._events, sort_keys=True))

    def digest(self) -> str:
        encoded = json.dumps(
            self._events,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    def _append_event(
        self,
        operation: str,
        relative_target: str,
        pre_identity: dict[str, int | str] | None,
        post_identity: dict[str, int | str] | None,
        result: str,
    ) -> None:
        self._events.append(
            {
                "operation": operation,
                "relative_target": relative_target,
                "anchor_identity": self.anchor_identity.as_dict(),
                "pre_identity": pre_identity,
                "post_identity": post_identity,
                "result": result,
                "correlation_id": self.correlation_id,
                "runtime_identity_digest": self.runtime_identity_digest,
            }
        )

    def _relative_target(self, target: Path) -> str:
        path = Path(target)
        if not path.is_absolute():
            path = self.anchor_root / path
        try:
            relative = path.relative_to(self.anchor_root)
        except ValueError as error:
            raise FilesystemAuthorityError(
                "operation trace target escaped sandbox"
            ) from error
        if not relative.parts:
            raise FilesystemAuthorityError("operation trace target is anchor")
        if any(part in {"", ".", ".."} for part in relative.parts):
            raise FilesystemAuthorityError(
                "operation trace target has unsafe component"
            )
        return relative.as_posix()


def summarize_operation_trace(events: list[dict[str, Any]]) -> dict[str, bool]:
    sandbox_mutation = False
    production_mutation = False
    for event in events:
        relative_target = event.get("relative_target")
        if (
            type(relative_target) is not str
            or not relative_target
            or relative_target.startswith("/")
            or any(part in {"", ".", ".."} for part in relative_target.split("/"))
        ):
            production_mutation = True
        if (
            event.get("result") == "PASS"
            and event.get("pre_identity") != event.get("post_identity")
        ):
            sandbox_mutation = True
    return {
        "sandbox_mutation": sandbox_mutation,
        "production_mutation": production_mutation,
    }


class TrustedSandboxDirectoryAuthority:
    """持有 sandbox root fd，後續 I/O 只接受相對 component。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._fd: int | None = None
        flags = os.O_RDONLY
        flags |= getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            self._fd = os.open(self.root, flags)
            fd_stat = os.fstat(self._fd)
        except OSError as error:
            self.close()
            raise FilesystemAuthorityError("sandbox authority cannot be opened") from error
        if not stat.S_ISDIR(fd_stat.st_mode):
            self.close()
            raise FilesystemAuthorityError("sandbox authority is not a directory")
        self.identity = DirectoryIdentity.from_stat(fd_stat)
        self.assert_current()

    def __enter__(self) -> TrustedSandboxDirectoryAuthority:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()

    def close(self) -> None:
        if self._fd is None:
            return
        os.close(self._fd)
        self._fd = None

    @property
    def fd(self) -> int:
        if self._fd is None:
            raise FilesystemAuthorityError("sandbox authority is closed")
        return self._fd

    def assert_current(self) -> None:
        try:
            path_stat = os.lstat(self.root)
            fd_stat = os.fstat(self.fd)
        except OSError as error:
            raise FilesystemAuthorityError("sandbox authority identity is unreadable") from error
        if stat.S_ISLNK(path_stat.st_mode):
            raise FilesystemAuthorityError("sandbox authority path became symlink")
        path_identity = DirectoryIdentity.from_stat(path_stat)
        fd_identity = DirectoryIdentity.from_stat(fd_stat)
        if path_identity != self.identity or fd_identity != self.identity:
            raise FilesystemAuthorityError("sandbox authority identity drift")

    def exists(self, relative: os.PathLike[str] | str) -> bool:
        parts = self._relative_parts(relative)
        self.assert_current()
        parent_fd = os.dup(self.fd)
        try:
            for index, segment in enumerate(parts):
                is_leaf = index == len(parts) - 1
                if is_leaf:
                    try:
                        target_stat = os.stat(
                            segment,
                            dir_fd=parent_fd,
                            follow_symlinks=False,
                        )
                    except FileNotFoundError:
                        return False
                    except OSError as error:
                        raise FilesystemAuthorityError(
                            "sandbox relative target is unreadable"
                        ) from error
                    if stat.S_ISLNK(target_stat.st_mode):
                        raise FilesystemAuthorityError(
                            "sandbox relative component is a symlink"
                        )
                    return True
                try:
                    child_fd = self._open_directory_at(parent_fd, segment)
                except FileNotFoundError:
                    return False
                os.close(parent_fd)
                parent_fd = child_fd
            return True
        finally:
            os.close(parent_fd)
            self.assert_current()

    def list_directory_entries(
        self,
        relative: os.PathLike[str] | str,
    ) -> tuple[tuple[str, str], ...]:
        parts = self._relative_parts(relative)
        self.assert_current()
        directory_fd = self._open_parent_fd(parts)
        try:
            entries: list[tuple[str, str]] = []
            for name in sorted(os.listdir(directory_fd)):
                if name in {"", ".", ".."}:
                    raise FilesystemAuthorityError(
                        "sandbox relative entry has unsafe component"
                    )
                try:
                    entry_stat = os.stat(
                        name,
                        dir_fd=directory_fd,
                        follow_symlinks=False,
                    )
                except OSError as error:
                    raise FilesystemAuthorityError(
                        "sandbox relative entry cannot be inspected"
                    ) from error
                if stat.S_ISDIR(entry_stat.st_mode):
                    kind = "directory"
                elif stat.S_ISLNK(entry_stat.st_mode):
                    kind = "symlink"
                elif stat.S_ISREG(entry_stat.st_mode):
                    kind = "file"
                else:
                    kind = "other"
                entries.append((name, kind))
            return tuple(entries)
        finally:
            os.close(directory_fd)
            self.assert_current()

    def makedirs(
        self,
        relative: os.PathLike[str] | str,
        *,
        mode: int = 0o700,
    ) -> None:
        parts = self._relative_parts(relative)
        self.assert_current()
        parent_fd = os.dup(self.fd)
        try:
            for segment in parts:
                try:
                    os.mkdir(segment, mode=mode, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                except OSError as error:
                    raise FilesystemAuthorityError(
                        "sandbox relative directory cannot be created"
                    ) from error
                child_fd = self._open_directory_at(parent_fd, segment)
                os.close(parent_fd)
                parent_fd = child_fd
        finally:
            os.close(parent_fd)
            self.assert_current()

    def open_file(
        self,
        relative: os.PathLike[str] | str,
        *,
        flags: int,
        mode: int = 0o600,
    ) -> int:
        parts = self._relative_parts(relative)
        parent_parts = parts[:-1]
        leaf = parts[-1]
        if parent_parts:
            self.makedirs(Path(*parent_parts), mode=0o700)
        self.assert_current()
        parent_fd = self._open_parent_fd(parent_parts)
        try:
            safe_flags = flags | getattr(os, "O_NOFOLLOW", 0)
            try:
                return os.open(leaf, safe_flags, mode, dir_fd=parent_fd)
            except OSError as error:
                if error.errno == errno.ELOOP:
                    raise FilesystemAuthorityError(
                        "sandbox relative component is a symlink"
                    ) from error
                raise FilesystemAuthorityError(
                    "sandbox relative file cannot be opened"
                ) from error
        finally:
            os.close(parent_fd)
            self.assert_current()

    def copy_file(self, source: Path, relative: os.PathLike[str] | str) -> None:
        with source.open("rb") as stream:
            body = stream.read()
        fd = self.open_file(
            relative,
            flags=os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            mode=0o600,
        )
        try:
            os.write(fd, body)
        finally:
            os.close(fd)

    def remove_tree(self, relative: os.PathLike[str] | str, *, expected=None,
                    verify=None, verify_member=None, removal=None) -> None:
        """選用封定契約時，實際開啟的每個 fd 都先驗證；舊 caller 維持原語意。"""
        if expected is None and any(x is not None for x in (verify, verify_member, removal)):
            raise FilesystemAuthorityError("sealed removal requires expected identity")
        if expected is not None and (verify is None or verify_member is None or removal is None):
            raise FilesystemAuthorityError("sealed removal requires complete verification")
        parts = self._relative_parts(relative)
        parent_fd = self._open_parent_fd(parts[:-1])
        leaf = parts[-1]
        try:
            try:
                target_fd = self._open_directory_at(parent_fd, leaf)
            except FileNotFoundError:
                if expected is not None:
                    raise FilesystemAuthorityError("sealed root missing")
                return
            try:
                if expected is not None:
                    value = os.fstat(target_fd)
                    identity = DirectoryIdentity.from_stat(value)
                    if identity != expected or verify(target_fd) is not True:
                        raise FilesystemAuthorityError("sealed root identity/content drift")
                if expected is None:
                    self._remove_directory_contents(target_fd)
                else:
                    self._remove_directory_contents(target_fd, verify_member=verify_member, removal=removal)
                if expected is not None:
                    self._sealed_name(parent_fd, leaf, target_fd)
                    if verify_member("", target_fd) is not True:
                        raise FilesystemAuthorityError("sealed root drift before rmdir")
                    removal("INTENT", "", target_fd)
                    self._sealed_name(parent_fd, leaf, target_fd)
                os.rmdir(leaf, dir_fd=parent_fd)
                if expected is not None:
                    os.fsync(parent_fd)
                    try:
                        os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        removal("READBACK", "", target_fd)
                    else:
                        raise FilesystemAuthorityError("sealed root reappeared")
            finally:
                os.close(target_fd)
        except OSError as error:
            raise FilesystemAuthorityError(
                "sandbox relative tree cannot be removed"
            ) from error
        finally:
            os.close(parent_fd)
            self.assert_current()

    def _open_directory_at(self, parent_fd: int, segment: str) -> int:
        flags = os.O_RDONLY
        flags |= getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            child_fd = os.open(segment, flags, dir_fd=parent_fd)
        except FileNotFoundError:
            raise
        except NotADirectoryError as error:
            raise FilesystemAuthorityError(
                "sandbox relative parent is not a directory"
            ) from error
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise FilesystemAuthorityError(
                    "sandbox relative component is a symlink"
                ) from error
            raise FilesystemAuthorityError(
                "sandbox relative directory cannot be opened"
            ) from error
        child_stat = os.fstat(child_fd)
        if not stat.S_ISDIR(child_stat.st_mode):
            os.close(child_fd)
            raise FilesystemAuthorityError(
                "sandbox relative component is not a directory"
            )
        return child_fd

    def _open_parent_fd(self, parts: tuple[str, ...]) -> int:
        parent_fd = os.dup(self.fd)
        try:
            for segment in parts:
                child_fd = self._open_directory_at(parent_fd, segment)
                os.close(parent_fd)
                parent_fd = child_fd
            return parent_fd
        except Exception:
            os.close(parent_fd)
            raise

    @staticmethod
    def _sealed_name(parent_fd, name, fd):
        before = os.fstat(fd)
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (before.st_dev, before.st_ino, before.st_mode) != (current.st_dev, current.st_ino, current.st_mode):
            raise FilesystemAuthorityError("sealed child replaced at actual operand")

    def _remove_directory_contents(self, directory_fd: int, *, prefix="",
                                   verify_member=None, removal=None) -> None:
        names = os.listdir(directory_fd)
        if verify_member is not None:
            names.sort(key=os.fsencode)
        for name in names:
            try:
                entry_stat = os.stat(
                    name,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
            except OSError as error:
                raise FilesystemAuthorityError(
                    "sandbox relative tree cannot be inspected"
                ) from error
            if stat.S_ISDIR(entry_stat.st_mode):
                child_fd = self._open_directory_at(directory_fd, name)
                try:
                    relative = f"{prefix}/{name}" if prefix else name
                    if verify_member is not None:
                        self._sealed_name(directory_fd, name, child_fd)
                        if verify_member(relative, child_fd) is not True:
                            raise FilesystemAuthorityError("sealed directory identity/content drift")
                    if verify_member is None:
                        self._remove_directory_contents(child_fd)
                    else:
                        self._remove_directory_contents(child_fd, prefix=relative,
                                                        verify_member=verify_member, removal=removal)
                    if verify_member is not None:
                        self._sealed_name(directory_fd, name, child_fd)
                        if verify_member(relative, child_fd) is not True:
                            raise FilesystemAuthorityError("sealed directory drift before rmdir")
                        removal("INTENT", relative, child_fd)
                        self._sealed_name(directory_fd, name, child_fd)
                    os.rmdir(name, dir_fd=directory_fd)
                    if removal is not None:
                        os.fsync(directory_fd)
                        removal("READBACK", relative, child_fd)
                finally:
                    os.close(child_fd)
            else:
                if verify_member is None:
                    os.unlink(name, dir_fd=directory_fd)
                    continue
                relative = f"{prefix}/{name}" if prefix else name
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if stat.S_ISLNK(entry_stat.st_mode):
                    if sys.platform != "darwin":
                        raise FilesystemAuthorityError("sealed symlink fd unsupported")
                    # O_SYMLINK 本身開 link inode；與 O_NOFOLLOW 並用會回 ELOOP。
                    flags = os.O_RDONLY | os.O_NONBLOCK | 0x00200000
                elif not stat.S_ISREG(entry_stat.st_mode):
                    raise FilesystemAuthorityError("sealed special entry forbidden")
                fd = os.open(name, flags, dir_fd=directory_fd)
                try:
                    self._sealed_name(directory_fd, name, fd)
                    if verify_member(relative, fd) is not True:
                        raise FilesystemAuthorityError("sealed leaf identity/content drift")
                    removal("INTENT", relative, fd)
                    self._sealed_name(directory_fd, name, fd)
                    os.unlink(name, dir_fd=directory_fd)
                    os.fsync(directory_fd)
                    try:
                        os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        removal("READBACK", relative, fd)
                    else:
                        raise FilesystemAuthorityError("sealed leaf reappeared")
                finally:
                    os.close(fd)

    @staticmethod
    def _relative_parts(relative: os.PathLike[str] | str) -> tuple[str, ...]:
        raw = os.fspath(relative)
        path = Path(raw)
        parts = path.parts
        if path.is_absolute() or not parts:
            raise FilesystemAuthorityError("sandbox target must be relative")
        if any(part in {"", ".", ".."} for part in parts):
            raise FilesystemAuthorityError("sandbox target has unsafe component")
        return tuple(parts)
