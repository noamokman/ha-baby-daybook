"""The ``get_history`` service.

The service answers out of the log the coordinator already holds, so these tests
set up a real entry (with a fake API) and call the registered service — the
answer, the refusals and the registration are all the integration's, not a
hand-built payload's.

The rows below are the **raw** shape the backend returns, deliberately: an
``endMillis`` of ``0`` for a running timer, ``duration`` rather than
``storedDuration``, ``0``/``1`` booleans. Normalising them is the service's job,
and a fixture that arrived pre-normalised hid that once already.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time, timedelta
from typing import ClassVar
from zoneinfo import ZoneInfo

import pytest
import voluptuous as vol
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.baby_daybook.const import (
    ACTIVITY_RETENTION_DAYS,
    CONF_ALL_BABIES,
    CONF_BABIES,
    CONF_ENABLE_WRITES,
    CONF_REFRESH_TOKEN,
    CONF_USER_ID,
    DOMAIN,
    HISTORY_MAX_DAYS,
    MAX_BOTTLE_ML,
    SERVICE_FELL_ASLEEP,
    SERVICE_GET_HISTORY,
    SERVICE_LOG_BOTTLE,
    SERVICE_LOG_DIAPER,
    SERVICE_START_BREASTFEEDING,
    SERVICE_STOP_BREASTFEEDING,
    SERVICE_WOKE_UP,
)
from custom_components.baby_daybook.coordinator import BabyData
from custom_components.baby_daybook.services import _freshness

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


# Raw rows, as the app writes them: a finished night sleep carrying the app's own
# duration, a diaper and a bottle that carry no end at all.
NIGHT_SLEEP = {
    "uid": "s1",
    "type": "sleeping",
    "startMillis": at(-1, 20),
    "endMillis": at(0, 6),
    "duration": 600 * 60 * 1000,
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
    assert sleep["minutes"] == 600.0  # the app's own duration for the sleep
    assert sleep["minutes_in_window"] == 360.0  # 00:00 → 06:00 of it

    assert response["totals"]["sleep"] == {"count": 1, "minutes": 360.0}


async def test_a_raw_running_timer_is_normalised_before_it_is_filtered(
    hass, monkeypatch
):
    """The app stores a running timer as ``endMillis: 0``, not as a missing end.

    Read raw, that is an activity finished in 1970, and the window filter drops
    it — the row is invisible exactly while it is the live one.
    """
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
                    "endMillis": 0,
                    "inProgress": 1,
                }
            ]
        ),
    )
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(
        hass, start=now - timedelta(hours=2), end=now + timedelta(minutes=5)
    )

    assert response["count"] == 1
    running = response["activities"][0]
    assert running["uid"] == "r1"
    assert running["in_progress"] is True
    assert running["end"] is None
    # From half an hour ago up to the moment the call itself ran: the seconds
    # between this line and the service's own clock are the only slack.
    assert running["minutes_in_window"] == pytest.approx(30, abs=0.1)


async def test_a_pause_inside_the_window_is_excluded(hass, monkeypatch):
    """A wholly-contained activity keeps the app's duration, pauses removed."""
    monkeypatch.setattr(
        RowsApi,
        "rows",
        with_svt(
            [
                {
                    "uid": "bf1",
                    "type": "breastfeeding",
                    "startMillis": at(0, 2),
                    "endMillis": at(0, 3),
                    "duration": 30 * 60 * 1000,  # only 30 of those 60 minutes were fed
                    "pauseMillis": 30 * 60 * 1000,
                }
            ]
        ),
    )
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(hass, **TODAY)

    feeding = response["activities"][0]
    assert feeding["minutes"] == 30.0
    assert feeding["minutes_in_window"] == 30.0
    assert response["totals"]["breastfeeding"] == {"count": 1, "minutes": 30.0}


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
    assert response["truncated"] is False


async def test_a_window_older_than_what_we_hold_is_answered_empty(
    hass, monkeypatch, rows
):
    """Clamping a wholly expired window would invert it and report a fiction."""
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(hass, start=moment(-20, 0), end=moment(-19, 0))

    assert response["count"] == 0
    assert response["truncated"] is True
    assert datetime.fromisoformat(response["start"]) < datetime.fromisoformat(
        response["end"]
    )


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


async def test_days_looks_back_from_the_end_of_the_window(hass, monkeypatch, rows):
    """`days` is a lookback, so it still applies when only an end is given."""
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    end = moment(-2, 12)
    response = await _call(hass, end=end, days=1)

    assert datetime.fromisoformat(response["start"]) == end - timedelta(days=1)


async def test_a_row_straddling_the_oldest_edge_of_the_window_is_still_held(
    hass, monkeypatch
):
    """The held window is bounded by a row's span, not by where it started.

    A sleep that began before the 14-day cutoff and ran past it is part of the
    window; retaining rows by ``startMillis`` alone dropped it, so the oldest edge
    of any answer had a hole exactly where a long row crossed it.
    """
    cutoff = dt_util.now() - timedelta(days=ACTIVITY_RETENTION_DAYS)
    monkeypatch.setattr(
        RowsApi,
        "rows",
        with_svt(
            [
                {
                    "uid": "edge",
                    "type": "sleeping",
                    "startMillis": int((cutoff - timedelta(hours=2)).timestamp() * 1000),
                    "endMillis": int((cutoff + timedelta(hours=1)).timestamp() * 1000),
                }
            ]
        ),
    )
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    response = await _call(hass, start=cutoff, end=dt_util.now())

    assert response["count"] == 1
    assert response["activities"][0]["uid"] == "edge"
    assert response["activities"][0]["minutes_in_window"] == pytest.approx(60, abs=0.1)


async def test_a_lookback_a_date_cannot_hold_is_refused(hass, monkeypatch, rows):
    """`days` is bounded by the schema, and the arithmetic under it is guarded.

    The selector in ``services.yaml`` caps the number at 365 for the UI only: a
    YAML or programmatic call can send anything. Unbounded, a huge lookback raised
    ``OverflowError`` out of the subtraction — an unexpected error rather than an
    answer or a refusal.
    """
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    with pytest.raises(vol.Invalid):
        await _call(hass, days=HISTORY_MAX_DAYS + 1)

    # And a lookback the schema allows still underflows from an `end` near the
    # start of the calendar, so the subtraction itself has to answer for that.
    with pytest.raises(ServiceValidationError):
        await _call(hass, end=datetime(1, 1, 5, tzinfo=UTC), days=HISTORY_MAX_DAYS)


async def test_a_date_the_local_zone_cannot_hold_is_refused(hass, monkeypatch, rows):
    """Converting to the local zone runs off the calendar on its own.

    A lookback is not the only impossible date: the first instant of year 1 in a
    zone behind UTC, and the last of 9999 in one ahead of it, overflow the
    conversion — before any subtraction happens.
    """
    await setup_entry(hass, monkeypatch, api_class=RowsApi)
    year_one = datetime(1, 1, 1, tzinfo=UTC)
    end_of_time = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
    today = datetime(2026, 6, 1, tzinfo=UTC)

    # The zone is process-global, so it is put back however this ends.
    original = dt_util.get_default_time_zone()
    try:
        # Behind UTC, the first instant of year 1 underflows.
        dt_util.set_default_time_zone(ZoneInfo("America/New_York"))
        with pytest.raises(ServiceValidationError):
            await _call(hass, start=year_one, end=today)

        # Ahead of it, the last of 9999 overflows.
        dt_util.set_default_time_zone(ZoneInfo("Asia/Jerusalem"))
        with pytest.raises(ServiceValidationError):
            await _call(hass, end=end_of_time)

        # The same year-1 instant is representable ahead of UTC, which is the
        # point: the date is not impossible, its conversion is what cannot be done.
        # `end` is the fixture's, not "now": the rows include today's 07:00 and
        # 08:00, so a default end would make the count depend on the run time.
        assert (await _call(hass, start=year_one, end=TODAY["end"]))["count"] == 3
    finally:
        dt_util.set_default_time_zone(original)


async def test_a_held_log_says_so(hass, monkeypatch, rows):
    """A held payload must not read as a quiet period.

    When the stream drops or a read fails the last good rows still answer, so a
    window with nothing in it and a window that could not be read both come back as
    `count: 0`. The entities publish `data_stale`/`data_stale_since` for exactly
    that; an automation reading the service has to get them too.
    """
    entry = await setup_entry(hass, monkeypatch, api_class=RowsApi)

    fresh = await _call(hass, **TODAY)
    assert fresh["data_stale"] is False
    assert fresh["data_stale_since"] is None

    held_since = dt_util.utcnow() - timedelta(minutes=25)
    entry.runtime_data.coordinator.data.babies[ADAM["uid"]].stream_stale_since = (
        held_since
    )

    held = await _call(hass, **TODAY)
    assert held["data_stale"] is True
    assert datetime.fromisoformat(held["data_stale_since"]) == held_since
    # The last good rows are still the answer — the flag is what reports that.
    assert held["count"] == 3


async def test_start_after_end_is_refused(hass, monkeypatch, rows):
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    with pytest.raises(ServiceValidationError):
        await _call(hass, start=moment(0, 12), end=moment(0, 6))


async def test_an_unknown_baby_is_refused(hass, monkeypatch, rows):
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    with pytest.raises(ServiceValidationError):
        await _call(hass, baby="Nobody", **TODAY)


async def test_a_deselected_baby_cannot_be_asked_about(hass, monkeypatch):
    """The entry decides who is exposed, and its word is final immediately.

    A narrowed selection keeps the dropped baby in the loaded coordinator until
    the reload it scheduled lands; a caller must not reach it in between, which
    is the same guard the entities and diagnostics use.
    """
    monkeypatch.setattr(
        RowsApi, "babies", [dict(ADAM), {**ADAM, "uid": "bella01", "name": "Bella"}]
    )
    monkeypatch.setattr(RowsApi, "rows", with_svt([dict(NIGHT_SLEEP)]))
    entry = await setup_entry(
        hass,
        monkeypatch,
        api_class=RowsApi,
        **{CONF_BABIES: [], CONF_ALL_BABIES: True},
    )

    # Hold the reload the entry schedules: without it the window is a few
    # microseconds wide and the coordinator drops the baby before a call could
    # reach it, which would make this pass for the wrong reason.
    monkeypatch.setattr(
        hass.config_entries, "async_schedule_reload", lambda *args, **kwargs: None
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_ALL_BABIES: False, CONF_BABIES: [ADAM["uid"]]}
    )
    await hass.async_block_till_done()
    # The entry no longer selects Bella, and the coordinator still holds her.
    assert "bella01" in entry.runtime_data.coordinator.data.babies

    with pytest.raises(ServiceValidationError):
        await _call(hass, baby="Bella", **TODAY)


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


async def test_the_service_survives_a_reload(hass, monkeypatch, rows):
    """A reload unloads the last entry and sets it up again without re-running the
    domain's setup — so the service has to come back with the entry, or an options
    save would take `get_history` away until a restart."""
    entry = await setup_entry(hass, monkeypatch, api_class=RowsApi)

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.services.has_service(DOMAIN, SERVICE)
    response = await _call(hass, **TODAY)
    assert response["baby"] == "Adam"


# ---------------------------------------------------------------------------
# More than one account
# ---------------------------------------------------------------------------


async def _second_account(hass, *, user_id="user-456", all_babies=False):
    """A second account on the same instance, following the same babies."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"{user_id}@example.com",
        data={
            CONF_REFRESH_TOKEN: f"refresh-token-{user_id}",
            CONF_USER_ID: user_id,
            CONF_BABIES: [] if all_babies else [ADAM["uid"]],
            CONF_ALL_BABIES: all_babies,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_two_accounts_following_one_baby_are_one_baby(hass, monkeypatch, rows):
    """The same baby read by two accounts is one baby, not an ambiguity.

    Naming the uid used to be refused with advice to name the baby — advice that
    could not help, because a name matches both entries just as the uid does.
    """
    await setup_entry(hass, monkeypatch, api_class=RowsApi)
    await _second_account(hass)

    by_name = await _call(hass, baby="Adam", **TODAY)
    assert by_name["baby"] == "Adam"
    assert by_name["count"] == 3
    # The uid resolves, and so does leaving it out: one baby is one baby.
    assert (await _call(hass, baby=ADAM["uid"], **TODAY))["count"] == 3
    assert (await _call(hass, **TODAY))["count"] == 3


async def test_two_accounts_with_different_babies_still_need_a_name(hass, monkeypatch):
    """Collapsing by uid must not turn a real ambiguity into a lucky guess."""
    monkeypatch.setattr(
        RowsApi, "babies", [dict(ADAM), {**ADAM, "uid": "bella01", "name": "Bella"}]
    )
    monkeypatch.setattr(RowsApi, "rows", with_svt([dict(NIGHT_SLEEP)]))
    # Both accounts follow both babies, so the ambiguity is genuinely between two
    # children rather than two entries holding the same one.
    await setup_entry(
        hass,
        monkeypatch,
        api_class=RowsApi,
        **{CONF_BABIES: [], CONF_ALL_BABIES: True},
    )
    await _second_account(hass, all_babies=True)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, **TODAY)
    assert "Adam" in str(err.value) and "Bella" in str(err.value)

    assert (await _call(hass, baby="Bella", **TODAY))["baby"] == "Bella"


def test_a_live_payload_outranks_a_held_one_and_the_less_stale_wins():
    """How one entry's copy of a baby is chosen when two accounts have it.

    A connected stream owns the log, so it comes first; between held payloads the
    one that stopped being current later is the more recent read; and a payload
    that was never held is the freshest of all.
    """
    now = dt_util.utcnow()
    live = BabyData(uid=ADAM["uid"], stream_live=True)
    fresh = BabyData(uid=ADAM["uid"])
    recently_held = BabyData(uid=ADAM["uid"], stream_stale_since=now)
    long_held = BabyData(uid=ADAM["uid"], stream_stale_since=now - timedelta(hours=2))

    assert _freshness(live) > _freshness(fresh)
    assert _freshness(fresh) > _freshness(recently_held)
    assert _freshness(recently_held) > _freshness(long_held)


async def test_an_entry_setting_up_puts_the_service_back_if_another_removes_it(
    hass, monkeypatch
):
    """An entry that is still setting up does not count as loaded.

    So a second account being set up while the only loaded entry is removed finds
    the service gone at its own unload, and would finish setup without it — until
    a restart. The re-registration after the platforms are forwarded closes that.
    """
    first = await setup_entry(
        hass, monkeypatch, api_class=RowsApi, **{CONF_BABIES: [ADAM["uid"]]}
    )
    monkeypatch.setattr(RowsApi, "rows", with_svt([dict(NIGHT_SLEEP)]))

    release = asyncio.Event()
    started = asyncio.Event()

    class Held(RowsApi):
        """Holds its first listing, so the test can act mid-setup."""

        async def async_list_actions(self, session, baby_uid):
            started.set()
            await release.wait()
            return [dict(row) for row in type(self).rows]

    monkeypatch.setattr("custom_components.baby_daybook.BabyDaybookApi", Held)
    second = MockConfigEntry(
        domain=DOMAIN,
        title="second@example.com",
        data={
            CONF_REFRESH_TOKEN: "refresh-token-2",
            CONF_USER_ID: "user-456",
            CONF_BABIES: [ADAM["uid"]],
        },
    )
    second.add_to_hass(hass)
    setup = hass.async_create_task(hass.config_entries.async_setup(second.entry_id))

    for _ in range(50):
        if started.is_set():
            break
        await asyncio.sleep(0)
    assert started.is_set(), "the second entry never reached its first read"

    # The whole point: the first entry's unload finds no *other loaded* entry —
    # the second is still in setup — and takes the service with it. Nothing here
    # may block on the whole loop: the second entry's setup task is deliberately
    # held, and waiting for it would wait for the event below.
    assert await hass.config_entries.async_unload(first.entry_id)
    for _ in range(20):
        await asyncio.sleep(0)
    assert not hass.services.has_service(DOMAIN, SERVICE)

    release.set()
    assert await setup
    await hass.async_block_till_done()

    assert hass.services.has_service(DOMAIN, SERVICE)
    assert (await _call(hass, **TODAY))["count"] == 1


# ---------------------------------------------------------------------------
# Writing to the log
# ---------------------------------------------------------------------------

# A sleep the phone started: no end, the flag set, running since last night.
RUNNING_SLEEP = {
    "uid": "s-running",
    "type": "sleeping",
    "startMillis": at(-1, 20),
    "endMillis": 0,
    "inProgress": 1,
    "duration": 0,
}


async def _write(hass, service: str, **data):
    """Call a write service the way an automation does."""
    return await hass.services.async_call(DOMAIN, service, data, blocking=True)


def _commits(api_class=RowsApi):
    """Every write the fake API was asked to make, oldest first."""
    return api_class.instances[-1].commits


async def test_a_write_is_refused_while_the_account_is_read_only(hass, monkeypatch, rows):
    """Read-only is the default, and the refusal points at the way out.

    The last assertion is the one that matters: a refusal that wrote the row
    anyway would pass a test that only looked at the exception.
    """
    await setup_entry(hass, monkeypatch, api_class=RowsApi)

    with pytest.raises(ServiceValidationError) as err:
        await _write(hass, SERVICE_LOG_DIAPER, kind="wet")
    assert "read-only" in str(err.value)

    with pytest.raises(ServiceValidationError):
        await _write(hass, SERVICE_FELL_ASLEEP)
    with pytest.raises(ServiceValidationError):
        await _write(hass, SERVICE_WOKE_UP)

    assert _commits() == []


async def test_logging_a_diaper_writes_one_record_in_the_apps_shape(
    hass, monkeypatch, rows
):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    before = int(dt_util.utcnow().timestamp() * 1000)
    await _write(hass, SERVICE_LOG_DIAPER, kind="mixed")
    after = int(dt_util.utcnow().timestamp() * 1000)

    assert len(_commits()) == 1
    path, write = _commits()[0]
    fields = write["fields"]
    assert path == f"babyData/babyUid_{ADAM['uid']}/dailyActions/{fields['uid']}"
    assert fields["type"] == "diaper_change"
    # `mixed` is both flags, which is how the app's own reader shows it.
    assert fields["pee"] is True
    assert fields["poo"] is True
    assert fields["inProgress"] is False
    assert before <= fields["startMillis"] <= after
    # A create asserts that it is one, so a uid collision fails rather than merges.
    assert write["exists"] is False


async def test_a_diaper_can_be_logged_a_stated_time_ago(hass, monkeypatch, rows):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    before = int(dt_util.utcnow().timestamp() * 1000)
    await _write(hass, SERVICE_LOG_DIAPER, kind="wet", minutes_ago=30)

    fields = _commits()[0][1]["fields"]
    assert before - 30 * 60_000 <= fields["startMillis"] <= before - 30 * 60_000 + 2_000


async def test_a_time_given_twice_and_a_time_in_the_future_are_refused(
    hass, monkeypatch, rows
):
    """Both ways of naming a time at once is a contradiction, not a preference."""
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    with pytest.raises(ServiceValidationError) as err:
        await _write(
            hass,
            SERVICE_LOG_DIAPER,
            kind="wet",
            minutes_ago=5,
            at=dt_util.now(),
        )
    assert "not both" in str(err.value)

    with pytest.raises(ServiceValidationError):
        await _write(
            hass,
            SERVICE_LOG_DIAPER,
            kind="wet",
            at=dt_util.now() + timedelta(hours=1),
        )

    assert _commits() == []


async def test_a_timer_that_is_already_running_is_read_from_the_server(
    hass, monkeypatch, rows
):
    """The guard reads the server, not the coordinator, before it writes.

    The running sleep is put on the *server* after setup, so the coordinator has
    never seen it — which is exactly the phone-started-a-timer-seconds-ago case
    the card asks about. A guard that consulted the coordinator would let both of
    these through.
    """
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    monkeypatch.setattr(RowsApi, "rows", with_svt([dict(RUNNING_SLEEP)]))
    assert RowsApi.instances[-1].commits == []

    with pytest.raises(ServiceValidationError) as err:
        await _write(hass, SERVICE_FELL_ASLEEP)
    assert "already asleep" in str(err.value) or "has been asleep" in str(err.value)
    # It read the log to find that out, and wrote nothing.
    assert RowsApi.instances[-1].listing_calls
    assert _commits() == []


async def test_waking_up_ends_the_sleep_the_server_says_is_running(
    hass, monkeypatch, rows
):
    """A stop ends *that* row: same document, end filled in, flag cleared."""
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    monkeypatch.setattr(RowsApi, "rows", with_svt([dict(RUNNING_SLEEP)]))

    await _write(hass, SERVICE_WOKE_UP)

    assert len(_commits()) == 1
    path, write = _commits()[0]
    assert path == f"babyData/babyUid_{ADAM['uid']}/dailyActions/{RUNNING_SLEEP['uid']}"
    fields = write["fields"]
    assert fields["inProgress"] is False
    assert fields["endMillis"] > RUNNING_SLEEP["startMillis"]
    assert fields["duration"] == fields["endMillis"] - RUNNING_SLEEP["startMillis"]
    # A change to a record that exists is merged, so fields we did not name stay.
    assert write["merge"] is True
    assert write["exists"] is None


async def test_waking_up_with_no_running_sleep_is_refused(hass, monkeypatch, rows):
    """The night's sleep in the fixtures is over; waking up has nothing to end."""
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    with pytest.raises(ServiceValidationError) as err:
        await _write(hass, SERVICE_WOKE_UP)
    assert "not asleep" in str(err.value)
    assert _commits() == []


# A feeding the phone started, on the left, last night.
RUNNING_FEED = {
    "uid": "f-running",
    "type": "breastfeeding",
    "startMillis": at(-1, 20),
    "endMillis": 0,
    "inProgress": 1,
    "side": "left",
    "duration": 0,
}


async def test_starting_a_feeding_writes_the_side_it_was_given(hass, monkeypatch, rows):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    await _write(hass, SERVICE_START_BREASTFEEDING, side="right")

    assert len(_commits()) == 1
    fields = _commits()[0][1]["fields"]
    assert fields["type"] == "breastfeeding"
    assert fields["side"] == "right"
    assert fields["inProgress"] is True
    # Nothing is credited until it stops: a session that has just begun has fed
    # for no measurable time.
    assert fields["leftDuration"] == 0
    assert fields["rightDuration"] == 0


async def test_a_side_the_app_does_not_have_is_refused(hass, monkeypatch, rows):
    """`both` is a pump's state, not a feeding side, and the schema says so."""
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    with pytest.raises(vol.Invalid):
        await _write(hass, SERVICE_START_BREASTFEEDING, side="both")

    assert _commits() == []


async def test_a_feeding_session_already_running_is_not_started_again(
    hass, monkeypatch, rows
):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    monkeypatch.setattr(RowsApi, "rows", with_svt([dict(RUNNING_FEED)]))

    with pytest.raises(ServiceValidationError) as err:
        await _write(hass, SERVICE_START_BREASTFEEDING, side="right")
    assert "already" in str(err.value) or "has been feeding" in str(err.value)
    assert _commits() == []


async def test_stopping_a_feeding_credits_the_side_it_was_on(hass, monkeypatch, rows):
    """The whole session goes to the side that was fed, which is what the app
    shows — and what keeps the side totals adding up to the session."""
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )
    monkeypatch.setattr(RowsApi, "rows", with_svt([dict(RUNNING_FEED)]))

    await _write(hass, SERVICE_STOP_BREASTFEEDING)

    assert len(_commits()) == 1
    path, write = _commits()[0]
    assert path == f"babyData/babyUid_{ADAM['uid']}/dailyActions/{RUNNING_FEED['uid']}"
    fields = write["fields"]
    assert fields["inProgress"] is False
    assert fields["leftDuration"] == fields["endMillis"] - RUNNING_FEED["startMillis"]
    # Only the side that was fed is named: the write is masked, so the other side
    # stays exactly as the app has it.
    assert "rightDuration" not in fields


async def test_logging_a_bottle_writes_the_volume(hass, monkeypatch, rows):
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    before = int(dt_util.utcnow().timestamp() * 1000)
    await _write(hass, SERVICE_LOG_BOTTLE, amount=120, minutes_ago=15)

    fields = _commits()[0][1]["fields"]
    assert fields["type"] == "bottle"
    assert fields["volume"] == 120
    assert before - 15 * 60_000 <= fields["startMillis"] <= before - 15 * 60_000 + 2_000


async def test_a_bottle_outside_the_range_is_refused(hass, monkeypatch, rows):
    """500 ml is a big feed; 5000 is a typo with a decimal point in it.

    The boundary is asserted as a number rather than as ``MAX_BOTTLE_ML + 1``: a
    test that reads the constant it is pinning moves with it, and would pass just
    as happily with the bound raised to a litre.
    """
    await setup_entry(
        hass, monkeypatch, api_class=RowsApi, options={CONF_ENABLE_WRITES: True}
    )

    for amount in (0, 501):
        with pytest.raises(vol.Invalid):
            await _write(hass, SERVICE_LOG_BOTTLE, amount=amount)
    assert _commits() == []

    # And the top of the range is an ordinary feed that goes through.
    await _write(hass, SERVICE_LOG_BOTTLE, amount=MAX_BOTTLE_ML)
    assert _commits()[0][1]["fields"]["volume"] == 500
