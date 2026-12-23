"""RTP media for one SIP call: 20 ms G.711 frames out on a clock, frames in to a callback."""

from __future__ import annotations

import asyncio
import contextlib
import random
import struct
import time
from collections import deque
from collections.abc import Awaitable, Callable

from xplogent.core.logging import get_logger
from xplogent.voip.audio import alaw_to_mulaw, mulaw_to_alaw
from xplogent.voip.telephony.sip_proto import CODEC_NAMES, PCMA, PCMU

DTMF_CODES = {**{str(i): i for i in range(10)}, "*": 10, "#": 11, "A": 12, "B": 13, "C": 14, "D": 15}
DTMF_EVENTS = {code: key for key, code in DTMF_CODES.items()}

_log = get_logger("voip.rtp")


# ── RTP ──────────────────────────────────────────────────────────────────────
FRAME = 160          # 20 ms of 8 kHz G.711
RELATCH_GRACE_S = 1.0   # after new SDP, only the answered address may latch for this long
SILENCE = {PCMU: b"\xff" * FRAME, PCMA: b"\xd5" * FRAME}


class PortPool:
    """Even RTP ports from a range (RTCP would use the odd one above)."""

    def __init__(self, start: int, end: int) -> None:
        self.ports = deque(range(start + (start % 2), end + 1, 2))
        self.used: set[int] = set()

    def take(self) -> int:
        for _ in range(len(self.ports)):
            port = self.ports.popleft()
            self.ports.append(port)
            if port not in self.used:
                self.used.add(port)
                return port
        raise RuntimeError("no free RTP port (raise the RTP port range)")

    def give(self, port: int) -> None:
        self.used.discard(port)


class RtpStream(asyncio.DatagramProtocol):
    """One call's RTP: a 20 ms sender clock and a receiver feeding μ-law to a callback."""

    def __init__(self, payload_type: int = PCMU, on_audio: Callable[[bytes], Awaitable[None]] | None = None,
                 dtmf_pt: int | None = None) -> None:
        self.pt = payload_type
        self.on_audio = on_audio
        # RFC 4733 telephone-events: payload type agreed in SDP (None = not supported).
        self.dtmf_pt = dtmf_pt
        self.on_dtmf: Callable[[str], Awaitable[None]] | None = None
        self._dtmf_seen: deque[int] = deque(maxlen=16)      # event timestamps already reported
        self._dtmf_out: deque[tuple[int, bool, int, bytes]] = deque()   # (pt, marker, ts, payload)
        self.remote: tuple[str, int] | None = None
        self.latched = False
        # Who may send us media (voip.sip.rtp_source): "dialog" = the SDP address or the SIP
        # peer of this call, any port (NAT); "sdp" = exactly the SDP address and port;
        # "any" = the first packet from anywhere (the old behaviour, for odd NAT setups).
        self.policy = "dialog"
        self.allowed_hosts: set[str] = set()
        self.signal_hosts: set[str] = set()       # the call's signalling peer (always allowed)
        self._sdp: tuple[str, int] | None = None  # the media address last agreed in SDP
        self._expect: tuple[str, int] | None = None
        self._expect_until = 0.0
        self.rejected = 0                         # packets dropped: wrong source
        self.transport: asyncio.DatagramTransport | None = None
        self.port = 0
        self.out: deque[bytes] = deque()
        self.ssrc = random.getrandbits(32)
        self.seq = random.getrandbits(16)
        self.ts = random.getrandbits(32)
        self.received = 0
        self.sent = 0
        # Receive quality for the debug view (RFC 3550-style estimates).
        self.lost = 0                       # sequence numbers that never arrived
        self.late = 0                       # arrived after a later packet (reordered)
        self.duplicates = 0
        self.jitter = 0.0                   # interarrival jitter, in 8 kHz samples
        self.gap_fill_ms = 0                # silence inserted while the far end sent nothing
        self.dtmf_in = 0
        self.dtmf_out = 0
        self._max_seq: int | None = None
        self._transit: float | None = None
        self._inbox: asyncio.Queue[bytes | str | None] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._marker = True

    async def open(self, port: int, host: str = "0.0.0.0") -> None:
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(lambda: self, local_addr=(host, port))
        self.port = port

    def connection_made(self, transport) -> None:
        self.transport = transport

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._send_loop()), asyncio.create_task(self._recv_loop())]

    def renegotiate(self, ip: str, port: int) -> None:
        """New SDP (the answer, or a re-INVITE): send there and learn the source again.

        The allowed sources become the new address plus the signalling peer: an earlier
        address (an early-media / ringback box, or the old offer) is dropped. For a short
        grace period only the exact new address may latch, so a late ringback packet from
        another allowed host can't win the race against the real media. (Ringback from the
        very same host and port as the answer can't be told apart from it.)"""
        self._sdp = (ip, int(port))
        self.remote, self.latched = self._sdp, False
        self.allowed_hosts = {ip} | set(self.signal_hosts)
        self._expect, self._expect_until = (ip, int(port)), time.monotonic() + RELATCH_GRACE_S

    def refresh(self, ip: str, port: int) -> None:
        """A re-INVITE during the call. A session refresh repeats the same address and a hold may
        say 0.0.0.0: neither moves the media, and learning the source again would send our
        audio to an address behind NAT until the next packet arrives."""
        if ip not in ("0.0.0.0", "::", "") and int(port) and (ip, int(port)) != self._sdp:
            self.renegotiate(ip, port)

    def flush_inbox(self) -> int:
        """Drop audio received before the call was answered (ringback / early media): it
        must not be replayed into speech-to-text when the session starts."""
        dropped = 0
        while not self._inbox.empty():
            item = self._inbox.get_nowait()
            if item is None:                      # the stop marker stays
                self._inbox.put_nowait(None)
                break
            dropped += 1
        return dropped

    def _source_ok(self, src: tuple[str, int]) -> bool:
        """Symmetric RTP, but only from a source the call's signalling vouches for: a
        stranger's packets are never treated as the caller, and can't steer our audio."""
        if self.latched:
            return self.policy == "any" or src == self.remote
        if self.policy == "sdp" and self.remote is not None and src != self.remote:
            return False
        if self.policy == "dialog" and self.allowed_hosts and src[0] not in self.allowed_hosts:
            return False
        if self._expect is not None and src != self._expect and src[0] != self._expect[0] \
                and time.monotonic() < self._expect_until:
            return False          # just renegotiated: give the answered address the first word
        self.remote, self.latched = src, True
        return True

    def datagram_received(self, data: bytes, addr) -> None:
        if len(data) < 12 or data[0] >> 6 != 2:
            return
        if not self._source_ok((addr[0], addr[1])):
            self.rejected += 1
            if self.rejected in (1, 100):
                _log.warning("RTP from %s:%s dropped: not this call's media source", addr[0], addr[1])
            return
        pt = data[1] & 0x7F
        if self.dtmf_pt is not None and pt == self.dtmf_pt:
            self._telephone_event(data)
            return
        if pt not in (PCMU, PCMA):
            return                                # comfort noise / unknown
        cc = data[0] & 0x0F
        offset = 12 + cc * 4
        if data[0] & 0x10 and len(data) >= offset + 4:      # header extension
            offset += 4 + struct.unpack("!H", data[offset + 2:offset + 4])[0] * 4
        payload = data[offset:]
        if data[0] & 0x20 and payload:                       # padding
            payload = payload[: -payload[-1]]
        self.received += 1
        self._quality(data)
        self._inbox.put_nowait(alaw_to_mulaw(payload) if pt == PCMA else payload)

    def _quality(self, data: bytes) -> None:
        seq, rtp_ts = struct.unpack("!HI", data[2:8])
        if self._max_seq is None:
            self._max_seq = seq
        else:
            delta = (seq - self._max_seq) & 0xFFFF
            if delta == 0:
                self.duplicates += 1
            elif delta < 0x8000:
                self.lost += delta - 1
                self._max_seq = seq
            else:
                self.late += 1
                self.lost = max(0, self.lost - 1)      # it was counted as lost; it's only late
        transit = time.monotonic() * 8000 - rtp_ts
        if self._transit is not None:
            d = abs(transit - self._transit)
            if d < 8000 * 10:                           # ignore timestamp jumps (new talk spurt)
                self.jitter += (d - self.jitter) / 16
        self._transit = transit

    def stats(self) -> dict[str, object]:
        expected = self.received + self.lost
        return {"codec": CODEC_NAMES.get(self.pt, str(self.pt)),
                "remote": f"{self.remote[0]}:{self.remote[1]}" if self.remote else "",
                "local_port": self.port, "packets_in": self.received, "packets_out": self.sent,
                "lost": self.lost, "loss_pct": round(100 * self.lost / expected, 2) if expected else 0.0,
                "late": self.late, "duplicates": self.duplicates,
                "jitter_ms": round(self.jitter / 8, 1), "gap_fill_ms": self.gap_fill_ms,
                "dtmf_in": self.dtmf_in, "dtmf_out": self.dtmf_out,
                "keypad_events": self.dtmf_pt is not None, "rejected_wrong_source": self.rejected}

    def _telephone_event(self, data: bytes) -> None:
        """RFC 4733: report each key once, when its end packet arrives (sent 3x)."""
        cc = data[0] & 0x0F
        payload = data[12 + cc * 4:]
        if len(payload) < 4 or not payload[1] & 0x80:
            return
        ts = struct.unpack("!I", data[4:8])[0]
        if ts in self._dtmf_seen:
            return
        self._dtmf_seen.append(ts)
        digit = DTMF_EVENTS.get(payload[0])
        if digit:
            self.dtmf_in += 1
            self._inbox.put_nowait(digit)

    def queue_dtmf(self, digits: str, duration_ms: int = 160, gap_ms: int = 80) -> None:
        """Send keys as RFC 4733 events (in place of audio frames while they play)."""
        if self.dtmf_pt is None:
            raise RuntimeError("the other side did not agree to keypad events (telephone-event)")
        steps = max(1, duration_ms // 20)
        for d in digits:
            code = DTMF_CODES.get(d.upper())
            if code is None:
                continue
            self.dtmf_out += 1
            for i in range(1, steps + 1):
                body = struct.pack("!BBH", code, 10, i * FRAME)
                self._dtmf_out.append((self.dtmf_pt, i == 1, -1, body))
            end = struct.pack("!BBH", code, 0x80 | 10, steps * FRAME)
            for _ in range(3):
                self._dtmf_out.append((self.dtmf_pt, False, -1, end))
            self._dtmf_out.append((-1, False, steps * FRAME, b""))      # advance the clock
            for _ in range(max(1, gap_ms // 20)):
                self._dtmf_out.append((self.pt, False, 0, b""))         # a little silence

    async def _recv_loop(self) -> None:
        # Many PBXs/carriers stop sending RTP during silence (Asterisk while it waits,
        # silence suppression, comfort noise). Fill those gaps with silence at the
        # 20 ms clock, otherwise the end of the caller's sentence is never detected.
        loop = asyncio.get_running_loop()
        last = loop.time()
        while True:
            try:
                chunk = await asyncio.wait_for(self._inbox.get(), timeout=0.1)
            except TimeoutError:
                if not self.latched:
                    continue
                gap = loop.time() - last
                frames = int(gap / 0.02)
                if frames <= 0:
                    continue
                chunk = SILENCE[PCMU] * min(frames, 50)
                self.gap_fill_ms += min(frames, 50) * 20
                last += frames * 0.02
            else:
                if chunk is None:
                    return
                if isinstance(chunk, str):                       # a keypad key
                    if self.on_dtmf is not None:
                        try:
                            await self.on_dtmf(chunk)
                        except Exception:  # noqa: BLE001
                            _log.exception("on_dtmf failed")
                    continue
                last = max(last, loop.time() - 0.02)
                last += len(chunk) / 8000.0
            if self.on_audio is not None:
                try:
                    await self.on_audio(chunk)
                except Exception:  # noqa: BLE001 - never stop the media loop
                    _log.exception("on_audio failed")

    async def _send_loop(self) -> None:
        loop = asyncio.get_running_loop()
        nxt = loop.time()
        while True:
            nxt += 0.02
            await asyncio.sleep(max(0.0, nxt - loop.time()))
            if loop.time() - nxt > 0.2:            # fell far behind (busy CPU): resync
                nxt = loop.time()
            if self._dtmf_out:                      # keypad events replace audio meanwhile
                pt, marker, val, body = self._dtmf_out.popleft()
                if pt == -1:                        # event over: move the clock past it
                    self.ts = (self.ts + val) & 0xFFFFFFFF
                    pt, marker, val, body = self._dtmf_out.popleft() if self._dtmf_out else (self.pt, False, 0, b"")
                if body:
                    self._send_event(pt, marker, body)
                else:
                    self._send(SILENCE[self.pt])
                continue
            frame = self.out.popleft() if self.out else None
            payload = SILENCE[self.pt] if frame is None else (
                mulaw_to_alaw(frame) if self.pt == PCMA else frame)
            if len(payload) < FRAME:
                payload += SILENCE[self.pt][: FRAME - len(payload)]
            self._send(payload, marker=self._marker and frame is not None)
            if frame is not None:
                self._marker = False
            elif not self.out:
                self._marker = True

    def _send_event(self, pt: int, marker: bool, payload: bytes) -> None:
        """A telephone-event packet: all packets of one key share its start timestamp."""
        if self.transport is None or self.remote is None:
            return
        header = struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | pt, self.seq, self.ts, self.ssrc)
        self.transport.sendto(header + payload, self.remote)
        self.seq = (self.seq + 1) & 0xFFFF
        self.sent += 1

    def _send(self, payload: bytes, marker: bool = False) -> None:
        if self.transport is None or self.remote is None:
            return
        header = struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | self.pt, self.seq,
                             self.ts, self.ssrc)
        self.transport.sendto(header + payload, self.remote)
        self.seq = (self.seq + 1) & 0xFFFF
        self.ts = (self.ts + FRAME) & 0xFFFFFFFF
        self.sent += 1

    async def send_audio(self, mulaw: bytes) -> None:
        for i in range(0, len(mulaw), FRAME):
            self.out.append(mulaw[i:i + FRAME])

    async def clear(self) -> None:
        self.out.clear()

    async def close(self) -> None:
        self._inbox.put_nowait(None)
        for t in self._tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if self.transport is not None:
            self.transport.close()
