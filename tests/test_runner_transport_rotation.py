"""以原 runner 重現三語交錯的 503 重試，不連外或讀正式憑證。"""
import io
import json

import pytest

from scripts import agy_gemini_allocator as allocator
from scripts import agy_gemini_runner as runner
from scripts import agy_seo_copy_pipeline as pipeline
from scripts.agy_gemini_outbox import create_external_request
from tests.test_agy_gemini_outbox import _write_production_pool

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}


@pytest.fixture
def production(tmp_path, monkeypatch):
    monkeypatch.setenv("AGY_GEMINI_DAILY_PROVIDER_ADMISSION_CAP", "1200")
    pool, credentials = _write_production_pool(tmp_path)
    state = tmp_path / "pool-state.json"
    monkeypatch.setenv("AGY_GEMINI_CREDENTIAL_POOL_FILE", str(pool))
    monkeypatch.setenv("AGY_GEMINI_CREDENTIAL_POOL_STATE_FILE", str(state))
    monkeypatch.delenv("AGY_GEMINI_V4_BROKER", raising=False)
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def read(self, size=-1):
            data = json.dumps({"candidates": [{"content": {"parts": [{"text": '{"ok":true}'}]}}]}).encode()
            return data if size < 0 else data[:size]

    def provider(request, **_kwargs):
        calls.append(request)
        if b'ja-target' in request.data:
            raise pipeline.urllib.error.HTTPError(request.full_url, 503, "unavailable", {}, io.BytesIO(b'{}'))
        return Response()

    monkeypatch.setattr(pipeline, "_single_request_urlopen", provider)
    return tmp_path / "queue", state, calls, pool, credentials


def enqueue(queue, label, attempt=0):
    return create_external_request(queue, namespace=label, role="writer", model="gemini-test-writer", prompt=label,
                                   response_schema=SCHEMA, transport_attempt=attempt)


def test_three_interleaved_locales_do_not_repeat_503_slot(production):
    queue, state, calls, *_ = production
    slots = []
    for attempt in range(3):
        enqueue(queue, f"en-{attempt}")
        assert runner.process_once(queue)["status"] == "processed"
        enqueue(queue, "ja-target", attempt)
        result = runner.process_once(queue)
        assert result["http_status"] == 503
        slots.append(result["credential_pool"]["slot_id"])
        enqueue(queue, f"ko-{attempt}")
        assert runner.process_once(queue)["status"] == "processed"
    assert len(set(slots)) == 3, slots
    assert len(calls) == 9
    assert json.loads(state.read_bytes())["daily_provider_admission_count"] == 9
    with pytest.raises(ValueError, match="bounded retry budget"):
        enqueue(queue, "ja-target", 3)


@pytest.mark.parametrize("corruption", ["missing", "wrong-request", "wrong-pool", "wrong-manifest", "wrong-slot"])
def test_invalid_retry_history_never_calls_provider_or_charges(production, corruption):
    queue, state, calls, *_ = production
    first = enqueue(queue, "ja-target")
    assert runner.process_once(queue)["http_status"] == 503
    path = queue / "failed" / f"{first['job_id']}.json"
    record = json.loads(path.read_bytes())
    if corruption == "missing":
        path.unlink()
    else:
        if corruption == "wrong-request":
            record["request_sha256"] = "f" * 64
        else:
            key = {"wrong-pool": "pool_id", "wrong-manifest": "manifest_sha256", "wrong-slot": "slot_id"}[corruption]
            record["credential_pool"][key] = "invalid"
        path.write_text(json.dumps(record))
    before = state.read_bytes()
    retry = enqueue(queue, "ja-target", 1)
    result = runner.process_once(queue)
    assert result["status"] == "failed"
    assert len(calls) == 1
    assert state.read_bytes() == before
    assert not (queue / "production-attempts" / f"{retry['job_id']}.json").exists()


@pytest.mark.parametrize("block", ["quota", "cooldown", "cap"])
def test_retry_exclusion_respects_existing_admission_blocks(production, block):
    queue, state, calls, pool, _ = production
    enqueue(queue, "ja-target")
    result = runner.process_once(queue)
    assert result["credential_pool"]["slot_id"] == "account-1"
    payload, digest = runner._read_production_pool(pool)
    for slot in ("account-2", "account-3"):
        if block == "quota":
            allocator.record_production_quota_exhausted(state, pool_id=payload["pool_id"], manifest_sha256=digest,
                slot_id=slot, model="gemini-test-writer")
        elif block == "cooldown":
            allocator.record_production_rate_limit(state, pool_id=payload["pool_id"], manifest_sha256=digest,
                slot_id=slot, cooldown_seconds=300)
    if block == "cap":
        data = json.loads(state.read_bytes())
        data["daily_provider_admission_count"] = 1200
        state.write_text(json.dumps(data))
    retry = enqueue(queue, "ja-target", 1)
    before = state.read_bytes()
    result = runner.process_once(queue)
    assert result["status"] == {"quota": "quota_blocked", "cooldown": "cooldown", "cap": "provider_admission_cap"}[block]
    assert len(calls) == 1 and state.read_bytes() == before
    assert (queue / "outbox" / f"{retry['job_id']}.json").is_file()
