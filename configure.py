"""Initialize a fresh pair. No DNS, accounts, remote connections or services are changed."""
import argparse
from getpass import getpass
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import zipfile

from hostcheck import hostname

ROOT = Path(__file__).resolve().parent
PYTHON = ROOT / "venv/bin/python"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def write_new(name, data):
    with (ROOT / name).open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def private_file(path, maximum):
    attr = path.lstat()
    require(stat.S_ISREG(attr.st_mode) and attr.st_uid == os.geteuid()
            and attr.st_nlink == 1 and not attr.st_mode & 0o077 and 0 < attr.st_size <= maximum,
            "Expected a private file owned by this user")
    return path.read_bytes()


def join_file(path, expected):
    require(re.fullmatch("[a-f0-9]{64}", expected), "Supply the checksum from A")
    blob = private_file(path, 68 * 1024 * 1024)
    require(hashlib.sha256(blob).hexdigest() == expected, "Wrong seed checksum")
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        entry = z.getinfo(".env.g5s")
        require(0 < entry.file_size <= 8192, "Invalid configuration size")
        env = z.read(entry)
    return blob, env


def password_input():
    if sys.stdin.isatty():
        value = getpass("New fictional kit-admin password: ")
        require(getpass("Confirm: ") == value, "Passwords differ")
    else:
        value = sys.stdin.buffer.readline(1025).rstrip(b"\r\n").decode("utf-8")
    require(20 <= len(value) <= 120 and value.isprintable(), "Use 20 to 120 printable characters")
    return value


def initialize(args):
    os.umask(0o077)
    require(os.geteuid() != 0 and ROOT.stat().st_uid == os.geteuid()
            and not ROOT.stat().st_mode & 0o077, "Use a dedicated non-root account and chmod 700")
    require(not any(key.startswith(("HOIKUICT_", "HOIKU_", "UVICORN_")) or key == "FORWARDED_ALLOW_IPS"
                    for key in os.environ), "Remove inherited application settings")
    require(Path(sys.executable) == PYTHON and (ROOT / "app/assets/password-blocklist.txt").is_file(),
            "Run venv/bin/python configure.py after prepare_app.py")
    for item in ("hostname", "role", "ha.env", "config.sha256", "twin", "seed", "transfer.zip", ".lock"):
        require(not os.path.lexists(ROOT / item), "Initialize only an unused installation")
    host = hostname(args.hostname)
    if args.role == "a":
        secret = password_input()
        # Absolute private interpreter and script, validated DNS argument, no shell.
        subprocess.run([str(PYTHON), "-IB", str(ROOT / "bootstrap.py"), host],  # noqa: S603
                       cwd=ROOT, input=(secret + "\n").encode(), check=True)
        del secret
        env = private_file(ROOT / "seed/.env.g5s", 8192)
    else:
        blob, env = join_file(Path(args.file), args.sha256)
    write_new("hostname", (host + "\n").encode("ascii"))
    write_new("config.sha256", hashlib.sha256(env).hexdigest().encode())
    write_new("ha.env", b"HOIKUICT_HA_ENABLED=true\n")
    import kit
    import auto_store
    from twin_store import Store
    require(kit.HOST == host and kit.ROOT == ROOT, "Incorrect installation")
    if args.role == "a":
        blob = auto_store.pack(ROOT / "seed")
    runtime = ROOT / "twin"
    runtime.mkdir(mode=0o700)
    store = Store(runtime, args.role)
    store.seed(blob)
    check = Store(runtime, args.role)
    require(check.data() == blob and len(check.chain) == 1 and not check.blocked, "Check seed")
    if args.role == "a":
        write_new("transfer.zip", blob)
    # Write role last. No service should run on a partially initialized installation.
    write_new("role", args.role.encode("ascii"))
    print("Initialized", args.role.upper(), host, "SHA-256", hashlib.sha256(blob).hexdigest())
    print("No server started. Keep seed and transfer files private.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="role", required=True)
    a = cmds.add_parser("a", help="Create the initial fictional dataset once")
    a.add_argument("hostname")
    b = cmds.add_parser("b", help="Import A's private archive after checking its SHA-256")
    b.add_argument("hostname")
    b.add_argument("file")
    b.add_argument("sha256")
    args = parser.parse_args()
    try:
        initialize(args)
    except (ValueError, OSError, KeyError, RuntimeError, zipfile.BadZipFile,
            subprocess.CalledProcessError) as exc:
        detail = str(exc) if type(exc) is ValueError else type(exc).__name__
        parser.exit(1, "Stopped: " + detail + ". Inspect locally before retrying.\n")


if __name__ == "__main__":
    main()
