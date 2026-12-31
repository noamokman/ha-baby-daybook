"""The ``get_history`` service.

The service answers out of the log the coordinator already holds, so these tests
set up a real entry (with a fake API) and call the registered service — the
answer, the refusals and the registration are all the integration's, not a
hand-built payload's.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import ClassVar
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.baby_daybook.const import (
    ACTIVITY_RETENTION_DAYS,
    CONF_ALL_BABIES,
    CONF_BABIES,
    DOMAIN,
    SERVICE_GET_HISTORY,
)

from .test_init import ADAM, FakeApi, change_page, setup_entry, with_svt

TZ = ZoneInfo("Asia/Jerusalem")

SERVICE = SERVICE_GET_HISTORY


class RowsApi(FakeApi):
    """A fake whose log is whatever the test put in ``rows``."""

    rows: ClassVar[list[dict]] = []

    async def async_list_actions(self, session, baby_uid):
        self.listing_calls.append(baby_uid)
        return [dict(row) for row in type(self).rows]

    async def async_list_actions_changed_since(
        self, session, baby_uid, since=None, *, position=None, limit=None
    ):
        self.changed_calls.append((baby_uid, since))
        self.changed_positions.append(position)
        page = change_page(type(self).rows, baby_uid, since, position, limit)
        self.changed_row_counts.append(len(page.rows))
        return page


def at(day_offset: int, hour: int, minute: int = 0) -> int:
    """Epoch millis for a local clock time, ``day_offset`` days from today."""
    day = dt_util.now().astimezone(TZ).date() + timedelta(days=day_offset)
    return int(datetime.combine(day, time(hour, minute), tzinfo=TZ).timestamp() * 1000)


def moment(day_offset: int, hour: int, minute: int = 0) -> datetime:
    """The same clock time as an aware datetime, for a service argument."""
    day = dt_util.now().astimezone(TZ).date() + timedelta(days=day_offset)
    return datetime.combine(day, time(hour, minute), tzinfo=TZ)


NIGHT_SLEEP = {
    "uid": "s1",
    "type": "sleeping",
    "startMillis": at(-1, 20),
    "endMillis": at(0, 6),
}
DIAPER = {"uid": "d1", "type": "diaper_change", "startMillis": at(0, 7), "pee": 1}
BOTTLE = {"uid": "b1", "type": "bottle", "startMillis": at(0, 8), "volume": 150}

# A window that holds all three without depending on the hour the suite runs at:
# the fixtures are dated from the real clock, so "today so far" would not do.
TODAY = {"start": moment(0, 0), "end": moment(0, 12)}


async def _call(hass, **data):
    return await hass.services.async_call(
        DOMAIN, SERVICE, data, blocking=True, return_response=True
    )


@pytest.fixture
def rows(monkeypatch):
    """A log of one night's sleep, one diaper and one bottle."""
    the_rows = with_svt([dict(NIGHT_SLEEP), dict(DIAPER), dict(BOTTLE)])
    monkeypatch.setattr(RowsApi, "rows", the_rows)
    return the_rows


async def test_the_answer_is_a_period_not_a_start_filter(hass, monkeypatch, rows):
    """A sleep that began yesterday evening belongs to today's window.

    This is the rule the app's own card follows and the reason the service does
    not filter on when a row *started*: six of those ten hours are after
    midnight, and a caller asking for today wants them.
    """
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(hass, **TODAY)

    assert response["baby"] == "Adam"
    assert response["count"] == 3
    assert [row["uid"] for row in response["activities"]] == ["s1", "d1", "b1"]

    sleep = response["activities"][0]
    assert sleep["activity"] == "sleep"
    assert sleep["in_progress"] is False
    assert sleep["minutes"] == 600.0  # the sleep's own length, 20:00 → 06:00
    assert sleep["minutes_in_window"] == 360.0  # 00:00 → 06:00 of it

    assert response["totals"]["sleep"] == {"count": 1, "minutes": 360.0}


async def test_a_row_without_an_end_is_a_moment_and_is_not_timed(
    hass, monkeypatch, rows
):
    """A diaper has no length; it is listed and contributes no minutes."""
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(hass, activity="diaper", **TODAY)

    assert response["count"] == 1
    diaper = response["activities"][0]
    assert diaper["uid"] == "d1"
    assert diaper["minutes"] is None
    assert diaper["minutes_in_window"] == 0.0
    assert response["totals"] == {"diaper": {"count": 1, "minutes": 0.0}}


async def test_a_running_timer_is_reported_as_running(hass, monkeypatch):
    """A sleep the app has not stopped yet still answers, and says so."""
    now = dt_util.now()
    monkeypatch.setattr(
        RowsApi,
        "rows",
        with_svt(
            [
                {
                    "uid": "r1",
                    "type": "sleeping",
                    "startMillis": int((now - timedelta(minutes=30)).timestamp() * 1000),
                    "inProgress": 1,
                }
            ]
        ),
    )
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(
        hass, start=now - timedelta(hours=2), end=now + timedelta(minutes=5)
    )

    running = response["activities"][0]
    assert running["in_progress"] is True
    assert running["end"] is None
    # From half an hour ago up to the moment the call itself ran: the seconds
    # between this line and the service's own clock are the only slack.
    assert running["minutes_in_window"] == pytest.approx(30, abs=0.1)


async def test_the_activity_filter_narrows_the_answer(hass, monkeypatch, rows):
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    sleep = await _call(hass, activity="sleep", **TODAY)
    bottle = await _call(hass, activity="bottle", **TODAY)

    assert [row["uid"] for row in sleep["activities"]] == ["s1"]
    assert [row["uid"] for row in bottle["activities"]] == ["b1"]


async def test_a_window_with_nothing_in_it_answers_nothing(hass, monkeypatch, rows):
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(hass, start=moment(-10, 0), end=moment(-9, 0))

    assert response["count"] == 0
    assert response["activities"] == []
    assert response["totals"] == {}


async def test_a_soft_deleted_row_is_not_served(hass, monkeypatch, rows):
    """The app deletes by flag; a tombstone must never reach a caller."""
    for row in rows:
        if row["uid"] == "d1":
            row["deleted"] = 1
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(hass, **TODAY)

    assert "d1" not in [row["uid"] for row in response["activities"]]


async def test_a_request_reaching_past_the_held_log_says_so(hass, monkeypatch, rows):
    """Asking for longer than we hold is answered, and reports the shortfall."""
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(hass, days=60)

    assert response["truncated"] is True
    assert response["retention_days"] == ACTIVITY_RETENTION_DAYS
    start = datetime.fromisoformat(response["start"])
    assert start >= dt_util.now() - timedelta(days=ACTIVITY_RETENTION_DAYS, minutes=1)


async def test_a_window_inside_the_held_log_is_not_truncated(hass, monkeypatch, rows):
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(hass, **TODAY)

    assert response["truncated"] is False


async def test_start_after_end_is_refused(hass, monkeypatch, rows):
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    with pytest.raises(ServiceValidationError):
        await _call(hass, start=moment(0, 12), end=moment(0, 6))


async def test_an_unknown_baby_is_refused(hass, monkeypatch, rows):
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    with pytest.raises(ServiceValidationError):
        await _call(hass, baby="Nobody", **TODAY)


async def test_two_babies_need_to_be_named(hass, monkeypatch):
    """A call that could mean either baby is refused, not decided by luck."""
    monkeypatch.setattr(
        RowsApi, "babies", [dict(ADAM), {**ADAM, "uid": "bella01", "name": "Bella"}]
    )
    monkeypatch.setattr(
        RowsApi,
        "rows",
        with_svt(
            [
                dict(NIGHT_SLEEP),
                {**NIGHT_SLEEP, "uid": "s2", "startMillis": at(0, 3), "endMillis": at(0, 4)},
            ]
        ),
    )
    await setup_entry(
        hass,
        monkeypatch,
        api_class=RowsApi,
        **{CONF_BABIES: [], CONF_ALL_BABIES: True},
    )

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, **TODAY)
    assert "Adam" in str(err.value) and "Bella" in str(err.value)

    named = await _call(hass, baby="Bella", **TODAY)
    assert named["baby"] == "Bella"
    assert named["count"] == 2  # the overnight sleep and the morning nap


async def test_a_caller_must_ask_for_the_answer(hass, monkeypatch, rows):
    """The service is read-only: a call that ignores its answer is a mistake."""
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, SERVICE, dict(TODAY), blocking=True)


async def test_the_service_goes_when_the_last_entry_does(hass, monkeypatch, rows):
    entry = await setup_entry(hass, monkeypatch, api_class=RowsApi)
    assert hass.services.has_service(DOMAIN, SERVICE)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert not hass.services.has_service(DOMAIN, SERVICE)
