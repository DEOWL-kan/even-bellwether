"""Default-deny outbound HTTP transport guard (GuardedAsyncTransport)."""
from __future__ import annotations

import os
import urllib.request

import httpx

from .config import Settings
from .errors import OfflineEgressBlockedError

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

SERVICE_HOST_MAP = {
    "api.openai.com": "live_openai_enabled",
    "data-api.binance.vision": "live_binance_public_enabled",
    "testnet.binance.vision": "live_binance_testnet_enabled",
    "api.telegram.org": "live_telegram_enabled",
    "api.notion.com": "live_notion_enabled",
}


def _host_bypasses_proxy(host: str) -> bool:
    raw = ",".join(
        filter(None, [os.environ.get("NO_PROXY", ""), os.environ.get("no_proxy", "")])
    )
    if not raw.strip():
        return False
    h = host.lower().strip()
    for entry in raw.split(","):
        tok = entry.strip().lower()
        if not tok:
            continue
        if tok == "*":
            return True
        if tok.startswith(".") and (h == tok[1:] or h.endswith(tok)):
            return True
        if h == tok:
            return True
    return False


def _resolve_live_https_proxy(settings: Settings) -> str | None:
    """Resolve system/env HTTP(S) proxy ONLY when live external calls are explicitly enabled."""
    if not settings.live_external_calls_enabled:
        return None
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = (os.environ.get(env_key) or "").strip()
        if val.startswith(("http://", "https://")):
            return val
    try:
        proxies = urllib.request.getproxies()
        for pk in ("https", "http"):
            val = (proxies.get(pk) or "").strip()
            if val.startswith(("http://", "https://")):
                return val
    except Exception:
        pass
    return None


class GuardedAsyncTransport(httpx.AsyncBaseTransport):
    """Wraps an inner AsyncBaseTransport with default-deny egress & per-service flag checks."""

    def __init__(self, settings: Settings, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._custom_inner = inner is not None
        self._direct_inner = inner or httpx.AsyncHTTPTransport()
        proxy_url = None if inner is not None else _resolve_live_https_proxy(settings)
        self._proxy_inner = httpx.AsyncHTTPTransport(proxy=proxy_url) if proxy_url else None

    def check_request_allowed(self, request: httpx.Request) -> None:
        host = (request.url.host or "").lower()
        scheme = (request.url.scheme or "").lower()
        if host in LOOPBACK_HOSTS:
            return
        if not self._settings.live_external_calls_enabled:
            raise OfflineEgressBlockedError(f"Blocked outbound request to {host} while LIVE_EXTERNAL_CALLS_ENABLED=false.")
        if scheme != "https":
            raise OfflineEgressBlockedError(f"Blocked non-HTTPS outbound request to {scheme}://{host}.")
        flag_name = SERVICE_HOST_MAP.get(host)
        if not flag_name:
            raise OfflineEgressBlockedError(f"Host {host} is not in the Bellwether outbound allowlist.")
        if not getattr(self._settings, flag_name, False):
            raise OfflineEgressBlockedError(f"Blocked outbound request to {host} because {flag_name}=false.")

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.check_request_allowed(request)
        host = (request.url.host or "").lower()
        if (
            not self._custom_inner
            and self._proxy_inner is not None
            and host not in LOOPBACK_HOSTS
            and not _host_bypasses_proxy(host)
        ):
            return await self._proxy_inner.handle_async_request(request)
        return await self._direct_inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._direct_inner.aclose()
        if self._proxy_inner is not None:
            await self._proxy_inner.aclose()


def make_guarded_client(settings: Settings, inner: httpx.AsyncBaseTransport | None = None, timeout: float = 15.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=GuardedAsyncTransport(settings, inner=inner),
        follow_redirects=False,
        timeout=timeout,
    )
