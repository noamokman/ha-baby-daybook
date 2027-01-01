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

Every entity below is a reading. Turning on **Write to the log** adds three buttons (wet, dirty, both)
and three switches (Sleeping, Feeding left, Feeding right) per baby — see
[Writing to the log](#writing-to-the-log).

| Entity | Device class | Meaning |
|---|---|---|
| `binary_sensor.…_sleeping_now` | occupancy | On while a *sleeping* timer is running. Attributes: `asleep_since`, `sleep_kind` (`nap`/`night`), `next_nap_wake_up`, `predicted_bedtime` |
| `sensor.…_last_sleep_started` | timestamp | When the most recent sleep started |
| `sensor.…_last_sleep_duration` | duration (min) | Duration of the last **completed** sleep |
| `sensor.…_sleep_today` | duration (h) | Sleep that falls inside today, the way the app's own card counts it: the part of last night after midnight counts, and a running timer counts up to now |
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
`unavailable`. Either way it comes back on its own — a later reconcile that lists him again, or lets
the account read him again, is enough — so a reinstated baby needs no reload. Narrowing the selection in *Configure* reaches
the dropped babies the same way, without waiting for a reconcile — and it is committed even if the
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

## Realtime updates and Firestore read cost

Firestore's free tier allows **50,000 document reads per day**, and every read is billable, so the
integration is deliberately frugal. The app's records live in the `dailyActions` collection, and the
backend only indexes that collection on `svt`, the server timestamp of each row's last write — a
query filtered *or* sorted on `startMillis` is refused outright.

The integration **no longer polls that collection**. Each baby's log is held on a **Firestore `Listen`
stream** — the same realtime channel the phone app itself uses, spoken over the WebChannel transport,
so it needs no extra dependency — which delivers the log once and then every change, an edit and a
soft deletion within a second or two of the app making it:

* **At setup**: one listing of `dailyActions` per baby so the entities have the log immediately, and
  one full snapshot over the stream as the stream's own starting point — so the collection is read
  **twice** at startup (listing plus snapshot). The snapshot *replaces* what the listing held: a row
  that disappeared in between is in neither the snapshot nor any deletion, so merging would keep it
  forever.
* **After that, the log is not fetched again** — no per-poll reads and no once-a-day re-listing. Every
  change — a new activity, an edit, a correction, a soft deletion — arrives on the stream and is
  published at once, so it shows up in Home Assistant in seconds. A live stream is *not* free of
  charges, though: Firestore bills a read for each document a listener delivers as new or changed (a
  removal is not billed), so a stream that watches a log through a busy day costs a read per logged
  row — a trickle, not nothing.
* **A dropped stream** is reopened from its **resume token**, so only what changed while it was down is
  read back — *when there is a token to resume from*. A stream that dropped before its snapshot
  arrived, or after a server `RESET`, has none: that session asks for a fresh snapshot, which reads
  the collection again. While a stream is down the baby's payload is published as *held* (`data_stale`,
  `data_stale_since`) until it recovers — a reconcile that succeeds meanwhile does **not** clear that
  hold, because only the stream can prove nothing was missed.
* **The fallback while a stream is down** is the old read path: each reconcile reads the rows written
  since the position it last stopped at, and once the last full listing is more than a day old it
  lists the whole collection again. So an outage costs what a poll used to; a live stream costs
  nothing.
* **Every reconcile (default 30 min)**: the membership list and growth / teething / daily notes are
  re-read — they change rarely, are not on the stream, and are not the activity log. A baby whose
  stream is live is left alone by it entirely.
* Rows older than **14 days** are let go: the entities read today and the last of each kind, and the
  prediction reads today's naps, so a long-lived instance does not grow with the account's history.

The bill is now essentially the **startup read of the collection twice per baby** — the listing plus
the stream's snapshot — plus **one read per delivered change**, plus the reconcile reads every 30
minutes, and only then anything an outage adds. Where the old poll spent roughly **7,000–11,000 reads
a day per baby** on the log — the listing charged per row every day, plus two reads per poll — a baby
whose stream stays up costs its collection twice at startup, a read per logged row, and a trickle;
four babies at ~8,000 rows each cost about **64,000 startup reads** between them (the free tier resets
daily, so a restart is the expensive event, not the day).
The interval in *Configure* → options is the **reconcile** clock now, not a poll interval; the options
flow also exposes a **nap-count override** for the prediction, in case the app's
`sleepPredictionNapCount` disagrees with what your baby actually does.

## Services

### `baby_daybook.get_history`

Answers what the app's log holds for a period, out of the log the integration already keeps in
memory (the last 14 days). It reads and writes nothing, so it needs no extra setup — and it is
read-only by nature, which is why a call has to ask for its answer (`return_response`, or
`response_variable` in an automation).

| Field | Required | Meaning |
| --- | --- | --- |
| `baby` | no | Name or uid of the baby. Only needed when the account follows more than one. |
| `activity` | no | `diaper`, `sleep`, `breastfeeding` or `bottle`. Every kind when left out. |
| `days` | no | How far back to reach when no `start` is given. Defaults to 30; the log we hold is 14. |
| `start` / `end` | no | The period's bounds. `end` defaults to now; `start` to `days` before `end` (30 by default), clamped to what we hold. |

A period is a **window, not a filter on when a row started**: a sleep that began at 20:27 and ran past
midnight counts towards today, the way the app's own daily cards count it. Each row therefore reports
both its own length (`minutes` — the app's stored duration, so pauses stay excluded) and how much of
it falls inside the window (`minutes_in_window`). An answer that had to reach further back than the
log we hold says so with `truncated: true`, rather than looking like an empty period.

While the payload is **held** — the activity stream dropped, or the poll's read of the baby failed — the
answer says so with `data_stale: true` and `data_stale_since` (when it stopped being current), the same
fields the entities publish. Note this is about the payload as a whole: growth, teeth and daily notes
are a separate cache, so a metadata read that fails sets the flag while the rows below are still the
current ones. Without the flag a held log and a genuinely quiet period both look like `count: 0`.

```yaml
- action: baby_daybook.get_history
  data:
    activity: sleep
    start: "2026-12-30T00:00:00+02:00"
  response_variable: history
- action: notify.persistent_notification
  data:
    message: >-
      {{ history.totals.get('sleep', {}).get('count', 0) }} sleeps,
      {{ ((history.totals.get('sleep', {}).get('minutes', 0)) / 60) | round(1) }} h
      between {{ history.start }} and {{ history.end }}.
```

`totals` only carries the activities that were found, so a template reads it with
`.get('sleep', {})` — a window with no sleeps has no `sleep` key at all.

The response is `baby`, `baby_uid`, `start`, `end`, `retention_days`, `truncated`, `data_stale`,
`data_stale_since`, `count`, `totals` (per activity: `count` and `minutes`) and `activities` — each
with `uid`, `type`, `activity`, `start`, `end`, `in_progress`, `minutes` and `minutes_in_window`.

## Writing to the log

**The integration is read-only until you say otherwise.** Writing to the baby's real log — the log the
app on your phone shows — is an option, and it starts off: *Settings → Devices & Services → Baby
Daybook → Configure → **Write to the log***. Nothing below exists until you turn it on, and turning it
back off puts it out of service again.

Once it is on, each baby gets three **buttons** (wet, dirty, both — the app's own one-tap actions) and
three **switches**: *Sleeping*, *Feeding left* and *Feeding right*. On starts the timer, off ends it.
A feeding switch does what the app's own side buttons do: tapping the other side moves the running
session onto it, crediting the side it was on, and tapping one while nothing runs starts a session on
that side.

### The services

Every one takes `baby` (only needed when the account follows more than one), and a time as either
`minutes_ago` or `at` — never both.

| Service | Data | Writes |
| --- | --- | --- |
| `baby_daybook.log_diaper` | `kind` (`wet`/`dirty`/`mixed`), `minutes_ago` or `at` | a diaper change |
| `baby_daybook.fell_asleep` | — | starts the sleep timer, now |
| `baby_daybook.woke_up` | — | ends the running sleep |
| `baby_daybook.start_breastfeeding` | `side` (`left`/`right`) | starts a feeding session |
| `baby_daybook.stop_breastfeeding` | — | ends the running session, crediting its side |
| `baby_daybook.log_bottle` | `amount` (ml, 1–500), `minutes_ago` or `at` | a bottle |
| `baby_daybook.correct_diaper` | `kind` and/or `minutes_ago` or `at` | fixes the newest diaper |
| `baby_daybook.add_note` | `note` | a note on the newest activity |
| `baby_daybook.delete_last` | — | removes the newest activity |

```yaml
- action: baby_daybook.log_diaper
  data:
    kind: wet
    minutes_ago: 10
- action: baby_daybook.fell_asleep
```

The last three act on the **newest** row, as the server has it — not on what the integration last read.

### What it refuses, and why

A write refuses rather than guessing. It never touches the log when it does:

* a time in the future, or `minutes_ago` and `at` together;
* a correction that would move a row by more than three hours — past that you are describing a
  different event, and log a new activity instead;
* starting a sleep (or a feeding) while one is already running — a second row for one sleep is worse
  than a refusal;
* ending a sleep or a feeding that is not running;
* a bottle outside 1–500 ml;
* anything at all, while *Write to the log* is off.

**Starting or stopping a timer re-reads the server first.** A phone can tap "sleep" seconds before an
automation fires, and the integration's own copy of the log is up to a poll old: a stop written against
that copy would find nothing running and start a second sleep. So the timer services ask the backend
what is running right now, and act on that — one extra read, only when a timer actually changes.

Everything written here lands the way the app's own writes do: the same fields, and a server-stamped
write time, so the phone shows it (and the integration sees its own write come back) within seconds.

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
