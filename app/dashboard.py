from collections.abc import Mapping
from datetime import datetime
from hmac import compare_digest, digest
from json import dumps
from secrets import token_bytes, token_urlsafe
from time import monotonic
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import httpx
from dash import Dash, Input, Output, State, ctx, dcc, html, no_update
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import authenticated_actor_id
from .database import get_session
from .models import AppUser

_DASH_PATH = '/dashboard'
_SIGN_IN = f'{_DASH_PATH}/sign-in'
_COOKIE = 'careconnect_dashboard'
_REFRESH_MS = 5_000
_TIERS = {
    'high': ('High', '#9b354b'),
    'moderate': ('Moderate', '#855419'),
    'low': ('Low', '#1c694f'),
    'insufficient_data': ('Insufficient data', '#52627b'),
}
_CHICAGO = ZoneInfo('America/Chicago')

_STYLES = """<style>
    body{margin:0;background:#f1f5f9;color:#192d43;font-family:system-ui,sans-serif}
    .page{max-width:1280px;margin:auto;padding:clamp(1rem,3vw,2.5rem)}
    h1{margin:0 0 .4rem;font-size:clamp(1.6rem,3vw,2.3rem)}
    h2{font-size:1.25rem;margin:0 0 .8rem}
    .masthead{display:flex;align-items:flex-start;justify-content:space-between;gap:1rem}
    .subtle{color:#465a70}
    .rows{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:1rem}
    .panel{background:#fff;border:1px solid #d4e0eb;border-radius:.8rem;padding:1rem;margin-top:1rem;min-width:0}
    .form-field{display:block;font-weight:600;margin:.4rem 0}
    table{width:100%;border-collapse:collapse;margin-top:.75rem}
    th,td{text-align:left;padding:.65rem .45rem;border-bottom:1px solid #e1e8ee}
    .table-wrap{overflow-x:auto}
    #risk-cohort table{min-width:320px}
    .filtered-empty{display:none}
    dl{display:grid;grid-template-columns:minmax(7rem,1fr) minmax(0,1fr);gap:.6rem;margin:0}
    dt{color:#465a70}
    dd{margin:0;overflow-wrap:anywhere}
    button{background:#174d70;color:#fff;border:0;border-radius:.4rem;padding:.65rem .9rem;font:inherit;cursor:pointer;white-space:nowrap}
    a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid #116791;outline-offset:2px}
    .notice{padding:.5rem 0;color:#465a70}
    .alert-list{padding-inline-start:1.25rem}
    .alert-list li{margin:.5rem 0}
    .sign-in{max-width:25rem;margin:4rem auto;background:#fff;padding:1.5rem;border:1px solid #d4e0eb;border-radius:.8rem}
    .sign-in input{box-sizing:border-box;margin-bottom:1rem;padding:.55rem;width:100%;font:inherit}
    .sign-in .error{color:#8b263b}
    @media(max-width:820px){.rows{grid-template-columns:1fr}}
    @media(max-width:450px){.sign-in{margin:1rem}}
</style>"""

_TIER_FILTER_STYLES = '<style>' + ''.join(
    f'.tier-filter-{tier} tr[data-risk-tier]:not([data-risk-tier="{tier}"]),'
    f'.tier-filter-{tier}:not(:has(tr[data-risk-tier="{tier}"])) table{{display:none}}'
    f'.tier-filter-{tier}:not(:has(tr[data-risk-tier="{tier}"])) .filtered-empty{{display:block}}'
    for tier in _TIERS
) + '</style>'


def _sign_in_form(message: str = '', status: int = 200) -> HTMLResponse:
    # Messages are fixed application text; credentials and form values are never echoed.
    notice = f'<p class="error" role="alert">{message}</p>' if message else ''
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Provider sign-in · CareConnect</title>{_STYLES}</head>
        <body><main class="sign-in"><h1>Provider sign-in</h1>
        <p class="subtle">CareConnect synthetic demo</p>{notice}
        <form method="post" action="{_SIGN_IN}">
        <label class="form-field" for="username">Username</label>
        <input id="username" name="username" autocomplete="username" required maxlength="100">
        <label class="form-field" for="password">Password</label>
        <input id="password" name="password" type="password" autocomplete="current-password" required maxlength="1024">
        <button type="submit">Sign in</button></form></main></body></html>""",
        status_code=status,
        headers={'Cache-Control': 'no-store'},
    )


def _tier_chart(counts: Mapping[str, int]) -> dict:
    return {
        'data': [{
            'type': 'bar',
            'x': [label for label, _ in _TIERS.values()],
            'y': [counts.get(tier, 0) for tier in _TIERS],
            'marker': {'color': [color for _, color in _TIERS.values()]},
            'hovertemplate': '%{x}: %{y}<extra></extra>',
        }],
        'layout': {
            'height': 215,
            'margin': {'t': 10, 'l': 40, 'r': 10, 'b': 35},
            'paper_bgcolor': '#fff',
            'plot_bgcolor': '#fff',
            'yaxis': {'title': 'Patients', 'rangemode': 'tozero', 'dtick': 1},
        },
    }


def _layout() -> html.Main:
    return html.Main([
        html.Header([
            html.Div([
                html.H1('Provider dashboard'),
                html.P('CareConnect synthetic demo', className='subtle'),
            ]),
            html.Form(html.Button('Sign out', type='submit'), action=f'{_DASH_PATH}/sign-out', method='post'),
        ], className='masthead'),
        dcc.Interval(id='risk-refresh', interval=_REFRESH_MS, n_intervals=0),
        dcc.Store(id='risk-render-stamp', storage_type='memory'),
        html.P(id='risk-status', className='notice', role='status'),
        html.Div([
            html.Section([
                html.H2('Assigned cohort'),
                dcc.Graph(id='risk-counts', figure=_tier_chart({}), config={'displayModeBar': False}),
                html.Label('Filter by risk tier', htmlFor='risk-tier', className='form-field'),
                dcc.Dropdown(
                    id='risk-tier',
                    options=[{'label': 'All tiers', 'value': 'all'}] + [
                        {'label': label, 'value': tier} for tier, (label, _) in _TIERS.items()
                    ],
                    value='all',
                    clearable=False,
                ),
                html.Div(id='risk-cohort', className='table-wrap tier-filter-all'),
            ], className='panel'),
            html.Div([
                html.Section([
                    html.H2('Patient summary'),
                    html.Label('Patient', htmlFor='risk-patient', className='form-field'),
                    dcc.Dropdown(id='risk-patient', options=[], placeholder='Select an assigned patient'),
                    html.Div(id='risk-summary', className='notice'),
                ], className='panel'),
                html.Section([html.H2('Open alerts'), html.Div(id='risk-alerts')], className='panel'),
            ]),
        ], className='rows'),
    ], className='page')


def _patient_name(patient: Mapping[str, Any]) -> str:
    return f"{patient['first_name']} {patient['last_name']} ({patient['record_number']})"


def _tier_label(tier: str) -> str:
    return _TIERS[tier][0]


def _cohort_table(patients: list[dict]):
    if not patients:
        return html.P('No patients are currently assigned.', className='notice')
    rows = [
        html.Tr([
            html.Td(_patient_name(patient)),
            html.Td(_tier_label(patient['tier'])),
            html.Td(len(patient['open_alerts'])),
        ], **{'data-risk-tier': patient['tier']})
        for patient in patients
    ]
    return [
        html.Table([
            html.Thead(html.Tr([html.Th('Patient'), html.Th('Tier'), html.Th('Open alerts')])),
            html.Tbody(rows),
        ]),
        html.P('No assigned patients match this tier.', className='notice filtered-empty', role='status'),
    ]


def _reading(value: Any, unit: str) -> str:
    return 'Unavailable' if value is None else f'{float(value):g}{unit}'


def _flag(value: bool | None) -> str:
    if value is None:
        return 'Insufficient data'
    return 'Triggered' if value else 'Clear'


def _patient_summary(patient: dict | None, rules: dict, recent: dict, comparison: dict):
    if patient is None:
        return html.P('Select an assigned patient to see contributing values.')
    score = patient['score']
    details = [
        ('Risk tier', _tier_label(patient['tier'])),
        ('Score', 'Insufficient data' if score is None else f'{score} / 2'),
        ('Recent window', f"{recent['start_date']} to {recent['end_date']}"),
        ('Comparison window', f"{comparison['start_date']} to {comparison['end_date']}"),
        ('Recent mean heart rate', _reading(patient['current_heart_rate_mean'], ' bpm')),
        ('Comparison mean heart rate', _reading(patient['previous_heart_rate_mean'], ' bpm')),
        ('Heart-rate change', _reading(patient['heart_rate_change_percent'], '%')),
        ('Heart-rate flag', f"{_flag(patient['heart_rate_flag'])} (trigger at ≥{rules['heart_rate_change_threshold']}%)"),
        ('Dose adherence', _reading(patient['adherence_percent'], '%')),
        ('Counted / due doses', f"{patient['counted_doses']} / {patient['scheduled_doses']}"),
        ('Adherence flag', f"{_flag(patient['adherence_flag'])} (trigger below {rules['adherence_threshold']}%)"),
    ]
    return html.Dl([item for name, value in details for item in (html.Dt(name), html.Dd(value))])


def _open_alerts(patients: list[dict]):
    alerts = [
        html.Li([
            html.Strong(_patient_name(patient)),
            html.Br(),
            f"Adherence below {alert['threshold_percent']}% from "
            f"{alert['streak_started_on']} to {alert['streak_through_on']}",
        ])
        for patient in patients for alert in patient['open_alerts']
    ]
    return html.Ul(alerts, className='alert-list') if alerts else html.P('No open alerts for assigned patients.')


def _clear_dashboard(message: str):
    return _tier_chart({}), [], None, None, None, None, message, None


def _same_origin(request: Request) -> bool:
    origin = request.headers.get('origin')
    if origin:
        return origin == f'{request.url.scheme}://{request.url.netloc}'
    return request.headers.get('sec-fetch-site') != 'cross-site'


def register_dashboard(api: FastAPI) -> None:
    # Opaque sessions are process-local in the single-process synthetic prototype.
    sessions: dict[str, tuple[str, float]] = {}
    render_key = token_bytes(32)

    def dashboard_token(session_id: str | None) -> str | None:
        if not session_id:
            return None
        active_session = sessions.get(session_id)
        if active_session is None:
            return None
        token, deadline = active_session
        if deadline > monotonic():
            return token
        sessions.pop(session_id, None)
        return None

    def api_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api),
            base_url='http://careconnect.internal',
            follow_redirects=False,
        )

    @api.middleware('http')
    async def require_dashboard_session(request: Request, call_next):
        path = request.url.path
        if path != _DASH_PATH and not path.startswith(f'{_DASH_PATH}/'):
            return await call_next(request)
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and not _same_origin(request):
            return JSONResponse({'detail': 'Dashboard request origin is not allowed'}, status_code=403)
        if path in (_SIGN_IN, f'{_DASH_PATH}/sign-out'):
            return await call_next(request)

        token = dashboard_token(request.cookies.get(_COOKIE))
        try:
            authenticated_actor_id(token)
        except HTTPException as exc:
            if exc.status_code == 401 and path in (_DASH_PATH, f'{_DASH_PATH}/'):
                return RedirectResponse(_SIGN_IN, status_code=303, headers={'Cache-Control': 'no-store'})
            return JSONResponse(
                {'detail': 'Dashboard sign-in required' if exc.status_code == 401 else 'Authentication unavailable'},
                status_code=exc.status_code,
                headers={'Cache-Control': 'no-store'},
            )
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @api.get(_SIGN_IN, include_in_schema=False)
    async def dashboard_sign_in_form():
        return _sign_in_form()

    @api.post(_SIGN_IN, include_in_schema=False)
    async def dashboard_sign_in(request: Request, session: Annotated[Session, Depends(get_session)]):
        if request.headers.get('content-type', '').split(';', 1)[0] != 'application/x-www-form-urlencoded':
            return _sign_in_form('Use the sign-in form to continue.', 400)
        async with request.form() as form:
            username, password = form.get('username'), form.get('password')
        if not isinstance(username, str) or not isinstance(password, str):
            return _sign_in_form('Username and password are required.', 400)

        async with api_client() as client:
            grant = await client.post('/api/v1/auth/token', data={
                'grant_type': 'password',
                'username': username,
                'password': password,
            })
        if grant.status_code == 503:
            return _sign_in_form('Synthetic sign-in is unavailable.', 503)
        if not grant.is_success:
            return _sign_in_form('Provider sign-in failed.', 401)

        credentials = grant.json()
        token = credentials['access_token']
        actor_id = authenticated_actor_id(token)
        active_provider = session.scalar(select(AppUser.id).where(
            AppUser.id == actor_id, AppUser.role == 'provider', AppUser.is_active.is_(True),
        ))
        if active_provider is None:
            return _sign_in_form('Provider sign-in failed.', 403)

        now = monotonic()
        for session_id in tuple(sessions):
            if sessions[session_id][1] <= now:
                sessions.pop(session_id)
        previous = request.cookies.get(_COOKIE)
        if previous is not None:
            sessions.pop(previous, None)
        session_id = token_urlsafe(32)
        expires_in = credentials['expires_in']
        sessions[session_id] = (token, now + expires_in)
        response = RedirectResponse(f'{_DASH_PATH}/', status_code=303, headers={'Cache-Control': 'no-store'})
        response.set_cookie(
            _COOKIE, session_id, max_age=expires_in, path=_DASH_PATH,
            httponly=True, samesite='strict', secure=request.url.scheme == 'https',
        )
        return response

    @api.post(f'{_DASH_PATH}/sign-out', include_in_schema=False)
    async def dashboard_sign_out(request: Request):
        session_id = request.cookies.get(_COOKIE)
        if session_id is not None:
            sessions.pop(session_id, None)
        response = RedirectResponse(_SIGN_IN, status_code=303, headers={'Cache-Control': 'no-store'})
        response.delete_cookie(_COOKIE, path=_DASH_PATH, httponly=True, samesite='strict')
        return response

    dashboard = Dash(server=api, routes_pathname_prefix=f'{_DASH_PATH}/', title='Provider dashboard · CareConnect')
    dashboard.index_string = dashboard.index_string.replace('<html>', '<html lang="en">').replace(
        '{%css%}', f'{{%css%}}{_STYLES}{_TIER_FILTER_STYLES}',
    )
    dashboard.layout = _layout
    dashboard.clientside_callback(
        f"""function (tier) {{
            const filter = {dumps(tuple(_TIERS))}.includes(tier) ? tier : 'all';
            return 'table-wrap tier-filter-' + filter;
        }}""",
        Output('risk-cohort', 'className'),
        Input('risk-tier', 'value'),
    )

    @dashboard.callback(
        Output('risk-counts', 'figure'),
        Output('risk-patient', 'options'),
        Output('risk-patient', 'value'),
        Output('risk-cohort', 'children'),
        Output('risk-summary', 'children'),
        Output('risk-alerts', 'children'),
        Output('risk-status', 'children'),
        Output('risk-render-stamp', 'data'),
        Input('risk-refresh', 'n_intervals'),
        Input('risk-patient', 'value'),
        State('risk-render-stamp', 'data'),
    )
    async def refresh_cohort(_tick, requested_patient, previous_stamp):
        session_id = ctx.cookies.get(_COOKIE)
        token = dashboard_token(session_id)
        if token is None:
            return _clear_dashboard('Sign in to view the assigned cohort.')

        async with api_client() as client:
            response = await client.get('/api/v1/providers/cohort-risk', headers={'Authorization': f'Bearer {token}'})
        if response.status_code in (401, 403):
            return _clear_dashboard('Provider access is unavailable. Sign in again to continue.')
        if not response.is_success:
            return _clear_dashboard('The dashboard is temporarily unavailable.')

        data = response.json()
        patients = data['patients']
        by_id = {patient['patient_id']: patient for patient in patients}
        selected = requested_patient if isinstance(requested_patient, str) and requested_patient in by_id else None
        updated = datetime.fromisoformat(data.pop('as_of')).astimezone(_CHICAGO)
        status = updated.strftime('Updated %b %d, %Y at %I:%M:%S %p %Z')
        # The browser keeps an opaque, session-bound stamp. Polls always recheck the current cohort.
        rendered = dumps([session_id, selected, data], sort_keys=True, separators=(',', ':')).encode()
        stamp = digest(render_key, rendered, 'sha256').hex()
        if (
            ctx.triggered_prop_ids.keys() == {'risk-refresh.n_intervals'}
            and requested_patient == selected
            and isinstance(previous_stamp, str)
            and previous_stamp.isascii()
            and len(previous_stamp) == len(stamp)
            and compare_digest(previous_stamp.encode(), stamp.encode())
        ):
            return (*([no_update] * 6), status, no_update)

        return (
            _tier_chart(data['counts']),
            [{'label': _patient_name(patient), 'value': patient['patient_id']} for patient in patients],
            selected,
            _cohort_table(patients),
            _patient_summary(by_id.get(selected), data['rules'], data['recent_window'], data['comparison_window']),
            _open_alerts(patients),
            status,
            stamp,
        )
