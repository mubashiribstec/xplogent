"""The announced transfer: the employee picks up, hears one line about who is calling, and is connected."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from tests.test_sip import RtpPeer, _free_port, _register, _until, rig  # noqa: F401 - the fixture
from tests.test_voip import FakeTTS
from xplogent.core.config import load_config, save_user_config
from xplogent.memory.store import Store
from xplogent.voip import handover
from xplogent.voip.caller_says import sounds_interested
from xplogent.voip.telephony.sip import SipMessage, header_param


class Speaks(FakeTTS):
    said: list[str] = []

    async def synthesize(self, text):
        self.said.append(text)
        async for chunk in super().synthesize(text):
            yield chunk


def _sdp(port: int) -> bytes:
    return f"v=0\r\nc=IN IP4 127.0.0.1\r\nm=audio {port} RTP/AVP 0\r\n".encode()


class Office:
    """A caller on the line, and an employee whose phone the test controls."""

    def __init__(self, trunk, pbx, rtp_port, service):
        self.trunk, self.pbx, self.rtp_port, self.service = trunk, pbx, rtp_port, service
        self.phone = RtpPeer()
        self.phone_port = _free_port()

    async def start(self, announce=True, **transfer):
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(lambda: self.phone, local_addr=("127.0.0.1", self.phone_port))
        save_user_config({"voip": {"transfer": {"announce": announce, **transfer}}})
        Speaks.said = []
        self.trunk.session_kw["tts"] = Speaks()
        await _register(self.trunk, self.pbx)
        dialing = asyncio.create_task(self.trunk.dial("+15550101111"))
        inv, addr = await self.pbx.expect(lambda m: m.method == "INVITE")
        self.pbx.send(self.pbx.reply(inv, 200, "OK", to_tag="far", body=_sdp(self.rtp_port),
                                     extra=[("Contact", "<sip:+15550101111@127.0.0.1>")]), addr)
        await self.pbx.expect(lambda m: m.method == "ACK")
        await dialing
        await _until(lambda: self.service.active)
        self.addr, self.caller = addr, inv.call_id
        self.live = next(iter(self.service.active.values()))
        return self.live

    async def rings(self):
        self.transfer = asyncio.create_task(self.live.transfer("201"))
        self.inv, _ = await self.pbx.expect(lambda m: m.method == "INVITE")
        return self.inv

    async def picks_up(self, rang=True):
        if rang:
            self.pbx.send(self.pbx.reply(self.inv, 180, "Ringing", to_tag="emp"), self.addr)
        self.pbx.send(self.pbx.reply(self.inv, 200, "OK", to_tag="emp", body=_sdp(self.phone_port),
                                     extra=[("Contact", "<sip:201@127.0.0.1>")]), self.addr)
        await self.pbx.expect(lambda m: m.method == "ACK" and m.call_id == self.inv.call_id)

    def employee_took_it(self, who="202", method="INVITE"):
        """What Asterisk sends when an employee takes a queued call: the same call, their name."""
        self.pbx.send(SipMessage(method=method, uri="sip:2000@127.0.0.1", headers=[
            ("Via", f"SIP/2.0/UDP 127.0.0.1;branch=z9hG4bKq{who}"), ("From", "<sip:201@127.0.0.1>;tag=emp"),
            ("To", self.inv.get("From")), ("Call-ID", self.inv.call_id), ("CSeq", f"{who} {method}"),
            ("P-Asserted-Identity", f'"Employee" <sip:{who}@127.0.0.1>')],
            body=_sdp(self.phone_port) if method == "INVITE" else b""), self.addr)

    def hears_us(self):
        return any(p[12:] != b"\xff" * 160 for p in self.phone.packets)

    async def ok(self, method, call_id=None, timeout=5.0):
        msg, _ = await self.pbx.expect(
            lambda m: m.method == method and call_id in (None, m.call_id), timeout)
        self.pbx.send(self.pbx.reply(msg, 202 if method == "REFER" else 200, "OK"), self.addr)
        return msg

    def notify(self, refer, line: bytes):
        self.pbx.send(SipMessage(method="NOTIFY", uri="sip:2000@127.0.0.1", headers=[
            ("Via", "SIP/2.0/UDP 127.0.0.1;branch=z9hG4bKn"), ("From", refer.get("To")), ("To", refer.get("From")),
            ("Call-ID", refer.call_id), ("CSeq", "9 NOTIFY"), ("Event", "refer")], body=line), self.addr)

    def events(self):
        return [e["kind"] for e in self.live.session.timeline]


@pytest.fixture
async def office(rig):  # noqa: F811
    trunk, pbx, rtp, rtp_port, service = rig
    o = Office(trunk, pbx, rtp_port, service)
    yield o
    if o.phone.transport:
        o.phone.transport.close()


async def test_the_employee_hears_who_it_is_then_they_are_connected(office):
    live = await office.start()
    live.brain.brief = {"candidate": {"name": "Sarah Khan"}, "sale": {"job_title": "Nurse", "site_name": "Leeds"}}
    live.brain.state.outcome = "interested"
    inv = await office.rings()
    assert inv.uri == "sip:201@127.0.0.1" and '"AI Sarah Khan"' in inv.get("From")
    assert inv.call_id != office.caller and live.session.transfer_pending
    await office.picks_up()
    refer = await office.ok("REFER", office.caller)                  # no key to press
    assert office.hears_us() and "Call from Sarah Khan, interested in the Nurse job at Leeds." in Speaks.said
    target = refer.get("Refer-To")
    assert target.startswith("<sip:201@127.0.0.1?Replaces=") and ";" not in target
    assert unquote(target.split("Replaces=")[1].rstrip(">")) == (
        f"{inv.call_id};to-tag=emp;from-tag={header_param(inv.get('From'), 'tag')}")
    office.notify(refer, b"SIP/2.0 200 OK\r\n")
    byes = {(await office.ok("BYE")).call_id, (await office.ok("BYE")).call_id}
    assert byes == {office.caller, inv.call_id}                      # we leave both, they stay together
    await _until(lambda: not office.trunk.calls and not office.service.active)
    with Store(load_config().db_path) as s:
        assert len(s.list_calls(10)) == 1                            # the employee's call is not a call record


@pytest.mark.parametrize("method", ["INVITE", "UPDATE"])
async def test_a_queue_answers_first_the_line_waits_for_an_employee(office, method):
    await office.start()
    await office.rings()
    await office.picks_up(rang=False)                                # the queue: hold music
    await _until(lambda: "transfer_in_queue" in office.events())
    office.employee_took_it("201", method)                           # the queue naming itself is nobody
    with pytest.raises(asyncio.TimeoutError):
        await office.pbx.expect(lambda m: m.method == "REFER", timeout=1.2)
    assert office.hears_us()                                         # said over the music, in case
    office.phone.packets.clear()
    office.employee_took_it("202", method)
    refer = await office.ok("REFER", office.caller)
    assert "Replaces" in refer.get("Refer-To") and office.hears_us()   # and again from the start
    assert "transfer_announced" in office.events()


async def test_a_queue_that_never_says_who_picked_up_still_gets_the_caller(office):
    await office.start(ring_s=5)
    await office.rings()
    await office.picks_up(rang=False)
    refer = await office.ok("REFER", office.caller, timeout=8)       # they take our place in the queue
    assert "Replaces" in refer.get("Refer-To") and "transfer_queued" in office.events()


@pytest.mark.parametrize("what", ["busy", "no answer", "hangs up", "queue gives up"])
async def test_not_taken_goes_back_to_the_caller(office, what):
    live = await office.start()
    inv = await office.rings()
    if what in ("busy", "no answer"):
        status = 486 if what == "busy" else 480
        office.pbx.send(office.pbx.reply(inv, status, "No", to_tag="emp"), office.addr)
    else:
        await office.picks_up(rang=what == "hangs up")
        office.pbx.send(SipMessage(method="BYE", uri="sip:2000@127.0.0.1", headers=[
            ("Via", "SIP/2.0/UDP 127.0.0.1;branch=z9hG4bKb"), ("From", "<sip:201@127.0.0.1>;tag=emp"),
            ("To", inv.get("From")), ("Call-ID", inv.call_id), ("CSeq", "2 BYE")]), office.addr)
    await _until(lambda: not live.session.transfer_pending)
    assert not live.brain.paused and live.brain.state.transfer_failed
    assert office.caller in office.trunk.calls and not live.session.finished.is_set()
    await _until(lambda: inv.call_id not in office.trunk.calls)
    assert "transfer_not_taken" in office.events()
    await asyncio.gather(office.transfer, return_exceptions=True)


async def test_no_answer_stops_ringing_the_employee(office):
    live = await office.start(ring_s=5)
    inv = await office.rings()
    office.pbx.send(office.pbx.reply(inv, 180, "Ringing", to_tag="emp"), office.addr)
    cancel = await office.ok("CANCEL", inv.call_id, timeout=8)
    assert cancel.cseq[0] == inv.cseq[0]
    office.pbx.send(office.pbx.reply(inv, 487, "Request Terminated", to_tag="emp"), office.addr)
    await _until(lambda: not live.session.transfer_pending)
    assert office.caller in office.trunk.calls


async def test_the_caller_hangs_up_while_the_employee_is_being_told(office):
    live = await office.start()
    inv = await office.rings()
    await office.picks_up(rang=False)
    await _until(lambda: "transfer_in_queue" in office.events())
    row = live.call_id
    call = office.trunk.calls[office.caller]
    office.pbx.send(SipMessage(method="BYE", uri="sip:2000@127.0.0.1", headers=[
        ("Via", "SIP/2.0/UDP 127.0.0.1;branch=z9hG4bKc"), ("From", "<sip:+15550101111@127.0.0.1>;tag=far"),
        ("To", f"<sip:2000@127.0.0.1>;tag={call.local_tag}"), ("Call-ID", office.caller),
        ("CSeq", "2 BYE")]), office.addr)
    await office.ok("BYE", inv.call_id)                              # the employee is let go too
    with Store(load_config().db_path) as s:
        await _until(lambda: (s.get_call(row) or {}).get("status") == "ended")
        call_row = s.get_call(row)
        assert call_row["outcome"] == "recruiter_callback"          # not "transferred": nobody had them
        assert any("nobody took the call" in str(c.get("note")) for c in s.list_callbacks())


async def test_no_spare_channel_connects_directly(office):
    await office.start()
    office.trunk.s.max_calls = 1                                     # telling them is not another call
    inv = await office.rings()
    office.pbx.send(office.pbx.reply(inv, 503, "Service Unavailable", to_tag="x"), office.addr)
    refer = await office.ok("REFER", office.caller)
    assert refer.get("Refer-To") == "<sip:201@127.0.0.1>"


async def test_pressing_transfer_twice_rings_one_employee(office):
    await office.start()
    await office.rings()
    with pytest.raises(ValueError, match="already"):
        await office.live.transfer("202")
    assert office.trunk.busy_calls == 1


async def test_a_phone_system_without_attended_transfer_still_connects_them(office):
    await office.start()
    inv = await office.rings()
    await office.picks_up()
    refer, _ = await office.pbx.expect(lambda m: m.method == "REFER")
    office.pbx.send(office.pbx.reply(refer, 501, "Not Implemented"), office.addr)
    await office.ok("BYE", inv.call_id)
    assert (await office.ok("REFER", office.caller)).get("Refer-To") == "<sip:201@127.0.0.1>"


async def test_switched_off_it_connects_straight_away(office):
    await office.start(announce=False)
    transfer = asyncio.create_task(office.live.transfer("201"))
    assert (await office.ok("REFER", office.caller)).get("Refer-To") == "<sip:201@127.0.0.1>"
    await transfer
    assert "transfer_ring" not in office.events()


async def test_the_time_limit_waits_for_the_transfer(office):
    live = await office.start()
    await office.rings()
    live.session.max_call_s = 0.01
    assert await live.session._watch_tick() is False and not live.session.finished.is_set()
    office.pbx.send(office.pbx.reply(office.inv, 486, "Busy", to_tag="emp"), office.addr)
    await _until(lambda: not live.session.transfer_pending)
    assert live.session.max_call_s > 50                              # time left to arrange a call back
    await asyncio.gather(office.transfer, return_exceptions=True)


def _brain(brief=None, outcome="", reason="", name="", inbound=False):
    return SimpleNamespace(brief=brief or {}, contact=None, known_name=name, inbound=inbound, fields=None,
                           state=SimpleNamespace(outcome=outcome, transfer_reason=reason))


def test_what_the_employee_hears():
    hears = handover.briefing
    assert hears(_brain({"candidate": {"name": "Sam"}, "campaign_name": "Night Carers"}), ["Yes I'm interested"]) \
        == "Call from Sam, interested in Night Carers."
    assert hears(_brain({"sale": {"job_title": "Care role"}}, outcome="interested"), []) \
        == "Call from someone, interested in the Care role."
    assert hears(_brain(inbound=True, reason="they asked: “a real person”"), ["a real person"]) \
        == "Call from someone, who asked for a person."
    text = hears(_brain(reason="invoice <b>query</b>\nfrom June", name="Jo"), [])
    assert text == "Call from Jo. Invoice b query /b from June."


@pytest.mark.parametrize("turns, yes", [
    (["Yes, I'm interested"], True), (["I'd be very interested"], True), (["That sounds good"], True),
    (["I'm not interested"], False), (["I'm interested", "actually no thanks"], False),
    (["if I was interested I'd ring"], False), (["Who is this?"], False)])
def test_interest_in_their_own_words(turns, yes):
    assert sounds_interested(turns) is yes
