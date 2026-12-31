"""Diagnostics: the raw rows and the prediction input/output, secrets redacted."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import (
    BabyDaybookConfigEntry,
    baby_is_still_selected,
    entry_follows_every_baby,
)
from .api import account_email_redacted
from .const import CONF_BABIES, CONF_EMAIL
from .coordinator import payload_held_since

TO_REDACT = {
    "accessToken",
    "access_token",
    "apiKey",
    "babyUid",
    "baby_uid",
    "email",
    "idToken",
    "id_token",
    "last_daily_note",
    "name",
    "note",
    "notes",
    "password",
    "refreshToken",
    "refresh_token",
    "selected_babies",
    "token",
    "uid",
    "userUid",
    "user_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BabyDaybookConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    runtime = entry.runtime_data
    coordinator = runtime.coordinator
    data = coordinator.data

    babies: list[dict[str, Any]] = []
    # The entry is the authority on the selection, and this file leaves Home
    # Assistant: a save that has landed but not been reloaded yet must not let a
    # child the entry no longer selects be exported alongside the new choice.
    for uid, baby in (data.babies if data else {}).items():
        if not baby_is_still_selected(entry, uid):
            continue
        summary = baby.summary
        prediction_input = None
        if summary is not None:
            prediction_input = {
                "birthdayMillis": baby.profile.get("birthdayMillis"),
                "expectedBirthdayMillis": baby.profile.get("expectedBirthdayMillis"),
                "isPremature": baby.profile.get("isPremature"),
                "sleepPredictionNapCount": baby.profile.get("sleepPredictionNapCount"),
                "nap_count_override": coordinator.nap_count_override,
                "activities": [
                    {
                        "type": activity.get("type"),
                        "startMillis": activity.get("startMillis"),
                        "endMillis": activity.get("endMillis"),
                        "deleted": activity.get("deleted"),
                    }
                    for activity in baby.activities[-50:]
                ],
            }
        held_since = payload_held_since(baby)
        babies.append(
            {
                "baby_uid": uid,
                "profile": baby.profile,
                "activity_count": len(baby.activities),
                "log_loaded": baby.log_loaded,
                "last_svt": baby.last_svt.isoformat() if baby.last_svt else None,
                "metadata_fetched_at": baby.metadata_fetched_at.isoformat()
                if baby.metadata_fetched_at
                else None,
                # A held payload must be identifiable in a support download too,
                # not only in the entity attributes — and through the same
                # timestamp the entities report, so a hold the stream alone
                # caused (``stream_stale_since``) shows up here as well instead
                # of reading as current.
                "data_stale_since": held_since.isoformat() if held_since else None,
                "prediction_input": prediction_input,
                "prediction_output": summary.prediction if summary else None,
                "prediction_error": summary.prediction_error if summary else None,
                "summary": _summary_as_dict(summary),
                "recent_activities": baby.activities[-20:],
                "growth": baby.growth[-5:],
            }
        )

    response: dict[str, Any] = {
        "entry": {
            "title": account_email_redacted(str(entry.title or "")),
            "email": account_email_redacted(
                str(entry.data.get(CONF_EMAIL) or entry.title or "")
            ),
            "selected_babies": entry.data.get(CONF_BABIES, []),
            # The effective answer for the entry the download is about, so it
            # agrees with the babies below even when a save has changed the
            # selection and the reload has not landed yet.
            "follow_every_baby": entry_follows_every_baby(entry),
            "last_update_success": coordinator.last_update_success,
            "options": entry.options,
            "poll_interval_seconds": int(
                coordinator.update_interval.total_seconds() if coordinator.update_interval else 0
            ),
            "token_expires_at": runtime.session.expires_at,
            "has_refresh_token": bool(runtime.session.refresh_token),
        },
        "babies": babies,
    }
    # Redact the *whole* response, not just the per-baby section: baby
    # identifiers, names and free-text notes are personal data, and this file
    # gets attached to public issues. Everything needed to reproduce a
    # prediction problem survives — the schedule inputs, the ages and the
    # prediction output.
    redacted = async_redact_data(response, TO_REDACT)
    # The masked form says more than a blanket "**REDACTED**" while hiding just
    # as much, so put it back over the account email.
    redacted["entry"]["email"] = account_email_redacted(
        str(entry.data.get(CONF_EMAIL) or entry.title or "")
    )
    return redacted


def _summary_as_dict(summary: Any) -> dict[str, Any] | None:
    if summary is None:
        return None
    return {
        "age_months": summary.age_months,
        "age_days": summary.age_days,
        "sleeping_now": summary.sleeping_now,
        "asleep_since": summary.asleep_since.isoformat() if summary.asleep_since else None,
        "sleep_kind": summary.sleep_kind,
        "last_sleep_started": (
            summary.last_sleep_started.isoformat() if summary.last_sleep_started else None
        ),
        "last_sleep_duration_minutes": summary.last_sleep_duration_minutes,
        "sleep_today_hours": summary.sleep_today_hours,
        "naps_today": summary.naps_today,
        "next_nap_start": summary.next_nap_start.isoformat() if summary.next_nap_start else None,
        "next_nap_end": summary.next_nap_end.isoformat() if summary.next_nap_end else None,
        "predicted_bedtime": (
            summary.predicted_bedtime.isoformat() if summary.predicted_bedtime else None
        ),
        "predicted_morning_wake_up": (
            summary.predicted_morning_wake_up.isoformat()
            if summary.predicted_morning_wake_up
            else None
        ),
        "prediction_available": summary.prediction_available,
    }
