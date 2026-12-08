"""ERCOT's kicker (scripts/ercot_kicker.py on scripts/kicker.py, .github/workflows/ercot-kicker.yml).

Design agreed with Codex 2026-12-07 (five rounds). When a server push reaches main
inside ERCOT's window (00:00 to 09:30 on Chicago's wall clock), the kicker starts
ercot.yml if the next Chicago day's primary receipt is missing and no ercot.yml run
is going. The mechanism is JP's (tests/test_jp_kicker.py covers it in depth); these
tests pin what is ERCOT's own: the window on the Chicago clock across CST, CDT and
the change days, the day, the live clock at 09:30, the outcome lines, and the
workflow."""
from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import conftest
from conftest import private_file

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ercot_kicker as e  # noqa: E402
import kicker as core  # noqa: E402

CHICAGO = ZoneInfo("America/Chicago")


def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def _receipt(day: str, strategy: str = "battery-2h2h-persistence", version: str = "1") -> str:
    return json.dumps({"target": day, "strategy": strategy, "strategy_version": version})


class FakeGitHub:
    def __init__(self, runs=(), *, dispatch_id=777, runs_fail=None):
        self._runs, self.dispatch_id, self.runs_fail = list(runs), dispatch_id, runs_fail
        self.calls: list[tuple] = []

    def runs(self, keep=0):
        self.calls.append(("runs",))
        if self.runs_fail:
            raise self.runs_fail
        return self._runs

    def dispatch(self, *, guard=None, clock=None):
        self.calls.append(("dispatch",))
        now = clock()
        if guard is not None:
            guard(now)
        return core.Dispatched(self.dispatch_id, now)


def _go(at: str, gh, receipts: str = "", capsys=None, now: str | None = None):
    rc = e.main([], at=_utc(at), gh=gh, receipts=lambda: receipts, clock=lambda: _utc(now or at))
    out = capsys.readouterr().out
    assert out.count("ercot-kicker: OUTCOME=") == 1, out
    return rc, out


# --- the window and the day, on Chicago's wall clock ---------------------------

@pytest.mark.parametrize("now, inside", [
    ("2026-12-07T05:59:59", False),      # 23:59:59 CST on 12-06
    ("2026-12-07T06:00:00", True),       # 00:00 CST: the window opens
    ("2026-12-07T10:00:59", True),       # the server's 11:00 Madrid push, winter: 04:00 CST
    ("2026-12-07T11:30:30", True),       # its 12:30 Madrid push: 05:30 CST
    ("2026-12-07T15:29:59", True),
    ("2026-12-07T15:30:00", False),      # 09:30 CST: the last start, exclusive
    ("2026-12-07T16:00:30", False),      # the 17:00 Madrid push: 10:00 CST, the close
    ("2026-07-07T05:00:00", True),       # 00:00 CDT
    ("2026-07-07T09:00:30", True),       # 11:00 Madrid in summer (CEST): 04:00 CDT
    ("2026-07-07T14:29:59", True),
    ("2026-07-07T14:30:00", False),      # 09:30 CDT
    ("2026-07-07T15:00:30", False),      # 17:00 Madrid in summer: 10:00 CDT
    # the weeks when EU and US summer time differ: US on CDT, EU on CET
    ("2026-03-16T10:00:30", True),       # March: 11:00 CET = 05:00 CDT
    ("2026-03-16T11:30:30", True),       # 12:30 CET = 06:30 CDT
    ("2026-03-16T16:00:30", False),      # 17:00 CET = 11:00 CDT
    ("2026-10-26T10:00:30", True),       # late October: 11:00 CET = 05:00 CDT
    ("2026-10-26T16:00:30", False),
])
def test_the_window_is_00_00_to_09_30_on_chicago_s_clock(now, inside):
    assert e.in_window(_utc(now)) is inside


@pytest.mark.parametrize("now, inside", [
    ("2027-03-14T07:59:59", True),       # 01:59:59 CST on spring-forward Sunday
    ("2027-03-14T08:00:00", True),       # 03:00 CDT: 02:00 never happened
    ("2027-03-14T14:29:59", True),       # 09:29:59 CDT
    ("2027-03-14T14:30:00", False),      # 09:30 CDT
    ("2026-11-01T06:30:00", True),       # 01:30 CDT on fall-back Sunday
    ("2026-11-01T07:30:00", True),       # 01:30 CST, the same wall time again
    ("2026-11-01T15:29:59", True),       # 09:29:59 CST
    ("2026-11-01T15:30:00", False),
    ("2026-11-01T05:00:00", True),       # 00:00 CDT
    ("2026-11-01T04:59:59", False),      # 23:59:59 CDT on 10-31
])
def test_the_window_on_the_change_days(now, inside):
    assert e.in_window(_utc(now)) is inside


def test_the_window_matches_the_chicago_wall_clock_on_every_minute_of_a_year():
    t, end = _utc("2026-01-01T00:00:00"), _utc("2027-01-01T00:00:00")
    while t < end:
        local = t.astimezone(CHICAGO)
        assert e.in_window(t) is (local.hour * 60 + local.minute < 9 * 60 + 30), t
        t += timedelta(minutes=1)


def test_the_day_is_the_day_ercot_yml_s_dead_man_reader_computes():
    """ercot.yml's commit step: (datetime.now(America/Chicago) + 1 day).date()."""
    t, end = _utc("2026-01-01T00:00:00"), _utc("2027-01-03T00:00:00")
    while t < end:
        assert e.next_chicago_day(t) == (t.astimezone(CHICAGO) + timedelta(days=1)).date(), t
        t += timedelta(hours=1)


# --- the outcomes ------------------------------------------------------------

MORNING = "2026-12-07T10:00:59"        # 04:00:59 CST, the server's 11:00 Madrid push


def test_outside_the_window_it_does_nothing(capsys):
    gh = FakeGitHub()
    rc, out = _go("2026-12-07T16:00:30", gh, capsys=capsys)
    assert rc == 0 and gh.calls == []
    assert ("ercot-kicker: OUTCOME=outside-window (run started 2026-12-07T16:00:30Z; "
            "ERCOT's window is 00:00-09:30 Chicago time)") in out


def test_with_the_receipt_on_main_it_skips(capsys):
    gh = FakeGitHub()
    rc, out = _go(MORNING, gh, _receipt("2026-12-08") + "\n", capsys)
    assert rc == 0 and gh.calls == [("runs",)]
    assert "OUTCOME=skipped-receipt (run started 2026-12-07T10:00:59Z): the primary receipt for ERCOT day 2026-12-08 is on main" in out


def test_a_shadow_receipt_alone_is_not_the_receipt(capsys):
    gh = FakeGitHub([])
    rc, out = _go(MORNING, gh, _receipt("2026-12-08", strategy="battery-2h2h-climatology") + "\n", capsys)
    assert rc == 0 and "OUTCOME=dispatched" in out


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting", "pending", "requested", "something_new"])
def test_any_unfinished_ercot_run_blocks_the_start(capsys, status):
    """A drill, a key probe, an old rung or a run finishing its email: any
    status but completed blocks, on the safe side."""
    run = {"id": 5, "event": "schedule", "status": status, "run_started_at": "2026-12-07T09:58:00Z"}
    gh = FakeGitHub([run])
    rc, out = _go(MORNING, gh, "", capsys)
    assert rc == 0 and gh.calls == [("runs",)]
    assert f"OUTCOME=skipped-active (run started 2026-12-07T10:00:59Z): no receipt for ERCOT day 2026-12-08 yet, but a ercot.yml run has not finished (5 schedule {status} for 0 h 02 min)" in out


def test_with_no_receipt_and_no_run_going_it_starts_ercot_once(capsys):
    gh = FakeGitHub([{"id": 1, "status": "completed"}])
    rc, out = _go(MORNING, gh, _receipt("2026-12-07") + "\n", capsys)
    assert rc == 0 and gh.calls == [("runs",), ("dispatch",)]
    assert ("OUTCOME=dispatched (run started 2026-12-07T10:00:59Z): no receipt for ERCOT day 2026-12-08 on "
            "main and no ercot.yml run going, so GitHub accepted the start of ercot.yml on main "
            "(run 777; POST sent 2026-12-07T10:00:59Z)") in out


def test_a_failure_is_red_with_ercot_s_prefix(capsys):
    gh = FakeGitHub(runs_fail=core.Failed("the run list of ercot.yml could not be read (page 1)"))
    rc, out = _go(MORNING, gh, "", capsys)
    assert rc == 1 and "ercot-kicker: OUTCOME=failed: the run list of ercot.yml could not be read" in out


# --- the live clock: 09:30 on the attempt's Chicago day -------------------------

@pytest.mark.parametrize("now, asks", [
    ("2026-12-07T15:29:59", True),       # 09:29:59 CST
    ("2026-12-07T15:30:00", False),      # 09:30:00 CST: the last start, exclusive
    ("2026-12-08T06:10:00", False),      # 00:10 CST the next day: another basis day
])
def test_the_live_clock_stops_a_start_at_09_30_or_on_another_day(capsys, now, asks):
    gh = FakeGitHub([])
    rc, out = _go("2026-12-07T15:27:00", gh, "", capsys, now=now)
    if asks:
        assert rc == 0 and ("dispatch",) in gh.calls and "OUTCOME=dispatched" in out
    else:
        assert rc == 1 and "OUTCOME=failed: aged out at " in out and "ERCOT local time" in out


def test_the_live_clock_holds_across_cdt_and_cst_alike(capsys):
    gh = FakeGitHub([])
    rc, out = _go("2026-07-07T14:27:00", gh, "", capsys, now="2026-07-07T14:30:00")      # 09:30 CDT
    assert rc == 1 and "aged out at 2026-07-07 09:30:00 ERCOT local time" in out


def test_the_writer_and_receipts_are_ercot_s():
    m = core.MARKETS["ercot"]
    assert (e.WORKFLOW, e.RECEIPTS, m.zone.key) == ("ercot.yml", "Data/ercot/receipts.jsonl", "America/Chicago")
    assert core.GitHub("o/r", "t", workflow=m.workflow).workflow == "ercot.yml"


def test_main_asks_github_for_this_attempt_s_start_and_binds_ercot(monkeypatch, capsys):
    for name, value in (("GITHUB_TOKEN", "test-token"), ("GITHUB_REPOSITORY", "o/r"),
                        ("GITHUB_RUN_ID", "9"), ("GITHUB_RUN_ATTEMPT", "1")):
        monkeypatch.setenv(name, value)
    seen = []

    class Resp:
        status = 200
        def __init__(self, body): self._b = body
        def read(self): return self._b
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _open(req, timeout):
        seen.append(req.full_url)
        return Resp(json.dumps({"run_attempt": 1, "run_started_at": "2026-12-07T16:00:30Z"}).encode())
    monkeypatch.setattr(core, "_opener", type("O", (), {"open": staticmethod(_open)})())
    assert e.main([]) == 0
    assert seen == ["https://api.github.com/repos/o/r/actions/runs/9/attempts/1"]
    assert "ercot-kicker: OUTCOME=outside-window (run started 2026-12-07T16:00:30Z" in capsys.readouterr().out


# --- the workflow --------------------------------------------------------------

def _workflow() -> str:
    return private_file(".github/workflows/ercot-kicker.yml").read_text()


def _code(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def test_its_name_is_the_one_red_main_listens_for():
    assert re.search(r"^name: ercot-kicker$", _workflow(), re.M)


def test_the_kicker_rides_on_pushes_to_main_outside_jp_and_ercot():
    code = _code(_workflow())
    on = code.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    assert on == ("  push:\n    branches: [main]\n    paths:\n"
                  '      - "Data/**"\n      - "!Data/jp/**"\n      - "!Data/ercot/**"'), on


def test_the_kicker_may_start_workflows_and_read_and_nothing_else():
    code = _code(_workflow())
    assert re.search(r"^permissions:\n  actions: write\n  contents: read\n\n", code, re.M)
    assert code.count("permissions:") == 1
    assert "secrets." not in code and "environment:" not in code
    for word in ("git push", "git commit", "talea tick", "contents: write", "write-all"):
        assert word not in code, word


def test_every_step_is_bounded_inside_the_job_as_jp_s():
    job_raw, steps = conftest.job_bounds(_workflow(), "kick")
    job = conftest.plain_int(job_raw)
    bounds = [conftest.plain_int(b) for _, b in steps]
    assert job == 10 and bounds == [2, 3, 4] and sum(bounds) <= job - 1, (job, bounds)
    assert conftest.key_paths(conftest.load_workflow(_workflow()), "continue-on-error") == []


def test_the_kicker_has_its_own_group_never_ercot_tick():
    code = _code(_workflow())
    assert re.search(r"^    concurrency:\n      group: ercot-kicker\n      cancel-in-progress: false$", code, re.M)
    assert "ercot-tick" not in code


def test_the_kicker_runs_ercot_s_entry_point_with_its_token():
    code = _code(_workflow())
    assert re.search(r"^        env:\n          GITHUB_TOKEN: \$\{\{ github\.token \}\}\n"
                     r"        run: uv run --no-project python scripts/ercot_kicker\.py$", code, re.M), code


def test_the_two_kickers_differ_only_in_their_market():
    """One shape for both: what is not the market's own is identical."""
    jp = private_file(".github/workflows/jp-kicker.yml").read_text()
    def shape(text: str, words: tuple[str, ...]) -> str:
        code = _code(text).split("\njobs:\n", 1)[1]
        for w in words:
            code = code.replace(w, "MARKET")
        return code
    assert shape(jp, ("jp_kicker", "jp-kicker", "jp.yml", "JP")) == \
        shape(_workflow(), ("ercot_kicker", "ercot-kicker", "ercot.yml", "ERCOT"))


def test_the_entry_points_bind_the_core_whether_or_not_scripts_is_on_the_path(monkeypatch):
    """Loaded by path (as red-main loads them) with scripts/ off sys.path, each
    entry point puts its own folder there to find the shared core."""
    import importlib.util
    here = str(ROOT / "scripts")
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != here])
    for name in ("ercot_kicker", "jp_kicker"):
        spec = importlib.util.spec_from_file_location(f"{name}_by_path", ROOT / "scripts" / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert here in sys.path and mod.MARKET is core.MARKETS[name.split("_")[0]]
        monkeypatch.setattr(sys, "path", [p for p in sys.path if p != here])


@pytest.mark.parametrize("entry, at, word", [("ercot_kicker", "2026-12-07T16:00:30Z", "outside-window"),
                                              ("jp_kicker", "2026-12-07T10:00:30Z", "outside-window")])
def test_each_entry_point_s_kick_is_its_market_s(capsys, entry, at, word):
    mod = __import__(entry)
    assert mod.kick(FakeGitHub(), _utc(at[:-1])) == word
    assert f"{entry.split('_')[0]}-kicker: OUTCOME={word}" in capsys.readouterr().out


def test_the_core_reads_the_market_s_receipts_when_none_are_given(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(core, "fetch_receipts", lambda market, **kw: seen.append(market.key) or
                        _receipt("2026-12-08") + "\n")
    assert core.kick(core.MARKETS["ercot"], FakeGitHub(), _utc(MORNING)) == "skipped-receipt"
    assert seen == ["ercot"]


def test_in_window_ercot_s_entry_point_lists_and_starts_ercot_yml_through_the_real_client(monkeypatch, capsys):
    """Review round 1 (Codex LOW 4): through the real client and a fake
    transport, in ERCOT's window, the entry point reads THIS attempt, lists
    ercot.yml's runs and starts ercot.yml, never JP's writer."""
    for name, value in (("GITHUB_TOKEN", "test-token"), ("GITHUB_REPOSITORY", "o/r"),
                        ("GITHUB_RUN_ID", "9"), ("GITHUB_RUN_ATTEMPT", "1")):
        monkeypatch.setenv(name, value)
    seen = []

    class Resp:
        def __init__(self, status, body=b""): self.status, self._b = status, body
        def read(self): return self._b
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _open(req, timeout):
        seen.append((req.get_method(), req.full_url))
        if req.get_method() == "POST":
            return Resp(200, json.dumps({"workflow_run_id": 555}).encode())
        if req.full_url.endswith("/attempts/1"):
            return Resp(200, json.dumps({"run_attempt": 1, "run_started_at": MORNING + "Z"}).encode())
        return Resp(200, json.dumps({"total_count": 1, "workflow_runs": [{"id": 3, "status": "completed"}]}).encode())
    monkeypatch.setattr(core, "_opener", type("O", (), {"open": staticmethod(_open)})())
    rc = e.main([], receipts=lambda: _receipt("2026-12-07") + "\n", clock=lambda: _utc(MORNING))
    out = capsys.readouterr().out
    assert rc == 0 and "ercot-kicker: OUTCOME=dispatched" in out and "(run 555; POST sent 2026-12-07T10:00:59Z)" in out
    api = "https://api.github.com/repos/o/r/actions"
    assert seen == [("GET", f"{api}/runs/9/attempts/1"),
                    ("GET", f"{api}/workflows/ercot.yml/runs?per_page=100&page=1"),
                    ("POST", f"{api}/workflows/ercot.yml/dispatches")]
