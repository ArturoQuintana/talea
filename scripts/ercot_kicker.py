#!/usr/bin/env python3
"""ERCOT's kicker: start ercot.yml when a push finds the next Chicago day's receipt missing.

Design agreed with Codex 2026-12-07 (five rounds). Run by
.github/workflows/ercot-kicker.yml on every push to main that changes Data/
outside Data/jp and Data/ercot. ERCOT's window is 00:00 to 09:30 on Chicago's
wall clock (09:30 is the agreed last start; the bid close is 10:00 CT). The
server's 11:00 and 12:30 Madrid pushes land at 04:00 and 05:30 CT (05:00 and
06:30 CDT in the weeks when EU and US summer time differ), inside it; the
Sunday maintenance push at about 05:09 CT too; its 17:00 Madrid push lands at
10:00 CT or later, outside it.

The mechanism, the outcomes (`ercot-kicker: OUTCOME=<word>`) and their rules live
in scripts/kicker.py, shared with JP's kicker; this file binds ERCOT's market to
them. red_main_alert.py loads THIS file to read ERCOT's window (`in_window`).
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timezone
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:                        # loaded by path (red-main): find the core beside it
    sys.path.insert(0, _HERE)

import kicker as core  # noqa: E402

MARKET = core.MARKETS["ercot"]
WORKFLOW, RECEIPTS = MARKET.workflow, MARKET.receipts


def in_window(at: datetime) -> bool:
    """True inside ERCOT's window, [00:00, 09:30) on Chicago's wall clock."""
    return core.in_window(MARKET, at)


def next_chicago_day(at: datetime) -> date:
    """The day ERCOT commits then: the Chicago date after that day's."""
    return core.next_day(MARKET, at)


def kick(gh, at: datetime, *, receipts=None, clock=lambda: datetime.now(timezone.utc)) -> str:
    return core.kick(MARKET, gh, at, receipts=receipts, clock=clock)


def main(argv: list[str] | None = None, **kw) -> int:
    return core.main(MARKET, argv, **kw)


if __name__ == "__main__":
    sys.exit(main())
