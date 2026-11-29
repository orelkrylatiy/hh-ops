# Upstream Sync Review — 2026-11-29

## Scope

Compared `orelkrylatiy/hh-ops` with
`s3rgeym/hh-applicant-tool` at upstream `main`:

- upstream HEAD: `409e1925d55a146156d4811d985c2288975d6b1a`
- last common upstream baseline used for the previous compatibility review:
  `01fc9211770a1d4df95c0f554d8dedd3128250e7`
- upstream changes after that baseline: 28 commits.

HH Ops has diverged substantially: multi-profile routing, deterministic apply/reply
workers, admin operations, privacy-safe daily reports and its Humanizer Framework
integration are maintained here. This review is a selective port, not a package
replacement or an upstream merge.

## Ported

1. **Android User-Agent realism**
   - Replaced random alphanumeric model identifiers with a curated set of real
     Android device model identifiers from upstream.
   - Updated generated Android OS versions to 16/17.
   - Kept HH Ops' existing version/UUID format and injectable User-Agent override.

2. **HH API request headers**
   - Added `Accept: application/json` and `X-Force-App-Access: true`.
   - Preserved `X-HH-App-Active`, language headers, finite request timeout,
     thread lock and profile-specific configured User-Agent.

3. **Bounded network resilience**
   - Added bounded retries for GET requests on connection and timeout failures.
   - Deliberately do not retry POST, PUT or DELETE after an ambiguous network
     failure. In particular, replaying an application/message POST can create
     duplicate external actions.
   - OAuth refresh still retries only when HH identifies an authentication
     failure; non-authentication 403 responses are not replayed.

4. **Incomplete resume payload handling**
   - Resume analysis now tolerates `experience: null`, an empty experience list,
     and malformed list entries without aborting the whole apply run.
   - Added regression coverage for these payloads.

5. **Telegram account statistics**
   - Added an optional, allowlisted Telegram bot under the Docker Compose
     `telegram` profile.
   - Added `/stats` for today, yesterday and seven-day summaries.
   - Added per-profile `/notify <profile|all> on|off` controls and daily
     notifications for the previous day.
   - The bot uses the existing aggregate-only daily report builder. It reads
     local logs and read-only SQLite counts; it does not call HH, include
     employer/chat text, or send application/reply actions.
   - Runtime bot settings and polling offsets are stored locally with mode 0600.
     No token or chat ID is committed.

6. **Project version**
   - Bumped HH Ops to `1.8.27`. Upstream's `2.6.2` is not our package version.

## Already Present In HH Ops

- Per-profile `client_id` / `client_secret` overrides are already passed into
  `ApiClient` and `OAuthClient`.
- Desktop and WebView User-Agent overrides are already supported through CLI,
  environment and profile config.
- The current worker already treats ambiguous authentication/chat failures
  conservatively and has a finite HTTP timeout.
- The original upstream `total_experience: null` crash site is not present in
  the current HH Ops apply flow; its resume-context code was separately hardened
  for nullable/malformed experience arrays.

## Deliberately Not Ported

- **Poetry → uv / Python >=3.12:** HH Ops intentionally supports Python 3.11,
  builds with the current Poetry metadata and tests on Python 3.11 and 3.13.
  A package-manager/runtime migration would be a separate project.
- **Upstream AI module toggles:** upstream's CLI/OpenAI module graph differs from
  HH Ops' Humanizer Framework and admin automation settings. Copying those
  flags into the current workers would create settings that do not control the
  actual production generation path.
- **Upstream logger replacement:** HH Ops has profile-specific logs, structured
  run markers, redaction and report parsing. A logger module swap would be
  high-churn with little operational gain.
- **Upstream RLock config refactor:** the local `Config` wrapper is a smaller
  dict-based implementation with locking around load/save and no equivalent
  nested accessor API. Replacing it verbatim would not map to the local design.
- **Optional OpenAI base_url and AI module toggles:** HH Ops' direct OpenAI
  client is retained for explicit CAPTCHA vision endpoints; text generation
  uses the Humanizer Framework. Implicit provider defaults or copied toggles
  would not control the actual production path and could route requests to an
  unintended endpoint.
- **Upstream CLI refactors and small command cleanup:** the local CLI is built
  around `MegaTool`, profile-aware configuration and custom WebView OAuth;
  the upstream `tool.py`/command changes do not map one-to-one.
- **Automatic retries for write methods:** rejected for duplicate-action safety.

## Validation

The sync branch adds focused tests for:

- Telegram chat allowlisting, per-profile notification settings, daily de-dup,
  seven-day aggregation and secret-safe API errors;
- HH API headers and GET-only retries, with an explicit assertion that POST is
  never replayed;
- nullable/malformed resume experience payloads.

The pull request must pass all blocking GitHub Actions checks before merge:
Automation quality, Python 3.11 tests, Python 3.13 tests, ShellCheck and Docker
build. A passing branch CI is required; the live HH accounts are not exercised
by CI and no production application/reply is sent during validation.
