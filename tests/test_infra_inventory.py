"""SECRETS.md and INFRA.md must cover the credentials and tools the code uses.

Detector for the infra-continuity audit of 2026-12-01 (docs/incidents.md):
- F2: the writers' deploy key (`WRITERS_DEPLOY_KEY` / `actions-writers`, write
  access to main) and `RED_MAIN_HEARTBEAT_URL` were live, read by workflows,
  and absent from SECRETS.md's inventory, so its rotation and leak runbook did
  not cover them; INFRA.md still counted two deploy keys.
- F3: the "Server rebuilt from scratch" runbook said "Install uv, git, uvx",
  while the mirror publisher refuses to publish without rsync, the tests need
  ssh-keygen, and the append-only check refuses a shallow clone.
"""
from __future__ import annotations

import re
from pathlib import Path

from conftest import private_file

ROOT = Path(__file__).resolve().parents[1]


def _inventory(secrets_md: str) -> str:
    start = secrets_md.index("## Inventory")
    end = secrets_md.index("\n## ", start + 1)
    return secrets_md[start:end]


def _workflow_secrets() -> set[str]:
    names: set[str] = set()
    files = list(private_file(".github/workflows").glob("*.yml"))
    files += list((ROOT / "mirror").rglob("*.yml"))
    for f in files:
        names |= set(re.findall(r"secrets\.([A-Z][A-Z0-9_]*)", f.read_text()))
    names.discard("GITHUB_TOKEN")   # minted by GitHub per run; nothing to rotate
    return names


def test_every_secret_a_workflow_reads_is_in_the_secrets_inventory():
    inv = _inventory(private_file("SECRETS.md").read_text())
    names = _workflow_secrets()
    assert names, "found no secrets in the workflows: the scan is broken"
    missing = sorted(n for n in names if f"`{n}`" not in inv)
    assert not missing, (
        f"workflows read {missing} but SECRETS.md's inventory does not list "
        "them: their rotation and leak runbook covers nothing")


def _live_deploy_key_rows(inv: str) -> list[str]:
    return [l for l in inv.splitlines()
            if l.startswith("| ") and "deploy key" in l.split("|")[1]
            and "REVOKED" not in l.split("|")[1]]


def test_infra_deploy_key_count_matches_the_secrets_inventory():
    inv = _inventory(private_file("SECRETS.md").read_text())
    live = _live_deploy_key_rows(inv)
    infra = private_file("INFRA.md").read_text()
    m = re.search(r"^\| deploy keys \((\d+)\) \|", infra, re.M)
    assert m, "INFRA.md's dependency table must keep its 'deploy keys (N)' row"
    assert int(m.group(1)) == len(live), (
        f"INFRA.md counts {m.group(1)} deploy keys; SECRETS.md lists "
        f"{len(live)} live ones")


# A deploy key named in backticks: "deploy key `<name>`".
_NAMED_DEPLOY_KEY = re.compile(r"deploy key `[^`]+`")


def unnamed_ssh_key_secrets(inv: str, ssh_secrets: set[str]) -> list[str]:
    """The ssh-key secrets whose inventory row does not NAME their deploy key.
    "deploy key" alone is not enough: rotation needs the key's name."""
    bad = []
    for name in sorted(ssh_secrets):
        rows = [l for l in inv.splitlines() if f"`{name}`" in l]
        if not any(_NAMED_DEPLOY_KEY.search(r) for r in rows):
            bad.append(name)
    return bad


def test_every_ssh_key_secret_names_its_deploy_key_in_the_inventory():
    inv = _inventory(private_file("SECRETS.md").read_text())
    ssh_secrets = set()
    for f in private_file(".github/workflows").glob("*.yml"):
        ssh_secrets |= set(re.findall(r"ssh-key:\s*\$\{\{\s*secrets\.([A-Z0-9_]+)",
                                      f.read_text()))
    assert ssh_secrets, "found no ssh-key secret in the workflows: the scan is broken"
    bad = unnamed_ssh_key_secrets(inv, ssh_secrets)
    assert not bad, (
        f"{bad}: a deploy key's private half (ssh-key:), but SECRETS.md does "
        "not name the deploy key beside it (deploy key `<name>`)")


def test_an_inventory_row_saying_deploy_key_without_its_name_is_caught():
    named = ("| GitHub Actions environment secret `K` + its deploy key "
             "`example-key` (write) | x |")
    unnamed = "| GitHub Actions environment secret `K` + its deploy key (write) | x |"
    assert unnamed_ssh_key_secrets(named, {"K"}) == []
    assert unnamed_ssh_key_secrets(unnamed, {"K"}) == ["K"]
    assert unnamed_ssh_key_secrets("| nothing |", {"K"}) == ["K"]


def _rebuild_step_1(infra: str) -> str:
    start = infra.index("**Server rebuilt from scratch**")
    return infra[start:infra.index("\n2. ", start)]


def install_list(step1: str) -> set[str]:
    """The tools of step 1's "Install a, b, c and d" sentence, and only those:
    a tool mentioned elsewhere in the step is not installed by it."""
    m = re.search(r"\bInstall ([^.(]*)", step1)
    if not m:
        return set()
    return {t.strip() for t in re.split(r",|\band\b", m.group(1)) if t.strip()}


def test_rebuild_runbook_names_the_tools_the_publisher_and_tests_need():
    step1 = _rebuild_step_1(private_file("INFRA.md").read_text())
    publisher = (ROOT / "scripts/publish_mirror.sh").read_text()
    required = {"uv", "git"}
    if "rsync" in publisher or "rsync" in (ROOT / "scripts/mirror_tree.sh").read_text():
        required.add("rsync")
    test_files = [*(ROOT / "tests").glob("test_*.py"), *(ROOT / "team").rglob("test_*.py")]
    if any("ssh-keygen" in p.read_text() for p in test_files):
        required.add("openssh-client")
    missing = sorted(required - install_list(step1))
    assert not missing, f"rebuild runbook step 1 does not install {missing}"


def test_a_tool_mentioned_but_not_in_the_install_list_is_caught():
    good = "1. New VPS. Install uv, git, uvx, rsync and openssh-client\n   (`ssh`)."
    dropped = ("1. New VPS. Install uv, git, uvx and openssh-client. rsync is on "
               "the publish path.")
    assert install_list(good) == {"uv", "git", "uvx", "rsync", "openssh-client"}
    assert "rsync" not in install_list(dropped)
    assert install_list("1. New VPS. Python is pinned.") == set()


# Only an explicit prohibition counts: a bare "not" would pass "a shallow clone
# is not a problem".
_PROHIBITION = re.compile(r"\b(never|refuses?|must not|do not|don't)\b|\bno shallow\b", re.I)
_PERMISSIVE = re.compile(r"\b(fine|ok|okay|allowed|acceptable|enough|works|will do)\b", re.I)


def shallow_clone_problems(step1: str) -> list[str]:
    """Why step 1 fails to require a full-history clone, if it does."""
    problems = []
    if not re.search(r"full history", step1, re.I):
        problems.append("no instruction to clone with full history")
    for m in re.finditer(r"--depth", step1):
        if not step1[max(0, m.start() - 7):m.start()].endswith("never `"):
            problems.append("--depth appears other than as never `--depth`")
    for sentence in re.split(r"(?<=[.;:!?])\s+", step1):
        if re.search(r"shallow", sentence, re.I) and (
                _PERMISSIVE.search(sentence) or not _PROHIBITION.search(sentence)):
            problems.append(f"a sentence allows a shallow clone: {sentence.strip()!r}")
    return problems


def test_rebuild_runbook_requires_a_full_history_clone():
    step1 = _rebuild_step_1(private_file("INFRA.md").read_text())
    problems = shallow_clone_problems(step1)
    assert not problems, (
        f"the append-only check refuses a shallow clone; the rebuild runbook "
        f"must require a full-history clone: {problems}")


def test_a_runbook_permitting_a_shallow_clone_is_caught():
    good = ("Clone with full history (never `--depth`): the append-only check "
            "refuses to judge a shallow clone.")
    assert shallow_clone_problems(good) == []
    for bad in (
            "Clone with full history, or a shallow clone if bandwidth is short.",
            "Clone with full history. A shallow clone (`--depth 1`) is fine too.",
            "Clone with full history; a shallow clone is not a problem, it works.",
            "Clone with full history (never `--depth`). A shallow clone is not a problem.",
            "Clone the repository (git clone --depth 1).",
            "Clone with full history; on a slow link use `--depth 1`.",
            "Clone the repository. The append-only check refuses a shallow clone."):
        assert shallow_clone_problems(bad), bad
