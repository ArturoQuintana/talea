"""The hold of the mirror's publisher (register T-66; INFRA.md, AFTER A REFUSAL).
Called by scripts/publish_mirror.sh only: publish_hold.py <folder> <command>
    lock                     one publisher at a time (on fd 9, which the caller keeps)
    look <repo> <base>       may a publish go on? Prints the hold's id
    set <base> <private> <mirror> <render>   a new hold, on disk for good; prints its id
    told <id>                its email went out today
    lift                     the check passed
The hold is set BEFORE the check and lifted only by a pass, so a finding, a timeout, a
signal and a KILL all leave it. Whatever stands at its path (a pipe, a broken link, text
nobody can read) holds. A reviewed change releases it: `<id> repaired` or `<id> nothing to
repair` in team/publish_releases.txt, in the checkout AND on main as fetched. A released
hold is replaced by a new id, never removed first.
Exit: 0 yes; look: 3 released, 4 held, 5 held and told today; else: no.
"""
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

RELEASES = "team/publish_releases.txt"
RELEASE = re.compile(r"([0-9a-f]{16}) (?:repaired|nothing to repair)")


def _sync(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    os.fsync(fd)
    os.close(fd)


def _write(path: Path, text: str) -> None:
    """In one step and on disk for good: the bytes, the name, the folder's own name."""
    new = path.with_name(path.name + ".new")
    with open(new, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(new, path)
    _sync(path.parent)
    _sync(path.parent.parent)


def released(text: str) -> set[str]:
    return {m[1] for m in map(RELEASE.fullmatch, text.splitlines()) if m}


def clean() -> bool:
    """Was the tree built from the commit alone? What git ignores counts where the builder copies it."""
    git = subprocess.run(["git", "--no-optional-locks", "status", "--porcelain", "--ignored", "-z"],
                         capture_output=True)
    return git.returncode == 0 and all(          # what mirror_tree.sh leaves out: caches, and the lock under Data/ only
        line.startswith(b"!! ") and (line.endswith(b"/__pycache__/")
                                     or line.startswith(b"!! Data/") and line.endswith(b"/.tick.lock")
                                     or not line[3:].startswith((b"Data/", b"src/", b"tests/", b"scripts/")))
        for line in git.stdout.split(b"\0")[:-1])


def look(folder: Path, today: str, repo: str, base: str) -> int:
    try:
        os.lstat(folder / "hold")
    except FileNotFoundError:       # no other error: a disk that fails once is no absence
        return 0
    ident = "unreadable"
    try:
        if not (folder / "hold").is_file():
            raise ValueError("not a file")      # to open a pipe would wait for ever
        held = json.loads((folder / "hold").read_text(encoding="utf-8"))
        if re.fullmatch(r"[0-9a-f]{16}", held["id"]):
            ident = held["id"]
        there = subprocess.run(["git", "-C", repo, "show", f"{base}^{{commit}}:{RELEASES}"],
                               capture_output=True, check=True)          # an empty base is no commit
        if ident in released((Path(repo) / RELEASES).read_text()) & released(there.stdout.decode()):
            return 3
    except Exception as exc:        # noqa: BLE001 — what cannot be read releases nothing
        print(f"[mirror] the hold or its release cannot be read ({type(exc).__name__})", file=sys.stderr)
    finally:
        print(ident)
    told = folder / "told"
    try:
        return 5 if told.is_file() and told.read_bytes() == f"{ident} {today}".encode() else 4
    except OSError:                 # not known to be told: it is told again
        return 4


def main(folder: Path, command: str, *args: str) -> int:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if command == "lock":
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    elif command == "look":
        return look(folder, now[:10], *args)
    elif command == "set":
        print(ident := secrets.token_hex(8))
        _write(folder / "hold", json.dumps(dict(zip(("id", "utc", "base", "private", "mirror", "render", "clean"),
                                                    (ident, now, *args, clean())))))
    elif command == "told":
        _write(folder / "told", f"{args[0]} {now[:10]}")
    elif command == "lift":
        os.unlink(folder / "hold")
        _sync(folder)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(Path(sys.argv[1]), *sys.argv[2:]))
    except OSError as exc:
        sys.exit(f"[mirror] the publisher's hold: {sys.argv[2]}: {type(exc).__name__}")
