"""SOXTA Pulse — a local, configuration-driven website/API uptime monitor."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

VERSION = "1.0.0"


class ConfigError(ValueError):
    """An invalid or ambiguous monitor configuration."""


@dataclass(frozen=True)
class Target:
    name: str
    url: str
    timeout: float
    expected: tuple[int, ...]


@dataclass(frozen=True)
class Config:
    interval: float
    workers: int
    targets: tuple[Target, ...]


@dataclass(frozen=True)
class Result:
    name: str
    url: str
    timestamp: float
    up: bool
    status: int | None
    latency_ms: float
    error: str | None


def number(value: object, label: str, minimum: float, maximum: float) -> float:
    if type(value) not in (int, float):
        raise ConfigError(f"{label} must be a number")
    try:
        result = float(value)
    except OverflowError:
        raise ConfigError(f"{label} is out of range") from None
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise ConfigError(f"{label} must be between {minimum} and {maximum}")
    return result


def keys(obj: object, allowed: set[str], label: str) -> dict:
    if not isinstance(obj, dict):
        raise ConfigError(f"{label} must be an object")
    unknown = obj.keys() - allowed
    if unknown:
        raise ConfigError(f"{label}: unknown keys: {', '.join(sorted(unknown))}")
    return obj


def parse_config(raw: object) -> Config:
    obj = keys(raw, {"interval_seconds", "timeout_seconds", "workers", "targets"}, "config")
    interval = number(obj.get("interval_seconds", 60), "interval_seconds", 1, 86400)
    timeout = number(obj.get("timeout_seconds", 5), "timeout_seconds", 0.1, 120)
    workers = obj.get("workers", 4)
    if type(workers) is not int or not 1 <= workers <= 32:
        raise ConfigError("workers must be an integer between 1 and 32")
    targets_raw = obj.get("targets")
    if not isinstance(targets_raw, list) or not 1 <= len(targets_raw) <= 100:
        raise ConfigError("targets must contain between 1 and 100 entries")
    seen = set()
    targets = []
    for idx, raw_target in enumerate(targets_raw, 1):
        label = f"target {idx}"
        t = keys(raw_target, {"name", "url", "expected_status", "timeout_seconds"}, label)
        name = t.get("name")
        if not isinstance(name, str) or not name.strip() or name != name.strip() or len(name) > 80:
            raise ConfigError(f"{label}: name must be nonempty (up to 80 characters)")
        if not name.isprintable() or name in seen:
            raise ConfigError(f"{label}: name must be printable and unique")
        seen.add(name)
        url = t.get("url")
        if not isinstance(url, str) or len(url) > 2048 or not url or any(c.isspace() or ord(c) < 32 for c in url):
            raise ConfigError(f"{label}: invalid URL")
        try:
            parts = urlsplit(url)
            valid_url = (parts.scheme in {"http", "https"} and bool(parts.hostname)
                         and parts.username is None and parts.password is None
                         and not parts.fragment and (parts.port is None or parts.port > 0))
            # urllib expects ASCII request URLs (use percent escapes and IDNA).
            url.encode("ascii")
        except (ValueError, UnicodeError):
            valid_url = False
        if not valid_url:
            raise ConfigError(f"{label}: expected HTTP(S) URL without credentials or fragment")
        expected = t.get("expected_status", [200])
        if (not isinstance(expected, list) or not expected
                or any(type(code) is not int or not 100 <= code <= 599 for code in expected)
                or len(set(expected)) != len(expected)):
            raise ConfigError(f"{label}: expected_status must be a nonempty list of unique HTTP codes")
        try_timeout = number(t.get("timeout_seconds", timeout), f"{label} timeout_seconds", 0.1, 120)
        targets.append(Target(name, url, try_timeout, tuple(expected)))
    return Config(interval, workers, tuple(targets))


def load_config(path: Path) -> Config:
    try:
        with path.open(encoding="utf-8") as file:
            raw = json.load(file)
    except (OSError, json.JSONDecodeError, UnicodeError) as exc:
        raise ConfigError(f"cannot read config: {exc}") from exc
    return parse_config(raw)


class NoRedirect(HTTPRedirectHandler):
    """Inspect redirects as statuses; never fetch their destination automatically."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check(target: Target) -> Result:
    """Issue a GET, read response headers only, and measure elapsed time."""
    start = time.monotonic()
    status = None
    error = None
    try:
        request = Request(target.url, headers={"User-Agent": f"SOXTA-Pulse/{VERSION}",
                                              "Accept": "*/*", "Connection": "close"})
        # No implicit proxies; TLS certificate verification remains enabled.
        opener = build_opener(ProxyHandler({}), NoRedirect())
        try:
            with opener.open(request, timeout=target.timeout) as response:
                status = response.status
        except HTTPError as exc:
            # HTTPError is also a readable response object; close it explicitly.
            status = exc.code
            exc.close()
    except URLError as exc:
        error = f"network error ({type(exc.reason).__name__})"
    except (OSError, ValueError, UnicodeError) as exc:
        error = f"request error ({type(exc).__name__})"
    except Exception as exc:
        # A single malformed HTTP response must not terminate the entire cycle.
        error = f"unexpected response ({type(exc).__name__})"
    elapsed = round((time.monotonic() - start) * 1_000, 2)
    up = error is None and status in target.expected
    if error is None and not up:
        error = f"unexpected HTTP status {status}"
    return Result(target.name, target.url, time.time(), up, status, elapsed, error)


SCHEMA = """
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY,
    target TEXT NOT NULL,
    url TEXT NOT NULL,
    checked_at REAL NOT NULL,
    up INTEGER NOT NULL CHECK(up IN (0, 1)),
    http_status INTEGER,
    latency_ms REAL NOT NULL CHECK(latency_ms >= 0),
    error TEXT
);
CREATE INDEX IF NOT EXISTS checks_target_time
    ON checks(target, url, checked_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    check_id INTEGER NOT NULL REFERENCES checks(id),
    event TEXT NOT NULL CHECK(event IN ('OUTAGE', 'RECOVERY'))
);
"""


def open_db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    return db


def record(db: sqlite3.Connection, result: Result) -> str | None:
    # Serialize the read/insert pair even if two instances share a database.
    db.execute("BEGIN IMMEDIATE")
    try:
        previous = db.execute(
            "SELECT up FROM checks WHERE target=? AND url=? ORDER BY checked_at DESC, id DESC LIMIT 1",
            (result.name, result.url),
        ).fetchone()
        cursor = db.execute(
            "INSERT INTO checks (target, url, checked_at, up, http_status, latency_ms, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (result.name, result.url, result.timestamp, int(result.up), result.status,
             result.latency_ms, result.error),
        )
        transition = None
        if not result.up and (previous is None or previous[0] == 1):
            transition = "OUTAGE"
        elif result.up and previous is not None and previous[0] == 0:
            transition = "RECOVERY"
        if transition:
            db.execute("INSERT INTO events (check_id, event) VALUES (?, ?)",
                       (cursor.lastrowid, transition))
        db.commit()
        return transition
    except BaseException:
        db.rollback()
        raise


def stamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def cycle(config: Config, db: sqlite3.Connection, executor: ThreadPoolExecutor) -> bool:
    all_up = True
    for result in executor.map(check, config.targets):
        event = record(db, result)
        status = result.status if result.status is not None else "-"
        print(f"{stamp(result.timestamp)} {'UP' if result.up else 'DOWN'} {result.name!r} "
              f"HTTP={status} latency={result.latency_ms:.2f}ms"
              f"{' (' + result.error + ')' if result.error else ''}", flush=True)
        if event:
            print(f"ALERT {event}: {result.name!r}", flush=True)
        all_up &= result.up
    return all_up


def report(db: sqlite3.Connection, hours: float | None = None) -> None:
    cutoff = time.time() - hours * 3600 if hours is not None else 0
    groups = db.execute(
        "SELECT target, url, COUNT(*), SUM(up), AVG(latency_ms), MIN(latency_ms), MAX(latency_ms) "
        "FROM checks WHERE checked_at>=? GROUP BY target, url ORDER BY target, url",
        (cutoff,),
    ).fetchall()
    if not groups:
        print("No checks recorded in this period.")
        return
    print("SOXTA PULSE | HISTORY REPORT")
    print("Availability is the fraction of sampled checks that succeeded.")
    for name, url, count, success, avg, low, high in groups:
        latest = db.execute(
            "SELECT up, http_status, checked_at FROM checks WHERE target=? AND url=? AND checked_at>=? "
            "ORDER BY checked_at DESC, id DESC LIMIT 1", (name, url, cutoff),
        ).fetchone()
        print(f"{name!r}: {url}")
        print(f"  checks={count} up={success} down={count-success} availability={100*success/count:.2f}%")
        print(f"  latency_ms avg={avg:.2f} min={low:.2f} max={high:.2f} (including failed checks)")
        print(f"  latest={'UP' if latest[0] else 'DOWN'} HTTP={latest[1] or '-'} at {stamp(latest[2])}")


def show_events(db: sqlite3.Connection, limit: int) -> None:
    rows = db.execute(
        "SELECT checks.checked_at, events.event, checks.target, checks.url FROM events "
        "JOIN checks ON events.check_id=checks.id ORDER BY events.id DESC LIMIT ?", (limit,)
    ).fetchall()
    if not rows:
        print("No outage/recovery events.")
    for checked_at, event, name, url in rows:
        print(f"{stamp(checked_at)} {event} {name!r} {url}")


def cli(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--db", type=Path, default=Path("pulse.sqlite3"), help="SQLite database path")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="monitor configured targets")
    run.add_argument("--config", type=Path, default=Path("config.json"))
    run.add_argument("--once", action="store_true", help="one cycle; exit 1 if a target is down")
    summary = sub.add_parser("report", help="show sampled uptime and latency history")
    summary.add_argument("--hours", type=float, help="report only checks in the last N hours")
    events = sub.add_parser("events", help="show persisted outage/recovery alerts")
    events.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            config = load_config(args.config)
        elif args.command == "report" and args.hours is not None:
            number(args.hours, "--hours", 0.001, 876000)
        elif args.command == "events" and not 1 <= args.limit <= 10000:
            raise ConfigError("--limit must be between 1 and 10000")
        db = open_db(args.db)
        try:
            if args.command == "report":
                report(db, args.hours)
            elif args.command == "events":
                show_events(db, args.limit)
            else:
                with ThreadPoolExecutor(max_workers=config.workers) as executor:
                    while True:
                        ok = cycle(config, db, executor)
                        if args.once:
                            return 0 if ok else 1
                        # Wait between completed cycles, avoiding overlapping runs.
                        time.sleep(config.interval)
        finally:
            db.close()
    except (ConfigError, sqlite3.Error, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nSOXTA Pulse stopped.", flush=True)
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
