"""Worker protocol for the two-machine beta. No listener and no SSH command execution."""

import base64
import contextlib
import hashlib
import json
import os
import select
import sys
import tempfile
from pathlib import Path

import auto_store
import kit

# Base64 snapshot + bounded history + forwarded request and response.
FRAME_LIMIT = 128 * 1024 * 1024
ROOT = kit.ROOT / "twin"
STATE = ROOT / "base.zip"


def need(ok, why):
    if not ok:
        raise ValueError(why)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return base64.b64encode(data).decode("ascii")


def decode(text):
    return base64.b64decode(text, validate=True)


def inspect(data, *, root=None):
    with tempfile.TemporaryDirectory(dir=root or ROOT) as folder:
        return auto_store.unpack(data, Path(folder))


def setup():
    os.umask(0o077)
    need(
        kit.ROOT.resolve() == kit.ROOT and not kit.ROOT.stat().st_mode & 0o022,
        "unsafe install directory",
    )
    need(kit.ROLE.is_file() and not kit.ROLE.is_symlink(), "invalid role file")
    need(
        os.geteuid() != 0
        and ROOT.is_dir()
        and not ROOT.is_symlink()
        and ROOT.stat().st_uid == os.geteuid()
        and ROOT.stat().st_mode & 0o077 == 0
        and not STATE.is_symlink(),
        "private runtime directory required",
    )
    need(
        not any(
            n.startswith(("HOIKU_", "HOIKUICT_", "UVICORN_")) or n == "FORWARDED_ALLOW_IPS"
            for n in os.environ
        ),
        "environment",
    )


class Worker:
    def __init__(self, role):
        self.role = role
        self.boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        self.client = None

    def snapshot(self):
        data = auto_store.pack(self.run, delta=getattr(kit, "DELTA_SYNC", False))
        return dict(sha=digest(data), blob=encode(data))

    async def health(self):
        need(self.client is not None, "offline")
        self.client.cookies.clear()
        resp = await self.client.get("/healthz")
        self.client.cookies.clear()
        need(resp.status_code == 200 and resp.json().get("status") == "ok", "health")
        return dict(boot=self.boot)

    async def run_pipe(self):
        async with contextlib.AsyncExitStack() as stack:
            while True:
                if not select.select([sys.stdin], [], [], 60)[0]:
                    return
                line = sys.stdin.buffer.readline(FRAME_LIMIT)
                if not line:
                    return
                need(line.endswith(b"\n"), "incomplete frame")
                request = json.loads(line)
                action = request["action"]
                args = request["args"]
                if action == "begin":
                    result = await self.begin(stack=stack, **args)
                elif action == "backup" and getattr(kit, "PAIRED_BACKUPS", False):
                    from kit_backup import worker_tick

                    result = worker_tick(self, **args)
                elif action == "probe":
                    result = await self.health()
                elif action == "relay":
                    result = await self.relay(**args)
                else:
                    return
                wire = json.dumps(result, separators=(",", ":")).encode()
                need(len(wire) < FRAME_LIMIT, "worker reply too large")
                sys.stdout.buffer.write(wire + b"\n")
                sys.stdout.buffer.flush()
