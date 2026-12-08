#!/usr/bin/env python3
"""The kickers' shared core: start a market's writer when a push finds its next receipt missing.

Register D-44 (JP, jp-kicker.yml, entry point scripts/jp_kicker.py) and the ERCOT
kicker (ercot-kicker.yml, entry point scripts/ercot_kicker.py; design agreed with
Codex 2026-12-07, five rounds). GitHub has created both writers' scheduled runs
hours late, and on some days none started inside the market's commit window, so
those days got no receipt. Pushes are on time: a workflow that a push starts is
created within seconds. The server pushes Data/ to main several times a day, so
each kicker rides on those pushes. It runs on every push to main that changes
Data/ outside Data/jp and Data/ercot (the writers' own pushes start workflows,
and must not loop back).

Each market (MARKETS) is: its writer workflow, its receipts file, its zone, its
window on that zone's wall clock [opens, last start), and the words of its
outcome lines. JP's window is [00:00, 09:50) Tokyo time, which is exactly the
[15:00, 00:50) UTC it has always been (Tokyo keeps no summer time). ERCOT's is
[00:00, 09:30) Chicago time, on the America/Chicago clock, so CST, CDT and the
change days come from the zone and never from a fixed offset; 09:30 is the
agreed last start before the 10:00 CT close. The day it commits for is the
market's local date of the attempt's start, plus one.

THE TIME it decides on is when THIS ATTEMPT started: `run_started_at` of
/actions/runs/{GITHUB_RUN_ID}/attempts/{GITHUB_RUN_ATTEMPT}, whose
`run_attempt` must be this attempt's (a re-run of the run must never lend its
start to an older attempt, or the other way round). red-main reads the same
field from the run list, so both agree on whether a run was inside the window
(red_main_alert's kicker targets).

Every run that reaches the decision prints EXACTLY ONE outcome line,
`<market>-kicker: OUTCOME=<word>`. A run cut by its step bound before it prints,
a job cancelled by its job bound, and a run never created (no push) print none.
A green skip or an accepted start can coexist with a missed receipt: the
receipt is judged from main and the push record, never from this line.

  outside-window    the attempt started outside the market's window: nothing
                    to do. Green, and red-main does not count it either way.
  skipped-receipt   the next day's PRIMARY receipt is already on main, read
                    from main fetched in this run, not from the commit that
                    started it.
  skipped-active    a run of the writer has not finished: any status but
                    `completed` counts, so a status this file has never heard
                    of is taken as running (the safe side). That includes a
                    drill, a key probe, an old rung, and a run only finishing
                    its failure email. Every run is read, page by page, not
                    just the newest. Starting another would queue it behind
                    that run, or replace a run already waiting (GitHub keeps
                    one pending run per concurrency group). The line names
                    each such run and how long it has existed. A run
                    unfinished for more than six hours (no real run takes
                    that: the writers' tick jobs are bounded at 20 and 22
                    minutes) is STUCK, and that is `failed`, not a skip: it
                    would make every window skip.
  dispatched        GitHub accepted the start of the writer on main. That
                    acceptance alone decides this outcome; the started run's
                    id comes from GitHub's answer when it gives one, and is
                    otherwise logged as unknown. The line also gives the UTC
                    time the accepted request was SENT ("POST sent"), so the
                    writer run can be tied to it later (two minutes after,
                    for a start whose id is unknown).
  failed            something it needed could not be read or done, or
                    anything unexpected happened, or the window closed before
                    the start could be asked for (below). It exits 1, so the
                    run is red and red-main reports it.

THE LIVE CLOCK. Immediately before each start request (the 422 fallback
included), the market's clock NOW must still be on the attempt's basis day and
before the window's last start. An attempt that started inside the window but
would ask after that is `failed` ("aged out"), and asks nothing. The budget
below starts inside this script, after checkout and setup, so an attempt that
started some minutes before the last start can age out too.

Every outcome but `failed` exits 0. A correct skip is never red. It uses the
job's own token: `actions: write` to start the writer, `contents: read` to
fetch and to read runs. GitHub starts no workflow from an event made with that
token, except workflow_dispatch and repository_dispatch, so this dispatch is
the one start it can make. Reads of GitHub's API are tried three times when
GitHub cannot be reached or answers 5xx or 429; the start itself is asked once
(a start that may have been accepted is never asked for twice), except that a
422 refusal of the run-details request is asked once more without it. The
whole run has one deadline (DEADLINE seconds, well inside the workflow step's
bound), with RESERVE seconds kept back so this script always prints its own
outcome line; after an accepted start the answer's body is waited for at most
BODY_READ seconds. A STATED LIMIT: the deadline bounds each socket operation,
so an answer that keeps trickling bytes can outlive it; then the workflow
step's own 4-minute bound ends the run as `failure` (red, reported by
red-main) with no OUTCOME line in its log. The start is the REST call behind
`gh workflow run <writer> --ref main`, made directly so the outcome rests on
GitHub's own answer code and the run's id comes back with it
(`return_run_details`). It never ticks, never writes a receipt and never
pushes. Requests go to GitHub's API only; a redirect anywhere else is refused,
so the token never leaves it. The receipt fetch passes no --depth: run in a
full clone (a person's), a depth would make the clone shallow for every
worktree sharing it (incident 2026-12-05); on a runner the checkout is shallow
already.

Stdlib-only, like red_main_alert.py. No address or credential lives in this
file: the token comes from the job's environment and is never printed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time as clock_time, timedelta, timezone
from zoneinfo import ZoneInfo

PRIMARY = ("battery-2h2h-persistence", "1")      # loop.STRATEGIES' primary, the heartbeat's key
FINISHED = "completed"                           # the one status that is not "still going"
API = "https://api.github.com"
PER_PAGE = 100
MAX_PAGES = 50                                   # 5000 runs; more than that is not read as complete
FETCH_TRIES = 3
FETCH_RESERVE = 40      # seconds the run-list read leaves for the receipt fetch after it
GET_TRIES, GET_WAIT = 3, 5                       # GitHub API reads: tries, seconds between
DEADLINE = 150          # seconds for the whole decision; the workflow step's own bound is 4 min
RESERVE = 10            # seconds kept back at the end, to print the outcome line
BODY_READ = 5           # at most this long reading the answer to an ACCEPTED start
POST_MIN = 20           # a start is asked for only with at least this many seconds left
STUCK = timedelta(hours=6)                       # an unfinished writer run older than this is stuck


@dataclass(frozen=True)
class Market:
    """One kicker: its writer, receipts and window (see the module docstring)."""
    key: str              # "jp", "ercot": the outcome lines' prefix is f"{key}-kicker"
    name: str             # "JP", "ERCOT": as in "JP day 2026-12-08"
    workflow: str         # the writer's workflow file
    receipts: str         # the receipts file on main
    zone: ZoneInfo        # the market's clock
    opens: clock_time     # the window opens (inclusive), on that clock
    last: clock_time      # the last start (exclusive), on that clock
    window_text: str      # how the outcome line names the window


MARKETS = {
    "jp": Market("jp", "JP", "jp.yml", "Data/jp/receipts.jsonl", ZoneInfo("Asia/Tokyo"),
                 clock_time(0, 0), clock_time(9, 50), "15:00-00:50 UTC"),
    "ercot": Market("ercot", "ERCOT", "ercot.yml", "Data/ercot/receipts.jsonl", ZoneInfo("America/Chicago"),
                    clock_time(0, 0), clock_time(9, 30), "00:00-09:30 Chicago time"),
}


class Failed(Exception):
    """Something the decision needed could not be read or done."""


class Deadline:
    """One budget for the whole run. Every network call and every git command
    takes its time limit from what is left, keeping RESERVE seconds back, so
    the outcome line is always printed by this script and never cut off by
    the workflow step's bound; past the budget, the call is not made and the
    run fails (OUTCOME=failed). Retries stop when the time left would not
    cover the wait and another call."""
    def __init__(self, seconds: float = DEADLINE, *, _clock=time.monotonic):
        self._clock = _clock
        self.end = _clock() + seconds

    def left(self, keep: float = 0) -> float:
        """Seconds left, less RESERVE and less `keep` (time promised to a
        later step)."""
        return self.end - self._clock() - RESERVE - keep

    def bound(self, want: float, what: str, keep: float = 0) -> float:
        t = min(want, self.left(keep))
        if t <= 0:
            raise Failed(f"the kicker's {DEADLINE} s ran out before {what}")
        return t

    def room_for(self, wait: float, keep: float = 0) -> bool:
        """Whether a wait and then a call of at least a few seconds still fit."""
        return self.left(keep) > wait + 5


class Unreachable(Failed):
    """GitHub could not be reached, or its answer was cut off."""


class HTTPFailed(Failed):
    """GitHub answered with an HTTP error code."""
    def __init__(self, code: int, what: str):
        super().__init__(what)
        self.code = code


# --- pure decisions ---------------------------------------------------------

def in_window(market: Market, at: datetime) -> bool:
    """True inside [opens, last) on the market's own wall clock."""
    t = at.astimezone(market.zone).time()
    return market.opens <= t < market.last


def basis_day(market: Market, at: datetime) -> date:
    """The market's local date at `at`: the day a receipt is committed on."""
    return at.astimezone(market.zone).date()


def next_day(market: Market, at: datetime) -> date:
    """The day the market commits for then: its local date after that day's
    (as the writer's dead-man check computes it)."""
    return basis_day(market, at) + timedelta(days=1)


def still_open(market: Market, started: datetime, now: datetime) -> bool:
    """THE LIVE CLOCK: whether a start may still be asked for now, for an
    attempt that started at `started` inside the window: now is on the same
    basis day and before the last start."""
    return (basis_day(market, now) == basis_day(market, started)
            and now.astimezone(market.zone).time() < market.last)


def has_primary(receipts: str, day: date, path: str = "the receipts file") -> bool:
    """Whether the receipts file holds the primary's receipt for `day`. Every
    line must be a JSON object; anything else is a file this cannot judge."""
    found = False
    for n, line in enumerate(receipts.splitlines(), 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except ValueError:
            raise Failed(f"{path} line {n} is not JSON") from None
        if not isinstance(r, dict):
            raise Failed(f"{path} line {n} is not a JSON object")
        found = found or (r.get("target") == day.isoformat()
                          and (r.get("strategy"), r.get("strategy_version")) == PRIMARY)
    return found


def unfinished(runs: list[dict]) -> list[dict]:
    """The runs whose status is anything but `completed`."""
    return [r for r in runs if r.get("status") != FINISHED]


def _span(d: timedelta) -> str:
    minutes = int(d.total_seconds() // 60)
    return f"{minutes // 60} h {minutes % 60:02d} min"


def parse_time(stamp) -> datetime:
    """GitHub's ISO time; anything else is a failure, never a guess."""
    try:
        at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        raise Failed(f"GitHub gave a time that cannot be read: {str(stamp)[:40]!r}") from None
    if at.tzinfo is None:
        raise Failed("GitHub gave a time without a zone")
    return at


# --- the outside world -------------------------------------------------------

def fetch_receipts(market: Market, *, deadline: Deadline | None = None, _sleep=time.sleep) -> str:
    """The market's receipts file as main holds it now: fetched in this run,
    never the checked-out commit, which may be minutes old. The fetch is tried
    three times: a passing network fault should not cost a window's chance.
    Each git command is bounded by the run's deadline. No --depth (see the
    module docstring)."""
    RECEIPTS = market.receipts
    deadline = deadline or Deadline()
    for attempt in range(1, FETCH_TRIES + 1):
        try:
            subprocess.run(["git", "fetch", "--no-tags", "origin", "main"],
                           check=True, capture_output=True, timeout=deadline.bound(30, "fetching main"))
            break
        except (subprocess.SubprocessError, OSError) as exc:
            if attempt == FETCH_TRIES or not deadline.room_for(10):
                raise Failed(f"main could not be fetched ({type(exc).__name__}, "
                             f"{attempt} tries)") from None
            _sleep(10)
    try:
        out = subprocess.run(["git", "show", f"FETCH_HEAD:{RECEIPTS}"], check=True, capture_output=True,
                             timeout=deadline.bound(30, f"reading {RECEIPTS}"))
    except (subprocess.SubprocessError, OSError) as exc:
        raise Failed(f"{RECEIPTS} could not be read from main ({type(exc).__name__})") from None
    try:
        return out.stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise Failed(f"{RECEIPTS} on main is not UTF-8") from None


class _OnlyGitHubAPI(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to GitHub's API; anywhere else raises, so the
    request (and its token) never leaves it. As team/main_push_provenance.py.
    A redirect of a POST is refused whatever its target or code: urllib would
    re-send a 301/302/303 as a GET, and that GET's 200 would read as an
    accepted start although nothing started. So the start's answer is the
    first answer or nothing, and any 3xx to it ends the run `failed` (review,
    round 11)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.get_method() == "POST":
            raise urllib.error.URLError(f"a redirect (HTTP {code}) of a POST was refused")
        if not newurl.startswith(API + "/"):
            raise urllib.error.URLError("a redirect off GitHub's API was refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_OnlyGitHubAPI)


def _read_within(resp, seconds: float) -> bytes | None:
    """The body, if it is read within `seconds`; else None. The read runs in a
    daemon thread, so a body that never comes cannot hold the run (the thread
    dies with the process)."""
    got: list = []
    def read():
        try:
            with resp:
                got.append(resp.read())
        except Exception:  # noqa: BLE001 — best effort: a lost body is the run id unknown
            pass
    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(seconds)
    return got[0] if got else None


class GitHub:
    """The REST calls this needs, on the job's own token."""
    def __init__(self, repo: str, token: str, *, workflow: str, api: str = API,
                 _open=None, _sleep=None, deadline: Deadline | None = None):
        self.repo, self.token, self.api, self.workflow = repo, token, api, workflow
        self._open = _open or _opener.open
        self._sleep = _sleep or time.sleep
        self.deadline = deadline or Deadline()

    def _call(self, method: str, path: str, body: dict | None = None, *,
              body_optional: bool = False, limit: float | None = None,
              keep: float = 0) -> tuple[int, bytes | None]:
        """(status, body). The status is taken before the body is read. With
        `body_optional`, a body that cannot be read within BODY_READ seconds
        (slow, timed out, cut off) comes back as None instead of failing: the
        status alone has already said what happened. Every call is bounded by
        the run's deadline, and is not made once it has run out."""
        url = f"{self.api}/repos/{self.repo}{path}"
        where = f"{method} {path.split('?')[0]}"
        if not url.startswith(API + "/"):
            raise Failed(f"{where}: a request off GitHub's API was refused")
        if limit is None:
            limit = self.deadline.bound(30, where, keep)
        req = urllib.request.Request(
            url, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "Authorization": f"Bearer {self.token}"})
        try:
            resp = self._open(req, timeout=limit)
        except urllib.error.HTTPError as exc:
            raise HTTPFailed(exc.code, f"GitHub answered {where} with HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise Unreachable(f"GitHub could not be reached for {where} ({type(exc).__name__})") from None
        status = resp.status
        if body_optional:
            return status, _read_within(resp, max(0.0, min(BODY_READ, self.deadline.left())))
        with resp:
            try:
                raw = resp.read()
            except Exception as exc:  # noqa: BLE001 — a body cut off after the status
                raise Unreachable(f"GitHub's answer to {where} was cut off ({type(exc).__name__})") from None
        return status, raw

    def _get(self, path: str, keep: float = 0) -> dict:
        """A GET, tried GET_TRIES times when GitHub cannot be reached or answers
        5xx or 429; a JSON object, or a failure."""
        for attempt in range(1, GET_TRIES + 1):
            try:
                _, raw = self._call("GET", path, keep=keep)
                break
            except (Unreachable, HTTPFailed) as exc:
                passing = isinstance(exc, Unreachable) or exc.code >= 500 or exc.code == 429
                if not passing or attempt == GET_TRIES or not self.deadline.room_for(GET_WAIT, keep):
                    raise
                self._sleep(GET_WAIT)
        try:
            got = json.loads(raw)
        except ValueError:
            raise Failed(f"GitHub's answer to {path.split('?')[0]} is not JSON") from None
        if not isinstance(got, dict):
            raise Failed(f"GitHub's answer to {path.split('?')[0]} is not an object")
        return got

    def started_at(self, run_id: str, attempt: int) -> datetime:
        """When THIS attempt of the run started: the attempt's own record,
        whose `run_attempt` must be the one asked for. The run's top-level
        record would give its CURRENT attempt, which a later re-run changes."""
        got = self._get(f"/actions/runs/{run_id}/attempts/{attempt}")
        number = got.get("run_attempt")
        if type(number) is not int or number != attempt:
            raise Failed(f"this attempt's start could not be read (GitHub gave attempt "
                         f"{str(number)[:20]!r} for attempt {attempt})")
        return parse_time(got.get("run_started_at"))

    def runs(self, keep: float = 0) -> list[dict]:
        """EVERY run of the writer. Every page must carry GitHub's `total_count` as
        a true integer, and pages are read until that many runs have been read.
        A missing or non-integer count, a count over MAX_PAGES pages or below
        the rows already read, a history that ends short of its count, or a
        page that is not a list of objects is a failure: the answer "nothing is
        running" is given only on a complete, counted read. `keep` seconds of
        the deadline are left untouched for what comes after."""
        out: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            got = self._get(f"/actions/workflows/{self.workflow}/runs?per_page={PER_PAGE}&page={page}", keep)
            batch = got.get("workflow_runs")
            if not isinstance(batch, list) or not all(isinstance(r, dict) for r in batch):
                raise Failed(f"the run list of {self.workflow} could not be read (page {page})")
            if "total_count" not in got:
                raise Failed(f"the run list of {self.workflow} gives no count (page {page})")
            total = got["total_count"]
            if type(total) is not int:
                raise Failed(f"the run list of {self.workflow} gives a count that is not a whole "
                             f"number ({str(total)[:20]!r})")
            out += batch
            # A count is believed only if it agrees with what was read: no
            # more runs than the cap allows, never fewer than already read,
            # and a page that ends the history ends it at the count.
            if total > MAX_PAGES * PER_PAGE:
                raise Failed(f"the run list of {self.workflow} counts {total} runs, more than "
                             f"{MAX_PAGES} pages")
            if total < len(out):
                raise Failed(f"the run list of {self.workflow} counts {total} runs but "
                             f"{len(out)} were read")
            if len(out) == total:
                return out
            if len(batch) < PER_PAGE:
                raise Failed(f"the run list of {self.workflow} ended at {len(out)} runs but "
                             f"counts {total}")
        # Not reached: with a count no larger than the cap, the checks above end
        # the loop by the last page. Kept so the loop can never fall through.
        raise Failed(f"the run list of {self.workflow} could not be shown complete within "  # pragma: no cover
                     f"{MAX_PAGES} pages")

    def _room_to_start(self) -> float:
        """A start is asked for only with POST_MIN seconds left, so this
        client's own time limit never cuts off a POST that GitHub accepts. ONE
        sample of the time left decides both whether to post and the POST's
        own time limit, so the two can never disagree."""
        left = self.deadline.left()
        if left < POST_MIN:
            raise Failed(f"the kicker's {DEADLINE} s ran out before POST (under {POST_MIN} s left); "
                         f"no start was asked for")
        return min(30.0, left)

    def dispatch(self, *, guard=None, clock=lambda: datetime.now(timezone.utc)) -> "Dispatched":
        """Start the writer on main, no inputs. Accepted is HTTP 200 (with the
        new run's details) or 204; anything else is a failure. If GitHub
        refuses the request for the run's details (422), the start is asked
        once more without it. Returns the new run's id when GitHub's answer
        gives one (else None: nothing about the id turns an accepted start
        into a failure), the UTC time the ACCEPTED request was sent, and
        whether that was the 422 fallback. Never retried otherwise: a start
        that may have been accepted is not asked for twice. Immediately before
        EACH request the clock is read ONCE, and that one reading is both what
        `guard(now)` judges (the live clock: it raises Failed to stop a request
        that may no longer be asked for) and the send time logged, so the two
        can never disagree across a cutoff (Codex, review round 1)."""
        path = f"/actions/workflows/{self.workflow}/dispatches"
        limit = self._room_to_start()
        fallback = False
        try:
            sent = clock()
            if guard is not None:
                guard(sent)
            status, raw = self._call("POST", path, {"ref": "main", "return_run_details": True},
                                     body_optional=True, limit=limit)
        except HTTPFailed as exc:
            if exc.code != 422:
                raise
            limit = self._room_to_start()
            sent, fallback = clock(), True
            if guard is not None:
                guard(sent)
            status, raw = self._call("POST", path, {"ref": "main"}, body_optional=True, limit=limit)
        if status not in (200, 204):
            raise Failed(f"GitHub answered the dispatch with HTTP {status}, not 200 or 204")
        try:
            run_id = json.loads(raw)["workflow_run_id"]
            run_id = run_id if isinstance(run_id, int) and not isinstance(run_id, bool) else None
        except Exception:  # noqa: BLE001 — the id is best effort; the start stands
            run_id = None
        return Dispatched(run_id, sent.astimezone(timezone.utc), fallback)


@dataclass(frozen=True)
class Dispatched:
    """An accepted start: the run's id (None: GitHub's answer did not give
    it), when the accepted request was sent, and whether it was the 422
    fallback (the request for run details refused, the start asked again
    without it)."""
    run_id: int | None
    sent: datetime
    fallback: bool = False


# --- the decision, end to end -------------------------------------------------

def _attempt_start(run: dict) -> datetime:
    """When the run's latest attempt started (`run_started_at`), else when the
    run was created: a fresh re-run of an old run is as old as the re-run."""
    try:
        return parse_time(run.get("run_started_at"))
    except Failed:
        return parse_time(run.get("created_at"))


def kick(market: Market, gh: GitHub, at: datetime, *, receipts=None,
         clock=lambda: datetime.now(timezone.utc)) -> str:
    """Decide on the time `at` (this attempt's start), act, print the outcome
    line. Returns the word. How long an unfinished run has existed is
    measured when the runs are read, and the live clock before each start
    request is read then too (`clock`)."""
    if receipts is None:
        def receipts():
            return fetch_receipts(market)
    head = f"{market.key}-kicker: OUTCOME="
    wf = market.workflow
    utc = at.astimezone(timezone.utc)
    stamp = utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    if not in_window(market, utc):
        print(f"{head}outside-window (run started {stamp}; {market.name}'s window is {market.window_text})",
              flush=True)
        return "outside-window"
    day = next_day(market, utc)
    # The runs are listed BEFORE the receipt is read: a run that finishes
    # between the two reads is then seen through its receipt, never missed in
    # both (it was going when listed, or its receipt is on main when read).
    # The listing leaves FETCH_RESERVE seconds for the receipt, and a listing
    # that failed matters only if the receipt is missing: with the receipt on
    # main the window is done whatever the runs are.
    listing_failed = None
    try:
        runs = gh.runs(keep=FETCH_RESERVE)
    except Failed as exc:
        runs, listing_failed = [], exc
    if has_primary(receipts(), day, market.receipts):
        print(f"{head}skipped-receipt (run started {stamp}): the primary receipt "
              f"for {market.name} day {day} is on main", flush=True)
        return "skipped-receipt"
    if listing_failed is not None:
        raise listing_failed
    going = unfinished(runs)
    if going:
        read_at = clock()
        ages = []
        for r in going:
            try:
                ages.append((r, max(timedelta(0), read_at - _attempt_start(r))))
            except Failed:
                ages.append((r, None))
        listed = ", ".join(f"{r.get('id')} {r.get('event')} {r.get('status')} "
                           + (f"for {_span(age)}" if age is not None else "since an unreadable time")
                           for r, age in ages)
        stuck = [r for r, age in ages if age is None or age > STUCK]
        if stuck:
            raise Failed(f"a {wf} run has not finished in over {_span(STUCK)}, which no real "
                         f"run takes ({listed}); every window would skip behind it, so this is red")
        print(f"{head}skipped-active (run started {stamp}): no receipt for {market.name} day "
              f"{day} yet, but a {wf} run has not finished ({listed})", flush=True)
        return "skipped-active"

    def guard(now: datetime):
        if not still_open(market, utc, now):
            local = now.astimezone(market.zone)
            raise Failed(f"aged out at {local:%Y-%m-%d %H:%M:%S} {market.name} local time (the last "
                         f"start is {market.last:%H:%M} on the attempt's day); no start was asked for")
    got = gh.dispatch(guard=guard, clock=clock)
    seen = f"run {got.run_id}" if got.run_id is not None else "run id unknown"
    how = (f"POST sent {got.sent:%Y-%m-%dT%H:%M:%SZ}" if not got.fallback else
           f"the request for run details was refused (HTTP 422); fallback POST sent "
           f"{got.sent:%Y-%m-%dT%H:%M:%SZ}")
    print(f"{head}dispatched (run started {stamp}): no receipt for {market.name} day {day} on "
          f"main and no {wf} run going, so GitHub accepted the start of {wf} on main "
          f"({seen}; {how})", flush=True)
    return "dispatched"


def main(market: Market, argv: list[str] | None = None, *, at: datetime | None = None,
         gh: GitHub | None = None, receipts=None, clock=lambda: datetime.now(timezone.utc)) -> int:
    deadline = Deadline()
    if receipts is None:
        def receipts():
            return fetch_receipts(market, deadline=deadline)
    try:
        if gh is None or at is None:
            env = os.environ
            missing = [k for k in ("GITHUB_REPOSITORY", "GITHUB_TOKEN", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
                       if not env.get(k)]
            if missing:
                raise Failed(f"{', '.join(missing)} not set")
            attempt = env["GITHUB_RUN_ATTEMPT"]
            if not attempt.isdigit() or int(attempt) < 1:
                raise Failed(f"GITHUB_RUN_ATTEMPT is not a whole number of at least 1 ({attempt[:20]!r})")
            gh = gh or GitHub(env["GITHUB_REPOSITORY"], env["GITHUB_TOKEN"], workflow=market.workflow,
                              deadline=deadline)
            at = at or gh.started_at(env["GITHUB_RUN_ID"], int(attempt))
        kick(market, gh, at, receipts=receipts, clock=clock)
        return 0
    except Failed as exc:
        print(f"{market.key}-kicker: OUTCOME=failed: {exc}", flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001 — one OUTCOME line on every path, never a bare traceback
        print(f"{market.key}-kicker: OUTCOME=failed: unexpected {type(exc).__name__}", flush=True)
        return 1
