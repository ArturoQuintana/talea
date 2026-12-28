"""The healthchecks routing detector (scripts/hc_routing.py; register T-53).

Did each writer's dead-man ping reach ITS check? Every fixture here is synthetic:
no real check name beyond Talea's own three, no address, no key, no UUID."""
from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import conftest
from conftest import private_file

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_receipt_push_times as pt  # noqa: E402
import hc_routing as hc  # noqa: E402

KEY = "hcr_test_key_not_real"
PINS = {"HC_UNIQUE_KEY_JP": "pin-jp", "HC_UNIQUE_KEY_ERCOT": "pin-ercot", "HC_UNIQUE_KEY_DRILL": "pin-drill"}
ENV = {"TALEA_HC_READONLY_KEY": KEY, "GITHUB_TOKEN": "gh-test", "GITHUB_REPOSITORY": "o/r", **PINS}
JP, ERCOT = hc.MARKETS["jp"], hc.MARKETS["ercot"]


def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


PUSH = _utc("2026-12-06T16:01:40")                 # JP's receipt for 12-08 reached GitHub
RECEIPT = hc.Receipt("a" * 40, PUSH, "2026-12-08")
LATER = PUSH + timedelta(minutes=30)
MAIN = "9" * 40


def _check(name, status="up", last_ping="2026-12-06T16:01:43+00:00", pin=None, **extra):
    return {"name": name, "status": status, "last_ping": last_ping,
            "unique_key": pin or {"talea-jp-receipt": "pin-jp", "talea-ercot-receipt": "pin-ercot",
                                  "talea-alert-drill": "pin-drill"}[name], **extra}


def _drill(status="paused", manual_resume=False, **kw):
    return _check("talea-alert-drill", status=status, last_ping=None, manual_resume=manual_resume, **kw)


class Resp:
    def __init__(self, body): self._b = body
    def read(self): return self._b
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _opener(checks=None, *, raw=None, error=None):
    """`error`: raised at every request; a list: one per request (None: an answer)."""
    seen = []
    def _open(req, timeout=None):
        seen.append(req)
        e = error.pop(0) if isinstance(error, list) else error
        if e is not None:
            raise e
        return Resp(raw if raw is not None else json.dumps({"checks": checks}).encode())
    return _open, seen


def _http(code):
    return urllib.error.HTTPError("u", code, "planted", {}, None)


# --- the verdicts --------------------------------------------------------------

@pytest.mark.parametrize("last_ping, status, verdict", [
    ("2026-12-06T16:01:43+00:00", "up", "OK"),
    ("2026-12-06T16:00:40+00:00", "up", "OK"),                    # T - 60 s: the clock tolerance
    ("2026-12-06T16:11:40+00:00", "up", "OK"),                    # T + 10 min
    ("2026-12-06T16:00:39+00:00", "up", "MISSED"),                # just before
    ("2026-12-06T16:11:41+00:00", "up", "MISSED"),                # just after
    (None, "up", "MISSED"),                                       # a valid null
    ("2026-12-05T16:01:41+00:00", "up", "MISSED"),                # yesterday's ping
    ("2026-12-06T10:00:59+00:00", "up", "MISSED"),                # a swap: ERCOT's push, hours away
    ("2026-12-06T16:01:43+00:00", "down", "NOT LIVE"),            # a /fail in the window sets down
    ("2026-12-06T16:01:43+00:00", "grace", "OK"),                 # the NEXT ping is due: this one arrived
    ("2026-12-05T16:01:41+00:00", "grace", "MISSED"),             # yesterday's, and today's is due
    ("2026-12-06T16:01:43+00:00", "paused", "NOT LIVE"),
    (None, "new", "MISSED + NOT LIVE"),                           # the 12-04 JP check
])
def test_the_receipt_verdict(last_ping, status, verdict):
    assert hc.receipt_verdict(_check("talea-jp-receipt", status, last_ping), RECEIPT, LATER) == verdict


def test_a_ping_later_than_the_sample_is_never_evidence():
    check = _check("talea-jp-receipt")                            # pinged at 16:01:43
    assert hc.receipt_verdict(check, RECEIPT, _utc("2026-12-06T16:01:43")) == "OK"
    for early, may_pass in ((1, True), (30, True), (31, False)):      # healthchecks' clock may run ahead of ours
        with pytest.raises(hc.Inconclusive, match="later than the answer") as why:
            hc.receipt_verdict(check, RECEIPT, _utc("2026-12-06T16:01:43") - timedelta(seconds=early))
        assert isinstance(why.value, hc.MayPass) is may_pass


@pytest.mark.parametrize("check, verdict", [
    (_drill(), "OK"),
    (_drill(status="up"), "DRILL ACTIVE"),                        # the 12-04 drill: unpaused by the stray ping
    (_drill(status="down"), "DRILL ACTIVE"),
    (_drill(manual_resume=True), "INCONCLUSIVE"),                 # a ping would be swallowed as ign
    (_drill(status="up", manual_resume=True), "INCONCLUSIVE"),    # a wrong setting, whatever the status
])
def test_the_drill_verdict(check, verdict):
    assert hc.drill_verdict(check).startswith(verdict)


ADDRESS = "https://hc-ping.example/planted"
GONE = object()                                    # the field is not in the answer at all


def _with(check: dict, field: str, value) -> dict:
    return {k: v for k, v in {**check, field: value}.items() if v is not GONE}


@pytest.mark.parametrize("name, field, value", [
    *[("talea-jp-receipt", "last_ping", v) for v in (
        GONE, 5, "", "yesterday", "2026-12-06T16:01:43", "2026-12-06T16:01:43Z", "2026-12-06 16:01:43+00:00",
        "2026-12-06T16:01:43.5+00:00", "2026-13-06T16:01:43+00:00", "2026-12-06T16:01:43+00:00\n", "2026-12-06T16:01:43+00:00:30", ADDRESS)],
    *[(n, "status", v) for n in ("talea-jp-receipt", "talea-alert-drill") for v in (
        GONE, None, 1, ["up"], {"up": ADDRESS}, "UP", "started", "up ", ADDRESS)],
    *[("talea-alert-drill", "manual_resume", v) for v in (GONE, None, 0, "false", ADDRESS)],
])
def test_a_malformed_field_is_inconclusive_for_its_check_only_and_never_printed(monkeypatch, capsys, name, field, value):
    """A missing field is not a null, and nothing of an answer is printed
    before it is known to be one of the documented values."""
    checks = [_with(c, field, value) if c["name"] == name else c for c in GOOD]
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT, RECEIPT], checks)
    other = ({"talea-jp-receipt", "talea-alert-drill"} - {name}).pop()
    assert rc == 1 and re.search(rf"^hc-routing: {name} INCONCLUSIVE \({name}'s {field} is ", out, re.M), out
    assert f"hc-routing: {other} OK (" in out and "planted" not in out


# --- the check list, read-only --------------------------------------------------

@pytest.mark.parametrize("field", ["uuid", "ping_url"])
def test_a_read_write_key_is_refused(field):
    for checks in ([_check("talea-jp-receipt", **{field: "x"}), _drill()],
                   [_drill(), _check("talea-jp-receipt", **{field: "x"})]):       # whichever check carries it
        _open, seen = _opener(checks)
        with pytest.raises(hc.ReadWrite):
            hc.list_checks(KEY, sleep=_never, _open=_open)
        assert len(seen) == 1


@pytest.mark.parametrize("raw", [
    b'{"checks": [{"uuid": "x"}, 1]}', b'{"checks": [1, {"ping_url": "x"}]}', b'{"checks": {"uuid": "x"}}',
    b'[{"ping_url": "x"}]', b'{"checks": [{"name": {"uuid": "x"}}]}', b'{"checks": [{"uuid": "x"}, <html>'])
def test_a_read_write_key_is_recognised_before_the_shape_of_the_answer(monkeypatch, capsys, raw):
    """Through the whole judgment, three minutes after the push: whatever else is
    wrong with the answer, the key is never used again."""
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT], None, raw=raw, now=PUSH + timedelta(minutes=3))
    assert rc == 1 and out == "hc-routing: the key is read-write; nothing judged\nhc-routing: RESULT=red\n"
    assert clock.slept == [] and clock.asked == 1


def test_a_read_write_key_in_the_retry_s_answer_is_refused_too(monkeypatch, capsys):
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT], [_check("talea-jp-receipt", uuid="x"), _drill()],
                               error=[_http(503), None])
    assert rc == 1 and out.startswith("hc-routing: the key is read-write") and clock.asked == 2


def test_the_list_is_asked_with_the_key_header_on_healthchecks_api_only():
    _open, seen = _opener([_drill()])
    assert hc.list_checks(KEY, _open=_open) == [_drill()]
    assert seen[0].full_url == "https://healthchecks.io/api/v3/checks/"
    assert seen[0].get_header("X-api-key") == KEY


MAY_PASS = [_http(429), _http(500), _http(502), _http(503), _http(504), urllib.error.URLError("planted"), TimeoutError("planted"),
            http.client.IncompleteRead(b"planted")]


@pytest.mark.parametrize("error", MAY_PASS, ids=lambda e: getattr(e, "code", type(e).__name__))
def test_a_failure_that_may_pass_is_asked_once_more_then_inconclusive(error):
    slept = []
    _open, seen = _opener([_drill()], error=[error, None])
    assert hc.list_checks(KEY, sleep=slept.append, _open=_open) == [_drill()]
    assert slept == [hc.RETRY_WAIT] and len(seen) == 2
    _open, seen = _opener([_drill()], error=error)
    with pytest.raises(hc.Inconclusive) as why:
        hc.list_checks(KEY, sleep=slept.append, _open=_open)
    assert len(slept) == len(seen) == 2 and "planted" not in str(why.value)


@pytest.mark.parametrize("error, raw", [
    *[(_http(code), None) for code in (302, 400, 401, 403, 404, 405, 408, 409, 425)],
    (hc.Inconclusive("a redirect off healthchecks' API was refused"), None),
    (ValueError("planted: a key no header can hold"), None),
    (None, b"<html>"), (None, b"\xff"), (None, b"[1]"), (None, b'{"checks": "x"}'), (None, b'{"checks": [1]}'),
])
def test_a_refusal_or_a_malformed_list_is_inconclusive_at_once(error, raw):
    _open, seen = _opener(raw=raw, error=error)
    with pytest.raises(hc.Inconclusive) as why:
        hc.list_checks(KEY, sleep=_never, _open=_open)
    assert len(seen) == 1 and "planted" not in str(why.value)


@pytest.mark.parametrize("url", ["https://elsewhere.example/api/v3/checks/",
                                 "https://healthchecks.io.elsewhere.example/api/v3/checks/",
                                 "https://healthchecks.io/elsewhere/",
                                 "http://healthchecks.io/api/v3/checks/"])        # the key would travel in clear
def test_a_redirect_off_healthchecks_api_is_refused(url):
    h = hc._OnlyHealthchecksAPI()
    req = urllib.request.Request(hc.HC_API + "checks/")
    with pytest.raises(hc.Inconclusive, match="redirect .* refused") as why:
        h.redirect_request(req, None, 302, "Found", {}, url)
    assert not isinstance(why.value, hc.Transient), "a refused redirect is not asked again"


@pytest.mark.parametrize("checks, pin, why", [
    ([], "pin-jp", "0 checks named"),
    ([_check("talea-jp-receipt"), _check("talea-jp-receipt")], "pin-jp", "2 checks named"),
    ([_check("talea-jp-receipt", pin="another")], "pin-jp", "not the pinned check"),
    ([_check("talea-jp-receipt")], None, "no pinned identity"),
])
def test_the_check_must_be_the_pinned_one(checks, pin, why):
    with pytest.raises(hc.Inconclusive, match=why):
        hc.pinned(checks, "talea-jp-receipt", pin)


# --- what owes a ping: the writer's own rule -------------------------------------

def _never(seconds):
    raise AssertionError(f"slept {seconds} s")


def _repo_with(tmp_path: Path, commits: list[tuple[str, str]]) -> tuple[Path, list[str]]:
    """A git repository with one commit per (ISO committer time, message). The
    author's time is two days earlier: the committer's is the one that counts."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    shas = []
    for when, msg in commits:
        (repo / "f").write_text(msg)
        env = {"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": (datetime.fromisoformat(when) - timedelta(days=2)).isoformat(), "GIT_AUTHOR_NAME": "t",
               "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
               "PATH": os.environ["PATH"]}
        subprocess.run(["git", "-C", str(repo), "add", "f"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", msg], check=True, env=env)
        shas.append(subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                                   capture_output=True, text=True).stdout.strip())
    return repo, shas


def _receipt(target, strategy="battery-2h2h-persistence", version="1"):
    return {"target": target, "strategy": strategy, "strategy_version": version}


def test_only_the_writer_s_own_qualifying_receipts_owe_a_ping(tmp_path):
    # JP commits at 16:01:38Z on 12-06 = 01:01 JST on 12-07: tomorrow in Tokyo is 12-08
    repo, (c1, c2, c3, c4, c5) = _repo_with(tmp_path, [("2026-12-06T16:01:38Z", m) for m in "abcde"])
    added = [pt.Added("jp", c1, _receipt("2026-12-08")),                    # qualifies
             pt.Added("jp", c2, _receipt("2026-12-08", version=1)),         # not the string "1"
             pt.Added("jp", c3, _receipt("2026-12-08", strategy="battery-2h2h-weekly")),   # a shadow
             pt.Added("jp", c4, _receipt("2026-12-07")),                    # not the writer's tomorrow
             pt.Added("jp", c5, _receipt("2026-12-08"))]
    pushed = {c: PUSH for c in (c1, c2, c3, c4)} | {c5: PUSH - timedelta(hours=27)}   # c5: too old
    window = pt.Window(PUSH - timedelta(days=2), True, None, pushed, {"jp": (added, [])})
    got = hc.qualifying(JP, repo, window, PUSH + timedelta(minutes=20))
    assert got == [hc.Receipt(c1, PUSH, "2026-12-08")]


def test_a_push_counts_for_26_hours_and_no_longer(tmp_path):
    repo, (c1,) = _repo_with(tmp_path, [("2026-12-06T16:01:38Z", "a")])
    window = pt.Window(PUSH, True, None, {c1: PUSH}, {"jp": ([pt.Added("jp", c1, _receipt("2026-12-08"))], [])})
    assert len(hc.qualifying(JP, repo, window, PUSH + timedelta(hours=26))) == 1
    assert hc.qualifying(JP, repo, window, PUSH + timedelta(hours=26, seconds=1)) == []


def test_read_main_reads_main_as_fetched_now_not_the_checkout(tmp_path):
    """Nothing stood in for but GitHub's answer: the receipt landed on origin
    after the checkout, 25 hours ago, and the checkout stays where it was."""
    origin, (base,) = _repo_with(tmp_path, [("2026-12-01T00:00:00Z", "base")])
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    path = origin / "Data" / "jp" / "receipts.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_receipt("2026-12-08")) + "\n")
    env = {**os.environ, "GIT_COMMITTER_DATE": "2026-12-06T16:01:38Z"}
    who = ["-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "-C", str(origin), "add", "Data"], check=True)
    subprocess.run(["git", "-C", str(origin), *who, "commit", "-qm", "receipt"], check=True, env=env)
    tip = subprocess.run(["git", "-C", str(origin), "rev-parse", "HEAD"], check=True, capture_output=True,
                         text=True).stdout.strip()
    record = [{"timestamp": "2026-12-06T16:01:40Z", "before": base, "after": tip},
              {"timestamp": "2026-12-01T00:00:05Z", "before": "0" * 40, "after": base}]
    got = hc.read_main(JP, clone, "o/r", None, PUSH + timedelta(hours=25), get=lambda url, token: (record, None))
    assert got == (tip, hc.Receipt(tip, PUSH, "2026-12-08"))
    head = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    assert head.stdout.strip() == base


def test_ercot_s_tomorrow_is_chicago_s_at_the_commit_time(tmp_path):
    # 05:30Z on 12-07 is 23:30 CST on 12-06: Chicago's tomorrow is 12-07, not 12-08
    repo, (c1,) = _repo_with(tmp_path, [("2026-12-07T05:30:00Z", "a")])
    window = pt.Window(PUSH, True, None, {c1: _utc("2026-12-07T05:30:05")},
                       {"ercot": ([pt.Added("ercot", c1, _receipt("2026-12-07"))], [])})
    assert [r.target for r in hc.qualifying(ERCOT, repo, window, _utc("2026-12-07T06:00:00"))] == ["2026-12-07"]


def test_an_append_that_cannot_be_told_is_inconclusive(tmp_path):
    window = pt.Window(PUSH, True, None, {}, {"jp": ([], ["b" * 40])})
    with pytest.raises(hc.Inconclusive, match="cannot be told"):
        hc.qualifying(JP, tmp_path, window, PUSH)


@pytest.mark.parametrize("age, may_come", [(30, True), (599, True), (600, False), (7200, False)])
def test_a_qualifying_commit_with_no_delivery_is_inconclusive(tmp_path, age, may_come):
    """GitHub's push record may lag behind the push: under ten minutes, it may still come."""
    at = "2026-12-06T16:01:38"
    repo, (c1,) = _repo_with(tmp_path, [(at + "Z", "a")])
    window = pt.Window(PUSH, True, None, {}, {"jp": ([pt.Added("jp", c1, _receipt("2026-12-08"))], [])})
    with pytest.raises(hc.Inconclusive, match="no push in GitHub's record") as why:
        hc.qualifying(JP, repo, window, _utc(at) + timedelta(seconds=age))
    assert isinstance(why.value, hc.NotDelivered) is may_come
    assert not may_come or why.value.committed == _utc(at)


def test_a_commit_time_that_cannot_be_read_is_inconclusive(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "empty")], check=True)
    with pytest.raises(hc.Inconclusive):
        hc.committed_at(tmp_path / "empty", "c" * 40)


def test_read_main_takes_the_newest_and_requires_a_record_that_reaches_back(tmp_path, monkeypatch):
    old, new = hc.Receipt("b" * 40, PUSH - timedelta(hours=20), "2026-12-07"), RECEIPT
    window = pt.Window(PUSH, True, None, {}, {})
    monkeypatch.setattr(pt, "_git", lambda repo, *args: MAIN + "\n")
    monkeypatch.setattr(pt, "collect", lambda *a, **k: window)
    monkeypatch.setattr(hc, "qualifying", lambda *a: [old, new])
    assert hc.read_main(JP, tmp_path, "o/r", None, PUSH, fetch=lambda repo: None) == (MAIN, new)
    monkeypatch.setattr(hc, "qualifying", lambda *a: [])
    assert hc.read_main(JP, tmp_path, "o/r", None, PUSH, fetch=lambda repo: None) == (MAIN, None)
    monkeypatch.setattr(pt, "collect", lambda *a, **k: pt.Window(PUSH, False, None, {}, {}))
    with pytest.raises(hc.Inconclusive, match="does not reach back"):
        hc.read_main(JP, tmp_path, "o/r", None, PUSH, fetch=lambda repo: None)
    def cut(*a, **k):
        raise pt.CannotRead("this clone is shallow")
    monkeypatch.setattr(pt, "collect", cut)
    with pytest.raises(hc.Inconclusive, match="shallow"):
        hc.read_main(JP, tmp_path, "o/r", None, PUSH, fetch=lambda repo: None)


def _fake_git(tmp_path, monkeypatch, script):
    """A `git` of our own, first on the PATH."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "git").write_text("#!/bin/sh\n" + script)
    (tmp_path / "bin" / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("code", [0, 128])
def test_the_fetch_takes_main_without_a_depth(tmp_path, monkeypatch, capfd, code):
    _fake_git(tmp_path, monkeypatch, f'echo "$@" > {tmp_path}/args\necho planted\necho planted >&2\nexit {code}\n')
    if code:
        with pytest.raises(hc.Inconclusive, match="could not be fetched"):
            hc._fetch(tmp_path)
    else:
        hc._fetch(tmp_path)
    assert (tmp_path / "args").read_text() == (
        f"-C {tmp_path} fetch -q --no-tags origin +refs/heads/main:refs/remotes/origin/main\n")
    assert capfd.readouterr() == ("", ""), "git's own words are never in the log"


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return "Z" in subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout


@pytest.mark.parametrize("fetch, whole, says", [
    (0.5, 60, "hc-routing: talea-jp-receipt INCONCLUSIVE (main could not be fetched in 0.5 s)\n"
              "hc-routing: talea-alert-drill OK (status paused)\nhc-routing: RESULT=red\n"),
    (60, 0.5, "hc-routing: talea-jp-receipt INCONCLUSIVE (not judged within 0.5 seconds)\n"
              "hc-routing: talea-alert-drill INCONCLUSIVE (not judged within 0.5 seconds)\nhc-routing: RESULT=red\n"),
], ids=["the fetch's own limit", "the whole judgment's"])
def test_a_fetch_that_hangs_is_stopped_with_its_helpers(monkeypatch, capsys, tmp_path, fetch, whole, says):
    _fake_git(tmp_path, monkeypatch, f"sleep 60 &\necho $$ $! > {tmp_path}/pids\nwait\n")
    monkeypatch.setattr(hc, "FETCH_TIMEOUT", fetch)
    _open, _ = _opener(GOOD)
    began = time.monotonic()
    assert hc.judge(JP, ENV, tmp_path, now=lambda: LATER, sleep=_never, _open=_open, bound=whole) == 1
    assert time.monotonic() - began < 10 and capsys.readouterr().out == says
    pids = [int(p) for p in (tmp_path / "pids").read_text().split()]
    while not all(map(_gone, pids)) and time.monotonic() - began < 10:
        time.sleep(0.05)
    assert len(pids) == 2 and all(map(_gone, pids)), "a child process is still running"


# --- a whole judgment -----------------------------------------------------------

class Clock:
    def __init__(self, t): self.t, self.slept, self.asked = t, [], 0
    def __call__(self): return self.t
    def sleep(self, s):
        self.slept.append(s)
        self.t += timedelta(seconds=s)


def _judge(monkeypatch, capsys, reads, checks, *, now=PUSH + timedelta(minutes=30), env=ENV, market=JP,
           raw=None, error=None, travel=0):
    """`reads`: the receipt read_main finds on each call, in order (an Exception is
    raised; a tuple is main's commit and the receipt). `checks`: one answer, or a
    function of the time (the check list then). `travel`: seconds each answer takes."""
    it = iter(reads)
    calls = []
    def read_main(*a, **k):
        calls.append(1)
        r = next(it)
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, tuple) else (MAIN, r)
    monkeypatch.setattr(hc, "read_main", read_main)
    clock = Clock(now)
    def _open(req, timeout=None):
        clock.asked += 1
        answer = checks(clock.t) if callable(checks) else checks
        clock.t += timedelta(seconds=travel)
        return _opener(answer, raw=raw, error=error)[0](req)
    rc = hc.judge(market, env, Path("."), now=clock, sleep=clock.sleep, _open=_open)
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0, "the time limit's timer is still running"
    out = capsys.readouterr().out
    for secret in (KEY, "pin-jp", "pin-ercot", "pin-drill", "hc-ping", "uuid"):
        assert secret not in out, secret
    return rc, out, clock, calls


GOOD = [_check("talea-jp-receipt"), _drill()]


def test_a_correct_day_is_green_and_names_the_receipt(monkeypatch, capsys):
    rc, out, _, calls = _judge(monkeypatch, capsys, [RECEIPT, RECEIPT], GOOD)
    assert rc == 0 and len(calls) == 2
    assert ("hc-routing: talea-jp-receipt OK (receipt for 2026-12-08, push aaaaaaa at 2026-12-06T16:01:40Z; "
            "last_ping 2026-12-06T16:01:43Z, status up)") in out
    assert "hc-routing: talea-alert-drill OK (status paused)" in out and out.endswith("RESULT=green\n")
    assert out.startswith(f"hc-routing: main at {MAIN}\n"), "the log names the main that was judged"


def test_the_12_04_misroute_is_red_three_ways(monkeypatch, capsys):
    """The JP push landed and curl succeeded; talea-jp-receipt stayed new with
    no ping; the drill check was pinged and so unpaused."""
    checks = [_check("talea-jp-receipt", status="new", last_ping=None),
              _drill(status="up")]
    rc, out, _, _ = _judge(monkeypatch, capsys, [RECEIPT, RECEIPT], checks)
    assert rc == 1
    assert "talea-jp-receipt MISSED + NOT LIVE" in out and "talea-alert-drill DRILL ACTIVE" in out
    assert out.endswith("RESULT=red\n")


def test_no_push_in_26_hours_is_no_evidence_and_the_drill_is_still_judged(monkeypatch, capsys):
    rc, out, _, _ = _judge(monkeypatch, capsys, [None, None], GOOD)
    assert rc == 1 and "talea-jp-receipt NO EVIDENCE" in out and "talea-alert-drill OK" in out


def test_a_fresh_push_with_both_checks_ok_is_judged_at_once(monkeypatch, capsys):
    rc, out, clock, calls = _judge(monkeypatch, capsys, [RECEIPT, RECEIPT], GOOD, now=PUSH + timedelta(minutes=3))
    assert rc == 0 and len(calls) == 2 and clock.slept == []
    assert "talea-jp-receipt OK" in out and out.endswith("RESULT=green\n")


def test_an_early_ok_still_needs_the_closing_read(monkeypatch, capsys):
    newer = hc.Receipt("c" * 40, PUSH + timedelta(minutes=2), "2026-12-08")
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT, newer], GOOD, now=PUSH + timedelta(minutes=3))
    assert rc == 1 and "the closing read of main does not agree" in out and clock.slept == []


@pytest.mark.parametrize("early", [
    [_check("talea-jp-receipt", last_ping="2026-12-05T16:01:41+00:00"), _drill()],      # not pinged yet
    [_check("talea-jp-receipt"), _drill(status="up")],                                  # the drill not OK
    [_check("talea-jp-receipt", status="down"), _drill()],                              # a status not OK
], ids=["missed", "drill", "down"])
@pytest.mark.parametrize("age", [30, 180])
def test_an_immature_push_not_fully_ok_is_waited_for_then_judged(monkeypatch, capsys, early, age):
    start = PUSH + timedelta(seconds=age)
    rc, out, clock, calls = _judge(monkeypatch, capsys, [("1" * 40, RECEIPT), ("2" * 40, RECEIPT), ("3" * 40, RECEIPT)],
                                   lambda t: early if t == start else GOOD, now=start)
    assert rc == 0 and len(calls) == 3 and clock.slept == [600 - age + 5], out
    assert out.startswith(f"hc-routing: main at {'3' * 40}\n"), "main as last read"


PINGED_LATER = _check("talea-jp-receipt", last_ping="2026-12-06T16:06:40+00:00")
NOT_YET = _check("talea-jp-receipt", last_ping=None)


@pytest.mark.parametrize("answer, asked", [
    *[(dict(error=_http(code)), 1) for code in (401, 403, 404)],
    (dict(error=hc.Inconclusive("a redirect off healthchecks' API was refused")), 1),
    (dict(raw=b"<html>"), 1), (dict(raw=b'{"checks": [1]}'), 1), (dict(checks=[]), 1),
    (dict(checks=[_check("talea-jp-receipt", pin="another"), _drill()]), 1),
    (dict(checks=[NOT_YET, _drill(pin="another")]), 1),
    (dict(checks=[NOT_YET, _drill(status="x")]), 1),
    (dict(checks=[NOT_YET, _drill(manual_resume=True)]), 1),
    (dict(checks=[NOT_YET, _drill(status="up", manual_resume=True)]), 1),
    (dict(checks=[_check("talea-jp-receipt", last_ping="x"), _drill(status="up")]), 1),
    (dict(checks=[PINGED_LATER, _drill()]), 1),                     # two minutes later than the answer
    (dict(error=_http(503)), 2),                                    # its one retry failed too
])
def test_a_failure_that_time_cannot_change_ends_the_judgment(monkeypatch, capsys, answer, asked):
    """Three minutes after the push, through the whole judgment: no wait for the
    push to be ten minutes old, and no further request."""
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT], **{"checks": None, **answer}, now=PUSH + timedelta(minutes=3))
    assert rc == 1 and "talea-jp-receipt INCONCLUSIVE (" in out and "MISSED" not in out, out
    assert clock.asked == asked and clock.slept == [hc.RETRY_WAIT] * (asked - 1)


def test_an_unreadable_push_record_is_not_waited_for(monkeypatch, capsys):
    rc, out, clock, calls = _judge(monkeypatch, capsys, [hc.Inconclusive("the push history cannot be read")],
                                   [NOT_YET, _drill(status="up")], now=PUSH + timedelta(minutes=3))
    assert rc == 1 and clock.slept == [] and len(calls) == clock.asked == 1 and "DRILL ACTIVE" in out


def test_a_push_github_does_not_show_yet_is_waited_for(monkeypatch, capsys):
    """The run starts about 30 s after the push. If GitHub's record is slower than
    that, every first run after a receipt would be red."""
    committed = PUSH - timedelta(seconds=2)
    late = hc.NotDelivered("a" * 40, committed)
    rc, out, clock, calls = _judge(monkeypatch, capsys, [late, RECEIPT, RECEIPT], GOOD, now=PUSH + timedelta(seconds=30))
    assert rc == 0 and len(calls) == 3 and clock.slept == [600 - 32 + 5], out
    rc, out, _, _ = _judge(monkeypatch, capsys, [late, hc.Inconclusive("still not there")], GOOD, now=PUSH)
    assert rc == 1 and "talea-jp-receipt INCONCLUSIVE (still not there)" in out


@pytest.mark.parametrize("market", [
    _check("talea-jp-receipt", pin="another"), _check("talea-jp-receipt", status="x"),
    _check("talea-jp-receipt", last_ping="x")], ids=["identity", "status", "ping"])
def test_a_wrong_check_is_final_even_while_the_push_is_not_shown_yet(monkeypatch, capsys, market):
    late = hc.NotDelivered("a" * 40, PUSH - timedelta(seconds=2))
    rc, out, clock, _ = _judge(monkeypatch, capsys, [late], [market, _drill()], now=PUSH + timedelta(seconds=30))
    assert rc == 1 and "talea-jp-receipt INCONCLUSIVE (talea-jp-receipt" in out and clock.slept == [], out
    assert clock.asked == 1


@pytest.mark.parametrize("then", [hc.Receipt("b" * 40, PUSH - timedelta(hours=20), "2026-12-07"), None,
                                  hc.Receipt("c" * 40, PUSH + timedelta(seconds=9), "2026-12-08")],
                         ids=["older", "none", "newer"])
def test_after_a_wait_for_a_push_only_that_push_may_be_judged(monkeypatch, capsys, then):
    """Another push, or none, is not the one the run waited for, however good its ping."""
    late = hc.NotDelivered("a" * 40, PUSH - timedelta(seconds=2))
    ping = then.pushed + timedelta(seconds=3) if then else PUSH
    rc, out, clock, _ = _judge(monkeypatch, capsys, [late, then, then],
                               [_check("talea-jp-receipt", last_ping=ping.isoformat()), _drill()], now=PUSH + timedelta(seconds=30))
    assert rc == 1 and "talea-jp-receipt INCONCLUSIVE (the newest qualifying push is not the one" in out, out
    assert len(clock.slept) == 1


def test_a_push_shown_late_still_gets_its_own_ten_minutes(monkeypatch, capsys):
    late = hc.NotDelivered("a" * 40, PUSH - timedelta(seconds=60))
    ripe = PUSH + timedelta(minutes=10)
    rc, out, clock, _ = _judge(monkeypatch, capsys, [late, RECEIPT, RECEIPT, RECEIPT],
                               lambda t: GOOD if t >= ripe else [NOT_YET, _drill()], now=PUSH)
    assert rc == 0 and clock.slept == [545, 60], out


def test_the_ten_minutes_are_counted_when_the_checks_are_asked(monkeypatch, capsys):
    """Asked at T + 599 s, answered at T + 601 s: the ping of T + 600 s is not in
    that answer, so it cannot be called MISSED."""
    start = PUSH + timedelta(seconds=599)
    pinged = [_check("talea-jp-receipt", last_ping="2026-12-06T16:11:40+00:00"), _drill()]
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT] * 3, lambda t: [NOT_YET, _drill()] if t == start else pinged,
                               now=start, travel=2)
    assert rc == 0 and clock.asked == 2 and clock.slept == [5], out
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT] * 2, [NOT_YET, _drill()], now=PUSH + timedelta(seconds=600))
    assert rc == 1 and clock.asked == 1 and "talea-jp-receipt MISSED (" in out


def test_a_ping_that_lands_while_the_answer_travels_is_evidence(monkeypatch, capsys):
    """Asked at T + 1 s, pinged at T + 3 s, answered at T + 5 s."""
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT, RECEIPT], GOOD, now=PUSH + timedelta(seconds=1), travel=4)
    assert rc == 0 and clock.asked == 1 and clock.slept == [], out


def test_a_ping_a_second_ahead_of_our_clock_is_sampled_again(monkeypatch, capsys):
    """Pinged at T + 3 s by healthchecks' clock, answered at T + 2 s by ours."""
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT] * 3, GOOD, now=PUSH + timedelta(seconds=2))
    assert rc == 0 and clock.asked == 2 and clock.slept == [603], out


def test_the_ten_minutes_are_counted_to_the_request_that_was_answered(monkeypatch, capsys):
    """Refused at T + 599 s, asked again and answered at T + 619 s: that answer is final."""
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT, RECEIPT], [NOT_YET, _drill(status="up")],
                               error=[_http(503), None], now=PUSH + timedelta(seconds=599))
    assert rc == 1 and clock.asked == 2 and clock.slept == [hc.RETRY_WAIT], out
    assert "talea-jp-receipt MISSED (" in out and "talea-alert-drill DRILL ACTIVE" in out


# Every way a run can meet the ten minutes. The push and its commit are at T. The first
# read of main is at T + `age`. A push "not shown" is in GitHub's record from the next read
# on. The first request is answered at once, or with a 503 and then an answer 20 s later.
# The three outcomes: no ping, now or later; a good ping; a ping 31 s ahead of the answer.
# Each is the market check's verdict and the seconds slept.
MISSED, FINE, AHEAD, UNSHOWN = "MISSED (", "OK (", "INCONCLUSIVE (talea-jp-receipt's last_ping is later", \
    "INCONCLUSIVE (commit aaaaaaa added a receipt but no push"
TEN_MINUTES = {
    # shown, 503, age: no ping              good ping              31 s ahead
    (True, False, 590): ((MISSED, [15]), (FINE, []), (AHEAD, [])),
    (True, False, 600): ((MISSED, []), (FINE, []), (AHEAD, [])),
    (True, False, 610): ((MISSED, []), (FINE, []), (AHEAD, [])),
    (True, True, 590): ((MISSED, [20]), (FINE, [20]), (AHEAD, [20])),
    (True, True, 600): ((MISSED, [20]), (FINE, [20]), (AHEAD, [20])),
    (True, True, 610): ((MISSED, [20]), (FINE, [20]), (AHEAD, [20])),
    (False, False, 590): ((MISSED, [15]), (FINE, [15]), (AHEAD, [])),
    (False, False, 600): ((UNSHOWN, []), (UNSHOWN, []), (AHEAD, [])),
    (False, False, 610): ((UNSHOWN, []), (UNSHOWN, []), (AHEAD, [])),
    (False, True, 590): ((MISSED, [20, 5]), (FINE, [20, 5]), (AHEAD, [20])),
    (False, True, 600): ((UNSHOWN, [20]), (UNSHOWN, [20]), (AHEAD, [20])),
    (False, True, 610): ((UNSHOWN, [20]), (UNSHOWN, [20]), (AHEAD, [20])),
}


@pytest.mark.parametrize("shown, refused, age, ping", [(*k, p) for k in TEN_MINUTES for p in range(3)])
def test_the_ten_minutes_case_by_case(monkeypatch, capsys, shown, refused, age, ping):
    verdict, slept = TEN_MINUTES[shown, refused, age][ping]
    sha, clock = RECEIPT.sha, Clock(PUSH + timedelta(seconds=age))
    reads, errors = [], [_http(503)] if refused else []

    def read_main(market, repo, name, token, now, **k):         # the real rule, on a record of our own
        reads.append(now)
        window = pt.Window(PUSH, True, None, {sha: PUSH} if shown or len(reads) > 1 else {},
                           {"jp": ([pt.Added("jp", sha, _receipt("2026-12-08"))], [])})
        return MAIN, hc.qualifying(market, repo, window, now)[-1]

    def _open(req, timeout=None):
        if errors:
            raise errors.pop()
        last = [None, PUSH + timedelta(seconds=3), clock.t + timedelta(seconds=31)][ping]
        return _opener([_check("talea-jp-receipt", last_ping=last and last.isoformat()), _drill()])[0](req)
    monkeypatch.setattr(hc, "read_main", read_main)
    monkeypatch.setattr(hc, "committed_at", lambda repo, commit: PUSH)
    rc = hc.judge(JP, ENV, Path("."), now=clock, sleep=clock.sleep, _open=_open)
    out = capsys.readouterr().out
    assert f"hc-routing: talea-jp-receipt {verdict}" in out and clock.slept == slept, (clock.slept, out)
    assert rc == (verdict != FINE)


@pytest.mark.parametrize("where", ["the check list", "a git call"])
def test_the_judgment_has_one_real_time_limit(monkeypatch, capsys, where):
    """Whatever hangs is stopped: no list of allowances to add up."""
    before = signal.getsignal(signal.SIGALRM)
    def git(*a, **k):
        if where == "a git call":
            subprocess.run(["sleep", "20"], check=True)
        return MAIN, RECEIPT
    monkeypatch.setattr(hc, "read_main", git)
    began = time.monotonic()
    rc = hc.judge(JP, ENV, Path("."), now=lambda: LATER, sleep=_never, bound=0.2, _open=lambda *a, **k: time.sleep(20))
    out = capsys.readouterr().out
    assert rc == 1 and time.monotonic() - began < 10
    assert out.count("INCONCLUSIVE (not judged within 0.2 seconds)") == 2 and out.endswith("RESULT=red\n")
    assert signal.getsignal(signal.SIGALRM) is before and signal.getitimer(signal.ITIMER_REAL)[0] == 0


def test_a_misroute_seen_early_is_still_red_after_the_wait(monkeypatch, capsys):
    checks = [_check("talea-jp-receipt", last_ping="2026-12-05T16:01:41+00:00", status="grace"), _drill(status="up")]
    rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT, RECEIPT, RECEIPT], checks, now=PUSH + timedelta(minutes=1))
    assert rc == 1 and clock.slept == [9 * 60 + 5]
    assert "talea-jp-receipt MISSED (" in out and "talea-alert-drill DRILL ACTIVE" in out


def test_a_sweep_started_hours_late_finds_the_check_in_grace_and_is_green(monkeypatch, capsys):
    """GitHub starts the daily sweep hours late: by then the next day's ping can
    be due (grace), while the newest receipt's own ping arrived on time."""
    r = hc.Receipt("f" * 40, _utc("2026-12-09T07:30:00"), "2026-12-10")
    checks = [_check("talea-ercot-receipt", status="grace", last_ping="2026-12-09T07:30:04+00:00"), _drill()]
    rc, out, _, _ = _judge(monkeypatch, capsys, [r, r], checks, now=_utc("2026-12-10T06:44:40"), market=ERCOT)
    assert rc == 0 and "talea-ercot-receipt OK (" in out and "status grace)" in out


def test_a_push_superseded_during_the_wait_is_inconclusive(monkeypatch, capsys):
    newer = hc.Receipt("c" * 40, PUSH + timedelta(minutes=2), "2026-12-08")
    checks = [_check("talea-jp-receipt", last_ping=None), _drill()]
    for second in (newer, hc.NotDelivered("c" * 40, PUSH + timedelta(minutes=9))):
        rc, out, clock, _ = _judge(monkeypatch, capsys, [RECEIPT, second], checks, now=PUSH + timedelta(minutes=3))
        assert rc == 1 and "INCONCLUSIVE (the newest qualifying push is not the one" in out and len(clock.slept) == 1
    assert "talea-alert-drill OK" in out                         # the drill is judged on its own


def test_a_push_that_cannot_mature_within_the_bound_is_inconclusive(monkeypatch, capsys):
    future = hc.Receipt("d" * 40, PUSH + timedelta(minutes=20), "2026-12-08")
    rc, out, clock, _ = _judge(monkeypatch, capsys, [future], [NOT_YET, _drill()], now=PUSH)
    assert rc == 1 and "cannot mature within the run's bound" in out and clock.slept == []


def test_a_closing_read_that_disagrees_is_inconclusive(monkeypatch, capsys):
    newer = hc.Receipt("e" * 40, PUSH + timedelta(minutes=25), "2026-12-08")
    rc, out, _, _ = _judge(monkeypatch, capsys, [RECEIPT, newer], GOOD)
    assert rc == 1 and "the closing read of main does not agree" in out


def test_an_unreadable_push_record_is_inconclusive_and_the_drill_still_judged(monkeypatch, capsys):
    rc, out, _, _ = _judge(monkeypatch, capsys, [hc.Inconclusive("the push history cannot be read")], GOOD)
    assert rc == 1 and "talea-jp-receipt INCONCLUSIVE (the push history cannot be read)" in out
    assert "talea-alert-drill OK" in out


def test_a_read_write_key_stops_the_run_and_says_only_that(monkeypatch, capsys):
    rc, out, _, _ = _judge(monkeypatch, capsys, [RECEIPT],
                           [_check("talea-jp-receipt", ping_url="https://hc-ping.example/x"), _drill()])
    assert rc == 1 and out == "hc-routing: the key is read-write; nothing judged\nhc-routing: RESULT=red\n"


def test_no_key_is_inconclusive_for_both(monkeypatch, capsys):
    env = {**ENV, "TALEA_HC_READONLY_KEY": ""}          # what Actions passes for a missing secret
    rc, out, clock, _ = _judge(monkeypatch, capsys, [], GOOD, env=env, now=PUSH + timedelta(minutes=1))
    assert rc == 1 and clock.slept == [] and out.count("INCONCLUSIVE (TALEA_HC_READONLY_KEY is not set)") == 2


def test_a_drill_with_another_identity_is_inconclusive_alone(monkeypatch, capsys):
    rc, out, _, _ = _judge(monkeypatch, capsys, [RECEIPT, RECEIPT],
                           [_check("talea-jp-receipt"), _drill(pin="replaced")])
    assert rc == 1 and "talea-jp-receipt OK" in out and "talea-alert-drill INCONCLUSIVE" in out


def test_ercot_judges_its_own_check(monkeypatch, capsys):
    r = hc.Receipt("f" * 40, _utc("2026-12-07T10:00:59"), "2026-12-08")
    checks = [_check("talea-ercot-receipt", last_ping="2026-12-07T10:01:05+00:00"), _drill(),
              _check("talea-jp-receipt", status="new", last_ping=None)]          # JP's state is not ERCOT's
    rc, out, _, _ = _judge(monkeypatch, capsys, [r, r], checks, now=_utc("2026-12-07T10:30:00"), market=ERCOT)
    assert rc == 0 and "talea-ercot-receipt OK (receipt for 2026-12-08" in out and "talea-jp-receipt" not in out


@pytest.mark.parametrize("argv, code", [([], 2), (["--market"], 2), (["--market", "es"], 2)])
def test_main_refuses_a_missing_or_unknown_market(argv, code, capsys):
    assert hc.main(argv) == code


def test_main_is_red_with_a_name_on_anything_unexpected(monkeypatch, capsys):
    monkeypatch.setattr(hc, "judge", lambda *a, **k: (_ for _ in ()).throw(TypeError("x")))
    assert hc.main(["--market", "jp"]) == 1
    assert capsys.readouterr().out == "hc-routing: RESULT=red (unexpected TypeError)\n"


def test_main_judges_the_named_market(monkeypatch):
    seen = []
    monkeypatch.setattr(hc, "judge", lambda market, env, repo: seen.append(market.slug) or 0)
    assert hc.main(["--market", "ercot"]) == 0 and seen == ["ercot"]


# --- the workflows and red-main ----------------------------------------------------

def _code(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


@pytest.mark.parametrize("slug, writer", [("jp", "jp-tick"), ("ercot", "ercot-tick")])
def test_each_detector_workflow_is_its_own_market_s(slug, writer):
    text = private_file(f".github/workflows/hc-routing-{slug}.yml").read_text()
    code = _code(text)
    assert re.search(rf"^name: hc-routing-{slug}$", text, re.M)
    assert re.search(rf"^  workflow_run:\n    workflows: \[{writer}\]\n    types: \[completed\]\n"
                     r"    branches: \[main\]$", code, re.M), code
    assert re.search(r'^  schedule:\n    - cron: "23 17 \* \* \*"$', code, re.M)
    assert re.search(r"^permissions:\n  contents: read\n\n", code, re.M) and code.count("permissions:") == 1
    on = re.search(r"^on:\n((?:  .*\n|\n)+)", code + "\n", re.M).group(1)
    assert re.findall(r"^  (\S+):", on, re.M) == ["workflow_run", "schedule", "workflow_dispatch"]
    assert re.search(rf"^concurrency:\n  group: hc-routing-{slug}\n  cancel-in-progress: false$", code, re.M)
    assert "fetch-depth: 0" in code and "--depth" not in code
    assert re.search(rf"run: uv run --no-project python -I scripts/hc_routing\.py --market {slug}$", code, re.M)
    other = "jp" if slug == "ercot" else "ercot"
    # the key and the pins: secrets of the environment `hc-routing`, which only main
    # may use, in the judge step alone (a variable is printed in every log)
    assert code.count("environment:") == 1
    assert re.search(r"^  judge:\n    runs-on: ubuntu-latest\n    environment: hc-routing\n", code, re.M)
    names = ["TALEA_HC_READONLY_KEY", f"HC_UNIQUE_KEY_{slug.upper()}", "HC_UNIQUE_KEY_DRILL"]
    judge_step = code[code.index("- name: Judge where"):]
    for name in names:
        assert f"          {name}: ${{{{ secrets.{name} }}}}\n" in judge_step, name
    assert re.findall(r"secrets\.([A-Z_]+)", code) == names
    for word in ("vars.", f"HC_UNIQUE_KEY_{other.upper()}", "git push", "contents: write", "HEARTBEAT_URL",
                 "continue-on-error", "environment: writers"):
        assert word not in code, word
    job_raw, steps = conftest.job_bounds(text, "judge")
    job = conftest.plain_int(job_raw)
    bounds = [conftest.plain_int(b) for _, b in steps]
    assert bounds == [3, 3, 18] and sum(bounds) <= job - 2 and job == 26, (job, bounds)
    a_slow_day = 5 + 2 * (2 * hc.HC_TIMEOUT + hc.RETRY_WAIT)     # the wait's margin, two samples each asked twice
    assert hc.MATURE.total_seconds() + a_slow_day <= hc.BOUND <= 18 * 60 - 120, "the judgment ends itself, inside its step"


def test_only_the_detectors_use_the_hc_routing_environment():
    folder = private_file(".github/workflows/hc-routing-jp.yml").parent
    users = [p.name for p in sorted(folder.glob("*.y*ml"))
             if re.search(r"hc-routing$|HC_READONLY|HC_UNIQUE", _code(p.read_text()), re.M)
             and p.name != "red-main.yml"]
    assert users == ["hc-routing-ercot.yml", "hc-routing-jp.yml"]
    assert "environment:" not in _code((folder / "red-main.yml").read_text()), "red-main never holds the key"


def test_red_main_reports_each_detector_as_its_own_target_placed_by_attempt():
    sys.path.insert(0, str(ROOT / "scripts"))
    import red_main_alert as rma
    for slug in ("jp", "ercot"):
        t = rma.TARGETS[f"hc-routing-{slug}"]
        assert t.workflow == f"hc-routing-{slug}.yml" and t.by_attempt and t.counts is None
        other = "jp" if slug == "ercot" else "ercot"
        assert f"talea-{slug}-receipt" in t.why and f"talea-{other}-receipt" not in t.why
    text = private_file(".github/workflows/red-main.yml").read_text()
    listed = re.search(r"workflow_run:\s*\n\s*workflows: \[([^\]]*)\]", text).group(1)
    names = [w.strip() for w in listed.split(",")]
    assert "hc-routing-jp" in names and "hc-routing-ercot" in names
    for slug in ("jp", "ercot"):
        title = {"jp": "JP's", "ercot": "ERCOT's"}[slug]
        assert (f"      - name: Report {title} healthchecks routing (issue + email)\n"
                "        if: ${{ always() && !inputs.drill }}\n        env:\n"
                "          GITHUB_TOKEN: ${{ github.token }}\n"
                "          ALERT_SMTP_USER: ${{ secrets.ALERT_SMTP_USER }}\n"
                "          ALERT_SMTP_PASSWORD: ${{ secrets.ALERT_SMTP_PASSWORD }}\n"
                "          ALERT_EMAIL_TO: ${{ secrets.ALERT_EMAIL_TO }}\n"
                "        run: uv run --no-project python scripts/red_main_alert.py "
                f"--target hc-routing-{slug}\n") in text, "without these the issue or the email is lost"


def test_a_redirect_within_healthchecks_api_is_followed():
    h = hc._OnlyHealthchecksAPI()
    req = urllib.request.Request(hc.HC_API + "checks/", headers={"X-Api-Key": KEY})
    new = h.redirect_request(req, None, 302, "Found", {}, hc.HC_API + "checks/?page=1")
    assert new.full_url == hc.HC_API + "checks/?page=1"
