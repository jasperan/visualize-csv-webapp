import time
from io import BytesIO

import pandas as pd

from services import collab_service, csv_service, llm_service


def _upload(client, name, data):
    return client.post('/upload', data={'file': (BytesIO(data), name)},
                       content_type='multipart/form-data')


def test_upload_non_ascii_tsv_keeps_tab_separator(client):
    resp = _upload(client, '数据.tsv', b'a\tb\n1\t2\n3\t4\n')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['columns'] == 2
    assert body['filename'].endswith('.tsv')


def test_upload_unparseable_file_rejected_and_session_untouched(uploaded_client):
    before = uploaded_client.get('/api/data').get_json()
    resp = _upload(uploaded_client, 'bad.csv', b'')
    assert resp.status_code == 400
    after = uploaded_client.get('/api/data')
    assert after.status_code == 200
    assert after.get_json()['columns'] == before['columns']


def test_async_insights_include_plugin_hooks(client):
    _upload(client, 'c.csv', b'k,v\nx,1\nx,2\nx,3\n')
    client.post('/api/analysis/start')
    for _ in range(50):
        st = client.get('/api/analysis/status').get_json()
        if st.get('insights', {}).get('status') in ('done', 'error'):
            break
        time.sleep(0.1)
    titles = [i['title'] for i in st['insights']['result']]
    assert 'Constant column: k' in titles


def test_dashboard_id_is_sanitized_and_retrievable(client):
    resp = client.post('/api/dashboards', json={'name': 'd', 'id': 'a b/c'})
    assert resp.status_code == 200
    dash_id = resp.get_json()['id']
    assert client.get(f'/api/dashboards/{dash_id}').status_code == 200
    client.delete(f'/api/dashboards/{dash_id}')


def test_dashboard_non_string_id_is_400(client):
    assert client.post('/api/dashboards', json={'name': 'd', 'id': 5}).status_code == 400


def test_pii_redact_rejects_malformed_columns(uploaded_client):
    resp = uploaded_client.post('/api/pii/redact', json={'columns': ['name']})
    assert resp.status_code == 400


def test_builder_mean_of_text_column_is_400(uploaded_client):
    resp = uploaded_client.post('/api/builder/data',
                                json={'x': 'department', 'y': 'name', 'agg': 'mean'})
    assert resp.status_code == 400


def test_stats_for_all_empty_numeric_column_are_valid_json(client):
    _upload(client, 'e.csv', b'a,b\n1,\n2,\n')
    resp = client.get('/api/stats')
    assert resp.status_code == 200
    assert b'NaN' not in resp.data
    assert resp.get_json()['stats']['b']['min'] is None


def test_collab_unknown_room_join_uses_requested_id():
    rid = collab_service.create_room('x', room_id='shared1')
    assert rid == 'shared1' and collab_service.room_exists('shared1')
    assert collab_service.create_room('y', room_id='shared1') == 'shared1'
    collab_service.join_room('shared1', 's1', 'n')
    assert collab_service.is_member('shared1', 's1')
    assert not collab_service.is_member('shared1', 'other')
    collab_service.leave_all('s1')


def test_safe_exec_allows_astype():
    df = pd.DataFrame({'x': ['1', '2']})
    out = llm_service._safe_exec("result = df['x'].astype(int).sum()", df)
    assert out['result'] == 3
    assert 'error' in llm_service._safe_exec("result = type(df)", df)


def test_safe_exec_runs_in_isolated_process_and_returns_tables():
    df = pd.DataFrame({'city': ['a', 'b', 'a'], 'revenue': [10, 20, 5]})
    out = llm_service._safe_exec("result = df.groupby('city')['revenue'].sum().reset_index()", df)
    assert out['result'].columns.tolist() == ['city', 'revenue']
    assert out['result']['revenue'].tolist() == [15, 20]
    out = llm_service._safe_exec("result = df['revenue'] * 2", df)
    assert out['result'].tolist() == [20, 40, 10]
    assert llm_service._safe_exec("x = 1", df) == {'result': None}


def test_safe_exec_cannot_run_os_commands_or_touch_files(tmp_path, monkeypatch):
    monkeypatch.setenv('CSVVIZ_TEST_SECRET', 'hunter2')
    df = pd.DataFrame({'x': [1]})
    marker = tmp_path / 'pwned.txt'
    payloads = [
        f'result = pd.compat.os.system("id > {marker}")',
        f'result = pd.io.common.os.system("id > {marker}")',
        f'result = df.query(\'@pd.io.common.os.system("id > {marker}") == 0\')',
        f'result = df.to_pickle("{marker}")',
        'result = pd.read_table("/etc/passwd")',
    ]
    for code in payloads:
        out = llm_service._safe_exec(code, df)
        assert 'error' in out, code
    assert not marker.exists()
    out = llm_service._safe_exec('result = dict(pd.io.common.os.environ)', df)
    assert 'CSVVIZ_TEST_SECRET' not in str(out)


def test_safe_exec_times_out(monkeypatch):
    monkeypatch.setattr(llm_service, '_EXEC_TIMEOUT_SECONDS', 2)
    out = llm_service._safe_exec('while True:\n    pass', pd.DataFrame({'x': [1]}))
    assert out == {'error': 'Code execution timed out'}


def test_dashboard_id_emptied_by_sanitizing_gets_fresh_id(client):
    for bad in ('../..', '数据'):
        resp = client.post('/api/dashboards', json={'name': 'd', 'id': bad})
        assert resp.status_code == 200
        dash_id = resp.get_json()['id']
        assert dash_id
        assert client.get(f'/api/dashboards/{dash_id}').status_code == 200
        client.delete(f'/api/dashboards/{dash_id}')
