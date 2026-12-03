"""Tests for thread-scoped Plane client lifecycle and connection reuse."""

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from plane_mcp import client as client_module


class FakeSession:
    __module__ = "requests.sessions"

    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


class FakeResource:
    __module__ = "plane.resources"

    def __init__(self, session):
        self._session = session


class FakePlaneClient:
    __module__ = "plane"

    created = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.session = FakeSession()
        self.resource = FakeResource(self.session)
        self.closed = 0
        type(self).created.append(self)

    def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def clean_cache(monkeypatch):
    monkeypatch.setattr(client_module, "PlaneClient", FakePlaneClient)
    FakePlaneClient.created.clear()
    client_module.close_plane_clients()
    monkeypatch.delenv("PLANE_INTERNAL_BASE_URL", raising=False)
    monkeypatch.setenv("PLANE_API_KEY", "test-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "test-workspace")
    yield
    client_module.close_plane_clients()


def set_identity(monkeypatch, *, token="secret", workspace="ws", base="https://plane"):
    monkeypatch.setenv("PLANE_API_KEY", token)
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", workspace)
    monkeypatch.setenv("PLANE_BASE_URL", base)
    monkeypatch.delenv("PLANE_INTERNAL_BASE_URL", raising=False)
    monkeypatch.setattr(client_module, "get_access_token", lambda: None)


def test_reuses_identity_on_same_thread(monkeypatch):
    set_identity(monkeypatch)
    first = client_module.get_plane_client_context().client
    second = client_module.get_plane_client_context().client
    assert first is second
    assert len(FakePlaneClient.created) == 1


def test_does_not_share_client_between_threads(monkeypatch):
    set_identity(monkeypatch)
    main_client = client_module.get_plane_client_context().client
    result = []
    thread = threading.Thread(target=lambda: result.append(client_module.get_plane_client_context().client))
    thread.start()
    thread.join()
    assert result[0] is not main_client


@pytest.mark.parametrize("change", ["token", "workspace", "base"])
def test_identity_rotation_does_not_reuse(monkeypatch, change):
    set_identity(monkeypatch)
    first = client_module.get_plane_client_context().client
    if change == "token":
        monkeypatch.setenv("PLANE_API_KEY", "different")
    elif change == "workspace":
        monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "different")
    else:
        monkeypatch.setenv("PLANE_BASE_URL", "https://other")
    second = client_module.get_plane_client_context().client
    assert second is not first


def test_eviction_closes_nested_sessions(monkeypatch):
    set_identity(monkeypatch)
    first = client_module.get_plane_client_context().client
    for index in range(client_module._CLIENT_CACHE_SIZE):
        monkeypatch.setenv("PLANE_API_KEY", f"token-{index}")
        client_module.get_plane_client_context()
    assert first.closed == 1
    assert first.session.closed == 1


def test_shutdown_closes_all_clients_and_does_not_log_credentials(monkeypatch, caplog):
    set_identity(monkeypatch, token="super-secret-token")
    client_module.get_plane_client_context()
    client_module.close_plane_clients()
    assert FakePlaneClient.created[0].closed == 1
    assert "super-secret-token" not in caplog.text


def test_surviving_worker_registers_after_shutdown(monkeypatch):
    set_identity(monkeypatch)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(client_module.get_plane_client_context).result().client
        client_module.close_plane_clients()
        assert first.session.closed == 1
        second = executor.submit(client_module.get_plane_client_context).result().client
        assert second is not first
        assert second.session.closed == 0
        client_module.close_plane_clients()
        assert second.session.closed == 1
        client_module.close_plane_clients()
        assert second.session.closed == 1


def test_header_and_oauth_credentials_are_not_interchanged(monkeypatch):
    set_identity(monkeypatch, token="same-key")
    from_environment = client_module.get_plane_client_context().client
    token = SimpleNamespace(token="same-key", claims={"auth_method": "api_key_header", "workspace_slug": "ws"})
    monkeypatch.setattr(client_module, "get_access_token", lambda: token)
    from_header = client_module.get_plane_client_context().client
    token.claims["auth_method"] = "oauth"
    from_oauth = client_module.get_plane_client_context().client
    assert from_environment is not from_header
    assert from_header is not from_oauth
    assert from_header.kwargs["api_key"] == "same-key"
    assert from_oauth.kwargs["access_token"] == "same-key"


def test_actual_sdk_sessions_are_all_closed_without_network(monkeypatch):
    from plane import PlaneClient
    from plane.api import base_resource

    original_session = base_resource.requests.Session
    sessions = []
    closed = []

    def session():
        instance = original_session()
        sessions.append(instance)
        original_close = instance.close

        def close():
            closed.append(id(instance))
            original_close()

        monkeypatch.setattr(instance, "close", close)
        return instance

    monkeypatch.setattr(base_resource.requests, "Session", session)
    sdk = PlaneClient(base_url="http://127.0.0.1:1", api_key="offline-placeholder")
    client_module._close_client(sdk)
    assert len(sessions) > 1
    assert len(closed) == len(sessions)
    assert len(set(closed)) == len(closed)


def test_normalized_trailing_slash_reuses_client(monkeypatch):
    set_identity(monkeypatch, base="https://plane/")
    first = client_module.get_plane_client_context().client
    monkeypatch.setenv("PLANE_BASE_URL", "https://plane")
    assert client_module.get_plane_client_context().client is first
    client_module.close_plane_clients()


def test_actual_sdk_shares_nested_pool_and_closes_once(monkeypatch):
    from plane import PlaneClient
    from plane.api.base_resource import BaseResource

    monkeypatch.setattr(client_module, "PlaneClient", PlaneClient)
    set_identity(monkeypatch, base="http://127.0.0.1:9")
    sdk = client_module.get_plane_client_context().client
    resources = []
    visited = set()

    def walk(value):
        if id(value) in visited or not type(value).__module__.startswith("plane"):
            return
        visited.add(id(value))
        if isinstance(value, BaseResource):
            resources.append(value)
        for child in vars(value).values():
            walk(child)

    walk(sdk)
    assert len(resources) > 50
    shared = sdk.work_items.attachments.session
    assert all(resource.session is shared for resource in resources)
    assert shared.get_adapter("https://")._pool_maxsize == 10
    from unittest.mock import Mock

    close = Mock(wraps=shared.close)
    monkeypatch.setattr(shared, "close", close)
    client_module.close_plane_clients()
    close.assert_called_once()


def test_shared_pool_preserves_retry_and_closes_replaced_sessions(monkeypatch):
    from unittest.mock import Mock

    from plane import PlaneClient
    from plane.api.base_resource import BaseResource
    from urllib3.util import Retry

    sdk = PlaneClient(base_url="http://127.0.0.1:9", api_key="offline")
    original = sdk.work_items.session
    retry = Retry(total=7, backoff_factor=0.25, status_forcelist=[429, 503])
    original.get_adapter("https://").max_retries = retry
    # The first traversed resource supplies the common SDK config's retry policy.
    resources = []
    visited = set()

    def walk(value):
        if id(value) in visited or not type(value).__module__.startswith("plane"):
            return
        visited.add(id(value))
        if isinstance(value, BaseResource):
            resources.append(value)
        for child in vars(value).values():
            walk(child)

    walk(sdk)
    closes = []
    for resource in resources:
        resource.session.get_adapter("https://").max_retries = retry
        close = Mock(wraps=resource.session.close)
        monkeypatch.setattr(resource.session, "close", close)
        closes.append(close)
    client_module._share_resource_sessions(sdk)
    for close in closes:
        close.assert_called_once()
    assert sdk.work_items.session.get_adapter("https://").max_retries is retry
    client_module._close_client(sdk)
