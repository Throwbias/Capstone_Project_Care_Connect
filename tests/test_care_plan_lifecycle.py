from datetime import timedelta
from uuid import uuid4

import pytest

from app.care_plans import get_decision_clock
from app.main import app
from test_care_plan_api import (
    COVERAGE_END, PLAN_DATA, bearer_headers, care_plan_url, temporary_coverage,
)


@pytest.fixture
def provider_urls(monkeypatch, temporary_coverage, bearer_headers):
    monkeypatch.setitem(
        app.dependency_overrides, get_decision_clock, lambda: lambda: COVERAGE_END - timedelta(seconds=1),
    )
    provider_id, patient_id = temporary_coverage
    return care_plan_url(patient_id), bearer_headers(provider_id)


def test_published_edit_creates_draft_and_activation_replaces_previous(client, provider_urls):
    base, headers = provider_urls
    created = client.post(base, json=PLAN_DATA, headers=headers)
    assert created.status_code == 201
    original = f'{base}/{created.json()["id"]}'

    edited = client.patch(original, json={'title': 'Edited draft'}, headers=headers)
    assert edited.status_code == 200
    assert edited.json()['id'] == created.json()['id']

    published = client.put(f'{original}/activation', headers=headers)
    assert published.status_code == 200
    assert published.json()['status'] == 'active'
    assert published.json()['published_at'] is not None

    revised = client.patch(original, json={'title': 'Replacement'}, headers=headers)
    assert revised.status_code == 201
    assert revised.json()['status'] == 'draft'
    assert revised.json()['revised_from_id'] == created.json()['id']
    assert revised.json()['published_at'] is None
    replacement = f'{base}/{revised.json()["id"]}'
    assert client.get(original, headers=headers).json()['title'] == 'Edited draft'

    activated = client.put(f'{replacement}/activation', headers=headers)
    assert activated.status_code == 200
    assert activated.json()['status'] == 'active'
    retried = client.put(f'{replacement}/activation', headers=headers)
    assert retried.json()['published_at'] == activated.json()['published_at']

    archived = client.get(original, headers=headers).json()
    assert archived['status'] == 'archived'
    assert archived['title'] == 'Edited draft'
    assert archived['published_at'] == published.json()['published_at']
    versions = client.get(base, headers=headers).json()
    assert {row['id'] for row in versions if row['status'] == 'active'} == {revised.json()['id']}


def test_delete_archives_and_retains_plan(client, provider_urls):
    base, headers = provider_urls
    created = client.post(base, json=PLAN_DATA, headers=headers)
    assert created.status_code == 201
    route = f'{base}/{created.json()["id"]}'

    deleted = client.delete(route, headers=headers)
    assert deleted.status_code == 204
    assert deleted.headers['X-Request-ID']
    assert client.delete(route, headers=headers).status_code == 204
    retained = client.get(route, headers=headers).json()
    assert retained['status'] == 'archived'
    assert retained['title'] == PLAN_DATA['title']
    assert client.put(f'{route}/activation', headers=headers).status_code == 409
    assert client.patch(route, json={'title': 'Blocked'}, headers=headers).status_code == 409


def test_patch_validates_effective_dates_and_scopes_plan_id(client, provider_urls):
    base, headers = provider_urls
    created = client.post(base, json=PLAN_DATA, headers=headers)
    assert created.status_code == 201
    route = f'{base}/{created.json()["id"]}'

    assert client.patch(route, json={'ends_on': '2026-06-02'}, headers=headers).status_code == 422
    assert client.patch(route, json={'title': None}, headers=headers).status_code == 422
    assert client.patch(f'{base}/{uuid4()}', json={'title': 'Unavailable'}, headers=headers).status_code == 404
    assert client.get(route, headers=headers).json()['ends_on'] is None
