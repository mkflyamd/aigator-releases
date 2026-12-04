"""CORS and Chrome Private Network Access for the partner SDK routes.

Only /api/sdk/pair/* is open to any origin; everything else needs a paired origin.
The shell routes never get CORS headers.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import Response
from partner_sdk.store import store

_SDK = "/api/sdk/"
_SHELL = "/api/sdk/shell/"
_PAIR = "/api/sdk/pair/"


def _allowed(path: str, origin: str | None) -> bool:
    if not origin:
        return False
    return path.startswith(_PAIR) or store.is_paired_origin(origin)


async def sdk_cors(request: Request, call_next):
    path = request.url.path
    if not path.startswith(_SDK) or path.startswith(_SHELL):
        return await call_next(request)
    origin = request.headers.get("origin")
    allowed = _allowed(path, origin)
    if request.method == "OPTIONS" and "access-control-request-method" in request.headers:
        response = Response(status_code=204)
        response.headers["Vary"] = "Origin"
        if allowed:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "authorization, content-type, x-gator-sdk"
            response.headers["Access-Control-Max-Age"] = "600"
            if request.headers.get("access-control-request-private-network") == "true":
                response.headers["Access-Control-Allow-Private-Network"] = "true"
        return response
    response = await call_next(request)
    response.headers["Vary"] = "Origin"
    if allowed:
        response.headers["Access-Control-Allow-Origin"] = origin
    return response
