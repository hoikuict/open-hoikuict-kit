"""Offline ingress contracts. No socket or existing kit configuration is used."""

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import httpx
from aiohttp import web
from multidict import CIMultiDict
from starlette.responses import JSONResponse

ROOT = Path(__file__).resolve().parents[1]
HOST = "pilot.example.invalid"
ORIGIN = "https://" + HOST
ADDRESS = "192.0.2.15"


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


# Load just the ingress and ASGI filter, without starting the Linux pair worker.
with patch.dict(
    sys.modules,
    kit=SimpleNamespace(HOST=HOST, ORIGIN=ORIGIN),
    duo_node=SimpleNamespace(Worker=object),
    auto_store=SimpleNamespace(),
):
    edge = module("edge")
    sys.modules["edge"] = edge
    worker = module("public_worker")


def request(path="/", method="GET", **headers):
    fields = CIMultiDict(
        {"Host": HOST, "X-Forwarded-Proto": "https", "CF-Connecting-IP": ADDRESS}
    )
    fields.update(headers)
    return SimpleNamespace(
        headers=fields, raw_path=path, method=method, body_exists=False
    )


class EdgeTests(unittest.TestCase):
    def test_login_and_same_origin_contract(self):
        self.assertEqual(
            edge.validate(request("/staff/login?redirect_to=/")), (ADDRESS, False)
        )
        self.assertEqual(
            edge.validate(request("/staff/login", "POST", Origin=ORIGIN)),
            (ADDRESS, True),
        )
        self.assertEqual(
            edge.validate(request("/staff/logout", "POST", Origin=ORIGIN)),
            (ADDRESS, False),
        )
        for req in (
            request("/", Host="other.example.invalid"),
            request(**{"X-Forwarded-Proto": "http"}),
            request(**{"CF-Connecting-IP": "unknown"}),
            request("/staff/login", "POST"),
            request("/staff/login", "POST", Origin="https://other.example.invalid"),
            request("/", "POST", Origin=ORIGIN, **{"Sec-Fetch-Site": "cross-site"}),
        ):
            with self.assertRaises(web.HTTPForbidden):
                edge.validate(req)

    def test_incoming_headers_have_one_trusted_source(self):
        for name in (
            "Host",
            "CF-Connecting-IP",
            "X-Forwarded-Proto",
            "Origin",
            "Cookie",
            "Content-Type",
            "X-CSRF-Token",
        ):
            req = request()
            req.headers.add(name, "first")
            req.headers.add(name, "second")
            with (
                self.subTest(name=name),
                self.assertRaises((web.HTTPForbidden, web.HTTPBadRequest)),
            ):
                edge.validate(req)
        req = request(
            **{
                "X-Kit-Address": "192.0.2.8",
                "X-Forwarded-For": "192.0.2.9",
                "X-Hoiku-Ha": "lost",
                "Cookie": "sample=test",
            }
        )
        address, _ = edge.validate(req)
        actual = edge.request_headers(req.headers, address)
        self.assertEqual(actual.getall("X-Kit-Address"), [ADDRESS])
        self.assertEqual(actual["Cookie"], "sample=test")
        for key in ("X-Forwarded-For", "X-Hoiku-Ha", "Host", "CF-Connecting-IP"):
            self.assertNotIn(key, actual)
        with self.assertRaises(web.HTTPBadRequest):
            edge.request_headers({"Content-Type": "日本語"}, ADDRESS)

    def test_only_staff_routes_are_available(self):
        for path in (
            "/_g5s",
            "/healthz",
            "/redoc",
            "/docs",
            "/metrics",
            "/openapi.json",
            "/guardian/terminal",
            "/parent-portal/",
            "/parent-portal/login",
        ):
            with self.subTest(path=path), self.assertRaises(web.HTTPNotFound):
                edge.validate(request(path))
        self.assertEqual(
            edge.validate(request("/settings/guardian-terminals/alert")),
            (ADDRESS, False),
        )
        self.assertEqual(
            edge.validate(request("/staff/server-alert")), (ADDRESS, False)
        )

    def test_same_origin_redirects_and_private_cookies(self):
        original = CIMultiDict(
            [
                ("Set-Cookie", "trial=a; HttpOnly"),
                ("Set-Cookie", "sample=b; Secure"),
                ("Location", "/staff/login"),
                ("HX-Redirect", ORIGIN + "/"),
                ("Cache-Control", "public"),
                ("Access-Control-Allow-Origin", "*"),
            ]
        )
        filtered = edge.response_headers(original)
        self.assertEqual(
            filtered.getall("Set-Cookie"),
            ["trial=a; HttpOnly; Secure", "sample=b; Secure"],
        )
        self.assertEqual(filtered["Location"], "/staff/login")
        self.assertEqual(filtered["HX-Redirect"], ORIGIN + "/")
        self.assertNotIn("Cache-Control", filtered)
        self.assertNotIn("Access-Control-Allow-Origin", filtered)
        for key in ("Location", "HX-Redirect", "HX-Location"):
            with self.subTest(key=key), self.assertRaises(web.HTTPBadGateway):
                edge.response_headers({key: "https://other.example.invalid/"})

    def test_rolling_window_is_bounded_and_expires(self):
        with patch.object(edge, "monotonic", return_value=0) as clock:
            limit = edge.MinuteLimit(total=2, per_ip=1)
            limit.check("first")
            with self.assertRaises(web.HTTPTooManyRequests):
                limit.check("first")
            limit.check("second")
            with self.assertRaises(web.HTTPTooManyRequests):
                limit.check("third")
            clock.return_value = 60
            limit.check("third")
            self.assertEqual(dict(limit.count), {"third": 1})


class StaffGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnected_write_is_not_replayed(self):
        send = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())
        dispatch = edge.single_attempt()
        with self.assertRaises(aiohttp.ServerDisconnectedError):
            await dispatch(None, send)
        with self.assertRaises(aiohttp.ClientError):
            await dispatch(None, send)
        send.assert_awaited_once()

    async def test_private_cache_and_frame_headers(self):
        result = web.Response()
        await edge.prepare(None, result)
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertEqual(result.headers["X-Frame-Options"], "SAMEORIGIN")
        self.assertIn(
            "frame-ancestors 'self'", result.headers["Content-Security-Policy"]
        )

    async def test_unconfigured_alerts_stay_off_for_admin(self):
        async def app(scope, receive, send):
            await JSONResponse(scope["state"].get("hoiku_ha"))(scope, receive, send)

        admin = SimpleNamespace(is_admin=True)
        auth = SimpleNamespace(get_optional_current_staff_user=lambda request: admin)
        with patch.dict(sys.modules, auth=auth):
            transport = httpx.ASGITransport(app=worker.StaffOnly(app))
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN, trust_env=False
            ) as client:
                response = await client.get("/", headers={"X-Hoiku-Ha": "lost"})
                self.assertIsNone(response.json())
                disabled = await client.get("/staff/server-alert")
                self.assertEqual(disabled.status_code, 404)
                self.assertIn("no-store", disabled.headers["Cache-Control"])

    async def test_staff_gate_and_live_role_changes(self):
        async def app(scope, receive, send):
            await JSONResponse(scope["state"].get("hoiku_ha"))(scope, receive, send)

        notice = dict(node="b", kind="lost", at="13:40", remaining=0)
        user = None
        auth = SimpleNamespace(get_optional_current_staff_user=lambda request: user)
        with patch.dict(sys.modules, auth=auth):
            transport = httpx.ASGITransport(app=worker.StaffOnly(app, notice))
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN, trust_env=False
            ) as client:
                self.assertEqual((await client.get("/staff/login")).status_code, 200)
                home = await client.get("/")
                self.assertEqual(home.status_code, 303)
                self.assertEqual(home.headers["location"], "/staff/login")
                self.assertEqual((await client.post("/staff/logout")).status_code, 401)
                user = SimpleNamespace(is_admin=True)
                self.assertEqual(
                    (await client.get("/staff/server-alert")).json(), notice
                )
                self.assertEqual((await client.get("/_g5s")).status_code, 404)
                user.is_admin = False
                self.assertIsNone((await client.get("/")).json())
                denied = await client.get("/staff/server-alert")
                self.assertEqual(denied.status_code, 403)
                self.assertIn("no-store", denied.headers["Cache-Control"])
                self.assertEqual(denied.json(), {})
