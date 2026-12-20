"""原full→full模型固定檔投影：真cfg／pin配合原完整plan，無正式副作用。"""
from pathlib import Path
import json
import plistlib
import pytest
import test_p1_07_pubguard_controller as original
from scripts import pantheon_content_runtime_promotion as promotion
from scripts.agy_seo_copy_pipeline import load_model_route_config


@pytest.mark.parametrize("fault", [None, "same", "reverse", "reviewer", "old_pin", "target_pin", "writer_override", "transport"])
def test_full_plan_rebinds_only_verified_api_model_pins(fault):
    case = original.PublisherGuardControllerUnit()
    case.setUp()
    try:
        case._mixed_previous_full_target_fixture(current_full=True)
        before_writer = "gemini-3.5-flash" if fault in {"same", "reverse"} else "gemini-3.5-flash-lite"
        after_writer = "gemini-3.5-flash-lite" if fault == "reverse" else "gemini-3.5-flash"
        reviewer = "gemini-3.1-flash-lite"
        def route(actor, name, writer, review):
            payload = {"schema_version": 1, "routes": {"writer": [writer], "reviewer": [review]}}
            source = actor / "config/agy_gemini_model_routes.v1.json"
            source.write_text(json.dumps(payload) + "\n")
            config = load_model_route_config(source)
            directory = case.root / name
            directory.mkdir()
            pin = directory / ("model-route-config-" + config.digest + ".json")
            case.write_private(pin, source.read_bytes())
            return pin, config
        old_pin, old_cfg = route(case.old_actor, "previous-pin", before_writer, reviewer)
        new_pin, new_cfg = route(case.actor, "target-pin", after_writer, "gemini-3.1-pro" if fault == "reviewer" else reviewer)
        for label in promotion.runtime_manifest.SERVICE_LABELS:
            for path, pin, cfg in ((case.launch / (label + ".plist"), old_pin, old_cfg), (case.stage / (label + ".plist"), new_pin, new_cfg)):
                payload = plistlib.loads(path.read_bytes())
                env = payload["EnvironmentVariables"]
                if label == promotion.PUBGUARD_LABELS[1]:
                    continue
                env["AGY_GEMINI_MODEL_ROUTE_CONFIG"] = str(pin)
                env["AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST"] = cfg.digest
                if label not in promotion.PUBGUARD_LABELS:
                    env["AGY_WRITER_MODEL"] = cfg.routes["writer"][0]
                if label not in promotion.PUBGUARD_LABELS:
                    env["AGY_REVIEWER_MODEL"] = cfg.routes["reviewer"][0]
                case.write_private(path, plistlib.dumps(payload))
        producer = "com.pantheon.agy-gemini-new"
        path = (case.launch if fault == "old_pin" else case.stage) / (producer + ".plist")
        payload = plistlib.loads(path.read_bytes())
        env = payload["EnvironmentVariables"]
        if fault == "old_pin": env["AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST"] = "a" * 64
        elif fault == "target_pin": env["AGY_GEMINI_MODEL_ROUTE_CONFIG"] = str(old_pin)
        elif fault == "writer_override": env["AGY_WRITER_MODEL"] = before_writer
        elif fault == "transport": env["AGY_GEMINI_V4_BROKER"] = "1"
        case.write_private(path, plistlib.dumps(payload))
        if fault not in {None, "same", "reverse"}:
            with pytest.raises((promotion.PromotionError, promotion.runtime_manifest.RuntimeManifestError, ValueError)):
                promotion.plan_publisher_guard(case.request, runner=case.runner)
            assert not case.runner.mutations()
            assert not case.request.transaction_root.exists()
            return
        result = promotion.plan_publisher_guard(case.request, runner=case.runner)
        assert result["status"] == "PLANNED" and not case.runner.mutations()
        if fault in {None, "reverse"}:
            case.prepare()
            assert case.apply()["status"] == "HEALTHY"
            changes = list(case.runner.mutations())
            assert case.recover()["status"] == "HEALTHY"
            assert case.runner.mutations() == changes
            case.assert_released()
    finally:
        case.doCleanups()
