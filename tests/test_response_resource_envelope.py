"""單筆wire/result/persist硬界；只用synthetic根與本地HTTP替身。"""
import io
import json
import os
from pathlib import Path
import shutil
import socket
from types import SimpleNamespace

import pytest
from scripts import agy_gemini_outbox as outbox
from scripts import agy_gemini_runner as runner
from scripts import agy_seo_copy_pipeline as pipeline
from scripts.agy_gemini_v4_broker import MAX_RESULT_BYTES, MAX_AGY_ENVELOPE_OVERHEAD_BYTES

WIRE_LIMIT = MAX_RESULT_BYTES + MAX_AGY_ENVELOPE_OVERHEAD_BYTES
SCHEMA = {"type": "object", "properties": {"data": {"type": "string"}}, "required": ["data"], "additionalProperties": False}


@pytest.fixture
def owned(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("PANTHEON_", "AGY_GEMINI_")) or key in {"GEMINI_API_KEY", "GOOGLE_API_KEY"}:
            monkeypatch.delenv(key, raising=False)
    def no_network(*args, **kwargs):
        pytest.fail("不允許真網路")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    root = tmp_path / "owned"; root.mkdir(mode=0o700)
    identity = (root.stat().st_dev, root.stat().st_ino)
    yield root
    assert (root.stat().st_dev, root.stat().st_ino) == identity
    shutil.rmtree(root)


def at_size(size, unit="x"):
    base = len(pipeline.compact_json_bytes({"data": ""}))
    cost = len(pipeline.compact_json_bytes({"data": unit})) - base
    count, tail = divmod(size - base, cost)
    value = {"data": unit * count + "x" * tail}
    assert len(pipeline.compact_json_bytes(value)) == size
    return value


def request(root):
    return outbox.create_external_request(root, namespace="response-envelope", role="reviewer",
        model="gemini-test-reviewer", prompt="公開synthetic", response_schema=SCHEMA)


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_wire_boundary_is_bounded_before_parse(owned, monkeypatch, delta):
    result = {"data": "正常"}
    wire = json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(result)}]}}]}).encode()
    wire += b" " * (WIRE_LIMIT + delta - len(wire))
    reads = []
    class LocalResponse(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)
    monkeypatch.setattr(pipeline, "_single_request_urlopen", lambda *a, **k: LocalResponse(wire))
    if delta > 0:
        # 超界必須在任何decode/parse前拒絕。
        monkeypatch.setattr(pipeline.json, "loads", lambda *a, **k: pytest.fail("超界不得parse"))
    client = pipeline.GeminiClient("synthetic-no-credential")
    if delta > 0:
        with pytest.raises(pipeline.GeminiApiFailure) as raised:
            client._single_request_http_transport("gemini-test", {})
        assert raised.value.error_code == "API_RESPONSE_INVALID"
    else:
        assert client._single_request_http_transport("gemini-test", {}) == result
    assert reads == [WIRE_LIMIT + 1]


@pytest.mark.parametrize("unit", ["x", "中", '"', "\n"])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_callback_result_boundary_precedes_schema(owned, monkeypatch, unit, delta):
    job = request(owned); value = at_size(MAX_RESULT_BYTES + delta, unit)
    calls = []; seen = []; diagnose = runner._diagnose_json_schema
    def generate(*args):
        calls.append(1); return value
    def schema(result, contract):
        seen.append(len(pipeline.compact_json_bytes(result)))
        return diagnose(result, contract)
    monkeypatch.setattr(runner, "_diagnose_json_schema", schema)
    result = runner.process_once(owned, generate_json=generate)
    assert calls == [1]
    target = owned / "inbox" / f"{job['job_id']}.json"
    if delta > 0:
        assert result["status"] == "failed" and result["error_code"] == "API_RESPONSE_INVALID"
        assert seen == [] and not target.exists()
        failure = json.loads((owned / "failed" / target.name).read_text())
        assert failure["error_code"] == "API_RESPONSE_INVALID"
        assert runner.process_once(owned, generate_json=generate) == {"status": "idle"}
        assert calls == [1]
    else:
        assert result["status"] == "processed"
        assert len(pipeline.compact_json_bytes(json.loads(target.read_text())["result"])) == MAX_RESULT_BYTES + delta


def test_normalization_growth_is_bounded_before_second_schema(owned, monkeypatch):
    job = request(owned); seen = []; diagnose = runner._diagnose_json_schema
    def schema(result, contract):
        seen.append(len(pipeline.compact_json_bytes(result))); return diagnose(result, contract)
    monkeypatch.setattr(runner, "_diagnose_json_schema", schema)
    monkeypatch.setattr(runner, "normalize_new_output_contract", lambda *args: at_size(MAX_RESULT_BYTES + 1))
    result = runner.process_once(owned, generate_json=lambda *args: {"legacy": "small"})
    assert result["status"] == "failed" and result["error_code"] == "API_RESPONSE_INVALID"
    assert len(seen) == 1 and seen[0] < MAX_RESULT_BYTES
    assert not (owned / "inbox" / f"{job['job_id']}.json").exists()


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_atomic_persist_boundary_counts_newline_and_encodes_once(owned, monkeypatch, delta):
    target = owned / "inbox" / "result.json"
    value = at_size(WIRE_LIMIT + delta - 1, "中")
    expected = outbox._json_bytes(value) + b"\n"; calls = []; encode = outbox._json_bytes
    def counted(payload):
        calls.append(1); return encode(payload)
    monkeypatch.setattr(outbox, "_json_bytes", counted)
    if delta > 0:
        with pytest.raises(ValueError, match="byte limit"):
            outbox.atomic_write_json(target, value, max_bytes=WIRE_LIMIT)
        assert not target.parent.exists()
    else:
        outbox.atomic_write_json(target, value, max_bytes=WIRE_LIMIT)
        assert target.read_bytes() == expected
        assert sorted(path.name for path in target.parent.iterdir()) == [target.name]
    assert calls == [1]


@pytest.mark.parametrize("bound", [True, False, 0, -1, 1.5, "5"])
def test_bad_bound_and_oversize_leave_old_inode_without_temp(owned, monkeypatch, bound):
    target = owned / "old.json"; target.write_bytes(b"old\n")
    previous = target.stat(); names = sorted(p.name for p in owned.iterdir())
    def no_side_effect(*a, **k):
        pytest.fail("拒絕必須在mkdir/mktemp前")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", no_side_effect)
        patch.setattr(outbox.tempfile, "NamedTemporaryFile", no_side_effect)
        with pytest.raises(ValueError):outbox.atomic_write_json(target, {"data": "x"}, max_bytes=bound)
    assert target.read_bytes() == b"old\n" and target.stat().st_ino == previous.st_ino
    assert sorted(p.name for p in owned.iterdir()) == names


def test_oversize_preserves_existing_target_before_mkdir(owned, monkeypatch):
    target = owned / "old.json"; target.write_bytes(b"old\n"); inode = target.stat().st_ino
    def forbidden(*a, **k):pytest.fail("超界不得建立目錄／temp")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", forbidden)
        patch.setattr(outbox.tempfile, "NamedTemporaryFile", forbidden)
        with pytest.raises(ValueError, match="byte limit"):
            outbox.atomic_write_json(target, {"data": "more than limit"}, max_bytes=1)
    assert target.read_bytes() == b"old\n" and target.stat().st_ino == inode
    assert [p.name for p in owned.iterdir()] == [target.name]


def test_runner_record_overhead_has_its_own_terminal_limit(owned, monkeypatch):
    job = request(owned); target = owned / "inbox" / f"{job['job_id']}.json"
    target.parent.mkdir(); target.write_bytes(b"old\n"); inode = target.stat().st_ino
    monkeypatch.setattr(runner, "datetime", SimpleNamespace(now=lambda:SimpleNamespace(astimezone=lambda:SimpleNamespace(isoformat=lambda **k:"X"*(MAX_AGY_ENVELOPE_OVERHEAD_BYTES+1)))))
    calls = []
    def generate(*args):calls.append(1); return at_size(MAX_RESULT_BYTES)
    result = runner.process_once(owned, generate_json=generate)
    assert result["status"] == "failed" and result["error_code"] == "API_RESPONSE_INVALID"
    assert calls == [1] and target.read_bytes() == b"old\n" and target.stat().st_ino == inode
    assert sorted(p.name for p in target.parent.iterdir()) == [target.name]


def test_unserializable_callback_keeps_original_failure_family(owned):
    outbox.create_external_request(owned, namespace="unserializable-envelope", role="reviewer",
        model="gemini-test-reviewer", prompt="公開synthetic", response_schema={"type": "object"})
    result = runner.process_once(owned, generate_json=lambda *args: {"data": object()})
    assert result["status"] == "failed" and result["error_type"] == "V4BrokerFailure"


def test_writer_default_and_small_callback_remain_supported(owned):
    target = owned / "default.json"; outbox.atomic_write_json(target, {"繁中": "正常"})
    assert json.loads(target.read_text()) == {"繁中": "正常"}
    request(owned)
    assert runner.process_once(owned, generate_json=lambda *args: {"data": "正常"})["status"] == "processed"


def test_production_api_result_overflow_is_terminal_without_slot_rotation(owned, monkeypatch):
    from test_agy_gemini_outbox import _write_production_pool
    manifest, credentials = _write_production_pool(owned)
    queue = owned / "queue"; job = request(queue); calls = []; reads = []
    wire = json.dumps({"candidates": [{"content": {"parts": [{"text": pipeline.compact_json_bytes(at_size(MAX_RESULT_BYTES+1)).decode()}]}}]}).encode()
    assert len(wire) <= WIRE_LIMIT
    class Response(io.BytesIO):
        def read(self, size=-1):reads.append(size); return super().read(size)
    def local_http(*args, **kwargs):calls.append(1); return Response(wire)
    monkeypatch.setattr(pipeline, "_single_request_urlopen", local_http)
    monkeypatch.setenv("AGY_GEMINI_CREDENTIAL_POOL_FILE", str(manifest))
    state = owned / "allocator-state.json"
    monkeypatch.setenv("AGY_GEMINI_CREDENTIAL_POOL_STATE_FILE", str(state))
    monkeypatch.setenv("AGY_GEMINI_DAILY_PROVIDER_ADMISSION_CAP", "1200")
    result = runner.process_once(queue)
    assert result["status"] == "failed" and result["error_code"] == "API_RESPONSE_INVALID"
    assert calls == [1] and reads == [WIRE_LIMIT+1]
    assert json.loads(state.read_text())["last_ordinal"] == 1
    failure = queue / "failed" / f"{job['job_id']}.json"
    assert all(secret not in failure.read_text() for secret in credentials.values())
    assert not (queue / "inbox" / failure.name).exists()
    assert runner.process_once(queue) == {"status": "idle"}
    assert calls == [1]


@pytest.mark.parametrize("role", ["writer", "reviewer"])
def test_oversize_failure_consumer_does_not_enqueue_retry(owned, role):
    client = outbox.OutboxGeminiClient(owned, namespace="response-overflow-terminal")
    with pytest.raises(outbox.ExternalJobPending):
        client.generate_json(role, "公開synthetic terminal", SCHEMA)
    calls = []
    def generate(*args):calls.append(1); return at_size(MAX_RESULT_BYTES+1)
    result = runner.process_once(owned, generate_json=generate)
    assert result["status"] == "failed" and result["error_code"] == "API_RESPONSE_INVALID"
    before = sorted(p.name for p in (owned/"outbox").glob("*.json"))
    with pytest.raises(outbox.ExternalJobFailed) as failed:
        client.generate_json(role, "公開synthetic terminal", SCHEMA)
    assert failed.value.error_code == "API_RESPONSE_INVALID"
    assert sorted(p.name for p in (owned/"outbox").glob("*.json")) == before
    assert len(list((owned/"archive").glob("*.json"))) == 1 and calls == [1]
