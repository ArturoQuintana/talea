#!/usr/bin/env python3
"""Tell the operator when CI on main is red — and keep saying it until it is green.

Incident 2026-11-10: CI on main was red for 32 days (2026-10-09 -> 11-10) and
nothing told anyone. Most pushes to main come from the server's deploy key,
which is not a GitHub user, so GitHub's own "run failed" email had nobody to go
to; four resolver PRs sat behind the red check meanwhile.

Two channels, both on every state change, one repeating:
  1. a GitHub issue "CI is red on main", assigned to the repo owner (so GitHub
     notifies them whatever their watch settings), commented once a day while
     main stays red, closed when main is green again;
  2. an email from the project's alert account to the operator, copied to the
     alert account itself — the one mailbox the project's agents can read.

Run by .github/workflows/red-main.yml: after every CI run on main, once a day,
and on demand (--drill proves both channels end to end without a real red).

A SECOND TARGET (2026-11-11): the public mirror's `verify` run — the job behind
the README badge, which re-derives the whole ledger on GitHub. Its failure had
the same gap: the mirror is pushed by a deploy key, so GitHub emails nobody. The
weekly auditor was meant to read that run's status but cannot reach the API from
its sandbox (audits of 2026-11-02 and 11-09), and it must not be given
credentials. `--target mirror-verify --repo OWNER/MIRROR` reads the mirror's runs
and files the issue HERE, in the repo this workflow runs in. Same rules: first
red opens and emails, the daily schedule repeats, first green closes.

A THIRD TARGET (2026-11-13): this repo's own `origin-liveness` run
(.github/workflows/liveness.yml), which fails when a registered market stops
reaching origin — the class the server cannot see from its own clone (incident
2026-11-03..09). It is a scheduled run, so again GitHub emails nobody.
`--target liveness` reports it; same rules. Later targets, on the same rules:
`--target freshness` (the public mirror's freshness, register T-28) and
`--target push-times` (when each receipt reached GitHub, register T-35:
.github/workflows/receipt-push-times.yml), and since register T-41 (2026-11)
`--target write-gap` (D-36's trigger T1, write-gap.yml) and `--target
stamp-margin` (T2, stamp-margin.yml): one issue per trigger check, so a
chronic trigger never hides another kind (ruled 2026-11-20, C1). Each of the
three trigger checks also emails the operator its own list when its run is red
(C2); red-main's rules for them are those of every run target. And
`--target provenance` (main's push provenance, team/main_push_provenance.py,
main-push-provenance.yml): a change to main that did not come through a
pull-request merge or one of the three writers. And `--target kicker` (JP's
kicker, jp-kicker.yml, register D-44): a run that could not read what it
needed or could not start jp.yml.

A FAILURE A NEWER GREEN RUN HID (register T-38, 2026-11-16): the state is the
newest decisive run, so a failed run F followed by a green run G before F's
red-main job read GitHub opened nothing and emailed nobody. And red-main's
concurrency group keeps one pending job, so F's job may never run at all. Two
things close it. On a workflow_run event the triggering run (from the event
payload) is added to the list if GitHub's listing does not show it yet. And on
every run, whatever the event: each red streak of the last LOOKBACK_DAYS that
a success has already ended is reported late, oldest first, unless it was
covered. Covered: an issue with the target's title was open at some instant
between the streak's first failure and the success that ended it (created at
or before that success, and not closed before that failure), or an issue
names one of its runs by its exact URL (a late report names its runs). A
late report opens the issue and sends the red email; then it closes the
issue at the success and sends the green email. If the red email fails, it
stops there: the issue stays open (the ordinary path closes it later), no
later streak is reported in that run, and the run fails. So a missed failure
is reported once, in order, by the next red-main run of any kind (the daily
schedule at the latest), for every target, polled ones included. The run
history is read page by page until it covers the lookback and starts at a
success (at most MAX_PAGES pages); the issues are read page by page. A read
that reaches its page cap first is never taken as complete, even when nothing
decisive was read: it is told through its own issue, "red-main could not read
enough history for <target>", labelled FAULT_LABEL and found by listing the
open issues with that label to the end (a short list of its own, not the
listing that was cut; if it cannot be read, nothing is done about the fault but
the run fails). The label is confirmed before a fault issue is opened (read; created
if missing); if it cannot be, nothing is opened or emailed and the run fails. An
issue GitHub returns without the label gets it added; if that fails, the issue is
closed when GitHub accepts the close (and only then commented, saying so), with
no email, and the run fails. An issue returned without a number cannot be
labelled or closed: no email, and the run fails. Opened with one email the first
time; only the daily schedule
comments and reminds while it lasts; closed with one email ("history readable
again") when a later run reads enough. Late reports are skipped while it lasts
and every run fails. ORDER: the target's own alert first whenever its open
issue can be known, then the fault path, each guarded so a failure of one
never suppresses the other. At most
MAX_LATE streaks are reported one by one in a run (the oldest); any more go
into ONE closed issue naming all their runs and ONE summary email, so a
flapping workflow cannot send dozens of emails (the summary email goes
before its issue is closed; if it fails the issue stays open). A drill's red run (the
freshness check's drill=true run fails on purpose) is a red streak like any
other: if its alert was lost, it is reported late too, which is what a drill
is for. STATED LIMITS: a run re-run on main to a different conclusion replaces
the failed attempt in GitHub's listing (only a person re-runs on main, and
they saw it); an issue created whose API response was lost is not known to
have been created; a report half finished when a run stops is not resumed
(the open issue it leaves is the record, and the ordinary path closes it,
with the green email, at the next run); an issue left open across a green
whose red-main job was cancelled or lost also covers a later red streak (a
consequence of the open-interval rule: that streak is not told late, but the
issue stays open and the daily reminder goes on); a failed FIRST email about
a history fault is not retried (the run fails, and the daily reminder follows
while the fault lasts); a person removing the label from an open fault issue
leads to at most one replacement issue, and the old one stays open: the script
never closes it (it no longer finds it); if GitHub kept dropping the label, every
run would open a fault issue and close it when GitHub accepts the close (with no
email); if GitHub also refuses the close, or returns an issue without a number,
the unlabelled fault issue may stay open, one per run while the cut lasts; nothing
is emailed; each run fails, so the red run is the signal.

A SCHEDULED WORKFLOW THAT STOPS RUNNING (`--target schedules`, 2026-11-17):
every target above judges runs that exist, so a schedule GitHub disabled,
dropped or never registered turns nothing red. This target reads every
workflow on the checked-out main that has a `schedule:` block, plus the public
mirror's verify run (its source is mirror/verify.yml; `--repo` names the
mirror). Its schedule must be a `schedule:` block whose every line is
`- cron: "M H * * *"` (or a comment); anything else makes it unreadable (the
fault path), never a guess. A workflow is STOPPED
when GitHub shows it in any state but `active`, has no workflow for its file,
or when its newest scheduled run (by created_at, in any status: a queued run
means the schedule fired) is older than its THRESHOLD: the longest interval
between its cron slots plus SCHEDULE_SLACK (16 h; GitHub has started our
scheduled runs from minutes to more than 14 hours late). Before a stop is told
for age, the list of all runs is read too, and the newer scheduled run counts:
on 2026-12-27 GitHub's filtered list was days old for two runs 18 seconds apart.
The second list is read only to its newest 100 runs. If both lists are out of
date at once, the alarm is false. The clock starts no earlier than the time GitHub
registered the workflow, so a new one is not judged before its first window.
One issue, "A scheduled workflow has stopped running", lists every stopped
workflow; its body ends with the line "Stopped: <names>", the set last told.
First stop: open and email. While it lasts: the daily schedule comments and
reminds. The SET changes while the issue is open (another one stops, or one
runs again while others are still stopped): first a comment ending with the
new "Stopped:" line (the record), then an email, then the body. The four
emails of this target's own alert (opening, reminder, change, all running
again) must go: missing email settings count as a failure (exit 1); the fault
path's emails follow that path's own rule, as for every target. The set last told is the newest
such comment's, else the body's, so one change is emailed once even if the
body never updates; a failed comment sends no email. All running again: close
and email. A schedule, state, run list, issue or comment list that cannot be
read is a fault (the `red-main-fault` issue above), and nothing else is judged
in that run: a partial read is never taken as all running. STATED LIMITS: a
lost email (any of those four) is not retried, no pending state is kept;
the run fails, so red-main's heartbeat posts /fail, which is the backup
channel. Only red-main's own unedited comments are records: a person's
look-alike comment, or an edited record, is ignored. The discovery reads the
workflow source as written: a schedule deliberately disguised (escaped keys
and the like) is not detected; accidental shapes are what it guards against.
A cron edited on an existing workflow does not restart the clock; the
first gap under the new schedule may be up to a day longer than the threshold
allows, and the false alarm closes itself at the next scheduled run.

THE MANUAL CLOSE (the two targets placed by attempt, the kicker and the
token-route check): red-main never closes their issue and never sends the green
email; a person checks a green run and closes it. Each pass writes ONE batch of
red runs to report (one create, or one body edit of the open incident), each
named `<url> (attempt N, ...)`, with a hidden red-pending line of
`<id>@<attempt>` keys; the red email for those keys is required and retried on
every pass until red-main's own RED_SENT comment records it; a counted green
later than the latest reported red sends one check-and-close request
(CHECK_PENDING, the email, then CHECK_SENT); a red after that request is
reported at once; the daily schedule sends one reminder while the incident is
open (see _manual). For EVERY target an email counts as sent only when the
server accepted the operator's address (notify).

Stdlib-only, like verify_ledger.py. No address or credential lives in this file:
ALERT_SMTP_USER / ALERT_SMTP_PASSWORD / ALERT_EMAIL_TO come from the workflow's
secrets. Without them the email is skipped (and said so) — the issue still files.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path
from typing import NamedTuple


class Target(NamedTuple):
    """One watched workflow. `name`/`where` build the subjects ("talea CI RED on
    main"); `subject` starts the sentences; `label` is the log word; `why` is
    the consequence line of the daily reminder."""
    workflow: str
    title: str
    name: str
    where: str
    subject: str
    label: str
    why: str
    # Which of the target's completed runs say anything about its state: None
    # means every run (as for every target but the kicker). A run left out is
    # neither red nor green: it never opens, never closes, never ends a streak.
    counts: object = None
    # True: each run is placed in time by its latest attempt's start
    # (`run_started_at`), not by when the run was first created, so a re-run
    # stands where it ran; and the triggering event and a listed row of the same
    # run are reconciled by attempt. The kicker (whose window is judged on that
    # field) and the token-route check (which judges main as it is when it runs).
    by_attempt: bool = False
    # How the emails and comments name a run's commit. The default is the commit
    # the run checked. A target whose check reads main as it is when it runs
    # names it the TRIGGERING commit and says where the judged one is logged.
    commit_word: str = "commit"
    commit_note: str = ""


def _commit(target: Target, sha: str, tick: str = "") -> str:
    """'(commit abc1234)', or the target's own words for it."""
    note = f"; {target.commit_note}" if target.commit_note else ""
    return f"({target.commit_word} {tick}{sha[:7]}{tick}{note})"


def _green_at(target: Target, sha: str, url: str) -> str:
    """The closing comment: 'Green again at `abc1234`: <url>', or the target's own words."""
    word = "" if target.commit_word == "commit" else f"{target.commit_word} "
    note = f" ({target.commit_note[0].upper()}{target.commit_note[1:]}.)" if target.commit_note else ""
    return f"Green again at {word}`{sha[:7]}`: {url}{note}"


CI = Target("ci.yml", "CI is red on main", "CI", "on main", "CI on main", "main",
            "While main is red, no resolver PR can merge.")
MIRROR_VERIFY = Target(
    "verify.yml", "Public verify is red on the mirror", "public verify",
    "on the mirror", "The public mirror's verify run", "mirror verify",
    "While it is red, the published ledger does not re-derive on GitHub and the "
    "README badge shows failing.")
LIVENESS = Target(
    "liveness.yml", "A market has stopped reaching origin", "origin liveness",
    "on origin", "The origin liveness check", "origin liveness",
    "While it is red, at least one registered market has committed nothing to "
    "origin for two days or its newest stored price is more than two days old; "
    "the run log names it. If the server's own digest shows that market as "
    "fresh, the server's clone has diverged from origin (INFRA.md runbook).")
FRESHNESS = Target(
    "mirror-freshness.yml", "The public mirror's freshness check is red",
    "mirror freshness", "on the mirror", "The mirror-freshness check", "mirror freshness",
    "Red can mean any of these; the run log is the authority on which. STALE: the "
    "public mirror has missed two publish windows in a row, so what readers see is "
    "behind the ledger (the publisher's reason, if it refused or its push failed, is "
    "in the server's journal). CANNOT JUDGE: the check could not determine freshness "
    "(for example, GitHub's push history was unreadable or could not be shown complete, "
    "or the time-zone data was missing). A failed step before the check (checkout, uv): "
    "the check did not run. DRILL: a run started with drill=true fails on purpose; it "
    "says nothing about the mirror. The next successful run of the check closes this issue.")
PUSH_TIMES = Target(
    "receipt-push-times.yml", "The receipt push-time check is red",
    "receipt push times", "on origin", "The receipt push-time check", "receipt push times",
    "Red can mean either; the run log is the authority. UNVERIFIABLE (exit 1, trigger T3): "
    "a receipt GitHub received at or after its market's deadline, on or after the start date. "
    "Its stamp may be honest, but GitHub cannot vouch that it existed before the gate; this is "
    "not a leak finding. CANNOT JUDGE (exit 2, trigger T4): the check could not judge: a commit "
    "with no push in the record, a push history unreadable or not reaching back, a partial or "
    "shallow clone, or a reset main. A failed step before the check: the check did not run. "
    "The next successful run closes this issue.")
_TRIGGER_WHY = (
    "Red can mean either; the run log is the authority, and the run's own email lists what set "
    "the verdict, newest first. {what} (exit 1, D-36 trigger {trig}): a reconsideration trigger, "
    "which reopens D-36 for the operator's decision and changes no rule by itself. {health} "
    "(exit 2, not a trigger): detector health; it never reopens D-36. A failed step before the "
    "check: the check did not run. The next successful run closes this issue.")
WRITE_GAP = Target(
    "write-gap.yml", "The write-gap check (T1) is red", "write gap (T1)", "on origin",
    "The write-gap check (T1)", "write gap",
    _TRIGGER_WHY.format(
        trig="T1", what="TRIGGER T1: a write gap logged at 100 ms or more in the commit that carried "
        "a receipt (the logged upper bound, compared as logged)",
        health="T1 CANNOT JUDGE: a receipt commit with no write-gap line, or one that says \"not "
        "measured\"; CANNOT JUDGE: a history the check could not read"))
STAMP_MARGIN = Target(
    "stamp-margin.yml", "The stamp-margin check (T2) is red", "stamp margin (T2)", "on origin",
    "The stamp-margin check (T2)", "stamp margin",
    _TRIGGER_WHY.format(
        trig="T2", what="TRIGGER T2: a receipt stamped 60 s or less before its market's deadline",
        health="CANNOT JUDGE: a receipt without a readable stamp or day, or a history the check could "
        "not read"))
PROVENANCE = Target(
    "main-push-provenance.yml", "A change reached main outside a merge or a writer",
    "main push provenance", "on main", "The main push-provenance check", "provenance",
    "Red can mean either; the run log is the authority. FINDINGS (exit 1): an entry of main's "
    "activity record that is not a pull-request merge and not a writer's push within its own "
    "paths (a session's or a person's direct push, a writer outside its markets, a merge "
    "commit, a deletion, a force-push or a recreated main). Each stays red until a reviewed "
    "pull request acknowledges it in team/main_push_provenance_ack.json. CANNOT JUDGE "
    "(exit 2): the activity record or the clone could not be read completely, or the "
    "acknowledgements file is malformed. A failed step before the check: the check did not "
    "run. The next successful run closes this issue.")
_KICKER_MODULES: dict[str, object] = {}     # entry-point file name -> its loaded module, per target


class KickerUnreadable(Exception):
    """A kicker's entry point (scripts/jp_kicker.py, scripts/ercot_kicker.py),
    which holds its window, could not be loaded."""


def load_kicker(script: str):
    """The kicker entry point `script` beside this file, loaded once. Each
    kicker target loads its own, so one broken entry point never stands in
    for the other's (both import the shared core, scripts/kicker.py)."""
    if script not in _KICKER_MODULES:
        import importlib.util
        try:
            spec = importlib.util.spec_from_file_location(
                script.removesuffix(".py"), Path(__file__).resolve().parent / script)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.in_window            # noqa: B018 — the one name this needs
        except Exception as exc:  # noqa: BLE001 — any failure to load is reported by run()
            raise KickerUnreadable(type(exc).__name__) from None
        _KICKER_MODULES[script] = module
    return _KICKER_MODULES[script]


def _kicker_counts(script: str):
    """For a kicker: a red run always counts; a green run counts only if it
    started inside the market's window, when the kicker really looked (the
    same `run_started_at` and the same window the kicker decides on: the
    window is read from the kicker's entry point itself). Outside-window runs
    are green and say nothing, so they never close a kicker issue; a green run
    whose start cannot be read counts as nothing, never as green. The module is
    loaded before anything is judged, so a broken one is reported whatever the
    runs are (KickerUnreadable, which run() handles)."""
    def counts(run: dict) -> bool:
        module = load_kicker(script)
        if run.get("conclusion") != "success":
            return True
        start = trusted_start(run)         # readable, with a zone, or the run counts as nothing
        return start is not None and module.in_window(start)
    counts.script = script
    return counts


kicker_run_counts = _kicker_counts("jp_kicker.py")
ercot_kicker_run_counts = _kicker_counts("ercot_kicker.py")


KICKER = Target(
    "jp-kicker.yml", "JP's kicker is red", "JP kicker", "on main", "JP's kicker", "kicker",
    "Red means the kicker could not do its job; the run log's OUTCOME line is the authority. "
    "It could not fetch main or read JP's receipts there, could not read jp.yml's runs, or "
    "GitHub refused to start jp.yml. That night JP's receipt depends on jp.yml's own schedule, "
    "which GitHub has started hours late. A correct skip (outside the window, the receipt "
    "already on main, a jp.yml run already going) is never red. A step that ran past its "
    "own time bound is red too, with no OUTCOME line in its log when the step was cut off "
    "(for example by an answer from GitHub that kept trickling past the kicker's deadline). "
    "A failed step before the check: the check did not run. red-main never closes this "
    "issue: a person checks a green run and closes it. The next successful run that started "
    "inside JP's window (15:00-00:50 UTC) sends a check-and-close request; the morning's "
    "outside-window runs say nothing. Runs are placed "
    "in time by their latest attempt's start, so a re-run stands where it ran.",
    kicker_run_counts, True)
ERCOT_KICKER = Target(
    "ercot-kicker.yml", "ERCOT's kicker is red", "ERCOT kicker", "on main", "ERCOT's kicker",
    "ercot kicker",
    "Red means the kicker could not do its job; the run log's OUTCOME line is the authority. "
    "It could not fetch main or read ERCOT's receipts there, could not read ercot.yml's runs, "
    "GitHub refused to start ercot.yml, or the window closed before it could ask (aged out). "
    "That day ERCOT's receipt depends on ercot.yml's own rungs, which GitHub has started hours "
    "late, and on the stopgap's checks while it is in force. A correct skip (outside the "
    "window, the receipt already on main, an ercot.yml run already going) is never red. A "
    "step that ran past its own time bound is red too, with no OUTCOME line in its log when "
    "the step was cut off. A failed step before the check: the check did not run. red-main "
    "never closes this issue: a person checks a green run and closes it. The next successful "
    "run that started inside ERCOT's window (00:00-09:30 Chicago time) sends a check-and-close "
    "request; outside-window runs say nothing. Runs are placed in time by their latest "
    "attempt's start, so a re-run stands where it ran.",
    ercot_kicker_run_counts, True)
TOKEN_ROUTE = Target(
    "token-route-freshness.yml", "Token-route data on main is stale",
    "token-route freshness", "on main", "The token-route freshness check", "token route",
    "Red can mean either; the run log is the authority. STALE (exit 1): the newest delivery "
    "date in Data/esios_prices.json on main is before the most recent Sunday whose 13:00 "
    "Madrid has passed, so the server's weekly token-route refresh did not reach main (a "
    "blocked or expired ESIOS_TOKEN, a fetch that returned no days, or a weekly run that did "
    "not commit or push; the server's journal has the reason). CANNOT JUDGE (exit 2): main "
    "could not be fetched, or the file could not be read or held a date that is not a strict "
    "dd/mm/yyyy day or is after tomorrow. A failed step before the check: the check did not "
    "run. The commit named here is the one that triggered the run; the check judges main as "
    "it is when it runs, and its log's \"main at\" line names that commit (a run that failed "
    "before it identified main has no such line, and says so). Runs are placed "
    "in time by their latest attempt's start, so a re-run stands where it ran. red-main "
    "never closes this issue: a person checks a green run and closes it; the next "
    "successful run sends a check-and-close request.",
    by_attempt=True, commit_word="triggering commit",
    commit_note="the run log's \"main at\" line names the commit judged, if the run got that far")


def _hc_routing(slug: str, name: str, check: str) -> Target:
    """The healthchecks routing detector of one market (register T-53;
    scripts/hc_routing.py), placed by attempt: the manual close."""
    return Target(
        f"hc-routing-{slug}.yml", f"{name}'s healthchecks routing is red", f"{name} healthchecks routing",
        "on main", f"{name}'s healthchecks routing check", f"hc routing {slug}",
        f"Red means the newest {name} receipt's dead-man ping was not shown to reach {check}, or "
        "the drill check talea-alert-drill was not paused with manual_resume off, or the run could "
        "not judge; the run log's hc-routing lines are the authority: MISSED (no ping on the "
        "pinned check within ten minutes of the push), NOT LIVE (its status neither \"up\" nor \"grace\"), NO "
        "EVIDENCE (no qualifying push in 26 hours), DRILL ACTIVE, or INCONCLUSIVE. Do the "
        "readback (S13/S14: the check named, its Last ping against the push time), then check "
        f"the writer's secret. red-main never closes this issue: a person checks a later green "
        f"run of this workflow (a fresh OK of {check} and of the drill) and closes it. A fresh "
        f"check is `gh workflow run hc-routing-{slug}.yml --ref main`, never Re-run. Runs are "
        "placed in time by their latest attempt's start. The commit named here is the one that "
        "triggered the run; the check judges main as it is when it runs.",
        by_attempt=True, commit_word="triggering commit",
        commit_note="the run log's \"main at\" line names the main judged and its verdict line the "
                    "receipt's push, if the run got that far")


HC_ROUTING_JP = _hc_routing("jp", "JP", "talea-jp-receipt")
HC_ROUTING_ERCOT = _hc_routing("ercot", "ERCOT", "talea-ercot-receipt")
ANCHORS = Target(
    "bitcoin-anchors.yml", "The Bitcoin anchors check is red", "Bitcoin anchors", "on main",
    "The Bitcoin anchors check", "bitcoin anchors",
    "The run log says which it is. LATE, NOT DISCLOSED (exit 1): the earliest "
    "Bitcoin block covering a receipt was mined at or after the nominal time its prices published, "
    "so its anchor does not show that it came first; GitHub's push time is then its evidence. Disclose "
    "the day in VERIFY.md section 1 and in DISCLOSED_LATE (scripts/ots_block_lag.py). NO BLOCK AFTER "
    "8 DAYS (exit 1): the weekly upgrade did not reach main, or the OpenTimestamps calendars did not "
    "deliver. NOT MEASURED (exit 2, or beside a finding): some days have no answer from an explorer, which "
    "the next daily run asks again, or a market's files are missing or cannot be read, which someone must "
    "repair. None of these in the log: the check failed before its result (checkout, setup, time limit, or "
    "a traceback).")
SCHEDULES = Target(
    "(every scheduled workflow)", "A scheduled workflow has stopped running",
    "scheduled workflows", "", "A scheduled workflow", "schedules",
    "While it lasts, what that workflow watches or writes is not being done on "
    "schedule; a writer's market misses its receipts, a detector's class goes "
    "unwatched. The issue lists each stopped workflow and why.")
TARGETS = {"ci": CI, "mirror-verify": MIRROR_VERIFY, "liveness": LIVENESS, "freshness": FRESHNESS,
           "push-times": PUSH_TIMES, "schedules": SCHEDULES, "write-gap": WRITE_GAP,
           "stamp-margin": STAMP_MARGIN, "provenance": PROVENANCE, "kicker": KICKER,
           "ercot-kicker": ERCOT_KICKER, "token-route": TOKEN_ROUTE,
           "hc-routing-jp": HC_ROUTING_JP, "hc-routing-ercot": HC_ROUTING_ERCOT,
           "anchors": ANCHORS}

TITLE = CI.title
DRILL_TITLE = "[DRILL] CI is red on main — delivery test"
RED = {"failure", "timed_out", "startup_failure"}
DECISIVE = RED | {"success"}       # cancelled / skipped runs say nothing either way
LOOKBACK_DAYS = 7                  # how far back an ended, unreported red streak is looked for
MAX_LATE = 3                       # streaks reported late one by one per run; the rest in one summary
MAX_PAGES = 10                     # pages of 100 runs read at most per target
PER_PAGE = 100
FAULT_LABEL = "red-main-fault"     # labels the "could not read enough history" issues
SCHEDULE_SLACK = timedelta(hours=16)   # above GitHub's observed lateness swing (up to ~10 h)


# --- pure decisions ---------------------------------------------------------

def main_state(runs: list[dict]) -> dict | None:
    """Summarise the newest-first list of completed CI runs on main.

    None when no run is decisive. Otherwise {"red": bool, "latest": run} plus,
    when red, "first_red" (the oldest failure since the last success) and
    "failed_runs" (how many in that streak)."""
    decisive = [r for r in runs if r.get("conclusion") in DECISIVE]
    if not decisive:
        return None
    latest = decisive[0]
    if latest["conclusion"] == "success":
        return {"red": False, "latest": latest}
    streak = []
    for r in decisive:
        if r["conclusion"] == "success":
            break
        streak.append(r)
    return {"red": True, "latest": latest, "first_red": streak[-1],
            "failed_runs": len(streak)}


def _at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def with_trigger(runs: list[dict], trigger: dict | None) -> list[dict]:
    """The listed runs, newest first, with the run that triggered this job
    added if it is decisive and GitHub's listing does not show it yet (the
    same run: same_run, so two rows without a URL are never taken as one)."""
    if (not trigger or trigger.get("conclusion") not in DECISIVE
            or any(same_run(r, trigger) for r in runs)):
        return runs
    return sorted(runs + [trigger], key=lambda r: _at(r["created_at"]), reverse=True)


URL = re.compile(r"https?://[^\s()<>`'\"]+")


def named_urls(text: str) -> set[str]:
    """The exact URLs written in `text` (trailing punctuation dropped)."""
    return {u.rstrip(".,;:") for u in URL.findall(text or "")}


def _finished(run: dict) -> datetime:
    return _at(run.get("updated_at") or run["created_at"])


UNREAD = object()      # an issue's check records could not be read: its open time covers no run


class Named(NamedTuple):
    """What an issue body says of one run URL, for a target placed by attempt:
    the attempts its mentions name, and whether a mention was untagged, had a
    malformed tag, or said the attempt could not be read."""
    tagged: frozenset
    untagged: bool
    malformed: bool
    unknown: bool


_TAG_N = re.compile(r" \(attempt ([1-9][0-9]*)[,)]")
_TAG_UNKNOWN = re.compile(r" \(attempt unknown[,)]")


def named_attempts(text: str) -> dict[str, Named]:
    """Each URL in `text` with what its mentions say right after it: ` (attempt
    N,` or ` (attempt N)` names attempt N; ` (attempt unknown,` or `)` says the
    attempt could not be read; any other ` (attempt` is malformed; anything
    else is untagged. Every mention adds its own fact; none removes another's."""
    text = text or ""
    acc: dict[str, list] = {}
    for m in URL.finditer(text):
        url = m.group(0).rstrip(".,;:")
        rest = text[m.start() + len(url):]
        got = acc.setdefault(url, [set(), False, False, False])
        if not rest.startswith(" (attempt"):
            got[1] = True
        elif n := _TAG_N.match(rest):
            got[0].add(int(n.group(1)))
        elif _TAG_UNKNOWN.match(rest):
            got[3] = True
        else:
            got[2] = True
    return {u: Named(frozenset(g[0]), g[1], g[2], g[3]) for u, g in acc.items()}


def attempt_no(run: dict) -> int | None:
    """The run's attempt, when it reads as a whole number of at least 1."""
    a = run.get("run_attempt")
    return a if type(a) is int and a >= 1 else None


def named_at(run: dict, named: dict[str, Named]) -> bool:
    """Does a body (read by named_attempts) name this run AT ITS ATTEMPT? Its
    attempt tagged; or an untagged mention and attempt 1; or, when its attempt
    cannot be read, an unknown or untagged mention. A malformed or unknown
    mention never covers a readable attempt."""
    n = named.get(run.get("html_url"))
    if n is None:
        return False
    a = attempt_no(run)
    if a is None:
        return n.unknown or n.untagged
    return a in n.tagged or (n.untagged and a == 1)


def covered(streak: list[dict], ended_by: dict, issues: list[dict], *, by_attempt: bool = False,
            boundary=None) -> bool:
    """Was this streak already told? Yes if an issue (of this target's title)
    was open at some instant between its first failure and the success that
    ended it, or if an issue names one of its runs by its exact URL (for a
    target placed by attempt: names it at its attempt, named_at).

    A target placed by attempt is judged run by run once an issue overlaps the
    streak. `boundary`: issue -> the start in its latest check-and-close record,
    None (no record), or UNREAD (its comments could not be read). An overlapping
    issue's open time covers a run unless the run started after that boundary
    (open issue or closed), and an UNREAD one covers no run; every run it does
    not cover must be named at its attempt itself. With no overlapping issue,
    one run named at its attempt covers the streak, as for every target."""
    first, end = min(_at(r["created_at"]) for r in streak), _finished(ended_by)   # any order
    overlapping = [i for i in issues if _at(i["created_at"]) <= end
                   and (i.get("closed_at") is None or _at(i["closed_at"]) >= first)]
    if not by_attempt:
        urls = {r["html_url"] for r in streak}
        return bool(overlapping) or any(urls & named_urls(i.get("body") or "") for i in issues)
    maps = [named_attempts(i.get("body") or "") for i in issues]
    bounds = [boundary(i) if boundary else None for i in overlapping]

    def admitted(r: dict) -> bool:
        return any(b is None or (b is not UNREAD and not started_after(r, b)) for b in bounds)

    def named(r: dict) -> bool:
        return any(named_at(r, n) for n in maps)
    if bounds:
        return all(admitted(r) or named(r) for r in streak)
    return any(named(r) for r in streak)


def missed_streaks(runs: list[dict], issues: list[dict], since: datetime, *,
                   by_attempt: bool = False, boundary=None) -> list[tuple[list[dict], dict]]:
    """Red streaks that a success has already ended, with a red run created
    at or after `since`, that no issue covers. Oldest first; each is (its red
    runs, newest first; the success that ended it)."""
    decisive = [r for r in runs if r.get("conclusion") in DECISIVE]
    out, streak = [], []
    for r in reversed(decisive):                  # oldest to newest
        if r["conclusion"] != "success":
            streak.append(r)
            continue
        if (streak and any(_at(x["created_at"]) >= since for x in streak)
                and not covered(streak, r, issues, by_attempt=by_attempt, boundary=boundary)):
            out.append((list(reversed(streak)), r))
        streak = []
    return out


def enough_history(runs: list[dict], since: datetime, counts=None) -> bool:
    """True once the runs read (newest first) reach back before `since` and
    the oldest decisive one read is a success: every streak read is then
    complete. With `counts` (a kicker target's eligibility), only a success
    that COUNTS ends a streak, so only such a success can stop the read: an
    outside-window green says nothing, and stopping at it could cut a streak
    short (Codex, ERCOT kicker design round 1)."""
    decisive = [r for r in runs if r.get("conclusion") in DECISIVE and (counts is None or counts(r))]
    return bool(runs) and _at(runs[-1]["created_at"]) < since and bool(decisive) \
        and decisive[-1]["conclusion"] == "success"


def decide(*, red: bool, issue_open: bool, event: str, manual: bool = False) -> list[str]:
    """What to do, in order. The first red opens the issue and emails at once;
    while red, only the DAILY schedule repeats (one reminder a day, not one per
    push — main takes several pushes a day); the first green closes and emails.
    `manual` (a target placed by attempt): never a close and never the green
    email; the daily schedule reminds while the issue is open, red or not."""
    if red and not issue_open:
        return ["open", "email_red"]
    if manual:
        return ["remind"] if issue_open and event == "schedule" else []
    if red and event == "schedule":
        return ["comment", "email_still_red"]
    if not red and issue_open:
        return ["close", "email_green"]
    return []


def days_red(first_red_at: str, now: datetime) -> int:
    start = datetime.fromisoformat(first_red_at.replace("Z", "+00:00"))
    return max(0, (now - start).days)


MANUAL_EMAIL = ("red-main never closes this issue for this target: a person checks a green run on "
                "main and closes it. A reminder follows once a day while it is open.")


def build_email(kind: str, facts: dict, *, sender: str, to: str,
                target: Target = CI) -> EmailMessage:
    """The action wanted comes first; the alert account is always copied."""
    sha = facts.get("sha", "")[:7]
    t = target
    if sha and t.commit_word != "commit":
        sha = f"{t.commit_word} {sha}"
    subjects = {
        "email_red": f"talea {t.name} RED {t.where} — {sha}",
        "email_still_red": f"talea {t.name} still RED {t.where} — day {facts.get('days', 0)}",
        "email_green": f"talea {t.name} green again {t.where} — {sha}",
        "drill": "[DRILL] talea red-main alert — delivery test",
        "email_late_summary": f"talea {t.name}: {facts.get('streaks', 0)} more red streaks "
                              f"{t.where} were never reported",
        "email_history_cut": f"talea red-main could not read enough history for {t.name}",
        "email_history_still": f"talea red-main still cannot read enough history for {t.name}",
        "email_history_ok": f"talea red-main reads enough history again for {t.name}",
        "email_rerun": f"talea {t.name}: a run was re-run (attempt {facts.get('attempt', '')}), "
                       "which INFRA.md forbids (C1)",
        "email_stopped": f"talea scheduled workflow STOPPED: {facts.get('names', '')}",
        "email_still_stopped": f"talea scheduled workflow still STOPPED — day {facts.get('days', 0)}: "
                               f"{facts.get('names', '')}",
        "email_stopped_changed": f"talea scheduled workflows: the stopped set changed — now: "
                                 f"{facts.get('names', '')}",
        "email_running_again": "talea scheduled workflows: all running again",
        "email_red_more": f"talea {t.name}: more red runs {t.where} — {sha}",
        "email_red_again": f"talea {t.name} RED again {t.where} — {sha}",
        "email_check_and_close": f"talea {t.name} green {t.where}: check and close the issue",
        "email_still_awaiting_close": f"talea {t.name}: issue still open, awaiting a person's close "
                                      f"— day {facts.get('days', 0)}",
        "email_still_open": f"talea {t.name}: issue still open, needs a person — day {facts.get('days', 0)}",
    }
    bodies = {
        "email_red": (
            f"{t.subject} is failing. Open the failing run and fix or escalate:\n"
            f"  {facts.get('run_url', '')}\n\n"
            f"Tracked in: {facts.get('issue_url', '')}\n"
            f"First red run: {facts.get('first_red_at', '')} {_commit(t, facts.get('first_red_sha', ''))}.\n"
            + ("Found late: a newer run was already green when this was read; the next "
               "email says so and closes the issue." if facts.get("late") else
               "A reminder follows once a day until it is green.")),
        "email_still_red": (
            f"{t.subject} is STILL failing — day {facts.get('days', 0)}, "
            f"{facts.get('failed_runs', 0)} failed runs. Open the latest failing run:\n"
            f"  {facts.get('run_url', '')}\n\n"
            f"Tracked in: {facts.get('issue_url', '')}\n"
            f"Red since: {facts.get('first_red_at', '')}.\n"
            f"{t.why}"),
        "email_green": (
            f"{t.subject} is green again. Nothing to do.\n"
            f"  {facts.get('run_url', '')}\n"
            + (f"  {_commit(t, facts.get('sha', ''))}\n" if t.commit_note else "")
            + "\n"
            f"Closed: {facts.get('issue_url', '')}"),
        "email_late_summary": (
            f"{facts.get('streaks', 0)} more red streaks of {t.subject} were never reported "
            f"when they happened; each ended green. The oldest began at "
            f"{facts.get('first_red_at', '')}:\n  {facts.get('run_url', '')}\n\n"
            f"Every failed run is listed in: {facts.get('issue_url', '')} (being closed once "
            "this email is sent).\n"
            "Nothing is red now because of them; a workflow that fails this often is "
            "worth a look."),
        "email_history_cut": (
            f"red-main could not read enough history for {t.name}; alerts may be missing.\n"
            f"What could not be read in full: {facts.get('what', '')}. Late reports are skipped "
            "while this lasts; the current state is still judged when the open issue can be "
            "known. The run log has the details:\n"
            f"  {facts.get('run_url', '')}\n\n"
            f"Tracked in: {facts.get('issue_url', '')}\n"
            "A reminder follows once a day while it lasts; the issue closes, with one email, "
            "when a later run reads enough history again."),
        "email_history_still": (
            f"red-main still cannot read enough history for {t.name}; alerts may be missing.\n"
            f"What could not be read in full: {facts.get('what', '')}. Latest run:\n"
            f"  {facts.get('run_url', '')}\n\nTracked in: {facts.get('issue_url', '')}"),
        "email_rerun": (
            f"A run of {t.workflow} is at attempt {facts.get('attempt', '')}: someone used GitHub's "
            f"Re-run on it.\n  {facts.get('run_url', '')}\n\n"
            f"Runs of {t.subject} are placed in time by their latest attempt, and a re-run can "
            "leave red-main's issue in the wrong state (a failure missed or placed wrongly, or a "
            "check-and-close request on an older green): INFRA.md's rule C1 forbids Re-run on this "
            "workflow. Check that run and "
            f"the issue \"{t.title}\" by hand. For a fresh run, start a new one (`gh workflow run "
            f"{t.workflow} --ref main` where the workflow takes a manual start; for a writer, "
            "`gh workflow run jp.yml --ref main` or `gh workflow run ercot.yml --ref main`), "
            "never Re-run.\n\n"
            f"Tracked in: {facts.get('issue_url', '')}"),
        "email_history_ok": (
            f"red-main reads enough history again for {t.name}: history readable again.\n"
            f"  {facts.get('run_url', '')}\n\nClosed: {facts.get('issue_url', '')}"),
        "email_stopped": (
            "A scheduled workflow has stopped running on schedule. Check its state in "
            "GitHub's Actions tab (re-enable it if disabled) and its newest run:\n"
            f"{facts.get('listing', '')}\n\nTracked in: {facts.get('issue_url', '')}\n"
            f"Run: {facts.get('run_url', '')}\n{t.why}\n"
            "A reminder follows once a day while it lasts."),
        "email_still_stopped": (
            f"Still stopped — day {facts.get('days', 0)}:\n{facts.get('listing', '')}\n\n"
            f"Tracked in: {facts.get('issue_url', '')}\n{t.why}"),
        "email_stopped_changed": (
            "The set of stopped scheduled workflows changed. Stopped now:\n"
            f"{facts.get('listing', '')}\n\nBefore: {facts.get('before', '')}\n"
            f"Tracked in: {facts.get('issue_url', '')}"),
        "email_running_again": (
            "Every scheduled workflow runs on schedule again. Nothing to do.\n"
            f"  {facts.get('run_url', '')}\n\nClosed: {facts.get('issue_url', '')}"),
        "email_red_more": (
            f"More red runs of {t.subject} were found and added to the open issue. Open them:\n"
            f"{facts.get('runs', '')}\n\nTracked in: {facts.get('issue_url', '')}\n{MANUAL_EMAIL}"),
        "email_red_again": (
            f"{t.subject} is red again after the last report (a red run after a check-and-close "
            "request, or a failure red-main cannot place). Open the failing run and fix or escalate:\n"
            f"{facts.get('runs', '')}\n\nTracked in: {facts.get('issue_url', '')}\n{MANUAL_EMAIL}"),
        "email_check_and_close": (
            f"{t.subject} was green at {facts.get('run_url', '')} (attempt {facts.get('attempt', '')}), "
            f"started {facts.get('started', '')}, later than the reported red "
            f"{facts.get('red_url', '')}; a person must verify and close this issue:\n"
            f"  {facts.get('issue_url', '')}\n"
            + (f"  {_commit(t, facts.get('sha', ''))}\n" if t.commit_note else "")
            + "\nred-main never closes it for this target. Before closing, check on the workflow's "
            "run list: no red run later than this green; no run whose attempt start cannot be "
            "read; no red email still owed (the issue's red-pending line against red-main's "
            "\"red email was sent\" comments); and no re-run (attempt 2 or later) of any run that "
            "could affect this incident, judged by its LATEST attempt's start and conclusion. That "
            "includes a re-run of an old green that failed after the issue opened, re-runs of "
            "the opening red, and runs created before the issue: an old re-run can sit beyond "
            "the pages red-main read when its event was lost. Whoever closes it names, in a "
            "comment, the green run on main they checked (not a drill), with its run id, "
            "attempt and time."),
        "email_still_awaiting_close": (
            f"The issue for {t.subject} is still open. It was green at {facts.get('run_url', '')} "
            f"(attempt {facts.get('attempt', '')}), started {facts.get('started', '')}, and the "
            "check-and-close request went out; a person must verify and close it:\n"
            f"  {facts.get('issue_url', '')}"),
        "email_still_open": (
            f"The issue for {t.subject} is still open and needs a person: {facts.get('reason', '')}.\n"
            f"  {facts.get('issue_url', '')}\n\n{MANUAL_EMAIL}"),
        "drill": (
            "This is a DRILL. Nothing is wrong and there is nothing to do.\n\n"
            "It proves that a red-main alert reaches both mailboxes and that the\n"
            f"issue channel works: {facts.get('issue_url', '')}"),
    }
    if t.by_attempt and kind == "email_red":
        bodies["email_red"] = (
            f"{t.subject} is failing, or failed and was not reported. Open the failing run and fix "
            f"or escalate:\n{facts.get('runs', '')}\n\nTracked in: {facts.get('issue_url', '')}\n"
            + (f"First red run: {facts['first_red_at']} {_commit(t, facts.get('first_red_sha', ''))}.\n"
               if facts.get("first_red_at") else "")
            + MANUAL_EMAIL)
    bodies["email_red"] += f"\n\n{t.why}"        # the first email may be the only one
    msg = EmailMessage()
    msg["Subject"] = subjects[kind]
    msg["From"] = sender
    msg["To"] = to
    msg["Cc"] = sender
    msg.set_content(bodies[kind])
    return msg


# --- scheduled workflows: pure parts ----------------------------------------

CRON_LINE = re.compile(r"""^\s*- cron: (["'])(.*?)\1\s*(#.*)?$""")
SCHEDULE_KEY = re.compile(r"^(\s*)schedule:(.*)$")
SCHEDULE_ANY = re.compile(r"""\bschedule["']?\s*:""")
CRON_KEY = re.compile(r"\bcron\s*:")
DAILY_CRON = re.compile(r"^([0-9]|[1-5][0-9]) ([0-9]|1[0-9]|2[0-3]) \* \* \*$")
STOPPED_LINE = re.compile(r"^Stopped: (.*)$", re.M)


class Watched(NamedTuple):
    """One scheduled workflow. `repo` None = this repository. `slots` are the
    cron times as minutes after midnight UTC, sorted; `error` says why the
    schedule could not be read (then `slots` is empty and it is not judged)."""
    key: str
    file: str
    repo: str | None
    slots: tuple[int, ...]
    error: str | None


def read_schedule(text: str) -> tuple[bool, tuple[int, ...], str | None]:
    """(has a schedule, its slots, why it cannot be read). ONE layout is
    understood: a `schedule:` key alone on its line, then a block in which
    every line that is not blank and not a comment reads `- cron: "M H * * *"`
    (quoted). Anything else in the block (a flow-style entry, another key,
    another cron shape), a `schedule:` with something after it, a schedule
    key anywhere else on a line (flow style: `on: {schedule: [...]}`), or a
    `cron:` outside such a block makes the schedule unreadable: never a guess.
    A workflow input literally named `schedule` is read as unreadable too: a
    loud false alarm, never a silent miss."""
    lines = text.splitlines()
    code = [(i, l) for i, l in enumerate(lines) if l.strip() and not l.lstrip().startswith("#")]
    keys = [(i, m) for i, l in code if (m := SCHEDULE_KEY.match(l))]
    loose = [i for i, l in code if SCHEDULE_ANY.search(l) and not SCHEDULE_KEY.match(l)]
    if loose:            # `on: {schedule: [...]}` and the like: scheduled, but not read
        return True, (), f"line {loose[0] + 1} has a schedule key that is not a block (flow style)"
    if not keys:
        if any(CRON_KEY.search(l) for _, l in code):
            return True, (), "a cron: line outside a schedule: block"
        return False, (), None
    slots, inside = [], set()
    for i, m in keys:
        if m.group(2).split("#", 1)[0].strip():
            return True, (), f"schedule: line {i + 1} is not a block (flow style)"
        indent = len(m.group(1))
        for j, l in code:
            if j <= i:
                continue
            if len(l) - len(l.lstrip()) <= indent:
                break
            inside.add(j)
            c = CRON_LINE.match(l)
            cron = DAILY_CRON.match(c.group(2)) if c else None
            if not cron:
                return True, (), f'line {j + 1} is not - cron: "M H * * *"'
            slots.append(int(cron.group(2)) * 60 + int(cron.group(1)))
    if any(CRON_KEY.search(l) for j, l in code if j not in inside):
        return True, (), "a cron: line outside a schedule: block"
    if not slots:
        return True, (), "a schedule: block with no cron line"
    return True, tuple(sorted(set(slots))), None


def scheduled_workflows(root: Path, mirror_repo: str | None) -> list[Watched]:
    """Every workflow file under root/.github/workflows with a schedule, then
    the public mirror's verify run (source: root/mirror/verify.yml), read on
    `mirror_repo`. A missing mirror source is reported, not skipped."""
    out = []
    wf = root / ".github" / "workflows"
    for path in sorted(list(wf.glob("*.yml")) + list(wf.glob("*.yaml"))):
        scheduled, slots, error = read_schedule(path.read_text(encoding="utf-8"))
        if scheduled:
            out.append(Watched(path.name, path.name, None, slots, error))
    if mirror_repo:
        src = root / "mirror" / "verify.yml"
        key = f"verify.yml (on {mirror_repo})"
        if src.is_file():
            scheduled, slots, error = read_schedule(src.read_text(encoding="utf-8"))
            out.append(Watched(key, "verify.yml", mirror_repo, slots,
                               error or (None if scheduled else "mirror/verify.yml has no schedule")))
        else:
            out.append(Watched(key, "verify.yml", mirror_repo, (), "its source mirror/verify.yml is missing"))
    return out


def threshold(slots: tuple[int, ...]) -> timedelta:
    """The longest interval between consecutive cron slots (around midnight
    too; one slot a day = 24 h), plus SCHEDULE_SLACK."""
    gaps = [(b - a) for a, b in zip(slots, slots[1:])] + [slots[0] + 1440 - slots[-1]]
    return timedelta(minutes=max(gaps)) + SCHEDULE_SLACK


def _hours(d: timedelta) -> str:
    return f"{d.total_seconds() / 3600:.1f} h"


def judge(w: Watched, info: dict | None, newest: dict | None, now: datetime) -> str | None:
    """Why `w` is STOPPED, or None while it runs. `info` is GitHub's workflow
    (None: GitHub has none for this file); `newest` its newest scheduled run."""
    if info is None:
        return "GitHub has no workflow for this file"
    if info.get("state") != "active":
        return f"GitHub shows it as {info.get('state')}"
    limit = threshold(w.slots)
    registered = _at(info["created_at"])
    if newest is None:
        if now - registered > limit:
            return (f"no scheduled run since GitHub registered it at {info['created_at']} "
                    f"({_hours(now - registered)}; threshold {_hours(limit)})")
        return None
    start = max(_at(newest["created_at"]), registered)
    if now - start > limit:
        return (f"no scheduled run for {_hours(now - start)} (threshold {_hours(limit)}); "
                f"newest: {newest['created_at']}")
    return None


CHANGE_HEAD = "The set of stopped workflows changed."
RED_MAIN_LOGIN = "github-actions[bot]"     # the identity red-main's GITHUB_TOKEN posts as


def _record(comment: dict) -> bool:
    """A change record: posted by red-main's own token identity, never edited,
    and starting with the change heading. A person's look-alike comment, or an
    edited record, is not one."""
    return ((comment.get("user") or {}).get("login") == RED_MAIN_LOGIN
            and comment.get("created_at") is not None
            and comment.get("updated_at") == comment.get("created_at")
            and (comment.get("body") or "").startswith(CHANGE_HEAD))


def _stopped(text: str) -> set[str] | None:
    m = STOPPED_LINE.search(text or "")
    return None if m is None else {k.strip() for k in m.group(1).split(";") if k.strip()}


def told_set(issue: dict, comments: list[dict]) -> set[str] | None:
    """The set of stopped workflows last told: the newest change RECORD's
    "Stopped:" line if there is one (a change is told by its comment first;
    see _record), else the body's; None if neither has the line."""
    for c in reversed(comments):                      # oldest first, as GitHub lists them
        if _record(c) and (told := _stopped(c["body"])) is not None:
            return told
    return _stopped(issue.get("body") or "")


def schedules_body(problems: dict[str, str]) -> str:
    return (f"{SCHEDULES.subject} has stopped running on schedule.\n\n" + _listing(problems)
            + "\n\nThis issue is commented once a day while it lasts, and when the set of "
            "stopped workflows changes; it closes itself when every scheduled workflow runs "
            "again (`scripts/red_main_alert.py --target schedules`).\n\n"
            + f"Stopped: {'; '.join(sorted(problems))}")


def _listing(problems: dict[str, str]) -> str:
    return "\n".join(f"- `{k}`: {problems[k]}" for k in sorted(problems))


# --- effects ----------------------------------------------------------------

class HistoryCut(Exception):
    """The page cap was reached before enough history was read: what was read
    is never taken as complete. `runs` holds what was read."""
    def __init__(self, what: str, runs: list | None = None):
        super().__init__(what)
        self.what, self.runs = what, runs or []


class GitHub:
    """The few REST calls this needs, on the workflow's own token."""
    def __init__(self, repo: str, token: str, *, api: str = "https://api.github.com",
                 _open=urllib.request.urlopen):
        self.repo, self.token, self.api, self._open = repo, token, api, _open

    def call(self, method: str, path: str, body: dict | None = None, *,
             repo: str | None = None, auth: bool = True):
        headers = {"Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(
            f"{self.api}/repos/{repo or self.repo}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers)
        with self._open(req, timeout=30) as resp:
            return json.loads(resp.read() or b"null")

    def workflow_runs(self, workflow: str, repo: str | None = None, *,
                      enough=None, max_pages: int = MAX_PAGES, stop: dict | None = None) -> list[dict]:
        """Completed runs of `workflow` on main, newest first, page by page
        until `enough(runs read so far)` is true, a page is short (the end of
        the history), or `max_pages` pages were read; one page without
        `enough`. `repo` names ANOTHER, public repository (the mirror): this
        workflow's token is scoped to its own repo, so if GitHub refuses it
        there the read is repeated without a token — public run lists need none.
        `stop`, when given, is told why the read stopped: "end" (a short page:
        the history is exhausted), "enough" (the provisional test passed), or
        "one page" (no test)."""
        runs, auth = [], True
        for page in range(1, max_pages + 1):
            path = (f"/actions/workflows/{workflow}/runs"
                    f"?branch=main&status=completed&per_page={PER_PAGE}&page={page}")
            try:
                batch = self.call("GET", path, repo=repo, auth=auth)["workflow_runs"]
            except urllib.error.HTTPError as exc:
                if repo is None or not auth or exc.code not in (401, 403, 404):
                    raise
                auth = False
                batch = self.call("GET", path, repo=repo, auth=False)["workflow_runs"]
            runs += batch
            if len(batch) < PER_PAGE:
                if stop is not None:
                    stop["by"] = "end"
                return runs
            if enough is None or enough(runs):
                if stop is not None:
                    stop["by"] = "one page" if enough is None else "enough"
                return runs
        raise HistoryCut(f"the run history of {workflow}", runs)

    def _issues(self, query: str, max_pages: int = 20) -> list[dict]:
        out = []
        for page in range(1, max_pages + 1):
            batch = self.call("GET", f"/issues?{query}&per_page={PER_PAGE}&page={page}")
            out += [i for i in batch if "pull_request" not in i]
            if len(batch) < PER_PAGE:
                return out
        raise HistoryCut("the issues")

    def _read(self, path: str, repo: str | None) -> dict | None:
        """GET `path`; None on 404. For ANOTHER repository (the public mirror)
        a refusal of this workflow's token is retried without one."""
        try:
            return self.call("GET", path, repo=repo)
        except urllib.error.HTTPError as exc:
            if repo is not None and exc.code in (401, 403, 404):
                try:
                    return self.call("GET", path, repo=repo, auth=False)
                except urllib.error.HTTPError as again:
                    if again.code == 404:
                        return None
                    raise
            if exc.code == 404:
                return None
            raise

    def workflow_info(self, file: str, repo: str | None = None) -> dict | None:
        """GitHub's record of the workflow (state, created_at); None if it has none."""
        return self._read(f"/actions/workflows/{file}", repo)

    def newest_scheduled_run(self, file: str, repo: str | None = None) -> dict | None:
        """The newest run the schedule started, in any status; None if none."""
        got = self._read(f"/actions/workflows/{file}/runs?event=schedule&per_page=1", repo)
        if got is None:
            raise urllib.error.HTTPError(file, 404, "workflow runs not found", None, None)
        runs = got["workflow_runs"]
        return runs[0] if runs else None

    def newest_scheduled_in_all_runs(self, file: str, repo: str | None = None) -> dict | None:
        """The same, looked for in the newest 100 runs of every kind."""
        got = self._read(f"/actions/workflows/{file}/runs?per_page={PER_PAGE}", repo) or {}
        return max((r for r in got.get("workflow_runs", []) if r["event"] == "schedule"),
                   key=lambda r: _at(r["created_at"]), default=None)

    def issue_comments(self, number: int, max_pages: int = 20) -> list[dict]:
        """Every comment of the issue, oldest first, page by page to the end;
        a listing cut at `max_pages` raises HistoryCut."""
        out = []
        for page in range(1, max_pages + 1):
            batch = self.call("GET", f"/issues/{number}/comments?per_page={PER_PAGE}&page={page}")
            out += batch
            if len(batch) < PER_PAGE:
                return out
        raise HistoryCut(f"the comments of issue {number}")

    def edit_body(self, number: int, body: str) -> None:
        self.call("PATCH", f"/issues/{number}", {"body": body})

    def ci_runs(self) -> list[dict]:
        return self.workflow_runs(CI.workflow)

    def issues_since(self, title: str, since: datetime) -> list[dict]:
        """The issues with this title, open or closed, updated since `since`."""
        stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        return [i for i in self._issues(f"state=all&since={stamp}") if i["title"] == title]

    def issues_titled(self, prefix: str, since: datetime) -> list[dict]:
        """The issues whose title starts with `prefix`, open or closed, updated
        since `since`."""
        stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        return [i for i in self._issues(f"state=all&since={stamp}") if i["title"].startswith(prefix)]

    def open_issue(self, title: str) -> dict | None:
        return next((i for i in self._issues("state=open") if i["title"] == title), None)

    def fault_issues(self) -> list[dict]:
        """The open issues labelled FAULT_LABEL, every page to the end: a short
        list of its own, independent of the issue listing that may be cut. A
        listing that cannot be read to its end raises (HistoryCut, or GitHub's
        own error)."""
        return self._issues(f"state=open&labels={FAULT_LABEL}")

    def ensure_fault_label(self) -> None:
        """Confirm FAULT_LABEL exists: read it; on 404 create it (422 there means
        another run just did). Anything else raises: the label is not confirmed."""
        try:
            self.call("GET", f"/labels/{FAULT_LABEL}")
            return
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
        try:
            self.call("POST", "/labels", {"name": FAULT_LABEL, "color": "b60205",
                                          "description": "red-main could not read enough history"})
        except urllib.error.HTTPError as exc:
            if exc.code != 422:
                raise

    def add_labels(self, number: int, labels: list[str]) -> list:
        """Add labels to an issue; GitHub answers with the issue's labels."""
        return self.call("POST", f"/issues/{number}/labels", {"labels": labels}) or []

    def create_issue(self, title: str, body: str, owner: str, labels: list[str] | None = None) -> dict:
        return self.call("POST", "/issues", {"title": title, "body": body, "assignees": [owner],
                                             **({"labels": labels} if labels else {})})

    def comment(self, number: int, body: str) -> None:
        self.call("POST", f"/issues/{number}/comments", {"body": body})

    def close(self, number: int) -> None:
        self.call("PATCH", f"/issues/{number}", {"state": "closed"})


def send(msg: EmailMessage, *, user: str, password: str, _smtp=smtplib.SMTP) -> dict:
    """Send `msg`; return the server's refusal map (the recipients it refused
    while accepting others). A refusal of every recipient raises."""
    # 587 + STARTTLS, the same path the server's digest uses.
    with _smtp("smtp.gmail.com", 587, timeout=30) as s:
        s.starttls(context=ssl.create_default_context())   # without it, no certificate or name check
        s.login(user, password)
        return s.send_message(msg) or {}


def _mail_error(exc: Exception) -> str:
    """What a log may say of a failed email: the exception's class and the
    server's numbers. Never its text, which can hold an address."""
    try:
        if isinstance(exc, smtplib.SMTPRecipientsRefused):
            codes = [int(code) for code, _ in exc.recipients.values()]
        else:
            codes = [int(exc.smtp_code)] if hasattr(exc, "smtp_code") else []
    except Exception:           # noqa: BLE001 — a malformed answer has no number to show
        codes = []
    return type(exc).__name__ + (f" (SMTP codes {codes})" if codes else "")


def notify(kind: str, facts: dict, env: dict, *, required: bool = False,
           target: Target = CI, _smtp=smtplib.SMTP) -> bool:
    """Send one alert email. True = sent, or skipped because email is not set up;
    False = failed. With required=True (a drill) "not set up" is a failure too:
    a drill exists to prove delivery, so it may not pass without sending. Sent
    means the server accepted the OPERATOR's address (ALERT_EMAIL_TO): a refusal
    of it is a failure even when the alert account's copy (Cc) was accepted, and
    a refused Cc alone is not. Every target, every email."""
    user, password, to = (env.get(k, "") for k in
                          ("ALERT_SMTP_USER", "ALERT_SMTP_PASSWORD", "ALERT_EMAIL_TO"))
    if not (user and password and to):
        if required:
            print("[red-main] EMAIL-NOT-CONFIGURED (ALERT_* secrets missing) — "
                  "a required email (a drill, or the scheduled-workflows target) cannot be sent")
            return False
        print("[red-main] email not configured (ALERT_* secrets missing) — skipped")
        return True
    try:
        refused = send(build_email(kind, facts, sender=user, to=to, target=target),
                       user=user, password=password, _smtp=_smtp)
    except Exception as exc:  # noqa: BLE001 — report it; the issue is already filed
        print(f"[red-main] EMAIL-FAILED ({kind}): {_mail_error(exc)}")
        return False
    operator = {a.lower() for _, a in getaddresses([to]) if a}
    if any(str(k).lower() in operator for k in refused):
        print(f"[red-main] EMAIL-FAILED ({kind}): the server refused the operator's address "
              "(the alert account's copy may have gone)")
        return False
    print(f"[red-main] email sent: {kind}")
    return True


def report_late(gh: GitHub, env: dict, streak: list[dict], ended_by: dict, *,
                owner: str, now: datetime, target: Target, start_known: bool = True,
                _smtp=smtplib.SMTP) -> bool:
    """One red streak no one was told of, told now, in order: the issue is
    opened (naming every run of the streak) and the red email sent; then the
    issue is closed at the success that ended it and the green email sent.
    `start_known` is False when no success precedes the streak in GitHub's
    listing: its first red run may be older than the oldest one listed."""
    latest, first = streak[0], streak[-1]
    began = first["created_at"] + ("" if start_known else " or earlier")
    facts = {"sha": latest["head_sha"], "run_url": latest["html_url"],
             "first_red_at": began, "first_red_sha": first["head_sha"],
             "failed_runs": len(streak), "days": days_red(first["created_at"], now), "late": True}
    runs = "\n".join(f"- {r['html_url']} ({r['conclusion']}, {r['created_at']})" for r in streak)
    issue = gh.create_issue(
        target.title,
        f"{target.subject} failed, and a newer run was already green when red-main "
        f"read it (register T-38), so this is reported late and closed at once.\n\n"
        f"Failed runs (as GitHub lists them):\n{runs}\n\n- First red run: {began} "
        f"{_commit(target, first['head_sha'], '`')}\n- Green again: {ended_by['html_url']}", owner)
    facts["issue_url"] = issue["html_url"]
    print(f"[red-main] {target.label}: a red streak of {len(streak)} run(s) since "
          f"{began} was never reported; reporting it late")
    if not notify("email_red", facts, env, target=target, _smtp=_smtp):
        print(f"[red-main] {target.label}: the late red email failed; the issue stays open "
              "and nothing more is reported late in this run")
        return False
    gh.comment(issue["number"], _green_at(target, ended_by["head_sha"], ended_by["html_url"]))
    gh.close(issue["number"])
    green = {"sha": ended_by["head_sha"], "run_url": ended_by["html_url"], "issue_url": issue["html_url"]}
    return notify("email_green", green, env, target=target, _smtp=_smtp)


def report_late_summary(gh: GitHub, env: dict, missed: list[tuple[list[dict], dict]], *,
                        owner: str, target: Target, start_known: bool = True,
                        _smtp=smtplib.SMTP) -> bool:
    """The streaks beyond MAX_LATE, told once: one issue naming every run of
    them, closed once its email is sent, and one email. `start_known` is
    False when the oldest of them is the oldest decisive run read: it may
    have begun earlier."""
    lines = [f"- {r['html_url']} ({r['conclusion']}, {r['created_at']})"
             for streak, _ in missed for r in reversed(streak)]
    oldest = missed[0][0][-1]
    issue = gh.create_issue(
        target.title,
        f"{len(missed)} more red streaks of {target.subject} were never reported when "
        f"they happened (register T-38); each ended green. Reported here in one issue, "
        f"closed once its email is sent.\n\nFailed runs, oldest first:\n" + "\n".join(lines), owner)
    print(f"[red-main] {target.label}: {len(missed)} more unreported red streaks; one summary")
    if not notify("email_late_summary",
                  {"streaks": len(missed),
                   "first_red_at": oldest["created_at"] + ("" if start_known else " or earlier"),
                   "run_url": oldest["html_url"], "issue_url": issue["html_url"]},
                  env, target=target, _smtp=_smtp):
        print(f"[red-main] {target.label}: the summary email failed; its issue stays open")
        return False
    gh.close(issue["number"])
    return True


def history_title(target: Target) -> str:
    return f"red-main could not read enough history for {target.name}"


def _run_url(env: dict) -> str:
    return (f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{env.get('GITHUB_REPOSITORY', '')}"
            f"/actions/runs/{env.get('GITHUB_RUN_ID', '')}")


def _open_fault(gh: GitHub, title: str) -> dict | None:
    return next((i for i in gh.fault_issues() if i.get("title") == title), None)


def _labelled(issue: dict) -> bool:
    return any((l.get("name") if isinstance(l, dict) else l) == FAULT_LABEL
               for l in issue.get("labels") or [])


def history_fault(gh: GitHub, env: dict, what: str, *, target: Target, event: str,
                  owner: str, _smtp=smtplib.SMTP) -> int:
    """A read that hit its page cap, told through its own issue (labelled
    FAULT_LABEL): the first time, the issue is opened and one email sent;
    while it lasts, only the daily schedule comments and reminds. If the open
    fault issues cannot be listed to their end, nothing is done (no issue, no
    email). The run fails (exit 1) every time."""
    print(f"[red-main] {target.label}: could not read enough history ({what}); "
          "late reports skipped; alerts may be missing")
    title = history_title(target)
    facts = {"what": what, "run_url": _run_url(env)}
    try:
        issue = _open_fault(gh, title)
    except Exception as exc:  # noqa: BLE001 — unknown: never a second issue or email
        print(f"[red-main] the open fault issues cannot be listed ({type(exc).__name__}); "
              "nothing more is done about the fault in this run")
        return 1
    if issue is None:
        # FAIL CLOSED: a fault issue a later run cannot find (no label) would
        # be opened, and emailed, again on every run. So the label is
        # confirmed first, and an issue that cannot carry it is closed at once.
        try:
            gh.ensure_fault_label()
        except Exception as exc:  # noqa: BLE001
            print(f"[red-main] the label {FAULT_LABEL} cannot be confirmed ({type(exc).__name__}); "
                  "no fault issue is opened and no email sent in this run")
            return 1
        issue = gh.create_issue(
            title, f"{title}; alerts may be missing.\n\n- What could not be read in full: {what}\n"
            f"- Run: {facts['run_url']}\n\nThis issue is commented once a day while it lasts and "
            "closes itself when a later run reads enough history (`scripts/red_main_alert.py`).",
            owner, labels=[FAULT_LABEL])
        number = issue.get("number")
        if number is None:          # cannot be labelled, closed or found: no email
            print("[red-main] the new fault issue came back without a number: it cannot be "
                  "labelled or closed, and no email is sent")
            return 1
        if not _labelled(issue):
            try:
                labelled = _labelled({"labels": gh.add_labels(number, [FAULT_LABEL])})
            except Exception:  # noqa: BLE001
                labelled = False
            if not labelled:
                print(f"[red-main] the new fault issue could not carry the label {FAULT_LABEL}; "
                      "closing it; no email is sent")
                try:                # the close first, on its own
                    gh.close(number)
                except Exception as exc:  # noqa: BLE001
                    print(f"[red-main] … the close could not be confirmed ({type(exc).__name__}); "
                          "the issue may still be open")
                    return 1
                print("[red-main] … it is closed")
                try:                # then, only once GitHub accepted the close, say so
                    gh.comment(number, f"Closed: the label {FAULT_LABEL} could not be set, "
                                       "so a later run could not find this issue.")
                except Exception as exc:  # noqa: BLE001
                    print(f"[red-main] … closed, but the comment saying why failed ({type(exc).__name__})")
                return 1
        facts["issue_url"] = issue["html_url"]
        notify("email_history_cut", facts, env, target=target, _smtp=_smtp)
    elif event == "schedule":
        facts["issue_url"] = issue["html_url"]
        gh.comment(issue["number"], f"Still cannot read enough history ({what}). Latest: {facts['run_url']}")
        notify("email_history_still", facts, env, target=target, _smtp=_smtp)
    return 1


def history_readable(gh: GitHub, env: dict, *, target: Target, _smtp=smtplib.SMTP) -> bool:
    """Enough history was read: an open fault issue is closed, with one email.
    False when the fault issues cannot be listed (nothing is done) or the
    email fails."""
    try:
        issue = _open_fault(gh, history_title(target))
    except Exception as exc:  # noqa: BLE001
        print(f"[red-main] the open fault issues cannot be listed ({type(exc).__name__})")
        return False
    if issue is None:
        return True
    gh.comment(issue["number"], f"History readable again: {_run_url(env)}")
    gh.close(issue["number"])
    print(f"[red-main] {target.label}: history readable again; its issue is closed")
    return notify("email_history_ok", {"run_url": _run_url(env), "issue_url": issue["html_url"]},
                  env, target=target, _smtp=_smtp)


def run(gh: GitHub, env: dict, *, event: str, drill: bool = False,
        now: datetime | None = None, _smtp=smtplib.SMTP,
        target: Target = CI, watch_repo: str | None = None, trigger: dict | None = None) -> int:
    """Exit code: 0 = done; 1 = an email that should have gone did not.
    `watch_repo` is the repository whose runs are read when it is not the one
    the issue is filed in (the public mirror). `trigger` is the run that
    started this job (a workflow_run event of this target's workflow)."""
    now = now or datetime.now(timezone.utc)
    owner = env.get("GITHUB_REPOSITORY_OWNER", "")
    if drill:
        issue = gh.create_issue(
            DRILL_TITLE, "A drill of the red-main alert. Nothing is wrong. "
            "This issue is opened and closed by the drill itself.", owner)
        ok = notify("drill", {"issue_url": issue["html_url"]}, env,
                    required=True, _smtp=_smtp)
        gh.comment(issue["number"], "Drill email sent." if ok else
                   "Drill email NOT sent (not configured, or SMTP failed) — see the run log.")
        gh.close(issue["number"])
        print(f"[red-main] drill done: {issue['html_url']}")
        return 0 if ok else 1

    since = now - timedelta(days=LOOKBACK_DAYS)
    cut = None
    unreadable = None
    eligible = None                    # the target's counts, once its module has loaded
    if target.counts is not None:
        try:
            target.counts({"conclusion": "failure"})      # loads the module: a red always counts
            eligible = target.counts
        except KickerUnreadable as exc:
            # The window cannot be read, so no green run can be judged: only red
            # runs count (the issue opens or stays open, never closes), and this
            # run of red-main fails, which its own heartbeat reports. The read
            # stops on the plain rule then (no green can count, so none could
            # ever stop it), and no close request can follow from it.
            unreadable = str(exc)
            print(f"[red-main] {target.label}: scripts/{getattr(target.counts, 'script', '?')} could not "
                  f"be loaded ({unreadable}); green runs count as nothing, red runs still count")
    stop: dict = {}
    try:
        runs = gh.workflow_runs(target.workflow, watch_repo, stop=stop,
                                enough=lambda rs: enough_history(rs, since, eligible))
    except HistoryCut as exc:
        runs, cut = exc.runs, exc.what
    rerun_ok = True
    ambiguous = None
    if target.by_attempt:
        # a row without its URL gets it back first (the listed row's for its id,
        # else the link built from the repository and the id), so C1, the
        # ambiguous check and the incident all read the run by its link
        urls = {r["id"]: r["html_url"] for r in [*runs, *([trigger] if trigger else [])]
                if type(r.get("id")) is int and r.get("html_url")}
        runs, trigger = with_urls(runs, urls, env), (with_urls([trigger], urls, env)[0] if trigger else None)
        found = reruns(runs, trigger)          # before reconcile_attempt can drop either
        rerun_ok = report_reruns(gh, env, found, target=target, owner=owner, since=since,
                                 now=now, _smtp=_smtp)
        ambiguous = ambiguous_failure(runs, trigger) or unstarted_failure(runs, trigger)
        runs, trigger = reconcile_attempt(runs, trigger)
        runs, trigger = by_attempt(runs), (by_attempt([trigger])[0] if trigger else None)
    runs = with_trigger(runs, trigger)
    if target.by_attempt and cut is None and stop.get("by") == "enough" \
            and not enough_history(runs, since, eligible):
        # THE PROOF AND THE CLOSE DECISION AGREE (Codex, ERCOT kicker design
        # rounds 2-4). The read stopped on a provisional test of the rows as
        # listed. Re-checked here on the list the decision reads (attempts
        # reconciled, the triggering event added, placed by attempt start, the
        # counts applied), the counted success that stopped the read may no
        # longer be the oldest decisive run: a newer attempt's event replaced
        # it, or a re-run moved it ahead of a red. Then the history is a cut,
        # never complete. A read that ended on a short page is exhausted, and
        # complete however young (a new kicker's first days).
        cut = f"the run history of {target.workflow} (its stopping run moved once attempts were reconciled)"
    if target.counts is not None:
        runs = ([r for r in runs if eligible(r)] if eligible is not None else
                [r for r in runs if r.get("conclusion") != "success"])
    state = main_state(runs)
    known = True                       # whether the target's open issue could be known
    try:
        issue = gh.open_issue(target.title)
    except HistoryCut as exc:
        issue, known, cut = None, False, cut or exc.what
    issues: list[dict] = []
    if cut is None and runs:
        try:
            issues = gh.issues_since(target.title, min(since, _at(runs[-1]["created_at"])))
        except HistoryCut as exc:
            cut = exc.what
    # ORDER: the target's own handling first, whenever its open issue is
    # knowable; then the fault path. Each in its own guard: a failure of one
    # never suppresses the other, and the run fails if either did.
    ok = True
    if target.by_attempt and known:
        # the manual close: handled on every pass, even with no decisive run
        try:
            ok = _manual(gh, env, runs, state, issue, issues, cut, since=since, now=now, event=event,
                         owner=owner, target=target, ambiguous=ambiguous, _smtp=_smtp)
        except Exception as exc:  # noqa: BLE001 — reported; the fault path still runs
            print(f"[red-main] {target.label}: the alert itself failed ({type(exc).__name__}: "
                  f"{str(exc)[:160]})")
            ok = False
    elif state is None:
        print(f"[red-main] no decisive {target.workflow} run for {target.label} "
              "yet — nothing to do")
    elif known:
        try:
            ok = _ordinary(gh, env, runs, state, issue, issues, cut, since=since, now=now,
                           event=event, owner=owner, target=target, _smtp=_smtp)
        except Exception as exc:  # noqa: BLE001 — reported; the fault path still runs
            print(f"[red-main] {target.label}: the alert itself failed ({type(exc).__name__}: "
                  f"{str(exc)[:160]})")
            ok = False
    try:
        fault_ok = (history_fault(gh, env, cut, target=target, event=event, owner=owner,
                                  _smtp=_smtp) == 0) if cut else \
            history_readable(gh, env, target=target, _smtp=_smtp)
    except Exception as exc:  # noqa: BLE001
        print(f"[red-main] the history fault could not be handled ({type(exc).__name__})")
        fault_ok = False
    return 0 if ok and fault_ok and known and unreadable is None and rerun_ok else 1


def reruns(runs: list[dict], trigger: dict | None) -> list[tuple[str, int, str | None]]:
    """Every run read here, the listed rows AND the completion event, whose
    `run_attempt` is a whole number above 1, as (run URL, its highest attempt
    seen, when the run was first created), by URL. Read before
    reconcile_attempt, which may drop either, and before by_attempt, which
    moves `created_at`."""
    seen: dict[str, tuple[int, str | None]] = {}
    for r in [*runs, *([trigger] if trigger else [])]:
        a, url = r.get("run_attempt"), r.get("html_url")
        if type(a) is int and a > 1 and isinstance(url, str) and url:
            best, created = seen.get(url, (0, None))
            seen[url] = (max(a, best), created or r.get("created_at"))
    return [(url, a, created) for url, (a, created) in sorted(seen.items())]


RERUN_SENT = "red-main: the C1 email for this re-run was sent."
RERUN_PENDING_DAYS = 30            # how far back a re-run issue whose email never went is looked for


def _sent_record(comment: dict) -> bool:
    """A delivery record: posted by red-main's own token identity, never
    edited, and exactly RERUN_SENT (as _record, for the schedules target). A
    person's look-alike comment, or an edited record, is not one."""
    return ((comment.get("user") or {}).get("login") == RED_MAIN_LOGIN
            and comment.get("created_at") is not None
            and comment.get("updated_at") == comment.get("created_at")
            and (comment.get("body") or "").strip() == RERUN_SENT)


def _by_red_main(issue: dict) -> bool:
    """Filed by red-main's own token identity: a person's look-alike issue is
    never trusted."""
    return (issue.get("user") or {}).get("login") == RED_MAIN_LOGIN


def _run_link(env: dict, run_id: str) -> str | None:
    """The run's link, built from this repository (GitHub's own environment)
    and the run id: never taken from an issue's text."""
    repo = env.get("GITHUB_REPOSITORY") or ""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return None
    return f"{env.get('GITHUB_SERVER_URL') or 'https://github.com'}/{repo}/actions/runs/{run_id}"


def rerun_prefix(target: Target) -> str:
    return f"A re-run of {target.workflow}, which INFRA.md forbids (C1): run "


def rerun_title(target: Target, url: str, attempt: int) -> str:
    """Neutral: it says nothing of the target's state."""
    return (f"A re-run of {target.workflow}, which INFRA.md forbids (C1): "
            f"run {url.rstrip('/').rsplit('/', 1)[-1]}, attempt {attempt}")


def report_reruns(gh: GitHub, env: dict, found: list[tuple[str, int, str | None]], *,
                  target: Target, owner: str, since: datetime, now: datetime,
                  _smtp=smtplib.SMTP) -> bool:
    """For a target placed by attempt: each re-run is told once, whether or not
    the target's own issue is open: its own issue (titled by the run and the
    attempt, so a later attempt is told again) and one email, which must be
    delivered (a missing email setup is a failure, as for a drill). The issue
    is looked up from the run's first creation (or `since`, if earlier), so the
    same re-run never gets a second issue while the run is listed. The email
    counts as told only once delivered: red-main's own unedited comment,
    RERUN_SENT, records it (_sent_record). Every pass also reads this target's
    re-run issues of the last RERUN_PENDING_DAYS, whatever the run listing
    holds, and sends the email of any without that record: a re-run seen only
    in a completion event is still told once email works again. Only issues
    red-main itself filed count, in both lookups; the sweep's link is built
    from this repository and the run id in the title, never from the issue's
    text. False when something could not be read, filed or sent."""
    ok, seen = True, set()
    for url, attempt, created in found:
        title = rerun_title(target, url, attempt)
        seen.add(title)
        print(f"[red-main] {target.label}: C1 broken: {url} is at attempt {attempt} (a Re-run)")
        try:
            look_from = min(since, _at(created)) if created else since
        except (TypeError, ValueError, AttributeError):
            look_from = since
        try:
            known = [i for i in gh.issues_since(title, look_from) if _by_red_main(i)]
            if known:
                issue = known[0]
                if _delivered(gh, issue):
                    continue                     # filed and emailed: told
                print(f"[red-main] {target.label}: its issue exists but the C1 email was never "
                      "recorded as sent; sending it now")
            else:
                issue = gh.create_issue(
                    title, f"A run of `{target.workflow}` was re-run: {url} is at attempt {attempt}. "
                    "INFRA.md's rule C1 forbids Re-run on this workflow: red-main places its runs by "
                    "attempt and cannot vouch for its issue's state after one. Check the run and the "
                    f"issue \"{target.title}\" by hand, then close this issue "
                    "(`scripts/red_main_alert.py`).", owner)
        except Exception as exc:  # noqa: BLE001 — reported; the run fails
            print(f"[red-main] {target.label}: the re-run of {url} could not be filed "
                  f"({type(exc).__name__})")
            ok = False
            continue
        ok = _deliver(gh, env, issue, url, attempt, target=target, _smtp=_smtp) and ok
    try:
        pending = gh.issues_titled(rerun_prefix(target), now - timedelta(days=RERUN_PENDING_DAYS))
    except Exception as exc:  # noqa: BLE001
        print(f"[red-main] {target.label}: the re-run issues could not be listed "
              f"({type(exc).__name__}); an undelivered C1 email may wait")
        return False
    for issue in pending:
        title = issue.get("title") or ""
        if title in seen or not _by_red_main(issue):
            continue                             # handled above, or not red-main's: never trusted
        # the WHOLE title, in rerun_title's exact format: a valid-looking tail
        # after anything else never names the run
        m = re.fullmatch(re.escape(rerun_prefix(target)) + r"([1-9][0-9]*), attempt ([1-9][0-9]*)", title)
        url = _run_link(env, m.group(1)) if m else None
        try:
            if _delivered(gh, issue):
                continue
        except Exception as exc:  # noqa: BLE001
            print(f"[red-main] {target.label}: the comments of {issue.get('html_url')} could not "
                  f"be read ({type(exc).__name__})")
            ok = False
            continue
        if m is None or url is None:
            print(f"[red-main] {target.label}: {issue.get('html_url')}: no run id in its title, or "
                  "no repository to link it to; its C1 email cannot be sent")
            ok = False
            continue
        print(f"[red-main] {target.label}: {issue.get('html_url')}'s C1 email was never recorded "
              "as sent; sending it now")
        ok = _deliver(gh, env, issue, url, int(m.group(2)), target=target, _smtp=_smtp) and ok
    return ok


def _delivered(gh: GitHub, issue: dict) -> bool:
    return any(_sent_record(c) for c in gh.issue_comments(issue["number"]))


def _deliver(gh: GitHub, env: dict, issue: dict, url: str, attempt: int, *, target: Target,
             _smtp=smtplib.SMTP) -> bool:
    """Send the C1 email and record its delivery on the issue. False when it
    was not sent, or sent but not recorded (a later pass then sends it again)."""
    sent = notify("email_rerun", {"run_url": url, "attempt": attempt,
                                  "issue_url": issue["html_url"]},
                  env, required=True, target=target, _smtp=_smtp)
    if sent:
        try:
            gh.comment(issue["number"], RERUN_SENT)
        except Exception as exc:  # noqa: BLE001 — the next pass sends it again
            print(f"[red-main] {target.label}: the C1 email was sent but could not be "
                  f"recorded ({type(exc).__name__}); a later pass sends it again")
            sent = False
    return sent


def reconcile_attempt(runs: list[dict], trigger: dict | None) -> tuple[list[dict], dict | None]:
    """For a target placed by attempt (the kicker): the event that started
    this job and a listed row of the SAME run are one run at two attempts,
    and only the newer one may count. The event wins when its `run_attempt`
    is newer or equal (it is GitHub's word as that attempt completed), and
    replaces the row; the listed row wins when its attempt is newer, and the
    event is dropped. An attempt that is not a whole number counts as unknown:
    an event whose attempt is unknown never replaces a listed row with a
    numeric one (attempt_no: a whole number of at least 1) (that row stays; a failure it would hide is reported apart, by
    ambiguous_failure); otherwise the event wins. A trigger matching no listed
    row is returned as it was, for with_trigger to add."""
    if not trigger:
        return runs, trigger
    same = [r for r in runs if same_run(r, trigger)]
    if not same:
        return runs, trigger

    attempt = attempt_no                     # the one validation: a whole number of at least 1
    newest_listed = max((attempt(r) for r in same if attempt(r) is not None), default=None)
    if newest_listed is not None and (attempt(trigger) is None or newest_listed > attempt(trigger)):
        return runs, None
    won = dict(same[0], **trigger)
    # A winning event never inherits an OLDER attempt's start. When its own is
    # unreadable (absent, null, empty, malformed), a listed row at this SAME
    # attempt with a readable start gives the run that start, its own, so an
    # unreadable event value never erases it; with no such row the run has no
    # readable start (a green counts as nothing for a kicker; a red is
    # unstarted_failure).
    if trusted_start(trigger) is None:
        own = next((r for r in same if attempt(r) is not None and attempt(r) == attempt(trigger)
                    and trusted_start(r) is not None), None)
        won["run_started_at"] = own["run_started_at"] if own is not None else trigger.get("run_started_at")
    return [r for r in runs if not any(r is x for x in same)] + [won], None


def unstarted_failure(runs: list[dict], trigger: dict | None) -> dict | None:
    """A failure event with no readable start of its own that cannot be placed
    in time (Codex, ERCOT kicker design round 3; review round 1). It never
    borrows an OLDER attempt's start, and its creation time is not where it
    ran: an old run re-run today would sort by its first creation, perhaps
    outside the lookback, and its red be lost. So it is reported as a failure
    red-main cannot place (UNPLACED), whether or not its run is listed. Not
    when a listed row of the same run is at a NEWER attempt (the event does
    not win), when the listed row is at the SAME attempt with a readable start
    (that start is this attempt's own), or when its attempt is unknown and a
    numeric row is listed (ambiguous_failure's case)."""
    if not trigger or trigger.get("conclusion") not in RED or trusted_start(trigger) is not None:
        return None
    same = [r for r in runs if same_run(r, trigger)]
    a = attempt_no(trigger)
    numeric = [r for r in same if attempt_no(r) is not None]
    newest_listed = max((attempt_no(r) for r in numeric), default=None)
    if newest_listed is not None and (a is None or newest_listed > a):
        return None
    if a is not None and any(attempt_no(r) == a and trusted_start(r) is not None for r in same):
        return None
    listed = same[0] if same else {}
    return dict(trigger, html_url=trigger.get("html_url") or listed.get("html_url"),
                id=trigger.get("id", listed.get("id")))


def same_run(a: dict, b: dict) -> bool:
    """One run: the same whole-number id, or the same non-empty URL (two rows
    that both lack one are never the same run for that)."""
    return ((type(a.get("id")) is int and a.get("id") == b.get("id"))
            or (bool(a.get("html_url")) and a.get("html_url") == b.get("html_url")))


def with_urls(runs: list[dict], urls: dict, env: dict) -> list[dict]:
    """A run left without its URL (the completion event carries none and won the
    reconciliation) gets it back for the incident: the listed row's for the same
    id, else the link built from this repository and the id."""
    return [r if r.get("html_url") or type(r.get("id")) is not int else
            dict(r, html_url=urls.get(r["id"]) or _run_link(env, str(r["id"]))) for r in runs]


def by_attempt(runs: list[dict]) -> list[dict]:
    """The runs placed in time by their latest attempt's start: `created_at`
    becomes `run_started_at` (when there is one), and the list is newest first
    by it. Every later step (the state, the streaks, the dates in the emails)
    then reads the attempt's time."""
    def when(r: dict) -> str:
        if trusted_start(r) is not None:     # the one validation: readable, with a zone
            return r["run_started_at"]
        return r.get("created_at")           # no readable attempt start: where it was created
    moved = [dict(r, created_at=when(r)) for r in runs]
    return sorted(moved, key=lambda r: _at(r["created_at"]), reverse=True)


# --- targets placed by attempt: the manual close ---------------------------
# For the kicker and the token-route check red-main never closes the issue and
# never sends the green email: a person checks a green run and closes it. What
# red-main does instead: each pass writes every red run it must report into ONE
# batch (one create, or one body edit of the open issue, its "incident"), with a
# red-pending line of delivery keys; the red email for those keys is retried on
# every pass until red-main's own comment records it delivered; a counted green
# later than the latest reported red sends one check-and-close request; a red
# after that request is reported at once; and the daily schedule sends one
# reminder while the incident is open.

RED_PENDING = re.compile(r"<!-- red-main red-pending: ([^<>]*?) -->")
RED_AGAIN = re.compile(r"<!-- red-main red-again: ([^<>]*?) -->")
UNPLACED_START_LINE = re.compile(r"<!-- red-main unplaced-start: ([^<>]*?) -->")
UNPLACED = "red-main cannot place this failure: its attempt is unreadable"
UNPLACED_START = "red-main cannot place this failure: its attempt's start is unreadable"
RED_SENT_HEAD = "red-main: the red email was sent for "
_CHECK = re.compile(r"red-main: check-and-close (pending|sent) for green (\S+) "
                    r"\(attempt ([1-9][0-9]*|unknown)\) started (\S+)\.")
_RED_LINE = re.compile(r"^- (?:Latest failing run: )?(https?://[^\s()<>`'\"]+)(.*)$", re.M)
_RED_TAG = re.compile(r" \(attempt (?:[1-9][0-9]*|unknown), (?:failure|timed_out|startup_failure), "
                      r"([^,)\s]+)[,)]")
MANUAL_NOTE = ("For this target red-main never closes this issue: a person checks a green run on main "
               "and closes it (a green run that counts sends a check-and-close request). Commented "
               "once a day while it is open (`scripts/red_main_alert.py`).")


class Check(NamedTuple):
    """A check-and-close record: red-main's own comment, pending or sent."""
    kind: str
    url: str
    attempt: str
    start: datetime


def trusted_start(run: dict) -> datetime | None:
    """The run's latest attempt start (`run_started_at`), when it reads with a zone."""
    try:
        t = _at(run["run_started_at"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return t if t.tzinfo is not None else None


def started_after(run: dict, when: datetime) -> bool:
    """Did the run's latest attempt start after `when`? By its start; when that
    cannot be read, by its creation, which no attempt starts before (so a
    creation after `when` proves it). Neither readable: not shown."""
    t = trusted_start(run)
    if t is not None:
        return t > when
    try:
        created = _at(run["created_at"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    return created.tzinfo is not None and created > when


def run_key(run: dict, *, unknown: bool = False) -> str:
    """The delivery key: `<id>@<attempt>`, or `<id>@unknown` when the attempt
    cannot be read, so a record for attempt 1 never pays for attempt 2."""
    rid = run.get("id")
    ident = str(rid) if type(rid) is int else (run.get("html_url") or "?")
    a = None if unknown else attempt_no(run)
    return f"{ident}@{a if a is not None else 'unknown'}"


def red_line(target: Target, run: dict, *, ambiguous: bool = False) -> str:
    """A failed-run line of the body: the run, tagged by its attempt, its
    conclusion and its start (the reported red that M.6 compares with)."""
    if ambiguous:
        a = attempt_no(run)
        if a is not None:                # the attempt is known; its START is what cannot be read
            return (f"{run.get('html_url') or 'a run with no link'} (attempt {a}, {run.get('conclusion')}, "
                    f"start unknown) — {UNPLACED_START}")
        return (f"{run.get('html_url') or 'a run with no link'} (attempt unknown, {run.get('conclusion')}, "
                f"event) — {UNPLACED}")
    a, start = attempt_no(run), trusted_start(run)
    return (f"{run['html_url']} (attempt {a if a is not None else 'unknown'}, {run.get('conclusion')}, "
            f"{start.isoformat() if start else 'start unknown'}) {_commit(target, run.get('head_sha', ''), '`')}")


def pending_keys(body: str) -> set[str]:
    return {k for m in RED_PENDING.finditer(body or "") for k in m.group(1).split()}


def _own(comment: dict) -> bool:
    """Posted by red-main's own token identity and never edited."""
    return ((comment.get("user") or {}).get("login") == RED_MAIN_LOGIN
            and comment.get("created_at") is not None
            and comment.get("updated_at") == comment.get("created_at"))


def red_sent_keys(comments: list[dict]) -> set[str]:
    """The keys red-main's own unedited RED_SENT records name."""
    out = set()
    for c in comments:
        body = (c.get("body") or "").strip()
        if _own(c) and body.startswith(RED_SENT_HEAD) and body.endswith("."):
            keys = body[len(RED_SENT_HEAD):-1].split(" ")
            if keys and all(keys):
                out |= set(keys)
    return out


def check_records(comments: list[dict]) -> list[Check]:
    out = []
    for c in comments:
        m = _CHECK.fullmatch((c.get("body") or "").strip()) if _own(c) else None
        if m is None:
            continue
        try:
            start = datetime.fromisoformat(m.group(4))
        except ValueError:
            continue
        if start.tzinfo is not None:
            out.append(Check(m.group(1), m.group(2), m.group(3), start))
    return out


def _unresolved(records: list[Check]) -> list[Check]:
    sent = {(r.url, r.attempt, r.start) for r in records if r.kind == "sent"}
    return [r for r in records if r.kind == "pending" and (r.url, r.attempt, r.start) not in sent]


def prompted_start(records: list[Check]) -> datetime | None:
    """The start in the latest prompt record: a CHECK_SENT, or a CHECK_PENDING
    whose delivery is not resolved, whichever is later."""
    return max([r.start for r in records if r.kind == "sent"] + [r.start for r in _unresolved(records)],
               default=None)


def latest_reported_red(body: str) -> tuple[datetime, str] | None:
    """(start, URL) of the latest run named in the body's failed-run lines;
    None when there is none or any one's start cannot be read (a legacy body,
    an ambiguous failure): then no green can be compared with it."""
    if UNPLACED in (body or "") or UNPLACED_START in (body or ""):
        return None                      # an unplaceable failure or start, with a link or without
    best = None
    for m in _RED_LINE.finditer(body or ""):
        tag = _RED_TAG.match(m.group(2))
        try:
            start = datetime.fromisoformat(tag.group(1)) if tag else None
        except ValueError:
            start = None
        if start is None or start.tzinfo is None:
            return None
        if best is None or start > best[0]:
            best = (start, m.group(1))
    return best


def check_text(kind: str, run: dict) -> str:
    a = attempt_no(run)
    return (f"red-main: check-and-close {kind} for green {run['html_url']} "
            f"(attempt {a if a is not None else 'unknown'}) started {trusted_start(run).isoformat()}.")


def ambiguous_failure(runs: list[dict], trigger: dict | None) -> dict | None:
    """A failure that reconcile_attempt would drop: the event says failure but
    its attempt cannot be read, and a listed row of the same run, with a
    numeric attempt, is not red. Returned (with the listed URL when the event
    has none) to be reported as a failure red-main cannot place."""
    if not trigger or trigger.get("conclusion") not in RED or attempt_no(trigger) is not None:
        return None
    same = [r for r in runs if same_run(r, trigger)]
    numeric = [r for r in same if attempt_no(r) is not None]
    if not numeric or max(numeric, key=attempt_no).get("conclusion") in RED:
        return None
    return dict(trigger, html_url=trigger.get("html_url") or numeric[0].get("html_url"),
                id=trigger.get("id", numeric[0].get("id")))


BATCH_HEAD = "red-main: the issue body could not be updated, so this batch is recorded here instead."


def batch_records(comments: list[dict]) -> str:
    """The batches red-main recorded in its own unedited comments when the body
    edit failed: read with the body, they name runs, owe keys and hold requests
    exactly as body lines do."""
    return "\n".join(c["body"] for c in comments if _own(c) and (c.get("body") or "").startswith(BATCH_HEAD))


def _view(issue: dict, extra: str) -> dict:
    """The incident as read: its body, then its batch records."""
    return dict(issue, body=f"{issue.get('body') or ''}\n{extra}") if extra else issue


def _manual(gh: GitHub, env: dict, runs: list[dict], state: dict | None, issue: dict | None,
            issues: list[dict], cut: str | None, *, since: datetime, now: datetime, event: str,
            owner: str, target: Target, ambiguous: dict | None = None, _smtp=smtplib.SMTP) -> bool:
    """The alert of a target placed by attempt (see above). False when a write,
    a record or a required email failed: the next pass does it again."""
    ok = True
    was_open = issue is not None
    comments = gh.issue_comments(issue["number"]) if was_open else []
    sent, records = red_sent_keys(comments), check_records(comments)
    prompted = prompted_start(records)
    extra = batch_records(comments)          # batches whose body edit failed, recorded in comments
    if was_open:
        issues = [i for i in issues if i.get("number") != issue.get("number")] + [_view(issue, extra)]
    # Every other issue of red-main's own (closed incidents) is read once: its
    # check records bound its open time, and its batch records name runs as its
    # body does. A person's issue is never read; an unreadable one is UNREAD.
    bounds: dict = {}
    read = []
    for i in issues:
        n = i.get("number")
        if (was_open and n == issue.get("number")) or n is None or not _by_red_main(i):
            read.append(i)
            continue
        try:
            got = gh.issue_comments(n)
        except Exception as exc:  # noqa: BLE001 — told twice rather than never
            print(f"[red-main] {target.label}: the comments of issue {n} could not be read "
                  f"({type(exc).__name__}); its open time covers no red by overlap")
            bounds[n] = UNREAD
            read.append(i)
            continue
        bounds[n] = prompted_start(check_records(got))
        read.append(_view(i, batch_records(got)))
    issues = read
    maps = [named_attempts(i.get("body") or "") for i in issues]
    told = lambda r: any(named_at(r, n) for n in maps)        # noqa: E731
    fresh = [r for r in reversed(runs) if prompted is not None and r.get("conclusion") in RED
             and started_after(r, prompted)]
    def boundary(i: dict):
        """The issue's latest check record start (the incident's from this
        pass's read, another of red-main's from the read above), or UNREAD."""
        n = i.get("number")
        if was_open and n == issue.get("number"):
            return prompted
        return bounds.get(n)
    batch: dict[str, tuple[dict, bool]] = {}                  # key -> (run, ambiguous), oldest first
    for streak, _ in ([] if cut else missed_streaks(runs, issues, since, by_attempt=True, boundary=boundary)):
        batch.update((run_key(r), (r, False)) for r in reversed(streak) if not told(r))
    batch.update((run_key(r), (r, False)) for r in fresh if not told(r))
    if ambiguous and not told(ambiguous):
        # an unreadable ATTEMPT is keyed <id>@unknown; a readable attempt whose
        # START cannot be read keeps its numeric key (one key, one email line)
        batch[run_key(ambiguous, unknown=attempt_no(ambiguous) is None)] = (ambiguous, True)
    red = bool(state and state["red"])
    opening = "open" in decide(red=red, issue_open=was_open, event=event, manual=True)
    keys = ([run_key(state["latest"])] if opening else []) + list(batch)
    lines = "\n".join(f"- {red_line(target, r, ambiguous=amb)}" for r, amb in batch.values())
    fresh_keys = {run_key(r) for r in fresh}
    again_keys = [k for k, (_, amb) in batch.items() if amb or k in fresh_keys]
    unplaced_keys = [k for k, (r, amb) in batch.items() if amb and attempt_no(r) is not None]
    pending = f"<!-- red-main red-pending: {' '.join(dict.fromkeys(keys))} -->" + (
        f"\n<!-- red-main red-again: {' '.join(again_keys)} -->" if again_keys else "") + (
        f"\n<!-- red-main unplaced-start: {' '.join(unplaced_keys)} -->" if unplaced_keys else "")
    print(f"[red-main] {target.label} is {'RED' if red else 'green' if state else 'undecided'}; "
          f"incident {'open' if was_open else 'none'}; event {event}; {len(batch)} run(s) to report"
          + ("; opening" if opening else ""))
    try:
        if not was_open and (opening or batch):
            head = f"{target.subject} failed, and red-main had not reported it."
            if opening:
                latest, first = state["latest"], state["first_red"]
                oldest = next((r for r in reversed(runs) if r.get("conclusion") in DECISIVE), None)
                head = (f"{target.subject} is failing.\n\n- Latest failing run: {red_line(target, latest)}\n"
                        f"- First red run: {first['created_at']}{' or earlier' if first is oldest else ''} "
                        f"{_commit(target, first['head_sha'], '`')}")
            body = head + (f"\n\nRed runs not reported before (oldest first):\n{lines}"
                           if batch else "") + f"\n\n{MANUAL_NOTE}\n{pending}"
            issue = dict(gh.create_issue(target.title, body, owner), body=body)   # what was written
        elif was_open and batch:
            body = (f"{issue.get('body') or ''}\n\nReported by red-main at {now:%Y-%m-%dT%H:%M:%SZ} "
                    f"(oldest first):\n{lines}\n{pending}")
            try:
                gh.edit_body(issue["number"], body)
                issue["body"] = body
            except Exception as exc:  # noqa: BLE001 — recorded in a comment instead, if that can be
                print(f"[red-main] {target.label}: the issue body could not be updated "
                      f"({type(exc).__name__}); recording the batch in a comment")
                ok = False
                record = f"{BATCH_HEAD}\n{lines}\n{pending}"
                gh.comment(issue["number"], record)
                extra += "\n" + record
    except Exception as exc:  # noqa: BLE001 — nothing recorded: the next pass writes the batch again
        print(f"[red-main] {target.label}: the batch could not be written ({type(exc).__name__}); "
              "the next pass writes it again")
        ok = False
    if issue is None:
        return ok
    reds_told = ok                       # the batch is written (or empty), and below: every owed key delivered
    issue = _view(issue, extra)          # read from here on: the body and the batch records
    known_runs = {run_key(r): r for r in runs}
    known_runs.update((k, r) for k, (r, _) in batch.items())
    owed = pending_keys(issue.get("body")) - sent
    if owed:
        again = ({run_key(r) for r in fresh} | {k for k in owed if k.endswith("@unknown")}
                 | {k for m in RED_AGAIN.finditer(issue.get("body") or "") for k in m.group(1).split()})
        kind = "email_red" if not sent else "email_red_again" if owed & again else "email_red_more"
        listed = sorted(owed, key=lambda k: (k not in known_runs, (known_runs[k].get("created_at") or "")
                                             if k in known_runs else k))
        newest = max((known_runs[k] for k in owed if k in known_runs),
                     key=lambda r: r.get("created_at") or "", default={})
        # a failure whose attempt is known but whose START cannot be read says so
        # in the email too, on the first send and every retry (read from the
        # body's unplaced-start line, so it holds after the run leaves the listing)
        unplaced = {k for m in UNPLACED_START_LINE.finditer(issue.get("body") or "") for k in m.group(1).split()}
        tag = lambda k: (f", failure, start unknown: {UNPLACED_START}" if k in unplaced else "")   # noqa: E731
        facts = {"sha": newest.get("head_sha", ""), "issue_url": issue["html_url"],
                 "runs": "\n".join(f"  {known_runs[k]['html_url']} (attempt {k.rsplit('@', 1)[1]}{tag(k)})"
                                   if k in known_runs else
                                   f"  run {k.rsplit('@', 1)[0]} (attempt {k.rsplit('@', 1)[1]}{tag(k)})"
                                   for k in listed)}
        if opening and kind == "email_red":
            facts.update(first_red_at=state["first_red"]["created_at"], first_red_sha=state["first_red"]["head_sha"])
        if notify(kind, facts, env, required=True, target=target, _smtp=_smtp):
            try:
                gh.comment(issue["number"], f"{RED_SENT_HEAD}{' '.join(sorted(owed))}.")
            except Exception as exc:  # noqa: BLE001 — the next pass sends it again
                print(f"[red-main] {target.label}: the red email was sent but could not be recorded "
                      f"({type(exc).__name__}); a later pass sends it again")
                ok = reds_told = False
        else:
            ok = reds_told = False
    # ORDER: no check-and-close request while a red of this pass is unwritten or
    # undelivered. A request moves the freshness boundary: sent first, it would
    # make that red stale (covered by overlap, or told as "more" not "again").
    reported = latest_reported_red(issue.get("body"))
    green = state["latest"] if state and not state["red"] else None
    if not reds_told and green is not None:
        print(f"[red-main] {target.label}: no check-and-close request in this pass: a red is not "
              "yet written or delivered")
    elif cut and green is not None:
        # A KNOWN HISTORY CUT: a red may be unseen beyond what was read, and
        # still owed. No request goes out while it lasts (nor, below, the
        # "awaiting close" reminder), even after an earlier request; red
        # delivery and the fault alert go on (Codex, ERCOT kicker design).
        print(f"[red-main] {target.label}: no check-and-close request in this pass: the run "
              "history could not be read in full")
    elif green is not None and reported and (start := trusted_start(green)) and start > reported[0] \
            and not any(r.kind == "sent" and r.start > reported[0] for r in records):
        ok = _prompt(gh, env, issue, green, reported[1], records, target=target, _smtp=_smtp) and ok
    if was_open and event == "schedule":
        ok = _remind(gh, env, issue, state, records, now=now, target=target, reds_told=reds_told,
                     cut=cut, _smtp=_smtp) and ok
    return ok


def _prompt(gh: GitHub, env: dict, issue: dict, green: dict, red_url: str, records: list[Check], *,
            target: Target, _smtp=smtplib.SMTP) -> bool:
    """The check-and-close request: CHECK_PENDING first (the boundary is
    recorded before any email), then the email (required), then CHECK_SENT,
    only once the operator's address was accepted."""
    rec = Check("pending", green["html_url"], str(attempt_no(green) or "unknown"), trusted_start(green))
    if rec not in records:
        try:
            gh.comment(issue["number"], check_text("pending", green))
        except Exception as exc:  # noqa: BLE001
            print(f"[red-main] {target.label}: the check-and-close request could not be recorded "
                  f"({type(exc).__name__}); nothing is sent")
            return False
        records.append(rec)
    facts = {"run_url": green["html_url"], "attempt": rec.attempt, "started": rec.start.isoformat(),
             "red_url": red_url, "issue_url": issue["html_url"], "sha": green.get("head_sha", "")}
    if not notify("email_check_and_close", facts, env, required=True, target=target, _smtp=_smtp):
        return False
    try:
        gh.comment(issue["number"], check_text("sent", green))
    except Exception as exc:  # noqa: BLE001 — the next pass sends it again
        print(f"[red-main] {target.label}: the check-and-close email was sent but could not be "
              f"recorded ({type(exc).__name__})")
        return False
    records.append(rec._replace(kind="sent"))
    return True


def _remind(gh: GitHub, env: dict, issue: dict, state: dict | None, records: list[Check], *,
            now: datetime, target: Target, reds_told: bool = True, cut: str | None = None,
            _smtp=smtplib.SMTP) -> bool:
    """Exactly one daily comment and email while the incident is open: still
    red; awaiting a person's close in a delivered, current prompted episode
    (never while the run history is cut: a red may still be owed); or still
    open, with the reason."""
    facts = {"issue_url": issue["html_url"], "days": days_red(issue.get("created_at") or now.isoformat(), now)}
    if state and state["red"]:
        latest, first = state["latest"], state["first_red"]
        facts.update(run_url=latest["html_url"], sha=latest.get("head_sha", ""),
                     first_red_at=first["created_at"], failed_runs=state["failed_runs"],
                     days=days_red(first["created_at"], now))
        gh.comment(issue["number"], f"Still red — day {facts['days']}, {facts['failed_runs']} failed "
                                    f"runs. Latest: {facts['run_url']}")
        return notify("email_still_red", facts, env, target=target, _smtp=_smtp)
    reported = latest_reported_red(issue.get("body"))
    sent = [r for r in records if r.kind == "sent"]
    last = max(sent, key=lambda r: r.start, default=None)
    later_pending = [r for r in _unresolved(records) if last is None or r.start > last.start]
    green = state["latest"] if state else None            # a decisive green (red returned above)
    if reds_told and not cut and green is not None and last is not None and not later_pending \
            and reported and reported[0] < last.start:
        facts.update(run_url=last.url, attempt=last.attempt, started=last.start.isoformat())
        gh.comment(issue["number"], f"Still open, awaiting a person's check and close: green {last.url} "
                                    f"(attempt {last.attempt}) started {facts['started']}.")
        return notify("email_still_awaiting_close", facts, env, target=target, _smtp=_smtp)
    start = trusted_start(green) if green is not None else None
    facts["reason"] = (
        "no decisive run was read" if state is None else
        "a red run is not yet written to this issue or its email not yet delivered; it is tried "
        "again" if not reds_told else
        "the run history could not be read in full (a separate issue says so), so a red run may "
        "be unseen; no green run is offered for closing until it is read again" if cut else
        "a check-and-close request is not yet recorded as delivered; it is sent again" if later_pending else
        "the issue names no failed run red-main can read" if not _RED_LINE.search(issue.get("body") or "") else
        "a reported red run's start cannot be read, so no green run can be compared with it"
        if reported is None else
        "a green run is later than the latest reported red, but its check-and-close request is not "
        "yet recorded; it is tried again" if start is not None and start > reported[0] else
        "no counted green run with a readable start is later than the latest reported red")
    gh.comment(issue["number"], f"Still open, and it needs a person: {facts['reason']}.")
    return notify("email_still_open", facts, env, target=target, _smtp=_smtp)


def _ordinary(gh: GitHub, env: dict, runs: list[dict], state: dict, issue: dict | None,
              issues: list[dict], cut: str | None, *, since: datetime, now: datetime,
              event: str, owner: str, target: Target, _smtp=smtplib.SMTP) -> bool:
    """The target's own alert: late reports (not from a cut history), then the
    current state. False when an email that should have gone did not."""
    ok = True
    oldest = next((r for r in reversed(runs) if r.get("conclusion") in DECISIVE), None)
    if issue is not None and all(i.get("number") != issue.get("number") for i in issues):
        issues = issues + [issue]
    missed = [] if cut else missed_streaks(runs, issues, since)
    for streak, ended_by in missed[:MAX_LATE]:
        if not report_late(gh, env, streak, ended_by, owner=owner, now=now, target=target,
                           start_known=streak[-1] is not oldest, _smtp=_smtp):
            ok, missed = False, []           # a failed late email stops the late reports
            break
    if missed[MAX_LATE:]:
        ok = report_late_summary(gh, env, missed[MAX_LATE:], owner=owner, target=target,
                                 start_known=missed[MAX_LATE][0][-1] is not oldest,
                                 _smtp=_smtp) and ok
    actions = decide(red=state["red"], issue_open=issue is not None, event=event)
    latest = state["latest"]
    facts = {"sha": latest["head_sha"], "run_url": latest["html_url"]}
    if state["red"]:
        first = state["first_red"]
        began = first["created_at"] + ("" if first is not oldest else " or earlier")
        facts.update(first_red_at=began, first_red_sha=first["head_sha"],
                     failed_runs=state["failed_runs"], days=days_red(first["created_at"], now))
    print(f"[red-main] {target.label} is {'RED' if state['red'] else 'green'} at "
          f"{facts['sha'][:7]}; issue {'open' if issue else 'none'}; "
          f"event {event}; actions {actions or 'none'}")
    for action in actions:
        if action == "open":
            issue = gh.create_issue(
                target.title,
                f"{target.subject} is failing.\n\n- Latest failing run: {facts['run_url']}\n"
                f"- First red run: {facts['first_red_at']} {_commit(target, first['head_sha'], '`')}\n\n"
                "This issue is commented once a day while it stays red and closes "
                "itself when it is green again (`scripts/red_main_alert.py`).", owner)
        elif action == "comment":
            gh.comment(issue["number"],
                       f"Still red — day {facts['days']}, {facts['failed_runs']} failed "
                       f"runs. Latest: {facts['run_url']}")
        elif action == "close":
            gh.comment(issue["number"], _green_at(target, facts["sha"], facts["run_url"]))
            gh.close(issue["number"])
        else:
            facts["issue_url"] = issue["html_url"]
            ok = notify(action, facts, env, target=target, _smtp=_smtp) and ok
    return ok


SCHEDULE_EMAIL = {"email_red": "email_stopped", "email_still_red": "email_still_stopped",
                  "email_green": "email_running_again"}


def run_schedules(gh: GitHub, env: dict, *, event: str, root: Path, mirror_repo: str | None,
                  now: datetime | None = None, _smtp=smtplib.SMTP) -> int:
    """The `schedules` target. Exit 0 = done; 1 = an email that should have
    gone did not, or something could not be read (the fault path)."""
    now = now or datetime.now(timezone.utc)
    owner = env.get("GITHUB_REPOSITORY_OWNER", "")
    problems: dict[str, str] = {}
    unread: list[str] = []
    for w in scheduled_workflows(root, mirror_repo):
        if w.error:          # an unreadable schedule is never skipped: the fault path
            print(f"[red-main] schedules: {w.key}: its schedule cannot be read ({w.error})")
            unread.append(f"{w.key} (its schedule: {w.error})")
            continue
        try:
            info = gh.workflow_info(w.file, w.repo)
            newest = gh.newest_scheduled_run(w.file, w.repo) if info is not None else None
        except Exception as exc:  # noqa: BLE001 — unknown is never "running"
            unread.append(f"{w.key} ({type(exc).__name__})")
            continue
        why = judge(w, info, newest, now)
        if why and info is not None and info.get("state") == "active":
            # Stopped by age: GitHub's filtered list has been served days old
            # (2026-12-27). A newer run in either list shows the schedule fired.
            newer = False
            try:
                other = gh.newest_scheduled_in_all_runs(w.file, w.repo)
                if other and (newest is None or _at(other["created_at"]) > _at(newest["created_at"])):
                    newer, again = True, judge(w, info, other, now)
            except Exception as exc:  # noqa: BLE001 — the first answer stands
                print(f"[red-main] schedules: {w.key}: the list of all runs could not be used "
                      f"({type(exc).__name__})")
            if newer:
                print(f"[red-main] schedules: {w.key}: GitHub's list of scheduled runs was out of date "
                      f"(it said {newest['created_at'] if newest else 'none'})")
                newest, why = other, again
        print(f"[red-main] schedules: {w.key}: "
              + (f"STOPPED — {why}" if why else
                 f"running (newest scheduled run {newest['created_at'] if newest else 'none yet'}; "
                 f"threshold {_hours(threshold(w.slots))})"))
        if why:
            problems[w.key] = why
    issue, comments, cut = None, [], None
    if unread:
        cut = "the schedule, state or scheduled runs of " + ", ".join(unread)
    else:
        try:
            issue = gh.open_issue(SCHEDULES.title)
            comments = gh.issue_comments(issue["number"]) if issue is not None else []
        except Exception as exc:  # noqa: BLE001
            cut = f"the open issue or its comments ({type(exc).__name__})"
    if cut:   # a partial read is never taken as "all running": the fault path alone
        try:
            history_fault(gh, env, cut, target=SCHEDULES, event=event, owner=owner, _smtp=_smtp)
        except Exception as exc:  # noqa: BLE001
            print(f"[red-main] the fault could not be handled ({type(exc).__name__})")
        return 1
    try:
        ok = _schedules_ordinary(gh, env, problems, issue, comments, event=event, now=now,
                                 owner=owner, _smtp=_smtp)
    except Exception as exc:  # noqa: BLE001 — reported; the fault path still runs
        print(f"[red-main] schedules: the alert itself failed ({type(exc).__name__}: {str(exc)[:160]})")
        ok = False
    try:
        fault_ok = history_readable(gh, env, target=SCHEDULES, _smtp=_smtp)
    except Exception as exc:  # noqa: BLE001
        print(f"[red-main] the fault issue could not be handled ({type(exc).__name__})")
        fault_ok = False
    return 0 if ok and fault_ok else 1


def _schedules_ordinary(gh: GitHub, env: dict, problems: dict[str, str], issue: dict | None,
                        comments: list[dict], *, event: str, now: datetime, owner: str,
                        _smtp=smtplib.SMTP) -> bool:
    """False when an email that should have gone did not: the run then fails
    and red-main's heartbeat posts /fail. A lost email is reported by the
    heartbeat, not retried (no pending state is kept across runs)."""
    ok, red = True, bool(problems)
    names = "; ".join(sorted(problems))
    facts = {"names": names, "listing": _listing(problems), "run_url": _run_url(env)}
    actions = decide(red=red, issue_open=issue is not None, event=event)
    before = told_set(issue, comments) if issue is not None else None
    if red and issue is not None and before != set(problems):
        # ORDER: the comment (naming the new set) is the record; then the email;
        # then the body. A failed comment raises: no email, the run fails. A body
        # that will not update cannot repeat the email: the comment already told it.
        facts.update(issue_url=issue["html_url"],
                     before="; ".join(sorted(before)) if before is not None else "unknown")
        gh.comment(issue["number"], f"{CHANGE_HEAD} Stopped now:\n{facts['listing']}\n\n"
                                    f"Run: {facts['run_url']}\n\nStopped: {names}")
        ok = notify("email_stopped_changed", facts, env, required=True, target=SCHEDULES,
                    _smtp=_smtp)
        gh.edit_body(issue["number"], schedules_body(problems))
        actions = [a for a in actions if a not in ("comment", "email_still_red")]
    print(f"[red-main] schedules: {len(problems)} stopped; issue {'open' if issue else 'none'}; "
          f"event {event}; actions {actions or 'none'}")
    for action in actions:
        if action == "open":
            issue = gh.create_issue(SCHEDULES.title, schedules_body(problems), owner)
        elif action == "comment":
            facts["days"] = days_red(issue["created_at"], now)
            gh.comment(issue["number"], f"Still stopped — day {facts['days']}:\n{facts['listing']}\n\n"
                                        f"Run: {facts['run_url']}")
        elif action == "close":
            gh.comment(issue["number"], f"Every scheduled workflow runs again: {facts['run_url']}")
            gh.close(issue["number"])
        else:
            facts["issue_url"] = issue["html_url"]
            # required: missing email settings are a lost email too (exit 1, the
            # heartbeat's /fail), on this target only; the other five skip and say so
            ok = notify(SCHEDULE_EMAIL[action], facts, env, required=True, target=SCHEDULES,
                        _smtp=_smtp) and ok
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--drill", action="store_true",
                    help="send a test email and open+close a drill issue")
    ap.add_argument("--target", choices=sorted(TARGETS), default="ci",
                    help="which workflow to watch (default: this repo's CI)")
    ap.add_argument("--repo", default=None,
                    help="OWNER/NAME of the public repository whose runs are "
                         "read; required with --target mirror-verify and --target schedules")
    args = ap.parse_args(argv)
    if args.target in ("mirror-verify", "schedules") and not args.repo:
        ap.error(f"--target {args.target} needs --repo OWNER/NAME (the mirror)")
    env = dict(os.environ)
    gh = GitHub(env["GITHUB_REPOSITORY"], env["GITHUB_TOKEN"],
                api=env.get("GITHUB_API_URL", "https://api.github.com"))
    target = TARGETS[args.target]
    if target is SCHEDULES:
        if args.drill:
            ap.error("--drill is not a schedules run")
        return run_schedules(gh, env, event=env.get("GITHUB_EVENT_NAME", ""),
                             root=Path(__file__).resolve().parents[1], mirror_repo=args.repo)
    return run(gh, env, event=env.get("GITHUB_EVENT_NAME", ""), drill=args.drill,
               target=target, watch_repo=args.repo,
               trigger=triggering_run(env, target, args.repo))


def triggering_run(env: dict, target: Target, watch_repo: str | None) -> dict | None:
    """The run that started this job, from the event payload, if it is a run of
    this target's workflow in the repository this target reads; else None."""
    if env.get("GITHUB_EVENT_NAME") != "workflow_run" or not env.get("GITHUB_EVENT_PATH"):
        return None
    try:
        with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
            wr = json.load(f).get("workflow_run") or {}
    except (OSError, ValueError) as exc:
        print(f"[red-main] the event payload could not be read ({type(exc).__name__}); "
              "the run list alone is used")
        return None
    same_repo = (wr.get("repository") or {}).get("full_name") == (watch_repo or env.get("GITHUB_REPOSITORY"))
    if not same_repo or not str(wr.get("path", "")).endswith(f"/{target.workflow}"):
        return None
    got = {k: wr.get(k) for k in ("id", "conclusion", "created_at", "head_sha", "html_url")}
    for k in ("run_started_at", "run_attempt"):   # targets placed by attempt are judged by them
        if k in wr:
            got[k] = wr[k]
    return got


if __name__ == "__main__":
    sys.exit(main())
