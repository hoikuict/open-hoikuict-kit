"""Create a private, fictional G5S seed from the clean ca21619 app bundle.

Called by configure.py in an isolated interpreter. Never start a server in
the seed directory.
"""
from contextlib import chdir, closing, redirect_stderr, redirect_stdout
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
import tempfile


ENV_FILE = ".env.g5s"
DATABASE = "hoikuict-beta-auth.db"
BLOCKLIST = "assets/password-blocklist.txt"


def configuration(host):
    from hostcheck import hostname
    hostname(host)
    origin = "https://" + host
    facility = "架空試験園-" + secrets.token_hex(6)
    return {
        "HOIKUICT_ENV": "production",
        "HOIKU_NURSERY_REF": facility,
        "HOIKUICT_FACILITY_NAME": facility,
        "HOIKUICT_DATABASE_URL": "sqlite:///./" + DATABASE,
        "HOIKUICT_ENABLE_MOCK_AUTH": "0",
        "HOIKUICT_ENABLE_MOCK_ROLE_OVERRIDE": "0",
        "HOIKUICT_STAFF_AUTH_MODE": "local_password",
        "HOIKUICT_PARENT_AUTH_MODE": "local_password",
        "HOIKUICT_PASSWORD_BLOCKLIST_PATH": BLOCKLIST,
        "HOIKUICT_SECRET_KEY": secrets.token_urlsafe(32),
        "HOIKUICT_LOGIN_THROTTLE_HMAC_KEY": secrets.token_urlsafe(32),
        "HOIKUICT_COOKIE_SECURE": "1",
        "HOIKUICT_CSRF_ENFORCE": "1",
        "HOIKUICT_KIOSK_ACCESS_MODE": "disabled",
        "HOIKUICT_PUSH_TRANSPORT": "disabled",
        "FORWARDED_ALLOW_IPS": "127.0.0.1",
        "HOIKUICT_ALLOWED_ORIGINS": origin,
        "HOIKUICT_PUBLIC_ORIGIN": origin,
        "HOIKUICT_PARENT_REGISTRATION_BASE_URL": origin,
        "HOIKUICT_STAFF_RECOVERY_BASE_URL": origin,
        # Keep this loopback port unserved. Do not configure a mail relay.
        "HOIKUICT_PARENT_MAIL_TRANSPORT": "smtp",
        "HOIKUICT_PARENT_MAIL_FROM": "noreply@example.invalid",
        "HOIKUICT_SMTP_HOST": "127.0.0.1",
        "HOIKUICT_SMTP_PORT": "1025",
        "HOIKUICT_SMTP_STARTTLS": "1",
    }


def initialize(stage, settings, password):
    from dotenv import dotenv_values
    import image_policy
    image_policy.apply()

    with open(ENV_FILE, "x", encoding="utf-8") as config:
        for name, value in settings.items():
            print(f"{name}={value}", file=config)
    if dotenv_values(ENV_FILE) != settings:
        raise ValueError("Invalid environment file")
    os.environ.update(settings)
    sys.path.insert(0, str(stage))
    import database
    import main
    from local_auth import activate_staff_password, bootstrap_admin
    from models import Classroom
    from routers.staff_rooms import _create_message
    from sqlmodel import Session

    # Validate production settings and initialize both DBs without starting
    # the ASGI lifespan, mail workers, or an HTTP listener.
    main.initialize_application()
    try:
        with Session(database.engine) as session:
            _, code = bootstrap_admin(
                session, login_id="kit-admin", display_name="試験管理者",
                email="kit-admin@example.invalid", reason="架空園の切替試験",
                actor="試験担当者", approver="試験責任者",
            )
            admin = activate_staff_password(
                session, activation_code=code, password=password, password_confirmation=password,
            )
            room = Classroom(name="試験組", display_order=1)
            session.add(room)
            session.flush()
            _create_message(
                session, room_id=room.id, author_name=admin.display_name, author_user_id=admin.id,
                body="架空園の試験環境です。実在する人の情報は入力しないでください。",
                parent_message_id=None, uploaded_files=[],
            )
    finally:
        database.engine.dispose()

    for name in (DATABASE, "data/facility.sqlite"):
        # A read-only WAL connection can leave new -wal and -shm files
        # behind. Finish the checkpoint in the private stage before shipping.
        with closing(sqlite3.connect((stage / name).as_uri() + "?mode=rw", uri=True)) as db:
            if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise ValueError("Database checkpoint failed")
            if (db.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                    or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise ValueError("Database check failed")


def create_seed(base, host, password):
    source = base / "app"
    target = base / "seed"
    if target.exists() or target.is_symlink():
        raise SystemExit("Seed already exists. Refusing to overwrite it.")
    if (source.is_symlink() or not (source / BLOCKLIST).is_file()
            or any(p.is_symlink() for p in source.rglob("*"))
            or any((source / name).exists() for name in ("data", "storage", ".env", ENV_FILE))
            or any(source.glob("*.db*"))
            or any(p for p in source.glob(".env.*") if not p.name.endswith(".example"))):
        raise SystemExit("Expected a clean app bundle with a password blocklist.")
    if not 16 <= len(password) <= 128:
        raise SystemExit("Supply a generated password of 16 to 128 characters via stdin.")
    settings = configuration(host)
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        stage = Path(tmp) / "new"
        shutil.copytree(source, stage)
        stage.chmod(0o700)
        # Never expose activation codes, SQL parameters or configuration in logs.
        with chdir(stage), open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            try:
                initialize(stage, settings, password)
            except Exception as error:
                raise SystemExit(f"Seed initialization failed ({type(error).__name__}).") from None
        stage.rename(target)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.stdin.isatty() or os.geteuid() == 0:
        raise SystemExit("Run as a non-root user with a hostname argument and password piped on stdin.")
    base = Path(__file__).resolve().parent
    python = base / "venv/bin/python"
    if (Path.cwd() != base or Path(sys.executable) != python
            or not sys.flags.isolated or not sys.dont_write_bytecode):
        raise SystemExit("Use configure.py in a new private installation.")
    if any(k.startswith(("HOIKUICT_", "HOIKU_", "UVICORN_")) or k == "FORWARDED_ALLOW_IPS"
           for k in os.environ):
        raise SystemExit("Remove inherited application settings first.")
    os.umask(0o077)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        password = sys.stdin.buffer.readline(1025).rstrip(b"\r\n").decode("utf-8")
    except UnicodeDecodeError:
        raise SystemExit("Expected a UTF-8 password on stdin.") from None
    create_seed(base, sys.argv[1].lower(), password)
    print("Fictional seed initialized. No server started.")
