"""查看或調整每日上線篇數：不帶數字只查看，帶數字則寫入，下一輪生效，不必換版。"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import tempfile

from scripts import agy_content_publisher as publisher

PLIST = Path.home() / "Library/LaunchAgents/com.pantheon.agy-content-publisher.plist"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("total", type=int, nargs="?")
    args = parser.parse_args(argv)
    runtime = plistlib.loads(PLIST.read_bytes())["EnvironmentVariables"]
    policy = json.loads((Path(runtime["PANTHEON_RUNTIME_ACTOR_ROOT"]) / publisher.LOCALE_POLICY_PATH).read_text())
    file = Path(runtime["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"]) / publisher.DAILY_TOTAL_OVERRIDE_NAME
    current = json.loads(file.read_text())["daily_total"] if file.is_file() else policy["daily_total"]
    if args.total is None:
        print(f"目前每日上線總數：{current}")
        return 0
    locales = len(policy["enabled_locales"])
    if not 0 <= args.total <= publisher.CONTINUOUS_DAILY_MAX_ARTICLES or args.total % locales:
        parser.error(f"總數須為 0 到 {publisher.CONTINUOUS_DAILY_MAX_ARTICLES}，且能由 {locales} 種語言平分")
    # 先寫暫存檔再置換，服務不會讀到寫一半的內容。
    handle, temporary = tempfile.mkstemp(dir=file.parent, prefix=f".{file.name}.")
    with os.fdopen(handle, "w") as stream:
        json.dump({"daily_total": args.total}, stream)
    os.replace(temporary, file)
    print(f"每日上線總數：{current} → {args.total}（每種語言 {args.total // locales} 篇），下一輪生效")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
