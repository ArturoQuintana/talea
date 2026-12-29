"""Regression tests for incident 2026-11-03..09 (independent auditor, 2026-11-09):
the server's private-repo clone DIVERGED from origin — a push was rejected while
the ERCOT/JP GitHub Actions writers pushed to main, and from then on every
pre-tick `git pull --ff-only` failed and every git_backup push was rejected
again. ES/DE/GB stopped reaching origin and ERCOT stopped reaching the server
(hence the public mirror: page "as of 11-08", data stopped 11-03).

These run REAL git against a bare origin with two writers on different
Data/<slug>/ files — the way the bug actually happened."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

# Bound here, at collection, and only here: once the whole tree is collected, a
# later `import conftest` can return another folder's conftest.py
# (tools/esios-fetcher/tests has one), which happened in the full suite.
import conftest
import talea.__main__ as cli
from conftest import private_file

ROOT = Path(__file__).resolve().parents[1]

# NOTHING IN THIS FILE IS SKIPPED WHEN GIT IS MISSING. Git is mandatory here:
# the behaviour tests drive real git, and the pin on the workflows reads git's
# index. This file used to carry a module-wide `skipif(git is not installed)`;
# with it, a machine without git reported the pin, and the test that says the
# pin never skips, as skipped. A test that needs git and cannot find it FAILS,
# with the message below. The tests that read only text or a folder (what
# counts as a grant, the lock setting, the server scripts, the cases staged in
# a copy of the folder) need no git and simply run.


def _need_git() -> None:
    assert shutil.which("git") is not None, (
        "git is not installed, or is not on PATH. This test drives real git or reads git's "
        "index; without git it FAILS. It is never skipped: a check that skips when it cannot "
        "look has gone blind")


def _git(repo: Path, *args: str) -> str:
    _need_git()
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


def _diverged(tmp_path: Path) -> tuple[Path, Path, Path]:
    """origin (bare) + `server` clone with an UNPUSHED Data/es commit + an
    `actions` clone that has pushed a Data/ercot commit meanwhile."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True,
                   capture_output=True)
    for r in (seed,):
        _git(r, "config", "user.email", "t@t"); _git(r, "config", "user.name", "t")
        _git(r, "checkout", "-q", "-b", "main")
    _write(seed, "Data/es/receipts.jsonl", "es-1\n")
    _write(seed, "Data/ercot/receipts.jsonl", "ercot-1\n")
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "seed")
    _git(seed, "push", "-q", "origin", "main")
    server, actions = tmp_path / "server", tmp_path / "actions"
    for r in (server, actions):
        subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(r)],
                       check=True, capture_output=True)
        _git(r, "config", "user.email", "t@t"); _git(r, "config", "user.name", "t")
    _write(actions, "Data/ercot/receipts.jsonl", "ercot-1\nercot-2\n")
    _git(actions, "commit", "-qam", "data: ercot tick")
    _git(actions, "push", "-q", "origin", "main")
    return origin, server, actions


def test_git_backup_recovers_from_a_rejected_push(tmp_path, monkeypatch, capsys):
    """Server commits Data/es while Actions has pushed Data/ercot: the plain push
    is rejected (non-fast-forward). git_backup must rebase its unpushed commit
    onto origin and push — origin ends with BOTH writers' data, nothing lost,
    nothing force-pushed."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    monkeypatch.setattr(cli, "REPO", server)
    cli.git_backup("2026-11-04")
    out = capsys.readouterr().out
    assert "backup: pushed" in out, out
    check = tmp_path / "check"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(check)],
                   check=True, capture_output=True)
    assert (check / "Data/es/receipts.jsonl").read_text() == "es-1\nes-2\n"
    assert (check / "Data/ercot/receipts.jsonl").read_text() == "ercot-1\nercot-2\n"
    # the server now also has the Actions writer's data (mirror source)
    assert (server / "Data/ercot/receipts.jsonl").read_text() == "ercot-1\nercot-2\n"


# Every server-side script that syncs the private clone before working.
PULL_SCRIPTS = ("server_tick.sh", "weekly_maintenance.sh")


def _pull_block(script: str) -> str:
    """The pre-run sync from scripts/<script>, verbatim, with the real scripts/git_sync.sh."""
    text = (ROOT / "scripts" / script).read_text()
    m = re.search(r"^\. scripts/git_sync\.sh\n(sync_main .*\n)", text, re.M)
    assert m, f"{script} lost its pre-run sync"
    return _SYNC + m.group(1)


_SYNC = f". '{ROOT}/scripts/git_sync.sh'\n"


def _sync(server: Path, script: str = "server_tick.sh", limit: str = "", **env) -> subprocess.CompletedProcess:
    """The script's own sync in `server`, with another limit or environment if a test needs one."""
    block = _pull_block(script).replace(_SYNC, _SYNC + limit)
    return subprocess.run(["bash", "-c", "set -uo pipefail\n" + block], cwd=server, capture_output=True,
                          text=True, timeout=60, env={**os.environ, **env})


@pytest.mark.parametrize("script", PULL_SCRIPTS)
def test_server_pull_recovers_from_diverged_history(tmp_path, script):
    """The bare `git pull --ff-only` failed every tick for six days once the
    clone had diverged (and weekly_maintenance.sh hid the same failure behind
    `|| true`). The pre-run pull must bring the Actions writers' data in AND
    keep the server's unpushed commit (so the run's push succeeds)."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    _git(server, "commit", "-qam", "data: tick (push was rejected)")
    subprocess.run(["bash", "-c", "set -uo pipefail\n" + _pull_block(script)],
                   cwd=server, check=True, capture_output=True, text=True)
    assert (server / "Data/ercot/receipts.jsonl").read_text() == "ercot-1\nercot-2\n"
    assert (server / "Data/es/receipts.jsonl").read_text() == "es-1\nes-2\n"
    _git(server, "push", "-q", "origin", "main")          # now a fast-forward
    assert _git(server, "status", "--porcelain") == ""


@pytest.mark.parametrize("script", PULL_SCRIPTS)
def test_server_pull_aborts_cleanly_on_conflict(tmp_path, script):
    """The paths are no longer disjoint (the weekly run also commits the ots/
    proofs of ERCOT and JP), so the rebase is not conflict-free by construction;
    no case is known where both change one file. On a conflict the rebase must be
    ABORTED (never left half-applied) and local data kept intact."""
    origin, server, actions = _diverged(tmp_path)
    _write(server, "Data/ercot/receipts.jsonl", "ercot-1\nlocal-conflict\n")
    _git(server, "commit", "-qam", "conflicting")
    r = subprocess.run(["bash", "-c", "set -uo pipefail\n" + _pull_block(script)],
                       cwd=server, capture_output=True, text=True)
    assert "pull failed (continuing on local state)" in r.stdout
    assert not (server / ".git" / "rebase-merge").exists()
    assert not (server / ".git" / "rebase-apply").exists()
    assert (server / "Data/ercot/receipts.jsonl").read_text() == "ercot-1\nlocal-conflict\n"


def _dirty_overlap(tmp_path: Path) -> Path:
    """Diverged server clone whose working tree ALSO has an uncommitted edit to a
    file the incoming commits changed — the one case where stashing bites."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    _git(server, "commit", "-qam", "data: tick (push was rejected)")
    _write(server, "Data/ercot/receipts.jsonl", "ercot-1\nlocal-uncommitted\n")
    return server


@pytest.mark.parametrize("script", PULL_SCRIPTS)
def test_server_pull_never_writes_conflict_markers_into_a_dirty_file(tmp_path, script):
    """Independent review, 2026-11-10: `git pull --rebase --autostash` on a dirty
    tree stashes, rebases, re-applies — and when the re-apply conflicts it EXITS 0
    with `<<<<<<<` markers left in the file. In an audit trail that file is a
    receipts/ledger/prices file, and the tick's `git add Data` would commit and
    push the markers. The pull must refuse instead (as the old --ff-only did),
    leaving the uncommitted file byte-for-byte as it was."""
    server = _dirty_overlap(tmp_path)
    r = subprocess.run(["bash", "-c", "set -uo pipefail\n" + _pull_block(script)],
                       cwd=server, capture_output=True, text=True)
    body = (server / "Data/ercot/receipts.jsonl").read_text()
    assert "<<<<<<<" not in body and ">>>>>>>" not in body, body
    assert body == "ercot-1\nlocal-uncommitted\n"
    assert "pull failed (continuing on local state)" in r.stdout
    assert _git(server, "stash", "list") == ""            # nothing left stashed either


def test_weekly_push_never_writes_conflict_markers_into_a_dirty_file(tmp_path):
    """Same hazard in the weekly run's closing loop: it must fail the unit
    loudly rather than 'succeed' with markers in a data file."""
    server = _dirty_overlap(tmp_path)
    r = _run_weekly_push(server)
    body = (server / "Data/ercot/receipts.jsonl").read_text()
    assert "<<<<<<<" not in body and body == "ercot-1\nlocal-uncommitted\n"
    assert r.returncode == 1 and "PUSH-FAILED" in r.stdout
    assert _git(server, "stash", "list") == ""


def test_git_backup_never_autostashes(tmp_path, monkeypatch, capsys):
    """git_backup's self-heal runs right after `git add Data` + commit, so Data is
    clean — but a dirty NON-Data file plus --autostash is the same hazard in a
    code file. It must rebase without stashing; a dirty tree then makes the
    rebase refuse and the failure is logged, not papered over."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    seen = []
    real_run = subprocess.run
    def spy(cmd, **kw):
        seen.append(cmd)
        return real_run(cmd, **kw)
    monkeypatch.setattr(cli, "REPO", server)
    monkeypatch.setattr(cli.subprocess, "run", spy)
    cli.git_backup("2026-11-04")
    assert "backup: pushed" in capsys.readouterr().out
    assert any("pull" in c for c in seen), "the rejected push must trigger the rebase"
    assert not any("--autostash" in c for c in seen)


# ---- weekly_maintenance.sh: which proofs it starts the client for ----

def _weekly_upgrades(tmp_path: Path, proofs: dict[str, bytes | None]) -> list[str]:
    """Run the script's own upgrade loop over made-up proofs (None: a directory)
    with a stand-in `uvx`, and return the files it was asked to upgrade."""
    text = (ROOT / "scripts" / "weekly_maintenance.sh").read_text()
    m = re.search(r"^BITCOIN_TAG=.*?^done\n", text, re.M | re.S)
    assert m, "weekly_maintenance.sh lost its upgrade loop"
    for name, body in proofs.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).mkdir() if body is None else (tmp_path / name).write_bytes(body)
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "uvx"
    fake.write_text('#!/bin/sh\nfor last; do :; done\necho "$last" >> asked\nexit 1\n')
    fake.chmod(0o755)
    subprocess.run(["bash", "-c", "set -uo pipefail\n" + m.group(0)], cwd=tmp_path, check=True,
                   env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"})
    asked = tmp_path / "asked"
    return asked.read_text().split() if asked.exists() else []


def test_the_weekly_run_starts_the_client_only_for_proofs_with_no_bitcoin_block(tmp_path):
    """Register W-07: it started the client once for every proof ever made, so
    the run grew each week towards the 12:30 tick. A failed upgrade (the stand-in
    exits 1) does not stop the ones after it, and a proof that grep cannot read
    goes to the client."""
    source = (ROOT / "scripts" / "ots_block_lag.py").read_text()
    BITCOIN_TAG = bytes.fromhex(re.search(r'^BITCOIN_TAG = bytes.fromhex\("(\w+)"\)', source, re.M).group(1))
    pending = bytes.fromhex("83dfe30d2ef90c8e")                     # a calendar's promise
    head = b"\x00OpenTimestamps\x00\n\xff\x80"                      # not text, holds a newline
    assert _weekly_upgrades(tmp_path, {
        "Data/de/ots/a.txt.ots": head + pending,
        "Data/de/ots/b.txt.ots": head + BITCOIN_TAG + b"\x03\x01\x02\x03",
        "Data/ercot/ots/c.txt.ots": head + pending + BITCOIN_TAG + b"\x03\x01\x02\x03",
        "Data/ercot/ots/d.txt.ots": head + BITCOIN_TAG[:-1] + b"\x02",
        "Data/es/ots/e.txt.ots": b"",
        "Data/es/ots/e.txt": b"a manifest, not a proof",
        "Data/es/ots/f.txt.ots": head + BITCOIN_TAG[1:] + b"\x03\x01\x02\x03",
        "Data/es/ots/g.txt.ots": None,                               # grep fails on it
    }) == ["Data/de/ots/a.txt.ots", "Data/ercot/ots/d.txt.ots", "Data/es/ots/e.txt.ots",
           "Data/es/ots/f.txt.ots", "Data/es/ots/g.txt.ots"]


# ---- weekly_maintenance.sh: the final sync+push (esios-ots-upgrade.service) ----

def _weekly_push_block() -> str:
    """The closing sync+push loop of scripts/weekly_maintenance.sh, verbatim."""
    text = (ROOT / "scripts" / "weekly_maintenance.sh").read_text()
    m = re.search(r"^said=.*?^exit 1\n", text, re.M | re.S)
    assert m, "weekly_maintenance.sh lost its sync+push retry loop"
    return _SYNC + m.group(0)


def _run_weekly_push(server: Path, **env) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", "set -uo pipefail\n" + _weekly_push_block()],
                          cwd=server, capture_output=True, text=True, timeout=60,
                          env={**os.environ, "WEEKLY_PUSH_RETRY_SLEEP": "0", **env})


def test_weekly_push_recovers_when_origin_moved_during_the_run(tmp_path):
    """2026-11-08: esios-ots-upgrade.service FAILED — the weekly run committed
    its OTS upgrades, then its bare `git push` was rejected (non-fast-forward)
    and the commit stayed on the server. The run holds the checkout for minutes
    inside the ERCOT Actions push window, so origin moving meanwhile is the
    expected case: the closing loop must rebase the weekly commit onto origin
    and push — exit 0, both writers' data on origin, nothing force-pushed."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/ots/2026-11-08.txt.ots", "upgraded\n")
    _git(server, "add", "Data")
    _git(server, "commit", "-qm", "data: weekly maintenance")
    r = _run_weekly_push(server)
    assert r.returncode == 0, r.stdout + r.stderr
    check = tmp_path / "check"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(check)],
                   check=True, capture_output=True)
    assert (check / "Data/es/ots/2026-11-08.txt.ots").read_text() == "upgraded\n"
    assert (check / "Data/ercot/receipts.jsonl").read_text() == "ercot-1\nercot-2\n"
    assert _git(server, "rev-list", "--count", "origin/main..HEAD") == "0"


def test_weekly_push_with_nothing_new_is_a_clean_success(tmp_path):
    """A quiet week (no Data change, origin unchanged) must still exit 0 — the
    loop runs unconditionally so it can flush an EARLIER unpushed commit."""
    origin, server, _ = _diverged(tmp_path)
    _git(server, "pull", "-q", "--ff-only")               # in sync, nothing to push
    r = _run_weekly_push(server)
    assert r.returncode == 0, r.stdout + r.stderr


def test_weekly_push_fails_loudly_and_cleanly_on_conflict(tmp_path):
    """If the rebase ever conflicts, the unit must FAIL (exit 1, so systemd shows
    it) with the rebase aborted — never half-applied — and the local commit and
    data intact for the next tick's git_backup to retry."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/ercot/receipts.jsonl", "ercot-1\nlocal-conflict\n")
    _git(server, "commit", "-qam", "conflicting")
    r = _run_weekly_push(server)
    assert r.returncode == 1
    assert "PUSH-FAILED" in r.stdout
    assert not (server / ".git" / "rebase-merge").exists()
    assert not (server / ".git" / "rebase-apply").exists()
    assert (server / "Data/ercot/receipts.jsonl").read_text() == "ercot-1\nlocal-conflict\n"
    assert _git(server, "rev-list", "--count", "origin/main..HEAD") == "1"


# ---- the time limit on the network part (register T-68) ----
# Nothing else ends a run that hangs: the server's units have no limit of their own.

def _path_with(tmp_path: Path, **tools: str) -> str:
    """A PATH with these stand-ins first. `$REAL` is the real git, `$*` what it was asked."""
    bin_ = tmp_path / "stand-ins"
    bin_.mkdir()
    for name, text in tools.items():
        (bin_ / name).write_text(f'#!/bin/bash\nREAL="{shutil.which("git")}"\n{text}\n')
        (bin_ / name).chmod(0o755)
    return f"{bin_}:{os.environ['PATH']}"


def _state(repo: Path) -> tuple:
    return (_git(repo, "for-each-ref"), _git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain"),
            sorted(p.name for p in (repo / ".git").rglob("*.lock")))


HANGS = {"a fetch that ends when told to": ('exec sleep 60', " in 120 s (exit 124)"),
         "a fetch that must be killed": ('trap "" TERM; while :; do sleep 0.1; done', ": git was killed, by the limit or from outside (exit 137)")}


@pytest.mark.parametrize("script", PULL_SCRIPTS)
@pytest.mark.parametrize("how", sorted(HANGS))
def test_a_sync_without_an_answer_ends_and_the_run_goes_on_with_the_local_state(tmp_path, script, how):
    origin, server, _ = _diverged(tmp_path)
    before = _state(server)
    hang, code = HANGS[how]
    path = _path_with(tmp_path, git=f'case " $* " in *" fetch "*) {hang};; esac\nexec "$REAL" "$@"')
    r = _sync(server, script, limit="NET=(timeout -k 1 1)\n", PATH=path)
    assert r.returncode == 0 and f"no answer from GitHub{code}" in r.stdout, r.stdout + r.stderr
    assert "pull failed (continuing on local state)" in r.stdout
    assert _state(server) == before, "a stopped fetch left something behind"
    r = _sync(server, script)                              # GitHub answers again
    assert r.stdout.count("pull failed") == 0 and _git(server, "rev-parse", "HEAD") == _git(origin, "rev-parse", "main")


def test_a_fetch_stopped_when_it_had_just_arrived_is_no_answer_and_leaves_nothing(tmp_path):
    """Its ref is written and its exit code says stopped: nothing is merged, and the ref is gone."""
    _, server, _ = _diverged(tmp_path)
    before = _state(server)
    path = _path_with(tmp_path, git='"$REAL" "$@"; s=$?\ncase " $* " in *" fetch "*) exit 124;; esac\nexit $s')
    assert "no answer from GitHub in 120 s (exit 124)" in _sync(server, PATH=path).stdout
    assert _state(server) == before and not (server / ".git" / "FETCH_HEAD").exists()


def test_a_ref_that_cannot_be_moved_is_said_and_nothing_is_merged(tmp_path):
    """What a fetch killed at the wrong moment leaves: a lock nobody holds. No lock is removed here."""
    origin, server, _ = _diverged(tmp_path)
    lock = server / ".git" / "refs" / "remotes" / "origin" / "main.lock"
    lock.write_text("")
    before = _state(server)
    r = _sync(server)
    assert "GitHub's main was fetched, but origin/main cannot be moved (git's words are above)" in r.stdout
    assert "main.lock" in r.stderr and "pre-tick pull failed (continuing on local state)" in r.stdout
    assert _state(server) == before
    lock.unlink()
    assert _sync(server).stdout.count("failed") == 0
    assert _git(server, "rev-parse", "origin/main", "HEAD").split() == [_git(origin, "rev-parse", "main")] * 2


def test_a_clone_that_is_only_behind_takes_in_main_beside_an_edited_file(tmp_path):
    """A fast-forward leaves an edited file alone when nothing incoming touches it; a rebase refuses."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nnot committed\n")
    r = _sync(server)
    assert "failed" not in r.stdout, r.stdout + r.stderr
    assert _git(server, "rev-parse", "HEAD") == _git(origin, "rev-parse", "main")
    assert (server / "Data/es/receipts.jsonl").read_text() == "es-1\nnot committed\n"


def test_a_lock_on_a_ref_that_need_not_move_stops_nothing(tmp_path):
    """As with `git pull`: with nothing new on GitHub, the server's waiting commit still goes out."""
    origin, server, _ = _diverged(tmp_path)
    _git(server, "pull", "-q", "--ff-only")
    (server / ".git" / "refs" / "remotes" / "origin" / "main.lock").write_text("")
    r = _sync(server)
    assert "failed" not in r.stdout and "cannot be moved" not in r.stdout, r.stdout + r.stderr
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    _git(server, "commit", "-qam", "data: weekly maintenance")
    _run_weekly_push(server)
    assert _git(origin, "rev-parse", "main") == _git(server, "rev-parse", "HEAD")


@pytest.mark.parametrize("why", ["no timeout", "no repository there"])
def test_a_sync_that_fails_at_once_is_not_called_a_missing_answer(tmp_path, why):
    origin, server, _ = _diverged(tmp_path)
    before = _state(server)
    if why == "no timeout":
        r = _sync(server, limit="NET=(no-such-timeout -k 10 120)\n")
        assert "GitHub was not asked: timeout or git is missing (exit 127)" in r.stdout
    else:
        origin.rename(origin.with_name("gone"))
        r = _sync(server)
        assert "does not appear to be a git repository" in r.stderr and "[talea] pre-tick" in r.stdout
        assert "not asked" not in r.stdout
    assert "no answer" not in r.stdout and "pre-tick pull failed (continuing on local state)" in r.stdout
    assert _state(server) == before


def test_what_is_taken_in_is_what_this_run_fetched_not_the_shared_fetch_head(tmp_path):
    """The weekly run works in the same clone, and its fetch can rewrite FETCH_HEAD at any moment."""
    origin, server, _ = _diverged(tmp_path)
    old = _git(server, "rev-parse", "HEAD")
    path = _path_with(tmp_path, git='"$REAL" "$@"; s=$?\ncase " $* " in *" fetch "*) '
                                    f'echo "{old}" > .git/FETCH_HEAD;; esac\nexit $s')
    _sync(server, PATH=path)
    assert _git(server, "rev-parse", "HEAD") == _git(origin, "rev-parse", "main") != old
    assert _git(server, "for-each-ref", "refs/sync") == "", "this run's own ref is gone again"
    assert (server / ".git" / "FETCH_HEAD").read_text() == f"{old}\n", "and it left FETCH_HEAD to the others"


def test_the_sync_never_works_off_the_main_branch(tmp_path):
    """As `git pull` did: a clone on another branch, or on none, stays as it is."""
    _, server, _ = _diverged(tmp_path)
    for args in (("-b", "other"), ("--detach",)):
        _git(server, "checkout", "-q", *args)
        head = _git(server, "rev-parse", "HEAD")
        assert "pre-tick pull failed (continuing on local state)" in _sync(server).stdout
        assert _git(server, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("arrived", [True, False])
def test_a_push_without_an_answer_is_not_known_and_a_fresh_fetch_decides(tmp_path, arrived):
    """The first push is stopped by the limit, before or after GitHub took it. The next try asks
    GitHub first: the commit is there once, in both cases."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    _git(server, "commit", "-qam", "data: weekly maintenance")
    once = tmp_path / "once"
    path = _path_with(tmp_path, git=f'case " $* " in *" push "*) if [ ! -e "{once}" ]; then touch "{once}"; '
                                    f'{chr(34) + "$REAL" + chr(34) + " " + chr(34) + "$@" + chr(34) + ";" if arrived else ""}'
                                    ' exit 124; fi;; esac\nexec "$REAL" "$@"')
    r = _run_weekly_push(server, PATH=path)
    assert r.returncode == 0 and "[weekly] no answer from GitHub in 120 s (exit 124)" in r.stdout, r.stdout + r.stderr
    assert "[weekly] NOT KNOWN whether the push arrived (attempt 1/3)" in r.stdout and "PUSH-FAILED" not in r.stdout
    assert _git(origin, "rev-list", "--count", "main") == "3" and _git(server, "status", "--porcelain") == ""
    assert _git(origin, "rev-parse", "main") == _git(server, "rev-parse", "HEAD")


NOT_KNOWN = "[weekly] NOT KNOWN whether the push arrived after 3 attempts"
FAILED = "[weekly] PUSH-FAILED after 3 attempts"


def test_a_push_that_arrived_is_not_called_failed_when_later_ones_would_be_refused(tmp_path):
    """The first push arrives and is stopped before it can say so. The fresh fetch brings the commit
    back: that is the answer, and nothing is pushed again (here GitHub would refuse it)."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    _git(server, "commit", "-qam", "data: weekly maintenance")
    pushes = tmp_path / "pushes"
    path = _path_with(tmp_path, git=f'case " $* " in *" push "*) echo x >> "{pushes}"; '
                                    f'[ "$(wc -l < "{pushes}")" -eq 1 ] || exit 1; "$REAL" "$@"; exit 124;; esac\n'
                                    'exec "$REAL" "$@"')
    r = _run_weekly_push(server, PATH=path)
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "[weekly] GitHub's main has every commit", r.stdout + r.stderr
    assert pushes.read_text() == "x\n" and "PUSH-FAILED" not in r.stdout
    assert _git(origin, "rev-parse", "main") == _git(server, "rev-parse", "HEAD")


def test_a_head_that_a_rebase_beside_it_moved_says_nothing_about_the_weekly_commit(tmp_path):
    """The services share the clone. While a tick rebases, HEAD stands detached at GitHub's commit and
    main still holds the commit that nobody pushed."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    _git(server, "commit", "-qam", "data: weekly maintenance")
    path = _path_with(tmp_path, git='[ "$1" != merge-base ] || "$REAL" checkout -q --detach refs/remotes/origin/main\n'
                                    'exec "$REAL" "$@"')
    r = _run_weekly_push(server, PATH=path)
    assert _git(origin, "rev-parse", "main") == _git(server, "rev-parse", "HEAD") != _git(server, "rev-parse", "main")
    assert r.returncode == 1 and "has every commit" not in r.stdout, r.stdout + r.stderr


@pytest.mark.parametrize("pushes, fetches, last", [
    ("124 124 124", "0 0 0", NOT_KNOWN),
    ("137", "0 124 124", NOT_KNOWN),                       # nobody could ask GitHub after it
    ("124 1 1", "0 0 0", FAILED),                          # the fresh fetch says that it had not arrived
    ("1 1 1", "0 0 0", FAILED),
    ("127 127 127", "0 0 0", FAILED),                      # never started: nothing is open about it
    ("", "124 124 124", FAILED)])                          # nothing was pushed at all
def test_the_weekly_run_ends_with_what_is_known_of_its_last_push(tmp_path, pushes, fetches, last):
    _, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    _git(server, "commit", "-qam", "data: weekly maintenance")
    for name, codes in (("push", pushes), ("fetch", fetches)):
        (tmp_path / name).write_text("".join(c + "\n" for c in codes.split()))
    path = _path_with(tmp_path, git=f'for w in push fetch; do case " $* " in *" $w "*) '
                                    f'f="{tmp_path}/$w"; code="$(head -1 "$f")"; sed 1d "$f" > "$f.new"; mv "$f.new" "$f"; '
                                    '[ "$code" = 0 ] || exit "$code";; esac; done\nexec "$REAL" "$@"')
    r = _run_weekly_push(server, PATH=path)
    assert r.returncode == 1 and r.stdout.splitlines()[-1].startswith(last), r.stdout + r.stderr
    assert (NOT_KNOWN in r.stdout, FAILED in r.stdout) == (last == NOT_KNOWN, last == FAILED)
    assert _git(server, "for-each-ref", "refs/sync") == ""


def test_every_network_call_of_the_two_scripts_has_the_one_limit():
    sync = "\n".join(_code_lines(ROOT / "scripts" / "git_sync.sh"))
    assert re.findall(r"^NET=\(.*?\)", sync, re.M) == ["NET=(timeout -k 10 120)"]
    calls = [l.strip() for name in ("git_sync.sh", *PULL_SCRIPTS) for l in _code_lines(ROOT / "scripts" / name)
             if re.search(r"\bgit (?:-\S+ )*(?:fetch|push|pull|clone|ls-remote|remote)\b", l)]
    assert len(calls) == 2 and all(l.startswith('"${NET[@]}" git ') for l in calls), calls


# ---- class guard: no private-repo writer script may sync without a fallback ----

# publish_mirror.sh pushes the PUBLIC mirror checkout (~/ledger-mirror), which
# has exactly one writer (the server) and so cannot diverge this way.
SINGLE_WRITER_SCRIPTS = {"publish_mirror.sh"}
# The one sync that the private repo's scripts share: its fallback is run by the tests above.
SHARED_SYNC = "git_sync.sh"


def _code_lines(path: Path) -> list[str]:
    return [l for l in path.read_text().splitlines() if not l.lstrip().startswith("#")]


def test_no_server_script_syncs_the_private_repo_without_a_fallback():
    """The class behind incident 2026-11-03..09: three writers share main, so a
    bare `git pull --ff-only` wedges forever once diverged and a bare `git push`
    is rejected whenever another writer got there first. The resolver fixed
    server_tick.sh + git_backup but weekly_maintenance.sh — the third server-side
    writer — still had both. Any script under scripts/ that pulls or pushes the
    private repo must do it through scripts/git_sync.sh, which has the rebase
    fallback and the time limit, so a future script cannot reintroduce the bare form."""
    seen = set()
    for script in sorted((ROOT / "scripts").glob("*.sh")):
        if script.name in SINGLE_WRITER_SCRIPTS:
            continue
        code = "\n".join(_code_lines(script))
        assert "--autostash" not in code, (
            f"{script.name}: --autostash can exit 0 with conflict markers left in a "
            f"dirty data file — rebase without it and let a dirty tree refuse")
        assert "git pull" not in code, f"{script.name}: sync through scripts/git_sync.sh, not with a bare pull"
        if script.name == SHARED_SYNC or ("sync_main" not in code and "git push" not in code):
            continue
        seen.add(script.name)
        assert "\n. scripts/git_sync.sh\n" in code, f"{script.name}: the shared sync is not read"
        lines = code.splitlines()
        for i, line in enumerate(lines):
            if re.search(r"\bgit push\b", line):
                assert any("if sync_main " in l for l in lines[max(0, i - 3):i]), (
                    f"{script.name}: bare `git push` (no sync right before it): {line.strip()}")
    assert seen == set(PULL_SCRIPTS), (
        f"private-repo sync scripts changed: {sorted(seen)} — add the new one to "
        f"PULL_SCRIPTS so the real-git recovery tests cover it")


# ---- the Actions writers (ercot.yml, jp.yml): their commit-and-push step ----

WORKFLOWS = ROOT / ".github" / "workflows"

# EVERY file in .github/workflows/, by name: the sha256 of its bytes, and, if it
# is a WRITER (a workflow whose own token may write to the repository), the
# market it writes.
#
# Every workflow is a reserved file. This table does not read them, so there is
# no spelling, step, key, environment variable or quoting that gets a change
# past it: one changed byte, a new file, a removed file, a renamed file, and
# the test below fails and names the file. IF THE CHANGE IS INTENDED: update
# that file's line here, in the same pull request, and say in the pull request
# what changed and why.
#
# What this is NOT: a judgement of the change. A pull request that changes a
# workflow changes its line here too; the table only makes the change
# impossible to miss. Judging it is the readers' and the operator's work.
#
# TWO THINGS ARE PINNED, AND BOTH MUST HOLD: what the folder shows (every entry
# of .github/workflows/ a regular file with the pinned bytes), and WHAT GIT
# RECORDS: at each workflow path a regular file (mode 100644) holding exactly
# those bytes, and nothing else recorded under .github. The second is read
# from the index of the checkout the suite runs in; in CI that is the merge
# commit GitHub checked out. A folder can look right while git records
# something else (a link, another repository's commit in place of the folder,
# other bytes behind a filter or an unchanged-flag), and GitHub runs what git
# records. WHERE THERE IS NO GIT REPOSITORY THE SECOND CANNOT BE READ, AND
# THAT IS A FAILURE, NEVER A SKIP: in the private repository the suite always
# runs in a checkout, and a check that skips when it cannot look is a check
# gone blind. The one place these tests do not apply is a PUBLIC COPY of
# these tests (the mirror), which carries none of these workflows: there,
# every test that reads them is skipped by name through `_private_workflows()`
# (tests/conftest.py's `private_file`), which skips ONLY where the marker file
# that only the private repository has is absent and the workflow is absent
# too. In the private repository it never skips: a missing workflow is read,
# and fails. A missing git repository or a missing git program is never a
# reason to skip, anywhere.
#
# And it covers THE WORKFLOW'S OWN FILE ONLY. "Nothing gets a change past it"
# is true of that file's bytes and of nothing else. What a writer does also
# depends on things that never touch this table. This list is not exhaustive:
#   - a change to these comes before the readers by its own diff: the tick's
#     code, pyproject.toml, uv.lock, the Python pin;
#   - a change to these comes before nobody: the tags of the actions it uses,
#     the runner image, uv's version, the repository's default permission for
#     a workflow's token, whether the workflow is enabled in Actions, the rules
#     on main, the secrets and the organisation's settings, the input data and
#     the outside services the tick calls.
#
# (A comment line stands between every two entries on purpose: git merges two
# pull requests that change two different lines only if an unchanged line lies
# between them.)
PINNED = {
    # the one job `test`: the append-only check, the suite, the ledger re-derivation
    "ci.yml": {"sha256": "622b5ec8d07fdaf8a7b400443b08ace98a1fca95745b0046802ed3723edd7119", "writes": None},
    # WRITER: ERCOT's ladder; commits and pushes Data/ercot
    "ercot.yml": {"sha256": "4ed79486c40875623693cb32e76cf81e0afbe561979cc293ab34474f8d940ad6", "writes": "ercot"},
    # read-only: starts ercot.yml on the server's morning pushes when ERCOT's next receipt is missing
    "ercot-kicker.yml": {"sha256": "de9bab87c45f27fae0e21314726a4f246d39abdfe00df67deb58d506016b1927", "writes": None},
    # read-only: starts jp.yml on the server's evening push when JP's next receipt is missing (D-44)
    "jp-kicker.yml": {"sha256": "b038c666f4ea7f62a09556d6e18e58e0773b3cf79359848a9a953ca91db4cdf8", "writes": None},
    # WRITER: JP's ladder; commits and pushes Data/jp
    "jp.yml": {"sha256": "301f1b779de41ab5524d930b63290f3e42de50c6f6eb6fb3d40174259db5d217", "writes": "jp"},
    # read-only: every registered market still reaches origin
    "liveness.yml": {"sha256": "a479901cc898052651cc5ff522a9fcb8c16bdd464cd131fdf05da7cf5cc109af", "writes": None},
    # read-only: every change to main is a PR merge or a writer's push within its paths
    "main-push-provenance.yml": {"sha256": "33b1749e00c4ef881a6af9551a727d7f6bd71f5bd845bea905cbb714a5a30ed4", "writes": None},
    # read-only: the public mirror is still being published after the server's windows
    "mirror-freshness.yml": {"sha256": "c0498891fd7852ea403627594f6c0b435243bc5eeae66025588e33ed3d118a24", "writes": None},
    # read-only: when each receipt reached GitHub, against its deadline (register T-35)
    "receipt-push-times.yml": {"sha256": "163041dfab1ed9da37ed528941072195074069a2dd9d04856f969ee41de0ae9e", "writes": None},
    # read-only on the repository: the red-main alert (issues and email)
    "red-main.yml": {"sha256": "c212a13caf430487cec1414ee635044d8c52171ba60314ed209fec7e28d8a4b0", "writes": None},
    # read-only: D-36's trigger T2, a receipt stamped within 60 s of its deadline (register T-41)
    "stamp-margin.yml": {"sha256": "3d404f38929485c1f74cdb60755698ee91ba7b7f1a0b50154c4c7b104e1d56d8", "writes": None},
    # read-only: the weekly token-route refresh of Data/esios_prices.json still reaches main
    "token-route-freshness.yml": {"sha256": "01e54268a0709ea7ddf3c82eb3985443f6f30c91229b9af1bdb5ddbe4e44e16a", "writes": None},
    # read-only: each recent receipt's Bitcoin block, against its prices' publication (register T-18)
    "bitcoin-anchors.yml": {"sha256": "c33c751bc02d8566d4f4fbea6dfaae30f44efacdd712c6677f655af79247c608", "writes": None},
    # read-only: D-36's trigger T1, a write gap of 100 ms or more (register T-41)
    "write-gap.yml": {"sha256": "be34e6da2d6bdd5e381a931bafb34c92e27c09ad69665d94c672470897141ae7", "writes": None},
    # read-only: JP's dead-man ping reached its own healthchecks check (register T-53)
    "hc-routing-jp.yml": {"sha256": "6a9e138fd1546a5e9698458a0d3ad5ac54d1c7675676e489a9ecb095f7c270a1", "writes": None},
    # read-only: ERCOT's dead-man ping reached its own healthchecks check (register T-53)
    "hc-routing-ercot.yml": {"sha256": "0828961ecf6254dc62e2b808aa9df51f28757f56d1999b8108b281a212935f1d", "writes": None},
}
# workflow file -> the market it writes. The behaviour tests below run for
# exactly these; that a file is a writer is a fact written in the table by a
# person, not a guess from the words in the file.
WRITER_WORKFLOWS = {name: e["writes"] for name, e in PINNED.items() if e["writes"]}


def _private_workflows() -> list[Path]:
    """Every workflow in the table, as a path. On a PUBLIC copy of these tests,
    where the workflows are absent, the calling test is skipped and the reason
    names the first missing one. In the private repository the paths come back
    whether or not the files exist, so a missing workflow fails where it is read
    (see tests/conftest.py)."""
    return [private_file(f".github/workflows/{name}") for name in sorted(PINNED)]


def test_in_the_private_repository_the_workflow_tests_never_skip():
    """`_private_workflows()` skips only on a public copy. Here, where the
    marker is, it must hand back the paths and skip nothing. Caught on purpose:
    left alone, a skip raised here would mark THIS test as skipped, and every
    test that calls the helper would go blind with it, unseen."""
    if not conftest.is_private_repo():
        private_file(".github/workflows/ci.yml")    # a public copy: skipped there by name, like the rest
    # (A deleted marker in the private repository is caught by name elsewhere:
    # tests/test_mirror_tree.py requires the marker and CLAUDE.md together.)
    try:
        paths = _private_workflows()
    except pytest.skip.Exception:
        pytest.fail("in the private repository the workflow tests were skipped")
    assert [p.name for p in paths] == sorted(PINNED)


def _step(workflow: str, prefix: str) -> dict:
    """The workflow's one step whose name starts with `prefix`, as
    conftest.workflow_steps reads it (its name, its `shell:`, its script)."""
    _private_workflows()
    found = [s for s in conftest.workflow_steps((WORKFLOWS / workflow).read_text())
             if (s["name"] or "").startswith(prefix)]
    assert len(found) == 1, f"{workflow}: expected exactly one {prefix!r} step"
    assert found[0]["run"], f"{workflow}: the step {prefix!r} lost its script"
    return found[0]


def _commit_step(workflow: str) -> str:
    """The `run: |` script of the workflow's "Commit & push" step, verbatim."""
    return _step(workflow, "Commit & push")["run"]


# What a tick leaves in a market's folder, as bytes. A FULL pass: two appended
# files, one rewritten file, and two files that did not exist before and are
# therefore untracked: the day's manifest and its OpenTimestamps PROOF (binary).
PROOF = b"\x00OpenTimestamps\x00\x00Proof\x00\xbf\x89\xe2\xe8\x84\xe8\x92\x94\x01day-2\xff\n"
FULL_PASS = {
    "Data/{slug}/receipts.jsonl": b"{slug}-1\n{slug}-2\n",
    "Data/{slug}/ledger.jsonl": b"settled-1\nsettled-2\n",
    "Data/{slug}/prices.json": b"prices-2\n",
    "Data/{slug}/ots/day-2.txt": b"manifest-2\n",
    "Data/{slug}/ots/day-2.txt.ots": PROOF,
}
# A pass that commits no receipt (it began after the deadline, or the day's
# receipt already stands) but settles an earlier day and stamps.
SETTLES_ONLY = {
    "Data/{slug}/ledger.jsonl": b"settled-1\nsettled-2\n",
    "Data/{slug}/ots/day-2.txt": b"manifest-2\n",
    "Data/{slug}/ots/day-2.txt.ots": PROOF,
}
# A pass with nothing to commit and nothing to settle: it only stamps. Nothing
# TRACKED changes; everything it wrote is new files.
STAMPS_ONLY = {
    "Data/{slug}/ots/day-2.txt": b"manifest-2\n",
    "Data/{slug}/ots/day-2.txt.ots": PROOF,
}


def _named(output: dict, slug: str) -> dict[str, bytes]:
    return {rel.format(slug=slug): data.replace(b"{slug}", slug.encode())
            for rel, data in output.items()}


def _runner(tmp_path: Path, slug: str, *, server_changes_lock: bool,
            server_changes_market: bool = False, output: dict = FULL_PASS) -> tuple[Path, Path]:
    """origin (bare) + a `runner` clone as a workflow run has it after the tick:
    a fresh checkout with everything the tick leaves UNCOMMITTED in
    Data/<slug>/ (see FULL_PASS), while the server has pushed a Data/es commit
    since the checkout (the push race the loop exists for). Optionally that
    server commit also changed uv.lock, as a merged dependency change would, or
    appended its own line to this market's receipts, which no writer should and
    which conflicts. origin also holds a second branch, `archive`, that no
    writer has any business touching."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True,
                   capture_output=True)
    _git(seed, "config", "user.email", "t@t"); _git(seed, "config", "user.name", "t")
    _git(seed, "checkout", "-q", "-b", "main")
    _write(seed, "Data/es/receipts.jsonl", "es-1\n")
    _write(seed, f"Data/{slug}/receipts.jsonl", f"{slug}-1\n")
    _write(seed, f"Data/{slug}/ledger.jsonl", "settled-1\n")
    _write(seed, f"Data/{slug}/prices.json", "prices-1\n")
    _write(seed, f"Data/{slug}/ots/day-1.txt", "manifest-1\n")
    _write(seed, "uv.lock", "lock-1\n")
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "seed")
    _git(seed, "push", "-q", "origin", "main")
    _git(seed, "push", "-q", "origin", "main:refs/heads/archive")
    runner = tmp_path / "runner"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(runner)],
                   check=True, capture_output=True)
    _write(seed, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    if server_changes_lock:
        _write(seed, "uv.lock", "lock-2\n")
    if server_changes_market:
        _write(seed, f"Data/{slug}/receipts.jsonl", f"{slug}-1\nnot-this-run\n")
    _git(seed, "commit", "-qam", "data: tick")
    _git(seed, "push", "-q", "origin", "main")
    for rel, data in _named(output, slug).items():
        (runner / rel).parent.mkdir(parents=True, exist_ok=True)
        (runner / rel).write_bytes(data)
    return origin, runner


def _run_commit_step(workflow: str, runner: Path) -> subprocess.CompletedProcess:
    """Run the step as Actions does (the shell GitHub uses for it: see
    conftest.github_shell), with its retry sleep made instant; the script
    itself is not altered."""
    step = _step(workflow, "Commit & push")
    return subprocess.run([*conftest.github_shell(step), "sleep() { :; }\n" + step["run"]],
                          cwd=runner, capture_output=True, text=True)


def _on_origin(tmp_path: Path, origin: Path, rel: str, *, binary: bool = False):
    check = tmp_path / f"check{len(list(tmp_path.glob('check*')))}"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(check)],
                   check=True, capture_output=True)
    return (check / rel).read_bytes() if binary else (check / rel).read_text()


def _delivered(tmp_path: Path, origin: Path, slug: str,
               r: subprocess.CompletedProcess, runner: Path | None = None,
               output: dict = FULL_PASS) -> bool:
    """Whether this run's output is on origin, byte for byte. Asserts what every
    case must hold:

      the step exits 0 IF AND ONLY IF everything the tick wrote is on origin.

    For a pass that wrote a receipt that means the receipt and everything
    written with it (the ledger line, the prices, the manifest and its proof).
    For a pass that wrote no receipt it means whatever it did write: a ledger
    line and a proof, or a proof alone. And nothing in between: if the step
    fails, NONE of the run's output may be on origin.

    After a success the runner's tree must be clean (nothing left behind), and
    origin's other branch must be exactly where it was."""
    check = tmp_path / f"check{len(list(tmp_path.glob('check*')))}"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(check)],
                   check=True, capture_output=True)
    expected = _named(output, slug)
    on_origin = {rel: (check / rel).read_bytes() if (check / rel).exists() else None
                 for rel in expected}
    there = on_origin == expected
    assert (r.returncode == 0) == there, (
        f"exit {r.returncode}, but of what the tick wrote this is on origin: "
        f"{sorted(rel for rel in expected if on_origin[rel] == expected[rel])} "
        f"and this is not: {sorted(rel for rel in expected if on_origin[rel] != expected[rel])}\n"
        + r.stdout + r.stderr)
    if there:
        if runner is not None:
            left = _git(runner, "status", "--porcelain")
            assert left == "", f"the step succeeded and left this behind on the runner:\n{left}"
    else:
        assert all(on_origin[rel] != expected[rel] for rel in expected), \
            "nothing of a failed run's output may be on origin"
    seed = tmp_path / "seed"
    assert _git(origin, "rev-parse", "refs/heads/archive") == _git(
        seed, "rev-list", "--max-parents=0", "HEAD"), \
        "origin's other branch was moved or deleted by the writer's push"
    return there


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_actions_writer_pushes_its_receipt_when_origin_moved(tmp_path, workflow):
    """What the loop is for: the server pushed between this run's checkout and
    its push. On a clean tree the step must rebase its one commit onto origin
    and push it: exit 0, both writers' lines on origin."""
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=True)
    r = _run_commit_step(workflow, runner)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _delivered(tmp_path, origin, slug, r, runner)
    assert _on_origin(tmp_path, origin, f"Data/{slug}/ots/day-2.txt.ots", binary=True) == PROOF, \
        "the proof file, byte for byte"
    assert (runner / "Data/es/receipts.jsonl").read_text() == "es-1\nes-2\n"


@pytest.mark.parametrize("output, what", [(SETTLES_ONLY, "a ledger line and a proof"),
                                          (STAMPS_ONLY, "a proof and nothing else")])
@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_actions_writer_pushes_a_pass_that_wrote_no_receipt(tmp_path, workflow, output, what):
    """Found in review, 2026-11-13: every fixture contained a new receipt, so the
    step's early exit ("no changes") could be narrowed to the receipts file, or
    to tracked files only, and nothing noticed. A pass that only settles an
    earlier day, or only stamps, would then end green with its ledger line or
    its proof left on the runner. Whatever the tick wrote must be pushed: here
    {what}."""
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False, output=output)
    r = _run_commit_step(workflow, runner)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"no {slug.upper()} changes" not in r.stdout, f"the tick wrote {what}"
    assert _delivered(tmp_path, origin, slug, r, runner, output)
    assert _on_origin(tmp_path, origin, f"Data/{slug}/receipts.jsonl") == f"{slug}-1\n", \
        "and the receipts file is as it was"


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_actions_writer_with_nothing_written_exits_zero_and_pushes_nothing(tmp_path, workflow):
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False, output={})
    before = _git(origin, "rev-parse", "refs/heads/main")
    r = _run_commit_step(workflow, runner)
    assert r.returncode == 0 and f"no {slug.upper()} changes" in r.stdout
    assert _git(origin, "rev-parse", "refs/heads/main") == before
    assert _delivered(tmp_path, origin, slug, r, runner, output={}), \
        "nothing written, nothing owed: and the runner clean and origin's other branch untouched"


@pytest.mark.parametrize("server_changes_lock", [True, False])
@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_actions_writer_refuses_a_dirty_tree_and_says_so(tmp_path, workflow,
                                                         server_changes_lock):
    """The two workflows pulled with `--rebase --autostash`. With a tracked file
    modified outside Data/<slug>/ (here uv.lock, which a plain `uv sync` rewrites
    when it is stale) that stashes, rebases and re-applies. When the incoming
    commits changed the same file the re-apply conflicts, and the step still
    EXITS 0 with `<<<<<<<` markers in the file and the edit left in the stash;
    when they did not, the step succeeds as if the tree had been clean. Either
    way a run reports success over a tree it never expected.

    Without --autostash the pull refuses, every attempt. The step must fail
    (exit 1), name the dirty file in its log, leave that file byte for byte as
    it was and nothing stashed. The cost is stated, not hidden: this run's
    receipt is committed on the runner only and does not reach origin."""
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=server_changes_lock)
    _write(runner, "uv.lock", "lock-local\n")
    r = _run_commit_step(workflow, runner)
    body = (runner / "uv.lock").read_text()
    assert "<<<<<<<" not in body and ">>>>>>>" not in body, body
    assert body == "lock-local\n"
    assert _git(runner, "stash", "list") == ""
    assert r.returncode == 1, r.stdout + r.stderr
    assert "push failed after retries" in r.stdout
    assert "exists only on this runner and is lost with it" in r.stdout
    assert "rides next run" not in r.stdout, "a fresh runner carries nothing forward"
    assert " M uv.lock" in r.stdout, "the log must name what was dirty"
    assert _git(runner, "rev-list", "--count", "origin/main..HEAD") == "1"
    assert not _delivered(tmp_path, origin, slug, r)
    assert _on_origin(tmp_path, origin, f"Data/{slug}/receipts.jsonl") == f"{slug}-1\n"


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_actions_writer_fails_when_its_commit_conflicts_with_origin(tmp_path, workflow):
    """Found in review, 2026-11-13: with the pull written as
    `(git pull --rebase origin main || true) && git push ...` every other test
    here still passed. If origin's new commit touches this market's receipts the
    rebase stops on a conflict, HEAD is left on origin's commit, and that
    mutant then pushes nothing new and exits 0: a green run, no receipt. The
    step must exit 1, name the conflicted file, and origin must be untouched."""
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False,
                             server_changes_market=True)
    r = _run_commit_step(workflow, runner)
    assert r.returncode == 1, r.stdout + r.stderr
    assert not _delivered(tmp_path, origin, slug, r)
    assert "push failed after retries" in r.stdout
    assert f"Data/{slug}/receipts.jsonl" in r.stdout.split("retry 5", 1)[1], \
        "the log must name the conflicted file"
    assert _on_origin(tmp_path, origin, f"Data/{slug}/receipts.jsonl") == f"{slug}-1\nnot-this-run\n"


def _hook(path: Path, script: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o755)


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_actions_writer_never_overwrites_a_commit_the_other_writer_pushed_in_the_gap(tmp_path, workflow):
    """The race itself: the server pushes AFTER this run's rebase and BEFORE its
    push. (A post-rewrite hook on the runner, which git runs when the rebase has
    finished, makes the server push in that gap, once.) The push that follows
    opens its connection after origin has moved, so:

      - the plain push is rejected, the next attempt pulls the server's commit
        in and pushes: exit 0, both writers' lines on origin;
      - a push that OVERRIDES the rejection of a non-fast-forward would be
        accepted and would erase the server's commit: `--force`, `-f`, a `+`
        refspec on the command line, a mirror push.

    So this test fails for each of those. Two things called forcing do not fail
    it, and are safe here: `--force-with-lease` is rejected in this race (its
    lease is the tracking ref, which predates the commit pushed in the gap) and
    the retry recovers; a `+` refspec set in the configuration has no effect
    while the command itself names `HEAD:main`.
    (An earlier version staged the race from a pre-push hook, which runs after
    the remote's refs are read; there even a forced push is rejected, and
    `git push --force` passed every behaviour test.) origin's second branch
    must be untouched too: a mirror push would delete it."""
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False)
    seed, mark = tmp_path / "seed", tmp_path / "raced"
    _hook(runner / ".git" / "hooks" / "post-rewrite", f"""
[ -e "{mark}" ] && exit 0
touch "{mark}"
unset $(git rev-parse --local-env-vars)
printf 'es-1\\nes-2\\nes-3\\n' > "{seed}/Data/es/receipts.jsonl"
git -C "{seed}" commit -qam "data: tick (in the gap)" && git -C "{seed}" push -q origin main
""")
    r = _run_commit_step(workflow, runner)
    assert mark.exists(), "the race was never staged; this test proved nothing"
    assert _on_origin(tmp_path, origin, "Data/es/receipts.jsonl") == "es-1\nes-2\nes-3\n", (
        "the commit the server pushed in the gap is gone from origin: this "
        "run's push overwrote it\n" + r.stdout + r.stderr)
    assert "push race, retry 1" in r.stdout and "retry 2" not in r.stdout, r.stdout + r.stderr
    assert "rejected" in r.stderr or "failed to push" in r.stderr
    assert r.returncode == 0, r.stdout + r.stderr
    assert _delivered(tmp_path, origin, slug, r, runner)


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_actions_writer_fails_when_every_push_is_refused(tmp_path, workflow):
    """Origin refuses each push (as a ruleset or an outage would). The pull
    works every time, so nothing but the push's own exit code can fail the
    step: five attempts, exit 1, the receipt not on origin and said to be lost."""
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False)
    _hook(origin / "hooks" / "pre-receive", "echo 'refused by origin' >&2\nexit 1\n")
    r = _run_commit_step(workflow, runner)
    assert r.returncode == 1, r.stdout + r.stderr
    assert r.stdout.count("push race, retry") == 5
    assert "refused by origin" in r.stderr
    assert "publication was not confirmed" in r.stdout
    assert "exists only on this runner and is lost with it" in r.stdout
    assert not _delivered(tmp_path, origin, slug, r)


# ---- each writer's dead-man ping (jp.yml: ops sheet S13; ercot.yml: S14) ------
# The ping goes only after a push that landed a commit adding the PRIMARY's
# receipt (persistence, version 1) for the market's next day: the Tokyo date
# after today's for JP, the Chicago date after today's for ERCOT. Fixture
# receipts carry a target, a strategy and a version, nothing else; the ping
# URL is a placeholder.

PING_URL = "https://hc.example/ping/placeholder-check"
DEAD_MAN = {
    "jp.yml": {"slug": "jp", "zone": "Asia/Tokyo", "word": "JP",
               "secret": "JP_HEARTBEAT_URL", "bound": "JP_PING_BOUND_S", "sheet": "S13"},
    "ercot.yml": {"slug": "ercot", "zone": "America/Chicago", "word": "ERCOT",
                  "secret": "ERCOT_HEARTBEAT_URL", "bound": "ERCOT_PING_BOUND_S", "sheet": "S14"},
}
DM_WRITERS = sorted(DEAD_MAN)


def test_every_writer_has_a_dead_man():
    assert sorted(DEAD_MAN) == sorted(WRITER_WORKFLOWS)
    assert all(DEAD_MAN[w]["slug"] == WRITER_WORKFLOWS[w] for w in DEAD_MAN)


def _next_day(writer: str) -> str:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    return (datetime.now(ZoneInfo(DEAD_MAN[writer]["zone"])) + timedelta(days=1)).date().isoformat()


PRIMARY = "battery-2h2h-persistence"


def _receipt(target: str, strategy: str = PRIMARY, version: str = "1") -> str:
    return json.dumps({"target": target, "basis_day": "placeholder", "strategy": strategy,
                       "strategy_version": version}) + "\n"


def _slugged(output: dict, writer: str) -> dict:
    slug = DEAD_MAN[writer]["slug"]
    return {k.format(slug=slug): v.replace(b"{slug}", slug.encode()) for k, v in output.items()}


def _dm_commit(tmp_path: Path, output: dict, writer: str, *, refuse: bool = False):
    """Run the writer's commit step with a GITHUB_OUTPUT file, as Actions gives
    it. Returns (result, what the step wrote to GITHUB_OUTPUT, origin, base).
    Retried once if the market's date turned over during the run."""
    for attempt in range(2):
        base = tmp_path / f"run{attempt}"
        base.mkdir()
        day = _next_day(writer)
        out = {rel: data.replace(b"{day}", day.encode()) for rel, data in output.items()}
        origin, runner = _runner(base, DEAD_MAN[writer]["slug"], server_changes_lock=False, output=out)
        if refuse:
            _hook(origin / "hooks" / "pre-receive", "echo 'refused by origin' >&2\nexit 1\n")
        gh_out = base / "github_output"
        gh_out.write_text("")
        step = _step(writer, "Commit & push")
        r = subprocess.run([*conftest.github_shell(step), "sleep() { :; }\n" + step["run"]],
                           cwd=runner, capture_output=True, text=True, timeout=120,
                           env={**os.environ, "GITHUB_OUTPUT": str(gh_out)})
        if _next_day(writer) == day:
            return r, gh_out.read_text(), origin, base
    pytest.fail("the market's date changed during both attempts")


NEXT_DAY_PASS = {**FULL_PASS, "Data/{slug}/receipts.jsonl": b"{slug}-1\n" + _receipt("{day}").encode()}


@pytest.mark.parametrize("writer", DM_WRITERS)
@pytest.mark.parametrize("size", ["one line", "all four strategies", "a diff larger than a pipe buffer"])
def test_commit_step_reports_a_pushed_receipt_for_the_next_day(tmp_path, size, writer):
    """The large case puts the next day's line first and 20,000 other lines after
    it: a `grep -q` in the pipe would exit at the match, git diff would die of
    SIGPIPE, and pipefail would turn the match into a miss."""
    slug, word = DEAD_MAN[writer]["slug"], DEAD_MAN[writer]["word"]
    out = _slugged(NEXT_DAY_PASS, writer)
    rel = f"Data/{slug}/receipts.jsonl"
    if size == "all four strategies":        # the tick's own shape: the shadows around the primary
        out[rel] = f"{slug}-1\n".encode() + "".join(_receipt("{day}", s) for s in (
            "battery-2h2h-climatology", PRIMARY, "battery-2h2h-rankblend",
            "battery-2h2h-weekly")).encode()
    elif size != "one line":
        out[rel] += "".join(_receipt("2000-01-01") for _ in range(20000)).encode()
    r, gh_out, origin, base = _dm_commit(tmp_path, out, writer)
    assert r.returncode == 0, r.stdout + r.stderr
    assert gh_out == "receipt_pushed=true\n"
    assert f"pushed the receipt for {word} day" in r.stdout
    assert '"target"' in _on_origin(base, origin, rel), "and it is on origin"


@pytest.mark.parametrize("writer", DM_WRITERS)
@pytest.mark.parametrize("case", ["settles only", "another day's receipt", "nothing written",
                                  "a removed line only", "push refused",
                                  "shadows only, primary missing", "the primary at version 2"])
def test_commit_step_reports_nothing_otherwise(tmp_path, case, writer):
    """No ping: a settle-only pass; a receipt for a day other than the next one;
    the next day's lines of three shadows with no primary line (each strategy
    skips on its own when its basis is missing, so this happens on a night of
    incomplete prices); the primary's line at another version;
    a pass that wrote nothing; a commit whose receipts diff only REMOVES a line
    for the next day (the step must read added lines only); a push that never
    lands (the receipt is committed on the runner but not on origin)."""
    slug, word = DEAD_MAN[writer]["slug"], DEAD_MAN[writer]["word"]
    refuse = False
    if case == "settles only":
        output = _slugged(SETTLES_ONLY, writer)
    elif case == "another day's receipt":
        output = _slugged({**FULL_PASS, "Data/{slug}/receipts.jsonl":
                           b"{slug}-1\n" + _receipt("2000-01-01").encode()}, writer)
    elif case == "nothing written":
        output = {}
    elif case == "shadows only, primary missing":
        lines = "".join(_receipt("{day}", s) for s in (
            "battery-2h2h-climatology", "battery-2h2h-rankblend", "battery-2h2h-weekly"))
        output = _slugged({**FULL_PASS, "Data/{slug}/receipts.jsonl": b"{slug}-1\n" + lines.encode()},
                          writer)
    elif case == "the primary at version 2":
        output = _slugged({**FULL_PASS, "Data/{slug}/receipts.jsonl":
                           b"{slug}-1\n" + _receipt("{day}", PRIMARY, "2").encode()}, writer)
    elif case == "a removed line only":
        output = None
    else:
        output, refuse = _slugged(NEXT_DAY_PASS, writer), True
    if output is None:
        # the seed's receipts file holds a next-day line; this pass removes it
        # (no writer does; the test pins that the step counts added lines only)
        rel = f"Data/{slug}/receipts.jsonl"
        for attempt in range(2):
            base = tmp_path / f"r{attempt}"; base.mkdir()
            day = _next_day(writer)
            origin, runner = _runner(base, slug, server_changes_lock=False, output={})
            _write(runner, rel, f"{slug}-1\n" + _receipt(day))
            # the runner clone has no identity of its own (the step sets one):
            # give these two setup commands one, or a CI runner refuses them
            ident = ("-c", "user.name=t", "-c", "user.email=t@example.test")
            _git(runner, *ident, "commit", "-qam", "seed a next-day line")
            _git(runner, *ident, "pull", "-q", "--rebase", "origin", "main")
            _git(runner, "push", "-q", "origin", "HEAD:main")
            _write(runner, rel, f"{slug}-1\n")
            gh_out = base / "github_output"; gh_out.write_text("")
            step = _step(writer, "Commit & push")
            r = subprocess.run([*conftest.github_shell(step), "sleep() { :; }\n" + step["run"]],
                               cwd=runner, capture_output=True, text=True, timeout=120,
                               env={**os.environ, "GITHUB_OUTPUT": str(gh_out)})
            if _next_day(writer) == day:
                break
        assert r.returncode == 0, r.stdout + r.stderr
        assert gh_out.read_text() == ""
        return
    r, gh_out, _, _ = _dm_commit(tmp_path, output, writer, refuse=refuse)
    assert r.returncode == (1 if refuse else 0), r.stdout + r.stderr
    assert gh_out == "", f"{case}: the step must not report a pushed receipt"
    assert f"pushed the receipt for {word} day" not in r.stdout


@pytest.mark.parametrize("writer", DM_WRITERS)
def test_a_failed_day_lookup_never_stops_the_commit(tmp_path, monkeypatch, writer):
    """With a `python3` that fails, the step must still commit and push the
    receipt (exit 0, on origin) and report no ping."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "python3").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    r, gh_out, origin, base = _dm_commit(tmp_path, _slugged(NEXT_DAY_PASS, writer), writer)
    assert r.returncode == 0, r.stdout + r.stderr
    assert gh_out == ""
    rel = f"Data/{DEAD_MAN[writer]['slug']}/receipts.jsonl"
    assert '"target"' in _on_origin(base, origin, rel), "the receipt still lands"


def _dm_stand_in(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / name).write_text("#!/bin/sh\n" + body)
    (bin_dir / name).chmod(0o755)


@pytest.mark.parametrize("writer", DM_WRITERS)
@pytest.mark.parametrize("case", ["a malformed line next to the matching one",
                                  "an added line that looks like a file header",
                                  "a JSON line that is not an object",
                                  "the reader prints the day, then fails",
                                  "git diff prints the lines, then fails",
                                  "git diff --name-only prints the file, then fails",
                                  "git diff --name-only fails, printing nothing"])
def test_a_partial_read_reports_nothing_and_the_push_goes_ahead(tmp_path, monkeypatch, case, writer):
    """The day is reported only from a read that finished: both git diffs and
    the reader exit 0 and every added line inside a hunk is a JSON object (an
    added line beginning "++ " shows as "+++ ", like a file header, and must
    be parsed, not skipped). Otherwise one fixed line says so, the receipt
    still lands, and nothing is reported."""
    word = DEAD_MAN[writer]["word"]
    out = _slugged(NEXT_DAY_PASS, writer)
    rel = f"Data/{DEAD_MAN[writer]['slug']}/receipts.jsonl"
    bin_dir = tmp_path / "bin"
    if case == "a malformed line next to the matching one":
        out[rel] += b'{"target": "{day}", "strategy": \n'
    elif case == "an added line that looks like a file header":
        out[rel] += b'++ {"target": "{day}"}\n'
    elif case == "a JSON line that is not an object":
        out[rel] += b'["{day}"]\n'
    elif case == "the reader prints the day, then fails":
        real = shutil.which("python3")
        _dm_stand_in(bin_dir, "python3", f'"{real}" "$@"\nexit 1\n')
    else:
        real = shutil.which("git")
        fail = {"git diff prints the lines, then fails": f'*" -U0 "*) "{real}" "$@"; exit 1;;',
                "git diff --name-only prints the file, then fails":
                    f'*" --name-only "*) "{real}" "$@"; exit 1;;',
                "git diff --name-only fails, printing nothing": '*" --name-only "*) exit 1;;'}[case]
        _dm_stand_in(bin_dir, "git", f'case " $* " in {fail} esac\nexec "{real}" "$@"\n')
    if bin_dir.exists():
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    r, gh_out, origin, base = _dm_commit(tmp_path, out, writer)
    assert r.returncode == 0, r.stdout + r.stderr
    assert gh_out == "", f"{case}: no report from a partial read"
    assert ("dead-man check: this commit's added receipt lines could not be read in full"
            in r.stdout), r.stdout
    assert f"pushed the receipt for {word} day" not in r.stdout
    assert '"target"' in _on_origin(base, origin, rel), "the receipt still lands"


@pytest.mark.parametrize("writer", DM_WRITERS)
def test_a_clean_read_prints_no_warning(tmp_path, writer):
    r, gh_out, _, _ = _dm_commit(tmp_path, _slugged(NEXT_DAY_PASS, writer), writer)
    assert gh_out == "receipt_pushed=true\n"
    assert "dead-man check:" not in r.stdout


# THE MARKET'S DATE, on a pinned clock. The step's reader asks datetime.now()
# for the market's date; a sitecustomize on PYTHONPATH swaps datetime.datetime
# for a subclass whose now() reads TALEA_TEST_NOW, so the UNALTERED step runs at
# a chosen instant. The days are written out by hand, not computed, and lie in
# 2027, so a pin that failed to load cannot pass.
SITECUSTOMIZE = """\
import datetime as _dt, os
_now = os.environ.get("TALEA_TEST_NOW")
if _now:
    _real = _dt.datetime
    class _Pinned(_real):
        @classmethod
        def now(cls, tz=None):
            t = _real.fromisoformat(_now)
            return t.astimezone(tz) if tz is not None else t.astimezone().replace(tzinfo=None)
    _dt.datetime = _Pinned
"""

NEXT_DAY_ON_A_PINNED_CLOCK = [            # (writer, UTC instant, the market's next day)
    # JP: JST = UTC+9, no DST
    ("jp.yml", "2027-01-10T14:59:59+00:00", "2027-01-11"),   # 23:59:59 JST on the 10th
    ("jp.yml", "2027-01-10T15:00:01+00:00", "2027-01-12"),   # 00:00:01 JST on the 11th
    ("jp.yml", "2027-01-10T17:13:00+00:00", "2027-01-12"),   # 02:13 JST, a cron rung
    ("jp.yml", "2027-01-10T22:08:00+00:00", "2027-01-12"),   # 07:08 JST
    ("jp.yml", "2027-01-10T23:59:59+00:00", "2027-01-12"),   # 08:59:59 JST
    ("jp.yml", "2027-01-11T00:00:01+00:00", "2027-01-12"),   # 09:00:01 JST
    ("jp.yml", "2027-01-11T00:59:59+00:00", "2027-01-12"),   # 09:59:59 JST, just before the gate
    # ERCOT: CST = UTC-6, CDT = UTC-5
    ("ercot.yml", "2027-01-11T05:59:59+00:00", "2027-01-11"),   # 23:59:59 CST on the 10th
    ("ercot.yml", "2027-01-11T06:00:01+00:00", "2027-01-12"),   # 00:00:01 CST on the 11th
    ("ercot.yml", "2027-01-11T07:23:00+00:00", "2027-01-12"),   # 01:23 CST, a cron rung
    ("ercot.yml", "2027-01-11T15:59:59+00:00", "2027-01-12"),   # 09:59:59 CST, just before the deadline
    ("ercot.yml", "2027-07-11T04:59:59+00:00", "2027-07-11"),   # 23:59:59 CDT on the 10th
    ("ercot.yml", "2027-07-11T05:00:01+00:00", "2027-07-12"),   # 00:00:01 CDT on the 11th
    ("ercot.yml", "2027-07-11T14:59:59+00:00", "2027-07-12"),   # 09:59:59 CDT, just before the deadline
    ("ercot.yml", "2027-03-14T06:00:01+00:00", "2027-03-15"),   # 00:00:01 CST, the day CDT begins
    ("ercot.yml", "2027-03-14T14:00:00+00:00", "2027-03-15"),   # 09:00 CDT that day
    ("ercot.yml", "2027-11-07T06:30:00+00:00", "2027-11-08"),   # 01:30 CDT, the first of two
    ("ercot.yml", "2027-11-07T07:30:00+00:00", "2027-11-08"),   # 01:30 CST, the second
]


def _commit_at(tmp_path: Path, instant: str, target: str, writer: str):
    """The writer's commit step, unaltered, at a pinned instant, with the
    primary's receipt for `target`. Returns (result, what it wrote to
    GITHUB_OUTPUT)."""
    pin = tmp_path / "pin"
    pin.mkdir(parents=True)
    (pin / "sitecustomize.py").write_text(SITECUSTOMIZE)
    out = {k: v.replace(b"{day}", target.encode()) for k, v in _slugged(NEXT_DAY_PASS, writer).items()}
    origin, runner = _runner(tmp_path, DEAD_MAN[writer]["slug"], server_changes_lock=False, output=out)
    gh_out = tmp_path / "github_output"
    gh_out.write_text("")
    step = _step(writer, "Commit & push")
    path = os.pathsep.join(p for p in (str(pin), os.environ.get("PYTHONPATH", "")) if p)
    r = subprocess.run([*conftest.github_shell(step), "sleep() { :; }\n" + step["run"]],
                       cwd=runner, capture_output=True, text=True, timeout=120,
                       env={**os.environ, "GITHUB_OUTPUT": str(gh_out),
                            "PYTHONPATH": path, "TALEA_TEST_NOW": instant})
    return r, gh_out.read_text()


@pytest.mark.parametrize("writer,instant,next_day", NEXT_DAY_ON_A_PINNED_CLOCK)
def test_next_day_is_the_market_s_on_a_pinned_clock(tmp_path, writer, instant, next_day):
    """The market's next day's receipt is reported; the day before's is not.
    Under a UTC clock (ZoneInfo("UTC")), JP fails from 15:00Z to 23:59:59Z and
    ERCOT at 23:59:59 local, the evening before its day turns."""
    word = DEAD_MAN[writer]["word"]
    r, gh_out = _commit_at(tmp_path / "next", instant, next_day, writer)
    assert r.returncode == 0, r.stdout + r.stderr
    assert gh_out == "receipt_pushed=true\n", f"{instant}: the receipt for {next_day} must report"
    assert f"pushed the receipt for {word} day {next_day}" in r.stdout
    from datetime import date, timedelta
    before = (date.fromisoformat(next_day) - timedelta(days=1)).isoformat()
    r, gh_out = _commit_at(tmp_path / "before", instant, before, writer)
    assert r.returncode == 0, r.stdout + r.stderr
    assert gh_out == "", f"{instant}: a receipt for {before} is not the next {word} day's"


@pytest.mark.parametrize("writer", DM_WRITERS)
def test_ping_condition_names_loops_primary_and_the_market_s_zone(writer):
    """The step's literals are the tick's primary key (loop.STRATEGY and
    loop.STRATEGY_VERSION): a promotion under R1 must change both together.
    And the day is the market's own zone, the one its tick commits by."""
    from talea import loop
    from talea.markets import MARKETS
    run = _commit_step(writer)
    assert f'r.get("strategy") == "{loop.STRATEGY}"' in run
    assert f'r.get("strategy_version") == "{loop.STRATEGY_VERSION}"' in run
    zone = DEAD_MAN[writer]["zone"]
    assert f'ZoneInfo("{zone}")' in run and run.count("ZoneInfo(") == 1   # the one call
    assert str(MARKETS[DEAD_MAN[writer]["slug"]].tz) == zone


def _ping(tmp_path: Path, url: str | None, curl_exit: int = 0, *, curl_sleep: int = 0,
          bound_s: str | None = None, writer: str = "jp.yml",
          extra_env: dict | None = None) -> tuple[subprocess.CompletedProcess, str]:
    """Run the writer's ping step under GitHub's shell with a stand-in `curl`
    that logs its arguments, writes the URL to its stderr (as a real curl's
    error text could), sleeps `curl_sleep` seconds and exits `curl_exit`.
    Returns (result, the logged calls)."""
    dm = DEAD_MAN[writer]
    step = _step(writer, "Dead-man ping")
    bin_dir, log = tmp_path / "bin", tmp_path / "curl.log"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n'
                    f'printf "curl: (7) Failed to connect to %s\\n" "$*" >&2\n'
                    f'sleep {curl_sleep}\nexit {curl_exit}\n')
    curl.chmod(0o755)
    names = {d[k] for d in DEAD_MAN.values() for k in ("secret", "bound")}
    env = {k: v for k, v in os.environ.items() if k not in names}
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    if url is not None:
        env[dm["secret"]] = url
    if bound_s is not None:
        env[dm["bound"]] = bound_s
    env.update(extra_env or {})
    r = subprocess.run([*conftest.github_shell(step), step["run"]], cwd=tmp_path,
                       capture_output=True, text=True, timeout=60, env=env)
    return r, log.read_text() if log.exists() else ""


def _url_hidden(r: subprocess.CompletedProcess) -> None:
    """The ping URL is a secret: no line of the step's output may carry it
    (an echo, `set -x`, or curl's own error text all would)."""
    assert PING_URL not in r.stdout and PING_URL not in r.stderr, "the step printed the URL"
    assert "placeholder-check" not in r.stdout + r.stderr, "the step printed part of the URL"


@pytest.mark.parametrize("writer", DM_WRITERS)
@pytest.mark.parametrize("url", [None, ""])
def test_ping_with_no_secret_skips_quietly_and_passes(tmp_path, url, writer):
    dm = DEAD_MAN[writer]
    r, calls = _ping(tmp_path, url, writer=writer)
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls == "", "no secret, no request"
    assert r.stdout == f"dead-man ping skipped: {dm['secret']} is not set (ops sheet {dm['sheet']})\n"


@pytest.mark.parametrize("writer", DM_WRITERS)
def test_ping_reads_only_its_own_market_s_secret(tmp_path, writer):
    """The other writer's secret set, this one's not: no request (the same
    curl stand-in as the other ping tests, which logs every call)."""
    other = next(w for w in DM_WRITERS if w != writer)
    r, calls = _ping(tmp_path, None, writer=writer, extra_env={DEAD_MAN[other]["secret"]: PING_URL})
    assert r.returncode == 0 and "dead-man ping skipped" in r.stdout, r.stdout
    assert calls == "", "no request with another market's secret"
    _url_hidden(r)


@pytest.mark.parametrize("writer", DM_WRITERS)
def test_ping_calls_the_plain_success_url_once(tmp_path, writer):
    r, calls = _ping(tmp_path, PING_URL, writer=writer)
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls.splitlines() == [
        f"-fs -m 10 --retry 2 --retry-max-time 20 -o /dev/null {PING_URL}"], calls
    assert r.stdout == "dead-man ping sent\n"
    _url_hidden(r)


@pytest.mark.parametrize("writer", DM_WRITERS)
def test_ping_failure_never_fails_the_job(tmp_path, writer):
    """A failed step would send the tick-failure email for a receipt that is on
    origin. The step passes and says the ping failed."""
    r, calls = _ping(tmp_path, PING_URL, curl_exit=7, writer=writer)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(calls.splitlines()) == 1
    assert "dead-man ping FAILED (exit 7;" in r.stdout
    _url_hidden(r)


@pytest.mark.parametrize("writer", DM_WRITERS)
def test_ping_is_bounded_and_a_hung_curl_never_fails_the_job(tmp_path, writer):
    """A curl that hangs past the bound is killed by `timeout` (exit 124); the
    step still passes, says so, and prints neither the URL nor curl's text. The
    bound is 30 s in production; the test sets 2 s through the bound variable."""
    import time
    t0 = time.monotonic()
    r, calls = _ping(tmp_path, PING_URL, curl_sleep=30, bound_s="2", writer=writer)
    took = time.monotonic() - t0
    assert r.returncode == 0, r.stdout + r.stderr
    assert took < 15, f"the bound did not stop the hung curl ({took:.1f} s)"
    assert len(calls.splitlines()) == 1
    assert "dead-man ping FAILED (exit 124;" in r.stdout
    _url_hidden(r)


@pytest.mark.parametrize("writer", DM_WRITERS)
def test_ping_bound_defaults_to_30_seconds(writer):
    """Production sets no bound variable: the step's own default is the bound."""
    bound = DEAD_MAN[writer]["bound"]
    run = _step(writer, "Dead-man ping")["run"]
    assert f'timeout "${{{bound}:-30}}" curl ' in run
    _private_workflows()
    code = "\n".join(l for l in (WORKFLOWS / writer).read_text().splitlines()
                     if not l.lstrip().startswith("#"))
    assert code.count(bound) == 1, "nothing in the workflow may set the bound"


@pytest.mark.parametrize("writer", DM_WRITERS)
def test_ping_is_wired_to_the_pushed_receipt_only(writer):
    """The ping step runs only on the commit step's report, reads the URL from
    its market's repository secret, and names no other healthchecks endpoint
    (/start moves the grace period earlier; /fail and /log are not the agreed
    signal). Each secret is read by its own writer only."""
    dm = DEAD_MAN[writer]
    _private_workflows()
    text = (WORKFLOWS / writer).read_text()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    tick = _jobs(code)["tick"]
    assert re.search(rf"(?m)^      - name: Commit & push Data/{dm['slug']} .*\n        id: commit$", tick)
    names = [s["name"] for s in conftest.workflow_steps(text)]
    commit = names.index(f"Commit & push Data/{dm['slug']} (rebase-retry vs the server's pushes)")
    assert names[commit + 1].startswith("Dead-man ping"), "the ping step comes right after the push"
    assert names[commit + 1] == f"Dead-man ping, only after this run pushed the next {dm['word']} day's primary receipt"
    ping = tick.split("      - name: Dead-man ping", 1)[1]
    assert ping.splitlines()[1:6] == [
        "        if: steps.commit.outputs.receipt_pushed == 'true'",
        "        continue-on-error: true",
        "        timeout-minutes: 1",       # pinned: its curl is bounded at 30 s (round 5)
        "        shell: bash",
        "        env:"]
    secret = dm["secret"]
    assert f"          {secret}: ${{{{ secrets.{secret} }}}}" in ping.splitlines()
    assert code.count(f"{secret} }}}}") == 1 and code.count("receipt_pushed") == 2
    for word in ("/start", "/fail", "/log", "hc-ping.com"):
        assert word not in code, f"{writer} must not name {word!r}"
    for other in sorted(PINNED):
        if other != writer:
            assert secret not in (WORKFLOWS / other).read_text(), other



# ---- jp.yml: the refresh before the tick and the tick's bound (register D-44) ----
# Every real start of JP (a rung, a hand start, jp-kicker.yml's dispatch) waits
# in the one `jp-tick` group. A run that waited there was checked out at the
# commit it was created at: without the refresh it would tick on a tree without
# the receipt the run before it committed, commit the day again, and fail on the
# conflict. And a tick that hung would hold the group past the gate.

def _refresh_runner(tmp_path: Path, *, shape: str = "branch", case: str = "moved", market: str = "jp",
                    depth: int = 1) -> tuple[Path, Path, str]:
    """origin, and a runner as actions/checkout leaves it: a shallow clone at the
    commit the run was created at (depth 1, as actions/checkout makes it, by
    default; Codex, ERCOT kicker design round 2: the fixture once asked for
    depth 2), with branch main checked out (a scheduled or dispatched run on
    main) or a detached HEAD. History is seeded first, so the depth is real.
    `market`'s receipts file is the one that moves. Then `case`:
      moved     another run pushed JP's receipt to main since (the usual race);
      diverged  the runner's commit is not part of main at all;
      rewound   main was moved back to the parent of the runner's commit.
    Returns origin, the runner, and main's commit on origin afterwards."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    _git(seed, "config", "user.email", "t@t"); _git(seed, "config", "user.name", "t")
    _git(seed, "checkout", "-q", "-b", "main")
    _write(seed, "Data/es/receipts.jsonl", "es-0\n")
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "older"); _git(seed, "push", "-q", "origin", "main")
    _write(seed, f"Data/{market}/receipts.jsonl", f"{market}-1\n")
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "seed"); _git(seed, "push", "-q", "origin", "main")
    if case == "rewound":
        _write(seed, "Data/es/receipts.jsonl", "es-1\n")
        _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "later"); _git(seed, "push", "-q", "origin", "main")
    runner = tmp_path / "runner"
    subprocess.run(["git", "clone", "-q", "--depth", str(depth), "-b", "main", f"file://{origin}", str(runner)],
                   check=True, capture_output=True)
    assert _git(runner, "rev-list", "--count", "HEAD") == str(depth)
    if shape == "detached":
        _git(runner, "checkout", "-q", "--detach")
    if case == "diverged":
        _git(runner, "config", "user.email", "t@t"); _git(runner, "config", "user.name", "t")
        _write(runner, "Data/es/receipts.jsonl", "elsewhere\n")
        _git(runner, "add", "-A"); _git(runner, "commit", "-qm", "not on main")
    if case == "rewound":
        _git(seed, "push", "-q", "--force", "origin", "HEAD~1:main")
    else:
        _write(seed, f"Data/{market}/receipts.jsonl", f"{market}-1\n{market}-2\n")
        _git(seed, "commit", "-qam", f"data: {market} tick"); _git(seed, "push", "-q", "origin", "main")
    return origin, runner, _git(origin, "rev-parse", "main")


REFRESHING = ["jp.yml", "ercot.yml"]          # the writers whose tick job refreshes to main first


def _run_refresh(runner: Path, path: str | None = None, writer: str = "jp.yml") -> subprocess.CompletedProcess:
    """The step as Actions runs it, with its retry sleep made instant; the
    script itself is not altered."""
    step = _step(writer, "Refresh to main")
    env = dict(os.environ, PATH=path) if path else None
    return subprocess.run([*conftest.github_shell(step), "sleep() { :; }\n" + step["run"]],
                          cwd=runner, capture_output=True, text=True, env=env)


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("shape", ["branch", "detached"])
@pytest.mark.parametrize("writer", REFRESHING)
def test_a_writer_ticks_on_main_as_it_is_when_the_job_starts(tmp_path, writer, shape, depth):
    """A run queued behind the writer that published the day's primary: after
    the refresh its tree holds that receipt line exactly once, so the tick,
    idempotent by (target, strategy, version) (tests/test_loop.py::
    test_tick_idempotent_one_receipt_per_target), adds no second one. Other
    legitimate changes (a settlement of earlier days) are still the tick's."""
    market = WRITER_WORKFLOWS[writer]
    origin, runner, tip = _refresh_runner(tmp_path, shape=shape, market=market, depth=depth)
    created_at = _git(runner, "rev-parse", "HEAD")
    assert (runner / f"Data/{market}/receipts.jsonl").read_text() == f"{market}-1\n"
    r = _run_refresh(runner, writer=writer)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _git(runner, "rev-parse", "HEAD") == tip
    lines = (runner / f"Data/{market}/receipts.jsonl").read_text().splitlines()
    assert lines == [f"{market}-1", f"{market}-2"] and lines.count(f"{market}-2") == 1, \
        "the tick must see the receipt the run before it pushed, once"
    assert f"tick tree: main at {tip} (the run was created at {created_at})" in r.stdout
    assert _git(runner, "status", "--porcelain") == ""


def test_a_queued_ercot_writer_refreshes_and_its_tick_adds_no_second_receipt(tmp_path):
    """Review round 1 (Codex LOW 5): end to end with a VALID receipt. A writer
    run checked out before its predecessor pushed the next Chicago day's
    PRIMARY (a dispatch queued behind a rung, or the reverse) refreshes, then
    ticks: the tick finds the receipt already committed and adds no second
    line for that target and strategy."""
    from datetime import date, datetime, timedelta
    import talea.loop as loop
    day = date(2026, 12, 7)
    hist = {f"{(day - timedelta(days=i)).isoformat()}T{h:02d}": 30.0 + i + (-20 if h in (3, 4) else 25 if h in (18, 19) else 0)
            for i in range(35) for h in range(24)}
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    _git(seed, "config", "user.email", "t@t"); _git(seed, "config", "user.name", "t")
    _git(seed, "checkout", "-q", "-b", "main")
    _write(seed, "Data/es/receipts.jsonl", "es-0\n")
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "older"); _git(seed, "push", "-q", "origin", "main")
    def market(repo):
        return loop.Market.make("ercot", "America/Chicago", fetch=None, deadline_hour=10, currency="USD",
                                root=repo / "Data")
    loop.save_prices(hist, market(seed).prices_path)
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "prices"); _git(seed, "push", "-q", "origin", "main")
    runner = tmp_path / "runner"
    subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", "main", f"file://{origin}", str(runner)],
                   check=True, capture_output=True)
    at = datetime(2026, 12, 7, 4, 1, tzinfo=market(seed).tz)               # the 04:00 CT push's dispatch
    first = loop.tick(market=market(seed), fetch=lambda a, b: hist, now_fn=lambda: at)
    primary = [r for r in first["committed"] if r["strategy"] == "battery-2h2h-persistence"]
    assert primary and primary[0]["target"] == "2026-12-08"
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "data: ercot tick"); _git(seed, "push", "-q", "origin", "main")
    assert not market(runner).receipts_path.exists()                       # checked out before the push
    r = _run_refresh(runner, writer="ercot.yml")
    assert r.returncode == 0, r.stdout + r.stderr
    later = at + timedelta(minutes=20)
    second = loop.tick(market=market(runner), fetch=lambda a, b: hist, now_fn=lambda: later)
    assert second["committed"] == [], second
    lines = [json.loads(l) for l in market(runner).receipts_path.read_text().splitlines()]
    keys = [(x["target"], x["strategy"], x["strategy_version"]) for x in lines]
    assert len(keys) == len(set(keys)) and ("2026-12-08", "battery-2h2h-persistence", "1") in keys


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("case", ["diverged", "rewound"])
@pytest.mark.parametrize("shape", ["branch", "detached"])
@pytest.mark.parametrize("writer", REFRESHING)
def test_a_writer_s_refresh_fails_loudly_unless_the_tree_is_main(tmp_path, writer, shape, case, depth):
    """Rewound: main moved back behind this run's commit. A fast-forward merge
    says "Already up to date" there and leaves the old tree (review, round 1);
    the step must see the tree is not main and stop before the tick. From a
    depth-one checkout the parent is not in the runner's history, so the
    merge itself refuses (no fast-forward): it stops before the tick too."""
    market = WRITER_WORKFLOWS[writer]
    origin, runner, tip = _refresh_runner(tmp_path, shape=shape, case=case, market=market, depth=depth)
    before = _git(runner, "rev-parse", "HEAD")
    r = _run_refresh(runner, writer=writer)
    assert r.returncode != 0, r.stdout + r.stderr
    assert _git(runner, "rev-parse", "HEAD") == before
    assert "tick tree:" not in r.stdout
    if case == "rewound" and depth == 2:
        assert f"REFRESH FAILED: the tree is at {before} but main is at {tip}" in r.stdout, r.stdout


def _flaky_git(tmp_path: Path, fail_fetches: int) -> str:
    """A PATH whose `git` fails its first `fail_fetches` fetches, then is git."""
    real = shutil.which("git")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    count = tmp_path / "fetches"
    count.write_text("0")
    (bin_dir / "git").write_text(
        "#!/bin/bash\n"
        f'if [ "$1" = fetch ]; then n=$(( $(cat "{count}") + 1 )); echo $n > "{count}"; '
        f'if [ $n -le {fail_fetches} ]; then echo "fatal: unable to access (test)" >&2; exit 128; fi; fi\n'
        f'exec "{real}" "$@"\n')
    (bin_dir / "git").chmod(0o755)
    return f"{bin_dir}{os.pathsep}{os.environ['PATH']}"


@pytest.mark.parametrize("fails, ok", [(1, True), (2, True), (3, False)])
@pytest.mark.parametrize("writer", REFRESHING)
def test_a_writer_s_refresh_tries_the_fetch_three_times(tmp_path, writer, fails, ok):
    origin, runner, tip = _refresh_runner(tmp_path, market=WRITER_WORKFLOWS[writer])
    before = _git(runner, "rev-parse", "HEAD")
    r = _run_refresh(runner, path=_flaky_git(tmp_path, fails), writer=writer)
    assert (tmp_path / "fetches").read_text().strip() == str(min(fails + 1, 3))
    if ok:
        assert r.returncode == 0, r.stdout + r.stderr
        assert _git(runner, "rev-parse", "HEAD") == tip
        assert r.stdout.count("fetch of main failed") == fails
    else:
        assert r.returncode != 0
        assert "REFRESH FAILED: main could not be fetched" in r.stdout
        assert _git(runner, "rev-parse", "HEAD") == before and "tick tree:" not in r.stdout


@pytest.mark.parametrize("writer", REFRESHING)
def test_a_writer_s_refresh_comes_after_the_checkout_and_before_the_tick(writer):
    _private_workflows()
    text = (WORKFLOWS / writer).read_text()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    tick = _jobs(code)["tick"]
    order = [ln.strip() for ln in tick.splitlines() if re.match(r"^      - (name|uses|run):", ln)]
    i = order.index("- uses: actions/checkout@v4")
    assert order[i + 1] == "- name: Refresh to main as it is now, before the tick", order
    word = f"{WRITER_WORKFLOWS[writer].upper()} tick"
    assert [n for n, ln in enumerate(order) if word in ln][0] > i + 1
    assert code.count("Refresh to main") == 1, "only the tick job refreshes; the key probe never ticks"


def test_the_two_writers_refresh_with_the_same_script():
    """One step, two copies: the script must stay identical so they cannot drift."""
    assert _step("jp.yml", "Refresh to main") == _step("ercot.yml", "Refresh to main")


def test_every_writer_refreshes():
    assert sorted(REFRESHING) == sorted(WRITER_WORKFLOWS)


PING = "Dead-man ping, only after this run pushed the next JP day's primary receipt"
ERCOT_PING = "Dead-man ping, only after this run pushed the next ERCOT day's primary receipt"
# Each writer's tick job, step by step: (the step's label as conftest.job_bounds
# reads it, its own bound). Bound to the step, so a bound moved to another step
# fails as surely as a changed one.
WRITER_BOUNDS = {
    "jp.yml": {
        "job": range(15, 21),           # ruled 15 to 20 minutes (register D-44)
        "steps": [
            ("Drill (manual run only), fails before the tick", 1),
            ("actions/checkout@v4", 2),
            ("Refresh to main as it is now, before the tick", 2),
            ("astral-sh/setup-uv@v5", 1),
            ("uv sync --no-dev", 2),
            ("JP tick (fetch + settle + commit into Data/jp)", 5),
            ("Commit & push Data/jp (rebase-retry vs the server's pushes)", 4),
            (PING, 1),
        ],
        "ping": PING,
    },
    "ercot.yml": {
        "job": range(22, 23),           # exactly 22 (T-51's 20, amended by the ERCOT kicker's design: the refresh)
        "steps": [
            ("Drill (manual run only), fails before the tick", 1),
            ("actions/checkout@v4", 2),
            ("Refresh to main as it is now, before the tick", 2),
            ("astral-sh/setup-uv@v5", 1),
            ("uv sync --no-dev", 2),
            ("ERCOT tick (fetch + settle + commit into Data/ercot)", 7),
            ("Commit & push Data/ercot (rebase-retry vs the server's pushes)", 4),
            (ERCOT_PING, 1),
        ],
        "ping": ERCOT_PING,
    },
}


def _check_bounds(text: str, writer: str) -> None:
    """A writer's tick job, as PARSED: a whole-number job bound within its
    ruled range, a whole-number bound on every step, exactly the agreed list,
    each bound on its own step, and the steps' sum at most the job's minus 2;
    `continue-on-error` nowhere in the file but on the writer's dead-man
    ping, where it is True; and the notify job's 3 minutes and the key
    probe's 5."""
    want = WRITER_BOUNDS[writer]
    job_raw, steps = conftest.job_bounds(text, "tick")
    job = conftest.plain_int(job_raw)
    assert job in want["job"], job
    got = [(label, conftest.plain_int(b)) for label, b in steps]
    assert got == want["steps"], steps
    bounds = [b for _, b in got]
    assert sum(bounds) <= job - 2, (job, bounds)
    wf = conftest.load_workflow(text)
    for other, minutes in (("notify", 3), ("key-probe", 5)):
        assert conftest.plain_int(wf["jobs"][other].get("timeout-minutes")) == minutes, other
    ping = [n for n, st in enumerate(wf["jobs"]["tick"]["steps"]) if st.get("name") == want["ping"]]
    assert len(ping) == 1, "the dead-man ping step is gone or doubled"
    assert conftest.key_paths(wf, "continue-on-error") == [f"/jobs/tick/steps[{ping[0]}]/continue-on-error"]
    flag = wf["jobs"]["tick"]["steps"][ping[0]]["continue-on-error"]
    assert isinstance(flag, conftest.Scalar) and flag.style is None and flag == "true", repr(flag)


def _writer_text(writer: str) -> str:
    _private_workflows()
    return (WORKFLOWS / writer).read_text()


@pytest.mark.parametrize("writer", sorted(WRITER_BOUNDS))
def test_every_writer_tick_step_has_its_own_bound_inside_the_job_s(writer):
    """Round 5 of D-44 (measured on hosted Actions): a job cut by its
    JOB-level bound ends `cancelled` without the run being cancelled, so
    `notify` does not run and nothing is emailed; a step cut by its own bound
    ends the job as `failure`, and `notify` emails. So every step of each
    writer's tick job has its own bound inside the job's (jp.yml since D-44,
    ercot.yml since T-51). Read from the parsed file, so no layout, quoting or
    escaping can show the test something GitHub would not run. The one step
    allowed to fail without failing the job is each writer's dead-man ping."""
    _check_bounds(_writer_text(writer), writer)


def test_the_bounds_table_covers_every_writer():
    assert sorted(WRITER_BOUNDS) == sorted(WRITER_WORKFLOWS)


SETUP_UV = "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: 1\n"
JOB_BOUND = "    timeout-minutes: 20\n    # THE PUSH CREDENTIAL"
PING_FLAG = "        continue-on-error: true\n"
NOTIFY = "  notify:\n    needs: tick\n"
NOTIFY_BOUND = "    if: failure() || cancelled()\n    runs-on: ubuntu-latest\n    timeout-minutes: 3\n"
PROBE_BOUND = "    environment: writers\n    timeout-minutes: 5\n"
CHECKOUT_BOUND = "          ssh-key: ${{ secrets.WRITERS_DEPLOY_KEY }}\n        timeout-minutes: 2\n"

_BOTH = [
    # an unbounded extra step, appended to the tick job's steps
    (SETUP_UV, SETUP_UV + "      - name: unbounded\n        run: sleep 9999\n"),
    # a step's bound swallowed by a quoted multi-line name (rounds 7 and 8)
    (SETUP_UV, '      - uses: astral-sh/setup-uv@v5\n        name: "Set up uv\n        timeout-minutes: 1\n        "\n'),
    # the JOB's bound swallowed by a quoted multi-line job name (round 8)
    (JOB_BOUND, '    name: "tick\n    timeout-minutes: 20\n    "\n    # THE PUSH CREDENTIAL'),
    # an escaped key that IS continue-on-error to YAML (round 8)
    (SETUP_UV, SETUP_UV + '        "continue\\x2don-error": true\n'),
    # a plain second continue-on-error, spelled the YAML 1.1 way
    (SETUP_UV, SETUP_UV + "        continue-on-error: yes\n"),
    # a duplicate `steps:` (PyYAML would keep the last one silently)
    (JOB_BOUND, "    timeout-minutes: 20\n    steps: []\n    # THE PUSH CREDENTIAL"),
    # bounds that are not plain decimals to Actions (round 9: judged by their text)
    (SETUP_UV, "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: 010\n"),
    (SETUP_UV, '      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: "1"\n'),
    (SETUP_UV, "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: ${{ 1 }}\n"),
    (SETUP_UV, "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: 0b1\n"),     # 1 to PyYAML
    (SETUP_UV, "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: 1_\n"),      # 1 to PyYAML
    (SETUP_UV, '      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: !!int "1"\n'),
    (SETUP_UV, "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: !!str 1\n"),   # round 10
    (SETUP_UV, "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: ! 1\n"),
    (SETUP_UV, "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: true\n"),
    (SETUP_UV, "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: 1.0\n"),
    # setup-uv's bound moved onto the checkout: the sum is unchanged, the binding is not
    (SETUP_UV + "      - run: uv sync --no-dev          # prod tick — no test deps needed\n        timeout-minutes: 2\n",
     "      - uses: astral-sh/setup-uv@v5\n        timeout-minutes: 2\n"
     "      - run: uv sync --no-dev          # prod tick — no test deps needed\n        timeout-minutes: 1\n"),
    # the job's bound: 024 (20 to PyYAML, 24 to Actions), over the range, under it
    (JOB_BOUND, "    timeout-minutes: 024\n    # THE PUSH CREDENTIAL"),
    (JOB_BOUND, "    timeout-minutes: 21\n    # THE PUSH CREDENTIAL"),
    (JOB_BOUND, "    timeout-minutes: 14\n    # THE PUSH CREDENTIAL"),
    # a FALSE continue-on-error on another step: the key's presence is what is refused
    (SETUP_UV, SETUP_UV + "        continue-on-error: false\n"),
    # a continue-on-error outside the tick job: the search covers the whole file
    (NOTIFY, NOTIFY.replace("    needs: tick\n", "    needs: tick\n    continue-on-error: false\n")),
    # the ping's flag: `yes` is a string to Actions; quoted, it is a string too
    (PING_FLAG, "        continue-on-error: yes\n"),
    (PING_FLAG, '        continue-on-error: "true"\n'),
    (PING_FLAG, "        continue-on-error: !!str true\n"),                               # round 10
    # the ping's flag dropped: its own failure would then fail the job and email
    (PING_FLAG, ""),
    # JP's margin (18 > 17); for ERCOT also off its exact 20
    (JOB_BOUND, "    timeout-minutes: 19\n    # THE PUSH CREDENTIAL"),
    # the notify job's and the key probe's own bounds
    (NOTIFY_BOUND, NOTIFY_BOUND.replace("timeout-minutes: 3", "timeout-minutes: 30")),
    (NOTIFY_BOUND, NOTIFY_BOUND.replace("    timeout-minutes: 3\n", "")),
    (PROBE_BOUND, PROBE_BOUND.replace("timeout-minutes: 5", "timeout-minutes: 50")),
    # the checkout's bound dropped
    (CHECKOUT_BOUND, CHECKOUT_BOUND.replace("        timeout-minutes: 2\n", "")),
]
_ONLY = {
    "jp.yml": [
        # JP's tick at ERCOT's 7 minutes: the sum 20 is over 20 - 2
        ("        timeout-minutes: 5\n        shell: bash\n        run: uv run --no-dev python -m talea tick --market jp",
         "        timeout-minutes: 7\n        shell: bash\n        run: uv run --no-dev python -m talea tick --market jp"),
    ],
    "ercot.yml": [
        # 20 > 21 - 2: ERCOT's margin (and off its exact 22); and its old 20
        (JOB_BOUND, "    timeout-minutes: 21\n    # THE PUSH CREDENTIAL"),
        (JOB_BOUND, "    timeout-minutes: 20\n    steps: []\n    # THE PUSH CREDENTIAL"),
        # the refresh's bound raised past the sum (21 > 22 - 2), or dropped
        ("      - name: Refresh to main as it is now, before the tick\n        timeout-minutes: 2\n",
         "      - name: Refresh to main as it is now, before the tick\n        timeout-minutes: 3\n"),
        ("      - name: Refresh to main as it is now, before the tick\n        timeout-minutes: 2\n",
         "      - name: Refresh to main as it is now, before the tick\n"),
        # the tick's 7 minutes back to JP's 5
        ("        timeout-minutes: 7\n", "        timeout-minutes: 5\n"),
        # a continue-on-error on ERCOT's tick, which has no ping to excuse one
        ("        timeout-minutes: 7\n", "        timeout-minutes: 7\n        continue-on-error: true\n"),
    ],
}
JOB_BOUNDS = {"jp.yml": 20, "ercot.yml": 22}     # each writer's own job bound, as its file has it


def _for(writer: str, old: str, new: str) -> tuple[str, str]:
    """A disguise written against JP's job bound (20), moved onto the writer's
    own: ERCOT's job is 22 since the refresh joined its steps."""
    if old == JOB_BOUND and JOB_BOUNDS[writer] != 20:
        own = f"    timeout-minutes: {JOB_BOUNDS[writer]}\n"
        return own + "    # THE PUSH CREDENTIAL", new.replace("    timeout-minutes: 20\n", own)
    return old, new


DISGUISES = [(w, *_for(w, old, new)) for w in sorted(WRITER_BOUNDS) for old, new in _BOTH + _ONLY[w]]


@pytest.mark.parametrize("writer, old, new", DISGUISES)
def test_each_disguise_of_a_writer_s_bounds_fails_the_check(writer, old, new):
    """The regressions agreed in D-44's round 8, each made on each writer's
    real file, plus each writer's own (T-51)."""
    text = _writer_text(writer)
    assert text.count(old) == 1, (writer, old)
    with pytest.raises(AssertionError):
        _check_bounds(text.replace(old, new), writer)


def test_the_loader_refuses_duplicate_keys_anywhere():
    with pytest.raises(AssertionError, match="duplicate key 'a'"):
        conftest.load_workflow("jobs: {}\nx:\n  a: 1\n  a: 2\n")
    assert conftest.load_workflow("jobs:\n  t: {steps: [{run: x}]}\n")["jobs"]["t"]["steps"] == [{"run": "x"}]


def test_the_loader_constructs_nothing_and_refuses_every_tag(tmp_path):
    """Round 9: the node graph is read, never constructed, so no YAML 1.1
    coercion reaches a check, and no tag can run code (a FullLoader or an
    unsafe loader would; this one is refused before anything is built)."""
    wf = conftest.load_workflow("on: push\njobs:\n  t:\n    a: yes\n    b: 024\n    c: '1'\n")
    assert list(wf) == ["on", "jobs"]                         # `on` stays the word, not True
    t = wf["jobs"]["t"]
    assert (t["a"], t["a"].style, t["b"], t["c"], t["c"].style) == ("yes", None, "024", "1", "'")
    marker = tmp_path / "ran"
    for bad in ('jobs: {}\nx: !!int "1"\n',
                f'jobs: {{}}\nx: !!python/object/apply:os.system ["touch {marker}"]\n',
                "jobs: {}\nx: !custom 1\n",
                "jobs: {}\nx: !!str 1\n",                   # round 10: the same node as a plain 1
                "jobs: {}\nx: ! 1\n",
                "jobs: {}\nx: !!map {a: 1}\n",
                "jobs: {}\nx: !!seq [1]\n",
                "jobs: !!map {}\n",
                "%TAG !e! tag:example.com,2000:\n---\njobs: {}\nx: !e!int 1\n"):
        with pytest.raises(AssertionError, match="explicit tag"):
            conftest.load_workflow(bad)
    assert not marker.exists()
    with pytest.raises(AssertionError, match="merge key"):
        conftest.load_workflow("jobs: {}\nbase: &b {a: 1}\nx:\n  <<: *b\n")


@pytest.mark.parametrize("text, ok", [("1", True), ("20", True), ("010", False), ("0", False), ("0b1", False),
                                      ("1_", False), ("1.0", False), ("true", False), ("", False), ("-1", False)])
def test_plain_int_takes_plain_decimals_only(text, ok):
    if ok:
        assert conftest.plain_int(conftest.Scalar(text, None)) == int(text)
    else:
        with pytest.raises(AssertionError):
            conftest.plain_int(conftest.Scalar(text, None))
    with pytest.raises(AssertionError):
        conftest.plain_int(conftest.Scalar("1", '"'))           # quoted is never plain
    with pytest.raises(AssertionError):
        conftest.plain_int(1)                                    # a constructed int is not a node's text


# ---- no server commit may carry a marker that stops GitHub starting workflows ----
# jp-kicker.yml (register D-44) is started by the server's own push. GitHub
# starts no push workflow for a push whose commit message holds one of these
# markers, so one in the server's message would silently switch the kicker off,
# and ci and the provenance check with it.
SKIP_MARKER = re.compile(r"\[(skip ci|ci skip|no ci|skip actions|actions skip)\]"
                         r"|skip-checks\s*:\s*true", re.IGNORECASE)


def test_the_skip_marker_pattern_catches_every_spelling():
    for msg in ("data: tick 2026-12-04 [skip ci]", "[CI SKIP] x", "x [no ci]", "[skip actions]",
                "[Actions Skip]", "data: tick\n\nskip-checks: true", "skip-checks:true"):
        assert SKIP_MARKER.search(msg), msg
    for msg in ("data: tick 2026-12-04", "data: jp tick 2026-12-04", "skip ci", "[skip]"):
        assert not SKIP_MARKER.search(msg), msg


def test_the_servers_tick_commit_carries_no_skip_marker(tmp_path, monkeypatch, capsys):
    """git_backup's real message, subject and body, as it reaches origin."""
    origin, server, _ = _diverged(tmp_path)
    _write(server, "Data/es/receipts.jsonl", "es-1\nes-2\n")
    monkeypatch.setattr(cli, "REPO", server)
    cli.git_backup("2026-12-04")
    assert "backup: pushed" in capsys.readouterr().out
    msg = _git(origin, "log", "-1", "--format=%B", "main")
    assert msg.startswith("data: tick 2026-12-04"), msg
    assert not SKIP_MARKER.search(msg), msg


# Every file outside the workflows that commits to the private repository's
# main from the server: the tick's backup (src/talea/__main__.py, which
# scripts/server_tick.sh runs) and the weekly maintenance. Each must still hold
# its commit, so the list cannot go stale quietly; a new committer is added here.
COMMITTERS = ("src/talea/__main__.py", "scripts/weekly_maintenance.sh")


def test_no_code_that_commits_names_a_skip_marker():
    """Code lines only: a comment that explains the marker is not a message."""
    bad = {}
    for rel in COMMITTERS:
        text = (ROOT / rel).read_text()
        assert "git commit" in text or 'run("commit"' in text, f"{rel} no longer commits"
        code = [l for l in text.splitlines() if not l.lstrip().startswith("#")]
        bad.update({rel: m.group(0) for l in code if (m := SKIP_MARKER.search(l))})
    assert not bad, bad


def test_no_workflow_names_a_skip_marker():
    bad = {p.name: m.group(0) for p in _private_workflows() if (m := SKIP_MARKER.search(p.read_text()))}
    assert not bad, bad

def _workflow_files(root: Path = ROOT) -> list[Path]:
    """Every entry of .github/workflows/, and ONE RULE for all of them: each is
    a regular file, judged WITHOUT following links, and neither `.github` nor
    `.github/workflows` is itself a link. Anything else fails here, by name: a
    link (to a file or to nothing), a folder, anything that is not a regular
    file.

    Why: a link is followed by everything that reads a file. A workflow replaced
    by a link to a copy of its own bytes would keep its name, its hash and its
    behaviour tests, while git holds a link at the workflow's path and GitHub no
    longer finds the workflow there. And a sub-folder would hold files this
    table never sees."""
    for folder in (root / ".github", root / ".github" / "workflows"):
        assert stat.S_ISDIR(os.lstat(folder).st_mode), (
            f"{folder.relative_to(root)} is not a real folder (a link?). The workflows "
            f"are pinned as files in the repository, never through a link")
    folder = root / ".github" / "workflows"
    kinds = {name: os.lstat(folder / name).st_mode for name in sorted(os.listdir(folder))}
    odd = [f"{name} ({'a link' if stat.S_ISLNK(mode) else 'a folder' if stat.S_ISDIR(mode) else 'not a regular file'})"
           for name, mode in kinds.items() if not stat.S_ISREG(mode)]
    assert not odd, (
        f".github/workflows/ holds something that is not a regular file: {', '.join(odd)}. "
        f"Every entry must be a workflow file itself: no link, no sub-folder")
    return [folder / name for name in kinds]


def _on_disk(root: Path = ROOT) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in _workflow_files(root)}


# --- the runners' write-gap line (register T-41) ---------------------------
# The write-gap check (T1) reads the gap from the commit that carried a receipt.
# The server's Data commit has carried it since 2026-11-16; a runner's commit
# carries it from the tick's own line, kept by the tick step, in the server's
# format. These run the commit step as Actions does, with RUNNER_TEMP set.

def _write_gap_check():
    import importlib.util
    spec = importlib.util.spec_from_file_location("check_deadline_margins",
                                                  Path(__file__).resolve().parents[1] / "scripts" / "check_deadline_margins.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _tick_line(slug: str, gap_ns: int | None, capsys) -> str:
    """The tick's own line, from the tick's own code (talea.__main__)."""
    capsys.readouterr()
    receipts = Path("/nonexistent/receipts.jsonl")
    orig = cli.last_write_gap
    try:
        cli.last_write_gap = lambda _p: gap_ns
        cli._gap_line(slug, receipts, {"committed": 1})
    finally:
        cli.last_write_gap = orig
    return capsys.readouterr().out


def _run_commit_step_with(workflow: str, runner: Path, temp: Path | None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "RUNNER_TEMP"}
    if temp is not None:
        env["RUNNER_TEMP"] = str(temp)
    step = _step(workflow, "Commit & push")
    return subprocess.run([*conftest.github_shell(step), "sleep() { :; }\n" + step["run"]],
                          cwd=runner, capture_output=True, text=True, env=env)


def _origin_body(tmp_path: Path, origin: Path) -> tuple[str, str]:
    check = tmp_path / f"body{len(list(tmp_path.glob('body*')))}"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(check)], check=True, capture_output=True)
    return _git(check, "log", "-1", "--format=%s"), _git(check, "log", "-1", "--format=%b")


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
@pytest.mark.parametrize("gap_ns, expected", [(3_000_000, 13), (95_000_000, 105), (None, "not measured"),
                                               (-20_000_000, "not measured")])
def test_a_runners_receipt_commit_carries_the_ticks_write_gap_in_the_servers_format(
        tmp_path, capsys, workflow, gap_ns, expected):
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False)
    temp = tmp_path / "temp"
    temp.mkdir()
    (temp / "tick.log").write_text(f"[esios-paper:{slug}] other output\n" + _tick_line(slug, gap_ns, capsys))
    r = _run_commit_step_with(workflow, runner, temp)
    assert r.returncode == 0, r.stdout + r.stderr
    subject, body = _origin_body(tmp_path, origin)
    assert re.fullmatch(rf"data: {slug} tick \d{{4}}-\d{{2}}-\d{{2}}", subject)      # the subject is unchanged
    assert body.startswith("Write gap, last receipt per file (assumes the file clock lags ≤10 ms and the clock "
                           "did not step; register T-35): " + slug + " "), body
    assert _write_gap_check().gap_ms(body, slug) == expected                         # what T1 reads


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
@pytest.mark.parametrize("temp_kind", ["no RUNNER_TEMP", "no tick.log", "a tick.log without the line"])
def test_without_the_ticks_line_a_receipt_commit_says_not_measured(tmp_path, workflow, temp_kind):
    """Then the write-gap check reports T1 CANNOT JUDGE (detector health),
    never a silent pass; the push itself is unaffected."""
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False)
    temp = None if temp_kind == "no RUNNER_TEMP" else tmp_path / "temp"
    if temp is not None:
        temp.mkdir()
        if temp_kind != "no tick.log":
            (temp / "tick.log").write_text(f"[esios-paper:{slug}] write gap: not measured (ValueError)\n")
    r = _run_commit_step_with(workflow, runner, temp)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _delivered(tmp_path, origin, slug, r, runner)
    _, body = _origin_body(tmp_path, origin)
    assert body == f"Write gap, last receipt per file (register T-35): {slug} not measured (no line from the tick)"
    assert _write_gap_check().gap_ms(body, slug) == "not measured"


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_a_runners_commit_without_a_receipt_carries_no_write_gap(tmp_path, capsys, workflow):
    """A pass that only settles and stamps writes no receipt: no gap is
    claimed, even when an earlier line is in the log."""
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False, output=SETTLES_ONLY)
    temp = tmp_path / "temp"
    temp.mkdir()
    (temp / "tick.log").write_text(_tick_line(slug, 3_000_000, capsys))
    r = _run_commit_step_with(workflow, runner, temp)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _origin_body(tmp_path, origin)[1] == ""


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_the_tick_step_keeps_its_output_for_the_commit_step(workflow):
    slug = WRITER_WORKFLOWS[workflow]
    step = _step(workflow, f"{slug.upper()} tick")
    assert step["run"] == (f'uv run --no-dev python -m talea tick --market {slug} '
                           '| { tee "$RUNNER_TEMP/tick.log" || true; cat >/dev/null; }')


def _stand_in(tmp_path: Path, exit_code: int, temp: Path | None = None, *, lines: int = 1,
              tee_quits: bool = False) -> dict:
    """PATH with a `uv` that prints `lines` lines (with the shell's own printf,
    so a broken pipe kills it as SIGPIPE would kill the tick) and exits
    `exit_code`; with `tee_quits`, a `tee` that exits at once without reading.
    RUNNER_TEMP is `temp` (default: tmp_path)."""
    bin_ = tmp_path / ("bin-quits" if tee_quits else "bin")
    bin_.mkdir(exist_ok=True)
    (bin_ / "uv").write_text("#!/bin/sh\ni=0\n"
                             f"while [ $i -lt {lines} ]; do printf '%s\\n' 'tick output'; i=$((i+1)); done\n"
                             f"exit {exit_code}\n")
    (bin_ / "uv").chmod(0o755)
    if tee_quits:
        (bin_ / "tee").write_text("#!/bin/sh\nexit 1\n")
        (bin_ / "tee").chmod(0o755)
    return {"PATH": f"{bin_}:/usr/bin:/bin", "RUNNER_TEMP": str(temp or tmp_path)}


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_a_failed_tick_fails_its_step_under_the_shell_github_uses(tmp_path, workflow):
    """Found by the PO before review (register T-41): with no `shell:` GitHub
    runs `bash -e {0}`, without pipefail, so `tick | tee` took tee's status and
    a failed tick passed: no failure email, and the commit step ran. Run as
    GitHub runs it, the step must fail when the tick fails, and pass, keeping
    the output, when it succeeds."""
    slug = WRITER_WORKFLOWS[workflow]
    step = _step(workflow, f"{slug.upper()} tick")
    r = subprocess.run([*conftest.github_shell(step), step["run"]], capture_output=True, text=True,
                       env=_stand_in(tmp_path, 1))
    assert r.returncode != 0, "a failed tick must fail the step"
    r = subprocess.run([*conftest.github_shell(step), step["run"]], capture_output=True, text=True,
                       env=_stand_in(tmp_path, 0))
    assert r.returncode == 0 and (tmp_path / "tick.log").read_text() == "tick output\n"
    # the class: under GitHub's default shell the same pipe passes a failed tick
    r = subprocess.run([*conftest.GITHUB_BASH[None], step["run"]], capture_output=True, text=True,
                       env=_stand_in(tmp_path, 1))
    assert r.returncode == 0


PIPE = re.compile(r"(?<!\|)\|(?!\|)\s+[A-Za-z_./${(]")    # `a | b`, `a | { b; }`; never `||` nor a case's "x"|"y"


def _jobs(text: str) -> dict[str, str]:
    """Each job's own text, by its name (two-space keys under `jobs:`)."""
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"(?m)^  ([A-Za-z_][\w-]*):\n", body)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_each_writer_pushes_with_the_writers_environments_deploy_key(workflow):
    """Register D-35 (8), E6: the tick job names the main-only `writers`
    environment and checks out with its deploy key; nothing else in the file
    names either (the notify job needs no key and no environment)."""
    _private_workflows()
    text = (WORKFLOWS / workflow).read_text()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    jobs = _jobs(code)
    assert sorted(jobs) == ["key-probe", "notify", "tick"]
    checkout = ("      - uses: actions/checkout@v4\n        with:\n"
                "          ssh-key: ${{ secrets.WRITERS_DEPLOY_KEY }}\n")
    for name in ("tick", "key-probe"):
        assert re.search(r"(?m)^    environment: writers$", jobs[name]), f"the {name} job must name the writers environment"
        assert checkout in jobs[name], f"the {name} job checks out with the key"
    assert "environment" not in jobs["notify"] and "WRITERS_DEPLOY_KEY" not in jobs["notify"]
    assert code.count("secrets.WRITERS_DEPLOY_KEY") == 3, "the key is read in the two checkouts and the probe's fingerprint step only"


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_the_key_probe_only_dry_runs_a_push_and_never_ticks(workflow):
    """E6 round 2: a manual run with `key_probe` ticked runs the key-probe job
    alone. It dry-runs a push to a branch over SSH with the key and stops; the
    tick job is skipped, so nothing is fetched, settled or committed."""
    _private_workflows()
    code = "\n".join(l for l in (WORKFLOWS / workflow).read_text().splitlines() if not l.lstrip().startswith("#"))
    jobs = _jobs(code)
    probe = jobs["key-probe"]
    assert re.search(r"(?m)^    if: inputs\.key_probe == true$", probe)
    assert re.search(r"(?m)^    if: \$\{\{ !inputs\.key_probe \}\}$", jobs["tick"]), "the tick never runs on a key probe"
    assert "permissions:\n      contents: read" in probe
    assert "git push --dry-run origin HEAD:refs/heads/key-probe" in probe
    for word in ("uv ", "talea tick", "git commit", "git add", "HEAD:main"):
        assert word not in probe, f"the key probe must not {word!r}"
    assert "key_probe:\n        description:" in code and "type: boolean\n        default: false" in code


def _probe_script(workflow: str) -> str:
    return _step(workflow, "Key probe")["run"]


def _test_key(tmp_path: Path) -> tuple[str, str]:
    """A throwaway ed25519 key made here: (private key text, its SHA256 fingerprint)."""
    key = tmp_path / "k"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(key)], check=True)
    fp = subprocess.run(["ssh-keygen", "-lf", str(key) + ".pub"], capture_output=True, text=True,
                        check=True).stdout.split()[1]
    return key.read_text(), fp


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
@pytest.mark.parametrize("case", ["ok", "refused", "no ssh address", "empty key", "not a key"])
def test_the_key_probe_says_ok_only_when_an_ssh_push_dry_run_passes(tmp_path, workflow, case):
    """The probe's own script, run as GitHub runs it, with `git push` replaced
    by a stand-in on PATH. OK only when the key's fingerprint can be derived,
    origin's push address is SSH AND the dry run passes. The OK line names the
    fingerprint (round 3: the merger compares it with actions-writers'), and
    no line of the private key ever reaches the output; the key file is gone."""
    runner = tmp_path / "runner"
    runner.mkdir()
    _git(runner, "init", "-q", "-b", "main")
    _git(runner, "remote", "add", "origin",
         "https://example.test/owner/repo.git" if case == "no ssh address" else SSH_ADDRESS)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_git = shutil.which("git")
    (bin_dir / "git").write_text(f'#!/bin/sh\nif [ "$1" = push ]; then echo "push $*" >> "{tmp_path}/pushes"; '
                                 f'exit {0 if case != "refused" else 128}; fi\nexec "{real_git}" "$@"\n')
    (bin_dir / "git").chmod(0o755)
    private, fp = _test_key(tmp_path)
    key = {"empty key": "", "not a key": "not a private key\n"}.get(case, private)
    temp = tmp_path / "runner-temp"
    temp.mkdir()
    step = _step(workflow, "Key probe")
    r = subprocess.run([*conftest.github_shell(step), step["run"]], cwd=runner, capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "KEY": key,
                            "RUNNER_TEMP": str(temp)})
    pushes = (tmp_path / "pushes").read_text() if (tmp_path / "pushes").exists() else ""
    out = r.stdout + r.stderr
    body = [l for l in private.splitlines() if l and not l.startswith("-----")]
    assert body and not any(l in out for l in body), "no line of the private key may reach the log"
    assert not any(part in out for l in body for part in (l[:20], l[-20:])), "nor any part of one"
    assert list(temp.iterdir()) == [], "the key file is removed"
    if case == "ok":
        assert r.returncode == 0 and "KEY PROBE OK" in r.stdout, out
        assert f"key fingerprint: {fp}" in r.stdout and f"deploy key, {fp}, may push" in r.stdout
        assert pushes == "push push --dry-run origin HEAD:refs/heads/key-probe\n"
    else:
        assert r.returncode != 0 and "KEY PROBE FAILED" in r.stdout and "KEY PROBE OK" not in r.stdout, out
        assert pushes == ("push push --dry-run origin HEAD:refs/heads/key-probe\n" if case == "refused" else "")


KEY_LINE = "push credential: deploy key (the writers environment's WRITERS_DEPLOY_KEY)"
TOKEN_LINE = "push credential: GITHUB_TOKEN, NOT the deploy key: WRITERS_DEPLOY_KEY was empty here"
SSH_ADDRESS = "git@github.com:example/repo.git"          # synthetic: tests/ is mirrored


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
@pytest.mark.parametrize("url, pushurl, says", [
    (SSH_ADDRESS, None, KEY_LINE),
    ("https://example.test/owner/repo.git", None, TOKEN_LINE),
    ("https://example.test/owner/repo.git", SSH_ADDRESS, KEY_LINE),     # the PUSH address decides
    (SSH_ADDRESS, "https://example.test/owner/repo.git", TOKEN_LINE),
])
def test_the_commit_step_names_the_credential_of_its_push_address(tmp_path, workflow, url, pushurl, says):
    """E6: each run's log says which credential its push uses, read from the
    PUSH address (`git remote get-url --push origin`), so a fall-back to the
    token is seen before stage 1 is on. Said even when there is nothing to
    commit."""
    slug = WRITER_WORKFLOWS[workflow]
    runner = tmp_path / "runner"
    runner.mkdir()
    _git(runner, "init", "-q", "-b", "main")
    _write(runner, f"Data/{slug}/prices.json", "[]\n")
    _git(runner, "add", "-A")
    _git(runner, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qm", "seed")
    _git(runner, "remote", "add", "origin", url)
    if pushurl:
        _git(runner, "remote", "set-url", "--push", "origin", pushurl)
    r = _run_commit_step(workflow, runner)
    assert r.returncode == 0, r.stdout + r.stderr
    first, second = r.stdout.splitlines()[:2]
    assert first.startswith(says), r.stdout
    assert second == f"no {slug.upper()} changes"


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_on_a_real_push_the_line_is_printed_and_the_receipts_land(tmp_path, workflow):
    """An actual push path, with a push address that differs from the fetch
    address (the same local origin, spelled as a file:// URL): the line is the
    TOKEN line, because neither is the deploy key's SSH address, and the run's
    receipts reach origin."""
    slug = WRITER_WORKFLOWS[workflow]
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False)
    _git(runner, "remote", "set-url", "--push", "origin", origin.as_uri())
    assert _git(runner, "remote", "get-url", "--push", "origin") != _git(runner, "remote", "get-url", "origin")
    r = _run_commit_step(workflow, runner)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines()[0].startswith(TOKEN_LINE), r.stdout
    assert _delivered(tmp_path, origin, slug, r, runner)


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_a_failing_tee_never_stops_a_good_tick_and_its_receipts_still_go(tmp_path, workflow):
    """Ruled in review (round 1): the gap telemetry must never stop a writer.
    With pipefail, a tee that cannot write its log (here RUNNER_TEMP does not
    exist) would fail a good tick's step, skip the commit step, and lose the
    receipts. The step's status is the tick's alone, and the commit step then
    pushes everything, its body saying "not measured"."""
    slug = WRITER_WORKFLOWS[workflow]
    step = _step(workflow, f"{slug.upper()} tick")
    gone = tmp_path / "no-such-folder"
    r = subprocess.run([*conftest.github_shell(step), step["run"]], capture_output=True, text=True,
                       env=_stand_in(tmp_path, 0, gone))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "tick output" in r.stdout                                  # the log still reaches the job's output
    r = subprocess.run([*conftest.github_shell(step), step["run"]], capture_output=True, text=True,
                       env=_stand_in(tmp_path, 3, gone))
    assert r.returncode == 3, "a failed tick fails the step with the tick's own status"
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False)
    c = _run_commit_step_with(workflow, runner, gone)                  # the next step runs, and delivers
    assert c.returncode == 0, c.stdout + c.stderr
    assert _delivered(tmp_path, origin, slug, c, runner)
    assert _origin_body(tmp_path, origin)[1].endswith(f"{slug} not measured (no line from the tick)")


@pytest.mark.parametrize("workflow", sorted(WRITER_WORKFLOWS))
def test_a_tee_that_exits_at_once_never_kills_the_tick(tmp_path, workflow):
    """Round 2 (Codex): a tee killed, or with its own output broken, leaves the
    pipe without a reader; a tick still writing then dies of SIGPIPE and the
    step fails, the same harm. The reader after tee keeps draining. The tick
    here writes far more than a pipe holds, after tee has already gone."""
    slug = WRITER_WORKFLOWS[workflow]
    step = _step(workflow, f"{slug.upper()} tick")
    env = _stand_in(tmp_path, 0, lines=20000, tee_quits=True)
    r = subprocess.run([*conftest.github_shell(step), step["run"]], capture_output=True, text=True, env=env,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    r = subprocess.run([*conftest.github_shell(step), step["run"]], capture_output=True, text=True,
                       env=_stand_in(tmp_path, 3, lines=20000, tee_quits=True), timeout=60)
    assert r.returncode == 3, "a failed tick fails the step with the tick's own status, tee gone or not"
    # the shape this replaces: without the reader, the good tick dies of SIGPIPE
    old = step["run"].replace(" cat >/dev/null;", "")
    r = subprocess.run([*conftest.github_shell(step), old], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode != 0
    origin, runner = _runner(tmp_path, slug, server_changes_lock=False)
    c = _run_commit_step_with(workflow, runner, tmp_path)              # no tick.log: tee never wrote it
    assert c.returncode == 0, c.stdout + c.stderr
    assert _delivered(tmp_path, origin, slug, c, runner)
    assert _origin_body(tmp_path, origin)[1].endswith(f"{slug} not measured (no line from the tick)")


def _pipes_without_pipefail(text: str) -> list[str]:
    """The steps of a workflow whose script holds a pipe while GitHub runs it
    without pipefail (no `shell: bash`, no `set -o pipefail` first)."""
    bad = []
    for s in conftest.workflow_steps(text):
        script = "\n".join(l for l in (s["run"] or "").splitlines() if not l.lstrip().startswith("#"))
        if PIPE.search(script) and s["shell"] != "bash" and not re.match(
                r"\s*set -(e?o pipefail|o pipefail)", script):
            bad.append(s["name"] or script.splitlines()[0][:40])
    return bad


def test_every_step_with_a_pipe_runs_with_pipefail():
    """Register T-41 (the PO, before review): a pipe in a step GitHub runs as
    `bash -e {0}` hides the failure of every command but the last."""
    _private_workflows()
    bad = {name: got for name in sorted(PINNED)
           if (got := _pipes_without_pipefail((WORKFLOWS / name).read_text()))}
    assert not bad, bad
    # the guard bites on the shape that shipped in the first heads of that pull request
    assert _pipes_without_pipefail("jobs:\n  t:\n    steps:\n      - name: tick\n"
                                   "        run: uv run x | tee log\n") == ["tick"]
    assert not _pipes_without_pipefail("jobs:\n  t:\n    steps:\n      - name: ok\n        shell: bash\n"
                                       "        run: uv run x | tee log\n")
    assert not _pipes_without_pipefail("jobs:\n  t:\n    steps:\n      - name: ok\n        run: |\n"
                                       "          set -o pipefail\n          a | b\n")
    assert not _pipes_without_pipefail("jobs:\n  t:\n    steps:\n      - name: no pipe\n"
                                       "        run: a || true\n")
    assert _pipes_without_pipefail("jobs:\n  t:\n    steps:\n      - name: group\n"
                                   "        run: a | { tee log || true; }\n") == ["group"]


# `pull_request_target` runs MAIN's workflow in main's context (GITHUB_REF is
# main) for a pull request's event, so a main-only environment would let such a
# job read its secrets (register D-35 (8), E6: the writers' deploy key lives in
# the main-only `writers` environment). No workflow may use it, in any form: a
# key, a list item, a quoted name. Comments are not read.
PR_TARGET = re.compile(r"""(?<![\w-])["']?pull_request_target["']?(?![\w-])""")


def _pull_request_target_lines(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines()
            if not l.lstrip().startswith("#") and PR_TARGET.search(l.split(" #", 1)[0])]


def test_no_workflow_uses_pull_request_target():
    _private_workflows()
    files = sorted(WORKFLOWS.glob("*.y*ml"))
    assert files, "no workflow files were found"
    bad = {p.name: got for p in files if (got := _pull_request_target_lines(p.read_text()))}
    assert not bad, f"pull_request_target is refused in every workflow (D-35 (8), E6): {bad}"
    # the guard bites on each way of writing the trigger, and not on a comment
    for shape in ("on:\n  pull_request_target:\n", "on: [push, pull_request_target]\n",
                  "on: pull_request_target\n", "on:\n  - 'pull_request_target'\n",
                  'on: ["pull_request_target"]\n', "on:\n  pull_request_target: {types: [opened]}\n"):
        assert _pull_request_target_lines(shape), shape
    for harmless in ("# pull_request_target is refused here\n", "on:\n  pull_request:  # not pull_request_target\n",
                     "on:\n  pull_request:\n"):
        assert not _pull_request_target_lines(harmless), harmless


def test_every_workflow_file_is_exactly_as_pinned():
    """The whole text guard for the workflows. Three earlier versions tried to
    say in words what a writer workflow may contain (a list of forbidden
    pushes; then the commit step word for word with git allowed nowhere else),
    and each time a reader walked around it: an action that pushes, a step that
    deletes the proofs before the commit step, `if: false`, `continue-on-error`,
    a working directory, an environment variable that redefines git. Reading
    the text loses to the next thing nobody thought of. So nothing is read:
    every file in the folder is pinned by its bytes."""
    _private_workflows()
    _assert_folder_and_git_as_pinned(ROOT)


def _assert_folder_and_git_as_pinned(root: Path) -> None:
    """Both halves, in this order: what the folder shows, then what git records."""
    _assert_as_pinned(_on_disk(root))
    _assert_recorded_as_pinned(root)


def _git_plain(root: Path, *args: str, own_settings_only: bool = False) -> str:
    """git in `root`, with nothing inherited that could point it at another
    repository or index (a hook's GIT_DIR, GIT_INDEX_FILE and the like). For a
    repository a test builds, `own_settings_only` also shuts out this machine's
    and this user's git settings, so that a filter or line-ending rule set
    there cannot change what the test stages."""
    _need_git()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if own_settings_only:
        env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, env=env)
    assert r.returncode == 0, f"git {' '.join(args)}: {r.stderr.strip()}"
    return r.stdout


def _git_made_up(root: Path, *args: str) -> str:
    """git in a repository a test builds. EVERY call that builds or changes
    one goes through here: this machine's and this user's git settings (a
    filter, a line-ending rule, an attributes file) are shut out, so that what
    a test stages is what the test wrote."""
    return _git_plain(root, *args, own_settings_only=True)


_KINDS = {"100644": "a regular file", "100755": "an executable file", "120000": "a link",
          "160000": "a commit of another repository in place of a folder (a gitlink)"}


def _recorded(root: Path) -> dict[str, tuple[str, str]]:
    """What git records under .github in the index of the repository at
    `root`: path -> (mode, blob id). Not what the folder shows."""
    entries: dict[str, tuple[str, str]] = {}
    for item in _git_plain(root, "ls-files", "-s", "-z", "--", ".github").split("\0"):
        if item:
            meta, path = item.split("\t", 1)
            mode, blob, stage = meta.split()
            assert stage == "0", f"{path} is in the middle of a merge (stage {stage})"
            entries[path] = (mode, blob)
    return entries


def _assert_recorded_as_pinned(root: Path) -> None:
    """ONE RULE for what git records: at each workflow path of the table a
    regular file (mode 100644) holding exactly the bytes of the working file
    whose sha256 the table pins, and nothing else recorded under .github.

    The mode catches a link (120000) and a gitlink (160000) whatever the folder
    looks like: `.github` recorded as another repository's commit shows the
    same five files in an initialised checkout while this repository holds no
    workflow at all. The blob comparison (`git hash-object --no-filters` of the
    working file) catches recorded bytes that differ from the file's: a clean
    or smudge filter, a line-ending conversion, an assume-unchanged or
    skip-worktree flag."""
    _need_git()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    top = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True, env=env)
    assert top.returncode == 0 and Path(top.stdout.strip()).resolve() == root.resolve(), (
        f"{root} is not the top of a git repository ({top.stderr.strip() or top.stdout.strip()}), so "
        f"what git records under .github cannot be read. That is a FAILURE, not a skip: the "
        f"suite of the private repository always runs in a checkout, and a check that skips "
        f"when it cannot look has gone blind")
    recorded = _recorded(root)
    expected = {f".github/workflows/{name}" for name in PINNED}
    named = lambda paths: [f"{q} ({_KINDS.get(recorded[q][0], 'mode ' + recorded[q][0])})" for q in sorted(paths)]
    extra, missing = set(recorded) - expected, expected - set(recorded)
    assert not extra and not missing, (
        f"what git records under .github is not the table's five workflows. Recorded and not "
        f"in the table: {named(extra)}. In the table and not recorded: {sorted(missing)}. "
        f"Every workflow is a reserved file, and nothing else may be recorded under .github "
        f"without changing this rule and the table")
    wrong_kind = [q for q in sorted(recorded) if recorded[q][0] != "100644"]
    assert not wrong_kind, (
        f"git does not record a regular file at: {named(wrong_kind)}. GitHub runs what git "
        f"records, not what the folder shows")
    differs = [q for q in sorted(recorded)
               if recorded[q][1] != _git_plain(root, "hash-object", "--no-filters", "--", q).strip()]
    assert not differs, (
        f"git records other bytes than the working file holds at: {differs}. The table pins "
        f"the file's bytes; what is committed must be those bytes (a filter, a line-ending "
        f"conversion or an unchanged-flag stands between them)")


def _assert_as_pinned(here: dict[str, str]) -> None:
    added, gone = sorted(set(here) - set(PINNED)), sorted(set(PINNED) - set(here))
    assert not added and not gone, (
        f".github/workflows/ no longer holds the files in the table. New: {added}. "
        f"Missing: {gone}. Every workflow is a reserved file: if this is intended, "
        f"add or remove its line in PINNED in this same pull request (saying whether "
        f"it is a writer), and say in the pull request what changed and why")
    changed = sorted(name for name, digest in here.items() if digest != PINNED[name]["sha256"])
    assert not changed, (
        f"changed: {changed}. " + " ".join(
            f"{name} is now sha256 {here[name]}." for name in changed)
        + " Every workflow is a reserved file: if the change is intended, update its "
          "line in PINNED in this same pull request, and say in the pull request what "
          "changed and why")


@pytest.fixture
def copied(tmp_path, tmp_path_factory, monkeypatch) -> Path:
    """A copy of this repository's .github folder, links kept as links, for the
    cases that must not be staged in the real one.

    Every test that uses it ALSO runs with a made-up home whose git settings
    are hostile: a clean filter applied to every .yml through a global
    attributes file, and line-ending conversion. A git that reads those
    settings stages other bytes than the files hold. So a repository a test
    builds from this copy only behaves as the test says if every call that
    builds or changes it shuts this machine's settings out (`_git_made_up`)."""
    _private_workflows()
    shutil.copytree(ROOT / ".github", tmp_path / ".github", symlinks=True)
    hostile = tmp_path_factory.mktemp("home-with-hostile-git-settings")
    (hostile / "attributes").write_text("*.yml filter=mangle\n")
    (hostile / ".gitconfig").write_text(
        f'[core]\n\tattributesFile = {hostile}/attributes\n\tautocrlf = true\n'
        '[filter "mangle"]\n\tclean = tr a-z A-Z\n')
    monkeypatch.setenv("HOME", str(hostile))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return tmp_path


def test_a_copy_of_the_folder_reads_exactly_as_the_folder_does(copied):
    """So that the four cases below fail for what was done to the copy and for
    nothing else."""
    assert _on_disk(copied) == _on_disk()
    _assert_as_pinned(_on_disk(copied))


@pytest.mark.parametrize("name", sorted(PINNED))
def test_one_byte_changed_in_a_workflow_fails_and_names_it(copied, name):
    workflow = copied / ".github" / "workflows" / name
    workflow.write_bytes(workflow.read_bytes() + b"\n")
    with pytest.raises(AssertionError, match=rf"changed: \['{re.escape(name)}'\]"):
        _assert_as_pinned(_on_disk(copied))


def test_a_file_added_to_or_removed_from_the_folder_fails_and_names_it(copied):
    folder = copied / ".github" / "workflows"
    (folder / "sixth.yml").write_text("on: push\n")
    with pytest.raises(AssertionError, match=r"New: \['sixth\.yml'\]\. Missing: \[\]"):
        _assert_as_pinned(_on_disk(copied))
    (folder / "sixth.yml").unlink()
    (folder / "liveness.yml").unlink()
    with pytest.raises(AssertionError, match=r"New: \[\]\. Missing: \['liveness\.yml'\]"):
        _assert_as_pinned(_on_disk(copied))


def test_a_workflow_replaced_by_a_link_to_its_own_bytes_fails(copied):
    """Same name, same bytes behind the link, so the same hash: only the rule
    that an entry must be a regular file can see it."""
    workflow = copied / ".github" / "workflows" / "ercot.yml"
    body = copied / ".github" / "ercot-body.yml"
    workflow.rename(body)
    workflow.symlink_to("../ercot-body.yml")
    assert hashlib.sha256(workflow.read_bytes()).hexdigest() == PINNED["ercot.yml"]["sha256"], (
        "the staging is wrong: through the link the bytes must be the pinned ones")
    with pytest.raises(AssertionError, match=r"ercot\.yml \(a link\)"):
        _on_disk(copied)


@pytest.mark.parametrize("linked", [".github/workflows", ".github"])
def test_the_folder_itself_being_a_link_fails(copied, linked):
    """Every file reads the same through the link; the folder is not in the
    repository as a folder any more."""
    real = copied / linked
    moved = copied / "moved-away"
    real.rename(moved)
    real.symlink_to(moved, target_is_directory=True)
    assert sorted(p.name for p in (copied / ".github" / "workflows").iterdir()) == sorted(PINNED), (
        "the staging is wrong: through the link the same five files must be seen")
    with pytest.raises(AssertionError, match=re.escape(linked) + r" is not a real folder"):
        _on_disk(copied)


def test_a_dangling_link_added_to_the_folder_fails(copied):
    """`is_file()` is false for a link to nothing, so a filter on it would never
    see this entry at all."""
    (copied / ".github" / "workflows" / "extra.yml").symlink_to("nowhere.yml")
    with pytest.raises(AssertionError, match=r"extra\.yml \(a link\)"):
        _on_disk(copied)


def test_a_sub_folder_holding_a_workflow_fails(copied):
    sub = copied / ".github" / "workflows" / "sub"
    sub.mkdir()
    shutil.copy(copied / ".github" / "workflows" / "ercot.yml", sub / "extra.yml")
    with pytest.raises(AssertionError, match=r"sub \(a folder\)"):
        _on_disk(copied)


@pytest.fixture
def recorded_copy(copied) -> Path:
    """The copy of .github made into a repository of its own, the five
    workflows added to its index and nothing committed."""
    _git_made_up(copied, "init", "-q")
    _git_made_up(copied, "add", "--", ".github")
    return copied


def test_what_git_records_in_a_plain_repository_is_as_pinned(recorded_copy):
    assert sorted(_recorded(recorded_copy)) == sorted(f".github/workflows/{n}" for n in PINNED)
    assert {mode for mode, _ in _recorded(recorded_copy).values()} == {"100644"}
    _assert_recorded_as_pinned(recorded_copy)


def test_this_machines_git_settings_cannot_change_what_a_test_stages(copied, tmp_path):
    """The made-up home that `copied` sets has hostile git settings. A git that
    reads them stages other bytes than the files hold: shown first, so that the
    settings are known to bite on this machine's git. A repository built the
    way every test here builds one does not read them, and stages the files'
    own bytes."""
    exposed = tmp_path / "exposed"
    shutil.copytree(copied / ".github", exposed / ".github")
    _git_plain(exposed, "init", "-q")                        # reads the hostile settings
    _git_plain(exposed, "add", "--", ".github")
    with pytest.raises(AssertionError, match="records other bytes than the working file holds"):
        _assert_recorded_as_pinned(exposed)
    made_up = tmp_path / "made-up"
    shutil.copytree(copied / ".github", made_up / ".github")
    _git_made_up(made_up, "init", "-q")
    _git_made_up(made_up, "add", "--", ".github")
    _assert_recorded_as_pinned(made_up)


def test_without_the_git_program_the_pin_fails_and_nothing_is_skipped(tmp_path):
    """pytest itself, started on this file with a PATH that holds no git. The
    table test must be reported FAILED (not skipped, as the module-wide skip
    this file used to carry reported it), with the message that says why; and a
    test that needs no git must be reported passed, so that nothing in the file
    is skipped for the lack of git."""
    _private_workflows()
    nothing = tmp_path / "a-path-with-nothing-on-it"
    nothing.mkdir()
    r = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rA",
         f"{Path(__file__).name}::test_every_workflow_file_is_exactly_as_pinned",
         f"{Path(__file__).name}::test_what_counts_as_a_grant_of_write_access"],
        cwd=Path(__file__).parent, capture_output=True, text=True, timeout=300,
        env={"PATH": str(nothing), "HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"})
    out = r.stdout + r.stderr
    assert "FAILED test_git_divergence.py::test_every_workflow_file_is_exactly_as_pinned" in out, out[-3000:]
    assert "git is not installed, or is not on PATH" in out and "It is never skipped" in out, out[-3000:]
    assert re.search(r"\b1 failed, \d+ passed\b", out), out[-1500:]
    assert "skipped" not in out.splitlines()[-1] and "SKIPPED" not in out, out[-1500:]
    assert r.returncode == 1, (r.returncode, out[-1500:])


def test_the_table_test_reads_what_git_records_here(monkeypatch):
    """The cases below call the rule on repositories built for them. This one
    is about the real test on the real repository: if git recorded `.github`
    as a gitlink here, the table test itself must fail. (Without it, the call
    could be deleted from the table test and every case below would still pass.)"""
    _private_workflows()
    monkeypatch.setattr(sys.modules[__name__], "_recorded", lambda root: {".github": ("160000", "1" * 40)})
    with pytest.raises(AssertionError, match=r"Recorded and not in the table: \['\.github \(a commit of"):
        test_every_workflow_file_is_exactly_as_pinned()


def test_without_a_git_repository_the_check_fails_and_never_skips(copied):
    """The folder is right and there is no repository to read: `copied` is a
    plain folder. The check must FAIL. It must not skip: a skip here would let
    the whole second half go unread wherever the repository cannot be found."""
    _assert_as_pinned(_on_disk(copied))
    try:
        _assert_folder_and_git_as_pinned(copied)
    except pytest.skip.Exception:
        # caught on purpose: left alone, a skip raised here would mark THIS test
        # as skipped, and the very thing it guards against would pass unseen
        pytest.fail("with no git repository the check was skipped; it must fail")
    except AssertionError as e:
        assert "is not the top of a git repository" in str(e) and "not a skip" in str(e), str(e)
    else:
        pytest.fail("with no git repository the check passed")
    # a folder INSIDE another repository is not its top either: that repository's
    # index would be read for a path it has nothing under
    _git_made_up(copied, "init", "-q")
    inner = copied / "unpacked"
    shutil.copytree(copied / ".github", inner / ".github")
    with pytest.raises(AssertionError, match="is not the top of a git repository"):
        _assert_recorded_as_pinned(inner)


def test_github_recorded_as_another_repositorys_commit_fails(recorded_copy):
    """The folder still holds the same five files, byte for byte, and every
    test that reads the folder passes. Git records one entry: `.github`, a
    commit of some other repository. This repository then holds no workflow."""
    _git_made_up(recorded_copy, "rm", "-r", "-q", "--cached", "--", ".github")
    _git_made_up(recorded_copy, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},.github")
    _assert_as_pinned(_on_disk(recorded_copy))            # the folder alone sees nothing wrong
    with pytest.raises(AssertionError, match=r"Recorded and not in the table: \['\.github \(a commit of "
                                             r"another repository in place of a folder \(a gitlink\)\)'\]"):
        _assert_recorded_as_pinned(recorded_copy)


def test_a_workflow_recorded_as_a_link_fails(recorded_copy):
    """In the folder ercot.yml is a regular file with the pinned bytes. Git
    records a link at its path."""
    blob = _recorded(recorded_copy)[".github/workflows/ercot.yml"][1]
    _git_made_up(recorded_copy, "update-index", "--cacheinfo", f"120000,{blob},.github/workflows/ercot.yml")
    _assert_as_pinned(_on_disk(recorded_copy))
    with pytest.raises(AssertionError, match=r"does not record a regular file at: "
                                             r"\['\.github/workflows/ercot\.yml \(a link\)'\]"):
        _assert_recorded_as_pinned(recorded_copy)


def test_a_workflow_whose_recorded_bytes_differ_from_the_file_fails(recorded_copy):
    """Other bytes are staged, then the file is put back as it was: the folder
    shows the pinned bytes and git records different ones."""
    workflow = recorded_copy / ".github" / "workflows" / "jp.yml"
    pinned = workflow.read_bytes()
    workflow.write_bytes(pinned + b"# one more line\n")
    _git_made_up(recorded_copy, "add", "--", ".github/workflows/jp.yml")
    staged = _git_plain(recorded_copy, "hash-object", "--no-filters", "--", ".github/workflows/jp.yml").strip()
    assert _recorded(recorded_copy)[".github/workflows/jp.yml"][1] == staged, (
        "git did not record the bytes this test wrote: this machine's git settings got in")
    workflow.write_bytes(pinned)
    _assert_as_pinned(_on_disk(recorded_copy))
    with pytest.raises(AssertionError, match=r"records other bytes than the working file holds at: "
                                             r"\['\.github/workflows/jp\.yml'\]"):
        _assert_recorded_as_pinned(recorded_copy)


def test_a_filter_between_the_file_and_what_git_records_fails(recorded_copy):
    """A clean filter rewrites a file on its way into git. The folder shows the
    pinned bytes; git records the filter's output. The comparison must be with
    the file's own bytes (`--no-filters`): asked the ordinary way, git would
    run the same filter again and report that nothing differs."""
    _git_made_up(recorded_copy, "config", "filter.shout.clean", "tr a-z A-Z")
    (recorded_copy / ".git" / "info").mkdir(exist_ok=True)
    (recorded_copy / ".git" / "info" / "attributes").write_text(".github/workflows/ci.yml filter=shout\n")
    _git_made_up(recorded_copy, "rm", "-q", "--cached", "--", ".github/workflows/ci.yml")
    _git_made_up(recorded_copy, "add", "--", ".github/workflows/ci.yml")
    _assert_as_pinned(_on_disk(recorded_copy))
    with pytest.raises(AssertionError, match=r"records other bytes than the working file holds at: "
                                             r"\['\.github/workflows/ci\.yml'\]"):
        _assert_recorded_as_pinned(recorded_copy)


def test_anything_else_recorded_under_github_fails(recorded_copy):
    """Recorded by git and then removed from the folder, so that no test that
    lists the folder can see it. (An action's own folder, a second workflows
    folder, a settings file: whatever it is, it needs a line in the table.)"""
    extra = recorded_copy / ".github" / "actions" / "push" / "action.yml"
    extra.parent.mkdir(parents=True)
    extra.write_text("runs: {using: composite, steps: []}\n")
    _git_made_up(recorded_copy, "add", "--", ".github/actions/push/action.yml")
    shutil.rmtree(recorded_copy / ".github" / "actions")
    _assert_as_pinned(_on_disk(recorded_copy))
    with pytest.raises(AssertionError, match=r"Recorded and not in the table: "
                                             r"\['\.github/actions/push/action\.yml \(a regular file\)'\]"):
        _assert_recorded_as_pinned(recorded_copy)


def test_a_workflow_in_the_folder_that_git_does_not_record_fails(recorded_copy):
    """The file is there with the pinned bytes; it was never added (or was
    removed from the index). On GitHub it does not exist."""
    _git_made_up(recorded_copy, "rm", "-q", "--cached", "--", ".github/workflows/liveness.yml")
    _assert_as_pinned(_on_disk(recorded_copy))
    with pytest.raises(AssertionError, match=r"In the table and not recorded: "
                                             r"\['\.github/workflows/liveness\.yml'\]"):
        _assert_recorded_as_pinned(recorded_copy)


def _grants_write(text: str) -> bool:
    """Does this workflow give its own token write access to the repository's
    contents? Not a guess at intent from the words of its steps: this is the
    capability GitHub enforces. The repository's default for a workflow's token
    is read (checked 2026-11-13), so the token can write only where a workflow
    says so: `contents: write` under a `permissions:` key at any level, in
    block or one-line form, or `permissions: write-all`, with or without
    quotes around the key or the value and with any space around the colon.

    This is NOT the guard. The table of hashes is the guard; this is a check
    that the table's writers column is consistent with the files. It reads
    text, so it has limits: a grant written in a way it does not know (KNOWN
    MISSES INCLUDE: a YAML alias, `contents: *w`, whose value is written
    elsewhere, and the anchored value it points to; a folded or literal block
    value (`contents: >-` with `write` on the next line); a type tag
    (`contents: !!str write`); an escape inside double quotes
    (`"wr\\u0069te"`)), or a
    workflow that writes with a credential other than its own token (a key or
    a token kept in a secret), would leave a writer unregistered and its
    commit step untested. Any such change still changes the file's hash, and
    so comes before the readers. And it rests on the repository's default
    token permission staying `read`: if that setting became `write`, a file
    that says nothing would be a writer without a line changing.

    It errs the safe way in one case: the words `contents: write` in a comment
    at the end of a line, or in a command, count as a grant. That makes the
    check fail for a file that grants nothing, and a person then looks."""
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    return bool(re.search(r"""\bcontents['"]?\s*:\s*['"]?write\b"""
                          r"""|\bpermissions['"]?\s*:\s*['"]?write-all\b""", code))


def test_the_writers_in_the_table_are_the_workflows_that_may_write():
    """The behaviour tests in this file run for the table's writers and no
    others. So the table must be right about who they are: a workflow that may
    write and is not marked a writer would have no behaviour test at all, and
    one dropped from the list would lose its tests silently. Each writer must
    also have the one commit step those tests run."""
    _private_workflows()
    may_write = sorted(p.name for p in _workflow_files() if _grants_write(p.read_text()))
    assert may_write == sorted(WRITER_WORKFLOWS), (
        f"the workflows whose token may write to the repository are {may_write}; the "
        f"table marks {sorted(WRITER_WORKFLOWS)} as writers. Mark each one in PINNED "
        f"with the market it writes, so the real-git tests cover its commit step")
    assert sorted(WRITER_WORKFLOWS) == ["ercot.yml", "jp.yml"], (
        "the set of writers changed: a new writer needs the operator's go, and the "
        "behaviour tests must be seen to run for it")
    for workflow in WRITER_WORKFLOWS:
        assert _commit_step(workflow).strip()


@pytest.mark.parametrize("text, grants", [
    ("permissions:\n  contents: write\n", True),
    ("jobs:\n  tick:\n    permissions:\n      contents: write\n", True),          # a job's own
    ("permissions: {contents: write}\n", True),
    ("permissions: {issues: write, contents:   write}\n", True),
    ("permissions: write-all\n", True),
    ("permissions:\n  contents: read\n", False),
    ("permissions:\n  actions: read\n  issues: write\n  contents: read\n", False),
    ("on:\n  push:\n    branches: [main]\njobs:\n  test:\n    steps: []\n", False),  # says nothing: read
    ("# permissions:\n#   contents: write\npermissions:\n  contents: read\n", False),
    ("permissions:\n  contents: writeable\n", False),
    # quoted and spaced spellings GitHub reads the same way
    ('permissions:\n  contents: "write"\n', True),
    ("permissions:\n  contents: 'write'\n", True),
    ('permissions:\n  "contents": write\n', True),
    ("permissions:\n  'contents': 'write'\n", True),
    ("permissions:\n  contents : write\n", True),
    ("permissions:\n  contents:write\n", True),      # not a grant to YAML; counted, the safe way
    ('permissions: "write-all"\n', True),
    ("permissions : 'write-all'\n", True),
    ('"permissions": write-all\n', True),
    ("jobs:\n  tick:\n    permissions: write-all\n", True),                     # a job's own
    ('permissions:\n  contents: "writeable"\n', False),
    ('permissions:\n  contents: "read"\n', False),
    # counted though they grant nothing: the check fails and a person looks
    ("permissions:\n  issues: write  # not contents: write\n", True),
    ("steps:\n  - run: echo contents: write\n", True),
    # KNOWN MISSES, stated in _grants_write. Each of these IS a grant to GitHub.
    ("x: &w write\npermissions:\n  contents: *w\n", False),                    # behind an alias
    ("permissions:\n  contents: >-\n    write\n", False),                      # a folded block value
    ("permissions:\n  contents: !!str write\n", False),                        # a type tag
    ('permissions:\n  contents: "wr\\u0069te"\n', False),                      # an escape in quotes
])
def test_what_counts_as_a_grant_of_write_access(text, grants):
    assert _grants_write(text) is grants


def test_actions_writers_never_let_uv_rewrite_the_lock():
    """Measured 2026-11-13 (uv 0.12.7): with pyproject.toml one step ahead of
    uv.lock, a plain `uv sync --no-dev` and a plain `uv run --no-dev` each
    rewrite uv.lock; with UV_FROZEN=1 neither does. A rewritten lock is a dirty
    tracked file, and since the pull no longer stashes, it would cost the
    receipt at every rung of the ladder, not one. The tick has no runtime
    dependencies, so installing from the lock as committed loses nothing."""
    _private_workflows()
    for wf in sorted(WRITER_WORKFLOWS):
        code = "\n".join(_code_lines(WORKFLOWS / wf))
        uv_lines = [l.strip() for l in code.splitlines() if re.search(r"\buv (sync|run)\b", l)]
        assert uv_lines, f"{wf}: no uv command found; this guard reads nothing"
        assert re.search(r'^    env:\n(?:      .*\n)*?      UV_FROZEN: "1"$', code, re.M), (
            f"{wf}: {uv_lines} may rewrite uv.lock on the runner; set "
            f'UV_FROZEN: "1" in the job\'s env')
        assert code.count("UV_FROZEN") == 1, (
            f"{wf}: UV_FROZEN appears somewhere besides the job's env line. A step "
            f"that sets it again (`UV_FROZEN= uv sync`, a step-level env) undoes it")
        assert "--no-frozen" not in code
