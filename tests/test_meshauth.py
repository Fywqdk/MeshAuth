import json
import logging
import asyncio
import struct
import time
from types import SimpleNamespace

import pytest
from meshcore import EventType

from meshauth.config import Config
from meshauth.paths import PathCache, parse_flood_advert
from meshauth.radio import OwnerReply, Radio, RadioError, parse_owner_reply, reverse_route
from meshauth.registry import Registry
from meshauth.service import in_window, window_started_on
from meshauth.verifier import code_matches, run_cycle

KEY_A = "aa" * 32
KEY_B = "bb" * 32
KEY_C = "cc" * 32


def advert(key: str, hops: list[bytes], node_type=2, route=1) -> bytes:
    hash_size = len(hops[0]) if hops else 1
    header = (0x04 << 2) | route
    pre = bytes([header]) + (b"\0\0\0\0" if route == 0 else b"")
    path = bytes([len(hops) | ((hash_size - 1) << 6)]) + b"".join(hops)
    payload = bytes.fromhex(key) + struct.pack("<I", 1) + b"\x11" * 64 + bytes([0x90 | node_type]) + b"\0" * 8 + b"Rep Aarhus"
    return pre + path + payload


# -- parsing ---------------------------------------------------------------

def test_parse_flood_advert_one_byte_hashes():
    assert parse_flood_advert(advert(KEY_A, [b"\x01", b"\x02"])) == (KEY_A, ["01", "02"], 1, "Rep Aarhus")


def test_parse_flood_advert_two_byte_hashes_and_transport():
    assert parse_flood_advert(advert(KEY_A, [b"\x01\x0a", b"\x02\x0b"], route=0)) == (KEY_A, ["010a", "020b"], 2, "Rep Aarhus")


def test_parse_ignores_companions_and_direct_packets():
    assert parse_flood_advert(advert(KEY_A, [b"\x01"], node_type=1)) is None
    assert parse_flood_advert(advert(KEY_A, [b"\x01"], route=2)) is None
    assert parse_flood_advert(b"\x11") is None


def test_route_is_reversed_by_hop():
    cache = PathCache("/nonexistent/x.json")
    cache.observe(advert(KEY_A, [b"\x01\x0a", b"\x02\x0b", b"\x03\x0c"]))
    assert cache.get(KEY_A, 14).route_to_node() == ("030c020b010a", 1)
    assert reverse_route("010a020b", 1) == ("020b010a", 1)
    assert reverse_route("", 0) == ("", 0)


def test_shortest_route_kept_within_a_burst():
    cache = PathCache("/nonexistent/x.json")
    assert cache.observe(advert(KEY_A, [b"\x01", b"\x02"]))[1] is True
    assert cache.observe(advert(KEY_A, [b"\x01", b"\x02", b"\x03"]))[1] is False
    assert cache.get(KEY_A, 14).hops == ["01", "02"]
    cache.observe(advert(KEY_A, [b"\x05"]))
    assert cache.get(KEY_A, 14).hops == ["05"]


def test_old_routes_not_used(tmp_path):
    cache = PathCache(tmp_path / "p.json")
    cache.observe(advert(KEY_A, []))
    cache.paths[KEY_A].heard_at = time.time() - 20 * 86400
    assert cache.get(KEY_A, 14) is None
    cache.prune(14)
    cache.save()
    assert PathCache(tmp_path / "p.json").paths == {}


def test_parse_owner_reply():
    data = b"\x01\x02\x03\x04" + b"Repeater Aarhus\nMorten - MA-7K3Q-9XPV" + b"\0"
    assert parse_owner_reply(data) == OwnerReply("Repeater Aarhus", "Morten - MA-7K3Q-9XPV")
    assert parse_owner_reply(b"\0\0\0\0OnlyName") == OwnerReply("OnlyName", "")


def test_code_matching():
    assert code_matches("MA-7K3Q-9XPV", "kontakt: morten  ma-7k3q-9xpv")
    assert code_matches("MA-7K3Q-9XPV", "MA-7K3Q- 9XPV")
    assert not code_matches("MA-7K3Q-9XPV", "MA-7K3Q")
    assert not code_matches("", "anything")


# -- CSV -------------------------------------------------------------------

def test_registry_keeps_extra_columns_and_rows_added_meanwhile(tmp_path):
    p = tmp_path / "admins.csv"
    p.write_text(f"email;public_key;admin_code;verified\na@x.dk;{KEY_A.upper()};CODE-AAAA;nej\n")
    reg = Registry(p)
    entries, warnings = reg.load()
    assert [(e.public_key, e.admin_code, e.verified) for e in entries] == [(KEY_A, "CODE-AAAA", False)]
    assert warnings == []
    # The website adds a row while a check runs
    with open(p, "a") as f:
        f.write(f"b@x.dk;{KEY_B};CODE-BBBB;false\n")
    reg.update(KEY_A, verified=True, last_result="verified")
    text = p.read_text()
    assert text.splitlines()[0] == "email;public_key;admin_code;verified;node_name;last_checked;last_result;verified_at"
    entries, _ = reg.load()
    assert [(e.public_key, e.verified) for e in entries] == [(KEY_A, True), (KEY_B, False)]
    assert "a@x.dk" in text


def test_registry_warns_on_bad_rows(tmp_path):
    p = tmp_path / "admins.csv"
    p.write_text(f"public_key,admin_code,verified\nabc,X,false\n{KEY_A},,false\n{KEY_B},C1,false\n{KEY_B},C2,true\n")
    entries, warnings = Registry(p).load()
    assert [e.public_key for e in entries] == [KEY_B]
    assert len(warnings) == 3


# -- check cycle -----------------------------------------------------------

class FakeRadio:
    def __init__(self, answers, delay=0.0):
        self.answers = answers  # key -> {route: OwnerReply | None | Exception}
        self.asked = []
        self.waits = []
        self.delay = delay

    async def firmware_advert_route(self, key):
        return None

    def contact_route(self, key):
        return None

    async def ask_owner(self, key, route, max_wait, label=""):
        self.asked.append((key, route))
        self.waits.append(max_wait)
        await asyncio.sleep(self.delay)
        a = self.answers.get(key, {}).get(route)
        if isinstance(a, Exception):
            raise a
        return a


def cfg(**kw):
    c = Config()
    c.request_spacing_seconds = 0
    c.max_attempts_per_node = 3
    c.recheck_verified = False
    c.min_reply_timeout_seconds = 0
    c.max_reply_timeout_seconds = 60
    c.node_timeout_seconds = 120
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def test_cycle_verifies_and_falls_back_to_zero_hop(tmp_path):
    p = tmp_path / "admins.csv"
    p.write_text(
        "public_key,admin_code,verified\n"
        f"{KEY_A},CODE-AAAA,false\n{KEY_B},CODE-BBBB,false\n{KEY_C},CODE-CCCC,true\n"
    )
    cache = PathCache(tmp_path / "paths.json")
    cache.observe(advert(KEY_A, [b"\x01", b"\x02"]))
    cache.observe(advert(KEY_B, [b"\x07"]))
    radio = FakeRadio({
        KEY_A: {("0201", 0): None, ("", 0): OwnerReply("Rep A", "owner code-aaaa")},
        KEY_B: {("07", 0): OwnerReply("Rep B", "just a name")},
    })
    counts = asyncio.run(run_cycle(cfg(), radio, Registry(p), cache))

    assert counts == {"verified": 1, "code_missing": 1}
    assert radio.asked == [(KEY_A, ("0201", 0)), (KEY_A, ("", 0)), (KEY_B, ("07", 0))]  # C is already verified
    rows = {e.public_key: e for e in Registry(p).load()[0]}
    assert rows[KEY_A].verified and not rows[KEY_B].verified
    text = p.read_text()
    assert "Rep A" in text and "code_missing" in text


def test_cycle_no_answer_and_errors(tmp_path):
    p = tmp_path / "admins.csv"
    p.write_text(f"public_key,admin_code,verified\n{KEY_A},CODE-AAAA,false\n{KEY_B},CODE-BBBB,false\n")
    radio = FakeRadio({KEY_B: {("", 0): RadioError("boom")}})
    counts = asyncio.run(run_cycle(cfg(), radio, Registry(p), PathCache(tmp_path / "x.json")))
    assert counts == {"no_answer": 1, "error: boom": 1}


def test_cycle_stops_when_window_closes(tmp_path):
    p = tmp_path / "admins.csv"
    p.write_text(f"public_key,admin_code,verified\n{KEY_A},CODE-AAAA,false\n{KEY_B},CODE-BBBB,false\n")
    radio = FakeRadio({})
    calls = iter([False, True])
    asyncio.run(run_cycle(cfg(), radio, Registry(p), PathCache(tmp_path / "x.json"), should_stop=lambda: next(calls)))
    assert len(radio.asked) == 1


# -- the radio's contact juggling --------------------------------------------

class FakeCommands:
    def __init__(self, mc, reply: bytes | None, sent_type=0):
        self.mc, self.reply, self.sent_type = mc, reply, sent_type
        self.log = []

    async def add_contact(self, c):
        self.log.append(("add", c["public_key"], c["out_path_len"]))
        return SimpleNamespace(type=EventType.OK, payload={})

    async def change_contact_path(self, c, path, path_hash_mode=None):
        self.log.append(("path", path, path_hash_mode))
        c.update(out_path=path, out_path_len=len(path) // (2 * (path_hash_mode + 1)), out_path_hash_mode=path_hash_mode)
        return SimpleNamespace(type=EventType.OK, payload={})

    async def req_owner_async(self, c):
        self.log.append(("req", c["out_path"]))
        return SimpleNamespace(type=EventType.MSG_SENT, payload={"type": self.sent_type, "expected_ack": b"\x01\x02\x03\x04", "suggested_timeout": self.mc.suggested})

    async def remove_contact(self, key):
        self.log.append(("remove", key))

    async def reset_path(self, key):
        self.log.append(("reset", key))


class FakeMC:
    def __init__(self, contacts, reply, sent_type=0, suggested=800):
        self.contacts = contacts
        self.suggested = suggested
        self.commands = FakeCommands(self, reply, sent_type)

    async def wait_for_event(self, ev_type, attribute_filters=None, timeout=None):
        assert attribute_filters == {"tag": "01020304"}
        self.timeout = timeout
        if self.commands.reply is None:
            return None
        return SimpleNamespace(payload={"data": self.commands.reply.hex()})


def radio_with(mc, remove=True):
    r = Radio(cfg(remove_added_contacts=remove, min_reply_timeout_seconds=0))
    r.mc = mc
    return r


def test_ask_owner_adds_and_removes_temporary_contact():
    mc = FakeMC({}, b"\0\0\0\0Rep\nowner")
    reply = asyncio.run(radio_with(mc).ask_owner(KEY_A, ("0201", 0), 5))
    assert reply == OwnerReply("Rep", "owner")
    assert mc.commands.log == [("add", KEY_A, -1), ("path", "0201", 0), ("req", "0201"), ("remove", KEY_A)]
    assert mc.contacts == {}


def test_ask_owner_restores_existing_contact_path():
    contact = {"public_key": KEY_A, "out_path": "09", "out_path_len": 1, "out_path_hash_mode": 0}
    mc = FakeMC({KEY_A: contact}, None)
    assert asyncio.run(radio_with(mc).ask_owner(KEY_A, ("", 0), 5)) is None
    assert mc.commands.log == [("path", "", 0), ("req", ""), ("path", "09", 0)]


def test_ask_owner_resets_flood_contact_and_refuses_flood_send():
    contact = {"public_key": KEY_A, "out_path": "", "out_path_len": -1, "out_path_hash_mode": -1}
    mc = FakeMC({KEY_A: contact}, None, sent_type=1)
    with pytest.raises(RadioError):
        asyncio.run(radio_with(mc).ask_owner(KEY_A, ("", 0), 5))
    assert mc.commands.log[-1] == ("reset", KEY_A)
    assert contact["out_path_len"] == -1


def test_reply_wait_is_capped():
    mc = FakeMC({}, None, suggested=800 * 600)  # firmware estimate: 10 minutes
    assert asyncio.run(radio_with(mc).ask_owner(KEY_A, ("0201", 0), 5)) is None
    assert mc.timeout == 5


def test_node_gives_up_when_its_time_is_up(tmp_path):
    p = tmp_path / "admins.csv"
    p.write_text(f"public_key,admin_code,verified\n{KEY_A},CODE-AAAA,false\n{KEY_B},CODE-BBBB,false\n")
    cache = PathCache(tmp_path / "paths.json")
    cache.observe(advert(KEY_A, [b"\x01"]))  # two routes for A: heard + zero hop
    radio = FakeRadio({}, delay=0.45)
    c = cfg(node_timeout_seconds=0.5, min_reply_timeout_seconds=0.1)
    counts = asyncio.run(run_cycle(c, radio, Registry(p), cache))
    # After 0.45 s only 0.05 s is left of A's 0.5 s – not enough for another try
    assert counts == {"no_answer": 2}
    assert [k for k, _ in radio.asked].count(KEY_A) == 1
    assert all(w <= 0.5 for w in radio.waits)


# -- schedule ---------------------------------------------------------------

def test_window_across_midnight():
    from datetime import datetime, time as t
    s, e = t(23, 0), t(4, 0)
    assert in_window(t(23, 30), s, e) and in_window(t(1, 0), s, e) and not in_window(t(12, 0), s, e)
    assert window_started_on(datetime(2026, 1, 2, 1, 0), s, e).day == 1
    assert window_started_on(datetime(2026, 1, 2, 23, 30), s, e).day == 2


# -- service + control socket ------------------------------------------------

from meshauth import control
from meshauth.service import Service


def make_service(tmp_path, answers, delay=0.0):
    p = tmp_path / "admins.csv"
    p.write_text(f"public_key,admin_code,verified\n{KEY_A},CODE-AAAA,false\n{KEY_B},CODE-BBBB,true\n")
    c = cfg(admins_csv=str(p), path_cache=str(tmp_path / "paths.json"),
            control_socket=str(tmp_path / "meshauth.sock"))
    svc = Service(c)
    svc.reload_registry()
    radio = FakeRadio(answers, delay)
    radio.mc = object()
    radio.lost = asyncio.Event()
    svc.radio = radio
    return svc, c


def run_with_service(svc, coro_fn):
    async def go():
        server = await control.serve(svc)
        try:
            return await coro_fn()
        finally:
            server.close()
            control.cleanup(svc.cfg)
    return asyncio.run(go())


def test_control_status_and_ask(tmp_path, capsys):
    svc, c = make_service(tmp_path, {KEY_A: {("", 0): OwnerReply("Rep A", "hello CODE-AAAA")}})

    async def go():
        assert await control.call(c, {"cmd": "status"}) is True
        assert await control.call(c, {"cmd": "ask", "key": KEY_A}) is True
        assert await control.call(c, {"cmd": "ask", "key": "nope"}) is False

    run_with_service(svc, go)
    out = capsys.readouterr().out
    assert "1 pending" in out and "connected" in out
    assert "owner info: hello CODE-AAAA" in out
    assert "attempt 1/1" in out  # progress is streamed back
    assert "64 hex" in out
    # ask never touches the CSV
    assert {e.public_key: e.verified for e in Registry(c.admins_csv).load()[0]}[KEY_A] is False


def test_control_check_now_updates_csv(tmp_path, capsys):
    svc, c = make_service(tmp_path, {KEY_A: {("", 0): OwnerReply("Rep A", "CODE-AAAA")}})

    async def go():
        assert await control.call(c, {"cmd": "check-now"}) is True

    run_with_service(svc, go)
    assert "verified" in capsys.readouterr().out
    assert Registry(c.admins_csv).load()[0][0].verified is True


def test_control_listen_streams_adverts(tmp_path, capsys):
    svc, c = make_service(tmp_path, {})

    async def go():
        task = asyncio.create_task(control.call(c, {"cmd": "listen", "minutes": 0.01}))
        await asyncio.sleep(0.1)
        svc.on_raw(advert(KEY_A, [b"\x01"]))
        svc.on_raw(advert(KEY_C, []))
        assert await task is True

    run_with_service(svc, go)
    out = capsys.readouterr().out
    assert "★ Rep Aarhus" in out and "[in CSV, pending]" in out
    assert "direct neighbour" in out
    assert "Routes known: 2 (+2)" in out


def test_ask_waits_for_running_node(tmp_path, capsys):
    """A manual ask while the radio is busy waits instead of sending at the same time."""
    svc, c = make_service(tmp_path, {}, delay=0.2)

    async def go():
        async with svc.radio_lock:
            task = asyncio.create_task(control.call(c, {"cmd": "ask", "key": KEY_A}))
            await asyncio.sleep(0.1)
            assert svc.radio.asked == []
        assert await task is True
        assert len(svc.radio.asked) == 1

    run_with_service(svc, go)
    assert "radio busy" in capsys.readouterr().out


def test_no_service_means_none(tmp_path):
    c = cfg(control_socket=str(tmp_path / "none.sock"))
    assert asyncio.run(control.call(c, {"cmd": "status"})) is None


def test_second_service_refused(tmp_path):
    svc, c = make_service(tmp_path, {})

    async def go():
        with pytest.raises(SystemExit):
            await control.serve(Service(c))

    run_with_service(svc, go)


def test_nightly_cycle_marks_window_done_but_manual_does_not(tmp_path):
    svc, c = make_service(tmp_path, {})
    svc.cfg.check_window = (__import__("datetime").time(0, 0), __import__("datetime").time(23, 59, 59))

    async def go():
        await svc.start_cycle("manual")
        assert svc.done_for is None
        await svc.start_cycle("nightly")
        assert svc.done_for is not None
        assert "tonight's check done" in svc.status_text()

    asyncio.run(go())


# -- web interface ------------------------------------------------------------

from aiohttp.test_utils import TestClient, TestServer

from meshauth import web as webmod
from meshauth.registry import CODE_ALPHABET, new_code


def test_new_code_is_five_readable_chars():
    for _ in range(200):
        c = new_code()
        assert len(c) == 5 and set(c) <= set(CODE_ALPHABET)
    assert not set("01OIL") & set(CODE_ALPHABET)


def with_client(svc, fn):
    async def go():
        async with TestClient(TestServer(webmod.make_app(svc))) as client:
            return await fn(client)
    return asyncio.run(go())


def test_web_claim_new_existing_and_verified(tmp_path):
    svc, c = make_service(tmp_path, {})
    svc.cache.observe(advert(KEY_C, [b"\x01"]))

    async def go(client):
        r = await client.post("/api/claim", json={"public_key": " " + KEY_C.upper() + " ", "name": "=Morten",
                                                  "companion_id": "A1B2 C3D4"})
        d = await r.json()
        assert r.status == 200 and len(d["code"]) == 5 and d["existing"] is False and d["verified"] is False
        assert d["node_name"] == "Rep Aarhus" and d["route_known"] is True
        first = d["code"]
        text = (tmp_path / "admins.csv").read_text()
        assert "Morten" in text and "=Morten" not in text  # no spreadsheet formulas
        assert "a1b2c3d4" in text

        # Codes never change: asking again gives the same code and keeps the first owner.
        r = await client.post("/api/claim", json={"public_key": KEY_C, "name": "Someone else"})
        d = await r.json()
        assert d["existing"] is True and d["code"] == first

        r = await client.post("/api/claim", json={"public_key": KEY_B, "name": "X"})  # already verified
        d = await r.json()
        assert r.status == 200 and d["verified"] is True and d["existing"] is True
        for bad in ({"public_key": "abc", "name": "X"}, {"public_key": KEY_C},
                    {"public_key": KEY_C, "name": "X", "companion_id": "a1b2"},
                    {"public_key": KEY_C, "name": "X", "companion_id": "nothex!!"}):
            r = await client.post("/api/claim", json=bad)
            assert r.status == 400, bad
        r = await client.post("/api/claim", data="not json")
        assert r.status == 400
        r = await client.get("/api/overview")
        node = next(n for n in (await r.json())["nodes"] if n["public_key"] == KEY_C)
        assert node["claimed_by"] == "Morten" and node["claimed_id"] == "a1b2c3d4" and "admin_code" not in node
        return first

    code = with_client(svc, go)
    rows = {e.public_key: e for e in Registry(c.admins_csv).load()[0]}
    assert rows[KEY_C].admin_code == code and rows[KEY_C].verified is False
    assert "Someone else" not in (tmp_path / "admins.csv").read_text()
    assert KEY_C in svc.known  # the service sees the new row at once


def test_web_overview_has_no_codes(tmp_path):
    svc, c = make_service(tmp_path, {})
    svc.cache.observe(advert(KEY_A, [b"\x01", b"\x02"]))

    async def go(client):
        r = await client.get("/api/overview")
        return await r.json(), await (await client.get("/")).text()

    data, page = with_client(svc, go)
    assert data["status"]["pending"] == 1 and data["status"]["verified"] == 1
    assert [n["verified"] for n in data["nodes"]] == [True, False]  # verified first
    a = next(n for n in data["nodes"] if n["public_key"] == KEY_A)
    assert a["route"]["hops"] == 2 and a["name"] == "Rep Aarhus"
    assert "CODE-AAAA" not in json.dumps(data)
    assert "<title>MeshAuth</title>" in page


def test_web_heard_lists_all_recent_repeaters(tmp_path):
    svc, c = make_service(tmp_path, {})
    svc.cache.observe(advert(KEY_A, [b"\x01\x01", b"\x02\x02"]))  # in the CSV, 2-byte hashes
    svc.cache.observe(advert(KEY_C, []))                            # not in the CSV, direct neighbour
    svc.cache.paths[KEY_B] = svc.cache.paths[KEY_C].__class__([], 1, time.time() - 30 * 86400, "Old")

    async def go(client):
        return await (await client.get("/api/heard")).json()

    rows = with_client(svc, go)["repeaters"]
    assert [r["public_key"] for r in rows] == [KEY_C, KEY_A]  # nearest first, the stale one left out
    assert rows[0]["status"] is None and rows[0]["hops"] == 0
    assert rows[1]["status"] == "pending" and rows[1]["hops"] == 2 and rows[1]["hash_size"] == 2


def test_web_log_stream_sends_backlog_and_new_lines(tmp_path):
    svc, c = make_service(tmp_path, {})

    async def go(client):
        logging.getLogger("meshauth.service").info("before the page opened")
        resp = await client.get("/api/log")
        first = await asyncio.wait_for(resp.content.readline(), 2)
        await resp.content.readline()
        logging.getLogger("meshauth.adverts").info("a new advert")
        second = await asyncio.wait_for(resp.content.readline(), 2)
        resp.close()
        return first.decode(), second.decode()

    first, second = with_client(svc, go)
    assert first.startswith("data:") and "before the page opened" in first  # backlog
    assert "a new advert" in second
