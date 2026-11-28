"""Unified JSON error envelopes and application exceptions."""
from __future__ import annotations

import uuid
from fastapi import Request
from fastapi.responses import JSONResponse


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex[:12]}"


class AppError(Exception):
    def __init__(
        self,
        status_code: int,
        error_code: str,
        message: str,
        request_id: str | None = None,
        extra: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.request_id = request_id or new_request_id()
        self.extra = dict(extra) if isinstance(extra, dict) else {}

    def to_payload(self, request_id: str | None = None) -> dict:
        payload = {
            "ok": False,
            "error_code": self.error_code,
            "message": self.message,
            "request_id": request_id or self.request_id,
        }
        for k, v in self.extra.items():
            if k not in payload:
                payload[k] = v
        return payload


class OfflineEgressBlockedError(AppError):
    def __init__(self, message: str = "External egress blocked in offline/service-disabled mode.") -> None:
        super().__init__(503, "OFFLINE_MODE", message)


def error_json_response(
    status_code: int,
    error_code: str,
    message: str,
    request_id: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": False,
            "error_code": error_code,
            "message": message,
            "request_id": request_id or new_request_id(),
        },
        headers=headers or {},
    )


def get_request_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", None)
    if not rid:
        rid = new_request_id()
        request.state.request_id = rid
    return rid
