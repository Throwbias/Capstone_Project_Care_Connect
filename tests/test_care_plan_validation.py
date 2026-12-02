from datetime import date

import pytest
from pydantic import ValidationError

from app.care_plans import CarePlanCreate


@pytest.mark.parametrize(
    ('field', 'label'), [('ends_on', 'end'), ('review_on', 'review')],
)
def test_plan_dates_cannot_precede_start(field, label):
    with pytest.raises(ValidationError, match=f'{label} date must be on or after its start date'):
        CarePlanCreate.model_validate({
            'title': 'Synthetic plan', 'starts_on': '2026-06-10', field: '2026-06-09',
        })


def test_plan_end_and_review_can_match_start():
    plan = CarePlanCreate(
        title='Synthetic plan', starts_on=date(2026, 6, 10),
        ends_on=date(2026, 6, 10), review_on=date(2026, 6, 10),
    )
    assert plan.ends_on == plan.starts_on == plan.review_on
