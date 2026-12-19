"""Executable form of the app's API/file-handling contracts.

Each test here replaces a sentence that used to live in CLAUDE.md; if a test
fails, the documented behaviour is broken.
"""
import os
import re

import pytest

from services import llm_service


def _upload(client, name, data):
    from io import BytesIO
    return client.post('/upload', data={'file': (BytesIO(data), name)},
                       content_type='multipart/form-data')


def _api_calls(app):
    """One (method, url) per /api/ rule, path parameters filled with a placeholder."""
    calls = []
    for rule in app.url_map.iter_rules():
        url = re.sub(r'<[^>]+>', 'probe', str(rule))
        if not url.startswith('/api/'):
            continue
        for method in sorted(rule.methods - {'HEAD', 'OPTIONS'}):
            calls.append((method, url))
    return calls


def test_every_api_route_answers_json(client):
    """All /api/ endpoints reply with a JSON object for any outcome (raw CSV excepted)."""
    calls = _api_calls(client.application)
    assert len(calls) >= 25
    for method, url in calls:
        if url == '/api/csv/raw':
            continue
        resp = client.open(url, method=method, json={})
        assert resp.content_type.startswith('application/json'), (method, url, resp.content_type)
        body = resp.get_json()
        assert isinstance(body, dict), (method, url, body)
        if resp.status_code >= 400:
            assert 'error' in body, (method, url, body)


@pytest.mark.parametrize('url', ['/api/chat', '/api/dashboards', '/api/collab/create',
                                 '/api/pii/redact', '/api/builder/data'])
def test_non_json_body_is_answered_with_json(client, url):
    """A non-JSON body on a JSON endpoint still gets JSON, never an HTML 415."""
    resp = client.post(url, data='question=hi', content_type='text/plain')
    assert resp.content_type.startswith('application/json'), (url, resp.content_type)
    assert isinstance(resp.get_json(), dict), url


def test_missing_json_fields_are_400(client):
    for url in ('/api/chat', '/api/dashboards'):
        resp = client.post(url, data='question=hi', content_type='text/plain')
        assert resp.status_code == 400, url
        assert 'error' in resp.get_json()


def test_raw_csv_endpoint_is_the_only_non_json_api(client):
    assert client.get('/api/csv/raw').status_code == 404
    _upload(client, 'c.csv', b'a,b\n1,2\n')
    resp = client.get('/api/csv/raw')
    assert resp.status_code == 200
    assert resp.content_type.startswith('text/csv')


def test_new_upload_deletes_previous_session_file(client):
    folder = client.application.config['UPLOAD_FOLDER']
    assert _upload(client, 'one.csv', b'a,b\n1,2\n').status_code == 200
    first = os.listdir(folder)
    assert len(first) == 1
    assert _upload(client, 'two.csv', b'a,b\n1,2\n').status_code == 200
    remaining = os.listdir(folder)
    assert len(remaining) == 1
    assert remaining[0] != first[0]


def test_session_path_in_sibling_of_upload_folder_is_rejected(client, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + '_evil')
    outside.mkdir()
    (outside / 'x.csv').write_text('a,b\n1,2\n')
    with client.session_transaction() as sess:
        sess['upload_path'] = str(outside / 'x.csv')
    assert client.get('/api/data').status_code == 404


def test_symlink_pointing_outside_upload_folder_is_rejected(client, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + '_link_target')
    outside.mkdir()
    target = outside / 'x.csv'
    target.write_text('a,b\n1,2\n')
    link = tmp_path / 'link.csv'
    link.symlink_to(target)
    with client.session_transaction() as sess:
        sess['upload_path'] = str(link)
    assert client.get('/api/data').status_code == 404


def test_preview_endpoints_cap_at_max_preview_rows(client):
    rows = ''.join(f'{i},{i}\n' for i in range(600))
    assert _upload(client, 'big.csv', ('a,b\n' + rows).encode()).status_code == 200
    data = client.get('/api/data?per_page=1').get_json()
    assert data['total_rows'] == client.application.config['MAX_PREVIEW_ROWS'] == 500


def test_chat_dataframe_capped_at_max_chat_rows(client, monkeypatch):
    rows = ''.join(f'{i},{i}\n' for i in range(2500))
    assert _upload(client, 'chat.csv', ('a,b\n' + rows).encode()).status_code == 200
    seen = {}

    def fake_chat(**kwargs):
        seen['rows'] = len(kwargs['df'])
        return {'answer': 'ok'}

    monkeypatch.setattr(llm_service, 'chat_with_data', fake_chat)
    resp = client.post('/api/chat', json={'question': 'how many rows?'})
    assert resp.status_code == 200
    assert seen['rows'] == client.application.config['MAX_CHAT_ROWS'] == 2000
