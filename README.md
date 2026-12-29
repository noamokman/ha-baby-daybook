<p align="center">
  <img src="custom_components/baby_daybook/brand/icon.png" alt="Baby Daybook" width="128">
</p>

# Baby Daybook for Home Assistant

An unofficial Home Assistant integration for [Baby Daybook](https://babydaybook.app)
(DrillyApps), the baby tracker Android app (`com.drillyapps.babydaybook`).

It reads the same Firebase backend the phone app uses — there is **no official API** — and
surfaces the app's own **sleep-prediction engine**: whether the baby is asleep right now,
when the next nap starts, and, while he is asleep, the time the app expects him to wake up.

> **Unofficial and unsupported.** This integration talks to a private backend that
> DrillyApps owns. It can break the moment the app ships an update. It is read-only: it
> never writes to the database, so the phone app keeps syncing normally.

## Installation (HACS)

1. HACS → Integrations → ⋮ → *Custom repositories* → add
   `https://github.com/noamokman/ha-baby-daybook` as an *Integration*.
2. Install **Baby Daybook**, restart Home Assistant.
3. Settings → Devices & Services → *Add integration* → **Baby Daybook** → sign in with the
   same email and password you use in the app.

### Signing in with Google, Facebook or Apple

The integration signs in the way the app's account system does — email and password — so an
account created with *Sign in with Google* (or Facebook, or Apple) has no password to give it yet.
Baby Daybook's own sign-in screen is where you add one:

1. In the Baby Daybook app, open the sign-in screen (an account that already has a password uses
   **Forgot password** there instead).
2. Choose **“e-mail me a link to set a password”**.
3. Open the mail Baby Daybook sends to that address and set a password.
4. Come back to Home Assistant and add the integration with **that email and password**.

That *adds* a password to the same account: Google sign-in in the app keeps working, the phones may
ask you to sign in once more afterwards, and Home Assistant still stores only a refresh token —
never the password.

The config flow signs in once and stores **only the Firebase refresh token**, never your
password. If the account has several babies you pick which ones to expose, or turn on
"Follow every baby" to include the whole account — and any baby added to it later. An empty
list on its own is refused rather than read as "everything": exposure is never widened by a
form that reads like it narrows it. Each baby becomes one Home Assistant device. If the
session is revoked later, Home Assistant asks you to sign in again (reauth) rather than
silently going stale.

An account that is only *invited* to a baby works the same way — Baby Daybook shares the log with
it, and so does this integration. If the account cannot read a baby the app can (a declined invite,
a baby removed from the account), Home Assistant raises a repair notice naming it instead of
showing an empty integration.

The integration itself runs on Home Assistant **2025.3 or newer** (see `hacs.json`), but it ships its
icon in a local `brand/` folder — a mechanism Home Assistant added in **2026.3**. On 2025.3 through
2026.2 everything works and Home Assistant shows its generic placeholder instead of the app icon.

## Entities

One device per baby; entity ids are `…_<baby>_<sensor>`, e.g. `sensor.adam_next_nap_wake_up`.

| Entity | Device class | Meaning |
|---|---|---|
| `binary_sensor.…_sleeping_now` | occupancy | On while a *sleeping* timer is running. Attributes: `asleep_since`, `sleep_kind` (`nap`/`night`), `next_nap_wake_up`, `predicted_bedtime` |
| `sensor.…_last_sleep_started` | timestamp | When the most recent sleep started |
| `sensor.…_last_sleep_duration` | duration (min) | Duration of the last **completed** sleep |
| `sensor.…_sleep_today` | duration (h) | Total sleep logged today (a running timer counts up to now) |
| `sensor.…_naps_today` | — | Sleeps started today |
| `sensor.…_next_nap_starts` | timestamp | Start of the next predicted nap (the in-progress one while asleep) |
| `sensor.…_next_nap_wake_up` | timestamp | End of that nap — **the projected wake-up while he is asleep** |
| `sensor.…_predicted_bedtime` | timestamp | Tonight's predicted bedtime |
| `sensor.…_predicted_morning_wake_up` | timestamp | Predicted morning wake-up |
| `sensor.…_age_months` / `…_age_days` | — | Age, using the expected birthday for a premature baby |
| `sensor.…_last_feeding`, `…_feeds_today`, `…_bottle_volume_today` | timestamp / count / volume (mL) | Feeding |
| `sensor.…_last_diaper`, `…_diapers_today_wet`, `…_diapers_today_dirty` | timestamp / count | Diapers |
| `sensor.…_last_temperature`, `…_last_medication` | temperature (°C) / timestamp | Health |
| `sensor.…_weight`, `…_height`, `…_head_circumference` | kg / cm / cm | Latest growth measurement per metric |
| `sensor.…_teeth_erupted` | count | Erupted teeth |
| `sensor.…_last_daily_note` | — | Most recent non-empty daily note |

Growth and temperature values are always metric — the app's `convertUnits` flag only changes
how the phone displays them.

### When there is no prediction

The app's schedules only cover **2 to 59 months**. Outside that window (and if the birthday or
the app's nap count is missing) the four prediction entities report **`unavailable`**, with the
reason in their `reason` attribute — deliberately not `unknown`, because a dashboard reading
`unknown` would show "asleep 0 min ago".

When every nap of the day is behind us, `next_nap_starts` / `next_nap_wake_up` are `unknown`
for the rest of the day: the app's forecast only covers today, and inventing tomorrow's would
be a different (wrong) prediction.

### When a reading is held

A read that fails for one baby does not hold the others back. That baby keeps the payload it
already had, and every one of its entities says so: `data_stale: true` with `data_stale_since`
set to when the hold started, alongside the usual attributes — so an automation can tell the
latest reading from the last good one instead of trusting both.

A baby the account stops listing, or that the app no longer lets the account read, is a
decision a retry cannot change: it is dropped rather than held, and its entities become
`unavailable`. Either way it comes back on its own — a later poll that lists him again, or lets
the account read him again, is enough — so a reinstated baby needs no reload. Narrowing the selection in *Configure* reaches
the dropped babies the same way, without waiting for a poll — and it is committed even if the
remaining babies cannot be read at that moment, or if the session needs to be signed in again.

## How the prediction works

`predictSleepSchedule` of the unofficial
[`@kamilio/baby-daybook-sdk`](https://github.com/kamilio/baby-daybook-sdk) has been ported
verbatim to Python in `custom_components/baby_daybook/sleep.py` — the 42-entry schedule table,
the age buckets, the nearest-nap-count tie break, the 5-minute rounding grid, and the rule that
shifts the remaining naps and bedtime by the wake window after a nap that actually happened.
It is *not* a reimplementation, and it is not "improved".

That claim is enforced: `tools/golden/generate-golden.mjs` runs the real SDK over the cases in
`tests/golden/cases.json` (ages 2-59 months, 0-6 naps, recorded naps, a mid-nap running timer,
soft-deleted and future rows, a premature baby, and both DST-change days in Asia/Jerusalem) and
writes `tests/golden/expected.json`. `tests/test_sleep_prediction.py` asserts the Python port
matches it **field-for-field, epoch millis included**.

Regenerate after changing the port or the SDK version:

```bash
cd tools/golden
npm install
TZ=Asia/Jerusalem node generate-golden.mjs
```

## Polling and Firestore read cost

Firestore's free tier allows **50,000 document reads per day**, and every read is billable, so the
integration is deliberately frugal. The app's records live in the `dailyActions` collection, and the
backend only indexes that collection on `svt`, the server timestamp of each row's last write — a
query filtered *or* sorted on `startMillis` is refused outright. So the log is read like this:

* **At setup, and once a day after that**: one full listing of `dailyActions` per baby, page by page.
  That costs one read per row — ~8,000 for a two-year-old — *every day*, not once.
* **Every poll (default 60 s)**: 1 read for the baby profile, plus one `runQuery` for the rows written
  after the row the last read stopped at — normally an empty answer, 0 rows. The position, not the
  newest write time, is what the next poll asks from: a row that shares a write time with the last one
  read is not asked for twice.
* **A burst of writes** (a bulk edit in the app, or a restore that stamps many rows within seconds):
  read once, one read per row; the walk then stands past the burst and the next poll reads nothing. One
  read stops at 40 pages (12,000 rows), so a backlog larger than that is finished over the next polls —
  until one of them reaches the end, that baby's payload is published as held rather than current.
* **Every 10 minutes**: growth / teething / daily notes are re-read (they change rarely).
* Rows older than **14 days** are let go: the entities read today and the last of each kind, and the
  prediction reads today's naps, so a long-lived instance does not grow with the account's history.

Following `svt` is also what makes an edit, a correction and a deletion in the app arrive here at
all: every write bumps it, so the changed row comes back in the next poll instead of waiting for a
reload. The once-a-day listing is the safety net for the one thing a write cannot announce — a row
that leaves the collection without one.

That is not the whole bill, because the listing is charged per row and runs whatever the poll
interval is. Per baby per day it works out as **one read per row in the collection, plus two reads per
poll** — the profile and the `svt` query (a query costs a read even when it matches nothing) — plus
the metadata reads every 10 minutes. At the default 60 s that is **2 × 1,440 = 2,880**, so on the
account this was built against (~4,400 rows) roughly **7,000 reads/day per baby**, and a two-year-old's
~8,000 rows puts it near **11,000**. Slower polling divides only the poll half: the daily listing costs
what the collection costs however rarely it runs. Comfortable inside Firestore's 50,000/day free tier —
a few babies, not free — and every row an increment returns is billed on top. The poll interval in
*Configure* → options is what sets the polling half; the options flow also exposes a **nap-count
override** for the prediction, in case the app's `sleepPredictionNapCount` disagrees with what your
baby actually does.

## Troubleshooting

* **"Incorrect email or password"** — if you sign in to the app with Google, Facebook or Apple, that
  account has no password yet: choose *“e-mail me a link to set a password”* on the app's sign-in
  screen, set one, and enter it here. Setting it does not change how you sign in to the app.
* **The integration is added but the baby has no entities** — look for a repair notice: it names the
  baby and the backend's reason. The usual cause is that the account may no longer read that baby
  (a declined invite, or a baby that was removed in the app), which the integration cannot fix from
  here — check in the app that this account can still see the baby's log.
* **Everything unavailable after a while** — the session was revoked; use *Reconfigure* to sign in
  again.
* **Prediction entities unavailable for a newborn or an older toddler** — expected; the app's
  schedules start at 2 months and stop at 59.
* Before opening an issue, download **diagnostics** from the integration page: it contains the
  raw rows for the babies the entry currently selects, the prediction input and output, and a
  redacted view of everything else.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -r requirements_test.txt
TZ=Asia/Jerusalem .venv/bin/python -m pytest -q
.venv/bin/python -m ruff check .
```

`pytest-homeassistant-custom-component` currently pins Home Assistant **2026.10.4**; the tests run
against that version rather than whatever your Home Assistant install runs.

## Licence

MIT. Not affiliated with DrillyApps.
