#!/usr/bin/env python3
"""JP's kicker: start jp.yml when a push finds the next Tokyo day's receipt missing.

Register D-44. Run by .github/workflows/jp-kicker.yml on every push to main that
changes Data/ outside Data/jp and Data/ercot. The server's 17:00 Madrid tick
pushes inside JP's window (00:00 to 09:50 JST, 15:00 to 00:50 UTC, the last ten
minutes before the 01:00 UTC gate left to a run already going); its 11:00 and
12:30 Madrid pushes fall outside it and do nothing.

The mechanism, the outcomes (`jp-kicker: OUTCOME=<word>`) and their rules live in
scripts/kicker.py, shared with ERCOT's kicker; this file binds JP's market to
them. red_main_alert.py loads THIS file to read JP's window (`in_window`), so the
kicker and red-main judge a run's start by one rule.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timezone
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:                        # loaded by path (red-main): find the core beside it
    sys.path.insert(0, _HERE)

import kicker as core  # noqa: E402

MARKET = core.MARKETS["jp"]
WORKFLOW, RECEIPTS = MARKET.workflow, MARKET.receipts
Failed, Deadline = core.Failed, core.Deadline


def in_window(at: datetime) -> bool:
    """True inside JP's window, [15:00, 00:50) UTC."""
    return core.in_window(MARKET, at)


def next_tokyo_day(at: datetime) -> date:
    """The day JP commits then: the Tokyo date after that day's."""
    return core.next_day(MARKET, at)


def has_primary(receipts: str, day: date) -> bool:
    return core.has_primary(receipts, day, RECEIPTS)


def fetch_receipts(**kw) -> str:
    return core.fetch_receipts(MARKET, **kw)


def GitHub(repo: str, token: str, **kw) -> core.GitHub:  # noqa: N802 — the class, bound to jp.yml
    return core.GitHub(repo, token, workflow=WORKFLOW, **kw)


def kick(gh, at: datetime, *, receipts=None, clock=lambda: datetime.now(timezone.utc)) -> str:
    return core.kick(MARKET, gh, at, receipts=receipts, clock=clock)


def main(argv: list[str] | None = None, **kw) -> int:
    return core.main(MARKET, argv, **kw)


if __name__ == "__main__":
    sys.exit(main())
