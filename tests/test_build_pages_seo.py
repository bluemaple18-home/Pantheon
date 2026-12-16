"""驗原生建置來源與產物交付邊界，不呼叫模型或正式服務。"""
from pathlib import Path
import subprocess

import pytest
from scripts import build_pages_seo as pages


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def source(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    (repo / "scripts").mkdir(parents=True)
    (repo / "config").mkdir()
    (repo / "app/web").mkdir(parents=True)
    (repo / "main.py").write_text("old\n")
    (repo / "app/web/index.html").write_text("before\n")
    # 最小已追蹤總表供模擬產生器保留，符合拆表所需的交付契約。
    (repo / "app/web/sitemap.xml").write_text(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        '<url><loc>https://www.mysticpantheon.com/articles</loc></url></urlset>'
    )
    (repo / "scripts/prerender_article_shells.py").write_text(
        "from pathlib import Path\n"
        "Path('app/web/index.html').write_text(Path('main.py').read_text())\n"
    )
    (repo / "config/pages_seo_build.patch").write_text(
        "--- a/main.py\n+++ b/main.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    git(repo, "init", "--quiet")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Local fixture", "-c", "user.email=fixture@invalid",
        "commit", "--quiet", "-m", "固定來源")
    monkeypatch.setattr(pages, "ROOT", repo)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(pages.tempfile, "tempdir", str(scratch))
    return repo, tmp_path / "site", scratch


def test_committed_patch_ignores_dirty_working_patch(source):
    repo, output, _ = source
    (repo / "config/pages_seo_build.patch").write_text("invalid working patch")
    pages.build(output)
    assert (output / "index.html").read_text() == "new\n"
    assert (repo / "main.py").read_text() == "old\n"


def test_temp_inside_outer_repository_is_isolated(source, monkeypatch):
    repo, output, _ = source
    nested = repo / ".work/tmp"
    nested.mkdir(parents=True)
    monkeypatch.setattr(pages.tempfile, "tempdir", str(nested))
    pages.build(output)
    assert (output / "index.html").read_text() == "new\n"
    assert (repo / "main.py").read_text() == "old\n"
    assert list(nested.iterdir()) == []


def test_copy_failure_never_exposes_partial_output(source, monkeypatch):
    _, output, scratch = source
    def broken_copy(_, target):
        Path(target).mkdir()
        (Path(target) / "partial.html").write_text("partial")
        raise OSError("模擬複製失敗")
    monkeypatch.setattr(pages.shutil, "copytree", broken_copy)
    with pytest.raises(OSError, match="模擬複製失敗"):
        pages.build(output)
    assert not output.exists()
    assert list(scratch.iterdir()) == []
    assert sorted(p.name for p in output.parent.iterdir()) == ["scratch", "source"]


def test_dangling_output_link_is_not_followed(source):
    _, output, _ = source
    target = output.parent / "foreign"
    output.symlink_to(target, target_is_directory=True)
    with pytest.raises(FileExistsError):
        pages.build(output)
    assert output.is_symlink()
    assert not target.exists()


def test_missing_committed_patch_does_not_use_working_file(source):
    repo, output, _ = source
    git(repo, "rm", "--cached", "config/pages_seo_build.patch")
    git(repo, "-c", "user.name=Local fixture", "-c", "user.email=fixture@invalid",
        "commit", "--quiet", "-m", "移除已提交patch")
    with pytest.raises((FileNotFoundError, subprocess.CalledProcessError)):
        pages.build(output)
    assert not output.exists()


def test_existing_output_is_preserved(source):
    _, output, scratch = source
    output.mkdir()
    marker = output / "original"
    marker.write_text("保留")
    with pytest.raises(FileExistsError):
        pages.build(output)
    assert marker.read_text() == "保留"
    assert list(scratch.iterdir()) == []


def test_patch_failure_leaves_source_and_output_untouched(source):
    repo, output, scratch = source
    (repo / "main.py").write_text("incompatible\n")
    git(repo, "add", "main.py")
    git(repo, "-c", "user.name=Local fixture", "-c", "user.email=fixture@invalid",
        "commit", "--quiet", "-m", "不相容來源")
    with pytest.raises(subprocess.CalledProcessError):
        pages.build(output)
    assert not output.exists()
    assert (repo / "main.py").read_text() == "incompatible\n"
    assert list(scratch.iterdir()) == []


def test_project_patch_matches_current_source(tmp_path):
    root = Path(__file__).resolve().parents[1]
    for relative in ["main.py", "scripts/prerender_article_shells.py"]:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((root / relative).read_bytes())
    git(tmp_path, "apply", "--check", str(root / "config/pages_seo_build.patch"))


def test_unsupported_tar_filter_fails_before_export(source, monkeypatch):
    _, output, scratch = source
    monkeypatch.delattr(pages.tarfile, "data_filter")
    with pytest.raises(RuntimeError, match="data filter"):
        pages.build(output)
    assert not output.exists()
    assert list(scratch.iterdir()) == []
