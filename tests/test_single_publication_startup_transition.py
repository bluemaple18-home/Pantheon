"""原full→full控制器只允許Publisher移除舊批次偏好。"""
from pathlib import Path
import plistlib
import pytest
import test_p1_07_pubguard_controller as original
from scripts import pantheon_content_runtime_promotion as promotion


@pytest.mark.parametrize("fault", [None, "reverse", "publisher_interval", "publisher_start", "producer_start", "guard_start"])
def test_original_full_plan_allows_only_removing_publisher_batch_preference(fault):
    case = original.PublisherGuardControllerUnit()
    case.setUp()
    try:
        case._mixed_previous_full_target_fixture(current_full=True)
        publisher = promotion.PUBGUARD_LABELS[0]
        old_path = case.launch / (publisher + ".plist")
        staged = next(path for path in case.plists if path.stem == publisher)
        def change(path, *, remove=False, **fields):
            value = plistlib.loads(path.read_bytes())
            if remove:
                args = value["ProgramArguments"]
                index = args.index("--prefer-new-batch-size")
                del args[index:index + 2]
            value.update(fields)
            path.write_bytes(plistlib.dumps(value))
            path.chmod(0o600)
        change(old_path if fault == "reverse" else staged, remove=True)
        if fault == "publisher_interval": change(old_path, StartInterval=61)
        elif fault == "publisher_start": change(old_path, RunAtLoad=False)
        elif fault == "producer_start": change(case.launch / "com.pantheon.agy-gemini-coordinator.plist", RunAtLoad=False)
        elif fault == "guard_start": change(case.launch / (promotion.PUBGUARD_LABELS[1] + ".plist"), RunAtLoad=False)
        if fault is None:
            result = promotion.plan_publisher_guard(case.request, runner=case.runner)
            semantics = result["plan"]["startup_semantics"]
            assert semantics[publisher]["previous"]["prefer_new_batch_size"] == "2"
            assert semantics[publisher]["target"]["prefer_new_batch_size"] is None
            assert all(item["previous"] == item["target"] for label, item in semantics.items() if label != publisher)
        else:
            with pytest.raises(promotion.PromotionError):
                promotion.plan_publisher_guard(case.request, runner=case.runner)
        assert not case.runner.mutations()
        assert not case.request.transaction_root.exists()
        if fault is None:
            case.prepare()
            assert case.apply()["status"] == "HEALTHY"
            mutations = list(case.runner.mutations())
            assert case.recover()["status"] == "HEALTHY"
            assert case.runner.mutations() == mutations
            case.assert_released()
    finally:
        case.doCleanups()
