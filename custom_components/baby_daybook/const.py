"""Constants for the Baby Daybook integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "baby_daybook"
NAME: Final = "Baby Daybook"
MANUFACTURER: Final = "DrillyApps"
MODEL: Final = "Baby Daybook"

ATTRIBUTION: Final = "Unofficial integration for the Baby Daybook app's Firebase backend"

# ---------------------------------------------------------------------------
# Firebase client configuration
#
# This is the app's PUBLIC Android client configuration (project id, API key,
# signing certificate). It ships inside every APK and is not a user secret: the
# API key alone grants nothing, the credentials below it are the Firebase
# package/certificate pair that identifies the client. Noam's own account
# password is never stored by this integration — only a refresh token.
# ---------------------------------------------------------------------------
FIREBASE_API_KEY: Final = "AIzaSyDIjjUS-7888pKeaVgNM1g2lSLOX4i6Na8"
FIREBASE_APP_ID: Final = "1:219982030553:android:588c78aad27bc244"
FIREBASE_PROJECT_ID: Final = "baby-daybook-app"
FIREBASE_STORAGE_BUCKET: Final = "baby-daybook-app.appspot.com"
ANDROID_PACKAGE_NAME: Final = "com.drillyapps.babydaybook"
ANDROID_CERTIFICATE_SHA1: Final = "F63803E1E071269A0DDAB71664A1A55F6F27F8D4"

IDENTITY_TOOLKIT_URL: Final = "https://identitytoolkit.googleapis.com/v1"
SECURE_TOKEN_URL: Final = "https://securetoken.googleapis.com/v1/token"
FIRESTORE_URL: Final = (
    f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}"
    "/databases/(default)/documents"
)

CONF_EMAIL: Final = "email"
CONF_PASSWORD: Final = "password"
CONF_REFRESH_TOKEN: Final = "refresh_token"
CONF_USER_ID: Final = "user_id"
CONF_BABIES: Final = "babies"
# "Follow every baby", including ones added to the account later. An explicit
# choice: an empty baby list must not be able to mean the same thing.
CONF_ALL_BABIES: Final = "all_babies"
CONF_POLL_INTERVAL: Final = "poll_interval"
CONF_NAP_COUNT: Final = "nap_count"

DEFAULT_POLL_INTERVAL: Final = 60
MIN_POLL_INTERVAL: Final = 30
MAX_POLL_INTERVAL: Final = 3600

# Backfill window fetched once at setup.
BACKFILL_DAYS: Final = 7
# Every poll re-reads the activities that started within this window, on top of
# anything newer. The backend can only be filtered on `startMillis` (there is no
# modification-time cursor), so a row edited or deleted in the app after it was
# first fetched stays invisible to a "newer than the newest row we hold" query.
# 48 hours is long enough to cover a correction to any entry of the current day
# and the night before it.
RECONCILE_WINDOW: Final = timedelta(hours=48)
# Firestore page size for `documents:runQuery` (the REST maximum is 1000).
QUERY_PAGE_SIZE: Final = 300

# The app's own type ids we surface as dedicated entities.
TYPE_SLEEPING: Final = "sleeping"
TYPE_BREASTFEEDING: Final = "breastfeeding"
TYPE_BOTTLE: Final = "bottle"
TYPE_PUMP: Final = "pump"
TYPE_DIAPER: Final = "diaper_change"
TYPE_FOOD: Final = "food"
TYPE_TEMPERATURE: Final = "temperature"
TYPE_MEDICINE: Final = "medicine"

FEEDING_TYPES: Final = (TYPE_BREASTFEEDING, TYPE_BOTTLE, TYPE_FOOD, TYPE_PUMP)

# The types the app runs a timer for — its ``hasDuration`` flag, taken from the
# SDK's activity-type table. Only these can be "in progress": every other type
# is a point-in-time entry that never carries an end, so a missing end there
# means "untimed", not "still running".
TIMED_TYPES: Final = frozenset(
    {
        TYPE_BREASTFEEDING,
        TYPE_SLEEPING,
        "crying",
        "tummy_time",
        "walking_outside",
        "playtime",
    }
)

COLLECTION_ACTIVITIES: Final = "activities"
COLLECTION_GROWTH: Final = "growth"
COLLECTION_TEETHING: Final = "teething"
COLLECTION_DAILY_NOTES: Final = "dailyNotes"
COLLECTION_DA_TYPES: Final = "daTypes"
