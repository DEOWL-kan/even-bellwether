"""Custom CorsPolicyMiddleware (100% JSON error envelopes including unhandled 500s) and token authentication."""
from __future__ import annotations

import hmac
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .config import Settings
from .errors import AppError, error_json_response, get_request_id

ALLOWED_METHODS = {"GET", "POST", "PUT", "DELETE", "OPTIONS"}
ALLOWED_HEADERS = {"x-bellwether-token", "content-type", "idempotency-key", "x-bellwether-glasses-online"}


class CorsPolicyMiddleware(BaseHTTPMiddleware):
    """Outermost CORS enforcement returning unified JSON error envelopes on all rejections and unhandled exceptions."""

    def __init__(self, app, settings: Settings) -> None:
        super().__init__(app)
        self._allowed_origins = set(settings.allowed_origins)

    def _apply_cors_headers(self, response: Response, origin: str | None) -> Response:
        if origin is not None and origin in self._allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
        return response

    async def dispatch(self, request: Request, call_next) -> Response:
        req_id = get_request_id(request)
        origin = request.headers.get("origin")
        is_preflight = request.method.upper() == "OPTIONS" and "access-control-request-method" in request.headers

        if origin is not None and origin not in self._allowed_origins:
            return error_json_response(
                403,
                "ORIGIN_FORBIDDEN",
                f"Origin '{origin}' is not allowed.",
                request_id=req_id,
            )

        if is_preflight:
            req_method = (request.headers.get("access-control-request-method") or "").upper().strip()
            if req_method not in ALLOWED_METHODS:
                return error_json_response(
                    403,
                    "CORS_METHOD_FORBIDDEN",
                    f"CORS preflight method '{req_method}' is not allowed.",
                    request_id=req_id,
                )
            raw_headers = request.headers.get("access-control-request-headers", "")
            req_headers = [h.strip().lower() for h in raw_headers.split(",") if h.strip()]
            for h in req_headers:
                if h not in ALLOWED_HEADERS:
                    return error_json_response(
                        403,
                        "CORS_HEADER_FORBIDDEN",
                        f"CORS preflight header '{h}' is not allowed.",
                        request_id=req_id,
                    )
            headers = {
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "X-Bellwether-Token, Content-Type, Idempotency-Key, X-Bellwether-Glasses-Online",
                "Vary": "Origin",
            }
            if origin is not None:
                headers["Access-Control-Allow-Origin"] = origin
            return JSONResponse(status_code=200, content={"ok": True}, headers=headers)

        try:
            response = await call_next(request)
        except Exception:
            response = error_json_response(
                500,
                "INTERNAL_ERROR",
                "Internal server error.",
                request_id=req_id,
            )
        return self._apply_cors_headers(response, origin)


def require_bellwether_token(request: Request, settings: Settings) -> None:
    provided = request.headers.get("x-bellwether-token", "")
    if not provided or not hmac.compare_digest(provided, settings.bellwether_token):
        raise AppError(401, "UNAUTHORIZED", "Missing or invalid X-Bellwether-Token.", request_id=get_request_id(request))
