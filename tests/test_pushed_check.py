"""Is this tick's data shown to be on GitHub? (register T-59)

`git_backup()` only prints a failure, and prints "up to date" when `git add`
failed or an older commit still waits; the heartbeat stays green. So the
Spanish tick asks one question last, and anything but a yes is one email.

The check runs here in the test's own process, on real temporary repositories.
No test starts the real `python -m talea pushed`: it would read this checkout
and the mail settings. The tick's side is tested with stand-in children.
"""
import os
import shutil
import smtplib
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import talea.__main__ as cli

real_run = subprocess.run
YES, NO, UNKNOWN = "yes", "no", "not known"


def git(repo, *args, ok=True):
    r = real_run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert r.returncode == 0 or not ok, (args, r.stderr)
    return r.stdout


def identity(repo):
    git(repo, "config", "user.name", "t")
    git(repo, "config", "user.email", "t@example.test")
    return repo


def hook(path, text):
    path.parent.mkdir(exist_ok=True)
    path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o755)


def refuse(origin, server):
    hook(origin / "hooks" / "pre-receive", "exit 1\n")


def other_writer(origin, server):
    """Another writer's commit reaches GitHub."""
    c = origin.parent / "other"
    git(origin.parent, "clone", "-q", str(origin), str(c))
    identity(c)
    (c / "Data" / "other").write_text("x")
    git(c, "add", ".")
    git(c, "commit", "-qm", "another writer")
    git(c, "push", "-q")


@pytest.fixture
def pair(tmp_path, monkeypatch):
    """GitHub, and the server's clone with one uncommitted change in Data/."""
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin, server = tmp_path / "o.git", tmp_path / "s"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(server))
    identity(server)
    git(server, "remote", "add", "origin", str(origin))
    (server / "Data").mkdir()
    (server / "Data" / "a").write_text("1\n")
    git(server, "add", ".")
    git(server, "commit", "-qm", "x")
    git(server, "push", "-qu", "origin", "main")
    (server / "Data" / "a").write_text("1\n2\n")
    monkeypatch.setattr(cli, "REPO", server)
    return origin, server


def answer(server):
    """The check's word, having moved no ref and left no lock."""
    refs = git(server, "for-each-ref")
    locks = sorted((server / ".git").glob("*.lock"))
    said, _ = cli.data_on_github()
    assert git(server, "for-each-ref") == refs, "the check moved a ref"
    assert sorted((server / ".git").glob("*.lock")) == locks
    return said


# ---- one state at a time -----------------------------------------------------

def unreachable(origin, server):
    origin.rename(origin.with_name("gone"))


def lock_left(origin, server):
    (server / ".git" / "index.lock").write_text("")


def lock_and_only_a_new_file(origin, server):
    git(server, "checkout", "-q", "--", "Data")
    lock_left(origin, server)
    (server / "Data" / "jp").mkdir()
    (server / "Data" / "jp" / "receipts.jsonl").write_text("1\n")
    git(server, "config", "status.showUntrackedFiles", "no")


def commit_refused(origin, server):
    hook(server / ".git" / "hooks" / "pre-commit", "exit 1\n")


def older_commit_waits(origin, server):
    git(server, "commit", "-qam", "older")


def another_branch(origin, server):
    git(server, "checkout", "-qb", "other")


def push_goes_elsewhere(origin, server):
    elsewhere = origin.with_name("p.git")
    git(origin.parent, "clone", "-q", "--bare", str(origin), str(elsewhere))
    git(server, "config", "remote.origin.pushurl", str(elsewhere))


@pytest.mark.parametrize("before, want, log", [
    (None, YES, "backup: pushed"),
    (refuse, NO, "PUSH-FAILED"),
    (unreachable, UNKNOWN, "PUSH-FAILED"),
    (lock_left, NO, "backup: up to date"),               # `git add` failed
    (lock_and_only_a_new_file, NO, "backup: up to date"),
    (commit_refused, NO, "COMMIT-FAILED"),
    (older_commit_waits, NO, "backup: up to date"),
    (another_branch, UNKNOWN, "PUSH-FAILED"),
    (other_writer, YES, "backup: pushed"),
    (push_goes_elsewhere, NO, "backup: pushed"),         # the fetch URL is asked
])
def test_the_answer_after_a_backup(pair, capsys, before, want, log):
    if before:
        before(*pair)
    cli.git_backup("t")
    assert log in capsys.readouterr().out
    assert answer(pair[1]) == want


def newer_commit_of_another_writer(origin, server):
    other_writer(origin, server)


def unrelated_local_commit(origin, server):
    (server / "README").write_text("x")
    git(server, "add", "README")
    git(server, "commit", "-qm", "docs, local only")


def tracking_ref_not_moved(origin, server):
    """The push arrived and the client was told that it failed."""
    git(server, "update-ref", "refs/remotes/origin/main", "HEAD~1")


def data_restored_by_a_second_commit(origin, server):
    """Two commits wait, and together they change nothing in Data/."""
    for text in ("3\n", "1\n2\n"):
        (server / "Data" / "a").write_text(text)
        git(server, "commit", "-qam", text)


def github_has_another_history(origin, server):
    shutil.rmtree(origin)
    git(origin.parent, "init", "-q", "--bare", "-b", "main", str(origin))
    u = origin.parent / "u"
    git(origin.parent, "init", "-q", "-b", "main", str(u))
    identity(u)
    (u / "z").write_text("z")
    git(u, "add", ".")
    git(u, "commit", "-qm", "z")
    git(u, "push", "-q", str(origin), "main")


def rebase_folder(name):
    def left(origin, server):
        (server / ".git" / name).mkdir()
    left.__name__ = name
    return left


def a_change_outside_data(origin, server):
    """Neither a file nobody added nor a staged one is this question's."""
    (server / "README").write_text("x")
    (server / "notes").write_text("x")
    git(server, "add", "README")


@pytest.mark.parametrize("after, want", [
    (newer_commit_of_another_writer, YES),
    (unrelated_local_commit, YES),
    (a_change_outside_data, YES),
    (tracking_ref_not_moved, YES),
    (data_restored_by_a_second_commit, YES),
    (github_has_another_history, UNKNOWN),
    (rebase_folder("rebase-merge"), UNKNOWN),
    (rebase_folder("rebase-apply"), UNKNOWN),
])
def test_the_answer_when_something_happens_after_the_push(pair, after, want):
    cli.git_backup("t")
    after(*pair)
    assert answer(pair[1]) == want


def test_a_missing_git_is_not_known(pair, monkeypatch):
    monkeypatch.setenv("PATH", str(pair[0]))
    assert cli.data_on_github() == (UNKNOWN, "FileNotFoundError")


def test_a_staged_change_is_a_no(pair):
    git(pair[1], "add", "Data")
    assert answer(pair[1]) == NO


# ---- HEAD moves while the check runs (a late weekly run rebasing) ------------

def begins(server):                      # what a rebase does first
    git(server, "fetch", "-q", "origin")
    git(server, "checkout", "-q", "--detach", "origin/main")


def ends(server):
    git(server, "pull", "-q", "--rebase")


def ends_and_pushes(server):
    ends(server)
    git(server, "push", "-q")


def begins_and_aborts(server):
    begins(server)
    git(server, "checkout", "-q", "main")


STEPS = {"captured": "rev-parse --verify", "status": "status", "fetch": "fetch", "diff": "diff"}


@pytest.mark.parametrize("step, act, want",
                         [(s, a, UNKNOWN) for s in STEPS for a in (begins, ends, ends_and_pushes)]
                         + [("status", begins_and_aborts, NO)])
def test_a_moving_head_never_gives_a_yes(pair, monkeypatch, step, act, want):
    """The tick's commit waits; the weekly run comes in after one of the
    check's steps. The version that looked at HEAD only once said yes here."""
    origin, server = pair
    refuse(origin, server)
    cli.git_backup("t")
    (origin / "hooks" / "pre-receive").unlink()
    other_writer(origin, server)
    done = []

    def run(cmd, **kw):
        r = real_run(cmd, **kw)
        if STEPS[step] in " ".join(cmd) and not done:
            done.append(step)
            act(server)
        return r
    monkeypatch.setattr(subprocess, "run", run)
    said, _ = cli.data_on_github()
    assert (said, done) == (want, [step])


def test_the_commit_judged_is_the_captured_one_though_head_is_elsewhere_and_back(pair, monkeypatch):
    """HEAD leaves main just before the question and is back just after it: both
    looks say "main, unchanged", and only the captured commit still says no."""
    origin, server = pair
    refuse(origin, server)
    cli.git_backup("t")
    (origin / "hooks" / "pre-receive").unlink()
    other_writer(origin, server)

    def run(cmd, **kw):
        asked = "diff" in cmd
        if asked:
            begins(server)
        r = real_run(cmd, **kw)
        if asked:
            git(server, "checkout", "-q", "main")
        return r
    monkeypatch.setattr(subprocess, "run", run)
    assert cli.data_on_github() == (NO, "a commit with data waits")


# ---- GitHub does not answer --------------------------------------------------

def test_a_fetch_that_hangs_is_not_known_within_the_limit(pair, monkeypatch):
    origin, server = pair
    cli.git_backup("t")
    pids = origin.parent / "pids"
    hook(origin.parent / "ssh", f'echo $$ >> "{pids}"\nexec sleep 60\n')
    git(server, "config", "core.sshCommand", str(origin.parent / "ssh"))
    git(server, "config", "remote.origin.url", "ssh://t@example.test/x")
    monkeypatch.setattr(cli, "PUSHED_GIT_LIMIT_S", 3)
    t = time.monotonic()
    try:
        assert cli.data_on_github() == (UNKNOWN, "TimeoutExpired")
        assert time.monotonic() - t < 20
        assert pids.exists(), "the fetch never reached the stand-in"
    finally:
        for pid in pids.read_text().split() if pids.exists() else ():
            os.kill(int(pid), 9)


def test_the_time_limit_is_one_for_all_the_git_calls(pair, monkeypatch):
    cli.git_backup("t")
    seen = []
    clock = iter(range(0, 1000, 10))     # every look at the clock is 10 s later
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(clock))

    def run(cmd, **kw):
        seen.append(kw["timeout"])
        return real_run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert cli.data_on_github() == (UNKNOWN, "no time left for git")
    assert seen == [35, 25, 15, 5], "the fifth call is refused before it starts"


# ---- what the command does with the answer -----------------------------------

class Smtp:
    sent = []
    tried = []
    fails = False

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, **k):
        pass

    def login(self, *a):
        pass

    def send_message(self, msg):
        Smtp.tried.append(msg["Subject"])
        if Smtp.fails:
            raise smtplib.SMTPServerDisconnected("gone")
        Smtp.sent.append((msg["Subject"], msg.get_content()))


@pytest.fixture
def mail(monkeypatch):
    monkeypatch.setattr(Smtp, "sent", [])
    monkeypatch.setattr(Smtp, "tried", [])
    monkeypatch.setattr(Smtp, "fails", False)
    monkeypatch.setenv("ALERT_EMAIL_TO", "operator@example.test")
    monkeypatch.setenv("ALERT_SMTP_PASSWORD", "pw")
    monkeypatch.setenv("ALERT_SMTP_USER", "alerts@example.test")
    return Smtp


def test_a_yes_is_silent(pair, mail, capsys):
    cli.git_backup("t")
    capsys.readouterr()
    assert cli.cmd_pushed(_smtp=mail) == 0
    assert mail.sent == []
    assert capsys.readouterr().out == "[esios-paper] push check: this tick's data is on GitHub's main\n"


@pytest.mark.parametrize("before, sentence, line", [
    (refuse, "The server holds data that GitHub's main does not have.", "push check: no ("),
    (unreachable, "The server could not find out whether its data is on GitHub's main.",
     "push check: not known (git fetch: exit 128)"),
])
def test_a_no_and_a_not_known_are_one_email_each(pair, mail, capsys, before, sentence, line):
    before(*pair)
    cli.git_backup("t")
    assert cli.cmd_pushed(_smtp=mail) == 3
    [(subject, body)] = mail.sent
    assert subject == "ALERT — Talea: this tick's data is not shown to be on GitHub"
    assert body.split("\n")[0] == sentence
    assert "What waits goes with the next tick that commits new data, if the cause is gone." in body
    assert "Tell talea-po; type nothing on the server without a sheet." in body
    out = capsys.readouterr().out
    assert line in out and "alert emailed" in out


def test_an_email_that_fails_is_tried_once_and_logged(pair, mail, capsys, monkeypatch):
    refuse(*pair)
    cli.git_backup("t")
    mail.fails = True
    assert cli.cmd_pushed(_smtp=mail) == 3
    assert mail.sent == [] and "alert email FAILED: SMTPServerDisconnected" in capsys.readouterr().out
    assert len(mail.tried) == 1
    monkeypatch.setattr(cli, "_env", lambda key: None)      # no configuration: only the journal
    assert cli.cmd_pushed(_smtp=mail) == 3
    assert "alert email NOT sent" in capsys.readouterr().out


def test_main_runs_the_push_check(monkeypatch, capsys):
    monkeypatch.setattr(cli, "cmd_pushed", lambda: 3)
    monkeypatch.setattr(sys, "argv", ["talea", "pushed"])
    assert cli.main() == 3
    monkeypatch.setattr(sys, "argv", ["talea", "nothing"])
    assert cli.main() == 2 and "| pushed |" in capsys.readouterr().out


# ---- the tick's side: one child, one limit, nothing left behind ---------------

def child(monkeypatch, script):
    """The tick starts `script` instead of the real command; what it was asked
    to start is returned."""
    asked = []

    def start(cmd, **kw):
        asked.append((cmd, kw))
        return subprocess.Popen(["/bin/sh", "-c", script], **kw)
    monkeypatch.setattr(cli, "subprocess",
                        SimpleNamespace(Popen=start, TimeoutExpired=subprocess.TimeoutExpired))
    return asked


def gone(pid, wait=5):
    end = time.monotonic() + wait
    while time.monotonic() < end:
        state = real_run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
        if not state.strip() or state.strip().startswith("Z"):
            return True
        time.sleep(0.05)
    os.kill(pid, 9)
    return False


def test_the_child_is_the_real_command_in_its_own_group_without_a_pipe(monkeypatch, capfd):
    asked = child(monkeypatch, 'echo "from the child $(ps -o pgid= -p $$)"; exit 0')
    monkeypatch.setattr(sys, "stdout", os.fdopen(os.dup(1), "w"))     # kept back until flushed, as under systemd
    print("before")                      # what the tick printed so far comes first in the journal
    cli.check_pushed()
    [(cmd, kw)] = asked
    assert cmd == [sys.executable, "-u", "-m", "talea", "pushed"]
    assert kw == {"cwd": cli.REPO, "start_new_session": True}
    out = capfd.readouterr().out
    assert out.index("before") < out.index("from the child")
    assert out.count("\n") == 2, "a yes adds no line of the tick's own"
    assert int(out.split()[-1]) != os.getpgrp()


@pytest.mark.parametrize("code, line", [
    (0, ""), (3, ""), (1, "[esios-paper] push check: the check itself failed (exit 1)\n")])
def test_the_tick_adds_a_line_only_when_the_check_itself_failed(monkeypatch, capfd, code, line):
    child(monkeypatch, f"exit {code}")
    assert cli.check_pushed() is None
    assert capfd.readouterr().out == line


@pytest.mark.parametrize("end, line", [
    ("exit 0", ""),
    ("wait", "[esios-paper] push check: stopped after 1 s; perhaps no email was sent\n")])
def test_nothing_of_the_child_survives(monkeypatch, capfd, tmp_path, end, line):
    """After a normal end, and at the limit: a grandchild that ignores TERM."""
    monkeypatch.setattr(cli, "PUSHED_LIMIT_S", 6)       # five of them for the end
    pid = tmp_path / "pid"
    child(monkeypatch, f'(trap "" TERM; exec sleep 60) & echo $! > "{pid}"; {end}')
    t = time.monotonic()
    cli.check_pushed()
    assert time.monotonic() - t < 15
    assert gone(int(pid.read_text())), "a process of the check survived the tick"
    assert capfd.readouterr().out == line


@pytest.mark.parametrize("start_s, waits", [(0, [115, 5]), (7, [108, 5]), (117, [0, 3]), (130, [0, 0])])
def test_the_limit_is_one_from_before_the_start_to_the_end_of_the_cleanup(monkeypatch, capsys, start_s, waits):
    """The slowest case: a slow start, a child that never ends, and one that the kill does not end either."""
    now, asked, killed = [1000.0], [], []

    class Child:
        pid = 4242

        def wait(self, timeout):
            asked.append(timeout)
            now[0] += timeout
            raise subprocess.TimeoutExpired("x", timeout)

    def start(*a, **k):
        now[0] += start_s
        return Child()
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(cli, "subprocess", SimpleNamespace(Popen=start, TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(cli.os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    assert cli.check_pushed() is None
    assert asked == waits and now[0] - 1000 == max(120, start_s) and killed == [(4242, 9)]
    assert capsys.readouterr().out == (
        "[esios-paper] push check: stopped after 115 s; perhaps no email was sent\n"
        "[esios-paper] push check: not run, or not ended (TimeoutExpired)\n")


def test_a_child_that_cannot_start_never_stops_the_tick(monkeypatch, capsys):
    def start(*a, **k):
        raise OSError("no more processes")
    monkeypatch.setattr(cli, "subprocess", SimpleNamespace(Popen=start))
    assert cli.check_pushed() is None
    assert capsys.readouterr().out == "[esios-paper] push check: not run, or not ended (OSError)\n"


def test_the_limits_leave_room_for_the_email():
    assert (cli.PUSHED_LIMIT_S, cli.PUSHED_END_S, cli.PUSHED_GIT_LIMIT_S) == (120, 5, 45)


@pytest.mark.parametrize("trouble", [{}, {"primary_receipt_stands": False}, {"fetch_error": "made up"}],
                         ids=["an ordinary tick", "no primary receipt", "a fetch error"])
def test_the_check_comes_last_and_outside_the_writer_lock(monkeypatch, tmp_path, trouble):
    monkeypatch.setattr(cli, "DATA_DIR", tmp_path)
    (tmp_path / "es").mkdir()
    monkeypatch.setattr(cli, "tick", lambda **kw: {
        "date": "2026-11-16", "target": "2026-11-17", "settled": [], "committed": [],
        "skipped": [], "primary_receipt_stands": True, **trouble})
    calls = []
    for name in ("ots_stamp", "git_backup", "heartbeat", "email_digest"):
        monkeypatch.setattr(cli, name, lambda *a, n=name, **k: calls.append(n))

    def check():
        with cli.writer_lock(tmp_path / "es" / ".tick.lock"):      # free again
            calls.append("check_pushed")
    monkeypatch.setattr(cli, "check_pushed", check)
    assert cli.cmd_tick() == 0
    assert calls == ["ots_stamp", "git_backup", "heartbeat", "email_digest", "check_pushed"]
