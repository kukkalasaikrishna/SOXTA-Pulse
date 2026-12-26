# SOXTA Pulse

**SOXTA GROUPS | R&D Project Series | v1.0.0**

A local, zero-dependency Python uptime monitor for HTTP websites and APIs. Pulse sends safe, operator-configured GET probes, measures time to response headers, records check results in SQLite, and alerts when a target first fails or recovers.

## Features

- Multiple explicitly configured HTTP/HTTPS targets, custom expected status codes, response latency, timeout and interval configuration.
- Parallel checks (bounded by the worker count); no overlapping cycles.
- Local console outage/recovery notifications and persistent event history.
- Durable SQLite check history, sample-based availability and latency summaries.
- One-shot mode with useful exit codes for scripts and automated health checks.
- TLS verification; no proxy by default, no credential-bearing URLs, and no automatic redirects.

## Run a local demo

Python **3.10 or later** is required; no packages or subscriptions are needed.

1. From this repository, copy the example config:

   ```sh
   cp config.example.json config.json
   ```

   On Windows PowerShell use `Copy-Item config.example.json config.json`.

2. In a separate terminal, serve an empty temporary directory so no private files are shared:

   ```sh
   mkdir demo-site
   python -m http.server 8080 --bind 127.0.0.1 --directory demo-site
   ```

3. Start a single health check or watch continuously:

   ```sh
   python pulse.py run --once
   python pulse.py run
   ```

4. Stop the demo HTTP server to observe an outage; restart it to observe a recovery. Stop monitoring with Ctrl+C.

5. View history and alerts:

   ```sh
   python pulse.py report
   python pulse.py report --hours 24
   python pulse.py events
   ```

   Use `python pulse.py --db other.sqlite3 report` to select a different database.

## Configuration

Edit your local `config.json`:

| Setting | Meaning | Default |
|---|---|---|
| interval_seconds | Delay after each completed cycle | 60 |
| timeout_seconds | Socket operation timeout | 5 |
| workers | Maximum parallel checks | 4 |
| targets[].name | Unique printable label | Required |
| targets[].url | HTTP(S) address, no embedded credentials or fragment | Required |
| targets[].expected_status | Exact acceptable HTTP status codes | [200] |
| targets[].timeout_seconds | Per-target timeout override | Global timeout |

Use only endpoints that you own or have permission to monitor, at a respectful polling interval. For API probes, choose an idempotent GET health endpoint. Avoid URLs containing secrets, tokens or private query strings: URLs and check results are persisted locally. HTTP redirects are not followed; to accept the redirect itself, configure its explicit status code (for example 301).

## CLI and metrics

`run --once` exits 0 when all targets are healthy, 1 if any target fails, or 2 for configuration/storage errors. Continuous mode checks until stopped. The first failed observation creates an outage event; consecutive failures do not repeat it. A subsequent healthy check creates a recovery event. No remote notifications are sent.

A check is healthy only when the HTTP status is in its expected list. Latency measures the wall-clock time from request setup until response headers or failure; it is not full page load or body verification. Availability is successful samples divided by total samples, not a precise time-weighted SLA. Each distinct name/URL pair has separate history. Socket timeouts are per operation; DNS resolution itself is OS-dependent. The database grows with every sample; prune/archive it according to your retention requirements.

## Architecture

```text
Trusted local JSON config
  -> bounded HTTP worker pool
  -> checked status and header latency
  -> transactional SQLite check/event store
  -> console alert and historical CLI reports
```

This is an educational working prototype, not a hosted monitoring service or an assertion that a production SOXTA site is currently being monitored. Pulse has no public listener, cloud deployment, external alert dispatch, authentication or distributed worker support. Add production hardening and monitoring infrastructure before relying on it for critical SLAs.

## Tests

```sh
python -m unittest discover -s tests -v
```

Tests use only local loopback HTTP servers: no internet access or third-party services needed.

The 19-test suite includes CLI checks for mixed healthy/unhealthy targets (including accepted redirects), one outage event per affected endpoint, recovery, and invalid configuration failing with exit code 2 without creating a database. These are reproducible local tests, not production uptime measurements.

**Project concept and organization:** SOXTA GROUPS.  
**Implementation:** AI-assisted prototype for the organization, December 2026.

## Official SOXTA GROUPS website

Explore our engineering portfolio and services at [SOXTA Groups Insider](https://soxta-groups-insider.web.app/).
