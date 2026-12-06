"""The token-route freshness check: a detector that must be able to fail.

It judges the newest delivery date in Data/esios_prices.json, as main has it
now, against the most recent Sunday whose 13:00 on Madrid's clock has passed.
These tests pin the rule at its edge (12:59 and 13:00 on a Sunday, in winter
and summer and on both clock-change Sundays), a Sunday with no weekly push
(the daily schedule's case), the strict reading of dates (anything unreadable
is exit 2, never a pass), the fetch of main, and the workflow."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import conftest
from conftest import private_file

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "check_token_route_freshness", ROOT / "scripts" / "check_token_route_freshness.py")
trf = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(trf)

MADRID = ZoneInfo("Europe/Madrid")
UTC = timezone.utc


def _m(s: str) -> datetime:
    """A Madrid wall-clock time, as a UTC instant."""
    return datetime.fromisoformat(s).replace(tzinfo=MADRID).astimezone(UTC)


def _file(*days: str, n: int = 24) -> bytes:
    """A file in the dataset's shape: dd/mm/yyyy dates, dense lists of prices
    (made-up values)."""
    return json.dumps([{"date": d, "prices": [1.0] * n} for d in days]).encode()


def _dmy(d: date) -> str:
    return d.strftime("%d/%m/%Y")


# --- the rule's edge: Sunday 13:00 Madrid ---

@pytest.mark.parametrize("sunday", [
    "2026-11-29",      # winter (CET, UTC+1)
    "2027-07-04",      # summer (CEST, UTC+2)
    "2027-03-28",      # the spring clock change: 02:00 -> 03:00 that morning
    "2026-10-25",      # the autumn clock change: 03:00 -> 02:00 that morning
])
def test_the_expected_sunday_turns_over_at_13_00_madrid(sunday):
    day = date.fromisoformat(sunday)
    assert day.weekday() == 6
    before = _m(f"{sunday}T12:59:59")
    at = _m(f"{sunday}T13:00:00")
    assert trf.expected_sunday(before) == day - timedelta(days=7)
    assert trf.expected_sunday(at) == day
    # the file with only last week's Sunday: fresh at 12:59, stale at 13:00
    last_week = _file(_dmy(day - timedelta(days=7)))
    assert trf.judge(trf.latest_day(last_week, before), before)[0] == 0
    code, line = trf.judge(trf.latest_day(last_week, at), at)
    assert code == 1
    assert line == (f"token-route data on main is stale; latest {(day - timedelta(days=7)).isoformat()}; "
                    f"expected Sunday {sunday}")
    # with that Sunday in the file: fresh at 13:00
    assert trf.judge(trf.latest_day(_file(_dmy(day)), at), at)[0] == 0


def test_13_00_madrid_is_a_different_utc_hour_in_winter_and_summer():
    """The cutoff is on Madrid's clock, never a fixed UTC hour: 12:00 UTC in
    winter, 11:00 UTC in summer."""
    assert trf.expected_sunday(datetime(2026, 11, 29, 11, 59, tzinfo=UTC)) == date(2026, 11, 22)
    assert trf.expected_sunday(datetime(2026, 11, 29, 12, 0, tzinfo=UTC)) == date(2026, 11, 29)
    assert trf.expected_sunday(datetime(2027, 7, 4, 10, 59, tzinfo=UTC)) == date(2027, 6, 27)
    assert trf.expected_sunday(datetime(2027, 7, 4, 11, 0, tzinfo=UTC)) == date(2027, 7, 4)


@pytest.mark.parametrize("now, want", [
    ("2026-11-30T00:30:00", "2026-11-29"),     # Monday just after midnight Madrid
    ("2026-12-05T23:59:00", "2026-11-29"),     # Saturday night
    ("2026-12-06T00:00:00", "2026-11-29"),     # Sunday morning, before the cutoff
])
def test_every_other_hour_of_the_week_expects_the_last_sunday(now, want):
    assert trf.expected_sunday(_m(now)) == date.fromisoformat(want)


def test_midnight_madrid_on_a_sunday_is_still_saturday_in_utc():
    """Sunday 00:30 Madrid is Saturday 23:30 UTC: the Sunday is Madrid's."""
    now = datetime(2026, 12, 5, 23, 30, tzinfo=UTC)
    assert now.astimezone(MADRID).date() == date(2026, 12, 6)
    assert trf.expected_sunday(now) == date(2026, 11, 29)


def test_a_sunday_with_no_weekly_push_is_stale_on_the_daily_run_and_after():
    """No weekly commit on 2026-12-06: no push runs the check, so the daily
    12:23 UTC schedule (13:23 Madrid in winter) is the one that sees it, and
    every run after it until a refresh lands stays red."""
    file = _file("27/11/2026", "28/11/2026", "29/11/2026")
    for now in (datetime(2026, 12, 6, 12, 23, tzinfo=UTC), datetime(2026, 12, 7, 12, 23, tzinfo=UTC),
                datetime(2026, 12, 12, 12, 23, tzinfo=UTC)):
        code, line = trf.judge(trf.latest_day(file, now), now)
        assert code == 1, now
        assert line.endswith("latest 2026-11-29; expected Sunday 2026-12-06")
    # and the Saturday before, the same file is fresh
    sat = datetime(2026, 12, 5, 12, 23, tzinfo=UTC)
    assert trf.judge(trf.latest_day(file, sat), sat)[0] == 0


def test_the_real_file_shape_is_read_dense_lists_of_23_24_and_25():
    """The clock-change days are stored as dense lists of 23 and 25 prices:
    the dates are parsed, never counted from positions."""
    raw = json.dumps([{"date": "25/10/2026", "prices": [1.0] * 25},
                      {"date": "28/03/2027", "prices": [1.0] * 23},
                      {"date": "29/03/2027", "prices": [1.0] * 24}]).encode()
    now = _m("2027-03-29T09:00:00")
    assert trf.latest_day(raw, now) == date(2027, 3, 29)


def test_the_newest_date_is_the_maximum_not_the_last_entry():
    raw = _file("29/11/2026", "01/01/2015", "15/06/2020")
    assert trf.latest_day(raw, _m("2026-12-01T10:00:00")) == date(2026, 11, 29)


# --- strict reading: anything else is exit 2 ---

@pytest.mark.parametrize("bad", [
    "2026-11-29", "29/11/26", "9/11/2026", "29/1/2026", "29-11-2026", " 29/11/2026",
    "29/11/2026 ", "29/11/2026\n", "31/11/2026", "29/13/2026", "00/11/2026", "29/11/２０２６",
    29112026, None, ["29/11/2026"],
])
def test_a_date_that_is_not_strictly_dd_mm_yyyy_cannot_be_judged(bad):
    raw = json.dumps([{"date": "28/11/2026", "prices": []}, {"date": bad, "prices": []}]).encode()
    with pytest.raises(trf.CannotJudge):
        trf.latest_day(raw, _m("2026-12-01T10:00:00"))


@pytest.mark.parametrize("raw", [
    b"", b"not json", b"\xff\xfe", b"{}", b"[]", b'{"date": "29/11/2026"}', b"[1]",
    b'[{"prices": []}]', b'["29/11/2026"]',
])
def test_a_file_that_is_not_a_list_of_dated_days_cannot_be_judged(raw):
    with pytest.raises(trf.CannotJudge):
        trf.latest_day(raw, _m("2026-12-01T10:00:00"))


def test_a_date_after_tomorrow_cannot_be_judged_it_would_hide_a_stale_file():
    now = _m("2026-12-01T10:00:00")
    assert trf.latest_day(_file("29/11/2026", "02/12/2026"), now) == date(2026, 12, 2)   # tomorrow
    with pytest.raises(trf.CannotJudge, match="after tomorrow"):
        trf.latest_day(_file("29/11/2026", "03/12/2026"), now)
    with pytest.raises(trf.CannotJudge, match="after tomorrow"):
        trf.latest_day(_file("29/11/2026", "01/01/2099"), now)


def test_tomorrow_is_madrid_s_tomorrow_not_utc_s():
    """00:30 Madrid on 12-02 is 23:30 UTC on 12-01: tomorrow is 12-03."""
    now = _m("2026-12-02T00:30:00")
    assert now.date() == date(2026, 12, 1)
    assert trf.latest_day(_file("29/11/2026", "03/12/2026"), now) == date(2026, 12, 3)


def test_now_must_be_aware():
    with pytest.raises(ValueError):
        trf.expected_sunday(datetime(2026, 12, 1, 10, 0))


def test_a_missing_zone_database_cannot_be_judged(monkeypatch):
    import zoneinfo

    def broken(_key):
        raise zoneinfo.ZoneInfoNotFoundError("no tzdata")
    monkeypatch.setattr(zoneinfo, "ZoneInfo", broken)
    with pytest.raises(trf.CannotJudge, match="Europe/Madrid zone cannot be read"):
        trf.expected_sunday(datetime(2026, 12, 1, 10, 0, tzinfo=UTC))


# --- main: exit codes and the lines it prints ---

def _reader(raw: bytes, sha: str = "a" * 40):
    return lambda: (sha, raw)


def test_main_fresh_is_0(capsys):
    now = _m("2026-12-01T10:00:00")
    assert trf.main([], clock=lambda: now, read=_reader(_file("29/11/2026"))) == 0
    assert capsys.readouterr().out == (
        "token-route-freshness: FRESH: latest 2026-11-29; expected Sunday 2026-11-29 or later\n")


def test_main_stale_is_1_with_the_agreed_message(capsys):
    now = _m("2026-12-06T13:00:00")
    assert trf.main([], clock=lambda: now, read=_reader(_file("29/11/2026"))) == 1
    assert capsys.readouterr().out == (
        "token-route-freshness: token-route data on main is stale; latest 2026-11-29; "
        "expected Sunday 2026-12-06\n")


def test_main_cannot_judge_is_2(capsys):
    now = _m("2026-12-01T10:00:00")
    assert trf.main([], clock=lambda: now, read=_reader(b"[]")) == 2
    assert capsys.readouterr().out.startswith("token-route-freshness: CANNOT JUDGE: ")


def test_main_anything_unforeseen_is_2_never_a_pass_or_a_stale(capsys):
    def boom():
        raise RuntimeError("unexpected")
    assert trf.main([], clock=lambda: _m("2026-12-01T10:00:00"), read=boom) == 2
    assert capsys.readouterr().out == "token-route-freshness: CANNOT JUDGE: RuntimeError\n"


def test_main_takes_no_arguments(capsys):
    assert trf.main(["--drill"], read=_reader(_file("29/11/2026"))) == 2
    assert "no arguments" in capsys.readouterr().out


def test_main_reads_the_clock_when_none_is_given(capsys):
    today = datetime.now(UTC).astimezone(MADRID).date()
    assert trf.main([], read=_reader(_file(_dmy(today)))) == 0
    assert trf.main([], read=_reader(_file("01/01/2015"))) == 1


# --- reading main as it is now ---

def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(("git", *args), cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _repos(tmp_path: Path, raw: bytes | None) -> tuple[Path, Path, str]:
    """An origin with main holding `raw` at Data/esios_prices.json (absent if
    None), a clone made BEFORE a newer commit on origin, and that newer sha."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@example.test")
    _git(origin, "config", "user.name", "t")
    (origin / "README").write_text("x\n")
    _git(origin, "add", "README")
    _git(origin, "commit", "-qm", "seed")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", f"file://{origin}", str(clone))
    if raw is not None:
        (origin / "Data").mkdir()
        (origin / "Data" / "esios_prices.json").write_bytes(raw)
        _git(origin, "add", "Data")
    _git(origin, "commit", "-q", "--allow-empty", "-m", "weekly")
    return origin, clone, _git(origin, "rev-parse", "HEAD")


def test_read_main_reads_main_as_it_is_now_not_the_checkout(tmp_path, capsys):
    """The clone was made before the newer commit: the check reads the newer
    one, and logs the commit it judged."""
    raw = _file("29/11/2026")
    _origin, clone, sha = _repos(tmp_path, raw)
    assert not (clone / "Data").exists()
    got_sha, got = trf.read_main(cwd=str(clone))
    assert (got_sha, got) == (sha, raw)
    assert capsys.readouterr().out == f"token-route-freshness: main at {sha}\n"
    # and a full clone stays full: the fetch never makes it shallow
    assert _git(clone, "rev-parse", "--is-shallow-repository") == "false"


def test_a_main_without_the_file_cannot_be_judged(tmp_path):
    _origin, clone, sha = _repos(tmp_path, None)
    with pytest.raises(trf.CannotJudge, match=f"cannot be read from main at {sha}"):
        trf.read_main(cwd=str(clone))


def test_a_fetch_that_keeps_failing_is_tried_three_times_then_cannot_judge(tmp_path, capsys):
    _origin, clone, _sha = _repos(tmp_path, _file("29/11/2026"))
    _git(clone, "remote", "set-url", "origin", f"file://{tmp_path / 'gone'}")
    slept = []
    with pytest.raises(trf.CannotJudge, match="main could not be fetched"):
        trf.read_main(cwd=str(clone), _sleep=slept.append)
    assert slept == [trf.FETCH_WAIT] * (trf.FETCH_TRIES - 1)
    assert capsys.readouterr().out.count("fetch of main failed") == trf.FETCH_TRIES


def test_a_fetch_that_fails_once_then_works_is_judged(tmp_path, monkeypatch):
    raw = _file("29/11/2026")
    _origin, clone, sha = _repos(tmp_path, raw)
    real = trf._git
    calls = []

    def flaky(*args, cwd=None, timeout=None):
        calls.append(args[0])
        if args[0] == "fetch" and calls.count("fetch") == 1:
            raise trf.CannotJudge("git fetch timed out after 30 s")
        return real(*args, cwd=cwd, timeout=timeout)
    monkeypatch.setattr(trf, "_git", flaky)
    assert trf.read_main(cwd=str(clone), _sleep=lambda _s: None) == (sha, raw)
    assert calls.count("fetch") == 2


def test_an_unreadable_fetched_commit_cannot_be_judged(monkeypatch):
    def fake(*args, cwd=None, timeout=None):
        return b"" if args[0] == "fetch" else b"not-a-sha\n"
    monkeypatch.setattr(trf, "_git", fake)
    with pytest.raises(trf.CannotJudge, match="fetched commit cannot be read"):
        trf.read_main()


def test_the_clock_is_read_after_main_so_a_fetch_across_13_00_is_judged_at_its_end(capsys):
    """Review, round 1: a push run that starts at 12:59:59 Madrid on a Sunday
    and finishes reading main after 13:00 judges the snapshot against that
    Sunday, not the one before."""
    t = {"now": _m("2026-12-06T12:59:59")}

    def slow_read():
        t["now"] = _m("2026-12-06T13:00:01")      # the fetch took two seconds
        return "a" * 40, _file("29/11/2026")
    assert trf.main([], clock=lambda: t["now"], read=slow_read) == 1
    assert capsys.readouterr().out.endswith("expected Sunday 2026-12-06\n")


def test_main_with_no_injected_clock_reads_utc_now():
    assert trf._utc_now().tzinfo is timezone.utc


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_the_deadline_bounds_each_git_command_and_refuses_one_with_too_little_time():
    c = _Clock()
    d = trf.Deadline(_clock=c)
    assert d.bound("x") == trf.GIT_TIMEOUT                       # 75 s left: 30 s at most
    c.t = trf.DEADLINE - 12
    assert d.bound("x") == 12                                    # never past the deadline
    c.t = trf.DEADLINE - trf.MIN_TRY + 0.01
    with pytest.raises(trf.CannotJudge, match="no time left to x"):
        d.bound("x")


def test_three_fetches_that_time_out_end_inside_the_deadline_never_past_it(monkeypatch, capsys):
    """Review, round 1: three 30 s timeouts and two 10 s waits were 110 of the
    step's 120 s. Each fetch's timeout is cut to what is left, a wait that
    leaves no room for another try is not taken, and the check prints CANNOT
    JUDGE inside its 75 s."""
    c = _Clock()
    timeouts = []

    def fetch_that_hangs(*args, cwd=None, timeout=None):
        timeouts.append(timeout)
        c.t += timeout                                           # it hangs until its timeout
        raise trf.CannotJudge(f"git {args[0]} timed out")
    monkeypatch.setattr(trf, "_git", fetch_that_hangs)

    def sleep(s):
        c.t += s
    deadline = trf.Deadline(_clock=c)
    assert trf.main([], read=lambda: trf.read_main(_sleep=sleep, deadline=deadline)) == 2
    assert timeouts == [30, 30]                  # 30 + 10 + 30 = 70; a 10 s wait would leave 0 s
    assert c.t <= trf.DEADLINE
    out = capsys.readouterr().out
    assert out.endswith(f"CANNOT JUDGE: main could not be fetched within the check's {trf.DEADLINE} s "
                        'deadline (no snapshot of main was identified, so this run has no "main at" line)\n')
    assert "main at " not in out.replace('"main at" line', "")


def test_a_deadline_used_up_before_the_first_fetch_is_exit_2(monkeypatch):
    c = _Clock()
    deadline = trf.Deadline(_clock=c)
    c.t = trf.DEADLINE
    monkeypatch.setattr(trf, "_git", lambda *a, **k: pytest.fail("no git command may start"))
    with pytest.raises(trf.CannotJudge, match="no time left to fetch main"):
        trf.read_main(deadline=deadline)


def test_a_deadline_used_up_after_the_fetch_is_exit_2_before_the_next_command(monkeypatch):
    c = _Clock()
    deadline = trf.Deadline(_clock=c)
    seen = []

    def git(*args, cwd=None, timeout=None):
        seen.append(args[0])
        c.t = trf.DEADLINE - 1
        return b""
    monkeypatch.setattr(trf, "_git", git)
    with pytest.raises(trf.CannotJudge, match="no time left to read the fetched commit"):
        trf.read_main(deadline=deadline)
    assert seen == ["fetch"]


def test_the_read_of_the_file_is_bounded_by_what_is_left_too(monkeypatch):
    """The fresh reader's surviving mutant (round 2): `git show` with a flat
    30 s timeout passed. Its timeout is what is left of the deadline."""
    c = _Clock()
    deadline = trf.Deadline(_clock=c)
    seen = {}

    def git(*args, cwd=None, timeout=None):
        seen[args[0]] = timeout
        if args[0] == "rev-parse":
            c.t = trf.DEADLINE - 12
            return ("a" * 40 + "\n").encode()
        return b"[]"
    monkeypatch.setattr(trf, "_git", git)
    assert trf.read_main(deadline=deadline) == ("a" * 40, b"[]")
    assert seen == {"fetch": trf.GIT_TIMEOUT, "rev-parse": trf.GIT_TIMEOUT, "show": 12}


def test_a_failure_after_main_was_identified_names_its_commit_not_a_missing_line(monkeypatch, capsys):
    def git(*args, cwd=None, timeout=None):
        if args[0] == "show":
            raise trf.CannotJudge("git show failed (exit 128)")
        return ("b" * 40 + "\n").encode() if args[0] == "rev-parse" else b""
    monkeypatch.setattr(trf, "_git", git)
    with pytest.raises(trf.CannotJudge) as got:
        trf.read_main()
    assert str(got.value) == f"{trf.PATH} cannot be read from main at {'b' * 40}"
    assert capsys.readouterr().out == f"token-route-freshness: main at {'b' * 40}\n"


def test_a_git_command_past_its_timeout_is_cannot_judge(monkeypatch):
    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
    monkeypatch.setattr(trf.subprocess, "run", hang)
    with pytest.raises(trf.CannotJudge, match="git show timed out after 7 s"):
        trf._git("show", "x", timeout=7)


def test_the_deadline_leaves_room_in_the_step_for_uv_to_start():
    """The step's bound is 2 minutes; the check's git work ends within
    DEADLINE seconds of its start, leaving at least 45 s for uv to start
    Python and for the result line."""
    _job, steps = conftest.job_bounds(_workflow(), "freshness")
    step = conftest.plain_int(steps[-1][1]) * 60
    assert trf.DEADLINE + 45 <= step, (trf.DEADLINE, step)
    assert trf.MIN_TRY > 0 and trf.GIT_TIMEOUT < trf.DEADLINE


def test_main_is_read_even_when_the_checkout_is_detached_and_another_branch_sorts_first(tmp_path, capsys):
    """Review, round 1 (the fresh reader's mutant `git fetch --no-tags origin`,
    without `main`): on a runner the checkout's HEAD is detached, and FETCH_HEAD's
    first line could then be another branch. Only main is fetched, so main's
    commit and bytes are read."""
    raw = _file("29/11/2026")
    origin, clone, sha = _repos(tmp_path, raw)
    _git(origin, "checkout", "-q", "-b", "aaa-first")
    (origin / "Data").mkdir(exist_ok=True)
    (origin / "Data" / "esios_prices.json").write_bytes(_file("01/01/2015"))
    _git(origin, "add", "Data")
    _git(origin, "commit", "-qm", "another branch")
    _git(origin, "checkout", "-q", "main")
    _git(clone, "checkout", "-q", "--detach")
    assert trf.read_main(cwd=str(clone)) == (sha, raw)


def test_the_script_end_to_end_in_a_clone(tmp_path):
    """Run as the workflow runs it, from a clone: exit 0 on a fresh main."""
    today = datetime.now(UTC).astimezone(MADRID).date()
    _origin, clone, sha = _repos(tmp_path, _file(_dmy(today)))
    done = subprocess.run([sys.executable, "-I", "-S", str(ROOT / "scripts" / "check_token_route_freshness.py")],
                          cwd=clone, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.splitlines()[0] == f"token-route-freshness: main at {sha}"
    assert done.stdout.splitlines()[1].startswith("token-route-freshness: FRESH: ")


# --- the workflow ---

WF = ".github/workflows/token-route-freshness.yml"


def _workflow() -> str:
    return private_file(WF).read_text()


def test_the_workflow_is_read_only_and_runs_the_check_as_tested():
    text = _workflow()
    wf = conftest.load_workflow(text)
    assert wf["name"] == "token-route-freshness"
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"] == {"group": "token-route-freshness", "cancel-in-progress": "false"}
    on = wf["on"]
    assert set(on) == {"push", "schedule", "workflow_dispatch"}
    assert on["workflow_dispatch"] in (None, ""), "a fresh check by hand takes no inputs"
    assert on["push"] == {"branches": ["main"], "paths": ["Data/**"]}
    assert on["schedule"] == [{"cron": "23 12 * * *"}]
    steps = wf["jobs"]["freshness"]["steps"]
    assert steps[-1]["run"] == "uv run --no-project python -I -S scripts/check_token_route_freshness.py"
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    assert ": write" not in code and "secrets." not in code and "git push" not in code


def test_the_workflow_s_steps_are_bounded_1_1_2_inside_a_5_minute_job():
    job_raw, steps = conftest.job_bounds(_workflow(), "freshness")
    job = conftest.plain_int(job_raw)
    bounds = [conftest.plain_int(b) for _, b in steps]
    assert job == 5 and bounds == [1, 1, 2] and sum(bounds) < job, (job, steps)
    assert conftest.key_paths(conftest.load_workflow(_workflow()), "continue-on-error") == []


def test_the_daily_run_is_after_the_sunday_cutoff_all_year():
    """12:23 UTC must be after 13:00 Madrid on a Sunday in winter and in
    summer, so the daily run judges that day's Sunday."""
    h, m = 12, 23
    for sunday in ("2026-12-06", "2027-07-04", "2027-03-28", "2026-10-25"):
        run = datetime.fromisoformat(f"{sunday}T{h:02d}:{m:02d}:00").replace(tzinfo=UTC)
        assert trf.expected_sunday(run) == date.fromisoformat(sunday), sunday
    assert re.search(r'- cron: "23 12 \* \* \*"', _workflow())
