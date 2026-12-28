#!/usr/bin/env python3
"""Did the writer's dead-man ping reach ITS check? (register T-53, ops sheet S15)

    uv run --no-project python -I scripts/hc_routing.py --market jp|ercot

Design agreed with Codex (rounds 1-5, 2026-12-07; ops's two changes from
healthchecks' own source). The class it closes: on 2026-12-04 JP_HEARTBEAT_URL
held the drill check's address. The writer's curl succeeded, talea-jp-receipt
stayed `new`, the drill check was pinged and unpaused, and nothing was red.

ONE MARKET PER RUN (hc-routing-jp.yml, hc-routing-ercot.yml), each its own
red-main target placed by attempt, so a green run is a fresh, explicit OK of
the checks it covers and can prompt the close of its own market's incident
only. Each run judges two checks:

THE MARKET'S RECEIPT CHECK, on the NEWEST qualifying push of the last 26 hours.
A qualifying push delivers a first-parent commit on main that ADDS to
Data/<market>/receipts.jsonl a line with strategy "battery-2h2h-persistence",
strategy_version the string "1", and target = the writer's local tomorrow at
the commit's time (Tokyo for JP, Chicago for ERCOT): the writer's own rule for
when it pings. T is GitHub's FIRST delivery time of that commit (the append and
delivery readers of check_receipt_push_times, reused). The run judges at once and
ends if both checks are OK. If not, and the checks were ASKED before T + 10 min, it
waits until then, reads and judges again; but only for what time alone may change:
a ping not there yet, a status not OK, the drill not paused, a receipt commit
under ten minutes old that GitHub's push record does not show yet, or a ping up
to 30 s later than the answer that shows it (healthchecks' clock may run ahead of
ours). Any other failure ends the run: it is never waited for, nor asked again.

  OK           the check (pinned by name AND by its unique_key, a secret) has
               `last_ping` in [T - 60 s, T + 10 min] and status "up" or "grace".
               ("grace" is the time before the NEXT ping is overdue: the judged
               ping arrived. A /fail ping also sets last_ping, and sets "down";
               a v3 check with an open /start is "up" with started=true; there
               is no "started" status in v3.)
  MISSED       last_ping null, or outside that window.
  NOT LIVE     status new, paused or down.
  NO EVIDENCE  no qualifying push in the last 26 hours: routing has no
               evidence that day (the dead-man alarms on the missing receipt).
  INCONCLUSIVE anything that cannot be judged: the push record or an append
               unreadable or unlocated; the two reads that bracket the sample
               disagreeing on the newest push or its receipt (by commit SHA);
               after a wait, a newest push that is not the awaited one; BOUND reached (a timer
               stops the call in progress, a read, a git call or a wait, and a
               running fetch with its helpers; anything else that a git call
               started ends with the job's machine: both INCONCLUSIVE, exit 1);
               a run ended by the other check before T + 10 min; a missing, duplicated or replaced
               check; an API error (a network failure, a 429 or a 5xx is asked
               once more first); a malformed answer: a missing field, a wrong
               type, a status or a time not in healthchecks' documented form,
               a ping later than the answer that shows it.

THE DRILL CHECK (talea-alert-drill, pinned the same way), on EVERY run:
status "paused" AND manual_resume false. Not paused: DRILL ACTIVE. With
manual_resume on (or missing), whatever the status, a ping to the paused check is logged as `ign`
and changes neither last_ping nor status, so a misroute would leave no trace:
INCONCLUSIVE.

A run is green (exit 0) only when the market's check and the drill are both OK.
Anything else is red (exit 1); red-main reports it.

FAIL CLOSED ON A READ-WRITE KEY: if any object that arrives complete in an
answer carries a field `uuid` or `ping_url`, before the answer's shape is judged,
the key is read-write; the run stops red and prints only "the key is
read-write". The key is a read-only key of healthchecks project Talea
(TALEA_HC_READONLY_KEY); it cannot ping, pause or edit.

PRINTED: names, statuses, last_ping, push times, commit SHAs (the "main at" line:
main as last read) and target dates, each checked before it is printed.
NEVER: the key, a ping address, a UUID, the pinned unique_key, a raw answer or
its badge_url. Requests go to healthchecks' API only; a redirect anywhere else
is refused.

STATED LIMITS (agreed): one receipt per market per run (the newest); a ping
from another sender inside the window is indistinguishable; excess or
duplicate pings are not counted; an early OK is of its moment: a misroute or a
/fail later in the same ten minutes is not seen by that run; first activation is
the operator's readback (S14 5b.4), not read from flips; an approved drill gives
an expected red; NO EVIDENCE also comes on a healthy day, from a run more than 26
hours after the last push and before that day's; missing runs are seen only by
red-main's `schedules` target (about 40 h), and runs that are cancelled again and
again are not seen at all (red-main does not count a cancelled run, and
`schedules` counts it as started); a
swap of JP's and ERCOT's addresses with both pushes within the same few
minutes can pass; a drill between two samples is not seen; esios-paper-receipt
(the shared project) and red-main's own heartbeat route are outside it.

Stdlib-only. The clone must be complete (fetch-depth 0), as for the push-time
check it reuses.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_receipt_push_times as pt  # noqa: E402

HC_API = "https://healthchecks.io/api/v3/"
PRIMARY = ("battery-2h2h-persistence", "1")
LOOKBACK = timedelta(hours=26)
BEFORE = timedelta(seconds=60)          # clock tolerance before the push
MATURE = timedelta(minutes=10)          # the ping window after the push
AHEAD = timedelta(seconds=30)           # how far healthchecks' clock may run ahead of ours
BOUND = 900                             # the whole judgment, in seconds; the workflow's step has 18 minutes
FETCH_TIMEOUT = 60                      # one fetch of main, in seconds
HC_TIMEOUT = 30                         # one request to healthchecks
RETRY_WAIT = 20                         # before the one retry of a failed request
STATUSES = ("new", "up", "grace", "down", "paused")            # healthchecks' API v3, all of them
LIVE = ("up", "grace")
LAST_PING = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00")  # its documented form
DRILL = "talea-alert-drill"


@dataclass(frozen=True)
class Market:
    slug: str
    zone: ZoneInfo
    check: str              # the receipt check's name in project Talea
    key_var: str            # the env var holding its pinned unique_key


MARKETS = {
    "jp": Market("jp", ZoneInfo("Asia/Tokyo"), "talea-jp-receipt", "HC_UNIQUE_KEY_JP"),
    "ercot": Market("ercot", ZoneInfo("America/Chicago"), "talea-ercot-receipt", "HC_UNIQUE_KEY_ERCOT"),
}
DRILL_KEY_VAR = "HC_UNIQUE_KEY_DRILL"


class Inconclusive(Exception):
    """Something the judgment needed could not be read or shown."""


class Transient(Inconclusive):
    """A failure that may pass: a network failure, a 429 or a 5xx."""


class MayPass(Inconclusive):
    """Not evidence now, but time alone may change it."""


class NotDelivered(MayPass):
    """A receipt commit under ten minutes old that GitHub's push record does
    not show yet."""

    def __init__(self, sha: str, committed: datetime):
        super().__init__(f"commit {sha[:7]} added a receipt but no push in GitHub's record delivered it")
        self.sha, self.committed = sha, committed


class OutOfTime(BaseException):
    """BOUND is reached. Not an Exception: no handler on the way may swallow it."""


class ReadWrite(Exception):
    """An answer carried a ping address or UUID: the key is read-write."""


@dataclass(frozen=True)
class Receipt:
    sha: str
    pushed: datetime        # GitHub's first delivery time
    target: str


# --- the push record --------------------------------------------------------

def committed_at(repo: Path, sha: str) -> datetime:
    try:
        return pt._at(pt._git(repo, "log", "-1", "--format=%cI", sha).strip())
    except (pt.CannotRead, ValueError):
        raise Inconclusive(f"the time of commit {sha[:7]} cannot be read") from None


def qualifying(market: Market, repo: Path, window: pt.Window, now: datetime) -> list[Receipt]:
    """Every qualifying push of the last 26 hours, oldest first: the writer's
    own rule (see the module docstring). An append that cannot be told, or a
    qualifying commit with no delivery in GitHub's record, is INCONCLUSIVE."""
    added, untold = window.found.get(market.slug, ([], []))
    if untold:
        raise Inconclusive(f"{len(untold)} commit(s) to Data/{market.slug}/receipts.jsonl cannot be told")
    out: dict[str, Receipt] = {}
    for a in added:
        r = a.receipt
        if (r.get("strategy"), r.get("strategy_version")) != PRIMARY:
            continue
        committed = committed_at(repo, a.commit)
        day = committed.astimezone(market.zone).date() + timedelta(days=1)
        if r.get("target") != day.isoformat():
            continue
        pushed = window.pushed.get(a.commit)
        if pushed is None:
            late = NotDelivered(a.commit, committed)
            raise late if now - committed < MATURE else Inconclusive(str(late))
        if now - pushed <= LOOKBACK:
            out[a.commit] = Receipt(a.commit, pushed, r["target"])
    return sorted(out.values(), key=lambda x: x.pushed)


def read_main(market: Market, repo: Path, repo_name: str, token: str | None, now: datetime,
              get=pt._get, fetch=None) -> tuple[str, Receipt | None]:
    """main fetched now: its commit, and its newest qualifying receipt (None: none in 26 h)."""
    (fetch or _fetch)(repo)
    try:
        main_sha = pt._git(repo, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}").strip()
        window = pt.collect(repo, repo_name, main_sha, now, 2, {market.slug: None}, token, get=get)
    except pt.CannotRead as exc:
        raise Inconclusive(str(exc)) from None
    if not window.reaches:
        raise Inconclusive("GitHub's push history does not reach back over the last two days")
    found = qualifying(market, repo, window, now)
    return main_sha, (found[-1] if found else None)


def _fetch(repo: Path) -> None:
    """origin/main as it is now; no --depth (the clone must stay complete). A
    fetch starts helpers of its own: stopped early, the whole group goes."""
    p = subprocess.Popen(["git", "-C", str(repo), "fetch", "-q", "--no-tags", "origin",
                          "+refs/heads/main:refs/remotes/origin/main"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        code = p.wait(FETCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Inconclusive(f"main could not be fetched in {FETCH_TIMEOUT} s") from None
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
    if code != 0:
        raise Inconclusive("main could not be fetched")


# --- healthchecks, read-only --------------------------------------------------

class _OnlyHealthchecksAPI(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith(HC_API):            # the request carries the key
            raise Inconclusive("a redirect off healthchecks' API was refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_OnlyHealthchecksAPI)


def list_checks(key: str, *, sleep=time.sleep, _open=None) -> list[dict]:
    """Project Talea's checks, as the read-only key sees them, with one retry
    of a failure that may pass. Any answer carrying `uuid` or `ping_url` means
    a read-write key: ReadWrite."""
    try:
        return _ask(key, _open)
    except Transient:
        sleep(RETRY_WAIT)
    return _ask(key, _open)


def _no_address(pairs: list[tuple]) -> dict:
    """Every object of an answer passes here as it is parsed, before its shape is judged."""
    if any(k in ("uuid", "ping_url") for k, _ in pairs):
        raise ReadWrite()
    return dict(pairs)


def _ask(key: str, _open) -> list[dict]:
    req = urllib.request.Request(HC_API + "checks/", headers={"X-Api-Key": key})
    try:
        with (_open or _opener.open)(req, timeout=HC_TIMEOUT) as resp:
            body = json.loads(resp.read() or b"null", object_pairs_hook=_no_address)
    except urllib.error.HTTPError as exc:
        kind = Transient if exc.code == 429 or exc.code >= 500 else Inconclusive
        raise kind(f"healthchecks answered the check list with HTTP {exc.code}") from None
    except (OSError, http.client.HTTPException) as exc:            # URLError is an OSError
        raise Transient(f"healthchecks' check list could not be read ({type(exc).__name__})") from None
    except ValueError as exc:
        raise Inconclusive(f"healthchecks' check list could not be read ({type(exc).__name__})") from None
    checks = body.get("checks") if isinstance(body, dict) else None
    if not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks):
        raise Inconclusive("healthchecks' check list is not a list of checks")
    return checks


def pinned(checks: list[dict], name: str, key: str | None) -> dict:
    """The one check with this name AND this unique_key; anything else is
    INCONCLUSIVE (never which, never the key)."""
    if not key:
        raise Inconclusive(f"no pinned identity for {name}")
    named = [c for c in checks if c.get("name") == name]
    if len(named) != 1:
        raise Inconclusive(f"{len(named)} checks named {name}")
    if named[0].get("unique_key") != key:
        raise Inconclusive(f"{name} is not the pinned check (replaced, or another project)")
    return named[0]


def ping_time(check: dict) -> datetime | None:
    """last_ping: None when it is there and null; a time in the documented
    form; anything else INCONCLUSIVE, and its text is never printed."""
    raw = check.get("last_ping", "missing")
    if raw is None:
        return None
    try:
        if not (isinstance(raw, str) and LAST_PING.fullmatch(raw)):
            raise ValueError
        return datetime.fromisoformat(raw)
    except ValueError:
        raise Inconclusive(f"{check['name']}'s last_ping is missing or not in the documented form") from None


def status_of(check: dict) -> str:
    """One of the documented statuses; anything else INCONCLUSIVE, never printed."""
    status = check.get("status")
    if not (isinstance(status, str) and status in STATUSES):
        raise Inconclusive(f"{check['name']}'s status is missing or not a documented one")
    return status


# --- the verdicts --------------------------------------------------------------

class Verdict(NamedTuple):
    text: str
    ripens: bool = False    # not OK, and time alone may change it: worth waiting for

    @property
    def ok(self) -> bool:
        return self.text.startswith("OK")


def _inconclusive(why: object) -> Verdict:
    return Verdict(f"INCONCLUSIVE ({why})", isinstance(why, MayPass))


def state_of(check: dict, at: datetime) -> tuple[str, datetime | None]:
    """The check's status and last ping, in an answer that arrived `at`. With
    `pinned`, the one place that refuses what time cannot change; it comes
    before anything may be waited for."""
    status, last = status_of(check), ping_time(check)
    if last is not None and last > at + AHEAD:
        raise Inconclusive(f"{check['name']}'s last_ping is later than the answer that shows it")
    return status, last


def receipt_verdict(check: dict, receipt: Receipt, at: datetime) -> str:
    """A ping later than the answer (`at`) is never taken as evidence."""
    status, last = state_of(check, at)
    if last is not None and last > at:
        raise MayPass(f"{check['name']}'s last_ping is later than the answer that shows it")
    missed = last is None or not (receipt.pushed - BEFORE <= last <= receipt.pushed + MATURE)
    words = (["MISSED"] if missed else []) + (["NOT LIVE"] if status not in LIVE else [])
    return " + ".join(words) or "OK"


def drill_verdict(check: dict) -> str:
    status, resume = status_of(check), check.get("manual_resume")
    if not isinstance(resume, bool):
        raise Inconclusive(f"{check['name']}'s manual_resume is missing or not true or false")
    if resume:                                  # a wrong setting, whatever the status
        return "INCONCLUSIVE (manual_resume is on: a ping would be swallowed as ign)"
    if status != "paused":
        return "DRILL ACTIVE"
    return "OK"


def _stamp(t: datetime | None) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else "null"


def sample(market: Market, env: dict, receipt: Receipt | None, unread: Inconclusive | None,
           *, now, sleep, _open) -> dict[str, Verdict]:
    """Both checks from one answer of healthchecks. `unread`: why the receipt
    cannot be judged; the drill still is."""
    try:
        checks = list_checks(env["TALEA_HC_READONLY_KEY"], sleep=sleep, _open=_open)
    except Inconclusive as exc:
        return dict.fromkeys((market.check, DRILL), _inconclusive(exc))
    at, out = now(), {}
    try:
        check = pinned(checks, market.check, env.get(market.key_var))
        status, last = state_of(check, at)
        if unread:
            raise unread
        if receipt is None:
            out[market.check] = Verdict("NO EVIDENCE (no qualifying push in the last 26 hours)")
        else:
            verdict = receipt_verdict(check, receipt, at)
            out[market.check] = Verdict(
                f"{verdict} (receipt for {receipt.target}, push {receipt.sha[:7]} at {_stamp(receipt.pushed)}; "
                f"last_ping {_stamp(last)}, status {status})", ripens=verdict != "OK")
    except Inconclusive as exc:
        out[market.check] = _inconclusive(exc)
    try:
        drill = pinned(checks, DRILL, env.get(DRILL_KEY_VAR))
        verdict = drill_verdict(drill)
        out[DRILL] = Verdict(f"{verdict} (status {status_of(drill)})", ripens=verdict == "DRILL ACTIVE")
    except Inconclusive as exc:
        out[DRILL] = _inconclusive(exc)
    return out


@contextmanager
def _bounded(seconds: float):
    """OutOfTime inside the block after `seconds`, whatever it is doing. It uses the
    process's one real-time timer (SIGALRM): nothing else in the process may use it."""
    def ring(*_):
        raise OutOfTime
    before = signal.signal(signal.SIGALRM, ring)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def judge(market: Market, env: dict, repo: Path, *, now=lambda: datetime.now(timezone.utc),
          sleep=time.sleep, get=pt._get, fetch=None, _open=None, bound: float = BOUND) -> int:
    """One complete judgment. Prints the main it read, one line per check and a
    RESULT line; returns 0 only when both are OK. ORDER: a read of main and a
    sample of the checks, again after a wait while the module docstring allows
    one; then the closing read of main, which must agree on the newest push."""
    token, repo_name = env.get("GITHUB_TOKEN"), env.get("GITHUB_REPOSITORY", "")
    main_at, asked, end = None, None, now() + timedelta(seconds=bound)

    def read() -> Receipt | None:
        nonlocal main_at
        main_at, receipt = read_main(market, repo, repo_name, token, now(), get=get, fetch=fetch)
        return receipt

    def ask(*args, **kwargs):
        nonlocal asked                              # the answered request: a ping may land while its answer travels
        asked = now()
        return (_open or _opener.open)(*args, **kwargs)

    def settle() -> dict[str, Verdict]:
        awaited = None                              # the commit a wait was for; no other may be judged
        while True:
            receipt = unread = ripe = newest = None
            try:
                receipt = read()
                if receipt:
                    newest, ripe = receipt.sha, receipt.pushed + MATURE
            except NotDelivered as exc:
                unread, newest, ripe = exc, exc.sha, exc.committed + MATURE
            except Inconclusive as exc:
                unread, newest = exc, awaited
            if awaited and newest != awaited:
                unread = Inconclusive("the newest qualifying push is not the one the run waited for")
            out = sample(market, env, receipt, unread, now=now, sleep=sleep, _open=ask)
            missing = [v for v in out.values() if not v.ok]
            # Each wait goes by the clock of what it waits for: a push that GitHub does not show
            # yet, by the read of main (`qualifying` judged it); a ping, by the answered request.
            if not missing or ripe is None or (receipt and asked >= ripe):
                break
            wait = max((ripe - now()).total_seconds(), 0) + 5
            in_time = now() + timedelta(seconds=wait) <= end
            if in_time and all(v.ripens for v in missing):
                awaited = newest
                sleep(wait)
                continue
            if receipt and out[market.check].ripens:        # too early to call it MISSED
                out[market.check] = _inconclusive("the run ended before the push was ten minutes old" if in_time
                                                  else "the newest push cannot mature within the run's bound")
            break
        if not out[market.check].text.startswith("INCONCLUSIVE"):
            try:
                if read() != receipt:
                    raise Inconclusive("the closing read of main does not agree with the last on the newest push")
            except Inconclusive as exc:
                out[market.check] = _inconclusive(exc)
        return out

    try:
        if not env.get("TALEA_HC_READONLY_KEY"):
            raise Inconclusive("TALEA_HC_READONLY_KEY is not set")
        with _bounded(bound):
            out = settle()
    except ReadWrite:
        print("hc-routing: the key is read-write; nothing judged", flush=True)
        print("hc-routing: RESULT=red", flush=True)
        return 1
    except (Inconclusive, OutOfTime) as exc:
        out = dict.fromkeys((market.check, DRILL), _inconclusive(str(exc) or f"not judged within {bound:g} seconds"))
    green = all(v.ok for v in out.values())
    if main_at:
        print(f"hc-routing: main at {main_at}", flush=True)
    for name in (market.check, DRILL):
        print(f"hc-routing: {name} {out[name].text}", flush=True)
    print(f"hc-routing: RESULT={'green' if green else 'red'}", flush=True)
    return 0 if green else 1


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--market" not in args or args[args.index("--market") + 1:][:1] == []:
        print("usage: hc_routing.py --market jp|ercot")
        return 2
    slug = args[args.index("--market") + 1]
    if slug not in MARKETS:
        print(f"unknown market {slug!r}; use one of {sorted(MARKETS)}")
        return 2
    try:
        return judge(MARKETS[slug], dict(os.environ), Path.cwd())
    except Exception as exc:  # noqa: BLE001 — red with a name, never a traceback with a value
        print(f"hc-routing: RESULT=red (unexpected {type(exc).__name__})", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
