"""固定清單的新稿准入與原件關聯；狀態仍由既有 run registry 擁有。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from scripts import agy_seo_copy_pipeline as pipeline


CONFIG_PATH = Path("config/agy_create_redraft_20261206.json")
RUN_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
HASH_PATTERN = re.compile(r"[0-9a-f]{64}")


def _validate_campaign(campaign: object) -> dict:
    if (type(campaign) is not dict or set(campaign) != {
        "schema_version", "campaign_id", "catalog_sha256", "ready_sha256", "ready", "held",
    } or type(campaign["schema_version"]) is not int or campaign["schema_version"] != 1
            or campaign["campaign_id"] != "create-redraft-20261206"):
        raise ValueError("重新創作設定形狀不符")
    for key in ("catalog_sha256", "ready_sha256"):
        if type(campaign[key]) is not str or HASH_PATTERN.fullmatch(campaign[key]) is None:
            raise ValueError("重新創作來源摘要不合法")
    ids: set[str] = set()
    for key in ("ready", "held"):
        if type(campaign[key]) is not list:
            raise ValueError("重新創作清單必須是陣列")
        for item in campaign[key]:
            if type(item) is not dict or set(item) != {"article_id", "previous_run_id"}:
                raise ValueError("重新創作清單欄位不符")
            article_id, previous = item["article_id"], item["previous_run_id"]
            if (type(article_id) is not str or not article_id or article_id.strip() != article_id
                    or any(ord(char) < 32 for char in article_id) or article_id in ids):
                raise ValueError("重新創作文章身份重複或不合法")
            if type(previous) is not str or RUN_PATTERN.fullmatch(previous) is None:
                raise ValueError("重新創作前任 run 身份不合法")
            ids.add(article_id)
    return campaign


def load_campaign(repo_root: Path) -> dict | None:
    path = repo_root / CONFIG_PATH
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError("重新創作設定不是普通檔案")
    return _validate_campaign(json.loads(path.read_bytes()))


def campaign_digest(campaign: dict) -> str:
    encoded = json.dumps(_validate_campaign(campaign), ensure_ascii=False,
                         sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def new_run_id(campaign: dict, article_id: str) -> str:
    identity = {"campaign_sha256": campaign_digest(campaign), "article_id": article_id}
    digest = hashlib.sha256(pipeline.compact_json_bytes(identity)).hexdigest()
    return f"redraft-new-v1-{digest[:24]}"


def retired_run_ids(campaign: dict) -> set[str]:
    _validate_campaign(campaign)
    return {item["previous_run_id"] for key in ("ready", "held") for item in campaign[key]}


def _registry(queue_root: Path) -> list[dict]:
    """只讀身份；不得使用會回填舊 registry 的相容性入口。"""
    from scripts import agy_gemini_coordinator as coordinator

    states = []
    for path in sorted((queue_root / "runs").glob("*.json")):
        if path.is_symlink() or not path.is_file():
            raise ValueError("重新創作 registry 不是普通檔案")
        state = json.loads(path.read_bytes())
        if (type(state) is not dict or type(state.get("run_id")) is not str
                or RUN_PATTERN.fullmatch(state["run_id"]) is None
                or path != coordinator._state_path(state["run_id"], queue_root)):
            raise ValueError("重新創作 registry 身份不符")
        if state.get("status") != "reserved":
            if state.get("identity_envelope") is None:
                terminal = state.get("dangling_active_terminalization")
                if (state.get("status") != "failed"
                        or state.get("error_type") != "DanglingActiveRunTerminalized"
                        or type(terminal) is not dict):
                    raise ValueError("重新創作遇未封定的歷史身份")
                proof = coordinator.read_dangling_active_terminalization(
                    queue_root, expected_run_id=state["run_id"],
                    expected_run_dir=Path(state["run_dir"]),
                    expected_registry_digest=str(terminal.get("before_digest") or ""),
                    reason=str(terminal.get("reason") or ""),
                )
                if proof["status"] != "already_terminalized":
                    raise ValueError("重新創作歷史終態證據未閉合")
                # 已封定且無可回復身份的 failed run 不參與新題選擇；原件保持。
                continue
            coordinator._validate_identity_envelope(state.get("identity_envelope"))
        states.append(state)
    return states


def _previous(queue_root: Path, item: dict) -> tuple[dict, str]:
    from scripts import agy_gemini_coordinator as coordinator

    previous = item["previous_run_id"]
    path = coordinator._state_path(previous, queue_root)
    if path.is_symlink() or not path.is_file():
        raise ValueError("重新創作前任 registry 遺失")
    raw = path.read_bytes()
    state = json.loads(raw)
    if (type(state) is not dict or state.get("run_id") != previous
            or state.get("status") not in {"failed", "complete"}):
        raise ValueError("重新創作前任不是指定終態")
    envelope = coordinator._validate_identity_envelope(state.get("identity_envelope"))
    if (envelope["mode"] != "create" or envelope["lane"] != "new"
            or item["article_id"] not in envelope["article_ids"]
            or state.get("mode", "create") != "create" or state.get("lane", "new") != "new"):
        raise ValueError("重新創作前任文章身份不符")
    value = state.get("run_dir")
    if type(value) is not str or not Path(value).is_absolute() or Path(value).resolve() != Path(value):
        raise ValueError("重新創作前任目錄不合法")
    old_dir = Path(value)
    if (old_dir / "brief.json").is_file():
        old_brief = coordinator._brief(old_dir)
        if (old_brief["run_id"] != previous
                or coordinator._identity_envelope_from_brief(old_brief) != envelope):
            raise ValueError("重新創作前任 brief 身份不符")
    else:
        terminal = state.get("dangling_active_terminalization")
        if type(terminal) is not dict:
            raise ValueError("重新創作缺舊 brief 且無原終態收據")
        result = coordinator.read_dangling_active_terminalization(
            queue_root, expected_run_id=previous, expected_run_dir=old_dir,
            expected_registry_digest=str(terminal.get("before_digest") or ""),
            reason=str(terminal.get("reason") or ""),
        )
        if result["status"] != "already_terminalized":
            raise ValueError("重新創作缺舊 brief 的原終態證據不完整")
    if path.read_bytes() != raw:
        raise ValueError("重新創作前任 registry 查證期間變動")
    return state, hashlib.sha256(raw).hexdigest()


def validate_lineage(repo_root, queue_root, state, brief, *, _registry_snapshot=None) -> dict | None:
    from scripts import agy_gemini_coordinator as coordinator

    if type(state) is not dict or type(brief) is not dict:
        raise ValueError("重新創作 state 或 brief 形狀不符")
    campaign = load_campaign(repo_root)
    marked = ("create_redraft" in state or "create_redraft" in brief
              or any(str(value).startswith("redraft-new-v1-")
                     for value in (state.get("run_id"), brief.get("run_id"))))
    if campaign is None:
        if marked:
            raise ValueError("重新創作候選缺固定設定")
        return None
    entries = {item["article_id"]: item for key in ("ready", "held") for item in campaign[key]}
    ids = coordinator._identity_article_ids_from_brief(brief)
    state_envelope = state.get("identity_envelope", {})
    if type(state_envelope) is not dict or type(state_envelope.get("article_ids", [])) is not list:
        raise ValueError("重新創作 state 身份形狀不符")
    state_ids = state_envelope.get("article_ids", [])
    if not marked and not set(ids + state_ids).intersection(entries):
        return None
    ready = {item["article_id"]: item for item in campaign["ready"]}
    if len(ids) != 1 or ids[0] not in ready:
        raise ValueError("重新創作候選必須是 ready 單題")
    article_id = ids[0]
    run_id = new_run_id(campaign, article_id)
    envelope = coordinator._build_identity_envelope("create", "new", [article_id])
    if (state.get("run_id") != run_id or brief.get("run_id") != run_id
            or coordinator._identity_envelope_from_brief(brief) != envelope
            or coordinator._validate_identity_envelope(state.get("identity_envelope")) != envelope
            or state.get("mode", "create") != "create" or state.get("lane", "new") != "new"):
        raise ValueError("重新創作候選 run 或文章身份不符")
    _, previous_hash = _previous(queue_root, ready[article_id])
    expected = {
        "campaign_id": campaign["campaign_id"], "article_id": article_id,
        "previous_run_id": ready[article_id]["previous_run_id"],
        "campaign_sha256": campaign_digest(campaign), "previous_state_sha256": previous_hash,
    }
    if state.get("create_redraft") != expected or brief.get("create_redraft") != expected:
        raise ValueError("重新創作 lineage 或前任原件摘要不符")
    _validate_reserved_lineage(queue_root, brief, _registry_snapshot=_registry_snapshot)
    return expected


def _validate_reserved_lineage(queue_root: Path, brief: dict, *, _registry_snapshot=None) -> None:
    """沿既有啟用鎖，在目錄可見之前再次核對前任與同題登記。"""
    from scripts import agy_gemini_coordinator as coordinator

    lineage = brief.get("create_redraft")
    if type(lineage) is not dict or set(lineage) != {
        "campaign_id", "article_id", "previous_run_id", "campaign_sha256", "previous_state_sha256",
    }:
        raise ValueError("重新創作 lineage 形狀不符")
    if (lineage["campaign_id"] != "create-redraft-20261206"
            or type(lineage["campaign_sha256"]) is not str
            or HASH_PATTERN.fullmatch(lineage["campaign_sha256"]) is None
            or type(lineage["previous_run_id"]) is not str
            or RUN_PATTERN.fullmatch(lineage["previous_run_id"]) is None):
        raise ValueError("重新創作 lineage 身份不符")
    article_id = lineage["article_id"]
    envelope = coordinator._build_identity_envelope("create", "new", [article_id])
    identity = {"campaign_sha256": lineage["campaign_sha256"], "article_id": article_id}
    run_id = "redraft-new-v1-" + hashlib.sha256(pipeline.compact_json_bytes(identity)).hexdigest()[:24]
    if brief.get("run_id") != run_id or coordinator._identity_envelope_from_brief(brief) != envelope:
        raise ValueError("重新創作啟用身份不符")
    _, previous_hash = _previous(queue_root, lineage)
    if lineage["previous_state_sha256"] != previous_hash:
        raise ValueError("重新創作啟用前任原件摘要不符")
    for other in _registry(queue_root) if _registry_snapshot is None else _registry_snapshot:
        if other["run_id"] in {run_id, lineage["previous_run_id"]}:
            continue
        identity = other.get("identity_envelope", {})
        if (identity.get("mode") == "create" and article_id in identity["article_ids"]
                and (other.get("create_input", {}).get("source") or {}).get("locale", "zh-TW")
                == brief.get("source", {}).get("locale", "zh-TW")):
            raise ValueError("重新創作同題已有其他登記 run")


def _admission(repo_root: Path, queue_root: Path, brief: dict) -> None:
    """在 reservation 啟用前重讀公開等價題與其他新稿的 canonical 路徑。"""
    from scripts import agy_gemini_coordinator as coordinator

    _validate_reserved_lineage(queue_root, brief)
    article = brief["articles"][0]
    article_id = article["target"]["id"]
    rows = {row["id"]: row for row in pipeline.build_matrix_backlog(repo_root)}
    inventory = pipeline._registry_inventory(repo_root)
    if (article_id not in rows or rows[article_id] != article["matrix"]
            or pipeline._row_is_present(article["matrix"], inventory)):
        raise ValueError("重新創作題目已公開、等價或矩陣變動")
    target = article["target"]
    route = pipeline._article_route(target)
    if (target["id"] != article_id or re.fullmatch(r"/articles/[a-z]+/[a-z]+-[0-9]{4}", route) is None
            or target["serial"] != target["urlSlug"]
            or route in {record["path"] for record in inventory}
            or (repo_root / "app/web" / route.lstrip("/")).exists()):
        raise ValueError("重新創作 target 不合法或與公開路徑衝突")
    for other in _registry(queue_root):
        if other["run_id"] == brief["run_id"]:
            continue
        if other.get("status") == "reserved":
            raise ValueError("重新創作不能證明其他 reservation 路徑無衝突")
        identity = other["identity_envelope"]
        if other.get("status") != "active" or identity["mode"] != "create":
            continue
        other_brief = coordinator._brief(Path(other["run_dir"]))
        if (other_brief["run_id"] != other["run_id"]
                or coordinator._identity_envelope_from_brief(other_brief) != identity):
            raise ValueError("重新創作其他新稿身份不符")
        if any(pipeline._article_route(item["target"]) == route for item in other_brief["articles"]):
            raise ValueError("重新創作 target 與其他活動新稿路徑衝突")


def _next_brief(repo_root: Path, queue_root: Path, run_root: Path, campaign: dict) -> dict | None:
    from scripts import agy_gemini_coordinator as coordinator

    # 只供本輪未變更的預選；真正准入／啟用／發布仍走預設重讀。
    registry = _registry(queue_root)
    states = {state["run_id"]: state for state in registry}
    backlog = pipeline.build_matrix_backlog(repo_root)
    rows = {row["id"]: row for row in backlog}
    for item in campaign["ready"]:
        article_id = item["article_id"]
        run_id = new_run_id(campaign, article_id)
        if run_id in states:
            state = states[run_id]
            if state.get("status") != "reserved":
                validate_lineage(repo_root, queue_root, state, coordinator._brief(Path(state["run_dir"])),
                    _registry_snapshot=registry)
            continue
        if (run_root / run_id).exists():
            raise ValueError("重新創作固定目錄存在但缺 registry")
        # 已登記題維持封定；選下一不同題，啟用時仍由原准入重驗競態。
        if any(
            other["run_id"] not in {run_id, item["previous_run_id"]}
            and other.get("identity_envelope", {}).get("mode") == "create"
            and article_id in other["identity_envelope"]["article_ids"]
            and (other.get("create_input", {}).get("source") or {}).get("locale", "zh-TW") == "zh-TW"
            for other in states.values()
        ):
            continue
        if article_id not in rows:
            continue
        _, previous_hash = _previous(queue_root, item)
        lineage = {
            "campaign_id": campaign["campaign_id"], "article_id": article_id,
            "previous_run_id": item["previous_run_id"], "campaign_sha256": campaign_digest(campaign),
            "previous_state_sha256": previous_hash,
        }
        # 不聲稱找回舊 target；一律由現行 allocator 分配，再驗唯一性。
        target = pipeline._matrix_targets(repo_root, backlog)[article_id]
        brief = {
            "schema_version": pipeline.SCHEMA_VERSION, "run_id": run_id, "mode": "create",
            "source": {"type": "matrix", "paths": [pipeline.MATRIX_PLAN.as_posix(), pipeline.MATRIX_V2_PLAN.as_posix()]},
            "articles": [{"matrix": rows[article_id], "target": target, "policy": pipeline.compact_publication_policy()}],
            "create_redraft": lineage,
        }
        pipeline.validate_new_brief(brief)
        _admission(repo_root, queue_root, brief)
        return brief
    return None
