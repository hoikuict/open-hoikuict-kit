"""Loopback HTTP adapter. Never expose the controller port externally."""

import base64
import datetime
import json
import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer as _Server


class ThreadingHTTPServer(_Server):
    """The edge limits requests too. Bound internal socket readers independently."""

    def __init__(self, address, handler):
        if address[0] != "127.0.0.1":
            raise ValueError("loopback only")
        self.slots = threading.BoundedSemaphore(18)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


MAX_BODY = 6 * 1024 * 1024
SKIP = {
    "connection",
    "transfer-encoding",
    "content-length",
    "upgrade",
    "keep-alive",
    "proxy-authorization",
    "proxy-authenticate",
    "te",
    "trailer",
    "forwarded",
    "x-forwarded-proto",
    "x-forwarded-for",
    "x-forwarded-host",
    "expect",
}


def record(event, **fields):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")
    print(json.dumps(dict(at=now, event=event, **fields)), flush=True)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_one_request(self):
        self.connection.settimeout(18)
        super().handle_one_request()

    def route(self):
        pair = self.server.pair
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = -1
        if (
            self.headers.get_all("Host") != ["127.0.0.1:" + str(self.server.server_port)]
            or not self.path.startswith("/")
            or self.path.startswith("//")
            or "Transfer-Encoding" in self.headers
            or not 0 <= size <= MAX_BODY
            or len(self.headers.get_all("Content-Length") or []) > 1
            or (size > 0 and self.command in {"GET", "HEAD"})
        ):
            self.send_error(400)
            return
        data = self.rfile.read(size)
        if len(data) != size:
            return
        headers = {k: v for k, v in self.headers.items() if k.lower() not in SKIP}
        with pair.lock:
            if not pair.ready or pair.end.is_set():
                self.send_error(503)
                return
            if self.path == "/_g5s" and self.command == "GET":
                state = dict(
                    active=pair.active,
                    failovers=pair.failovers,
                    copies=pair.changes,
                    sample=pair.sample,
                )
                body, status, outgoing = (
                    json.dumps(state).encode(),
                    200,
                    [("Content-Type", "application/json")],
                )
            else:
                try:
                    if pair.call(pair.active, "health")["status"] != "up":
                        self.send_error(503)
                        return
                    res = pair.relay(
                        method=self.command,
                        path=self.path,
                        headers=headers,
                        body=base64.b64encode(data).decode("ascii"),
                    )
                except Exception as exc:
                    pair.freeze(exc)
                    self.send_error(503)
                    return
                body, status, outgoing = (
                    base64.b64decode(res["body"], validate=True),
                    res["status"],
                    res["headers"],
                )
                if (
                    not isinstance(status, int)
                    or not 200 <= status <= 599
                    or len(body) > MAX_BODY
                    or len(outgoing) > 100
                    or any(
                        not k.isascii() or not k.isprintable() or ":" in k or "\r" in v or "\n" in v
                        for k, v in outgoing
                    )
                ):
                    self.send_error(502)
                    return
        self.send_response_only(status)
        for name, value in outgoing:
            if name.lower() not in SKIP:
                self.send_header(name, value)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = route
