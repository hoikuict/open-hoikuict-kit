"""Dedicated fictional-data environment for one explicitly configured pair."""
import hashlib
import re
from pathlib import Path
from dotenv import dotenv_values
from hostcheck import hostname

ROOT = Path(__file__).resolve().parent
BUILD = "ca21619e7166da2f7e14ac36f04a1140c8ce17d7"
host_file = ROOT / "hostname"
if host_file.is_symlink() or not host_file.is_file():
    raise RuntimeError("Configure a hostname before starting services")
HOST = hostname(host_file.read_text(encoding="ascii").removesuffix("\n"))
ORIGIN = "https://" + HOST
APP = ROOT / "app"
ROLE = ROOT / "role"
PYTHON = ROOT / "venv/bin/python"
DB = "hoikuict-beta-auth.db"
ENV = ".env.g5s"
PAIRED_BACKUPS = True
DELTA_SYNC = True


def new_pair_alerts():
    """Opt in on both controllers, outside the replicated application data."""
    from pair_alert import PairAlerts
    config = ROOT / "ha.env"
    if config.is_file() and not config.is_symlink() and not config.stat().st_mode & 0o022:
        if dotenv_values(config, interpolate=False).get("HOIKUICT_HA_ENABLED") == "true":
            return PairAlerts()
    return None


def check_config(folder):
    from bootstrap import configuration
    path = folder / ENV
    pin = ROOT / "config.sha256"
    if (path.is_symlink() or pin.is_symlink() or path.stat().st_size > 8192
            or hashlib.sha256(path.read_bytes()).hexdigest() != pin.read_text().strip()):
        raise ValueError("Configuration does not match local approval")
    cfg = dotenv_values(path, interpolate=False)
    required = {
        "HOIKUICT_ENV": "production",
        "HOIKUICT_STAFF_AUTH_MODE": "local_password",
        "HOIKUICT_PARENT_AUTH_MODE": "local_password",
        "HOIKUICT_ALLOWED_ORIGINS": ORIGIN,
        "HOIKUICT_PUBLIC_ORIGIN": ORIGIN,
        "HOIKUICT_STAFF_RECOVERY_BASE_URL": ORIGIN,
        "HOIKUICT_PARENT_REGISTRATION_BASE_URL": ORIGIN,
        "HOIKUICT_COOKIE_SECURE": "1",
        "HOIKUICT_CSRF_ENFORCE": "1",
        "HOIKUICT_SMTP_HOST": "127.0.0.1",
        "HOIKUICT_KIOSK_ACCESS_MODE": "disabled",
        "HOIKUICT_ENABLE_MOCK_AUTH": "0",
        "HOIKUICT_ENABLE_MOCK_ROLE_OVERRIDE": "0",
        "HOIKUICT_PUSH_TRANSPORT": "disabled",
        "HOIKUICT_DATABASE_URL": "sqlite:///./"+DB,
    }
    if not all(cfg.get(k) == v for k, v in required.items()):
        raise ValueError("Configuration mismatch")
    facility = cfg.get("HOIKUICT_FACILITY_NAME") or ""
    if not re.fullmatch(r"架空試験園-[0-9a-f]{12}", facility):
        raise ValueError("Expected a fictional facility")
    approved = configuration(HOST)
    approved.update(HOIKU_NURSERY_REF=facility, HOIKUICT_FACILITY_NAME=facility)
    for key in ("HOIKUICT_SECRET_KEY", "HOIKUICT_LOGIN_THROTTLE_HMAC_KEY"):
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", cfg.get(key) or ""):
            raise ValueError("Invalid secret format")
        approved[key] = cfg[key]
    if (cfg != approved or cfg["HOIKUICT_SECRET_KEY"] == cfg["HOIKUICT_LOGIN_THROTTLE_HMAC_KEY"]
            or path.read_bytes() != "".join(f"{k}={v}\n" for k, v in approved.items()).encode()):
        raise ValueError("Unapproved environment settings")
