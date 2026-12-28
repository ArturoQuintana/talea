"""The strategy comparison decides R1 promotion and R7 retirement, so every
boundary the rules draw is pinned here: the binomial p_iid, the calibration
floor (p_eff = max(p_iid, p_boot)), and — since Amendment 1 (ratified
2026-11-10) — forward-only data, the per-market Holm family, the 0.05/12
per-look threshold, R7's preconditions, the single confirmatory terminal look,
and the rule that nothing but counts is shown outside a decision look.
Failure-mode-first: most cases assert a decision is NOT reached on inputs a
naive reading would pass."""
import hashlib
import importlib.util
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import private_file

_SPEC = importlib.util.spec_from_file_location(
    "compare_strategies",
    Path(__file__).resolve().parents[1] / "scripts" / "compare_strategies.py")
cs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cs)

CLIM, PERS = "battery-2h2h-climatology", "battery-2h2h-persistence"
RANK, WEEK = "battery-2h2h-rankblend", "battery-2h2h-weekly"
BEFORE = "2026-11-10T16:00:00+00:00"      # settled before the amendment
AFTER = "2026-11-12T16:00:00+00:00"       # settled after it


def surv(n, overrides=None):
    a = [cs.sign_test_p(w, n) for w in range(n + 1)]   # iid baseline (harmless)
    for w, p in (overrides or {}).items():
        a[w] = p
    return a


def cal_valid(survivals=None):
    return {"valid": True,
            "survival": {str(n): s for n, s in (survivals or {}).items()}}


def day(i, start=date(2026, 12, 1)):
    return (start + timedelta(days=i)).isoformat()


def row(target, strategy, pnl, *, oracle=100.0, settled=AFTER, version="1"):
    r = {"target": target, "strategy": strategy, "strategy_version": version,
         "pnl_eur": pnl, "settled_at": settled}
    if oracle is not None:
        r["oracle_pnl_eur"] = oracle
    return r


def head_to_head(a, b, wins, losses, *, ties=0, settled=AFTER, day0=0,
                 start=date(2026, 12, 1), win_by=10.0):
    """`wins` days A beats B, then `losses` days B beats A, then `ties` ties."""
    out, i = [], day0
    for a_pnl, b_pnl, count in ((50.0 + win_by, 50.0, wins), (50.0, 50.0 + win_by, losses),
                                (50.0, 50.0, ties)):
        for _ in range(count):
            out += [row(day(i, start), a, a_pnl, settled=settled),
                    row(day(i, start), b, b_pnl, settled=settled)]
            i += 1
    return out


def comp(look, rule, a, b):
    return next(c for c in look["comparisons"]
                if (c["rule"], c["a"], c["b"]) == (rule, a, b))


# ---- the binomial core --------------------------------------------------------

def test_sign_test_p_known_values():
    assert cs.sign_test_p(1, 1) == 0.5
    assert cs.sign_test_p(0, 1) == 1.0
    assert cs.sign_test_p(2, 2) == 0.25
    assert cs.sign_test_p(30, 30) == 1 / 2 ** 30


# ---- p_eff = max(p_iid, p_boot): the floor ------------------------------------

def test_calibration_can_only_harden_the_bar():
    # 28/30 wins: p_iid is tiny; the calibration says p_boot=0.03 -> p_eff hardens
    cal = cal_valid({30: surv(30, {28: 0.03})})
    peff, kind = cs.p_effective(cal, wins=28, n=30)
    assert peff == 0.03 and kind == "p_boot"
    assert peff > cs.sign_test_p(28, 30)          # strictly harder than iid


def test_iid_floor_protects_when_calibration_says_too_easy():
    # p_boot understates (0.001) but p_iid at 20/30 ~ 0.049 -> floor wins
    cal = cal_valid({30: surv(30, {20: 0.001})})
    peff, kind = cs.p_effective(cal, wins=20, n=30)
    assert peff == pytest.approx(cs.sign_test_p(20, 30)) and kind == "p_iid-floor"


def test_beyond_the_table_the_plain_sign_test_applies():
    # The frozen table covers n = 30..90. Amendment 1 (clause 4 notes): beyond
    # it the plain sign test applies — never an error, never a made-up p_boot.
    peff, kind = cs.p_effective(cal_valid({90: surv(90)}), wins=60, n=91)
    assert peff == cs.sign_test_p(60, 91) and "no table row" in kind
    assert cs.p_effective(None, wins=28, n=45)[0] == cs.sign_test_p(28, 45)


def test_frozen_calibration_reproduces_the_referee_number():
    """The statistical referee's reading of 2026-11-10 (ES rankblend, 40 wins of
    58 non-tied): p_eff = 0.0028, from the frozen table. Pins the real file to
    the code path that reads it."""
    assert cs.calibration_problem() is None       # the repo file IS the frozen one
    peff, kind = cs.p_effective(cs.load_calibration(), wins=40, n=58)
    assert peff == pytest.approx(0.0028) and kind == "p_boot"


# ---- the frozen file (clause 8) ------------------------------------------------

def _use_calibration(monkeypatch, tmp_path, cal, *, register=True):
    path = tmp_path / "sign_bar.json"
    path.write_text(json.dumps(cal))
    monkeypatch.setattr(cs, "CALIBRATION", path)
    if register:
        monkeypatch.setattr(cs, "CALIBRATION_SHA256",
                            hashlib.sha256(path.read_bytes()).hexdigest())
    return path


def test_calibration_problem_missing_changed_or_invalid(monkeypatch, tmp_path):
    monkeypatch.setattr(cs, "CALIBRATION", tmp_path / "absent.json")
    assert "missing" in cs.calibration_problem()
    assert cs.load_calibration() is None
    # a file that is not the frozen one: one changed digit is enough
    _use_calibration(monkeypatch, tmp_path, cal_valid(), register=False)
    assert "not the frozen file" in cs.calibration_problem()
    # the frozen file itself marked invalid: the fallback regime has no per-look
    # threshold under the amendment, so the tool must refuse, not improvise
    _use_calibration(monkeypatch, tmp_path, {"valid": False})
    assert "not valid" in cs.calibration_problem()
    _use_calibration(monkeypatch, tmp_path, cal_valid())
    assert cs.calibration_problem() is None


# ---- pairing: shared days, ties, capture --------------------------------------

def test_only_shared_days_paired_and_tie_boundary():
    ev = cs.pair([
        row("d1", CLIM, 1.00), row("d1", PERS, 0.99),   # +0.01 -> win (rule A)
        row("d2", CLIM, 1.00), row("d2", PERS, 1.00),   # 0.00 -> tie
        row("d3", CLIM, 1.00),                           # PERS absent -> excluded
        row("d4", CLIM, 1.004), row("d4", PERS, 1.00),  # rounds to 0.00 -> tie
    ], CLIM, PERS)
    assert (ev["shared"], ev["wins"], ev["ties"], ev["losses"], ev["n"]) == (3, 1, 2, 0, 1)
    assert (ev["first_day"], ev["last_day"]) == ("d1", "d4")


def test_pooled_capture_is_sum_of_pnl_over_sum_of_oracle():
    # Clause 7. NOT the mean of daily captures: day 2 is ten times larger.
    ev = cs.pair([row("d1", CLIM, 90.0, oracle=100.0), row("d1", PERS, 50.0, oracle=100.0),
                  row("d2", CLIM, 500.0, oracle=1000.0), row("d2", PERS, 900.0, oracle=1000.0)],
                 CLIM, PERS)
    assert ev["pooled_capture_a"] == pytest.approx(590 / 1100)
    assert ev["pooled_capture_b"] == pytest.approx(950 / 1100)
    none = cs.pair([row("d1", CLIM, 9.0, oracle=None), row("d1", PERS, 5.0, oracle=None)],
                   CLIM, PERS)
    assert none["pooled_capture_a"] is None and none["pooled_capture_b"] is None


def test_a_row_without_realised_pnl_or_of_another_version_is_not_paired():
    rows = [row("d1", CLIM, 9.0), {"target": "d1", "strategy": PERS},      # unsettled
            row("d2", CLIM, 9.0, version="2"), row("d2", PERS, 5.0)]       # v2 is not v1
    assert cs.pair(rows, CLIM, PERS)["shared"] == 0
    assert cs.pair(rows, CLIM + "@v2", PERS)["wins"] == 1
    assert cs.strategy_id({"strategy": CLIM}) == CLIM                       # no version = v1


# ---- clause 6: forward only ----------------------------------------------------

def test_a_day_counts_only_if_both_rows_were_settled_after_the_amendment():
    at = cs.AMENDMENT_1_AT.isoformat()
    rows = [row("d1", RANK, 9.0, settled=BEFORE), row("d1", PERS, 5.0, settled=BEFORE),
            row("d2", RANK, 9.0, settled=AFTER), row("d2", PERS, 5.0, settled=BEFORE),
            row("d3", RANK, 9.0, settled=at), row("d3", PERS, 5.0, settled=AFTER),  # AT, not after
            row("d4", RANK, 9.0, settled=AFTER), row("d4", PERS, 5.0, settled=AFTER),
            {**row("d5", RANK, 9.0), "settled_at": None}, row("d5", PERS, 5.0)]     # unknown time
    ev = cs.pair(rows, RANK, PERS, after=cs.AMENDMENT_1_AT)
    assert (ev["shared"], ev["wins"], ev["first_day"]) == (1, 1, "d4")
    assert cs.pair(rows, RANK, PERS)["shared"] == 5       # without the cut-off: all five
    # a naive timestamp is read as UTC
    assert cs.settled_at({"settled_at": "2026-11-12T16:00:00"}).tzinfo is timezone.utc


def test_the_2026_11_01_readings_trigger_nothing():
    """Clause 6. Rankblend's 40 wins in 58 non-tied days were all settled before
    the amendment: they are not in any family, whatever they show."""
    look = cs.market_look("es", head_to_head(RANK, PERS, 40, 18, settled=BEFORE),
                          cal_valid(), primary=PERS)
    r1 = comp(look, "R1", RANK, PERS)
    assert (r1["n"], r1["eligible"], r1["p_eff"], look["k"]) == (0, False, None, 0)
    assert look["r1"][RANK] == "not at its precondition (0 of 30 non-tied days)"


def test_as_of_reproduces_an_earlier_look():
    later = "2026-12-25T16:00:00+00:00"
    rows = head_to_head(RANK, PERS, 3, 0) + head_to_head(RANK, PERS, 0, 4, day0=10,
                                                         settled=later)
    cut = datetime(2026, 12, 20, tzinfo=timezone.utc)
    assert cs.pair(rows, RANK, PERS, after=cs.AMENDMENT_1_AT)["n"] == 7
    assert cs.pair(rows, RANK, PERS, after=cs.AMENDMENT_1_AT, as_of=cut)["n"] == 3


# ---- clause 4: the per-look threshold is 0.05/12 -------------------------------

def test_a_result_that_passed_the_old_bar_does_not_pass_the_per_look_threshold():
    # 22 of 30: p_iid = 0.0081 — under 0.05, the bar before the amendment, and
    # over 0.05/12 = 0.004167. With k = 1 it must NOT be significant.
    look = cs.market_look("de", head_to_head(RANK, PERS, 22, 8), cal_valid(), primary=PERS)
    r1 = comp(look, "R1", RANK, PERS)
    assert look["k"] == 1 and r1["threshold"] == pytest.approx(0.05 / 12)
    assert 0.05 / 12 < r1["p_eff"] < 0.05 and not r1["significant"]
    assert look["r1"][RANK] == "sign test not met"
    # 23 of 30: p_iid = 0.0026 <= 0.004167 -> significant, and capture is higher
    look = cs.market_look("de", head_to_head(RANK, PERS, 23, 7), cal_valid(), primary=PERS)
    assert comp(look, "R1", RANK, PERS)["significant"] and look["r1"][RANK] == "BAR MET"


def test_precondition_is_30_non_tied_days_not_30_days():
    # 29 non-tied + 20 ties = 49 shared days: still not at the precondition
    look = cs.market_look("de", head_to_head(RANK, PERS, 29, 0, ties=20), cal_valid(),
                          primary=PERS)
    assert not comp(look, "R1", RANK, PERS)["eligible"] and look["k"] == 0


# ---- clause 1: Holm inside the market's family ---------------------------------

def test_holm_tightens_with_the_size_of_the_markets_family():
    # Alone (k = 1), 23 of 30 is significant. With a second shadow at the same
    # count, k = 2: the smallest p must be <= (0.05/12)/2 = 0.00208, and
    # 0.0026 is not — the step-down stops at the first, so NEITHER passes.
    rows = head_to_head(RANK, PERS, 23, 7) + [
        r for r in head_to_head(WEEK, PERS, 23, 7) if r["strategy"] == WEEK]
    look = cs.market_look("de", rows, cal_valid(), primary=PERS)
    assert look["k"] == 2
    assert comp(look, "R1", RANK, PERS)["threshold"] == pytest.approx(0.05 / 12 / 2)
    assert not any(c["significant"] for c in look["comparisons"])


def test_the_family_is_per_market_not_project_wide():
    # The same two results, one in each market: each family has k = 1, so each
    # is judged at 0.05/12. (The referee's DISCREPANT of 2026-11-10 turned on
    # exactly this reading.)
    de = cs.market_look("de", head_to_head(RANK, PERS, 23, 7), cal_valid(), primary=PERS)
    it = cs.market_look("it", head_to_head(WEEK, PERS, 23, 7), cal_valid(), primary=PERS)
    assert de["k"] == it["k"] == 1
    assert de["r1"][RANK] == "BAR MET" and it["r1"][WEEK] == "BAR MET"


def test_r1_needs_pooled_capture_at_least_the_primarys():
    # Rankblend wins the sign test (30 tiny wins) but two large losses put its
    # pooled capture below the primary's: the bar is NOT met.
    rows = head_to_head(RANK, PERS, 30, 0, win_by=0.01)
    rows += [row(day(40), RANK, -900.0), row(day(40), PERS, 50.0),
             row(day(41), RANK, -900.0), row(day(41), PERS, 50.0)]
    look = cs.market_look("de", rows, cal_valid(), primary=PERS)
    r1 = comp(look, "R1", RANK, PERS)
    assert r1["significant"] and r1["pooled_capture_a"] < r1["pooled_capture_b"]
    assert look["r1"][RANK].startswith("sign test met, pooled capture below")


# ---- clauses 1 and 7: R7 --------------------------------------------------------

def _three_way(days, *, start=0):
    """PERS and CLIM tie every day; WEEK loses to both every day."""
    out = []
    for i in range(start, start + days):
        out += [row(day(i), PERS, 50.0), row(day(i), CLIM, 50.0), row(day(i), WEEK, 10.0)]
    return out


def test_r7_retires_a_shadow_beaten_by_the_primary_and_by_another_shadow():
    look = cs.market_look("de", _three_way(60), cal_valid(), primary=PERS)
    assert comp(look, "R7", PERS, WEEK)["significant"]
    assert comp(look, "R7", CLIM, WEEK)["significant"]
    assert look["r7"][WEEK] == "DOMINATED"
    # the family holds the R1 and R7 comparisons that meet their preconditions:
    # weekly-beats-primary, primary-beats-weekly, climatology-beats-weekly,
    # weekly-beats-climatology. Climatology vs primary is all ties: n = 0.
    assert look["k"] == 4
    assert look["r7"][CLIM].startswith("not at its precondition (60 of 60 shared days, 0 of 30")
    assert look["r1"][WEEK] == "sign test not met"


def test_r7_needs_60_shared_days():
    look = cs.market_look("de", _three_way(59), cal_valid(), primary=PERS)
    assert not comp(look, "R7", PERS, WEEK)["eligible"]      # 59 shared: one short
    assert look["r7"][WEEK].startswith("not at its precondition (59 of 60 shared days")
    assert look["k"] == 1                                     # only R1 weekly-beats-primary


def test_r7_needs_both_the_primary_and_another_shadow():
    # Weekly loses to the primary on 60 days, but there is no other shadow.
    rows = [r for r in _three_way(60) if r["strategy"] != CLIM]
    look = cs.market_look("de", rows, cal_valid(), primary=PERS)
    assert comp(look, "R7", PERS, WEEK)["significant"]
    assert look["r7"][WEEK] == "not dominated"


# ---- clause 3: a market whose primary does not commit ---------------------------

def test_no_evaluation_where_the_primary_does_not_commit():
    # GB today: only climatology and weekly settle. No R1, no R7, no family.
    look = cs.market_look("gb", head_to_head(CLIM, WEEK, 40, 0), cal_valid(), primary=PERS)
    assert not look["evaluated"] and look["comparisons"] == [] and look["k"] == 0
    assert "does not commit" in "\n".join(cs.render_decision("gb", look, None))
    assert "does not commit" in "\n".join(cs.render_counts("gb", look, None))


def test_the_primary_is_read_from_the_strategy_panel():
    assert cs.primary_strategy() == cs.loop.STRATEGIES[0]["strategy"] == PERS


# ---- clause 2: the confirmatory pair is never in a family -----------------------

def test_es_climatology_vs_persistence_is_outside_the_family_but_not_elsewhere():
    rows = head_to_head(CLIM, PERS, 30, 0)
    es = cs.market_look("es", rows, cal_valid(), primary=PERS)
    r1 = comp(es, "R1", CLIM, PERS)
    assert r1["confirmatory"] and not r1["eligible"] and es["k"] == 0
    assert es["r1"][CLIM] == "decided by the confirmatory comparison, not here"
    # the same pair in any other market is an ordinary exploratory comparison
    de = cs.market_look("de", rows, cal_valid(), primary=PERS)
    assert not comp(de, "R1", CLIM, PERS)["confirmatory"] and de["r1"][CLIM] == "BAR MET"


def test_es_reverse_direction_is_an_r7_comparison_in_the_family():
    """Clause 1 lists "the primary beats S" for every shadow S. The confirmatory
    comparison is the registered one-sided hypothesis (climatology beats
    persistence); the reverse direction is read here as an ordinary R7 member.
    (This reading is recorded for the operator in the register.)"""
    es = cs.market_look("es", head_to_head(PERS, CLIM, 60, 0), cal_valid(), primary=PERS)
    r7 = comp(es, "R7", PERS, CLIM)
    assert not r7["confirmatory"] and r7["eligible"] and r7["significant"] and es["k"] == 1


# ---- clause 5: the confirmatory terminal look ------------------------------------

AUG = date(2026, 8, 1)


def test_confirmatory_has_no_verdict_before_its_90th_non_tied_day():
    rows = head_to_head(CLIM, PERS, 80, 9, ties=30, settled=BEFORE, start=AUG)
    conf = cs.confirmatory_look(rows, cal_valid({90: surv(90)}))
    assert (conf["n"], conf["reached"], conf["p_eff"], conf["met"]) == (89, False, None, None)
    assert "no verdict" in cs._render_confirmatory(conf)


def test_confirmatory_is_decided_on_exactly_its_first_90_non_tied_days():
    # First 90 non-tied days: 60 wins, 30 losses. Then 30 more days, all losses.
    # The verdict is taken on the first 90 and never changes afterwards.
    first = head_to_head(CLIM, PERS, 60, 30, ties=0, settled=BEFORE, start=AUG)
    later = head_to_head(CLIM, PERS, 0, 30, day0=90, start=AUG)
    cal = cal_valid({90: surv(90)})
    at_90 = cs.confirmatory_look(first, cal)
    much_later = cs.confirmatory_look(first + later, cal)
    for conf in (at_90, much_later):
        assert (conf["n"], conf["wins"], conf["losses"]) == (90, 60, 30)
        assert conf["p_eff"] == pytest.approx(cs.sign_test_p(60, 90)) and conf["met"] is True
        assert conf["last_day"] == day(89, AUG)
    assert much_later["days_so_far"] == 120
    assert "BAR MET — final" in cs._render_confirmatory(much_later)


def test_confirmatory_uses_rows_settled_before_the_amendment_and_0_05_undivided():
    # 54 of 90: p_iid = 0.036 — under 0.05 (met) though far over 0.05/12. The
    # one confirmatory look is not split (clause 5), and it runs from 2026-08-01
    # by its own terms, so rows settled before the amendment count.
    rows = head_to_head(CLIM, PERS, 54, 36, settled=BEFORE, start=AUG)
    conf = cs.confirmatory_look(rows, cal_valid({90: surv(90)}))
    assert conf["met"] is True and 0.05 / 12 < conf["p_eff"] < 0.05
    # the frozen table can harden it past 0.05
    hard = cs.confirmatory_look(rows, cal_valid({90: surv(90, {54: 0.06})}))
    assert hard["met"] is False and "BAR NOT MET — final" in cs._render_confirmatory(hard)
    # days before 2026-08-01 are not part of it
    early = head_to_head(CLIM, PERS, 5, 0, settled=BEFORE, start=date(2026, 7, 20))
    assert cs.confirmatory_look(rows + early, cal_valid({90: surv(90)}))["wins"] == 54


def test_confirmatory_as_of_can_place_the_look_before_the_90th_day():
    rows = head_to_head(CLIM, PERS, 60, 30, settled=BEFORE, start=AUG)
    for i, r in enumerate(rows):                      # one day settles per day
        r["settled_at"] = (datetime(2026, 8, 2, 16, tzinfo=timezone.utc)
                           + timedelta(days=i // 2)).isoformat()
    cut = datetime(2026, 10, 1, tzinfo=timezone.utc)
    assert cs.confirmatory_look(rows, cal_valid(), as_of=cut)["reached"] is False


# ---- what is printed, and when ---------------------------------------------------

def _cli(monkeypatch, tmp_path, ledgers, *, cal=None, markets=None):
    for slug, rows in ledgers.items():
        (tmp_path / slug).mkdir(exist_ok=True)
        (tmp_path / slug / "ledger.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(cs, "DATA", tmp_path)
    monkeypatch.setattr(cs, "MARKETS", {s: None for s in (markets or ledgers)})
    _use_calibration(monkeypatch, tmp_path, cal or cal_valid({90: surv(90)}))


DECISIVE = head_to_head(RANK, PERS, 30, 0)        # would meet R1 at a decision look


def test_between_looks_only_counts_are_shown(monkeypatch, tmp_path, capsys):
    """Clause 4: no p-value and no verdict outside a decision look — even when
    the data would be decisive. (The digest printing a p-value every day was
    itself a daily look.)"""
    es = DECISIVE + head_to_head(CLIM, PERS, 60, 30, settled=BEFORE, start=AUG)
    _cli(monkeypatch, tmp_path, {"es": es, "gb": head_to_head(CLIM, WEEK, 3, 0)})
    assert cs.main([]) == 0
    out = capsys.readouterr().out
    assert "30W-0T-0L — 30 of 30 non-tied days toward a decision look" in out
    assert "confirmatory, since 2026-08-01: 60W-0T-30L — 90 of 90" in out
    assert "the primary does not commit in this market" in out          # GB
    for forbidden in ("p_eff", "p_iid", "SIGNIFICANT", "BAR MET", "DOMINATED", "0.0"):
        assert forbidden not in out, forbidden
    assert "to reproduce this output later, add: --as-of 2026-11-12T16:00:00+00:00" in out
    assert cs.main(["--panel"]) == 0                 # the old flag still shows counts
    assert "p_eff" not in capsys.readouterr().out


def test_decision_look_prints_family_threshold_and_verdicts(monkeypatch, tmp_path, capsys):
    es = DECISIVE + head_to_head(CLIM, PERS, 60, 30, settled=BEFORE, start=AUG)
    _cli(monkeypatch, tmp_path, {"es": es})
    assert cs.main(["--decision-look"]) == 0
    out = capsys.readouterr().out
    assert "DECISION LOOK" in out and "is the frozen file" in out
    assert "per-look threshold 0.05/12 = 0.004167" in out
    assert "family: k = 1" in out
    assert "1. R1 rankblend beats persistence: n=30 (30W-0T-0L, 30 shared" in out
    assert "vs 0.004167 -> SIGNIFICANT" in out
    assert "R1 rankblend: BAR MET (pooled capture 60.0% vs 50.0%)" in out
    assert "R7 rankblend: not at its precondition" in out
    assert "not in the family (precondition not met; counts only):" in out
    assert "first 90 non-tied days" in out and "BAR MET — final" in out


def test_decision_look_with_nothing_eligible_decides_nothing(monkeypatch, tmp_path, capsys):
    _cli(monkeypatch, tmp_path, {"de": head_to_head(RANK, PERS, 5, 0)})
    assert cs.main(["--decision-look", "--market", "de"]) == 0
    out = capsys.readouterr().out
    assert "family: k = 0 — no comparison meets its precondition" in out
    assert "SIGNIFICANT" not in out and "BAR MET" not in out


def test_decision_look_flags_two_shadows_meeting_r1(monkeypatch, tmp_path, capsys):
    rows = DECISIVE + [r for r in head_to_head(WEEK, PERS, 30, 0) if r["strategy"] == WEEK]
    _cli(monkeypatch, tmp_path, {"de": rows})
    assert cs.main(["--decision-look"]) == 0
    out = capsys.readouterr().out
    assert "more than one shadow meets R1" in out
    assert "that is the operator's decision" in out


def test_decision_look_refuses_without_the_frozen_calibration(monkeypatch, tmp_path, capsys):
    _cli(monkeypatch, tmp_path, {"de": DECISIVE})
    monkeypatch.setattr(cs, "CALIBRATION_SHA256", "0" * 64)       # not the frozen file
    assert cs.main(["--decision-look"]) == 2
    out = capsys.readouterr().out
    assert out.startswith("NO VERDICT") and "BAR MET" not in out
    assert cs.main([]) == 0                                        # counts still work


def test_as_of_and_missing_ledger_on_the_cli(monkeypatch, tmp_path, capsys):
    _cli(monkeypatch, tmp_path, {"de": DECISIVE}, markets=["de", "pt"])
    assert cs.main(["--as-of", "2026-11-11T12:00:00"]) == 0       # before any settlement
    out = capsys.readouterr().out
    assert "PT  no ledger in this checkout" in out and "to reproduce" not in out
    # what an empty ledger prints: no strategy is named that had no settled row yet
    assert "the primary does not commit in this market" in out and "rankblend" not in out
    _cli(monkeypatch, tmp_path, {"de": head_to_head(RANK, PERS, 2, 1, settled=BEFORE) + DECISIVE})
    assert cs.main(["--as-of", "2026-11-11T12:00:00"]) == 0       # only rows from before the amendment
    assert "0W-0T-0L — 0 of 30" in capsys.readouterr().out


def test_single_pair_shows_counts_only(monkeypatch, tmp_path, capsys):
    es = head_to_head(RANK, PERS, 40, 18, ties=34, settled=BEFORE, start=AUG) + \
        head_to_head(RANK, PERS, 2, 1)
    _cli(monkeypatch, tmp_path, {"es": es})
    assert cs.main([RANK, PERS]) == 0
    out = capsys.readouterr().out
    assert "all settled days: 95 shared, 42W-34T-19L" in out
    assert "since the amendment (2026-11-11T03:30Z): 3 shared, 2W-0T-1L" in out
    assert "p_" not in out
    assert cs.main([RANK, WEEK, "--market", "es"]) == 1
    assert "no shared settled days" in capsys.readouterr().out


def test_cli_rejects_one_strategy_or_an_unknown_market(monkeypatch, tmp_path):
    _cli(monkeypatch, tmp_path, {"es": DECISIVE})
    for argv in ([RANK], ["--market", "atlantis"]):
        with pytest.raises(SystemExit):
            cs.main(argv)


# ---- Amendment 2: a covered comparison decides nothing without its check ---------

NEW = "battery-2h2h-gbm"                    # a made-up name, registered after ratification
EIGHT = ("es", "de", "gb", "ercot", "it", "pt", "fr", "jp")
FOUR = (PERS, CLIM, RANK, WEEK)
HELD = "WITHHELD: check not computed (not run here)"
VERDICT_WORDS = ("SIGNIFICANT", "BAR MET", "DOMINATED")


def ladder(*order, days=60, version=None):
    """Every day the first name earns most, the next less, and so on. `version`
    gives some names another version."""
    return [row(day(i), s, 100.0 - 10 * rank, version=(version or {}).get(s, "1"))
            for i in range(days) for rank, s in enumerate(order)]


def test_the_list_at_ratification_is_the_policys_sentence():
    assert cs.AT_RATIFICATION == {(m, s) for m in EIGHT for s in FOUR}
    policy = private_file("docs/multiple-comparisons-policy.md").read_text()
    said = " ".join(policy.split("## Amendment 2", 1)[1].split())
    assert ("(`battery-2h2h-` persistence, climatology, rankblend and weekly, each v1) and the "
            "markets were ES, DE, GB, ERCOT, IT, PT, FR and JP") in said


def test_only_two_versions_from_before_ratification_are_uncovered():
    for m in EIGHT:
        assert not any(cs.is_covered(m, a, b) for a in FOUR for b in FOUR)
        for old in FOUR:
            for new in (NEW, f"{old}@v2", ""):
                assert cs.is_covered(m, new, old) and cs.is_covered(m, old, new)
    assert cs.is_covered("nl", CLIM, PERS)       # an old version in a new market


def _look(rows, slug="de", **k):
    return cs.market_look(slug, rows, cal_valid(), **k)


def test_a_covered_r1_winner_is_withheld_and_no_verdict_word_is_printed(monkeypatch, tmp_path, capsys):
    _cli(monkeypatch, tmp_path, {"de": head_to_head(NEW, PERS, 30, 0)}, markets=["de"])
    assert cs.main(["--decision-look"]) == 0
    out = capsys.readouterr().out
    held = "WITHHELD: check not computed (the market's prices or receipts cannot be read)"
    assert f"vs 0.004167 -> {held}" in out and f"R1 gbm: {held}" in out
    assert not [w for w in VERDICT_WORDS if w in out], out
    assert cs.main([]) == 0                      # between looks: counts, as before
    out = capsys.readouterr().out
    assert "30W-0T-0L" in out and "WITHHELD" not in out


def test_an_old_version_in_a_new_market_is_withheld_too():
    assert _look(DECISIVE, "nl")["r1"][RANK] == HELD
    assert _look(DECISIVE, "de")["r1"][RANK] == "BAR MET"


def test_the_family_and_its_thresholds_do_not_depend_on_coverage():
    """Clause 2: the same P&L gives the same family whether it is covered or
    not. "nl" is not a market of the ratification, so there all of it is."""
    rows = ladder(RANK, PERS, WEEK, CLIM)
    old, new = _look(rows, "de"), _look(rows, "nl")
    booked = ("rule", "a", "b", "eligible", "p_eff", "threshold", "significant")
    assert [[c[f] for f in booked] for c in old["comparisons"]] == \
           [[c[f] for f in booked] for c in new["comparisons"]]
    assert old["k"] == new["k"] > 1 and old["r1_booked"] == new["r1_booked"] == [RANK]
    assert [c["decides"] for c in old["comparisons"]] == [c["significant"] for c in old["comparisons"]]
    assert not any(c["decides"] for c in new["comparisons"])


def test_a_covered_comparison_leaves_the_others_as_they_were():
    rows = ladder(NEW, RANK, PERS)
    look = _look(rows)
    assert look["r1"] == {NEW: HELD, RANK: "BAR MET"}
    # clause 2: equal p_eff is ordered by (A, B) whether or not a side is covered
    order = sorted((c for c in look["comparisons"] if c["eligible"]), key=lambda c: c["threshold"])
    assert [(c["a"], c["b"]) for c in order[:3]] == [(NEW, PERS), (NEW, RANK), (RANK, PERS)]
    assert comp(look, "R1", RANK, PERS)["decides"] and not comp(look, "R7", NEW, RANK)["decides"]


def test_a_covered_result_that_misses_the_booked_bar_is_not_called_withheld():
    look = _look(head_to_head(NEW, PERS, 16, 14))
    assert look["r1"][NEW] == "sign test not met" and not look["r1_booked"]
    assert comp(look, "R1", NEW, PERS)["withheld"] is None
    text = "\n".join(cs.render_decision("de", look, None))
    assert "-> not significant" in text and "WITHHELD" not in text
    # it wins the sign test by a little and loses pooled capture by a lot
    rows = head_to_head(NEW, PERS, 40, 0, win_by=1.0) + head_to_head(NEW, PERS, 0, 5, day0=40, win_by=45.0)
    assert _look(rows)["r1"][NEW] == "sign test met, pooled capture below the primary's: bar not met"
    assert not _look(rows)["r1_booked"]


@pytest.mark.parametrize("order, victim, want", [
    ((PERS, WEEK, CLIM), CLIM, "DOMINATED"),          # nothing covered
    ((PERS, CLIM, NEW), NEW, HELD),                   # the victim is new: both sides wait
    ((PERS, NEW, CLIM), CLIM, HELD),                  # the only witness is new
    ((PERS, NEW, WEEK, CLIM), CLIM, "DOMINATED"),     # another witness needs no check
    ((PERS, NEW), NEW, "not dominated"),              # no witness: booked R7 is not met, so nothing waits
    ((NEW, CLIM, PERS), CLIM, "not dominated"),       # the primary does not beat it: the same
])
def test_r7_needs_two_comparisons_that_decide(order, victim, want):
    assert _look(ladder(*order))["r7"][victim] == want


@pytest.mark.parametrize("order, note", [
    ((RANK, NEW, PERS), "The operator may choose among: rankblend."),
    ((NEW, "battery-2h2h-other", PERS), "None satisfies every applicable check, so none is promoted."),
])
def test_a_withheld_shadow_still_counts_as_a_second_winner(order, note):
    """Clause 7: with two winners on booked P&L none is promoted automatically,
    so one passing shadow is not promoted because the other was withheld."""
    text = "\n".join(cs.render_decision("de", _look(ladder(*order)), None))
    assert "none is promoted automatically (Amendment 2, clause 7)" in text and note in text
    assert "The rules do not say" not in text
    alone = "\n".join(cs.render_decision("de", _look(ladder(RANK, PERS, NEW)), None))
    assert "R1 rankblend: BAR MET" in alone and "NOTE" not in alone


def test_two_winners_that_are_not_covered_keep_amendment_1s_sentence():
    """Clause 1: Amendment 2 changes nothing for them, whatever else is covered."""
    text = "\n".join(cs.render_decision("de", _look(ladder(RANK, WEEK, PERS, NEW)), None))
    assert ("  NOTE: more than one shadow meets R1 at this look. The rules do not say which is "
            "promoted — that is the operator's decision.") in text.splitlines()
    assert "Amendment 2" not in text


def test_two_old_winners_over_a_new_primary_get_amendment_2s_note():
    """The primary's side counts too: under a new primary every R1 is covered."""
    rows = ladder(RANK, WEEK, PERS, version={PERS: "2"})
    text = "\n".join(cs.render_decision("de", _look(rows, primary=f"{PERS}@v2"), None))
    assert "None satisfies every applicable check, so none is promoted." in text
    assert "The rules do not say" not in text


@pytest.mark.parametrize("history", [
    [{RANK, PERS}, {PERS}, {RANK, PERS}],                # it left and came back
    [{RANK, PERS}, {PERS}, {RANK, PERS}, {PERS}],        # and was retired again: its rows remain
], ids=["came back", "came back and left"])
def test_an_old_version_registered_again_is_covered(monkeypatch, history):
    """Clause 1: its registration is the later commit, so its comparisons wait
    for the check. The others stay as they were, and so do other markets."""
    listed = {("de", RANK), ("de", PERS)}
    back = _back_again([{("de", s) for s in then} for then in history], listed)
    assert back == {("de", RANK)}
    rows = ladder(RANK, WEEK, PERS)
    assert _look(rows)["r1"] == {RANK: "BAR MET", WEEK: "BAR MET"}
    monkeypatch.setattr(cs, "REREGISTERED", frozenset(back))
    assert _look(rows)["r1"] == {RANK: HELD, WEEK: "BAR MET"}
    assert _look(rows, "gb")["r1"] == {RANK: "BAR MET", WEEK: "BAR MET"}


def test_a_new_primary_without_a_settled_day_does_not_hide_the_confirmatory_verdict(monkeypatch, tmp_path, capsys):
    """Clause 5 is decided on its own 90 days, whoever the primary is now."""
    _cli(monkeypatch, tmp_path, {"es": head_to_head(CLIM, PERS, 90, 0, settled=BEFORE, start=AUG)}, markets=["es"])
    assert cs.main(["--decision-look"]) == 0
    verdict, = [x for x in capsys.readouterr().out.splitlines() if "confirmatory (clause 5)" in x]
    assert "BAR MET — final" in verdict
    monkeypatch.setattr(cs.loop, "STRATEGIES", [{"strategy": PERS, "strategy_version": "2"}])
    assert cs.main(["--decision-look"]) == 0
    out = capsys.readouterr().out
    assert "the primary does not commit in this market" in out and verdict in out.splitlines()


def test_only_an_absent_version_means_version_1():
    assert cs.strategy_id({"strategy": RANK}) == cs.strategy_id({"strategy": RANK, "strategy_version": "1"}) == RANK
    assert cs.strategy_id({"strategy": RANK, "strategy_version": "0"}) == f"{RANK}@v0"
    for bad in (0, 1, "", " ", " 1", None, True):
        with pytest.raises(ValueError, match="strategy_version"):
            cs.strategy_id({"strategy": RANK, "strategy_version": bad})


@pytest.mark.parametrize("bad", [0, "", None])
@pytest.mark.parametrize("argv", [["--decision-look"], [], [RANK, PERS, "--market", "de"]])
def test_an_invalid_version_stops_before_any_market_is_shown(monkeypatch, tmp_path, capsys, bad, argv):
    """The bad row is in the second market: nothing of the first is printed."""
    broken = [*DECISIVE, {**DECISIVE[0], "strategy_version": bad}]
    _cli(monkeypatch, tmp_path, {"de": DECISIVE, "gb": broken}, markets=["de", "gb"])
    if "--market" in argv:
        _cli(monkeypatch, tmp_path, {"de": broken}, markets=["de"])
    assert cs.main(argv) == 2
    out = capsys.readouterr().out
    assert out == "NO VERDICT: a row has an invalid strategy_version. Stop and tell the operator.\n"


def test_an_invalid_version_on_a_row_without_a_pnl_stops_it_too(monkeypatch, tmp_path, capsys):
    unsettled = {k: v for k, v in DECISIVE[0].items() if k != "pnl_eur"}
    _cli(monkeypatch, tmp_path, {"de": [*DECISIVE, {**unsettled, "strategy_version": None}]}, markets=["de"])
    for argv in (["--decision-look"], [], [RANK, PERS, "--market", "de"]):
        assert cs.main(argv) == 2
        assert capsys.readouterr().out.startswith("NO VERDICT: ")


LATER, CUT = "2027-02-10T16:00:00+00:00", "2027-02-01T00:00:00+00:00"


@pytest.mark.parametrize("argv", [["--decision-look"], [], [RANK, PERS, "--market", "es"]])
def test_a_row_settled_after_the_look_never_changes_its_replay(monkeypatch, tmp_path, capsys, argv):
    """The referee replays a look with --as-of. An invalid row, or a strategy
    that is new since, must not stop that replay or add a line to it; a look
    that includes the invalid row refuses."""
    es = DECISIVE + head_to_head(CLIM, PERS, 60, 30, settled=BEFORE, start=AUG)
    _cli(monkeypatch, tmp_path, {"es": es}, markets=["es"])
    assert cs.main([*argv, "--as-of", CUT]) == 0
    first = capsys.readouterr().out
    new = row(day(70), NEW, 10.0, settled=LATER)
    broken = {**row(day(71), RANK, 10.0, settled=LATER), "strategy_version": None}
    _cli(monkeypatch, tmp_path, {"es": [*es, new, broken]}, markets=["es"])
    assert cs.main([*argv, "--as-of", CUT]) == 0
    assert capsys.readouterr().out == first
    for included in ([], ["--as-of", LATER]):
        assert cs.main([*argv, *included]) == 2
        assert capsys.readouterr().out.startswith("NO VERDICT: ")


def test_the_functions_a_replay_calls_apply_the_cutoff_before_they_read_a_version():
    broken = {**row(day(71), RANK, 10.0, settled=LATER), "strategy_version": None}
    rows, cut = [*DECISIVE, broken], cs._parse_instant(CUT)
    assert cs.pair(rows, RANK, PERS, as_of=cut) == cs.pair(DECISIVE, RANK, PERS, as_of=cut)
    assert _look(rows, as_of=cut) == _look(DECISIVE, as_of=cut)
    assert cs.confirmatory_look(rows, cal_valid(), as_of=cut) == cs.confirmatory_look(DECISIVE, cal_valid(), as_of=cut)
    undated = [{k: v for k, v in r.items() if k != "settled_at"} for r in DECISIVE]
    assert cs.pair(undated, RANK, PERS, as_of=cut)["n"] == 30        # a row with no time still counts, as before
    for replay in (lambda: cs.pair(rows, RANK, PERS), lambda: _look(rows)):
        with pytest.raises(ValueError, match="strategy_version"):
            replay()


def test_a_version_2_is_its_own_strategy_and_may_be_the_primary(monkeypatch):
    """The primary was read without its version: with a version 2 registered as
    primary, the look would still have compared against version 1."""
    both = ladder(PERS, CLIM) + [row(day(i), PERS, 120.0, version="2") for i in range(60)]
    look = _look(both)
    assert look["primary"] == PERS and look["r1"][f"{PERS}@v2"] == HELD
    monkeypatch.setattr(cs.loop, "STRATEGIES", [{"strategy": PERS, "strategy_version": "2"}])
    assert cs.primary_strategy() == f"{PERS}@v2"
    look = _look(both)
    assert look["primary"] == f"{PERS}@v2" and look["r7"][CLIM] == HELD
    assert set(look["shadows"]) == {PERS, CLIM}


# ---- a version of the list never leaves the panel and comes back ------------------

BEFORE_RATIFICATION = "8b4e47abd5887dde7ce06ef1c54b70d7edb35402"   # the last commit on main before it
_PRINT_PANEL = ("import sys; sys.path.insert(0, sys.argv[1]); from talea import loop; "
                "from talea.markets import MARKETS\n"
                "for m in MARKETS:\n"
                "    for s in loop.STRATEGIES: print(m, s['strategy'], s['strategy_version'])")


def _back_again(history: list[set], listed) -> set:
    """What `listed` holds that was absent at one point of `history` (oldest
    first) and present at a later one, whether or not it was retired again."""
    back, gone = set(), set()
    for then in history:
        back |= gone & then & set(listed)
        gone |= set(listed) - then
    return back


def test_a_name_that_left_and_came_back_is_found():
    a, b, new = ("de", RANK), ("de", WEEK), ("nl", RANK)
    assert _back_again([{a, b}, {b}, {a, b}], {a, b}) == {a}
    assert _back_again([{a, b}, {b}, {a, b}, {b}], {a, b}) == {a}      # and retired again
    assert _back_again([{a, b}, {b}], {a, b}) == set()                 # retired, and still gone
    assert _back_again([{a}, {a, new}], {a}) == set()                  # new, so covered anyway
    assert _back_again([{a}, {a}], {a}) == set()


def test_the_reviewed_set_of_versions_registered_again_is_what_main_shows(tmp_path):
    """Amendment 2, clause 1: "registered" is the commit that adds a version to a
    market's panel. One taken out and added again after the ratification is
    registered after it, yet the list calls it old, so REREGISTERED must name it
    or its comparisons would skip the check. This replays the panel at every
    commit of main since then that touched src/talea. It assumes what is true
    today: one shared panel, loop.STRATEGIES, for every market. A past commit
    that cannot be imported fails here and goes to the operator; it is never
    skipped."""
    root = private_file("PRIVATE-REPO").parent

    def git(*args, **k):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, **k).stdout

    assert git("rev-parse", "--is-shallow-repository", text=True).strip() == "false", (
        "a shallow clone hides commits of main: fetch the whole history")

    def registered(src: Path) -> set:
        out = subprocess.run([sys.executable, "-B", "-c", _PRINT_PANEL, str(src)], check=True,
                             capture_output=True, text=True, cwd=tmp_path).stdout
        return {(m, cs.strategy_id({"strategy": s, "strategy_version": v}))
                for m, s, v in map(str.split, out.splitlines())}
    since = git("log", "--first-parent", "--reverse", "--format=%H", f"{BEFORE_RATIFICATION}..HEAD", "--",
                "src/talea", text=True).split()
    history = []
    for commit in [BEFORE_RATIFICATION, *since]:
        (tmp_path / commit).mkdir()
        subprocess.run(["tar", "-x", "-C", str(tmp_path / commit)], check=True,
                       input=git("archive", commit, "src/talea"))
        history.append(registered(tmp_path / commit / "src"))
    history.append(registered(root / "src"))
    assert history[0] == cs.AT_RATIFICATION
    assert _back_again(history, cs.AT_RATIFICATION) == cs.REREGISTERED, (
        "REREGISTERED must hold exactly what left the panel after the ratification and came back")


# ---- Amendment 2: the executable check --------------------------------------------
# A made-up market on disk: 50 all day, 10 at 02 and 03, 9 at 04 and 05, 100 at 06
# and 07, 9 at 12 and 13, 90 at 20 and 21; the whole day drifts by up to 6. RUNS buys at night and sells in the morning. PAPER
# buys at midday and sells THAT morning: it books about the same, and a battery
# that starts empty sells nothing.

RUNS, PAPER, POOR = ([2, 3], [6, 7]), ([12, 13], [6, 7]), ([0, 1], [20, 21])
PARAMS = {"power_mw": 1.0, "rt_eff": 0.85, "fee_eur_mwh": 0.5}


def tape(i):
    """Day i's 24 prices."""
    return [{2: 10.0, 3: 10.0, 4: 9.0, 5: 9.0, 6: 100.0, 7: 100.0, 12: 9.0, 13: 9.0, 20: 90.0, 21: 90.0}.get(h, 50.0)
            + i % 7 for h in range(24)]


def by_the_clauses(buy, sell, prices, params):
    """Clause 4 written a second time, from the words: an empty battery that
    holds one power-hour per buy, hours in order, buys first on equal hours."""
    stored, money = 0, 0.0
    for h in range(24):
        for _ in range(buy.count(h)):
            if stored < len(buy):
                stored += 1
                money -= (prices[h] + params["fee_eur_mwh"]) * params["power_mw"]
        for _ in range(sell.count(h)):
            if stored:
                stored -= 1
                money += (prices[h] - params["fee_eur_mwh"]) * params["power_mw"] * params["rt_eff"]
    return money


class Disk:
    """Data/<slug>/ as the ledger writes it, for strategies with fixed hours."""
    def __init__(self, tmp_path, slug, plans, days=60, settled=AFTER, tape=tape):
        self.dir, self.prices, self.receipts, self.ledger = tmp_path / slug, {}, [], []
        self.dir.mkdir()
        for i in range(days):
            t, p = day(i), tape(i)
            self.prices.update({f"{t}T{h:02d}": x for h, x in enumerate(p)})
            for name, plan in plans.items():
                name, version = name if isinstance(name, tuple) else (name.partition("@v")[::2])
                buy, sell = plan(i) if callable(plan) else plan
                booked = round(0.85 * sum(p[h] for h in sell) - sum(p[h] for h in buy) - 0.5 * (2 + 1.7), 2)
                key = {"target": t, "strategy": name, "strategy_version": version or "1",
                       "buy_hours": buy, "sell_hours": sell}
                self.receipts.append({**key, "params": dict(PARAMS)})
                self.ledger.append({**key, "buy_prices": [p[h] for h in buy], "sell_prices": [p[h] for h in sell],
                                    "pnl_eur": booked, "oracle_pnl_eur": 200.0, "settled_at": settled})

    def write(self):
        (self.dir / "prices.json").write_text(json.dumps([{"ts": t, "price": x} for t, x in self.prices.items()]))
        for f in ("receipts", "ledger"):
            (self.dir / f"{f}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in getattr(self, f)))

    def cli(self, monkeypatch, capsys, *argv):
        """What the month-end review runs, on this market's files."""
        self.write()
        _cli(monkeypatch, self.dir.parent, {}, markets=[self.dir.name])
        assert cs.main(["--decision-look", *argv]) == 0
        return capsys.readouterr().out

    def look(self, **k):
        self.write()
        book = cs.feasibility_report.DayBook(self.dir, self.ledger)
        return cs.market_look(self.dir.name, self.ledger, cal_valid(), book=book, **k)


def text(look):
    return "\n".join(cs.render_decision(look["market"], look, None))


def test_a_win_on_paper_only_is_withheld_and_a_win_that_runs_decides(tmp_path):
    paper = Disk(tmp_path, "de", {PERS: POOR, NEW: PAPER}).look()
    c = comp(paper, "R1", NEW, PERS)
    assert c["significant"] and not c["decides"] and c["check"]["status"] == "FAIL"
    assert paper["r1"][NEW] == "WITHHELD: executable check failed"
    assert not [w for w in VERDICT_WORDS if w in text(paper)], text(paper)
    assert "withheld for its pooled capture" not in text(paper), "its booked result is known"
    k = c["check"]
    assert c["threshold"] < cs.LOOK_ALPHA and k["total_a"] < 0 < k["total_b"]
    assert (f"executable check: FAIL (n=60, 0W-0T-60L, p_eff=1.000000 vs {c['threshold']:.6f}; "
            f"totals {k['total_a']:.2f} vs {k['total_b']:.2f})") in text(paper)
    runs = Disk(tmp_path, "gb", {PERS: POOR, NEW: RUNS}).look()
    assert runs["r1"][NEW] == "BAR MET" and "executable check: PASS (n=60, 60W-0T-0L" in text(runs)


def test_an_uncovered_result_is_shown_beside_the_decision_and_never_binds(tmp_path):
    disk = Disk(tmp_path, "de", {PERS: POOR, RANK: PAPER})
    look = disk.look()
    assert look["r1"][RANK] == "BAR MET" and comp(look, "R1", RANK, PERS)["check"]["status"] == "FAIL"
    assert "SIGNIFICANT\n       executable result, for information only: FAIL (n=60" in text(look)
    disk.receipts.pop()                                 # and when it cannot be computed
    look = disk.look()
    assert look["r1"][RANK] == "BAR MET"
    assert "for information only: not computed (2027-01-29: 0 receipts for one strategy)" in text(look)


def test_dispatch_agrees_with_a_second_reading_of_the_clauses(tmp_path):
    """Hand-worked in test_feasibility_report.py; here against 300 random days."""
    import random
    rng = random.Random(57)
    for _ in range(300):
        prices = [rng.uniform(-60, 200) for _ in range(24)]
        hours = rng.sample(range(24), 4)
        buy, sell = hours[:2], hours[2:]
        params = {"power_mw": rng.choice([1.0, 0.7]), "rt_eff": rng.choice([0.85, 0.9]), "fee_eur_mwh": 0.5}
        ours = cs.feasibility_report.dispatch(buy, sell, dict(enumerate(prices)), params)[0]
        assert ours == pytest.approx(by_the_clauses(buy, sell, prices, params), abs=1e-9)


# ---- the pass rule's edges, on values handed to it

class Values:
    """A stand-in for DayBook: A's and B's executable P&L, day by day."""
    def __init__(self, a, b):
        self.of = {"a": a, "b": b}

    def executable(self, target, strategy, version):
        return self.of[strategy][int(target)]


def check(a, b, *, rule="R1", threshold=0.05 / 12, cal=None):
    c = {"a": "a", "b": "b", "id_a": ("a", "1"), "id_b": ("b", "1"), "days": [str(i) for i in range(len(a))], "rule": rule, "threshold": threshold}
    return cs.executable_check(c, Values(a, b), cal or cal_valid())


def test_30_executable_non_tied_days_are_needed_whatever_was_booked():
    assert check([1.0] * 30 + [0.0] * 40, [0.0] * 70)["status"] == "PASS"
    short = check([1.0] * 29 + [0.0] * 41, [0.0] * 70)
    assert (short["status"], short["n"], short["ties"]) == ("FAIL", 29, 41)


def test_the_threshold_is_the_comparisons_own_and_is_met_by_an_equal_p():
    a, b = [1.0] * 24 + [0.0] * 6, [0.0] * 24 + [1.0] * 6
    p = cs.sign_test_p(24, 30)
    assert check(a, b, threshold=p)["status"] == "PASS"
    assert check(a, b, threshold=p * (1 - 1e-12))["status"] == "FAIL"
    hard = cal_valid({30: surv(30, {24: 0.5})})         # the frozen table can only harden it
    assert check(a, b, threshold=p, cal=hard)["status"] == "FAIL"


def test_the_total_binds_r1_only_and_is_not_rounded():
    a, b = [1.0] * 40 + [0.0], [0.0] * 40 + [40.0]
    assert check(a, b)["status"] == "PASS"                                # equal totals pass
    b[-1] += 1e-9
    assert check(a, b)["status"] == "FAIL" and check(a, b, rule="R7")["status"] == "PASS"


def test_the_totals_are_summed_exactly():
    """B's total is above A's by 2**-53 + 2**-107, which a running sum loses."""
    a, b = [1.0] * 40 + [-39.0, 0.0, 0.0], [0.0] * 40 + [1.0, 2 ** -53, 2 ** -107]
    k = check(a, b)
    assert (k["wins"], k["losses"], k["ties"], k["status"]) == (40, 1, 2, "FAIL")
    assert check(a, b, rule="R7")["status"] == "PASS"


def test_totals_too_large_to_add_are_not_computed():
    k = check([-1e307] * 40, [-1.1e307] * 40)
    assert (k["status"], k["why"]) == ("NOT COMPUTED", "check not computed (a total is too large)")


def test_a_cent_is_a_win_and_less_than_half_a_cent_is_a_tie():
    k = check([0.01] * 30 + [0.004] * 5, [0.0] * 30 + [0.0] * 5)
    assert (k["wins"], k["ties"], k["status"]) == (30, 5, "PASS")
    k = check([0.006] * 30 + [1.00] * 2, [0.0] * 30 + [1.01] * 2)       # rounded to cents first; a cent less is a loss
    assert (k["wins"], k["ties"], k["losses"]) == (30, 0, 2)


def test_a_booked_nan_is_neither_a_win_nor_a_loss_nor_a_tie():
    """As before Amendment 2: the day is shared and counts for nothing."""
    c = cs.pair([row(day(0), NEW, float("nan")), row(day(0), PERS, 1.0),
                 row(day(1), NEW, 1.0), row(day(1), PERS, 1.0)], NEW, PERS)
    assert (c["wins"], c["ties"], c["losses"], c["shared"]) == (0, 1, 0, 2)


def test_a_day_that_ties_on_paper_can_be_won_on_the_battery(tmp_path):
    """Clause 3: booked ties are in the check's days. On the last ten days both
    book the same to the cent, and only one of the two schedules runs."""
    disk = Disk(tmp_path, "de", {PERS: lambda i: POOR if i < 30 else PAPER,
                                 NEW: lambda i: RUNS if i < 30 else ([4, 5], [6, 7])}, days=40)
    c = comp(disk.look(), "R1", NEW, PERS)
    assert (c["n"], c["ties"]) == (30, 10) and (c["check"]["n"], c["check"]["ties"]) == (40, 0)


def test_the_days_value_is_not_rounded_to_cents(tmp_path):
    """On the last ten days the two schedules' P&L is 148.154 and 148.146: booked,
    both are 148.15; on the battery the first wins by 0.008, a cent under rule A."""
    def tape(i):
        return [{2: 9.996, 3: 10.0, 4: 10.004, 5: 10.0, 6: 100.0, 7: 100.0}.get(h, 50.0) for h in range(24)]
    disk = Disk(tmp_path, "de", {PERS: lambda i: POOR if i < 30 else ([4, 5], [6, 7]), NEW: RUNS}, days=40, tape=tape)
    c = comp(disk.look(), "R1", NEW, PERS)
    assert (c["n"], c["ties"], c["check"]["wins"], c["check"]["ties"]) == (30, 10, 40, 0)
    disk.ledger[-1]["pnl_eur"] = 148.158                # NEW's: 0.004 from the exact value, 0.008 from the booked one
    assert "the booked P&L does not re-derive" in comp(disk.look(), "R1", NEW, PERS)["withheld"]


def test_a_day_on_which_only_one_side_has_a_row_is_not_asked_about(tmp_path):
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: RUNS})
    disk.ledger.pop()                                   # NEW's last row
    c = comp(disk.look(), "R1", NEW, PERS)
    assert (c["shared"], c["check"]["n"], c["decides"]) == (59, 59, True)


def test_a_name_that_looks_like_a_version_keeps_its_own_receipts(tmp_path, monkeypatch, capsys):
    """Codex's case: a strategy NAMED `...weekly@v1` was judged on weekly's
    receipts. And two identities never share one printed name."""
    disk = Disk(tmp_path, "de", {PERS: POOR, WEEK: RUNS, (f"{WEEK}@v1", "1"): PAPER})
    out = disk.cli(monkeypatch, capsys)
    assert "R1 weekly: BAR MET" in out and "R1 weekly@v1@v1: WITHHELD: executable check failed" in out
    ids = [("s", "1"), ("s", "2"), ("s@v2", "1"), ("s@v2", "2"), ("s@v1", "1")]
    assert len({cs.strategy_id({"strategy": n, "strategy_version": v}) for n, v in ids}) == len(ids)
    with pytest.raises(ValueError):
        cs.strategy_id({"strategy": "s", "strategy_version": "2@v1"})


# ---- a covered R1 needs every shared day's oracle (the pooled condition)

NO_ORACLE = "WITHHELD: pooled capture not computed (a shared day has no usable oracle)"


@pytest.mark.parametrize("oracle", [None, float("nan"), float("inf"), "absent"])
@pytest.mark.parametrize("victim", [PERS, NEW])
def test_a_covered_r1_does_not_decide_on_a_shortened_pooled_window(tmp_path, monkeypatch, capsys, oracle, victim):
    """Codex's case: the challenger wins 30 of 31 days, and all 31 on the battery,
    but its booked total is lower; the day that makes it so has no oracle."""
    disk = Disk(tmp_path, "de", {PERS: lambda i: RUNS if i < 30 else PAPER,
                                 NEW: lambda i: ([4, 5], [6, 7]) if i < 30 else POOR}, days=31)
    assert "R1 gbm: sign test met, pooled capture below the primary's: bar not met" in disk.cli(monkeypatch, capsys)
    r = next(r for r in reversed(disk.ledger) if r["strategy"] == victim)
    r.update(oracle_pnl_eur=oracle)
    if oracle == "absent":
        del r["oracle_pnl_eur"]
    out = disk.cli(monkeypatch, capsys)
    assert f"R1 gbm: {NO_ORACLE} (pooled capture n/a vs n/a)" in out and "BAR MET" not in out


NOT_FINITE = "WITHHELD: pooled capture not computed (a pooled total or the capture is not a finite number)"


@pytest.mark.parametrize("name, oracle, pnl", [
    ("both oracles", {PERS: 1e307, NEW: 1e307}, {}), ("the primary's oracle", {PERS: 1e307}, {}),
    ("the shadow's oracle", {NEW: 1e307}, {}), ("the oracles below zero", {PERS: -1e307, NEW: -1e307}, {}),
    ("the capture", {PERS: 1e-320, NEW: 1e-320}, {}), ("no oracle at all to divide by", {PERS: 0.0, NEW: 0.0}, {}),
    ("the shadow's P&L", {}, {NEW: 1e307}), ("the primary's P&L", {}, {PERS: -1e307})])
def test_a_covered_r1_does_not_decide_on_a_pooled_total_that_is_not_finite(tmp_path, name, oracle, pnl):
    """Codex's second case: oracles of 1e307 a day add up to infinity, both
    captures come out as 0.0%, and equal captures meet the bar. A booked P&L of
    that size does not re-derive either; the pooled total is what is said."""
    plans = {PERS: lambda i: RUNS if i < 30 else PAPER, NEW: lambda i: ([4, 5], [6, 7]) if i < 30 else POOR}
    disk = Disk(tmp_path, "de", plans, days=31)
    for r in disk.ledger:
        r["oracle_pnl_eur"] = oracle.get(r["strategy"], r["oracle_pnl_eur"])
        r["pnl_eur"] = pnl.get(r["strategy"], r["pnl_eur"])
    look = disk.look()
    assert look["r1"] == {NEW: NOT_FINITE} and look["r1_booked"] == []
    out = text(look)
    assert f"R1 gbm: {NOT_FINITE} (pooled capture n/a vs n/a)" in out and "BAR MET" not in out
    assert UNKNOWN.replace("other", "gbm", 1) in out.splitlines()


def test_an_uncovered_r1_with_such_a_total_is_as_it_was(tmp_path):
    disk = Disk(tmp_path, "de", {PERS: RUNS, RANK: ([4, 5], [6, 7])}, days=31)
    for r in disk.ledger:
        r["oracle_pnl_eur"] = 1e307
    assert disk.look()["r1"][RANK] == "BAR MET"         # main's behaviour, kept to the letter


def test_two_strategies_never_print_the_same(tmp_path):
    """Also in the list that the operator chooses from. Today's names keep their form."""
    assert [cs.short(n) for n in (PERS, CLIM, RANK, WEEK, NEW, "battery-2h2h-gbm@v2")] == [
        "persistence", "climatology", "rankblend", "weekly", "gbm", "gbm@v2"]
    names = ["weekly", WEEK, "=weekly", "battery-2h2h-=weekly", "battery-2h2h-battery-2h2h-weekly", "battery-2h2h-",
             "battery-2h2h-battery-2h2h-=weekly", "=battery-2h2h-weekly", "battery-2h2h", "week-battery-2h2h-ly", ""]
    assert len({cs.short(n) for n in names}) == len(names) and all(cs.short(n) for n in names)
    out = text(Disk(tmp_path, "it", {PERS: POOR, "gbm": RUNS, NEW: RUNS}).look())
    assert "The operator may choose among: gbm, =gbm." in out or "The operator may choose among: =gbm, gbm." in out
    assert "  R1 gbm: BAR MET" in out and "  R1 =gbm: BAR MET" in out


def test_an_uncovered_r1_keeps_its_pooled_window_as_it_was(tmp_path):
    disk = Disk(tmp_path, "de", {PERS: lambda i: RUNS if i < 30 else PAPER,
                                 RANK: lambda i: ([4, 5], [6, 7]) if i < 30 else POOR}, days=31)
    del disk.ledger[-1]["oracle_pnl_eur"]
    assert disk.look()["r1"][RANK] == "BAR MET"         # main's behaviour, kept to the letter


UNKNOWN = ("  NOTE: other is withheld for its pooled capture, so its booked result is not known. "
           "Look at its row before acting on this look.")


@pytest.mark.parametrize("plans, winners, note", [
    ({}, [], None),
    ({NEW: RUNS}, [NEW], None),                                                  # still promoted, beside the note
    ({NEW: RUNS, "battery-2h2h-third": RUNS}, [NEW, "battery-2h2h-third"],
     "The operator may choose among: gbm, third."),
    ({RANK: RUNS, WEEK: RUNS}, [RANK, WEEK], "The rules do not say which is promoted"),
])
def test_a_shadow_without_an_oracle_is_told_and_leaves_the_others_alone(tmp_path, plans, winners, note):
    """Clauses 1, 7 and 8: only a shadow that MEETS booked R1 counts among several,
    and whether this one does is not known."""
    other = "battery-2h2h-other"
    disk = Disk(tmp_path, "de", {PERS: POOR, **plans, other: RUNS})
    assert "withheld for its pooled capture" not in text(disk.look())
    del disk.ledger[-1]["oracle_pnl_eur"]
    look = disk.look()
    out = text(look)
    assert look["r1"] == {other: NO_ORACLE, **{w: "BAR MET" for w in winners}} and look["r1_booked"] == sorted(winners)
    assert out.splitlines().count(UNKNOWN) == 1
    assert note in out if note else "more than one shadow" not in out


def test_every_shadow_without_an_oracle_is_named(tmp_path):
    other = "battery-2h2h-other"
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: RUNS, other: RUNS})
    del disk.ledger[-1]["oracle_pnl_eur"], disk.ledger[-2]["oracle_pnl_eur"]
    look = disk.look()
    assert look["r1"] == {NEW: NO_ORACLE, other: NO_ORACLE} and look["r1_booked"] == []
    assert [l for l in text(look).splitlines() if "NOTE" in l] == [UNKNOWN.replace("other", "gbm", 1), UNKNOWN]


def test_an_oracle_gap_binds_only_a_covered_r1_and_only_on_a_shared_day(tmp_path):
    disk = Disk(tmp_path, "de", {PERS: RUNS, NEW: RUNS, CLIM: POOR}, days=90)
    for r in disk.ledger[-3:]:
        del r["oracle_pnl_eur"]
    assert disk.look()["r7"][CLIM] == "DOMINATED"       # with NEW's covered R7 as the witness
    disk = Disk(tmp_path, "gb", {PERS: POOR, NEW: RUNS})
    disk.ledger.pop()                                   # NEW has no row on the last day
    del disk.ledger[-1]["oracle_pnl_eur"]               # PERS's row of that day
    assert disk.look()["r1"][NEW] == "BAR MET"


# ---- what cannot be computed

def _swap(row, a, b):
    row[a], row[b] = row[b], row[a]


def _overflow(d):
    """Books a finite P&L; from an empty battery the first sell does not happen,
    and what is left is past the largest float."""
    at = {5: -1e308, 12: -0.6e308, 13: -0.6e308, 14: 1e308}
    d.prices.update({f"2027-01-29T{h:02d}": p for h, p in at.items()})
    hours = {"buy_hours": [12, 13], "sell_hours": [5, 14]}
    d.receipts[-1].update(hours)
    d.ledger[-1].update(hours, buy_prices=[at[12], at[13]], sell_prices=[at[5], at[14]], pnl_eur=1.2e308)


BROKEN = {   # what is done to the made-up market -> the reason
    "receipt missing": (lambda d: d.receipts.pop(), "0 receipts for one strategy"),
    "receipt twice": (lambda d: d.receipts.append(dict(d.receipts[-1])), "2 receipts for one strategy"),
    "ledger row twice": (lambda d: d.ledger.append(dict(d.ledger[-1])), "2 ledger rows for one strategy"),
    "other hours": (lambda d: d.receipts[-1].update(buy_hours=[3, 2]), "the ledger's hours are not the receipt's"),
    "other sell hours": (lambda d: d.receipts[-1].update(sell_hours=[7, 6]), "the ledger's hours are not the receipt's"),
    "hours null": (lambda d: (d.receipts[-1].update(buy_hours=None), d.ledger[-1].update(buy_hours=None)),
                   "the receipt or the ledger row is malformed"),
    "no parameters": (lambda d: d.receipts[-1].pop("params"), "the receipt or the ledger row is malformed"),
    "parameter null": (lambda d: d.receipts[-1]["params"].update(rt_eff=None), "a parameter is not a number"),
    "fee null": (lambda d: d.receipts[-1]["params"].update(fee_eur_mwh=None), "a parameter is not a number"),
    "parameter true": (lambda d: d.receipts[-1]["params"].update(power_mw=True), "a parameter is not a number"),
    "parameter too large for a float": (lambda d: d.receipts[-1]["params"].update(power_mw=10 ** 400), "a parameter is not a number"),
    "parameters whose product is too large": (lambda d: d.receipts[-1]["params"].update(power_mw=10 ** 300, fee_eur_mwh=10 ** 300),
                                              "the receipt or the ledger row is malformed"),
    "result past the largest float": (_overflow, "the result is not a finite number"),
    "price missing": (lambda d: d.prices.pop("2027-01-29T06"), "a chosen hour has no usable stored price"),
    "price not a number": (lambda d: d.prices.update({"2027-01-29T06": "777.77"}), "a chosen hour has no usable stored price"),
    "price NaN": (lambda d: d.prices.update({"2027-01-29T06": float("nan")}), "a chosen hour has no usable stored price"),
    "price revised": (lambda d: d.prices.update({"2027-01-29T06": 777.77}), "the ledger's prices are not the stored ones"),
    "price revised by a hundredth of a cent": (lambda d: d.prices.update({"2027-01-29T06": tape(59)[6] + 0.0001}),
                                               "the ledger's prices are not the stored ones"),
    "price recorded in the other leg": (lambda d: d.ledger[-1]["buy_prices"].append(d.ledger[-1]["sell_prices"].pop(0)),
                                        "the ledger's prices are not the stored ones"),
    "recorded price true": (lambda d: (d.prices.update({"2027-01-29T06": 1.0}), d.ledger[-1]["sell_prices"].__setitem__(0, True)),
                            "the ledger's prices are not the stored ones"),
    "revisions that offset": (lambda d: d.prices.update({"2027-01-29T06": 101.0, "2027-01-29T07": 107.0}),
                              "the ledger's prices are not the stored ones"),
    "prices not recorded": (lambda d: d.ledger[-1].update(sell_prices=[]), "the ledger's prices are not the stored ones"),
    "booked P&L off by a cent": (lambda d: d.ledger[-1].update(pnl_eur=round(d.ledger[-1]["pnl_eur"] + 0.01, 2)),
                                 "the booked P&L does not re-derive"),
}


@pytest.mark.parametrize("what", sorted(BROKEN))
def test_what_cannot_be_trusted_is_not_computed_and_shows_no_price(tmp_path, monkeypatch, capsys, what):
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: RUNS, RANK: RUNS})
    clean = text(disk.look())
    disk.receipts.append(disk.receipts.pop(-2)); disk.ledger.append(disk.ledger.pop(-2))   # NEW's row last
    change, reason = BROKEN[what]
    change(disk)
    look = disk.look()
    said = f"check not computed (2027-01-29: {reason})"
    assert comp(look, "R1", NEW, PERS)["withheld"] == said and look["r1"][NEW] == f"WITHHELD: {said}"
    assert look["r1"][RANK] == "BAR MET"
    _cli(monkeypatch, tmp_path, {}, markets=["de"])
    assert cs.main(["--decision-look"]) == 0
    out = capsys.readouterr().out
    assert said in out and "777.77" not in out
    if "price" not in what:                     # RANK trades the same hours, so a bad price is its too
        rank = [l for l in clean.splitlines() if "R1 rankblend beats persistence" in l]
        assert rank and all(l in out for l in rank)


def test_damage_elsewhere_changes_nothing(tmp_path):
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: RUNS})
    clean = text(disk.look())
    disk.prices.update({"2027-01-29T15": "broken", "2020-01-01T06": None, "nonsense": {}})
    disk.receipts.append({"target": "2027-01-29", "strategy": "another", "strategy_version": None})
    disk.receipts.append({"target": "2030-01-01", "strategy": NEW})
    disk.receipts += [{"strategy": "unrelated"}, {"target": ["2027-01-29"], "strategy": NEW}, "not a row", None]
    disk.prices["2027-01-29T06:00:00+01:00"] = disk.prices.pop("2027-01-29T06")          # an hour, however it is written
    assert text(disk.look()) == clean
    stored = json.loads((disk.dir / "prices.json").read_text())
    (disk.dir / "prices.json").write_text(json.dumps([*stored, "not a price", None]))
    book = cs.feasibility_report.DayBook(disk.dir, disk.ledger)
    assert text(cs.market_look("de", disk.ledger, cal_valid(), book=book)) == clean


def test_a_replay_reads_no_row_settled_after_its_instant(tmp_path, monkeypatch, capsys):
    """Both readers' case: a second row for one of the days, settled later (its
    version may even be invalid), turned the replayed BAR MET into WITHHELD."""
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: RUNS})
    argv = ["--as-of", AFTER]
    first = disk.cli(monkeypatch, capsys, *argv)
    assert "R1 gbm: BAR MET" in first
    later = {**disk.ledger[-1], "settled_at": "2027-03-01T00:00:00+00:00"}
    disk.ledger += [later, {**later, "strategy_version": None}]
    assert disk.cli(monkeypatch, capsys, *argv) == first
    disk.ledger.pop()
    assert "2 ledger rows for one strategy" in disk.cli(monkeypatch, capsys)


@pytest.mark.parametrize("bad", [None, "", " ", 0, False])
def test_a_receipt_with_an_invalid_version_is_not_read_as_v1(tmp_path, bad):
    """The ledger's own invalid versions stop the whole run; a receipt's would
    otherwise stand in for version 1's."""
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: RUNS})
    next(r for r in disk.receipts if r["strategy"] == PERS).update(strategy_version=bad)
    assert disk.look()["r1"] == {
        NEW: f"WITHHELD: check not computed ({disk.receipts[0]['target']}: the receipt or the ledger row is malformed)"}


@pytest.mark.parametrize("damaged", ["{not json", "[" * 100_000, "5"], ids=["not json", "nested too deep", "a number"])
def test_files_that_cannot_be_read_withhold_only_what_is_covered(tmp_path, damaged):
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: RUNS, RANK: RUNS})
    disk.look()
    (disk.dir / "prices.json").write_text(damaged)
    book = cs.feasibility_report.DayBook(disk.dir, disk.ledger)
    look = cs.market_look("de", disk.ledger, cal_valid(), book=book)
    assert look["r1"] == {NEW: "WITHHELD: check not computed (the market's prices or receipts cannot be read)",
                          RANK: "BAR MET"}


# ---- the check inside a look

def test_the_check_reads_the_days_of_the_look_and_no_others(tmp_path):
    """Rows settled before the amendment, or after --as-of, are not checked:
    they are broken here, and nothing notices."""
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: RUNS}, days=40)
    late = "2027-03-01T00:00:00+00:00"
    for r in disk.ledger[:8]:
        r.update(settled_at=BEFORE, sell_prices=[])
    for r in disk.ledger[-4:]:
        r.update(settled_at=late, sell_prices=[])
    as_of = datetime(2027, 2, 1, tzinfo=timezone.utc)
    look = disk.look(as_of=as_of)
    c = comp(look, "R1", NEW, PERS)
    assert c["days"] == [day(i) for i in range(4, 38)] and look["r1"][NEW] == "BAR MET"
    assert comp(disk.look(), "R1", NEW, PERS)["withheld"]        # later, those days are in


def test_a_withheld_comparison_is_looked_at_again_and_can_pass_later(tmp_path):
    """Clause 7: the same comparison, withheld at one look, decides at the next."""
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: lambda i: PAPER if i < 12 else RUNS})
    for r in disk.ledger:
        r["settled_at"] = f"{r['target']}T00:00:00+00:00"
    first = disk.look(as_of=datetime.fromisoformat(f"{day(35)}T12:00:00+00:00"))
    c = comp(first, "R1", NEW, PERS)
    assert c["significant"] and (c["check"]["wins"], c["check"]["losses"]) == (24, 12)
    assert first["r1"][NEW] == "WITHHELD: executable check failed"
    assert disk.look()["r1"][NEW] == "BAR MET"


@pytest.mark.parametrize("plans, victim, want", [
    ({PERS: RUNS, NEW: RUNS, CLIM: POOR}, CLIM, "DOMINATED"),
    ({PERS: RUNS, NEW: PAPER, CLIM: POOR}, CLIM, "WITHHELD: executable check failed"),        # the witness fails
    ({PERS: RUNS, NEW: PAPER, WEEK: RUNS, CLIM: POOR}, CLIM, "DOMINATED"),                    # another one stands
    ({PERS: PAPER, RANK: RUNS, NEW: POOR}, NEW, "WITHHELD: executable check failed"),         # the primary's side fails
])
def test_r7_with_the_check(tmp_path, plans, victim, want):
    assert Disk(tmp_path, "de", plans, days=90).look()["r7"][victim] == want


@pytest.mark.parametrize("a, b, note", [
    (RUNS, RUNS, "The operator may choose among: gbm, other."),
    (PAPER, RUNS, "The operator may choose among: other."),
    (PAPER, PAPER, "None satisfies every applicable check, so none is promoted."),
])
def test_two_booked_winners_and_the_check(tmp_path, a, b, note):
    look = Disk(tmp_path, "de", {PERS: POOR, NEW: a, "battery-2h2h-other": b}).look()
    assert look["r1_booked"] == [NEW, "battery-2h2h-other"] and note in text(look)


def test_the_check_never_moves_the_family(tmp_path):
    plans = {PERS: POOR, NEW: PAPER, RANK: RUNS, WEEK: PAPER}
    disk = Disk(tmp_path, "de", plans)
    on = disk.look()
    off = cs.market_look("de", disk.ledger, cal_valid())
    booked = ("rule", "a", "b", "eligible", "p_eff", "threshold", "significant")
    assert [[c[f] for f in booked] for c in on["comparisons"]] == [[c[f] for f in booked] for c in off["comparisons"]]
    assert on["k"] == off["k"] and {c["check"]["status"] for c in on["comparisons"] if c["check"]} == {"PASS", "FAIL"}


def test_versions_keep_their_own_receipts_in_the_check(tmp_path):
    """Version 1 runs and version 2 sells before it buys: each is judged on its
    own hours, and a version 2 is covered although its version 1 is not."""
    look = Disk(tmp_path, "de", {PERS: POOR, WEEK: RUNS, f"{WEEK}@v2": PAPER}).look()
    assert look["r1"] == {WEEK: "BAR MET", f"{WEEK}@v2": "WITHHELD: executable check failed"}


def test_equal_p_values_are_ordered_by_name(tmp_path):
    """Clause 2: ties in booked p_eff go by ascending (A, B)."""
    look = Disk(tmp_path, "de", {PERS: POOR, f"{WEEK}@v2": RUNS, WEEK: RUNS, NEW: RUNS}).look()
    r1 = sorted((c for c in look["comparisons"] if c["rule"] == "R1"), key=lambda c: c["threshold"])
    assert len({c["p_eff"] for c in r1}) == 1
    assert [c["a"] for c in r1] == sorted([NEW, WEEK, f"{WEEK}@v2"])


def test_between_looks_the_check_is_not_run(tmp_path, monkeypatch, capsys):
    disk = Disk(tmp_path, "de", {PERS: POOR, NEW: PAPER, RANK: RUNS})
    disk.look()
    _cli(monkeypatch, tmp_path, {}, markets=["de"])
    monkeypatch.setattr(cs.feasibility_report.DayBook, "executable", lambda *a: pytest.fail("the check ran"))
    assert cs.main([]) == 0
    assert "executable" not in capsys.readouterr().out
