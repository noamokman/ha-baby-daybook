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
# The same root as it appears inside the API's own values: a query cursor that
# names a document (the ``__name__`` tie-breaker) carries it as a
# ``referenceValue``, and that value is the document's full path, not a URL.
DOCUMENT_ROOT: Final = f"projects/{FIREBASE_PROJECT_ID}/databases/(default)/documents"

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

# The activity log is no longer polled: each baby's ``dailyActions`` collection is
# held on a Firestore Listen stream. This interval is the *reconcile* clock for
# the things the stream does not carry — the membership list and a baby's growth,
# teething and daily notes — so it can be long. It keeps the option's key so
# existing entries keep their setting.
DEFAULT_POLL_INTERVAL: Final = 1800
MIN_POLL_INTERVAL: Final = 30
MAX_POLL_INTERVAL: Final = 3600

# The log is read once per baby (by listing the collection) and followed after
# that by `svt`, the server timestamp of the last write. The other two handles
# this integration used are gone server-side: a query filtered or sorted on
# `startMillis` answers 400 "requires a COLLECTION_DESC index", and the older
# `activities` collection is denied to every client — the app's own records are
# in `dailyActions`.
#
# How much of that log is held in memory. The entities read today's rows and the
# last one of each kind, and the sleep prediction reads today's naps, so a bounded
# window keeps a long-lived instance from growing with the account's history.
ACTIVITY_RETENTION_DAYS: Final = 14
# How far back a walk that *starts* from a time reaches. `svt` is stamped by
# Google's clock while the cursor comes from this host's, so the two can disagree
# by seconds; the overlap also brings back a row written in the same instant as
# the cursor. A walk that continues from a position needs no overlap: it stands
# on the last row read, so rows sharing its write time are not read again.
SVT_CURSOR_OVERLAP: Final = timedelta(minutes=10)
# Firestore page size for `documents:runQuery` and for listing a collection.
QUERY_PAGE_SIZE: Final = 300
# How many pages one incremental read may drain before returning what it has. The
# bound is a stop for a backend that keeps answering with full pages, not a budget:
# 40 pages is 12,000 rows, more than the whole collection of any account measured.
# Hitting it is not an error — the cursor moves to what was read, and the next poll
# carries on from there.
MAX_INCREMENT_PAGES: Final = 40
# The log is listed again this often, as a safety net: a `svt` poll sees an edit,
# a correction and a soft delete, but not a row that disappears from the
# collection without one.
LOG_RELIST_INTERVAL: Final = timedelta(hours=24)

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

# The app's log collection. An `activities` collection still exists in the
# project, but it is denied to every client — including the one the app itself
# signs in with — and the app no longer writes there.
COLLECTION_ACTIONS: Final = "dailyActions"
COLLECTION_GROWTH: Final = "growth"
COLLECTION_TEETHING: Final = "teething"
COLLECTION_DAILY_NOTES: Final = "dailyNotes"
COLLECTION_DA_TYPES: Final = "daTypes"

# ---------------------------------------------------------------------------
# Services
# ---------------------------------------------------------------------------
SERVICE_GET_HISTORY: Final = "get_history"

# What a caller names an activity, and the app's own type id it stands for. A
# service takes the name; the log carries the id.
SERVICE_ACTIVITIES: Final = {
    "diaper": TYPE_DIAPER,
    "sleep": TYPE_SLEEPING,
    "breastfeeding": TYPE_BREASTFEEDING,
    "bottle": TYPE_BOTTLE,
}

# How long a history answer reaches back when the caller does not say. Anything
# longer than the window we hold is answered with what there is, and says so.
HISTORY_DEFAULT_DAYS: Final = 30
# The upper bound on a history lookback, matching the selector in services.yaml.
# The selector only guides the UI: a YAML or programmatic call can send anything,
# and a lookback large enough to run off the start of the calendar raises
# OverflowError out of the subtraction rather than answering or refusing.
HISTORY_MAX_DAYS: Final = 365

# ---------------------------------------------------------------------------
# Writing to the log
# ---------------------------------------------------------------------------
#
# Read-only is the default and stays the default: an account writes to the baby's
# real log only when its options say so. That is the difference between a mistake
# here being an error and a mistake being a row a parent has to notice and delete.

CONF_ENABLE_WRITES: Final = "enable_writes"
DEFAULT_ENABLE_WRITES: Final = False

SERVICE_LOG_DIAPER: Final = "log_diaper"
SERVICE_FELL_ASLEEP: Final = "fell_asleep"
SERVICE_WOKE_UP: Final = "woke_up"
SERVICE_START_BREASTFEEDING: Final = "start_breastfeeding"
SERVICE_STOP_BREASTFEEDING: Final = "stop_breastfeeding"
SERVICE_LOG_BOTTLE: Final = "log_bottle"
SERVICE_CORRECT_DIAPER: Final = "correct_diaper"
SERVICE_ADD_NOTE: Final = "add_note"
SERVICE_DELETE_LAST: Final = "delete_last"

# The bottle bounds this integration will *offer*: the record itself tolerates a
# wider range (``MAX_VOLUME_ML``, the app's own clamp), but a service a person
# writes an automation against should refuse a number that is far more likely a
# typo than a feed. 1-500 ml covers every bottle a baby drinks.
MIN_BOTTLE_ML: Final = 1
MAX_BOTTLE_ML: Final = 500

# The app's own diaper kinds, as the two flags every reader of a diaper row uses.
# `mixed` is both flags rather than a third kind — the phone's own reader has no
# third state to render.
DIAPER_KINDS: Final = {
    "wet": (True, False),
    "dirty": (False, True),
    "mixed": (True, True),
}

# How far back a request may reach with ``minutes_ago``. Past a day we cannot
# verify what it is talking about — the log we hold is a fortnight but the app's
# own day-based screens are not — and a mistyped number would write a row in the
# wrong place rather than fail.
MAX_MINUTES_AGO: Final = 24 * 60
# How far a correction may move an end. Beyond this we are guessing, and the
# phone app's own correction UI offers nothing like it.
MAX_CORRECTION_MINUTES: Final = 3 * 60

