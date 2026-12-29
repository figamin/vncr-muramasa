"""
Async HTTP REST client for self-hosted Fluxer instances.

Supports:
- Instance discovery via ``GET /.well-known/fluxer`` (falling back to ``<url>/v1``).
- Bot token authentication (``Authorization: Bot <token>``).
- Automatic 429 rate-limit retry with bounded backoff.
- Multipart file uploads (``discord.File``) and embed serialization (``discord.Embed``).
- Route-object compatibility shim so ``bot.http.request(discord.http.Route(...))``
  in existing cogs degrades cleanly without crashing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
from typing import Any, Dict, List, Optional, Sequence, Union

import aiohttp

try:
    import discord
except ImportError:  # pragma: no cover
    discord = None  # type: ignore

logger = logging.getLogger(__name__)


class FluxerHTTPException(Exception):
    """Raised when a Fluxer REST API call returns a non-2xx response."""

    def __init__(
        self,
        status: int,
        message: str = "",
        *,
        code: Any = None,
        data: Any = None,
        method: str = "",
        path: str = "",
    ):
        self.status = status
        self.text = message
        self.code = code
        self.data = data
        self.method = method
        self.path = path
        super().__init__(f"Fluxer HTTP {status} ({method} {path}): {message}")


def _serialize_embed(embed: Any) -> Dict[str, Any]:
    if embed is None:
        return {}
    if hasattr(embed, "to_dict"):
        return embed.to_dict()
    if isinstance(embed, dict):
        return embed
    return {}


def _build_message_payload(
    *,
    content: Optional[str] = None,
    embed: Any = None,
    embeds: Optional[Sequence[Any]] = None,
    reference: Any = None,
    allowed_mentions: Any = None,
    suppress_embeds: bool = False,
    flags: Optional[int] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    if content is not None:
        payload["content"] = str(content)
    all_embeds: List[Dict[str, Any]] = []
    if embed is not None:
        e = _serialize_embed(embed)
        if e:
            all_embeds.append(e)
    if embeds:
        for em in embeds:
            e = _serialize_embed(em)
            if e:
                all_embeds.append(e)
    if all_embeds:
        payload["embeds"] = all_embeds
    if reference is not None:
        msg_id = getattr(reference, "message_id", None) or getattr(reference, "id", None)
        ch_id = getattr(reference, "channel_id", None)
        if msg_id is not None:
            ref: Dict[str, Any] = {"message_id": str(msg_id)}
            if ch_id is not None:
                ref["channel_id"] = str(ch_id)
            fail_if = getattr(reference, "fail_if_not_exists", None)
            if fail_if is not None:
                ref["fail_if_not_exists"] = bool(fail_if)
            payload["message_reference"] = ref
    if allowed_mentions is not None and hasattr(allowed_mentions, "to_dict"):
        payload["allowed_mentions"] = allowed_mentions.to_dict()
    if suppress_embeds:
        flags = (flags or 0) | (1 << 2)
    if flags is not None:
        payload["flags"] = int(flags)
    return payload


def _build_form_data(payload: Dict[str, Any], files: Sequence[Any]) -> aiohttp.FormData:
    form = aiohttp.FormData()
    form.add_field("payload_json", json.dumps(payload), content_type="application/json")
    for idx, f in enumerate(files):
        fp = getattr(f, "fp", None)
        filename = getattr(f, "filename", f"file_{idx}")
        if fp is None:
            continue
        try:
            pos = fp.tell()
            data = fp.read()
            fp.seek(pos)
        except Exception:
            data = fp.read()
        form.add_field(
            f"files[{idx}]",
            data,
            filename=filename,
            content_type="application/octet-stream",
        )
    return form


def _encode_emoji(emoji: Any) -> str:
    if isinstance(emoji, str):
        return urllib.parse.quote(emoji, safe="")
    name = getattr(emoji, "name", None)
    eid = getattr(emoji, "id", None)
    if eid:
        return urllib.parse.quote(f"{name}:{eid}", safe="")
    if name:
        return urllib.parse.quote(str(name), safe="")
    return urllib.parse.quote(str(emoji), safe="")


class FluxerHTTPClient:
    """Async REST client for self-hosted Fluxer."""

    MAX_RETRIES = 4

    def __init__(
        self,
        token: str,
        api_url: str,
        gateway_url: Optional[str] = None,
        *,
        session: Optional[aiohttp.ClientSession] = None,
        timeout: float = 30.0,
    ):
        self.token = token.strip()
        self.raw_api_url = (api_url or "").strip().rstrip("/")
        self.api_base: str = self.raw_api_url
        self.gateway_url: Optional[str] = (gateway_url or "").strip() or None
        self._session = session
        self._owns_session = session is None
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._discovered = False

    @property
    def headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bot {self.token}",
            "User-Agent": "MuramasaBot (https://github.com/figamin/vncr-muramasa)",
        }

    async def ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()

    async def discover(self) -> Dict[str, Any]:
        """Resolve REST base URL (/v1) and Gateway URL from a self-hosted Fluxer instance."""
        if self._discovered:
            return {"api_base": self.api_base, "gateway_url": self.gateway_url}

        if not self.raw_api_url:
            raise ValueError(
                "FLUXER_API_URL is required for self-hosted Fluxer instances."
            )

        # If operator already supplied a /v1 URL, use it directly.
        if self.raw_api_url.endswith("/v1") or self.raw_api_url.endswith("/api/v1"):
            self.api_base = self.raw_api_url
            self._discovered = True
            return {"api_base": self.api_base, "gateway_url": self.gateway_url}

        # Try /.well-known/fluxer discovery on the instance origin.
        session = await self.ensure_session()
        discovery_url = f"{self.raw_api_url}/.well-known/fluxer"
        try:
            async with session.get(discovery_url) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    endpoints = data.get("endpoints") if isinstance(data, dict) else None
                    if isinstance(endpoints, dict):
                        api_public = (endpoints.get("api_public") or "").rstrip("/")
                        if api_public:
                            if not api_public.endswith("/v1"):
                                api_public = f"{api_public}/v1"
                            self.api_base = api_public
                        if not self.gateway_url and endpoints.get("gateway"):
                            self.gateway_url = str(endpoints["gateway"])
                        logger.info(
                            "Discovered Fluxer endpoints: api_base=%s gateway=%s",
                            self.api_base,
                            self.gateway_url,
                        )
                        self._discovered = True
                        return {"api_base": self.api_base, "gateway_url": self.gateway_url}
        except Exception as exc:
            logger.debug("Fluxer discovery at %s failed (%s); falling back to /v1", discovery_url, exc)

        self.api_base = f"{self.raw_api_url}/v1"
        self._discovered = True
        return {"api_base": self.api_base, "gateway_url": self.gateway_url}

    async def request(
        self,
        method_or_route: Any,
        path: Optional[str] = None,
        *,
        json_data: Any = None,
        form_data: Optional[aiohttp.FormData] = None,
        params: Optional[Dict[str, Any]] = None,
        reason: Optional[str] = None,
        **kwargs: Any,
    ) -> Any:
        """Perform an authenticated REST request against Fluxer.

        Also accepts a ``discord.http.Route`` object as the first argument so
        direct ``bot.http.request(Route(...))`` calls from cogs stay safe.
        """
        if path is None and hasattr(method_or_route, "method") and hasattr(method_or_route, "url"):
            # Compatibility shim for discord.http.Route
            method = str(method_or_route.method).upper()
            route_path = str(getattr(method_or_route, "path", "") or "")
            # Replace discord Route base if present
            if route_path.startswith("/"):
                path = route_path
            else:
                parsed = urllib.parse.urlparse(str(method_or_route.url))
                path = parsed.path
            # Strip /api/v10 style prefix if discord Route inserted one
            for prefix in ("/api/v10", "/api/v9", "/v10", "/v9"):
                if path.startswith(prefix + "/"):
                    path = path[len(prefix):]
                    break
            if "json" in kwargs and json_data is None:
                json_data = kwargs.pop("json")
            if "reason" in kwargs and reason is None:
                reason = kwargs.pop("reason")
            if "params" in kwargs and params is None:
                params = kwargs.pop("params")
        else:
            method = str(method_or_route).upper()
            path = str(path or "")

        if not self._discovered:
            await self.discover()

        url = path if path.startswith("http") else f"{self.api_base}/{path.lstrip('/')}"
        headers = self.headers
        if reason:
            headers["X-Audit-Log-Reason"] = urllib.parse.quote(str(reason), safe="")

        session = await self.ensure_session()

        clean_params = None
        if params:
            clean_params = {k: str(v) for k, v in params.items() if v is not None}

        last_exc: Optional[Exception] = None
        for attempt in range(self.MAX_RETRIES + 1):
            req_kwargs: Dict[str, Any] = {"headers": headers, "params": clean_params}
            if form_data is not None:
                req_kwargs["data"] = form_data
            elif json_data is not None:
                req_kwargs["json"] = json_data

            try:
                async with session.request(method, url, **req_kwargs) as resp:
                    if resp.status == 204:
                        return None

                    if resp.status == 429:
                        retry_after = 1.0
                        try:
                            body = await resp.json(content_type=None)
                            if isinstance(body, dict) and "retry_after" in body:
                                retry_after = float(body["retry_after"])
                        except Exception:
                            hdr = resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Reset-After")
                            if hdr:
                                try:
                                    retry_after = float(hdr)
                                except ValueError:
                                    pass
                        retry_after = min(max(retry_after, 0.1), 30.0)
                        if attempt < self.MAX_RETRIES:
                            logger.warning(
                                "Fluxer 429 on %s %s; retrying in %.2fs (attempt %d/%d)",
                                method,
                                path,
                                retry_after,
                                attempt + 1,
                                self.MAX_RETRIES,
                            )
                            await asyncio.sleep(retry_after)
                            continue
                        raise FluxerHTTPException(429, "Rate limited", method=method, path=path)

                    raw_text = await resp.text()
                    data: Any = None
                    if raw_text:
                        try:
                            data = json.loads(raw_text)
                        except json.JSONDecodeError:
                            data = raw_text

                    if 200 <= resp.status < 300:
                        return data

                    code = data.get("code") if isinstance(data, dict) else None
                    msg = (
                        data.get("message", raw_text)
                        if isinstance(data, dict)
                        else raw_text
                    )
                    raise FluxerHTTPException(
                        resp.status,
                        str(msg),
                        code=code,
                        data=data,
                        method=method,
                        path=path,
                    )
            except aiohttp.ClientError as exc:
                last_exc = exc
                if attempt < self.MAX_RETRIES:
                    await asyncio.sleep(0.5 * (2 ** attempt))
                    continue
                raise FluxerHTTPException(0, str(exc), method=method, path=path) from exc

        raise last_exc or FluxerHTTPException(0, "Request failed", method=method, path=path)

    # ── Gateway & Users ──────────────────────────────────────────────────────

    async def get_gateway_bot(self) -> Dict[str, Any]:
        return await self.request("GET", "/gateway/bot") or {}

    async def get_current_user(self) -> Dict[str, Any]:
        return await self.request("GET", "/users/@me") or {}

    async def get_user(self, user_id: Union[int, str]) -> Dict[str, Any]:
        return await self.request("GET", f"/users/{user_id}") or {}

    async def create_dm(self, recipient_id: Union[int, str]) -> Dict[str, Any]:
        return await self.request(
            "POST", "/users/@me/channels", json_data={"recipient_id": str(recipient_id)}
        ) or {}

    async def get_current_user_guilds(self) -> List[Dict[str, Any]]:
        res = await self.request("GET", "/users/@me/guilds")
        return res if isinstance(res, list) else []

    # ── Guilds ───────────────────────────────────────────────────────────────

    async def get_guild(self, guild_id: Union[int, str]) -> Dict[str, Any]:
        return await self.request("GET", f"/guilds/{guild_id}") or {}

    async def get_guild_channels(self, guild_id: Union[int, str]) -> List[Dict[str, Any]]:
        res = await self.request("GET", f"/guilds/{guild_id}/channels")
        return res if isinstance(res, list) else []

    async def get_guild_members(
        self,
        guild_id: Union[int, str],
        *,
        limit: int = 1000,
        after: Optional[Union[int, str]] = None,
    ) -> List[Dict[str, Any]]:
        res = await self.request(
            "GET",
            f"/guilds/{guild_id}/members",
            params={"limit": limit, "after": after},
        )
        return res if isinstance(res, list) else []

    async def get_guild_member(
        self, guild_id: Union[int, str], user_id: Union[int, str]
    ) -> Dict[str, Any]:
        return await self.request("GET", f"/guilds/{guild_id}/members/{user_id}") or {}

    async def modify_guild_member(
        self,
        guild_id: Union[int, str],
        user_id: Union[int, str],
        payload: Dict[str, Any],
        *,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.request(
            "PATCH",
            f"/guilds/{guild_id}/members/{user_id}",
            json_data=payload,
            reason=reason,
        ) or {}

    async def add_member_role(
        self,
        guild_id: Union[int, str],
        user_id: Union[int, str],
        role_id: Union[int, str],
        *,
        reason: Optional[str] = None,
    ) -> None:
        await self.request(
            "PUT",
            f"/guilds/{guild_id}/members/{user_id}/roles/{role_id}",
            reason=reason,
        )

    async def remove_member_role(
        self,
        guild_id: Union[int, str],
        user_id: Union[int, str],
        role_id: Union[int, str],
        *,
        reason: Optional[str] = None,
    ) -> None:
        await self.request(
            "DELETE",
            f"/guilds/{guild_id}/members/{user_id}/roles/{role_id}",
            reason=reason,
        )

    async def kick_member(
        self,
        guild_id: Union[int, str],
        user_id: Union[int, str],
        *,
        reason: Optional[str] = None,
    ) -> None:
        await self.request(
            "DELETE", f"/guilds/{guild_id}/members/{user_id}", reason=reason
        )

    async def ban_member(
        self,
        guild_id: Union[int, str],
        user_id: Union[int, str],
        *,
        delete_message_seconds: int = 0,
        reason: Optional[str] = None,
    ) -> None:
        await self.request(
            "PUT",
            f"/guilds/{guild_id}/bans/{user_id}",
            json_data={"delete_message_seconds": delete_message_seconds},
            reason=reason,
        )

    # ── Roles & Emojis ───────────────────────────────────────────────────────

    async def get_guild_roles(self, guild_id: Union[int, str]) -> List[Dict[str, Any]]:
        res = await self.request("GET", f"/guilds/{guild_id}/roles")
        return res if isinstance(res, list) else []

    async def create_guild_role(
        self,
        guild_id: Union[int, str],
        payload: Dict[str, Any],
        *,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.request(
            "POST", f"/guilds/{guild_id}/roles", json_data=payload, reason=reason
        ) or {}

    async def modify_guild_role(
        self,
        guild_id: Union[int, str],
        role_id: Union[int, str],
        payload: Dict[str, Any],
        *,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.request(
            "PATCH",
            f"/guilds/{guild_id}/roles/{role_id}",
            json_data=payload,
            reason=reason,
        ) or {}

    async def delete_guild_role(
        self,
        guild_id: Union[int, str],
        role_id: Union[int, str],
        *,
        reason: Optional[str] = None,
    ) -> None:
        await self.request(
            "DELETE", f"/guilds/{guild_id}/roles/{role_id}", reason=reason
        )

    async def get_guild_emojis(self, guild_id: Union[int, str]) -> List[Dict[str, Any]]:
        res = await self.request("GET", f"/guilds/{guild_id}/emojis")
        return res if isinstance(res, list) else []

    # ── Channels ─────────────────────────────────────────────────────────────

    async def create_guild_channel(
        self,
        guild_id: Union[int, str],
        payload: Dict[str, Any],
        *,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.request(
            "POST", f"/guilds/{guild_id}/channels", json_data=payload, reason=reason
        ) or {}

    async def get_channel(self, channel_id: Union[int, str]) -> Dict[str, Any]:
        return await self.request("GET", f"/channels/{channel_id}") or {}

    async def modify_channel(
        self,
        channel_id: Union[int, str],
        payload: Dict[str, Any],
        *,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.request(
            "PATCH", f"/channels/{channel_id}", json_data=payload, reason=reason
        ) or {}

    async def delete_channel(
        self, channel_id: Union[int, str], *, reason: Optional[str] = None
    ) -> None:
        await self.request("DELETE", f"/channels/{channel_id}", reason=reason)

    # ── Messages ─────────────────────────────────────────────────────────────

    async def get_messages(
        self,
        channel_id: Union[int, str],
        *,
        limit: int = 50,
        before: Optional[Union[int, str]] = None,
        after: Optional[Union[int, str]] = None,
        around: Optional[Union[int, str]] = None,
    ) -> List[Dict[str, Any]]:
        res = await self.request(
            "GET",
            f"/channels/{channel_id}/messages",
            params={"limit": limit, "before": before, "after": after, "around": around},
        )
        return res if isinstance(res, list) else []

    async def get_message(
        self, channel_id: Union[int, str], message_id: Union[int, str]
    ) -> Dict[str, Any]:
        return await self.request(
            "GET", f"/channels/{channel_id}/messages/{message_id}"
        ) or {}

    async def send_message(
        self,
        channel_id: Union[int, str],
        *,
        content: Optional[str] = None,
        embed: Any = None,
        embeds: Optional[Sequence[Any]] = None,
        file: Any = None,
        files: Optional[Sequence[Any]] = None,
        reference: Any = None,
        allowed_mentions: Any = None,
        suppress_embeds: bool = False,
        flags: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload = _build_message_payload(
            content=content,
            embed=embed,
            embeds=embeds,
            reference=reference,
            allowed_mentions=allowed_mentions,
            suppress_embeds=suppress_embeds,
            flags=flags,
        )
        all_files: List[Any] = []
        if file is not None:
            all_files.append(file)
        if files:
            all_files.extend(files)

        if all_files:
            form = _build_form_data(payload, all_files)
            return await self.request(
                "POST", f"/channels/{channel_id}/messages", form_data=form
            ) or {}
        return await self.request(
            "POST", f"/channels/{channel_id}/messages", json_data=payload
        ) or {}

    async def edit_message(
        self,
        channel_id: Union[int, str],
        message_id: Union[int, str],
        *,
        content: Optional[str] = None,
        embed: Any = None,
        embeds: Optional[Sequence[Any]] = None,
        file: Any = None,
        files: Optional[Sequence[Any]] = None,
        allowed_mentions: Any = None,
        flags: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload = _build_message_payload(
            content=content,
            embed=embed,
            embeds=embeds,
            allowed_mentions=allowed_mentions,
            flags=flags,
        )
        all_files: List[Any] = []
        if file is not None:
            all_files.append(file)
        if files:
            all_files.extend(files)

        if all_files:
            form = _build_form_data(payload, all_files)
            return await self.request(
                "PATCH",
                f"/channels/{channel_id}/messages/{message_id}",
                form_data=form,
            ) or {}
        return await self.request(
            "PATCH",
            f"/channels/{channel_id}/messages/{message_id}",
            json_data=payload,
        ) or {}

    async def delete_message(
        self,
        channel_id: Union[int, str],
        message_id: Union[int, str],
        *,
        reason: Optional[str] = None,
    ) -> None:
        await self.request(
            "DELETE",
            f"/channels/{channel_id}/messages/{message_id}",
            reason=reason,
        )

    async def bulk_delete_messages(
        self,
        channel_id: Union[int, str],
        message_ids: Sequence[Union[int, str]],
        *,
        reason: Optional[str] = None,
    ) -> None:
        await self.request(
            "POST",
            f"/channels/{channel_id}/messages/bulk-delete",
            json_data={"messages": [str(m) for m in message_ids]},
            reason=reason,
        )

    async def get_pins(self, channel_id: Union[int, str]) -> List[Dict[str, Any]]:
        res = await self.request("GET", f"/channels/{channel_id}/pins")
        return res if isinstance(res, list) else []

    async def pin_message(
        self, channel_id: Union[int, str], message_id: Union[int, str]
    ) -> None:
        await self.request("PUT", f"/channels/{channel_id}/pins/{message_id}")

    async def unpin_message(
        self, channel_id: Union[int, str], message_id: Union[int, str]
    ) -> None:
        await self.request("DELETE", f"/channels/{channel_id}/pins/{message_id}")

    # ── Reactions ────────────────────────────────────────────────────────────

    async def add_reaction(
        self,
        channel_id: Union[int, str],
        message_id: Union[int, str],
        emoji: Any,
    ) -> None:
        encoded = _encode_emoji(emoji)
        await self.request(
            "PUT",
            f"/channels/{channel_id}/messages/{message_id}/reactions/{encoded}/@me",
        )

    async def remove_reaction(
        self,
        channel_id: Union[int, str],
        message_id: Union[int, str],
        emoji: Any,
        user_id: Optional[Union[int, str]] = None,
    ) -> None:
        encoded = _encode_emoji(emoji)
        target = "@me" if user_id is None else str(user_id)
        await self.request(
            "DELETE",
            f"/channels/{channel_id}/messages/{message_id}/reactions/{encoded}/{target}",
        )

    # ── Webhooks ─────────────────────────────────────────────────────────────

    async def get_channel_webhooks(
        self, channel_id: Union[int, str]
    ) -> List[Dict[str, Any]]:
        res = await self.request("GET", f"/channels/{channel_id}/webhooks")
        return res if isinstance(res, list) else []

    async def create_webhook(
        self,
        channel_id: Union[int, str],
        *,
        name: str,
        avatar: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"name": name}
        if avatar is not None:
            payload["avatar"] = avatar
        return await self.request(
            "POST",
            f"/channels/{channel_id}/webhooks",
            json_data=payload,
            reason=reason,
        ) or {}

    async def execute_webhook(
        self,
        webhook_id: Union[int, str],
        webhook_token: str,
        *,
        content: Optional[str] = None,
        username: Optional[str] = None,
        avatar_url: Optional[str] = None,
        embed: Any = None,
        embeds: Optional[Sequence[Any]] = None,
        file: Any = None,
        files: Optional[Sequence[Any]] = None,
        wait: bool = False,
    ) -> Optional[Dict[str, Any]]:
        payload = _build_message_payload(content=content, embed=embed, embeds=embeds)
        if username is not None:
            payload["username"] = username
        if avatar_url is not None:
            payload["avatar_url"] = avatar_url
        params = {"wait": "true"} if wait else None

        all_files: List[Any] = []
        if file is not None:
            all_files.append(file)
        if files:
            all_files.extend(files)

        path = f"/webhooks/{webhook_id}/{webhook_token}"
        if all_files:
            form = _build_form_data(payload, all_files)
            return await self.request("POST", path, form_data=form, params=params)
        return await self.request("POST", path, json_data=payload, params=params)
