from uuid import UUID

import pytest

from app.models import AppUser, Patient
from test_care_plan_api import bearer_headers

DATA = dict(
    record_number='P001', first_name='Test', last_name='Person',
    date_of_birth='1980-01-01', email='test@example.org',
)


@pytest.fixture
def admin_headers(session, bearer_headers):
    actor = AppUser(role='admin', is_active=True)
    session.add(actor)
    session.flush()
    actor_id = actor.id
    session.commit()
    return bearer_headers(actor_id)


def test_crud_and_soft_delete(client, session, admin_headers):
    created = client.post('/api/v1/patients', json=DATA, headers=admin_headers)
    assert created.status_code == 201
    identifier = created.json()['id']
    path = '/api/v1/patients/' + identifier
    assert client.get(path, headers=admin_headers).json()['first_name'] == 'Test'
    assert len(client.get('/api/v1/patients', headers=admin_headers).json()) == 1
    updated = client.patch(path, json={'first_name': 'Updated', 'email': None}, headers=admin_headers)
    assert updated.json()['email'] is None
    assert client.delete(path, headers=admin_headers).status_code == 204
    assert client.get(path, headers=admin_headers).status_code == 404
    assert client.get('/api/v1/patients', headers=admin_headers).json() == []
    assert session.get(Patient, UUID(identifier)).inactive_at is not None


@pytest.mark.parametrize('change', [
    {'first_name': ' '}, {'date_of_birth': '2999-01-01'}, {'email': 'bad'}, {'status': 'wrong'}, {'extra': 1},
])
def test_invalid_create(client, change, admin_headers):
    assert client.post('/api/v1/patients', json=DATA | change, headers=admin_headers).status_code == 422


def test_conflict_and_errors(client, admin_headers):
    created = client.post('/api/v1/patients', json=DATA, headers=admin_headers)
    assert created.status_code == 201
    path = '/api/v1/patients/' + created.json()['id']
    assert client.post('/api/v1/patients', json=DATA, headers=admin_headers).status_code == 409
    assert client.patch(path, json={'first_name': None}, headers=admin_headers).status_code == 422
    assert client.get('/api/v1/patients/not-a-uuid', headers=admin_headers).status_code == 422
    assert client.get('/api/v1/patients?limit=101', headers=admin_headers).status_code == 422
    missing = '/api/v1/patients/00000000-0000-0000-0000-000000000000'
    assert client.get(missing, headers=admin_headers).status_code == 404
    assert client.get(path, headers=admin_headers).headers['cache-control'] == 'no-store'


def test_openapi(client):
    assert client.get('/docs').status_code == 200
    paths = client.get('/openapi.json').json()['paths']
    assert {'post', 'get'} <= paths['/api/v1/patients'].keys()
    assert {'get', 'patch', 'delete'} <= paths['/api/v1/patients/{patient_id}'].keys()
    assert all(paths['/api/v1/patients'][method]['security'] for method in ('post', 'get'))
