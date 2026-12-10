from fastapi import FastAPI

from .assignment_admin import router as assignment_admin_router
from .auth import router as auth_router
from .care_plans import router as care_plan_router
from .dashboard import register_dashboard
from .medications import router as medication_router
from .portal import router as portal_router
from .patients import router as patient_router
from .provider_inputs import router as provider_inputs_router
from .risk import router as risk_router

app = FastAPI(
    title='CareConnect', version='0.3.0',
    description='Local synthetic-data prototype. Protected workflows check authenticated roles and current assignments. Bind to loopback only.',
)


@app.middleware('http')
async def no_store(request, call_next):
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    return response


app.include_router(portal_router)
app.include_router(patient_router)
app.include_router(assignment_admin_router)
app.include_router(auth_router)
app.include_router(care_plan_router)
app.include_router(medication_router)
app.include_router(provider_inputs_router)
app.include_router(risk_router)
register_dashboard(app)
