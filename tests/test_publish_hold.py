"""The mirror publisher's hold and its lock (register T-66).

A refusal used to hold back one publish: the tick had already committed the
data, so the next tick's check could count it as published. Now the hold is set
before the check and lifted only by a pass, and a reviewed line releases it.
The real publisher and the real hold script run here, in a made-up checkout,
with the stand-ins of test_mirror_tree.py for the check and the email.
"""
import errno
import fcntl
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from conftest import private_file
from test_mirror_tree import (CHECK_SAYS, FAILS, ROOT, _a_mirror, _alerts, _check_line, _fixed_words, _git,
                              _git_and_rsync, _not_published, _observing, _origin_main, _repository, staged)  # noqa: F401

pytestmark = pytest.mark.usefixtures("_git_and_rsync")
REFUSE = {"GATE_EXIT": "1", "GATE_SAYS": CHECK_SAYS}
STANDS = "a hold stands: a check before this one refused or did not end"

_spec = importlib.util.spec_from_file_location("publish_hold", ROOT / "scripts" / "publish_hold.py")
ph = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ph)


def _hold(staged) -> Path:
    return staged.home / ".talea-publish" / "hold"


def _id(staged) -> str:
    return json.loads(_hold(staged).read_text())["id"]


def _held(staged, r) -> None:
    """Nothing was built, checked, fetched or published."""
    assert r.returncode == 1 and f"[mirror] NOT published: {STANDS}" in r.stdout, r.stdout + r.stderr
    assert r.started == [] and r.received == [] and "fetch" not in [n for _, n, _, _ in r.git or []]


def _published(r) -> None:
    assert r.returncode == 0 and "[mirror] published [es]" in r.stdout, r.stdout + r.stderr


# ---- what sets it, and what it stops ----

def test_a_pass_leaves_no_hold(staged):
    mirror, _ = _a_mirror(staged)
    _published(staged.publish(mirror))
    assert not os.path.lexists(_hold(staged))


@pytest.mark.parametrize("told", [t for t, _ in FAILS if "MIRROR_BASE" not in t])
def test_after_any_fail_of_the_check_no_later_tick_publishes(staged, told):
    """The next tick's check would pass. It is not asked, and no email repeats
    the day's first."""
    mirror, origin = _a_mirror(staged)
    first = _origin_main(origin)
    assert staged.publish(mirror, also_set={"GATE_SAYS": CHECK_SAYS, **told}).returncode == 1
    ident = _id(staged)
    [(args, body)] = _alerts(staged)
    assert (f"\nHOLD {ident}: nothing is published until a reviewed change names this id. Nothing is urgent. "
            "The steps are in INFRA.md under AFTER A REFUSAL.\n") in body
    _fixed_words(body)
    r = staged.publish(mirror)
    _held(staged, r)
    assert _alerts(staged) == [] and f"the hold {ident} was already told today: no email" in r.stdout
    assert _id(staged) == ident and _origin_main(origin) == first


def test_without_an_anchor_nothing_is_checked_and_nothing_held(staged):
    mirror, _ = _a_mirror(staged)
    r = staged.publish(mirror, also_set={"MIRROR_BASE": ""})
    reason = "no MIRROR_BASE, the trust anchor (a hand run, or a tick script without the gate)"
    body = _not_published(staged, r, f"{reason}; nothing was checked, and nothing is held")
    assert "HOLD" not in body and "refused" not in body and not os.path.lexists(_hold(staged))
    _published(staged.publish(mirror))


def test_a_publisher_killed_during_the_check_leaves_the_hold_and_the_next_tick_tells(staged):
    mirror, origin = _a_mirror(staged)
    p = _start(staged, mirror, GATE_SLEEP="30")
    _wait_for(staged.top / "check-started")
    os.killpg(p.pid, signal.SIGKILL)
    p.wait(timeout=30)
    ident = _id(staged)
    _held(staged, staged.publish(mirror))
    [(args, body)] = _alerts(staged)
    assert "talea mirror NOT published: a hold stands" in args and f"HOLD {ident}:" in body
    assert _git(origin, "rev-list", "--count", "main").strip() == "1"


def test_a_publisher_told_to_stop_during_the_check_leaves_the_hold(staged):
    """systemd's TERM goes to the whole group: the trap runs, says so, and lifts nothing."""
    mirror, _ = _a_mirror(staged)
    p = _start(staged, mirror, GATE_SLEEP="60")
    _wait_for(staged.top / "check-started")
    ident = _id(staged)
    os.killpg(p.pid, signal.SIGTERM)
    assert p.wait(timeout=30) == 1 and _id(staged) == ident
    [(_, body)] = _alerts(staged)
    assert "stopped by a signal during the private-content check" in body and f"HOLD {ident}:" in body
    _held(staged, staged.publish(mirror))


def test_the_holds_folder_is_the_server_users_alone(staged):
    mirror, _ = _a_mirror(staged)
    _published(staged.publish(mirror))
    assert _hold(staged).parent.stat().st_mode & 0o777 == 0o700


def test_what_the_hold_says(staged):
    _repository(staged.repo)
    mirror, origin = _a_mirror(staged)
    staged.publish(mirror, also_set=REFUSE)
    held = json.loads(_hold(staged).read_text())
    assert re.fullmatch(r"[0-9a-f]{16}", held["id"]) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", held["utc"])
    assert held["private"] == _git(staged.repo, "rev-parse", "HEAD").strip() and held["mirror"] == _origin_main(origin)
    assert held["base"] == "b" * 40, "the anchor that this publish was given"
    assert list(held) == ["id", "utc", "base", "private", "mirror", "render", "clean"], "sheet S18 reads this form"
    assert re.fullmatch(r"\d{10}", held["render"]) and abs(int(held["render"]) - time.time()) < 600
    # No later tick puts these commits in the journal: beside a new refusal they would be taken for the new hold's.
    stands = staged.publish(mirror)
    base = _releases(staged, f"{held['id']} repaired\n")
    again = staged.publish(mirror, also_set={**REFUSE, "MIRROR_BASE": base})
    assert f"the hold {held['id']} is released" in again.stdout and _id(staged) != held["id"]
    for said in (stands.stdout + stands.stderr, again.stdout + again.stderr):
        assert held["base"] not in said and held["private"] not in said


@pytest.mark.parametrize("state, clean", [("committed", True), ("a new file", False), ("a change", False),
                                          ("git cannot say", False), ("a torn line set aside", False),
                                          ("ignored, and not copied", True), ("a quoted name", False),
                                          *[(f"{d}/.tick.lock", False) for d in ("src", "tests", "scripts")],
                                          *[(f"{d}/x.corrupt", False) for d in ("src", "tests", "scripts")]])
def test_the_hold_says_whether_the_refused_tree_was_that_of_the_commit(tmp_path, monkeypatch, state, clean):
    """After a failed commit the publisher judges data that no commit holds: a replay of the commit
    then proves nothing about what was refused."""
    repo, folder = tmp_path / "repo", tmp_path / "home" / "hold-folder"
    folder.mkdir(parents=True)
    repo.mkdir()
    (repo / "a-file").write_text("1\n")
    (repo / ".gitignore").write_text(private_file(".gitignore").read_text())
    (repo / "Data" / "es").mkdir(parents=True)
    (repo / "Data" / "es" / "receipts.jsonl").write_text("{}\n")
    for folder_ in ("src", "tests", "scripts"):
        (repo / folder_).mkdir()
        (repo / folder_ / "tracked").write_text("1\n")       # else git names the folder and not the file
    _repository(repo)
    if state == "a new file":
        (repo / "new").write_text("x")
    elif state == "a change":
        (repo / "a-file").write_text("2\n")
    elif state == "a torn line set aside":                 # git ignores it, the builder copies it
        (repo / "Data" / "es" / "receipts.jsonl.corrupt").write_text("x")
    elif state == "a quoted name":                         # git prints it in quotes unless it is asked for NULs
        (repo / "Data" / "es" / "é.corrupt").write_text("x")
    elif "/" in state:                                     # the builder leaves the lock out under Data/ only
        (repo / state).write_text("x")
    elif state == "ignored, and not copied":
        (repo / ".env").write_text("x")
        (repo / "Data" / "es" / ".tick.lock").write_text("")
        (repo / "Data" / "es" / "__pycache__").mkdir()
        (repo / "Data" / "es" / "__pycache__" / "x.pyc").write_text("x")
    elif state == "git cannot say":
        shutil.rmtree(repo / ".git")
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.chdir(repo)
    assert ph.main(folder, "set", "b", "p", "m", "1") == 0
    held = json.loads((folder / "hold").read_text())
    assert [held[k] for k in ("base", "private", "mirror", "render", "clean")] == ["b", "p", "m", "1", clean]


# ---- a hold that cannot be written, read or removed: nothing is published ----

def test_a_lookup_that_fails_once_is_no_absence(tmp_path, monkeypatch, capsys):
    """The disk answers with an error, and is well again for the write that would replace the hold."""
    hold = tmp_path / "hold"
    hold.write_text(json.dumps({"id": "0123456789abcdef"}))
    with monkeypatch.context() as m:
        def lstat(*a, **k):
            raise OSError(errno.EIO, "input/output error")
        m.setattr(ph.os, "lstat", lstat)
        with pytest.raises(OSError):                       # exit 1: the publisher ends (HOLD_BREAKS=look, below)
            ph.main(tmp_path, "look", str(tmp_path), "")
    assert ph.main(tmp_path, "look", str(tmp_path), "") == 4 and "0123456789abcdef" in capsys.readouterr().out
    hold.unlink()
    assert ph.main(tmp_path, "look", str(tmp_path), "") == 0



@pytest.mark.parametrize("breaks, reason, checked", [
    ("set", "the hold could not be written; nothing was checked", False),
    ("look", "whether a hold stands could not be read (exit 1); nothing was built", False),
    ("lock", "another publish is running, or its lock could not be taken; nothing was built", False),
    ("lift", "the check passed, but the hold could not be lifted", True),
])
def test_when_the_hold_script_fails_nothing_is_published(staged, breaks, reason, checked):
    mirror, origin = _a_mirror(staged)
    r = staged.publish(mirror, also_set={"HOLD_BREAKS": breaks})
    body = _not_published(staged, r, reason)
    assert ("\nHOLD " in body) == checked, "no id of a hold that is not there"
    assert any("private_content_check.py" in l for l in r.started) == checked and r.received == []
    if checked:
        _held(staged, staged.publish(mirror))


def test_without_the_commit_under_judgement_nothing_is_checked_and_nothing_held(staged):
    """A hold with an empty `private` would stop everything and name nothing to replay."""
    mirror, _ = _a_mirror(staged)
    shutil.rmtree(staged.repo / ".git")
    r = staged.publish(mirror)
    body = _not_published(staged, r, "the hold could not be written; nothing was checked")
    assert "\nHOLD " not in body and not os.path.lexists(_hold(staged)) and r.received == []
    assert not [l for l in r.started if "private_content_check.py" in l]


def test_a_folder_that_cannot_be_written_stops_every_publish(staged):
    mirror, _ = _a_mirror(staged)
    _published(staged.publish(mirror))
    folder = _hold(staged).parent
    folder.chmod(0o500)
    try:
        r = staged.publish(mirror)
        body = _not_published(staged, r, "the hold could not be written; nothing was checked")
        assert "\nHOLD " not in body, "`set` prints its id before it writes: no email may name it"
        assert not [l for l in r.started if "private_content_check.py" in l]
    finally:
        folder.chmod(0o700)
    shutil.rmtree(folder)
    folder.write_text("a file in its place\n")
    _not_published(staged, staged.publish(mirror),
                   "another publish is running, or its lock could not be taken; nothing was built")


def _text(text):
    return lambda p: p.write_text(text)


@pytest.mark.parametrize("make", [
    _text(""), _text("not json"), _text("[]"), _text('{"id": "unreadable"}'), _text('{"id": 7}'),
    _text(json.dumps({"id": "0123456789abcdef0"})), lambda p: p.symlink_to("nowhere"), Path.mkdir,
    lambda p: p.write_bytes(b"\xff\xfe"), os.mkfifo],
    ids=["empty", "text", "list", "a word", "a number", "too long", "broken link", "folder", "bytes", "pipe"])
def test_a_hold_nobody_can_read_holds_and_no_line_releases_it(staged, make):
    _releases(staged, "unreadable repaired\n0123456789abcdef repaired\n")
    mirror, _ = _a_mirror(staged)
    _hold(staged).parent.mkdir()
    make(_hold(staged))
    base = _git(staged.repo, "rev-parse", "HEAD").strip()
    for emails in (1, 0):
        _held(staged, staged.publish(mirror, also_set={"MIRROR_BASE": base}))
        assert len(_alerts(staged)) == emails
        for _, body in _alerts(staged):
            assert ("HOLD unreadable: nothing is published, and no reviewed change can release this one." in body
                    and "Ask talea-ops for a sheet: the operator" in body and "names this id" not in body)
    assert os.path.lexists(_hold(staged))


# ---- the release: a reviewed line, in the checkout and on main as fetched ----

def _releases(staged, text: str) -> str:
    """The made-up checkout, a repository, with this releases file committed."""
    if not (staged.repo / ".git").exists():
        _repository(staged.repo)
    (staged.repo / "team").mkdir(exist_ok=True)
    (staged.repo / ph.RELEASES).write_text(text)
    _git(staged.repo, "add", ph.RELEASES)
    _git(staged.repo, "commit", "-q", "--allow-empty", "-m", "a release")
    return _git(staged.repo, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize("line", ["{id} repaired", "{id} nothing to repair"])
def test_a_reviewed_line_releases_the_hold_once(staged, line):
    """The check then decides again. If it refuses, the new hold has a new id,
    and the old line does not release that one."""
    mirror, origin = _a_mirror(staged)
    staged.publish(mirror, also_set=REFUSE)
    ident = _id(staged)
    base = _releases(staged, f"# why\n{line.format(id=ident)}\n")
    again = staged.publish(mirror, also_set={**REFUSE, "MIRROR_BASE": base})
    assert f"the hold {ident} is released" in again.stdout and "REFUSED by the private-content gate" in again.stdout
    second = _id(staged)
    assert second != ident and f"HOLD {second}:" in _alerts(staged)[0][1]
    _held(staged, staged.publish(mirror, also_set={"MIRROR_BASE": base}))
    base = _releases(staged, f"{ident} repaired\n{second} repaired\n")
    _published(staged.publish(mirror, also_set={"MIRROR_BASE": base}))
    assert not os.path.lexists(_hold(staged)) and _git(origin, "rev-list", "--count", "main").strip() == "2"


@pytest.mark.parametrize("line", ["", "{other} repaired", "{id}", "{id} fixed", "# {id} repaired", " {id} repaired",
                                  "{id} repaired by a friend", "{id}0 repaired", "{ID} repaired"])
def test_any_other_line_releases_nothing(staged, line):
    mirror, _ = _a_mirror(staged)
    staged.publish(mirror, also_set=REFUSE)
    ident = _id(staged)
    base = _releases(staged, line.format(id=ident, other="0" * 16, ID=ident.upper() + "") + "\n")
    if line == "{ID} repaired" and ident.upper() == ident:
        pytest.skip("this id has no letter")
    _held(staged, staged.publish(mirror, also_set={"MIRROR_BASE": base}))


@pytest.mark.parametrize("missing", ["in the checkout", "on main", "both files", "the anchor"])
def test_a_release_must_be_in_the_checkout_and_on_main(staged, missing):
    """On main only: the server fetched the repair and could not pull it, so
    the checkout still holds what was refused."""
    mirror, _ = _a_mirror(staged)
    staged.publish(mirror, also_set=REFUSE)
    without = _releases(staged, "# nothing yet\n")
    base = _releases(staged, f"{_id(staged)} repaired\n")
    if missing == "in the checkout":
        _git(staged.repo, "checkout", "-q", without)
    elif missing == "on main":
        base = without
    elif missing == "both files":
        base = _git(staged.repo, "rev-parse", "HEAD~2").strip()
        (staged.repo / ph.RELEASES).unlink()
    else:
        base = ""
    _held(staged, staged.publish(mirror, also_set={"MIRROR_BASE": base}))


def test_a_released_hold_stays_until_the_check_begins(staged):
    """A publish that ends between the two (here: the fetch fails) leaves it as it was."""
    mirror, _ = _a_mirror(staged)
    staged.publish(mirror, also_set=REFUSE)
    ident = _id(staged)
    base = _releases(staged, f"{ident} repaired\n")
    assert staged.publish(mirror, also_set={"MIRROR_BASE": base, "NET_FIRES": "fetch"}).returncode == 1
    assert _id(staged) == ident and "HOLD" not in _alerts(staged)[0][1]
    _published(staged.publish(mirror, also_set={"MIRROR_BASE": base}))


def test_the_releases_file_of_this_repository_holds_only_lines_that_release():
    lines = private_file(ph.RELEASES).read_text().splitlines()
    assert not [l for l in lines if l and not l.startswith("#") and not ph.RELEASE.fullmatch(l)]


# ---- the email: at the refusal, then once a day ----

def test_a_first_email_that_failed_is_sent_by_the_next_tick_and_then_daily(staged):
    mirror, _ = _a_mirror(staged)
    staged.publish(mirror, also_set={**REFUSE, "ALERT_EXIT": "1"})
    for emails in (1, 0):
        _held(staged, staged.publish(mirror))
        assert len(_alerts(staged)) == emails
    told = _hold(staged).with_name("told")
    ident, today = told.read_text().split()
    told.write_text(f"{ident} 2026-01-01")                 # yesterday, or before
    assert staged.publish(mirror).returncode == 1 and len(_alerts(staged)) == 1
    told.write_text(f"{'0' * 16} {today}")                 # told today, of another hold
    assert staged.publish(mirror).returncode == 1 and len(_alerts(staged)) == 1
    told.write_bytes(b"\xff\xfe")                          # nobody can read what was told: it is told again
    _held(staged, staged.publish(mirror))
    [(_, body)] = _alerts(staged)
    assert f"HOLD {ident}: nothing is published until a reviewed change names this id." in body


def test_a_record_of_the_email_that_the_disk_cannot_give_is_not_told(tmp_path, monkeypatch, capsys):
    ident, today = "0123456789abcdef", ph.datetime.now(ph.timezone.utc).strftime("%Y-%m-%d")
    (tmp_path / "hold").write_text(json.dumps({"id": ident}))
    (tmp_path / "told").write_text(f"{ident} {today}")
    assert ph.main(tmp_path, "look", str(tmp_path), "") == 5
    capsys.readouterr()

    def read_bytes(self):
        raise OSError(errno.EIO, "input/output error")
    monkeypatch.setattr(ph.Path, "read_bytes", read_bytes)
    assert ph.main(tmp_path, "look", str(tmp_path), "") == 4 and capsys.readouterr().out == f"{ident}\n"


def test_an_email_that_cannot_be_noted_is_sent_again(staged):
    mirror, _ = _a_mirror(staged)
    staged.publish(mirror, also_set={**REFUSE, "HOLD_BREAKS": "told"})
    _held(staged, staged.publish(mirror))
    assert len(_alerts(staged)) == 1


# ---- observe mode: it publishes anyway, so its check leaves no hold ----

def test_observing_a_would_refuse_leaves_no_hold_but_a_hold_that_stands_counts(staged):
    mirror, _ = _a_mirror(staged)
    script = staged.repo / "scripts" / "publish_mirror.sh"
    enforcing = script.read_text()
    _observing(staged)
    _published(staged.publish(mirror, also_set=REFUSE))
    assert not os.path.lexists(_hold(staged)) and not ["x" for _, b in _alerts(staged) if "HOLD" in b]
    script.write_text(enforcing)
    staged.publish(mirror, also_set=REFUSE)
    _observing(staged)
    _held(staged, staged.publish(mirror))


# ---- one publisher at a time ----

def _start(staged, mirror, path=None, **told):
    if path:
        told["PATH"] = path
    return subprocess.Popen([shutil.which("bash"), str(staged.repo / "scripts" / "publish_mirror.sh")],
                            cwd=staged.home, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=staged.publish_env(mirror, also_set=told), start_new_session=True)


def _wait_for(path: Path) -> None:
    end = time.monotonic() + 60
    while not path.exists():
        assert time.monotonic() < end, f"{path.name} never came"
        time.sleep(0.05)


def test_a_second_publisher_ends_at_once_also_with_another_mirror_folder(staged):
    mirror, _ = _a_mirror(staged)
    other = staged.home / "another-mirror"
    _git(staged.home, "clone", "-q", str(staged.home / "the-mirror-origin.git"), str(other))
    p = _start(staged, mirror, GATE_SLEEP="60")
    try:
        _wait_for(staged.top / "check-started")
        ident = _id(staged)
        for folder in (mirror, other):
            r = staged.publish(folder)
            _not_published(staged, r, "another publish is running, or its lock could not be taken; nothing was built")
            assert r.started == [] and _id(staged) == ident
    finally:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait(timeout=30)


def test_the_lock_outlives_a_killed_publisher_while_its_push_runs(staged):
    """And goes with it: nothing is left to clean up."""
    mirror, origin = _a_mirror(staged)
    folder, real, go = staged.top / "slow-push", shutil.which("git"), staged.top / "go"
    folder.mkdir()
    (folder / "git").write_text(f'#!/bin/sh\ncase " $* " in *" push "*) : > "{staged.top}/pushing"\n'
                                f'while [ ! -e "{go}" ]; do sleep 0.05; done;; esac\nexec "{real}" "$@"\n')
    (folder / "git").chmod(0o755)
    p = _start(staged, mirror, path=f"{folder}:{staged.path_for_real_writes}")
    try:
        _wait_for(staged.top / "pushing")
        os.kill(p.pid, signal.SIGKILL)                     # the publisher alone; its push goes on
        p.wait(timeout=30)
        r = staged.publish(mirror)
        _not_published(staged, r, "another publish is running, or its lock could not be taken; nothing was built")
    finally:
        go.write_text("")
    with open(_hold(staged).with_name("lock")) as lock:
        end = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                assert time.monotonic() < end, "the lock never came free"
                time.sleep(0.05)
    assert _git(origin, "rev-list", "--count", "main").strip() == "2"
    assert "[mirror] up to date [es]" in staged.publish(mirror).stdout


# ---- what is already public: one commit of the mirror, fetched before the check ----

def test_the_check_is_given_the_fetched_commit_which_is_the_pushs_parent(staged):
    mirror, origin = _a_mirror(staged)
    other = staged.home / "another-writer"
    _git(staged.home, "clone", "-q", str(origin), str(other))
    _repository(other)
    _git(other, "push", "-q", "origin", "main")            # the mirror folder does not have it yet
    was = _origin_main(origin)
    assert was != _git(mirror, "rev-parse", "HEAD").strip()
    r = staged.publish(mirror)
    _published(r)
    assert _check_line(r).endswith(f"--base {'b' * 40} --published {mirror.resolve()} {was}")
    assert f"[mirror] already public: what GitHub's main holds at {was}" in r.stdout
    assert _git(origin, "rev-parse", "main^@").split() == [was]
    [fetch] = [a for _, n, a, _ in r.git if n == "fetch"]
    assert fetch[1:] == ["fetch", "-q", "--no-auto-maintenance", "--refmap=", "origin",
                         "refs/heads/main"]


@pytest.mark.parametrize("which", ["fetch", "push"])
def test_a_fetch_or_a_push_that_hangs_is_stopped(staged, which):
    mirror, _ = _a_mirror(staged)
    r = staged.publish(mirror, also_set={"NET_FIRES": which})
    assert r.returncode == 1 and r.started.count("timeout -k 10 120") == (1 if which == "fetch" else 2)
    [(args, body)] = _alerts(staged)
    if which == "fetch":
        assert "GitHub's main could not be fetched (exit 124; 124 or 137: not within 120 s); nothing was pushed" in body
        assert not [l for l in r.started if "private_content_check.py" in l]
    else:
        assert "not known whether published (the push failed (exit 124; 124 or 137: not within 120 s))" in args
    assert not os.path.lexists(_hold(staged)), "nothing was refused"


# ---- on disk for good, and never a moment without one ----

def test_the_hold_is_synced_before_the_check_and_a_released_one_is_never_removed_first(tmp_path, monkeypatch):
    folder = tmp_path / "home" / ".talea-publish"
    folder.mkdir(parents=True)
    done, real = [], {n: getattr(os, n) for n in ("fsync", "replace", "unlink", "open")}
    opened = {}

    def spy_open(path, *a, **k):
        fd = real["open"](path, *a, **k)
        opened[fd] = Path(path).name
        return fd
    monkeypatch.setattr(ph.os, "open", spy_open)
    monkeypatch.setattr(ph.os, "fsync", lambda fd: (done.append(("sync", opened.get(fd, "the bytes"))), real["fsync"](fd)))
    monkeypatch.setattr(ph.os, "replace", lambda a, b: (done.append(("name", Path(b).name)), real["replace"](a, b)))
    monkeypatch.setattr(ph.os, "unlink", lambda p: (done.append(("remove", Path(p).name)), real["unlink"](p)))
    whole = [("sync", "the bytes"), ("name", "hold"), ("sync", ".talea-publish"), ("sync", "home")]
    for _ in range(2):                                     # the second replaces a released one
        assert ph.main(folder, "set", "b", "p", "m", "1") == 0
        assert done == whole
        opened.clear()
        done.clear()
    assert ph.main(folder, "lift") == 0
    assert done == [("remove", "hold"), ("sync", ".talea-publish")]
