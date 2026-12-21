"""歷史全樹保全仍全讀內容，但共同祖先不能逐檔重解。"""
import hashlib
import os

import pytest
from pathlib import Path

from scripts import pantheon_content_release_preservation as preservation


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW_ANY"), reason="平台沿用原嚴格走訪")
def test_history_tree_canonical_resolution_is_bounded(tmp_path, monkeypatch):
    root = tmp_path / "preserved-run"
    for number in range(16):
        directory = root / str(number) / "attempt"
        directory.mkdir(parents=True)
        for suffix in ("candidate", "review", "operation"):
            (directory / f"{suffix}.json").write_bytes(b"original approved bytes")
    resolve = Path.resolve
    calls = []
    def observed(path, *args, **kwargs):
        if path.is_relative_to(root):
            calls.append(path)
        return resolve(path, *args, **kwargs)
    monkeypatch.setattr(Path, "resolve", observed)
    result = preservation.stamp(root)
    assert len(result["children"]) == 16
    assert result["children"]["0"]["children"]["attempt"]["children"]["candidate.json"]["sha256"] == hashlib.sha256(b"original approved bytes").hexdigest()
    assert len(calls) <= 2, f"歷史全樹重解祖先 {len(calls)} 次"


@pytest.mark.parametrize("kind", ["file_symlink", "directory_symlink", "hardlink", "fifo"])
def test_tree_rejects_non_original_nodes(tmp_path, kind):
    root = tmp_path / "tree"
    root.mkdir()
    target = tmp_path / "outside"
    target.write_bytes(b"same bytes")
    node = root / "body"
    if kind == "file_symlink":
        node.symlink_to(target)
    elif kind == "directory_symlink":
        node.symlink_to(tmp_path, target_is_directory=True)
    elif kind == "hardlink":
        os.link(target, node)
    else:
        os.mkfifo(node)
    with pytest.raises(RuntimeError):
        preservation.stamp(root)


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW_ANY"), reason="平台沿用原嚴格走訪")
@pytest.mark.parametrize("change", ["same_size_restore_mtime", "replace_name", "add_child"])
def test_fd_walk_rejects_changes_during_content_read(tmp_path, monkeypatch, change):
    root = tmp_path / "tree"
    root.mkdir()
    body = root / "body"
    body.write_bytes(b"original")
    initial = body.stat()
    read = os.read
    changed = False
    def observed(fd, size):
        nonlocal changed
        block = read(fd, size)
        if block and not changed and os.fstat(fd).st_ino == initial.st_ino:
            changed = True
            if change == "same_size_restore_mtime":
                body.write_bytes(b"modified")
                os.utime(body, ns=(initial.st_atime_ns, initial.st_mtime_ns))
            elif change == "replace_name":
                body.rename(tmp_path / "original-body")
                body.write_bytes(b"original")
            else:
                (root / "late").write_bytes(b"late")
        return block
    monkeypatch.setattr(os, "read", observed)
    with pytest.raises(RuntimeError, match="changed during read"):
        preservation.stamp(root)
    assert changed


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW_ANY"), reason="平台沿用原嚴格走訪")
def test_replaced_leaf_is_rejected_and_all_opened_fds_close(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    root.mkdir()
    body = root / "body"
    body.write_bytes(b"original")
    opened = []
    open_fd = os.open
    def observed(name, flags, *args, **kwargs):
        if name == "body" and "dir_fd" in kwargs:
            body.rename(tmp_path / "saved-body")
            body.write_bytes(b"original")
        fd = open_fd(name, flags, *args, **kwargs)
        opened.append(fd)
        return fd
    monkeypatch.setattr(os, "open", observed)
    with pytest.raises(RuntimeError, match="changed during read"):
        preservation.stamp(root)
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW_ANY"), reason="平台沿用原嚴格走訪")
def test_root_ancestor_symlink_between_check_and_open_is_rejected(tmp_path, monkeypatch):
    holder = tmp_path / "holder"
    root = holder / "tree"
    root.mkdir(parents=True)
    (root / "body").write_bytes(b"original")
    saved = tmp_path / "saved-holder"
    open_fd = os.open
    def observed(name, flags, *args, **kwargs):
        if Path(name) == root:
            holder.rename(saved)
            holder.symlink_to(saved, target_is_directory=True)
            try:
                return open_fd(name, flags, *args, **kwargs)
            finally:
                holder.unlink()
                saved.rename(holder)
        return open_fd(name, flags, *args, **kwargs)
    monkeypatch.setattr(os, "open", observed)
    with pytest.raises(OSError):
        preservation.stamp(root)


def test_missing_native_no_follow_any_keeps_original_validation(tmp_path, monkeypatch):
    root = tmp_path / "tree"
    root.mkdir()
    (root / "body").write_bytes(b"original")
    expected = preservation.stamp(root)
    monkeypatch.delattr(os, "O_NOFOLLOW_ANY", raising=False)
    assert preservation.stamp(root) == expected
    (root / "link").symlink_to(root / "body")
    with pytest.raises(RuntimeError, match="noncanonical"):
        preservation.stamp(root)
