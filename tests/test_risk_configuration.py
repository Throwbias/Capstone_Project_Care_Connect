from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.risk import vital_change_threshold


def test_vital_change_threshold_preserves_the_configured_decimal(monkeypatch):
    monkeypatch.setenv('CARECONNECT_RISK_VITAL_CHANGE_PERCENT', '12.125')
    assert vital_change_threshold() == Decimal('12.125')


@pytest.mark.parametrize('threshold', ['0', '10001', 'NaN', 'Infinity', 'invalid'])
def test_vital_change_threshold_fails_closed_with_invalid_configuration(monkeypatch, threshold):
    monkeypatch.setenv('CARECONNECT_RISK_VITAL_CHANGE_PERCENT', threshold)
    with pytest.raises(HTTPException) as error:
        vital_change_threshold()
    assert error.value.status_code == 503
