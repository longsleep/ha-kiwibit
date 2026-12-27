"""Async client for the Kiwibit cloud API (A4x/Addx platform).

Adapted from maxeo/ha-vicohome (MIT) for Kiwibit accounts.
Endpoints come from dydx/vico-cli and averagenative/vicolocal (both MIT).
Every call is a JSON POST; the session token goes in the Authorization header.
Responses are {"result": int, "msg": str, "data": ...}; result 0 means success.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Result codes that mean "log in again": -1024 kicked by another login,
# -1025/-1026/-1027 token missing/invalid/expired.
AUTH_ERRORS = {-1024, -1025, -1026, -1027}
# Login codes that mean wrong credentials (-1001: account not registered). Any other refusal, such as a rate
# limit, is temporary: asking the user for the password would not help.
LOGIN_FAILED = {-1001, -1002, -1003, -1004, -1005}

# App identity of the Kiwibit app on the shared A4x/Addx platform.
APP_INFO = {
    "appName": "Kiwibit",
    "appType": "Android",
    "bundle": "com.kb.kiwibit",
    "channelId": 1000,
    "tenantId": "kiwibit",
    "version": 3022,
    "versionName": "3022",
}


def bearer(token: str) -> str:
    """Authorization value, whether or not the login already returned the scheme."""
    token = token.strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    return f"Bearer {token}"


def normalize_event(ev: dict) -> dict:
    """Items of /newselectlibrary/newevent, with the field names of /newselectlibrary."""
    out = dict(ev)
    if out.get("timestamp") is None:
        out["timestamp"] = ev.get("startTime")
    if not out.get("traceId"):
        ident = ev.get("videoEventKey") or f"{ev.get('serialNumber')}-{ev.get('startTime')}"
        out["traceId"] = re.sub(r"[^A-Za-z0-9_-]", "_", str(ident))[-80:]
    if out.get("period") is None:
        try:
            span = float(ev["endTime"]) - float(ev["startTime"])
            out["period"] = span / 1000 if float(ev["startTime"]) > 1e12 else span
        except (KeyError, TypeError, ValueError):
            pass
    return out


class KiwibitError(Exception):
    """API call returned a non-zero result."""

    def __init__(self, result: Any, msg: str = "", path: str = "") -> None:
        super().__init__(f"{path}: result={result} msg={msg}")
        self.result = result
        self.msg = msg


class KiwibitAuthError(KiwibitError):
    """Login rejected (wrong credentials)."""


class KiwibitApi:
    """Minimal async Kiwibit client."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        region: str = "eu",
        country: str = "DE",
        language: str = "de",
    ) -> None:
        self._session = session
        self._email = email
        self._password = password
        self.base = f"https://api-{region}.kiwibit.com"
        self.country = country
        self.language = language
        self._token: str | None = None
        self._login_lock = asyncio.Lock()
        # "classic" or "newevent" once one of the two library calls has returned items.
        self._library_mode: str | None = None
        self._recent: dict[str, dict] = {}
        # traceId -> picture of the bird, and how often it was looked for.
        self._bird_images: dict[str, str] = {}
        self._bird_tries: dict[str, int] = {}

    @property
    def session(self) -> aiohttp.ClientSession:
        """The shared aiohttp session (also used for the signaling websocket)."""
        return self._session

    # --- transport ---------------------------------------------------------
    async def login(self) -> None:
        """Log in and keep the token. Each login kicks other sessions of the account."""
        resp = await self._request(
            "/account/login",
            {**self._ctx(), "email": self._email, "password": self._password, "loginType": 0},
            auth=False,
        )
        result = resp.get("result")
        if result != 0:
            _LOGGER.warning("Kiwibit login refused: result=%s msg=%s", result, resp.get("msg"))
            error = KiwibitAuthError if result in LOGIN_FAILED else KiwibitError
            raise error(result, resp.get("msg", ""), "/account/login")
        token = (resp.get("data") or {}).get("token")
        token = token.get("token") if isinstance(token, dict) else token
        if not token:
            raise KiwibitError(result, "login answer without token", "/account/login")
        self._token = bearer(token)

    async def _request(self, path: str, body: dict, auth: bool = True) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if auth:
            headers["Authorization"] = self._token or ""
        async with self._session.post(
            self.base + path,
            json=body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=20),
            allow_redirects=False,  # a followed redirect would hand the password or token to the other address
        ) as resp:
            resp.raise_for_status()
            if resp.status >= 300:
                raise KiwibitError(resp.status, "redirect refused", path)
            return await resp.json(content_type=None)

    async def _replace_token(self, token: str | None) -> None:
        """Log in unless a concurrent call already replaced `token`: a second login would end that new session."""
        async with self._login_lock:
            if self._token == token:
                await self.login()

    async def post_raw(self, path: str, body: dict) -> dict:
        """POST with automatic (re)login; returns the whole envelope."""
        if not self._token:
            await self._replace_token(None)
        token = self._token
        resp = await self._request(path, body)
        if resp.get("result") in AUTH_ERRORS:
            _LOGGER.debug("Token rejected on %s (%s), logging in again", path, resp.get("result"))
            await self._replace_token(token)
            resp = await self._request(path, body)
        return resp

    async def post(self, path: str, body: dict) -> Any:
        """POST and return `data`, raising KiwibitError on a non-zero result."""
        resp = await self.post_raw(path, body)
        if resp.get("result") != 0:
            raise KiwibitError(resp.get("result"), resp.get("msg", ""), path)
        return resp.get("data")

    def _ctx(self) -> dict:
        return {"app": APP_INFO, "countryNo": self.country, "language": self.language}

    @staticmethod
    def _as_list(data: Any) -> list:
        if isinstance(data, dict):
            return data.get("list") or []
        return data or []

    # --- reads -------------------------------------------------------------
    async def devices(self) -> list[dict]:
        """All cameras visible to the account (owned and shared)."""
        return self._as_list(await self.post("/device/listuserdevices", self._ctx()))

    async def device(self, serial: str) -> dict:
        """Details of one camera."""
        return await self.post("/device/selectsingledevice", {**self._ctx(), "serialNumber": serial}) or {}

    async def settings(self, serial: str) -> dict[str, Any]:
        """Settings and live attributes of one camera, name -> value."""
        body = {**self._ctx(), "serialNumber": serial, "returnModifiableAttributes": True,
                "returnFixedAttributes": True, "returnRealTimeAttributes": True}
        out: dict[str, Any] = {}
        for group in (await self.post("/device/getDeviceAttributes", body) or {}).values():
            for item in group if isinstance(group, list) else []:
                if isinstance(item, dict) and item.get("name"):
                    value = item.get("value")
                    out.setdefault(item["name"], value.get("text") if isinstance(value, dict) else value)
        return out

    async def bird_summary(self, serial: str, days: int) -> dict[str, Any]:
        """Visits and species the cloud has counted for this account."""
        now = int(time.time())
        data = await self.post("/library/queryBirdSummary", {
            **self._ctx(), "serialNumber": serial, "startTimestamp": now - days * 86400, "endTimestamp": now,
        }) or {}
        return {k: data.get(k) for k in ("visitCount", "speciesCount") if k in data}

    async def cover_images(self) -> list[dict]:
        """Latest cover image per camera, without waking it.

        Items: {serialNumber, lastPushImageUrl, lastPushTime}.
        """
        body = {**self._ctx(), "tenantId": APP_INFO["tenantId"]}
        return self._as_list(await self.post("/device/devicePushImage", body))

    async def library(
        self,
        serials: list[str] | None = None,
        start: int | None = None,
        end: int | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> list[dict]:
        """Cloud event recordings, newest first.

        Two calls exist on the platform. The classic one carries traceId and the recognised
        species; the Kiwibit app itself uses /newevent. The first that returns items is kept.
        """
        now = int(time.time())
        window = {
            "startTimestamp": start if start is not None else now - 7 * 86400,
            "endTimestamp": end if end is not None else now,
            "from": offset,
            "to": offset + limit,
        }
        items: list[dict] = []
        error: KiwibitError | None = None
        if self._library_mode != "newevent":
            try:
                items = self._as_list(await self.post(
                    "/library/newselectlibrary", {**self._ctx(), **window, "serialNumbers": serials or []},
                ))
                if items:
                    self._library_mode = "classic"
            except KiwibitAuthError:
                raise
            except KiwibitError as err:
                if self._library_mode == "classic":
                    raise
                error = err
        if not items and self._library_mode != "classic":
            try:
                items = await self._new_events(serials, window)
                if items:
                    self._library_mode = "newevent"
            except KiwibitAuthError:
                raise
            except KiwibitError as err:
                if self._library_mode == "newevent" or error is not None:
                    raise
        items = [normalize_event(ev) for ev in items if isinstance(ev, dict)]
        if self._library_mode == "classic":
            await self._add_bird_images(items, serials, window)
        for ev in items:
            self._recent.pop(ev["traceId"], None)
            self._recent[ev["traceId"]] = ev
        while len(self._recent) > 1000:
            self._recent.pop(next(iter(self._recent)))
        return items

    async def _new_events(self, serials: list[str] | None, window: dict) -> list[dict]:
        return self._as_list(await self.post("/library/newselectlibrary/newevent", {
            **self._ctx(), **window, "serialNumber": serials or [],
            "marked": 0, "missing": 0, "highFramerate": 0, "tags": [], "doorbellTags": [],
            "objectNames": [], "deviceCallEventTag": "", "serialNumberToActivityZone": {},
        }))

    async def _add_bird_images(self, items: list[dict], serials: list[str] | None, window: dict) -> None:
        """Some birds have no keyshot; the app's event list still has a picture cropped to each bird."""
        wanted = [
            ev["traceId"] for ev in items
            if ev.get("traceId") and ev.get("subcategoryInfoList") and not ev.get("keyshots")
            and ev["traceId"] not in self._bird_images and self._bird_tries.get(ev["traceId"], 0) < 5
        ]
        if wanted:
            for trace in wanted:
                self._bird_tries[trace] = self._bird_tries.get(trace, 0) + 1
            try:
                for ev in await self._new_events(serials, window):
                    if isinstance(ev, dict) and ev.get("birdImageUrl"):
                        for trace in str(ev.get("traceIds") or "").split(","):
                            self._bird_images[trace.strip()] = ev["birdImageUrl"]
            except KiwibitAuthError:
                raise
            except KiwibitError as err:
                _LOGGER.debug("Bird pictures not available: %s", err)
        for ev in items:
            if url := self._bird_images.get(ev.get("traceId")):
                ev.setdefault("birdImageUrl", url)
        for memory in (self._bird_images, self._bird_tries):
            while len(memory) > 1000:
                memory.pop(next(iter(memory)))

    def recent(self, trace_id: str) -> dict:
        """A library item as last read, without asking the cloud."""
        return self._recent.get(trace_id, {})

    async def event(self, trace_id: str) -> dict:
        """One library item by traceId, with freshly signed image/video URLs when possible."""
        if self._library_mode != "newevent":
            try:
                data = await self.post("/library/newselectsinglelibrary", {**self._ctx(), "traceId": trace_id})
                if isinstance(data, dict) and "list" in data:
                    data = (data.get("list") or [None])[0]
                if data:
                    data = normalize_event(data)
                    if url := self._bird_images.get(trace_id):
                        data.setdefault("birdImageUrl", url)
                    return data
            except KiwibitAuthError:
                raise
            except KiwibitError as err:
                _LOGGER.debug("Single event not available: %s", err)
        return self._recent.get(trace_id, {})

    async def wake(self, serial: str) -> None:
        """Wake a sleeping battery camera (only used when a live view is opened)."""
        await self.post("/device/wakeupDevice", {**self._ctx(), "serialNumber": serial})

    async def webrtc_ticket(self, serial: str) -> dict:
        """Live-view ticket: accessToken, signal server, TURN servers (whole envelope)."""
        body = {
            **self._ctx(),
            "serialNumber": serial,
            "supportUnlimitedWebsocket": True,
            "verifyDormancyStatus": True,
            "verify4GVIPStatus": True,
            "needWakeupDevice": False,
        }
        return await self.post_raw("/device/getWebrtcTicket", body)
