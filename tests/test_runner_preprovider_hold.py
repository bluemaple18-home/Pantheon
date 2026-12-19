"""模型尚未呼叫前的quota／鎖忙只能保留待派，不得製造invalid failure。"""
import pytest
from scripts import agy_gemini_runner as runner
from scripts import agy_content_publisher as publisher
from scripts.agy_gemini_outbox import create_external_request
from tests.test_agy_gemini_runner import SCHEMA


@pytest.mark.parametrize('role', ['writer', 'reviewer'])
@pytest.mark.parametrize('reject_at', [1, 2])
def test_unattempted_dispatch_busy_preserves_original_request(tmp_path, monkeypatch, role, reject_at):
    request = create_external_request(tmp_path, namespace='private-held-job', role=role,
        model='gemini-test-' + role, prompt='原始請求', response_schema=SCHEMA)
    path = tmp_path / 'outbox' / (request['job_id'] + '.json')
    original, queued_at = path.read_bytes(), path.stat().st_mtime_ns
    calls = []
    def validate(*args):
        calls.append(args)
        if len(calls) == reject_at:
            raise publisher.LocaleQuotaFull('publisher busy; retain queued work')
    def forbidden(*args):
        pytest.fail('准入尚未通過，不得呼叫provider')
    monkeypatch.setattr(runner, '_validate_create_dispatch', validate)
    result = runner.process_once(tmp_path, generate_json=forbidden)
    assert result['status'] == 'daily_limit', result
    assert path.read_bytes() == original and path.stat().st_mtime_ns == queued_at
    assert not (tmp_path / 'failed' / path.name).exists()
    assert not (tmp_path / 'archive' / path.name).exists()
    assert not (tmp_path / 'processing' / path.name).exists()


def test_provider_stage_exception_is_not_requeued(tmp_path):
    request = create_external_request(tmp_path, namespace='attempted-job', role='writer',
        model='gemini-test-writer', prompt='只呼叫一次', response_schema=SCHEMA)
    calls = []
    def attempted(*args):
        calls.append(args)
        raise publisher.LocaleQuotaFull('exception after provider invocation')
    result = runner.process_once(tmp_path, generate_json=attempted)
    assert result['status'] == 'failed' and len(calls) == 1
    assert not (tmp_path / 'outbox' / (request['job_id'] + '.json')).exists()
    assert (tmp_path / 'failed' / (request['job_id'] + '.json')).is_file()
