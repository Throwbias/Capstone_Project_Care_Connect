from datetime import UTC, datetime
from zoneinfo import ZoneInfo


def test_chicago_midnight_cutoff():
    chicago = ZoneInfo('America/Chicago')
    cutoff = datetime(2026, 6, 10, tzinfo=chicago)

    assert cutoff.astimezone(UTC) == datetime(2026, 6, 10, 5, tzinfo=UTC)
