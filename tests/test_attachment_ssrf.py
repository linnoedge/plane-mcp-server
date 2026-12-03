"""Attachment URL SSRF regressions adapted from upstream tests/tools/test_attachments.py."""

from __future__ import annotations

import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import urllib3

from plane_mcp.tools import work_item_attachments as module

PROJECT = "project-1"
WORK_ITEM = "work-item-1"
ATTACHMENT = "attachment-1"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
PUBLIC_IP = "8.8.8.8"  # genuinely globally-routable -- these are mocked tests, no real network call happens

_PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "ALL_PROXY",
    "all_proxy",
)


@pytest.fixture(autouse=True)
def _clear_proxy_env(monkeypatch):
    """A CI runner's own HTTP_PROXY/HTTPS_PROXY/NO_PROXY cannot be allowed to
    silently flip any test in this file onto the proxy code path -- the
    proxy tests below opt back in explicitly via monkeypatch.setenv.
    """
    for var in _PROXY_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _fake_urlopen(status: int, headers: dict[str, str], content: bytes):
    """A stand-in for urllib3's ConnectionPool.urlopen -- the connection-layer
    boundary fetch_validated_get's tests mock against, not the function under
    test itself.
    """

    def fake(self, method: str, url: str, *args, **kwargs):
        return SimpleNamespace(
            status=status,
            headers=dict(headers),
            read=lambda amt=None: content,
            release_conn=lambda: None,
        )

    return fake


@pytest.fixture
def attachment_tool(monkeypatch):
    registered = {}

    class Registry:
        def tool(self):
            def register(fn):
                registered[fn.__name__] = fn
                return fn

            return register

    module.register_work_item_attachment_tools(Registry())
    spy = SimpleNamespace(recorder=SimpleNamespace(calls=[]))

    def upload(**kwargs):
        spy.recorder.calls.append(SimpleNamespace(method="upload_from_bytes", kwargs=kwargs))
        return SimpleNamespace(model_dump=lambda: {"id": ATTACHMENT, "attributes": {}})

    spy.work_items = SimpleNamespace(attachments=SimpleNamespace(upload_from_bytes=upload))
    monkeypatch.setattr(module, "get_plane_client_context", lambda: (spy, "acme"))
    return registered["upload_work_item_attachment_from_url"], spy, None


def test_upload_from_url_rejects_a_private_address(attachment_tool):
    """The SSRF guard: the server performs this fetch, so it must not reach the LAN."""
    tool, spy, _ = attachment_tool

    with pytest.raises(ValueError):
        tool(
            project_id=PROJECT,
            work_item_id=WORK_ITEM,
            url="http://169.254.169.254/latest/meta-data/",
        )
    assert not spy.recorder.calls


def test_upload_from_url_rejects_a_6to4_encoded_metadata_address(attachment_tool):
    """169.254.169.254 (cloud metadata) embedded in a 6to4 (2002::/16) IPv6
    literal must be unwrapped and rejected, not waved through just because
    the outer address isn't itself in PRIVATE_NETWORKS.
    """
    tool, spy, _ = attachment_tool

    with pytest.raises(ValueError):
        tool(
            project_id=PROJECT,
            work_item_id=WORK_ITEM,
            url="http://[2002:a9fe:a9fe::1]/latest/meta-data/",
        )
    assert not spy.recorder.calls


def test_upload_from_url_rejects_a_nat64_encoded_metadata_address(attachment_tool):
    """Same bypass class as the 6to4 case, via the NAT64 (64:ff9b::/96) range."""
    tool, spy, _ = attachment_tool

    with pytest.raises(ValueError):
        tool(
            project_id=PROJECT,
            work_item_id=WORK_ITEM,
            url="http://[64:ff9b::a9fe:a9fe]/latest/meta-data/",
        )
    assert not spy.recorder.calls


def test_upload_from_url_sends_the_fetched_bytes(attachment_tool, monkeypatch):
    """Happy path through the new fetch_validated_get call path: a legitimate
    public-URL upload must keep working unaffected by the SSRF fix.
    """
    tool, spy, _ = attachment_tool
    monkeypatch.setattr(module, "_attachment_to_dict", lambda attachment, slug: {"id": ATTACHMENT})
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))],
    )
    monkeypatch.setattr(urllib3.HTTPSConnectionPool, "urlopen", _fake_urlopen(200, {"Content-Type": "image/png"}, PNG))

    result = tool(
        project_id=PROJECT,
        work_item_id=WORK_ITEM,
        url="https://example.com/diagram.png",
    )

    upload = next(c for c in spy.recorder.calls if c.method.endswith("upload_from_bytes"))
    assert upload.kwargs["file_bytes"] == PNG
    assert upload.kwargs["name"] == "diagram.png"
    assert upload.kwargs["content_type"] == "image/png"
    assert result == {"id": ATTACHMENT}


def test_upload_from_url_sends_the_port_in_the_host_header(attachment_tool, monkeypatch):
    """RFC 9110: a non-default port must survive into the Host header, not just
    the connection's actual port.
    """
    tool, _, _ = attachment_tool
    monkeypatch.setattr(module, "_attachment_to_dict", lambda attachment, slug: {"id": ATTACHMENT})
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))],
    )
    captured_headers: dict[str, str] = {}

    def fake_urlopen(self, method, url, *args, **kwargs):
        captured_headers.update(kwargs.get("headers") or {})
        return SimpleNamespace(
            status=200,
            headers={"Content-Type": "image/png"},
            read=lambda amt=None: PNG,
            release_conn=lambda: None,
        )

    monkeypatch.setattr(urllib3.HTTPSConnectionPool, "urlopen", fake_urlopen)

    tool(
        project_id=PROJECT,
        work_item_id=WORK_ITEM,
        url="https://files.example.com:8443/diagram.png",
    )

    assert captured_headers["Host"] == "files.example.com:8443"


def test_upload_rejects_dns_rebinding(attachment_tool, monkeypatch):
    """The TOCTOU this fix closes: a hostname resolving publicly at
    validation time and privately moments later must not reach the private
    address -- there is no second, independent lookup left to exploit.
    """
    tool, spy, _ = attachment_tool
    hostname = "rebinding.example.com"
    calls: list[str] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        calls.append(host)
        ip = PUBLIC_IP if calls.count(host) == 1 else "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    # The connection layer: fails deterministically, with no real networking
    # involved, so the only thing under test is how many times DNS was asked.
    monkeypatch.setattr(
        urllib3.util.connection,
        "create_connection",
        lambda *a, **k: (_ for _ in ()).throw(OSError("connection refused (test stub)")),
    )

    with pytest.raises(ValueError):
        tool(
            project_id=PROJECT,
            work_item_id=WORK_ITEM,
            url=f"http://{hostname}/file.png",
        )

    assert calls.count(hostname) == 1
    assert not spy.recorder.calls


def test_upload_rejects_redirect_to_private_ip(attachment_tool, monkeypatch):
    """Mechanism 2: a redirect from an initially-valid public URL to a
    private/reserved address must be rejected, not followed.
    """
    tool, spy, _ = attachment_tool
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "redirect.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))]
        # Anything else (e.g. the literal redirect-target IP) resolves for real --
        # a literal IP never touches the network, so this stays hermetic.
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(
        urllib3.HTTPConnectionPool,
        "urlopen",
        _fake_urlopen(302, {"Location": "http://169.254.169.254/latest/meta-data/"}, b""),
    )

    with pytest.raises(ValueError):
        tool(
            project_id=PROJECT,
            work_item_id=WORK_ITEM,
            url="http://redirect.example.com/file.png",
        )

    assert not spy.recorder.calls


def _fake_getaddrinfo_resolves_publicly(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))]


def test_upload_rejects_a_response_whose_declared_length_exceeds_the_limit(attachment_tool, monkeypatch):
    """Content-Length over the limit must be rejected on the header alone,
    never by buffering the body first -- the direct and proxy paths share
    this check through one helper, so covering this path covers both.
    """
    tool, spy, _ = attachment_tool
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo_resolves_publicly)
    read_mock = Mock()
    monkeypatch.setattr(
        urllib3.HTTPSConnectionPool,
        "urlopen",
        lambda self, method, url, *a, **k: SimpleNamespace(
            status=200,
            headers={"Content-Type": "image/png", "Content-Length": str(module._UPLOAD_SIZE_LIMIT + 1)},
            read=read_mock,
            release_conn=lambda: None,
        ),
    )

    with pytest.raises(ValueError, match="exceeds"):
        tool(
            project_id=PROJECT,
            work_item_id=WORK_ITEM,
            url="https://example.com/huge.png",
        )

    read_mock.assert_not_called()
    assert not spy.recorder.calls


def test_upload_rejects_a_body_exceeding_the_limit_with_no_declared_length(attachment_tool, monkeypatch):
    """The lying-or-silent-server case: no (or an understated) Content-Length
    must not let an oversized body through, and the read itself must be
    bounded (amt=max_bytes + 1), never an unbounded `.read()`.
    """
    tool, spy, _ = attachment_tool
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo_resolves_publicly)
    oversized = b"\x00" * (module._UPLOAD_SIZE_LIMIT + 1)
    read_mock = Mock(return_value=oversized)
    monkeypatch.setattr(
        urllib3.HTTPSConnectionPool,
        "urlopen",
        lambda self, method, url, *a, **k: SimpleNamespace(
            status=200,
            headers={"Content-Type": "image/png"},
            read=read_mock,
            release_conn=lambda: None,
        ),
    )

    with pytest.raises(ValueError, match="exceeds"):
        tool(
            project_id=PROJECT,
            work_item_id=WORK_ITEM,
            url="https://example.com/huge.png",
        )

    read_mock.assert_called_once_with(module._UPLOAD_SIZE_LIMIT + 1)
    assert not spy.recorder.calls


def test_upload_from_url_proxy_set_routes_through_proxy(attachment_tool, monkeypatch):
    """HTTPS_PROXY set: the fetch must go through urllib3.ProxyManager, never
    the direct pinned-IP path, and must never perform a DNS lookup for the
    target host -- once a proxy is selected it is the sole SSRF control.
    """
    tool, _, _ = attachment_tool
    monkeypatch.setattr(module, "_attachment_to_dict", lambda attachment, slug: {"id": ATTACHMENT})
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")

    getaddrinfo_calls: list[str] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        getaddrinfo_calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    direct_calls: list[bool] = []

    def fake_direct_urlopen(self, method, url, *args, **kwargs):
        direct_calls.append(True)
        return SimpleNamespace(
            status=200, headers={"Content-Type": "image/png"}, read=lambda amt=None: PNG, release_conn=lambda: None
        )

    monkeypatch.setattr(urllib3.HTTPSConnectionPool, "urlopen", fake_direct_urlopen)
    monkeypatch.setattr(urllib3.ProxyManager, "urlopen", _fake_urlopen(200, {"Content-Type": "image/png"}, PNG))

    result = tool(
        project_id=PROJECT,
        work_item_id=WORK_ITEM,
        url="https://example.com/diagram.png",
    )

    assert not direct_calls
    assert not getaddrinfo_calls
    assert result == {"id": ATTACHMENT}


def test_upload_from_url_no_proxy_excludes_host_falls_back_to_direct(attachment_tool, monkeypatch):
    """HTTPS_PROXY is set, but NO_PROXY matches the target host: the
    existing pinned-IP direct path must still run, not the proxy.
    """
    tool, _, _ = attachment_tool
    monkeypatch.setattr(module, "_attachment_to_dict", lambda attachment, slug: {"id": ATTACHMENT})
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")
    monkeypatch.setenv("NO_PROXY", "example.com")

    getaddrinfo_calls: list[str] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        getaddrinfo_calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    direct_calls: list[str] = []

    def fake_direct_urlopen(self, method, url, *args, **kwargs):
        direct_calls.append(self.host)
        return SimpleNamespace(
            status=200, headers={"Content-Type": "image/png"}, read=lambda amt=None: PNG, release_conn=lambda: None
        )

    monkeypatch.setattr(urllib3.HTTPSConnectionPool, "urlopen", fake_direct_urlopen)

    proxy_calls: list[bool] = []
    monkeypatch.setattr(urllib3.ProxyManager, "urlopen", lambda self, *a, **k: proxy_calls.append(True))

    result = tool(
        project_id=PROJECT,
        work_item_id=WORK_ITEM,
        url="https://example.com/diagram.png",
    )

    assert getaddrinfo_calls == ["example.com"]
    assert direct_calls == [PUBLIC_IP]
    assert not proxy_calls
    assert result == {"id": ATTACHMENT}


def test_upload_from_url_reevaluates_proxy_selection_per_hop(attachment_tool, monkeypatch):
    """Each redirect hop re-selects its own proxy: hop 1 is NO_PROXY-excluded
    (direct), the redirect target is not (proxied) -- catches proxy
    selection getting hoisted out of the per-hop loop.
    """
    tool, _, _ = attachment_tool
    monkeypatch.setattr(module, "_attachment_to_dict", lambda attachment, slug: {"id": ATTACHMENT})
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")
    monkeypatch.setenv("NO_PROXY", "hop1.example.com")

    getaddrinfo_calls: list[str] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        getaddrinfo_calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(
        urllib3.HTTPSConnectionPool,
        "urlopen",
        _fake_urlopen(302, {"Location": "https://hop2.example.com/file2"}, b""),
    )

    proxy_urls: list[str] = []

    def fake_proxy_urlopen(self, method, url, *args, **kwargs):
        proxy_urls.append(url)
        return SimpleNamespace(
            status=200, headers={"Content-Type": "image/png"}, read=lambda amt=None: PNG, release_conn=lambda: None
        )

    monkeypatch.setattr(urllib3.ProxyManager, "urlopen", fake_proxy_urlopen)

    result = tool(
        project_id=PROJECT,
        work_item_id=WORK_ITEM,
        url="https://hop1.example.com/file",
    )

    assert getaddrinfo_calls == ["hop1.example.com"]
    assert proxy_urls == ["https://hop2.example.com/file2"]
    assert result == {"id": ATTACHMENT}


def test_upload_from_url_proxy_rejects_an_ip_literal_private_address(attachment_tool, monkeypatch):
    """An IP-literal host needs no DNS lookup to classify, so it carries none
    of the split-horizon-DNS justification the proxy path relies on to skip
    validation -- it must still be rejected before any proxy delegation.
    """
    tool, spy, _ = attachment_tool
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")

    proxy_calls: list[bool] = []
    monkeypatch.setattr(urllib3.ProxyManager, "urlopen", lambda self, *a, **k: proxy_calls.append(True))

    with pytest.raises(ValueError):
        tool(
            project_id=PROJECT,
            work_item_id=WORK_ITEM,
            url="https://169.254.169.254/latest/meta-data/",
        )

    assert not proxy_calls
    assert not spy.recorder.calls


def test_upload_from_url_preserves_matrix_params_in_the_request_path(attachment_tool, monkeypatch):
    """urlsplit (not urlparse) must rebuild the direct-path request target --
    urlparse splits a trailing ';params' segment off the path into `.params`,
    which would otherwise be silently dropped from the outgoing request.
    """
    tool, _, _ = attachment_tool
    monkeypatch.setattr(module, "_attachment_to_dict", lambda attachment, slug: {"id": ATTACHMENT})
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port or 0))],
    )

    captured_paths: list[str] = []

    def fake_urlopen(self, method, path, *args, **kwargs):
        captured_paths.append(path)
        return SimpleNamespace(
            status=200, headers={"Content-Type": "image/png"}, read=lambda amt=None: PNG, release_conn=lambda: None
        )

    monkeypatch.setattr(urllib3.HTTPSConnectionPool, "urlopen", fake_urlopen)

    tool(
        project_id=PROJECT,
        work_item_id=WORK_ITEM,
        url="https://example.com/file.png;v=2?sig=x",
    )

    assert captured_paths == ["/file.png;v=2?sig=x"]


def test_upload_discovery_and_mcp_call(attachment_tool, monkeypatch):
    """tools/list exposes the unchanged contract and security rules; tools/call uploads bytes."""
    import asyncio

    from fastmcp import Client

    from plane_mcp.server import get_stdio_mcp

    _, spy, _ = attachment_tool
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo_resolves_publicly)
    monkeypatch.setattr(urllib3.HTTPSConnectionPool, "urlopen", _fake_urlopen(200, {"Content-Type": "image/png"}, PNG))

    async def exercise():
        async with Client(get_stdio_mcp()) as client:
            tool = next(t for t in await client.list_tools() if t.name == "upload_work_item_attachment_from_url")
            for phrase in ("HTTP(S)", "5 MiB", "5 redirects", "private/internal"):
                assert phrase in tool.description
            schema = tool.inputSchema
            assert set(schema["properties"]) == {"project_id", "work_item_id", "url", "name"}
            assert set(schema["required"]) == {"project_id", "work_item_id", "url"}
            for key in schema["required"]:
                assert schema["properties"][key]["type"] == "string"
                assert "default" not in schema["properties"][key]
            assert schema["properties"]["name"]["type"] == "string"
            result = await client.call_tool(
                tool.name,
                {
                    "project_id": PROJECT,
                    "work_item_id": WORK_ITEM,
                    "url": "https://example.com/source.png",
                    "name": "diagram.png",
                },
            )
            assert not result.is_error
            assert result.data == {"id": ATTACHMENT, "attributes": {}, "name": None, "size": None, "content_type": None}

    asyncio.run(exercise())
    assert spy.recorder.calls[0].kwargs["file_bytes"] == PNG
    assert spy.recorder.calls[0].kwargs["name"] == "diagram.png"


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/file"])
def test_upload_rejects_non_http_schemes(attachment_tool, url):
    tool, spy, _ = attachment_tool
    with pytest.raises(ValueError, match="only http and https"):
        tool(project_id=PROJECT, work_item_id=WORK_ITEM, url=url)
    assert not spy.recorder.calls


def test_upload_redirect_cap(attachment_tool, monkeypatch):
    tool, spy, _ = attachment_tool
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo_resolves_publicly)
    request = Mock(side_effect=_fake_urlopen(302, {"Location": "/again"}, b""))
    # Mock the pool method while retaining its bound-method argument.
    monkeypatch.setattr(urllib3.HTTPConnectionPool, "urlopen", lambda self, *a, **kw: request(self, *a, **kw))
    with pytest.raises(ValueError, match="maximum of 5 redirects"):
        tool(project_id=PROJECT, work_item_id=WORK_ITEM, url="http://example.com/file")
    assert request.call_count == 6
    assert not spy.recorder.calls


def test_upload_checks_every_dns_answer(attachment_tool, monkeypatch):
    tool, spy, _ = attachment_tool
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80)) for ip in (PUBLIC_IP, "10.0.0.1")],
    )
    with pytest.raises(ValueError, match="private/reserved"):
        tool(project_id=PROJECT, work_item_id=WORK_ITEM, url="http://example.com/file")
    assert not spy.recorder.calls
