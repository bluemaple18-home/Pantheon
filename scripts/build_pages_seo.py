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
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("Pages建置需要支援tarfile data filter的Python；請使用已驗3.12.12")
    output = output.absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"建置輸出已存在，拒絕覆寫：{output}")
    source_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    with tempfile.TemporaryDirectory(prefix="pantheon-pages-") as temporary:
        stage = Path(temporary) / "source"
        stage.mkdir()
        archive = Path(temporary) / "source.tar"
        with archive.open("wb") as handle:
            subprocess.run(["git", "archive", "--format=tar", source_sha], cwd=ROOT,
                           stdout=handle, check=True)
        with tarfile.open(archive) as package:
            package.extractall(stage, filter="data")
        patch = stage / "config/pages_seo_build.patch"
        subprocess.run(["git", "apply", "--check", str(patch)], cwd=stage, check=True)
        subprocess.run(["git", "apply", str(patch)], cwd=stage, check=True)
        subprocess.run([sys.executable, "-B", "scripts/prerender_article_shells.py"],
                       cwd=stage, check=True)
        output.parent.mkdir(parents=True, exist_ok=True)
        # 同一建置的唯一輸出在完整複製後才交付；單一 writer 不覆蓋既存目錄。
        with tempfile.TemporaryDirectory(prefix=f".{output.name}-", dir=output.parent) as delivery:
            ready = Path(delivery) / "site"
            shutil.copytree(stage / "app/web", ready)
            if output.exists() or output.is_symlink():
                raise FileExistsError(f"建置輸出已存在，拒絕覆寫：{output}")
            ready.rename(output)
    print(f"Pages 網站輸出：{output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    build(parser.parse_args().output_dir)
