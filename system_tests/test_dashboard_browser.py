import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic, sleep

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright
from sqlalchemy.orm import Session

from app.auth import hash_password
from app.database import make_engine
from app.models import AppUser, PrototypeCredential

ROOT = Path(__file__).resolve().parents[1]
ADMIN = {'username': 'synthetic-system-admin', 'password': 'synthetic-system-admin-password'}
PROVIDER = {'username': 'synthetic-system-provider', 'password': 'synthetic-system-provider-password'}
PATIENT_LABEL = 'Synthetic System (SYS-1)'


@pytest.fixture
def live_app(tmp_path):
    database_url = f"sqlite:///{(tmp_path / 'careconnect.db').as_posix()}"
    environment = {
        **{key: value for key, value in os.environ.items() if not key.startswith('UVICORN_')},
        'DATABASE_URL': database_url,
        'CARECONNECT_ENABLE_PROTOTYPE_PASSWORD_GRANT': '1',
        'CARECONNECT_JWT_SECRET': token_urlsafe(48),
        'CARECONNECT_JWT_ISSUER': 'https://system-test.invalid',
        'CARECONNECT_JWT_AUDIENCE': 'careconnect-system-test',
        'CARECONNECT_ADHERENCE_THRESHOLD': '80',
        'CARECONNECT_RISK_VITAL_CHANGE_PERCENT': '20',
    }
    subprocess.run(
        [sys.executable, '-m', 'alembic', 'upgrade', 'head'],
        cwd=ROOT, env=environment, check=True, timeout=30,
    )

    # Account provisioning is a setup step. Patient and assignment state come from the live API.
    engine = make_engine(database_url)
    try:
        with Session(engine) as session, session.begin():
            for role, credentials in [('admin', ADMIN), ('provider', PROVIDER)]:
                user = AppUser(role=role, is_active=True)
                session.add(user)
                session.flush()
                salt, digest = hash_password(credentials['password'])
                session.add(PrototypeCredential(
                    user_id=user.id, username=credentials['username'], password_salt=salt, password_digest=digest,
                ))
                if role == 'provider':
                    provider_id = str(user.id)
    finally:
        engine.dispose()

    log_path = tmp_path / 'uvicorn.log'
    with log_path.open('wb') as log:
        server = subprocess.Popen(
            [
                sys.executable, '-m', 'uvicorn', 'app.main:app',
                '--host', '127.0.0.1', '--port', '0', '--workers', '1',
            ],
            cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = monotonic() + 20
            while server.poll() is None and monotonic() < deadline:
                output = log_path.read_text(encoding='utf-8', errors='replace')
                match = re.search(r'Uvicorn running on (http://127[.]0[.]0[.]1:[0-9]+)', output)
                if match:
                    break
                sleep(0.1)
            else:
                pytest.fail(f"Live app did not start.\n{log_path.read_text(encoding='utf-8', errors='replace')}")
            yield match.group(1), provider_id
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)


def test_provider_dashboard_removes_revoked_patient_on_live_refresh(live_app):
    origin, provider_id = live_app
    with httpx.Client(base_url=origin, trust_env=False) as admin, sync_playwright() as playwright:
        token = admin.post('/api/v1/auth/token', data={'grant_type': 'password', **ADMIN})
        assert token.status_code == 200, token.text
        admin.headers['Authorization'] = f"Bearer {token.json()['access_token']}"

        patient = admin.post('/api/v1/patients', json={
            'record_number': 'SYS-1', 'first_name': 'Synthetic', 'last_name': 'System', 'date_of_birth': '1980-01-01',
        })
        assert patient.status_code == 201, patient.text
        patient_id = patient.json()['id']
        assignments = f'/api/v1/patients/{patient_id}/provider-assignments'
        grant = admin.post(assignments, json={
            'provider_id': provider_id, 'starts_at': (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        })
        assert grant.status_code == 201, grant.text
        assignment_id = grant.json()['id']

        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(f'{origin}/dashboard/')
            page.get_by_label('Username').fill(PROVIDER['username'])
            page.get_by_label('Password').fill(PROVIDER['password'])
            page.get_by_role('button', name='Sign in').click()
            expect(page.get_by_role('heading', name='Provider dashboard')).to_be_visible()
            patient_row = page.get_by_role('row', include_hidden=True).filter(has_text=PATIENT_LABEL)
            expect(patient_row).to_be_visible(timeout=15_000)
            patient_picker = page.locator('#risk-patient')
            patient_picker.click()
            page.locator('.dash-dropdown-option').filter(has_text=PATIENT_LABEL).click()
            expect(page.get_by_text('Risk tier', exact=True)).to_be_visible()

            tier_requests = []

            def record_tier_request(request):
                if request.method == 'POST' and '/_dash-update-component' in request.url:
                    changes = (request.post_data_json or {}).get('changedPropIds', [])
                    if 'risk-tier.value' in changes:
                        tier_requests.append(request)

            page.on('request', record_tier_request)
            page.locator('#risk-tier').click()
            page.locator('.dash-dropdown-option').get_by_text('Low', exact=True).click()
            expect(page.get_by_text('No assigned patients match this tier.')).to_be_visible()
            expect(patient_row).to_be_hidden()
            expect(patient_row).to_have_count(1)
            expect(patient_picker).to_contain_text(PATIENT_LABEL)
            page.locator('#risk-tier').click()
            page.locator('.dash-dropdown-option').get_by_text('Insufficient data', exact=True).click()
            expect(patient_row).to_be_visible()

            navigations = []
            page.on('framenavigated', lambda frame: navigations.append(frame) if frame == page.main_frame else None)
            revoked = admin.put(f'{assignments}/{assignment_id}/revocation')
            assert revoked.status_code == 200, revoked.text

            expect(page.get_by_text('No patients are currently assigned.')).to_be_visible(timeout=15_000)
            expect(patient_row).to_have_count(0)
            expect(patient_picker).to_contain_text('Select an assigned patient')
            expect(page.get_by_text('Select an assigned patient to see contributing values.')).to_be_visible()
            expect(page.get_by_role('status')).to_contain_text('Updated')
            expect(page.get_by_role('button', name='Sign out')).to_be_visible()
            assert navigations == []
            assert tier_requests == []
        finally:
            browser.close()
