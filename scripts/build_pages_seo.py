"""Cloudflare Pages 專用建置：在原生暫存副本套用 SEO 差異，只匯出網站。"""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def build(output: Path) -> None:
    """原 checkout 與 Publisher runtime 不寫入；Git 快照與建置副本同生共滅。"""
    output = output.resolve()
    if output.exists():
        raise FileExistsError(f"建置輸出已存在，拒絕覆寫：{output}")
    patch = ROOT / "config/pages_seo_build.patch"
    with tempfile.TemporaryDirectory(prefix="pantheon-pages-") as temporary:
        stage = Path(temporary) / "source"
        stage.mkdir()
        archive = Path(temporary) / "source.tar"
        with archive.open("wb") as handle:
            subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=ROOT,
                           stdout=handle, check=True)
        with tarfile.open(archive) as package:
            package.extractall(stage, filter="data")
        subprocess.run(["git", "apply", "--check", str(patch)], cwd=stage, check=True)
        subprocess.run(["git", "apply", str(patch)], cwd=stage, check=True)
        subprocess.run([sys.executable, "-B", "scripts/prerender_article_shells.py"],
                       cwd=stage, check=True)
        shutil.copytree(stage / "app/web", output)
    print(f"Pages 網站輸出：{output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    build(parser.parse_args().output_dir)
