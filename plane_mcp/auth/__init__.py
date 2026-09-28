"""Load only the configured authentication provider.

Keep the public imports compatible without importing OAuth infrastructure for
stdio or API-key-only deployments.
"""

__all__ = ["PlaneHeaderAuthProvider", "PlaneOAuthProvider"]


def __getattr__(name: str):
    if name == "PlaneHeaderAuthProvider":
        from plane_mcp.auth.plane_header_auth_provider import PlaneHeaderAuthProvider

        return PlaneHeaderAuthProvider
    if name == "PlaneOAuthProvider":
        from plane_mcp.auth.plane_oauth_provider import PlaneOAuthProvider

        return PlaneOAuthProvider
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
