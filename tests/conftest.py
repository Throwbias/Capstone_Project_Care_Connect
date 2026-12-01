import pytest
from sqlalchemy.orm import Session
from app.database import Base, get_session, make_engine
import app.models

@pytest.fixture
def session(tmp_path):
    engine = make_engine('sqlite:///'+str(tmp_path/'test.db'))
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def client(session, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    with TestClient(app) as test_client:
        yield test_client
