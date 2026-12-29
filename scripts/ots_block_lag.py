#!/usr/bin/env python3
"""When was each receipt's Bitcoin block mined — before its prices published?

VERIFY.md's strong check says an OpenTimestamps proof shows a manifest "existed
at time X". X is the time of the Bitcoin block the proof ends in, and that block
is mined some time AFTER the stamp is submitted. A red-team review (2026-10-01,
finding WEAK 3a) pointed out that nobody had measured the gap, so nobody knew
whether X fell before or after the publication the receipt is meant to predate.
This script measures it from the audit files alone, per receipt:

  1. receipts.jsonl is append-only, so every manifest's `sha256(receipts.jsonl)`
     equals the hash of some line-prefix of today's file. That tells which
     receipts each manifest covers.
  2. Each upgraded proof names the Bitcoin block(s) it ends in; the height is
     read straight from the `.ots` file (no OpenTimestamps client needed).
  3. A receipt's anchor is the EARLIEST block among the manifests covering it.
     The block's time comes from a public block explorer.
  4. That time is compared with the reference instant for the receipt's target
     day: the market's nominal publication time (table REFERENCE below).

Receipts committed BEFORE a market's first manifest are counted apart: stamping
did not exist yet, so their only anchor is that first manifest, mined after
their prices published. That tier is disclosed in VERIFY.md section 1 (a
timestamp cannot be backdated) and is not a finding here.

What the figures do and do not show. Block times are set by miners and are only
loosely bound to real time (consensus tolerates about two hours ahead), and the
publication times are nominal. A margin of hours is solid; a margin of minutes
is not, either way. The script checks nothing cryptographic: `ots verify`
against a Bitcoin node is still the proof. It needs network access to a public
explorer. An answer counts only if it is well formed, is about the block asked
for, and gives a time from its proofs' last stamp day on and not in the future; a
false time inside those bounds is not noticed. A day whose block's time could
not be had is NOT MEASURED (exit 2), never "clean"; so is a whole market with a
file that cannot be read, where a late day shows only after the repair. The
script tells a late or stuck anchor in the files as they were committed. It is no
integrity check of Data/: that is verify_ledger.py and audit_ots_manifests.py.

Run: uv run python scripts/ots_block_lag.py            (all public markets)
     uv run python scripts/ots_block_lag.py --market de --rows
Exit 0 = no receipt is anchored at or after its reference instant, other than
the disclosed dates (DISCLOSED_LATE, listed in VERIFY.md section 1), and every
proof names its block by the 8th calendar day after its stamp (the weekly run
upgrades it within 7); exit 1 = one of the two is not so (printed), whatever
else could not be measured; exit 2 = no such finding, and something was not
measured (printed).

Stdlib-only, like verify_ledger.py.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import re
import signal
import statistics
import sys
import time as _time
import urllib.error
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

DATA_DIR = Path(__file__).resolve().parents[1] / "Data"
# Two independent public explorers with the same (Esplora) API. The second is
# used when the first refuses or is unreachable.
EXPLORERS = ("https://blockstream.info/api", "https://mempool.space/api")

# OpenTimestamps' tag for a Bitcoin block-header attestation; it is followed by
# the payload length and the block height, both as LEB128 varints.
BITCOIN_TAG = bytes.fromhex("0588960d73d71901")
# How a proof file begins: OpenTimestamps' magic, version 1, a sha256 digest (32 bytes follow).
HEADER = bytes.fromhex("004f70656e54696d657374616d7073000050726f6f6600bf89e2e884e892940108")

# The instant a receipt for target day T must predate, per market:
# (timezone, days before T, local time, what it is). GB's feed is not an
# auction (VERIFY.md): its first price for T is the first half hour of T itself.
REFERENCE = {
    "es": ("Europe/Madrid", 1, time(13, 15), "day-ahead publication, ~13:15 Madrid"),
    "de": ("Europe/Berlin", 1, time(12, 40), "day-ahead publication, ~12:40 Berlin"),
    "ercot": ("America/Chicago", 1, time(13, 30), "DAM publication, ~13:30 Chicago"),
    "gb": ("Europe/London", 0, time(0, 0), "start of the target day, London"),
}

# Receipts whose earliest block is at or after the reference instant, each
# disclosed in VERIFY.md section 1. (market, target day). The set is closed:
# a new one is a finding to disclose, not a line to add here quietly.
DISCLOSED_LATE = frozenset({
    ("es", "2026-08-09"),   # first day of ES stamping; proof submitted late that day
    ("de", "2026-08-28"),   # first day of DE stamping
    ("de", "2026-10-11"),   # block mined minutes after the nominal 12:40 Berlin
    ("de", "2026-11-25"),   # stamped 10:00 UTC, anchored in the block of 12:14, the eighth after the stamp
    ("de", "2026-12-18"),   # stamped 10:00 UTC, anchored in the block of 13:14, the tenth after the stamp
    ("es", "2026-12-18"),   # stamped 10:01 UTC, the same block
})


# What a file that is missing, unreadable or malformed raises; caught while reading only.
UNREADABLE = (OSError, ValueError, LookupError, TypeError, OverflowError, RecursionError)


class Unmatched(LookupError):
    """A manifest whose hash is of no beginning of receipts.jsonl; its text may be printed."""


STUCK_DAYS = 8          # a proof with no block this many calendar days after its stamp is a finding
BUDGET_S = 480          # for all the questions together; the daily job's step ends at 600
ANSWER_S = 20           # for one answer, however slowly it comes
ANSWER_BYTES = 65536    # an answer is a hash or one block's header, about 1 kB
SLACK_S = 2 * 3600      # a miner's clock may be this far ahead, and a day begins so much earlier in Madrid


class Row(NamedTuple):
    target: str
    committed: datetime
    height: int
    block: datetime
    reference: datetime

    @property
    def lag_min(self) -> float:          # commit -> block
        return (self.block - self.committed).total_seconds() / 60

    @property
    def margin_min(self) -> float:       # block -> reference; negative = late
        return (self.reference - self.block).total_seconds() / 60


# --- pure ---------------------------------------------------------------------

def _varuint(buf: bytes, i: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = buf[i]
        value |= (byte & 0x7F) << shift
        i += 1
        if not byte & 0x80:
            return value, i
        shift += 7


def block_heights(proof: bytes) -> list[int]:
    """Bitcoin block heights attested in an .ots proof; [] while it is pending.
    The whole structure is walked: a file cut off anywhere is an error. What a
    pending attestation says is not looked at."""
    if not proof.startswith(HEADER):
        raise ValueError
    heights, i, branches = [], len(HEADER) + 32, 1
    while branches:
        tag, i = proof[i], i + 1
        if tag == 0xff and proof[i] != 0xff:                # a fork: one branch more
            branches += 1
        elif tag == 0x00:                                   # an attestation ends its branch
            branches -= 1
            size, start = _varuint(proof, i + 8)
            if proof[i:i + 8] == BITCOIN_TAG:
                height, end = _varuint(proof, start)
                if end != start + size:                     # the height is the whole payload
                    raise ValueError
                heights.append(height)
            i = start + size
        elif tag in (0xf0, 0xf1):                           # append, prepend: with bytes of their own
            size, start = _varuint(proof, i)
            i = start + size
        elif tag not in (0x02, 0x03, 0x08, 0x67, 0xf2, 0xf3):       # the hashes, reverse, hexlify
            raise ValueError
    if i != len(proof):
        raise ValueError
    return sorted(heights)


def prefix_hashes(receipts: bytes) -> dict[str, int]:
    """sha256 of every whole-line prefix of receipts.jsonl -> its line count."""
    out, h, n = {}, hashlib.sha256(), 0
    for line in receipts.splitlines(keepends=True):
        h.update(line)
        n += 1
        out[h.copy().hexdigest()] = n
    return out


def manifest_receipts_hash(text: str) -> str | None:
    m = re.search(r"sha256\(receipts\.jsonl\)=([0-9a-f]{64})", text)
    return m.group(1) if m else None


def reference_instant(slug: str, target: str) -> datetime:
    tz, days_before, at, _ = REFERENCE[slug]
    day = date.fromisoformat(target) - timedelta(days=days_before)
    return datetime.combine(day, at, ZoneInfo(tz)).astimezone(timezone.utc)


class Measurement(NamedTuple):
    rows: list[Row]          # one per target day committed since stamping began
    unanchored: int          # receipts no upgraded proof covers yet
    pending: int             # proofs still waiting for their Bitcoin block
    pre_stamping: int        # receipts committed before the first manifest
    missing: dict[str, str]  # target day -> why a block's time was not had
    first_stamp: date | None


class Market(NamedTuple):
    """A market's files, read whole and parsed: judging opens and parses nothing."""
    receipts: list[tuple[str, datetime, datetime]]      # (target, committed, reference instant)
    earliest: dict[int, int]                            # line number -> earliest attested height
    pending: int
    first_stamp: date | None


def first_stamp_day(ots_dir: Path) -> date | None:
    """The day of the market's first manifest (files are named <date>[-n].txt)."""
    days = [date.fromisoformat(m.name[:10]) for m in ots_dir.glob("*.txt")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}(-\d+)?\.txt", m.name)]
    return min(days) if days else None


def stamp_day(proof_name: str) -> date:
    """UNREADABLE for a name that is not <a real date>[-n].txt.ots."""
    return date.fromisoformat(re.fullmatch(r"([0-9-]{10})(-[0-9]+)?\.txt\.ots", proof_name)[1])


def read_proofs(ots_dir: Path) -> tuple[dict[str, list[int]], list[str]]:
    """({proof -> its block heights}, the files that are no sound proof): every .ots file."""
    proofs, unread = {}, []
    for p in sorted(ots_dir.glob("*.ots")):
        try:
            stamp_day(p.name)
            proofs[p.name] = block_heights(p.read_bytes())
        except UNREADABLE:
            unread.append(p.name)
    return proofs, unread


def read_market(market_dir: Path, slug: str, proofs: dict[str, list[int]]) -> Market:
    """A manifest covering n lines anchors receipts 1..n; each receipt keeps the
    lowest height among the manifests that cover it."""
    raw = (market_dir / "receipts.jsonl").read_bytes()
    receipts = []
    for line in raw.splitlines():           # a blank one is an error: the manifests count it
        r = json.loads(line)
        committed = datetime.fromisoformat(r["committed_at"])
        if committed.tzinfo is None:
            raise ValueError
        receipts.append((r["target"], committed.astimezone(timezone.utc), reference_instant(slug, r["target"])))
    prefixes = prefix_hashes(raw)
    prefixes[hashlib.sha256().hexdigest()] = 0      # stamped while the file was there and empty
    covers: list[tuple[int, int]] = []          # (lines covered, earliest height)
    for manifest in sorted((market_dir / "ots").glob("*.txt")):
        text = manifest.read_text()
        lines = 0 if "sha256(receipts.jsonl)=absent\n" in text else prefixes.get(manifest_receipts_hash(text))
        if lines is None:
            raise Unmatched(f"{manifest.name} does not match receipts.jsonl")
        if lines and (heights := proofs.get(f"{manifest.name}.ots")):
            covers.append((lines, heights[0]))
    earliest: dict[int, int] = {}
    for lines, height in covers:
        for n in range(1, lines + 1):
            if n not in earliest or height < earliest[n]:
                earliest[n] = height
    return Market(receipts, earliest, sum(not h for h in proofs.values()), first_stamp_day(market_dir / "ots"))


def measure(market: Market, block_time) -> Measurement:
    """One Row per target day (judged on its last-anchored receipt), with the
    receipts that fall outside the measurement counted, not dropped silently. A
    day with a receipt not measured has a Row only if another one is late."""
    receipts, earliest, pending, first = market
    by_target: dict[str, Row] = {}
    missing: dict[str, str] = {}
    unanchored = pre_stamping = 0
    for n, (target, committed, reference) in enumerate(receipts, start=1):
        if first is not None and committed.astimezone(timezone.utc).date() < first:
            pre_stamping += 1
            continue
        if n not in earliest:
            unanchored += 1
            continue
        try:
            block = block_time(earliest[n])
        except NotMeasured as exc:
            missing[target] = str(exc)
            continue
        row = Row(target, committed, earliest[n], block, reference)
        if target not in by_target or row.block > by_target[target].block:
            by_target[target] = row
    rows = [by_target[t] for t in sorted(by_target)]
    return Measurement([r for r in rows if r.target not in missing or late([r])], unanchored,
                       pending, pre_stamping, missing, first)


def late(rows: list[Row]) -> list[Row]:
    return [r for r in rows if r.block >= r.reference]


def undisclosed(slug: str, rows: list[Row]) -> list[Row]:
    return [r for r in late(rows) if (slug, r.target) not in DISCLOSED_LATE]


def summarise(rows: list[Row]) -> dict:
    lags = sorted(r.lag_min for r in rows)
    on_time = sorted(r.margin_min for r in rows if r.block < r.reference)
    return {"targets": len(rows), "first": rows[0].target, "last": rows[-1].target,
            "lag_median": statistics.median(lags), "lag_max": lags[-1],
            "late": len(late(rows)),
            "under_1h": sum(1 for m in on_time if m < 60),
            "tightest": on_time[0] if on_time else None}


# --- effects ------------------------------------------------------------------

class NotMeasured(Exception):
    """No explorer gave this block's time. The text is ours: error kinds and
    integers, never a word that an explorer sent."""


@contextlib.contextmanager
def at_most(seconds: float):
    """TimeoutError after `seconds`: a socket's own timeout starts again with every byte."""
    def ring(*_):
        raise TimeoutError
    before = signal.signal(signal.SIGALRM, ring)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


class Explorer:
    """Block time by height from an Esplora-style API. Paced, because public
    explorers answer 429 to a burst (a full run asks about 700 questions): a
    short pause before every request, a longer wait after a 429, and the next
    explorer in the list when one keeps refusing — which then stays the one in
    use, so a rate-limited explorer is not asked again for every block. So does an
    answer that cannot be right. No question is asked past the time budget."""
    def __init__(self, bases: tuple[str, ...] = EXPLORERS, *, pause: float = 0.2,
                 waits: tuple[float, ...] = (5, 20), budget: float = BUDGET_S,
                 _open=urllib.request.urlopen, _sleep=_time.sleep, _clock=_time.monotonic,
                 _now=_time.time):
        self.bases = tuple(b.rstrip("/") for b in bases)
        self.pause, self.waits = pause, waits
        self._open, self._sleep, self._cache = _open, _sleep, {}
        self._start = 0                       # index of the explorer in use
        self._clock, self._now, self._ends = _clock, _now, _clock() + budget

    def _get(self, url: str) -> str:
        for wait in (0, *self.waits):
            if self._clock() + (wait or self.pause) >= self._ends:
                raise NotMeasured("the time budget ran out")
            self._sleep(wait or self.pause)
            req = urllib.request.Request(url, headers={"User-Agent": "ots-block-lag"})
            try:
                with at_most(ANSWER_S), self._open(req, timeout=ANSWER_S) as resp:
                    return resp.read(ANSWER_BYTES).decode()
            except urllib.error.HTTPError as exc:
                refused = exc
                if exc.code != 429:
                    break                   # not a rate limit: no use in asking again
        raise refused

    def _ask(self, base: str, height: int, not_before: date) -> int:
        block_hash = self._get(f"{base}/block-height/{height}").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", block_hash):
            raise ValueError
        block = json.loads(self._get(f"{base}/block/{block_hash}"))
        if (block["id"], block["height"]) != (block_hash, height):
            raise ValueError
        stamp = block["timestamp"]
        day = datetime.combine(not_before, time(0, 0), timezone.utc).timestamp()
        if type(stamp) is not int or not day - SLACK_S <= stamp <= self._now() + SLACK_S:
            raise ValueError
        return stamp

    def block_time(self, height: int, not_before: date) -> datetime:
        """NotMeasured, also for every later question, when no explorer's answer can be right."""
        if height not in self._cache:
            kinds = []
            for k in range(len(self.bases)):
                i = (self._start + k) % len(self.bases)
                try:
                    found, self._start = self._ask(self.bases[i], height, not_before), i
                    break
                except NotMeasured as exc:      # the budget: kept too, so that every market is told the same
                    found = str(exc)
                    break
                except (OSError, http.client.HTTPException, ValueError, LookupError, TypeError, RecursionError) as exc:
                    kinds.append(f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__)
            else:
                found = ", ".join(kinds)
            self._cache[height] = found
        if isinstance(self._cache[height], str):
            raise NotMeasured(self._cache[height])
        return datetime.fromtimestamp(self._cache[height], timezone.utc)


def report(slug: str, m: Measurement, show_rows: bool) -> None:
    rows, unanchored, pending = m.rows, m.unanchored, m.pending
    s = summarise(rows)
    print(f"{slug}: {s['targets']} target days {s['first']} to {s['last']} "
          f"({REFERENCE[slug][3]})")
    print(f"  commit to block: median {s['lag_median']:.0f} min, "
          f"longest {s['lag_max'] / 60:.1f} h")
    tight = "n/a" if s["tightest"] is None else f"{s['tightest']:.0f} min"
    print(f"  block at or after the reference instant: {s['late']} day(s); "
          f"under one hour before it: {s['under_1h']}; tightest margin {tight}")
    print(f"  not yet anchored: {unanchored} receipt(s); proofs pending: {pending}")
    if m.pre_stamping:
        print(f"  committed before stamping began ({m.first_stamp}): "
              f"{m.pre_stamping} receipt(s) — no pre-publication anchor is "
              "possible for them (VERIFY.md section 1)")
    for r in rows:
        is_late = r.block >= r.reference
        if show_rows or is_late:
            note = ""
            if is_late:
                note = ("  LATE (disclosed)" if (slug, r.target) in DISCLOSED_LATE
                        else "  LATE — NOT DISCLOSED")
            print(f"    target {r.target}  committed {r.committed:%m-%d %H:%MZ}  "
                  f"block {r.height} {r.block:%m-%d %H:%MZ}  reference "
                  f"{r.reference:%m-%d %H:%MZ}  margin {r.margin_min / 60:+.2f} h{note}")


def main(argv: list[str] | None = None, *, explorer: Explorer | None = None,
         today: date | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--market", action="append", choices=sorted(REFERENCE),
                    help="market to measure (repeatable; default: all)")
    ap.add_argument("--rows", action="store_true", help="print every target day")
    args = ap.parse_args(argv)
    today = today or datetime.now(timezone.utc).date()
    explorer = explorer or Explorer()
    slugs = args.market or list(REFERENCE)
    findings = stuck = measured = 0
    not_measured, markets, bounds = [], {}, {}      # bounds: a block is mined after every stamp that names it
    for slug in slugs:              # READ, every market first
        proofs, unread = read_proofs(DATA_DIR / slug / "ots")
        if names := [p for p, heights in proofs.items() if not heights and (today - stamp_day(p)).days >= STUCK_DAYS]:
            stuck += len(names)
            print(f"[ots-lag] {slug}: {len(names)} proof(s) without a Bitcoin block after "
                  f"{STUCK_DAYS} days: {', '.join(names)}")
        why = ", ".join(unread) or ("" if proofs else "no proof")
        try:
            if not why:
                markets[slug] = read_market(DATA_DIR / slug, slug, proofs)
        except UNREADABLE as exc:
            why = str(exc) if isinstance(exc, Unmatched) else type(exc).__name__
        if why:
            print(f"[ots-lag] {slug}: NOT MEASURED: its receipts or its proofs are missing or cannot be read ({why})")
            not_measured.append(slug)
            continue
        for p, heights in proofs.items():
            for h in heights:
                bounds[h] = max(stamp_day(p), bounds.get(h, date.min))
    for slug, market in markets.items():        # JUDGE: an error from here on is ours, and a traceback
        m = measure(market, lambda height: explorer.block_time(height, bounds[height]))
        if m.rows:
            report(slug, m, args.rows)
        elif not m.missing:
            print(f"{slug}: no receipt has a Bitcoin anchor yet")
        if m.missing:
            print(f"[ots-lag] {slug}: NOT MEASURED: {len(m.missing)} target day(s), {min(m.missing)} to "
                  f"{max(m.missing)}; no block time ({'; '.join(sorted(set(m.missing.values())))})")
            not_measured.append(slug)
        measured += len(m.rows)
        findings += len(undisclosed(slug, m.rows))
    if findings:
        print(f"[ots-lag] {findings} receipt day(s) anchored at or after the "
              "reference instant and NOT disclosed in VERIFY.md")
    if not_measured:
        print(f"[ots-lag] INCOMPLETE: not measured, in whole or in part: {', '.join(not_measured)}."
              + ("" if measured else " No day of any market was measured."))
    if findings or stuck:
        return 1
    if not_measured:
        return 2
    print("[ots-lag] no undisclosed late anchor")
    return 0


if __name__ == "__main__":
    sys.exit(main())
