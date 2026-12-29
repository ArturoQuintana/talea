"""The anchoring-lag measurement (register D-07; red-team WEAK 3a, 2026-10-01).

VERIFY.md's strong check rests on the time of the Bitcoin block a proof ends in.
Nobody had measured how long after the stamp that block is mined, so nobody knew
whether it fell before or after the publication the receipt must predate. These
tests pin the measurement: which receipts a manifest covers, which block anchors
each receipt, the reference instant per market, and that a late anchor which is
not disclosed fails the run, and that a day without a block time is NOT MEASURED,
never clean."""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import re
import signal
import time
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import conftest
import pytest

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "ots_block_lag", ROOT / "scripts" / "ots_block_lag.py")
lag = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lag)

UTC = timezone.utc


def _leb(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _block_item(height: int) -> bytes:
    payload = _leb(height)
    return b"\xf0\x04abcd\xf1\x02ef\x08\x00" + lag.BITCOIN_TAG + _leb(len(payload)) + payload


PENDING = b"\x00" + bytes.fromhex("83dfe30d2ef90c8e") + b"\x05\x04cal."      # a calendar's promise
START = b"\x00OpenTimestamps\x00\x00Proof\x00\xbf\x89\xe2\xe8\x84\xe8\x92\x94\x01\x08" + bytes(range(32))


def _joined(*items: bytes) -> bytes:
    """An .ots file of these branches: a fork before each but the last."""
    return START + b"".join(b"\xff" + i for i in items[:-1]) + items[-1]


def _proof(*heights: int) -> bytes:
    return _joined(*map(_block_item, heights), PENDING)


# --- reading a proof ---

def test_block_heights_are_read_from_the_proof_bytes():
    assert lag.block_heights(_proof(971559, 971544)) == [971544, 971559]
    assert lag.block_heights(_proof()) == [], "a pending proof attests no block"
    inside = b"\xf0" + _leb(len(_block_item(7))) + _block_item(7) + PENDING
    assert lag.block_heights(_joined(inside, _block_item(100))) == [100], "bytes inside another field are no block"
    odd = b"\x00" + bytes.fromhex("83dfe30d2ef90c8e") + b"\x02\xff\xff"
    assert lag.block_heights(_joined(odd, _block_item(100))) == [100], "what a pending attestation says is not checked"


def test_four_branches_open_at_once_are_all_read():
    """A fork inside a branch inside a fork, as an upgraded proof of several calendars has it."""
    tree = _block_item(401)
    for height in (302, 203, 104):
        tree = b"\xff\xf1\x02ef" + tree + _block_item(height)
    assert lag.block_heights(START + tree) == [104, 203, 302, 401]
    with pytest.raises(lag.UNREADABLE):
        lag.block_heights(START + tree[:-len(_block_item(104))])


def test_two_fork_markers_in_a_row_are_no_sound_proof():
    """Codex's case: read as one more branch, both blocks would count."""
    with pytest.raises(lag.UNREADABLE):
        lag.block_heights(START + b"\xff\xff" + _block_item(100) + _block_item(205) + PENDING)


@pytest.mark.parametrize("tail", [b"\x00\x64", b"\x02\x64\x00", b"\x01\xe4\x05", b"\x04\x64"])
def test_an_attestation_whose_length_does_not_fit_is_no_sound_proof(tail):
    """Too short, too long, a height cut by the length, and past the end of the file."""
    with pytest.raises(lag.UNREADABLE):
        lag.block_heights(_joined(PENDING, b"\x00" + lag.BITCOIN_TAG + tail))


def test_an_operation_that_does_not_exist_is_no_sound_proof():
    known = {0x02, 0x03, 0x08, 0x67, 0xf0, 0xf1, 0xf2, 0xf3}
    for op in range(1, 0xff):
        branch = bytes([op]) + (b"\x01x" if op in (0xf0, 0xf1) else b"") + _block_item(100)
        if op in known:
            assert lag.block_heights(_joined(branch, PENDING)) == [100], hex(op)
        else:
            with pytest.raises(lag.UNREADABLE):
                lag.block_heights(_joined(branch, PENDING))


def test_an_attestation_of_an_unknown_kind_adds_no_block():
    other = b"\x00" + bytes(range(1, 9)) + b"\x01\x64"          # a payload that would read as block 100
    assert lag.block_heights(_joined(other)) == []
    assert lag.block_heights(_joined(other, _block_item(205))) == lag.block_heights(_joined(_block_item(205), other)) == [205]


def test_a_fork_inside_a_fork_gives_all_its_blocks():
    inner = b"\x08\xff" + _block_item(3) + b"\x08\xff" + _block_item(2) + _block_item(4)
    assert lag.block_heights(_joined(_block_item(5), inner, _block_item(1))) == [1, 2, 3, 4, 5]


def test_a_height_that_runs_into_the_next_branch_is_no_sound_proof():
    with pytest.raises(lag.UNREADABLE):
        lag.block_heights(_joined(b"\x00" + lag.BITCOIN_TAG + b"\x01\xe4", PENDING))


def test_a_proof_cut_off_anywhere_or_changed_is_no_sound_proof():
    whole = _proof(100, 971559)
    for bad in [whole[:n] for n in range(len(whole))] + [
            whole + b"\x00", whole.replace(b"Proof", b"proof"), whole.replace(b"\x01\x08\x00", b"\x02\x08\x00"),
            whole.replace(b"\x08\x00" + lag.BITCOIN_TAG, b"\x09\x00" + lag.BITCOIN_TAG)]:
        with pytest.raises(lag.UNREADABLE):
            lag.block_heights(bad)


def test_block_heights_agree_with_the_ots_client_on_a_real_proof():
    """`ots info` on this proof printed BitcoinBlockHeaderAttestation heights
    971544, 971545, 971559 and 971585 (checked 2026-11-11). A stamped manifest
    and its upgraded proof are immutable, so the answer cannot drift."""
    proof = ROOT / "Data" / "es" / "ots" / "2026-10-15.txt.ots"
    if not proof.exists():
        return
    assert lag.block_heights(proof.read_bytes()) == [971544, 971545, 971559, 971585]


# --- the reference instant ---

def test_reference_instants_follow_each_market_and_its_clock_changes():
    ref = lag.reference_instant
    assert ref("es", "2026-10-11") == datetime(2026, 10, 10, 11, 15, tzinfo=UTC)   # CEST
    assert ref("es", "2026-11-03") == datetime(2026, 11, 2, 12, 15, tzinfo=UTC)    # CET
    assert ref("de", "2026-10-11") == datetime(2026, 10, 10, 10, 40, tzinfo=UTC)
    assert ref("ercot", "2026-11-03") == datetime(2026, 11, 2, 19, 30, tzinfo=UTC)  # CST
    # GB is not an auction: the first price for T is the first half hour of T.
    assert ref("gb", "2026-09-01") == datetime(2026, 8, 31, 23, 0, tzinfo=UTC)     # BST
    assert ref("gb", "2026-11-03") == datetime(2026, 11, 3, 0, 0, tzinfo=UTC)


# --- which block anchors which receipt ---

def _receipt(target: str, committed: str, strategy: str = "p") -> str:
    return json.dumps({"target": target, "strategy": strategy,
                       "committed_at": committed}) + "\n"


def _market(tmp_path: Path, lines: list[str], manifests: dict[str, tuple[int, tuple]],
            slug: str = "es") -> Path:
    """manifests: name -> (receipt lines covered, attested heights or () = pending;
    None instead of the tuple = written but never stamped)."""
    d = tmp_path / slug
    (d / "ots").mkdir(parents=True)
    (d / "receipts.jsonl").write_text("".join(lines))
    for name, (covered, heights) in manifests.items():
        digest = hashlib.sha256("".join(lines[:covered]).encode()).hexdigest()
        (d / "ots" / name).write_text(
            f"esios-paper audit manifest x\nsha256(receipts.jsonl)={digest}\n"
            "sha256(ledger.jsonl)=absent\n")
        if heights is not None:
            (d / "ots" / f"{name}.ots").write_bytes(_proof(*heights))
    return d


LINES = [_receipt("2026-10-11", "2026-10-10T09:00:30+00:00", "p"),
         _receipt("2026-10-11", "2026-10-10T09:00:31+00:00", "c"),
         _receipt("2026-10-12", "2026-10-11T09:00:30+00:00", "p"),
         _receipt("2026-10-13", "2026-10-12T09:00:30+00:00", "p")]
BLOCKS = {100: datetime(2026, 10, 10, 9, 20, tzinfo=UTC),     # 115 min before 11:15Z
          205: datetime(2026, 10, 11, 10, 45, tzinfo=UTC),    # 30 min before
          210: datetime(2026, 10, 11, 12, 0, tzinfo=UTC),
          300: datetime(2026, 10, 12, 9, 5, tzinfo=UTC)}


def _at(blocks):
    return lambda height: blocks[height]


def _read(d: Path, slug: str = "es") -> lag.Market:
    proofs, unread = lag.read_proofs(d / "ots")
    assert unread == []
    return lag.read_market(d, slug, proofs)


def test_each_receipt_is_anchored_by_the_earliest_block_that_covers_it(tmp_path):
    d = _market(tmp_path, LINES, {
        "2026-10-10.txt": (2, (100,)),
        "2026-10-11.txt": (3, (210, 205)),        # two calendars: the earlier block counts
        "2026-10-11-2.txt": (3, None),            # written, never stamped: ignored
        "2026-10-12.txt": (4, ()),                # still pending
        "2026-10-12-2.txt": (3, (300,)),          # later block, covers lines 1-3 only
    })
    m = lag.measure(_read(d), _at(BLOCKS))
    rows = m.rows
    assert [(r.target, r.height) for r in rows] == [("2026-10-11", 100), ("2026-10-12", 205)]
    assert m.unanchored == 1 and m.pending == 1, "the 10-13 receipt has no Bitcoin anchor yet"
    assert m.pre_stamping == 0 and str(m.first_stamp) == "2026-10-10"
    assert rows[0].lag_min == pytest.approx(19.5) and rows[0].margin_min == pytest.approx(115)
    assert rows[1].margin_min == pytest.approx(30)
    s = lag.summarise(rows)
    assert (s["targets"], s["late"], s["under_1h"], s["tightest"]) == (2, 0, 1, 30)
    assert lag.late(rows) == [] and lag.undisclosed("es", rows) == []


def test_a_target_day_is_judged_on_its_last_anchored_receipt(tmp_path):
    """Two receipts for one target, anchored by different blocks: the day is
    only as good as the later one."""
    d = _market(tmp_path, LINES[:2], {"2026-10-10.txt": (1, (100,)), "2026-10-10-2.txt": (2, (210,))})
    rows = lag.measure(_read(d), _at(BLOCKS)).rows
    assert [(r.target, r.height) for r in rows] == [("2026-10-11", 210)]
    assert lag.late(rows) == rows, "block 12:00Z on 10-11 is after 11:15Z on 10-10"


@pytest.mark.parametrize("stamped", [True, False])
@pytest.mark.parametrize("text, sound", [
    ("sha256(receipts.jsonl)=" + "0" * 64 + "\n", False), ("no hash line here\n", False), ("", False),
    ("sha256(receipts.jsonl)=\nsha256(ledger.jsonl)=absent\n", False),
    ("x\nsha256(receipts.jsonl)=absent\n", True),        # written before the market's first receipt
    ("sha256(receipts.jsonl)=" + hashlib.sha256(b"").hexdigest() + "\n", True)])      # or with an empty file there
def test_a_manifest_must_match_the_receipts_unless_there_were_none(tmp_path, text, sound, stamped):
    d = _market(tmp_path, LINES[:1], {"2026-10-10.txt": (1, (100,))})
    (d / "ots" / "2026-10-11.txt").write_text(text)
    if stamped:
        (d / "ots" / "2026-10-11.txt.ots").write_bytes(_proof(1))
    if sound:
        assert _read(d).earliest == {1: 100}
    else:
        with pytest.raises(lag.UNREADABLE):
            _read(d)


def test_a_time_in_another_zone_is_read_as_utc(tmp_path):
    d = _market(tmp_path, [_receipt("2026-10-11", "2026-10-10T11:00:30+02:00")], {"2026-10-10.txt": (1, (100,))})
    assert _read(d).receipts[0][1].isoformat() == "2026-10-10T09:00:30+00:00"


def test_receipts_committed_before_stamping_began_are_counted_apart(tmp_path):
    """ES committed receipts from 2026-07-30 but its first manifest is dated
    2026-08-08: the earlier receipts are covered only by that manifest, whose
    block is days after their prices published. That tier is disclosed and
    cannot be repaired; it must be counted, not reported as nine late anchors —
    and not hidden either."""
    lines = [_receipt("2026-10-09", "2026-10-08T09:00:30+00:00"),      # before any manifest
             _receipt("2026-10-10", "2026-10-09T09:00:30+00:00"),
             _receipt("2026-10-11", "2026-10-10T09:00:30+00:00")]
    d = _market(tmp_path, lines, {"2026-10-10.txt": (3, (100,)),
                                  "notes.txt": (3, None)})           # not a dated manifest
    m = lag.measure(_read(d), _at(BLOCKS))
    assert str(m.first_stamp) == "2026-10-10" and m.pre_stamping == 2
    assert [r.target for r in m.rows] == ["2026-10-11"] and lag.late(m.rows) == []
    assert lag.first_stamp_day(tmp_path) is None


def test_a_late_anchor_is_a_finding_unless_it_is_a_disclosed_date(tmp_path):
    late_block = {7: datetime(2026, 10, 10, 10, 47, tzinfo=UTC)}     # 7 min after 12:40 Berlin
    d = _market(tmp_path, LINES[:1], {"2026-10-10.txt": (1, (7,))}, slug="de")
    rows = lag.measure(_read(d, "de"), _at(late_block)).rows
    assert rows[0].margin_min == pytest.approx(-7)
    assert ("de", "2026-10-11") in lag.DISCLOSED_LATE
    assert lag.late(rows) == rows and lag.undisclosed("de", rows) == []
    # the same late day in a market where it is NOT disclosed is a finding
    assert lag.undisclosed("ercot", rows) == rows
    assert lag.summarise(rows)["tightest"] is None


def test_the_disclosed_late_set_is_exactly_the_table_in_verify_md():
    """Both ways: a date added to the script alone would hide a late anchor, and
    one in the page alone would keep failing the script."""
    verify = (ROOT / "VERIFY.md").read_text()
    table = verify.split("**On six target days the block came too late", 1)[1].split("\n- **", 1)[0]
    table, pushes = table.split("The four from October on are still covered", 1)
    listed = re.findall(r"^  \| ([A-Z]+) (\d{4}-\d{2}-\d{2})\b", table, re.M)
    assert {(m.lower(), day) for m, day in listed} == lag.DISCLOSED_LATE
    # written out once more, so that one wrong date put in both places does not pass
    assert sorted(lag.DISCLOSED_LATE) == [
        ("de", "2026-08-28"), ("de", "2026-10-11"), ("de", "2026-11-25"), ("de", "2026-12-18"),
        ("es", "2026-08-09"), ("es", "2026-12-18")]
    assert len(listed) == 6, "the heading says six"
    # the weak check of the four that have one: the push's time, and its distance to publication
    pushed = re.findall(r"^  \| ([A-Z]+) (\d{4}-\d{2}-\d{2}) \| (\S+ \d\d:\d\d:\d\d)[^|]*\| (\d+) min \|$", pushes, re.M)
    assert [(m, day) for m, day, _, _ in pushed] == listed[2:]
    # read from GitHub's activity record on 2026-12-27; to the second, because
    # the minutes below are rounded and would hide a small change
    assert [at for _, _, at, _ in pushed] == [
        "2026-10-10 09:01:12", "2026-11-24 10:01:34", "2026-12-17 10:01:38", "2026-12-17 10:01:38"]
    for market, day, at, minutes in pushed:
        margin = lag.reference_instant(market.lower(), day) - datetime.fromisoformat(at).replace(tzinfo=UTC)
        assert round(margin.total_seconds() / 60) == int(minutes), (market, day)
    assert "scripts/ots_block_lag.py" in verify


def test_the_median_of_an_even_number_of_days_is_between_the_two_middle_ones():
    at = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    rows = [lag.Row(f"2026-11-0{n}", at, n, at + timedelta(minutes=m), at + timedelta(hours=3))
            for n, m in enumerate((10, 20, 40, 90), 1)]
    assert lag.summarise(rows)["lag_median"] == 30 and lag.summarise(rows[:3])["lag_median"] == 20


# --- the explorer ---

NOW = datetime(2026, 11, 1, tzinfo=UTC).timestamp()
MINED = 1760087220                                    # 2025-10-10 09:07 UTC
DAY = date(2025, 10, 10)
HASH = "0" * 24 + "ab" * 20


class _Resp:
    def __init__(self, text): self.data = text if isinstance(text, bytes) else text.encode()
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self, n): return self.data[:n]


def _http(url, code):
    return urllib.error.HTTPError(url, code, "secret words of the explorer", {}, None)


def _block(height=42, **changed):
    return json.dumps({"id": HASH, "height": height, "timestamp": MINED, **changed})


def _good(url):
    """What a sound explorer answers."""
    height = int(url.rsplit("/", 1)[1]) if "/block-height/" in url else 42
    return _Resp(HASH + "\n" if "/block-height/" in url else _block(height))


def _explorer(answer, bases=("https://one.test/api/", "https://two.test"), **kw):
    """An explorer client over `answer(url)`, with the list of what it asked."""
    asked = []

    def fake_open(req, timeout=None):
        asked.append(req.full_url)
        return answer(req.full_url)
    kw = {"_sleep": lambda s: None, "_now": lambda: NOW, **kw}
    return lag.Explorer(bases, _open=fake_open, **kw), asked


def test_explorer_waits_out_a_429_then_reads_the_block_time_once():
    sleeps = []

    def answer(url):
        if len(asked) == 1:
            raise _http(url, 429)
        return _good(url)
    ex, asked = _explorer(answer, pause=0.2, waits=(5, 20), _sleep=sleeps.append)
    assert ex.block_time(42, DAY) == datetime.fromtimestamp(MINED, UTC) == ex.block_time(42, DAY)
    assert asked == ["https://one.test/api/block-height/42", "https://one.test/api/block-height/42",
                     f"https://one.test/api/block/{HASH}"], "second lookup comes from the cache"
    assert sleeps == [0.2, 5, 0.2]


def test_explorer_stays_with_the_source_that_answered():
    def answer(url):
        if "one.test" in url:
            raise _http(url, 503)                     # not a rate limit: no retry there
        return _Resp(HASH) if "/block-height/" in url else _Resp(_block(height))
    ex, asked = _explorer(answer)
    for height in (42, 43):
        assert ex.block_time(height, DAY)
    assert asked == ["https://one.test/api/block-height/42", "https://two.test/block-height/42",
                     f"https://two.test/block/{HASH}", "https://two.test/block-height/43", f"https://two.test/block/{HASH}"]


BAD = {
    "html": "<html>secret words</html>", "empty": "", "null": "null", "a list": "[1]", "not utf-8": b"\xff\xfe",
    "no timestamp": json.dumps({"id": HASH, "height": 42}), "null time": _block(timestamp=None),
    "a text": _block(timestamp=str(MINED)), "true": _block(timestamp=True), "1e30": _block(timestamp=1e30),
    "NaN": _block(timestamp=float("nan")), "huge": _block(timestamp=10 ** 400), "zero": _block(timestamp=0),
    "another block": _block(height=41), "another hash": _block(id="1" * 64), "nested": "[" * 60000,
    "before the stamp day": _block(timestamp=int(datetime(2025, 10, 9, 21, 59, tzinfo=UTC).timestamp())),
    "in the future": _block(timestamp=int(NOW) + 7201),
}


@pytest.mark.parametrize("bad", BAD.values(), ids=list(BAD))
def test_an_answer_that_cannot_be_right_is_no_answer(bad):
    """The other explorer is asked; with no good answer from either the block is
    not measured, and nothing the explorer sent is in the reason."""
    ex, asked = _explorer(lambda url: _Resp(bad) if "one.test/api/block/" in url else _good(url))
    assert ex.block_time(42, DAY) == datetime.fromtimestamp(MINED, UTC)
    assert asked[-1] == f"https://two.test/block/{HASH}"
    ex, asked = _explorer(lambda url: _Resp(bad) if "/block/" in url else _good(url))
    for _ in range(2):
        with pytest.raises(lag.NotMeasured) as told:
            ex.block_time(42, DAY)
    assert re.fullmatch(r"(\w+Error), \1", str(told.value)) and len(asked) == 4, "asked once"


@pytest.mark.parametrize("bad", ["<html>", "", HASH[1:], HASH.upper(), HASH + "/../x", HASH + "\n" + HASH])
def test_a_hash_that_is_not_one_is_never_put_in_an_address(bad):
    ex, asked = _explorer(lambda url: _Resp(bad) if "/block-height/" in url else _good(url))
    with pytest.raises(lag.NotMeasured, match="^ValueError, ValueError$"):
        ex.block_time(42, DAY)
    assert not any("/block/" in url for url in asked)


def test_a_time_inside_the_bounds_is_taken():
    """Madrid's day begins up to two hours before the same day in UTC (a tick at
    00:10 on 2026-08-23 was stamped at 22:10 UTC the day before), and a miner's
    clock may be two hours ahead."""
    for at in (int(datetime(2025, 10, 9, 22, tzinfo=UTC).timestamp()), int(NOW) + 7200):
        ex, _ = _explorer(lambda url: _good(url) if "/block-height/" in url else _Resp(_block(timestamp=at)))
        assert ex.block_time(42, DAY) == datetime.fromtimestamp(at, UTC)
    assert ex.block_time(42, date.min)                # a proof whose name carries no day
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0, "no alarm is left behind"
    ex, _ = _explorer(lambda url: _good(url) if "/block-height/" in url else _Resp(BAD["true"]))
    with pytest.raises(lag.NotMeasured):
        ex.block_time(42, date.min)


@pytest.mark.parametrize("error, kind", [
    (OSError("secret words"), "OSError"), (http.client.IncompleteRead(b"secret"), "IncompleteRead"),
    (_http("u", 404), "HTTP 404"), (_http("u", 429), "HTTP 429")])
def test_a_failed_question_is_told_by_its_kind_only(error, kind):
    def answer(url):
        raise error
    ex, asked = _explorer(answer, waits=(1,))
    with pytest.raises(lag.NotMeasured) as told:
        ex.block_time(42, DAY)
    assert str(told.value) == f"{kind}, {kind}" and len(asked) == (4 if "429" in kind else 2)


def test_a_fault_of_the_client_itself_is_no_explorers_answer():
    def broken(url):
        raise RuntimeError("ours")
    ex, asked = _explorer(broken)
    with pytest.raises(RuntimeError, match="ours"):
        ex.block_time(42, DAY)
    assert len(asked) == 1


def test_no_question_is_asked_past_the_budget():
    """An explorer that refuses two of three requests costs 25 s a question: the
    run must end by itself, with what it knows, before the job's bound does it."""
    clock = [0.0]

    def answer(url):
        if len(asked) % 3:
            raise _http(url, 429)
        return _Resp(HASH) if "/block-height/" in url else _Resp(_block(height[0]))
    ex, asked = _explorer(answer, budget=480, _clock=lambda: clock[0],
                          _sleep=lambda s: clock.__setitem__(0, clock[0] + s))
    measured, height = 0, [0]
    for height[0] in range(1, 300):
        try:
            ex.block_time(height[0], DAY)
            measured += 1
        except lag.NotMeasured as exc:
            told = str(exc)
    assert told == "the time budget ran out" and 5 < measured < 20 and clock[0] < 480
    # the defaults leave the job's step (600 s) room for one more answer
    assert lag.BUDGET_S + 2 * lag.ANSWER_S <= 540


def test_a_block_that_the_budget_stopped_stays_unmeasured_for_every_market(four, capsys):
    """Codex's case: a few seconds are left, de is told to wait longer than that,
    and gb would then get an answer for the same block. One block, one outcome."""
    four(de=(LINES[:2], {"2026-10-10.txt": (2, (42,))}), gb=(LINES[:2], {"2026-10-10.txt": (2, (42,))}))

    def answer(url):
        if len(asked) == 1:
            raise _http(url, 429)
        return _Resp(HASH if "/block-height/" in url else _block(timestamp=int(BLOCKS[100].timestamp())))
    clock = [0.0]
    ex, asked = _explorer(answer, budget=3, _clock=lambda: clock[0], _now=lambda: datetime(2026, 10, 12, tzinfo=UTC).timestamp(),
                          _sleep=lambda s: clock.__setitem__(0, clock[0] + s))
    assert lag.main(["--market", "de", "--market", "gb"], explorer=ex, today=date(2026, 10, 12)) == 2
    out = capsys.readouterr().out
    assert out.count("no block time (the time budget ran out)") == 2 and len(asked) == 1
    assert "in whole or in part: de, gb. No day of any market was measured.\n" in out


def test_an_answer_that_trickles_in_is_given_up(monkeypatch):
    """A byte now and then keeps a socket's own timeout from ever ending."""
    monkeypatch.setattr(lag, "ANSWER_S", 0.05)
    before = signal.getsignal(signal.SIGALRM)

    class Trickle(_Resp):
        def read(self, n):
            until = time.monotonic() + 3
            while time.monotonic() < until:
                time.sleep(0.01)
            return b""
    ex, _ = _explorer(lambda url: Trickle(""))
    began = time.monotonic()
    with pytest.raises(lag.NotMeasured, match="^TimeoutError, TimeoutError$"):
        ex.block_time(42, DAY)
    assert time.monotonic() - began < 2
    assert signal.getsignal(signal.SIGALRM) == before and signal.getitimer(signal.ITIMER_REAL)[0] == 0


# --- the entry point ---

class _FakeExplorer:
    """Block times by height; the heights in `lost` have none."""
    def __init__(self, blocks=None, lost=()):
        self.blocks, self.lost, self.asked = blocks or BLOCKS, lost, {}
    def block_time(self, height, not_before):
        self.asked[height] = not_before
        if height in self.lost:
            raise lag.NotMeasured("OSError, OSError")
        return self.blocks[height]


GOOD = {"2026-10-10.txt": (2, (100,))}                # LINES[:2], on time in es, ercot and gb


@pytest.fixture
def four(tmp_path, monkeypatch):
    """All four public markets, each with one good day; `four(gb=(lines, manifests))`
    replaces a market, and `four(gb=None)` leaves it out."""
    monkeypatch.setattr(lag, "DATA_DIR", tmp_path)

    def build(**other):
        for slug in ("es", "de", "ercot", "gb"):
            if (one := other.get(slug, (LINES[:2], GOOD))) is not None:
                _market(tmp_path, *one, slug=slug)
        return tmp_path
    return build


def _main(argv=(), today=date(2026, 10, 12), **kw):
    return lag.main(list(argv), explorer=_FakeExplorer(**kw), today=today)


def test_main_reports_clean_markets_and_exits_zero(four, capsys):
    four(es=(LINES, {**GOOD, "2026-10-11.txt": (3, (205,))}))
    assert _main(["--rows"]) == 0
    out = capsys.readouterr().out
    assert "es: 2 target days 2026-10-11 to 2026-10-12" in out and "gb: 1 target days" in out
    assert "block at or after the reference instant: 0 day(s)" in out
    assert "under one hour before it: 1; tightest margin 30 min" in out
    assert "not yet anchored: 1 receipt(s)" in out
    assert "target 2026-10-12" in out and "no undisclosed late anchor" in out
    assert "before stamping began" not in out and "MEASURED" not in out and "measured" not in out


def test_the_whole_history_is_measured_every_day(four, capsys):
    """An undisclosed late day must stay red until it is disclosed, however old."""
    four(gb=([LINES[2]], {"2026-10-10.txt": (1, (210,))}), es=(LINES[:2], {"2026-10-10.txt": (2, (210,))}))
    assert _main(today=date(2028, 1, 1)) == 1
    out = capsys.readouterr().out
    assert out.count("LATE — NOT DISCLOSED") == 1 and "1 receipt day(s) anchored at or after" in out


def test_main_reports_the_pre_stamping_tier(four, capsys):
    lines = [_receipt("2026-10-10", "2026-10-09T09:00:30+00:00")] + LINES[:2]
    four(es=(lines, {"2026-10-10.txt": (3, (100,))}))
    assert _main() == 0
    assert "committed before stamping began (2026-10-10): 1 receipt(s)" in capsys.readouterr().out


@pytest.mark.parametrize("slug", ["es", "ercot", "gb"])
def test_main_fails_on_an_undisclosed_late_anchor_in_any_market(four, capsys, slug):
    four(**{slug: (LINES[:2], {"2026-10-10.txt": (2, (7,))})})
    late_block = {**BLOCKS, 7: datetime(2026, 10, 11, 9, 0, tzinfo=UTC)}
    assert _main(blocks=late_block) == 1
    out = capsys.readouterr().out
    assert "LATE — NOT DISCLOSED" in out and "1 receipt day(s) anchored at or after" in out


def test_main_names_a_disclosed_late_day_without_failing(four, capsys):
    late_block = {7: datetime(2026, 10, 10, 10, 47, tzinfo=UTC)}
    four(de=(LINES[:1], {"2026-10-10.txt": (1, (7,))}))
    assert _main(["--market", "de"], blocks=late_block) == 0
    out = capsys.readouterr().out
    assert "LATE (disclosed)" in out and "tightest margin n/a" in out and "es:" not in out


@pytest.mark.parametrize("slug", ["es", "de", "ercot", "gb"])
def test_a_market_that_is_not_there_is_named_and_never_green(four, capsys, slug):
    four(**{slug: None})
    assert _main() == 2
    out = capsys.readouterr().out
    assert (f"[ots-lag] {slug}: NOT MEASURED: its receipts or its proofs are missing or cannot be read "
            "(no proof)\n") in out
    assert f"INCOMPLETE: not measured, in whole or in part: {slug}.\n" in out and "no undisclosed" not in out


def _late(block=7):
    """A second market's day that is late, by the block of height 7."""
    return LINES[:2], {"2026-10-10.txt": (2, (block,))}


LATE_BLOCK = {**BLOCKS, 7: datetime(2026, 10, 11, 9, 0, tzinfo=UTC)}
RECEIPTS = {"no receipts": None, "a broken receipt": "{secret\n", "a receipt that is no row": "[1]\n",
            "a receipt nested too deep": "[" * 200_000 + "\n", "a blank line": LINES[0] + "\n" + LINES[1],
            "a time that is none": _receipt("2026-10-11", "secret"),
            "a time without a zone": _receipt("2026-10-11", "2026-10-10T09:00:30"),
            "no such day": _receipt("2026-02-31", "2026-10-10T09:00:30+00:00"),
            "a time before all times": _receipt("2026-10-11", "0001-01-01T00:00:00+01:00"),
            "a manifest matches no receipt": LINES[1] + LINES[0],
            "a day before all days": _receipt("0001-01-01", "2026-10-10T09:00:30+00:00")}


@pytest.mark.parametrize("late_too, code", [(True, 1), (False, 2)])
@pytest.mark.parametrize("hurt", [*RECEIPTS, "no proofs", "a manifest of no such day"])
def test_a_market_whose_files_cannot_be_used_is_named_and_the_others_go_on(four, capsys, hurt, late_too, code):
    d = four(gb=_late() if late_too else _late(100)) / "de"
    if hurt == "no proofs":
        (d / "ots" / "2026-10-10.txt.ots").unlink()
    elif hurt == "a manifest of no such day":
        (d / "ots" / "2026-02-31.txt").write_text("")
    elif RECEIPTS[hurt] is None:
        (d / "receipts.jsonl").unlink()
    else:
        (d / "receipts.jsonl").write_text(RECEIPTS[hurt])
        if hurt != "a manifest matches no receipt":           # so that nothing but the damage is refused
            digest = hashlib.sha256(RECEIPTS[hurt].encode()).hexdigest()
            (d / "ots" / "2026-10-10.txt").write_text(f"sha256(receipts.jsonl)={digest}\n")
    assert _main(blocks=LATE_BLOCK) == code
    out = capsys.readouterr().out
    assert "[ots-lag] de: NOT MEASURED: its receipts or its proofs are missing or cannot be read (" in out
    assert "secret" not in out and "in whole or in part: de.\n" in out and "de: 1 target days" not in out
    assert "gb: 1 target days" in out and ("LATE — NOT DISCLOSED" in out) == late_too


@pytest.mark.parametrize("text", [f"sha256(receipts.jsonl)={'0' * 64}\n", "no hash of it\n"])
def test_a_manifest_that_matches_no_receipts_is_told_by_its_file_name(four, capsys, text):
    (four() / "de" / "ots" / "2026-10-10.txt").write_text(text)
    assert _main() == 2
    assert "cannot be read (2026-10-10.txt does not match receipts.jsonl)\n" in capsys.readouterr().out


BAD_PROOFS = {"its own proof": ("2026-10-10.txt.ots", None), "a young one without a manifest": ("2026-10-11.txt.ots", None),
              "no date in the name": ("broken.txt.ots", _proof(100)), "no such day": ("2026-02-31.txt.ots", _proof(100)),
              "no .txt in the name": ("2026-10-11.ots", _proof(100)), "an empty one": ("2026-10-11.txt.ots", b""),
              "one cut off": ("2026-10-11.txt.ots", _proof(100)[:-3])}


@pytest.mark.parametrize("late_too, code", [(True, 1), (False, 2)])
@pytest.mark.parametrize("name, data", BAD_PROOFS.values(), ids=list(BAD_PROOFS))
def test_one_unsound_proof_makes_its_market_not_measured_and_nothing_else(four, capsys, name, data, late_too, code):
    """Whatever its age, and with a good proof beside it. None: reading it fails."""
    ots = four(gb=_late() if late_too else _late(100)) / "es" / "ots"
    (ots / name).unlink(missing_ok=True)
    (ots / name).mkdir() if data is None else (ots / name).write_bytes(data)
    (ots / "2026-10-12.txt.ots").write_bytes(_proof())        # still waiting for its block
    assert _main(blocks=LATE_BLOCK) == code
    out = capsys.readouterr().out
    assert f"es: NOT MEASURED: its receipts or its proofs are missing or cannot be read ({name})\n" in out
    assert "es: 1 target days" not in out and "in whole or in part: es.\n" in out
    assert "gb: 1 target days" in out and ("LATE — NOT DISCLOSED" in out) == late_too
    assert _main(blocks=LATE_BLOCK, today=date(2026, 10, 20)) == 1
    assert "es: 1 proof(s) without a Bitcoin block after 8 days: 2026-10-12.txt.ots\n" in capsys.readouterr().out


def test_all_unsound_proofs_are_named(four, capsys):
    ots = four() / "gb" / "ots"
    for name in ("x.ots", "a.txt.ots"):
        (ots / name).write_bytes(b"")
    assert _main() == 2
    assert "cannot be read (a.txt.ots, x.ots)\n" in capsys.readouterr().out


def _sources(**told):
    """Explorers "one" and "two", each with its own time for every block it is
    asked about; the block's height is in its hash."""
    def answer(url):
        if "/block-height/" in url:
            return _Resp(f"{int(url.rsplit('/', 1)[1]):064x}")
        height, when = int(url.rsplit("/", 1)[1], 16), told["one" if "one.test" in url else "two"]
        return _Resp(json.dumps({"id": f"{height:064x}", "height": height, "timestamp": int(when.timestamp())}))
    return _explorer(answer, _now=lambda: datetime(2026, 10, 20, tzinfo=UTC).timestamp())


def test_a_block_is_held_to_the_last_stamp_day_in_any_market(four, capsys):
    """Fable's case: es and de name one block. The first explorer's time lies
    inside es's own bounds only, and es would look on time with it."""
    four(es=(LINES[:2], {"2026-10-10.txt": (2, (42,))}), de=(LINES[2:3], {"2026-10-11.txt": (1, (42,))}))
    ex, asked = _sources(one=datetime(2026, 10, 10, 9, 20, tzinfo=UTC), two=datetime(2026, 10, 11, 9, 0, tzinfo=UTC))
    assert lag.main(["--market", "es", "--market", "de"], explorer=ex, today=date(2026, 10, 12)) == 1
    out = capsys.readouterr().out
    assert "target 2026-10-11  committed 10-10 09:00Z  block 42 10-11 09:00Z" in out and "LATE — NOT DISCLOSED" in out
    assert "de: 1 target days" in out and "block at or after the reference instant: 0 day(s)" in out
    assert len(asked) == 4, "one question per block: each explorer once, and nothing asked again for de"


@pytest.mark.parametrize("day, time_told, code", [("2026-10-11", 9, 1), ("2026-10-12", 11, 2)])
def test_a_shared_block_has_one_answer_or_none(four, capsys, day, time_told, code):
    """Codex's case: three markets share block 42 and one stamped it later. With
    one bound for the block a late day of de is found, or the block is not
    measured for any of them: never lost to a second, failed question."""
    theirs = LINES[2:3] if code == 1 else LINES[3:]
    four(es=(LINES[2:3], {"2026-10-11.txt": (1, (42,))}), ercot=(theirs, {f"{day}.txt": (1, (42,))}),
         de=(LINES[2:3], {"2026-10-11.txt": (1, (42,))}))
    when = datetime(2026, 10, 11, time_told + 2, 0, tzinfo=UTC)
    ex, asked = _sources(one=when, two=when)
    assert lag.main(["--market", "es", "--market", "ercot", "--market", "de"], explorer=ex, today=date(2026, 10, 13)) == code
    out = capsys.readouterr().out
    if code == 1:
        assert "de: 1 target days" in out and "LATE — NOT DISCLOSED" in out and len(asked) == 2
    else:
        assert "in whole or in part: es, ercot, de. No day" in out and len(asked) == 4


def test_the_bound_counts_every_block_of_every_proof(four):
    """A second block that a later proof names, and a proof without a manifest;
    not those of a market that was not read whole."""
    d = four(es=(LINES[:3], {"2026-10-10.txt": (2, (100,)), "2026-10-11-2.txt": (3, (90, 100))}),
             gb=(LINES[:2], {"2026-10-10.txt": (2, (90,))}), de=(LINES[:2], {"2026-10-10.txt": (2, (100,))}))
    (d / "gb" / "ots" / "2026-10-12.txt.ots").write_bytes(_proof(90, 95))
    (d / "de" / "ots" / "2026-10-19.txt.ots").write_bytes(_proof(90))
    (d / "de" / "ots" / "broken.ots").write_bytes(b"")
    ex = _FakeExplorer(blocks={**BLOCKS, 90: BLOCKS[100]})
    assert lag.main([], explorer=ex, today=date(2026, 10, 12)) == 2
    assert ex.asked == {100: date(2026, 10, 11), 90: date(2026, 10, 12)}


@pytest.mark.parametrize("error", [RuntimeError, ValueError, OSError])
def test_a_fault_of_the_code_is_a_traceback_and_not_a_markets_files(four, capsys, error):
    """Beside it stands what was found before it."""
    four(es=_late(), gb=(LINES[:2], {"2026-10-10.txt": (2, (205,))}))

    class Broken(_FakeExplorer):
        def block_time(self, height, not_before):
            if height == 205:
                raise error("ours")
            return super().block_time(height, not_before)
    with pytest.raises(error, match="ours"):
        lag.main([], explorer=Broken(LATE_BLOCK), today=date(2026, 10, 12))
    out = capsys.readouterr().out
    assert "LATE — NOT DISCLOSED" in out and "NOT MEASURED" not in out


@pytest.mark.parametrize("error", [ValueError, OSError, KeyError])
def test_an_error_while_judging_is_never_told_as_a_file(four, capsys, monkeypatch, error):
    def summarise(rows):
        raise error("ours")
    four()
    monkeypatch.setattr(lag, "summarise", summarise)
    with pytest.raises(error):
        _main()
    assert "NOT MEASURED" not in capsys.readouterr().out


def test_every_market_is_read_before_the_first_question(four, capsys):
    (four() / "gb" / "receipts.jsonl").unlink()

    class First(_FakeExplorer):
        def block_time(self, height, not_before):
            print("ASKED")
            return super().block_time(height, not_before)
    assert lag.main([], explorer=First(), today=date(2026, 10, 12)) == 2
    out = capsys.readouterr().out
    assert out.index("gb: NOT MEASURED") < out.index("ASKED")


def test_a_day_without_a_block_time_is_not_measured_and_the_rest_is_told(four, capsys):
    four(gb=(LINES, {**GOOD, "2026-10-11.txt": (3, (205,)), "2026-10-12.txt": (4, (300,))}))
    assert _main(lost=(205,)) == 2
    out = capsys.readouterr().out
    assert "gb: 2 target days 2026-10-11 to 2026-10-13" in out
    assert "gb: NOT MEASURED: 1 target day(s), 2026-10-12 to 2026-10-12; no block time (OSError, OSError)" in out
    assert "in whole or in part: gb.\n" in out, "something was measured, and nothing says otherwise"


def test_nothing_was_measured_is_said_only_when_it_is_so(four, capsys):
    four()
    assert _main(lost=(100,)) == 2
    out = capsys.readouterr().out
    assert "in whole or in part: es, de, ercot, gb. No day of any market was measured.\n" in out
    assert "no receipt has a Bitcoin anchor yet" not in out


@pytest.mark.parametrize("late_in, lost_in", [("es", "gb"), ("gb", "es")])
def test_a_finding_is_never_lost_behind_a_day_not_measured(four, capsys, late_in, lost_in):
    late_block = {**BLOCKS, 7: datetime(2026, 10, 11, 9, 0, tzinfo=UTC)}
    four(**{late_in: (LINES[:2], {"2026-10-10.txt": (2, (7,))}), lost_in: (LINES[:2], {"2026-10-10.txt": (2, (205,))})})
    assert _main(blocks=late_block, lost=(205,)) == 1
    out = capsys.readouterr().out
    assert "LATE — NOT DISCLOSED" in out and f"in whole or in part: {lost_in}." in out


@pytest.mark.parametrize("first, code", [(100, 2), (7, 1)])
def test_a_day_with_one_receipt_not_measured_is_judged_only_if_the_other_is_late(four, capsys, first, code):
    late_block = {**BLOCKS, 7: datetime(2026, 10, 10, 12, 0, tzinfo=UTC)}
    four(es=(LINES[:2], {"2026-10-10.txt": (1, (first,)), "2026-10-10-2.txt": (2, (205,))}))
    assert _main(blocks=late_block, lost=(205,)) == code
    out = capsys.readouterr().out
    assert "es: NOT MEASURED: 1 target day(s)" in out and ("es: 1 target days" in out) == (code == 1)


@pytest.mark.parametrize("slug", ["es", "gb"])
def test_a_proof_without_a_block_after_eight_days_is_a_finding(four, capsys, slug):
    """The weekly run upgrades every proof within seven days of its stamp, so one
    still waiting on the eighth means that the run, or a calendar, stopped."""
    four(**{slug: (LINES, {**GOOD, "2026-10-11.txt": (3, ()), "2026-10-11-2.txt": (3, ())})})
    assert _main(today=date(2026, 10, 18)) == 0
    capsys.readouterr()
    for today in (date(2026, 10, 19), date(2026, 12, 10)):        # on the eighth day, and two months later
        assert _main(today=today) == 1
        out = capsys.readouterr().out
        assert (f"{slug}: 2 proof(s) without a Bitcoin block after 8 days: "
                "2026-10-11-2.txt.ots, 2026-10-11.txt.ots\n") in out
        assert "no undisclosed late anchor" not in out
    assert _main(today=date(2026, 10, 19), lost=(100,)) == 1, "a finding, also when no explorer answers"
    assert "2026-10-11.txt.ots" in capsys.readouterr().out


def test_a_market_with_young_pending_proofs_only_is_not_red(four, capsys):
    four(gb=(LINES[:1], {"2026-10-10.txt": (1, ())}))
    assert _main() == 0
    assert "gb: no receipt has a Bitcoin anchor yet" in capsys.readouterr().out


# --- the daily job ---

def test_the_daily_job_is_read_only_and_runs_the_check_as_tested():
    text = conftest.private_file(".github/workflows/bitcoin-anchors.yml").read_text()
    wf = conftest.load_workflow(text)
    assert wf["name"] == "bitcoin-anchors" and wf["permissions"] == {"contents": "read"}
    assert set(wf["on"]) == {"schedule", "workflow_dispatch"}
    assert wf["on"]["schedule"] == [{"cron": "27 13 * * *"}]
    assert wf["jobs"]["anchors"]["steps"][-1]["run"] == (
        "uv run --no-project python -I -u scripts/ots_block_lag.py")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert ": write" not in code and "secrets." not in code and "git push" not in code
    job, steps = conftest.job_bounds(text, "anchors")
    bounds = [conftest.plain_int(b) for _, b in steps]
    assert bounds == [1, 1, 10] and sum(bounds) < conftest.plain_int(job)
    assert conftest.key_paths(wf, "continue-on-error") == []
