"""Market CONFORMANCE contract — the integrity cure (adopted 2026-08-28).

The one harm that matters for this project is a market going live MISSING a guard:
IT/PT shipped 2026-08-28 without a deadline fixture test. This battery is
parametrized over the LIVE registry, so a newly-registered market that lacks any
guard FAILS CI rather than committing broken. Adding a market cannot half-onboard
it — every market here is checked for the same guards, automatically.

Scope: CORRECTNESS-of-config + the clock guard (static, hermetic). LIVENESS — did
every market that should commit actually commit? — is a RUNTIME concern (a silent
stop is invisible to a unit test); that is Pillar B, the staleness monitor, not
this file.
"""
from __future__ import annotations

from datetime import date, datetime

import pytest

# Bound here, at collection: a later `import conftest` can return another
# folder's conftest.py in the full suite (as tests/test_git_divergence.py notes).
from conftest import private_file

import talea.loop as loop
from talea import markets as reg
from talea.loop import tick

MARKETS = list(reg.MARKETS.values())
IDS = [m.slug for m in MARKETS]


def _flat_day(d: str, base: float = 60.0, cheap=(3, 4), dear=(20, 21)) -> dict[str, float]:
    prices = [base] * 24
    for h in cheap:
        prices[h] = base - 50
    for h in dear:
        prices[h] = base + 50
    return {f"{d}T{h:02d}": p for h, p in enumerate(prices)}


def test_exactly_one_primary():
    """The heartbeat and every 'the primary' consumer assume a unique primary."""
    assert sum(1 for m in MARKETS if m.primary) == 1


@pytest.mark.parametrize("m", MARKETS, ids=IDS)
def test_market_config_invariants(m):
    assert 0 <= m.deadline_hour <= 23, f"{m.slug} deadline_hour out of range"
    assert m.currency and m.currency.isupper() and len(m.currency) == 3, \
        f"{m.slug} currency not a 3-letter code"
    assert callable(m.fetch), f"{m.slug} has no fetch callable wired"
    # LICENSE: you may only PUBLICLY mirror data you are allowed to redistribute.
    # This is the guard against an IT/PT-style price-redistribution leak.
    if m.public:
        assert m.redistributable, \
            f"{m.slug} is public but not redistributable — license-leak risk"
        assert m.presentation.title and m.presentation.tz_label, \
            f"{m.slug} is public but its presentation is incomplete (title/tz_label)"
    # PATH ISOLATION: a non-primary market lives entirely under Data/<slug>/.
    if not m.primary:
        assert m.slug in str(m.receipts_path.parent), \
            f"{m.slug} receipts are not isolated under its own dir"
        assert m.slug in str(m.ledger_path.parent), \
            f"{m.slug} ledger is not isolated under its own dir"


@pytest.mark.parametrize("m", MARKETS, ids=IDS)
def test_clock_guard_fires_at_each_market_deadline(m, tmp_path):
    """Every registered market's clock guard must REFUSE a commit at/after its
    deadline in ITS OWN timezone, and ALLOW one before. Generalizes the IT/PT
    detector to the whole registry: PT's Europe/Lisbon runs an hour behind
    Rome/Madrid, so its 12:00-local deadline is a distinct wall-clock instant —
    and so is any future market's (GB 11:00 London, JEPX 10:00 JST, ...). A market
    whose deadline is mis-wired against its auction is the classic leak path; this
    makes it impossible to add one silently."""
    day = _flat_day("2026-08-01")
    common = dict(fetch=lambda a, b: day, today=date(2026, 8, 1), sleep=lambda _s: None)

    # AT/after the deadline (market-local): clock guard refuses, no receipt.
    late_mkt = loop.Market.make(m.slug, m.tz, fetch=None, deadline_hour=m.deadline_hour,
                                currency=m.currency, root=tmp_path / f"{m.slug}_late")
    s_no = tick(market=late_mkt,
                now_fn=lambda: datetime(2026, 8, 1, m.deadline_hour, 30, tzinfo=late_mkt.tz),
                **common)
    assert s_no["committed"] == [], f"{m.slug} committed past its deadline"
    assert any("clock guard" in x for x in s_no["skipped"]), \
        f"{m.slug} clock guard did not fire at its {m.deadline_hour}:00 deadline"

    # Before the deadline: the same state commits fine (only meaningful when the
    # deadline leaves an earlier same-day hour, i.e. deadline_hour > 0).
    if m.deadline_hour > 0:
        early_mkt = loop.Market.make(m.slug, m.tz, fetch=None, deadline_hour=m.deadline_hour,
                                     currency=m.currency, root=tmp_path / f"{m.slug}_early")
        s_ok = tick(market=early_mkt,
                    now_fn=lambda: datetime(2026, 8, 1, m.deadline_hour - 1, 5, tzinfo=early_mkt.tz),
                    **common)
        assert s_ok["committed"], f"{m.slug} refused a commit before its deadline"


# ---- the record itself: no receipt was ever committed at or after its deadline ----

DATA = loop.DATA_DIR


def _receipts_past_deadline(path, market) -> tuple[list[int], list[int], list[int], list[int]]:
    """Line NUMBERS (from 1) of the receipts in `path` that: were committed at or
    after `market`'s deadline hour; were committed on another day than the day
    before their TARGET; cannot be read; or name a basis day that is not the
    day before their target. Times are the market's own.

    The day a receipt had to be committed on is derived from its target, never
    taken from its own `basis_day`: a line that claimed a later basis day would
    otherwise be judged against the day it chose. A stamp with no zone is
    unreadable, not the local time of whatever machine runs the test."""
    import json
    from datetime import timedelta
    late, other_day, unreadable, wrong_basis = [], [], [], []
    for n, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            stamp = datetime.fromisoformat(rec["committed_at"])
            if stamp.tzinfo is None or stamp.utcoffset() is None:
                raise ValueError("no zone")
            at = stamp.astimezone(market.tz)
            day = (date.fromisoformat(rec["target"]) - timedelta(days=1)).isoformat()
            basis = rec["basis_day"]
        except (ValueError, KeyError, TypeError):
            unreadable.append(n)
            continue
        if basis != day:
            wrong_basis.append(n)
        if at.date().isoformat() != day:
            other_day.append(n)
        elif at.hour >= market.deadline_hour:
            late.append(n)
    return late, other_day, unreadable, wrong_basis


@pytest.mark.parametrize("market", MARKETS, ids=IDS)
def test_every_receipt_in_the_record_was_committed_before_its_deadline(market):
    """The detector for the class found on 2026-11-13: the clock guard judged
    the start of a pass, so a pass that began before the deadline and wrote
    after it could have left a receipt stamped past the deadline. The fix is in
    `tick()`; this reads what is actually on disk. Every line of every market's
    receipts must have a `committed_at` that, in the market's own time, falls
    on the day before the receipt's target and before the market's deadline
    hour; and its `basis_day` must be that same day.

    It reads the files at test time and holds no line of them: this folder is
    copied to a public repository. A failure names the file and the line
    NUMBER only. A market whose folder is absent (a public copy without the
    private markets) is skipped. If a market's deadline is ever moved earlier,
    its older receipts need a dated rule here, not a looser one.

    If this fails on main, `test` is red and the red-main alert tells the
    operator: a receipt at or after its deadline is a claim about the record,
    to be disclosed, never edited away (the files are append-only)."""
    path = DATA / market.slug / "receipts.jsonl"
    if not path.exists():
        pytest.skip(f"needs Data/{market.slug}/receipts.jsonl, which this checkout does not have "
                    "(the public mirror carries only the public markets' data)")
    late, other_day, unreadable, wrong_basis = _receipts_past_deadline(path, market)
    where = f"Data/{market.slug}/receipts.jsonl"
    assert not unreadable, (f"{where}: line(s) {unreadable} have no readable target, basis_day "
                            "or zoned committed_at")
    assert not wrong_basis, f"{where}: line(s) {wrong_basis} name a basis day that is not the day before their target"
    assert not other_day, f"{where}: line(s) {other_day} were not committed on the day before their target"
    assert not late, (f"{where}: line(s) {late} were committed at or after the "
                      f"{market.deadline_hour}:00 {market.tz.key} deadline")


def test_the_detector_finds_a_late_receipt_and_names_only_its_line(tmp_path):
    """The detector must be able to fail. A file with one receipt of each kind,
    for a market whose deadline is 10:00 in Tokyo (09:00 JST is 00:00 UTC)."""
    import json
    jp = reg.MARKETS["jp"]
    def rec(stamp, basis="2026-09-01", target="2026-09-02"):
        return json.dumps({"target": target, "basis_day": basis, "committed_at": stamp})
    path = tmp_path / "receipts.jsonl"
    path.write_text("\n".join([
        rec("2026-09-01T00:59:59.999999+00:00"),      # 1: 09:59:59 JST, in time
        rec("2026-09-01T01:00:00+00:00"),              # 2: 10:00:00 JST, the gate itself
        rec("2026-09-01T03:00:00+00:00"),              # 3: 12:00 JST, late
        rec("2026-08-31T16:00:00+00:00"),              # 4: 01:00 JST on 09-01: the right day, in time
        rec("2026-09-01T16:00:00+00:00"),              # 5: 01:00 JST on 09-02: the target day itself
        "",                                            # 6: blank, ignored
        json.dumps({"target": "2026-09-02", "basis_day": "2026-09-01"}),   # 7: no stamp
        rec("not a time"),                             # 8: unreadable
        "{torn",                                       # 9: not JSON
        # 10: claims a basis day AFTER its target and is stamped before the gate on that day
        rec("2026-09-02T16:30:00+00:00", basis="2026-09-03"),
        rec("2026-09-01T09:00:00"),                    # 11: a stamp with no zone
        rec("2026-09-01T00:30:00+00:00", basis="2026-08-31"),   # 12: in time, but the wrong basis day
        json.dumps({"basis_day": "2026-09-01", "committed_at": "2026-09-01T00:30:00+00:00"}),  # 13: no target
    ]) + "\n")
    late, other_day, unreadable, wrong_basis = _receipts_past_deadline(path, jp)
    assert late == [2, 3]
    assert other_day == [5, 10]
    assert unreadable == [7, 8, 9, 11, 13]
    assert wrong_basis == [10, 12]


# ---- an expired price gap is disposed of and disclosed ----

GAP_LIST = "**Final price-data gaps.**"


def _render_dashboard():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "render_dashboard", loop.DATA_DIR.parent / "scripts" / "render_dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _gap_disclosure(verify: str, data_root) -> tuple[list[str], list[str]]:
    """(undisclosed, stale) over the PUBLIC markets under `data_root`.

    A gap here is a day with missing hours, older than the newest stored day,
    with at least one receipt still unsettled: the page's own rule
    (render_dashboard._price_holes). It counts as EXPIRED here when it is more
    than GAP_LOOKBACK_DAYS + 1 days before the newest stored day. No tick can
    ask for it then: loop.fetch_start looks back GAP_LOOKBACK_DAYS from today,
    that day included, and the newest stored day is at most tomorrow.
    This can be late, never early. Ticks may have stopped asking long before: a
    partly stored day behind a newer one is asked for only while an empty day
    before it still is. And while a feed is stalled the newest day stands still.

    undisclosed: expired gaps with no `- <SLUG> <date>:` line in VERIFY.md's
    list. stale: lines in the list whose day is not a gap (any more)."""
    import json
    import re
    from datetime import timedelta
    rd = _render_dashboard()
    section = verify.partition(GAP_LIST)[2].split("\n## ", 1)[0]
    listed = set(re.findall(r"^- ([A-Z]+) (\d{4}-\d\d-\d\d):", section, re.M))
    gaps, expired = set(), set()
    for m in reg.public_markets():
        data = data_root / m.slug
        holes = rd._price_holes(data, m.tz)
        if not holes:
            continue
        newest = max(r["ts"][:10] for r in json.loads((data / "prices.json").read_text()))
        reach = date.fromisoformat(newest) - timedelta(days=loop.GAP_LOOKBACK_DAYS + 1)

        def key(row):
            return row["target"], row["strategy"], row["strategy_version"]
        settled = {key(e) for e in rd.jsonl(data / "ledger.jsonl")}
        waiting = {r["target"] for r in rd.jsonl(data / "receipts.jsonl") if key(r) not in settled}
        for day in waiting.intersection(holes):
            gaps.add((m.slug.upper(), day))
            if date.fromisoformat(day) < reach:
                expired.add((m.slug.upper(), day))
    return ([" ".join(g) for g in sorted(expired - listed)],
            [" ".join(g) for g in sorted(listed - gaps)])


def test_every_expired_price_gap_is_listed_in_verify_md():
    """Independent audits 2026-12-07 and 2026-12-14 (DE, coverage): DE 2026-11-21
    had been ruled a final gap, but the public VERIFY.md did not say so, and an
    outside checker could not tell it from an open settlement."""
    verify = (loop.DATA_DIR.parent / "VERIFY.md").read_text()
    undisclosed, stale = _gap_disclosure(verify, DATA)
    assert not undisclosed, (
        f"expired price gaps with unsettled receipts: {undisclosed}. No tick asks for these "
        "days any more. Each needs the operator's ruling, and then its line in VERIFY.md's "
        "'Final price-data gaps' list")
    assert not stale, (f"VERIFY.md lists {stale} as final price-data gaps, but the data does not "
                       "show a day with missing hours and an unsettled receipt. If the line is "
                       "wrong, correct it. If the day was stored or settled after its ruling, find "
                       "out how and tell the operator before the line changes")


def _gap_market(root, slug, newest, short, receipts, settled=()):
    """A made-up Data/<slug>/: every day from 2026-03-01 to `newest` has 24
    hours at price 1.0, except those in `short` ({day: hours stored})."""
    import json
    from datetime import timedelta
    prices, d = [], date(2026, 3, 1)
    while d <= date.fromisoformat(newest):
        prices += [{"ts": f"{d}T{h:02d}", "price": 1.0} for h in range(short.get(str(d), 24))]
        d += timedelta(days=1)

    def rows(keys):
        return "".join(json.dumps({"target": t, "strategy": s, "strategy_version": v}) + "\n"
                       for t, s, v in keys)
    (root / slug).mkdir(parents=True)
    (root / slug / "prices.json").write_text(json.dumps(prices))
    (root / slug / "receipts.jsonl").write_text(rows(receipts))
    (root / slug / "ledger.jsonl").write_text(rows(settled))


GAP_DAY = "2026-03-10"          # with a 14-day lookback, out of reach from newest = 03-26 on
A, B, A2 = (GAP_DAY, "a", "1"), (GAP_DAY, "b", "1"), (GAP_DAY, "a", "2")
EARLIER = ("2026-03-09", "a", "1")
GAP_LINE = f"- DE {GAP_DAY}: ruled."


@pytest.mark.parametrize("newest, short, receipts, settled, lines, want", [
    # the window: a tick on 03-24 (newest stored day 03-25) still asks for 03-10
    pytest.param("2026-03-25", {GAP_DAY: 0}, [A], [], "", ([], []), id="last day still asked for"),
    pytest.param("2026-03-26", {GAP_DAY: 0}, [A], [], "", ([f"DE {GAP_DAY}"], []), id="first day out of reach"),
    pytest.param("2026-03-26", {GAP_DAY: 0}, [A], [], GAP_LINE, ([], []), id="listed"),
    pytest.param("2026-03-25", {GAP_DAY: 0}, [A], [], GAP_LINE, ([], []), id="listed before it expires"),
    pytest.param("2026-03-26", {GAP_DAY: 12}, [A], [], "", ([f"DE {GAP_DAY}"], []), id="half a day stored"),
    # what still waits: target, strategy and version each count
    pytest.param("2026-03-26", {GAP_DAY: 0}, [A], [A], "", ([], []), id="its only receipt is settled"),
    pytest.param("2026-03-26", {GAP_DAY: 0}, [A, B], [A], "", ([f"DE {GAP_DAY}"], []), id="another strategy waits"),
    pytest.param("2026-03-26", {GAP_DAY: 0}, [A, A2], [A], "", ([f"DE {GAP_DAY}"], []), id="another version waits"),
    pytest.param("2026-03-26", {GAP_DAY: 0}, [EARLIER, A], [EARLIER], "", ([f"DE {GAP_DAY}"], []), id="another target is settled"),
    # the line must be this market's, this day's, and in the list
    pytest.param("2026-03-26", {GAP_DAY: 0}, [A], [], f"- ES {GAP_DAY}: ruled.",
                 ([f"DE {GAP_DAY}"], [f"ES {GAP_DAY}"]), id="another market's line"),
    pytest.param("2026-03-26", {GAP_DAY: 0}, [A], [], f"\n## 4. Next\n{GAP_LINE}", ([f"DE {GAP_DAY}"], []), id="a line after the list"),
    pytest.param("2026-03-26", {GAP_DAY: 0}, [A], [], f"- DE {GAP_DAY} ruled.", ([f"DE {GAP_DAY}"], []), id="a line with no colon"),
    # a line whose gap is gone
    pytest.param("2026-03-26", {}, [A], [A], GAP_LINE, ([], [f"DE {GAP_DAY}"]), id="stored and settled"),
    pytest.param("2026-03-26", {}, [A], [], GAP_LINE, ([], [f"DE {GAP_DAY}"]), id="stored, not yet settled"),
    pytest.param("2026-03-26", {GAP_DAY: 0}, [A], [A], GAP_LINE, ([], [f"DE {GAP_DAY}"]), id="hours missing, all settled"),
    pytest.param("2026-03-26", {GAP_DAY: 0}, [EARLIER, A], [], f"- DE 2026-03-09: ruled.\n{GAP_LINE}",
                 ([], ["DE 2026-03-09"]), id="one of two listed days is stored"),
])
def test_the_gap_check_finds_what_it_should(tmp_path, monkeypatch, newest, short, receipts, settled, lines, want):
    assert loop.GAP_LOOKBACK_DAYS == 14, "the made-up dates here assume a 14-day lookback"
    private = next(m for m in reg.MARKETS.values() if not m.public)
    _gap_market(tmp_path, "de", newest, short, receipts, settled)
    # a market that is not public is never named, whatever its data holds
    _gap_market(tmp_path, private.slug, "2026-03-26", {GAP_DAY: 0}, [A])
    before = f"- DE {GAP_DAY}: a line before the list does not count.\n"
    assert _gap_disclosure(f"{before}{GAP_LIST} Days.\n\n{lines}\n\n## 5. End\n", tmp_path) == want


def test_the_gap_check_looks_at_every_public_market(tmp_path):
    """Found in review: every case above that reports a gap uses DE. An
    undisclosed ES gap is reported beside a DE gap that is listed."""
    _gap_market(tmp_path, "de", "2026-03-26", {GAP_DAY: 0}, [A])
    _gap_market(tmp_path, "es", "2026-03-26", {GAP_DAY: 0}, [A])
    assert _gap_disclosure(f"{GAP_LIST} Days.\n\n{GAP_LINE}\n", tmp_path) == ([f"ES {GAP_DAY}"], [])


def test_the_gap_check_agrees_with_what_a_tick_asks_for():
    """The window's edge, taken from loop.fetch_start itself."""
    from datetime import timedelta
    gap = date.fromisoformat(GAP_DAY)

    def asked(today):
        stored = {f"{gap + timedelta(days=n)}T00": 1.0
                  for n in range(-3, (today - gap).days + 2) if n != 0}
        return loop.fetch_start(stored, today) == gap
    last = gap + timedelta(days=loop.GAP_LOOKBACK_DAYS)
    assert asked(last) and not asked(last + timedelta(days=1))
    assert last + timedelta(days=1) == date(2026, 3, 25)      # its newest stored day, still asked for


# ---- final price-data gaps: a disposed hole stays a hole ----

def test_de_2026_11_21_stays_a_final_gap():
    """Register W-09 (the operator, 2026-12-06): DE 2026-11-21 is a disclosed,
    FINAL gap. SMARD served no hour for it while the tick asked, and the 14-day
    refetch window (loop.GAP_LOOKBACK_DAYS) passed it on 2026-12-06, so the tick
    no longer requests it. Its two receipts stay unsettled. Hours could still
    be stored by a code change (such as a longer lookback), a rebuilt
    prices.json or a hand edit. Settlement has no window: once the FULL Berlin
    day is stored (24 hours for this date, loop.expected_hours), the next tick
    settles both receipts on its own. A partial day settles nothing, but this
    test fails on the FIRST stored hour, so the day can come back only by a new
    ruling, made before the data, and never piece by piece unnoticed."""
    import json
    day = "2026-11-21"
    prices = json.loads((DATA / "de" / "prices.json").read_text())
    stored = [r["ts"] for r in prices if r["ts"].startswith(day)]
    assert not stored, (f"Data/de/prices.json holds {len(stored)} hour(s) for {day}, "
                        "a final gap under register W-09; storing it needs a new "
                        "ruling by the operator before the data")
    settled = [n for n, line in enumerate((DATA / "de" / "ledger.jsonl").read_text()
                                          .splitlines(), start=1)
               if line.strip() and json.loads(line)["target"] == day]
    assert not settled, (f"Data/de/ledger.jsonl settles {day} at line(s) {settled}, "
                         "a final gap under register W-09")


def _count_in_private_file(rel, count):
    """count(the file's text), or None on an ordinary failure to read or parse
    it. The text and whatever is parsed from it live only here, and the error is
    dropped: a traceback, a JSON error or --showlocals would print a private
    value. An interrupt or an exit still stops the run, with nothing of its own:
    no frame, no text, no exit code."""
    path = private_file(rel)    # outside the try: on a public copy it skips the test
    try:
        return count(path.read_text())
    except Exception:           # noqa: BLE001 — any detail could show a value
        return None
    except KeyboardInterrupt:
        stop = KeyboardInterrupt()
    except SystemExit:
        stop = SystemExit(1)
    except BaseException:       # any other kind: never rebuilt, its type is not known here
        stop = None
    if stop is None:
        pytest.fail("stopped while a private file was being read (no detail: it could show a value)", pytrace=False)
    raise stop                  # a new one, raised here: no frame of the parse


def test_fr_2026_11_21_stays_a_final_gap():
    """Register D-50 (the operator, 2026-12-07: "W-09 FR 11-21: yes"): FR
    2026-11-21 is a FINAL gap, as DE's above. It fails on the FIRST stored hour
    or any settlement, so the day can come back only by a new ruling, made
    before the data. FR is a private market: this reads its files for ABSENCE
    only, and every message is a count."""
    import json
    day = "2026-11-21"
    prices, ledger = "Data/fr/prices.json", "Data/fr/ledger.jsonl"
    stored = _count_in_private_file(
        prices, lambda text: sum(r["ts"].startswith(day) for r in json.loads(text)))
    settled = _count_in_private_file(
        ledger, lambda text: sum(json.loads(line)["target"] == day for line in text.splitlines() if line.strip()))
    problems = [f"{rel} could not be read as expected (no detail: it is a private file)"
                for rel, n in ((prices, stored), (ledger, settled)) if n is None]
    if stored:
        problems.append(f"{prices} holds {stored} hour(s) for {day}")
    if settled:
        problems.append(f"{ledger} settles {day} in {settled} row(s)")
    if problems:
        pytest.fail(f"{'; '.join(problems)}. {day} is a final gap (register D-50): storing it needs a "
                    "new ruling by the operator, before the data", pytrace=False)


_REDIRECT = """
import json, os, pathlib
def pytest_collection_modifyitems(items):
    for item in items:
        item.module.private_file = lambda rel: pathlib.Path(__file__).parent / rel
    if stop := os.environ.get("STOP_THE_PARSE"):
        def loads(text, **k):
            raise eval(stop, {"text": text})
        json.loads = loads
"""
_SECRET = "98765.4321"          # a made-up price: no output may show it


def _run_the_fr_check(tmp_path, prices, ledger, flags, **env):
    """(exit code, output) of the real test above, pointed at made-up files, in an
    environment that holds nothing but the paths and `env`. A lone surrogate in the
    text is written as the byte it stands for. The output never shows _SECRET."""
    import os
    import subprocess
    import sys
    (tmp_path / "Data" / "fr").mkdir(parents=True, exist_ok=True)
    for name, text in (("prices.json", prices), ("ledger.jsonl", ledger)):
        if text is not None:
            (tmp_path / "Data" / "fr" / name).write_bytes(text.encode(errors="surrogateescape"))
    (tmp_path / "redirect_private_files.py").write_text(_REDIRECT)
    path = os.pathsep.join([str(tmp_path), *filter(None, [os.environ.get("PYTHONPATH")])])
    run = subprocess.run([sys.executable, "-m", "pytest", "-p", "redirect_private_files", "-p", "no:cacheprovider",
                          *flags, f"{__file__}::test_fr_2026_11_21_stays_a_final_gap"], capture_output=True,
                         text=True, timeout=60, env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": path, **env})
    out = run.stdout + run.stderr
    assert _SECRET not in out, "the output shows a value from the private file"
    return run.returncode, out


@pytest.mark.parametrize("prices, ledger, says", [
    pytest.param(f'[{{"ts": "2026-11-20T00", "price": {_SECRET}}}]', f'{{"target": "2026-11-20", "pnl_eur": {_SECRET}}}\n',
                 None, id="still a gap"),
    pytest.param(f'[{{"ts": "2026-11-21T00", "price": {_SECRET}}}]', "", "holds 1 hour(s)", id="an hour is stored"),
    pytest.param(f'[{{"ts": "2026-11-20T00", "price": {_SECRET}}}, oops', "", "could not be read", id="prices are not JSON"),
    pytest.param(f'[{{"price": {_SECRET}}}]', "", "could not be read", id="a price row has no ts"),
    pytest.param("[]", f'{{"target": "2026-11-21", "pnl_eur": {_SECRET}}}\n', "settles 2026-11-21 in 1 row(s)", id="the day is settled"),
    pytest.param("[]", f'{{"target": "2026-11-20", "pnl_eur": {_SECRET}\n', "could not be read", id="a ledger line is not JSON"),
    pytest.param(None, f'{{"target": "2026-11-20", "pnl_eur": {_SECRET}}}\n', "could not be read", id="no prices file"),
    pytest.param(f'[{{"ts": "\udcff", "price": {_SECRET}}}]', "", "could not be read", id="prices are not UTF-8"),
])
def test_a_private_gap_check_never_shows_the_data_it_reads(tmp_path, prices, ledger, says):
    """The check above reads a private market's files. On an ordinary failure, and
    even with pytest told to show every frame and its variables, its output holds
    counts only."""
    for flags in (["--showlocals"], ["--showlocals", "--full-trace"]):
        code, out = _run_the_fr_check(tmp_path, prices, ledger, flags)
        if says is None:
            assert code == 0 and "1 passed" in out, out
        else:
            assert code == 1 and "1 failed" in out and says in out, out
        if "--full-trace" not in flags:
            assert "def test_fr" not in out, "a failure prints the message alone, no frame"


@pytest.mark.parametrize("stop, code, says", [
    ("KeyboardInterrupt(text)", 2, "KeyboardInterrupt"),
    ("SystemExit(text)", 1, "SystemExit: 1"),
    ("SystemExit(987654321)", 1, "SystemExit: 1"),                         # a number could be a value too
    ("BaseExceptionGroup(text, [KeyboardInterrupt(text)])", 1, "stopped while a private file was being read"),
])
def test_a_private_gap_check_that_is_stopped_stops_and_shows_no_data(tmp_path, stop, code, says):
    """Ctrl-C or an exit in the middle of the parse keeps its meaning: it is not
    counted as an unreadable file, and the text being parsed is not shown."""
    prices = f'[{{"ts": "2026-11-20T00", "price": {_SECRET}}}]'
    for flags in (["--showlocals"], ["--showlocals", "--full-trace"]):
        got, out = _run_the_fr_check(tmp_path, prices, "", flags, STOP_THE_PARSE=stop)
        assert got == code and says in out and "could not be read" not in out, out
        assert "987654321" not in out and "BaseExceptionGroup" not in out
