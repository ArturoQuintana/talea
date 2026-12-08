"""JP's kicker (scripts/jp_kicker.py, .github/workflows/jp-kicker.yml; register D-44).

When the server's evening push reaches main, the kicker starts jp.yml if the next
Tokyo day's primary receipt is missing and no jp.yml run is going. A correct skip
must exit 0 and say which skip it was. Anything it could not read or do must exit 1
(red, so red-main reports it). It must never start jp.yml outside JP's window, when
the receipt is on main, or when a run is already going."""
from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

# Bound here, at collection: a later `import conftest` can return another
# folder's conftest.py in the full suite (as tests/test_git_divergence.py notes).
import conftest
from conftest import private_file

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import jp_kicker as k  # noqa: E402
import kicker as core  # noqa: E402  (the shared core: its module globals are the hooks)

TOKEN = "test-token-not-a-real-one"


@pytest.fixture(autouse=True)
def _no_real_waits(monkeypatch):
    """The retry waits are made instant; tests that count them pass `_sleep`."""
    monkeypatch.setattr(core.time, "sleep", lambda s: None)


def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def _receipt(day: str, strategy: str = "battery-2h2h-persistence", version: str = "1") -> str:
    return json.dumps({"target": day, "strategy": strategy, "strategy_version": version})


class FakeGitHub:
    """jp.yml's run list and the dispatch, recorded. `dispatch_id` is what
    GitHub's answer names as the new run (None: an answer without it)."""
    def __init__(self, runs=(), *, dispatch_id=4242, runs_fail=None, dispatch_fail=None):
        self._runs, self.dispatch_id = list(runs), dispatch_id
        self.runs_fail, self.dispatch_fail = runs_fail, dispatch_fail
        self.calls: list[tuple] = []

    def runs(self, keep=0):
        self.calls.append(("runs",))
        self.kept = keep
        if self.runs_fail:
            raise self.runs_fail
        return self._runs

    def dispatch(self, *, guard=None, clock=None):
        self.calls.append(("dispatch",))
        now = clock() if clock else _utc(EVENING)      # ONE reading, as the real client takes it
        if guard is not None:
            guard(now)                   # the live clock judges that reading
        if self.dispatch_fail:
            raise self.dispatch_fail
        return core.Dispatched(self.dispatch_id, now)


def _go(at: str, gh: FakeGitHub, receipts: str | Exception = "", capsys=None):
    """Run main() at the run's start time `at`; the output must hold EXACTLY
    one OUTCOME line, whatever happened."""
    def read():
        if isinstance(receipts, Exception):
            raise receipts
        return receipts
    rc = k.main([], at=_utc(at), gh=gh, receipts=read, clock=lambda: _utc(at))
    out = capsys.readouterr().out if capsys else ""
    if capsys:
        assert out.count("jp-kicker: OUTCOME=") == 1, out
    return rc, out


# --- the window and the day ---------------------------------------------------

@pytest.mark.parametrize("now, inside", [
    ("2026-12-04T14:59:59", False),
    ("2026-12-04T15:00:00", True),       # 00:00 JST: JP's window opens
    ("2026-12-04T16:01:15", True),       # the server's 17:00 Madrid push, winter
    ("2026-07-04T15:01:10", True),       # the same push in summer (CEST), a minute in
    ("2026-12-04T23:59:59", True),
    ("2026-12-05T00:00:00", True),
    ("2026-12-05T00:49:59", True),
    ("2026-12-05T00:50:00", False),      # ten minutes before the 01:00 UTC gate
    ("2026-12-05T10:00:00", False),      # the server's 11:00 Madrid push, winter
    ("2026-12-05T11:30:00", False),      # its 12:30 Madrid push
])
def test_the_window_is_15_00_to_00_50_utc(now, inside):
    assert k.in_window(_utc(now)) is inside


@pytest.mark.parametrize("now, day", [
    ("2026-12-04T14:59:59", "2026-12-05"),   # 23:59 JST on 12-04: before the window
    ("2026-12-04T15:00:00", "2026-12-06"),   # 00:00 JST on 12-05: the window for 12-06
    ("2026-12-04T16:01:15", "2026-12-06"),
    ("2026-12-05T00:49:59", "2026-12-06"),
    ("2026-12-31T15:00:00", "2027-01-02"),
])
def test_the_day_is_tokyo_s_tomorrow(now, day):
    """The same day jp.yml's dead-man check and the stopgap checker compute."""
    assert k.next_tokyo_day(_utc(now)) == date.fromisoformat(day)


def test_only_the_primary_s_receipt_for_that_day_counts():
    day = date(2026, 12, 6)
    assert k.has_primary(_receipt("2026-12-06") + "\n", day)
    assert k.has_primary("\n" + _receipt("2026-12-05") + "\n\n" + _receipt("2026-12-06") + "\n", day)
    assert not k.has_primary("", day)
    assert not k.has_primary(_receipt("2026-12-05") + "\n", day)
    assert not k.has_primary(_receipt("2026-12-06", strategy="battery-2h2h-climatology") + "\n", day)
    assert not k.has_primary(_receipt("2026-12-06", version="2") + "\n", day)
    assert not k.has_primary(json.dumps({"target": "2026-12-06"}) + "\n", day)


@pytest.mark.parametrize("text", ["not json\n", "[1, 2]\n", '"a string"\n',
                                  _receipt("2026-12-06") + "\n{broken\n"])
def test_a_receipts_file_it_cannot_read_in_full_is_a_failure(text):
    """Never "missing" on a file it could not read: that would start a run on a
    guess, or skip one on a guess."""
    with pytest.raises(core.Failed):
        k.has_primary(text, date(2026, 12, 6))


def test_the_primary_is_loop_s_primary():
    """The receipt the kicker looks for is the one the tick's heartbeat asks about."""
    from talea import loop
    assert core.PRIMARY == (loop.STRATEGY, loop.STRATEGY_VERSION)
    assert (loop.STRATEGIES[0]["strategy"], loop.STRATEGIES[0]["strategy_version"]) == core.PRIMARY


# --- the decision, end to end ---------------------------------------------------

EVENING = "2026-12-04T16:01:15"          # the server's 17:00 Madrid push, winter


def test_outside_the_window_it_reads_nothing_and_starts_nothing(capsys):
    gh = FakeGitHub()
    rc, out = _go("2026-12-05T10:00:05", gh, RuntimeError("must not read"), capsys)
    assert rc == 0 and gh.calls == []
    assert "jp-kicker: OUTCOME=outside-window" in out


def test_with_the_receipt_on_main_it_skips_and_starts_nothing(capsys):
    gh = FakeGitHub()
    rc, out = _go(EVENING, gh, _receipt("2026-12-06") + "\n", capsys)
    assert rc == 0 and gh.calls == [("runs",)]
    assert "jp-kicker: OUTCOME=skipped-receipt" in out and "2026-12-06" in out


def test_the_runs_are_listed_before_the_receipt_is_read(capsys):
    """Agreed fix B1 (2026-12-04): a JP run that finishes between the two
    reads was going when the runs were listed, and its receipt is on main
    when the receipt is read: it is seen through its receipt, and nothing is
    started. Read the other way round, it could be missed in both."""
    order = []
    class Logged(FakeGitHub):
        def runs(self, keep=0):
            order.append("runs")
            return super().runs(keep)
    def receipts():
        order.append("receipts")            # the run finished meanwhile: its receipt is there
        return _receipt("2026-12-06") + "\n"
    gh = Logged([{"id": 12, "event": "schedule", "status": "in_progress",
                  "created_at": "2026-12-04T16:00:50Z"}])
    rc = k.main([], at=_utc(EVENING), gh=gh, receipts=receipts, clock=lambda: _utc(EVENING))
    out = capsys.readouterr().out
    assert order == ["runs", "receipts"]
    assert rc == 0 and "OUTCOME=skipped-receipt" in out and ("dispatch",) not in gh.calls


# Written out here, not taken from the script: a status dropped from the
# script's rule must fail a test, not lose one. GitHub's documented statuses
# that are not `completed`, a status nobody has heard of, and no status at all.
NOT_FINISHED = ["queued", "in_progress", "pending", "waiting", "requested", "action_required",
                "a-status-github-adds-later", None]


@pytest.mark.parametrize("status", NOT_FINISHED)
def test_any_status_but_completed_counts_as_a_run_going(capsys, status):
    run = {"id": 12, "event": "schedule", "created_at": "2026-12-04T15:37:00Z"} | (
        {} if status is None else {"status": status})
    gh = FakeGitHub([{"id": 11, "event": "schedule", "status": "completed"}, run])
    rc, out = _go(EVENING, gh, _receipt("2026-12-05") + "\n", capsys)
    assert rc == 0 and ("dispatch",) not in gh.calls
    assert "jp-kicker: OUTCOME=skipped-active" in out and f"12 schedule {status} for 0 h 24 min" in out
    assert core.unfinished([run]) == [run]


@pytest.mark.parametrize("created, started, says", [
    ("2026-11-20T21:37:00Z", "2026-12-04T15:58:00Z", "for 0 h 03 min"),   # a fresh re-run of an old run
    ("2026-12-04T15:58:00Z", "not a time", "for 0 h 03 min"),             # no readable attempt: created
    ("2026-12-04T15:58:00Z", None, "for 0 h 03 min"),
    ("2026-12-04T16:30:00Z", "2026-12-04T16:30:00Z", "for 0 h 00 min"),   # after the read: never negative
])
def test_a_run_s_age_is_its_latest_attempt_s(capsys, created, started, says):
    """Review, round 3: a re-run started minutes ago of a run created weeks
    ago is minutes old, not stuck; and an age is never printed negative."""
    run = {"id": 12, "event": "schedule", "status": "in_progress", "created_at": created} | (
        {} if started is None else {"run_started_at": started})
    rc, out = _go(EVENING, FakeGitHub([run]), "", capsys)
    assert rc == 0 and "OUTCOME=skipped-active" in out and f"12 schedule in_progress {says}" in out
    assert "-" not in out.split("in_progress", 1)[1].split(")")[0]


@pytest.mark.parametrize("created, red", [
    ("2026-12-04T10:01:16Z", False),      # 5 h 59 min: a slow queue, still a skip
    ("2026-12-04T10:01:14Z", True),       # 6 h and a second: stuck
    ("2026-11-20T21:37:00Z", True),       # a run left unfinished for two weeks
    ("not a time", True),
    (None, True),
])
def test_a_run_unfinished_for_over_six_hours_is_red_not_a_skip(capsys, created, red):
    """Review, round 2: one stuck run anywhere in jp.yml's history would make
    every night a green skip with no alert. A tick is bounded at 15 minutes,
    so an unfinished run that old is stuck, and that is a failure."""
    run = {"id": 12, "event": "schedule", "status": "queued"} | ({} if created is None else {"created_at": created})
    gh = FakeGitHub([run])
    rc, out = _go(EVENING, gh, "", capsys)
    assert ("dispatch",) not in gh.calls
    if red:
        assert rc == 1 and "OUTCOME=failed: a jp.yml run has not finished in over 6 h 00 min" in out
        assert "12 schedule queued" in out
    else:
        assert rc == 0 and "OUTCOME=skipped-active" in out and "for 5 h 59 min" in out


def test_only_completed_runs_are_finished():
    done = [{"id": i, "status": "completed", "conclusion": c}
            for i, c in enumerate(["success", "failure", "cancelled", "timed_out", None])]
    assert core.unfinished(done) == []


@pytest.mark.parametrize("run_id, says", [(4242, "run 4242"), (None, "run id unknown")])
def test_with_no_receipt_and_no_run_going_it_starts_jp_once(capsys, run_id, says):
    gh = FakeGitHub([{"id": 11, "event": "schedule", "status": "completed"}], dispatch_id=run_id)
    rc, out = _go(EVENING, gh, _receipt("2026-12-05") + "\n", capsys)
    assert rc == 0 and gh.calls == [("runs",), ("dispatch",)]
    assert "jp-kicker: OUTCOME=dispatched" in out and says in out and "2026-12-06" in out


@pytest.mark.parametrize("case", ["receipts", "runs", "dispatch"])
def test_anything_it_cannot_read_or_do_is_red_and_says_so(capsys, case):
    gh = FakeGitHub(runs_fail=core.Failed("x") if case == "runs" else None,
                    dispatch_fail=core.Failed("y") if case == "dispatch" else None)
    receipts = core.Failed("main could not be fetched") if case == "receipts" else ""
    rc, out = _go(EVENING, gh, receipts, capsys)
    assert rc == 1 and "jp-kicker: OUTCOME=failed: " in out


@pytest.mark.parametrize("where", ["receipts", "runs", "dispatch"])
def test_anything_unexpected_is_red_with_one_outcome_line_and_no_traceback(capsys, where):
    boom = TypeError("not the shape we read")
    gh = FakeGitHub(runs_fail=boom if where == "runs" else None,
                    dispatch_fail=boom if where == "dispatch" else None)
    rc, out = _go(EVENING, gh, boom if where == "receipts" else "", capsys)
    assert rc == 1 and "jp-kicker: OUTCOME=failed: unexpected TypeError" in out
    assert "Traceback" not in out + capsys.readouterr().err


ENV = (("GITHUB_TOKEN", TOKEN), ("GITHUB_REPOSITORY", "o/r"), ("GITHUB_RUN_ID", "7"), ("GITHUB_RUN_ATTEMPT", "1"))


@pytest.mark.parametrize("missing", [name for name, _ in ENV])
def test_without_its_environment_it_fails_red(monkeypatch, capsys, missing):
    for name, value in ENV:
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(missing)
    assert k.main([]) == 1
    out = capsys.readouterr().out
    assert f"OUTCOME=failed: {missing} not set" in out and out.count("OUTCOME=") == 1


def test_it_decides_on_its_own_run_s_start_time(monkeypatch, capsys):
    """Not the clock while it works: the same `run_started_at` red-main reads,
    of THIS attempt (Codex, ERCOT design round 2): the attempt's own record,
    never the run's, whose current attempt a re-run changes."""
    for name, value in ENV:
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    seen = []
    def _open(req, timeout):
        seen.append(req.full_url)
        return Resp(200, json.dumps({"run_attempt": 2, "run_started_at": "2026-12-05T10:00:05Z"}).encode())
    monkeypatch.setattr(core, "_opener", type("O", (), {"open": staticmethod(_open)})())
    assert k.main([]) == 0
    assert seen == ["https://api.github.com/repos/o/r/actions/runs/7/attempts/2"]
    assert "OUTCOME=outside-window (run started 2026-12-05T10:00:05Z" in capsys.readouterr().out


@pytest.mark.parametrize("stamp", ["yesterday", None, "2026-12-05T10:00:05"])
def test_a_start_time_it_cannot_read_is_a_failure(stamp):
    _open, _ = _opener(Resp(200, json.dumps({"run_attempt": 1, "run_started_at": stamp}).encode()))
    with pytest.raises(core.Failed):
        k.GitHub("o/r", TOKEN, _open=_open).started_at("7", 1)


@pytest.mark.parametrize("given", [2, "1", None, True, 0])
def test_another_attempt_s_start_is_never_taken_for_this_one(given):
    """The attempt's record must name THIS attempt, as a whole number; else
    nothing is decided on it."""
    body = {"run_started_at": "2026-12-05T16:00:05Z"} | ({} if given is None else {"run_attempt": given})
    _open, _ = _opener(Resp(200, json.dumps(body).encode()))
    with pytest.raises(core.Failed, match="this attempt's start could not be read"):
        k.GitHub("o/r", TOKEN, _open=_open).started_at("7", 1)


@pytest.mark.parametrize("attempt", ["0", "x", "-1", "1.5"])
def test_an_attempt_number_that_is_not_a_whole_number_is_red(monkeypatch, capsys, attempt):
    for name, value in ENV:
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", attempt)
    assert k.main([]) == 1
    assert "OUTCOME=failed: GITHUB_RUN_ATTEMPT is not a whole number" in capsys.readouterr().out


# --- the REST calls, against a fake GitHub ---------------------------------------

class Resp:
    def __init__(self, status: int, body: bytes = b""):
        self.status, self._body = status, body
    def read(self):
        return self._body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


def _opener(*answers):
    """Answers in turn; the last one repeats."""
    seen = []
    def _open(req, timeout):
        seen.append(req)
        answer = answers[min(len(seen), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer
    return _open, seen


def test_the_dispatch_starts_jp_yml_on_main_and_asks_for_the_run_s_id():
    _open, seen = _opener(Resp(200, json.dumps({"workflow_run_id": 47284709866}).encode()))
    assert k.GitHub("o/r", TOKEN, _open=_open).dispatch().run_id == 47284709866
    req = seen[0]
    assert req.get_method() == "POST"
    assert req.full_url == "https://api.github.com/repos/o/r/actions/workflows/jp.yml/dispatches"
    assert json.loads(req.data) == {"ref": "main", "return_run_details": True}
    assert req.get_header("Authorization") == f"Bearer {TOKEN}"


@pytest.mark.parametrize("answer", [Resp(204), Resp(200, b""), Resp(200, b"<html>"), Resp(200, b"[1]"),
                                    Resp(200, b'{"workflow_run_id": "47"}'),
                                    Resp(200, b'{"workflow_run_id": true}'), Resp(200, b"{}")])
def test_an_accepted_dispatch_stands_whatever_its_answer_says_of_the_id(answer):
    """The outcome rests on acceptance alone (200 or 204). Reading the id is
    best effort: nothing in it can turn an accepted start red."""
    _open, _ = _opener(answer)
    assert k.GitHub("o/r", TOKEN, _open=_open).dispatch().run_id is None


@pytest.mark.parametrize("answer", [Resp(201), Resp(202),
                                    urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(TOKEN.encode())),
                                    urllib.error.HTTPError("u", 422, "Unprocessable", {}, None),
                                    urllib.error.URLError("down"), TimeoutError()])
def test_a_dispatch_github_did_not_accept_is_a_failure_that_names_no_token(answer, capsys):
    _open, _ = _opener(answer)
    gh = k.GitHub("o/r", TOKEN, _open=_open)
    with pytest.raises(core.Failed) as exc:
        gh.dispatch()
    assert TOKEN not in str(exc.value)


def _page(n: int, status: str = "completed", start: int = 0) -> bytes:
    return json.dumps({"workflow_runs": [{"id": start + i, "status": status} for i in range(n)]}).encode()


def test_every_run_is_read_page_by_page_to_a_short_page():
    """A run that is going but older than the newest hundred (a re-run of an
    old run) must still be seen."""
    going = json.dumps({"workflow_runs": [{"id": 999, "status": "in_progress"}]}).encode()
    going = json.dumps(json.loads(going) | {"total_count": 201}).encode()
    _open, seen = _opener(Resp(200, _counted(100, 201)), Resp(200, _counted(100, 201, 100)), Resp(200, going))
    runs = k.GitHub("o/r", TOKEN, _open=_open).runs()
    assert len(runs) == 201 and core.unfinished(runs) == [{"id": 999, "status": "in_progress"}]
    assert [r.full_url.split("?")[1] for r in seen] == [
        "per_page=100&page=1", "per_page=100&page=2", "per_page=100&page=3"]
    assert seen[0].full_url.startswith("https://api.github.com/repos/o/r/actions/workflows/jp.yml/runs?")


def _counted(n: int, total, start: int = 0) -> bytes:
    got = json.loads(_page(n, start=start))
    return json.dumps(got | {"total_count": total}).encode()


@pytest.mark.parametrize("total, second, complete, pages, says", [
    (200, 100, True, 2, None),           # exactly the cap, full last page: the whole history
    (150, 50, True, 2, None),            # a short last page at the count
    (201, 100, False, 1, "counts 201 runs, more than 2 pages"),   # over the cap: refused at once
    (None, 100, False, 1, "not a whole number"),       # an explicit null (agreed fix B3)
    ("200", 100, False, 1, "not a whole number"),
    # Review, round 3: a count that contradicts the rows is never believed
    (150, 100, False, 2, "counts 150 runs but 200 were read"),    # fewer than already read
    (180, 50, False, 2, "ended at 150 runs but counts 180"),      # the history ends short of it
    (50, 100, False, 1, "counts 50 runs but 100 were read"),
])
def test_a_history_is_complete_only_when_its_count_agrees(monkeypatch, total, second, complete, pages, says):
    """Rounds 2 and 3: a history of exactly the cap's size is complete; one
    longer than the cap, one whose size cannot be told, or one whose count
    contradicts the rows read, is not."""
    monkeypatch.setattr(core, "MAX_PAGES", 2)
    _open, seen = _opener(Resp(200, _counted(100, total)), Resp(200, _counted(second, total, 100)))
    gh = k.GitHub("o/r", TOKEN, _open=_open)
    if complete:
        assert len(gh.runs()) == 100 + second
    else:
        with pytest.raises(core.Failed, match=says):
            gh.runs()
    assert len(seen) == pages


@pytest.mark.parametrize("total, says", [(5001, "more than"), (3, "but 7 were read"), (9, "ended at 7"),
                                         # review, round 4: only a true integer is a count
                                         (5001.0, "not a whole number"), (7.0, "not a whole number"),
                                         (True, "not a whole number"), (False, "not a whole number"),
                                         ("7", "not a whole number")])
def test_a_contradictory_count_on_a_short_first_page_is_refused(total, says):
    _open, _ = _opener(Resp(200, _counted(7, total)))
    with pytest.raises(core.Failed, match=says):
        k.GitHub("o/r", TOKEN, _open=_open).runs()


@pytest.mark.parametrize("body", [b"<html>", b"[1, 2]", b'{"workflow_runs": null}', b"{}",
                                  b'{"workflow_runs": [1]}', b'{"workflow_runs": {"id": 1}}'])
def test_a_run_list_it_cannot_read_is_a_failure(body):
    _open, _ = _opener(Resp(200, body))
    with pytest.raises(core.Failed):
        k.GitHub("o/r", TOKEN, _open=_open).runs()


def test_a_redirect_off_github_s_api_is_refused_and_one_on_it_is_followed():
    """The token never leaves GitHub's API: as team/main_push_provenance.py."""
    import urllib.request
    h = core._OnlyGitHubAPI()
    req = urllib.request.Request("https://api.github.com/repos/o/r/actions/workflows/jp.yml/runs",
                                 headers={"Authorization": f"Bearer {TOKEN}"})
    with pytest.raises(urllib.error.URLError, match="refused"):
        h.redirect_request(req, None, 302, "Found", {}, "https://elsewhere.example/steal")
    with pytest.raises(urllib.error.URLError, match="refused"):
        h.redirect_request(req, None, 302, "Found", {}, "https://api.github.com.elsewhere.example/x")
    assert h.redirect_request(req, None, 302, "Found", {}, "https://api.github.com/repositories/1/x")
    assert any(isinstance(x, core._OnlyGitHubAPI) for x in core._opener.handlers)


def test_a_request_off_github_s_api_is_never_made():
    _open, seen = _opener(Resp(204))
    with pytest.raises(core.Failed, match="refused"):
        k.GitHub("o/r", TOKEN, api="https://elsewhere.example", _open=_open).dispatch()
    assert seen == []


# --- the receipts come from main as it is now, not from the checkout ------------

def _git(repo: Path, *args: str) -> str:
    assert shutil.which("git"), "git is not installed: this test drives real git and never skips"
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _shallow_runner(tmp_path: Path) -> tuple[Path, Path]:
    """origin, and a runner as actions/checkout leaves it (shallow, detached),
    after which JP's receipt for 2026-12-06 landed on main."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    _git(seed, "config", "user.email", "t@t"); _git(seed, "config", "user.name", "t")
    _git(seed, "checkout", "-q", "-b", "main")
    (seed / "Data/jp").mkdir(parents=True)
    (seed / "Data/jp/receipts.jsonl").write_text(_receipt("2026-12-05") + "\n")
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "seed"); _git(seed, "push", "-q", "origin", "main")
    runner = tmp_path / "runner"
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", str(runner))
    _git(runner, "checkout", "-q", "--detach")
    (seed / "Data/jp/receipts.jsonl").write_text(_receipt("2026-12-05") + "\n" + _receipt("2026-12-06") + "\n")
    _git(seed, "commit", "-qam", "data: jp tick"); _git(seed, "push", "-q", "origin", "main")
    return origin, runner


def test_the_receipts_are_read_from_main_fetched_now(tmp_path, monkeypatch):
    """The run checks out the commit that started it. If JP's receipt lands
    after that, the checkout has not got it; the kicker must see it anyway."""
    origin, runner = _shallow_runner(tmp_path)
    monkeypatch.chdir(runner)
    text = k.fetch_receipts()
    assert k.has_primary(text, date(2026, 12, 6))
    assert not k.has_primary((runner / "Data/jp/receipts.jsonl").read_text(), date(2026, 12, 6))


def test_a_fetch_that_fails_three_times_is_a_failure(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main", str(tmp_path / "lonely"))
    monkeypatch.chdir(tmp_path / "lonely")
    slept = []
    with pytest.raises(core.Failed, match="could not be fetched .*3 tries"):
        k.fetch_receipts(_sleep=slept.append)
    assert slept == [10, 10]


def test_a_fetch_that_fails_once_is_tried_again(tmp_path, monkeypatch):
    """The night has one kicker run: a passing fault must not cost it."""
    real = subprocess.run
    calls = []
    def flaky(cmd, **kw):
        calls.append(cmd[1])
        if cmd[1] == "fetch" and calls.count("fetch") == 1:
            raise subprocess.CalledProcessError(128, cmd)
        return real(cmd, **kw)
    origin, runner = _shallow_runner(tmp_path)
    monkeypatch.chdir(runner)
    monkeypatch.setattr(core.subprocess, "run", flaky)
    slept = []
    assert k.has_primary(k.fetch_receipts(_sleep=slept.append), date(2026, 12, 6))
    assert calls.count("fetch") == 2 and slept == [10]


# --- the workflow ------------------------------------------------------------------

def _workflow() -> str:
    return private_file(".github/workflows/jp-kicker.yml").read_text()


def _code(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def test_the_kicker_rides_on_pushes_to_main_outside_jp_and_ercot():
    """Its only trigger: a push to main that changes Data/ outside the two
    Actions writers' folders (their deploy-key pushes start workflows too, so
    including Data/jp would loop on JP's own commit)."""
    code = _code(_workflow())
    on = code.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    assert on == ("  push:\n    branches: [main]\n    paths:\n"
                  '      - "Data/**"\n      - "!Data/jp/**"\n      - "!Data/ercot/**"'), on


def test_the_kicker_may_start_workflows_and_read_and_nothing_else():
    code = _code(_workflow())
    assert re.search(r"^permissions:\n  actions: write\n  contents: read\n\n", code, re.M)
    assert code.count("permissions:") == 1, "no job widens or narrows it"
    assert "secrets." not in code, "it uses the job's own token only"
    assert "environment:" not in code, "never the writers environment or its key"
    for word in ("git push", "git commit", "talea tick", "contents: write", "write-all"):
        assert word not in code, word


KICKER_STEP_BOUNDS = [2, 3, 4]          # checkout, setup-uv, the script


def _check_kicker_bounds(text: str) -> None:
    """The kicker's job, as PARSED: a whole-number job bound of at most 15, a
    whole-number bound on every step, exactly the agreed list, the steps' sum
    at most the job's minus 1, and `continue-on-error` nowhere."""
    job_raw, steps = conftest.job_bounds(text, "kick")
    job = conftest.plain_int(job_raw)
    assert job <= 15, job
    bounds = [conftest.plain_int(b) for _, b in steps]
    assert bounds == KICKER_STEP_BOUNDS, steps
    assert sum(bounds) <= job - 1, (job, bounds)
    assert conftest.key_paths(conftest.load_workflow(text), "continue-on-error") == []


def test_every_step_has_a_bound_and_together_they_fall_inside_the_job_s():
    """Review, round 1: a hang that only the job's bound ends is `cancelled`,
    which red-main does not count; a step that runs past its own bound is a
    `failure` (measured on the throwaway repository, run 47284763905). So every
    step is bounded inside the job's. Round 8: read from the parsed file."""
    _check_kicker_bounds(_workflow())


CHECKOUT = "      - uses: actions/checkout@v4\n        timeout-minutes: 2\n"


@pytest.mark.parametrize("new", [
    CHECKOUT + "      - name: unbounded\n        run: sleep 9999\n",
    # Codex, round 7: a quoted name opened on the checkout step swallows its bound
    '      - uses: actions/checkout@v4\n        name: "Checkout\n        timeout-minutes: 2\n        "\n',
    CHECKOUT + '        "continue\\x2don-error": true\n',
    "      - uses: actions/checkout@v4\n        timeout-minutes: '2'\n",
    "      - uses: actions/checkout@v4\n        timeout-minutes: 1\n",          # the exact values, not the count
])
def test_each_disguise_of_the_kicker_s_bounds_fails_the_check(new):
    text = _workflow()
    assert text.count(CHECKOUT) == 1
    with pytest.raises(AssertionError):
        _check_kicker_bounds(text.replace(CHECKOUT, new))


@pytest.mark.parametrize("bound", ["017", "16", "8"])     # 017: 15 to PyYAML, 17 to Actions; 8: the margin
def test_the_kicker_s_job_bound_is_judged_as_actions_reads_it(bound):
    text = _workflow()
    assert text.count("    timeout-minutes: 10\n") == 1
    with pytest.raises(AssertionError):
        _check_kicker_bounds(text.replace("    timeout-minutes: 10\n", f"    timeout-minutes: {bound}\n"))


def test_the_kicker_has_its_own_group():
    code = _code(_workflow())
    assert re.search(r"^    concurrency:\n      group: jp-kicker\n      cancel-in-progress: false$", code, re.M)
    assert "jp-tick" not in code, "a kicker run must never wait in, or replace a run in, JP's group"


def test_the_kicker_runs_this_script_with_its_token():
    code = _code(_workflow())
    assert re.search(r"^        env:\n          GITHUB_TOKEN: \$\{\{ github\.token \}\}\n"
                     r"        run: uv run --no-project python scripts/jp_kicker\.py$", code, re.M), code


def test_receipts_on_main_that_are_not_utf8_are_a_failure(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    _git(seed, "config", "user.email", "t@t"); _git(seed, "config", "user.name", "t")
    _git(seed, "checkout", "-q", "-b", "main")
    (seed / "Data/jp").mkdir(parents=True)
    (seed / "Data/jp/receipts.jsonl").write_bytes(b"\xff\xfe not utf-8\n")
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "seed"); _git(seed, "push", "-q", "origin", "main")
    runner = tmp_path / "runner"
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", str(runner))
    monkeypatch.chdir(runner)
    with pytest.raises(core.Failed, match="not UTF-8"):
        k.fetch_receipts()


def test_main_without_jp_s_receipts_file_is_a_failure(tmp_path, monkeypatch):
    origin, runner = _shallow_runner(tmp_path)
    seed = tmp_path / "seed"
    _git(seed, "rm", "-q", "Data/jp/receipts.jsonl"); _git(seed, "commit", "-qm", "gone")
    _git(seed, "push", "-q", "origin", "main")
    monkeypatch.chdir(runner)
    with pytest.raises(core.Failed, match="could not be read from main"):
        k.fetch_receipts()



# --- round 2: an accepted start stays accepted; reads are retried --------------

class CutResp(Resp):
    """The status has arrived; reading the body then fails."""
    def __init__(self, status: int, exc: Exception):
        super().__init__(status)
        self._exc = exc
    def read(self):
        raise self._exc


@pytest.mark.parametrize("exc", [TimeoutError("read timed out"), ConnectionResetError(),
                                 __import__("http.client").client.IncompleteRead(b"{\"workflow")])
def test_an_accepted_start_whose_answer_is_cut_off_stays_dispatched(capsys, exc):
    """Review, round 2: the status is read first; a body lost after it is the
    run id unknown, never a red run over a start GitHub accepted."""
    _open, seen = _opener(CutResp(200, exc))
    gh = k.GitHub("o/r", TOKEN, _open=_open)
    assert gh.dispatch().run_id is None and len(seen) == 1

    class Both(FakeGitHub):
        def dispatch(self, **kw):
            self.calls.append(("dispatch",))
            return gh.dispatch(**kw)
    rc, out = _go(EVENING, Both([]), "", capsys)
    assert rc == 0 and "OUTCOME=dispatched" in out and "run id unknown" in out


def test_a_cut_off_read_of_a_run_list_is_retried_then_a_failure():
    slept = []
    _open, seen = _opener(CutResp(200, TimeoutError()))
    with pytest.raises(core.Failed, match="cut off"):
        k.GitHub("o/r", TOKEN, _open=_open, _sleep=slept.append).runs()
    assert len(seen) == 3 and slept == [5, 5]


@pytest.mark.parametrize("first", [urllib.error.URLError("down"), TimeoutError(),
                                   urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None),
                                   urllib.error.HTTPError("u", 429, "Too Many", {}, None),
                                   CutResp(200, ConnectionResetError())])
def test_a_passing_fault_in_a_read_is_tried_again(first):
    slept = []
    _open, seen = _opener(first, Resp(200, json.dumps({"run_attempt": 1, "run_started_at": "2026-12-04T16:01:15Z"}).encode()))
    at = k.GitHub("o/r", TOKEN, _open=_open, _sleep=slept.append).started_at("7", 1)
    assert at == _utc("2026-12-04T16:01:15") and len(seen) == 2 and slept == [5]


@pytest.mark.parametrize("code", [401, 403, 404, 422])
def test_a_refusal_is_not_retried(code):
    slept = []
    _open, seen = _opener(urllib.error.HTTPError("u", code, "No", {}, None))
    with pytest.raises(core.Failed, match=f"HTTP {code}"):
        k.GitHub("o/r", TOKEN, _open=_open, _sleep=slept.append).started_at("7", 1)
    assert len(seen) == 1 and slept == []


def test_a_422_for_the_run_details_asks_once_more_without_them():
    """Review, round 2: if GitHub ever refuses `return_run_details`, the start
    must still happen."""
    _open, seen = _opener(urllib.error.HTTPError("u", 422, "Unprocessable", {}, None), Resp(204))
    assert k.GitHub("o/r", TOKEN, _open=_open).dispatch().run_id is None
    assert [json.loads(r.data) for r in seen] == [{"ref": "main", "return_run_details": True},
                                                  {"ref": "main"}]


@pytest.mark.parametrize("second", [urllib.error.HTTPError("u", 422, "Unprocessable", {}, None),
                                    urllib.error.HTTPError("u", 403, "Forbidden", {}, None)])
def test_a_start_refused_both_ways_is_a_failure(second):
    _open, seen = _opener(urllib.error.HTTPError("u", 422, "Unprocessable", {}, None), second)
    with pytest.raises(core.Failed, match="HTTP"):
        k.GitHub("o/r", TOKEN, _open=_open).dispatch()
    assert len(seen) == 2


@pytest.mark.parametrize("first", [urllib.error.URLError("down"), TimeoutError(),
                                   urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None)])
def test_a_start_is_never_asked_for_twice_on_a_fault(first):
    """A start that may have been accepted is not repeated: one run, or a red run."""
    _open, seen = _opener(first, Resp(204))
    with pytest.raises(core.Failed):
        k.GitHub("o/r", TOKEN, _open=_open).dispatch()
    assert len(seen) == 1



# --- round 3: one deadline for the whole run ------------------------------------

class Clock:
    """A monotonic clock the test moves."""
    def __init__(self):
        self.t = 1000.0
    def __call__(self):
        return self.t


def test_a_call_is_not_made_once_the_deadline_has_run_out(capsys):
    clock = Clock()
    deadline = core.Deadline(_clock=clock)
    clock.t += core.DEADLINE - core.RESERVE                 # only the reserve is left
    _open, seen = _opener(Resp(204))
    gh = k.GitHub("o/r", TOKEN, _open=_open, deadline=deadline)
    rc = k.main([], at=_utc(EVENING), gh=gh, receipts=lambda: "", clock=lambda: _utc(EVENING))
    out = capsys.readouterr().out
    assert rc == 1 and seen == []
    assert out.count("OUTCOME=") == 1 and f"OUTCOME=failed: the kicker's {core.DEADLINE} s ran out" in out


def test_each_call_takes_its_limit_from_the_time_left():
    clock = Clock()
    deadline = core.Deadline(_clock=clock)
    clock.t += core.DEADLINE - core.RESERVE - 12             # 12 s left before the reserve
    limits = []
    def _open(req, timeout):
        limits.append(timeout)
        return Resp(200, b'{"run_attempt": 1, "run_started_at": "2026-12-04T16:01:15Z"}')
    k.GitHub("o/r", TOKEN, _open=_open, deadline=deadline).started_at("7", 1)
    assert limits == [12]


@pytest.mark.parametrize("left, posts", [(core.POST_MIN - 1, False), (core.POST_MIN, True), (core.POST_MIN + 30, True)])
def test_a_start_is_asked_for_only_with_time_enough_to_hear_the_answer(capsys, left, posts):
    """Review, round 4: below POST_MIN seconds left, our own client's limit
    could cut off a POST that GitHub accepts. Then no POST at all, and red."""
    clock = Clock()
    deadline = core.Deadline(_clock=clock)
    clock.t += core.DEADLINE - core.RESERVE - left
    _open, seen = _opener(Resp(204))
    gh = k.GitHub("o/r", TOKEN, _open=_open, deadline=deadline)

    class Real(FakeGitHub):
        def dispatch(self, **kw):
            self.calls.append(("dispatch",))
            return gh.dispatch(**kw)
    rc, out = _go(EVENING, Real([]), "", capsys)
    if posts:
        assert rc == 0 and len(seen) == 1 and "OUTCOME=dispatched" in out
    else:
        assert rc == 1 and seen == []
        assert f"OUTCOME=failed: the kicker's {core.DEADLINE} s ran out before POST" in out


def test_the_422_fallback_also_needs_time_enough(monkeypatch):
    clock = Clock()
    deadline = core.Deadline(_clock=clock)
    def _open(req, timeout):
        clock.t += core.DEADLINE - core.RESERVE - (core.POST_MIN - 1)   # the first POST leaves too little
        raise urllib.error.HTTPError("u", 422, "Unprocessable", {}, None)
    seen = []
    def counting(req, timeout):
        seen.append(req)
        return _open(req, timeout)
    with pytest.raises(core.Failed, match="ran out before POST"):
        k.GitHub("o/r", TOKEN, _open=counting, deadline=deadline).dispatch()
    assert len(seen) == 1


def test_every_outcome_line_is_flushed():
    """Review, round 4: the line must be out before anything can end the process."""
    src = (ROOT / "scripts" / "kicker.py").read_text()
    prints = re.findall(r'print\(f"\{(?:head|market\.key)\}.*?\)\n', src, re.S)
    assert len(prints) == 6, prints
    assert all("flush=True" in p for p in prints), [p for p in prints if "flush=True" not in p]


def test_retries_stop_when_the_deadline_is_near():
    clock = Clock()
    deadline = core.Deadline(_clock=clock)
    slept = []
    def _open(req, timeout):
        clock.t += core.DEADLINE - core.RESERVE - 8          # the first try leaves 8 s: no room to wait 5 and call
        raise urllib.error.URLError("down")
    with pytest.raises(core.Failed, match="could not be reached"):
        k.GitHub("o/r", TOKEN, _open=_open, _sleep=slept.append, deadline=deadline).started_at("7", 1)
    assert slept == []


def test_the_fetch_takes_its_limit_from_the_deadline_and_stops_retrying(monkeypatch):
    clock = Clock()
    deadline = core.Deadline(_clock=clock)
    clock.t += core.DEADLINE - core.RESERVE - 9
    limits = []
    def failing(cmd, **kw):
        limits.append(kw["timeout"])
        raise subprocess.CalledProcessError(128, cmd)
    monkeypatch.setattr(core.subprocess, "run", failing)
    slept = []
    with pytest.raises(core.Failed, match="could not be fetched .*1 tries"):
        k.fetch_receipts(deadline=deadline, _sleep=slept.append)
    assert limits == [9] and slept == []
    clock.t += 9
    with pytest.raises(core.Failed, match="ran out before fetching main"):
        k.fetch_receipts(deadline=deadline)


class SlowResp(Resp):
    """The status has arrived; the body never does."""
    def __init__(self, status: int):
        super().__init__(status)
        import threading
        self.never = threading.Event()
    def read(self):
        self.never.wait(30)
        return b'{"workflow_run_id": 1}'


def test_an_accepted_start_whose_body_hangs_prints_dispatched_within_the_body_bound(monkeypatch, capsys):
    """Review, round 3: the optional body read after an accepted start is
    bounded on its own, so OUTCOME=dispatched is printed long before the
    step's bound could kill the run."""
    import time as _time
    monkeypatch.setattr(core, "BODY_READ", 0.2)
    slow = SlowResp(200)
    _open, _ = _opener(slow)
    gh = k.GitHub("o/r", TOKEN, _open=_open)

    class Real(FakeGitHub):
        def dispatch(self, **kw):
            self.calls.append(("dispatch",))
            return gh.dispatch(**kw)
    began = _time.monotonic()
    rc, out = _go(EVENING, Real([]), "", capsys)
    assert _time.monotonic() - began < 5
    assert rc == 0 and "OUTCOME=dispatched" in out and "run id unknown" in out
    slow.never.set()


def test_the_budget_fits_inside_the_workflow_step_s_bound():
    """The script's whole budget, with its reserve, is well inside the step's
    bound, which also has to cover uv starting Python."""
    step_bound = int(re.search(r"Start jp\.yml if[^\n]*\n        timeout-minutes: (\d+)",
                               _workflow()).group(1)) * 60
    assert core.DEADLINE + 60 <= step_bound and core.BODY_READ < core.RESERVE


def test_main_hands_its_one_deadline_to_the_fetch(monkeypatch, capsys):
    seen = []
    def fetch(market, *, deadline=None, _sleep=None):
        seen.append(deadline)
        return _receipt("2026-12-06") + "\n"
    monkeypatch.setattr(core, "fetch_receipts", fetch)
    assert k.main([], at=_utc(EVENING), gh=FakeGitHub()) == 0
    assert len(seen) == 1 and isinstance(seen[0], core.Deadline)
    assert "OUTCOME=skipped-receipt" in capsys.readouterr().out


# --- round 5 (the agreed plan, 2026-12-04) -------------------------------------------

def test_a_page_without_a_count_is_refused():
    """Agreed fix B3: the count is required on every page; there is no
    uncounted path. If GitHub ever stopped sending it, the kicker is red that
    evening and names the cause, rather than trust a short page."""
    _open, _ = _opener(Resp(200, _page(7)))
    with pytest.raises(core.Failed, match="gives no count"):
        k.GitHub("o/r", TOKEN, _open=_open).runs()


class Ticking:
    """A monotonic clock that moves `step` seconds at every reading."""
    def __init__(self, step: float):
        self.t, self.step = 1000.0, step
    def __call__(self):
        self.t += self.step
        return self.t


def test_one_time_sample_decides_both_whether_to_post_and_the_post_s_limit():
    """Agreed fix B2: the check against POST_MIN and the POST's own time limit
    come from ONE reading of the clock. Here the clock moves 3 s at every
    reading: a second reading would give the POST a limit under POST_MIN."""
    clock = Ticking(3)
    deadline = core.Deadline(_clock=clock)
    clock.t = deadline.end - core.RESERVE - (core.POST_MIN + 1) - 3   # the next reading leaves POST_MIN + 1
    limits = []
    def _open(req, timeout):
        limits.append(timeout)
        return Resp(204)
    k.GitHub("o/r", TOKEN, _open=_open, deadline=deadline).dispatch()
    assert limits == [core.POST_MIN + 1]


def test_the_422_fallback_takes_one_sample_too():
    clock = Ticking(3)
    deadline = core.Deadline(_clock=clock)
    clock.t = deadline.end - core.RESERVE - (core.POST_MIN + 4) - 3   # first POST: POST_MIN + 4 left
    limits = []
    def _open(req, timeout):
        limits.append(timeout)
        if len(limits) == 1:
            raise urllib.error.HTTPError("u", 422, "Unprocessable", {}, None)
        return Resp(204)
    k.GitHub("o/r", TOKEN, _open=_open, deadline=deadline).dispatch()
    assert limits == [core.POST_MIN + 4, core.POST_MIN + 1]          # one reading each, 3 s apart


def test_post_min_is_pinned():
    """Agreed fix B4: big enough for GitHub to answer, small enough to leave the
    rest of the budget to the reads."""
    assert 20 <= core.POST_MIN <= 30
    assert core.POST_MIN + core.RESERVE < core.DEADLINE


# --- round 6 -------------------------------------------------------------------------

@pytest.mark.parametrize("why", [core.Failed("GitHub answered GET /actions/workflows/jp.yml/runs with HTTP 502"),
                                 core.Failed("the run list of jp.yml gives no count (page 1)")])
def test_with_the_receipt_on_main_a_failed_run_list_is_still_a_green_skip(capsys, why):
    """Review, round 6: listing first (B1) must not turn a done night red. A
    failed listing matters only if the receipt is missing."""
    gh = FakeGitHub(runs_fail=why)
    rc, out = _go(EVENING, gh, _receipt("2026-12-06") + "\n", capsys)
    assert rc == 0 and "OUTCOME=skipped-receipt" in out and ("dispatch",) not in gh.calls


def test_without_the_receipt_a_failed_run_list_is_red_and_says_why(capsys):
    gh = FakeGitHub(runs_fail=core.Failed("GitHub answered GET /actions/workflows/jp.yml/runs with HTTP 502"))
    rc, out = _go(EVENING, gh, "", capsys)
    assert rc == 1 and "OUTCOME=failed: GitHub answered GET /actions/workflows/jp.yml/runs with HTTP 502" in out
    assert ("dispatch",) not in gh.calls


def test_the_run_list_leaves_time_for_the_receipt(capsys):
    """The listing is told to keep FETCH_RESERVE seconds; on the real client,
    with no more than that left, it makes no call and the receipt is still
    read in the time kept."""
    gh = FakeGitHub()
    _go(EVENING, gh, _receipt("2026-12-06") + "\n", capsys)
    assert gh.kept == core.FETCH_RESERVE
    clock = Clock()
    deadline = core.Deadline(_clock=clock)
    clock.t += core.DEADLINE - core.RESERVE - core.FETCH_RESERVE         # exactly the kept time is left
    _open, seen = _opener(Resp(200, _counted(1, 1)))
    with pytest.raises(core.Failed, match="ran out before GET"):
        k.GitHub("o/r", TOKEN, _open=_open, deadline=deadline).runs(keep=core.FETCH_RESERVE)
    assert seen == [] and deadline.left() == core.FETCH_RESERVE
    assert core.FETCH_RESERVE >= 30 + 5                            # one whole fetch try fits in it


@pytest.mark.parametrize("second", [_page(5, start=100), json.dumps({"workflow_runs": [], "total_count": None}).encode(),
                                    json.dumps({"workflow_runs": [{"id": 1}], "total_count": 101.0}).encode()])
def test_every_page_needs_its_count_not_only_the_first(second):
    """Fable, round 6: the count is required on EVERY page."""
    _open, seen = _opener(Resp(200, _counted(100, 105)), Resp(200, second))
    with pytest.raises(core.Failed, match="page 2|not a whole number"):
        k.GitHub("o/r", TOKEN, _open=_open).runs()
    assert len(seen) == 2


# --- round 11: a start is never redirected --------------------------------------------

class FakeHTTPS(urllib.request.BaseHandler):
    """Stands in for the network under a REAL opener built with the kicker's
    redirect handler: the dispatch POST is answered with a redirect back to
    GitHub's API; every other request gets a 200 with a body of its own."""
    handler_order = 100                      # before urllib's own HTTPS handler

    def __init__(self, code: int):
        self.code, self.seen = code, []

    def https_open(self, req):
        import email
        import io
        import urllib.response
        self.seen.append((req.get_method(), req.full_url))
        if req.get_method() == "POST" or req.full_url.endswith("/actions/runs/7/attempts/1"):
            hdrs = email.message_from_string("Location: https://api.github.com/repos/o/r/actions/runs/8/attempts/1\n")
            resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, req.full_url, self.code)
            resp.msg = "Redirect"
            return resp
        hdrs = email.message_from_string("Content-Type: application/json\n")
        body = b'{"run_attempt": 1, "run_started_at": "2026-12-04T16:01:15Z", "workflow_run_id": 99}'
        resp = urllib.response.addinfourl(io.BytesIO(body), hdrs, req.full_url, 200)
        resp.msg = "OK"
        return resp


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirected_start_is_a_failure_after_exactly_one_request(code, capsys):
    """The fresh reader, round 11: urllib re-sends a 301/302/303 POST as a GET,
    and that GET's 200 would print OUTCOME=dispatched although nothing started.
    Every redirect of the POST is refused: one request, and the run is red."""
    net = FakeHTTPS(code)
    opener = urllib.request.build_opener(core._OnlyGitHubAPI, net)
    gh = k.GitHub("o/r", TOKEN, _open=opener.open)
    with pytest.raises(core.Failed):
        gh.dispatch()
    assert net.seen == [("POST", "https://api.github.com/repos/o/r/actions/workflows/jp.yml/dispatches")]

    class Real(FakeGitHub):
        def dispatch(self, **kw):
            self.calls.append(("dispatch",))
            return gh.dispatch(**kw)
    net.seen.clear()
    rc, out = _go(EVENING, Real([]), "", capsys)
    assert rc == 1 and "OUTCOME=failed" in out and "dispatched" not in out
    assert [m for m, _ in net.seen] == ["POST"]


@pytest.mark.parametrize("code", [301, 302, 307])
def test_a_read_redirected_within_github_s_api_is_still_followed(code):
    net = FakeHTTPS(code)
    opener = urllib.request.build_opener(core._OnlyGitHubAPI, net)
    at = k.GitHub("o/r", TOKEN, _open=opener.open).started_at("7", 1)
    assert at == _utc("2026-12-04T16:01:15")
    assert [u.split("/runs/", 1)[1] for _, u in net.seen] == ["7/attempts/1", "8/attempts/1"]


# --- the shared core (ERCOT kicker design, agreed with Codex 2026-12-07) -------

def test_jp_s_window_and_day_are_unchanged_on_every_minute_of_a_year():
    """The core judges JP on Tokyo's wall clock, [00:00, 09:50); D-44 judged it
    in UTC, [15:00, 00:50). Tokyo keeps no summer time, so the two must agree
    on every minute, and the day must stay Tokyo's tomorrow."""
    from zoneinfo import ZoneInfo
    tokyo = ZoneInfo("Asia/Tokyo")
    t = _utc("2026-01-01T00:00:00")
    end = _utc("2027-01-01T00:00:00")
    while t < end:
        minutes = t.hour * 60 + t.minute
        assert k.in_window(t) is (minutes >= 15 * 60 or minutes < 50), t
        assert k.next_tokyo_day(t) == t.astimezone(tokyo).date() + timedelta(days=1), t
        t += timedelta(minutes=1)


def test_a_dispatched_line_names_when_the_accepted_request_was_sent(capsys):
    """So a writer run whose id GitHub did not give can be tied to the request
    (within two minutes after it), or given no credit."""
    gh = FakeGitHub([], dispatch_id=None)
    rc, out = _go("2026-12-04T23:59:30", gh, "", capsys)
    assert rc == 0
    assert ("OUTCOME=dispatched (run started 2026-12-04T23:59:30Z): no receipt for JP day 2026-12-06 "
            "on main and no jp.yml run going, so GitHub accepted the start of jp.yml on main "
            "(run id unknown; POST sent 2026-12-04T23:59:30Z)") in out


def test_the_422_fallback_s_line_names_the_fallback_s_send_time(capsys):
    times = iter([_utc("2026-12-04T16:01:20"), _utc("2026-12-04T16:01:21")])     # first POST, fallback
    _open, seen = _opener(urllib.error.HTTPError("u", 422, "Unprocessable", {}, None), Resp(204))
    gh = k.GitHub("o/r", TOKEN, _open=_open)
    got = gh.dispatch(clock=lambda: next(times))
    assert got.fallback and got.sent == _utc("2026-12-04T16:01:21") and got.run_id is None
    assert [json.loads(r.data) for r in seen] == [{"ref": "main", "return_run_details": True}, {"ref": "main"}]


def _live(times):
    """A clock read once for the runs' ages and once per guard."""
    it = iter(times)
    last = []
    def clock():
        try:
            last.append(next(it))
        except StopIteration:
            pass
        return last[-1]
    return clock


def test_the_live_clock_lets_a_start_cross_utc_midnight_on_the_same_tokyo_day(capsys):
    """Started 23:59:30 UTC (08:59:30 JST), asking after 00:00 UTC (09:00 JST):
    the same Tokyo basis day, before 09:50 JST, so the start is asked for."""
    gh = FakeGitHub([])
    clock = _live([_utc("2026-12-05T00:00:10")] * 4)
    rc = k.main([], at=_utc("2026-12-04T23:59:30"), gh=gh, receipts=lambda: "", clock=clock)
    out = capsys.readouterr().out
    assert rc == 0 and "OUTCOME=dispatched" in out and gh.calls == [("runs",), ("dispatch",)]


@pytest.mark.parametrize("now", ["2026-12-05T00:50:00", "2026-12-05T00:55:00", "2026-12-05T15:30:00"])
def test_the_live_clock_stops_a_start_past_00_50_utc(capsys, now):
    """Started inside the window, asking at or after 00:50 UTC (or on another
    Tokyo day): no request, and red with the reason."""
    _open, seen = _opener(Resp(204))
    gh = k.GitHub("o/r", TOKEN, _open=_open)

    class Real(FakeGitHub):
        def dispatch(self, **kw):
            self.calls.append(("dispatch",))
            return gh.dispatch(**kw)
    rc = k.main([], at=_utc("2026-12-05T00:49:00"), gh=Real([]), receipts=lambda: "",
                clock=lambda: _utc(now))
    out = capsys.readouterr().out
    assert rc == 1 and seen == [] and "OUTCOME=failed: aged out at " in out
    assert "no start was asked for" in out and out.count("OUTCOME=") == 1


def test_a_422_fallback_that_would_reach_00_50_utc_asks_nothing_more(capsys):
    """The guard runs before the fallback too: the first request goes at
    00:49:59 and is refused (422); the fallback would go at exactly 00:50:00.
    One request, and red with the reason."""
    _open, seen = _opener(urllib.error.HTTPError("u", 422, "Unprocessable", {}, None), Resp(204))
    gh = k.GitHub("o/r", TOKEN, _open=_open)

    class Real(FakeGitHub):
        def dispatch(self, **kw):
            self.calls.append(("dispatch",))
            return gh.dispatch(**kw)
    # the clock is read ONCE per request: the first POST, then the fallback
    clock = _live([_utc("2026-12-05T00:49:59"), _utc("2026-12-05T00:50:00")])
    rc = k.main([], at=_utc("2026-12-05T00:49:00"), gh=Real([]), receipts=lambda: "", clock=clock)
    out = capsys.readouterr().out
    assert rc == 1 and len(seen) == 1 and "OUTCOME=failed: aged out at 2026-12-05 09:50:00 JP local time" in out


def test_the_receipt_fetch_keeps_a_full_clone_full(tmp_path, monkeypatch):
    """No --depth (incident 2026-12-05: a depth fetch in a person's clone made
    every worktree sharing it shallow). From a FULL clone the fetch still
    reads main now, and the clone stays full."""
    origin, runner = _shallow_runner(tmp_path)
    full = tmp_path / "full"
    _git(tmp_path, "clone", "-q", f"file://{origin}", str(full))
    _git(full, "reset", "-q", "--hard", "HEAD~1")          # behind main, as a checkout can be
    monkeypatch.chdir(full)
    assert k.has_primary(k.fetch_receipts(), date(2026, 12, 6))
    assert _git(full, "rev-parse", "--is-shallow-repository") == "false"


def test_the_receipt_fetch_works_from_an_actions_style_shallow_checkout(tmp_path, monkeypatch):
    origin, runner = _shallow_runner(tmp_path)
    assert _git(runner, "rev-parse", "--is-shallow-repository") == "true"
    monkeypatch.chdir(runner)
    assert k.has_primary(k.fetch_receipts(), date(2026, 12, 6))


def test_the_core_never_asks_git_for_a_depth():
    src = (ROOT / "scripts" / "kicker.py").read_text()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert '"--depth' not in code and "--depth=" not in code.replace("a --depth", "")


# --- review round 1 (Codex MEDIUM 2): one clock reading per request ---

class _Counting:
    """A clock that steps through `times`, counting its reads."""
    def __init__(self, *times):
        self.times, self.reads = [_utc(t) for t in times], 0
    def __call__(self):
        t = self.times[min(self.reads, len(self.times) - 1)]
        self.reads += 1
        return t


def test_the_guard_and_the_send_time_are_one_reading_for_the_first_post():
    """The clock crosses 00:50 UTC between two reads. The request is judged and
    logged on the SAME reading (00:49:59), so it may go, and the line can never
    show a send time outside the window it was allowed in."""
    clock = _Counting("2026-12-05T00:49:59", "2026-12-05T00:50:00")
    _open, seen = _opener(Resp(204))
    started = _utc("2026-12-05T00:49:00")
    judged = []
    def guard(now):
        judged.append(now)
        if not core.still_open(core.MARKETS["jp"], started, now):
            raise core.Failed("aged out")
    got = k.GitHub("o/r", TOKEN, _open=_open).dispatch(guard=guard, clock=clock)
    assert clock.reads == 1 and judged == [got.sent] == [_utc("2026-12-05T00:49:59")] and len(seen) == 1


def test_the_guard_and_the_send_time_are_one_reading_for_the_fallback():
    """First request at 00:49:58, refused (422). The fallback reads once,
    00:49:59: judged and logged on it. A crossing to 00:50:00 on a later read
    is never used."""
    clock = _Counting("2026-12-05T00:49:58", "2026-12-05T00:49:59", "2026-12-05T00:50:00")
    _open, seen = _opener(urllib.error.HTTPError("u", 422, "Unprocessable", {}, None), Resp(204))
    started = _utc("2026-12-05T00:49:00")
    judged = []
    def guard(now):
        judged.append(now)
        if not core.still_open(core.MARKETS["jp"], started, now):
            raise core.Failed("aged out")
    got = k.GitHub("o/r", TOKEN, _open=_open).dispatch(guard=guard, clock=clock)
    assert clock.reads == 2 and got.fallback and got.sent == _utc("2026-12-05T00:49:59")
    assert judged == [_utc("2026-12-05T00:49:58"), _utc("2026-12-05T00:49:59")] and len(seen) == 2


def test_a_fallback_whose_one_reading_is_past_the_cutoff_asks_nothing():
    clock = _Counting("2026-12-05T00:49:59", "2026-12-05T00:50:00")
    _open, seen = _opener(urllib.error.HTTPError("u", 422, "Unprocessable", {}, None), Resp(204))
    started = _utc("2026-12-05T00:49:00")
    def guard(now):
        if not core.still_open(core.MARKETS["jp"], started, now):
            raise core.Failed("aged out")
    with pytest.raises(core.Failed, match="aged out"):
        k.GitHub("o/r", TOKEN, _open=_open).dispatch(guard=guard, clock=clock)
    assert clock.reads == 2 and len(seen) == 1
