"""Signaling bridge between the HA frontend (browser WebRTC) and a Kiwibit camera.

Ported from averagenative/vicolocal (vico_signaling.py, MIT) to aiohttp. Home Assistant
only relays signaling: the media flows browser <-> camera directly (or through the
vendor TURN relay when they are not on the same network).

Flow:
    connect()     ticket -> wss AUTH -> JOIN_LIVE -> PEER_IN (or JOIN_LIVE_RESPONSE code 0)
    negotiate()   offer -> compact "KISS" form -> TRANSMIT SDP_OFFER -> SDP_ANSWER -> full SDP
    add_candidate()  browser ICE candidate -> TRANSMIT ICE_CANDIDATE
    on_candidate     camera ICE candidates -> callback
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import json
import logging
import os
import random
import time
from urllib.parse import urlparse

import aiohttp

from .api import KiwibitApi, KiwibitError
from .vico_sdp import DIR_TO_CODE, compress_offer, decompress_answer, slim_offer

_LOGGER = logging.getLogger(__name__)

PEER_IN_GRACE_S = 6.0


class CameraError(Exception):
    """Live view could not be started."""


# --------------------------------------------------------------------------- SDP glue
def _split_sdp(sdp: str) -> tuple[list[str], list[list[str]]]:
    lines = [ln for ln in sdp.replace("\r\n", "\n").split("\n") if ln]
    head: list[str] = []
    sections: list[list[str]] = []
    for ln in lines:
        if ln.startswith("m="):
            sections.append([ln])
        elif sections:
            sections[-1].append(ln)
        else:
            head.append(ln)
    return head, sections


def _mid(section: list[str]) -> str | None:
    for ln in section:
        if ln.startswith("a=mid:"):
            return ln[6:]
    return None


def _kind(section: list[str]) -> str:
    return section[0][2:].split()[0]


def build_camera_offer(offer_sdp: str) -> dict:
    """Compact offer for the camera.

    The HA frontend offers audio as recvonly with no SSRC unless two-way audio is on,
    but the camera only starts streaming when the viewer offers sendrecv audio with an
    SSRC (the app always does). Advertise one; the browser simply never sends on it.
    """
    compact = compress_offer(offer_sdp)
    audio = compact.get("a")
    if audio and len(audio) < 3:
        audio[1] = DIR_TO_CODE["sendrecv"]
        audio.append([random.randint(1, 2**31 - 1), f"ha{os.urandom(6).hex()}"])
    return compact


def _h265_lines(section: list[str]) -> tuple[list[str], list[str]]:
    """(payload types, attribute lines) of H265 main profile with its rtx in a browser's video section."""
    def pts(prefix: str, test: Callable[[str], bool]) -> list[str]:
        rows = [ln[len(prefix):].split(" ", 1) for ln in section if ln.startswith(prefix) and " " in ln]
        return [pt for pt, value in rows if test(value)]

    h265 = pts("a=rtpmap:", lambda v: v.upper().startswith("H265/"))
    main = [pt for pt in pts("a=fmtp:", lambda v: "profile-id=1" in v.split(";")) if pt in h265]
    if not h265:
        return [], []
    best = (main or h265)[0]
    keep = [best, *pts("a=fmtp:", lambda v: v.strip() == f"apt={best}")]
    lines = [ln for ln in section if ln.startswith(("a=rtpmap:", "a=fmtp:", "a=rtcp-fb:"))
             and ln.split(":", 1)[1].split()[0] in keep]
    return keep, lines


def build_plain_offer(offer_sdp: str, codec: str = "") -> str:
    """Plain SDP offer, the form Kiwibit cameras take.

    The camera streams in its configured codec, H265 on newer models: offer it next to H264, the
    camera's own (`codec` of the device list) first. A camera set to H265 sends no picture if
    only H264 was agreed.
    As in the compact form, audio must be sendrecv with an SSRC or the camera sends nothing.
    """
    head, sections = _split_sdp(slim_offer(offer_sdp))
    originals = _split_sdp(offer_sdp)[1]
    for i, sec in enumerate(sections):
        if _kind(sec) == "video":
            keep, lines = _h265_lines(originals[i])
            fields = sec[0].split()
            rest = [pt for pt in fields[3:] if pt not in keep]
            order = keep + rest if "h265" in codec.lower() else rest + keep
            sections[i] = [" ".join(fields[:3] + order), *(ln for ln in sec[1:] if ln not in lines), *lines]
        if _kind(sec) != "audio":
            continue
        sec = ["a=sendrecv" if ln == "a=recvonly" else ln for ln in sec]
        if not any(ln.startswith("a=ssrc:") for ln in sec):
            sec.append(f"a=ssrc:{random.randint(1, 2**31 - 1)} cname:ha{os.urandom(6).hex()}")
        sections[i] = sec
    return "\r\n".join(head + [ln for s in sections for ln in s]) + "\r\n"


def clean_candidate(candidate: str | None) -> str | None:
    """Candidate reduced to what the camera parses; None for those it cannot use."""
    fields = (candidate or "").split()
    if len(fields) < 8 or ":" in fields[4] or fields[4].startswith("127."):
        return None
    out = fields[:8]  # foundation component protocol priority address port "typ" type
    rest = fields[8:]
    for key, value in zip(rest[::2], rest[1::2], strict=False):
        if key in ("tcptype", "ufrag"):
            out += [key, value]
    return " ".join(out)


def adapt_answer(answer_sdp: str, offer_sdp: str) -> str:
    """Make the camera's answer valid for the browser's offer.

    - m-sections in the same order as the offer (decompress_answer always emits
      audio, video, application);
    - audio direction compatible with what the browser offered;
    - BUNDLE group in offer order.
    """
    _, offer_sections = _split_sdp(offer_sdp)
    head, ans_sections = _split_sdp(answer_sdp)
    by_mid = {_mid(s): s for s in ans_sections}
    by_kind = {_kind(s): s for s in ans_sections}

    ordered: list[list[str]] = []
    rejected: set[str | None] = set()
    for osec in offer_sections:
        mid, kind = _mid(osec), _kind(osec)
        sec = by_mid.get(mid) or by_kind.get(kind)
        if sec is None:
            # Camera did not answer this m-line: reject it (port 0) keeping the mid.
            sec = [f"m={kind} 0 {osec[0].split()[2]} {osec[0].split()[3]}", f"a=mid:{mid}", "a=inactive"]
            rejected.add(mid)
        elif _mid(sec) != mid:
            # Matched by kind only: the browser needs its own mid back.
            sec = [f"a=mid:{mid}" if ln.startswith("a=mid:") else ln for ln in sec]
        if kind == "audio":
            offered = next(
                (ln[2:] for ln in osec if ln[2:] in ("sendrecv", "recvonly", "sendonly", "inactive")),
                "sendrecv",
            )
            if offered == "recvonly":
                sec = [
                    "a=sendonly" if ln in ("a=sendrecv", "a=sendonly")
                    else "a=inactive" if ln == "a=recvonly" else ln
                    for ln in sec
                ]
        ordered.append(sec)

    mids = " ".join(m for m in (_mid(s) for s in ordered) if m is not None and m not in rejected)
    head = [f"a=group:BUNDLE {mids}" if ln.startswith("a=group:BUNDLE") else ln for ln in head]
    return "\r\n".join(head + [ln for s in ordered for ln in s]) + "\r\n"


# --------------------------------------------------------------------------- link
class CameraLink:
    """One live-view signaling session with a camera."""

    def __init__(self, api: KiwibitApi, serial: str, accel: bool = False, codec: str = "") -> None:
        self.api = api
        self.serial = serial
        self.accel = accel
        self.codec = codec
        self._authed = asyncio.Event()
        self._auth_code: int | None = None
        self._join_answer = "no answer to the join request"
        self._ping_s = 2.0
        self._pinger: asyncio.Task | None = None
        self.ice_servers: list[dict] = []
        self.on_candidate: Callable[[dict], None] | None = None
        self.on_closed: Callable[[str], None] | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task | None = None
        self._uid: str | None = None
        self._session_id: str | None = None
        self._peer_in = asyncio.Event()
        self._answer: asyncio.Future | None = None
        self._offer_msg: dict | None = None
        self._closed = False
        self._grace: asyncio.Task | None = None

    def _log(self, msg: str, *args) -> None:
        _LOGGER.debug("[%s] " + msg, self.serial[-6:], *args)

    async def connect(self, wake_timeout: float = 30.0) -> None:
        # Always, even when the last poll said "awake": the camera may have fallen asleep since.
        wake_error = ""
        try:
            await self.api.wake(self.serial)
        except (KiwibitError, aiohttp.ClientError, TimeoutError) as err:
            wake_error = f"; wake-up call failed: {str(err) or type(err).__name__}"
            self._log("wake-up call failed, trying anyway: %s", err)
        ticket = await self.api.webrtc_ticket(self.serial)
        data = ticket.get("data") or {}
        if ticket.get("result") != 0 or not data.get("accessToken"):
            raise CameraError(f"ticket failed: result={ticket.get('result')} {ticket.get('msg')}")
        self._uid = data["id"]
        self._ping_s = max(1.0, float(data.get("signalPingInterval") or 2))
        self._session_id = f"Android-{self._uid}-{int(time.time() * 1000)}"
        self.ice_servers = data.get("iceServer") or []
        server = str(data.get("signalServer") or "")
        parsed = urlparse(server if "://" in server else f"wss://{server}")
        if not parsed.hostname or not data.get("websocketPath"):
            raise CameraError("ticket without signaling server")
        if parsed.scheme not in ("wss", "https"):  # the access token goes over this connection
            raise CameraError("the cloud named a signaling server without encryption")
        url = f"wss://{parsed.hostname}:{data.get('signalPort') or parsed.port or 443}{data['websocketPath']}"
        if self._closed:
            raise CameraError("session closed")
        self._log("connecting %s", urlparse(url).hostname)
        self._ws = await self.api.session.ws_connect(url, timeout=aiohttp.ClientWSTimeout(ws_receive=None, ws_close=10))
        if self._closed:
            # Closed while connecting: drop the socket, or it would kick the newer session
            # (the cloud allows one connection per account id: JOIN_LIVE code 405).
            await self._ws.close()
            raise CameraError("session closed")
        self._reader = asyncio.create_task(self._read_loop())
        self._pinger = asyncio.create_task(self._ping_loop())

        await self._send({
            "method": "AUTH", "accessToken": data["accessToken"], "version": "0.0.1",
            "id": self._uid, "clientType": "app", "status": "normal",
        })
        try:
            await asyncio.wait_for(self._authed.wait(), timeout=5)
        except TimeoutError:
            self._log("no answer to AUTH, joining anyway")
        if self._auth_code not in (None, 0):
            raise CameraError(f"signal server refused the ticket (code {self._auth_code})")
        await self._send({
            "method": "JOIN_LIVE", "group": data.get("groupId") or self.serial,
            "role": data.get("role") or "viewer", "name": self._uid,
            "traceId": data.get("traceId") or f"trace-{int(time.time() * 1000)}",
            "traceparent": f"00-{os.urandom(16).hex()}-{os.urandom(8).hex()}-01",
            "recipientClientId": self.serial,
            "supportRtcConnectAcceleration": int(self.accel),
            "accessToken": data["accessToken"],
        })
        try:
            await asyncio.wait_for(self._peer_in.wait(), timeout=wake_timeout)
        except TimeoutError as err:
            raise CameraError(
                f"camera did not join in time (offline, asleep or busy; {self._join_answer}{wake_error})"
            ) from err
        if self._closed:
            raise CameraError("session closed")

    async def negotiate(self, offer_sdp: str, timeout: float = 30.0) -> str:
        """Send the browser's offer, return an answer the browser can apply."""
        self._answer = asyncio.get_running_loop().create_future()
        if self.accel:
            payload: dict | str = {"type": "offer", "sdp": build_camera_offer(offer_sdp)}
            version = "0.0.2"
        else:
            payload = base64.b64encode(json.dumps(
                {"type": "offer", "sdp": build_plain_offer(offer_sdp, self.codec)}, separators=(",", ":")
            ).encode()).decode()
            version = "0.0.1"
        self._offer_msg = {
            "method": "TRANSMIT", "messageType": "SDP_OFFER", "messagePayload": payload,
            "recipientClientId": self.serial, "senderClientId": self._uid,
            "sessionId": self._session_id, "viewerType": "a4x_sdk",
            "resolution": "auto", "version": version, "sdpMode": 0,
        }
        await self._send(self._offer_msg)
        try:
            answer = await asyncio.wait_for(self._answer, timeout=timeout)
        except TimeoutError as err:
            raise CameraError("camera did not answer the offer") from err
        return adapt_answer(answer, offer_sdp)

    async def add_candidate(self, candidate: str, sdp_mid: str | None, sdp_mline_index: int | None) -> None:
        candidate = clean_candidate(candidate)
        if not candidate:
            return
        payload = base64.b64encode(json.dumps(
            {"candidate": candidate, "sdpMid": sdp_mid, "sdpMLineIndex": sdp_mline_index},
            separators=(",", ":"),
        ).encode()).decode()
        await self._send({
            "method": "TRANSMIT", "messageType": "ICE_CANDIDATE", "messagePayload": payload,
            "recipientClientId": self.serial, "senderClientId": self._uid,
            "sessionId": self._session_id, "viewerType": "a4x_sdk", "version": "0.0.1",
        })

    @property
    def closed(self) -> bool:
        return self._closed

    async def close(self) -> None:
        self._closed = True
        # Wake up a connect()/negotiate() still waiting on this session.
        self._peer_in.set()
        self._authed.set()
        for task in (self._pinger, self._grace):
            if task:
                task.cancel()
        if self._answer and not self._answer.done():
            self._answer.set_exception(CameraError("session closed"))
        if self._reader:
            self._reader.cancel()
        if self._ws and not self._ws.closed:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass

    # --- internals ---------------------------------------------------------
    async def _send(self, obj: dict) -> None:
        if not self._ws or self._ws.closed:
            raise CameraError("signaling socket closed")
        await self._ws.send_str(json.dumps(obj, separators=(",", ":")))

    @staticmethod
    def _payload(msg: dict):
        p = msg.get("messagePayload")
        if isinstance(p, dict):
            return p
        if isinstance(p, str) and p:
            try:
                return json.loads(base64.b64decode(p + "=" * (-len(p) % 4)))
            except Exception:  # noqa: BLE001
                try:
                    return json.loads(p)
                except Exception:  # noqa: BLE001
                    return p
        return p

    async def _ping_loop(self) -> None:
        """The signal server expects frequent pings (signalPingInterval of the ticket)."""
        while self._ws and not self._ws.closed:
            try:
                await self._ws.ping()
            except (ConnectionError, RuntimeError):
                return
            await asyncio.sleep(self._ping_s)

    async def _offer_without_peer_in(self) -> None:
        """Joined, but no PEER_IN: some servers do not announce a camera that is already awake.

        If it does announce itself later, the offer is sent again.
        """
        await asyncio.sleep(PEER_IN_GRACE_S)
        self._peer_in.set()

    async def _read_loop(self) -> None:
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    self._handle(json.loads(msg.data))
                except Exception as err:  # noqa: BLE001
                    self._log("handler error: %r", err)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            self._log("read loop ended: %r", err)
        if not self._closed and self.on_closed:
            self.on_closed("signal socket closed")

    def _handle(self, msg: dict) -> None:
        method, mtype = msg.get("method"), msg.get("messageType")
        if method == "AUTH_RESPONSE":
            self._log("AUTH code=%s", msg.get("code"))
            self._auth_code = msg.get("code")
            self._authed.set()
        elif method == "JOIN_LIVE_RESPONSE":
            self._join_answer = f"join code {msg.get('code')} {msg.get('message') or ''}".rstrip()
            self._log("JOIN_LIVE code=%s %s", msg.get("code"), msg.get("message"))
            # Code 0: camera already awake. With connect acceleration the app offers right
            # away; newer signal servers never send PEER_IN for an awake camera.
            if msg.get("code") == 0 and not self._peer_in.is_set():
                if self.accel:
                    self._peer_in.set()
                else:
                    self._grace = asyncio.get_running_loop().create_task(self._offer_without_peer_in())
        elif method == "WEBRTC_CONFIG":
            self.ice_servers = msg.get("iceServers", self.ice_servers)
        elif method == "PEER_IN":
            self._log("camera joined")
            if self._peer_in.is_set() and self._offer_msg and self._answer and not self._answer.done():
                # A waking camera can announce itself twice; an offer sent after the first
                # PEER_IN is lost, so send it again.
                self._log("camera joined again: resending the offer")
                asyncio.get_running_loop().create_task(self._send(self._offer_msg))
            self._peer_in.set()
        elif method == "TRANSMIT" and mtype in ("SDP_ANSWER", "SDP_OFFER_RESPONSE"):
            p = self._payload(msg)
            sdp = p.get("sdp") if isinstance(p, dict) else None
            answer = decompress_answer(sdp) if isinstance(sdp, dict) else (sdp if isinstance(sdp, str) else None)
            if answer and self._answer and not self._answer.done():
                self._log("got answer (version %s)", msg.get("version"))
                self._answer.set_result(answer)
        elif method == "TRANSMIT" and mtype == "ICE_CANDIDATE":
            p = self._payload(msg)
            if isinstance(p, dict) and p.get("candidate") and self.on_candidate:
                self.on_candidate({
                    "candidate": p["candidate"],
                    "sdpMid": p.get("sdpMid"),
                    "sdpMLineIndex": p.get("sdpMLineIndex"),
                })
        elif method in ("PEER_OUT", "NEED_REAUTH"):
            self._log("%s reason=%s", method, msg.get("reason"))
            if self.on_closed:
                self.on_closed(method)
