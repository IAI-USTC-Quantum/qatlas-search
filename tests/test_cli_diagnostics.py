"""Offline search result provenance and failure contracts for paper retrieval."""
import json
from unittest.mock import Mock

import pytest
import requests

from qatlas_search import cli
from qatlas_search.config import Settings
from qatlas_search.engine import SearchOutcome
from qatlas_search.models import Paper


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('unexpected network request')

    monkeypatch.setattr(requests.sessions.Session, 'request', forbidden)
    monkeypatch.setattr(cli, 'get_settings', lambda: Settings(default_tools='arxiv'))


@pytest.mark.parametrize('mode', ['direct', 'server'])
@pytest.mark.parametrize('has_results,errors,expected', [
    (False, {}, 0),
    (False, {'arxiv': 'timeout'}, 1),
    (True, {}, 0),
    (True, {'arxiv': 'timeout'}, 0),
])
@pytest.mark.parametrize('json_output', [False, True])
def test_search_empty_success_and_failure(mode, has_results, errors, expected,
                                          json_output, monkeypatch, capsys):
    papers = [Paper(title='Quantum test', source='crossref')] if has_results else []
    flags = ['quantum']
    if json_output:
        flags.append('--json')
    if mode == 'direct':
        flags.append('--direct')
        monkeypatch.setattr(cli, 'select_backends', lambda *a, **kw: [Mock()])
        monkeypatch.setattr(cli, 'run_direct', lambda *a, **kw: SearchOutcome(
            papers=papers, errors=errors, per_backend_counts={'arxiv': 0},
            reinject_counts={'crossref': len(papers)}))
    else:
        monkeypatch.setattr(cli, '_resolve_server', lambda *a, **kw: ('https://example.test', 'fake'))
        response = Mock(status_code=200)
        response.json.return_value = {
            'results': [{'paper_id': 'qa_fixture', 'hit': p.model_dump()} for p in papers],
            'errors': errors,
        }
        monkeypatch.setattr(cli, '_server_post', lambda *a, **kw: response)
    assert cli.main(flags) == expected
    captured = capsys.readouterr()
    if errors:
        assert 'arxiv' in captured.err
    if json_output:
        data = json.loads(captured.out)
        assert data['errors'] == errors
        if mode == 'direct':
            assert data['per_backend_counts'] == {'arxiv': 0}
            assert data['reinject_counts'] == {'crossref': len(papers)}


def test_direct_json_preserves_abstract_and_source_rank(monkeypatch, capsys):
    paper = Paper(title='Quantum test', abstract='A useful primitive.', source='arxiv',
                  arxiv_id='1010.4458', raw_rank=2, raw_score=0.7)
    monkeypatch.setattr(cli, 'select_backends', lambda *a, **kw: [Mock()])
    monkeypatch.setattr(cli, 'run_direct', lambda *a, **kw: SearchOutcome(papers=[paper]))
    assert cli.main(['--direct', 'quantum', '--json']) == 0
    hit = json.loads(capsys.readouterr().out)['results'][0]
    assert hit['abstract'] == paper.abstract
    assert hit['raw_rank'] == 2
    assert hit['raw_score'] == 0.7
    assert hit['arxiv_id'] == '1010.4458'
    assert 'paper_id' not in hit  # direct search cannot mint a registry identity


def test_server_human_keeps_registry_id_with_external_url(monkeypatch, capsys):
    monkeypatch.setattr(cli, '_resolve_server', lambda *a, **kw: ('https://example.test', 'fake'))
    response = Mock(status_code=200)
    response.json.return_value = {'results': [
        {'paper_id': 'qa_first', 'hit': {'title': 'First', 'url': 'https://arxiv.org/abs/1010.4458'}},
        {'paper_id': 'qa_second', 'hit': {'title': 'Second'}},
    ]}
    monkeypatch.setattr(cli, '_server_post', lambda *a, **kw: response)
    assert cli.main(['quantum', '--top', '1']) == 0
    out = capsys.readouterr().out
    assert 'qatlas_id=qa_first' in out
    assert 'https://arxiv.org/abs/1010.4458' in out
    assert 'qa_second' not in out


def test_server_unanchored_candidates_keep_success_exit(monkeypatch, capsys):
    monkeypatch.setattr(cli, '_resolve_server', lambda *a, **kw: ('https://example.test', 'fake'))
    body = {'results': [], 'candidates': [{'title': 'Unanchored paper'}],
            'errors': {'catalog': 'unavailable'}}
    response = Mock(status_code=200)
    response.json.return_value = body
    monkeypatch.setattr(cli, '_server_post', lambda *a, **kw: response)
    assert cli.main(['quantum', '--json']) == 0
    assert json.loads(capsys.readouterr().out) == body
