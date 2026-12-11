"""一般容量事故跨重啟人工接回；所有副作用限外接 fixture。"""
import os
import sys

from scripts import pantheon_content_capacity_guard as guard


def test_native_postboot_entry_exists():
    assert callable(getattr(guard, "recover_postboot_capacity", None))


def test_cli_defaults_to_plan(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["guard", "postboot-recover"])
    args = guard.parse_args()
    assert args.command == "postboot-recover"
    assert args.apply is False


def _seed_fixture(root):
    """外接 fixture：一個過大的 .log（可回收）＋一個過大的非 log 資料檔（不可自動刪）。"""
    oversize = guard.LOG_MAX_BYTES + guard.MIB
    logs = root / "logs"
    logs.mkdir(parents=True)
    big_log = logs / "publisher.log"
    with open(big_log, "wb") as handle:
        handle.truncate(oversize)
    data = root / "actors" / "snapshot.bin"
    data.parent.mkdir(parents=True)
    with open(data, "wb") as handle:
        handle.truncate(oversize)
    return big_log, data, oversize


def test_postboot_plan_is_dry_run(tmp_path):
    root = tmp_path / "fixture"
    root.mkdir()
    big_log, data, oversize = _seed_fixture(root)

    plan = guard.recover_postboot_capacity(root, apply=False)

    assert plan["mode"] == "plan"
    assert plan["production_mutation"] is False
    assert plan["status"] == "PASS"
    assert plan["reclaimed_bytes"] == 0
    # 只有 .log 進 trim；非 log 大檔只列 operator-review
    assert [c["path"] for c in plan["trim_candidates"]] == [str(big_log)]
    assert any(item["path"] == str(data) for item in plan["operator_review"])
    # dry-run 絕不改檔
    assert big_log.stat().st_size == oversize
    assert data.stat().st_size == oversize


def test_postboot_apply_trims_only_logs(tmp_path):
    root = tmp_path / "fixture"
    root.mkdir()
    big_log, data, oversize = _seed_fixture(root)

    applied = guard.recover_postboot_capacity(root, apply=True)

    assert applied["mode"] == "apply"
    assert applied["production_mutation"] is True
    assert applied["reclaimed_bytes"] > 0
    # log 被截到保留尾段；資料檔原封不動
    assert big_log.stat().st_size == guard.LOG_RETAIN_BYTES
    assert data.stat().st_size == oversize


def test_postboot_over_budget_never_returns_pass(tmp_path, monkeypatch):
    """回收後仍超標 → 不得回 PASS（plan 與 apply 皆然），避免上游以 exit0 誤放行。"""
    monkeypatch.setattr(guard, "MAX_BYTES", guard.MIB)
    root = tmp_path / "fixture"
    root.mkdir()
    _seed_fixture(root)  # 非 log 大檔 33MiB 無法自動回收，必超 1MiB 門檻

    plan = guard.recover_postboot_capacity(root, apply=False)
    applied = guard.recover_postboot_capacity(root, apply=True)

    assert plan["over_budget_after"] is True
    assert plan["status"] == "OPERATOR_REQUIRED"
    assert applied["status"] == "OPERATOR_REQUIRED"


def test_postboot_invalid_root_fails_closed(tmp_path):
    """root 不存在／是檔案／是 symlink → INVALID_ROOT，絕不回 PASS。"""
    missing = guard.recover_postboot_capacity(tmp_path / "nope", apply=False)
    assert missing["status"] == "INVALID_ROOT"

    as_file = tmp_path / "f"
    as_file.write_text("x")
    assert guard.recover_postboot_capacity(as_file)["status"] == "INVALID_ROOT"

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    assert guard.recover_postboot_capacity(link)["status"] == "INVALID_ROOT"


def test_postboot_apply_never_trims_hardlink(tmp_path):
    """fixture 內指向外部檔的 hardlink .log：--apply 不得截毀外部檔。"""
    oversize = guard.LOG_MAX_BYTES + guard.MIB
    external = tmp_path / "external.log"
    with open(external, "wb") as handle:
        handle.truncate(oversize)
    root = tmp_path / "fixture"
    (root / "logs").mkdir(parents=True)
    hardlink = root / "logs" / "hard.log"
    os.link(external, hardlink)

    applied = guard.recover_postboot_capacity(root, apply=True)

    # 外部檔與 hardlink 內容長度都不變
    assert external.stat().st_size == oversize
    assert hardlink.stat().st_size == oversize
    assert applied["reclaimed_bytes"] == 0
    assert any(
        item.get("skip_reason") == "hardlink-nlink>1"
        for item in applied["operator_review"]
    )


def test_postboot_cli_requires_recovery_root(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["guard", "postboot-recover"])
    try:
        guard.main()
    except SystemExit as exc:
        assert exc.code != 0 or isinstance(exc.code, str)
    else:  # pragma: no cover
        raise AssertionError("缺 --recovery-root 應 SystemExit")
