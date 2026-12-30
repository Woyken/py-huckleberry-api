# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!-- towncrier release notes start -->

## [0.5.3] - 2026-12-30

### Bugfixes

- Accept legacy string `lastInsightRequest` values written by older Huckleberry app versions, so child documents saved by those builds still load.
- Expose the app-written IANA `tz` on interval and health rows instead of silently ignoring it; the value now survives `to_firebase_dict`.

### Misc

- Add a redacted corpus of app-captured Firestore payloads with tests that validate them against the strict models.


## [0.5.2] - 2026-11-17

### Bugfixes

- Accept ``prefs.lastGrowthEntry`` payloads whose ``multientry_key`` is the history document ID written by the Huckleberry app. The health listener no longer rejects the health document after a growth entry is logged in the app.


## [0.5.1] - 2026-11-14

### Bugfixes

- Accept ``prefs.lastMedication`` payloads without ``isNight``. The Huckleberry app rebuilds that summary from a health data row, which omits ``isNight``, so the health listener stopped after a dose was logged in the app. ([#105](https://github.com/Woyken/py-huckleberry-api/issues/105))


## [0.5.0] - 2026-11-13

### Deprecations and Removals

- Remove the compatibility re-exports from ``huckleberry_api.api``. Names that were only importable there as a side effect of the old monolithic module must now be imported from the module that defines them: Firebase payload models and the value literals from ``huckleberry_api.firebase_types``, and input models from ``huckleberry_api.models``. ``from huckleberry_api import HuckleberryAPI`` is unchanged.

### Misc

- Bump `@babel/core` from 7.29.0 to 7.29.13 in the APK deobfuscation tooling.
- Bump aiohttp from 3.13.3 to 3.14.1.
- Bump aiohttp from 3.14.1 to 3.14.4.
- Bump certifi from 2025.11.12 to 2026.10.18.
- Bump idna from 3.11 to 3.15.
- Bump multidict from 6.7.1 to 6.9.1.
- Bump prettier from 3.8.1 to 3.10.1 in the APK deobfuscation tooling.
- Bump pyasn1 from 0.6.3 to 0.6.5.
- Bump pygments from 2.19.2 to 2.20.0.
- Bump pytest from 9.0.1 to 9.0.3.
- Bump requests from 2.32.5 to 2.33.0.
- Bump urllib3 from 2.6.3 to 2.7.0.
- Bump urllib3 from 2.7.0 to 2.8.0.
- Enable Renovate for dependency version updates.
- Serialize integration test workflow runs so they do not share the live Huckleberry account concurrently.
- Split ``api.py`` into one module per feature composed through mixins. Feature and plumbing modules are internal and prefixed with an underscore (``_sleep``, ``_feeding``, ``_solids``, ``_diaper``, ``_health``, ``_pump``, ``_activity``, ``_history``, ``_listeners``, ``_account``, ``_client``, ``_const``, ``_common``); the supported import surface is ``HuckleberryAPI``, ``firebase_types`` and ``models``. The public ``HuckleberryAPI`` interface and behavior are unchanged.
- Update `actions/checkout` to v7.
- Update `actions/setup-python` to v7.
- Update `actions/upload-artifact` to v7.
- Update `astral-sh/setup-uv` to v10.3.3.
- Update the `uv_build` backend constraint to `>=0.13.8,<0.14.0`.


## [0.4.11] - 2026-10-30

### Bugfixes

- Require ``google-api-core>=2.28.0`` so ``google-cloud-firestore>=2.30`` can be imported. ([#77](https://github.com/Woyken/py-huckleberry-api/issues/77))


## [0.4.10] - 2026-10-26

### Bugfixes

- Normalize legacy millisecond ``feedStartTime`` values when reading the nursing timer, matching the official app's seconds-or-milliseconds read tolerance. ([#51](https://github.com/Woyken/py-huckleberry-api/issues/51))


## [0.4.9] - 2026-10-22

### Features

- Add optional `notes` to `log_bottle()` and `log_nursing()`, stored on the written feed interval.
- Add optional explicit times to every live timer: `start_sleep`, `start_nursing`, `start_pump`, and `start_activity` accept `start_time`, while their `complete_*` counterparts accept `start_time`/`end_time` overrides (sleep also accepts `details`, activity derives `duration` from `end_time`). Starting a timer that is already active with `start_time` now moves its start instead of replacing the session, and an explicit end wins over a paused timer's stored end. Invalid intervals are rejected before anything is written.

### Bugfixes

- Accept batched `health/{child_uid}/data` temperature rows that omit `lastUpdated`. The app writes these entries without the field, so `list_health_entries` previously rejected the entire batch document.


## [0.4.8] - 2026-10-16

### Bugfixes

- Fix health logging failing when the app's latest temperature references a batched measurement. ([#66](https://github.com/Woyken/py-huckleberry-api/issues/66))


## [0.4.7] - 2026-09-16

### Features

- Add start, pause, resume, switch, complete, and cancel support for activity timers. ([#35](https://github.com/Woyken/py-huckleberry-api/issues/35))


## [0.4.6] - 2026-09-15

### Features

- Add child-specific medicine type listing and creation, plus medicine dose logging with all app-supported units. ([#33](https://github.com/Woyken/py-huckleberry-api/issues/33))


## [0.4.5] - 2026-09-15

### Features

- Add start, pause, resume, complete, and cancel support for pumping timers.


## [0.4.4] - 2026-09-15

### Features

- Add `get_sleep()` and `get_nursing()` for typed access to current sleep and nursing timer state.
- Add `log_temperature()` with Celsius, Fahrenheit, optional notes, and safe historical backfills.

### Bugfixes

- Allow `feed/{child_uid}/intervals` bottle rows to omit `amount`, so feeds saved without a volume validate instead of failing the whole `list_feed_intervals` query.
- Surface failed temperature, growth, and nursing history writes instead of continuing with inconsistent latest-entry summaries.
- Reject unsupported growth units and align growth and temperature history/summary payloads with live Firebase data.


## [0.4.3] - 2026-05-18

### Bugfixes

- Allow `childs/{child_id}.sweetspot.sweetSpotTimes` to contain sparse null slots so live Firebase child documents validate without raising type errors.


## [0.4.2] - 2026-04-27

### Features

- Add ability to subscribe to `child` collection containing details like Sweetspot ([#41](https://github.com/Woyken/py-huckleberry-api/issues/41))


## [0.4.1] - 2026-04-27

### Bugfixes

- Reset the sync listener Firestore client (`_listener_client`) inside `refresh_session_token()` so that listeners recreated after a token refresh use new credentials. Without this, recreated listeners reused the old credentials and silently stopped receiving updates after the first token refresh (~1 hour).


## [0.4.0] - 2026-03-24

### Features

- Added backfilled entry support for sleep, nursing, bottle, solids, diaper, potty, and growth logging, including explicit timestamp APIs for completed historical entries. ([#11](https://github.com/Woyken/py-huckleberry-api/issues/11))
- Added activity logging, interval listing, and realtime listener support.
  Changed interval range APIs to accept datetime objects instead of Unix timestamp integers. ([#12](https://github.com/Woyken/py-huckleberry-api/issues/12))


## [0.3.0] - 2026-03-15

### Features

- Added pump tracking support with strict Firebase pump models, range queries, and real-time pump listeners. Pump entries can now be logged with `log_pump(...)`, total amounts are stored using the live app's split-per-side payload shape. ([#18](https://github.com/Woyken/py-huckleberry-api/issues/18))

### Bugfixes

- Allowed breastfeed intervals to omit `leftDuration` and `rightDuration`, so `list_feed_intervals(...)` can parse Firebase entries that do not store per-side durations. ([#25](https://github.com/Woyken/py-huckleberry-api/issues/25))


## [0.2.3] - 2026-03-12

### Bugfixes

- Updated required python to 3.14
  Marked `lastUpdated` property as optional, older entries might not have this field ([#20](https://github.com/Woyken/py-huckleberry-api/issues/20))


## [0.2.2] - 2026-03-10

### Bugfixes

- Align growth Firebase models and listener handling with the live app's imperial payload shape, including composite units like `lbs.oz`, while keeping imperial growth writes on the supported field set.


## [0.2.1] - 2026-03-08

### Bugfixes

- Allow empty Firebase `prefs.last*` summary maps to validate after a child's sleep, feeding, or diaper history has been cleared. ([#deleted-last-summary-payloads](https://github.com/Woyken/py-huckleberry-api/issues/deleted-last-summary-payloads))


## [0.2.0] - 2026-03-07

### Features

- Added `HuckleberryAPI.log_potty()` for potty events stored in the shared diaper tracker; potty changes are observed through the existing diaper listener. ([#potty-api](https://github.com/Woyken/py-huckleberry-api/issues/potty-api))
- Migrate the client to strict Firebase schema models, require an injected `aiohttp` websession, and remove the separate solids interval API path.
