"""Has the weekly token-route refresh stopped reaching main? (agreed 2026-12-04)

    uv run --no-project python -I -S scripts/check_token_route_freshness.py

ESIOS_TOKEN is used by one job only: the server's weekly maintenance run
(Sundays 12:00 Europe/Madrid, scripts/weekly_maintenance.sh), whose token
route refreshes Data/esios_prices.json and commits it a few minutes after
12:00 (docs/calendar.md, section 2). A token REE has blocked, or a fetcher that
exits 0 with zero days, appends nothing; before this check that surfaced about
eight days late, on the second failed Sunday's cross-check. This check makes it
the same day.

THE RULE: the newest delivery date in Data/esios_prices.json, as main has it
now, must be on or after the most recent Sunday whose 13:00 on Madrid's clock
has passed. Before 13:00 on a Sunday that is the previous Sunday. Each entry's
date is read strictly as dd/mm/yyyy (two digits, two digits, four digits, a real
calendar day); the dates are parsed, never counted, because the file stores a
day as a dense list of 23, 24 or 25 prices and its positions shift on the
clock-change days. Sundays are computed on Madrid's clock with zoneinfo, so the
rule never has to be rewritten when the clocks change.

WHAT IS READ: main as it is when the check runs, not the commit the run was
created at. The check fetches main (three tries), logs the commit it judged,
and reads the file from that commit. The clock is read AFTER main is read, so
a check whose fetch crosses Sunday 13:00 judges the snapshot against the new
Sunday. All git work ends within 75 seconds (DEADLINE), so the result line is
printed inside the workflow step's 2-minute bound.

Exit codes: 0 fresh; 1 stale ("token-route data on main is stale; latest X;
expected Sunday Y"); 2 the check cannot judge: main could not be fetched, the
file is missing, is not JSON, is empty, holds a date that is not a strict
dd/mm/yyyy calendar day, holds a date after tomorrow on Madrid's clock (a date
from the future would hide a stale file), or the zone database is missing.
Both 1 and 2 fail the workflow run, and the red-main alert reports it.

What it cannot see: whether the refreshed prices are right (the two-route
cross-check is that), and a refresh that reached main and was then lost from
it. Standard library only.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import date, datetime, time as clock, timedelta, timezone

PATH = "Data/esios_prices.json"
CUTOFF = clock(13, 0)                        # Sunday 13:00 Madrid: the refresh commits about 12:10
SUNDAY = 6                                   # date.weekday()
FETCH_TRIES = 3
FETCH_WAIT = 10                              # seconds between fetch tries
GIT_TIMEOUT = 30                             # seconds for one git command, at most
# All git work ends within DEADLINE seconds of the check's start, so the result
# line is printed well inside the workflow step's 2-minute bound: the other 45
# seconds are for uv to start Python before this script runs. A git command
# never starts with less than MIN_TRY seconds left: the check says it ran out
# of time instead (exit 2).
DEADLINE = 75
MIN_TRY = 5
STRICT_DATE = re.compile(r"[0-9]{2}/[0-9]{2}/[0-9]{4}")
PREFIX = "token-route-freshness:"


class CannotJudge(Exception):
    """Exit 2: the check cannot judge, which is never a pass."""


def _madrid():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Europe/Madrid")
    except Exception:
        raise CannotJudge("the Europe/Madrid zone cannot be read (is the time-zone database installed?)") from None


def expected_sunday(now: datetime) -> date:
    """The most recent Sunday, on Madrid's calendar, whose 13:00 Madrid is at
    or before `now` (an aware instant)."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    zone = _madrid()
    today = now.astimezone(zone).date()
    sunday = today - timedelta(days=(today.weekday() - SUNDAY) % 7)
    if datetime.combine(sunday, CUTOFF, tzinfo=zone) > now:
        sunday -= timedelta(days=7)
    return sunday


def parse_day(text: object) -> date:
    """One entry's date, strictly dd/mm/yyyy and a real calendar day."""
    if not isinstance(text, str) or not STRICT_DATE.fullmatch(text):
        raise CannotJudge(f"a date that is not strictly dd/mm/yyyy: {text!r}")
    try:
        return datetime.strptime(text, "%d/%m/%Y").date()
    except ValueError:
        raise CannotJudge(f"a date that is not a calendar day: {text!r}") from None


def latest_day(raw: bytes, now: datetime) -> date:
    """The newest delivery date in the file's bytes. Every entry must carry a
    strict date; none may be after tomorrow on Madrid's clock."""
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise CannotJudge(f"{PATH} is not JSON") from None
    if not isinstance(data, list) or not data:
        raise CannotJudge(f"{PATH} is not a non-empty list of days")
    days = []
    for entry in data:
        if not isinstance(entry, dict) or "date" not in entry:
            raise CannotJudge(f"{PATH} holds an entry without a date")
        days.append(parse_day(entry["date"]))
    newest = max(days)
    tomorrow = now.astimezone(_madrid()).date() + timedelta(days=1)
    if newest > tomorrow:
        raise CannotJudge(f"{PATH} holds a date after tomorrow ({newest.isoformat()}), "
                          "which would hide a stale file")
    return newest


def judge(newest: date, now: datetime) -> tuple[int, str]:
    want = expected_sunday(now)
    if newest >= want:
        return 0, (f"FRESH: latest {newest.isoformat()}; expected Sunday {want.isoformat()} "
                   "or later")
    return 1, (f"token-route data on main is stale; latest {newest.isoformat()}; "
               f"expected Sunday {want.isoformat()}")


class Deadline:
    """Seconds left of the check's git budget, on a monotonic clock."""

    def __init__(self, seconds: float = DEADLINE, _clock=time.monotonic):
        self._clock = _clock
        self._end = _clock() + seconds

    def left(self) -> float:
        return self._end - self._clock()

    def bound(self, what: str) -> float:
        """The timeout for the next git command: at most GIT_TIMEOUT, never
        past the deadline, and never less than MIN_TRY (exit 2 instead)."""
        left = self.left()
        if left < MIN_TRY:
            raise CannotJudge(f"no time left to {what} (the check's {DEADLINE} s deadline)")
        return min(GIT_TIMEOUT, left)


def _git(*args: str, cwd: str | None = None, timeout: float = GIT_TIMEOUT) -> bytes:
    try:
        done = subprocess.run(("git", *args), cwd=cwd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CannotJudge(f"git {args[0]} timed out after {timeout:.0f} s") from None
    if done.returncode != 0:
        raise CannotJudge(f"git {args[0]} failed (exit {done.returncode})")
    return done.stdout


def read_main(cwd: str | None = None, _sleep=time.sleep, deadline: Deadline | None = None) -> tuple[str, bytes]:
    """Fetch main as it is now (three tries, all inside the deadline) and read
    the file from it: (commit, bytes)."""
    deadline = deadline or Deadline()
    try:
        sha = _fetch_main(cwd, _sleep, deadline)
    except CannotJudge as why:
        raise CannotJudge(f"{why} (no snapshot of main was identified, so this run "
                          "has no \"main at\" line)") from None
    print(f"{PREFIX} main at {sha}", flush=True)
    timeout = deadline.bound(f"read {PATH}")
    try:
        raw = _git("show", f"{sha}:{PATH}", cwd=cwd, timeout=timeout)
    except CannotJudge:
        raise CannotJudge(f"{PATH} cannot be read from main at {sha}") from None
    return sha, raw


def _fetch_main(cwd: str | None, _sleep, deadline: Deadline) -> str:
    """Fetch main (three tries) and return the fetched commit."""
    for i in range(1, FETCH_TRIES + 1):
        try:
            # Only main is fetched, so FETCH_HEAD is main whatever the checkout's
            # HEAD is. No --depth: on the runner the checkout is already shallow,
            # and a depth here would make a full clone shallow (seen on a laptop).
            _git("fetch", "--no-tags", "origin", "main", cwd=cwd, timeout=deadline.bound("fetch main"))
            break
        except (CannotJudge, OSError) as why:
            if isinstance(why, CannotJudge) and str(why).startswith("no time left"):
                raise
            print(f"{PREFIX} fetch of main failed (try {i} of {FETCH_TRIES})", flush=True)
            if i == FETCH_TRIES:
                raise CannotJudge("main could not be fetched") from None
            if deadline.left() - FETCH_WAIT < MIN_TRY:
                raise CannotJudge(f"main could not be fetched within the check's {DEADLINE} s deadline") from None
            _sleep(FETCH_WAIT)
    sha = _git("rev-parse", "--verify", "FETCH_HEAD^{commit}", cwd=cwd,
               timeout=deadline.bound("read the fetched commit")).decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise CannotJudge("the fetched commit cannot be read")
    return sha


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def main(argv: list[str] | None = None, *, clock=_utc_now, read=read_main) -> int:
    if argv:
        print(f"{PREFIX} CANNOT JUDGE: no arguments are taken", flush=True)
        return 2
    try:
        _sha, raw = read()
        at = clock()                 # AFTER the read: the snapshot is judged at its own time
        code, line = judge(latest_day(raw, at), at)
    except CannotJudge as why:
        print(f"{PREFIX} CANNOT JUDGE: {why}", flush=True)
        return 2
    except Exception as exc:  # noqa: BLE001 — anything unforeseen is exit 2, never a pass or a stale
        print(f"{PREFIX} CANNOT JUDGE: {type(exc).__name__}", flush=True)
        return 2
    print(f"{PREFIX} {line}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
