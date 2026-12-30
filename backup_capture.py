"""Build a private, verified format-2 set from one immutable pair snapshot.

The controller owns the job and the election. This subprocess never publishes
into the final archive directory or writes to the live application.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from uuid import UUID
import zipfile

from backup_retention import MAX_ARCHIVE as MAX_ARCHIVE_BYTES, POLICY, capture_lock



def require(condition):
    if not condition:
        raise ValueError("Invalid capture input")


def private_dir(path):
    info = path.lstat()
    require(path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode))
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)


def digest(path):
    require(stat.S_ISREG(path.lstat().st_mode))
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tree_digest(root, paths):
    result = hashlib.sha256()
    for path in sorted(paths):
        require(not path.is_symlink())
        if path.is_dir() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        result.update(path.relative_to(root).as_posix().encode() + b"\0")
        result.update(bytes.fromhex(digest(path)))
    return result.hexdigest()


def provenance(root, app):
    # The app's artifact identity fields also cover non-Compose installations.
    # Hash the deployed app tree, the pair sources and the actual connector.
    # For a local-only installation identify the local ingress explicitly.
    require(app.resolve(strict=True) == app and app.is_dir())
    payload = tree_digest(app, app.rglob("*"))
    service = tree_digest(root, root.glob("*.py"))
    tunnel = root / "cloudflared"
    if tunnel.exists() or tunnel.is_symlink():
        connector = "kit-cloudflared@sha256:" + digest(tunnel)
    else:
        connector = "kit-local-ingress@sha256:" + digest(root / "edge.py")
    return dict(
        app_image="kit-app@sha256:" + payload,
        compose_sha256=service,
        cloudflared_image=connector,
        recovery_kit_ref="kit-" + payload[:24] + "-" + service[:24],
    )


def latest_set(root):
    # The pinned backup format uses a sortable UTC timestamp in the set ID.
    for path in sorted(root.glob("open-hoikuict_*"), reverse=True):
        require(not path.is_symlink())
        marker = path / "COMPLETE"
        if marker.exists() or marker.is_symlink():
            require(path.is_dir() and not marker.is_symlink() and marker.is_file())
            return path
    return None


def sync_tree(path):
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        for child in path.iterdir():
            sync_tree(child)
    else:
        require(stat.S_ISREG(mode))
    sync(path)


def sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def make_archive(path):
    # Include directory entries so an empty storage tree survives extraction.
    archive = path.parent / "archive.zip"
    size = 0
    entries = {}
    for item in path.rglob("*"):
        info = item.lstat()
        require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
        key = item.relative_to(path.parent).as_posix()
        if stat.S_ISDIR(info.st_mode):
            key += "/"
        else:
            size += info.st_size
        require(size <= MAX_ARCHIVE_BYTES)
        entries[key] = item
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED, compresslevel=3) as output:
        for key in sorted(entries):
            output.write(entries[key], key)
    size = archive.stat().st_size
    require(0 < size <= MAX_ARCHIVE_BYTES)
    with zipfile.ZipFile(archive) as source:
        require(source.namelist() == sorted(entries) and source.testzip() is None)
    return size, digest(archive)


def capture(sha, job_id, stage):
    # Protect the previous-set comparison throughout capture. Wait outside
    # the election process if local maintenance is finishing a rotation.
    with capture_lock(stage.parent):
        _capture(sha, job_id, stage)


def _capture(sha, job_id, stage):
    import auto_store
    import kit

    root = kit.ROOT
    backups = root / "backups"
    require(Path.cwd() == root and stage.parent == backups)
    require(re.fullmatch(r"\.capture-[A-Za-z0-9_-]+", stage.name))
    private_dir(backups)
    private_dir(stage)
    require(not any(stage.iterdir()))
    require(re.fullmatch("[0-9a-f]{64}", sha) and str(UUID(job_id)) == job_id)
    require(not kit.ROLE.is_symlink())
    node = kit.ROLE.read_text(encoding="ascii").strip()
    require(node in ("a", "b"))
    store = root / "twin" / "store"
    private_dir(store)
    source = store / (sha + ".zip")
    limit = getattr(auto_store, "MAX_ARCHIVE", auto_store.MAX_BYTES + 4 * 1024 * 1024)
    info = source.lstat()
    require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit)
    with source.open("rb") as stream:
        blob = stream.read(limit + 1)
    require(len(blob) == info.st_size and hashlib.sha256(blob).hexdigest() == sha)

    # Import only trusted application code. Never add the extracted data to sys.path.
    for module in ("PIL.ImageMath", "PIL._imagingmath"):
        require(sys.modules.get(module) is None)
        sys.modules[module] = None
    identity = provenance(root, kit.APP)
    sys.path.insert(0, str(kit.APP))
    from backup_jobs import list_backup_jobs
    from dotenv import dotenv_values
    from scripts.backup_runtime import BackupConfig, create_backup, verify_backup_set

    # Keep both scratch directories under the controller's private stage so a
    # forced termination cannot leave an unowned copy of the snapshot. The
    # upstream runtime requires source and output to be disjoint siblings.
    with (
        tempfile.TemporaryDirectory(dir=stage, prefix=".backup-source-") as name,
        tempfile.TemporaryDirectory(dir=stage, prefix=".backup-output-") as target,
    ):
        source_dir = Path(name)
        require(not any(char in name for char in ("?", "#")))
        auto_store.unpack(blob, source_dir)
        del blob
        control = source_dir / "data" / "backup-control"
        jobs = list_backup_jobs(control_dir=control, limit=None)
        active = [job for job in jobs if job["status"] in ("queued", "running")]
        require(len(active) == 1 and active[0]["job_id"] == job_id)
        require(active[0]["status"] == "running" and (control / "running" / (job_id + ".json")).is_file())
        facility = dotenv_values(source_dir / kit.ENV, interpolate=False)["HOIKU_NURSERY_REF"]
        require(facility)
        storage = source_dir / "storage"
        # ZIP snapshots omit empty directories, including storage before the first upload.
        storage.mkdir(exist_ok=True, mode=0o700)
        require(not any(storage.rglob(kit.ENV)))
        completed = create_backup(BackupConfig(
            output_root=Path(target),
            database_url="sqlite:///" + str(source_dir / kit.DB),
            facility_db=source_dir / "data" / "facility.sqlite",
            storage_root=storage,
            control_dir=control,
            git_sha=kit.BUILD,
            facility_ref=facility,
            quiesced=True,
            actor_ref=job_id,
            baseline_ref="kit-initial-" + sha,
            previous_set=latest_set(backups),
            **identity,
        ))
        require(completed.parent == Path(target) and not completed.is_symlink())
        path = completed.rename(stage / completed.name)
    check = verify_backup_set(path)
    require(check["status"] == "ok" and check["format_version"] == 2)
    archive_bytes, archive_sha256 = make_archive(path)
    result = dict(
        backup_id=path.name,
        files_verified=check["files_verified"],
        verification_status=check["status"],
        format_version=check["format_version"],
        manifest_sha256=check["manifest_sha256"],
        stages=check["stages"],
        consistency=check["consistency"],
        warnings=list(check["verification"].get("warnings", [])),
        source_sha256=sha,
        archive_bytes=archive_bytes,
        archive_sha256=archive_sha256,
        retention_policy=POLICY,
        node=node,
    )
    sync_tree(stage)
    sync(backups)
    pending = stage / ".result.tmp"
    with pending.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    pending.rename(stage / "result.json")
    sync(stage)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        capture(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
    except (Exception, SystemExit):
        # Paths, exception text and DB contents must stay out of service logs.
        sys.exit(1)
