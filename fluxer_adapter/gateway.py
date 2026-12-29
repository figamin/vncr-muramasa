"""
WebSocket Gateway client for self-hosted Fluxer instances (protocol v1).

Handles:
- Opcode 10 (Hello) -> periodic Opcode 1 (Heartbeat) & Opcode 11 (Heartbeat ACK)
- Opcode 2 (Identify)
- Opcode 6 (Resume) using saved session_id and sequence number
- Opcode 7 (Reconnect) and Opcode 9 (Invalid Session)
- Opcode 0 (Dispatch) forwarded to callback
- Automatic reconnect with bounded exponential backoff
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Dict, Optional

import aiohttp

from .http import FluxerHTTPClient

logger = logging.getLogger(__name__)

# Gateway opcodes
OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_PRESENCE_UPDATE = 3
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11

DispatchCallback = Callable[[str, Any], Awaitable[None]]


def _append_gateway_params(url: str) -> str:
    sep = "&" if "?" in url else "?"
    if "v=" in url:
        return url
    return f"{url}{sep}v=1&encoding=json"


class FluxerGateway:
    """Persistent WebSocket gateway client for Fluxer v1."""

    def __init__(
        self,
        http: FluxerHTTPClient,
        on_dispatch: DispatchCallback,
        *,
        intents: int = 0,
    ):
        self.http = http
        self.on_dispatch = on_dispatch
        self.intents = intents

        self.session_id: Optional[str] = None
        self.resume_gateway_url: Optional[str] = None
        self.sequence: Optional[int] = None

        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._last_ack = True
        self._closing = False
        self._can_resume = False

    async def resolve_gateway_url(self) -> str:
        if self._can_resume and self.resume_gateway_url:
            return _append_gateway_params(self.resume_gateway_url)
        await self.http.discover()
        if self.http.gateway_url:
            return _append_gateway_params(self.http.gateway_url)
        data = await self.http.get_gateway_bot()
        url = data.get("url")
        if not url:
            raise RuntimeError("Fluxer /gateway/bot did not return a WebSocket URL.")
        self.http.gateway_url = str(url)
        return _append_gateway_params(str(url))

    async def send_json(self, payload: Dict[str, Any]) -> None:
        if self._ws is not None and not self._ws.closed:
            await self._ws.send_json(payload)

    async def _send_identify(self) -> None:
        d: Dict[str, Any] = {
            "token": self.http.token,
            "properties": {
                "os": "linux",
                "browser": "muramasa",
                "device": "muramasa",
            },
        }
        if self.intents:
            d["intents"] = int(self.intents)
        await self.send_json({"op": OP_IDENTIFY, "d": d})

    async def _send_resume(self) -> None:
        await self.send_json(
            {
                "op": OP_RESUME,
                "d": {
                    "token": self.http.token,
                    "session_id": self.session_id,
                    "seq": self.sequence,
                },
            }
        )

    async def _heartbeat_loop(self, interval_ms: int) -> None:
        interval = max(float(interval_ms) / 1000.0, 1.0)
        try:
            while not self._closing and self._ws is not None and not self._ws.closed:
                await asyncio.sleep(interval)
                if not self._last_ack:
                    logger.warning("Fluxer gateway missed heartbeat ACK; reconnecting.")
                    await self._ws.close(code=4000)
                    return
                self._last_ack = False
                await self.send_json({"op": OP_HEARTBEAT, "d": self.sequence})
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("Fluxer heartbeat loop stopped: %s", exc)

    def _stop_heartbeat(self) -> None:
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
        self._heartbeat_task = None

    async def handle_payload(self, payload: Dict[str, Any]) -> Optional[str]:
        """Process one decoded gateway payload.

        Returns ``'reconnect'`` if the caller should drop and reconnect.
        """
        op = payload.get("op")
        data = payload.get("d")
        seq = payload.get("s")
        event_name = payload.get("t")

        if seq is not None:
            self.sequence = int(seq)

        if op == OP_HELLO:
            interval_ms = int((data or {}).get("heartbeat_interval", 45000))
            self._last_ack = True
            self._stop_heartbeat()
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(interval_ms)
            )
            if self._can_resume and self.session_id:
                logger.info("Resuming Fluxer gateway session %s", self.session_id)
                await self._send_resume()
            else:
                await self._send_identify()
            return None

        if op == OP_HEARTBEAT_ACK:
            self._last_ack = True
            return None

        if op == OP_HEARTBEAT:
            await self.send_json({"op": OP_HEARTBEAT, "d": self.sequence})
            return None

        if op == OP_RECONNECT:
            logger.info("Fluxer gateway requested reconnect.")
            self._can_resume = bool(self.session_id)
            return "reconnect"

        if op == OP_INVALID_SESSION:
            resumable = bool(data)
            logger.warning("Fluxer gateway invalid session (resumable=%s).", resumable)
            if not resumable:
                self.session_id = None
                self.sequence = None
                self._can_resume = False
                await asyncio.sleep(1.0)
            else:
                self._can_resume = bool(self.session_id)
            return "reconnect"

        if op == OP_DISPATCH and event_name:
            if event_name == "READY" and isinstance(data, dict):
                self.session_id = data.get("session_id")
                if data.get("resume_gateway_url"):
                    self.resume_gateway_url = str(data["resume_gateway_url"])
                self._can_resume = bool(self.session_id)
            try:
                await self.on_dispatch(event_name, data)
            except Exception as exc:
                logger.error(
                    "Error handling Fluxer dispatch event %s: %s",
                    event_name,
                    exc,
                    exc_info=True,
                )
            return None

        return None

    async def run(self) -> None:
        """Connect and maintain the WebSocket gateway loop until close() is called."""
        self._closing = False
        backoff = 1.0

        while not self._closing:
            try:
                gw_url = await self.resolve_gateway_url()
                session = await self.http.ensure_session()
                logger.info("Connecting to Fluxer gateway: %s", gw_url)
                async with session.ws_connect(gw_url, heartbeat=None) as ws:
                    self._ws = ws
                    backoff = 1.0
                    async for msg in ws:
                        if self._closing:
                            break
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                payload = json.loads(msg.data)
                            except json.JSONDecodeError:
                                continue
                            action = await self.handle_payload(payload)
                            if action == "reconnect":
                                await ws.close()
                                break
                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            break
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Fluxer gateway connection error: %s", exc)
            finally:
                self._stop_heartbeat()
                self._ws = None

            if not self._closing:
                logger.info("Reconnecting to Fluxer gateway in %.1fs...", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 60.0)

    async def close(self) -> None:
        self._closing = True
        self._stop_heartbeat()
        if self._ws is not None and not self._ws.closed:
            await self._ws.close(code=1000)
