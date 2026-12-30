"""Optional, offline smoke test of a newly configured pilot.example.invalid seed.

Run venv/bin/python -IB smoke.py with the fictional password on stdin immediately
after configure.py a pilot.example.invalid. No DNS, listeners or live pair.
"""
import asyncio
from contextlib import AsyncExitStack, chdir, closing, redirect_stderr, redirect_stdout
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
HOST = "pilot.example.invalid"
LOGIN = "/staff/login"
ALERT = "/staff/server-alert"
POST = "/staff-rooms/messages"
SESSION = "__Host-hoikuict_staff_session"
step = "preflight"


def require(ok):
    if not ok:
        raise ValueError("smoke check failed")


def isolate(event, args):
    # asyncio needs a local socketpair for waking its event loop. Even Unix-domain
    # connect/bind is denied. Requests go through ASGI without opening sockets.
    if ((event == "socket.__new__" and args[1] != socket.AF_UNIX)
            or event in {"socket.connect", "socket.bind", "socket.getaddrinfo",
                         "socket.gethostbyname", "socket.gethostbyaddr", "socket.sendto",
                         "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"}):
        raise PermissionError("Offline smoke test")


def original():
    """Read only the untouched initial archive, checking lineage without opening Store."""
    import auto_store
    from configure import private_file
    import duo_node
    import kit
    import twin_store

    runtime = ROOT / "twin"
    store = runtime / "store"
    for folder in (ROOT, runtime, store, ROOT / "seed"):
        require(folder.is_dir() and not folder.is_symlink()
                and folder.stat().st_uid == os.geteuid() and not folder.stat().st_mode & 0o077)
    require(kit.HOST == HOST and private_file(kit.ROLE, 1) == b"a")
    require(not os.path.lexists(ROOT / ".lock"))
    require({p.name for p in runtime.iterdir()} == {"store"})
    blob = private_file(ROOT / "transfer.zip", auto_store.MAX_ARCHIVE)
    sha = duo_node.digest(blob)
    head = private_file(store / "HEAD.json", 1024)
    require(head == twin_store._json(dict(
        build=kit.BUILD, role="a", chain=[twin_store._entry("", "s", sha)])))
    require({p.name for p in store.iterdir()} == {"HEAD.json", sha + ".zip"})
    require(private_file(store / (sha + ".zip"), auto_store.MAX_ARCHIVE) == blob)
    return blob


def check_seed(blob, work):
    import auto_store
    import kit
    require(kit.APP.is_dir() and not kit.APP.is_symlink())
    require(not any(p.is_symlink() for p in kit.APP.rglob("*")))
    require(not any(kit.APP.glob(".env*")) and not any(kit.APP.glob("*.db*")))
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        stage = Path(tmp)
        require(auto_store.unpack(blob, stage) == {"messages": 1, "attachments": 0})
        with closing(sqlite3.connect((stage / kit.DB).as_uri() + "?mode=ro&immutable=1",
                                     uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            for query, expected in (
                ("SELECT email, display_name, staff_role FROM users",
                 [("kit-admin@example.invalid", "試験管理者", "admin")]),
                ("SELECT login_id FROM password_credentials", [("kit-admin",)]),
                ("SELECT name FROM classrooms", [("試験組",)]),
                ("SELECT body FROM messages",
                 [("架空園の試験環境です。実在する人の情報は入力しないでください。",)]),
                ("SELECT count(*) FROM children", [(0,)]),
                ("SELECT count(*) FROM auth_sessions", [(0,)]),
            ):
                require(db.execute(query).fetchall() == expected)


async def exercise(work, blob, password):
    global step
    import duo_node
    import httpx
    import kit
    from public_worker import PublicWorker

    step = "isolated worker startup"
    duo_node.ROOT = work
    duo_node.STATE = work / "base.zip"
    with duo_node.STATE.open("xb") as out:
        out.write(blob)
    duo_node.setup()
    worker = PublicWorker("a")
    alerts = kit.new_pair_alerts()
    require(alerts is not None)
    jar = httpx.Cookies()

    async def call(path, expected, fields=None, *, paired=True, csrf=True, cookies=None):
        active = jar if cookies is None else cookies
        headers = {"x-kit-address": "127.0.0.1"}
        if fields is not None:
            headers["Origin"] = kit.ORIGIN
            if csrf:
                fields = dict(fields, csrf_token=active["hoikuict_csrf"])
        req = httpx.Request("GET" if fields is None else "POST", kit.ORIGIN + path,
                            headers=headers, cookies=active, data=fields)
        result = await worker.relay(
            req.method, path, req.headers.multi_items(), duo_node.encode(req.content),
            alerts.status("a") if paired else None,
        )
        require(result["status"] == expected)
        response = httpx.Response(expected, headers=result["headers"],
                                  content=duo_node.decode(result["body"]), request=req)
        active.extract_cookies(response)
        return response, result["state"]

    # begin() changes cwd to the temporary app. Return before cleanup.
    async with AsyncExitStack() as stack:
        await worker.begin(duo_node.digest(blob), stack)
        stack.callback(os.chdir, work)
        step = "anonymous protection"
        for path in ("/", ALERT, "/staff-rooms/"):
            response, _ = await call(path, 303)
            require(response.headers.get("location") == LOGIN)
        await call("/healthz", 404)
        await call(POST, 401, {"body": "blocked"}, csrf=False)

        step = "login"
        await call(LOGIN, 200)
        response, _ = await call(LOGIN, 303, dict(
            login_id="kit-admin", password=password, redirect_to="/"))
        require(response.headers.get("location") == "/" and jar.get(SESSION))
        require(any(c.name == SESSION and c.secure and c.has_nonstandard_attr("HttpOnly")
                    for c in jar.jar))
        step = "single-node visibility"
        home, _ = await call("/", 200, paired=False)
        require('id="server-alert"' not in home.text)
        await call(ALERT, 404, paired=False)

        async def status(kind):
            global step
            step = "paired alert " + kind
            home, _ = await call("/", 200)
            require('id="server-alert"' in home.text and f'data-kind="{kind}"' in home.text)
            response, _ = await call(ALERT, 200)
            fields = response.json()
            require(set(fields) - {"disk"} == {"kind", "node", "at", "remaining"})
            require(fields["kind"] == kind and fields["node"] == "a")
            require("no-store" in response.headers.get("cache-control", ""))
            if kind == "ok":
                require(0 < fields["remaining"] <= 30)

        await status("normal")
        alerts.timeout()
        await status("lost")
        step = "missing CSRF"
        await call(POST, 403, {"body": "blocked"}, csrf=False)
        step = "fictional post and snapshot"
        message = "架空試験投稿 smoke-test"
        response, state = await call(POST, 303, {"body": message})
        require(response.headers.get("location") == "/staff-rooms/")
        timeline, _ = await call("/staff-rooms/", 200)
        require(message in timeline.text)
        data = duo_node.decode(state["blob"])
        require(duo_node.digest(data) == state["sha"] and data != blob)
        require(duo_node.inspect(data, root=work) == {"messages": 2, "attachments": 0})
        alerts.observe(False)
        await status("sync")
        alerts.observe(True)
        await status("ok")

        step = "logout and revocation"
        prior = httpx.Cookies(jar)
        await call("/staff/logout", 303, {"redirect_to": "/"})
        require(not jar.get(SESSION))
        await call(ALERT, 303)
        await call("/", 303, cookies=prior)


def main():
    global step
    require(sys.platform == "linux" and os.geteuid() != 0 and len(sys.argv) == 1)
    require(sys.flags.isolated and sys.dont_write_bytecode and not sys.stdin.isatty())
    require(Path(sys.executable) == ROOT / "venv/bin/python")
    require(not any(k.startswith(("HOIKUICT_", "HOIKU_", "UVICORN_")) or k == "FORWARDED_ALLOW_IPS"
                    for k in os.environ))
    require(not (ROOT / "hostname").is_symlink()
            and (ROOT / "hostname").read_bytes() == (HOST + "\n").encode("ascii"))
    os.umask(0o077)
    sys.addaudithook(isolate)
    sys.path.insert(0, str(ROOT))
    from configure import password_input

    step = "only a fresh fictional A seed is allowed"
    blob = original()
    with tempfile.TemporaryDirectory(prefix="kit-smoke-", dir="/tmp") as tmp:
        work = Path(tmp)
        with chdir(work):
            check_seed(blob, work)
            step = "fictional password from stdin"
            password = password_input()
            asyncio.run(exercise(work, blob, password))
    step = "unchanged original seed and HEAD"
    require(original() == blob)


if __name__ == "__main__":
    # Never log application responses, SQL parameters, cookies or credentials.
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            main()
    except Exception as error:
        raise SystemExit(f"FAIL: {step} ({type(error).__name__})") from None
    print("PASS: offline ASGI, anonymous access denied, login, single/paired alerts, "
          "CSRF, fictional post, recovery, logout, original HEAD unchanged")
