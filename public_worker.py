"""Keep the serialized app isolated and enforce staff authentication on every business route."""

import ipaddress
import os
import shutil
import sys
import tempfile
from pathlib import Path

import auto_store
import duo_node as worker
import httpx
import kit
from dotenv import load_dotenv
from edge import LIMIT, METHODS, staff_path


class StaffOnly:
    def __init__(self, app, ha_status=None):
        self.app = app
        self.ha_status = ha_status

    async def __call__(self, scope, receive, send):
        from starlette.requests import Request
        from starlette.responses import JSONResponse, RedirectResponse, Response

        from auth import get_optional_current_staff_user

        path = scope["path"]
        if not staff_path(path):
            return await Response(status_code=404)(scope, receive, send)
        login = path == "/staff/login"
        user = None if login else get_optional_current_staff_user(Request(scope))
        if not login and not user:
            if scope["method"] in ("GET", "HEAD"):
                return await RedirectResponse("/staff/login", status_code=303)(
                    scope, receive, send
                )
            return await Response(status_code=401)(scope, receive, send)
        # Only the controller can supply state. Never derive it from HTTP headers.
        # Re-check the role on each poll to handle a revoked session or demotion.
        state = scope.setdefault("state", {})
        state.pop("hoiku_ha", None)
        if user and user.is_admin and self.ha_status is not None:
            state["hoiku_ha"] = self.ha_status
        elif path == "/staff/server-alert":
            response = JSONResponse(
                {},
                status_code=403 if self.ha_status is not None else 404,
                headers={"Cache-Control": "private, no-store"},
            )
            return await response(scope, receive, send)
        await self.app(scope, receive, send)


class PublicWorker(worker.Worker):
    async def begin(self, sha, stack):
        import image_policy
        image_policy.apply()
        worker.need(self.client is None, "worker already active")
        blob = worker.STATE.read_bytes()
        worker.need(worker.digest(blob) == sha, "invalid snapshot")
        parent = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="work-", dir=worker.ROOT)
        )
        self.run = Path(parent) / "app"
        shutil.copytree(kit.APP, self.run)
        auto_store.unpack(blob, self.run)
        os.chdir(self.run)
        sys.path.insert(0, str(self.run))
        kit.check_config(self.run)
        load_dotenv(self.run / kit.ENV, override=True, interpolate=False)
        # No side effects or external messages during the fictional-data phase.
        os.environ["HOIKUICT_RESTORE_PROBE"] = "1"
        os.environ["HOIKUICT_BACKUP_FORMAT_VERSION"] = "2"
        import security_config as conf
        from main import app

        worker.need(
            conf.is_production()
            and conf.secure_cookie_enabled()
            and conf.csrf_enforced(),
            "unsafe app profile",
        )
        await stack.enter_async_context(app.router.lifespan_context(app))
        self.app = app
        self.client = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url=kit.ORIGIN,
                trust_env=False,
                follow_redirects=False,
            )
        )
        await self.health()
        return self.snapshot()

    async def relay(self, method, path, headers, body, ha_status=None):
        worker.need(
            path.startswith("/") and not path.startswith("//") and "\\" not in path,
            "route",
        )
        worker.need(method in METHODS, "verb")
        meta = httpx.Headers(headers)
        address = str(ipaddress.ip_address(meta.pop("x-kit-address")))
        meta["Host"] = kit.HOST
        meta["Accept-Encoding"] = "identity"
        transport = httpx.ASGITransport(
            app=StaffOnly(self.app, ha_status),
            client=(address, 0),
            raise_app_exceptions=False,
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url=kit.ORIGIN,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            req = client.build_request(
                method, path, headers=meta, content=worker.decode(body)
            )
            worker.need(
                req.url.scheme == "https"
                and req.url.host == kit.HOST
                and req.url.port in (None, 443)
                and not req.url.userinfo,
                "origin",
            )
            response = await client.send(req)
        worker.need(len(response.content) <= LIMIT, "response too large")
        fields = [
            (k, v)
            for k, v in response.headers.multi_items()
            if k.lower() != "content-encoding"
        ]
        return dict(
            status=response.status_code,
            headers=fields,
            body=worker.encode(response.content),
            state=self.snapshot(),
        )
