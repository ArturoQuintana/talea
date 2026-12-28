"""Every mail login checks who it is talking to (register T-42, then T-61).

smtplib's `starttls()` without a context encrypts but checks neither the
server's certificate nor its name, so the next line would give the alert
account's password to whoever answers. T-42 fixed the writers' email and left
the digest, the publisher's emails and red-main's. This file reads the text of
every sender at once, and of any added later. It cannot see a mail sent with
another tool (curl, a mail command) or a call disguised on purpose. It reads text
line by line: a verified call quoted on its own line inside a docstring counts as
a call, so the scan alone does not prove that a new sender verifies. The five
senders of today each have a behaviour test that does, and that checks the order
too (test_loop, test_publisher_gate, test_red_main_alert,
test_check_deadline_margins, test_writer_failure_email)."""
from __future__ import annotations

import inspect
import re
import smtplib
import ssl
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VERIFIED = "starttls(context=ssl.create_default_context())"
# the line must BE the call: a call quoted in a comment or after other code is not one
CALL = re.compile(r"\s*\w+\." + re.escape(VERIFIED))
# what would undo it, or send without STARTTLS
WEAKER = re.compile(r"_create_unverified_context|_create_stdlib_context|CERT_NONE|CERT_OPTIONAL"
                    r"|check_hostname\s*=\s*False|SMTP_SSL")


# every folder that holds code; one that a public copy lacks is simply not there
FOLDERS = ("src", "scripts", "tools", "team", "mirror", "deploy", ".github")


def _unverified(root: Path) -> list[str]:
    """What in FOLDERS could log in to a mail server without checking it: a line
    whose starttls is not the verified call or that weakens the check, and a file
    that uses smtplib and never makes the verified call. Only a line that is all
    comment is passed over: a # inside a string must not hide what follows it."""
    bad = []
    for top in FOLDERS:
        for path in sorted((root / top).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            name = str(path.relative_to(root))
            lines = [(n, line) for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1)
                     if not line.lstrip().startswith("#")]
            bad += [f"{name}:{n}" for n, line in lines
                    if line.count("starttls") > bool(CALL.match(line)) or WEAKER.search(line)]
            if any("smtplib" in line for _, line in lines) and not any(CALL.match(line) for _, line in lines):
                bad.append(f"{name}: smtplib without the verified starttls")
    return bad


def test_every_smtplib_sender_verifies_the_mail_server():
    assert not (bad := _unverified(ROOT)), (
        f"{bad}: write s.{VERIFIED}, on one line, before the login. Without that context the "
        "mail password goes to a server nobody checked")
    senders = [p for p in (ROOT / "src/talea/__main__.py", ROOT / "scripts/red_main_alert.py")
               if VERIFIED in p.read_text()]
    assert len(senders) == 2, "the scan no longer sees the senders it was written for"


@pytest.mark.parametrize("line, bad", [
    ("s.starttls()", True),
    ("s.starttls(context=ctx)", True),
    ("s.starttls(context=ssl._create_unverified_context())", True),
    ("getattr(s, 'starttls')()", True),
    ("with smtplib.SMTP_SSL('smtp.gmail.com') as s:", True),
    ("ctx.check_hostname = False", True),
    ("tag = '#'; s.starttls()", True),
    (f"s.login(u, p)  # s.{VERIFIED}", True),
    (f"s.{VERIFIED}; t.starttls()", True),
    ("s.starttls(context=ssl.create_default_context())   # verified", False),
    ("# s.starttls() verifies nothing", False),
])
@pytest.mark.parametrize("where", ["src/talea/a.py", "scripts/a.sh", "tools/x/a.py", "team/a.py",
                                   "mirror/a.yml", "deploy/a.service", ".github/workflows/a.yml"])
def test_the_scan_sees_each_way_to_send_unverified(tmp_path, where, line, bad):
    (tmp_path / where).parent.mkdir(parents=True)
    (tmp_path / where).write_text(f"x = 1\n    {line}\nimport smtplib\ns.{VERIFIED}\n")
    assert _unverified(tmp_path) == ([f"{where}:2"] if bad else [])


@pytest.mark.parametrize("where", ["tools/a.py", "team/a.py"])
@pytest.mark.parametrize("rest, bad", [
    ("s.login(u, p)", True),
    (f"# s.{VERIFIED}", True),
    (f"s.login(user, password)  # s.{VERIFIED}", True),
    (f"s.{VERIFIED}", False),
])
def test_a_file_that_uses_smtplib_must_make_the_verified_call(tmp_path, where, rest, bad):
    (tmp_path / where).parent.mkdir(parents=True)
    (tmp_path / where).write_text(f"import smtplib\n{rest}\n")
    assert (f"{where}: smtplib without the verified starttls" in _unverified(tmp_path)) is bad


def test_the_context_we_ask_for_checks_the_certificate_and_the_name():
    context = ssl.create_default_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert "context" in inspect.signature(smtplib.SMTP.starttls).parameters
