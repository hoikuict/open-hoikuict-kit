"""One exchange at a time over pinned SSH or the private application pipe."""

import json
import subprocess
import threading
from contextlib import suppress
from queue import Empty, Queue

import kit
from duo_node import FRAME_LIMIT


class LinkError(Exception):
    pass


class Pipe:
    def __init__(self, argv, pass_fds=()):
        # Both argument lists are assembled in twin.py. No shell, inherited
        # command from a request, or executable selected through PATH.
        if (
            not isinstance(argv, list)
            or not argv
            or argv[0] not in ("/usr/bin/ssh", str(kit.PYTHON))
        ):
            raise LinkError("unexpected child process")
        self.p = subprocess.Popen(  # noqa: S603 -- limited to the two programs above
            argv,
            cwd=kit.ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            pass_fds=pass_fds,
            start_new_session=True,
        )
        self.dead = False

    def ask(self, action, limit=18, **args):
        if self.dead:
            raise LinkError()
        replies = Queue()

        def exchange():
            try:
                buf = json.dumps(dict(action=action, args=args), separators=(",", ":")).encode()
                if len(buf) >= FRAME_LIMIT:
                    raise LinkError()
                self.p.stdin.write(buf + b"\n")
                self.p.stdin.flush()
                line = self.p.stdout.readline(FRAME_LIMIT)
                if not line.endswith(b"\n"):
                    raise LinkError()
                replies.put(json.loads(line))
            except Exception:
                replies.put(None)

        threading.Thread(target=exchange, daemon=True).start()
        try:
            msg = replies.get(timeout=limit)
        except Empty:
            msg = None
        if not isinstance(msg, dict):
            self.close()
            raise LinkError()
        return msg

    def close(self):
        if self.dead:
            return
        self.dead = True
        # Never poll an old pipe for a late reply after switching epochs.
        if self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait(timeout=3)
        # A buffered last write may fail again on close after the peer has gone.
        for stream in (self.p.stdin, self.p.stdout):
            with suppress(OSError):
                stream.close()
