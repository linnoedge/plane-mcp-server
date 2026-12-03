"""Plane client initialization and thread-scoped connection reuse for MCP server."""

import atexit
import hashlib
import os
import threading
import weakref
from collections import OrderedDict
from typing import Any, NamedTuple

from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.dependencies import get_access_token
from fastmcp.utilities.logging import get_logger
from plane import PlaneClient
from plane.api.base_resource import BaseResource
from requests import Session
from requests.adapters import HTTPAdapter

logger = get_logger(__name__)

# Sync FastMCP tools run in a thread pool.  A small per-thread cache avoids sharing
# requests.Session objects between concurrent threads while still reusing pools.
_CLIENT_CACHE_SIZE = 4
_registry_lock = threading.Lock()
_thread_caches: dict[weakref.ReferenceType[threading.Thread], OrderedDict[tuple[str, ...], PlaneClient]] = {}
_thread_local = threading.local()
_cache_generation = 0


class PlaneClientContext(NamedTuple):
    """Context containing Plane client and workspace information."""

    client: PlaneClient
    workspace_slug: str


def _share_resource_sessions(client: PlaneClient) -> None:
    """Give this thread-owned client one pool, preserving the SDK retry policy."""
    shared = None
    visited: set[int] = set()
    replaced: dict[int, Any] = {}

    def walk(value: Any) -> None:
        nonlocal shared
        if id(value) in visited:
            return
        visited.add(id(value))
        module = type(value).__module__
        if module != "plane" and not module.startswith("plane."):
            return
        if isinstance(value, BaseResource):
            original = value.session
            if shared is None:
                shared = Session()
                for scheme in ("http://", "https://"):
                    shared.mount(
                        scheme,
                        HTTPAdapter(
                            pool_connections=4,
                            pool_maxsize=10,
                            max_retries=original.get_adapter(scheme).max_retries,
                        ),
                    )
            replaced[id(original)] = original
            value.session = shared
        for name, child in vars(value).items():
            if name.startswith("_") and name not in ("_session", "_client", "_http_client"):
                continue
            children = (
                child.values()
                if isinstance(child, dict)
                else child
                if isinstance(child, (list, tuple, set, frozenset))
                else (child,)
            )
            for item in children:
                walk(item)

    walk(client)
    for original in replaced.values():
        original.close()


def _close_client_value(value: Any, visited: set[int]) -> None:
    """Close SDK resources and their nested SDK resources, without arbitrary graph walking."""
    if value is None or id(value) in visited:
        return
    visited.add(id(value))
    module = type(value).__module__
    is_sdk = module == "plane" or module.startswith("plane.")
    is_session = module.startswith(("requests", "urllib3", "httpx"))
    if is_session and callable(getattr(value, "close", None)):
        value.close()
        return
    if not is_sdk:
        return
    for name, child in vars(value).items():
        if name.startswith("_") and name not in ("_session", "_client", "_http_client"):
            continue
        if isinstance(child, (list, tuple, set, frozenset)):
            for item in child:
                _close_client_value(item, visited)
        elif isinstance(child, dict):
            for item in child.values():
                _close_client_value(item, visited)
        else:
            _close_client_value(child, visited)
    if callable(getattr(value, "close", None)):
        value.close()


def _close_client(client: PlaneClient) -> None:
    """Close a Plane SDK client and all of its nested SDK sessions once."""
    _close_client_value(client, set())


def _drop_thread_cache(reference: weakref.ReferenceType[threading.Thread]) -> None:
    with _registry_lock:
        cache = _thread_caches.pop(reference, None)
    if cache:
        for client in cache.values():
            _close_client(client)
        cache.clear()


def _cache_for_current_thread() -> OrderedDict[tuple[str, ...], PlaneClient]:
    cache = getattr(_thread_local, "clients", None)
    if cache is not None and getattr(_thread_local, "generation", -1) == _cache_generation:
        return cache
    cache = OrderedDict()
    _thread_local.clients = cache
    _thread_local.generation = _cache_generation
    thread = threading.current_thread()
    reference: weakref.ReferenceType[threading.Thread]
    reference = weakref.ref(thread, _drop_thread_cache)
    with _registry_lock:
        _thread_caches[reference] = cache
    return cache


def close_plane_clients() -> None:
    """Close all cached clients; call after tool calls stop during server shutdown.

    This function is safe to call repeatedly. It takes a registry snapshot under a
    lock, then closes clients outside the lock, so shutdown does not deadlock with
    cache registration. Normal request execution remains thread-owned and does not
    share a client across threads.
    """
    global _cache_generation
    with _registry_lock:
        caches = list(_thread_caches.values())
        _thread_caches.clear()
        # Worker threads may outlive an ASGI lifespan. They must re-register on
        # their next call, rather than refill an orphaned thread-local cache.
        _cache_generation += 1
    for cache in caches:
        for client in cache.values():
            _close_client(client)
        cache.clear()
    if hasattr(_thread_local, "clients"):
        del _thread_local.clients


atexit.register(close_plane_clients)


def get_plane_cache_scope() -> str:
    stored_access_token: AccessToken | None = get_access_token()
    credential = stored_access_token.token if stored_access_token else os.getenv("PLANE_API_KEY", "")
    return hashlib.sha256(credential.encode()).hexdigest()[:24] if credential else "anonymous"


def get_plane_client_context() -> PlaneClientContext:
    """Return a configured, thread-owned Plane client and workspace context.

    Sync MCP calls reuse a client only on their current worker thread. The bounded
    cache key includes base URL, workspace, authentication mode, and a full
    credential fingerprint; raw credentials are never logged or used as a key.
    Different identities therefore never share a session. Cache eviction closes the
    evicted client's SDK sessions, and :func:`close_plane_clients` closes all
    clients during shutdown. This cache has no TTL and must not be shared with
    async tasks or callers that move a client between threads.

    Authentication supports environment variables, API-key HTTP/OAuth provider
    contexts, and OAuth access tokens as before. ``PLANE_INTERNAL_BASE_URL`` takes
    precedence over ``PLANE_BASE_URL`` (default ``https://api.plane.so``).
    """
    base_url = (os.getenv("PLANE_INTERNAL_BASE_URL") or os.getenv("PLANE_BASE_URL", "https://api.plane.so")).rstrip("/")
    workspace_slug = os.getenv("PLANE_WORKSPACE_SLUG", "")
    api_key = os.getenv("PLANE_API_KEY", "")
    access_token = None
    stored_access_token: AccessToken | None = get_access_token()
    auth_method = "api_key_env"
    if stored_access_token:
        auth_method = stored_access_token.claims.get("auth_method", "oauth")
        token = stored_access_token.token
        workspace_slug = stored_access_token.claims.get("workspace_slug", "")
        if auth_method in ("api_key_env", "api_key_header"):
            api_key = token
        else:
            access_token = token
    credential = access_token or api_key
    key = (base_url, workspace_slug, auth_method, hashlib.sha256(credential.encode()).hexdigest())
    cache = _cache_for_current_thread()
    client = cache.get(key)
    if client is None:
        if access_token:
            client = PlaneClient(base_url=base_url, access_token=access_token)
        else:
            client = PlaneClient(base_url=base_url, api_key=api_key)
        _share_resource_sessions(client)
        cache[key] = client
        if len(cache) > _CLIENT_CACHE_SIZE:
            _, evicted = cache.popitem(last=False)
            _close_client(evicted)
    else:
        cache.move_to_end(key)
    return PlaneClientContext(client=client, workspace_slug=workspace_slug)
