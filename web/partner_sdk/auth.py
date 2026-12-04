"""FastAPI dependencies for the partner SDK routes.

verify_csrf cannot serve unpaired hosts (they have no Gator CSRF token), so SDK routes use these.
Each declares the x-csrf-token header so tests/test_csrf_route_inventory.py sees it.
"""

from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from fastapi import Header, HTTPException, Request
from partner_sdk.store import SCOPES, Grant, store
from security import get_csrf_token, origin_allowed

UI_GRANT = Grant(origin="", host_name="rail", scopes=SCOPES, is_ui=True)


def require_scope(scope: str):
    async def dependency(
        request: Request,
        authorization: str | None = Header(default=None),
        x_csrf_token: str | None = Header(default=None),
    ) -> Grant:
        if x_csrf_token is not None:
            expected = get_csrf_token(request.headers.get("host", ""))
            if not secrets.compare_digest(x_csrf_token.encode("utf-8"), expected.encode("utf-8")):
                raise HTTPException(status_code=403, detail="CSRF token missing or invalid")
            # _origin_guard skips /api/sdk/, so repeat its check here: a DNS-rebound page can
            # fetch a token for its own Host but cannot present a loopback Origin matching it.
            h = request.headers
            if not origin_allowed(request.method, h.get("host"), h.get("origin"), h.get("referer")):
                raise HTTPException(status_code=403, detail="Cross-origin request blocked")
            return UI_GRANT
        scheme, _, token = (authorization or "").partition(" ")
        grant = None
        if scheme.lower() == "bearer" and token:
            # origin is None only when the caller sent no Origin header at all (non-browser);
            # any Origin a browser sends, including "null", must match the token's bound origin.
            grant = store.authenticate(token, request.headers.get("origin"))
        if grant is None:
            raise HTTPException(status_code=401, detail="Pair with Gator first")
        if scope not in grant.scopes:
            raise HTTPException(status_code=403, detail=f"Missing scope: {scope}")
        return grant

    return dependency


def require_browser_origin(
    request: Request,
    x_gator_sdk: str | None = Header(default=None),
    x_csrf_token: str | None = Header(default=None),  # declared so the CSRF inventory sees it
) -> None:
    origin = urlsplit(request.headers.get("origin", ""))
    if origin.scheme not in ("http", "https") or not origin.netloc or x_gator_sdk != "1":
        raise HTTPException(status_code=403, detail="Browser origin and X-Gator-SDK header required")
