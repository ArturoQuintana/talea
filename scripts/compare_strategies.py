"""The pre-registered strategy comparison, as amended.

Rules: docs/multiple-comparisons-policy.md — Option C (ratified 2026-08-27),
Amendment 1 (ratified 2026-11-10, in force for data settled after
2026-11-11T03:30:00Z) and Amendment 2 (ratified 2026-12-27). This script only
applies them; it decides nothing the text does not.

What it computes, per market:

- PAIRING. A beats B on a day if A's P&L is higher by at least one cent (deltas
  rounded to cents, |delta| < 0.01 is a tie and is excluded — rule A).
- EXPLORATORY comparisons (everything except the one below). Only days whose
  rows were BOTH settled after the amendment count (clause 6). The family is
  formed per market (clause 1): each "shadow S beats the primary" (rule R1) and
  each comparison rule R7 needs ("the primary beats S", "shadow T beats S"),
  provided it meets its precondition (R1: 30 non-tied days; R7: 30 non-tied and
  60 shared days — clause 7). Holm step-down inside the family at a per-look
  threshold of 0.05/12 (clause 4). A market whose primary does not commit has no
  evaluation (clause 3).
- The ONE CONFIRMATORY comparison: climatology vs persistence in Spain, on
  exactly its first 90 non-tied days since 2026-08-01, at 0.05, decided once
  (clauses 2 and 5). It is never a member of a family.
- p_eff = max(p_iid, p_boot): the iid sign test floored against the frozen
  moving-block-bootstrap table (Data/calibration/sign_bar.json, n = 30..90).
  Beyond the table the plain sign test applies. The file must be byte-identical
  to the one frozen on 2026-08-27 (clause 8) or no verdict is printed.
- AMENDMENT 2 covers an exploratory comparison unless both its versions were
  registered in that market before the ratification (AT_RATIFICATION). A covered
  comparison that is significant on booked P&L decides nothing unless its
  EXECUTABLE CHECK passes: over the same days, on what a battery empty at each
  midnight could have run (feasibility_report.dispatch), at least 30 non-tied
  days, p_eff at or below the comparison's own booked threshold and, for R1, a
  total not below the primary's. A check that fails, or cannot be computed,
  WITHHOLDS that comparison at that look and changes no other. The family, k and
  the thresholds never depend on it. For an uncovered significant comparison the
  same result is printed for information only.

WHAT IT PRINTS. By default: wins, ties and losses and how far each comparison is
from a decision look — no p-value and no verdict, because a comparison is
decided only at a month-end review (clause 4). With --decision-look (the
month-end review and the referee): the family, k, the thresholds, p_eff and the
R1/R7 verdicts.

stdlib only: it READS the frozen calibration; producing it needs
scripts/calibrate_sign_bar.py (numpy/statsmodels/arch), run once.

Run: uv run python scripts/compare_strategies.py                      # counts, all markets
     uv run python scripts/compare_strategies.py --market es
     uv run python scripts/compare_strategies.py --decision-look [--as-of ISO]
     uv run python scripts/compare_strategies.py A B [--market es]    # one pair, counts
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from math import comb, fsum
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import feasibility_report  # noqa: E402
from feasibility_report import is_number, strategy_id, version_of  # noqa: E402
from talea import loop  # noqa: E402
from talea.markets import MARKETS  # noqa: E402

DATA = ROOT / "Data"
CALIBRATION = DATA / "calibration" / "sign_bar.json"
# The file frozen on 2026-08-27 (commit e3e1e14); recorded in the policy,
# Amendment 1 clause 8. A different file means no verdict.
CALIBRATION_SHA256 = "024cca63c588211f5547d81e7d9ae27f2753e9dec4135ec1729b4bb68dd04044"
TIE_EPS = 0.01

PERSISTENCE = "battery-2h2h-persistence"
CLIMATOLOGY = "battery-2h2h-climatology"
# Amendment 1: the ratification instant; a row counts for an exploratory
# comparison only if it was settled AFTER it (clause 6).
AMENDMENT_1_AT = datetime(2026, 11, 11, 3, 30, tzinfo=timezone.utc)
LOOK_ALPHA = 0.05 / 12          # per decision look, before Holm (clause 4)
N_MIN = 30                      # non-tied days (clause 4)
R7_SHARED_MIN = 60              # shared settled days, R7 comparisons only (clause 7)
# The single a-priori comparison (registered 2026-08-01), clauses 2 and 5.
CONFIRMATORY = {"market": "es", "a": CLIMATOLOGY, "b": PERSISTENCE,
                "since": "2026-08-01", "n": 90, "alpha": 0.05}
# Amendment 2, clause 1: the (market, strategy) pairs registered before the
# ratification instant, 2026-12-27T18:46:41Z. A closed list: NEVER add to it. A
# comparison with a side that is not here is covered, so a name nobody listed
# is covered too.
AT_RATIFICATION = frozenset(
    (slug, name) for slug in ("es", "de", "gb", "ercot", "it", "pt", "fr", "jp")
    for name in (PERSISTENCE, CLIMATOLOGY, "battery-2h2h-rankblend", "battery-2h2h-weekly"))
# Those of the list taken off the panel after that instant and registered again
# (reviewed; a test holds it to main's history). Clause 1: they are new.
REREGISTERED: frozenset[tuple[str, str]] = frozenset()
NO_CAPTURE = "pooled capture not computed"
NO_ORACLE = f"{NO_CAPTURE} (a shared day has no usable oracle)"
NOT_FINITE = f"{NO_CAPTURE} (a pooled total or the capture is not a finite number)"


# ---- the statistics -----------------------------------------------------------

def sign_test_p(wins: int, n: int) -> float:
    """One-sided binomial P(X >= wins | n, 0.5) — the iid sign test (p_iid)."""
    return sum(comb(n, i) for i in range(wins, n + 1)) / 2 ** n


def load_calibration() -> dict | None:
    return json.loads(CALIBRATION.read_text()) if CALIBRATION.exists() else None


def calibration_problem() -> str | None:
    """Why the calibration cannot be used for a verdict, or None if it can.
    Clause 8: it must be the file frozen on 2026-08-27, byte for byte."""
    if not CALIBRATION.exists():
        return f"{CALIBRATION.name} is missing"
    digest = hashlib.sha256(CALIBRATION.read_bytes()).hexdigest()
    if digest != CALIBRATION_SHA256:
        return (f"{CALIBRATION.name} is not the frozen file (sha256 {digest[:12]}…, "
                f"expected {CALIBRATION_SHA256[:12]}…)")
    if not (load_calibration() or {}).get("valid"):
        return (f"{CALIBRATION.name} is marked not valid; the amendment does not say "
                f"what the per-look threshold is in the fallback regime")
    return None


def p_effective(cal: dict | None, wins: int, n: int) -> tuple[float, str]:
    """p_eff = max(p_iid, p_boot): the frozen bootstrap can only harden the bar.
    Where the table has no row for n (it covers 30..90) the plain sign test
    applies, as the amendment states."""
    p_iid = sign_test_p(wins, n)
    table = ((cal or {}).get("survival") or {}).get(str(n))
    if table is not None and 0 <= wins < len(table):
        p_boot = table[wins]
        return max(p_iid, p_boot), ("p_boot" if p_boot >= p_iid else "p_iid-floor")
    return p_iid, "p_iid, no table row"


# ---- rows and pairing ---------------------------------------------------------

def settled_at(row: dict) -> datetime | None:
    ts = row.get("settled_at")
    if not ts:
        return None
    d = datetime.fromisoformat(ts)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _until(rows: list[dict], as_of: datetime | None) -> list[dict]:
    """The rows not settled later than `as_of`. A replay applies this before it
    reads anything else, so no later row can stop it or add a line to it."""
    return rows if as_of is None else [r for r in rows if (settled_at(r) or as_of) <= as_of]


def _counts(row: dict, after: datetime | None, as_of: datetime | None) -> bool:
    """Does this settled row count? `after`: settled strictly later than this
    (a row with no settlement time cannot show that, so it does not count).
    `as_of`: not settled later than this (reproduces an earlier look)."""
    if "pnl_eur" not in row:
        return False
    t = settled_at(row)
    if after is not None and (t is None or t <= after):
        return False
    return not (as_of is not None and t is not None and t > as_of)


def day_result(a: float, b: float) -> tuple[float, int | None]:
    """(the day's delta in cents, 1 if A wins, -1 if B wins, 0 for a tie, None if
    a P&L is NaN): rule A, the same for booked and executable P&L."""
    delta = round(a - b, 2)
    return delta, None if delta != delta else (delta >= TIE_EPS) - (delta <= -TIE_EPS)


def pair(rows: list[dict], a: str, b: str, *, after: datetime | None = None,
         as_of: datetime | None = None, since_target: str | None = None,
         first_n: int | None = None) -> dict:
    """A vs B over the days on which BOTH have a row that counts. `first_n`
    stops at the first_n-th non-tied day (the confirmatory terminal look)."""
    by_day: dict[str, dict[str, dict]] = {}
    ids: dict[str, tuple[str, str]] = {}                # printed name -> (strategy, version)
    for r in _until(rows, as_of):
        s = strategy_id(r)
        if s in (a, b) and _counts(r, after, as_of) \
                and not (since_target and r["target"] < since_target):
            by_day.setdefault(r["target"], {})[s] = r
            ids[s] = (r["strategy"], version_of(r))
    wins = losses = ties = no_oracle = 0
    total = pnl_a = pnl_b = oracle_a = oracle_b = 0.0
    days: list[str] = []
    for day in sorted(by_day):
        v = by_day[day]
        if a not in v or b not in v:
            continue
        delta, sign = day_result(v[a]["pnl_eur"], v[b]["pnl_eur"])
        wins += sign == 1
        losses += sign == -1
        ties += sign == 0
        total += delta
        days.append(day)
        oa, ob = v[a].get("oracle_pnl_eur"), v[b].get("oracle_pnl_eur")
        no_oracle += not (is_number(oa) and is_number(ob))
        if oa is not None and ob is not None:      # pooled capture: clause 7
            pnl_a += v[a]["pnl_eur"]; oracle_a += oa
            pnl_b += v[b]["pnl_eur"]; oracle_b += ob
        if first_n is not None and wins + losses >= first_n:
            break
    return {"a": a, "b": b, "shared": len(days), "days": days, "wins": wins, "losses": losses,
            "ties": ties, "n": wins + losses, "total": total, "no_oracle": no_oracle,
            "pooled": (pnl_a, oracle_a, pnl_b, oracle_b), "id_a": ids.get(a), "id_b": ids.get(b), "first_day": days[0] if days else None,
            "last_day": days[-1] if days else None,
            "pooled_capture_a": pnl_a / oracle_a if oracle_a else None,
            "pooled_capture_b": pnl_b / oracle_b if oracle_b else None}


# ---- a market's look ----------------------------------------------------------

def primary_strategy() -> str:
    """Clause 7: the strategy registered as primary at the time of the look."""
    return strategy_id(loop.STRATEGIES[0])


def is_confirmatory(slug: str, a: str, b: str) -> bool:
    return (slug, a, b) == (CONFIRMATORY["market"], CONFIRMATORY["a"], CONFIRMATORY["b"])


def is_covered(slug: str, a: str, b: str) -> bool:
    """Amendment 2, clause 1: at least one side was registered in this market
    after the ratification."""
    return not {(slug, a), (slug, b)} <= AT_RATIFICATION - REREGISTERED


def executable_check(c: dict, book: feasibility_report.DayBook, cal: dict | None) -> dict:
    """Amendment 2, clauses 3 to 5, for one comparison that is significant on
    booked P&L: the same days, ties included, at its own booked threshold."""
    try:
        a, b = ([book.executable(day, *c[side]) for day in c["days"]] for side in ("id_a", "id_b"))
        total_a, total_b = fsum(a), fsum(b)
    except feasibility_report.CannotCheck as exc:
        return {"status": "NOT COMPUTED", "why": f"check not computed ({exc})"}
    except OverflowError:
        return {"status": "NOT COMPUTED", "why": "check not computed (a total is too large)"}
    signs = [day_result(x, y)[1] for x, y in zip(a, b)]
    wins, losses = signs.count(1), signs.count(-1)
    n = wins + losses
    p_eff, _ = p_effective(cal, wins, n)
    passed = (n >= N_MIN and p_eff <= c["threshold"]
              and (c["rule"] != "R1" or total_a >= total_b))
    return {"status": "PASS" if passed else "FAIL", "why": "executable check failed",
            "wins": wins, "losses": losses, "ties": signs.count(0), "n": n, "p_eff": p_eff,
            "total_a": total_a, "total_b": total_b}


def market_look(slug: str, rows: list[dict], cal: dict | None, *,
                as_of: datetime | None = None, primary: str | None = None,
                book: feasibility_report.DayBook | None = None) -> dict:
    """Everything the amendments say about one market's exploratory comparisons:
    the comparisons, which are in the family, the Holm thresholds, and what
    R1 and R7 conclude. `significant` is the booked result; `decides` is the
    only thing a conclusion may rest on (Amendment 2, clauses 5 to 8). Without
    `book` no executable check is run, so a covered comparison is withheld. A caller
    that is not a decision look must show only the counts (see the module
    docstring)."""
    primary, rows = primary or primary_strategy(), _until(rows, as_of)
    names = sorted({strategy_id(r) for r in rows if "pnl_eur" in r})
    shadows = [s for s in names if s != primary]
    out = {"market": slug, "primary": primary, "shadows": shadows,
           "comparisons": [], "k": 0, "r1": {}, "r1_booked": [], "r7": {},
           "evaluated": primary in names}
    if not out["evaluated"]:         # clause 3: the primary does not commit here
        return out

    specs = []
    for s in shadows:
        specs.append(("R1", s, primary))
        specs.append(("R7", primary, s))
        specs += [("R7", t, s) for t in shadows if t != s]
    comps = []
    for rule, a, b in specs:
        c = {**pair(rows, a, b, after=AMENDMENT_1_AT, as_of=as_of), "rule": rule,
             "confirmatory": is_confirmatory(slug, a, b), "significant": False,
             "covered": is_covered(slug, a, b), "check": None, "withheld": None, "decides": False,
             "p_eff": None, "p_kind": None, "threshold": None}
        c["eligible"] = (not c["confirmatory"] and c["n"] >= N_MIN
                         and (rule == "R1" or c["shared"] >= R7_SHARED_MIN))
        if c["eligible"]:
            c["p_eff"], c["p_kind"] = p_effective(cal, c["wins"], c["n"])
        comps.append(c)

    # Holm step-down inside this market's family, at the per-look threshold.
    family = sorted((c for c in comps if c["eligible"]),
                    key=lambda c: (c["p_eff"], c["a"], c["b"]))
    k, stopped = len(family), False
    for j, c in enumerate(family):
        c["threshold"] = LOOK_ALPHA / (k - j)
        if not stopped and c["p_eff"] <= c["threshold"]:
            c["significant"] = True
        else:
            stopped = True
    for c in family:                 # after the family, which the check never changes
        if c["significant"]:
            c["check"] = (executable_check(c, book, cal) if book else
                          {"status": "NOT COMPUTED", "why": "check not computed (not run here)"})
            figures = (*c["pooled"], c["pooled_capture_a"], c["pooled_capture_b"])
            if c["covered"] and c["rule"] == "R1" and (c["no_oracle"] or not all(map(is_number, figures))):
                c["withheld"] = NO_ORACLE if c["no_oracle"] else NOT_FINITE    # the pooled condition, over every day
                c["pooled_capture_a"] = c["pooled_capture_b"] = None
            elif c["covered"] and c["check"]["status"] != "PASS":
                c["withheld"] = c["check"]["why"]
        c["decides"] = c["significant"] and c["withheld"] is None
    out["comparisons"], out["k"] = comps, k

    def find(rule, a, b):
        return next(c for c in comps if (c["rule"], c["a"], c["b"]) == (rule, a, b))

    for s in shadows:
        r1 = find("R1", s, primary)
        if r1["confirmatory"]:
            out["r1"][s] = "decided by the confirmatory comparison, not here"
        elif not r1["eligible"]:
            out["r1"][s] = f"not at its precondition ({r1['n']} of {N_MIN} non-tied days)"
        elif not r1["significant"]:
            out["r1"][s] = "sign test not met"
        elif r1["withheld"] in (NO_ORACLE, NOT_FINITE):      # whether it meets booked R1 is not known
            out["r1"][s] = f"WITHHELD: {r1['withheld']}"
        elif (r1["pooled_capture_a"] is not None and r1["pooled_capture_b"] is not None
              and r1["pooled_capture_a"] >= r1["pooled_capture_b"]):
            out["r1_booked"].append(s)
            out["r1"][s] = "BAR MET" if r1["decides"] else f"WITHHELD: {r1['withheld']}"
        else:
            out["r1"][s] = "sign test met, pooled capture below the primary's: bar not met"

        vs_primary = find("R7", primary, s)
        vs_shadows = [find("R7", t, s) for t in shadows if t != s]
        if vs_primary["decides"] and any(c["decides"] for c in vs_shadows):
            out["r7"][s] = "DOMINATED"
        elif vs_primary["significant"] and any(c["significant"] for c in vs_shadows):
            held = [c for c in [vs_primary, *vs_shadows] if c["withheld"]]
            out["r7"][s] = f"WITHHELD: {held[0]['withheld']}"
        elif not vs_primary["eligible"]:
            out["r7"][s] = (f"not at its precondition ({vs_primary['shared']} of "
                            f"{R7_SHARED_MIN} shared days, {vs_primary['n']} of {N_MIN} non-tied)")
        else:
            out["r7"][s] = "not dominated"
    return out


def confirmatory_look(rows: list[dict], cal: dict | None, *,
                      as_of: datetime | None = None) -> dict:
    """Clause 5: decided once, on exactly the first 90 non-tied shared days
    since 2026-08-01, at 0.05 with p_eff. Before the 90th day there is no
    verdict; after it the verdict never changes, whatever is settled later."""
    c = CONFIRMATORY
    so_far = pair(rows, c["a"], c["b"], as_of=as_of, since_target=c["since"])
    out = {**so_far, "reached": so_far["n"] >= c["n"], "target_n": c["n"],
           "alpha": c["alpha"], "p_eff": None, "p_kind": None, "met": None}
    if out["reached"]:
        first = pair(rows, c["a"], c["b"], as_of=as_of, since_target=c["since"],
                     first_n=c["n"])
        p_eff, kind = p_effective(cal, first["wins"], first["n"])
        out.update({**first, "reached": True, "p_eff": p_eff, "p_kind": kind,
                    "met": p_eff < c["alpha"], "days_so_far": so_far["n"]})
    return out


# ---- printing -----------------------------------------------------------------

def short(name: str) -> str:
    """The name without the panel's prefix. Any other name is printed whole after
    a "=", which no shortened name begins with, so no two print the same."""
    rest = name.removeprefix("battery-2h2h-")
    return f"={name}" if rest == name or rest[:1] in ("", "=") else rest


def _wtl(c: dict) -> str:
    return f"{c['wins']}W-{c['ties']}T-{c['losses']}L"


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def render_counts(slug: str, look: dict, conf: dict | None) -> list[str]:
    """Between decision looks: counts and distance to a look. No p, no verdict."""
    lines = [f"{slug.upper()}  primary: {short(look['primary'])}"]
    if not look["evaluated"]:
        return lines + ["  the primary does not commit in this market: no R1 or R7 "
                        "evaluation until it does (Amendment 1, clause 3)"]
    for c in look["comparisons"]:
        if c["rule"] != "R1":
            continue
        if c["confirmatory"] and conf is not None:
            lines.append(
                f"  {short(c['a']):12} vs primary  confirmatory, since "
                f"{CONFIRMATORY['since']}: {_wtl(conf)} — {min(conf['n'], conf['target_n'])} "
                f"of {conf['target_n']} non-tied days toward its one terminal look")
        else:
            lines.append(
                f"  {short(c['a']):12} vs primary  since the amendment: {_wtl(c)} — "
                f"{c['n']} of {N_MIN} non-tied days toward a decision look")
    return lines


def _render_check(c: dict) -> str:
    """The executable result beside a booked one. It binds a covered comparison
    and is information for any other (Amendment 2, clause 1)."""
    k = c["check"]
    head = "executable check" if c["covered"] else "executable result, for information only"
    if k["status"] == "NOT COMPUTED":
        return f"{head}: {k['why'].removeprefix('check ')}"
    return (f"{head}: {k['status']} (n={k['n']}, {_wtl(k)}, p_eff={k['p_eff']:.6f} vs "
            f"{c['threshold']:.6f}; totals {k['total_a']:.2f} vs {k['total_b']:.2f})")


def render_decision(slug: str, look: dict, conf: dict | None) -> list[str]:
    """At a month-end review: the family, k, thresholds, p_eff and verdicts."""
    lines = [f"{slug.upper()}  primary: {short(look['primary'])}"]
    if not look["evaluated"]:
        return lines + ["  the primary does not commit in this market: no R1 or R7 "
                        "evaluation (Amendment 1, clause 3)"] + (
            [_render_confirmatory(conf)] if conf is not None else [])
    family = sorted((c for c in look["comparisons"] if c["eligible"]),
                    key=lambda c: (c["p_eff"], c["a"], c["b"]))
    lines.append(f"  family: k = {look['k']}" + ("" if family else
                 " — no comparison meets its precondition, so nothing is decided"))
    for j, c in enumerate(family, 1):
        lines.append(
            f"    {j}. {c['rule']} {short(c['a'])} beats {short(c['b'])}: n={c['n']} "
            f"({_wtl(c)}, {c['shared']} shared, {c['first_day']}..{c['last_day']}) "
            f"p_eff={c['p_eff']:.6f} ({c['p_kind']}) vs {c['threshold']:.6f} -> "
            + (f"WITHHELD: {c['withheld']}" if c["withheld"] else
               "SIGNIFICANT" if c["decides"] else "not significant"))
        if c["check"]:
            lines.append("       " + _render_check(c))
    waiting = [c for c in look["comparisons"] if not c["eligible"] and not c["confirmatory"]]
    if waiting:
        lines.append("  not in the family (precondition not met; counts only):")
        lines += [f"    {c['rule']} {short(c['a'])} beats {short(c['b'])}: {_wtl(c)}, "
                  f"{c['n']} non-tied, {c['shared']} shared" for c in waiting]
    for s in look["shadows"]:
        r1 = next(c for c in look["comparisons"]
                  if (c["rule"], c["a"]) == ("R1", s))
        cap = (f" (pooled capture {_pct(r1['pooled_capture_a'])} vs "
               f"{_pct(r1['pooled_capture_b'])})" if r1["significant"] else "")
        lines.append(f"  R1 {short(s)}: {look['r1'][s]}{cap}")
        lines.append(f"  R7 {short(s)}: {look['r7'][s]}")
    lines += [f"  NOTE: {short(s)} is withheld for its pooled capture, so its booked result is not known. "
              "Look at its row before acting on this look."
              for s in look["shadows"] if look["r1"][s].startswith(f"WITHHELD: {NO_CAPTURE}")]
    if len(look["r1_booked"]) > 1 and not any(
            is_covered(slug, s, look["primary"]) for s in look["r1_booked"]):
        lines.append("  NOTE: more than one shadow meets R1 at this look. The rules do "
                     "not say which is promoted — that is the operator's decision.")
    elif len(look["r1_booked"]) > 1:     # booked, so a withheld one counts here
        may = [short(s) for s in look["r1_booked"] if look["r1"][s] == "BAR MET"]
        lines.append("  NOTE: more than one shadow meets R1 on booked P&L at this look, so none "
                     "is promoted automatically (Amendment 2, clause 7). "
                     + (f"The operator may choose among: {', '.join(may)}." if may else
                        "None satisfies every applicable check, so none is promoted."))
    if conf is not None:
        lines.append(_render_confirmatory(conf))
    return lines


def _render_confirmatory(conf: dict) -> str:
    head = (f"  confirmatory (clause 5) {short(CONFIRMATORY['a'])} beats "
            f"{short(CONFIRMATORY['b'])}, since {CONFIRMATORY['since']}: ")
    if not conf["reached"]:
        return head + (f"{conf['n']} of {conf['target_n']} non-tied days ({_wtl(conf)}) — "
                       f"not at its terminal look; no verdict")
    return head + (
        f"first {conf['target_n']} non-tied days ({conf['first_day']}..{conf['last_day']}, "
        f"{_wtl(conf)}, {conf['shared']} shared) p_eff={conf['p_eff']:.6f} "
        f"({conf['p_kind']}) vs {conf['alpha']} -> "
        f"{'BAR MET' if conf['met'] else 'BAR NOT MET'} — final; pooled capture "
        f"{_pct(conf['pooled_capture_a'])} vs {_pct(conf['pooled_capture_b'])}")


# ---- CLI ----------------------------------------------------------------------

def load_rows(slug: str) -> list[dict] | None:
    path = DATA / slug / "ledger.jsonl"
    if not path.exists():
        return None
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _parse_instant(text: str) -> datetime:
    d = datetime.fromisoformat(text)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("pair", nargs="*", metavar="STRATEGY",
                    help="two strategy names: show that one pair's counts")
    ap.add_argument("--market", help="one market slug (default: all)")
    ap.add_argument("--decision-look", action="store_true",
                    help="a month-end review: print p_eff, thresholds and verdicts")
    ap.add_argument("--as-of", type=_parse_instant, default=None,
                    help="ignore rows settled after this instant (reproduce a look)")
    ap.add_argument("--panel", action="store_true", help=argparse.SUPPRESS)  # old name
    a = ap.parse_args(sys.argv[1:] if argv is None else argv)
    if len(a.pair) not in (0, 2) or (a.market and a.market not in MARKETS):
        ap.error("give two strategy names or none; --market must be a registered slug")

    slugs = [a.market or CONFIRMATORY["market"]] if a.pair else [a.market] if a.market else list(MARKETS)
    ledgers = {slug: load_rows(slug) for slug in slugs}
    try:                                 # before anything is shown
        for row in (r for rows in ledgers.values() for r in _until(rows or [], a.as_of)):
            strategy_id(row)
    except ValueError as exc:
        print(f"NO VERDICT: {exc}. Stop and tell the operator.")
        return 2

    if a.pair:
        slug, = slugs
        rows = ledgers[slug] or []
        ever = pair(rows, *a.pair, as_of=a.as_of)
        since = pair(rows, *a.pair, after=AMENDMENT_1_AT, as_of=a.as_of)
        if not ever["shared"]:
            print(f"no shared settled days between {a.pair[0]} and {a.pair[1]} in {slug}")
            return 1
        print(f"{slug.upper()}  {a.pair[0]} vs {a.pair[1]}")
        print(f"  all settled days: {ever['shared']} shared, {_wtl(ever)}, total delta "
              f"{ever['total']:+.2f}")
        print(f"  since the amendment ({AMENDMENT_1_AT:%Y-%m-%dT%H:%MZ}): "
              f"{since['shared']} shared, {_wtl(since)}")
        print("  counts only: a comparison is decided at a month-end review "
              "(Amendment 1, clause 4)")
        return 0

    cal = load_calibration()
    if a.decision_look:
        problem = calibration_problem()
        if problem:
            print(f"NO VERDICT: {problem}. Stop and tell the operator.")
            return 2
        print("DECISION LOOK — valid only at a month-end review (Amendment 1, clause 4)")
        print(f"calibration: {CALIBRATION.name} is the frozen file "
              f"(sha256 {CALIBRATION_SHA256[:12]}…)")
        print(f"exploratory: rows settled after {AMENDMENT_1_AT:%Y-%m-%dT%H:%MZ}; "
              f"per-look threshold 0.05/12 = {LOOK_ALPHA:.6f} before Holm; "
              f"n >= {N_MIN} (R7: also >= {R7_SHARED_MIN} shared days)")
    else:
        print("Strategy comparisons — counts only. A comparison is decided at a "
              "month-end review (Amendment 1, clause 4).")
    seen: list[datetime] = []
    for slug, rows in ledgers.items():
        if rows is None:
            print(f"{slug.upper()}  no ledger in this checkout")
            continue
        seen += [t for t in map(settled_at, rows)
                 if t and (a.as_of is None or t <= a.as_of)]
        counted = [r for r in rows if _counts(r, AMENDMENT_1_AT, a.as_of)]
        book = feasibility_report.DayBook(DATA / slug, counted) if a.decision_look else None
        look = market_look(slug, rows, cal, as_of=a.as_of, book=book)
        conf = (confirmatory_look(rows, cal, as_of=a.as_of)
                if slug == CONFIRMATORY["market"] else None)
        render = render_decision if a.decision_look else render_counts
        print("\n".join(render(slug, look, conf)))
    if seen:
        print(f"data: latest settled row {max(seen).isoformat()} — to reproduce this "
              f"output later, add: --as-of {max(seen).isoformat()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
