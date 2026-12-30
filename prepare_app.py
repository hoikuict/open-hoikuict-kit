"""Assemble the local app/ from the pinned Open Hoiku ICT Git objects. No network or checkout."""
import argparse
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
if os.name == "nt" and len(ROOT.drive) == 2 and ROOT.drive.endswith(":"):
    ROOT = Path("\\\\?\\" + str(ROOT))  # deeply nested manual assets in Windows temp folders
BASE = "ca21619e7166da2f7e14ac36f04a1140c8ce17d7"
TREE_SHA256 = "29ee724c4edb5ad36caec0b6ab8e4f00786e3aa98eadd4a245caa6840519783c"
EXACT = {
    "requirements.txt", "LICENSE", "assets/password-blocklist.txt",
    "gen_bunnrei/bunrei.sqlite", "gen_bunnrei/facility.sqlite",
    "templates/data_transfers/initial-ledger-template.xlsx",
    "class_kiosk/index.html", "class_kiosk/admin.html", "class_kiosk/sw.js",
    "static/handwriting/klecks/LICENSE", "static/fonts/README.md",
    "static/fonts/NotoSansJP-OFL.txt", "static/initial-ledger-fields.json",
}
STATIC = {".css", ".js", ".gif", ".png", ".svg", ".ttf", ".woff2", ".html"}
MANUAL = {".html", ".css", ".js", ".jpg", ".jpeg", ".png", ".webp", ".svg"}
ADDITIONS = ("templates/portal/_server_alert.html", "static/css/server-alert.css",
             "static/js/server-alert.js")


def selected(name):
    p = PurePosixPath(name)
    if (not p.parts or p.as_posix() != name or p.is_absolute() or ":" in name or "\\" in name
            or any(part.startswith(".") or part == "__pycache__" for part in p.parts)
            or p.name.startswith("test_") or p.name in ("conftest.py", "testing_helpers.py")):
        return False
    if name in EXACT:
        return True
    if len(p.parts) == 1:
        return p.suffix == ".py"
    if p.parts[0] in ("routers", "child_records", "plan_docs", "class_kiosk"):
        return p.suffix == ".py"
    if p.parts[0] == "scripts":
        return ((len(p.parts) == 2 and p.name.startswith("backup_") and p.suffix == ".py")
                or (len(p.parts) == 3 and p.parts[1] == "backup_contracts" and p.suffix == ".json"))
    if p.parts[0] == "templates":
        return p.suffix == ".html"
    if p.parts[0] == "static":
        return p.suffix in STATIC
    if p.parts[:2] == ("docs", "manual-guide-preview"):
        return p.suffix in MANUAL or (
            len(p.parts) == 4 and p.parts[2] in ("parent-attendance-comic", "parent-daily-contact-comic")
            and p.name in ("mobile.pdf", "print.pdf"))
    return False


def git(repo, *args, data=b""):
    # No alternate checkout, replace refs, automatic fetching or Git archive filters.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
    git_exe = "/usr/bin/git" if os.name == "posix" else shutil.which("git.exe")
    if not git_exe or not Path(git_exe).is_absolute() or args[0] not in {"ls-tree", "cat-file"}:
        raise ValueError("Expected a trusted git executable and a read-only object command")
    return subprocess.run(  # noqa: S603 - fixed Git commands, no shell
        [git_exe, "--no-replace-objects", "-C", str(repo), *args],
        env=env, input=data, stdout=subprocess.PIPE, check=True,
    ).stdout


def entries(repo):
    tree = git(repo, "ls-tree", "-rz", BASE)
    if hashlib.sha256(tree).hexdigest() != TREE_SHA256:
        raise ValueError("The pinned source tree did not match")
    result = {}
    for record in tree.rstrip(b"\0").split(b"\0"):
        head, name = record.split(b"\t", 1)
        mode, kind, oid = head.split()
        name = name.decode("utf-8")
        if selected(name):
            if kind != b"blob" or mode not in (b"100644", b"100755"):
                raise ValueError("Only regular application files can be used")
            result[name] = oid
    if not (EXACT | {"main.py", "auth.py", "local_auth.py", "templates/portal/index.html",
                     "routers/staff_portal.py", "docs/manual-guide-preview/index.html"}) <= result.keys():
        raise ValueError("The application tree is incomplete")
    return result


def blobs(repo, manifest):
    # Keep batches small enough to assemble the manual on a low-memory machine.
    paths = list(manifest)
    for pos in range(0, len(paths), 32):
        group = paths[pos:pos+32]
        query = b"".join(manifest[p] + b"\n" for p in group)
        batch = io.BytesIO(git(repo, "cat-file", "--batch", data=query))
        for name in group:
            oid, kind, length = batch.readline().split()
            if (oid, kind) != (manifest[name], b"blob"):
                raise ValueError("Unexpected source object")
            data = batch.read(int(length))
            if len(data) != int(length) or batch.read(1) != b"\n":
                raise ValueError("Truncated source object")
            yield name, data
        if batch.read():
            raise ValueError("Unexpected data after source objects")


def once(text, marker, replacement):
    if text.count(marker) != 1:
        raise ValueError("The reviewed application patch no longer applies")
    return text.replace(marker, replacement)


def overlay(name, data):
    if name not in {"routers/staff_portal.py", "templates/portal/index.html", "auth.py", "local_auth.py"}:
        return data
    text = data.decode("utf-8")
    if name == "routers/staff_portal.py":
        text = once(text, "import HTMLResponse, RedirectResponse",
                    "import HTMLResponse, JSONResponse, RedirectResponse")
        anchor = "def _render_login_prompt("
        text = once(text, anchor, '''@router.get("/staff/server-alert", include_in_schema=False)
def server_alert(request: Request):
    # Only the paired worker supplies this per-request state, never a client header.
    status = getattr(request.state, "hoiku_ha", None)
    if status is None:
        return _no_store(JSONResponse({}, status_code=404))
    user = get_optional_current_staff_user(request)
    if not user or not user.is_admin:
        return _no_store(JSONResponse({}, status_code=403 if user else 401))
    return _no_store(JSONResponse({key: status[key] for key in ("kind", "node", "at", "remaining", "disk") if key in status}))


''' + anchor)
    elif name == "templates/portal/index.html":
        anchor = '  {% if current_user.is_admin %}<div class="space-y-2" hx-get="/settings/guardian-terminals/alert"'
        text = once(text, anchor, '  {% if current_user.is_admin and request is defined and request.state is defined and request.state.hoiku_ha is defined and request.state.hoiku_ha %}{% include "portal/_server_alert.html" %}{% endif %}\n' + anchor)
    elif name == "auth.py":
        text = once(text, "user = resolve_staff_session(session, raw_token)", '''background = connection.scope.get("path") in {
                "/staff/server-alert",
                "/settings/guardian-terminals/alert",
                "/staff/reflection-reminders",
            }
            user = resolve_staff_session(session, raw_token, refresh_idle=not background)''')
    else:
        text = once(text, "def resolve_staff_session(session: Session, raw_token: str)",
                    "def resolve_staff_session(session: Session, raw_token: str, *, refresh_idle: bool = True)")
        marker = "    timeout = session.get(StaffSessionTimeout, auth_session.token_hash)"
        # Keep credential, role, expiry, revocation and disabled-user checks ahead of this return.
        text = once(text, marker, "    if not refresh_idle:\n        return user\n" + marker)
    if name.endswith(".py"):
        compile(text, name, "exec")
    return text.encode("utf-8")


def prepare(repo):
    target = ROOT / "app"
    if target.exists() or target.is_symlink():
        raise FileExistsError("app/ already exists. Prepare a separate fresh release directory.")
    repo = Path(repo).resolve(strict=True)
    if not repo.is_dir():
        raise ValueError("Pass a local Open Hoiku ICT Git clone")
    manifest = entries(repo)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".prepare-app-") as scratch:
        stage = Path(scratch)
        for name, raw in blobs(repo, manifest):
            dest = stage / name
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with dest.open("xb") as stream:
                stream.write(overlay(name, raw))
        for name in ADDITIONS:
            src = ROOT / "patches" / Path(name).name
            if src.resolve() != src or not src.is_file():
                raise ValueError("Expected a regular bundled patch")
            with (stage/name).open("xb") as stream:
                stream.write(src.read_text(encoding="utf-8").encode("utf-8"))
        # mkdir without exist_ok serves as an exclusive reservation, including on Unix.
        target.mkdir(mode=0o700)
        try:
            for item in stage.iterdir():
                item.rename(target / item.name)
        except BaseException:
            shutil.rmtree(target)
            raise
    return len(manifest) + len(ADDITIONS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, help="Existing local Git clone of Open Hoiku ICT")
    args = parser.parse_args()
    try:
        count = prepare(args.repo)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"App preparation stopped: {exc}\n")
    print(f"Prepared {count} files in app/ from {BASE} with kit alert patches")


if __name__ == "__main__":
    main()
