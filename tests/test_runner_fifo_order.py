"""同角色保留先到先服務，避免新hash讓等待中的修稿永遠插不到隊。"""
import os
import time
from pathlib import Path
import pytest
from scripts.agy_gemini_outbox import create_external_request
from scripts import agy_gemini_runner as runner

SCHEMA = {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok'], 'additionalProperties': False}


def request(queue, label, role='writer'):
    return create_external_request(queue, namespace=label, role=role,
        model='gemini-test-' + role, prompt=label, response_schema=SCHEMA)


def aged_pair(queue):
    requests = [request(queue, 'old-or-new-a'), request(queue, 'old-or-new-b')]
    older, newer = sorted(requests, key=lambda r: r['job_id'], reverse=True)
    now = time.time_ns()
    os.utime(queue / 'outbox' / (older['job_id'] + '.json'), ns=(now - 10_000_000_000, now - 10_000_000_000))
    os.utime(queue / 'outbox' / (newer['job_id'] + '.json'), ns=(now, now))
    return older, newer


@pytest.mark.parametrize('entry', ['peek', 'claim'])
def test_same_role_oldest_precedes_smaller_hash(tmp_path, entry):
    older, newer = aged_pair(tmp_path)
    before = {p.name: p.read_bytes() for p in (tmp_path / 'outbox').glob('*.json')}
    if entry == 'peek':
        assert runner._peek_next_model(tmp_path) == (older['model'], older['job_id'])
        assert {p.name: p.read_bytes() for p in (tmp_path / 'outbox').glob('*.json')} == before
    else:
        claimed = runner._claim_next(tmp_path)
        assert claimed.name == older['job_id'] + '.json'
        assert claimed.read_bytes() == before[claimed.name]
        assert (tmp_path / 'outbox' / (newer['job_id'] + '.json')).is_file()


def test_reviewer_priority_still_precedes_older_writer(tmp_path):
    older, newer = aged_pair(tmp_path)
    review = request(tmp_path, 'new-reviewer', role='reviewer')
    assert runner._peek_next_model(tmp_path) == (review['model'], review['job_id'])
    assert runner._claim_next(tmp_path).stem == review['job_id']


def test_quota_held_oldest_can_yield_without_rewriting_request(tmp_path):
    older, newer = aged_pair(tmp_path)
    excluded = frozenset({older['job_id']})
    assert runner._peek_next_model(tmp_path, exclude_job_ids=excluded) == (newer['model'], newer['job_id'])
    assert runner._claim_next(tmp_path, exclude_job_ids=excluded).stem == newer['job_id']
    assert (tmp_path / 'outbox' / (older['job_id'] + '.json')).is_file()
