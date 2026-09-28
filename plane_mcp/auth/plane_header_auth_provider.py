"""API-key authentication with a reusable validation connection pool."""

import asyncio
import hashlib
import os
import time
from collections import OrderedDict

import anyio
import httpx
from fastmcp.server.auth import TokenVerifier
from fastmcp.server.auth.auth import AccessToken
from fastmcp.utilities.logging import get_logger

logger = get_logger(__name__)

DEFAULT_PLANE_BASE_URL = "https://api.plane.so"
MAX_VALIDATION_CACHE_ENTRIES = 256


class PlaneHeaderAuthProvider(TokenVerifier):
    """Validate every key by default; optional short positive TTL is explicit.

    A nonzero cache_ttl_seconds permits already validated keys for at most that
    many seconds after revocation, including MCP discovery requests. Backend
    Plane data calls still enforce permissions. Never cache failures or log keys.
    """

    def __init__(
        self,
        required_scopes: list[str] | None = None,
        timeout_seconds: int = 10,
        cache_ttl_seconds: float = 0,
    ):
        super().__init__(required_scopes=required_scopes)
        if not 0 <= cache_ttl_seconds <= 60:
            raise ValueError("PLANE_MCP_AUTH_CACHE_TTL_SECONDS must be between 0 and 60")
        self.timeout_seconds = timeout_seconds
        self.cache_ttl_seconds = cache_ttl_seconds
        self._client: httpx.AsyncClient | None = None
        self._closing_task: asyncio.Task[None] | None = None
        self._validated: OrderedDict[tuple[str, str, str], float] = OrderedDict()

    def _http_client(self) -> httpx.AsyncClient:
        # The provider is owned by one ASGI app/event loop. No awaits between
        # testing and assigning the client, so concurrent validations reuse it.
        if self._closing_task is not None:
            raise RuntimeError("API-key validation transport is shutting down")
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout_seconds,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            )
        return self._client

    async def aclose(self) -> None:
        """Close the validation pool after the owning ASGI app stops serving."""
        self._validated.clear()
        if self._closing_task is None:
            if self._client is None:
                return
            self._closing_task = asyncio.create_task(self._client.aclose())
        task = self._closing_task
        cancelled = False
        # ASGI uses asyncio. Shield both AnyIO cancellation scopes and direct
        # Task.cancel(): HTTPX marks itself closed *before* finishing pool close,
        # so retrying client.aclose() after cancellation cannot finish that work.
        with anyio.CancelScope(shield=True):
            while True:
                try:
                    await asyncio.shield(task)
                    break
                except asyncio.CancelledError:
                    if task.cancelled():
                        raise
                    cancelled = True
                    continue
        self._client = None
        self._closing_task = None
        if cancelled:
            raise asyncio.CancelledError

    async def _validate_api_key(self, token: str, workspace_slug: str = "") -> bool:
        """Check /users/me; cache only positive results, by origin/key/workspace."""
        if not token or not token.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in token):
            return False
        base_url = (os.getenv("PLANE_INTERNAL_BASE_URL") or os.getenv("PLANE_BASE_URL", DEFAULT_PLANE_BASE_URL)).rstrip(
            "/"
        )
        cache_key = (base_url, workspace_slug, hashlib.sha256(token.encode()).hexdigest())
        now = time.monotonic()
        # Remove expired entries on access; the map is independently size-bounded.
        for key, expires_at in list(self._validated.items()):
            if expires_at <= now:
                del self._validated[key]
        if self.cache_ttl_seconds and cache_key in self._validated:
            self._validated.move_to_end(cache_key)
            return True

        try:
            response = await self._http_client().get(
                f"{base_url}/api/v1/users/me/",
                # An explicit empty Cookie header prevents the shared HTTPX jar
                # from attaching a prior caller's upstream session cookie.
                headers={"x-api-key": token, "Content-Type": "application/json", "Cookie": ""},
            )
        except httpx.RequestError:
            # Exception URLs/messages from transports can include sensitive data.
            logger.warning("API key validation request failed")
            self._validated.pop(cache_key, None)
            return False
        if response.status_code != 200:
            logger.warning("API key validation failed: %s", response.status_code)
            self._validated.pop(cache_key, None)
            return False
        if self.cache_ttl_seconds:
            # Use request start time: a slow validation never extends the TTL.
            self._validated[cache_key] = now + self.cache_ttl_seconds
            self._validated.move_to_end(cache_key)
            while len(self._validated) > MAX_VALIDATION_CACHE_ENTRIES:
                self._validated.popitem(last=False)
        return True

    async def verify_token(self, token: str) -> AccessToken | None:
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers()
        if not token:
            return None
        workspace_slug = headers.get("x-workspace-slug")
        if not workspace_slug:
            logger.warning("API key supplied without x-workspace-slug")
            return None
        if not await self._validate_api_key(token, workspace_slug):
            return None
        return AccessToken(
            token=token,
            client_id="api_key_header_user",
            scopes=["read", "write"],
            expires_at=int(time.time() + 3600),
            claims={"auth_method": "api_key_header", "workspace_slug": workspace_slug},
        )
