# CareConnect

Academic prototype for CSC5324, Aaron Tobias. Fictional records only.

## Local deployment

Use Python 3.12 and a new local SQLite file for this fictional demo. Run these commands from the repository root.

### macOS or Linux

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt

export DATABASE_URL='sqlite:///./careconnect-demo.db'
export CARECONNECT_ENABLE_PROTOTYPE_PASSWORD_GRANT=1
export CARECONNECT_JWT_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export CARECONNECT_JWT_ISSUER='careconnect-local'
export CARECONNECT_JWT_AUDIENCE='careconnect-demo'

python -m alembic upgrade head
python -m scripts.seed_demo
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

### Windows PowerShell

```powershell
py -3.12 -m venv .venv
$CareConnectPython = '.\.venv\Scripts\python.exe'
& $CareConnectPython -m pip install -r requirements.txt

$env:DATABASE_URL = 'sqlite:///./careconnect-demo.db'
$env:CARECONNECT_ENABLE_PROTOTYPE_PASSWORD_GRANT = '1'
$env:CARECONNECT_JWT_SECRET = & $CareConnectPython -c 'import secrets; print(secrets.token_urlsafe(48))'
$env:CARECONNECT_JWT_ISSUER = 'careconnect-local'
$env:CARECONNECT_JWT_AUDIENCE = 'careconnect-demo'

& $CareConnectPython -m alembic upgrade head
& $CareConnectPython -m scripts.seed_demo
& $CareConnectPython -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

If the Windows Python launcher is unavailable, invoke your installed Python 3.12 executable with `-m venv .venv`.

### Verify the demo

1. Open [the provider dashboard](http://127.0.0.1:8000/dashboard/) and sign in with the provider username and password printed by the loader.
2. Confirm that Synthetic Maple and Synthetic Cedar appear. With the default thresholds, Maple is Low, Cedar is High, and Cedar has an open adherence alert. Select a patient to view its contributing values.
3. Open [the API reference](http://127.0.0.1:8000/docs). The separate demo admin account can authorize patient registry and assignment operations.

The loader creates fictional records relative to the current Chicago date. Use a fresh database filename and rerun the migration and loader to reset the demo. The loader accepts only an explicit migrated SQLite file with empty patient and user tables. It prints random demo passwords once and stores salted hashes. Keep the displayed credentials and JWT key private and out of Git.

Set the configuration in the shell that runs the app. See [synthetic sign-in configuration](#synthetic-sign-in-configuration) for variable descriptions and threshold defaults. Alembic prepares the database before startup. The demo uses one process, binds to loopback, and uses fictional data. Production identity, deployment, and PostgreSQL concurrency remain outside this local guide.

## Patient registry and assignment administration

An authenticated, assigned provider can read current patients and update only `email` and `phone`. An admin can register, read, edit, and archive patient records and manage provider assignments. Clinical, risk, and dashboard routes continue to require active providers with current assignments. Provider lists are scoped before pagination.

| Method | Path | Result |
| --- | --- | --- |
| POST | /api/v1/patients | Admin registers a record |
| GET | /api/v1/patients | Admin registry or the provider's assigned patients, with limit 1–100 and offset ≥ 0 |
| GET | /api/v1/patients/{patient_id} | Admin or current assigned provider reads the record |
| PATCH | /api/v1/patients/{patient_id} | Admin edits allowed fields or assigned provider updates contact fields |
| DELETE | /api/v1/patients/{patient_id} | Admin archives the record and preserves its history |
| POST | /api/v1/patients/{patient_id}/provider-assignments | Admin grants an active provider coverage |
| GET | /api/v1/patients/{patient_id}/provider-assignments | Admin lists current and historical assignments |
| PATCH | /api/v1/patients/{patient_id}/provider-assignments/{assignment_id} | Admin sets or shortens the end of coverage |
| PUT | /api/v1/patients/{patient_id}/provider-assignments/{assignment_id}/revocation | Admin revokes coverage, preserving the first revocation timestamp |

Grant input includes `provider_id`, offset-aware `starts_at`, and optional offset-aware `ends_at`. The start is inclusive and the end exclusive. A revoked assignment stops granting access on the next request. Grant retries with the same unchanged window return the existing assignment. Renewed coverage after an ended or revoked grant uses a new start date-time. Audited registry and assignment operations return an `X-Request-ID`.

Patient registration conflicts return `409`. Patient patch can clear email or phone with null. Required fields and record number retain their existing constraints. Archive sets `inactive_at` and `status`, retains related data, and removes the patient from active registry reads.

## Sprint 2 API

The Sprint 2 routes use a bearer JWT and check an active provider account and current assignment before loading patient data. Authorized reads and writes carry an `X-Request-ID` that identifies their audit record. The synthetic password grant is disabled until explicitly enabled.

| Method | Path | Behavior |
| --- | --- | --- |
| POST | /api/v1/auth/token | Issue a 15-minute synthetic prototype bearer token |
| POST | /api/v1/patients/{patient_id}/care-plans | Create a draft for the assigned patient |
| GET | /api/v1/patients/{patient_id}/care-plans | List plan history with bounded `limit` and `offset` |
| GET | /api/v1/patients/{patient_id}/care-plans/{plan_id} | Read a plan or historical version |
| PATCH | /api/v1/patients/{patient_id}/care-plans/{plan_id} | Edit a draft or create a linked draft from a published version |
| PUT | /api/v1/patients/{patient_id}/care-plans/{plan_id}/activation | Activate a draft and archive the previous active plan in one transaction |
| DELETE | /api/v1/patients/{patient_id}/care-plans/{plan_id} | Archive a plan and retain its history |
| POST | /api/v1/patients/{patient_id}/medications/{medication_id}/doses | Schedule a dose using an offset-aware `scheduled_at` |
| PUT | /api/v1/patients/{patient_id}/doses/{dose_id}/status | Record `taken`, `delayed`, or `missed` after the scheduled time |
| GET | /api/v1/patients/{patient_id}/doses | Read patient dose history for an inclusive Chicago date range |
| GET | /api/v1/patients/{patient_id}/adherence | Get the due-dose score, counts, threshold, and overlapping alerts for the date range |
| POST | /api/v1/patients/{patient_id}/adherence/evaluations | Accept a background evaluation of completed Chicago calendar days |

Care-plan creation takes `title` and `starts_on`. Optional `ends_on` and `review_on` must be on or after `starts_on`. Patient identity comes from the URL and provider identity from the token. Activation is retryable with the same active plan ID. The database enforces one active plan per patient. If legacy data already has several active plans for a patient, resolve those records before upgrading to revision `2fe9be702d14`.

For dose history and adherence, supply `start_date` and `end_date` as `YYYY-MM-DD`. Adherence counts due doses marked taken or delayed divided by all due scheduled doses in the window. Unlogged due doses stay in the denominator, and zero due doses return a null score. Repeating the same dose status is idempotent. A different status for that dose returns `409`.

Background evaluation follows a committed log or an explicit evaluation request. It creates a persisted alert once seven consecutive completed Chicago days each have scheduled doses and a score strictly below the configured threshold. A day without scheduled doses or one at or above the threshold breaks the streak. Re-evaluating an existing streak does not create another alert. Use the summary to verify alert persistence after a `202` evaluation response.

### Synthetic sign-in configuration

Set these values in the API process environment. Keep signing keys and temporary passwords outside Git.

| Setting | Value |
| --- | --- |
| `CARECONNECT_ENABLE_PROTOTYPE_PASSWORD_GRANT` | Set to `1` for the local synthetic demo |
| `CARECONNECT_JWT_SECRET` | Randomly generated HS256 key of at least 32 bytes |
| `CARECONNECT_JWT_ISSUER` | Issuer for the `iss` claim |
| `CARECONNECT_JWT_AUDIENCE` | Audience for the `aud` claim |
| `CARECONNECT_ADHERENCE_THRESHOLD` | Integer percentage from 0 to 100, default 80 |
| `CARECONNECT_RISK_VITAL_CHANGE_PERCENT` | Heart-rate change percentage trigger, default 20 |

Send form fields `grant_type=password`, `username`, and `password` to the token endpoint. Use the generated provider and admin accounts from the [local deployment](#local-deployment) steps. Sign in as the admin to register additional fictional patients or change provider coverage. The integration tests show exact provisioning, including a synthetic medication and scheduled doses. Run `python -m pytest -q tests/test_auth.py tests/test_care_plan_lifecycle.py tests/test_medications.py` for a reproducible smoke check. [Implementation references](docs/sprint-2-implementation-references.md)

## Sprint 3 provider dashboard

Run the setup and synthetic sign-in configuration above, then open [the provider dashboard](http://127.0.0.1:8000/dashboard/). Use a synthetic active provider with a current patient assignment. The dashboard shows cohort tier counts, a filterable table, contributing values for the selected patient, and open alerts. Tier filtering shows or hides rows from the last authorized display in the browser. Patient selection and each five-second poll fetch the latest authorized cohort. When the display is unchanged, a poll updates only its status. An authorized selection stays selected across refreshes. The browser holds an opaque, scoped session cookie and the application keeps the bearer token server-side.

| Method | Path | Behavior |
| --- | --- | --- |
| GET | /api/v1/providers/cohort-risk | Return the current provider's cohort, scores, contributing values, and open alerts |
| POST | /api/v1/patients/{patient_id}/vital-signs | Record a synthetic heart-rate value with an offset-aware `measured_at` |
| PUT | /api/v1/patients/{patient_id}/adherence/alerts/{alert_id}/acknowledgement | Acknowledge a patient's alert, preserving the first actor and timestamp on retries |

**Scoring.** The API compares mean heart rates from two adjacent seven-day Chicago date windows. Only readings through the decision time count in the recent window. It gives one point for an absolute percentage change at or above `CARECONNECT_RISK_VITAL_CHANGE_PERCENT` (default 20), and one point when due-dose adherence over the recent window is below `CARECONNECT_ADHERENCE_THRESHOLD` (default 80). Zero, one, and two points produce low, moderate, and high. A missing heart-rate window or a zero-dose denominator produces insufficient data. Calculations use unrounded values, and the dashboard shows the contributing inputs and thresholds.

**Access and alerts.** Every refresh checks the current provider identity and assignments before obtaining patient data and records a cohort audit event. Alerts stay open until acknowledged. The dashboard session expires with the synthetic sign-in token and uses process-local storage for the single-process prototype.

Run `python -m pytest -q tests/test_risk_api.py tests/test_provider_inputs.py tests/test_dashboard.py` for scoring, scoping, and callback verification. [Implementation research](docs/sprint-3-implementation-references.md)

## Sprint 4 performance

The comparison covers the heart-rate range index, patient detail lookup, browser tier filtering, and compact poll responses. [Measurements and verification](docs/sprint-4-measurements.md)

## Verification

```bash
pytest -q
alembic check
```

Tests use isolated temporary SQLite files. Tests cover the Sprint 1 models and patient API, synthetic authentication, assignment boundaries, care-plan version retention, dose history, adherence, and alerts. Migration tests upgrade a fresh database, check metadata drift, downgrade, and upgrade again.

To include the Chromium system test, install the browser test dependencies and run both test directories. On a fresh Linux host you can add `--with-deps` to Playwright's install command to install the browser's operating system dependencies.

```bash
python -m pip install -r requirements-system.txt
python -m playwright install --only-shell chromium
python -m pytest -q tests system_tests
```

The system test starts Uvicorn on an ephemeral loopback port with an Alembic-migrated SQLite database. It signs in as a synthetic provider and verifies that an admin's API revocation clears the patient from the open dashboard on its next poll. GitHub Actions runs both test directories on Python 3.12.

## Repository workflow

Use `main` for reviewed stable code, `feature/sprint-2-care-plans` for the submitted Sprint 2 increment, and `feature/sprint-3-risk-dashboard` for Sprint 3. The architecture document specifies GitHub but contains no explicit branch naming policy; this convention is newly recorded here. Clone the repository with:

```bash
git clone https://github.com/Throwbias/Capstone_Project_Care_Connect.git
cd Capstone_Project_Care_Connect
```

Run the setup commands above from that directory. Use the verified GitHub commit URL together with the authored course report.

## Scope and limitations

Sprint 1 established the four core models. The patient registry now requires authenticated roles and scopes provider access to current assignments. Sprint 2 adds synthetic token issuance, assignment-scoped care-plan versions, dose status history, adherence, and persisted alerts. Sprint 3 adds the assigned-cohort risk API and Dash provider view. Production identity and deployment validation are later work. The background evaluator runs in the API process.

Bind the prototype to loopback and use synthetic data only. PostgreSQL remains the target and needs deployment and concurrency verification. See [the Sprint 1 design notes](docs/design-deviations.md) for the baseline differences from the October 19 design.

## Week 15 patient portal and recording setup

The loader also provisions a patient account linked to Synthetic Cedar. Use its generated credentials at http://127.0.0.1:8000/portal/. The patient can see the active plan and latest 50 due doses, record a due dose status, and enter a heart rate. Each write checks the current identity and patient link. Existing databases upgrade without assigning any existing person a portal identity.

For the recorded demonstration, migrate a **new** SQLite file and run `python -m scripts.seed_demo --rehearsal` in place of the normal seed command. Cedar starts with six recorded misses and one unlogged due dose across seven completed Chicago days. There is no preloaded alert in this mode. Record the outstanding dose as missed in the portal. The committed log queues an evaluation and the provider dashboard shows the resulting alert on its next refresh. The underlying score already counts unlogged due doses in its denominator. Use the provider account in /docs to create or revise a care plan, then activate the draft to make it visible on the patient's next sign-in. Use the provider acknowledgement API to respond to an alert. The dashboard displays results and does not edit care plans.
