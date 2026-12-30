"""Local cloudflared ingress for a dedicated host. Staff sessions are checked in ASGI.

Only use this on the same machine as the connector. Forwarded client addresses
are trusted for rate limiting, not authentication. Do not expose the listener.
"""

import asyncio
from collections import Counter, deque
from ipaddress import ip_address
from time import monotonic
from urllib.parse import unquote

import aiohttp
from aiohttp import web
from kit import HOST
from multidict import CIMultiDict
from yarl import URL

ORIGIN = "https://" + HOST
BACKEND = "http://127.0.0.1:18181"
LIMIT = 6 * 1024 * 1024
LOGIN_LIMIT = 16 * 1024
HTTP = web.AppKey("http", aiohttp.ClientSession)
METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}
REQUEST_HEADERS = {
    "accept",
    "accept-language",
    "content-type",
    "cookie",
    "user-agent",
    "origin",
    "prefer",
    "range",
    "x-csrf-token",
    "x-requested-with",
    "x-checks-open",
    "x-reply-request",
    "x-handwriting-user",
    "x-timeline-client",
    "hx-request",
    "hx-target",
    "hx-trigger",
    "hx-current-url",
}
DROP = {
    "connection",
    "content-length",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "server",
    "date",
    "alt-svc",
    "x-g5s-node",
    "x-kit-address",
    "expires",
    "cache-control",
    "cdn-cache-control",
    "cloudflare-cdn-cache-control",
    "refresh",
    "proxy-connection",
}
PRIVATE_PREFIXES = ("/_", "/healthz", "/openapi", "/docs", "/redoc", "/metrics")


def staff_path(path):
    """Check the decoded application path, excluding internal and non-staff portals."""
    return (
        path.startswith("/")
        and "//" not in path
        and "\\" not in path
        and "%" not in path
        and not any(ord(c) < 32 or ord(c) == 127 or c in "?#" for c in path)
        and not any(segment in {".", ".."} for segment in path.split("/"))
        and not path.lower().startswith(PRIVATE_PREFIXES)
        and path.lower().split("/", 2)[1] not in {"parent-portal", "guardian"}
    )


class MinuteLimit:
    """One bounded rolling window, including across changes of client IP."""

    def __init__(self, total, per_ip):
        self.total = total
        self.per_ip = per_ip
        self.events = deque()
        self.count = Counter()

    def check(self, address):
        now = monotonic()
        while self.events and self.events[0][0] <= now - 60:
            _, old = self.events.popleft()
            self.count[old] -= 1
            if not self.count[old]:
                del self.count[old]
        if len(self.events) >= self.total or self.count[address] >= self.per_ip:
            raise web.HTTPTooManyRequests(headers={"Retry-After": "60"})
        self.events.append((now, address))
        self.count[address] += 1


def validate(request):
    headers = request.headers
    ips = headers.getall("CF-Connecting-IP", [])
    if (
        headers.getall("Host", []) != [HOST]
        or headers.getall("X-Forwarded-Proto", []) != ["https"]
        or len(ips) != 1
        or "%" in ips[0]
    ):
        raise web.HTTPForbidden()
    try:
        address = str(ip_address(ips[0]))
    except ValueError:
        raise web.HTTPForbidden() from None

    raw = request.raw_path.partition("?")[0]
    try:
        path = unquote(raw, errors="strict")
    except UnicodeError:
        raise web.HTTPNotFound() from None
    if (
        not request.raw_path.isascii()
        or "#" in request.raw_path
        or not raw.startswith("/")
        or "%2f" in raw.lower()
        or not staff_path(path)
        or "Upgrade" in headers
    ):
        raise web.HTTPNotFound()
    # The local serialized transport stores one value per name. Reject ambiguity
    # instead of silently selecting a different cookie or CSRF header downstream.
    if any(
        len(headers.getall(key, [])) > 1
        for key in ("Cookie", "X-CSRF-Token", "Content-Type")
    ):
        raise web.HTTPBadRequest()
    if "Content-Encoding" in headers:
        raise web.HTTPUnsupportedMediaType()
    login = path.rstrip("/") == "/staff/login"
    if request.method not in ({"GET", "POST"} if login else METHODS):
        raise web.HTTPForbidden()
    origins = headers.getall("Origin", [])
    if request.method in {"GET", "HEAD"}:
        if request.body_exists or (origins and origins != [ORIGIN]):
            raise web.HTTPForbidden()
    elif origins != [ORIGIN] or headers.getall("Sec-Fetch-Site", []) not in (
        [],
        ["same-origin"],
    ):
        raise web.HTTPForbidden()
    return address, login and request.method == "POST"


def request_headers(headers, address):
    out = CIMultiDict(
        (key, value) for key, value in headers.items() if key.lower() in REQUEST_HEADERS
    )
    # Separately serialized headers must round-trip through the worker's HTTP client.
    # Reject unsupported values here instead of failing a running worker.
    if any(not value.isascii() or not value.isprintable() for value in out.values()):
        raise web.HTTPBadRequest()
    out["Accept-Encoding"] = "identity"
    out["X-Kit-Address"] = address
    return out


def single_attempt():
    """Per-request middleware: do not replay even PUT or DELETE on disconnect."""
    attempted = False

    async def dispatch(request, handler):
        nonlocal attempted
        if attempted:
            raise aiohttp.ClientError(
                "No automatic replay of an unacknowledged operation"
            )
        attempted = True
        return await handler(request)

    return dispatch


def response_headers(headers):
    out = CIMultiDict()
    for key, value in headers.items():
        name = key.lower()
        if name in DROP or name.startswith("access-control-"):
            continue
        if name == "set-cookie" and "secure" not in {
            s.strip().lower() for s in value.split(";")[1:]
        }:
            value += "; Secure"
        if name in {"location", "hx-redirect", "hx-location"}:
            if (
                "\\" in value
                or value.startswith("//")
                or any(ord(c) < 32 for c in value)
                or not value.startswith(("/", ORIGIN + "/"))
            ):
                raise web.HTTPBadGateway()
        out.add(key, value)
    return out


async def prepare(request, response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers.add(
        "Content-Security-Policy",
        "base-uri 'self'; object-src 'none'; frame-ancestors 'self'; form-action 'self'",
    )


async def resources(app):
    async with aiohttp.ClientSession(
        trust_env=False,
        cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False,
        connector=aiohttp.TCPConnector(limit=4, force_close=True),
        timeout=aiohttp.ClientTimeout(total=35),
    ) as http:
        app[HTTP] = http
        yield


def application():
    requests = MinuteLimit(total=1200, per_ip=300)
    logins = MinuteLimit(total=24, per_ip=6)
    slots = asyncio.Semaphore(
        12
    )  # Includes uploads and requests waiting for a connector.

    async def forward(request):
        address, login = validate(request)
        requests.check(address)
        if login:
            logins.check(address)
        headers = request_headers(request.headers, address)
        if slots.locked():
            raise web.HTTPServiceUnavailable()
        async with slots:
            limit = LOGIN_LIMIT if login else LIMIT
            if request.content_length and request.content_length > limit:
                raise web.HTTPRequestEntityTooLarge(limit, request.content_length)
            body = bytearray()
            try:
                async with asyncio.timeout(15):
                    async for chunk in request.content.iter_chunked(65536):
                        if len(body) + len(chunk) > limit:
                            raise web.HTTPRequestEntityTooLarge(
                                limit, len(body) + len(chunk)
                            )
                        body.extend(chunk)
            except TimeoutError:
                raise web.HTTPRequestTimeout() from None
            try:
                async with request.app[HTTP].request(
                    request.method,
                    URL(BACKEND + request.raw_path, encoded=True),
                    headers=headers,
                    data=bytes(body),
                    allow_redirects=False,
                    middlewares=(single_attempt(),),
                ) as result:
                    reply = bytearray()
                    async for chunk in result.content.iter_chunked(65536):
                        if len(reply) + len(chunk) > LIMIT:
                            raise web.HTTPBadGateway()
                        reply.extend(chunk)
                    return web.Response(
                        status=result.status,
                        body=reply,
                        headers=response_headers(result.headers),
                    )
            except (aiohttp.ClientError, TimeoutError):
                # A write may already have committed. Never replay it.
                raise web.HTTPServiceUnavailable() from None

    app = web.Application(
        client_max_size=LIMIT, handler_args={"auto_decompress": False}
    )
    app.cleanup_ctx.append(resources)
    app.on_response_prepare.append(prepare)
    app.router.add_route("*", "/{path:.*}", forward)
    return app


if __name__ == "__main__":
    web.run_app(
        application(), host="127.0.0.1", port=18184, backlog=32, access_log=None
    )
