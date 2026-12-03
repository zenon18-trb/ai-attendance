import base64
from datetime import datetime
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient
import app

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app, 'verify_access_token', lambda token: {'sub': token})
    monkeypatch.setattr(app, 'ensure_organization', lambda user: user)
    monkeypatch.setattr(app, 'get_organization_settings', lambda org: {})
    monkeypatch.setattr(app, 'supabase_list_people', lambda org: [{'id':'p1','name':"O'NEIL <script>",'employee_id':'E1','department':'Engineering','role':'Developer'}])
    monkeypatch.setattr(app, 'list_all_attendance', lambda org: [
        {'id':str(i),'person_name':"O'NEIL <script>",'status':'Present','confidence':0,'captured_at':datetime.now().date().isoformat()+'T09:00:00'} for i in range(20)
    ])
    app.last_mark_timestamps.clear()
    return TestClient(app.app)

HEADERS = {'Authorization':'Bearer org-one'}

def test_public_shell_and_auth_boundary(client):
    assert client.get('/').status_code == 200
    assert client.get('/static/avatar.svg').status_code == 200
    for url in ['/api/persons','/api/attendance','/api/settings','/api/analytics','/api/attendance/export']:
        assert client.get(url).status_code == 401

def test_pagination_date_department_status(client):
    result = client.get('/api/attendance', params={'limit':15,'offset':15,'date_filter':datetime.now().date().isoformat(),'department':'Engineering','status':'On Time'}, headers=HEADERS).json()
    assert result['total'] == 20
    assert len(result['records']) == 5
    assert result['records'][0]['confidence'] == 0

def test_analytics_counts_people_not_scans(client):
    summary = client.get('/api/analytics', headers=HEADERS).json()['summary']
    assert summary['onTimeRate'] == 100
    assert summary['presentToday'] == 1
    assert summary['onTimeToday'] == 1

def test_export_authenticated(client):
    response = client.get('/api/attendance/export', headers=HEADERS)
    assert response.status_code == 200
    assert len(response.text.splitlines()) == 21
    assert 'Engineering' in response.text
    assert app.csv_safe('=1+1') == "'=1+1"

def test_unknown_person_cannot_be_marked(client):
    assert client.post('/api/attendance/mark', json={'name':'outsider'}, headers=HEADERS).status_code == 404

def test_cooldown_is_organization_scoped(client, monkeypatch):
    monkeypatch.setattr(app, 'supabase_create_attendance', lambda org, data: {'id':'a1', **data})
    payload = {'name':"O'NEIL <script>", 'confidence':0}
    first = client.post('/api/attendance/mark', json=payload, headers=HEADERS)
    assert first.status_code == 200, first.text
    assert first.json()['record']['confidence'] == 0
    assert client.post('/api/attendance/mark', json=payload, headers=HEADERS).json()['alreadyMarked']
    assert client.post('/api/attendance/mark', json=payload, headers={'Authorization':'Bearer org-two'}).json()['success']

def test_settings_validate_time_and_scope(client, monkeypatch):
    saved = []
    monkeypatch.setattr(app,'save_organization_settings',lambda org, data: saved.append((org,data)))
    settings = {**app.DEFAULT_SETTINGS, 'office_start_time':'99:99'}
    assert client.post('/api/settings', json=settings, headers=HEADERS).status_code == 422
    settings['office_start_time'] = '09:00'
    response = client.post('/api/settings', json=settings, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert saved[0][0] == 'org-one'

def test_no_unscoped_websocket(client):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect('/ws/live'):
            pass

def test_invalid_image_rejected(client):
    response = client.post('/api/persons', json={'name':'new','imageBase64':'data:image/jpeg;base64,bm90YW5pbWFnZQ=='},headers=HEADERS)
    assert response.status_code == 400

def test_legacy_snapshot_not_exposed(client):
    assert client.get('/api/snapshots/example.jpg',headers=HEADERS).status_code == 404

def test_all_history_is_paginated():
    from supabase_repo import list_all_attendance
    with patch('supabase_repo.list_attendance', side_effect=[[{}]*500,[{}]*3]) as page:
        assert len(list_all_attendance('org')) == 503
        assert page.call_args.kwargs['offset'] == 500
