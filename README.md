# Skyfair247 full-feed tennis Telegram alerts

## Monitoring mode

No manual match list is required. Resource A reads the latest Skyfair247 all-events tennis feed and evaluates every valid event returned by that feed. It does not filter matches through `Matches.txt`, `RetainedMatches.txt`, or a Resource B manifest.

Source endpoint:

`https://sky.api247.live/api8/getskyfairallevents/2`

The feed adapter validates player names, tournament identity, score format, and current-board date. The monitoring count is the number of valid matches in the latest successful provider snapshot. It is a feed count, not a count of matches manually selected by the user.

## Alert rule

Send one Telegram notification only when all of these conditions are met:

- The match is best-of-three and the set score is exactly 1–1.
- Skyfair247 confirms the match is live in set three.
- The third set has started. A 0–0 opening snapshot is labelled `DECIDING SET STARTED`; if the first observed live snapshot is later (for example 2–2), send one clearly labelled `DECIDING SET IN PROGRESS (LATE DETECTION)` alert instead.

Do not alert for 1–1 between sets, a completed match, malformed/unknown scores, or any other set score. Known best-of-five tournaments remain excluded.

Alert identity is derived from the tournament and both player names. The event is recorded in persistent state after Telegram accepts the alert. If Telegram delivery outcome is ambiguous, the event is consumed rather than automatically resent, preventing duplicate alerts.

## Continuous monitoring and limitations

Production Resource A runs as a continuous Railway service from this repository's root Dockerfile. It polls the Skyfair247 all-events feed every 5 seconds, runs for 24 hours per process, and is restarted automatically by Railway's ALWAYS restart policy. Its alert state is persisted on the Railway volume at /data/alerted_events.json. The GitHub Actions alert workflow is disabled to prevent duplicate Telegram alerts; the separate regression and maintenance workflows remain available.

This is continuous best-effort monitoring, not a guaranteed always-on service. Railway restarts, upstream feed update latency, provider outages, and Telegram delivery can create gaps. It cannot guarantee an exact alert SLA.

The adapter currently uses the Skyfair247 all-events endpoint. Monitoring every valid row returned by this endpoint does not independently prove that the endpoint contains every competition or every match shown anywhere on the Skyfair247 website. Provider coverage must be validated against the website separately.

## State and diagnostics

- Railway stores `/data/alerted_events.json` on the persistent service volume for per-match alert deduplication.
- `logs/watchlist_diag.jsonl` records the full-feed scan count and the deciding-set decision for each returned match.
- Workflow artifacts retain the diagnostic log for 14 days.
- Resource A no longer depends on the Resource B watchlist refresh or cleanup workflow.

## Required Railway service variables

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`
- `ODDS_API_KEY` (optional until the paid Odds-API.net entitlement is activated)

Keep credentials only in Railway variables. Never commit them to source files or logs.

## Health checks

Railway runtime logs should show:

- `RESOURCE_A_MONITORING_MODE FULL_SKYFAIR247_FEED`
- `RESOURCE_A_LIVE_FEED_MATCHES` with the count from each poll
- `FULL_FEED_SCAN` diagnostic records
- `TELEGRAM_SENT_DECIDING_SET` only when a qualifying match is accepted by Telegram

A successful deployment proves only that the code started. It does not prove that the upstream feed is complete, that a match was eligible, or that an iPhone displayed a notification. Check Telegram receipt on the device when an alert is sent.

## Three-hour deep-audit recovery loop

The Production Regression Guard runs every three hours and compiles production modules before running the alert, identity, cleanup, and watchlist regression tests. When a scheduled audit fails, the separate Deep Audit Failure Recovery workflow automatically retries only the failed jobs once. If the retry also fails, it creates or updates one persistent GitHub issue with the failing job names, run link, commit, and a repair checklist. This avoids silently ignoring recurring failures and prevents an unlimited retry loop.

The recovery workflow is deliberately bounded: it can retry a failed audit, but it does not autonomously rewrite application code or merge speculative patches. A persistent code defect must be corrected on a separate branch/PR, then pass the full regression suite before merge. Provider outages, missing upstream data, and external service failures are reported rather than disguised as code repairs. Strict player/tournament identity, exact Betfair runner attribution, stale-data rejection, and duplicate-alert safeguards must never be weakened to make a test pass.

This loop applies only to the tennis repository. It does not modify the separate cricket monitor.

## Odds-API.net tennis volume snapshots

Skyfair247 remains the only deciding-set trigger. Odds-API.net is used only as the volume data source. The first Telegram deciding-set alert is sent immediately after the strict Skyfair247 trigger is confirmed; the volume provider is queried only after Telegram accepts that alert, so slow discovery or a provider entitlement error cannot delay the trigger notification.

For an exact, fresh, in-play Betfair Match Odds market, the workflow sums the provider-published `traded_volume_by_price` sizes for each named runner:
- Player A volume: aggregate traded volume published for Player A's runner.
- Player B volume: aggregate traded volume published for Player B's runner.
- Total match volume: Player A volume + Player B volume.

This is aggregate runner traded volume. It is not a directional BACK/LAY calculation. Available BACK/LAY liquidity, market-level totals, guessed runner mappings, and stale snapshots are never substituted. The market must resolve uniquely to the exact two players; otherwise the Telegram message displays `PLAYER VOLUMES: UNAVAILABLE`. The same Telegram message is refreshed every 2 minutes. Provider snapshots older than 120 seconds are rejected.

The provider account must have live Betfair exchange snapshot entitlement. Successful `/me` authentication alone does not prove that the account can access live snapshots; an HTTP 403 from the snapshot endpoint is reported as unavailable and cannot be repaired by changing alert logic.

### Required GitHub Actions secret

- `ODDS_API_KEY` — the Odds-API.net API key in this tennis repository's GitHub Actions secrets.

The tennis integration is isolated to this repository. Cricket's Railway service and code are not modified.
