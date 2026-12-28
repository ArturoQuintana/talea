"""The red-main alert: a detector that must be able to fail, repeat, and heal.

Incident 2026-11-10: CI on main was red for 32 days with no alert. These tests
pin the behaviour that would have ended that on day one — the first red opens
an issue and emails; every day after, it says so again; the first green closes
it — and the failure modes of the alert itself (no email config, SMTP down)."""
from __future__ import annotations

import importlib.util
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import private_file

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "red_main_alert", ROOT / "scripts" / "red_main_alert.py")
rma = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rma)

ENV = {"GITHUB_REPOSITORY_OWNER": "owner", "ALERT_SMTP_USER": "alerts@example.test",
       "ALERT_SMTP_PASSWORD": "app-password", "ALERT_EMAIL_TO": "operator@example.test"}
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
NOW_Z = "2026-11-10T12:00:00Z"


def _run(conclusion: str, created: str, sha: str = "a" * 40) -> dict:
    return {"conclusion": conclusion, "created_at": created, "head_sha": sha,
            "html_url": f"https://example.test/runs/{sha[:4]}-{created}"}


RED_32_DAYS = [_run("failure", "2026-11-10T11:00:00Z", "c" * 40),
               _run("cancelled", "2026-11-09T11:00:00Z"),
               _run("failure", "2026-10-20T11:00:00Z"),
               _run("failure", "2026-10-09T15:01:13Z", "b" * 40),
               _run("success", "2026-10-09T10:30:31Z")]
GREEN = [_run("success", "2026-11-11T00:20:00Z", "d" * 40)] + RED_32_DAYS


BOT = {"login": "github-actions[bot]"}
REPO_ENV = {"GITHUB_REPOSITORY": "o/r", "GITHUB_SERVER_URL": "https://github.com"}


def _bot(body: str, login: str = "github-actions[bot]", edited: bool = False) -> dict:
    """A comment as GitHub lists it: who posted it, when, and whether edited."""
    return {"body": body, "user": {"login": login}, "created_at": NOW_Z,
            "updated_at": "2026-11-10T13:00:00Z" if edited else NOW_Z}


class FakeGitHub:
    """`issue` is the open issue, if any; `filed` the issues already filed
    (open or closed) that the late check reads. Issues it creates are filed
    too, numbered 7, 8, …"""
    def __init__(self, runs, issue=None, filed=()):
        self.runs, self.issue, self.log = runs, issue, []
        if issue:                                 # open since long before any run here
            issue.setdefault("created_at", "2026-01-01T00:00:00Z")
            issue.setdefault("closed_at", None)
        for i in filed:                           # filed and closed at NOW unless said
            i.setdefault("created_at", NOW_Z)
            i.setdefault("closed_at", NOW_Z)
        self.filed = list(filed) + ([issue] if issue else [])
    def workflow_runs(self, workflow, repo=None, enough=None, stop=None):
        """All the runs in one read. Why it stopped is `stop_by`: "end" (the
        history is exhausted) unless a test says "enough" (the provisional
        test stopped it), as the real client tells it."""
        self.read = (workflow, repo)
        self.enough = enough
        if stop is not None:
            stop["by"] = getattr(self, "stop_by", "end")
        return self.runs
    def issues_since(self, title, since):
        self.since = since
        return [i for i in self.filed if i["title"] == title     # as GitHub: updated since
                and rma._at(i.get("updated_at") or i["closed_at"] or NOW_Z) >= since]
    def open_issue(self, title):
        return next((i for i in self.filed if i["title"] == title and i.get("closed_at") is None), None)
    def fault_issues(self):                                # the label listing, not the cuttable one
        if getattr(self, "faults_fail", None):
            raise self.faults_fail
        return [i for i in self.filed if i.get("closed_at") is None
                and rma.FAULT_LABEL in (i.get("labels") or [])]
    def ensure_fault_label(self):
        self.log.append(("label", rma.FAULT_LABEL))
        if getattr(self, "label_fails", None):
            raise self.label_fails
    def add_labels(self, number, labels):
        self.log.append(("add-label", number))
        if getattr(self, "add_fails", None):
            raise self.add_fails
        issue = next(i for i in self.filed if i.get("number") == number)
        if not getattr(self, "add_ignored", False):
            issue["labels"] = list(issue.get("labels") or []) + list(labels)
        return [{"name": l} for l in issue["labels"]]
    def create_issue(self, title, body, owner, labels=None):
        self.log.append(("create", title, owner))
        n = 6 + sum(1 for e in self.log if e[0] == "create")
        self.issue = {"number": n, "title": title, "body": body, "created_at": NOW_Z,
                      "user": {"login": "github-actions[bot]"},
                      "closed_at": None, "html_url": f"https://example.test/issues/{n}",
                      "labels": [] if getattr(self, "label_dropped", False) else list(labels or [])}
        self.filed.append(self.issue)
        return self.issue
    def comment(self, number, body):
        if getattr(self, "batch_comment_fails", False) and body.startswith(rma.BATCH_HEAD):
            raise OSError("comments down")
        self.log.append(("comment", number, body))
        for i in self.filed:
            if i.get("number") == number:
                i.setdefault("comments", []).append(_bot(body))
    def issue_comments(self, number):
        self.log.append(("read-comments", number)) if getattr(self, "log_reads", False) else None
        return list(next((i.get("comments") or [] for i in self.filed if i.get("number") == number), []))
    def edit_body(self, number, body):
        self.log.append(("edit", number))
        if getattr(self, "edit_fails", None):
            raise self.edit_fails
        for i in self.filed:
            if i.get("number") == number:
                i["body"] = body
    def issues_titled(self, prefix, since):
        self.titled_since = since
        return [i for i in self.filed if i["title"].startswith(prefix)
                and rma._at(i.get("updated_at") or i["closed_at"] or NOW_Z) >= since]
    def close(self, number):
        self.log.append(("close", number))
        for i in self.filed:
            if i.get("number") == number:
                i["closed_at"] = NOW_Z
        if self.issue and self.issue["number"] == number:
            self.issue = None


class FakeSMTP:
    sent: list = []
    fail = False
    refuse: set = set()            # addresses the server refuses while accepting the others
    def __init__(self, host, port, timeout=None):
        assert (host, port) == ("smtp.gmail.com", 587)
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def starttls(self, *, context):
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    def login(self, user, password):
        if FakeSMTP.fail:
            raise OSError("smtp down")
    def send_message(self, msg):
        FakeSMTP.sent.append(msg)
        rcpts = [a.strip() for h in ("To", "Cc") for a in str(msg.get(h, "")).split(",") if a.strip()]
        return {a: (550, b"refused") for a in rcpts if a in FakeSMTP.refuse}


@pytest.fixture(autouse=True)
def _reset_smtp():
    FakeSMTP.sent, FakeSMTP.fail, FakeSMTP.refuse = [], False, set()


def _go(gh, event, env=ENV, **kw):
    return rma.run(gh, env, event=event, now=NOW, _smtp=FakeSMTP, **kw)


# --- the state of main ---

def test_main_state_finds_the_start_of_the_red_streak():
    s = rma.main_state(RED_32_DAYS)
    assert s["red"] and s["failed_runs"] == 3          # the cancelled run says nothing
    assert s["first_red"]["created_at"] == "2026-10-09T15:01:13Z"
    assert s["latest"]["head_sha"] == "c" * 40
    assert rma.days_red(s["first_red"]["created_at"], NOW) == 31


def test_main_state_green_and_undecided():
    assert rma.main_state(GREEN) == {"red": False, "latest": GREEN[0]}
    assert rma.main_state([_run("cancelled", "2026-11-10T11:00:00Z")]) is None
    assert rma.main_state([]) is None


# --- what it does, case by case ---

def test_first_red_opens_an_issue_and_emails_at_once():
    """Day one of the 32: the push that turned main red must produce both."""
    gh = FakeGitHub(RED_32_DAYS[3:])
    assert _go(gh, "workflow_run") == 0
    assert gh.log == [("create", rma.TITLE, "owner")]    # assigned -> GitHub notifies
    msg, = FakeSMTP.sent
    assert msg["Subject"].startswith("talea CI RED on main")
    assert msg["To"] == "operator@example.test"
    assert msg["Cc"] == msg["From"] == "alerts@example.test"   # the agents' mailbox gets a copy
    assert msg.get_content().startswith("CI on main is failing. Open the failing run")
    assert "https://example.test/issues/7" in msg.get_content()


def test_still_red_is_quiet_on_every_push_but_repeats_every_day():
    """main takes several pushes a day: one reminder a day, not one per push —
    but it must not go silent after the first notice, which is how an alert
    gets ignored for weeks."""
    issue = {"number": 7, "title": rma.TITLE, "html_url": "https://example.test/issues/7"}
    gh = FakeGitHub(RED_32_DAYS, issue)
    assert _go(gh, "workflow_run") == 0
    assert gh.log == [] and FakeSMTP.sent == []
    assert _go(gh, "schedule") == 0
    (kind, number, body), = gh.log
    assert (kind, number) == ("comment", 7) and "day 31" in body and "3 failed runs" in body
    msg, = FakeSMTP.sent
    assert msg["Subject"] == "talea CI still RED on main — day 31"
    assert "STILL failing" in msg.get_content()


def test_first_green_closes_the_issue_and_says_so():
    issue = {"number": 7, "title": rma.TITLE, "html_url": "https://example.test/issues/7"}
    gh = FakeGitHub(GREEN, issue)
    assert _go(gh, "workflow_run") == 0
    assert [e[0] for e in gh.log] == ["comment", "close"]
    msg, = FakeSMTP.sent
    assert msg["Subject"].startswith("talea CI green again on main")


def test_green_with_no_issue_and_undecided_do_nothing():
    """Green with no issue open, and the red streak before it already reported
    (an issue, closed, names its run): nothing to do. (A streak no issue names
    is reported late: the T-38 tests below.)"""
    reported = {"title": rma.TITLE, "body": f"- Latest failing run: {GREEN[1]['html_url']}"}
    for runs in (GREEN, [], [_run("cancelled", "2026-11-10T11:00:00Z")]):
        gh = FakeGitHub(runs, filed=[reported])
        assert _go(gh, "schedule") == 0
        assert gh.log == [] and FakeSMTP.sent == []


# --- the alert's own failure modes ---

def test_without_email_secrets_the_issue_still_files(capsys):
    """Before the secrets are set (or if one is removed) the GitHub channel
    must keep working, and the run must say the email was skipped."""
    gh = FakeGitHub(RED_32_DAYS[3:])
    assert _go(gh, "workflow_run", env={"GITHUB_REPOSITORY_OWNER": "owner"}) == 0
    assert gh.log == [("create", rma.TITLE, "owner")] and FakeSMTP.sent == []
    assert "email not configured" in capsys.readouterr().out


def test_smtp_failure_fails_the_run_after_the_issue_is_filed(capsys):
    """A swallowed email failure is how an alert dies silently: the issue is
    filed first, then the run exits non-zero so the failure is visible."""
    FakeSMTP.fail = True
    gh = FakeGitHub(RED_32_DAYS[3:])
    assert _go(gh, "workflow_run") == 1
    assert gh.log == [("create", rma.TITLE, "owner")]
    assert "EMAIL-FAILED" in capsys.readouterr().out


SENSITIVE = "operator@example.test app-password"      # made up; no log may show it


@pytest.mark.parametrize("step, error, says", [
    ("starttls", ssl.SSLCertVerificationError(1, SENSITIVE), "SSLCertVerificationError"),
    ("login", smtplib.SMTPAuthenticationError(535, SENSITIVE.encode()), "SMTPAuthenticationError (SMTP codes [535])"),
    ("send_message", smtplib.SMTPRecipientsRefused({SENSITIVE: (550, b"no")}), "SMTPRecipientsRefused (SMTP codes [550])"),
    ("send_message", smtplib.SMTPRecipientsRefused({SENSITIVE: "no code"}), "SMTPRecipientsRefused"),
])
def test_an_email_that_fails_goes_no_further_and_its_text_is_not_printed(monkeypatch, capsys, step, error, says):
    """The server is verified, then the login, then the message. A failure stops
    there, the issue is filed all the same, and the run fails. The log names the
    class and the server's numbers: the text can hold an address."""
    order = ["starttls", "login", "send_message"]
    calls = []
    for name in order:
        def called(self, *a, _name=name, _real=getattr(FakeSMTP, name), **k):
            calls.append(_name)
            if _name == step:
                raise error
            return _real(self, *a, **k)
        monkeypatch.setattr(FakeSMTP, name, called)
    gh = FakeGitHub(RED_32_DAYS[3:])
    assert _go(gh, "workflow_run") == 1
    assert gh.log == [("create", rma.TITLE, "owner")] and FakeSMTP.sent == []
    assert calls == order[:order.index(step) + 1]
    out, err = capsys.readouterr()
    assert [line for line in out.splitlines() if "EMAIL-FAILED" in line] == [
        f"[red-main] EMAIL-FAILED (email_red): {says}"]
    assert "example.test app" not in out + err


def test_drill_proves_both_channels_and_cleans_up():
    gh = FakeGitHub(GREEN)
    assert _go(gh, "workflow_dispatch", drill=True) == 0
    assert [e[0] for e in gh.log] == ["create", "comment", "close"]
    assert gh.log[0][1] == rma.DRILL_TITLE
    msg, = FakeSMTP.sent
    assert msg["Subject"].startswith("[DRILL]") and "Nothing is wrong" in msg.get_content()
    assert gh.log[1][2] == "Drill email sent."
    FakeSMTP.fail = True
    assert _go(FakeGitHub(GREEN), "workflow_dispatch", drill=True) == 1


def test_drill_fails_when_email_is_not_configured(capsys):
    """Found in the first real drill (2026-11-10): the drill treated missing
    email settings as a pass and commented "sent (or email not configured)". A
    drill exists to prove delivery — if a secret is removed or mistyped it must
    fail, visibly, and still clean up its issue. (A REAL red is different: there
    the issue must file even when email is not set up.)"""
    gh = FakeGitHub(GREEN)
    assert _go(gh, "workflow_dispatch", env={"GITHUB_REPOSITORY_OWNER": "owner"},
               drill=True) == 1
    assert [e[0] for e in gh.log] == ["create", "comment", "close"]
    assert "NOT sent" in gh.log[1][2] and FakeSMTP.sent == []
    assert "EMAIL-NOT-CONFIGURED" in capsys.readouterr().out


# --- the REST client and the entry point ---

def test_github_client_speaks_the_expected_rest_calls():
    calls = []
    class Resp:
        def __init__(self, payload): self.payload = payload
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self.payload
    def fake_open(req, timeout=None):
        calls.append((req.get_method(), req.full_url, req.data, req.headers["Authorization"]))
        if "/actions/workflows/ci.yml/runs" in req.full_url:
            return Resp(b'{"workflow_runs": [{"conclusion": "success"}]}')
        if req.get_method() == "GET":
            return Resp(b'[{"title": "x", "pull_request": {}}, {"title": "CI is red on main", "number": 3}]')
        if req.get_method() == "POST" and req.full_url.endswith("/issues"):
            return Resp(b'{"number": 9, "html_url": "u"}')
        return Resp(b"")
    gh = rma.GitHub("o/r", "tok", api="https://api.example.test", _open=fake_open)
    assert gh.ci_runs() == [{"conclusion": "success"}]
    assert gh.workflow_runs("ci.yml") == [{"conclusion": "success"}]
    assert gh.open_issue(rma.TITLE)["number"] == 3 and gh.open_issue("nope") is None
    assert gh.create_issue("t", "b", "owner")["number"] == 9
    gh.comment(9, "c"); gh.close(9)
    methods = [(m, u.replace("https://api.example.test/repos/o/r", "")) for m, u, *_ in calls]
    assert ("POST", "/issues/9/comments") in methods and ("PATCH", "/issues/9") in methods
    assert "branch=main" in calls[0][1] and all(c[3] == "Bearer tok" for c in calls)
    assert b'"assignees": ["owner"]' in next(c[2] for c in calls if c[1].endswith("/issues") and c[0] == "POST")


def test_main_reads_the_workflow_environment(monkeypatch):
    seen = {}
    def fake_run(gh, env, *, event, drill=False, target=None, watch_repo=None, trigger=None):
        seen.update(repo=gh.repo, event=event, drill=drill)
        seen["target"], seen["watch_repo"] = target, watch_repo
        return 0
    monkeypatch.setattr(rma, "run", fake_run)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    assert rma.main([]) == 0 and seen == {"repo": "o/r", "event": "schedule", "drill": False,
                                          "target": rma.CI, "watch_repo": None}
    assert rma.main(["--drill"]) == 0 and seen["drill"] is True
    assert rma.main(["--target", "mirror-verify", "--repo", "o/mirror"]) == 0
    assert seen["target"] is rma.MIRROR_VERIFY and seen["watch_repo"] == "o/mirror"
    assert seen["repo"] == "o/r", "the issue is still filed in the workflow's own repo"
    with pytest.raises(SystemExit):
        rma.main(["--target", "mirror-verify"])      # no mirror named: refuse, do not guess


# --- the second target: the public mirror's verify run (D-10, 2026-11-11) ---

def _go_mirror(gh, event, **kw):
    return _go(gh, event, target=rma.MIRROR_VERIFY, watch_repo="o/mirror", **kw)


def test_a_red_public_verify_run_opens_its_own_issue_and_emails():
    gh = FakeGitHub(RED_32_DAYS)
    assert _go_mirror(gh, "workflow_run") == 0
    assert gh.read == ("verify.yml", "o/mirror"), "must read the MIRROR's verify runs"
    assert gh.log == [("create", rma.MIRROR_VERIFY.title, "owner")]
    msg = FakeSMTP.sent[0]
    assert msg["Subject"] == "talea public verify RED on the mirror — ccccccc"
    assert "public mirror's verify run is failing" in msg.get_content()
    assert "CI on main" not in msg.get_content()


def test_the_two_targets_do_not_share_an_issue():
    """A red CI issue being open must not make a red verify run look already
    reported (and the reverse): each target finds only its own title."""
    ci_issue = {"number": 3, "title": rma.CI.title, "html_url": "https://example.test/issues/3"}
    gh = FakeGitHub(RED_32_DAYS, issue=ci_issue)
    assert _go_mirror(gh, "workflow_run") == 0
    assert gh.log[0] == ("create", rma.MIRROR_VERIFY.title, "owner")
    assert rma.MIRROR_VERIFY.title != rma.CI.title


def test_public_verify_repeats_daily_and_heals_like_ci():
    issue = {"number": 7, "title": rma.MIRROR_VERIFY.title, "html_url": "https://example.test/issues/7"}
    gh = FakeGitHub(RED_32_DAYS, issue=dict(issue))
    assert _go_mirror(gh, "workflow_run") == 0 and gh.log == [] and FakeSMTP.sent == []
    assert _go_mirror(gh, "schedule") == 0
    assert gh.log[0][0] == "comment"
    body = FakeSMTP.sent[0].get_content()
    assert "STILL failing — day 31" in body and "README badge shows failing" in body
    assert "resolver PR" not in body
    gh2 = FakeGitHub(GREEN, issue=dict(issue))
    assert _go_mirror(gh2, "workflow_run") == 0
    assert [a[0] for a in gh2.log] == ["comment", "close"]
    assert FakeSMTP.sent[-1]["Subject"] == "talea public verify green again on the mirror — ddddddd"


def test_ci_wording_is_unchanged_by_the_second_target():
    gh = FakeGitHub(RED_32_DAYS)
    assert _go(gh, "workflow_run") == 0
    assert gh.read == ("ci.yml", None)
    msg = FakeSMTP.sent[0]
    assert msg["Subject"] == "talea CI RED on main — ccccccc"
    assert msg.get_content().startswith("CI on main is failing.")


def test_mirror_runs_are_read_without_the_token_when_github_refuses_it():
    """The workflow's token belongs to the private repo. If GitHub refuses it on
    the mirror, the public run list is read with no token; a refusal on the
    workflow's OWN repo is a real error and must not be swallowed."""
    import urllib.error
    calls = []
    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"workflow_runs": [{"conclusion": "failure"}]}'
    def fake_open(req, timeout=None):
        authed = "Authorization" in req.headers
        calls.append((req.full_url, authed))
        if authed:
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
        return Resp()
    gh = rma.GitHub("o/r", "tok", api="https://api.example.test", _open=fake_open)
    assert gh.workflow_runs("verify.yml", "o/mirror") == [{"conclusion": "failure"}]
    assert [a for _, a in calls] == [True, False]
    assert all("/repos/o/mirror/actions/workflows/verify.yml/runs" in u for u, _ in calls)
    with pytest.raises(urllib.error.HTTPError):
        gh.workflow_runs("ci.yml")

    def server_error(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)
    gh500 = rma.GitHub("o/r", "tok", api="https://api.example.test", _open=server_error)
    with pytest.raises(urllib.error.HTTPError):
        gh500.workflow_runs("verify.yml", "o/mirror")     # not an auth refusal: do not mask it


# --- the workflow that runs it ---

def test_red_main_workflow_is_wired_and_read_only():
    text = private_file(".github/workflows/red-main.yml").read_text()
    assert re.search(r"workflow_run:\s*\n\s*workflows: \[ci, origin-liveness, mirror-freshness, receipt-push-times, "
                     r"write-gap, stamp-margin, main-push-provenance, jp-kicker, token-route-freshness, ercot-kicker, "
                     r"hc-routing-jp, hc-routing-ercot, bitcoin-anchors\]", text), \
        ("must run after every CI, origin-liveness, mirror-freshness, receipt-push-times, write-gap, "
         "stamp-margin, main-push-provenance, jp-kicker, token-route-freshness, ercot-kicker, hc-routing-jp, "
         "hc-routing-ercot and bitcoin-anchors run")
    assert "branches: [main]" in text
    assert re.search(r'- cron:\s*"\d+ \d+ \* \* \*"', text), "must repeat daily while red"
    assert "workflow_dispatch" in text and "--drill" in text, "must be drillable on demand"
    assert "scripts/red_main_alert.py" in text
    perms = text.split("permissions:", 1)[1].split("\n\n", 1)[0]
    assert "issues: write" in perms and "contents: read" in perms and "contents: write" not in text
    assert "git push" not in text and "git commit" not in text


def test_red_main_workflow_also_watches_the_public_verify_run():
    text = private_file(".github/workflows/red-main.yml").read_text()
    step = text.split("Report the public mirror's verify state", 1)[1]
    assert "--target mirror-verify --repo ArturoQuintana/talea" in step
    assert "always()" in step, "a failed CI-alert step must not silence the mirror check"
    assert "!inputs.drill" in step, "a drill is one test email, not two reports"
    for name in ("ALERT_SMTP_USER", "ALERT_SMTP_PASSWORD", "ALERT_EMAIL_TO"):
        assert f"{name}: ${{{{ secrets.{name} }}}}" in step


# --- the third target: the origin liveness run (incident 2026-11-03..09) ---

def test_a_red_liveness_run_opens_its_own_issue_and_emails_what_to_look_for():
    """The detector is a scheduled run: red, it tells nobody unless this alert
    does. Its issue must not be confused with the CI or mirror ones, it reads
    THIS repo's runs (no watch_repo), and the reminder says what red means."""
    gh = FakeGitHub([_run("failure", "2026-11-13T17:41:00Z")])
    assert _go(gh, "workflow_run", target=rma.LIVENESS) == 0
    assert gh.log == [("create", rma.LIVENESS.title, "owner")]
    assert gh.read == ("liveness.yml", None)
    assert len({rma.CI.title, rma.MIRROR_VERIFY.title, rma.LIVENESS.title}) == 3
    assert "origin liveness RED on origin" in FakeSMTP.sent[-1]["Subject"]
    still = rma.build_email("email_still_red", {"days": 2, "failed_runs": 2},
                            sender="a@example.test", to="b@example.test",
                            target=rma.LIVENESS)
    assert "the run log names it" in still.get_content()
    assert "diverged" in still.get_content()     # the cause the server cannot see


def test_liveness_target_is_selectable_and_reads_this_repo(monkeypatch):
    seen = {}
    def fake_run(gh, env, *, event, drill=False, target=None, watch_repo=None, trigger=None):
        seen.update(target=target, watch_repo=watch_repo)
        return 0
    monkeypatch.setattr(rma, "run", fake_run)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    assert rma.main(["--target", "liveness"]) == 0
    assert seen == {"target": rma.LIVENESS, "watch_repo": None}
    assert rma.LIVENESS.workflow == "liveness.yml"


def test_red_main_workflow_also_reports_the_liveness_run():
    """Both halves of the wiring: red-main must be TRIGGERED by the detector's
    runs (its `name:` must match the workflow_run list) and must have a step
    that reads them. Either half missing and a stale origin alerts nobody."""
    # by file, not by folder: the mirror has a .github/workflows of its own (verify.yml)
    name = re.search(r"^name:\s*(\S+)",
                     private_file(".github/workflows/liveness.yml").read_text(), re.M).group(1)
    text = private_file(".github/workflows/red-main.yml").read_text()
    listed = re.search(r"workflow_run:\s*\n\s*workflows: \[([^\]]*)\]", text).group(1)
    assert name in [w.strip() for w in listed.split(",")]
    step = text.split("Report the origin liveness state", 1)[1]
    assert "--target liveness" in step
    assert "always()" in step and "!inputs.drill" in step
    for secret in ("ALERT_SMTP_USER", "ALERT_SMTP_PASSWORD", "ALERT_EMAIL_TO"):
        assert f"{secret}: ${{{{ secrets.{secret} }}}}" in step


def test_no_address_or_credential_is_written_into_the_alert_code():
    """scripts/ is published to the public mirror: the operator's address, the
    alert account and its password come from secrets only."""
    for rel in ("scripts/red_main_alert.py", ".github/workflows/red-main.yml"):
        text = (private_file(rel) if rel.startswith(".github/") else ROOT / rel).read_text()
        assert not re.search(r"[\w.+-]+@[\w-]+\.(com|net|org|io)\b", text), rel
    wf = private_file(".github/workflows/red-main.yml").read_text()
    for name in ("ALERT_SMTP_USER", "ALERT_SMTP_PASSWORD", "ALERT_EMAIL_TO"):
        assert f"{name}: ${{{{ secrets.{name} }}}}" in wf


# --- the fourth target: the public mirror's freshness (register T-28) ---

def test_a_red_freshness_run_opens_its_own_issue_and_says_what_red_means():
    gh = FakeGitHub([_run("failure", "2026-11-16T12:45:00Z")])
    assert _go(gh, "workflow_run", target=rma.FRESHNESS) == 0
    assert gh.log == [("create", rma.FRESHNESS.title, "owner")]
    assert gh.read == ("mirror-freshness.yml", None)
    assert len({t.title for t in rma.TARGETS.values()}) == len(rma.TARGETS) == 15
    assert "mirror freshness RED on the mirror" in FakeSMTP.sent[-1]["Subject"]
    still = rma.build_email("email_still_red", {"days": 1, "failed_runs": 3},
                            sender="a@example.test", to="b@example.test", target=rma.FRESHNESS)
    body = still.get_content()
    # red means one of four things; the title asserts none of them, the reminder names
    # each, and says where to tell them apart
    assert rma.FRESHNESS.title == "The public mirror's freshness check is red"
    assert "Red can mean any of these; the run log is the authority on which." in body
    assert "STALE: the public mirror has missed two publish windows in a row" in body
    assert "server's journal" in body
    assert "CANNOT JUDGE: the check could not determine freshness" in body
    assert "the time-zone data was missing" in body
    assert "A failed step before the check" in body and "the check did not run" in body
    assert "The next successful run of the check closes this issue." in body


def _freshness_reminder() -> str:
    return rma.build_email("email_still_red", {"days": 1, "failed_runs": 2}, sender="a@example.test",
                           to="b@example.test", target=rma.FRESHNESS).get_content()


def test_a_freshness_drill_is_not_reported_as_a_stale_mirror():
    """mirror-freshness.yml's own drill fails on purpose, and red-main cannot see
    that input (its `!inputs.drill` guard is its own). So nothing red-main sends
    may say the mirror is stale: it lists that beside the other meanings of a red
    run, a drill among them; and since a drill can run while the mirror IS
    stale, the DRILL sentence may not say the mirror is fine either."""
    gh = FakeGitHub([_run("failure", "2026-11-16T12:50:00Z")])
    assert _go(gh, "workflow_run", target=rma.FRESHNESS) == 0
    first = FakeSMTP.sent[-1]
    assert "stale" not in first["Subject"].lower() and "stale" not in rma.FRESHNESS.title.lower()
    news, _, meanings = first.get_content().partition("Red can mean any of these;")
    assert "is failing" in news and "stale" not in news.lower() and "STALE: " in meanings
    for body in (first.get_content(), _freshness_reminder()):
        body = " ".join(body.split())
        assert "DRILL: a run started with drill=true fails on purpose; it says nothing about the mirror." in body
        assert "nothing is wrong" not in body.lower()


def test_a_stale_run_after_a_drill_keeps_the_issue_open():
    """Only a successful run closes the issue: a drill followed by a real
    failure (and a drill run while the mirror is stale) leaves it open and
    reminds, as the reminder's last sentence promises."""
    issue = {"number": 7, "title": rma.FRESHNESS.title, "html_url": "https://example.test/issues/7"}
    for runs in ([_run("failure", "2026-11-16T13:15:00Z"), _run("failure", "2026-11-16T12:50:00Z")],
                 [_run("failure", "2026-11-16T12:50:00Z"), _run("failure", "2026-11-16T12:45:00Z")]):
        gh = FakeGitHub(runs, dict(issue))
        assert _go(gh, "schedule", target=rma.FRESHNESS) == 0
        assert [e[0] for e in gh.log] == ["comment"]
    assert "The next successful run of the check closes this issue." in _freshness_reminder()


def test_a_green_freshness_run_after_a_drill_closes_the_issue():
    """A drill run fails on purpose; the next successful run closes the issue,
    with its email."""
    issue = {"number": 7, "title": rma.FRESHNESS.title, "html_url": "https://example.test/issues/7"}
    gh = FakeGitHub([_run("success", "2026-11-16T13:15:00Z"), _run("failure", "2026-11-16T12:50:00Z")],
                    issue)
    assert _go(gh, "workflow_run", target=rma.FRESHNESS) == 0
    assert [e[0] for e in gh.log] == ["comment", "close"]
    assert FakeSMTP.sent[-1]["Subject"].startswith("talea mirror freshness green again on the mirror")


def test_freshness_target_is_selectable_and_reads_this_repo(monkeypatch):
    seen = {}

    def fake_run(gh, env, *, event, drill=False, target=None, watch_repo=None, trigger=None):
        seen.update(target=target, watch_repo=watch_repo)
        return 0
    monkeypatch.setattr(rma, "run", fake_run)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    assert rma.main(["--target", "freshness"]) == 0
    assert seen == {"target": rma.FRESHNESS, "watch_repo": None}


def test_red_main_workflow_also_reports_the_freshness_run():
    """Both halves of the wiring, as for liveness: triggered by the detector's
    runs (by its `name:`), and a step that reads them."""
    name = re.search(r"^name:\s*(\S+)",
                     private_file(".github/workflows/mirror-freshness.yml").read_text(), re.M).group(1)
    text = private_file(".github/workflows/red-main.yml").read_text()
    listed = re.search(r"workflow_run:\s*\n\s*workflows: \[([^\]]*)\]", text).group(1)
    assert name in [w.strip() for w in listed.split(",")]
    step = text.split("Report the public mirror's freshness", 1)[1]
    assert "--target freshness" in step
    assert "always()" in step and "!inputs.drill" in step
    for name in ("ALERT_SMTP_USER", "ALERT_SMTP_PASSWORD", "ALERT_EMAIL_TO"):
        assert f"{name}: ${{{{ secrets.{name} }}}}" in step




def test_red_main_workflow_also_reports_main_push_provenance():
    """Both halves of the wiring, as for liveness: triggered by the check's runs
    (by its `name:`), and a step that reads them."""
    name = re.search(r"^name:\s*(\S+)",
                     private_file(".github/workflows/main-push-provenance.yml").read_text(), re.M).group(1)
    text = private_file(".github/workflows/red-main.yml").read_text()
    listed = re.search(r"workflow_run:\s*\n\s*workflows: \[([^\]]*)\]", text).group(1)
    assert name in [w.strip() for w in listed.split(",")]
    # The step alone: from its own line to the next line that starts a step of
    # any kind (a "-" at the step's indentation, named or not), or to the end of
    # the steps list (a line indented less than the step).
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines)
                 if re.fullmatch(r"\s*- name: Report main's push provenance \(issue \+ email\)", ln))
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines):
        ln = lines[end]
        body = ln.lstrip()
        if body and (len(ln) - len(body) < indent
                     or (len(ln) - len(body) == indent and body.startswith("-"))):
            break
        end += 1
    step = "\n".join(lines[start:end])
    # Each key at EXACTLY its column, nothing before it but those spaces: the
    # step's keys at the column of "name:" (the step's indentation + 2), each
    # secret at the env: key's column + 2. A comment, or a value line inside a
    # deeper block (a folded string), never stands in for the key.
    key = " " * (indent + 2)
    var = key + "  "
    assert re.search(rf"^{key}if: \$\{{\{{ always\(\) && !inputs\.drill \}}\}}[ ]*$", step, re.M), step
    assert re.search(rf"^{key}run: uv run --no-project python scripts/red_main_alert\.py "
                     rf"--target provenance[ ]*$", step, re.M), step
    assert re.search(rf"^{key}env:[ ]*$", step, re.M), step
    for secret in ("ALERT_SMTP_USER", "ALERT_SMTP_PASSWORD", "ALERT_EMAIL_TO"):
        assert re.search(rf"^{var}{secret}: \$\{{\{{ secrets\.{secret} \}}\}}[ ]*$", step, re.M), secret
    assert rma.TARGETS["provenance"].workflow == "main-push-provenance.yml"



def test_main_push_provenance_runs_after_every_ci_run_on_main_and_on_its_schedule():
    """The check runs after every completed ci run on main (each push that starts
    workflows is judged within minutes), keeps its four daily slots as the
    backstop (a GITHUB_TOKEN push starts no ci), and stays read-only. Keys are
    read at their exact columns, so a comment or a value never stands in."""
    wf = private_file(".github/workflows/main-push-provenance.yml").read_text()
    ci_name = re.search(r"^name:\s*(\S+)\s*$", private_file(".github/workflows/ci.yml").read_text(),
                        re.M).group(1)
    on = wf.split("\non:\n", 1)[1].split("\n\n", 1)[0]
    block = re.search(r"^  workflow_run:\n((?:    \S.*\n|\s*#.*\n)+)", on + "\n", re.M)
    assert block, on
    body = block.group(1)
    assert re.search(rf"^    workflows: \[{re.escape(ci_name)}\][ ]*$", body, re.M), body
    assert re.search(r"^    types: \[completed\][ ]*$", body, re.M), body
    assert re.search(r"^    branches: \[main\][ ]*$", body, re.M), body
    assert re.search(r"^  schedule:[ ]*$", on, re.M) and re.search(r"^  workflow_dispatch:[ ]*$", on, re.M)
    assert re.findall(r'^    - cron: "(\d+ \d+) \* \* \*"[ ]*$', on, re.M) == \
        ["47 2", "47 8", "47 14", "47 20"]
    assert not re.search(r"^  (pull_request|pull_request_target|push|issue_comment):", on, re.M)
    assert re.search(r"^permissions:\n  contents: read\n\n", wf, re.M)
    assert re.search(r"^concurrency:\n  group: main-push-provenance\n  cancel-in-progress: false\n",
                     wf, re.M)

def test_a_red_provenance_run_opens_its_own_issue():
    gh = FakeGitHub([_run("failure", "2026-11-22T12:47:00Z")])
    assert _go(gh, "workflow_run", target=rma.PROVENANCE) == 0
    assert gh.log == [("create", rma.PROVENANCE.title, "owner")]
    assert gh.read == ("main-push-provenance.yml", None)
    assert "main push provenance RED on main" in FakeSMTP.sent[-1]["Subject"]


# --- the tenth target: JP's kicker (jp-kicker.yml, register D-44) ---

def _step_alone(text: str, name: str) -> tuple[str, int]:
    """The named step of red-main.yml alone, and its indentation: from its own
    line to the next line that starts a step of any kind, or to the end of the
    steps list."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if re.fullmatch(rf"\s*- name: {re.escape(name)}", ln))
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines):
        ln = lines[end]
        body = ln.lstrip()
        if body and (len(ln) - len(body) < indent
                     or (len(ln) - len(body) == indent and body.startswith("-"))):
            break
        end += 1
    return "\n".join(lines[start:end]), indent


def test_red_main_workflow_also_reports_the_jp_kicker():
    """Both halves of the wiring, as for provenance: triggered by the kicker's
    runs (by its `name:`), and a step that reads them, each key at its exact
    column."""
    name = re.search(r"^name:\s*(\S+)\s*$",
                     private_file(".github/workflows/jp-kicker.yml").read_text(), re.M).group(1)
    text = private_file(".github/workflows/red-main.yml").read_text()
    listed = re.search(r"workflow_run:\s*\n\s*workflows: \[([^\]]*)\]", text).group(1)
    assert name in [w.strip() for w in listed.split(",")]
    step, indent = _step_alone(text, "Report JP's kicker (issue + email)")
    key = " " * (indent + 2)
    var = key + "  "
    assert re.search(rf"^{key}if: \$\{{\{{ always\(\) && !inputs\.drill \}}\}}[ ]*$", step, re.M), step
    assert re.search(rf"^{key}run: uv run --no-project python scripts/red_main_alert\.py "
                     rf"--target kicker[ ]*$", step, re.M), step
    for secret in ("ALERT_SMTP_USER", "ALERT_SMTP_PASSWORD", "ALERT_EMAIL_TO"):
        assert re.search(rf"^{var}{secret}: \$\{{\{{ secrets\.{secret} \}}\}}[ ]*$", step, re.M), secret
    assert rma.TARGETS["kicker"].workflow == "jp-kicker.yml"


def test_a_red_kicker_run_opens_its_own_issue():
    gh = FakeGitHub([_run("failure", "2026-12-04T16:01:30Z")])
    assert _go(gh, "workflow_run", target=rma.KICKER) == 0
    assert _target_log(gh, rma.KICKER) == [("create", rma.KICKER.title, "owner")]
    assert len(_red_sent(gh)) == 1
    assert gh.read == ("jp-kicker.yml", None)
    assert "JP kicker RED on main" in FakeSMTP.sent[-1]["Subject"]
    assert "never red" in rma.KICKER.why       # a correct skip is not what this reports


def _krun(conclusion: str, started: str, sha: str = "k" * 40) -> dict:
    return dict(_run(conclusion, started, sha), run_started_at=started)


KICK_RED = _krun("failure", "2026-11-09T16:01:20Z", "f" * 40)          # the evening: red
KICK_MORNING = _krun("success", "2026-11-10T10:00:30Z", "e" * 40)      # outside the window


def _kicker_issue():
    return {"number": 5, "title": rma.KICKER.title, "html_url": "https://example.test/issues/5",
            "created_at": "2026-11-09T16:05:00Z"}


@pytest.mark.parametrize("event", ["workflow_run", "schedule"])
def test_a_morning_outside_window_run_never_closes_the_kicker_issue(event):
    """Review, round 1: any green kicker run closed the issue, so a lasting
    fault went red every evening and "green again" every morning, and the daily
    reminder never fired. The morning's run is green but says nothing."""
    gh = FakeGitHub([KICK_MORNING, KICK_RED], issue=_kicker_issue())
    assert _go(gh, event, target=rma.KICKER) == 0
    assert not any(e[0] == "close" for e in gh.log), gh.log
    assert not any("green" in m["Subject"].lower() for m in FakeSMTP.sent)
    if event == "schedule":
        assert any(e[0] == "comment" and "Still red" in e[2] for e in gh.log), gh.log


def test_an_in_window_green_kicker_run_asks_a_person_to_check_and_close():
    """Manual close (M+3): an in-window green after the reported red never
    closes the issue; it sends one check-and-close request."""
    healed = _krun("success", "2026-11-09T23:10:00Z", "d" * 40)          # inside, and after the red
    gh = FakeGitHub([KICK_MORNING, healed, KICK_RED],
                    issue=dict(_kicker_issue(), body=_naming(rma.KICKER, KICK_RED)))
    assert _go(gh, "workflow_run", target=rma.KICKER) == 0
    assert not any(e[0] == "close" for e in gh.log), gh.log
    assert _checks(gh) == [("pending", healed["html_url"]), ("sent", healed["html_url"])]
    assert [m["Subject"] for m in FakeSMTP.sent] == ["talea JP kicker green on main: check and close the issue"]


def test_a_red_kicker_run_counts_at_any_hour():
    gh = FakeGitHub([_krun("failure", "2026-11-10T10:00:30Z")])
    assert _go(gh, "workflow_run", target=rma.KICKER) == 0
    assert _target_log(gh, rma.KICKER) == [("create", rma.KICKER.title, "owner")]


@pytest.mark.parametrize("run, counts", [
    (_krun("success", "2026-11-09T15:00:00Z"), True),
    (_krun("success", "2026-11-10T00:49:59Z"), True),
    (_krun("success", "2026-11-10T00:50:00Z"), False),
    (_krun("success", "2026-11-09T14:59:59Z"), False),
    (_run("success", "2026-11-09T16:01:20Z"), False),                    # no start time: never green
    (dict(_run("success", "2026-11-09T16:01:20Z"), run_started_at="not a time"), False),
    (_krun("failure", "2026-11-09T10:00:00Z"), True),
    (_krun("timed_out", "2026-11-09T10:00:00Z"), True),
    (_krun("cancelled", "2026-11-09T16:00:00Z"), True),                  # kept; main_state ignores it
])
def test_which_kicker_runs_count(run, counts):
    assert rma.kicker_run_counts(run) is counts


def test_red_main_s_window_is_the_kicker_s_own():
    """One window, read from scripts/jp_kicker.py, checked minute by minute
    over a day: red-main can never call a run in-window that the kicker
    called outside, or the reverse."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("jp_kicker_for_red_main", ROOT / "scripts" / "jp_kicker.py")
    jk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jk)
    start = datetime(2026, 11, 9, tzinfo=timezone.utc)
    for m in range(24 * 60):
        at = start + timedelta(minutes=m)
        run = _krun("success", at.strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert rma.kicker_run_counts(run) is jk.in_window(at), at


def _rerun(conclusion: str, created: str, started: str, sha: str) -> dict:
    """A run first created at `created`, whose latest attempt started at `started`."""
    return dict(_run(conclusion, created, sha), run_started_at=started)


# Monday's run, re-run on Tuesday evening; Tuesday's own run in between. GitHub
# lists runs by creation, so Tuesday's comes first in the listing.
TUE_RED = _rerun("failure", "2026-11-09T16:01:20Z", "2026-11-09T16:01:20Z", "c" * 40)
MON_RERUN_GREEN = _rerun("success", "2026-11-08T16:01:20Z", "2026-11-09T20:30:00Z", "b" * 40)
TUE_GREEN = _rerun("success", "2026-11-09T16:01:20Z", "2026-11-09T16:01:20Z", "c" * 40)
MON_RERUN_RED = _rerun("failure", "2026-11-08T16:01:20Z", "2026-11-09T20:30:00Z", "b" * 40)


BY_ATTEMPT = [rma.KICKER, rma.TOKEN_ROUTE, rma.HC_ROUTING_JP, rma.HC_ROUTING_ERCOT]


def _issue_of(target) -> dict:
    return {"number": 5, "title": target.title, "html_url": "https://example.test/issues/5",
            "created_at": "2026-11-09T16:05:00Z"}


def test_exactly_the_kicker_and_the_token_route_check_are_placed_by_attempt():
    assert sorted(k for k, t in rma.TARGETS.items() if t.by_attempt) == ["ercot-kicker", "hc-routing-ercot", "hc-routing-jp", "kicker", "token-route"]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_an_in_window_rerun_after_a_newer_failure_is_where_it_ran_green(target):
    """Review, round 2 (and the token-route check's round 1): runs
    were ordered by creation, so a green re-run of Monday's run after
    Tuesday's failure stood BEHIND that failure and the issue stayed red.
    Placed by its attempt's start, it is the newest: green (and, with the
    manual close, a check-and-close request, never a close)."""
    gh = FakeGitHub([TUE_RED, MON_RERUN_GREEN], issue=dict(_issue_of(target), body=_naming(target, TUE_RED)))
    assert _go(gh, "workflow_run", target=target) == 0
    assert _checks(gh)[-1] == ("sent", MON_RERUN_GREEN["html_url"])
    assert not any(e[0] == "close" for e in gh.log)


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_red_rerun_after_a_newer_green_run_is_red(target):
    gh = FakeGitHub([TUE_GREEN, MON_RERUN_RED])
    assert _go(gh, "workflow_run", target=target) == 0
    assert _target_log(gh, target) == [("create", target.title, "owner")]
    assert "2026-11-09T20:30:00Z" in FakeSMTP.sent[-1].get_content()      # the attempt's time


def test_other_targets_keep_the_creation_order():
    """Only the targets placed by attempt are: CI's state is what it always was."""
    gh = FakeGitHub([TUE_RED, MON_RERUN_GREEN])
    assert _go(gh, "workflow_run") == 0
    assert gh.log == [("create", rma.CI.title, "owner")]


def test_by_attempt_places_each_run_at_its_attempt_s_start():
    got = rma.by_attempt([TUE_RED, MON_RERUN_GREEN, _run("failure", "2026-11-01T10:00:00Z"),
                          dict(_run("failure", "2026-11-02T10:00:00Z"), run_started_at="garbled")])
    assert [r["created_at"] for r in got] == ["2026-11-09T20:30:00Z", "2026-11-09T16:01:20Z",
                                              "2026-11-02T10:00:00Z", "2026-11-01T10:00:00Z"]
    assert TUE_RED["created_at"] == "2026-11-09T16:01:20Z"                  # the inputs are not changed


def test_a_kicker_module_that_cannot_load_keeps_the_issue_and_fails_red_main(monkeypatch, tmp_path, capsys):
    """Review, round 2: an unloadable scripts/jp_kicker.py raised out of run()
    and nothing was filed. Now no green run can count (the issue cannot
    close), red runs still open it, and red-main's own run fails."""
    broken = tmp_path / "scripts"
    broken.mkdir()
    (broken / "jp_kicker.py").write_text("raise SyntaxError('broken on purpose')\n")
    (broken / "red_main_alert.py").write_text("")
    monkeypatch.setattr(rma, "__file__", str(broken / "red_main_alert.py"))
    monkeypatch.setattr(rma, "_KICKER_MODULES", {})
    healed = _krun("success", "2026-11-09T23:10:00Z", "d" * 40)
    gh = FakeGitHub([healed, KICK_RED], issue=_kicker_issue())
    assert _go(gh, "workflow_run", target=rma.KICKER) == 1
    assert not any(e[0] == "close" for e in gh.log), gh.log
    assert "jp_kicker.py could not be loaded (SyntaxError)" in capsys.readouterr().out
    gh = FakeGitHub([_krun("failure", "2026-11-10T10:00:30Z")])
    assert _go(gh, "workflow_run", target=rma.KICKER) == 1
    assert _target_log(gh, rma.KICKER) == [("create", rma.KICKER.title, "owner")]


def _attempt(conclusion: str, started: str, attempt, run_id: int = 77, sha: str = "a" * 40) -> dict:
    """Run `run_id` (created 2026-11-09T16:01:20Z) at attempt `attempt`."""
    r = dict(_run(conclusion, "2026-11-09T16:01:20Z", sha), id=run_id, run_started_at=started)
    r["html_url"] = f"https://example.test/runs/{run_id}"
    if attempt is not None:
        r["run_attempt"] = attempt
    return r


def _kicker_event(tmp_path, wr: dict, target=rma.KICKER) -> dict:
    event = tmp_path / "event.json"
    event.write_text(rma.json.dumps({"workflow_run": dict(wr, path=f".github/workflows/{target.workflow}",
                                                          repository={"full_name": "o/r"})}))
    env = {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "o/r"}
    return rma.triggering_run(env, target, None)


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_fresh_failure_hidden_behind_a_stale_listed_success_is_red(tmp_path, target):
    """Agreed fix (C1, 2026-12-04): GitHub's listing can still show attempt 1
    (green) when attempt 2 of the same run completes red. The event carries the
    same URL, so it used to be dropped as "already listed", and the failure was
    never seen. Now the event's newer attempt wins."""
    listed = _attempt("success", "2026-11-09T16:01:20Z", 1)
    trigger = _kicker_event(tmp_path, _attempt("failure", "2026-11-09T21:00:00Z", 2), target)
    assert trigger["run_attempt"] == 2 and trigger["run_started_at"] == "2026-11-09T21:00:00Z"
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    assert _target_log(gh, target) == [("create", target.title, "owner")]
    assert len(_rerun_issues(gh, target)) == 1          # and the re-run itself is told (C1)


def _target_log(gh, target):
    """The log without C1's re-run notices (told by their own tests) and
    without the red email's delivery records (told by the manual-close tests)."""
    return [e for e in gh.log if not (e[0] == "create" and e[1].startswith(f"A re-run of {target.workflow}"))
            and not (e[0] == "comment" and (e[2] == rma.RERUN_SENT or e[2].startswith(rma.RED_SENT_HEAD)))]


def _red_sent(gh):
    """The red email's delivery records red-main posted."""
    return [e[2] for e in gh.log if e[0] == "comment" and e[2].startswith(rma.RED_SENT_HEAD)]


def _naming(target, *runs) -> str:
    """An incident body naming these runs in failed-run lines, as red-main writes them."""
    return "\n".join(f"- {rma.red_line(target, r)}" for r in runs)


def _checks(gh):
    """The check-and-close records red-main posted, as (kind, green URL)."""
    return [(m.group(1), m.group(2)) for e in gh.log if e[0] == "comment"
            and (m := rma._CHECK.fullmatch(e[2]))]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_stale_event_never_beats_a_newer_listed_attempt(tmp_path, target):
    """The twin: the listing already shows attempt 3 (green); the event is
    attempt 2's (red), delivered late. The listed attempt wins: nothing opens."""
    listed = _attempt("success", "2026-11-09T22:00:00Z", 3)
    trigger = _kicker_event(tmp_path, _attempt("failure", "2026-11-09T21:00:00Z", 2), target)
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    assert _target_log(gh, target) == []


@pytest.mark.parametrize("listed_attempt, event_attempt, event_wins", [
    (1, 2, True), (2, 2, True), (3, 2, False),
    (None, 2, True), (2, None, False), ("2", 1, True), (True, 1, True),   # M.7: unknown never beats 2
])
def test_reconcile_attempt_rule(listed_attempt, event_attempt, event_wins):
    listed = _attempt("success", "2026-11-09T16:01:20Z", listed_attempt)
    other = _attempt("success", "2026-11-08T16:01:20Z", 1, run_id=76, sha="b" * 40)
    trigger = _attempt("failure", "2026-11-09T21:00:00Z", event_attempt)
    runs, left = rma.reconcile_attempt([listed, other], trigger)
    assert left is None
    mine = [r for r in runs if r["id"] == 77]
    assert len(mine) == 1 and other in runs
    assert mine[0]["conclusion"] == ("failure" if event_wins else "success")


def test_reconcile_attempt_leaves_an_unlisted_event_and_no_event_alone():
    listed = _attempt("success", "2026-11-09T16:01:20Z", 1)
    new = _attempt("failure", "2026-11-09T21:00:00Z", 1, run_id=78)
    assert rma.reconcile_attempt([listed], new) == ([listed], new)
    assert rma.reconcile_attempt([listed], None) == ([listed], None)


def test_other_targets_keep_the_url_rule_for_the_event():
    """CI is not placed by attempt: an event of an already-listed run is still
    dropped there, as before."""
    listed = _attempt("success", "2026-11-09T16:01:20Z", 1)
    trigger = _attempt("failure", "2026-11-09T21:00:00Z", 2)
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", trigger=trigger) == 0
    assert gh.log == []


def test_the_kicker_s_triggering_run_keeps_its_start_time(tmp_path):
    event = tmp_path / "event.json"
    wr = dict(KICK_RED, id=9, path=".github/workflows/jp-kicker.yml", repository={"full_name": "o/r"})
    event.write_text(rma.json.dumps({"workflow_run": wr}))
    env = {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "o/r"}
    assert rma.triggering_run(env, rma.KICKER, None)["run_started_at"] == KICK_RED["run_started_at"]

# --- a failure a newer green run hid (register T-38, 2026-11-16) ---
# red-main read the NEWEST decisive run, so a failed run F followed by a green
# run G before F's red-main job read GitHub opened no issue and emailed nobody.
# Worse, red-main's concurrency group keeps one pending job: F's job can be
# cancelled and never run. Every red-main run now reports, late and in order,
# each red streak of the last week that a success ended and no issue names.

S = _run("success", "2026-11-09T10:00:00Z", "5" * 40)        # green before
F = _run("failure", "2026-11-10T11:00:00Z", "f" * 40)        # the failure
G = _run("success", "2026-11-10T11:30:00Z", "e" * 40)        # green again, before F's job read


def _kinds(gh):
    return [e[0] for e in gh.log]


def _late_report_of_f(gh, first_email=0):
    """F was reported late and in order: the issue opened naming F, the red
    email, then the issue closed at G and the green email."""
    assert gh.log[0] == ("create", rma.TITLE, "owner")
    assert gh.log[1][0] == "comment" and G["html_url"] in gh.log[1][2]
    assert gh.log[2] == ("close", 7)
    late = next(i for i in gh.filed if i.get("number") == 7)
    assert F["html_url"] in late["body"] and "reported late" in late["body"]
    red, green = FakeSMTP.sent[first_email:first_email + 2]
    assert red["Subject"] == "talea CI RED on main — fffffff"
    assert "First red run: 2026-11-10T11:00:00Z (commit fffffff)." in red.get_content()
    assert "Found late" in red.get_content()
    assert green["Subject"] == "talea CI green again on main — eeeeeee"


def test_fs_notification_after_g_has_completed_reports_f_late_and_in_order():
    """The regression the register asks for: F's own red-main job runs after G
    has completed, so the newest run it reads is green."""
    gh = FakeGitHub([G, F, S])
    assert _go(gh, "workflow_run", trigger=F) == 0
    assert _kinds(gh) == ["create", "comment", "close"] and len(FakeSMTP.sent) == 2
    _late_report_of_f(gh)
    assert _go(gh, "workflow_run", trigger=G) == 0          # G's own job: told once, not twice
    assert _kinds(gh) == ["create", "comment", "close"] and len(FakeSMTP.sent) == 2


@pytest.mark.parametrize("target", [rma.CI, rma.LIVENESS, rma.FRESHNESS], ids=["ci", "liveness", "freshness"])
def test_fs_job_cancelled_while_pending_loses_nothing(target):
    """Only G's job runs (F's pending job was cancelled by the concurrency
    group): F is still reported. For the freshness check this includes a drill
    run, which fails on purpose: a drill whose alert was lost is reported late,
    which is what a drill is for."""
    gh = FakeGitHub([G, F, S])
    assert _go(gh, "workflow_run", trigger=G, target=target) == 0
    assert _kinds(gh) == ["create", "comment", "close"]
    assert gh.log[0][1] == target.title and F["html_url"] in gh.filed[-1]["body"]
    red, green = FakeSMTP.sent
    assert red["Subject"].startswith(f"talea {target.name} RED") and "green again" in green["Subject"]


def test_the_polled_mirror_verify_is_caught_up_by_the_daily_schedule():
    """mirror-verify has no triggering run here (it is read on the public
    repository): the daily schedule finds the hidden failure."""
    gh = FakeGitHub([G, F, S])
    assert _go(gh, "schedule", target=rma.MIRROR_VERIFY, watch_repo="o/mirror") == 0
    assert _kinds(gh) == ["create", "comment", "close"] and len(FakeSMTP.sent) == 2
    assert gh.read == ("verify.yml", "o/mirror") and gh.log[0][1] == rma.MIRROR_VERIFY.title


def test_a_triggering_run_the_listing_does_not_show_yet_counts():
    gh = FakeGitHub([S])
    assert _go(gh, "workflow_run", trigger=F) == 0
    assert _kinds(gh) == ["create"]                         # red now: the ordinary first-red path
    msg, = FakeSMTP.sent
    assert "Found late" not in msg.get_content() and "A reminder follows once a day" in msg.get_content()
    assert rma.with_trigger([S], dict(F, conclusion="cancelled")) == [S]
    assert rma.with_trigger([G, F, S], F) == [G, F, S]


def test_an_older_hidden_streak_is_told_before_the_current_red():
    F2 = _run("failure", "2026-11-10T11:50:00Z", "2" * 40)
    gh = FakeGitHub([F2, G, F, S])
    assert _go(gh, "workflow_run", trigger=F2) == 0
    assert _kinds(gh) == ["create", "comment", "close", "create"]
    _late_report_of_f(gh)
    third = FakeSMTP.sent[2]
    assert third["Subject"] == "talea CI RED on main — 2222222" and len(FakeSMTP.sent) == 3
    assert gh.open_issue(rma.TITLE)["number"] == 8


def test_a_streak_any_issue_names_or_older_than_the_lookback_is_not_told_again():
    named = {"title": rma.TITLE, "body": f"- Latest failing run: {F['html_url']}"}
    gh = FakeGitHub([G, F, S], filed=[named])
    assert _go(gh, "schedule") == 0 and gh.log == [] and FakeSMTP.sent == []
    old = _run("failure", "2026-11-02T11:00:00Z", "0" * 40)     # 8 days before NOW
    gh = FakeGitHub([G, old, S])
    assert _go(gh, "schedule") == 0 and gh.log == [] and FakeSMTP.sent == []
    assert gh.since == NOW - rma.timedelta(days=rma.LOOKBACK_DAYS)
    other = {"title": rma.LIVENESS.title, "body": f"{F['html_url']}"}   # another target's issue
    gh = FakeGitHub([G, F, S], filed=[other])
    assert _go(gh, "schedule") == 0 and _kinds(gh) == ["create", "comment", "close"]


def test_a_flapping_workflow_sends_at_most_three_late_reports_and_one_summary():
    """Five hidden streaks: the three oldest are told one by one, the other
    two in ONE closed issue and ONE email; the next run tells nothing."""
    runs = []
    for i in range(5):                                       # oldest first, then reversed
        runs += [_run("failure", f"2026-11-0{5 + i}T10:00:00Z", str(i) * 40),
                 _run("success", f"2026-11-0{5 + i}T11:00:00Z", "9" * 40)]
    runs = list(reversed(runs)) + [S]
    gh = FakeGitHub(runs)
    assert _go(gh, "schedule") == 0
    assert _kinds(gh) == ["create", "comment", "close"] * 3 + ["create", "close"]
    assert len(FakeSMTP.sent) == 7
    firsts = [m.get_content() for m in FakeSMTP.sent[0:6:2]]
    assert [f.split("(commit ")[1][:7] for f in firsts] == ["0000000", "1111111", "2222222"]
    summary = FakeSMTP.sent[-1]
    assert summary["Subject"] == "talea CI: 2 more red streaks on main were never reported"
    assert "The oldest began at 2026-11-08T10:00:00Z" in summary.get_content()
    assert all(r["html_url"] in gh.filed[-1]["body"] for r in runs if r["head_sha"][0] in "34")
    assert _go(gh, "schedule") == 0 and len(FakeSMTP.sent) == 7 and len(gh.log) == 11


def test_the_first_red_line_names_the_first_red_runs_commit():
    """Codex's note on the mirror-freshness pull request: "First red run: <time> (commit …)" printed the
    NEWEST run's commit. It is the first red run's own."""
    gh = FakeGitHub(RED_32_DAYS[:4] + RED_32_DAYS[4:])
    assert _go(gh, "workflow_run") == 0
    msg, = FakeSMTP.sent
    assert msg["Subject"] == "talea CI RED on main — ccccccc"                # the newest
    assert "First red run: 2026-10-09T15:01:13Z (commit bbbbbbb)." in msg.get_content()


def test_the_triggering_run_is_read_from_the_event_payload(tmp_path):
    event = tmp_path / "event.json"
    wr = {"id": 42, "conclusion": "failure", "created_at": F["created_at"], "head_sha": F["head_sha"],
          "html_url": F["html_url"], "path": ".github/workflows/ci.yml", "repository": {"full_name": "o/r"}}
    event.write_text(rma.json.dumps({"workflow_run": wr}))
    env = {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "o/r"}
    assert rma.triggering_run(env, rma.CI, None) == {k: wr[k] for k in ("id", "conclusion", "created_at",
                                                                         "head_sha", "html_url")}
    assert rma.triggering_run(env, rma.LIVENESS, None) is None             # another target's run
    assert rma.triggering_run(env, rma.MIRROR_VERIFY, "o/mirror") is None  # the mirror is polled
    assert rma.triggering_run(dict(env, GITHUB_EVENT_NAME="schedule"), rma.CI, None) is None
    assert rma.triggering_run(dict(env, GITHUB_EVENT_PATH=str(tmp_path / "missing")), rma.CI, None) is None
    event.write_text("not json")
    assert rma.triggering_run(env, rma.CI, None) is None


def test_main_hands_the_triggering_run_to_run(monkeypatch, tmp_path):
    seen = {}
    def fake_run(gh, env, *, event, drill=False, target=None, watch_repo=None, trigger=None):
        seen["trigger"] = trigger
        return 0
    event = tmp_path / "event.json"
    event.write_text(rma.json.dumps({"workflow_run": {
        "conclusion": "failure", "html_url": "u", "created_at": "t", "head_sha": "s", "id": 1,
        "path": ".github/workflows/ci.yml", "repository": {"full_name": "o/r"}}}))
    monkeypatch.setattr(rma, "run", fake_run)
    for k, v in (("GITHUB_REPOSITORY", "o/r"), ("GITHUB_TOKEN", "tok"),
                 ("GITHUB_EVENT_NAME", "workflow_run"), ("GITHUB_EVENT_PATH", str(event))):
        monkeypatch.setenv(k, v)
    assert rma.main([]) == 0 and seen["trigger"]["html_url"] == "u"


def test_the_github_client_reads_issues_of_one_title_since_a_time():
    calls = []
    gh = rma.GitHub("o/r", "tok")
    gh.call = lambda method, path, body=None, **kw: calls.append((method, path)) or [
        {"title": rma.TITLE, "body": "x"}, {"title": rma.TITLE, "pull_request": {}}, {"title": "other"}]
    assert gh.issues_since(rma.TITLE, NOW) == [{"title": rma.TITLE, "body": "x"}]
    assert calls == [("GET", "/issues?state=all&since=2026-11-10T12:00:00Z&per_page=100&page=1")]


def test_a_streak_that_begins_before_the_listing_says_its_start_may_be_earlier():
    """GitHub lists the newest 100 runs: a streak with no success before it in
    the listing may have begun earlier than its oldest listed run."""
    gh = FakeGitHub([G, F])
    assert _go(gh, "schedule") == 0 and _kinds(gh) == ["create", "comment", "close"]
    assert "First red run: 2026-11-10T11:00:00Z or earlier (commit fffffff)." in FakeSMTP.sent[0].get_content()
    assert "First red run: 2026-11-10T11:00:00Z or earlier" in gh.filed[-1]["body"]


# --- round 2: exact URLs, open-interval coverage, pagination, failed deliveries ---

def _r(conclusion, created, run_id, sha="a" * 40):
    return {"conclusion": conclusion, "created_at": created, "head_sha": sha,
            "html_url": f"https://example.test/runs/{run_id}"}


def test_a_url_that_only_starts_like_a_reported_runs_does_not_count():
    """Run 123 is not run 1234: an issue naming /runs/1234 does not cover a
    failure at /runs/123 (Codex, round 1)."""
    f, g, s = (_r("failure", "2026-11-10T11:00:00Z", 123, "f" * 40),
               _r("success", "2026-11-10T11:30:00Z", 125), _r("success", "2026-11-09T10:00:00Z", 100))
    other = {"title": rma.TITLE, "body": "- Latest failing run: https://example.test/runs/1234\n"}
    gh = FakeGitHub([g, f, s], filed=[other])
    assert _go(gh, "schedule") == 0 and _kinds(gh) == ["create", "comment", "close"]
    assert rma.named_urls("see https://example.test/runs/1234. and (https://example.test/runs/9)") == {
        "https://example.test/runs/1234", "https://example.test/runs/9"}


def test_an_issue_open_at_any_instant_of_the_streak_covers_it():
    streak, ended = [F], G
    def issue(created, closed):
        return {"title": rma.TITLE, "body": "", "created_at": created, "closed_at": closed}
    assert rma.covered(streak, ended, [issue("2026-11-10T11:10:00Z", "2026-11-10T11:40:00Z")])
    assert rma.covered(streak, ended, [issue("2026-11-01T00:00:00Z", None)])           # still open
    assert rma.covered(streak, ended, [issue("2026-11-10T11:30:00Z", "2026-11-10T11:30:00Z")])  # edges
    assert not rma.covered(streak, ended, [issue("2026-11-01T00:00:00Z", "2026-11-10T10:59:59Z")])
    assert not rma.covered(streak, ended, [issue("2026-11-10T11:30:01Z", None)])         # after it ended


def test_a_red_while_an_incident_is_open_is_covered_and_an_earlier_one_is_still_told():
    """Codex, round 1, point 4: with an issue open, the backfill still runs. A streak
    during the open incident is covered by it; a streak that ended before the
    issue was opened is told late, while the issue stays open."""
    F0 = _r("failure", "2026-11-08T10:00:00Z", 10, "0" * 40)
    G0 = _r("success", "2026-11-08T11:00:00Z", 11)
    F1 = _r("failure", "2026-11-09T10:00:00Z", 12, "1" * 40)
    G1 = _r("success", "2026-11-09T11:00:00Z", 13)
    F2 = _r("failure", "2026-11-10T10:00:00Z", 14, "2" * 40)
    open_since_f1 = {"number": 3, "title": rma.TITLE, "html_url": "https://example.test/issues/3",
                     "created_at": "2026-11-09T10:05:00Z", "closed_at": None}
    gh = FakeGitHub([F2, G1, F1, G0, F0, S], dict(open_since_f1))
    assert _go(gh, "workflow_run") == 0
    assert _kinds(gh) == ["create", "comment", "close"]              # F0 only, told late
    assert "https://example.test/runs/10" in gh.filed[-1]["body"]
    assert "https://example.test/runs/12" not in gh.filed[-1]["body"]


def test_a_long_streak_whose_runs_fell_off_the_listing_is_not_told_again():
    """Codex, round 1, point 2: a reported 32-day streak's first URLs are no longer
    listed; the issue that was open through it covers what is left."""
    tail = [_r("failure", f"2026-11-{d:02d}T10:00:00Z", 200 + d) for d in range(4, 11)]
    green = _r("success", "2026-11-10T23:00:00Z", 300)
    was_open = {"title": rma.TITLE, "body": "- Latest failing run: https://example.test/runs/1",
                "created_at": "2026-10-09T15:05:00Z", "closed_at": "2026-11-10T23:05:00Z"}
    gh = FakeGitHub([green] + list(reversed(tail)), filed=[was_open])
    assert _go(gh, "schedule") == 0 and gh.log == [] and FakeSMTP.sent == []


def test_a_failed_late_red_email_stops_there_and_the_next_run_finishes():
    """Codex, round 1, point 6: the red email fails, so there is no comment, no close
    and no green email; the run fails; nothing more is told late. The issue stays
    open; the next run closes it on the ordinary path and tells the next streak."""
    F2 = _r("failure", "2026-11-10T11:40:00Z", 21, "2" * 40)
    G2 = _r("success", "2026-11-10T11:50:00Z", 22, "3" * 40)
    gh = FakeGitHub([G2, F2, G, F, S])
    FakeSMTP.fail = True
    assert _go(gh, "schedule") == 1
    assert _kinds(gh) == ["create"] and FakeSMTP.sent == []
    FakeSMTP.fail = False
    assert _go(gh, "schedule") == 0
    assert _kinds(gh) == ["create", "create", "comment", "close", "comment", "close"]
    assert "https://example.test/runs/21" in gh.filed[1]["body"]       # F2, told late
    assert gh.log[-2][1] == 7 and gh.log[-1] == ("close", 7)          # the first one, closed
    subjects = [m["Subject"] for m in FakeSMTP.sent]
    assert subjects == ["talea CI RED on main — 2222222", "talea CI green again on main — 3333333",
                        "talea CI green again on main — 3333333"]


def test_a_failed_summary_email_leaves_its_issue_open():
    runs = []
    for i in range(4):
        runs += [_r("failure", f"2026-11-0{5 + i}T10:00:00Z", 40 + 2 * i, str(i) * 40),
                 _r("success", f"2026-11-0{5 + i}T11:00:00Z", 41 + 2 * i)]
    gh = FakeGitHub(list(reversed(runs)) + [S])
    real = FakeSMTP.send_message
    def fail_the_summary(self, msg):
        if "more red streaks" in msg["Subject"]:
            raise OSError("smtp down")
        real(self, msg)
    FakeSMTP.send_message = fail_the_summary
    try:
        assert _go(gh, "schedule") == 1
    finally:
        FakeSMTP.send_message = real
    assert _kinds(gh) == ["create", "comment", "close"] * 3 + ["create"]     # never closed
    assert gh.issue["number"] == 10 and "https://example.test/runs/46" in gh.issue["body"]


def test_the_current_red_says_or_earlier_when_no_success_precedes_it():
    gh = FakeGitHub([_r("failure", "2026-11-10T11:00:00Z", 51, "f" * 40),
                     _r("failure", "2026-11-10T10:00:00Z", 50, "e" * 40)])
    assert _go(gh, "workflow_run") == 0
    msg, = FakeSMTP.sent
    assert "First red run: 2026-11-10T10:00:00Z or earlier (commit eeeeeee)." in msg.get_content()
    assert "First red run: 2026-11-10T10:00:00Z or earlier" in gh.filed[-1]["body"]


def _paged(pages, calls):
    def call(method, path, body=None, repo=None, auth=True):
        calls.append((path, auth))
        n = int(path.rsplit("page=", 1)[1])
        if isinstance(pages[n - 1], Exception):
            raise pages[n - 1]
        return pages[n - 1]
    return call


def test_the_run_history_is_read_page_by_page_until_it_is_enough():
    def page(day, conclusion="failure", n=100):
        return {"workflow_runs": [_r(conclusion, f"2026-11-{day:02d}T10:00:00Z", day * 1000 + k)
                                  for k in range(n)]}
    since = datetime(2026, 11, 3, tzinfo=timezone.utc)
    gh, calls = rma.GitHub("o/r", "tok"), []
    gh.call = _paged([page(9), page(5), page(2, "success"), page(1)], calls)
    runs = gh.workflow_runs("ci.yml", enough=lambda rs: rma.enough_history(rs, since))
    assert len(runs) == 300 and [p.rsplit("page=", 1)[1] for p, _ in calls] == ["1", "2", "3"]
    calls.clear()
    gh.call = _paged([page(9), page(8, n=40)], calls)                # a short page ends it
    assert len(gh.workflow_runs("ci.yml", enough=lambda rs: False)) == 140 and len(calls) == 2
    calls.clear()
    gh.call = _paged([page(9)] * 20, calls)
    with pytest.raises(rma.HistoryCut) as cut:              # the cap: never taken as complete
        gh.workflow_runs("ci.yml", enough=lambda rs: False)
    assert len(cut.value.runs) == 100 * rma.MAX_PAGES and len(calls) == rma.MAX_PAGES
    calls.clear()
    gh.call = _paged([page(9)], calls)
    assert len(gh.workflow_runs("ci.yml")) == 100 and len(calls) == 1      # one page by default


def test_the_mirrors_pages_are_read_without_the_token_once_github_refuses_it():
    refused = rma.urllib.error.HTTPError("u", 403, "forbidden", {}, None)
    pages = {1: [refused, {"workflow_runs": [_r("failure", "2026-11-09T10:00:00Z", k) for k in range(100)]}],
             2: [{"workflow_runs": [_r("success", "2026-11-01T10:00:00Z", 999)]}]}
    calls = []
    def call(method, path, body=None, repo=None, auth=True):
        calls.append((int(path.rsplit("page=", 1)[1]), auth))
        got = pages[calls[-1][0]].pop(0)
        if isinstance(got, Exception):
            raise got
        return got
    gh = rma.GitHub("o/r", "tok")
    gh.call = call
    runs = gh.workflow_runs("verify.yml", "o/mirror", enough=lambda rs: False)    # page 2 is short: the end
    assert len(runs) == 101 and calls == [(1, True), (1, False), (2, False)]


def test_the_issues_are_read_page_by_page():
    mine = {"title": rma.TITLE, "number": 150, "body": ""}
    pages = [[{"title": "other", "number": k} for k in range(100)],
             [{"title": "other", "number": 100, "pull_request": {}}, mine]]
    calls = []
    gh = rma.GitHub("o/r", "tok")
    gh.call = lambda method, path, body=None, **kw: calls.append(path) or pages[int(path.rsplit("page=", 1)[1]) - 1]
    assert gh.open_issue(rma.TITLE) == mine
    assert calls == ["/issues?state=open&per_page=100&page=1", "/issues?state=open&per_page=100&page=2"]
    assert gh.issues_since(rma.TITLE, NOW) == [mine]


def test_enough_history_needs_the_lookback_and_a_success_at_its_start():
    since = datetime(2026, 11, 3, tzinfo=timezone.utc)
    new_red, old_red = _r("failure", "2026-11-09T10:00:00Z", 1), _r("failure", "2026-11-01T10:00:00Z", 2)
    old_green = _r("success", "2026-11-01T09:00:00Z", 3)
    assert not rma.enough_history([], since)
    assert not rma.enough_history([new_red], since)                       # not back to the lookback
    assert not rma.enough_history([new_red, old_red], since)              # the oldest streak is open
    assert rma.enough_history([new_red, old_red, old_green], since)
    assert not rma.enough_history([new_red, _r("cancelled", "2026-11-01T10:00:00Z", 4)], since)


def test_an_open_issue_not_updated_lately_still_covers_its_incident():
    """GitHub's `since` is the last update: an issue opened long ago and not
    touched since is not in that listing. It is open, so it is read as the
    open issue, and it covers a streak that ended during it."""
    quiet = {"number": 4, "title": rma.TITLE, "html_url": "https://example.test/issues/4",
             "created_at": "2026-10-01T00:00:00Z", "closed_at": None, "updated_at": "2026-10-01T00:00:00Z"}
    gh = FakeGitHub([G, F, S], dict(quiet))
    assert gh.issues_since(rma.TITLE, NOW - rma.timedelta(days=7)) == []
    assert _go(gh, "schedule") == 0
    assert _kinds(gh) == ["comment", "close"]               # the ordinary close, nothing told late


def test_the_history_is_read_past_a_success_inside_the_lookback():
    """A success inside the lookback does not end the reading: older failures in
    the lookback lie behind it."""
    def page(day, conclusion, n=100):
        return {"workflow_runs": [_r(conclusion, f"2026-11-{day:02d}T10:00:00Z", day * 1000 + k)
                                  for k in range(n)]}
    since = datetime(2026, 11, 3, tzinfo=timezone.utc)
    gh, calls = rma.GitHub("o/r", "tok"), []
    gh.call = _paged([page(9, "failure"), page(8, "success"), page(5, "failure"),
                      page(2, "success"), page(1, "failure")], calls)
    runs = gh.workflow_runs("ci.yml", enough=lambda rs: rma.enough_history(rs, since))
    assert len(calls) == 4 and len(runs) == 400



# --- round 3 (Codex, round 2) ---

def test_a_two_failure_streak_is_covered_by_an_issue_open_only_near_its_first_failure():
    """The streak's first failure is its EARLIEST, whatever the order it is
    held in: an issue open from just after the first failure to before the
    second covers the streak."""
    first = _r("failure", "2026-11-10T10:00:00Z", 60, "1" * 40)
    second = _r("failure", "2026-11-10T11:00:00Z", 61, "2" * 40)
    green = _r("success", "2026-11-10T11:30:00Z", 62)
    near_first = {"title": rma.TITLE, "body": "", "created_at": "2026-11-10T10:05:00Z",
                  "closed_at": "2026-11-10T10:30:00Z"}
    assert rma.covered([first, second], green, [near_first])
    assert rma.covered([second, first], green, [near_first])
    gh = FakeGitHub([green, second, first, S], filed=[dict(near_first)])
    assert _go(gh, "schedule") == 0 and gh.log == [] and FakeSMTP.sent == []


class CutGitHub(FakeGitHub):
    """A GitHub whose reads hit their page cap: `where` is "runs", "issues" or "open"."""
    def __init__(self, runs, where, **kw):
        super().__init__(runs, **kw)
        self.where = where
    def workflow_runs(self, workflow, repo=None, enough=None, stop=None):
        if self.where == "runs":
            raise rma.HistoryCut(f"the run history of {workflow}", self.runs)
        return super().workflow_runs(workflow, repo, enough, stop)
    def issues_since(self, title, since):
        if self.where == "issues":
            raise rma.HistoryCut("the issues")
        return super().issues_since(title, since)
    def open_issue(self, title):
        if self.where == "open":
            raise rma.HistoryCut("the issues")
        return super().open_issue(title)


HISTORY = "red-main could not read enough history for CI"


def _cut_email():
    msg = FakeSMTP.sent[-1]
    assert msg["Subject"] == "talea red-main could not read enough history for CI"
    assert msg.get_content().startswith(
        "red-main could not read enough history for CI; alerts may be missing.")
    return msg.get_content()


def _fault_log(gh):
    return [e for e in gh.log if e[0] != "label"]


def test_a_run_history_cut_by_the_page_cap_is_a_fault_with_its_own_issue():
    """Codex, round 2: reaching the cap is never "complete". No late report is
    made from a cut history; the current state is still judged FIRST; the
    fault is told through its own labelled issue (one email); the run fails."""
    gh = CutGitHub([G, F, S], "runs")
    assert _go(gh, "schedule") == 1
    assert _fault_log(gh) == [("create", HISTORY, "owner")]     # F is NOT told late from a cut history
    assert gh.issue["labels"] == [rma.FAULT_LABEL] and ("label", rma.FAULT_LABEL) in gh.log
    assert "What could not be read in full: the run history of ci.yml." in _cut_email()
    assert len(FakeSMTP.sent) == 1
    red_now = CutGitHub([F, S], "runs")
    FakeSMTP.sent = []
    assert _go(red_now, "workflow_run") == 1
    assert [e[1] for e in _fault_log(red_now)] == [rma.TITLE, HISTORY]   # the red FIRST, then the fault
    assert len(FakeSMTP.sent) == 2 and FakeSMTP.sent[0]["Subject"].startswith("talea CI RED")


def test_issues_cut_by_the_page_cap_skip_the_late_reports_and_fail():
    gh = CutGitHub([G, F, S], "issues")
    assert _go(gh, "schedule") == 1 and _fault_log(gh) == [("create", HISTORY, "owner")]
    assert "What could not be read in full: the issues." in _cut_email()


def test_an_open_issue_that_cannot_be_known_stops_everything_but_the_fault():
    gh = CutGitHub([F, S], "open")
    assert _go(gh, "workflow_run") == 1 and _fault_log(gh) == [("create", HISTORY, "owner")]
    assert len(FakeSMTP.sent) == 1 and _cut_email()


def test_a_cut_with_no_decisive_run_is_still_told():
    """Codex, round 3: ten full pages of cancelled runs read as "no decisive
    run" returned 0 before the cut was told."""
    cancelled = [_r("cancelled", f"2026-11-10T10:{m:02d}:00Z", 900 + m) for m in range(5)]
    gh = CutGitHub(cancelled, "runs")
    assert _go(gh, "schedule") == 1
    assert _fault_log(gh) == [("create", HISTORY, "owner")] and len(FakeSMTP.sent) == 1


def test_the_cut_fault_is_told_once_reminded_daily_and_closed_once():
    """Codex, round 3: no email on every invocation. First run: the issue and
    one email. Same day again: nothing. The daily schedule: one comment and
    one reminder. A run that reads enough: the issue closed, one email."""
    gh = CutGitHub([G, F, S], "runs")
    assert _go(gh, "workflow_run") == 1 and len(FakeSMTP.sent) == 1
    assert _go(gh, "workflow_run") == 1 and len(FakeSMTP.sent) == 1 and len(_fault_log(gh)) == 1
    assert _go(gh, "schedule") == 1 and len(FakeSMTP.sent) == 2
    assert gh.log[-1][0] == "comment" and "Still cannot read enough history" in gh.log[-1][2]
    assert FakeSMTP.sent[-1]["Subject"] == "talea red-main still cannot read enough history for CI"
    gh.where = None                                        # history readable again
    gh.filed.append({"title": rma.TITLE, "body": F["html_url"]})   # F was told meanwhile
    gh.filed[-1].setdefault("created_at", NOW_Z); gh.filed[-1].setdefault("closed_at", NOW_Z)
    assert _go(gh, "workflow_run") == 0
    assert gh.log[-2][0] == "comment" and gh.log[-1] == ("close", 7)
    ok = FakeSMTP.sent[-1]
    assert ok["Subject"] == "talea red-main reads enough history again for CI"
    assert "history readable again" in ok.get_content() and len(FakeSMTP.sent) == 3
    assert _go(gh, "workflow_run") == 0 and len(FakeSMTP.sent) == 3        # closed: nothing more


def test_a_fault_listing_that_fails_never_stops_the_ordinary_red():
    """Codex, round 4: the fault path cannot suppress the target's own alert.
    The label listing fails: the red still opens its issue and emails; about
    the fault nothing is done (no issue, no email); the run fails."""
    gh = FakeGitHub([F, S])
    gh.faults_fail = rma.urllib.error.URLError("down")
    assert _go(gh, "workflow_run") == 1
    assert gh.log == [("create", rma.TITLE, "owner")] and len(FakeSMTP.sent) == 1
    cut = CutGitHub([F, S], "runs")
    cut.faults_fail = OSError("down")
    FakeSMTP.sent = []
    assert _go(cut, "workflow_run") == 1
    assert _fault_log(cut) == [("create", rma.TITLE, "owner")] and len(FakeSMTP.sent) == 1


def test_an_ordinary_alert_that_fails_never_stops_the_fault_path():
    class Broken(CutGitHub):
        def create_issue(self, title, body, owner, labels=None):
            if title == rma.TITLE:
                raise OSError("issue API down")
            return super().create_issue(title, body, owner, labels)
    gh = Broken([F, S], "runs")
    assert _go(gh, "workflow_run") == 1
    assert _fault_log(gh) == [("create", HISTORY, "owner")] and len(FakeSMTP.sent) == 1


def test_the_recovery_email_never_says_nothing_to_do():
    """Codex, round 4: history can become readable while the target is red."""
    body = rma.build_email("email_history_ok", {"run_url": "u", "issue_url": "i"},
                           sender="a@example.test", to="b@example.test").get_content()
    assert "nothing to do" not in body.lower() and "history readable again" in body
    gh = FakeGitHub([F, S], filed=[{"number": 3, "title": HISTORY, "labels": [rma.FAULT_LABEL],
                                    "html_url": "https://example.test/issues/3", "closed_at": None}])
    assert _go(gh, "workflow_run") == 0
    red, readable = FakeSMTP.sent                         # the target is red, history readable again
    assert red["Subject"].startswith("talea CI RED")
    assert readable["Subject"] == "talea red-main reads enough history again for CI"
    assert all("nothing to do" not in m.get_content().lower() for m in FakeSMTP.sent)


def test_a_label_that_cannot_be_confirmed_opens_nothing_and_emails_nothing_every_run(capsys):
    """Codex, round 5: fail closed. Without the label, a fault issue could not
    be found by a later run and would be opened and emailed again each time.
    So: no issue, no email, exit 1, run after run; and the target's own alert
    is untouched. When history is readable again: nothing to close, exit 0."""
    gh = CutGitHub([G, F, S], "runs")
    gh.label_fails = OSError("labels API down")
    for _ in range(3):
        assert _go(gh, "workflow_run") == 1
    assert [e for e in gh.log if e[0] == "create"] == [] and FakeSMTP.sent == []
    assert f"the label {rma.FAULT_LABEL} cannot be confirmed (OSError)" in capsys.readouterr().out
    gh.where = None
    gh.filed.append({"title": rma.TITLE, "body": F["html_url"], "created_at": NOW_Z, "closed_at": NOW_Z})
    assert _go(gh, "workflow_run") == 0 and FakeSMTP.sent == []


def test_an_issue_returned_without_the_label_gets_it_added():
    gh = CutGitHub([G, F, S], "runs")
    gh.label_dropped = True
    assert _go(gh, "workflow_run") == 1
    assert ("add-label", 7) in gh.log and gh.issue["labels"] == [rma.FAULT_LABEL]
    assert len(FakeSMTP.sent) == 1                               # the one fault email
    assert _go(gh, "workflow_run") == 1                         # found by label: no second issue
    assert [e for e in gh.log if e[0] == "create"] == [("create", HISTORY, "owner")]
    assert len(FakeSMTP.sent) == 1


def test_an_issue_that_cannot_carry_the_label_is_closed_at_once_without_email(capsys):
    for how in ("add_fails", "add_ignored"):
        FakeSMTP.sent = []
        gh = CutGitHub([G, F, S], "runs")
        gh.label_dropped = True
        setattr(gh, how, OSError("down") if how == "add_fails" else True)
        assert _go(gh, "workflow_run") == 1
        assert gh.log[-2] == ("close", 7) and gh.log[-1][0] == "comment"      # closed FIRST, then said
        assert gh.log[-1][2].startswith("Closed: the label") and FakeSMTP.sent == []
        out = capsys.readouterr().out
        assert out.index("closing it; no email is sent") < out.index("… it is closed")
        gh.where = None                                          # recovery: nothing open to close
        gh.filed.append({"title": rma.TITLE, "body": F["html_url"], "created_at": NOW_Z, "closed_at": NOW_Z})
        assert _go(gh, "workflow_run") == 0 and FakeSMTP.sent == []


def test_an_issue_that_cannot_be_labelled_nor_closed_sends_nothing_and_claims_no_closure(capsys):
    """Codex, round 6: if GitHub refuses the close, no comment claims it."""
    class Unclosable(CutGitHub):
        def close(self, number):
            raise OSError("close API down")
    gh = Unclosable([G, F, S], "runs")
    gh.label_dropped, gh.add_fails = True, OSError("down")
    assert _go(gh, "workflow_run") == 1 and FakeSMTP.sent == []
    out = capsys.readouterr().out
    assert "the close could not be confirmed (OSError); the issue may still be open" in out
    assert "closing it; no email is sent" in out
    assert "is closed" not in out and "closed and" not in out          # Codex, round 7: never claimed
    assert not [e for e in gh.log if e[0] == "comment"]


def test_a_failing_comment_never_stops_the_close_run_after_run(capsys):
    """Codex, round 6: the close is on its own; the comment that says why comes
    after it, and its failure changes nothing: every unlabelled issue is closed,
    no email, every run."""
    class Mute(CutGitHub):
        def comment(self, number, body):
            raise OSError("comment API down")
    gh = Mute([G, F, S], "runs")
    gh.label_dropped, gh.add_fails = True, OSError("down")
    for n in (7, 8, 9):
        assert _go(gh, "workflow_run") == 1
        assert gh.log[-1] == ("close", n)
    assert FakeSMTP.sent == []
    assert "closed, but the comment saying why failed (OSError)" in capsys.readouterr().out


def test_a_created_issue_without_a_number_sends_nothing(capsys):
    """Sonnet, round 6: it can be neither labelled nor closed nor found."""
    class Numberless(CutGitHub):
        def create_issue(self, title, body, owner, labels=None):
            issue = super().create_issue(title, body, owner, labels)
            return {k: v for k, v in issue.items() if k != "number"}
    gh = Numberless([G, F, S], "runs")
    assert _go(gh, "workflow_run") == 1 and FakeSMTP.sent == []
    assert "came back without a number" in capsys.readouterr().out
    assert not [e for e in gh.log if e[0] in ("add-label", "close", "comment")]


def test_the_fault_issues_are_listed_by_label_to_the_end():
    """No search: the open issues labelled red-main-fault, every page; a fault
    issue on page 2 is found, so no second one is opened."""
    mine = {"title": HISTORY, "number": 150, "labels": [{"name": rma.FAULT_LABEL}]}
    pages = [[{"title": "other fault", "number": k} for k in range(100)], [mine]]
    calls = []
    gh = rma.GitHub("o/r", "tok")
    gh.call = lambda method, path, body=None, **kw: calls.append((method, path, body)) or \
        pages[int(path.rsplit("page=", 1)[1]) - 1]
    assert rma._open_fault(gh, HISTORY) == mine
    assert [c[1] for c in calls] == [f"/issues?state=open&labels={rma.FAULT_LABEL}&per_page=100&page=1",
                                     f"/issues?state=open&labels={rma.FAULT_LABEL}&per_page=100&page=2"]
    assert rma._labelled(mine) and not rma._labelled({"labels": ["x"]}) and rma._labelled({"labels": [rma.FAULT_LABEL]})
    calls.clear()
    pages = [[{"title": "other", "number": 1}] * 100] * 30
    with pytest.raises(rma.HistoryCut):
        gh.fault_issues()                                  # never read to its end: never taken as complete
    calls.clear()
    gh.call = lambda method, path, body=None, **kw: calls.append((method, path, body)) or {}
    gh.create_issue("t", "b", "owner", labels=[rma.FAULT_LABEL])
    assert calls[-1][2]["labels"] == [rma.FAULT_LABEL]
    gh.create_issue("t", "b", "owner")
    assert "labels" not in calls[-1][2]


def test_the_label_is_read_then_made_and_anything_else_is_not_confirmed():
    def http(code):
        return rma.urllib.error.HTTPError("u", code, "x", {}, None)
    gh, calls = rma.GitHub("o/r", "tok"), []
    gh.call = lambda method, path, body=None, **kw: calls.append((method, path)) or {"name": rma.FAULT_LABEL}
    gh.ensure_fault_label()
    assert calls == [("GET", f"/labels/{rma.FAULT_LABEL}")]                  # exists: nothing made
    for post, ok in ((None, True), (http(422), True), (http(403), False)):
        calls = []
        def call(method, path, body=None, **kw):
            calls.append((method, path))
            if method == "GET":
                raise http(404)
            if post:
                raise post
            return {}
        gh.call = call
        if ok:
            gh.ensure_fault_label()
        else:
            with pytest.raises(rma.urllib.error.HTTPError):
                gh.ensure_fault_label()
        assert calls == [("GET", f"/labels/{rma.FAULT_LABEL}"), ("POST", "/labels")]
    gh.call = lambda method, path, body=None, **kw: (_ for _ in ()).throw(http(500))
    with pytest.raises(rma.urllib.error.HTTPError):
        gh.ensure_fault_label()                                            # unreadable: not confirmed
    seen = []
    gh.call = lambda method, path, body=None, **kw: seen.append((method, path, body)) or [{"name": "x"}]
    assert gh.add_labels(7, [rma.FAULT_LABEL]) == [{"name": "x"}]
    assert seen == [("POST", "/issues/7/labels", {"labels": [rma.FAULT_LABEL]})]
    gh.call = lambda method, path, body=None, **kw: None
    assert gh.add_labels(7, [rma.FAULT_LABEL]) == []


def test_search_is_gone():
    code = (ROOT / "scripts" / "red_main_alert.py").read_text()
    assert "/search/" not in code and "find_open_issue" not in code


def test_the_issues_reader_never_returns_a_cut_listing():
    gh = rma.GitHub("o/r", "tok")
    gh.call = lambda method, path, body=None, **kw: [{"title": "other", "number": 1}] * 100
    with pytest.raises(rma.HistoryCut):
        gh.open_issue(rma.TITLE)


def test_the_summary_email_does_not_say_closed_before_the_close():
    body = rma.build_email("email_late_summary", {"streaks": 2, "issue_url": "u"},
                           sender="a@example.test", to="b@example.test").get_content()
    assert "(closed)" not in body and "(being closed once this email is sent)" in body


def test_the_summary_says_or_earlier_when_its_oldest_run_is_the_oldest_read():
    """Sonnet, round 2. Through run() the oldest streaks are told one by one
    first, so the summary's oldest is only the oldest read if that changes;
    the wording is pinned on the function itself."""
    streak = ([_r("failure", "2026-11-05T10:00:00Z", 70, "7" * 40)], _r("success", "2026-11-05T11:00:00Z", 71))
    for known, says in ((True, "The oldest began at 2026-11-05T10:00:00Z:"),
                        (False, "The oldest began at 2026-11-05T10:00:00Z or earlier:")):
        FakeSMTP.sent = []
        gh = FakeGitHub([])
        assert rma.report_late_summary(gh, ENV, [streak], owner="owner", target=rma.CI,
                                       start_known=known, _smtp=FakeSMTP)
        assert says in FakeSMTP.sent[-1].get_content()


def test_a_fault_path_that_fails_after_the_red_is_reported_still_fails_the_run(capsys):
    class Broken(CutGitHub):
        def create_issue(self, title, body, owner, labels=None):
            if title == HISTORY:
                raise OSError("issue API down")
            return super().create_issue(title, body, owner, labels)
    gh = Broken([F, S], "runs")
    assert _go(gh, "workflow_run") == 1
    assert _fault_log(gh) == [("create", rma.TITLE, "owner")] and len(FakeSMTP.sent) == 1
    assert "the history fault could not be handled (OSError)" in capsys.readouterr().out


def test_a_fault_that_comes_back_after_its_issue_closed_opens_a_new_one():
    """Sonnet, round 4: cut, recovery (closed, one email), cut again: a NEW
    issue and one email, not silence."""
    gh = CutGitHub([G, F, S], "runs")
    assert _go(gh, "workflow_run") == 1 and len(FakeSMTP.sent) == 1
    gh.where = None
    gh.filed.append({"title": rma.TITLE, "body": F["html_url"], "created_at": NOW_Z, "closed_at": NOW_Z})
    assert _go(gh, "workflow_run") == 0 and len(FakeSMTP.sent) == 2 and gh.log[-1] == ("close", 7)
    gh.where = "runs"
    assert _go(gh, "workflow_run") == 1
    assert [e for e in _fault_log(gh) if e[0] == "create"] == [("create", HISTORY, "owner")] * 2
    assert gh.issue["number"] == 8 and len(FakeSMTP.sent) == 3
    assert FakeSMTP.sent[-1]["Subject"] == "talea red-main could not read enough history for CI"



# --- the fifth target: when each receipt reached GitHub (register T-35) ---

def test_a_red_push_times_run_opens_its_own_issue_and_says_what_red_means():
    gh = FakeGitHub([_run("failure", "2026-11-16T18:25:00Z")])
    assert _go(gh, "workflow_run", target=rma.PUSH_TIMES) == 0
    assert gh.log == [("create", "The receipt push-time check is red", "owner")]
    assert gh.read == ("receipt-push-times.yml", None)
    assert FakeSMTP.sent[-1]["Subject"].startswith("talea receipt push times RED on origin")
    body = rma.build_email("email_still_red", {"days": 1, "failed_runs": 2}, sender="a@example.test",
                           to="b@example.test", target=rma.PUSH_TIMES).get_content()
    assert "Red can mean either; the run log is the authority." in body
    assert "UNVERIFIABLE (exit 1, trigger T3)" in body and "CANNOT JUDGE (exit 2, trigger T4)" in body
    assert "this is not a leak finding" in body
    assert "A failed step before the check: the check did not run." in body
    assert "The next successful run closes this issue." in body
    assert "leak." not in rma.PUSH_TIMES.title.lower() and "leak" not in rma.PUSH_TIMES.title.lower()


def test_push_times_target_is_selectable_and_reads_this_repo(monkeypatch):
    seen = {}
    def fake_run(gh, env, *, event, drill=False, target=None, watch_repo=None, trigger=None):
        seen.update(target=target, watch_repo=watch_repo)
        return 0
    monkeypatch.setattr(rma, "run", fake_run)
    for k, v in (("GITHUB_REPOSITORY", "o/r"), ("GITHUB_TOKEN", "tok"), ("GITHUB_EVENT_NAME", "schedule")):
        monkeypatch.setenv(k, v)
    assert rma.main(["--target", "push-times"]) == 0
    assert seen == {"target": rma.PUSH_TIMES, "watch_repo": None}


def test_red_main_workflow_also_reports_the_push_times_run():
    text = private_file(".github/workflows/red-main.yml").read_text()
    step = text.split("- name: Report the receipt push times (issue + email)", 1)[1]
    assert "if: ${{ always() && !inputs.drill }}" in step.split("run:", 1)[0]
    assert "run: uv run --no-project python scripts/red_main_alert.py --target push-times" in step


# --- the eleventh target: the token-route freshness check (token-route-freshness.yml) ---

def test_red_main_workflow_also_reports_the_token_route_freshness():
    """Both halves of the wiring, as for the kicker: triggered by the check's
    runs (by its `name:`), and a step that reads them, each key at its exact
    column."""
    name = re.search(r"^name:\s*(\S+)\s*$",
                     private_file(".github/workflows/token-route-freshness.yml").read_text(), re.M).group(1)
    text = private_file(".github/workflows/red-main.yml").read_text()
    listed = re.search(r"workflow_run:\s*\n\s*workflows: \[([^\]]*)\]", text).group(1)
    assert name in [w.strip() for w in listed.split(",")]
    step, indent = _step_alone(text, "Report the token-route freshness (issue + email)")
    key = " " * (indent + 2)
    var = key + "  "
    assert re.search(rf"^{key}if: \$\{{\{{ always\(\) && !inputs\.drill \}}\}}[ ]*$", step, re.M), step
    assert re.search(rf"^{key}run: uv run --no-project python scripts/red_main_alert\.py "
                     rf"--target token-route[ ]*$", step, re.M), step
    for secret in ("ALERT_SMTP_USER", "ALERT_SMTP_PASSWORD", "ALERT_EMAIL_TO"):
        assert re.search(rf"^{var}{secret}: \$\{{\{{ secrets\.{secret} \}}\}}[ ]*$", step, re.M), secret
    assert rma.TARGETS["token-route"] is rma.TOKEN_ROUTE
    assert rma.TOKEN_ROUTE.workflow == "token-route-freshness.yml"


def test_a_red_token_route_run_opens_its_own_issue_and_says_what_red_means():
    gh = FakeGitHub([_run("failure", "2026-12-06T12:23:40Z")])
    assert _go(gh, "workflow_run", target=rma.TOKEN_ROUTE) == 0
    assert _target_log(gh, rma.TOKEN_ROUTE) == [("create", rma.TOKEN_ROUTE.title, "owner")]
    assert gh.read == ("token-route-freshness.yml", None)
    assert "token-route freshness RED on main" in FakeSMTP.sent[-1]["Subject"]
    body = rma.build_email("email_still_red", {"days": 1, "failed_runs": 2}, sender="a@example.test",
                           to="b@example.test", target=rma.TOKEN_ROUTE).get_content()
    assert "STALE (exit 1)" in body and "CANNOT JUDGE (exit 2)" in body
    assert "most recent Sunday whose 13:00 Madrid has passed" in body
    assert "the server's journal has the reason" in body
    assert "A failed step before the check" in body
    assert "red-main never closes this issue: a person checks a green run and closes it" in body


def test_a_green_token_route_run_asks_for_a_check_and_close():
    red = _krun("failure", "2026-12-06T12:23:40Z")
    issue = {"number": 9, "title": rma.TOKEN_ROUTE.title, "html_url": "https://example.test/issues/9",
             "body": _naming(rma.TOKEN_ROUTE, red)}
    gh = FakeGitHub([_krun("success", "2026-12-07T12:23:40Z"), red], issue)
    assert _go(gh, "workflow_run", target=rma.TOKEN_ROUTE) == 0
    assert [e[0] for e in gh.log] == ["comment", "comment"] and [k for k, _ in _checks(gh)] == ["pending", "sent"]
    assert FakeSMTP.sent[-1]["Subject"] == "talea token-route freshness green on main: check and close the issue"


def test_red_main_reports_the_bitcoin_anchors_check():
    """The wiring (the check's `name:` in the trigger list, a step that reads its
    runs) and what the email says a red run means."""
    name = re.search(r"^name:\s*(\S+)\s*$",
                     private_file(".github/workflows/bitcoin-anchors.yml").read_text(), re.M).group(1)
    text = private_file(".github/workflows/red-main.yml").read_text()
    listed = re.search(r"workflow_run:\s*\n\s*workflows: \[([^\]]*)\]", text).group(1)
    assert name in [w.strip() for w in listed.split(",")]
    step, indent = _step_alone(text, "Report the Bitcoin anchors (issue + email)")
    key = " " * (indent + 2)
    assert re.search(rf"^{key}if: \$\{{\{{ always\(\) && !inputs\.drill \}}\}}[ ]*$", step, re.M), step
    assert re.search(rf"^{key}run: uv run --no-project python scripts/red_main_alert\.py "
                     rf"--target anchors[ ]*$", step, re.M), step
    for secret in ("ALERT_SMTP_USER", "ALERT_SMTP_PASSWORD", "ALERT_EMAIL_TO"):
        assert re.search(rf"^{key}  {secret}: \$\{{\{{ secrets\.{secret} \}}\}}[ ]*$", step, re.M), secret
    assert rma.TARGETS["anchors"] is rma.ANCHORS
    gh = FakeGitHub([_run("failure", "2026-12-20T13:27:40Z")])
    assert _go(gh, "workflow_run", target=rma.ANCHORS) == 0
    assert _target_log(gh, rma.ANCHORS) == [("create", rma.ANCHORS.title, "owner")]
    assert gh.read == ("bitcoin-anchors.yml", None)
    assert "Bitcoin anchors RED on main" in FakeSMTP.sent[-1]["Subject"]
    sent = " ".join(FakeSMTP.sent[-1].get_content().split())             # the first email, as it went out
    for meaning in (
            "LATE, NOT DISCLOSED (exit 1): the earliest Bitcoin block covering a receipt was mined at or after the "
            "nominal time its prices published, so its anchor does not show that it came first;",
            "NO BLOCK AFTER 8 DAYS (exit 1): the weekly upgrade did not reach main, or the OpenTimestamps calendars "
            "did not deliver.",
            "NOT MEASURED (exit 2, or beside a finding): some days have no answer from an explorer, which the next "
            "daily run asks again, or a market's files are missing or cannot be read, which someone must repair.",
            "The run log says which it is.",
            "None of these in the log: the check failed before its result (checkout, setup, time limit, or a "
            "traceback)."):
        assert meaning in sent


@pytest.mark.parametrize("key", sorted(set(rma.TARGETS) - {"schedules"}))
def test_the_first_red_email_says_what_a_red_run_means(key):
    """A streak that ends before the daily reminder sends no other."""
    t = rma.TARGETS[key]
    body = rma.build_email("email_red", {"runs": "", "run_url": "u"}, sender="a@example.test",
                           to="b@example.test", target=t).get_content()
    assert t.why and body.replace("\r\n", "\n").endswith(f"\n\n{t.why}\n")


def test_token_route_target_is_selectable_and_reads_this_repo(monkeypatch):
    seen = {}

    def fake_run(gh, env, *, event, drill=False, target=None, watch_repo=None, trigger=None):
        seen.update(target=target, watch_repo=watch_repo)
        return 0
    monkeypatch.setattr(rma, "run", fake_run)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    assert rma.main(["--target", "token-route"]) == 0
    assert seen == {"target": rma.TOKEN_ROUTE, "watch_repo": None}


# the targets whose check judges main as it is when it runs, and where its log says so
JUDGE_MAIN_AS_IT_IS = [rma.TOKEN_ROUTE, rma.HC_ROUTING_JP, rma.HC_ROUTING_ERCOT]


@pytest.mark.parametrize("target", [rma.HC_ROUTING_JP, rma.HC_ROUTING_ERCOT], ids=lambda t: t.label)
def test_a_routing_alert_names_the_triggering_commit_and_where_the_judged_one_is(target):
    """The first red, the check-and-close request and the late report: each
    names the commit that TRIGGERED the run, and sends the reader to the log."""
    note = ('the run log\'s "main at" line names the main judged and its verdict line the '
            "receipt's push, if the run got that far")
    red, green = _krun("failure", "2026-12-06T16:20:00Z", "a" * 40), _krun("success", "2026-12-07T16:20:00Z", "b" * 40)
    gh = FakeGitHub([red])
    assert _go(gh, "workflow_run", target=target) == 0
    first = FakeSMTP.sent[-1]
    assert f"(triggering commit `aaaaaaa`; {note})" in gh.filed[-1]["body"]
    assert first["Subject"].endswith("— triggering commit aaaaaaa")
    assert f"(triggering commit aaaaaaa; {note})" in first.get_content()
    gh = FakeGitHub([green, red], issue=dict(_issue_of(target), body=_naming(target, red)))
    assert _go(gh, "workflow_run", target=target) == 0
    assert f"(triggering commit bbbbbbb; {note})" in FakeSMTP.sent[-1].get_content(), "the check-and-close email too"
    gh = FakeGitHub([green, red])                       # late: a newer green hid the red
    assert _go(gh, "workflow_run", target=target) == 0
    assert f"(triggering commit `aaaaaaa`; {note})" in gh.filed[-1]["body"]
    assert "the one that triggered the run" in target.why


def test_the_token_route_alert_names_the_triggering_commit_and_where_the_judged_one_is():
    """Review, the token-route check's round 1: the check judges main as it is when it runs (B),
    not the commit its run was created at (A). Every message names A as the
    triggering commit and points to the run log's "main at" line for B."""
    t = rma.TOKEN_ROUTE
    red = _run("failure", "2026-12-06T12:23:40Z", "a" * 40)
    gh = FakeGitHub([red])
    assert _go(gh, "workflow_run", target=t) == 0
    assert '(triggering commit `aaaaaaa`; the run log\'s "main at" line names the commit judged, if the run got that far)' \
        in gh.filed[-1]["body"]
    first = FakeSMTP.sent[-1]
    assert first["Subject"].endswith("— triggering commit aaaaaaa")
    assert ('(triggering commit aaaaaaa; the run log\'s "main at" line names the commit judged, if the run got that far).'
            in first.get_content())
    red, green = _krun("failure", "2026-12-06T12:23:40Z", "a" * 40), _krun("success", "2026-12-07T12:23:40Z", "b" * 40)
    gh = FakeGitHub([green, red], issue=dict(_issue_of(t), body=_naming(t, red)))
    assert _go(gh, "workflow_run", target=t) == 0
    assert '(triggering commit `aaaaaaa`; the run log' in gh.filed[-1]["body"]
    green_mail = FakeSMTP.sent[-1]
    assert green_mail["Subject"] == "talea token-route freshness green on main: check and close the issue"
    assert ('(triggering commit bbbbbbb; the run log\'s "main at" line names the commit judged, '
            'if the run got that far)') in green_mail.get_content(), "the check-and-close email points there too"
    assert "a run that failed before it identified main has no such line" in t.why
    assert '"main at"' in t.why and "the one that triggered the run" in t.why


def test_every_other_target_keeps_its_commit_wording():
    for key, t in rma.TARGETS.items():
        if t in JUDGE_MAIN_AS_IT_IS:
            continue
        assert (t.commit_word, t.commit_note) == ("commit", ""), key
        green = rma.build_email("email_green", {"sha": "c" * 40, "run_url": "R", "issue_url": "I"},
                                sender="a@example.test", to="b@example.test", target=t).get_content()
        assert green.splitlines()[:4] == [f"{t.subject} is green again. Nothing to do.", "  R", "", "Closed: I"], key
        assert rma._commit(t, "c" * 40, "`") == "(commit `ccccccc`)"
        assert rma._green_at(t, "c" * 40, "U") == "Green again at `ccccccc`: U"


def test_a_late_token_route_report_names_the_triggering_commit_too():
    """The late path (register T-38): a red run a newer green one hid before
    red-main read it is reported in one batch, with the same words; with the
    manual close the issue stays open and the green asks for a check and close."""
    t = rma.TOKEN_ROUTE
    red = _krun("failure", "2026-12-06T12:23:40Z", "a" * 40)
    green = _krun("success", "2026-12-06T13:10:00Z", "b" * 40)
    gh = FakeGitHub([green, red])
    assert _go(gh, "workflow_run", target=t) == 0
    assert '(triggering commit `aaaaaaa`; the run log\'s "main at" line names the commit judged, if the run got that far)' \
        in gh.filed[-1]["body"]
    assert not any(e[0] == "close" for e in gh.log)
    assert [k for k, _ in _checks(gh)] == ["pending", "sent"]


# --- C1's detector: a re-run of a run placed by attempt (kicker, token-route) ---

def _rerun_issues(gh, target):
    return [e for e in gh.log if e[0] == "create" and e[1].startswith(f"A re-run of {target.workflow}")]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_listed_re_run_is_told_once_with_no_target_issue_open(target, capsys):
    """Agreed for the token-route check's round 3 (Codex): a re-run breaks C1,
    and red-main cannot vouch for the target's issue after one. It is told
    even while everything is green and no target issue is open: its own
    issue, titled by the run and the attempt, and one email."""
    green = _attempt("success", "2026-11-09T21:00:00Z", 2)
    gh = FakeGitHub([green])
    assert _go(gh, "workflow_run", target=target) == 0
    title = rma.rerun_title(target, green["html_url"], 2)
    assert title == f"A re-run of {target.workflow}, which INFRA.md forbids (C1): run 77, attempt 2"
    assert target.title not in title, "the title says nothing of the target's state"
    assert gh.log == [("create", title, "owner"), ("comment", 7, rma.RERUN_SENT)]
    mail = FakeSMTP.sent[-1]
    assert mail["Subject"] == f"talea {target.name}: a run was re-run (attempt 2), which INFRA.md forbids (C1)"
    body = mail.get_content()
    assert green["html_url"] in body and f"a run of {target.workflow} is at attempt 2" in body.lower()
    assert "never Re-run" in body
    assert f"C1 broken: {green['html_url']} is at attempt 2" in capsys.readouterr().out
    assert [c["body"] for c in gh.filed[-1]["comments"]] == [rma.RERUN_SENT], "the delivery is recorded"
    # told once: the next pass finds its issue, with the delivery recorded, and does nothing
    FakeSMTP.sent.clear()
    gh2 = FakeGitHub([green], filed=[{"title": title, "number": 9, "closed_at": None, "user": BOT,
                                      "comments": [_bot("seen, thanks", login="owner"), _bot(rma.RERUN_SENT)]}])
    assert _go(gh2, "schedule", target=target) == 0
    assert gh2.log == [] and FakeSMTP.sent == []


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_re_run_known_only_from_the_completion_event_is_told(target, tmp_path):
    """The completion payload's run is not in the listed history at all (an
    old run beyond the pages read): it is still told."""
    listed = _attempt("success", "2026-11-09T16:01:20Z", 1, run_id=76, sha="b" * 40)
    trigger = _kicker_event(tmp_path, _attempt("failure", "2026-11-09T21:00:00Z", 2, run_id=12), target)
    gh = FakeGitHub([listed])
    _go(gh, "workflow_run", target=target, trigger=trigger)
    assert [e[1] for e in _rerun_issues(gh, target)] == [
        rma.rerun_title(target, "https://example.test/runs/12", 2)]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_both_the_event_and_the_listed_row_are_read_before_reconciliation(target, tmp_path):
    """reconcile_attempt drops the stale event (attempt 2) for the listed row
    (attempt 3), or the listed row for the event: the detector reads both
    first, and tells the highest attempt seen."""
    listed = _attempt("success", "2026-11-09T22:00:00Z", 3)
    trigger = _kicker_event(tmp_path, _attempt("failure", "2026-11-09T21:00:00Z", 2), target)
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    assert [e[1] for e in _rerun_issues(gh, target)] == [
        rma.rerun_title(target, listed["html_url"], 3)]
    # the event newer than a stale listed row (attempt 1): the event's attempt is told
    listed = _attempt("success", "2026-11-09T16:01:20Z", 1)
    trigger = _kicker_event(tmp_path, _attempt("failure", "2026-11-09T21:00:00Z", 2), target)
    gh = FakeGitHub([listed])
    _go(gh, "workflow_run", target=target, trigger=trigger)
    assert [e[1] for e in _rerun_issues(gh, target)] == [
        rma.rerun_title(target, listed["html_url"], 2)]


def test_reruns_reads_whole_attempts_above_one_only():
    rows = [_attempt("success", "2026-11-09T16:01:20Z", a, run_id=n)
            for n, a in enumerate([None, 1, 2, "3", True, 2.0, 4], start=1)]
    assert rma.reruns(rows, None) == [("https://example.test/runs/3", 2, "2026-11-09T16:01:20Z"),
                                      ("https://example.test/runs/7", 4, "2026-11-09T16:01:20Z")]
    assert rma.reruns([], None) == []
    no_url = dict(_attempt("success", "2026-11-09T16:01:20Z", 5), html_url=None)
    assert rma.reruns([no_url], None) == []


def test_targets_placed_by_creation_never_report_re_runs():
    gh = FakeGitHub([_attempt("success", "2026-11-09T21:00:00Z", 2)])
    assert _go(gh, "workflow_run") == 0               # CI
    assert gh.log == []


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_re_run_that_cannot_be_filed_fails_red_main_and_the_target_is_still_judged(target, capsys):
    class Refusing(FakeGitHub):
        def issues_since(self, title, since):
            if title.startswith("A re-run of"):
                raise RuntimeError("boom")
            return super().issues_since(title, since)
    red = _attempt("failure", "2026-11-09T21:00:00Z", 2)
    gh = Refusing([red])
    assert _go(gh, "workflow_run", target=target) == 1
    assert _target_log(gh, target) == [("create", target.title, "owner")]      # the target's own alert still went
    assert "could not be filed (RuntimeError)" in capsys.readouterr().out


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_failed_re_run_email_fails_red_main(target, monkeypatch):
    sent = []

    def fake_notify(kind, facts, env, **kw):
        sent.append(kind)
        return kind != "email_rerun"
    monkeypatch.setattr(rma, "notify", fake_notify)
    gh = FakeGitHub([_attempt("success", "2026-11-09T21:00:00Z", 2)])
    assert _go(gh, "workflow_run", target=target) == 1
    assert sent == ["email_rerun"]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_re_run_is_not_told_again_once_the_7_days_have_passed(target):
    """Both readers, round 3: the issues were looked up over red-main's 7 days
    only, while a run stays listed far longer (about a month of kicker runs),
    so the same re-run was told again about every 7 days. They are looked up
    from the run's own creation: run 77 (created 11-01), attempt 2, told on
    11-02, is not told again on 11-10 (NOW)."""
    created = "2026-11-01T16:01:20Z"
    row = dict(_attempt("success", "2026-11-02T09:00:00Z", 2), created_at=created)
    title = rma.rerun_title(target, row["html_url"], 2)
    told = {"title": title, "number": 9, "created_at": "2026-11-02T09:05:00Z", "user": BOT,
            "closed_at": None, "updated_at": "2026-11-02T09:05:00Z", "comments": [_bot(rma.RERUN_SENT)]}
    assert NOW - rma._at(told["updated_at"]) > timedelta(days=rma.LOOKBACK_DAYS), "past the window"
    class Recording(FakeGitHub):
        def issues_since(self, title, since):
            self.asked = getattr(self, "asked", {}) | {title: since}
            return super().issues_since(title, since)
    gh = Recording([row], filed=[told])
    assert _go(gh, "schedule", target=target) == 0
    assert _rerun_issues(gh, target) == []
    assert gh.asked[title] == rma._at(created), "looked up from the run's own creation"


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_re_run_email_with_no_email_setup_fails_red_main(target, capsys):
    """Codex, round 3: the re-run email is required. With the ALERT_* secrets
    missing it was skipped quietly, red-main stayed green, and the filed issue
    then kept it from ever being sent."""
    gh = FakeGitHub([_attempt("success", "2026-11-09T21:00:00Z", 2)])
    env = {k: v for k, v in ENV.items() if not k.startswith("ALERT_")}
    assert _go(gh, "workflow_run", env=env, target=target) == 1
    assert len(_rerun_issues(gh, target)) == 1
    assert "EMAIL-NOT-CONFIGURED" in capsys.readouterr().out
    assert not gh.filed[-1].get("comments"), "nothing delivered, nothing recorded"
    # Codex, round 4: the email is retried. Email restored: the next pass reuses
    # the issue (no second one), sends the email and records it; then it is told.
    FakeSMTP.sent.clear()
    gh.log.clear()
    assert _go(gh, "schedule", target=target) == 0
    assert _rerun_issues(gh, target) == [], "no duplicate issue"
    assert [m["Subject"] for m in FakeSMTP.sent] == [
        f"talea {target.name}: a run was re-run (attempt 2), which INFRA.md forbids (C1)"]
    assert [c["body"] for c in gh.filed[-1]["comments"]] == [rma.RERUN_SENT]
    assert "never recorded as sent; sending it now" in capsys.readouterr().out
    FakeSMTP.sent.clear()
    gh.log.clear()
    assert _go(gh, "schedule", target=target) == 0
    assert gh.log == [] and FakeSMTP.sent == []


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_an_event_without_a_url_does_not_hide_a_listed_re_run(target, tmp_path):
    """Codex's lost-URL case (M+3; it replaces the event-with-no-attempt
    fixture, which M.7 no longer lets win): the listed row has the URL at
    attempt 2; the completion event has the same id and attempt 2 but no
    html_url. The event wins the reconciliation (an equal attempt) and the
    merged row has no URL, so a detector run after reconcile_attempt would
    skip it. Read first, the listed row's attempt is told."""
    listed = _attempt("success", "2026-11-09T21:00:00Z", 2)
    trigger = _kicker_event(tmp_path, dict(_attempt("success", "2026-11-09T21:00:00Z", 2), html_url=None), target)
    assert trigger["html_url"] is None and trigger["id"] == listed["id"]
    runs, _ = rma.reconcile_attempt([listed], trigger)
    assert runs[0]["html_url"] is None, "the reconciliation alone would lose it"
    assert rma.reruns(runs, None) == []
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    assert [e[1] for e in _rerun_issues(gh, target)] == [rma.rerun_title(target, listed["html_url"], 2)]


def test_a_re_run_whose_creation_cannot_be_read_is_looked_up_over_the_7_days():
    seen = {}

    class Recording(FakeGitHub):
        def issues_since(self, title, since):
            seen[title] = since
            return super().issues_since(title, since)
    gh = Recording([])
    since = NOW - timedelta(days=rma.LOOKBACK_DAYS)
    for created in ("garbled", None):
        assert rma.report_reruns(gh, ENV, [("https://example.test/runs/5", 2, created)],
                                 target=rma.KICKER, owner="owner", since=since, now=NOW,
                                 _smtp=FakeSMTP)
        assert seen[rma.rerun_title(rma.KICKER, "https://example.test/runs/5", 2)] == since
        gh.filed.clear()


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_delivery_that_cannot_be_recorded_fails_red_main_and_is_sent_again(target, capsys):
    class NoComment(FakeGitHub):
        def comment(self, number, body):
            raise OSError("comments down")
    gh = NoComment([_attempt("success", "2026-11-09T21:00:00Z", 2)])
    assert _go(gh, "workflow_run", target=target) == 1
    assert "sent but could not be recorded (OSError)" in capsys.readouterr().out
    assert len(FakeSMTP.sent) == 1
    assert _go(gh, "schedule", target=target) == 1
    assert len(FakeSMTP.sent) == 2 and len(_rerun_issues(gh, target)) == 1


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_comments_that_cannot_be_read_fail_red_main_and_send_nothing(target, capsys):
    title = rma.rerun_title(target, "https://example.test/runs/77", 2)

    class Unreadable(FakeGitHub):
        def issue_comments(self, number):
            raise rma.HistoryCut("the comments of issue 9")
    gh = Unreadable([_attempt("success", "2026-11-09T21:00:00Z", 2)],
                    filed=[{"title": title, "number": 9, "closed_at": None, "user": BOT}])
    assert _go(gh, "workflow_run", target=target) == 1
    assert FakeSMTP.sent == [] and _rerun_issues(gh, target) == []
    assert "could not be filed (HistoryCut)" in capsys.readouterr().out


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
@pytest.mark.parametrize("comment", [
    _bot(rma.RERUN_SENT, login="owner"),                     # a person's look-alike
    _bot(rma.RERUN_SENT, edited=True),                       # red-main's, but edited
    _bot(rma.RERUN_SENT + " (and more)"),                    # not the exact record
    _bot(rma.RERUN_SENT[:-1]),                               # a prefix of it
    {"body": rma.RERUN_SENT, "user": None, "created_at": None, "updated_at": None},
], ids=["person", "edited", "longer", "prefix", "no author"])
def test_only_red_main_s_own_unedited_exact_record_counts_as_delivered(target, comment):
    """Both readers, round 5: the marker was matched on its text alone. Now as
    the schedules target's records (_record): red-main's login, never edited,
    and exactly RERUN_SENT. Anything else: the email is sent and recorded."""
    row = _attempt("success", "2026-11-09T21:00:00Z", 2)
    title = rma.rerun_title(target, row["html_url"], 2)
    gh = FakeGitHub([row], filed=[{"title": title, "number": 9, "closed_at": None, "user": BOT,
                                   "html_url": "https://example.test/issues/9", "comments": [comment]}])
    assert _go(gh, "schedule", target=target) == 0
    assert len(FakeSMTP.sent) == 1 and _rerun_issues(gh, target) == []
    assert gh.log[-1] == ("comment", 9, rma.RERUN_SENT)


def _pending(target, run_id: int = 12, attempt: int = 2, **kw) -> dict:
    """A re-run issue red-main filed earlier whose email never went."""
    return {"title": rma.rerun_title(target, f"https://example.test/runs/{run_id}", attempt),
            "number": 9, "closed_at": None, "user": BOT, "html_url": "https://example.test/issues/9",
            "updated_at": "2026-11-09T21:05:00Z",
            "body": f"A run of `{target.workflow}` was re-run: https://example.test/runs/{run_id} ...", **kw}


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
@pytest.mark.parametrize("attempt", [2, 3])
def test_a_pending_email_is_sent_on_a_scheduled_pass_without_the_run_or_its_event(target, attempt, capsys):
    """Codex, round 5: a re-run seen only in its completion event, whose email
    failed, was never told: the next scheduled pass has neither the event nor
    the run. Every pass now reads the target's re-run issues of the last
    RERUN_PENDING_DAYS and sends any email never recorded. The attempt is the
    title's (round 6: attempt 3 too); the link is built from this repository
    and the run id, never taken from the issue's text."""
    env = {**ENV, **REPO_ENV}
    gh = FakeGitHub([_attempt("success", "2026-11-09T22:00:00Z", 1, run_id=76)],
                    filed=[_pending(target, attempt=attempt)])
    assert _go(gh, "schedule", env=env, target=target) == 0
    assert [m["Subject"] for m in FakeSMTP.sent] == [
        f"talea {target.name}: a run was re-run (attempt {attempt}), which INFRA.md forbids (C1)"]
    body = FakeSMTP.sent[-1].get_content()
    assert "https://github.com/o/r/actions/runs/12" in body and "example.test/runs" not in body
    assert gh.log == [("comment", 9, rma.RERUN_SENT)], "no new issue; the delivery recorded"
    assert gh.titled_since == NOW - timedelta(days=rma.RERUN_PENDING_DAYS)
    assert "issues/9's C1 email was never recorded as sent; sending it now" in capsys.readouterr().out
    FakeSMTP.sent.clear()
    gh.log.clear()
    assert _go(gh, "schedule", env=env, target=target) == 0
    assert FakeSMTP.sent == [] and gh.log == []


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_person_s_look_alike_issue_is_never_trusted(target):
    """Codex, round 6: an issue a person opened with a matching title (and a
    link to another host in its body) makes red-main send nothing and fail
    nothing; and it never stands in for red-main's own issue either."""
    env = {**ENV, **REPO_ENV}
    fake = _pending(target, user={"login": "someone"}, body="https://evil.example/actions/runs/12")
    gh = FakeGitHub([], filed=[fake])
    assert _go(gh, "schedule", env=env, target=target) == 0
    assert FakeSMTP.sent == [] and gh.log == []
    # the run itself listed at that attempt: the look-alike is not "already told"
    row = _attempt("success", "2026-11-09T21:00:00Z", 2, run_id=12)
    gh = FakeGitHub([row], filed=[dict(fake, title=rma.rerun_title(target, row["html_url"], 2),
                                       comments=[_bot(rma.RERUN_SENT)])])
    assert _go(gh, "schedule", env=env, target=target) == 0
    assert len(_rerun_issues(gh, target)) == 1 and len(FakeSMTP.sent) == 1


def test_a_body_link_to_another_host_is_never_sent():
    env = {**ENV, **REPO_ENV}
    gh = FakeGitHub([], filed=[_pending(rma.KICKER, body="see https://evil.example/actions/runs/12")])
    assert _go(gh, "schedule", env=env, target=rma.KICKER) == 0
    body = FakeSMTP.sent[-1].get_content()
    assert "evil.example" not in body and "https://github.com/o/r/actions/runs/12" in body


def test_pending_re_run_issues_are_read_per_target():
    gh = FakeGitHub([], filed=[_pending(rma.KICKER)])
    assert _go(gh, "schedule", env={**ENV, **REPO_ENV}, target=rma.TOKEN_ROUTE) == 0
    assert FakeSMTP.sent == [] and gh.log == []


@pytest.mark.parametrize("case", ["a garbled title", "a valid-looking tail after a garbled run",
                                  "a leading zero", "text after the attempt",
                                  "no repository to link to", "a malformed repository"])
def test_a_pending_issue_without_a_run_link_fails_red_main_and_sends_nothing(case, capsys):
    """Codex, round 7: the title is matched WHOLE against rerun_title's format,
    so ": run 12, attempt unclear; run 99, attempt 2" never names run 99."""
    env = {**ENV, **REPO_ENV}
    issue = _pending(rma.KICKER)
    if case == "a garbled title":
        issue["title"] = rma.rerun_prefix(rma.KICKER) + "garbled"
    elif case == "a valid-looking tail after a garbled run":
        issue["title"] = rma.rerun_prefix(rma.KICKER) + "12, attempt unclear; run 99, attempt 2"
    elif case == "a leading zero":
        issue["title"] = rma.rerun_prefix(rma.KICKER) + "012, attempt 2"
    elif case == "text after the attempt":
        issue["title"] = rma.rerun_title(rma.KICKER, "https://example.test/runs/12", 2) + " (again)"
    elif case == "no repository to link to":
        env = dict(ENV)
    else:
        env["GITHUB_REPOSITORY"] = "o/r/../../x"
    gh = FakeGitHub([], filed=[issue])
    assert _go(gh, "schedule", env=env, target=rma.KICKER) == 1
    assert FakeSMTP.sent == []
    assert "no run id in its title, or no repository to link it to" in capsys.readouterr().out


def test_pending_issues_whose_comments_or_listing_cannot_be_read_fail_red_main(capsys):
    class NoComments(FakeGitHub):
        def issue_comments(self, number):
            raise OSError("down")
    assert _go(NoComments([], filed=[_pending(rma.KICKER)]), "schedule", target=rma.KICKER) == 1
    assert "could not be read (OSError)" in capsys.readouterr().out

    class NoListing(FakeGitHub):
        def issues_titled(self, prefix, since):
            raise rma.HistoryCut("the issues")
    assert _go(NoListing([]), "schedule", target=rma.KICKER) == 1
    assert "the re-run issues could not be listed (HistoryCut)" in capsys.readouterr().out
    assert FakeSMTP.sent == []


def test_run_link_is_built_from_the_repository_and_the_id_only():
    assert rma._run_link({"GITHUB_REPOSITORY": "o/r"}, "12") == "https://github.com/o/r/actions/runs/12"
    assert rma._run_link({"GITHUB_REPOSITORY": "o/r", "GITHUB_SERVER_URL": "https://ghe.example"}, "5") == \
        "https://ghe.example/o/r/actions/runs/5"
    for bad in ("", "o", "o/r/x", "o r/x", None):
        assert rma._run_link({"GITHUB_REPOSITORY": bad}, "1") is None


def test_issues_titled_lists_every_page_by_title_prefix():
    pages = [[{"title": f"x{k}", "number": k} for k in range(100)],
             [{"title": "A re-run of jp-kicker.yml, which INFRA.md forbids (C1): run 5, attempt 2", "number": 200},
              {"title": "JP's kicker is red", "number": 201}]]
    calls = []
    gh = rma.GitHub("o/r", "tok")
    gh.call = lambda method, path, body=None, **kw: calls.append(path) or \
        pages[int(path.rsplit("page=", 1)[1]) - 1]
    got = gh.issues_titled(rma.rerun_prefix(rma.KICKER), datetime(2026, 10, 11, tzinfo=timezone.utc))
    assert [i["number"] for i in got] == [200]
    assert calls[0] == "/issues?state=all&since=2026-10-11T00:00:00Z&per_page=100&page=1"


# --- an email counts as sent only when the operator's address is accepted ---

OPERATOR = ENV["ALERT_EMAIL_TO"]


def test_ci_counts_a_refused_operator_address_as_a_failed_email(capsys):
    """A refusal of the operator's address used to count as sent when the alert
    account's copy (Cc) was accepted. Every target, every email."""
    FakeSMTP.refuse = {OPERATOR}
    assert _go(FakeGitHub(RED_32_DAYS), "workflow_run") == 1
    assert "refused the operator's address" in capsys.readouterr().out
    FakeSMTP.refuse = {ENV["ALERT_SMTP_USER"]}            # a refused copy alone still counts as sent
    assert _go(FakeGitHub(RED_32_DAYS), "workflow_run") == 0


def test_a_drill_whose_operator_address_is_refused_fails_and_says_not_sent():
    """Ops: the drill takes its own branch of run(), so it is tested apart."""
    FakeSMTP.refuse = {OPERATOR}
    gh = FakeGitHub([])
    assert _go(gh, "workflow_dispatch", drill=True) == 1
    comments = [e[2] for e in gh.log if e[0] == "comment"]
    assert len(comments) == 1 and comments[0].startswith("Drill email NOT sent")
    assert gh.log[0][1] == rma.DRILL_TITLE and len(FakeSMTP.sent) == 1


def test_a_re_run_email_whose_operator_address_is_refused_is_not_recorded():
    FakeSMTP.refuse = {OPERATOR}
    gh = FakeGitHub([_attempt("success", "2026-11-09T21:00:00Z", 2)])
    assert _go(gh, "workflow_run", target=rma.KICKER) == 1
    assert not any(e[0] == "comment" and e[2] == rma.RERUN_SENT for e in gh.log)


# --- the manual close: targets placed by attempt (design M+3) ---
# For the kicker and the token-route check red-main never closes the issue and
# never sends the green email; a person checks a green run and closes it. Each
# pass writes one batch (one create or one body edit), the red email is retried
# until red-main's own comment records it, a counted green later than the
# latest reported red asks for a check and close, a red after that request is
# reported at once, and the daily schedule sends exactly one reminder.

def _gr(conclusion: str, started: str, run_id: int, attempt=1) -> dict:
    """A run as GitHub lists it: canonical URL, id, attempt, and explicit times."""
    return {"id": run_id, "conclusion": conclusion, "created_at": started, "updated_at": started,
            "run_started_at": started, "run_attempt": attempt, "head_sha": str(run_id).rjust(40, "0"),
            "html_url": f"https://github.com/o/r/actions/runs/{run_id}"}


# One evening, every run inside JP's window (so the kicker counts every green).
F1 = _gr("failure", "2026-11-09T15:30:00Z", 101)
G1 = _gr("success", "2026-11-09T16:00:00Z", 102)
F2 = _gr("failure", "2026-11-09T17:00:00Z", 103)
G2 = _gr("success", "2026-11-09T18:00:00Z", 104)
F3 = _gr("failure", "2026-11-09T19:00:00Z", 105)
G3 = _gr("success", "2026-11-09T20:00:00Z", 106)


def _sent_for(*runs) -> dict:
    return _bot(f"{rma.RED_SENT_HEAD}{' '.join(sorted(rma.run_key(r) for r in runs))}.")


def _incident(target, *named, comments=(), delivered=True, created="2026-11-09T15:35:00Z", body=None) -> dict:
    """The open incident red-main wrote, naming `named` (delivered unless said)."""
    if body is None:
        body = f"{_naming(target, *named)}\n<!-- red-main red-pending: {' '.join(rma.run_key(r) for r in named)} -->"
    return {"number": 5, "title": target.title, "html_url": "https://example.test/issues/5", "user": BOT,
            "created_at": created, "body": body,
            "comments": list(comments) + ([_sent_for(*named)] if delivered and named else [])}


def _check(kind: str, run: dict) -> dict:
    return _bot(rma.check_text(kind, run))


_KINDS = [("RED again", "email_red_again"), (": more red runs", "email_red_more"),
          ("still RED", "email_still_red"), ("check and close", "email_check_and_close"),
          ("awaiting a person's close", "email_still_awaiting_close"), ("needs a person", "email_still_open"),
          ("re-run", "email_rerun"), (" RED ", "email_red")]
REMINDERS = {"email_still_red", "email_still_awaiting_close", "email_still_open"}


def _sent_kinds() -> list[str]:
    return [next(k for word, k in _KINDS if word in m["Subject"]) for m in FakeSMTP.sent]


def _edits(gh):
    return [e for e in gh.log if e[0] == "edit"]


# A / D: the body names runs by attempt; a run is covered only at its attempt

@pytest.mark.parametrize("text, tagged, untagged, malformed, unknown", [
    ("U (attempt 2)", {2}, False, False, False),
    ("U (attempt 2, failure, x)", {2}, False, False, False),
    ("U (attempt 12)", {12}, False, False, False),
    ("U (attempt 1)", {1}, False, False, False),
    ("U", set(), True, False, False),
    ("U.", set(), True, False, False),
    ("U. (attempt 2)", set(), True, False, False),
    ("U (attempt unknown)", set(), False, False, True),
    ("U (attempt unknown, failure, event)", set(), False, False, True),
    ("U (attempt unknownish)", set(), False, True, False),
    ("U (attempt 02)", set(), False, True, False),
    ("U (attempt 2x)", set(), False, True, False),
    ("U (attempt two)", set(), False, True, False),
    ("U (attempt)", set(), False, True, False),
    ("U (attempt 2) and U", {2}, True, False, False),
    ("U and U (attempt 2)", {2}, True, False, False),
    ("U (attempt 3) U (attempt unknown) U (attempt x)", {3}, False, True, True),
])
def test_named_attempts_reads_what_follows_each_url(text, tagged, untagged, malformed, unknown):
    url = "https://github.com/o/r/actions/runs/7"
    assert rma.named_attempts(text.replace("U", url)) == {
        url: rma.Named(frozenset(tagged), untagged, malformed, unknown)}


@pytest.mark.parametrize("named, attempt, covers", [
    (rma.Named(frozenset({2}), False, False, False), 2, True),
    (rma.Named(frozenset({1}), False, False, False), 2, False),
    (rma.Named(frozenset(), True, False, False), 1, True),
    (rma.Named(frozenset(), True, False, False), 2, False),         # untagged is attempt 1, not any
    (rma.Named(frozenset({1}), False, False, False), None, False),
    (rma.Named(frozenset(), True, False, False), None, True),
    (rma.Named(frozenset(), False, False, True), None, True),
    (rma.Named(frozenset(), False, False, True), 1, False),         # unknown never covers a readable attempt
    (rma.Named(frozenset(), False, True, False), 1, False),         # malformed is not untagged
    (rma.Named(frozenset(), False, True, False), None, False),
])
def test_a_run_is_covered_only_at_its_attempt(named, attempt, covers):
    assert rma.named_at({"html_url": "U", "run_attempt": attempt}, {"U": named}) is covers
    assert rma.named_at({"html_url": "U7", "run_attempt": attempt}, {"U": named}) is False


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
@pytest.mark.parametrize("attempt", [1, 2, None])
def test_every_writer_round_trips(target, attempt):
    run = _gr("failure", "2026-11-09T17:00:00Z", 103, attempt)
    line = rma.red_line(target, run)
    assert rma.named_attempts(line)[run["html_url"]] == (
        rma.Named(frozenset({attempt}), False, False, False) if attempt else rma.Named(frozenset(), False, False, True))
    assert rma.named_at(run, rma.named_attempts(line))
    assert rma.latest_reported_red(f"- Latest failing run: {line}") == (rma._at(run["run_started_at"]), run["html_url"])
    amb = rma.red_line(target, run, ambiguous=True)
    if attempt is None:                  # the attempt unreadable: told as unknown
        assert "(attempt unknown, failure, event)" in amb and rma.named_attempts(amb)[run["html_url"]].unknown
    else:                                # the attempt known, its start unplaceable: keeps its number
        assert f"(attempt {attempt}, failure, start unknown)" in amb and rma.UNPLACED_START in amb
        assert rma.named_attempts(amb)[run["html_url"]].tagged == frozenset({attempt})
    assert rma.latest_reported_red(f"- {amb}") is None, "a failure that cannot be placed compares with no green"
    green = _gr("success", "2026-11-09T18:00:00Z", 104, attempt or 1)
    for kind in ("pending", "sent"):
        assert rma.check_records([_check(kind, green)]) == [
            rma.Check(kind, green["html_url"], str(attempt or 1), rma._at(green["run_started_at"]))]
    keys = {rma.run_key(run), rma.run_key(run, unknown=True)}
    assert rma.pending_keys(f"x\n<!-- red-main red-pending: {' '.join(keys)} -->") == keys
    assert rma.red_sent_keys([_bot(f"{rma.RED_SENT_HEAD}{' '.join(sorted(keys))}.")]) == keys


def _old_issue(target, body) -> dict:
    """A closed issue of the target's title, open well before the streaks here."""
    return {"title": target.title, "number": 3, "user": BOT, "created_at": "2026-11-08T10:00:00Z",
            "closed_at": "2026-11-08T11:00:00Z", "updated_at": "2026-11-08T11:00:00Z", "body": body}


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_url_named_at_another_attempt_does_not_cover_a_streak(target):
    """Mutant: URL-only dedup. An old issue (outside the streak's time) names
    run 103 at attempt 1; its attempt 2 failed later, in a streak a green
    ended: that streak is reported."""
    rerun_red = _gr("failure", "2026-11-09T17:00:00Z", 103, attempt=2)
    gh = FakeGitHub([G2, rerun_red, G1], filed=[_old_issue(target, f"- {rma.red_line(target, dict(rerun_red, run_attempt=1))}")])
    assert _go(gh, "schedule", target=target) == 0
    assert f"{rerun_red['html_url']} (attempt 2," in gh.open_issue(target.title)["body"]
    # an untagged mention covers attempt 1 only: attempt 1 of the same streak is not reported
    first = dict(rerun_red, run_attempt=1)
    gh = FakeGitHub([G2, first, G1], filed=[_old_issue(target, f"see {first['html_url']}")])
    assert _go(gh, "schedule", target=target) == 0
    assert gh.open_issue(target.title) is None
    assert not any(e[0] == "create" and e[1] == target.title for e in gh.log)


def test_ci_keeps_the_url_rule_as_the_control():
    red = _gr("failure", "2026-11-09T17:00:00Z", 103, attempt=2)
    gh = FakeGitHub([G2, red, G1], filed=[_old_issue(rma.CI, f"- {red['html_url']} (attempt 1, failure)")])
    assert _go(gh, "schedule") == 0
    assert gh.log == [] and FakeSMTP.sent == []


# M.1: manual close only

def test_decide_in_manual_mode_never_closes():
    for red in (True, False):
        for issue_open in (True, False):
            for event in ("workflow_run", "schedule", "workflow_dispatch"):
                acts = rma.decide(red=red, issue_open=issue_open, event=event, manual=True)
                assert "close" not in acts and "email_green" not in acts
    assert rma.decide(red=True, issue_open=False, event="schedule", manual=True) == ["open", "email_red"]
    assert rma.decide(red=False, issue_open=True, event="schedule", manual=True) == ["remind"]
    assert rma.decide(red=False, issue_open=True, event="workflow_run") == ["close", "email_green"]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
@pytest.mark.parametrize("event", ["workflow_run", "schedule"])
def test_a_green_never_closes_the_incident(target, event):
    gh = FakeGitHub([G2, F2], issue=_incident(target, F2))
    assert _go(gh, event, target=target) == 0
    assert not any(e[0] == "close" for e in gh.log)
    assert _sent_kinds() == ["email_check_and_close"] + (["email_still_awaiting_close"] if event == "schedule" else [])
    assert not any("green again" in m["Subject"] for m in FakeSMTP.sent)


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_late_streak_is_reported_and_never_closed(target):
    gh = FakeGitHub([G2, F2, G1])
    assert _go(gh, "workflow_run", target=target) == 0
    assert [e[0] for e in _target_log(gh, target)] == ["create", "comment", "comment"]   # the two check records
    assert not any(e[0] == "close" for e in gh.log)
    assert _sent_kinds() == ["email_red", "email_check_and_close"]
    assert gh.open_issue(target.title) is not None


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_batch_of_summary_size_is_one_open_issue_and_one_red_email(target):
    runs = []
    for i in range(5):                       # the evening of 11-08, in JP's window
        hour = 15 + 2 * i
        runs += [_gr("failure", f"2026-11-08T{hour}:00:00Z", 200 + 2 * i),
                 _gr("success", f"2026-11-08T{hour + 1}:00:00Z" if hour < 23 else "2026-11-09T00:00:00Z", 201 + 2 * i)]
    gh = FakeGitHub(list(reversed(runs)))
    assert _go(gh, "schedule", target=target) == 0
    assert [e for e in gh.log if e[0] == "create"] == [("create", target.title, "owner")]
    assert not any(e[0] == "close" for e in gh.log)
    assert _sent_kinds() == ["email_red", "email_check_and_close"]
    assert rma.pending_keys(gh.open_issue(target.title)["body"]) == {f"{200 + 2 * i}@1" for i in range(5)}


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_person_s_close_while_red_opens_a_new_incident(target):
    closed = dict(_incident(target, F2), closed_at="2026-11-09T17:30:00Z", updated_at="2026-11-09T17:30:00Z")
    gh = FakeGitHub([F3, F2, G1], filed=[closed])
    assert _go(gh, "workflow_run", target=target) == 0
    assert _target_log(gh, target) == [("create", target.title, "owner")]
    assert _sent_kinds() == ["email_red"]


# M.2: one write per pass, one incident per target

@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_one_issue_holds_an_older_missed_streak_and_the_current_red(target):
    gh = FakeGitHub([F2, G1, F1])
    assert _go(gh, "workflow_run", target=target) == 0
    assert [e for e in gh.log if e[0] == "create"] == [("create", target.title, "owner")]
    body = gh.open_issue(target.title)["body"]
    assert body.count("<!-- red-main red-pending:") == 1 and rma.pending_keys(body) == {"101@1", "103@1"}
    assert f"- Latest failing run: {F2['html_url']} (attempt 1, failure, " in body
    assert f"- {F1['html_url']} (attempt 1, failure, " in body
    assert _sent_kinds() == ["email_red"] and _red_sent(gh) == [f"{rma.RED_SENT_HEAD}101@1 103@1."]
    assert F1["html_url"] in FakeSMTP.sent[0].get_content() and F2["html_url"] in FakeSMTP.sent[0].get_content()


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_late_streak_is_appended_to_the_open_incident_with_one_edit(target):
    gh = FakeGitHub([F3, G1, F1], issue=_incident(target, F3, created="2026-11-09T18:30:00Z"))
    assert _go(gh, "workflow_run", target=target) == 0
    assert _edits(gh) == [("edit", 5)] and not any(e[0] == "create" for e in gh.log)
    assert f"- {F1['html_url']} (attempt 1, failure, " in gh.open_issue(target.title)["body"]
    assert _sent_kinds() == ["email_red_more"] and _red_sent(gh) == [f"{rma.RED_SENT_HEAD}101@1."]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_failed_write_exits_1_and_the_next_pass_writes_the_batch_again(target, capsys):
    gh = FakeGitHub([F3, G1, F1], issue=_incident(target, F3, created="2026-11-09T18:30:00Z"))
    gh.edit_fails, gh.batch_comment_fails = OSError("down"), True       # nothing can be written
    assert _go(gh, "workflow_run", target=target) == 1
    assert FakeSMTP.sent == [] and _red_sent(gh) == []
    assert "the batch could not be written (OSError)" in capsys.readouterr().out
    gh.edit_fails, gh.batch_comment_fails = None, False
    assert _go(gh, "workflow_run", target=target) == 0
    assert len(_edits(gh)) == 2 and _sent_kinds() == ["email_red_more"]

    class NoCreate(FakeGitHub):
        def create_issue(self, title, body, owner, labels=None):
            raise OSError("down")
    assert _go(NoCreate([F2]), "workflow_run", target=target) == 1
    assert len(FakeSMTP.sent) == 1


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_an_incident_that_cannot_be_known_writes_nothing(target):
    class Cut(FakeGitHub):
        def open_issue(self, title):
            raise rma.HistoryCut("the issues")
    gh = Cut([F2, G1, F1])
    assert _go(gh, "workflow_run", target=target) == 1
    assert not any(e[0] == "edit" or (e[0] == "create" and e[1] == target.title) for e in gh.log), gh.log


# M.3: the red email is retried until it is delivered

@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_failed_red_email_is_delivered_by_a_scheduled_pass_with_no_decisive_run(target):
    FakeSMTP.fail = True
    gh = FakeGitHub([F2])
    assert _go(gh, "workflow_run", target=target) == 1
    assert _red_sent(gh) == []
    FakeSMTP.fail, gh.runs = False, []
    assert _go(gh, "schedule", target=target) == 0
    assert _sent_kinds() == ["email_red", "email_still_open"]
    assert _red_sent(gh) == [f"{rma.RED_SENT_HEAD}103@1."]
    FakeSMTP.sent.clear()
    assert _go(gh, "workflow_run", target=target) == 0 and FakeSMTP.sent == [], "delivered once"


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_missing_email_settings_record_no_delivery(target, capsys):
    env = {k: v for k, v in ENV.items() if not k.startswith("ALERT_")}
    gh = FakeGitHub([F2])
    assert _go(gh, "workflow_run", env=env, target=target) == 1
    assert _red_sent(gh) == [] and "EMAIL-NOT-CONFIGURED" in capsys.readouterr().out


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_record_for_attempt_1_never_pays_for_attempt_2(target):
    x1 = _gr("failure", "2026-11-09T17:00:00Z", 103, 1)
    x2 = _gr("failure", "2026-11-09T19:00:00Z", 103, 2)
    body = f"{_naming(target, x1, x2)}\n<!-- red-main red-pending: 103@1 103@2 -->"
    gh = FakeGitHub([x2], issue=_incident(target, body=body, comments=[_sent_for(x1)]))
    assert _go(gh, "workflow_run", target=target) == 0
    assert _red_sent(gh) == [f"{rma.RED_SENT_HEAD}103@2."]
    assert "email_red_more" in _sent_kinds()


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_the_operator_refused_with_the_copy_accepted_is_not_sent(target, capsys):
    FakeSMTP.refuse = {OPERATOR}
    gh = FakeGitHub([F2])
    assert _go(gh, "workflow_run", target=target) == 1
    assert _red_sent(gh) == []
    assert "refused the operator's address" in capsys.readouterr().out
    gh = FakeGitHub([G2, F2], issue=_incident(target, F2))
    assert _go(gh, "workflow_run", target=target) == 1
    assert [k for k, _ in _checks(gh)] == ["pending"], "no CHECK_SENT"
    gh = FakeGitHub([_gr("success", "2026-11-09T18:00:00Z", 104, 2)])
    assert _go(gh, "workflow_run", target=target) == 1
    assert not any(e[0] == "comment" and e[2] == rma.RERUN_SENT for e in gh.log), "no RERUN_SENT"
    FakeSMTP.refuse = {ENV["ALERT_SMTP_USER"]}            # a refused copy alone still counts as sent
    gh = FakeGitHub([F2])
    assert _go(gh, "workflow_run", target=target) == 0
    assert len(_red_sent(gh)) == 1


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
@pytest.mark.parametrize("comment", [
    _bot(f"{rma.RED_SENT_HEAD}103@1.", login="owner"),
    _bot(f"{rma.RED_SENT_HEAD}103@1.", edited=True),
    _bot(f"Re: {rma.RED_SENT_HEAD}103@1."),
    _bot(f"{rma.RED_SENT_HEAD}103@1"),
], ids=["person", "edited", "prefixed", "no full stop"])
def test_a_look_alike_or_edited_red_sent_does_not_count(target, comment):
    gh = FakeGitHub([F2], issue=_incident(target, F2, comments=[comment], delivered=False))
    assert _go(gh, "workflow_run", target=target) == 0
    assert _sent_kinds() == ["email_red"] and _red_sent(gh) == [f"{rma.RED_SENT_HEAD}103@1."]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_legacy_incident_owes_nothing(target):
    legacy = _incident(target, body=f"{target.subject} is failing.\n\n- Latest failing run: {F2['html_url']}\n"
                                    "- First red run: 2026-11-09T17:00:00Z (commit `0000000`)")
    gh = FakeGitHub([F2], issue=legacy)
    assert _go(gh, "workflow_run", target=target) == 0
    assert gh.log == [] and FakeSMTP.sent == []


# M.4: exactly one reminder on every scheduled pass while the incident is open

@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_no_decisive_run_reminds_that_the_incident_is_still_open(target):
    gh = FakeGitHub([], issue=_incident(target, F2))
    assert _go(gh, "schedule", target=target) == 0
    assert _sent_kinds() == ["email_still_open"]
    assert gh.log == [("comment", 5, "Still open, and it needs a person: no decisive run was read.")]
    assert _go(gh, "workflow_run", target=target) == 0 and len(FakeSMTP.sent) == 1, "only the schedule reminds"


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_red_incident_reminds_still_red(target):
    gh = FakeGitHub([F2], issue=_incident(target, F2))
    assert _go(gh, "schedule", target=target) == 0
    assert _sent_kinds() == ["email_still_red"] and gh.log[0][2].startswith("Still red — day ")


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_prompted_episode_reminds_awaiting_close_even_after_a_later_green(target):
    for runs in ([G2, F2], [G3, G2, F2]):
        FakeSMTP.sent.clear()
        gh = FakeGitHub(runs, issue=_incident(target, F2, comments=[_check("pending", G2), _check("sent", G2)]))
        assert _go(gh, "schedule", target=target) == 0
        assert _sent_kinds() == ["email_still_awaiting_close"] and _checks(gh) == []
        assert G2["html_url"] in FakeSMTP.sent[0].get_content()


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_legacy_incident_on_a_green_reminds_still_open(target):
    legacy = _incident(target, body=f"- Latest failing run: {F2['html_url']}\n- First red run: 2026-11-09T17:00:00Z")
    gh = FakeGitHub([G2, F2], issue=legacy)
    assert _go(gh, "schedule", target=target) == 0
    assert _sent_kinds() == ["email_still_open"] and _checks(gh) == []
    assert "start cannot be read" in FakeSMTP.sent[0].get_content()


# M.5: a red after the check-and-close request is reported at once

@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_red_after_the_prompt_is_reported_in_the_pass_of_the_next_green(target):
    """Codex's G1 -> F2 -> G2 case: only G2's alert job runs; F2's streak has
    already ended. Mutant: the fresh rule on the current streak only."""
    gh = FakeGitHub([G2, F2, G1, F1], issue=_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 0
    assert _edits(gh) == [("edit", 5)]
    assert f"- {F2['html_url']} (attempt 1, failure, " in gh.open_issue(target.title)["body"]
    assert _sent_kinds() == ["email_red_again", "email_check_and_close"]
    assert _red_sent(gh) == [f"{rma.RED_SENT_HEAD}103@1."] and _checks(gh)[-1] == ("sent", G2["html_url"])


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_the_prompted_start_is_read_from_the_record_after_the_green_left_the_listing(target):
    gh = FakeGitHub([G2, F2], issue=_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 0
    assert _sent_kinds()[0] == "email_red_again" and _red_sent(gh) == [f"{rma.RED_SENT_HEAD}103@1."]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_current_fresh_red_inside_the_incident_s_overlap_is_reported_at_once(target):
    gh = FakeGitHub([F2, G1, F1], issue=_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "workflow_run", target=target) == 0
    assert _edits(gh) == [("edit", 5)] and _sent_kinds() == ["email_red_again"]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_more_fails_of_a_reported_streak_send_nothing_at_once(target):
    again = _gr("failure", "2026-11-09T17:30:00Z", 110)
    gh = FakeGitHub([again, F2, G1], issue=_incident(target, F2))
    assert _go(gh, "workflow_run", target=target) == 0
    assert gh.log == [] and FakeSMTP.sent == []


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_before_any_prompt_overlap_with_the_incident_covers(target):
    gh = FakeGitHub([G2, F2, G1, F1], issue=_incident(target, F1))
    assert _go(gh, "workflow_run", target=target) == 0
    assert _edits(gh) == [] and not {"email_red", "email_red_more", "email_red_again"} & set(_sent_kinds())


# M.6: the check-and-close request

@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_the_prompt_is_sent_once_and_recorded_only_after_delivery(target):
    FakeSMTP.fail = True
    gh = FakeGitHub([G2, F2], issue=_incident(target, F2))
    assert _go(gh, "workflow_run", target=target) == 1
    assert _checks(gh) == [("pending", G2["html_url"])], "the boundary first; no CHECK_SENT before delivery"
    FakeSMTP.fail = False
    gh.log.clear()
    assert _go(gh, "workflow_run", target=target) == 0
    assert _checks(gh) == [("sent", G2["html_url"])] and _sent_kinds() == ["email_check_and_close"]
    mail = FakeSMTP.sent[0].get_content()
    assert G2["html_url"] in mail and F2["html_url"] in mail and "a person must verify and close" in mail
    assert rma.check_records(gh.open_issue(target.title)["comments"])[-1].start == rma._at(G2["run_started_at"])
    FakeSMTP.sent.clear()
    gh.log.clear()
    assert _go(gh, "workflow_run", target=target) == 0
    assert FakeSMTP.sent == [] and gh.log == [], "sent once"


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_lost_check_sent_still_keeps_the_freshness_boundary(target):
    """M+3: SMTP accepts G1's request but CHECK_SENT cannot be posted; then F2
    fails and only G2's job runs. CHECK_PENDING's start makes F2 fresh.
    Mutants: freshness read from CHECK_SENT only; no record before the send."""
    class NoCheckSent(FakeGitHub):
        def comment(self, number, body):
            if body.startswith("red-main: check-and-close sent"):
                raise OSError("down")
            super().comment(number, body)
    gh = NoCheckSent([G1, F1], issue=_incident(target, F1))
    assert _go(gh, "workflow_run", target=target) == 1
    assert _sent_kinds() == ["email_check_and_close"] and _checks(gh) == [("pending", G1["html_url"])]
    gh.runs = [G2, F2, G1, F1]
    FakeSMTP.sent.clear()
    gh.log.clear()
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 1      # G2's CHECK_SENT is lost too
    assert _edits(gh) == [("edit", 5)] and _sent_kinds()[0] == "email_red_again"


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_check_pending_that_cannot_be_posted_sends_no_request(target, capsys):
    class NoPending(FakeGitHub):
        def comment(self, number, body):
            if body.startswith("red-main: check-and-close pending"):
                raise OSError("down")
            super().comment(number, body)
    gh = NoPending([G2, F2], issue=_incident(target, F2))
    assert _go(gh, "workflow_run", target=target) == 1
    assert FakeSMTP.sent == [] and "nothing is sent" in capsys.readouterr().out


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_an_unresolved_check_pending_reminds_still_open_and_is_sent_again(target):
    class CheckDown(FakeSMTP):
        def send_message(self, msg):
            if "check and close" in msg["Subject"]:
                FakeSMTP.sent.append(msg)
                raise OSError("refused")
            return super().send_message(msg)
    gh = FakeGitHub([G2, F2], issue=_incident(target, F2, comments=[_check("pending", G2)]))
    assert rma.run(gh, ENV, event="schedule", now=NOW, _smtp=CheckDown, target=target) == 1
    assert _sent_kinds() == ["email_check_and_close", "email_still_open"] and _checks(gh) == []
    assert "not yet recorded as delivered" in FakeSMTP.sent[-1].get_content()


def test_an_outside_window_green_never_prompts():
    morning = _gr("success", "2026-11-10T10:00:00Z", 120)
    gh = FakeGitHub([morning, F2], issue=_incident(rma.KICKER, F2))
    assert _go(gh, "workflow_run", target=rma.KICKER) == 0
    assert _checks(gh) == [] and FakeSMTP.sent == []


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_green_whose_start_cannot_be_read_never_prompts(target):
    gh = FakeGitHub([dict(G2, run_started_at="garbled"), F2], issue=_incident(target, F2))
    assert _go(gh, "workflow_run", target=target) == 0
    assert _checks(gh) == [] and FakeSMTP.sent == []


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_green_earlier_than_the_reported_red_never_prompts(target):
    gh = FakeGitHub([G1], issue=_incident(target, F2))
    assert _go(gh, "workflow_run", target=target) == 0
    assert _checks(gh) == [] and FakeSMTP.sent == []


# M.7: red evidence is kept when attempts disagree

def _no_attempt(run: dict) -> dict:
    return {k: v for k, v in run.items() if k != "run_attempt"}


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_listed_numeric_red_stands_against_an_unknown_attempt_success_event(target, tmp_path):
    listed = _gr("failure", "2026-11-09T17:00:00Z", 103, 2)
    trigger = _kicker_event(tmp_path, _no_attempt(_gr("success", "2026-11-09T18:00:00Z", 103)), target)
    assert "run_attempt" not in trigger
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    assert _target_log(gh, target) == [("create", target.title, "owner")] and "email_red" in _sent_kinds()


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_failure_event_whose_attempt_cannot_be_read_is_reported_as_ambiguous(target, tmp_path):
    listed = _gr("success", "2026-11-09T18:00:00Z", 104, 1)
    trigger = _kicker_event(tmp_path, _no_attempt(_gr("failure", "2026-11-09T19:00:00Z", 104)), target)
    assert rma.reconcile_attempt([listed], trigger) == ([listed], None), "the listed row is kept"
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    body = gh.open_issue(target.title)["body"]
    assert f"- {listed['html_url']} (attempt unknown, failure, event) — red-main cannot place" in body
    assert rma.pending_keys(body) == {"104@unknown"} and _red_sent(gh) == [f"{rma.RED_SENT_HEAD}104@unknown."]
    assert _sent_kinds() == ["email_red"] and _checks(gh) == [], "an ambiguous red is compared with no green"
    FakeSMTP.sent.clear()
    gh.log.clear()
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    assert gh.log == [] and FakeSMTP.sent == [], "not reported again"


_ATTEMPTS = [None, 0, -1, 1, 2, 3, "2", 2.0, True, "missing"]


@pytest.mark.parametrize("listed_attempt", _ATTEMPTS)
@pytest.mark.parametrize("event_attempt", _ATTEMPTS)
def test_reconciliation_keeps_the_highest_numeric_attempt(listed_attempt, event_attempt):
    def row(conclusion, a):
        r = _gr(conclusion, "2026-11-09T18:00:00Z", 77)
        if a == "missing":
            del r["run_attempt"]
        else:
            r["run_attempt"] = a
        return r

    def highest(rows):                          # numeric as attempt_no reads it: a whole number >= 1
        return max((rma.attempt_no(r) for r in rows if rma.attempt_no(r) is not None), default=None)
    listed, event = row("success", listed_attempt), row("failure", event_attempt)
    runs, left = rma.reconcile_attempt([listed], event)
    assert highest(runs + ([left] if left else [])) == highest([listed, event])


def test_an_outside_window_green_re_run_still_files_c1():
    """Mutant: the detector after the count filter (which drops this run)."""
    morning = _gr("success", "2026-11-10T10:00:00Z", 77, 2)
    assert not rma.kicker_run_counts(morning)
    gh = FakeGitHub([morning])
    assert _go(gh, "workflow_run", target=rma.KICKER) == 0
    assert [e[1] for e in _rerun_issues(gh, rma.KICKER)] == [rma.rerun_title(rma.KICKER, morning["html_url"], 2)]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_red_email_that_cannot_be_recorded_fails_red_main_and_is_sent_again(target, capsys):
    class NoRecord(FakeGitHub):
        def comment(self, number, body):
            if body.startswith(rma.RED_SENT_HEAD):
                raise OSError("down")
            super().comment(number, body)
    gh = NoRecord([F2])
    assert _go(gh, "workflow_run", target=target) == 1
    assert "the red email was sent but could not be recorded (OSError)" in capsys.readouterr().out
    assert _go(gh, "workflow_run", target=target) == 1
    assert _sent_kinds() == ["email_red", "email_red"], "owed until recorded"


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_an_incident_whose_comments_cannot_be_read_fails_red_main_and_the_fault_path_runs(target, capsys):
    class Unreadable(FakeGitHub):
        def issue_comments(self, number):
            raise rma.HistoryCut(f"the comments of issue {number}")
    gh = Unreadable([F2], issue=_incident(target, F2))
    assert _go(gh, "schedule", target=target) == 1
    assert "the alert itself failed (HistoryCut" in capsys.readouterr().out
    assert FakeSMTP.sent == [] and gh.log == []


def test_a_check_record_whose_start_does_not_read_with_a_zone_is_ignored():
    base = "red-main: check-and-close sent for green https://github.com/o/r/actions/runs/1 (attempt 1) started "
    assert rma.check_records([_bot(base + "garbled."), _bot(base + "2026-11-09T18:00:00.")]) == []
    assert len(rma.check_records([_bot(base + "2026-11-09T18:00:00+00:00.")])) == 1


def test_an_event_failure_is_ambiguous_only_against_a_numeric_listed_row_that_is_not_red():
    trigger = _no_attempt(_gr("failure", "2026-11-09T19:00:00Z", 104))
    assert rma.ambiguous_failure([_gr("failure", "2026-11-09T18:00:00Z", 104, 1)], trigger) is None   # red stands
    assert rma.ambiguous_failure([_gr("success", "2026-11-09T18:00:00Z", 104, None)], trigger) is None  # event wins
    assert rma.ambiguous_failure([_gr("success", "2026-11-09T18:00:00Z", 104, 1)], dict(trigger, conclusion="success")) is None
    assert rma.ambiguous_failure([_gr("success", "2026-11-09T18:00:00Z", 104, 1)], dict(trigger, run_attempt=2)) is None
    got = rma.ambiguous_failure([_gr("success", "2026-11-09T18:00:00Z", 104, 1)], dict(trigger, html_url=None))
    assert got["html_url"] == "https://github.com/o/r/actions/runs/104" and got["conclusion"] == "failure"


# --- round 1 (Codex and the Claude reader) ---

class _NoEdit(FakeGitHub):
    def edit_body(self, number, body):
        if getattr(self, "edit_down", False):
            self.log.append(("edit", number))
            raise OSError("down")
        super().edit_body(number, body)


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
@pytest.mark.parametrize("prompt", ["pending only", "pending and sent"])
def test_a_failed_batch_write_holds_the_prompt_so_the_fresh_red_is_never_lost(target, prompt):
    """Round 1, finding 1 (both readers): F2's body edit failed on G2's pass,
    yet G2's request was posted; on the next pass F2 was older than the new
    boundary, the incident's overlap covered it, and it was never told."""
    checks = [_check("pending", G1)] + ([_check("sent", G1)] if prompt == "pending and sent" else [])
    gh = _NoEdit([G2, F2, G1, F1], issue=_incident(target, F1, comments=checks))
    gh.edit_down = gh.batch_comment_fails = True                      # nothing can be written
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 1
    assert _checks(gh) == [] and FakeSMTP.sent == [], "no request while F2 is unwritten"
    gh.edit_down = gh.batch_comment_fails = False
    gh.log.clear()
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 0
    assert f"- {F2['html_url']} (attempt 1, failure, " in gh.open_issue(target.title)["body"]
    assert _sent_kinds() == ["email_red_again", "email_check_and_close"]
    assert _red_sent(gh) == [f"{rma.RED_SENT_HEAD}103@1."]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_failed_fresh_red_email_holds_the_prompt_and_is_retried_as_red_again(target):
    """Round 1, finding 2: the retry of a fresh red's email was "more red runs",
    and the request for G2 went out before it."""
    FakeSMTP.fail = True
    gh = FakeGitHub([G2, F2, G1, F1], issue=_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 1
    assert _checks(gh) == [] and _red_sent(gh) == []
    FakeSMTP.fail = False
    FakeSMTP.sent.clear()
    assert _go(gh, "workflow_run", target=target) == 0
    assert _sent_kinds() == ["email_red_again", "email_check_and_close"]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
@pytest.mark.parametrize("runs", [[], [dict(G2, conclusion="cancelled")]], ids=["empty", "cancelled only"])
def test_an_undecided_pass_after_a_delivered_request_reminds_still_open(target, runs):
    """Round 1, finding 3: with a delivered CHECK_SENT, a pass that read no
    decisive run asked for a close."""
    gh = FakeGitHub(runs, issue=_incident(target, F2, comments=[_check("pending", G2), _check("sent", G2)]))
    assert _go(gh, "schedule", target=target) == 0
    assert _sent_kinds() == ["email_still_open"] and "no decisive run was read" in FakeSMTP.sent[0].get_content()


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_red_reported_after_the_last_request_is_not_awaiting_close(target):
    """Round 1, finding 3: G1's request was delivered, F2 was reported after
    it, and G2's request could not be recorded: not "awaiting close"."""
    class NoPending(FakeGitHub):
        def comment(self, number, body):
            if body.startswith("red-main: check-and-close pending"):
                raise OSError("down")
            super().comment(number, body)
    gh = NoPending([G2, F2, G1, F1], issue=_incident(target, F1, F2, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "schedule", target=target) == 1
    assert _sent_kinds() == ["email_still_open"]
    assert "its check-and-close request is not yet recorded" in FakeSMTP.sent[0].get_content()


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_failure_whose_event_lost_the_url_is_reported_by_its_canonical_url(target, tmp_path):
    """Round 1, finding 4 (Codex): the lost-URL case with a FAILURE at attempt
    2. C1 still reads before the reconciliation; the incident then gets the
    URL back (the listed row's, or one built from this repository and the id)."""
    listed = _gr("failure", "2026-11-09T17:00:00Z", 103, 2)
    trigger = _kicker_event(tmp_path, dict(listed, html_url=None), target)
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", env={**ENV, **REPO_ENV}, target=target, trigger=trigger) == 0
    assert [e[1] for e in _rerun_issues(gh, target)] == [rma.rerun_title(target, listed["html_url"], 2)]
    body = gh.open_issue(target.title)["body"]
    assert f"- Latest failing run: {listed['html_url']} (attempt 2, failure, " in body and "None" not in body
    assert listed["html_url"] in FakeSMTP.sent[-1].get_content()
    # no listed row at all: the link is built from the repository and the id
    gh = FakeGitHub([G1])
    trigger = _kicker_event(tmp_path, dict(_gr("failure", "2026-11-09T17:00:00Z", 103), html_url=None), target)
    assert _go(gh, "workflow_run", env={**ENV, **REPO_ENV}, target=target, trigger=trigger) == 0
    assert "https://github.com/o/r/actions/runs/103 (attempt 1, failure, " in gh.open_issue(target.title)["body"]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_attempt_zero_is_unreadable_everywhere(target, tmp_path):
    """Round 1, finding 5: reconcile_attempt read 0 as numeric while
    ambiguous_failure did not, so a listed attempt-0 success dropped a
    failure event with no ambiguous report. One rule: the event wins."""
    listed = _gr("success", "2026-11-09T18:00:00Z", 104, 0)
    trigger = _kicker_event(tmp_path, _no_attempt(_gr("failure", "2026-11-09T19:00:00Z", 104)), target)
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    assert _target_log(gh, target) == [("create", target.title, "owner")] and _sent_kinds() == ["email_red"]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_start_without_a_zone_is_unreadable_and_never_breaks_the_pass(target):
    """Round 1, finding 5 (Codex): a zone-less attempt start passed the
    ordering's parser, then raised when sorted against zoned times, before
    the retry or the reminder could run."""
    naive = dict(G2, run_started_at="2026-11-09T18:00:00")
    gh = FakeGitHub([naive, F2], issue=_incident(target, F2))
    assert _go(gh, "schedule", target=target) == 0
    assert len([k for k in _sent_kinds() if k in REMINDERS]) == 1 and _checks(gh) == []
    assert rma.trusted_start(naive) is None and not rma.kicker_run_counts(naive)


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_re_run_failure_after_the_prompt_is_told_at_its_new_attempt(target):
    """Round 1, finding 6 (Codex): the fresh-red check was URL-only-safe only
    by accident. The incident names run 103 at attempt 1; after the request,
    attempt 2 fails: appended, email_red_again, RED_SENT for 103@2."""
    x1 = _gr("failure", "2026-11-09T15:30:00Z", 103, 1)
    x2 = dict(_gr("failure", "2026-11-09T17:00:00Z", 103, 2), created_at="2026-11-09T15:30:00Z")
    gh = FakeGitHub([x2, G1], issue=_incident(target, x1, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "workflow_run", target=target) == 0
    assert _edits(gh) == [("edit", 5)]
    assert f"- {x2['html_url']} (attempt 2, failure, " in gh.open_issue(target.title)["body"]
    assert "email_red_again" in _sent_kinds() and _red_sent(gh) == [f"{rma.RED_SENT_HEAD}103@2."]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_one_unreadable_failed_run_line_holds_every_request(target):
    """Round 1, finding 7 (the Claude reader): strict reading (1) is pinned.
    A readable F2 line beside an unreadable one (a legacy line) compares with
    no green: no request, and the reminder says why."""
    body = f"- {F1['html_url']} (failure, {F1['created_at']})\n{_naming(target, F2)}"
    gh = FakeGitHub([G2, F2], issue=_incident(target, body=body))
    assert _go(gh, "schedule", target=target) == 0
    assert _checks(gh) == [] and _sent_kinds() == ["email_still_open"]
    assert "start cannot be read" in FakeSMTP.sent[0].get_content()
    assert rma.latest_reported_red(body) is None


def test_an_incident_naming_no_failed_run_says_so():
    gh = FakeGitHub([G2], issue=_incident(rma.TOKEN_ROUTE, body="opened by hand"))
    assert _go(gh, "schedule", target=rma.TOKEN_ROUTE) == 0
    assert "names no failed run red-main can read" in FakeSMTP.sent[0].get_content()


def _closed_after_prompt(target, **kw) -> dict:
    """G1's request delivered, then a person closed the incident at 17:30:
    after F2 failed (17:00), before G2 (18:00)."""
    return dict(_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]),
                closed_at="2026-11-09T17:30:00Z", updated_at="2026-11-09T17:30:00Z", **kw)


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_person_s_close_never_absorbs_a_red_after_the_request(target):
    """Round 1, finding 8 (the Claude reader): F2's alert job was lost and a
    person closed the incident before G2. Its open time covered F2, so F2 was
    never told. A closed incident's overlap covers no red started after its
    latest check record."""
    gh = FakeGitHub([G2, F2, G1, F1], filed=[_closed_after_prompt(target)])
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 0
    new = gh.open_issue(target.title)
    assert new["number"] == 7 and f"- {F2['html_url']} (attempt 1, failure, " in new["body"]
    assert _sent_kinds() == ["email_red", "email_check_and_close"]
    # without a request on it, the closed incident's overlap still covers, as before
    plain = dict(_incident(target, F1), closed_at="2026-11-09T17:30:00Z", updated_at="2026-11-09T17:30:00Z")
    FakeSMTP.sent.clear()
    gh = FakeGitHub([G2, F2, G1, F1], filed=[plain])
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 0
    assert gh.open_issue(target.title) is None and FakeSMTP.sent == []


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_closed_incident_whose_comments_cannot_be_read_covers_no_red_by_overlap(target, capsys):
    class Unreadable(FakeGitHub):
        def issue_comments(self, number):
            raise OSError("down")
    plain = dict(_incident(target, F1), closed_at="2026-11-09T17:30:00Z", updated_at="2026-11-09T17:30:00Z")
    gh = Unreadable([G2, F2, G1, F1], filed=[plain])
    assert _go(gh, "workflow_run", target=target) == 0
    assert f"- {F2['html_url']} (attempt 1, failure, " in gh.open_issue(target.title)["body"]
    assert "covers no red by overlap" in capsys.readouterr().out


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_closed_issue_a_person_filed_is_never_read_for_check_records(target):
    """Only red-main's own issues carry check records: a person's closed issue
    of the same title covers by its open time, as before, and its comments
    (a look-alike record among them) are not read."""
    class Recording(FakeGitHub):
        def issue_comments(self, number):
            self.read_numbers = getattr(self, "read_numbers", []) + [number]
            return super().issue_comments(number)
    by_hand = dict(_closed_after_prompt(target), user={"login": "owner"})
    gh = Recording([G2, F2, G1, F1], filed=[by_hand])
    assert _go(gh, "workflow_run", target=target) == 0
    assert gh.open_issue(target.title) is None and getattr(gh, "read_numbers", []) == []


# --- round 2 (Codex; the Claude reader's low finding) ---

@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_failed_red_write_never_lets_the_reminder_ask_for_a_close(target):
    """Round 2, finding 1: the request was held, but the scheduled reminder read
    the old body (F1, G1's request) and asked the operator to verify G1 and close."""
    gh = _NoEdit([G2, F2, G1, F1], issue=_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]))
    gh.edit_down = gh.batch_comment_fails = True                      # nothing can be written
    assert _go(gh, "schedule", target=target, trigger=G2) == 1
    assert _sent_kinds() == ["email_still_open"] and _checks(gh) == []
    assert "a red run is not yet written to this issue" in FakeSMTP.sent[0].get_content()


F2B = _gr("failure", "2026-11-09T17:30:00Z", 111)            # F2's streak goes on, then G2 ends it


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_closed_incident_hides_no_red_of_a_partly_reported_streak(target):
    """Round 2, finding 2: after G1's request F2 was reported, F2B failed in the
    same streak, G2 ended it, and a person closed the incident before red-main
    saw F2B. F2's mention covered the whole streak. Runs after the boundary are
    judged one by one."""
    closed = dict(_incident(target, F1, F2, comments=[_check("pending", G1), _check("sent", G1)]),
                  closed_at="2026-11-09T18:30:00Z", updated_at="2026-11-09T18:30:00Z")
    gh = FakeGitHub([G2, F2B, F2, G1, F1], filed=[closed])
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 0
    body = gh.open_issue(target.title)["body"]
    assert f"- {F2B['html_url']} (attempt 1, failure, " in body and F2["html_url"] not in body
    assert _sent_kinds()[0] == "email_red"
    # the incident still open: F2B appended once, F2 not written again
    FakeSMTP.sent.clear()
    gh = FakeGitHub([G2, F2B, F2, G1, F1], issue=_incident(target, F1, F2, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 0
    body = gh.open_issue(target.title)["body"]
    assert body.count(F2["html_url"]) == 1 and body.count(F2B["html_url"]) == 1
    assert _sent_kinds()[0] == "email_red_again"


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
@pytest.mark.parametrize("linked", [True, False], ids=["link built", "no link at all"])
def test_an_unplaceable_failure_without_a_url_still_holds_every_request(target, tmp_path, linked):
    """Round 2, finding 3: the ambiguous row was not repaired, so it was written
    as "None (...)", the parser skipped it, and an earlier readable red let a
    request go out on the listed success."""
    listed = dict(_gr("success", "2026-11-09T18:00:00Z", 104, 1), html_url=None)
    trigger = _kicker_event(tmp_path, dict(_no_attempt(_gr("failure", "2026-11-09T19:00:00Z", 104)), html_url=None),
                            target)
    gh = FakeGitHub([listed, G1, F1], issue=_incident(target, F1))
    env = {**ENV, **REPO_ENV} if linked else ENV
    assert _go(gh, "workflow_run", env=env, target=target, trigger=trigger) == 0
    body = gh.open_issue(target.title)["body"]
    where = "https://github.com/o/r/actions/runs/104" if linked else "a run with no link"
    assert f"- {where} (attempt unknown, failure, event) — {rma.UNPLACED}" in body and "None" not in body
    assert _checks(gh) == [] and _sent_kinds() == ["email_red_again"]
    assert rma.latest_reported_red(body) is None


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_an_unreadable_closed_incident_covers_no_red_whose_start_cannot_be_read(target, capsys):
    """Round 2, finding 4: the earliest-time fallback rejected overlap only for a
    red with a readable start; one without it was covered silently."""
    class Unreadable(FakeGitHub):
        def issue_comments(self, number):
            raise OSError("down")
    no_start = {k: v for k, v in F2.items() if k != "run_started_at"}
    plain = dict(_incident(target, F1), closed_at="2026-11-09T17:30:00Z", updated_at="2026-11-09T17:30:00Z")
    gh = Unreadable([G2, no_start, G1, F1], filed=[plain])
    assert _go(gh, "workflow_run", target=target) == 0
    assert f"- {F2['html_url']} (attempt 1, failure, start unknown)" in gh.open_issue(target.title)["body"]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_url_less_completion_at_attempt_2_is_told_to_c1_by_its_listed_link(target, tmp_path):
    """Round 2, finding 5: a URL-less completion at attempt 2 won over listed
    attempt 1 and was never seen by C1 (it reads runs by their link)."""
    listed = _gr("success", "2026-11-09T16:00:00Z", 103, 1)
    trigger = _kicker_event(tmp_path, dict(_gr("failure", "2026-11-09T19:00:00Z", 103, 2), html_url=None), target)
    gh = FakeGitHub([listed])
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    assert [e[1] for e in _rerun_issues(gh, target)] == [rma.rerun_title(target, listed["html_url"], 2)]
    assert f"- Latest failing run: {listed['html_url']} (attempt 2, failure, " in gh.open_issue(target.title)["body"]


def test_two_runs_without_urls_are_never_the_same_run():
    a = dict(_gr("success", "2026-11-09T16:00:00Z", 76, 1), html_url=None)
    b = dict(_gr("failure", "2026-11-09T19:00:00Z", 77, 2), html_url=None)
    assert rma.reconcile_attempt([a], b) == ([a], b)
    assert rma.ambiguous_failure([a], _no_attempt(b)) is None
    assert not rma.same_run({"html_url": None}, {"html_url": None}) and not rma.same_run({"id": None}, {"id": None})


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_an_event_only_fresh_red_retries_as_red_again_once_the_event_is_gone(target):
    """Round 2, finding 6: the classification is written next to the pending key
    (a red-again line), so a retry with neither the event nor a listed row
    still says the target went red again."""
    FakeSMTP.fail = True
    gh = FakeGitHub([G1, F1], issue=_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "workflow_run", target=target, trigger=F2) == 1
    assert "<!-- red-main red-again: 103@1 -->" in gh.open_issue(target.title)["body"]
    FakeSMTP.fail = False
    FakeSMTP.sent.clear()
    assert _go(gh, "workflow_run", target=target) == 0
    assert _sent_kinds() == ["email_red_again"] and _red_sent(gh) == [f"{rma.RED_SENT_HEAD}103@1."]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_red_email_accepted_but_not_recorded_holds_the_request(target):
    """The Claude reader, round 2 (low): a RED_SENT that cannot be posted after
    an accepted send must hold the request like a failed send."""
    class NoRecord(FakeGitHub):
        def comment(self, number, body):
            if body.startswith(rma.RED_SENT_HEAD):
                raise OSError("down")
            super().comment(number, body)
    gh = NoRecord([G2, F2, G1, F1], issue=_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 1
    assert _sent_kinds() == ["email_red_again"] and _checks(gh) == []


@pytest.mark.parametrize("line", ["(attempt 1, failure, garbled)", "(attempt 1, failure, 2026-11-09T17:00:00)",
                                  "(attempt 1, failure, start unknown) (commit `0000000`)"])
def test_a_failed_run_line_whose_start_does_not_read_with_a_zone_holds_the_request(line):
    body = f"{_naming(rma.KICKER, F1)}\n- https://github.com/o/r/actions/runs/103 {line}"
    assert rma.latest_reported_red(body) is None
    assert rma.latest_reported_red(_naming(rma.KICKER, F1, F2)) == (rma._at(F2["run_started_at"]), F2["html_url"])


# --- round 3 (Codex; the Claude reader's low finding) ---

@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_failed_body_edit_records_the_batch_in_a_comment_so_an_event_only_red_is_kept(target, tmp_path):
    """Round 3, finding 1: the listing shows run 104 green; only the completion
    event says it failed (attempt unreadable). The body edit failed and the
    next pass, with the listed green alone, could ask for a close on that very
    run. The batch now goes into red-main's own comment, read with the body."""
    listed = _gr("success", "2026-11-09T18:00:00Z", 104, 1)
    trigger = _kicker_event(tmp_path, _no_attempt(_gr("failure", "2026-11-09T19:00:00Z", 104)), target)
    gh = _NoEdit([listed, G1, F1], issue=_incident(target, F1))
    gh.edit_down = True
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 1
    record = next(e[2] for e in gh.log if e[0] == "comment" and e[2].startswith(rma.BATCH_HEAD))
    assert f"{listed['html_url']} (attempt unknown, failure, event) — {rma.UNPLACED}" in record
    assert "<!-- red-main red-pending: 104@unknown -->" in record
    assert _sent_kinds() == ["email_red_again"] and _red_sent(gh) == [f"{rma.RED_SENT_HEAD}104@unknown."]
    assert _checks(gh) == [], "held in the pass whose edit failed"
    # the next pass: the event is gone, the listing shows the green; nothing asks for a close
    FakeSMTP.sent.clear()
    gh.log.clear()
    assert _go(gh, "schedule", target=target) == 0                    # nothing is left to write
    assert _edits(gh) == [] and _checks(gh) == [], "the comment holds the request"
    assert _sent_kinds() == ["email_still_open"] and "start cannot be read" in FakeSMTP.sent[0].get_content()


def test_a_look_alike_batch_record_is_not_read():
    record = f"{rma.BATCH_HEAD}\n- x\n<!-- red-main red-pending: 1@1 -->"
    assert rma.batch_records([_bot(record)]) == record
    assert rma.batch_records([_bot(record, login="owner"), _bot(record, edited=True), _bot("x " + record)]) == ""


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_red_whose_start_cannot_be_read_but_created_after_the_request_is_fresh(target):
    """Round 3, finding 2: F2 was created after G1's start (so every attempt of
    it started later), but its run_started_at is missing; it was not fresh,
    the overlap covered it, and the reminder asked for a close on G1."""
    no_start = {k: v for k, v in F2.items() if k != "run_started_at"}
    gh = FakeGitHub([G2, no_start, G1, F1], issue=_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]))
    assert _go(gh, "schedule", target=target, trigger=G2) == 0
    assert f"- {F2['html_url']} (attempt 1, failure, start unknown)" in gh.open_issue(target.title)["body"]
    assert _sent_kinds() == ["email_red_again", "email_still_open"] and _checks(gh) == [], \
        "recorded, and the close stays held while its start cannot be read"
    assert rma.started_after(no_start, rma._at(G1["run_started_at"]))
    assert not rma.started_after({k: v for k, v in no_start.items() if k != "created_at"}, rma._at(G1["run_started_at"]))
    assert not rma.started_after(dict(no_start, created_at="2026-11-09T17:00:00"), rma._at(G1["run_started_at"]))


def test_with_trigger_never_takes_two_linkless_runs_for_one():
    """Round 3, finding 3: same_run kept them apart in the reconciliation, but
    with_trigger then dropped the linkless failure event."""
    listed = dict(_gr("success", "2026-11-09T16:00:00Z", 76, 1), html_url=None)
    event = dict(_gr("failure", "2026-11-09T19:00:00Z", 77, 1), html_url=None)
    assert rma.reconcile_attempt([listed], event) == ([listed], event)
    assert rma.with_trigger([listed], event) == [event, listed]
    assert rma.with_trigger([listed], dict(event, id=76)) == [listed]


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_check_and_close_request_with_no_email_setup_fails_and_records_no_delivery(target, capsys):
    """The Claude reader, round 3 (low): the request is a required email."""
    env = {k: v for k, v in ENV.items() if not k.startswith("ALERT_")}
    gh = FakeGitHub([G2, F2], issue=_incident(target, F2))
    assert _go(gh, "workflow_run", env=env, target=target) == 1
    assert _checks(gh) == [("pending", G2["html_url"])] and "EMAIL-NOT-CONFIGURED" in capsys.readouterr().out


@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_c1_reads_the_listed_creation_before_an_event_without_one_overwrites_it(target, tmp_path):
    """Codex, round 3: C1 stays before the reconciliation on purpose. An
    equal-attempt event without created_at wins it and blanks the listed
    creation; read after, C1 would look its issue up over 7 days only, miss
    the one filed on 11-02 and tell the same re-run again."""
    created = "2026-11-01T16:01:20Z"
    row = dict(_gr("success", "2026-11-02T16:30:00Z", 77, 2), created_at=created)
    trigger = _kicker_event(tmp_path, dict(row, created_at=None), target)
    assert trigger["created_at"] is None
    told = {"title": rma.rerun_title(target, row["html_url"], 2), "number": 9, "user": BOT, "closed_at": None,
            "created_at": "2026-11-02T17:00:00Z", "updated_at": "2026-11-02T17:00:00Z",
            "comments": [_bot(rma.RERUN_SENT)]}
    gh = FakeGitHub([row], filed=[told])
    assert _go(gh, "workflow_run", target=target, trigger=trigger) == 0
    assert _rerun_issues(gh, target) == [] and FakeSMTP.sent == []


# --- round 4 (Codex; the Claude reader's same case, low) ---

@pytest.mark.parametrize("target", BY_ATTEMPT, ids=lambda t: t.label)
def test_a_closed_incident_s_batch_record_still_covers_its_red(target):
    """Round 4: F2 (after G1's request) was recorded and emailed through the
    fallback comment in a pass that saw G2 and held the request; the person
    checked G2 and closed. The next pass read the closed incident only for its
    check records, so F2 got a second incident, a second email and a second
    request. Its batch records now count as its body does."""
    gh = _NoEdit([G2, F2, G1, F1], issue=_incident(target, F1, comments=[_check("pending", G1), _check("sent", G1)]))
    gh.edit_down = True
    assert _go(gh, "workflow_run", target=target, trigger=G2) == 1
    assert _sent_kinds() == ["email_red_again"] and _checks(gh) == []
    gh.open_issue(target.title)["closed_at"] = "2026-11-09T18:30:00Z"      # the person checked G2 and closed
    FakeSMTP.sent.clear()
    gh.log.clear()
    for event in ("workflow_run", "schedule"):
        assert _go(gh, event, target=target) == 0
        assert not any(e[0] == "create" and e[1] == target.title for e in gh.log) and FakeSMTP.sent == []


# --- the twelfth target: ERCOT's kicker; and the history proof (ERCOT kicker design) ---

def _ek(conclusion: str, started: str, run_id: int, attempt=1) -> dict:
    return _gr(conclusion, started, run_id, attempt)


@pytest.mark.parametrize("started, counts", [
    ("2026-11-09T06:00:00Z", True),      # 00:00 CST
    ("2026-11-09T10:00:30Z", True),      # 04:00 CST, the 11:00 Madrid push
    ("2026-11-09T15:29:59Z", True),
    ("2026-11-09T15:30:00Z", False),     # 09:30 CST
    ("2026-11-09T16:01:20Z", False),     # JP's evening: outside ERCOT's window
    ("2026-07-09T14:29:59Z", True),      # 09:29:59 CDT
    ("2026-07-09T14:30:00Z", False),
    ("2026-11-09T05:59:59Z", False),
])
def test_which_ercot_kicker_runs_count(started, counts):
    assert rma.ercot_kicker_run_counts(_krun("success", started)) is counts
    assert rma.ercot_kicker_run_counts(_krun("failure", started)) is True       # a red counts at any hour


def test_red_main_s_ercot_window_is_the_kicker_s_own():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ercot_kicker_for_red_main", ROOT / "scripts" / "ercot_kicker.py")
    ek = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ek)
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)          # the fall-back Sunday, then a winter day
    for m in range(2 * 24 * 60):
        at = start + timedelta(minutes=m)
        assert rma.ercot_kicker_run_counts(_krun("success", at.strftime("%Y-%m-%dT%H:%M:%SZ"))) is ek.in_window(at), at


def test_the_ercot_kicker_target_is_placed_by_attempt_and_reads_its_workflow():
    t = rma.TARGETS["ercot-kicker"]
    assert t is rma.ERCOT_KICKER and t.by_attempt and t.counts is rma.ercot_kicker_run_counts
    assert t.workflow == "ercot-kicker.yml" and t.title == "ERCOT's kicker is red"
    gh = FakeGitHub([_ek("failure", "2026-11-10T10:00:30Z", 301)])
    assert _go(gh, "workflow_run", target=t) == 0
    assert gh.read == ("ercot-kicker.yml", None)
    assert _target_log(gh, t) == [("create", t.title, "owner")]
    assert "ERCOT kicker RED on main" in FakeSMTP.sent[-1]["Subject"]


def test_an_in_window_green_ercot_kicker_run_asks_for_a_check_and_close():
    red = _ek("failure", "2026-11-09T10:00:30Z", 301)
    morning_green = _ek("success", "2026-11-09T11:30:30Z", 302)        # 05:30 CST, after the red
    evening_green = _ek("success", "2026-11-09T16:01:20Z", 303)        # outside ERCOT's window
    gh = FakeGitHub([evening_green, morning_green, red], issue=_incident(rma.ERCOT_KICKER, red))
    assert _go(gh, "workflow_run", target=rma.ERCOT_KICKER) == 0
    assert _checks(gh) == [("pending", morning_green["html_url"]), ("sent", morning_green["html_url"])]
    assert not any(e[0] == "close" for e in gh.log)


def test_red_main_workflow_also_reports_the_ercot_kicker():
    name = re.search(r"^name:\s*(\S+)\s*$",
                     private_file(".github/workflows/ercot-kicker.yml").read_text(), re.M).group(1)
    assert name == "ercot-kicker"
    text = private_file(".github/workflows/red-main.yml").read_text()
    listed = re.search(r"workflow_run:\s*\n\s*workflows: \[([^\]]*)\]", text).group(1)
    assert name in [w.strip() for w in listed.split(",")]
    step, indent = _step_alone(text, "Report ERCOT's kicker (issue + email)")
    key = " " * (indent + 2)
    assert re.search(rf"^{key}if: \$\{{\{{ always\(\) && !inputs\.drill \}}\}}[ ]*$", step, re.M), step
    assert re.search(rf"^{key}run: uv run --no-project python scripts/red_main_alert\.py "
                     rf"--target ercot-kicker[ ]*$", step, re.M), step


def test_every_report_step_runs_whatever_the_others_did():
    """Q8 (Codex): one target failing never skips another's step."""
    text = private_file(".github/workflows/red-main.yml").read_text()
    names = re.findall(r"^\s*- name: (Report .*)$", text, re.M)
    assert len(names) >= 12, names
    for name in names[1:]:                     # the first step has none before it to skip it
        step, indent = _step_alone(text, name)
        assert re.search(r"^\s*if: \$\{\{ always\(\)", step, re.M), name


def _scripts_with(tmp_path, broken: str) -> Path:
    """A copy of the kicker scripts beside a red_main_alert.py, with `broken` unloadable."""
    d = tmp_path / "scripts"
    d.mkdir()
    for f in ("kicker.py", "jp_kicker.py", "ercot_kicker.py"):
        (d / f).write_text((ROOT / "scripts" / f).read_text())
    (d / broken).write_text("raise SyntaxError('broken on purpose')\n")
    (d / "red_main_alert.py").write_text("")
    return d


@pytest.mark.parametrize("broken, hurt, whole", [("ercot_kicker.py", "ercot-kicker", "kicker"),
                                                   ("jp_kicker.py", "kicker", "ercot-kicker")])
def test_one_broken_kicker_entry_point_never_hurts_the_other_target(monkeypatch, tmp_path, capsys,
                                                                    broken, hurt, whole):
    d = _scripts_with(tmp_path, broken)
    monkeypatch.setattr(rma, "__file__", str(d / "red_main_alert.py"))
    monkeypatch.setattr(rma, "_KICKER_MODULES", {})
    with pytest.raises(rma.KickerUnreadable):
        rma.TARGETS[hurt].counts({"conclusion": "success", "run_started_at": "2026-11-09T10:00:30Z"})
    assert rma.TARGETS[whole].counts({"conclusion": "failure"}) is True          # it loads, on its own


def test_a_broken_ercot_entry_point_still_reports_reds_and_fails_red_main(monkeypatch, tmp_path, capsys):
    d = _scripts_with(tmp_path, "ercot_kicker.py")
    monkeypatch.setattr(rma, "__file__", str(d / "red_main_alert.py"))
    monkeypatch.setattr(rma, "_KICKER_MODULES", {})
    gh = FakeGitHub([_ek("success", "2026-11-10T11:30:30Z", 402), _ek("failure", "2026-11-10T10:00:30Z", 401)])
    assert _go(gh, "workflow_run", target=rma.ERCOT_KICKER) == 1
    assert _target_log(gh, rma.ERCOT_KICKER) == [("create", rma.ERCOT_KICKER.title, "owner")]
    assert "scripts/ercot_kicker.py could not be loaded (SyntaxError)" in capsys.readouterr().out
    assert _checks(gh) == []                                     # greens count as nothing


def test_a_broken_entry_point_with_an_empty_listing_files_nothing_and_fails(monkeypatch, tmp_path, capsys):
    """Eligibility moved ahead of the read (into its stopping test): an empty
    listing must still reach the handler, file nothing, and fail red-main."""
    d = _scripts_with(tmp_path, "ercot_kicker.py")
    monkeypatch.setattr(rma, "__file__", str(d / "red_main_alert.py"))
    monkeypatch.setattr(rma, "_KICKER_MODULES", {})
    gh = FakeGitHub([])
    assert _go(gh, "workflow_run", target=rma.ERCOT_KICKER) == 1
    assert _target_log(gh, rma.ERCOT_KICKER) == []
    assert "could not be loaded" in capsys.readouterr().out


# The provisional stop: only a COUNTED success stops the read

def test_an_outside_window_green_never_stops_a_kicker_s_history_read():
    since = NOW - timedelta(days=rma.LOOKBACK_DAYS)
    old_out = _krun("success", "2026-11-01T10:00:30Z")          # JP: outside its window
    old_in = _krun("success", "2026-11-01T16:01:30Z")           # JP: inside
    red = _krun("failure", "2026-11-05T16:01:30Z")
    assert rma.enough_history([red, old_out], since)                              # the plain rule would stop
    assert not rma.enough_history([red, old_out], since, rma.kicker_run_counts)    # a kicker's does not
    assert rma.enough_history([red, old_out, old_in], since, rma.kicker_run_counts)


def test_the_read_passes_the_target_s_counts_to_its_stopping_test():
    gh = FakeGitHub([_krun("failure", "2026-11-09T16:01:20Z")])
    _go(gh, "workflow_run", target=rma.KICKER)
    out_green = _krun("success", "2026-11-01T10:00:30Z")
    assert gh.enough([KICK_RED, out_green]) is False


# The re-check on the list the decision reads (rounds 2-4)

def _fault_opened(gh, target) -> bool:
    return any(e[0] == "create" and e[1] == rma.history_title(target) for e in gh.log)


@pytest.mark.parametrize("target", [rma.KICKER, rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_a_newer_attempt_s_out_of_window_event_replacing_the_stopping_green_is_a_cut(target):
    """Paging stopped at a counted green (before `since`); the triggering event
    is a newer attempt of that same run, a green OUTSIDE the window. After
    reconciliation the stopping green no longer counts, so the oldest counted
    decisive run is the red: the history is a cut, never complete."""
    inside = "2026-11-01T16:01:30Z" if target is rma.KICKER else "2026-11-01T11:00:30Z"
    outside = "2026-11-09T10:00:30Z" if target is rma.KICKER else "2026-11-09T16:01:30Z"
    boundary = _gr("success", inside, 500)
    red = _gr("failure", "2026-11-09T09:00:00Z" if target is rma.ERCOT_KICKER else "2026-11-09T16:30:00Z", 501)
    event = dict(boundary, run_attempt=2, run_started_at=outside, updated_at=outside)
    gh = FakeGitHub([red, boundary], issue=_incident(target, red))
    gh.stop_by = "enough"
    assert _go(gh, "workflow_run", target=target, trigger=event) == 1
    assert _fault_opened(gh, target) and _checks(gh) == []


@pytest.mark.parametrize("target", [rma.KICKER, rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_a_stopping_green_re_run_in_window_but_after_a_red_is_a_cut(target):
    """The stopping green stays in-window after its re-run, but its new attempt
    start sorts it AHEAD of a red: the oldest decisive run is then the red, and
    the history is a cut (Codex, round 3)."""
    if target is rma.KICKER:
        first, red_at, again = "2026-11-01T16:01:30Z", "2026-11-01T17:00:00Z", "2026-11-01T18:00:00Z"
    else:
        first, red_at, again = "2026-11-01T11:00:30Z", "2026-11-01T12:00:00Z", "2026-11-01T13:00:00Z"
    boundary = dict(_gr("success", first, 600), run_attempt=2, run_started_at=again)
    red = _gr("failure", red_at, 601)
    gh = FakeGitHub([red, boundary])
    gh.stop_by = "enough"
    assert _go(gh, "workflow_run", target=target) == 1
    assert _fault_opened(gh, target)


@pytest.mark.parametrize("target", [rma.KICKER, rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_a_young_history_ending_on_a_short_page_is_complete_not_a_cut(target):
    """A new kicker's first days (ERCOT's on day one): the listing ends on a
    short page with nothing before `since`. Exhausted, so complete (round 4)."""
    at = "2026-11-09T16:01:30Z" if target is rma.KICKER else "2026-11-09T10:00:30Z"
    gh = FakeGitHub([_gr("failure", at, 700)])
    gh.stop_by = "end"
    assert _go(gh, "workflow_run", target=target) == 0
    assert not _fault_opened(gh, target)
    assert _target_log(gh, target) == [("create", target.title, "owner")]


@pytest.mark.parametrize("target", [rma.KICKER, rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_a_provisional_stop_that_still_holds_after_reconciliation_is_complete(target):
    inside = "2026-11-01T16:01:30Z" if target is rma.KICKER else "2026-11-01T11:00:30Z"
    red_at = "2026-11-09T16:30:00Z" if target is rma.KICKER else "2026-11-09T10:00:30Z"
    gh = FakeGitHub([_gr("failure", red_at, 801), _gr("success", inside, 800)])
    gh.stop_by = "enough"
    assert _go(gh, "workflow_run", target=target) == 0
    assert not _fault_opened(gh, target)


# A newer event without its own start never inherits the older attempt's

def test_a_winning_event_never_inherits_the_listed_attempt_s_start():
    row = _gr("success", "2026-11-09T16:01:20Z", 900)
    event = {k: v for k, v in dict(row, run_attempt=2, conclusion="failure").items() if k != "run_started_at"}
    runs, trigger = rma.reconcile_attempt([row], event)
    assert trigger is None and len(runs) == 1
    assert runs[0]["run_attempt"] == 2 and runs[0]["run_started_at"] is None
    assert rma.trusted_start(runs[0]) is None


@pytest.mark.parametrize("target", [rma.KICKER, rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_a_red_event_with_no_start_of_its_own_is_reported_as_unplaced(target):
    at = "2026-11-09T16:01:20Z" if target is rma.KICKER else "2026-11-09T10:00:30Z"
    row = _gr("success", at, 901)
    event = {k: v for k, v in dict(row, run_attempt=2, conclusion="failure").items() if k != "run_started_at"}
    gh = FakeGitHub([row])
    assert _go(gh, "workflow_run", target=target, trigger=event) == 0
    body = gh.open_issue(target.title)["body"]
    assert rma.UNPLACED_START in body and "901@2" in body and "901@unknown" not in body
    assert _checks(gh) == []
    # one key, one line in the first red email, with its numeric attempt (review round 1, LOW 3)
    red = [m for m in FakeSMTP.sent if " RED " in m["Subject"]]
    assert len(red) == 1
    content = red[0].get_content()
    assert content.count(row["html_url"]) == 1
    assert f"(attempt 2, failure, start unknown: {rma.UNPLACED_START})" in content      # round 2, LOW
    assert "attempt unknown" not in content


def test_a_green_event_with_no_start_counts_as_nothing_for_a_kicker():
    row = _gr("failure", "2026-11-09T16:01:20Z", 902)
    event = {k: v for k, v in dict(row, run_attempt=2, conclusion="success").items() if k != "run_started_at"}
    gh = FakeGitHub([row], issue=_incident(rma.KICKER, row))
    assert _go(gh, "workflow_run", target=rma.KICKER, trigger=event) == 0
    assert _checks(gh) == []


# A known history cut withholds BOTH close signals, even after an earlier request

@pytest.mark.parametrize("target", BY_ATTEMPT + [rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_a_history_cut_withholds_the_check_and_close_request(target):
    red = _gr("failure", "2026-11-09T10:00:00Z", 1001)
    at = {"kicker": "2026-11-09T16:01:20Z", "ercot kicker": "2026-11-09T11:30:30Z"}.get(target.label,
                                                                                        "2026-11-09T11:00:00Z")
    green = _gr("success", at, 1002)
    gh = CutGitHub([green, red], issue=_incident(target, red), where="runs")
    _go(gh, "workflow_run", target=target)
    assert _checks(gh) == []
    assert _fault_opened(gh, target)


@pytest.mark.parametrize("target", BY_ATTEMPT + [rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_a_history_cut_withholds_the_awaiting_close_reminder_even_after_a_request(target):
    red = _gr("failure", "2026-11-09T10:00:00Z", 1011)
    at = {"kicker": "2026-11-09T16:01:20Z", "ercot kicker": "2026-11-09T11:30:30Z"}.get(target.label,
                                                                                        "2026-11-09T11:00:00Z")
    green = _gr("success", at, 1012)
    issue = _incident(target, red, comments=[_check("pending", green), _check("sent", green)])
    FakeSMTP.sent.clear()
    gh = CutGitHub([green, red], issue=issue, where="runs")
    _go(gh, "schedule", target=target)
    subjects = [m["Subject"] for m in FakeSMTP.sent]
    assert not any("awaiting a person's close" in x for x in subjects), subjects
    assert any("needs a person" in x for x in subjects), subjects
    assert any("could not be read in full" in m.get_content() for m in FakeSMTP.sent)


def test_the_check_and_close_email_lists_what_to_check_before_closing():
    msg = rma.build_email("email_check_and_close", {"run_url": "u", "attempt": "1", "started": "s",
                                                    "red_url": "r", "issue_url": "i", "sha": ""},
                          sender="a@b", to="c@d", target=rma.ERCOT_KICKER).get_content()
    for words in ("no red run later than this green", "attempt start cannot be read",
                  "no red email still owed", "re-run (attempt 2 or later)", "re-run of an old green",
                  "runs created before the issue", "LATEST attempt"):
        assert words in msg, words


@pytest.mark.parametrize("pages, enough, why", [
    ([1], lambda rs: False, "end"),                              # a short page: exhausted
    ([100, 1], lambda rs: False, "end"),
    ([100], lambda rs: True, "enough"),                          # the provisional test stopped it
    ([100], None, "one page"),
])
def test_the_history_read_says_why_it_stopped(pages, enough, why):
    import json as _json
    served = iter(pages)
    class Resp:
        def __init__(self, n): self.n = n
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self):
            return _json.dumps({"workflow_runs": [{"conclusion": "success",
                                                   "created_at": "2026-11-01T00:00:00Z"}] * self.n}).encode()
    gh = rma.GitHub("o/r", "tok", api="https://api.example.test", _open=lambda req, timeout=None: Resp(next(served)))
    stop = {}
    runs = gh.workflow_runs("ercot-kicker.yml", enough=enough, stop=stop)
    assert stop == {"by": why} and len(runs) == sum(pages)


def test_an_unstarted_failure_is_only_one_whose_event_wins():
    row = _gr("success", "2026-11-09T16:01:20Z", 950)
    bare = lambda **kw: {k: v for k, v in dict(row, conclusion="failure", **kw).items() if k != "run_started_at"}
    assert rma.unstarted_failure([row], bare(run_attempt=2))["id"] == 950
    # an unlisted run (an old run re-run today) is unplaced too, never left to its creation time
    assert rma.unstarted_failure([], bare(run_attempt=2))["id"] == 950
    assert rma.unstarted_failure([], bare(run_attempt="x"))["id"] == 950
    # the listed row at the SAME attempt with a readable start: that start is this attempt's own
    assert rma.unstarted_failure([dict(row, run_attempt=2)], bare(run_attempt=2)) is None
    assert rma.unstarted_failure([dict(row, run_attempt=3)], bare(run_attempt=2)) is None   # the listing is newer
    assert rma.unstarted_failure([row], bare(run_attempt="x")) is None                  # ambiguous_failure's case
    assert rma.unstarted_failure([row], dict(row, conclusion="failure", run_attempt=2)) is None   # it has a start
    assert rma.unstarted_failure([row], None) is None
    assert rma.unstarted_failure([row], bare(run_attempt=2, html_url=""))["html_url"] == row["html_url"]


# --- review round 1 (Codex MEDIUM 1, LOW 3; the reader's LOW 1+2) ---

@pytest.mark.parametrize("target", [rma.KICKER, rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_an_unlisted_old_run_re_run_red_with_no_start_holds_every_close(target):
    """An old run, re-run today: its red completion event carries no start, and
    the run is not in the listing. Placed by its first creation it would fall
    outside the lookback and be lost, and a later green would prompt a close.
    It is reported as unplaced instead, which holds every check-and-close."""
    red = _gr("failure", "2026-11-09T16:30:00Z" if target is rma.KICKER else "2026-11-09T10:00:30Z", 1101)
    green = _gr("success", "2026-11-09T23:10:00Z" if target is rma.KICKER else "2026-11-09T11:30:30Z", 1102)
    old = {"id": 1100, "html_url": "https://example.test/runs/1100", "conclusion": "failure",
           "created_at": "2026-10-01T16:01:20Z", "run_attempt": 2, "head_sha": "9" * 40}
    gh = FakeGitHub([green, red], issue=_incident(target, red))
    assert _go(gh, "workflow_run", target=target, trigger=old) == 0
    body = gh.open_issue(target.title)["body"]
    assert rma.UNPLACED_START in body and "1100@2" in body
    assert _checks(gh) == [], "an unplaced red holds the request"


def test_an_event_at_the_listed_attempt_keeps_that_attempt_s_own_start():
    """Only an OLDER attempt's start is barred (the design); a listed row at the
    SAME attempt carries this attempt's own start, so it stays."""
    row = _gr("failure", "2026-11-09T16:01:20Z", 1200, 2)
    event = {k: v for k, v in row.items() if k != "run_started_at"}
    runs, _ = rma.reconcile_attempt([row], event)
    assert runs[0]["run_started_at"] == row["run_started_at"]
    assert rma.unstarted_failure([row], event) is None



# --- review round 2 (Codex MEDIUM and two LOWs) ---

@pytest.mark.parametrize("value", [None, "", "garbage", "2026-11-09T16:01:20"], ids=["null", "empty", "malformed", "no zone"])
def test_an_unreadable_event_start_never_erases_the_same_attempt_s_listed_start(value):
    """An explicit null, empty, malformed or zoneless event value would have
    overwritten the listed row's readable start for the SAME attempt, and
    unstarted_failure, seeing that listed start, reported nothing: the red sat
    at its creation time, perhaps outside the lookback. The same-attempt start
    is kept for every unreadable value, and the run is placed by it."""
    row = _gr("failure", "2026-11-09T16:01:20Z", 1300, 2)
    event = dict(row, run_started_at=value)
    runs, _ = rma.reconcile_attempt([row], event)
    assert runs[0]["run_started_at"] == row["run_started_at"] and rma.trusted_start(runs[0]) is not None
    assert rma.unstarted_failure([row], event) is None          # placed by its own start: nothing to hide


@pytest.mark.parametrize("value", [None, "", "garbage"], ids=["null", "empty", "malformed"])
@pytest.mark.parametrize("target", [rma.KICKER, rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_an_old_re_run_red_with_an_unreadable_start_value_holds_the_close(target, value):
    """End to end, the case Codex traced: the listed row (attempt 2, readable
    start) and an event for the same attempt with an unreadable start value.
    The red stays placed at its start, so it is reported and no close request
    goes out on the older green."""
    green = _gr("success", "2026-11-09T23:10:00Z" if target is rma.KICKER else "2026-11-09T11:00:30Z", 1311)
    red = dict(_gr("failure", "2026-11-09T23:40:00Z" if target is rma.KICKER else "2026-11-09T11:30:30Z", 1312, 2),
               created_at="2026-10-01T16:01:20Z")                  # an old run, re-run today
    event = dict(red, run_started_at=value)
    gh = FakeGitHub([red, green], issue=_incident(target, _gr("failure", "2026-11-09T09:00:00Z", 1310)))
    assert _go(gh, "workflow_run", target=target, trigger=event) == 0
    assert _checks(gh) == [], "placed at its creation it would have left the older green to prompt a close"


@pytest.mark.parametrize("target", [rma.KICKER, rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_a_numeric_unplaced_red_with_no_link_still_holds_every_request(target):
    """Its line starts "a run with no link", which the failed-run parser
    skips; the unplaced-start marker alone must still hold the request."""
    run = dict(_gr("failure", "2026-11-09T19:00:00Z", 1320, 2), html_url=None)
    line = rma.red_line(target, run, ambiguous=True)
    assert line.startswith("a run with no link (attempt 2, failure, start unknown)")
    body = f"{_naming(target, F1)}\n- {line}"
    assert rma.latest_reported_red(body) is None


@pytest.mark.parametrize("target", [rma.KICKER, rma.ERCOT_KICKER], ids=lambda t: t.label)
def test_the_unplaced_status_is_in_the_red_email_on_every_retry(target):
    """The first send failed; on the retry the run has left the listing. The
    email still says the start is unknown (read from the body's marker)."""
    at = "2026-11-09T16:01:20Z" if target is rma.KICKER else "2026-11-09T10:00:30Z"
    row = _gr("success", at, 1330)
    event = {k: v for k, v in dict(row, run_attempt=2, conclusion="failure").items() if k != "run_started_at"}
    gh = FakeGitHub([row])
    FakeSMTP.refuse = {ENV["ALERT_EMAIL_TO"]}
    try:
        assert _go(gh, "workflow_run", env={**ENV, **REPO_ENV}, target=target, trigger=event) == 1   # refused
    finally:
        FakeSMTP.refuse = set()
    issue = gh.open_issue(target.title)
    assert "<!-- red-main unplaced-start: 1330@2 -->" in issue["body"] and _red_sent(gh) == []
    FakeSMTP.sent.clear()
    gh.runs = []                                                                  # gone from the listing
    assert _go(gh, "schedule", env={**ENV, **REPO_ENV}, target=target) == 0
    red = [m for m in FakeSMTP.sent if " RED " in m["Subject"]]
    assert red and f"run 1330 (attempt 2, failure, start unknown: {rma.UNPLACED_START})" in red[0].get_content()
    assert "1330@2" not in red[0].get_content()
